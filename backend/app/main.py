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
import os
import re
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy import Select, func, select
from redis import exceptions as redis_exc
from sqlalchemy import exc as sqlalchemy_exc
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import check_db, init_db, session_scope
from app.core.events import CHANNEL, publish_event, subscribe_local, unsubscribe_local
from app.core.security import REDIS_PREFIX, OutboundGuard, get_redis
from app.models.entities import (
    ApprovalKind,
    ApprovalRequest,
    ApprovalStatus,
    Company,
    Contact,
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


@app.exception_handler(socket.gaierror)  # DNS lookup failed
@app.exception_handler(ConnectionError)  # refused / reset / aborted
@app.exception_handler(TimeoutError)
@app.exception_handler(redis_exc.ConnectionError)
@app.exception_handler(redis_exc.TimeoutError)
@app.exception_handler(sqlalchemy_exc.OperationalError)
@app.exception_handler(sqlalchemy_exc.InterfaceError)
async def database_unreachable(request: Request, exc: Exception) -> JSONResponse:
    """A network blip to Neon or Redis (DNS failure, dropped connection, compute waking up) is temporary:
    answer 503 so the dashboard shows "try again" instead of a generic server error."""
    log.warning("%s %s: backing service unreachable (%s: %s)", request.method, request.url.path, type(exc).__name__, exc)
    is_redis = isinstance(exc, (redis_exc.ConnectionError, redis_exc.TimeoutError))
    detail = "Redis temporarily unreachable." if is_redis else "Database temporarily unreachable. Try again in a moment."
    return JSONResponse(status_code=503, content={"detail": detail})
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


# In-process fallback runner when Redis / Celery workers are unavailable.
_background_tasks: set[asyncio.Task[Any]] = set()
_local_decision_locks: set[int] = set()


def _redis_disabled() -> bool:
    return os.environ.get("REDIS_DISABLED", "").strip().lower() in ("1", "true", "yes")


def _spawn_background(name: str, coro: Any) -> str:
    task_id = f"local-{uuid.uuid4().hex[:12]}"

    async def runner() -> None:
        try:
            await coro
        except Exception:
            log.exception("In-process background task %s (%s) failed", name, task_id)

    task = asyncio.create_task(runner(), name=name)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task_id


def _dispatch(celery_task: Any, args: tuple[Any, ...], name: str, fallback: Any) -> tuple[str, str]:
    """Queue on Celery when Redis is available; otherwise run inside the API process."""
    if not _redis_disabled():
        try:
            result = celery_task.delay(*args)
            return str(result.id), "celery"
        except Exception as exc:
            log.warning("Celery unavailable for %s (%s); running in-process instead.", name, exc)
    return _spawn_background(name, fallback()), "in-process"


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
        "company_id": company.id,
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
        "outreach_mode": "referral" if (job.fit_rationale or {}).get("outreach_mode") == "referral" else "direct",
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


async def _company_people_found(session: Any, job: Job) -> tuple[list[dict[str, Any]], list[str]]:
    """Every contact found for the job's company (from Postgres + fit_rationale snapshot), verified first."""
    rationale = job.fit_rationale or {}
    errors = [str(e) for e in (rationale.get("enrichment_errors") or [])]
    rows = (
        await session.execute(select(Contact).where(Contact.company_id == job.company_id))
    ).scalars().all()
    by_email: dict[str, dict[str, Any]] = {}
    for c in rows:
        em = (c.email or "").lower()
        if not em:
            continue
        by_email[em] = {
            "email": em,
            "full_name": c.full_name,
            "first_name": c.first_name,
            "role_title": c.role_title,
            "contact_type": _enum(c.contact_type),
            "source": _enum(c.source),
            "verification_status": _enum(c.verification_status),
            "linkedin_url": c.linkedin_url,
            "do_not_contact": bool(c.do_not_contact),
        }
    for item in rationale.get("found_contacts") or []:
        em = str(item.get("email") or "").lower()
        if em and em not in by_email:
            by_email[em] = item
    rank = {"verified": 0, "accept_all": 1, "unverified": 2, "invalid": 3}
    people = sorted(
        by_email.values(),
        key=lambda p: (
            bool(p.get("do_not_contact")),
            p.get("contact_type") == "generic_inbox",
            rank.get(str(p.get("verification_status")), 4),
            0 if p.get("full_name") else 1,
        ),
    )
    return people, errors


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
        people_found, enrichment_errors = await _company_people_found(session, job)
    return {
        **_job_row(job, company),
        "jd_text": job.jd_text,
        "min_years_required": job.min_years_required,
        "fit_rationale": job.fit_rationale,
        "people_found": people_found,
        "enrichment_errors": enrichment_errors,
        "draft_preview": (job.fit_rationale or {}).get("draft_preview"),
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
    tasks = _tasks()
    task_id, runner = _dispatch(
        tasks.run_job_pipeline, (job_id,), f"pipeline:start:{job_id}", lambda: tasks._graph_call(job_id, "start")
    )
    return {"job_id": job_id, "task_id": task_id, "runner": runner}


@app.post("/api/jobs/{job_id}/retry", dependencies=[Auth], status_code=202)
async def retry_job_pipeline(job_id: int) -> dict[str, Any]:
    tasks = _tasks()
    task_id, runner = _dispatch(
        tasks.retry_pipeline, (job_id,), f"pipeline:retry:{job_id}", lambda: tasks._graph_call(job_id, "retry")
    )
    return {"job_id": job_id, "task_id": task_id, "runner": runner}


class ManualJobIn(BaseModel):
    company_name: str = Field(min_length=1, max_length=255)
    company_domain: str | None = Field(default=None, max_length=255)
    title: str = Field(min_length=2, max_length=500)
    jd_text: str = Field(min_length=50, max_length=60_000)
    source_url: HttpUrl
    apply_url: HttpUrl | None = None
    location: str | None = Field(default=None, max_length=500)
    remote_type: Literal["remote", "hybrid", "onsite", "unknown"] = "unknown"
    outreach_mode: Literal["direct", "referral"] = "direct"
    force_draft: bool = False
    start_pipeline: bool = True
    capture_id: int | None = None  # the extension's saved page scan, linked to this job
    company_linkedin_url: str | None = Field(default=None, max_length=1000)  # helps find the company website
    hiring_team: list[dict[str, Any]] = Field(default_factory=list, max_length=10)  # people the job page named


@app.post("/api/jobs/manual", dependencies=[Auth], status_code=201)
async def add_manual_job(body: ManualJobIn) -> dict[str, Any]:
    """Add a job you found yourself (e.g. a LinkedIn post you read): pasted text, no scraping."""
    from app.agents.adk_agents.hunter_agent import persist_jobs
    from app.models.entities import RemoteType
    from app.services.ats_connectors import build_job

    from app.people_api import quick_domain
    from app.services.job_text import clean_job_title

    raw_title = body.title.strip()
    title = clean_job_title(raw_title, body.company_name) or raw_title
    domain = (body.company_domain or "").strip().lower().removeprefix("www.") or None
    domain_hints = [h for h in (body.company_linkedin_url,) if h]
    domain_source = "you" if domain else None
    if not domain:
        guess = await quick_domain(
            body.company_name, title=raw_title, jd_text=body.jd_text,
            urls=[str(body.apply_url) if body.apply_url else None, str(body.source_url)], hints=domain_hints,
        )
        if guess is not None:
            domain, domain_source = guess.domain, guess.source
    if domain:
        async with session_scope() as session:  # the company-domain column is unique: reuse, never clash
            taken = await session.scalar(
                select(Company.name).where(Company.domain == domain, func.lower(Company.name) != body.company_name.strip().lower())
            )
        if taken is not None and domain_source != "you":
            domain = None
    extra_rationale = {
        "raw_title": raw_title if raw_title != title else None,
        "domain_hints": domain_hints,
        "hiring_team": [
            {k: str(t.get(k) or "")[:300] for k in ("name", "title", "profile_url")} for t in body.hiring_team if t.get("name")
        ][:5],
        **({"domain_found": {"domain": domain, "source": domain_source}} if domain else {}),
    }
    job = build_job(
        source=JobSource.MANUAL, source_job_id=None, source_url=str(body.source_url), company_name=body.company_name.strip(),
        title=title, jd_text=(f"Posted as: {raw_title}\n\n{body.jd_text}" if raw_title != title else body.jd_text),
        company_domain=domain,
        apply_url=str(body.apply_url) if body.apply_url else None, location=body.location,
        remote_type=RemoteType(body.remote_type),
    )
    async with session_scope() as session:
        new_ids, known = await persist_jobs(session, [job])
        if not new_ids:
            existing = await session.get(
                Job, await session.scalar(select(Job.id).where(Job.dedup_hash == job.dedup_hash))
            )
            if existing is not None:
                patch: dict[str, Any] = {}
                if body.outreach_mode == "referral":
                    patch["outreach_mode"] = "referral"
                if body.force_draft:
                    patch["force_draft"] = True
                # Refresh JD text if the newly scanned version is fuller.
                if len(body.jd_text) > len(existing.jd_text or ""):
                    existing.jd_text = body.jd_text
                patch |= {k: v for k, v in extra_rationale.items() if v}
                if patch:
                    existing.fit_rationale = {**(existing.fit_rationale or {}), **patch}
            target_id = existing.id if existing else None
            created = False
        else:
            created_job = await session.get(Job, new_ids[0])
            if created_job is not None:
                created_job.fit_rationale = {
                    **(created_job.fit_rationale or {}),
                    **{k: v for k, v in extra_rationale.items() if v},
                    "outreach_mode": body.outreach_mode,
                    "force_draft": body.force_draft,
                }
            target_id = new_ids[0]
            created = True
        if body.capture_id and target_id is not None:
            from app.models.entities import PageCapture

            capture = await session.get(PageCapture, body.capture_id)
            if capture is not None:
                capture.job_id = target_id
    if body.start_pipeline and target_id is not None:
        if created or body.force_draft:
            await start_job_pipeline(target_id)
    return {
        "job_id": target_id, "created": created, "outreach_mode": body.outreach_mode, "force_draft": body.force_draft,
        "title": title, "title_raw": raw_title, "company_domain": domain, "domain_source": domain_source,
    }


@app.post("/api/jobs/{job_id}/applied", dependencies=[Auth])
async def mark_job_applied(job_id: int) -> dict[str, Any]:
    """Record that you manually submitted the application form (from the extension or dashboard)."""
    now = datetime.now(timezone.utc)
    async with session_scope() as session:
        job = await session.get(Job, job_id, with_for_update=True)
        if job is None:
            raise HTTPException(404, "job not found")
        job.fit_rationale = {**(job.fit_rationale or {}), "applied_manually": True, "applied_at": now.isoformat()}
        if job.status in (PipelineStatus.DISCOVERED, PipelineStatus.DRAFTED, PipelineStatus.QA_FAILED):
            job.status = PipelineStatus.CLOSED
        pending_contacts = (
            await session.execute(
                select(ApprovalRequest).where(
                    ApprovalRequest.job_id == job_id,
                    ApprovalRequest.status == ApprovalStatus.PENDING,
                    ApprovalRequest.kind == ApprovalKind.SUBMIT_APPLICATION,
                )
            )
        ).scalars().all()
        for approval in pending_contacts:
            approval.status = ApprovalStatus.APPROVED
            approval.decided_at = now
            approval.decided_by = "owner"
            approval.decision_note = "applied_manually"
    await publish_event("pipeline_updated", job_id=job_id, status="applied_manually")
    return {"job_id": job_id, "applied": True, "applied_at": now.isoformat()}


@app.get("/api/jobs/{job_id}/referral", dependencies=[Auth])
async def job_referral(job_id: int) -> dict[str, Any]:
    """Referral & outreach package for a job: drafted email (if ready), contact, approval id, and short DM."""
    from app.agents.adk_agents.outreach_writer_agent import build_short_referral_dm
    from app.agents.langchain_rag import load_profile
    from app.services.ats_connectors import extract_tech_stack

    profile = load_profile()
    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        if row is None:
            raise HTTPException(404, "job not found")
        job, company = row
        drafted = (
            await session.execute(
                select(Outreach)
                .options(selectinload(Outreach.contact))
                .where(Outreach.job_id == job_id)
                .order_by(Outreach.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        pending_approval = (
            await session.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.job_id == job_id, ApprovalRequest.status == ApprovalStatus.PENDING)
                .order_by(ApprovalRequest.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        people_found, enrichment_errors = await _company_people_found(session, job)
    rationale = job.fit_rationale or {}
    draft_preview = rationale.get("draft_preview") if isinstance(rationale.get("draft_preview"), dict) else None
    selected_slugs = (drafted.selected_evidence_slugs if drafted else None) or ((draft_preview or {}).get("evidence_slugs") or [])
    projects = [e for e in profile.evidence_bank if e.slug in selected_slugs] or profile.evidence_bank[:2]
    candidate_stack = set(extract_tech_stack(" ".join(profile.all_skills)))
    matched_stack = [t for t in (job.tech_stack or []) if t in candidate_stack]
    contact_first = (
        drafted.contact.first_name if drafted and drafted.contact else (people_found[0].get("first_name") if people_found else None)
    )
    dm = build_short_referral_dm(
        job_title=job.title,
        company=company.name,
        apply_url=job.apply_url or job.source_url,
        profile=profile,
        project_names=[p.name for p in projects],
        contact_first_name=contact_first,
        matched_stack=matched_stack,
        project_claims={p.name: p.verified_claims[-1] for p in projects if p.verified_claims},
    )
    jev_fit = rationale.get("jev_fit") if isinstance(rationale.get("jev_fit"), dict) else None
    referral_email = (
        {
            "outreach_id": drafted.id,
            "status": _enum(drafted.status),
            "subject": drafted.subject,
            "body": drafted.body,
            "gmail_draft_id": drafted.gmail_draft_id,
            "sent_at": _iso(drafted.sent_at),
        }
        if drafted
        else (
            {
                "outreach_id": None,
                "status": "draft_preview",
                "subject": draft_preview.get("subject", ""),
                "body": draft_preview.get("body", ""),
                "gmail_draft_id": None,
                "sent_at": None,
            }
            if draft_preview
            else None
        )
    )
    return {
        "job_id": job.id,
        "title": job.title,
        "company": company.name,
        "status": _enum(job.status),
        "outreach_mode": "referral" if rationale.get("outreach_mode") == "referral" else "direct",
        "force_draft": bool(rationale.get("force_draft")),
        "fit_tier": _enum(job.fit_tier),
        "fit_probability": job.fit_probability,
        "fit_reason": jev_fit.get("reason") if jev_fit else job.deterministic_reject_reason,
        "has_pipeline": job.langgraph_thread_id is not None,
        "applied_manually": bool(rationale.get("applied_manually")),
        "pending_approval_id": pending_approval.id if pending_approval else None,
        "pending_approval_type": (pending_approval.payload or {}).get("type") if pending_approval else None,
        "contact": (
            {
                "email": drafted.contact.email,
                "full_name": drafted.contact.full_name,
                "first_name": drafted.contact.first_name,
                "role_title": drafted.contact.role_title,
            }
            if drafted and drafted.contact
            else (people_found[0] if people_found else None)
        ),
        "people_found": people_found,
        "enrichment_errors": enrichment_errors,
        "hiring_team": rationale.get("hiring_team") or [],
        "company_id": company.id,
        "company_domain": company.domain,
        "domain_found": rationale.get("domain_found"),
        "referral_email": referral_email,
        "dm_message": dm,
    }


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
    lock_key = f"{REDIS_PREFIX}:decision:{approval_id}"
    used_redis_lock = False
    if not _redis_disabled():
        try:
            if not await get_redis().set(lock_key, "1", nx=True, ex=300):
                raise HTTPException(409, "a decision for this approval is already being processed")
            used_redis_lock = True
        except HTTPException:
            raise
        except Exception:
            log.warning("Redis unavailable for decision lock %s; using in-process lock.", approval_id)
    if not used_redis_lock:
        if approval_id in _local_decision_locks:
            raise HTTPException(409, "a decision for this approval is already being processed")
        _local_decision_locks.add(approval_id)

    async def release_lock() -> None:
        if used_redis_lock:
            with suppress(Exception):
                await get_redis().delete(lock_key)
        else:
            _local_decision_locks.discard(approval_id)

    if approval.payload.get("type") == FOLLOWUP:
        tasks = _tasks()
        try:
            result = await apply_followup_decision(
                approval, decision, store=SqlPipelineStore(), guard=OutboundGuard(), gmail=tasks._gmail(),
                settings=settings, sender_name=tasks._sender_name(),
            )
        except DecisionError as exc:
            await release_lock()
            raise HTTPException(422, str(exc)) from exc
        except Exception:
            await release_lock()
            raise
        return {"approval_id": approval_id, **result}

    if approval.job_id is None:
        await release_lock()
        raise HTTPException(409, "approval is not linked to a job pipeline")
    tasks = _tasks()
    dumped = decision.model_dump(mode="json")

    async def resume_in_process() -> None:
        try:
            await tasks._graph_call(approval.job_id, "resume", dumped)
        finally:
            await release_lock()

    try:
        task_id, runner = _dispatch(
            tasks.resume_pipeline, (approval.job_id, dumped), f"pipeline:resume:{approval.job_id}", resume_in_process
        )
    except Exception:
        await release_lock()
        raise
    await publish_event("approval_submitted", approval_id=approval_id, job_id=approval.job_id)
    response.status_code = status.HTTP_202_ACCEPTED
    return {"approval_id": approval_id, "job_id": approval.job_id, "status": "resuming", "task_id": task_id, "runner": runner}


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


@app.get("/api/criteria", dependencies=[Auth])
async def criteria() -> dict[str, Any]:
    """The search criteria: the last weekly snapshot (with what changed), or the live values before the first one."""
    from app.services.criteria import CRITERIA_KEY, search_criteria

    if not _redis_disabled():
        with suppress(Exception):
            raw = await get_redis().get(CRITERIA_KEY)
            if raw:
                return json.loads(raw)
    return {**search_criteria(), "updated_at": None, "changes": [], "previous_updated_at": None}


@app.post("/api/criteria/refresh", dependencies=[Auth])
async def criteria_refresh() -> dict[str, Any]:
    from app.services.criteria import refresh_criteria, search_criteria

    if not _redis_disabled():
        try:
            snapshot = await refresh_criteria(get_redis())
            await publish_event("criteria_updated", experience_years=snapshot["experience_years"], changes=snapshot["changes"])
            return snapshot
        except Exception:
            log.warning("Redis unavailable for criteria refresh; returning live criteria.")
    return {**search_criteria(), "updated_at": datetime.now(timezone.utc).isoformat(), "changes": [], "previous_updated_at": None}


@app.post("/api/research/run", dependencies=[Auth], status_code=202)
async def run_research() -> dict[str, Any]:
    from app.agents.adk_agents.market_research_agent import run_market_research as run

    tasks = _tasks()
    task_id, runner = _dispatch(tasks.run_market_research, ("manual",), "research:manual", lambda: run(triggered_by="manual"))
    return {"task_id": task_id, "runner": runner}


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


@app.get("/api/hunt/catalog", dependencies=[Auth])
async def hunt_catalog_status() -> dict[str, Any]:
    from app.services.board_catalog import catalog_summary

    return catalog_summary()


class BulkCompaniesIn(BaseModel):
    companies: list[dict[str, str]] = Field(min_length=1, max_length=500)


@app.post("/api/hunt/add-companies", dependencies=[Auth], status_code=202)
async def hunt_add_companies(body: BulkCompaniesIn) -> dict[str, Any]:
    """Probe any real list of companies (up to 500 per call) against public Greenhouse/Lever/Ashby/Workable
    APIs and MERGE verified live boards into data/discovered_boards.json without removing existing sources."""
    from app.services.board_catalog import probe_catalog, slug_guesses_for

    parsed = []
    for item in body.companies:
        name = (item.get("name") or "").strip()
        domain = (item.get("domain") or "").strip().lower().removeprefix("www.")
        if not name:
            continue
        slugs = slug_guesses_for(name, domain)
        if slugs:
            parsed.append((name, domain, slugs))
    if not parsed:
        raise HTTPException(422, "No valid company names provided.")

    async def run_merge() -> None:
        log.info("Probing %d imported companies for live ATS boards (merging)...", len(parsed))
        result = await probe_catalog(settings, companies=parsed, merge=True)
        log.info("Import done: %d total live boards (%d new).", result["total_boards"], result.get("newly_found", 0))
        await publish_event("hunt_catalog_ready", total_boards=result["total_boards"], newly_found=result.get("newly_found", 0))

    task_id = _spawn_background("hunt:add_companies", run_merge())
    return {"task_id": task_id, "submitted": len(parsed), "status": "probing"}


@app.post("/api/hunt/probe-catalog", dependencies=[Auth], status_code=202)
async def hunt_probe_catalog() -> dict[str, Any]:
    """Probe the curated 70+ company catalog against public Greenhouse/Lever/Ashby/Workable APIs
    and save every live board into data/discovered_boards.json (auto-used on every hunt)."""
    from app.services.board_catalog import probe_catalog

    async def run_probe() -> None:
        log.info("Probing curated company catalog for live public ATS boards...")
        result = await probe_catalog(settings)
        log.info("Catalog probe done: %d live boards saved.", result["total_boards"])
        await publish_event("hunt_catalog_ready", total_boards=result["total_boards"])

    task_id = _spawn_background("hunt:probe_catalog", run_probe())
    return {"task_id": task_id, "status": "probing"}


@app.get("/api/hunt/status", dependencies=[Auth])
async def hunt_status_view() -> dict[str, Any]:
    """Live/last hunt progress: sources polled, counts, accepted jobs, rejected jobs with reasons, and errors."""
    from app.services.hunt_status import load_hunt_status

    return await load_hunt_status()


@app.post("/api/hunt/run", dependencies=[Auth], status_code=202)
async def hunt_now() -> dict[str, Any]:
    from app.agents.adk_agents.hunter_agent import run_hunt

    tasks = _tasks()

    async def hunt_local() -> None:
        log.info("Hunt started (in-process)...")
        result = await run_hunt(trigger="manual")
        log.info("Hunt finished (in-process): %d new jobs, %d fetched, %d errors", len(result.new_job_ids), result.fetched_total, len(result.errors))
        await publish_event("hunt_finished", new_jobs=len(result.new_job_ids), errors=len(result.errors))
        chosen = await tasks._start_pending()
        for job_id in chosen:
            try:
                await tasks._graph_call(job_id, "start")
            except Exception:
                log.exception("In-process pipeline failed for job %s", job_id)

    task_id, runner = _dispatch(tasks.hunt_jobs, (), "hunt:manual", hunt_local)
    return {"task_id": task_id, "runner": runner}


@app.post("/api/pipelines/start-pending", dependencies=[Auth], status_code=202)
async def start_pending_now() -> dict[str, Any]:
    tasks = _tasks()

    async def start_local() -> None:
        chosen = await tasks._start_pending()
        log.info("Starting %d pending pipeline(s) in-process...", len(chosen))
        for job_id in chosen:
            try:
                await tasks._graph_call(job_id, "start")
            except Exception:
                log.exception("In-process pipeline failed for job %s", job_id)

    task_id, runner = _dispatch(tasks.start_pending_pipelines, (), "pipelines:pending", start_local)
    return {"task_id": task_id, "runner": runner}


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


class ExtensionEvaluateIn(BaseModel):
    title: str = ""
    company_name: str = ""
    location: str | None = None
    remote_type: Literal["remote", "hybrid", "onsite", "unknown"] = "unknown"
    jd_text: str = ""
    hires_in: str | None = None
    relocation: str | None = None
    visa_sponsorship: str | None = None


@app.post("/api/extension/evaluate", dependencies=[Auth])
async def extension_evaluate(body: ExtensionEvaluateIn) -> dict[str, Any]:
    """Instant, free (zero-LLM) pre-check used by the Chrome extension before saving a job.
    Reuses the exact backend rules so the popup decision always matches the pipeline."""
    from app.agents.langchain_rag import load_profile
    from app.agents.orchestrator_graph import INDIA_LOCATION_TOKENS, UNRELATED_CORE_STACKS
    from app.models.entities import RemoteType
    from app.services.ats_connectors import (
        SENIOR_TITLE,
        extract_tech_stack,
        extract_years_required,
        is_target_role,
        normalize_location,
    )
    from app.services.criteria import remote_region_restriction

    from app.services.job_text import clean_job_title

    profile = load_profile()
    raw_title = body.title.strip()
    title = clean_job_title(raw_title, body.company_name) or raw_title  # the decision uses the real job title
    location = (body.location or "").strip()
    hires_in = (body.hires_in or "").strip()
    jd = body.jd_text or ""
    remote = RemoteType(body.remote_type)
    combined_loc = hires_in or location

    reasons: list[str] = []
    warnings: list[str] = []

    if not title:
        reasons.append("Missing job title — re-scan or type the title.")
    elif not is_target_role(title, exclude_senior=settings.exclude_senior_titles):
        if settings.exclude_senior_titles and SENIOR_TITLE.search(title):
            reasons.append(f"Senior/Lead title ('{title}') — excluded (your limit: {settings.required_years_limit} yrs).")
        else:
            reasons.append(f"Title '{title}' is outside your target roles (AI/ML, Full Stack, Backend, Frontend).")

    years = extract_years_required(f"{raw_title}\n{jd}" if raw_title != title else jd)
    limit = settings.required_years_limit
    if years.min_years is not None:
        if not years.preferred_only and years.min_years > limit:
            reasons.append(f"Asks for {years.min_years}+ years experience (your limit: {limit}).")
        elif years.preferred_only and years.min_years > limit + 2:
            warnings.append(f"Prefers {years.min_years}+ years experience (your limit: {limit}).")

    job_stack = list(extract_tech_stack(f"{title}\n{jd}"))
    candidate_stack = set(extract_tech_stack(" ".join(profile.all_skills)))
    matched_skills = [t for t in job_stack if t in candidate_stack]
    unrelated = sorted(set(job_stack) & UNRELATED_CORE_STACKS)
    if unrelated and not matched_skills:
        reasons.append(f"Core stack {unrelated} has no overlap with your stack.")

    restriction = None
    if remote in (RemoteType.REMOTE, RemoteType.UNKNOWN):
        restriction = remote_region_restriction(combined_loc, title)
        if restriction:
            reasons.append(f"Remote restricted to {restriction} (not open to India).")
    elif location:
        norm_loc = normalize_location(location, remote).lower()
        if norm_loc not in ("", "unknown") and not any(tok in norm_loc for tok in INDIA_LOCATION_TOKENS):
            reasons.append(f"{remote.value.title()} role in '{location}' (outside India).")

    if body.visa_sponsorship and re.search(r"not available|no sponsorship|cannot sponsor", body.visa_sponsorship, re.I):
        warnings.append("Visa sponsorship: Not available")
    if body.relocation and re.search(r"not allowed|no relocation", body.relocation, re.I):
        warnings.append("Relocation: Not allowed")

    if not body.company_name.strip():
        warnings.append("Company name missing — fill it in before saving.")
    if len(jd.strip()) < 50:
        warnings.append("Job description looks very short (< 50 chars).")

    if reasons:
        verdict = "SKIP"
    elif warnings:
        verdict = "REVIEW"
    else:
        verdict = "APPLY"

    return {
        "verdict": verdict,
        "title": title,
        "title_raw": raw_title,
        "passed": not reasons,
        "reasons": reasons,
        "warnings": warnings,
        "matched_skills": matched_skills,
        "tech_stack": job_stack,
        "min_years_required": years.min_years,
        "years_evidence": years.evidence,
        "required_years_limit": limit,
        "experience_years": settings.experience_years,
        "remote_restriction": restriction,
    }


@app.get("/api/extension/autofill/{job_id}", dependencies=[Auth])
async def extension_autofill(job_id: int) -> dict[str, Any]:
    """Data for the Chrome extension to FILL an application form. It never submits; the human reviews and clicks."""
    from app.agents.adk_agents.outreach_writer_agent import build_short_referral_dm
    from app.agents.langchain_rag import load_profile
    from app.services.ats_connectors import extract_tech_stack

    profile = load_profile()
    ident = profile.identity
    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        if row is None:
            raise HTTPException(404, "job not found")
        job, company = row
        drafted = await session.scalar(
            select(Outreach)
            .options(selectinload(Outreach.contact))
            .where(Outreach.job_id == job_id)
            .order_by(Outreach.created_at.desc())
            .limit(1)
        )
    first, _, last = (ident.full_name or "").partition(" ")
    projects = [e for e in profile.evidence_bank if e.slug in ((drafted.selected_evidence_slugs if drafted else None) or [])]
    projects = projects or profile.evidence_bank[:2]
    candidate_stack = set(extract_tech_stack(" ".join(profile.all_skills)))
    matched_stack = [t for t in (job.tech_stack or []) if t in candidate_stack]
    dm_message = build_short_referral_dm(
        job_title=job.title,
        company=company.name,
        apply_url=job.apply_url or job.source_url,
        profile=profile,
        project_names=[p.name for p in projects],
        contact_first_name=drafted.contact.first_name if drafted and drafted.contact else None,
        matched_stack=matched_stack,
    )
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
        "outreach_mode": "referral" if (job.fit_rationale or {}).get("outreach_mode") == "referral" else "direct",
        "dm_message": dm_message,
        "referral_email": (
            {"subject": drafted.subject, "body": drafted.body, "status": _enum(drafted.status)}
            if drafted
            else None
        ),
        "policy": {"auto_submit": False, "note": "Review every field. The extension fills; you submit."},
    }


# --------------------------------------------------------------------------------------------------
# Job-alert emails (LinkedIn / Naukri / Wellfound alerts in your own inbox -> jobs)
# --------------------------------------------------------------------------------------------------


@app.get("/api/alerts/status", dependencies=[Auth])
async def alerts_status() -> dict[str, Any]:
    from app.services.job_alerts import LAST_RUN_KEY, gmail_query

    last = None
    with suppress(Exception):
        raw = await get_redis().get(LAST_RUN_KEY)
        last = json.loads(raw) if raw else None
    return {
        "enabled": settings.job_alerts_enabled,
        "gmail_connected": settings.gmail_token_path.exists(),
        "senders": settings.job_alert_senders,
        "query": gmail_query(settings),
        "last_run": last,
    }


@app.post("/api/alerts/sync", dependencies=[Auth], status_code=202)
async def alerts_sync() -> dict[str, Any]:
    if not settings.gmail_token_path.exists():
        raise HTTPException(409, "Connect Gmail first: run scripts/gmail_authorize.py (see SETUP.md).")
    from app.services.job_alerts import sync_job_alerts as sync_alerts

    tasks = _tasks()

    async def sync_local() -> None:
        log.info("Syncing Gmail job alerts (in-process)...")
        redis_arg = None if _redis_disabled() else get_redis()
        stats = await sync_alerts(redis=redis_arg)
        log.info("Job alerts finished: %s new jobs from %s emails", stats.get("new_jobs", 0), stats.get("emails", 0))
        await publish_event("hunt_alerts_synced", new_jobs=stats.get("new_jobs", 0), emails=stats.get("emails", 0))
        if stats.get("new_jobs"):
            chosen = await tasks._start_pending()
            for job_id in chosen:
                try:
                    await tasks._graph_call(job_id, "start")
                except Exception:
                    log.exception("In-process pipeline failed for alert job %s", job_id)

    task_id, runner = _dispatch(tasks.sync_job_alerts, (), "alerts:sync", sync_local)
    return {"task_id": task_id, "runner": runner}


# Assisted applications (Apply page + Chrome extension). See app/apply_api.py.
from app.apply_api import router as apply_router  # noqa: E402

app.include_router(apply_router, dependencies=[Auth])

# LinkedIn outreach assistant (drafts + reminders; you send). See app/linkedin_api.py.
from app.linkedin_api import router as linkedin_router  # noqa: E402

app.include_router(linkedin_router, dependencies=[Auth])

# AI scout: Claude Code / Codex / Gemini CLI search through the JobPilot connector. See app/scout_api.py.
from app.scout_api import router as scout_router  # noqa: E402

app.include_router(scout_router, dependencies=[Auth])

# People & pages: extension page captures, people/emails found, find-people-now, send readiness. See app/people_api.py.
from app.people_api import router as people_router  # noqa: E402

app.include_router(people_router, dependencies=[Auth])

from app.resume_api import router as resume_router  # noqa: E402

# Profile, resume upload, keyword match, per-job tailored resumes (nothing is sent).
app.include_router(resume_router, dependencies=[Auth])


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

    async def serve_local() -> None:
        queue = subscribe_local()

        async def forward_local() -> None:
            while True:
                data = await queue.get()
                await websocket.send_text(data)

        async def drain_local() -> None:
            while True:
                await websocket.receive_text()

        tasks = [asyncio.create_task(forward_local()), asyncio.create_task(drain_local())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            for t in tasks:
                t.cancel()
            unsubscribe_local(queue)

    if _redis_disabled():
        await serve_local()
        return

    pubsub = get_redis().pubsub()
    try:
        await pubsub.subscribe(CHANNEL)
    except Exception:
        with suppress(Exception):
            await pubsub.aclose()
        await serve_local()
        return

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
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        for t in tasks:
            t.cancel()
        with suppress(Exception):
            await pubsub.unsubscribe(CHANNEL)
            await pubsub.aclose()
