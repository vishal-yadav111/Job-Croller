"""JobPilot OS API.

Run locally:  uvicorn app.main:app --reload --port 8000

Auth: when API_TOKEN is set every /api route needs `Authorization: Bearer <token>` (or `X-API-Key`), and the
websocket needs `?token=`. Without API_TOKEN the API is open, which is only allowed outside production and is
why the API listens on 127.0.0.1 only.

The API never sends email. Approvals only resume the paused LangGraph thread or schedule a row; delivery is
done by the outbound worker, through OutboundGuard (approval, caps, window, kill-switch, pause flag).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import Select, func, select
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import check_db, init_db, session_scope
from app.core.events import CHANNEL, publish_event
from app.core.security import REDIS_PREFIX, OutboundGuard, get_redis
from app.models.entities import (
    ApprovalRequest,
    ApprovalStatus,
    Company,
    EmailThread,
    FitTier,
    JevDecisionLog,
    Job,
    JobSource,
    Outreach,
    OutreachStatus,
    PipelineStatus,
    QAAudit,
    ReplyClassification,
    ResearchReport,
    ThreadStatus,
)

log = logging.getLogger("jobpilot.api")
logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# --------------------------------------------------------------------------------------------------
# App, lifespan, auth
# --------------------------------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await init_db()
    if settings.api_token is None:
        log.warning("API_TOKEN is not set: the API is unauthenticated. Keep it bound to localhost.")
    if settings.dry_run_mode:
        log.info("DRY_RUN_MODE=true: approved emails become Gmail drafts; nothing is sent.")
    yield


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=r"^chrome-extension://[a-p]{32}$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "X-API-Key", "Content-Type"],
)


def _token_ok(candidate: str | None) -> bool:
    if settings.api_token is None:
        return not settings.is_production
    return bool(candidate) and hmac.compare_digest(candidate.encode(), settings.api_token.get_secret_value().encode())


async def require_token(
    authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None)
) -> None:
    token = x_api_key
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not _token_ok(token):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid API token", headers={"WWW-Authenticate": "Bearer"})


Auth = Depends(require_token)


def _tasks() -> Any:
    from app.workers import tasks

    return tasks


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _enum(value: Any) -> Any:
    return getattr(value, "value", value)


# --------------------------------------------------------------------------------------------------
# Health and dashboard
# --------------------------------------------------------------------------------------------------


@app.get("/health")
async def health() -> dict[str, Any]:
    db_ok = await check_db()
    redis_ok = True
    try:
        await get_redis().ping()
    except Exception:
        redis_ok = False
    return {"status": "ok" if db_ok and redis_ok else "degraded", "database": db_ok, "redis": redis_ok, "dry_run": settings.dry_run_mode}


@app.get("/api/dashboard", dependencies=[Auth])
async def dashboard() -> dict[str, Any]:
    from app.services.jev_service import get_jev_service

    guard = OutboundGuard()
    since = datetime.now(timezone.utc) - timedelta(days=30)
    async with session_scope() as session:
        funnel = dict(
            (await session.execute(select(Job.status, func.count()).group_by(Job.status))).all()
        )
        tiers = dict(
            (await session.execute(select(Job.fit_tier, func.count()).where(Job.fit_tier.is_not(None)).group_by(Job.fit_tier))).all()
        )
        sent_30d = await session.scalar(
            select(func.count()).select_from(Outreach).where(Outreach.status == OutreachStatus.SENT, Outreach.sent_at >= since)
        )
        threads_30d = await session.scalar(
            select(func.count()).select_from(EmailThread).where(EmailThread.created_at >= since)
        )
        replied_30d = await session.scalar(
            select(func.count()).select_from(EmailThread).where(
                EmailThread.created_at >= since,
                EmailThread.reply_classification.is_not(None),
                EmailThread.reply_classification != ReplyClassification.AUTO_REPLY_OOO,
            )
        )
        pending = await session.scalar(
            select(func.count()).select_from(ApprovalRequest).where(ApprovalRequest.status == ApprovalStatus.PENDING)
        )
        scheduled = await session.scalar(
            select(func.count()).select_from(Outreach).where(Outreach.status == OutreachStatus.SCHEDULED)
        )
        paused = await guard.is_outbound_paused(session)
        sends_today = await guard.sends_today(session, settings.gmail_sender_email) if settings.gmail_sender_email else 0
    jev = get_jev_service()
    return {
        "funnel": {_enum(k): v for k, v in funnel.items()},
        "fit_tiers": {_enum(k): v for k, v in tiers.items()},
        "sent_last_30d": sent_30d or 0,
        "reply_rate_30d": round((replied_30d or 0) / threads_30d, 3) if threads_30d else None,
        "pending_approvals": pending or 0,
        "scheduled_emails": scheduled or 0,
        "sends_today": sends_today,
        "daily_cap": settings.daily_send_cap,
        "outbound_paused": paused,
        "dry_run": settings.dry_run_mode,
        "decision_backend": jev.backend,
        "llm_providers": settings.llm_providers,
        "reply_detection": settings.reply_detection_mode,
        "send_window": f"{settings.send_window_start_hour:02d}:00-{settings.send_window_end_hour:02d}:00 {settings.timezone}",
    }


# --------------------------------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------------------------------


def _job_row(job: Job, company: Company) -> dict[str, Any]:
    return {
        "id": job.id,
        "title": job.title,
        "company": company.name,
        "company_domain": company.domain,
        "location": job.location,
        "remote_type": _enum(job.remote_type),
        "source": _enum(job.source),
        "source_url": job.source_url,
        "apply_url": job.apply_url,
        "status": _enum(job.status),
        "fit_tier": _enum(job.fit_tier),
        "fit_probability": job.fit_probability,
        "deterministic_reject_reason": job.deterministic_reject_reason,
        "tech_stack": job.tech_stack,
        "posted_at": _iso(job.posted_at),
        "created_at": _iso(job.created_at),
        "has_pipeline": job.langgraph_thread_id is not None,
    }


@app.get("/api/jobs", dependencies=[Auth])
async def list_jobs(
    status_: PipelineStatus | None = Query(default=None, alias="status"),
    tier: FitTier | None = None,
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    stmt: Select[Any] = select(Job, Company).join(Company, Company.id == Job.company_id)
    if status_ is not None:
        stmt = stmt.where(Job.status == status_)
    if tier is not None:
        stmt = stmt.where(Job.fit_tier == tier)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(Job.title.ilike(like) | Company.name.ilike(like))
    async with session_scope() as session:
        total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = (await session.execute(stmt.order_by(Job.created_at.desc()).limit(limit).offset(offset))).all()
    return {"total": total or 0, "items": [_job_row(j, c) for j, c in rows]}


@app.get("/api/jobs/{job_id}", dependencies=[Auth])
async def job_detail(job_id: int) -> dict[str, Any]:
    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        if row is None:
            raise HTTPException(404, "job not found")
        job, company = row
        outreach = (
            await session.execute(
                select(Outreach).options(selectinload(Outreach.qa_audits), selectinload(Outreach.contact))
                .where(Outreach.job_id == job_id).order_by(Outreach.created_at)
            )
        ).scalars().all()
        approvals = (
            await session.execute(select(ApprovalRequest).where(ApprovalRequest.job_id == job_id).order_by(ApprovalRequest.created_at))
        ).scalars().all()
        decisions = (
            await session.execute(
                select(JevDecisionLog).where(JevDecisionLog.subject_type == "job", JevDecisionLog.subject_id == job_id)
                .order_by(JevDecisionLog.id)
            )
        ).scalars().all()
    return {
        **_job_row(job, company),
        "jd_text": job.jd_text,
        "min_years_required": job.min_years_required,
        "fit_rationale": job.fit_rationale,
        "outreach": [_outreach_row(o) for o in outreach],
        "approvals": [_approval_row(a) for a in approvals],
        "decisions": [
            {
                "gate": d.gate_name, "question": d.question_name, "result": d.result, "confidence": d.confidence,
                "threshold": d.confidence_threshold, "escalated": d.escalated, "model_version": d.model_version,
                "latency_ms": d.latency_ms,
            }
            for d in decisions
        ],
    }


@app.get("/api/jobs/{job_id}/pipeline", dependencies=[Auth])
async def job_pipeline(job_id: int) -> dict[str, Any]:
    from app.agents.orchestrator_graph import open_graph, snapshot

    async with open_graph() as graph:
        snap = await snapshot(graph, job_id)
    values = snap.values
    return {
        "job_id": job_id,
        "status": snap.status,
        "next": list(snap.next_nodes),
        "waiting": snap.waiting,
        "interrupts": snap.interrupts,
        "errors": values.get("errors", []),
        "reject_reason": values.get("reject_reason"),
        "qa_history": values.get("qa_history", []),
        "selected_projects": values.get("selected_projects"),
    }


@app.post("/api/jobs/{job_id}/start", dependencies=[Auth], status_code=202)
async def start_job_pipeline(job_id: int) -> dict[str, Any]:
    from app.agents.orchestrator_graph import thread_id_for

    async with session_scope() as session:
        job = await session.get(Job, job_id, with_for_update=True)
        if job is None:
            raise HTTPException(404, "job not found")
        job.langgraph_thread_id = job.langgraph_thread_id or thread_id_for(job_id)
    task = _tasks().run_job_pipeline.delay(job_id)
    return {"job_id": job_id, "task_id": task.id}


@app.post("/api/jobs/{job_id}/retry", dependencies=[Auth], status_code=202)
async def retry_job_pipeline(job_id: int) -> dict[str, Any]:
    task = _tasks().retry_pipeline.delay(job_id)
    return {"job_id": job_id, "task_id": task.id}


class ManualJobIn(BaseModel):
    company_name: str = Field(min_length=1, max_length=255)
    company_domain: str | None = Field(default=None, max_length=255)
    title: str = Field(min_length=2, max_length=500)
    jd_text: str = Field(min_length=50, max_length=60_000)
    source_url: HttpUrl
    apply_url: HttpUrl | None = None
    location: str | None = Field(default=None, max_length=500)
    remote_type: Literal["remote", "hybrid", "onsite", "unknown"] = "unknown"
    start_pipeline: bool = True


@app.post("/api/jobs/manual", dependencies=[Auth], status_code=201)
async def add_manual_job(body: ManualJobIn) -> dict[str, Any]:
    """Add a job you found yourself (e.g. a LinkedIn post you read): pasted text, no scraping."""
    from app.agents.adk_agents.hunter_agent import persist_jobs
    from app.models.entities import RemoteType
    from app.services.ats_connectors import build_job

    domain = (body.company_domain or "").strip().lower().removeprefix("www.") or None
    job = build_job(
        source=JobSource.MANUAL, source_job_id=None, source_url=str(body.source_url), company_name=body.company_name.strip(),
        title=body.title, jd_text=body.jd_text, company_domain=domain,
        apply_url=str(body.apply_url) if body.apply_url else None, location=body.location,
        remote_type=RemoteType(body.remote_type),
    )
    async with session_scope() as session:
        new_ids, known = await persist_jobs(session, [job])
        if not new_ids:
            existing = await session.scalar(select(Job.id).where(Job.dedup_hash == job.dedup_hash))
            return {"job_id": existing, "created": False}
    if body.start_pipeline:
        await start_job_pipeline(new_ids[0])
    return {"job_id": new_ids[0], "created": True}


# --------------------------------------------------------------------------------------------------
# Approvals (the Human Review Queue)
# --------------------------------------------------------------------------------------------------


def _outreach_row(o: Outreach) -> dict[str, Any]:
    return {
        "id": o.id,
        "step": _enum(o.sequence_step),
        "status": _enum(o.status),
        "subject": o.subject,
        "body": o.body,
        "word_count": o.word_count,
        "evidence": o.selected_evidence_slugs,
        "dry_run": o.dry_run,
        "scheduled_for": _iso(o.scheduled_for),
        "sent_at": _iso(o.sent_at),
        "gmail_draft_id": o.gmail_draft_id,
        "cancelled_reason": o.cancelled_reason,
        "error": o.error,
        "contact": {"email": o.contact.email, "full_name": o.contact.full_name, "role_title": o.contact.role_title} if "contact" in o.__dict__ and o.contact else None,
        "qa": [
            {
                "attempt": a.attempt, "reviewer": _enum(a.reviewer), "passed": a.passed, "fulfillment": a.fulfillment_score,
                "language": a.language_score, "hallucination_risk": a.hallucination_risk, "spam_risk": a.spam_risk,
                "critique": a.critique, "unsupported_claims": a.unsupported_claims,
            }
            for a in (o.qa_audits if "qa_audits" in o.__dict__ else [])
        ],
    }


def _approval_row(a: ApprovalRequest) -> dict[str, Any]:
    return {
        "id": a.id,
        "kind": _enum(a.kind),
        "type": (a.payload or {}).get("type"),
        "status": _enum(a.status),
        "job_id": a.job_id,
        "outreach_id": a.outreach_id,
        "reason": a.reason,
        "payload": a.payload,
        "edited_payload": a.edited_payload,
        "created_at": _iso(a.created_at),
        "decided_at": _iso(a.decided_at),
        "decided_by": a.decided_by,
        "note": a.decision_note,
    }


@app.get("/api/approvals", dependencies=[Auth])
async def list_approvals(
    status_: ApprovalStatus = Query(default=ApprovalStatus.PENDING, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(ApprovalRequest).where(ApprovalRequest.status == status_).order_by(ApprovalRequest.created_at).limit(limit)
            )
        ).scalars().all()
    return [_approval_row(a) for a in rows]


@app.post("/api/approvals/{approval_id}/decision", dependencies=[Auth])
async def decide(approval_id: int, body: dict[str, Any], response: Response) -> dict[str, Any]:
    """Body by approval type:
    send_email / send_followup: {"decision": "approve"|"edit"|"reject", "subject"?, "body"?, "note"?}
    fit_review:                 {"decision": "approve"|"reject", "note"?}
    contact_needed:             {"action": "provide_contact"|"skip"|"applied_manually", "email"?, "full_name"?, ...}
    """
    from app.services.approvals import FOLLOWUP, DecisionError, apply_followup_decision, load_pending, validate_decision
    from app.services.pipeline_store import SqlPipelineStore

    try:
        approval = await load_pending(approval_id)
        decision = validate_decision(approval, body)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except DecisionError as exc:
        raise HTTPException(422, str(exc)) from exc

    # One decision per approval, even with double clicks or two open tabs.
    if not await get_redis().set(f"{REDIS_PREFIX}:decision:{approval_id}", "1", nx=True, ex=300):
        raise HTTPException(409, "a decision for this approval is already being processed")

    if approval.payload.get("type") == FOLLOWUP:
        tasks = _tasks()
        try:
            result = await apply_followup_decision(
                approval, decision, store=SqlPipelineStore(), guard=OutboundGuard(), gmail=tasks._gmail(),
                settings=settings, sender_name=tasks._sender_name(),
            )
        except DecisionError as exc:
            await get_redis().delete(f"{REDIS_PREFIX}:decision:{approval_id}")
            raise HTTPException(422, str(exc)) from exc
        return {"approval_id": approval_id, **result}

    if approval.job_id is None:
        raise HTTPException(409, "approval is not linked to a job pipeline")
    task = _tasks().resume_pipeline.delay(approval.job_id, decision.model_dump(mode="json"))
    await publish_event("approval_submitted", approval_id=approval_id, job_id=approval.job_id)
    response.status_code = status.HTTP_202_ACCEPTED
    return {"approval_id": approval_id, "job_id": approval.job_id, "status": "resuming", "task_id": task.id}


# --------------------------------------------------------------------------------------------------
# Outbound controls and threads
# --------------------------------------------------------------------------------------------------


class PauseIn(BaseModel):
    paused: bool
    reason: str = Field(default="", max_length=300)


@app.get("/api/outbound/pause", dependencies=[Auth])
async def get_pause() -> dict[str, Any]:
    async with session_scope() as session:
        return {"paused": await OutboundGuard().is_outbound_paused(session)}


@app.post("/api/outbound/pause", dependencies=[Auth])
async def set_pause(body: PauseIn) -> dict[str, Any]:
    """Global kill switch: stops every send and follow-up immediately (checked again right before each send)."""
    async with session_scope() as session:
        await OutboundGuard().set_outbound_paused(session, body.paused, body.reason)
    await publish_event("outbound_paused" if body.paused else "outbound_resumed", reason=body.reason)
    return {"paused": body.paused}


@app.get("/api/outreach/scheduled", dependencies=[Auth])
async def scheduled_outreach() -> list[dict[str, Any]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Outreach).options(selectinload(Outreach.contact))
                .where(Outreach.status == OutreachStatus.SCHEDULED).order_by(Outreach.scheduled_for)
            )
        ).scalars().all()
    return [_outreach_row(o) for o in rows]


@app.get("/api/threads", dependencies=[Auth])
async def list_threads(
    status_: ThreadStatus | None = Query(default=None, alias="status"), limit: int = Query(default=50, ge=1, le=200)
) -> list[dict[str, Any]]:
    stmt = select(EmailThread, Job, Company).outerjoin(Job, Job.id == EmailThread.job_id).outerjoin(Company, Company.id == Job.company_id)
    if status_ is not None:
        stmt = stmt.where(EmailThread.status == status_)
    async with session_scope() as session:
        rows = (await session.execute(stmt.order_by(EmailThread.updated_at.desc()).limit(limit))).all()
    return [
        {
            "id": t.id, "status": _enum(t.status), "job_id": t.job_id, "job_title": j.title if j else None,
            "company": c.name if c else None, "reply_classification": _enum(t.reply_classification),
            "reply_received_at": _iso(t.reply_received_at), "kill_switch_triggered_at": _iso(t.kill_switch_triggered_at),
            "next_followup_step": _enum(t.next_followup_step), "next_followup_due_at": _iso(t.next_followup_due_at),
        }
        for t, j, c in rows
    ]


@app.get("/api/threads/{thread_id}", dependencies=[Auth])
async def thread_detail(thread_id: int) -> dict[str, Any]:
    async with session_scope() as session:
        thread = await session.get(EmailThread, thread_id, options=[selectinload(EmailThread.messages)])
        if thread is None:
            raise HTTPException(404, "thread not found")
    return {
        "id": thread.id, "status": _enum(thread.status), "job_id": thread.job_id,
        "reply_classification": _enum(thread.reply_classification),
        "messages": [
            {
                "direction": _enum(m.direction), "from": m.from_address, "to": m.to_address, "subject": m.subject,
                "body": m.body_text or m.snippet, "at": _iso(m.internal_date), "classification": _enum(m.classification),
                "confidence": m.classification_confidence,
            }
            for m in sorted(thread.messages, key=lambda m: m.internal_date)
        ],
    }


# --------------------------------------------------------------------------------------------------
# Research and reports
# --------------------------------------------------------------------------------------------------


@app.get("/api/research/reports", dependencies=[Auth])
async def research_reports(limit: int = Query(default=10, ge=1, le=50)) -> list[dict[str, Any]]:
    async with session_scope() as session:
        rows = (await session.execute(select(ResearchReport).order_by(ResearchReport.created_at.desc()).limit(limit))).scalars().all()
    return [
        {
            "id": r.id, "type": _enum(r.report_type), "period_start": r.period_start.isoformat(), "period_end": r.period_end.isoformat(),
            "summary": r.summary, "findings": r.findings, "recommendations": r.recommendations, "sources": r.sources,
            "model_version": r.model_version, "triggered_by": r.triggered_by, "created_at": _iso(r.created_at),
        }
        for r in rows
    ]


@app.post("/api/research/run", dependencies=[Auth], status_code=202)
async def run_research() -> dict[str, Any]:
    task = _tasks().run_market_research.delay("manual")
    return {"task_id": task.id}


@app.get("/api/reports/weekly", dependencies=[Auth])
async def weekly_report(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
    """Live numbers for the reports page; the weekly PLATFORM_AUDIT report adds the AI's interpretation."""
    from app.agents.adk_agents.market_research_agent import collect_platform_stats

    since = datetime.now(timezone.utc) - timedelta(days=days)
    async with session_scope() as session:
        stats = await collect_platform_stats(session, since, settings.timezone)
        qa = (
            await session.execute(
                select(QAAudit.reviewer, func.count(), func.count().filter(QAAudit.passed.is_(True)))
                .where(QAAudit.created_at >= since).group_by(QAAudit.reviewer)
            )
        ).all()
        escalations = await session.scalar(
            select(func.count()).select_from(JevDecisionLog).where(JevDecisionLog.escalated.is_(True), JevDecisionLog.created_at >= since)
        )
    return {
        "days": days,
        "platform": stats,
        "qa": [{"reviewer": _enum(r), "audits": n, "passed": int(p or 0)} for r, n, p in qa],
        "jev_escalations": escalations or 0,
    }


