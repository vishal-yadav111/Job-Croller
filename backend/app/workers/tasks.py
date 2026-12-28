"""Celery tasks. Each task runs its async body in a fresh event loop via `run_async`, which disposes the
SQLAlchemy pool and the Redis client afterwards (connections are bound to the loop that created them).

Schedules (see celery_app.beat_schedule):
  hunt_jobs                every HUNT_INTERVAL_HOURS   discover + store new jobs (no LLM)
  start_pending_pipelines  every 20 min                free deterministic filter, then start up to
                                                       PIPELINE_BATCH_SIZE graphs (MAX_PIPELINES_PER_DAY cap)
  dispatch_due_outreach    every minute                hand the earliest due SCHEDULED email to delivery
  poll_gmail_replies       every GMAIL_POLL_INTERVAL   reply detection + kill-switch (poll mode)
  ensure_gmail_watch       every 12 h                  users.watch renewal well before 7-day expiry (push mode)
  generate_due_followups   every 15 min                draft Day 4 / Day 10 follow-ups for approval
  run_market_research      weekly                      market intelligence + platform audit
  sync_evidence_bank       daily                       re-embed changed evidence-bank entries
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

from sqlalchemy import select

from app.core import aio
from app.core.config import settings
from app.core.database import dispose_db, session_scope
from app.core.events import publish_event
from app.core.security import REDIS_PREFIX, OutboundGuard, close_redis, get_redis
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)
T = TypeVar("T")


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------


def run_async(fn: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
    async def runner() -> T:
        try:
            return await fn(*args, **kwargs)
        finally:
            await dispose_db()
            await close_redis()

    return aio.run(runner())


class Locked(Exception):
    pass


_RELEASE_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


_local_locks: set[str] = set()


@asynccontextmanager
async def redis_lock(name: str, ttl_seconds: int) -> AsyncIterator[None]:
    key, token = f"{REDIS_PREFIX}:lock:{name}", uuid.uuid4().hex
    use_redis = True
    try:
        redis = get_redis()
        acquired = await redis.set(key, token, nx=True, ex=ttl_seconds)
    except Exception:
        use_redis = False
        acquired = False
    if not use_redis:
        if name in _local_locks:
            raise Locked(name)
        _local_locks.add(name)
        try:
            yield
        finally:
            _local_locks.discard(name)
        return
    if not acquired:
        raise Locked(name)
    try:
        yield
    finally:
        try:
            await redis.eval(_RELEASE_LOCK_LUA, 1, key, token)  # type: ignore[misc]
        except Exception:
            pass


def gmail_ready() -> bool:
    return bool(settings.gmail_sender_email) and settings.gmail_token_path.exists()


def _gmail() -> Any | None:
    if not gmail_ready():
        return None
    from app.services.gmail_service import get_gmail_service

    return get_gmail_service()


def _sender_name() -> str | None:
    from app.agents.langchain_rag import load_profile

    try:
        return load_profile().identity.full_name or None
    except Exception:
        return None


# --------------------------------------------------------------------------------------------------
# Hunting and pipelines
# --------------------------------------------------------------------------------------------------


@celery_app.task(name="jobpilot.hunt_jobs")
def hunt_jobs() -> dict[str, Any]:
    from app.agents.adk_agents.hunter_agent import run_hunt

    async def body() -> dict[str, Any]:
        result = await run_hunt()
        await publish_event("hunt_finished", new_jobs=len(result.new_job_ids), errors=len(result.errors))
        return result.as_dict()

    summary = run_async(body)
    start_pending_pipelines.delay()
    return {k: v for k, v in summary.items() if k != "new_job_ids"}


_local_pipelines_started: dict[str, int] = {}


async def _start_pending() -> list[int]:
    from app.agents.langchain_rag import load_profile
    from app.agents.orchestrator_graph import deterministic_fit, thread_id_for
    from app.models.entities import Company, Job, PipelineStatus
    from app.services.pipeline_store import brief_from

    guard = OutboundGuard()
    day_key = f"{REDIS_PREFIX}:pipelines_started:{guard.local_now().date().isoformat()}"
    redis: Any | None = None
    try:
        redis = get_redis()
        started_today = int(await redis.get(day_key) or 0)
    except Exception:
        redis = None
        started_today = _local_pipelines_started.get(day_key, 0)
    budget = min(settings.pipeline_batch_size, settings.max_pipelines_per_day - started_today)
    profile = load_profile()
    chosen: list[int] = []
    rejected = 0
    rejected_items: list[dict[str, str]] = []
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Job, Company)
                .join(Company, Company.id == Job.company_id)
                .where(Job.status == PipelineStatus.DISCOVERED, Job.langgraph_thread_id.is_(None), Job.is_active.is_(True))
                .order_by(Job.posted_at.desc().nulls_last(), Job.created_at.desc())
                .limit(300)
                .with_for_update(of=Job, skip_locked=True)
            )
        ).all()
        cutoff = datetime.now(timezone.utc) - timedelta(days=settings.max_job_age_days) if settings.max_job_age_days else None
        for job, company in rows:
            # Freshness: the posting date, or when we first saw it if the source gives none.
            seen_at = job.posted_at or job.created_at
            if cutoff and seen_at and seen_at < cutoff:
                passed, reason = False, f"posting older than {settings.max_job_age_days} days"
            else:
                passed, reason = deterministic_fit(brief_from(job, company), profile, settings)
            if not passed:
                # Free rejection: no graph thread, no model call, no budget used.
                job.deterministic_pass, job.deterministic_reject_reason = False, reason
                job.status = PipelineStatus.REJECTED
                rejected += 1
                if len(rejected_items) < 40:
                    rejected_items.append({
                        "title": job.title[:160],
                        "company": company.name[:120],
                        "source": job.source.value,
                        "location": (job.location or "")[:100],
                        "stage": "deterministic_fit",
                        "reason": reason or "filtered out",
                    })
                continue
            if len(chosen) < budget:
                job.langgraph_thread_id = thread_id_for(job.id)  # claim it
                chosen.append(job.id)
    if chosen:
        if redis is not None:
            try:
                await redis.incrby(day_key, len(chosen))
                await redis.expire(day_key, 60 * 60 * 48)
            except Exception:
                _local_pipelines_started[day_key] = started_today + len(chosen)
        else:
            _local_pipelines_started[day_key] = started_today + len(chosen)
    if rejected_items:
        from app.services.hunt_status import record_pipeline_rejections

        record_pipeline_rejections(rejected_items)
    log.info("Pipelines: %d started, %d rejected by the free filter, %d/%d used today",
             len(chosen), rejected, started_today + len(chosen), settings.max_pipelines_per_day)
    return chosen


@celery_app.task(name="jobpilot.start_pending_pipelines")
def start_pending_pipelines() -> list[int]:
    job_ids = run_async(_start_pending)
    for job_id in job_ids:
        run_job_pipeline.delay(job_id)
    return job_ids


async def _graph_call(job_id: int, action: str, value: dict[str, Any] | None = None) -> dict[str, Any]:
    from app.agents.orchestrator_graph import open_graph, resume_job, retry_job, start_job

    async with redis_lock(f"job:{job_id}", 1800):
        try:
            async with open_graph() as graph:
                if action == "start":
                    snap = await start_job(graph, job_id)
                elif action == "resume":
                    snap = await resume_job(graph, job_id, value or {})
                else:
                    snap = await retry_job(graph, job_id)
        except Exception as exc:
            # The checkpoint keeps the failed node; POST /api/jobs/{id}/retry continues from it.
            await publish_event("pipeline_failed", job_id=job_id, action=action, error=f"{type(exc).__name__}: {exc}"[:500])
            raise
    summary = {"job_id": job_id, "status": snap.status, "waiting": snap.waiting, "next": list(snap.next_nodes)}
    await publish_event("pipeline_updated", **summary)
    kind = snap.interrupts[0]["value"].get("type") if snap.waiting else None
    if kind and kind != "awaiting_delivery":  # awaiting_delivery waits on the worker, not on a human
        await publish_event("approval_created", job_id=job_id, kind=kind)
    return summary


@celery_app.task(name="jobpilot.run_job_pipeline", bind=True, max_retries=10, rate_limit=f"{settings.pipeline_jobs_per_hour}/h")
def run_job_pipeline(self: Any, job_id: int) -> dict[str, Any]:
    try:
        return run_async(_graph_call, job_id, "start")
    except Locked:
        raise self.retry(countdown=60) from None


@celery_app.task(name="jobpilot.resume_pipeline", bind=True, max_retries=10)
def resume_pipeline(self: Any, job_id: int, value: dict[str, Any]) -> dict[str, Any]:
    try:
        return run_async(_graph_call, job_id, "resume", value)
    except Locked:
        raise self.retry(countdown=30) from None


@celery_app.task(name="jobpilot.retry_pipeline", bind=True, max_retries=3)
def retry_pipeline(self: Any, job_id: int) -> dict[str, Any]:
    try:
        return run_async(_graph_call, job_id, "retry")
    except Locked:
        raise self.retry(countdown=60) from None


# --------------------------------------------------------------------------------------------------
# Outbound
# --------------------------------------------------------------------------------------------------


@celery_app.task(name="jobpilot.dispatch_due_outreach")
def dispatch_due_outreach() -> list[int]:
    from app.services.outreach_delivery import due_outreach_ids

    ids = run_async(due_outreach_ids, 1)  # one per minute: natural spacing on top of per-email jitter
    for outreach_id in ids:
        deliver_outreach.delay(outreach_id)
    return ids


async def _deliver(outreach_id: int) -> dict[str, Any]:
    from app.models.entities import Outreach, OutreachStatus, SequenceStep
    from app.services.outreach_delivery import deliver, initial_sent_at
    from app.services.pipeline_store import SqlPipelineStore

    gmail = _gmail()
    if gmail is None:
        async with session_scope() as session:
            outreach = await session.get(Outreach, outreach_id, with_for_update=True)
            if outreach is not None and outreach.status == OutreachStatus.SCHEDULED:
                outreach.scheduled_for = datetime.now(timezone.utc) + timedelta(minutes=30)
                outreach.error = "Gmail is not authorised (GMAIL_SENDER_EMAIL / token.json); holding"
        return {"outreach_id": outreach_id, "result": "held", "reason": "gmail not configured"}

    async with redis_lock(f"outreach:{outreach_id}", 300):
        outcome = await deliver(outreach_id, guard=OutboundGuard(), gmail=gmail, sender_name=_sender_name())

    if outcome.result == "sent" and outcome.step is not SequenceStep.INITIAL and outcome.gmail_thread_id:
        async with session_scope() as session:
            contact_id = (await session.get(Outreach, outreach_id)).contact_id
        first = await initial_sent_at(outcome.job_id, contact_id)
        if first:
            await SqlPipelineStore().schedule_next_followup(outcome.gmail_thread_id, outcome.step, first)
    await publish_event(f"outreach_{outcome.result}", outreach_id=outreach_id, job_id=outcome.job_id, reason=outcome.reason)
    return {
        "outreach_id": outreach_id,
        "result": outcome.result,
        "reason": outcome.reason,
        "job_id": outcome.job_id,
        "initial": outcome.step is SequenceStep.INITIAL,
        "terminal": outcome.terminal,
        "resume": outcome.resume_value(),
    }


@celery_app.task(name="jobpilot.deliver_outreach")
def deliver_outreach(outreach_id: int) -> dict[str, Any]:
    try:
        result = run_async(_deliver, outreach_id)
    except Locked:
        return {"outreach_id": outreach_id, "result": "skipped", "reason": "already being delivered"}
    if result.get("initial") and result.get("terminal") and result.get("job_id"):
        # The job's orchestrator thread is paused at await_delivery: give it the real outcome.
        resume_pipeline.delay(result["job_id"], result["resume"])
    return result


# --------------------------------------------------------------------------------------------------
# Replies, Gmail watch, follow-ups
# --------------------------------------------------------------------------------------------------


async def _process_mail() -> dict[str, Any]:
    from app.services.jev_service import get_jev_service
    from app.services.reply_processor import process_new_mail

    gmail = _gmail()
    if gmail is None:
        return {"skipped": "gmail not configured"}
    try:
        async with redis_lock("gmail-sync", 600):
            scan = await process_new_mail(gmail, jev=get_jev_service(), guard=OutboundGuard())
    except Locked:
        return {"skipped": "sync already running"}
    return {"processed": scan.processed, "replies": scan.replies, "history_id": scan.history_id, "resynced": scan.resynced}


@celery_app.task(name="jobpilot.poll_gmail_replies")
def poll_gmail_replies() -> dict[str, Any]:
    if settings.reply_detection_mode != "poll":
        return {"skipped": "push mode"}
    return run_async(_process_mail)


@celery_app.task(name="jobpilot.process_gmail_push")
def process_gmail_push(history_id: int | None = None) -> dict[str, Any]:
    return run_async(_process_mail)


async def _ensure_watch() -> dict[str, Any]:
    from app.models.entities import GmailSyncState

    gmail = _gmail()
    if gmail is None:
        return {"skipped": "gmail not configured"}
    async with session_scope() as session:
        state = (
            await session.execute(select(GmailSyncState).where(GmailSyncState.email_address == gmail.sender))
        ).scalar_one_or_none()
        now = datetime.now(timezone.utc)
        renew_before = timedelta(days=7 - settings.gmail_watch_renew_days)
        if state is not None and state.watch_expiration and state.watch_expiration - now > renew_before:
            return {"renewed": False, "expires": state.watch_expiration.isoformat()}
        result = await gmail.watch()
        if state is None:
            state = GmailSyncState(email_address=gmail.sender)
            session.add(state)
        state.watch_expiration = result.expiration
        state.last_renewed_at = now
        state.history_id = state.history_id or result.history_id
        return {"renewed": True, "expires": result.expiration.isoformat()}


@celery_app.task(name="jobpilot.ensure_gmail_watch")
def ensure_gmail_watch() -> dict[str, Any]:
    if settings.reply_detection_mode != "push":
        return {"skipped": "poll mode"}
    return run_async(_ensure_watch)


async def _followups() -> list[int]:
    from app.agents.adk_agents.outreach_writer_agent import OutreachWriter
    from app.agents.adk_agents.qa_language_guard_agent import QALanguageGuard
    from app.agents.langchain_rag import load_profile
    from app.services.followups import FollowupDeps, generate_due_followups
    from app.services.jev_service import get_jev_service
    from app.services.pipeline_store import SqlPipelineStore

    deps = FollowupDeps(
        settings=settings, store=SqlPipelineStore(), writer=OutreachWriter(settings),
        qa=QALanguageGuard(get_jev_service(), settings), guard=OutboundGuard(), gmail=_gmail(),
        profile_loader=load_profile,
    )
    return await generate_due_followups(deps)


@celery_app.task(name="jobpilot.generate_due_followups")
def generate_due_followups_task() -> list[int]:
    return run_async(_followups)


# --------------------------------------------------------------------------------------------------
# Research and evidence bank
# --------------------------------------------------------------------------------------------------


@celery_app.task(name="jobpilot.run_market_research")
def run_market_research(triggered_by: str = "schedule") -> list[int]:
    from app.agents.adk_agents.market_research_agent import run_market_research as run

    async def body() -> list[int]:
        ids = await run(triggered_by=triggered_by)
        await publish_event("research_ready", report_ids=ids)
        return ids

    return run_async(body)


@celery_app.task(name="jobpilot.refresh_search_criteria")
def refresh_search_criteria() -> dict[str, Any]:
    """Weekly: re-compute experience, the experience band and the other search criteria."""
    from app.services.criteria import refresh_criteria

    async def body() -> dict[str, Any]:
        snapshot = await refresh_criteria(get_redis())
        await publish_event(
            "criteria_updated",
            experience_years=snapshot["experience_years"],
            max_required_years=snapshot["max_required_years"],
            changes=snapshot["changes"],
        )
        if snapshot["changes"]:
            log.info("Search criteria changed: %s", "; ".join(snapshot["changes"]))
        return snapshot

    return run_async(body)


@celery_app.task(name="jobpilot.sync_job_alerts")
def sync_job_alerts() -> dict[str, Any]:
    """Every few hours: job-alert emails in your inbox (LinkedIn, Naukri, Wellfound ...) -> jobs. Read-only."""
    import json

    from app.services.gmail_service import GmailNotAuthorized
    from app.services.job_alerts import LAST_RUN_KEY, sync_job_alerts as sync

    async def body() -> dict[str, Any]:
        redis = get_redis()
        try:
            stats = await sync(redis=redis)
        except GmailNotAuthorized as exc:
            stats = {"skipped": f"Gmail is not connected yet ({exc})", "ran_at": datetime.now(timezone.utc).isoformat()}
        try:
            await redis.set(LAST_RUN_KEY, json.dumps(stats, default=str), ex=60 * 60 * 24 * 30)
        except Exception:
            log.debug("could not store the alert sync summary", exc_info=True)
        if stats.get("new_jobs"):
            log.info("Job alerts: %s new jobs from %s emails", stats["new_jobs"], stats["emails"])
        await publish_event("hunt_alerts_synced", new_jobs=stats.get("new_jobs", 0), emails=stats.get("emails", 0))
        return stats

    stats = run_async(body)
    if stats.get("new_jobs"):
        start_pending_pipelines.delay()
    return {k: v for k, v in stats.items() if k != "new_job_ids"}


@celery_app.task(name="jobpilot.run_ai_scout")
def run_ai_scout() -> dict[str, Any]:
    """Daily: launch the AI scout (Claude Code / Codex / Gemini CLI via the JobPilot connector) in the background."""
    from app.services.ai_scout import agents_status, launch_background

    if not settings.ai_scout_enabled:
        return {"skipped": "AI_SCOUT_ENABLED=false"}
    installed = [a["agent"] for a in agents_status() if a["enabled"] and a["path"]]
    if not installed:
        return {"skipped": "no AI CLI installed (claude / codex / gemini)"}
    return {"pid": launch_background("schedule"), "agents": installed}


@celery_app.task(name="jobpilot.sync_evidence_bank")
def sync_evidence_bank() -> dict[str, int]:
    from app.agents.langchain_rag import sync_evidence_bank as sync

    return run_async(sync)
