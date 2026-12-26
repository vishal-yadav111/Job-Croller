"""Reply detection and the instant kill-switch.

Triggered by polling (REPLY_DETECTION_MODE=poll, every GMAIL_POLL_INTERVAL_SECONDS) or by a Pub/Sub push
(REPLY_DETECTION_MODE=push). Both call `process_new_mail()`, which reads users.history.list from the last
stored historyId.

For every new inbound message on a thread we started, in this order:
  1. Store it with classification NULL and commit. From this moment OutboundGuard refuses every send on
     the thread (it blocks on any inbound message that is not a confirmed out-of-office). This step needs
     no model call, so the kill-switch works even when Jev/Gemini is down.
  2. Classify it with the Jev Reply Classifier.
  3. Anything but a confident AUTO_REPLY_OOO: mark the thread REPLIED, set kill_switch_triggered_at, clear
     the next follow-up, cancel every unsent outreach for that job+contact, expire their pending approvals,
     set the Redis kill marker, and mark the job REPLIED.
     A confident OOO only gets its classification stored, which lets the sequence continue.

The stored historyId advances only after every message is handled, and message inserts are idempotent
(unique gmail_message_id), so a crash re-processes instead of skipping.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.agents.jev_gates import ReplyDecision, classify_reply
from app.core.database import session_scope
from app.core.events import publish_event
from app.core.security import OutboundGuard
from app.models.entities import (
    ApprovalRequest,
    ApprovalStatus,
    EmailMessage,
    EmailThread,
    GmailSyncState,
    Job,
    MessageDirection,
    Outreach,
    OutreachStatus,
    PipelineStatus,
    ReplyClassification,
    ThreadStatus,
)
from app.services.gmail_service import HistoryExpired, InboundEmail

log = logging.getLogger(__name__)

UNSENT = (
    OutreachStatus.DRAFT,
    OutreachStatus.QA_FAILED,
    OutreachStatus.AWAITING_APPROVAL,
    OutreachStatus.APPROVED,
    OutreachStatus.SCHEDULED,
)


@dataclass(slots=True)
class MailScan:
    processed: int = 0
    replies: list[dict[str, Any]] = field(default_factory=list)
    history_id: int | None = None
    resynced: bool = False


async def _sync_state(sender: str) -> GmailSyncState:
    async with session_scope() as session:
        state = (
            await session.execute(select(GmailSyncState).where(GmailSyncState.email_address == sender))
        ).scalar_one_or_none()
        if state is None:
            state = GmailSyncState(email_address=sender)
            session.add(state)
            await session.flush()
        return state


async def _save_history_id(sender: str, history_id: int) -> None:
    async with session_scope() as session:
        await session.execute(
            update(GmailSyncState).where(GmailSyncState.email_address == sender).values(history_id=history_id)
        )


async def _tracked_threads(active_only: bool = False) -> dict[str, int]:
    async with session_scope() as session:
        q = select(EmailThread.gmail_thread_id, EmailThread.id)
        if active_only:
            q = q.where(EmailThread.status == ThreadStatus.ACTIVE)
        return {gid: tid for gid, tid in (await session.execute(q)).all()}


async def _store_inbound(email: InboundEmail, thread_db_id: int) -> int | None:
    """Step 1: persist with classification NULL (blocks sends immediately). Returns None if already stored."""
    async with session_scope() as session:
        message_id = (
            await session.execute(
                pg_insert(EmailMessage)
                .values(
                    thread_id=thread_db_id,
                    gmail_message_id=email.gmail_message_id,
                    direction=MessageDirection.INBOUND,
                    from_address=email.from_address,
                    to_address=email.to_address,
                    subject=email.subject,
                    snippet=email.snippet,
                    body_text=email.body_text,
                    internal_date=email.internal_date,
                    rfc822_message_id=email.rfc822_message_id,
                )
                .on_conflict_do_nothing(index_elements=["gmail_message_id"])
                .returning(EmailMessage.id)
            )
        ).scalar_one_or_none()
        if message_id is None:
            # Already stored. Re-classify only if a previous run died before classifying it.
            existing = (
                await session.execute(
                    select(EmailMessage.id, EmailMessage.classification).where(
                        EmailMessage.gmail_message_id == email.gmail_message_id
                    )
                )
            ).one()
            return existing.id if existing.classification is None else None
        return message_id


async def _last_outbound_text(thread_db_id: int) -> str | None:
    async with session_scope() as session:
        return (
            await session.execute(
                select(EmailMessage.body_text)
                .where(EmailMessage.thread_id == thread_db_id, EmailMessage.direction == MessageDirection.OUTBOUND)
                .order_by(EmailMessage.internal_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def trigger_kill_switch(
    thread_db_id: int, label: ReplyClassification | None, received_at: datetime, guard: OutboundGuard
) -> dict[str, Any]:
    """Stop the sequence for a thread. Idempotent."""
    now = datetime.now(timezone.utc)
    async with session_scope() as session:
        thread = await session.get(EmailThread, thread_db_id, with_for_update=True)
        if thread is None:
            return {}
        thread.status = ThreadStatus.REPLIED
        thread.reply_classification = label or thread.reply_classification or ReplyClassification.OTHER
        thread.reply_received_at = thread.reply_received_at or received_at
        thread.kill_switch_triggered_at = thread.kill_switch_triggered_at or now
        thread.next_followup_step = None
        thread.next_followup_due_at = None

        scope = [Outreach.thread_id == thread.id]
        if thread.job_id is not None and thread.contact_id is not None:
            scope.append((Outreach.job_id == thread.job_id) & (Outreach.contact_id == thread.contact_id))
        cancelled = list(
            (
                await session.execute(
                    update(Outreach)
                    .where(or_(*scope), Outreach.status.in_(UNSENT))
                    .values(status=OutreachStatus.CANCELLED, cancelled_reason="reply received (kill-switch)")
                    .returning(Outreach.id)
                )
            ).scalars()
        )
        if cancelled:
            await session.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.outreach_id.in_(cancelled), ApprovalRequest.status == ApprovalStatus.PENDING)
                .values(status=ApprovalStatus.EXPIRED, decided_at=now, decision_note="reply received")
            )
        if thread.job_id is not None:
            await session.execute(update(Job).where(Job.id == thread.job_id).values(status=PipelineStatus.REPLIED))
        gmail_thread_id, job_id = thread.gmail_thread_id, thread.job_id

    await guard.mark_thread_killed(gmail_thread_id)
    log.info("Kill-switch: thread %s (%s), cancelled outreach %s", gmail_thread_id, label, cancelled)
    return {"gmail_thread_id": gmail_thread_id, "job_id": job_id, "cancelled_outreach": cancelled}


async def handle_inbound(email: InboundEmail, thread_db_id: int, *, jev: Any, guard: OutboundGuard) -> dict[str, Any] | None:
    message_db_id = await _store_inbound(email, thread_db_id)
    if message_db_id is None:
        return None

    decision: ReplyDecision = await classify_reply(
        jev,
        subject_line=email.subject,
        body=email.body_text or email.snippet,
        from_address=email.from_address,
        auto_reply_headers=email.auto_reply_headers,
        our_last_message=await _last_outbound_text(thread_db_id),
        message_id=message_db_id,
    )
    async with session_scope() as session:
        message = await session.get(EmailMessage, message_db_id)
        # NULL stays NULL when classification failed: the guard keeps treating the thread as replied.
        message.classification = decision.label
        message.classification_confidence = decision.confidence
        message.jev_request_id = uuid.UUID(decision.request_id) if decision.error is None else None

    result: dict[str, Any] = {
        "gmail_message_id": email.gmail_message_id,
        "from": email.from_address,
        "subject": email.subject,
        "classification": decision.label.value if decision.label else None,
        "confidence": round(decision.confidence, 3),
        "uncertain": decision.escalate,
        "kill_switch": decision.kill_switch,
    }
    if decision.kill_switch:
        result |= await trigger_kill_switch(thread_db_id, decision.label, email.internal_date, guard)
    await publish_event("reply_received", **result)
    return result


async def _rescan_active_threads(gmail: Any, *, jev: Any, guard: OutboundGuard) -> list[dict[str, Any]]:
    """historyId expired (Gmail keeps about a week): look at every active thread directly."""
    own = gmail.sender.lower()
    found: list[dict[str, Any]] = []
    for gmail_thread_id, thread_db_id in (await _tracked_threads(active_only=True)).items():
        for message_id, labels in await gmail.list_thread_messages(gmail_thread_id):
            if "SENT" in labels or "DRAFT" in labels:
                continue
            async with session_scope() as session:
                known = (
                    await session.execute(select(EmailMessage.id).where(EmailMessage.gmail_message_id == message_id))
                ).scalar_one_or_none()
            if known is not None:
                continue
            email = await gmail.get_message(message_id)
            if email.from_address.lower() == own:
                continue
            outcome = await handle_inbound(email, thread_db_id, jev=jev, guard=guard)
            if outcome:
                found.append(outcome)
    return found


async def process_new_mail(gmail: Any, *, jev: Any, guard: OutboundGuard) -> MailScan:
    sender = gmail.sender
    state = await _sync_state(sender)
    scan = MailScan()
    if state.history_id is None:
        profile = await gmail.get_profile()
        scan.history_id = int(profile["historyId"])
        await _save_history_id(sender, scan.history_id)
        log.info("Gmail sync initialised at historyId %s", scan.history_id)
        return scan

    tracked = await _tracked_threads()
    try:
        new_history_id, inbound = await gmail.fetch_inbound_since(state.history_id, set(tracked))
    except HistoryExpired:
        log.warning("Gmail historyId %s expired; rescanning active threads", state.history_id)
        profile = await gmail.get_profile()
        scan.replies = await _rescan_active_threads(gmail, jev=jev, guard=guard)
        scan.resynced = True
        scan.history_id = int(profile["historyId"])
        await _save_history_id(sender, scan.history_id)
        return scan

    for email in inbound:
        thread_db_id = tracked.get(email.gmail_thread_id)
        if thread_db_id is None:
            continue
        outcome = await handle_inbound(email, thread_db_id, jev=jev, guard=guard)
        scan.processed += 1
        if outcome:
            scan.replies.append(outcome)
    scan.history_id = new_history_id
    await _save_history_id(sender, new_history_id)
    return scan