# --------------------------------------------------------------------------------------------------
# Hunting, evidence bank, extension
# --------------------------------------------------------------------------------------------------


@app.post("/api/hunt/run", dependencies=[Auth], status_code=202)
async def hunt_now() -> dict[str, Any]:
    return {"task_id": _tasks().hunt_jobs.delay().id}


@app.post("/api/pipelines/start-pending", dependencies=[Auth], status_code=202)
async def start_pending_now() -> dict[str, Any]:
    return {"task_id": _tasks().start_pending_pipelines.delay().id}


class CompanyIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    domain: str | None = Field(default=None, max_length=255)


class DiscoverIn(BaseModel):
    companies: list[CompanyIn] = Field(min_length=1, max_length=20)


@app.post("/api/hunter/discover-boards", dependencies=[Auth])
async def discover(body: DiscoverIn) -> dict[str, Any]:
    """Ask the Hunter agent which public ATS boards these companies use (each one is probed before it is returned).
    Add the results to GREENHOUSE_BOARDS / LEVER_BOARDS / ASHBY_BOARDS / WORKABLE_BOARDS in .env."""
    from app.agents.adk_agents._runtime import AgentRunError, GeminiNotConfigured
    from app.agents.adk_agents.hunter_agent import discover_boards

    try:
        run = await discover_boards([c.model_dump(exclude_none=True) for c in body.companies])
    except GeminiNotConfigured as exc:
        raise HTTPException(503, str(exc)) from exc
    except AgentRunError as exc:
        raise HTTPException(502, f"hunter agent failed: {exc}") from exc
    return {"discovery": run.output.model_dump(mode="json"), "model_version": run.model_version, "latency_ms": run.latency_ms}


