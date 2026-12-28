"""Draft the referral email the moment you apply to a job.

When you apply (dashboard "Open & fill", extension "Autofill form", or "Mark as applied"), JobPilot:
  1. drafts a referral email built around your projects (shown in the extension, the Apply page and the
     job page as soon as it's ready; ~10-30 s), and
  2. starts the job's pipeline in referral mode if it hasn't run, so people at the company are looked up and
     a "Send email" card reaches your Queue.

Nothing is sent here. Sending still needs your approval in the Queue, and the daily cap still applies.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select

from app.core.database import session_scope
from app.models.entities import Job, Outreach

log = logging.getLogger(__name__)

_RUNNING: set[asyncio.Task[Any]] = set()  # keep references so background drafts aren't garbage-collected


def template_referral(job: Any, projects: list[Any], profile: Any) -> dict[str, str]:
    """No-AI referral email: projects first, verified results only."""
    lines = []
    for p in projects[:2]:
        claims = "; ".join(p.verified_claims[:2]) if p.verified_claims else p.summary
        stack = ", ".join(p.tech_stack[:4])
        lines.append(f"- {p.name}{f' ({stack})' if stack else ''}: {claims}.")
    body = (
        f"Hi there,\n\nI just applied for the {job.title} role at {job.company}. A few things I've built that map to it:\n\n"
        + "\n".join(lines)
        + f"\n\nWould you be open to referring me for the {job.title} role, or pointing me to the right person on the team?"
    )
    from app.agents.adk_agents.outreach_writer_agent import full_body

    return {"subject": f"Referral for {job.title}"[:80], "body": full_body(body, profile)}


async def draft_referral_preview(job_id: int) -> dict[str, Any] | None:
    """Write the referral email for a job (no recipient yet) and store it as the job's draft preview."""
    from app.agents.adk_agents.outreach_writer_agent import OutreachWriter, full_body
    from app.agents.langchain_rag import EvidenceRAG, load_profile
    from app.services.pipeline_store import SqlPipelineStore

    store = SqlPipelineStore()
    job = await store.load_job(job_id)
    if job is None:
        return None
    job = job.model_copy(update={"outreach_mode": "referral"})
    profile = load_profile()
    rag = EvidenceRAG()
    try:
        problems, projects = await rag.select_projects(job)
    except Exception as exc:  # noqa: BLE001 - JD extraction needs an LLM; fall back to keyword choice
        log.warning("Referral draft for job %s: project selection without AI (%s)", job_id, exc)
        problems, projects = None, []
    if not projects:
        from app.models.schemas import SelectedProject

        projects = [SelectedProject(slug=e.slug, name=e.name, summary=e.summary, tech_stack=e.tech_stack,
                                    verified_claims=e.verified_claims, relevance=0.0) for e in profile.evidence_bank[:2]]
    preview: dict[str, Any]
    try:
        writer = OutreachWriter()
        request = writer.build_request(job=job, contact={}, projects=projects, profile=profile, jd_problems=problems,
                                       outreach_mode="referral")
        run = await writer.draft(request)
        preview = {"subject": run.output.subject, "body": full_body(run.output.body, profile),
                   "evidence_slugs": list(run.output.evidence_slugs or [p.slug for p in projects]),
                   "model_version": run.model_version}
    except Exception as exc:  # noqa: BLE001 - never leave you without a draft
        log.warning("Referral draft for job %s fell back to the template: %s", job_id, exc)
        preview = {**template_referral(job, projects, profile), "evidence_slugs": [p.slug for p in projects],
                   "model_version": "template"}
    preview |= {"status": "draft_preview", "drafted_at": datetime.now(timezone.utc).isoformat(), "reason": "applied"}
    await store.record_draft_preview(job_id, preview)
    return preview


async def _set_flag(job_id: int, **values: Any) -> None:
    async with session_scope() as session:
        job = await session.get(Job, job_id, with_for_update=True)
        if job is not None:
            job.fit_rationale = {**(job.fit_rationale or {}), **values}


async def _run(job_id: int, start_pipeline: bool) -> None:
    try:
        await draft_referral_preview(job_id)
    except Exception:  # noqa: BLE001
        log.exception("Referral draft for job %s failed", job_id)
    finally:
        await _set_flag(job_id, referral_drafting=None)
    if start_pipeline:
        try:
            from app.main import start_job_pipeline

            await start_job_pipeline(job_id)
        except Exception:  # noqa: BLE001
            log.exception("Could not start the pipeline for job %s", job_id)


async def ensure_referral_draft(job_id: int, *, start_pipeline: bool = True) -> str:
    """Start drafting the referral email for a job you're applying to, in the background.

    Returns "exists" (an email or preview is already there), "drafting" (already in progress) or "started".
    """
    async with session_scope() as session:
        job = await session.get(Job, job_id, with_for_update=True)
        if job is None:
            return "missing"
        rationale = dict(job.fit_rationale or {})
        has_email = bool(await session.scalar(select(func.count()).select_from(Outreach).where(Outreach.job_id == job_id)))
        if has_email or isinstance(rationale.get("draft_preview"), dict):
            if rationale.get("outreach_mode") != "referral" and not has_email:
                job.fit_rationale = {**rationale, "outreach_mode": "referral"}
            return "exists"
        started = rationale.get("referral_drafting")
        if isinstance(started, str):
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(started)).total_seconds()
            except ValueError:
                age = 1e9
            if age < 300:  # a draft started in the last 5 minutes is still running
                return "drafting"
        pipeline_running = job.langgraph_thread_id is not None
        job.fit_rationale = {**rationale, "outreach_mode": "referral", "referral_drafting": datetime.now(timezone.utc).isoformat()}
    task = asyncio.create_task(_run(job_id, start_pipeline and not pipeline_running))
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    return "started"
