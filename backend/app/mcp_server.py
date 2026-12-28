"""JobPilot connector (MCP server, stdio) for Claude Code / Claude Desktop, Codex (ChatGPT) and Gemini CLI.

Run:  python -m app.mcp_server        (the AI app starts it; it talks MCP over stdin/stdout)

What an assistant can do through it:
  read      your search criteria, a professional summary of your profile (no email / phone), your best-fit
            jobs, one job's details, your applications, your LinkedIn to-do list
  check     whether a job it found fits your rules (role, seniority, years asked, location, stack)
  add       a job it found on the web. JobPilot re-checks it first: the posting must be recent, pass your
            rules, and (for company pages / ATS links) the link must still be live. Job boards that forbid
            automation (LinkedIn, Naukri ...) are never opened; their links are stored as given.
  draft     LinkedIn notes for a job (you send them yourself)
  record    applications you made yourself, and a scout report

What it cannot do: send email, approve outreach, submit applications, log in anywhere. There are no tools for it.
"""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

# stdout carries the MCP protocol: every log line must go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

from mcp.server.mcpserver import MCPServer  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from app.core.config import settings  # noqa: E402

log = logging.getLogger("jobpilot.mcp")

RUN_ID = int(os.environ["JOBPILOT_SCOUT_RUN_ID"]) if os.environ.get("JOBPILOT_SCOUT_RUN_ID", "").isdigit() else None
AGENT = os.environ.get("JOBPILOT_SCOUT_AGENT", "interactive")
_added_this_session = 0

server = MCPServer(
    name="jobpilot",
    title="JobPilot",
    version="1.0.0",
    instructions=(
        "JobPilot is the user's personal job-search system (Full Stack / Backend / Frontend / AI roles, India). "
        "Start with get_search_criteria and get_candidate_summary. Use web search to find real, recent postings; "
        "call check_job_fit before add_job. Never invent jobs, links or dates. Do not open LinkedIn, Naukri, "
        "Indeed, Glassdoor or Wellfound pages (their terms forbid automation); search results that point there "
        "may be added with the details shown in the search result. You cannot send messages or submit "
        "applications; the user does that."
    ),
)


# --------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------


def _profile() -> Any:
    from app.agents.langchain_rag import load_profile

    return load_profile()


async def _bump_run(**incr: int) -> None:
    if RUN_ID is None:
        return
    from app.core.database import session_scope
    from app.models.entities import ScoutRun

    async with session_scope() as session:
        values = {k: getattr(ScoutRun, k) + v for k, v in incr.items()}
        await session.execute(update(ScoutRun).where(ScoutRun.id == RUN_ID).values(**values))


def _parse_posted(value: str | None) -> datetime | None:
    if not value:
        return None
    from app.services.ats_connectors import _parse_dt, parse_relative_age

    value = value.strip()
    if value.lower() in ("today", "just now", "now"):
        return datetime.now(timezone.utc)
    if value.lower() == "yesterday":
        return datetime.now(timezone.utc) - timedelta(days=1)
    return _parse_dt(value) or parse_relative_age(value if "ago" in value.lower() else f"{value} ago")


def _normalize(url: str, title: str, company: str, location: str | None, description: str, posted: datetime | None):
    from app.models.entities import JobSource
    from app.services.apply_targets import application_url, canonical_url, is_supported
    from app.services.ats_connectors import build_job, detect_remote_type

    return build_job(
        source=JobSource.AI_SCOUT,
        source_job_id=canonical_url(url)[:250],
        source_url=url,
        apply_url=application_url(url) if is_supported(url) else url,
        company_name=company.strip(),
        title=title.strip(),
        jd_text=description.strip() or title,
        location=location,
        remote_type=detect_remote_type(location, title, description[:400]),
        posted_at=posted,
    )


def _brief(nj: Any):
    from app.apply_api import _brief_of

    return _brief_of(nj)


async def verify_link(url: str) -> tuple[bool | None, str]:
    """(True live / False dead / None not checked, note). Never opens job boards that forbid automation."""
    import httpx

    from app.models.entities import ATSType
    from app.services.apply_targets import is_blocked, parse_ats_url
    from app.services.ats_connectors import USER_AGENT

    if is_blocked(url):
        return None, "job-board link kept as given (JobPilot does not open that site)"
    ref = parse_ats_url(url)
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as c:
            if ref and ref.ats is ATSType.GREENHOUSE:
                r = await c.get(f"https://boards-api.greenhouse.io/v1/boards/{ref.board}/jobs/{ref.job_id}")
            elif ref and ref.ats is ATSType.LEVER:
                r = await c.get(f"https://api.lever.co/v0/postings/{ref.board}/{ref.job_id}")
            elif ref and ref.ats is ATSType.ASHBY:
                r = await c.get(f"https://api.ashbyhq.com/posting-api/job-board/{ref.board}")
                if r.status_code == 200:
                    ids = {str(j.get("id", "")).lower() for j in r.json().get("jobs", [])}
                    return (True, "open on Ashby") if ref.job_id in ids else (False, "no longer listed on the Ashby board")
            else:
                r = await c.get(url)
    except httpx.HTTPError as exc:
        return None, f"could not check the link ({type(exc).__name__})"
    if r.status_code < 400:
        return True, "link is live"
    if r.status_code in (404, 410):
        return False, "the posting is gone (HTTP 404)"
    return None, f"could not check the link (HTTP {r.status_code})"