@app.post("/api/evidence/sync", dependencies=[Auth], status_code=202)
async def evidence_sync() -> dict[str, Any]:
    return {"task_id": _tasks().sync_evidence_bank.delay().id}


@app.get("/api/extension/autofill/{job_id}", dependencies=[Auth])
async def extension_autofill(job_id: int) -> dict[str, Any]:
    """Data for the Chrome extension to FILL an application form. It never submits; the human reviews and clicks."""
    from app.agents.langchain_rag import load_profile

    profile = load_profile()
    ident = profile.identity
    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        if row is None:
            raise HTTPException(404, "job not found")
        job, company = row
        drafted = await session.scalar(
            select(Outreach).where(Outreach.job_id == job_id).order_by(Outreach.created_at.desc()).limit(1)
        )
    first, _, last = (ident.full_name or "").partition(" ")
    projects = [e for e in profile.evidence_bank if e.slug in ((drafted.selected_evidence_slugs if drafted else None) or [])]
    projects = projects or profile.evidence_bank[:2]
    return {
        "job": {"id": job.id, "title": job.title, "company": company.name, "apply_url": job.apply_url or job.source_url},
        "fields": {
            "first_name": ident.first_name or first,
            "last_name": last,
            "full_name": ident.full_name,
            "email": ident.email,
            "phone": ident.phone,
            "linkedin": ident.linkedin_url,
            "github": ident.github_url,
            "website": ident.portfolio_url,
            "resume_url": ident.resume_url,
            "location": str(profile.location.get("current") or ""),
            "years_experience": str(profile.years_experience),
            "current_title": profile.headline,
        },
        "answers": {
            "why_this_role": (
                f"I build production full-stack and GenAI systems; {projects[0].name} is the closest match to what "
                f"{company.name} needs for this {job.title} role." if projects else ""
            ),
            "relevant_projects": [{"name": p.name, "summary": p.summary, "claims": p.verified_claims} for p in projects],
        },
        "policy": {"auto_submit": False, "note": "Review every field. The extension fills; you submit."},
    }


