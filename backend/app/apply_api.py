"""Assisted applications: JobPilot decides fit, opens the form in YOUR browser, fills it; YOU click Submit.

Routes (all behind the API token, mounted by app.main):

  GET  /api/applications                 jobs worth applying to, with the fit verdict and application state
  POST /api/applications/{job_id}/open   record that you opened it; returns the URL to open
  POST /api/applications/{job_id}/status mark submitted / skipped / back to ready (manual override)

  GET  /api/extension/match?url=         what the extension needs on an application page
  GET  /api/extension/profile            the standard form fields (name, email, phone, links ...)
  GET  /api/extension/resume             your resume PDF, for the file input
  POST /api/extension/fit-check          fit verdict for a page that is not in JobPilot yet (nothing saved)
  POST /api/extension/import             save that page as a job so it can be tracked
  POST /api/extension/answers            drafted answers to the form's custom questions
  POST /api/extension/filled             the extension finished filling; what is left for you
  POST /api/extension/applied            you clicked Submit (the extension saw it) or confirmed it

Safety, enforced here and in the extension:
  - Only company ATS pages (Greenhouse, Lever, Ashby, Workable). LinkedIn / Indeed / Naukri and other boards
    that forbid automation are refused.
  - Nothing here or in the extension submits a form. `applied` only RECORDS a submission the human made.
  - Sensitive questions (EEO, salary, visa, notice period, consent) are never answered by a model.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import session_scope
from app.core.events import publish_event
from app.models.entities import (
    Application,
    ApplicationStatus,
    Company,
    FitTier,
    Job,
    JobSource,
    PipelineStatus,
)
from app.services import apply_targets

log = logging.getLogger("jobpilot.apply")

router = APIRouter()

OPEN_HASH = "#jobpilot="


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _enum(value: Any) -> Any:
    return getattr(value, "value", value)


# --------------------------------------------------------------------------------------------------
# Fit verdict: "can I get this job?"
# --------------------------------------------------------------------------------------------------


def fit_verdict(job: Job) -> dict[str, Any]:
    """Plain-language verdict from what the pipeline already decided about this job."""
    p = job.fit_probability
    reason = None
    if job.deterministic_pass is False or job.status is PipelineStatus.REJECTED:
        label, tone = "Not a fit", "bad"
        reason = job.deterministic_reject_reason or (job.fit_rationale or {}).get("reason")
    elif job.fit_tier is FitTier.TIER_1_MUST_APPLY:
        label, tone = "Strong match: apply", "good"
    elif job.fit_tier is FitTier.TIER_2_BACKUP:
        label, tone = "Good backup", "info"
    elif job.fit_tier is FitTier.REJECT:
        label, tone = "Not a fit", "bad"
        reason = (job.fit_rationale or {}).get("reason")
    elif job.deterministic_pass:
        label, tone = "Passed filters, AI review pending", "warn"
    else:
        label, tone = "Not reviewed yet", "neutral"
    return {
        "label": label,
        "tone": tone,
        "tier": _enum(job.fit_tier),
        "probability": p,
        "reason": reason,
        "worth_applying": tone in ("good", "info", "warn"),
    }


def _open_url(job: Job) -> str:
    url = job.apply_url or job.source_url
    if apply_targets.is_supported(url):
        url = apply_targets.application_url(url)
    return url


def _app_row(job: Job, company: Company, app: Application | None) -> dict[str, Any]:
    url = _open_url(job)
    supported = apply_targets.is_supported(url)
    return {
        "job_id": job.id,
        "title": job.title,
        "company": company.name,
        "location": job.location,
        "remote_type": _enum(job.remote_type),
        "source": _enum(job.source),
        "tech_stack": job.tech_stack,
        "posted_at": _iso(job.posted_at),
        "fit": fit_verdict(job),
        "open_url": url + (f"{OPEN_HASH}{job.id}" if supported else ""),
        "can_autofill": supported,
        "ats": _enum(apply_targets.SUPPORTED_HOSTS.get(apply_targets.host_of(url))),
        "application": (
            {
                "status": _enum(app.status),
                "opened_at": _iso(app.opened_at),
                "filled_at": _iso(app.filled_at),
                "submitted_at": _iso(app.submitted_at),
                "left_for_user": app.left_for_user,
                "skipped_reason": app.skipped_reason,
            }
            if app
            else None
        ),
    }


async def _job_or_404(session: AsyncSession, job_id: int) -> tuple[Job, Company]:
    row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
    if row is None:
        raise HTTPException(404, "job not found")
    return row[0], row[1]


async def _application(session: AsyncSession, job_id: int, *, create: bool = True) -> Application | None:
    app = await session.scalar(select(Application).where(Application.job_id == job_id))
    if app is None and create:
        app = Application(job_id=job_id, status=ApplicationStatus.READY, answers=[], filled_fields=[], left_for_user=[])
        session.add(app)
        await session.flush()
    return app


def _advance(app: Application, status: ApplicationStatus) -> None:
    """Move forward only: re-opening or re-filling the page never undoes a submission."""
    order = [ApplicationStatus.READY, ApplicationStatus.OPENED, ApplicationStatus.FILLED, ApplicationStatus.SUBMITTED]
    if app.status is ApplicationStatus.SUBMITTED:
        return
    if app.status is ApplicationStatus.SKIPPED or order.index(status) > order.index(app.status):
        app.status = status


# --------------------------------------------------------------------------------------------------
# Dashboard: Apply list
# --------------------------------------------------------------------------------------------------


@router.get("/api/applications")
async def list_applications(
    view: Literal["todo", "applied", "skipped", "all"] = "todo",
    include_unreviewed: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    tier_rank = case(
        (Job.fit_tier == FitTier.TIER_1_MUST_APPLY, 0),
        (Job.fit_tier == FitTier.TIER_2_BACKUP, 1),
        (Job.deterministic_pass.is_(True), 2),
        else_=3,
    )
    stmt = (
        select(Job, Company, Application)
        .join(Company, Company.id == Job.company_id)
        .outerjoin(Application, Application.job_id == Job.id)
        .where(Job.is_active.is_(True))
    )
    if view == "todo":
        stmt = stmt.where(
            or_(Application.id.is_(None), Application.status.in_(
                [ApplicationStatus.READY, ApplicationStatus.OPENED, ApplicationStatus.FILLED]
            )),
            Job.status != PipelineStatus.REJECTED,
            or_(Job.fit_tier.is_(None), Job.fit_tier != FitTier.REJECT),
        )
        if include_unreviewed:
            stmt = stmt.where(or_(Job.deterministic_pass.is_(None), Job.deterministic_pass.is_(True)))
        else:
            stmt = stmt.where(
                or_(
                    Job.fit_tier.in_([FitTier.TIER_1_MUST_APPLY, FitTier.TIER_2_BACKUP]),
                    Job.deterministic_pass.is_(True),
                    Application.id.is_not(None),
                )
            )
    elif view == "applied":
        stmt = stmt.where(Application.status == ApplicationStatus.SUBMITTED)
    elif view == "skipped":
        stmt = stmt.where(Application.status == ApplicationStatus.SKIPPED)
    else:
        stmt = stmt.where(Application.id.is_not(None))

    stmt = stmt.order_by(
        tier_rank,
        Job.fit_probability.desc().nulls_last(),
        Application.submitted_at.desc().nulls_last(),
        Job.posted_at.desc().nulls_last(),
        Job.id.desc(),
    ).limit(limit)

    async with session_scope() as session:
        rows = (await session.execute(stmt)).all()
        counts = dict(
            (await session.execute(select(Application.status, func.count()).group_by(Application.status))).all()
        )
    return {
        "items": [_app_row(job, company, app) for job, company, app in rows],
        "counts": {_enum(k): v for k, v in counts.items()},
        "supported_sites": sorted(apply_targets.SUPPORTED_HOSTS),
        "resume_available": settings.resume_path.is_file(),
    }


@router.post("/api/applications/{job_id}/open")
async def open_application(job_id: int) -> dict[str, Any]:
    async with session_scope() as session:
        job, company = await _job_or_404(session, job_id)
        app = await _application(session, job_id)
        _advance(app, ApplicationStatus.OPENED)
        app.opened_at = app.opened_at or _now()
        row = _app_row(job, company, app)
    await publish_event("application_updated", job_id=job_id, status=row["application"]["status"])
    return row


class StatusIn(BaseModel):
    status: Literal["submitted", "skipped", "ready"]
    reason: str | None = Field(default=None, max_length=255)


@router.post("/api/applications/{job_id}/status")
async def set_application_status(job_id: int, body: StatusIn) -> dict[str, Any]:
    async with session_scope() as session:
        job, company = await _job_or_404(session, job_id)
        app = await _application(session, job_id)
        app.status = ApplicationStatus(body.status)
        if app.status is ApplicationStatus.SUBMITTED:
            app.submitted_at = app.submitted_at or _now()
        elif app.status is ApplicationStatus.SKIPPED:
            app.skipped_reason = body.reason
        else:
            app.submitted_at = None
            app.skipped_reason = None
        row = _app_row(job, company, app)
    await publish_event("application_updated", job_id=job_id, status=body.status)
    return row


# --------------------------------------------------------------------------------------------------
# Extension
# --------------------------------------------------------------------------------------------------


def profile_fields() -> dict[str, Any]:
    from app.agents.langchain_rag import load_profile

    profile = load_profile()
    ident = profile.identity
    first, _, last = (ident.full_name or "").partition(" ")
    resume = settings.resume_path
    return {
        "first_name": ident.first_name or first,
        "last_name": last,
        "full_name": ident.full_name,
        "email": ident.email,
        "phone": ident.phone,
        "linkedin": ident.linkedin_url,
        "github": ident.github_url,
        "website": ident.portfolio_url,
        "location": str(profile.location.get("current") or ""),
        "years_experience": str(profile.years_experience),
        "current_title": profile.headline,
        "resume_available": resume.is_file(),
        "resume_filename": resume.name if resume.is_file() else None,
    }


def _refuse_blocked(url: str) -> None:
    if apply_targets.is_blocked(url):
        raise HTTPException(
            403,
            "JobPilot does not fill forms on this site: its terms forbid automation and it can get your account "
            "banned. Open the company's own careers / application page instead.",
        )


async def _match_job(session: AsyncSession, url: str) -> tuple[Job, Company] | None:
    ref = apply_targets.parse_ats_url(url)
    if ref is not None:
        row = (
            await session.execute(
                select(Job, Company)
                .join(Company)
                .where(
                    or_(
                        (Job.source == ref.source) & (Job.source_job_id == ref.job_id),
                        (Job.source == JobSource.MANUAL) & (Job.source_job_id == ref.manual_key),
                    )
                )
                .limit(1)
            )
        ).first()
        if row:
            return row[0], row[1]
    canon = apply_targets.canonical_url(url)
    if not canon:
        return None
    row = (
        await session.execute(
            select(Job, Company)
            .join(Company)
            .where(or_(func.lower(Job.apply_url).like(f"{canon}%"), func.lower(Job.source_url).like(f"{canon}%")))
            .order_by(Job.id.desc())
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row else None


@router.get("/api/extension/match")
async def extension_match(url: str = Query(min_length=8, max_length=2000), job_id: int | None = None) -> dict[str, Any]:
    supported = apply_targets.is_supported(url)
    blocked = apply_targets.is_blocked(url)
    result: dict[str, Any] = {
        "supported": supported,
        "blocked": blocked,
        "job": None,
        "policy": {"auto_submit": False, "note": "JobPilot fills; you review every field and click Submit."},
    }
    if blocked or not supported:
        return result
    async with session_scope() as session:
        matched = await _job_or_404(session, job_id) if job_id else await _match_job(session, url)
        if matched:
            job, company = matched
            app = await _application(session, job.id, create=False)
            result["job"] = _app_row(job, company, app)
    result["fields"] = profile_fields()
    return result


@router.get("/api/extension/profile")
async def extension_profile() -> dict[str, Any]:
    return profile_fields()


@router.get("/api/extension/resume")
async def extension_resume(job_id: int | None = None) -> Response:
    """The resume to attach: the tailored one for this job if you made one, else your base PDF."""
    if job_id is not None:
        from app.resume_api import tailored_pdf

        made = await tailored_pdf(job_id)
        if made is not None:
            data, name = made
            return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{name}"'})
    path = settings.resume_path
    if not path.is_file():
        raise HTTPException(404, f"no resume at {path.name}; put your PDF at RESUME_PATH (default data/resume.pdf)")
    media = "application/pdf" if path.suffix.lower() == ".pdf" else "application/octet-stream"
    return FileResponse(path, media_type=media, filename=path.name)


class PageJob(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    title: str = Field(min_length=2, max_length=500)
    company: str = Field(min_length=1, max_length=255)
    location: str | None = Field(default=None, max_length=500)
    description: str = Field(default="", max_length=60000)


def _normalized_page_job(page: PageJob):  # -> NormalizedJob
    from app.models.entities import ATSType
    from app.services.ats_connectors import build_job, detect_remote_type

    ref = apply_targets.parse_ats_url(page.url)
    return build_job(
        source=JobSource.MANUAL,
        source_job_id=ref.manual_key if ref else apply_targets.canonical_url(page.url),
        source_url=apply_targets.canonical_url(page.url) if ref else page.url,
        apply_url=apply_targets.application_url(page.url),
        company_name=page.company.strip(),
        title=page.title.strip(),
        jd_text=page.description or page.title,
        ats_type=ref.ats if ref else ATSType.OTHER,
        board_token=ref.board if ref else None,
        location=page.location,
        remote_type=detect_remote_type(page.location, page.title),
    )


def _brief_of(nj: Any, job_id: int = 0):  # -> JobBrief
    from app.models.schemas import JobBrief

    return JobBrief(
        job_id=job_id,
        company_id=0,
        company=nj.company_name,
        title=nj.title,
        normalized_title=nj.normalized_title,
        location=nj.location,
        normalized_location=nj.normalized_location,
        remote_type=nj.remote_type,
        min_years_required=nj.years.min_years,
        max_years_required=nj.years.max_years,
        years_preferred_only=nj.years.preferred_only,
        tech_stack=list(nj.tech_stack),
        jd_text=nj.jd_text,
        source_url=nj.source_url,
        apply_url=nj.apply_url,
    )


class FitCheckIn(PageJob):
    deep: bool = Field(default=False, description="Also ask the AI fit gate (one LLM call); otherwise rules only")


@router.post("/api/extension/fit-check")
async def extension_fit_check(body: FitCheckIn) -> dict[str, Any]:
    """Would JobPilot apply to this? Rules first (free); `deep` adds the Jev tech-fit gate. Nothing is saved."""
    from app.agents.langchain_rag import load_profile
    from app.agents.orchestrator_graph import deterministic_fit

    _refuse_blocked(body.url)
    nj = _normalized_page_job(body)
    profile = load_profile()
    passed, reason = deterministic_fit(_brief_of(nj), profile, settings)
    out: dict[str, Any] = {
        "rules": {"passed": passed, "reason": reason},
        "years_required": nj.years.min_years,
        "tech_stack": list(nj.tech_stack),
        "ai": None,
    }
    if passed and body.deep:
        from app.agents.jev_gates import tech_fit_gate
        from app.services.jev_service import get_jev_service

        decision = await tech_fit_gate(get_jev_service(), _brief_of(nj), profile)
        out["ai"] = {
            "passed": decision.passed,
            "tier": _enum(decision.tier),
            "probability": decision.match_probability,
            "needs_review": decision.escalate,
            "reason": decision.reason,
        }
    if not passed:
        verdict = {"label": "Not a fit", "tone": "bad", "reason": reason, "worth_applying": False}
    elif out["ai"] and out["ai"]["passed"] is False:
        verdict = {"label": "Not a fit", "tone": "bad", "reason": out["ai"]["reason"], "worth_applying": False}
    elif out["ai"] and out["ai"]["tier"] == FitTier.TIER_1_MUST_APPLY.value and out["ai"]["passed"]:
        verdict = {"label": "Strong match: apply", "tone": "good", "reason": None, "worth_applying": True}
    elif out["ai"] and out["ai"]["passed"]:
        verdict = {"label": "Good backup", "tone": "info", "reason": None, "worth_applying": True}
    else:
        verdict = {"label": "Passes your rules", "tone": "warn", "reason": out["ai"] and out["ai"]["reason"],
                   "worth_applying": True}
    out["fit"] = verdict
    return out


@router.post("/api/extension/import")
async def extension_import(body: PageJob) -> dict[str, Any]:
    """Save an application page you found yourself as a job, so JobPilot can track the application."""
    from app.agents.adk_agents.hunter_agent import persist_jobs
    from app.agents.langchain_rag import load_profile
    from app.agents.orchestrator_graph import deterministic_fit

    _refuse_blocked(body.url)
    if not apply_targets.is_supported(body.url):
        raise HTTPException(400, "only Greenhouse, Lever, Ashby and Workable application pages can be imported")
    nj = _normalized_page_job(body)
    async with session_scope() as session:
        existing = await _match_job(session, body.url)
        if existing is None:
            new_ids, _ = await persist_jobs(session, [nj])
            job_id = new_ids[0] if new_ids else await session.scalar(select(Job.id).where(Job.dedup_hash == nj.dedup_hash))
            if job_id is None:
                raise HTTPException(409, "could not save this job")
            job, company = await _job_or_404(session, job_id)
            if new_ids:
                passed, reason = deterministic_fit(_brief_of(nj, job.id), load_profile(), settings)
                job.deterministic_pass = passed
                job.deterministic_reject_reason = reason
                if not passed:
                    # Recorded for tracking, but the outreach pipeline will not pick it up.
                    job.status = PipelineStatus.REJECTED
        else:
            job, company = existing
        app = await _application(session, job.id)
        _advance(app, ApplicationStatus.OPENED)
        app.opened_at = app.opened_at or _now()
        app.page_url = body.url
        row = _app_row(job, company, app)
    await publish_event("application_updated", job_id=row["job_id"], status=row["application"]["status"])
    return row


class QuestionIn(BaseModel):
    id: str = Field(max_length=200)
    label: str = Field(max_length=1000)
    kind: Literal["text", "textarea", "select", "radio", "checkbox", "number", "other"] = "text"
    options: list[str] = Field(default_factory=list, max_length=200)
    required: bool = False
    max_length: int | None = Field(default=None, ge=1, le=20000)


class AnswersIn(BaseModel):
    job_id: int | None = None
    page: PageJob | None = None
    questions: list[QuestionIn] = Field(min_length=1, max_length=40)


@router.post("/api/extension/answers")
async def extension_answers(body: AnswersIn) -> dict[str, Any]:
    from app.agents.adk_agents.application_agent import ApplicationAssistant, FormQuestion
    from app.agents.langchain_rag import load_profile

    if body.job_id is None and body.page is None:
        raise HTTPException(422, "send job_id or page")
    if body.page is not None:
        _refuse_blocked(body.page.url)
    if body.job_id is not None:
        async with session_scope() as session:
            job, company = await _job_or_404(session, body.job_id)
            job_ctx = {"title": job.title, "company": company.name, "location": job.location,
                       "description": job.jd_text}
    else:
        assert body.page is not None
        job_ctx = {"title": body.page.title, "company": body.page.company, "location": body.page.location,
                   "description": body.page.description}

    result = await ApplicationAssistant(settings).answer(
        [FormQuestion(**q.model_dump()) for q in body.questions], profile=load_profile(), job=job_ctx
    )
    if body.job_id is not None:
        async with session_scope() as session:
            app = await _application(session, body.job_id)
            app.answers = [a.model_dump() for a in result.answers]
            app.model_version = result.model_version
    return {**result.model_dump(), "policy": {"auto_submit": False}}


class FilledIn(BaseModel):
    job_id: int
    page_url: str | None = Field(default=None, max_length=2000)
    filled_fields: list[str] = Field(default_factory=list, max_length=200)
    left_for_user: list[str] = Field(default_factory=list, max_length=200)


@router.post("/api/extension/filled")
async def extension_filled(body: FilledIn) -> dict[str, Any]:
    async with session_scope() as session:
        job, company = await _job_or_404(session, body.job_id)
        app = await _application(session, body.job_id)
        _advance(app, ApplicationStatus.FILLED)
        app.filled_at = _now()
        app.opened_at = app.opened_at or app.filled_at
        app.page_url = body.page_url or app.page_url
        app.filled_fields = [f[:200] for f in body.filled_fields]
        app.left_for_user = [f[:200] for f in body.left_for_user]
        row = _app_row(job, company, app)
    await publish_event("application_updated", job_id=body.job_id, status=row["application"]["status"])
    return row


class AppliedIn(BaseModel):
    job_id: int
    page_url: str | None = Field(default=None, max_length=2000)


@router.post("/api/extension/applied")
async def extension_applied(body: AppliedIn) -> dict[str, Any]:
    """Record a submission the HUMAN made. This endpoint cannot submit anything."""
    async with session_scope() as session:
        job, company = await _job_or_404(session, body.job_id)
        app = await _application(session, body.job_id)
        app.status = ApplicationStatus.SUBMITTED
        app.submitted_at = app.submitted_at or _now()
        app.page_url = body.page_url or app.page_url
        row = _app_row(job, company, app)
    await publish_event("application_updated", job_id=body.job_id, status="submitted")
    return row


class AnswerKitIn(BaseModel):
    """A question you paste into the extension popup (e.g. from a LinkedIn Easy Apply or Naukri form you
    are filling yourself). Nothing reads or touches that site: you copy the answer back."""

    question: str = Field(min_length=3, max_length=1000)
    kind: Literal["text", "textarea"] = "textarea"
    job_id: int | None = None
    title: str | None = Field(default=None, max_length=500)
    company: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=20000)


@router.post("/api/extension/answer-kit")
async def extension_answer_kit(body: AnswerKitIn) -> dict[str, Any]:
    from app.agents.adk_agents.application_agent import ApplicationAssistant, FormQuestion
    from app.agents.langchain_rag import load_profile

    job_ctx: dict[str, Any] = {"title": body.title, "company": body.company, "description": body.description or ""}
    if body.job_id is not None:
        async with session_scope() as session:
            job, company = await _job_or_404(session, body.job_id)
            job_ctx = {"title": job.title, "company": company.name, "location": job.location, "description": job.jd_text}
    result = await ApplicationAssistant(settings).answer(
        [FormQuestion(id="q", label=body.question, kind=body.kind)], profile=load_profile(), job=job_ctx
    )
    return {**result.answers[0].model_dump(), "model_version": result.model_version}
