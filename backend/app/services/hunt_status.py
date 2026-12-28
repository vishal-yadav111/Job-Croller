"""Live hunt status tracker (in-memory + best-effort Redis persistence).

Lets the Dashboard show what a hunt is currently polling, how many jobs were fetched/saved/filtered,
and a sample of accepted & rejected jobs with exact rejection reasons.
"""

from __future__ import annotations

import json
import logging
from contextlib import suppress
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger(__name__)

STATUS_KEY = "jobpilot:hunt_status"
MAX_ACCEPTED = 40
MAX_REJECTED = 80


def _empty() -> dict[str, Any]:
    return {
        "running": False,
        "trigger": None,
        "started_at": None,
        "finished_at": None,
        "sources": {},
        "totals": {
            "fetched_total": 0,
            "new_jobs": 0,
            "already_known": 0,
            "filtered_out": 0,
            "too_old": 0,
            "duplicates_in_batch": 0,
            "errors": 0,
        },
        "accepted": [],
        "rejected": [],
        "errors": [],
        "skipped_sources": [],
    }


_state: dict[str, Any] = _empty()


async def _persist() -> None:
    try:
        from app.core.security import get_redis

        await get_redis().set(STATUS_KEY, json.dumps(_state, default=str), ex=60 * 60 * 24 * 7)
    except Exception:
        pass


async def begin_hunt(trigger: str = "manual", planned_sources: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    from app.core.events import publish_event

    global _state
    _state = _empty()
    _state["running"] = True
    _state["trigger"] = trigger
    _state["started_at"] = datetime.now(timezone.utc).isoformat()
    for source, board in planned_sources or []:
        key = f"{source}:{board}"
        _state["sources"][key] = {"source": source, "board": board, "status": "running", "fetched": 0, "error": None}
    await _persist()
    await publish_event("hunt_started", trigger=trigger, sources=len(_state["sources"]))
    return get_hunt_status()


async def record_source(source: str, board: str, *, fetched: int = 0, error: str | None = None) -> None:
    from app.core.events import publish_event

    key = f"{source}:{board}"
    _state["sources"][key] = {
        "source": source,
        "board": board,
        "status": "error" if error else "ok",
        "fetched": fetched,
        "error": error[:300] if error else None,
    }
    _state["totals"]["fetched_total"] = sum(int(s.get("fetched", 0)) for s in _state["sources"].values())
    if error:
        _state["errors"].append({"source": source, "board": board, "error": error[:300]})
        _state["totals"]["errors"] = len(_state["errors"])
    await publish_event("hunt_progress", source=source, board=board, fetched=fetched, error=bool(error))


def append_rejected_batch(items: list[dict[str, str]]) -> None:
    if not items:
        return
    combined = items + _state["rejected"]
    _state["rejected"] = combined[:MAX_REJECTED]


def record_pipeline_rejections(items: list[dict[str, str]]) -> None:
    if not items:
        return
    combined = items + _state["rejected"]
    _state["rejected"] = combined[:MAX_REJECTED]
    _state["totals"]["filtered_out"] = int(_state["totals"].get("filtered_out", 0)) + len(items)


async def finish_hunt(
    *,
    fetched_total: int,
    new_jobs: int,
    already_known: int,
    filtered_out: int,
    too_old: int,
    duplicates_in_batch: int,
    skipped_sources: list[str],
    errors: list[dict[str, str]],
    accepted: list[dict[str, Any]],
    rejected: list[dict[str, str]],
) -> dict[str, Any]:
    _state["running"] = False
    _state["finished_at"] = datetime.now(timezone.utc).isoformat()
    _state["totals"] = {
        "fetched_total": fetched_total,
        "new_jobs": new_jobs,
        "already_known": already_known,
        "filtered_out": filtered_out,
        "too_old": too_old,
        "duplicates_in_batch": duplicates_in_batch,
        "errors": len(errors),
    }
    _state["skipped_sources"] = list(skipped_sources)
    _state["errors"] = list(errors)[:40]
    _state["accepted"] = accepted[:MAX_ACCEPTED]
    _state["rejected"] = rejected[:MAX_REJECTED]
    await _persist()
    return get_hunt_status()


def get_hunt_status() -> dict[str, Any]:
    return deepcopy(_state)


async def load_hunt_status() -> dict[str, Any]:
    if _state.get("started_at") or _state.get("running"):
        return get_hunt_status()
    with suppress(Exception):
        from app.core.security import get_redis

        raw = await get_redis().get(STATUS_KEY)
        if raw:
            return json.loads(raw)
    return get_hunt_status()