# --------------------------------------------------------------------------------------------------
# Gmail push webhook (REPLY_DETECTION_MODE=push)
# --------------------------------------------------------------------------------------------------


@app.post("/webhooks/gmail", status_code=204)
async def gmail_push(request: Request, authorization: str | None = Header(default=None)) -> Response:
    if settings.reply_detection_mode != "push":
        raise HTTPException(404, "push mode is disabled (REPLY_DETECTION_MODE=poll)")
    from app.services.gmail_service import GmailService, PushVerificationError, get_gmail_service

    try:
        get_gmail_service().verify_push(authorization)
    except PushVerificationError as exc:
        raise HTTPException(401, str(exc)) from exc
    try:
        note = GmailService.decode_push(await request.json())
    except (ValueError, json.JSONDecodeError) as exc:
        # Ack malformed messages (204) so Pub/Sub does not redeliver them forever.
        log.warning("Ignoring malformed Pub/Sub push: %s", exc)
        return Response(status_code=204)
    if settings.gmail_sender_email and note.email_address != settings.gmail_sender_email.lower():
        return Response(status_code=204)
    _tasks().process_gmail_push.delay(note.history_id)
    return Response(status_code=204)


# --------------------------------------------------------------------------------------------------
# Live events for the dashboard
# --------------------------------------------------------------------------------------------------


@app.websocket("/ws/events")
async def events(websocket: WebSocket, token: str | None = Query(default=None)) -> None:
    if not _token_ok(token):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    pubsub = get_redis().pubsub()
    await pubsub.subscribe(CHANNEL)

    async def forward() -> None:
        async for message in pubsub.listen():
            if message.get("type") == "message":
                await websocket.send_text(message["data"])

    async def drain() -> None:
        while True:
            await websocket.receive_text()  # raises WebSocketDisconnect when the browser goes away

    tasks = [asyncio.create_task(forward()), asyncio.create_task(drain())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    finally:
        for t in tasks:
            t.cancel()
        with suppress(Exception):
            await pubsub.unsubscribe(CHANNEL)
            await pubsub.aclose()