# --------------------------------------------------------------------------------------------------
# Read
# --------------------------------------------------------------------------------------------------


@server.tool()
async def get_search_criteria() -> dict[str, Any]:
    """What JobPilot hunts for: role families, tech domains, experience band, max posting age, locations, exclusions."""
    from app.services.criteria import search_criteria

    return search_criteria(settings)


@server.tool()
async def get_candidate_summary() -> dict[str, Any]:
    """The candidate's professional summary: headline, years of experience, location, target roles, skills and
    projects with verified results. Contact details are not included."""
    p = _profile()
    return {
        "headline": p.headline,
        "years_experience": p.years_experience,
        "location": p.location.get("current"),
        "open_to_remote": p.location.get("open_to_remote"),
        "target_roles": p.target_roles,
        "skills": p.skills,
        "projects": [
            {"name": e.name, "summary": e.summary, "tech_stack": e.tech_stack, "verified_results": e.verified_claims}
            for e in p.evidence_bank
        ],
    }


@server.tool()
async def list_best_jobs(limit: int = 20, include_unreviewed: bool = False) -> dict[str, Any]:
    """Jobs already in JobPilot that are worth applying to, best first, with the fit verdict and application
    status. Use it to avoid adding duplicates and to answer 'what should I apply to?'."""
    from app.apply_api import list_applications

    data = await list_applications(view="todo", include_unreviewed=include_unreviewed, limit=max(1, min(limit, 100)))
    return {"jobs": [
        {k: item[k] for k in ("job_id", "title", "company", "location", "remote_type", "fit", "open_url", "can_autofill", "application", "posted_at")}
        for item in data["items"]
    ]}


@server.tool()
async def get_job(job_id: int) -> dict[str, Any]:
    """One job: details, description excerpt, fit verdict, application status and LinkedIn to-dos."""
    from app.apply_api import _app_row
    from app.core.database import session_scope
    from app.models.entities import Application, Company, Job, LinkedInTask

    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
        if row is None:
            return {"error": f"job {job_id} not found"}
        job, company = row
        app = await session.scalar(select(Application).where(Application.job_id == job_id))
        tasks = (await session.scalars(select(LinkedInTask).where(LinkedInTask.job_id == job_id))).all()
        out = _app_row(job, company, app)
        out["description_excerpt"] = (job.jd_text or "")[:4000]
        out["tech_stack"] = job.tech_stack
        out["years_required"] = job.min_years_required
        out["linkedin_tasks"] = [{"id": t.id, "role": t.target_role, "status": t.status.value} for t in tasks]
    return out


@server.tool()
async def list_my_applications(view: Literal["applied", "todo", "skipped", "all"] = "applied", limit: int = 50) -> dict[str, Any]:
    """Applications the user has made (or is working on), newest first."""
    from app.apply_api import list_applications

    data = await list_applications(view=view, include_unreviewed=False, limit=max(1, min(limit, 200)))
    return {"counts": data["counts"], "items": [
        {k: i[k] for k in ("job_id", "title", "company", "fit", "application")} for i in data["items"]
    ]}


@server.tool()
async def list_linkedin_todo() -> dict[str, Any]:
    """LinkedIn messages that are due for the user to send by hand (drafts, who to contact, reminders)."""
    from app.linkedin_api import list_tasks

    data = await list_tasks(view="todo", job_id=None)
    return {"stats": data["stats"], "items": [
        {k: t[k] for k in ("id", "job", "target_role", "status", "next", "search_url", "connection_note")} for t in data["items"][:30]
    ]}


# --------------------------------------------------------------------------------------------------
# Check / add
# --------------------------------------------------------------------------------------------------


@server.tool()
async def check_job_fit(title: str, company: str, url: str, description: str = "", location: str = "",
                        posted: str = "") -> dict[str, Any]:
    """Would this job pass the user's rules? (target role, not senior, years asked within the limit, location open
    to India, tech stack, posted recently). Pass the description text you saw, and the posted date if shown
    (ISO date or '3 days ago'). Nothing is saved."""
    from app.agents.orchestrator_graph import deterministic_fit

    posted_at = _parse_posted(posted)
    nj = _normalize(url, title, company, location or None, description, posted_at)
    passed, reason = deterministic_fit(_brief(nj), _profile(), settings)
    if passed and posted_at and posted_at < datetime.now(timezone.utc) - timedelta(days=settings.max_job_age_days):
        passed, reason = False, f"posted more than {settings.max_job_age_days} days ago"
    return {"passes": passed, "reason": reason, "years_required": nj.years.min_years, "tech_stack": list(nj.tech_stack),
            "remote_type": nj.remote_type.value}


