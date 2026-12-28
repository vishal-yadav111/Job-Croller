"""Hunter Agent: discovers and normalises developer roles from public ATS boards, RSS and search APIs.

Two entry points:
  * `run_hunt()`: the scheduled path. Pure code (ats_connectors.fetch_all + Postgres upsert), no LLM
    tokens. Returns the ids of newly inserted jobs; the worker starts one orchestrator thread per id.
  * The ADK `hunter_agent`: on-demand board discovery. Given company names, it guesses board slugs and
    probes the public Greenhouse / Lever / Ashby / Workable APIs to find which ones have open boards, then
    returns ready-to-paste *_BOARDS config entries. It never scrapes or logs in anywhere.

Dedup: `jobs.dedup_hash` (company key | normalised title | normalised location) and
(source, source_job_id) are unique; inserts use ON CONFLICT DO NOTHING so re-polling is idempotent.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.adk_agents._runtime import AgentRun, gen_config, run_agent
from app.core.config import Settings, settings as default_settings
from app.models.entities import Company, Job, PipelineStatus
from app.models.schemas import BoardDiscovery, FetchReport, NormalizedJob
from app.services.ats_connectors import SourceNotFound, fetch_all, get_json, make_http_client

log = logging.getLogger(__name__)

OUTPUT_KEY = "board_discovery"


# --------------------------------------------------------------------------------------------------
# Scheduled hunt (no LLM)
# --------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class HuntResult:
    new_job_ids: list[int] = field(default_factory=list)
    already_known: int = 0
    fetched_total: int = 0
    filtered_out: int = 0
    too_old: int = 0
    skipped_sources: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "new_jobs": len(self.new_job_ids),
            "new_job_ids": self.new_job_ids,
            "already_known": self.already_known,
            "fetched_total": self.fetched_total,
            "filtered_out": self.filtered_out,
            "too_old": self.too_old,
            "skipped_sources": self.skipped_sources,
            "errors": self.errors,
        }


async def _get_or_create_company(session: AsyncSession, job: NormalizedJob, cache: dict[str, int]) -> int:
    if job.company_key in cache:
        return cache[job.company_key]
    company: Company | None = None
    if job.company_domain:
        company = (await session.execute(select(Company).where(Company.domain == job.company_domain))).scalar_one_or_none()
    if company is None and job.ats_type is not None and job.board_token:
        company = (
            await session.execute(
                select(Company).where(Company.ats_type == job.ats_type, Company.ats_board_token == job.board_token)
            )
        ).scalars().first()
    if company is None:
        company = (
            await session.execute(select(Company).where(func.lower(Company.name) == job.company_name.lower()))
        ).scalars().first()
    if company is None:
        company = Company(
            name=job.company_name,
            domain=job.company_domain,
            ats_type=job.ats_type,
            ats_board_token=job.board_token,
        )
        session.add(company)
        await session.flush()
    else:
        # Fill gaps without overwriting what a human may have corrected.
        company.domain = company.domain or job.company_domain
        company.ats_type = company.ats_type or job.ats_type
        company.ats_board_token = company.ats_board_token or job.board_token
    cache[job.company_key] = company.id
    return company.id


async def persist_jobs(session: AsyncSession, jobs: list[NormalizedJob]) -> tuple[list[int], int]:
    """Insert new jobs; returns (new job ids, count already known)."""
    company_ids: dict[str, int] = {}
    new_ids: list[int] = []
    for job in jobs:
        company_id = await _get_or_create_company(session, job, company_ids)
        stmt = (
            pg_insert(Job)
            .values(
                company_id=company_id,
                source=job.source,
                source_job_id=job.source_job_id,
                source_url=job.source_url,
                apply_url=job.apply_url,
                title=job.title,
                normalized_title=job.normalized_title,
                location=job.location,
                normalized_location=job.normalized_location,
                remote_type=job.remote_type,
                department=job.department,
                jd_text=job.jd_text,
                min_years_required=job.years.min_years,
                max_years_required=job.years.max_years,
                tech_stack=list(job.tech_stack),
                salary_min=job.salary_min,
                salary_max=job.salary_max,
                salary_currency=job.salary_currency,
                posted_at=job.posted_at,
                dedup_hash=job.dedup_hash,
                status=PipelineStatus.DISCOVERED,
                fit_rationale={"years_evidence": job.years.evidence, "years_preferred_only": job.years.preferred_only},
            )
            .on_conflict_do_nothing()
            .returning(Job.id)
        )
        inserted = (await session.execute(stmt)).scalar_one_or_none()
        if inserted is not None:
            new_ids.append(inserted)
    return new_ids, len(jobs) - len(new_ids)


async def run_hunt(
    settings: Settings | None = None, *, report: FetchReport | None = None, trigger: str = "schedule"
) -> HuntResult:
    from app.core.database import session_scope
    from app.services import hunt_status

    s = settings or default_settings

    async def on_event(kind: str, *args: Any) -> None:
        if kind == "plan":
            await hunt_status.begin_hunt(trigger=trigger, planned_sources=args[0])
        elif kind in ("ok", "error"):
            src, board, fetched, err = args
            await hunt_status.record_source(src, board, fetched=fetched, error=err)

    if report is None:
        report = await fetch_all(s, on_source_event=on_event)
    async with session_scope() as session:
        new_ids, known = await persist_jobs(session, report.jobs)
    result = HuntResult(
        new_job_ids=new_ids,
        already_known=known,
        fetched_total=report.fetched_total,
        filtered_out=report.filtered_out,
        too_old=report.too_old,
        skipped_sources=report.skipped_sources,
        errors=[e.model_dump(mode="json") for e in report.errors],
    )
    accepted = [
        {
            "title": j.title[:160],
            "company": j.company_name[:120],
            "source": j.source.value,
            "location": (j.location or j.remote_type.value)[:100],
            "url": j.apply_url or j.source_url,
        }
        for j in report.jobs
    ]
    await hunt_status.finish_hunt(
        fetched_total=report.fetched_total,
        new_jobs=len(new_ids),
        already_known=known,
        filtered_out=report.filtered_out,
        too_old=report.too_old,
        duplicates_in_batch=report.duplicates_in_batch,
        skipped_sources=report.skipped_sources,
        errors=result.errors,
        accepted=accepted,
        rejected=report.rejected_samples,
    )
    log.info("Hunt finished: %s", {k: v for k, v in result.as_dict().items() if k != "new_job_ids"})
    return result


# --------------------------------------------------------------------------------------------------
# Board discovery tools (used by the ADK agent)
# --------------------------------------------------------------------------------------------------

_PROBES: dict[str, tuple[str, str]] = {
    # ats: (url template, settings variable)
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", "GREENHOUSE_BOARDS"),
    "lever": ("https://api.lever.co/v0/postings/{slug}?mode=json&limit=100", "LEVER_BOARDS"),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}", "ASHBY_BOARDS"),
    "workable": ("https://apply.workable.com/api/v1/widget/accounts/{slug}", "WORKABLE_BOARDS"),
}
_SLUG_RX = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _count_jobs(ats: str, data: Any) -> int:
    if ats == "greenhouse":
        return len(data.get("jobs", []))
    if ats == "lever":
        return len(data) if isinstance(data, list) else 0
    if ats == "ashby":
        return sum(1 for j in data.get("jobs", []) if j.get("isListed", True))
    return len(data.get("jobs", []))


async def probe_ats_boards(company_name: str, slug_guesses: list[str], company_domain: str = "") -> dict[str, Any]:
    """Check which public ATS job boards exist for a company.

    Args:
        company_name: The company's name, e.g. "Razorpay".
        slug_guesses: Up to 5 likely board slugs, lowercase, e.g. ["razorpay", "razorpaysoftware"].
        company_domain: The company's website domain if known, e.g. "razorpay.com".

    Returns:
        A dict with `found` (boards with at least one open job: ats, slug, open_jobs, config_entry) and the
        number of (slug, ATS) combinations `checked`.
    """
    slugs = [s.strip().lower() for s in slug_guesses if _SLUG_RX.match(s.strip().lower())][:5]
    found: list[dict[str, Any]] = []
    async with make_http_client(default_settings) as client:

        async def probe(ats: str, slug: str) -> None:
            url_t, var = _PROBES[ats]
            try:
                data = await get_json(client, url_t.format(slug=slug))
            except (SourceNotFound, httpx.HTTPError):
                return
            except Exception:  # retries exhausted, bad JSON: treat as not found
                return
            jobs = _count_jobs(ats, data)
            if jobs == 0:  # Workable answers 200 with an empty list for many unknown slugs: not a real board
                return
            entry = f"{slug}={company_domain}" if company_domain else slug
            found.append({"ats": ats, "slug": slug, "open_jobs": jobs, "config_entry": entry, "settings_variable": var})

        await asyncio.gather(*(probe(ats, slug) for slug in slugs for ats in _PROBES))
    return {"company": company_name, "found": found, "checked": len(slugs) * len(_PROBES)}


_HUNTER_INSTRUCTION = """\
You find public job boards for companies so the platform can poll them through official public APIs.
You receive a JSON list of companies (name and optional domain).

