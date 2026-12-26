"""Dashboard events over Redis pub/sub. Workers publish; the API's /ws/events forwards them to browsers.

Events are notifications only ("something changed, refetch"); the database stays the source of truth, so a
missed event never loses data.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from app.core.security import get_redis

log = logging.getLogger(__name__)

CHANNEL = "jobpilot:events"


async def publish_event(event_type: str, **data: Any) -> None:
    payload = {"type": event_type, "at": datetime.now(timezone.utc).isoformat(), **data}
    try:
        await get_redis().publish(CHANNEL, json.dumps(payload, default=str))
    except Exception:  # the dashboard is best-effort; never fail a send or a pipeline over it
        log.debug("Could not publish event %s", event_type, exc_info=True)
