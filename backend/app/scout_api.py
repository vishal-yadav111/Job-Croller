"""AI scout routes: status of the assistants, run history, run now, and connector config snippets."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import select

from app.core.config import settings
from app.core.database import session_scope
from app.models.entities import Company, Job, JobSource, ScoutRun

router = APIRouter()


def _iso(v: Any) -> str | None:
    return v.isoformat() if v else None


@router.get("/api/scout/status")
async def scout_status() -> dict[str, Any]:
    from app.core.security import get_redis
    from app.services.ai_scout import LOCK_KEY, agents_status, snippets

    running = False
    try:
        running = bool(await get_redis().exists(LOCK_KEY))
    except Exception:
        pass
    return {
        "enabled": settings.ai_scout_enabled,
        "hour": settings.ai_scout_hour,
        "timezone": settings.timezone,
        "max_new_jobs": settings.ai_scout_max_new_jobs,
        "agents": agents_status(),
        "running": running,
        "snippets": snippets(),
    }


@router.get("/api/scout/runs")
async def scout_runs(limit: int = 20) -> dict[str, Any]:
    async with session_scope() as session:
        runs = (await session.scalars(select(ScoutRun).order_by(ScoutRun.id.desc()).limit(max(1, min(limit, 100))))).all()
        ids = [r.id for r in runs]
        jobs = (
            await session.execute(
                select(Job.id, Job.title, Company.name, Job.fit_rationale, Job.status)
                .join(Company)
                .where(Job.source == JobSource.AI_SCOUT)
                .order_by(Job.id.desc())
                .limit(500)
            )
        ).all()
    by_run: dict[int, list[dict[str, Any]]] = {}
    for jid, title, company, rationale, status in jobs:
        rid = (rationale or {}).get("scout_run_id")
        if rid in ids:
            by_run.setdefault(rid, []).append({"job_id": jid, "title": title, "company": company, "status": getattr(status, "value", status)})
    return {"runs": [
        {
            "id": r.id, "agent": r.agent, "trigger": r.trigger, "status": r.status, "jobs_added": r.jobs_added,
            "jobs_rejected": r.jobs_rejected, "summary": r.summary, "error": r.error, "cost_usd": r.cost_usd,
            "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at), "jobs": by_run.get(r.id, []),
        }
        for r in runs
    ]}


class RunIn(BaseModel):
    agent: Literal["claude", "codex", "gemini"] | None = None


@router.post("/api/scout/run", status_code=202)
async def scout_run(body: RunIn | None = None) -> dict[str, Any]:
    from app.core.security import get_redis
    from app.services.ai_scout import LOCK_KEY, find_cli, launch_background

    agent = body.agent if body else None
    if agent and not find_cli(agent):
        raise HTTPException(409, f"{agent} is not installed on this computer")
    if not agent and not any(find_cli(a) for a in settings.ai_scout_agents):
        raise HTTPException(409, "No AI CLI installed. Install Claude Code, Codex or Gemini CLI (see the AI scout page).")
    try:
        if await get_redis().exists(LOCK_KEY):
            raise HTTPException(409, "The AI scout is already running")
    except HTTPException:
        raise
    except Exception:
        pass
    return {"pid": launch_background("manual", agent), "agent": agent or "all installed"}
