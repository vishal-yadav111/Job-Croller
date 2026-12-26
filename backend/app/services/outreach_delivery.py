"""Delivery of approved, SCHEDULED outreach: the only code path that calls GmailService.send().

    dispatcher (beat, every minute) -> picks the single earliest due row -> deliver(outreach_id)
        OutboundGuard.acquire()  re-checks EVERYTHING at send time: dry run, global pause, send window,
                                 human approval, status, inbox, do-not-contact, reply kill-switch,
                                 sequence limit, daily cap (atomic Redis reservation)
        GmailService.send()      consumes the single-use permit
        record                   email_threads / email_messages / outreach.sent_at

One row per dispatcher tick means sends are at least a minute apart even when several fall due together.

Double-send protection: a Redis "sent" marker is written the instant Gmail accepts the message, before
the database commit. If the commit then fails, the next attempt sees the marker and refuses to send
again; the row is marked FAILED for a human to reconcile.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Literal

from googleapiclient.errors import HttpError
from sqlalchemy import select

from app.core.config import Settings, settings as default_settings
from app.core.database import session_scope
from app.core.security import REDIS_PREFIX, BlockReason, OutboundBlocked, OutboundGuard
from app.models.entities import (
    Contact,
    EmailMessage,
    EmailThread,
    MessageDirection,
    Outreach,
    OutreachStatus,
    SequenceStep,
)

log = logging.getLogger(__name__)

Action = Literal["hold", "reschedule_window", "reschedule_tomorrow", "cancel", "fail"]

# What to do when the guard refuses. Anything not listed fails safe (needs a human).
BLOCK_ACTIONS: dict[BlockReason, Action] = {
    BlockReason.DRY_RUN: "hold",  # DRY_RUN_MODE was switched back on: keep the row, send nothing
    BlockReason.PAUSED: "hold",  # global kill-switch: keep the row until you resume outbound
    BlockReason.OUTSIDE_WINDOW: "reschedule_window",
    BlockReason.DAILY_CAP: "reschedule_tomorrow",
    BlockReason.THREAD_KILLED: "cancel",  # they replied: never send
    BlockReason.DO_NOT_CONTACT: "cancel",
    BlockReason.SEQUENCE_LIMIT: "cancel",
    BlockReason.NOT_APPROVED: "fail",
    BlockReason.BAD_STATUS: "fail",
    BlockReason.INBOX_MISMATCH: "fail",
}
HOLD_DELAY = timedelta(minutes=30)
TRANSIENT_RETRY_DELAY = timedelta(minutes=15)
SENT_MARKER_TTL = 60 * 60 * 24 * 30


def block_action(reason: BlockReason) -> Action:
    return BLOCK_ACTIONS.get(reason, "fail")


@dataclass(slots=True)
class DeliveryOutcome:
    outreach_id: int
    result: Literal["sent", "rescheduled", "held", "cancelled", "failed", "skipped"]
    job_id: int | None = None
    step: SequenceStep | None = None
    reason: str | None = None
    scheduled_for: datetime | None = None
    sent_at: datetime | None = None
    gmail_thread_id: str | None = None
    gmail_message_id: str | None = None

    @property
    def terminal(self) -> bool:
        """Final for this email: the orchestrator thread waiting on it can be resumed."""
        return self.result in ("sent", "cancelled", "failed")

    def resume_value(self) -> dict[str, Any]:
        if self.result == "sent":
            return {
                "delivered": True,
                "sent_at": self.sent_at.isoformat() if self.sent_at else None,
                "gmail_thread_id": self.gmail_thread_id,
                "gmail_message_id": self.gmail_message_id,
            }
        return {"delivered": False, "reason": f"{self.result}: {self.reason}"}


def sent_marker_key(outreach_id: int) -> str:
    return f"{REDIS_PREFIX}:sent:{outreach_id}"


def tomorrow_slot(guard: OutboundGuard, now: datetime | None = None) -> datetime:
    local = guard.local_now(now)
    tomorrow = datetime.combine(local.date() + timedelta(days=1), time(0, 0), tzinfo=guard.tz)
    return guard.schedule_time(guard.next_window_start(tomorrow))


async def due_outreach_ids(limit: int = 1, now: datetime | None = None) -> list[int]:
    now = now or datetime.now(timezone.utc)
    async with session_scope() as session:
        rows = await session.execute(
            select(Outreach.id)
            .where(Outreach.status == OutreachStatus.SCHEDULED, Outreach.scheduled_for <= now)
            .order_by(Outreach.scheduled_for)
            .limit(limit)
        )
        return list(rows.scalars())


async def _apply_block(
    outreach_id: int, exc: OutboundBlocked, guard: OutboundGuard
) -> DeliveryOutcome:
    action = block_action(exc.reason)
    async with session_scope() as session:
        outreach = await session.get(Outreach, outreach_id, with_for_update=True)
        if outreach is None:
            return DeliveryOutcome(outreach_id, "skipped", reason="not found")
        base = DeliveryOutcome(outreach_id, "skipped", job_id=outreach.job_id, step=outreach.sequence_step, reason=str(exc))
        if outreach.status != OutreachStatus.SCHEDULED:
            # Already sent, cancelled or picked up elsewhere: never overwrite a final state.
            return base
        if action == "hold":
            outreach.scheduled_for = datetime.now(timezone.utc) + HOLD_DELAY
            base.result, base.scheduled_for = "held", outreach.scheduled_for
        elif action == "reschedule_window":
            outreach.scheduled_for = guard.schedule_time(guard.next_window_start())
            base.result, base.scheduled_for = "rescheduled", outreach.scheduled_for
        elif action == "reschedule_tomorrow":
            outreach.scheduled_for = tomorrow_slot(guard)
            base.result, base.scheduled_for = "rescheduled", outreach.scheduled_for
        elif action == "cancel":
            outreach.status = OutreachStatus.CANCELLED
            outreach.cancelled_reason = exc.reason.value
            base.result = "cancelled"
        else:
            outreach.status = OutreachStatus.FAILED
            outreach.error = str(exc)
            base.result = "failed"
        return base


async def deliver(
    outreach_id: int,
    *,
    guard: OutboundGuard,
    gmail: Any,
    sender_name: str | None = None,
    settings: Settings | None = None,
) -> DeliveryOutcome:
    from app.services.gmail_service import OutgoingEmail

    s = settings or default_settings
    redis = guard.redis
    if await redis.exists(sent_marker_key(outreach_id)):
        job_id: int | None = None
        step: SequenceStep | None = None
        async with session_scope() as session:
            outreach = await session.get(Outreach, outreach_id, with_for_update=True)
            if outreach is not None:
                job_id, step = outreach.job_id, outreach.sequence_step
                if outreach.status == OutreachStatus.SCHEDULED:
                    outreach.status = OutreachStatus.FAILED
                    outreach.error = "Gmail accepted this email but recording it failed; check Sent mail before retrying"
        return DeliveryOutcome(
            outreach_id, "failed", job_id=job_id, step=step,
            reason="sent marker present (possible double send prevented)",
        )

    async with session_scope() as session:
        try:
            permit = await guard.acquire(session, outreach_id)
        except OutboundBlocked as exc:
            await session.rollback()
            blocked = exc
        else:
            blocked = None

        if blocked is None:
            outreach = await session.get(Outreach, outreach_id)
            contact = await session.get(Contact, outreach.contact_id)
            thread = await session.get(EmailThread, outreach.thread_id) if outreach.thread_id else None
            previous = None
            if thread is not None:
                previous = (
                    await session.execute(
                        select(EmailMessage)
                        .where(EmailMessage.thread_id == thread.id, EmailMessage.direction == MessageDirection.OUTBOUND)
                        .order_by(EmailMessage.internal_date.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
            refs = tuple(m for m in (previous.rfc822_message_id if previous else None,) if m)
            email = OutgoingEmail(
                to=contact.email,
                subject=outreach.subject,
                body_text=outreach.body,
                outreach_id=outreach.id,
                to_name=contact.full_name,
                gmail_thread_id=outreach.gmail_thread_id or (thread.gmail_thread_id if thread else None),
                in_reply_to=refs[0] if refs else None,
                references=refs,
            )
            try:
                sent = await gmail.send(email, permit, sender_name=sender_name)
            except HttpError as exc:
                await guard.release(permit)
                status = exc.resp.status
                if status in (429, 500, 502, 503, 504):
                    outreach.scheduled_for = datetime.now(timezone.utc) + TRANSIENT_RETRY_DELAY
                    outreach.error = f"Gmail {status}; retrying"
                    return DeliveryOutcome(outreach_id, "rescheduled", outreach.job_id, outreach.sequence_step, f"gmail {status}", outreach.scheduled_for)
                outreach.status = OutreachStatus.FAILED
                outreach.error = f"Gmail rejected the message ({status}): {exc}"[:2000]
                return DeliveryOutcome(outreach_id, "failed", outreach.job_id, outreach.sequence_step, f"gmail {status}")
            except Exception as exc:  # network etc.: the permit was consumed but nothing was sent
                await guard.release(permit)
                outreach.scheduled_for = datetime.now(timezone.utc) + TRANSIENT_RETRY_DELAY
                outreach.error = f"{type(exc).__name__}: {exc}"[:2000]
                return DeliveryOutcome(outreach_id, "rescheduled", outreach.job_id, outreach.sequence_step, type(exc).__name__, outreach.scheduled_for)

            await redis.set(sent_marker_key(outreach_id), sent.gmail_message_id, ex=SENT_MARKER_TTL)

            if thread is None:
                thread = (
                    await session.execute(select(EmailThread).where(EmailThread.gmail_thread_id == sent.gmail_thread_id))
                ).scalar_one_or_none()
            if thread is None:
                thread = EmailThread(gmail_thread_id=sent.gmail_thread_id, job_id=outreach.job_id, contact_id=outreach.contact_id)
                session.add(thread)
                await session.flush()
            session.add(
                EmailMessage(
                    thread_id=thread.id,
                    gmail_message_id=sent.gmail_message_id,
                    direction=MessageDirection.OUTBOUND,
                    from_address=s.gmail_sender_email,
                    to_address=contact.email,
                    subject=outreach.subject,
                    snippet=outreach.body[:200],
                    body_text=outreach.body,
                    internal_date=sent.sent_at,
                    rfc822_message_id=sent.rfc822_message_id,
                )
            )
            outreach.status = OutreachStatus.SENT
            outreach.sent_at = sent.sent_at
            outreach.send_hour_local = sent.sent_at.astimezone(guard.tz).hour
            outreach.gmail_message_id = sent.gmail_message_id
            outreach.gmail_thread_id = sent.gmail_thread_id
            outreach.thread_id = thread.id
            outreach.error = None
            log.info("Sent outreach %s (%s) on thread %s", outreach_id, outreach.sequence_step.value, sent.gmail_thread_id)
            return DeliveryOutcome(
                outreach_id, "sent", outreach.job_id, outreach.sequence_step,
                sent_at=sent.sent_at, gmail_thread_id=sent.gmail_thread_id, gmail_message_id=sent.gmail_message_id,
            )

    return await _apply_block(outreach_id, blocked, guard)


async def initial_sent_at(job_id: int, contact_id: int) -> datetime | None:
    async with session_scope() as session:
        return (
            await session.execute(
                select(Outreach.sent_at).where(
                    Outreach.job_id == job_id,
                    Outreach.contact_id == contact_id,
                    Outreach.sequence_step == SequenceStep.INITIAL,
                )
            )
        ).scalar_one_or_none()
