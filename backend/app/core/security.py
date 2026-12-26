"""Outbound safety guardrails and PII scrubbing.

Every real send must hold a `SendPermit`, and the only way to get one is `OutboundGuard.acquire()`, which
checks, in order:

  1. DRY_RUN_MODE is off
  2. the global outbound kill-switch is not engaged
  3. we are inside the send window (local time, optional weekdays-only)
  4. the outreach row was approved by a human (HITL) and is in an approvable status
  5. neither the contact nor the company is marked do-not-contact
  6. the Gmail thread has not been killed by a reply, and no inbound reply exists on it
  7. the sequence limit (initial + Day 4 + Day 10) is not exceeded
  8. a daily-cap slot can be reserved atomically in Redis (seeded from Postgres, so a Redis flush cannot
     reset the count)

`gmail_service.send()` refuses to send without a valid, unused permit for the same inbox.
"""

from __future__ import annotations

import asyncio
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from enum import Enum
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import MAX_EMAILS_PER_THREAD, Settings, settings as default_settings
from app.models.entities import (
    OUTBOUND_PAUSED_FLAG,
    Company,
    Contact,
    EmailMessage,
    EmailThread,
    MessageDirection,
    Outreach,
    OutreachStatus,
    ReplyClassification,
    SystemFlag,
    ThreadStatus,
)

REDIS_PREFIX = "jobpilot"
_PAUSED_KEY = f"{REDIS_PREFIX}:outbound_paused"
PERMIT_TTL = timedelta(minutes=5)

# --------------------------------------------------------------------------------------------------
# PII scrubbing (for logs, traces and anything sent to third-party observability)
# --------------------------------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\s().-]{8,}\d)(?!\w)")
_BEARER_RE = re.compile(r"(?i)\b(bearer|token|api[_-]?key|authorization)([\"'\s:=]+)([A-Za-z0-9._\-]{12,})")


def scrub_pii(text: str | None) -> str | None:
    """Mask emails (keep first char + domain), phone numbers and credentials."""
    if not text:
        return text
    text = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", text)
    text = _PHONE_RE.sub("[phone]", text)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)


# --------------------------------------------------------------------------------------------------
# Redis (one client per event loop; Celery runs each task in a fresh loop)
# --------------------------------------------------------------------------------------------------

_redis_clients: dict[int, tuple[asyncio.AbstractEventLoop, Redis]] = {}


def get_redis(settings: Settings | None = None) -> Redis:
    loop = asyncio.get_running_loop()
    cached = _redis_clients.get(id(loop))
    if cached is not None and cached[0] is loop:
        return cached[1]
    client = Redis.from_url(
        (settings or default_settings).redis_url,
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=5,
    )
    # Drop clients belonging to loops that have since closed.
    for key, (old_loop, _) in list(_redis_clients.items()):
        if old_loop.is_closed():
            del _redis_clients[key]
    _redis_clients[id(loop)] = (loop, client)
    return client


async def close_redis() -> None:
    """Close the current event loop's client (Celery tasks end their loop after each run)."""
    entry = _redis_clients.pop(id(asyncio.get_running_loop()), None)
    if entry is not None:
        await entry[1].aclose()


# Reserve one slot: returns the new count, or -1 if the cap would be exceeded (count unchanged).
_RESERVE_LUA = """
redis.call('SET', KEYS[1], ARGV[3], 'NX', 'EX', ARGV[2])
local c = redis.call('INCR', KEYS[1])
if c > tonumber(ARGV[1]) then
  redis.call('DECR', KEYS[1])
  return -1
end
return c
"""


# --------------------------------------------------------------------------------------------------
# Guard
# --------------------------------------------------------------------------------------------------


class BlockReason(str, Enum):
    DRY_RUN = "dry_run"
    PAUSED = "outbound_paused"
    OUTSIDE_WINDOW = "outside_send_window"
    NOT_APPROVED = "not_human_approved"
    BAD_STATUS = "outreach_status_not_sendable"
    DO_NOT_CONTACT = "do_not_contact"
    THREAD_KILLED = "thread_killed_by_reply"
    SEQUENCE_LIMIT = "sequence_limit_reached"
    DAILY_CAP = "daily_cap_reached"
    INBOX_MISMATCH = "sender_inbox_mismatch"


class OutboundBlocked(Exception):
    def __init__(self, reason: BlockReason, detail: str = "") -> None:
        super().__init__(f"{reason.value}: {detail}" if detail else reason.value)
        self.reason = reason
        self.detail = detail


_PERMIT_SEAL = object()


@dataclass(eq=False)
class SendPermit:
    outreach_id: int
    inbox: str
    day_key: str
    slot: int
    issued_at: datetime
    _seal: object = field(repr=False)
    _used: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if self._seal is not _PERMIT_SEAL:
            raise TypeError("SendPermit can only be issued by OutboundGuard.acquire()")

    def consume(self, *, inbox: str, outreach_id: int) -> None:
        """Called by gmail_service immediately before the API call. Single use, short-lived."""
        if self._used:
            raise OutboundBlocked(BlockReason.NOT_APPROVED, "send permit already used")
        if datetime.now(timezone.utc) - self.issued_at > PERMIT_TTL:
            raise OutboundBlocked(BlockReason.NOT_APPROVED, "send permit expired; re-acquire")
        if inbox.lower() != self.inbox.lower() or outreach_id != self.outreach_id:
            raise OutboundBlocked(BlockReason.INBOX_MISMATCH, "permit was issued for a different inbox/outreach")
        self._used = True