@server.tool()
async def add_job(title: str, company: str, url: str, description: str, location: str = "", posted: str = "") -> dict[str, Any]:
    """Save a job you found so it appears on the user's Apply list. Use the exact details from the posting or
    search result; never guess. `description` = the description or snippet you read (at least a sentence).
    JobPilot re-checks the rules and the link before saving and tells you why if it refuses."""
    global _added_this_session
    from app.agents.adk_agents.hunter_agent import persist_jobs
    from app.agents.orchestrator_graph import deterministic_fit
    from app.core.database import session_scope
    from app.models.entities import Job
    from app.services.apply_targets import is_supported

    async def refuse(reason: str) -> dict[str, Any]:
        await _bump_run(jobs_rejected=1)
        return {"added": False, "reason": reason}

    if _added_this_session >= settings.ai_scout_max_new_jobs:
        return {"added": False, "reason": f"limit of {settings.ai_scout_max_new_jobs} new jobs for this session reached"}
    if not url.startswith(("http://", "https://")) or len(title.strip()) < 3 or not company.strip():
        return await refuse("need a real URL, title and company")
    if len(description.strip()) < 30:
        return await refuse("description too short: include the text you read about the job")

    posted_at = _parse_posted(posted)
    if posted_at and posted_at < datetime.now(timezone.utc) - timedelta(days=settings.max_job_age_days):
        return await refuse(f"posted more than {settings.max_job_age_days} days ago")
    nj = _normalize(url, title, company, location or None, description, posted_at or datetime.now(timezone.utc))
    passed, reason = deterministic_fit(_brief(nj), _profile(), settings)
    if not passed:
        return await refuse(f"does not fit the rules: {reason}")
    live, note = await verify_link(url)
    if live is False:
        return await refuse(note)

    async with session_scope() as session:
        new_ids, _ = await persist_jobs(session, [nj])
        if not new_ids:
            existing = await session.scalar(select(Job.id).where(Job.dedup_hash == nj.dedup_hash))
            return {"added": False, "duplicate_of": existing, "reason": "already in JobPilot"}
        job = await session.get(Job, new_ids[0])
        job.deterministic_pass = True
        job.fit_rationale = {**(job.fit_rationale or {}), "found_by": AGENT, "scout_run_id": RUN_ID,
                             "link_check": note, "posted_date_given": bool(posted_at)}
    _added_this_session += 1
    await _bump_run(jobs_added=1)
    return {"added": True, "job_id": new_ids[0], "link_check": note, "can_autofill": is_supported(url),
            "next": "JobPilot's AI fit check and outreach drafts run on it automatically."}


# --------------------------------------------------------------------------------------------------
# Draft / record
# --------------------------------------------------------------------------------------------------


@server.tool()
async def draft_linkedin_messages(job_id: int) -> dict[str, Any]:
    """Who to contact at the company on LinkedIn and drafted notes/messages. The user sends them by hand."""
    from app.linkedin_api import draft_for_job

    data = await draft_for_job(job_id, None)
    return {"tasks": [{k: t[k] for k in ("id", "target_role", "search_url", "connection_note", "message_after_accept")} for t in data["tasks"]]}


@server.tool()
async def record_application(job_id: int, status: Literal["submitted", "skipped"], reason: str = "") -> dict[str, Any]:
    """Record that the user applied to (or decided to skip) a job. Only call this when the user says so."""
    from app.apply_api import StatusIn, set_application_status

    row = await set_application_status(job_id, StatusIn(status=status, reason=reason or None))
    return {"job_id": job_id, "application": row["application"]}


@server.tool()
async def save_scout_report(summary_markdown: str) -> dict[str, Any]:
    """Save your report for the user: the jobs you added and why they fit, companies hiring, and anything you
    could not verify. Shown on the JobPilot 'AI scout' page."""
    from app.core.database import session_scope
    from app.models.entities import ScoutRun

    text = summary_markdown.strip()[:20000]
    async with session_scope() as session:
        if RUN_ID is not None:
            await session.execute(update(ScoutRun).where(ScoutRun.id == RUN_ID).values(summary=text))
            run_id = RUN_ID
        else:
            run = ScoutRun(agent=AGENT, trigger="chat", status="ok", summary=text, finished_at=datetime.now(timezone.utc))
            session.add(run)
            await session.flush()
            run_id = run.id
    return {"saved": True, "run_id": run_id}


def main() -> None:
    from app.core import aio

    aio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