For each company:
1. Propose up to 5 likely board slugs: the lowercased name without spaces or punctuation, with hyphens,
   common suffixes (e.g. "hq", "inc", "labs", "tech") and the domain's first label.
2. Call `probe_ats_boards` once per company with those guesses and the domain if known.
3. Report every board found (prefer the one with the most open jobs if several exist for the same ATS).
   Use the tool's `config_entry` and `ats` values exactly. List companies with no board in `not_found`.
Never invent boards or job counts: report only what the tool returned."""


def _hunter_instruction(_: ReadonlyContext) -> str:
    return _HUNTER_INSTRUCTION


def build_hunter_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="hunter_agent",
        description="Finds public Greenhouse / Lever / Ashby / Workable boards for target companies.",
        model=s.gemini_fast_model,
        instruction=_hunter_instruction,
        tools=[probe_ats_boards],
        output_schema=BoardDiscovery,
        output_key=OUTPUT_KEY,
        generate_content_config=gen_config(temperature=0.0, max_output_tokens=8192),
    )


async def discover_boards(companies: list[dict[str, str]], settings: Settings | None = None) -> AgentRun[BoardDiscovery]:
    """companies: [{"name": "Razorpay", "domain": "razorpay.com"}, ...]"""
    return await run_agent(
        build_hunter_agent(settings),
        {"companies": companies[:25]},
        output_key=OUTPUT_KEY,
        output_model=BoardDiscovery,
        settings=settings,
        timeout_s=240,
        require_gemini=True,  # probe tool calls run on Gemini function calling
    )
