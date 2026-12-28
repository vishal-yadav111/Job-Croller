"""LinkedIn outreach assistant routes. JobPilot drafts, links and reminds; YOU send on LinkedIn.

  POST /api/linkedin/jobs/{job_id}/draft   suggest people to contact + draft note / message / follow-up
  GET  /api/linkedin/tasks                 your LinkedIn to-do list (due reminders first) + weekly counts
  POST /api/linkedin/tasks/{id}            record what you did: note_sent / connected / messaged /
                                           followup_sent / replied / skipped (+ name, profile URL)

Nothing here contacts LinkedIn. The only LinkedIn URLs produced are people-search links you open yourself.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import case, func, or_, select

from app.core.config import settings
from app.core.database import session_scope
from app.core.events import publish_event
from app.models.entities import Company, Job, LinkedInTask, LinkedInTaskStatus as S

router = APIRouter()

ACTIVE = (S.SUGGESTED, S.NOTE_SENT, S.CONNECTED, S.MESSAGED)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def next_step(t: LinkedInTask) -> dict[str, Any]:
    """What you should do next for this person, and which text to copy."""
    if t.status is S.SUGGESTED:
        return {"action": "Find the person and send the connection note", "copy": "connection_note"}
    if t.status is S.NOTE_SENT:
        return {"action": "Waiting for them to accept. Mark it when they do.", "copy": None}
    if t.status is S.CONNECTED:
        return {"action": "They accepted: send the message", "copy": "message_after_accept"}
    if t.status is S.MESSAGED and t.followup_sent_at is None:
        due = t.remind_at is not None and t.remind_at <= _now()
        return {"action": "No reply yet: send the follow-up" if due else "Waiting for a reply",
                "copy": "followup_message" if due else None}
    if t.status is S.MESSAGED:
        return {"action": "Follow-up sent. Mark it if they reply.", "copy": None}
    return {"action": "Done", "copy": None}


def _row(t: LinkedInTask, job: Job, company: Company) -> dict[str, Any]:
    return {
        "id": t.id,
        "job": {"id": job.id, "title": job.title, "company": company.name, "location": job.location},
        "target_role": t.target_role,
        "why": t.why,
        "search_url": t.search_url,
        "person_name": t.person_name,
        "profile_url": t.profile_url,
        "connection_note": t.connection_note,
        "message_after_accept": t.message_after_accept,
        "followup_message": t.followup_message,
        "status": t.status.value,
        "note_sent_at": _iso(t.note_sent_at),
        "messaged_at": _iso(t.messaged_at),
        "followup_sent_at": _iso(t.followup_sent_at),
        "replied_at": _iso(t.replied_at),
        "remind_at": _iso(t.remind_at),
        "due": t.status in ACTIVE and t.remind_at is not None and t.remind_at <= _now(),
        "next": next_step(t),
        "note_max_chars": settings.linkedin_note_max_chars,
        "model_version": t.model_version,
    }


class DraftIn(BaseModel):
    regenerate: bool = False


@router.post("/api/linkedin/jobs/{job_id}/draft")
async def draft_for_job(job_id: int, body: DraftIn | None = None) -> dict[str, Any]:
    from app.agents.adk_agents.linkedin_agent import LinkedInAssistant
    from app.agents.langchain_rag import load_profile

    regenerate = bool(body and body.regenerate)
    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        if row is None:
            raise HTTPException(404, "job not found")
        job, company = row
        existing = {t.target_role: t for t in (await session.scalars(select(LinkedInTask).where(LinkedInTask.job_id == job_id))).all()}
        job_ctx = {"title": job.title, "company": company.name, "location": job.location, "description": job.jd_text}

    if existing and not regenerate:
        async with session_scope() as session:
            job, company = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
            tasks = (await session.scalars(select(LinkedInTask).where(LinkedInTask.job_id == job_id).order_by(LinkedInTask.id))).all()
            return {"tasks": [_row(t, job, company) for t in tasks], "created": False}

    result = await LinkedInAssistant(settings).draft(job=job_ctx, profile=load_profile())
    async with session_scope() as session:
        job, company = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        current = {t.target_role: t for t in (await session.scalars(select(LinkedInTask).where(LinkedInTask.job_id == job_id))).all()}
        for item in result["targets"]:
            target, d = item["target"], item["drafts"]
            t = current.get(target.role)
            if t is None:
                t = LinkedInTask(job_id=job_id, target_role=target.role, status=S.SUGGESTED)
                session.add(t)
            elif t.status is not S.SUGGESTED:
                continue  # never rewrite text you may already have sent
            t.why, t.search_url = target.why, target.search_url
            t.connection_note, t.message_after_accept, t.followup_message = (
                d.connection_note, d.message_after_accept, d.followup_message,
            )
            t.model_version = result["model_version"]
        await session.flush()
        tasks = (await session.scalars(select(LinkedInTask).where(LinkedInTask.job_id == job_id).order_by(LinkedInTask.id))).all()
        rows = [_row(t, job, company) for t in tasks]
    await publish_event("linkedin_drafted", job_id=job_id)
    return {"tasks": rows, "created": True, "model_version": result["model_version"]}


@router.get("/api/linkedin/tasks")
async def list_tasks(view: Literal["todo", "waiting", "done", "all"] = "todo", job_id: int | None = None) -> dict[str, Any]:
    now = _now()
    stmt = select(LinkedInTask, Job, Company).join(Job, Job.id == LinkedInTask.job_id).join(Company, Company.id == Job.company_id)
    if job_id is not None:
        stmt = stmt.where(LinkedInTask.job_id == job_id)
    if view == "todo":  # something for you to do now
        stmt = stmt.where(
            or_(
                LinkedInTask.status.in_([S.SUGGESTED, S.CONNECTED]),
                (LinkedInTask.status.in_([S.NOTE_SENT, S.MESSAGED])) & (LinkedInTask.remind_at <= now),
            )
        )
    elif view == "waiting":
        stmt = stmt.where(LinkedInTask.status.in_([S.NOTE_SENT, S.MESSAGED]), or_(LinkedInTask.remind_at.is_(None), LinkedInTask.remind_at > now))
    elif view == "done":
        stmt = stmt.where(LinkedInTask.status.in_([S.REPLIED, S.SKIPPED]))
    order = case((LinkedInTask.remind_at <= now, 0), (LinkedInTask.status == S.CONNECTED, 1), else_=2)
    stmt = stmt.order_by(order, LinkedInTask.job_id.desc(), LinkedInTask.id).limit(300)
    week, month = now - timedelta(days=7), now - timedelta(days=30)
    async with session_scope() as session:
        rows = (await session.execute(stmt)).all()
        sent_week = await session.scalar(select(func.count()).where(LinkedInTask.note_sent_at >= week))
        sent_month = await session.scalar(select(func.count()).where(LinkedInTask.note_sent_at >= month))
        replies = await session.scalar(select(func.count()).where(LinkedInTask.status == S.REPLIED))
        by_status = dict((await session.execute(select(LinkedInTask.status, func.count()).group_by(LinkedInTask.status))).all())
    return {
        "items": [_row(t, j, c) for t, j, c in rows],
        "stats": {
            "notes_sent_7d": sent_week or 0,
            "notes_sent_30d": sent_month or 0,
            "replies": replies or 0,
            "by_status": {k.value: v for k, v in by_status.items()},
        },
        "note_max_chars": settings.linkedin_note_max_chars,
    }


# --------------------------------------------------------------------------------------------------
# LinkedIn assist: the extension types the next message into a box YOU opened; YOU press Send.
# Hard daily limit (LINKEDIN_DAILY_LIMIT, default 5) on notes + messages + follow-ups sent.
# --------------------------------------------------------------------------------------------------

PLACEHOLDER = "{first_name}"
SEND_STATUS = {"connection_note": "note_sent", "message_after_accept": "messaged", "followup_message": "followup_sent"}


def _day_bounds() -> tuple[datetime, datetime]:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(settings.timezone)
    local = datetime.now(tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


async def sent_today(session: Any) -> int:
    start, _ = _day_bounds()
    total = 0
    for col in (LinkedInTask.note_sent_at, LinkedInTask.messaged_at, LinkedInTask.followup_sent_at):
        total += await session.scalar(select(func.count()).where(col >= start)) or 0
    return total


def _today(used: int) -> dict[str, Any]:
    _, resets = _day_bounds()
    limit = settings.linkedin_daily_limit
    return {"limit": limit, "used": used, "left": max(0, limit - used), "resets_at": resets.isoformat()}


def fill_text(t: LinkedInTask, field: str, first_name: str | None) -> str:
    text = getattr(t, field) or ""
    name = (first_name or "").strip() or ((t.person_name or "").split() or [""])[0]
    return text.replace(PLACEHOLDER, name) if name else text



@router.get("/api/linkedin/today")
async def linkedin_today() -> dict[str, Any]:
    """Today's LinkedIn messages to send, in order, and how many of today's limit are left."""
    todo = await list_tasks(view="todo")
    items = [i for i in todo["items"] if i["next"]["copy"]][:20]
    async with session_scope() as session:
        used = await sent_today(session)
    return {**_today(used), "items": items}


class FillIn(BaseModel):
    first_name: str | None = Field(default=None, max_length=80)
    person_name: str | None = Field(default=None, max_length=255)
    profile_url: str | None = Field(default=None, max_length=500)


@router.post("/api/linkedin/tasks/{task_id}/fill")
async def fill_task(task_id: int, body: FillIn | None = None) -> dict[str, Any]:
    """The text for the extension to type into the box you opened. Refused once today's limit is used."""
    body = body or FillIn()
    async with session_scope() as session:
        row = (
            await session.execute(
                select(LinkedInTask, Job, Company).join(Job, Job.id == LinkedInTask.job_id)
                .join(Company, Company.id == Job.company_id).where(LinkedInTask.id == task_id)
            )
        ).first()
        if row is None:
            raise HTTPException(404, "task not found")
        t, job, company = row
        used = await sent_today(session)
        today = _today(used)
        if today["left"] <= 0:
            raise HTTPException(429, f"Today's LinkedIn limit is used ({today['limit']} of {today['limit']}). "
                                     "It resets at midnight; change LINKEDIN_DAILY_LIMIT in .env to adjust.")
        field = next_step(t)["copy"]
        if not field:
            raise HTTPException(409, "Nothing to send for this person right now: " + next_step(t)["action"])
        if body.person_name and body.person_name.strip():
            t.person_name = body.person_name.strip()[:255]
        if body.profile_url and _PROFILE_RX.match(body.profile_url.strip()):
            t.profile_url = body.profile_url.strip()
        text = fill_text(t, field, body.first_name)
    return {
        "task_id": task_id, "field": field, "text": text, "needs_name": PLACEHOLDER in text,
        "max_chars": settings.linkedin_note_max_chars if field == "connection_note" else None,
        "status_when_sent": SEND_STATUS[field], "kind": "note" if field == "connection_note" else "message",
        "today": today,
    }


