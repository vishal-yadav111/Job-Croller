"""Dashboard events over Redis pub/sub, with in-process fallback when Redis is unavailable.

Events are notifications only ("something changed, refetch"); the database stays the source of truth, so a
missed event never loses data.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from app.core.security import get_redis

log = logging.getLogger(__name__)

CHANNEL = "jobpilot:events"

_local_subscribers: set[asyncio.Queue[str]] = set()


def subscribe_local() -> asyncio.Queue[str]:
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
    _local_subscribers.add(queue)
    return queue


def unsubscribe_local(queue: asyncio.Queue[str]) -> None:
    _local_subscribers.discard(queue)


def _fanout_local(encoded: str) -> None:
    for q in list(_local_subscribers):
        if q.full():
            with suppress(asyncio.QueueEmpty):
                q.get_nowait()
        with suppress(asyncio.QueueFull):
            q.put_nowait(encoded)


async def publish_event(event_type: str, **data: Any) -> None:
    payload = {"type": event_type, "at": datetime.now(timezone.utc).isoformat(), **data}
    encoded = json.dumps(payload, default=str)
    _fanout_local(encoded)
    try:
        await get_redis().publish(CHANNEL, encoded)
    except Exception:  # the dashboard is best-effort; never fail a send or a pipeline over it
        log.debug("Could not publish event %s to Redis (delivered locally)", event_type)