_SENDABLE = {OutreachStatus.APPROVED, OutreachStatus.SCHEDULED}


class OutboundGuard:
    def __init__(self, settings: Settings | None = None, redis: Redis | None = None) -> None:
        self.settings = settings or default_settings
        self._redis = redis
        self.tz = ZoneInfo(self.settings.timezone)

    @property
    def redis(self) -> Redis:
        return self._redis or get_redis(self.settings)

    # --- kill-switches ---------------------------------------------------------------------------

    async def is_outbound_paused(self, session: AsyncSession) -> bool:
        try:
            if await self.redis.get(_PAUSED_KEY) == "1":
                return True
        except Exception:
            pass  # Fall back to Postgres SystemFlag (the durable source of truth)
        flag = await session.get(SystemFlag, OUTBOUND_PAUSED_FLAG)
        return bool(flag and flag.value.get("paused"))

    async def set_outbound_paused(self, session: AsyncSession, paused: bool, reason: str = "") -> None:
        flag = await session.get(SystemFlag, OUTBOUND_PAUSED_FLAG)
        value = {"paused": paused, "reason": reason, "at": datetime.now(timezone.utc).isoformat()}
        if flag is None:
            session.add(SystemFlag(key=OUTBOUND_PAUSED_FLAG, value=value))
        else:
            flag.value = value
        await session.flush()
        try:
            if paused:
                await self.redis.set(_PAUSED_KEY, "1")
            else:
                await self.redis.delete(_PAUSED_KEY)
        except Exception:
            pass  # Postgres already recorded the pause/resume state

    @staticmethod
    def thread_kill_key(gmail_thread_id: str) -> str:
        return f"{REDIS_PREFIX}:thread_killed:{gmail_thread_id}"

    async def mark_thread_killed(self, gmail_thread_id: str) -> None:
        """Instant, DB-independent marker checked before every send on that thread."""
        await self.redis.set(self.thread_kill_key(gmail_thread_id), "1", ex=int(timedelta(days=90).total_seconds()))

    # --- send window & jitter ----------------------------------------------------------------------

    def local_now(self, now: datetime | None = None) -> datetime:
        return (now or datetime.now(timezone.utc)).astimezone(self.tz)

    def in_send_window(self, now: datetime | None = None) -> bool:
        local = self.local_now(now)
        if self.settings.send_weekdays_only and local.weekday() >= 5:
            return False
        return self.settings.send_window_start_hour <= local.hour < self.settings.send_window_end_hour

    def next_window_start(self, now: datetime | None = None) -> datetime:
        """Earliest moment >= now that is inside the send window (UTC)."""
        local = self.local_now(now)
        if self.in_send_window(local):
            return local.astimezone(timezone.utc)
        candidate = local
        for _ in range(8):
            start = datetime.combine(candidate.date(), time(self.settings.send_window_start_hour), self.tz)
            if start >= local and self.in_send_window(start):
                return start.astimezone(timezone.utc)
            candidate = datetime.combine(candidate.date() + timedelta(days=1), time(0), self.tz)
        raise RuntimeError("Send window configuration admits no valid time")

    def jitter_seconds(self) -> int:
        lo, hi = self.settings.send_jitter_min_seconds, self.settings.send_jitter_max_seconds
        return lo + secrets.randbelow(hi - lo + 1)

    def schedule_time(self, earliest: datetime) -> datetime:
        """`earliest` plus random jitter, pushed into the send window if needed."""
        jittered = earliest + timedelta(seconds=self.jitter_seconds())
        start = self.next_window_start(jittered)
        if start > jittered:  # window opened later: add fresh jitter so sends don't bunch at the opening
            start += timedelta(seconds=self.jitter_seconds())
        return start

    # --- daily cap ---------------------------------------------------------------------------------

    def _day_key(self, inbox: str, now: datetime | None = None) -> tuple[str, str]:
        day = self.local_now(now).date().isoformat()
        return day, f"{REDIS_PREFIX}:sends:{inbox.lower()}:{day}"

    async def sends_today_db(self, session: AsyncSession, inbox: str, now: datetime | None = None) -> int:
        local = self.local_now(now)
        day_start = datetime.combine(local.date(), time(0), self.tz).astimezone(timezone.utc)
        stmt = select(func.count(Outreach.id)).where(
            func.lower(Outreach.sender_inbox) == inbox.lower(),
            Outreach.sent_at >= day_start,
            Outreach.sent_at < day_start + timedelta(days=1),
        )
        return int((await session.execute(stmt)).scalar_one())

    async def sends_today(self, session: AsyncSession, inbox: str) -> int:
        _, key = self._day_key(inbox)
        cached: str | None = None
        try:
            cached = await self.redis.get(key)
        except Exception:
            pass  # Redis unavailable: count from Postgres
        db_count = await self.sends_today_db(session, inbox)
        return max(int(cached or 0), db_count)

    async def _reserve_slot(self, session: AsyncSession, inbox: str) -> tuple[str, int]:
        day, key = self._day_key(inbox)
        db_count = await self.sends_today_db(session, inbox)
        slot = await self.redis.eval(  # type: ignore[misc]
            _RESERVE_LUA, 1, key, self.settings.daily_send_cap, int(timedelta(days=2).total_seconds()), db_count
        )
        if int(slot) < 0:
            raise OutboundBlocked(BlockReason.DAILY_CAP, f"{self.settings.daily_send_cap}/day reached for {inbox}")
        return day, int(slot)

    async def release(self, permit: SendPermit) -> None:
        """Give the slot back when the send failed before reaching Gmail."""
        key = f"{REDIS_PREFIX}:sends:{permit.inbox.lower()}:{permit.day_key}"
        await self.redis.decr(key)

    # --- the gate ----------------------------------------------------------------------------------

    async def acquire(self, session: AsyncSession, outreach_id: int, *, now: datetime | None = None) -> SendPermit:
        if self.settings.dry_run_mode:
            raise OutboundBlocked(BlockReason.DRY_RUN, "DRY_RUN_MODE=true; create a draft instead")
        if await self.is_outbound_paused(session):
            raise OutboundBlocked(BlockReason.PAUSED)
        if not self.in_send_window(now):
            raise OutboundBlocked(BlockReason.OUTSIDE_WINDOW, f"next window opens {self.next_window_start(now)}")

        row = (
            await session.execute(
                select(Outreach, Contact, Company)
                .join(Contact, Contact.id == Outreach.contact_id)
                .join(Company, Company.id == Contact.company_id)
                .where(Outreach.id == outreach_id)
                .with_for_update(of=Outreach)
            )
        ).one_or_none()
        if row is None:
            raise OutboundBlocked(BlockReason.BAD_STATUS, f"outreach {outreach_id} not found")
        outreach, contact, company = row

        if outreach.approved_at is None:
            raise OutboundBlocked(BlockReason.NOT_APPROVED)
        if outreach.status not in _SENDABLE:
            raise OutboundBlocked(BlockReason.BAD_STATUS, outreach.status.value)
        if outreach.dry_run:
            raise OutboundBlocked(BlockReason.DRY_RUN, "outreach row was created in dry-run mode")
        if self.settings.gmail_sender_email and outreach.sender_inbox.lower() != self.settings.gmail_sender_email.lower():
            raise OutboundBlocked(BlockReason.INBOX_MISMATCH)
        if contact.do_not_contact or company.do_not_contact:
            raise OutboundBlocked(BlockReason.DO_NOT_CONTACT, contact.do_not_contact_reason or "")

        await self._check_thread(session, outreach)

        sent_in_sequence = (
            await session.execute(
                select(func.count(Outreach.id)).where(
                    Outreach.job_id == outreach.job_id,
                    Outreach.contact_id == outreach.contact_id,
                    Outreach.sent_at.is_not(None),
                )
            )
        ).scalar_one()
        if sent_in_sequence >= MAX_EMAILS_PER_THREAD:
            raise OutboundBlocked(BlockReason.SEQUENCE_LIMIT)

        day, slot = await self._reserve_slot(session, outreach.sender_inbox)
        return SendPermit(
            outreach_id=outreach.id,
            inbox=outreach.sender_inbox,
            day_key=day,
            slot=slot,
            issued_at=datetime.now(timezone.utc),
            _seal=_PERMIT_SEAL,
        )

    async def _check_thread(self, session: AsyncSession, outreach: Outreach) -> None:
        gmail_thread_id = outreach.gmail_thread_id
        thread: EmailThread | None = None
        if outreach.thread_id is not None:
            thread = await session.get(EmailThread, outreach.thread_id)
            gmail_thread_id = gmail_thread_id or (thread.gmail_thread_id if thread else None)
        if gmail_thread_id and await self.redis.exists(self.thread_kill_key(gmail_thread_id)):
            raise OutboundBlocked(BlockReason.THREAD_KILLED, "reply kill-switch marker present")
        if thread is not None:
            if thread.kill_switch_triggered_at is not None or thread.status != ThreadStatus.ACTIVE:
                raise OutboundBlocked(BlockReason.THREAD_KILLED, thread.status.value)
            inbound = (
                await session.execute(
                    select(func.count(EmailMessage.id)).where(
                        EmailMessage.thread_id == thread.id,
                        EmailMessage.direction == MessageDirection.INBOUND,
                        # Only out-of-office auto-replies let the sequence continue. Unclassified messages
                        # (NULL) block too: fail safe while classification is pending or failed.
                        EmailMessage.classification.is_distinct_from(ReplyClassification.AUTO_REPLY_OOO),
                    )
                )
            ).scalar_one()
            if inbound:
                raise OutboundBlocked(BlockReason.THREAD_KILLED, "thread has an inbound reply")