_PROFILE_RX = re.compile(r"^https://(?:[a-z]{2,3}\.)?linkedin\.com/in/[\w%-]+/?(?:\?.*)?$", re.I)


class TaskUpdate(BaseModel):
    status: Literal["note_sent", "connected", "messaged", "followup_sent", "replied", "skipped", "suggested"] | None = None
    person_name: str | None = Field(default=None, max_length=255)
    profile_url: str | None = Field(default=None, max_length=500)
    connection_note: str | None = Field(default=None, max_length=300)
    message_after_accept: str | None = Field(default=None, max_length=1500)
    followup_message: str | None = Field(default=None, max_length=800)


@router.post("/api/linkedin/tasks/{task_id}")
async def update_task(task_id: int, body: TaskUpdate) -> dict[str, Any]:
    now = _now()
    async with session_scope() as session:
        row = (
            await session.execute(
                select(LinkedInTask, Job, Company).join(Job, Job.id == LinkedInTask.job_id)
                .join(Company, Company.id == Job.company_id).where(LinkedInTask.id == task_id)
            )
        ).first()
        if row is None:
            raise HTTPException(404, "task not found")
        t, job, company = row
        if body.person_name is not None:
            t.person_name = body.person_name.strip() or None
        if body.profile_url is not None:
            url = body.profile_url.strip()
            if url and not _PROFILE_RX.match(url):
                raise HTTPException(422, "profile URL should look like https://www.linkedin.com/in/<name>")
            t.profile_url = url or None
        if body.connection_note is not None:
            if len(body.connection_note) > settings.linkedin_note_max_chars:
                raise HTTPException(422, f"connection note is over {settings.linkedin_note_max_chars} characters")
            t.connection_note = body.connection_note
        if body.message_after_accept is not None:
            t.message_after_accept = body.message_after_accept
        if body.followup_message is not None:
            t.followup_message = body.followup_message

        follow = timedelta(days=settings.linkedin_followup_days)
        match body.status:
            case "note_sent":
                t.status, t.note_sent_at, t.remind_at = S.NOTE_SENT, now, now + timedelta(days=7)
            case "connected":
                t.status, t.remind_at = S.CONNECTED, None
            case "messaged":
                t.status, t.messaged_at, t.remind_at = S.MESSAGED, now, now + follow
            case "followup_sent":
                t.status, t.followup_sent_at, t.remind_at = S.MESSAGED, now, None
            case "replied":
                t.status, t.replied_at, t.remind_at = S.REPLIED, now, None
            case "skipped":
                t.status, t.remind_at = S.SKIPPED, None
            case "suggested":
                t.status, t.remind_at = S.SUGGESTED, None
                t.note_sent_at = t.messaged_at = t.followup_sent_at = t.replied_at = None
        out = _row(t, job, company)
        await session.flush()
        out["today"] = _today(await sent_today(session))
    await publish_event("linkedin_updated", task_id=task_id, status=out["status"])
    return out
