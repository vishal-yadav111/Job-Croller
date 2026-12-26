"""Market Research & Self-Optimization Agent (Google ADK + Google Search grounding).

Runs weekly (Celery beat) and on demand (POST /api/research/run). Produces two `research_reports` rows:

  * market_intelligence: trending stacks, AI-agent skills and salary bands for 2-4 YOE engineers in
    Delhi NCR / India / global remote, compared against the candidate's skills.
  * platform_optimization: the platform's own funnel (sent -> reply -> interview) broken down by project
    highlighted, email length, send hour, sequence step and fit tier, with recommendations.

Pipeline: SequentialAgent[ market_researcher (google_search) -> research_synthesizer (output_schema) ].
With RESEARCH_WEB_SEARCH=false (default: Google Search grounding is not on the Gemini free tier) only the
synthesizer runs, on the postings the platform collected itself: real, first-hand demand data.
The researcher and the synthesizer are separate because Gemini cannot combine the built-in search tool
with a response schema in one call. All platform numbers are computed in SQL/Python here; the model only
interprets them, and is told the sample sizes so it does not over-claim from a handful of emails.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools import google_search
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.adk_agents._runtime import AgentRun, gen_config, run_agent
from app.agents.langchain_rag import load_profile
from app.core.config import Settings, settings as default_settings
from app.services.llm_providers import build_model
from app.models.entities import (
    EmailThread,
    FitTier,
    Job,
    Outreach,
    PipelineStatus,
    ReplyClassification,
    ResearchReport,
    ResearchReportType,
)
from app.models.schemas import ResearchSynthesis

log = logging.getLogger(__name__)

NOTES_KEY = "market_notes"
INPUT_KEY = "research_input"
OUTPUT_KEY = "research_synthesis"

POSITIVE_REPLIES = {ReplyClassification.INTERVIEW_INVITE, ReplyClassification.TECHNICAL_ASSIGNMENT}
HUMAN_REPLIES = set(ReplyClassification) - {ReplyClassification.AUTO_REPLY_OOO}


# --------------------------------------------------------------------------------------------------
# Platform data (deterministic)
# --------------------------------------------------------------------------------------------------


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _bucket_words(n: int) -> str:
    if n <= 90:
        return "<=90"
    if n <= 105:
        return "91-105"
    if n <= 120:
        return "106-120"
    return ">120"


def _breakdown(rows: list[tuple[str, bool, bool]]) -> list[dict[str, Any]]:
    """rows: (key, replied, positive) -> [{key, sent, replied, reply_rate, positive, positive_rate}]"""
    agg: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for key, replied, positive in rows:
        a = agg[key]
        a[0] += 1
        a[1] += int(replied)
        a[2] += int(positive)
    return sorted(
        (
            {"key": k, "sent": s, "replied": r, "reply_rate": _rate(r, s), "positive": p, "positive_rate": _rate(p, s)}
            for k, (s, r, p) in agg.items()
        ),
        key=lambda d: -d["sent"],
    )


async def collect_platform_stats(session: AsyncSession, since: datetime, tz_name: str) -> dict[str, Any]:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)

    jobs = (
        await session.execute(
            select(Job.status, Job.deterministic_pass, Job.fit_tier).where(Job.created_at >= since)
        )
    ).all()
    funnel = {
        "jobs_discovered": len(jobs),
        "passed_deterministic_filter": sum(1 for j in jobs if j.deterministic_pass),
        "fit_tier_1": sum(1 for j in jobs if j.fit_tier == FitTier.TIER_1_MUST_APPLY),
        "fit_tier_2": sum(1 for j in jobs if j.fit_tier == FitTier.TIER_2_BACKUP),
        "rejected": sum(1 for j in jobs if j.status == PipelineStatus.REJECTED),
    }

    sent = (
        await session.execute(
            select(Outreach, EmailThread, Job.fit_tier)
            .join(Job, Job.id == Outreach.job_id)
            .outerjoin(EmailThread, EmailThread.id == Outreach.thread_id)
            .where(Outreach.sent_at.is_not(None), Outreach.sent_at >= since)
        )
    ).all()

    # Thread-level outcome, attributed to the INITIAL email's attributes (project, length, hour).
    by_thread: dict[int, list[Outreach]] = defaultdict(list)
    thread_of: dict[int, EmailThread | None] = {}
    tier_of: dict[int, FitTier | None] = {}
    for outreach, thread, tier in sent:
        key = outreach.thread_id or -outreach.id
        by_thread[key].append(outreach)
        thread_of[key] = thread
        tier_of[key] = tier

    project_rows: list[tuple[str, bool, bool]] = []
    length_rows: list[tuple[str, bool, bool]] = []
    hour_rows: list[tuple[str, bool, bool]] = []
    tier_rows: list[tuple[str, bool, bool]] = []
    step_of_reply: Counter[str] = Counter()
    replied_threads = positive_threads = 0

    for key, messages in by_thread.items():
        thread = thread_of[key]
        cls = thread.reply_classification if thread else None
        replied = cls in HUMAN_REPLIES
        positive = cls in POSITIVE_REPLIES
        replied_threads += int(replied)
        positive_threads += int(positive)
        initial = min(messages, key=lambda o: o.sent_at)
        for slug in initial.selected_evidence_slugs or ["(none)"]:
            project_rows.append((slug, replied, positive))
        length_rows.append((_bucket_words(initial.word_count), replied, positive))
        hour = initial.send_hour_local if initial.send_hour_local is not None else initial.sent_at.astimezone(tz).hour
        hour_rows.append((f"{hour:02d}:00", replied, positive))
        tier_rows.append(((tier_of[key].value if tier_of[key] else "unknown"), replied, positive))
        if replied and thread and thread.reply_received_at:
            before = [m for m in messages if m.sent_at <= thread.reply_received_at]
            if before:
                step_of_reply[max(before, key=lambda o: o.sent_at).sequence_step.value] += 1

    funnel.update(
        {
            "emails_sent": len(sent),
            "threads_started": len(by_thread),
            "threads_with_human_reply": replied_threads,
            "threads_with_interview_or_assignment": positive_threads,
            "reply_rate": _rate(replied_threads, len(by_thread)),
            "interview_rate": _rate(positive_threads, len(by_thread)),
        }
    )
    return {
        "funnel": funnel,
        "by_project_highlighted": _breakdown(project_rows),
        "by_email_length_words": _breakdown(length_rows),
        "by_send_hour_local": _breakdown(hour_rows),
        "by_fit_tier": _breakdown(tier_rows),
        "reply_after_step": dict(step_of_reply),
        "note": "Rates are per thread. Treat any breakdown with sent < 20 as anecdotal.",
    }


async def collect_job_market_stats(session: AsyncSession, since: datetime) -> dict[str, Any]:
    """What the platform itself saw on public boards: real postings, not search snippets."""
    rows = (
        await session.execute(
            select(
                Job.tech_stack, Job.fit_tier, Job.remote_type, Job.normalized_location,
                Job.salary_min, Job.salary_max, Job.salary_currency,
            ).where(Job.created_at >= since)
        )
    ).all()
    all_stack: Counter[str] = Counter()
    fit_stack: Counter[str] = Counter()
    locations: Counter[str] = Counter()
    remote: Counter[str] = Counter()
    salaries: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        all_stack.update(r.tech_stack or [])
        if r.fit_tier in (FitTier.TIER_1_MUST_APPLY, FitTier.TIER_2_BACKUP):
            fit_stack.update(r.tech_stack or [])
        locations[r.normalized_location] += 1
        remote[r.remote_type.value if r.remote_type else "unknown"] += 1
        if r.salary_currency and (r.salary_min or r.salary_max):
            mid = ((r.salary_min or r.salary_max) + (r.salary_max or r.salary_min)) // 2
            salaries[r.salary_currency].append(mid)
    return {
        "postings_seen": len(rows),
        "top_stack_all": all_stack.most_common(20),
        "top_stack_in_fit_roles": fit_stack.most_common(15),
        "top_locations": locations.most_common(10),
        "remote_mix": dict(remote),
        "salary_midpoints": {
            cur: {"n": len(v), "median": median(v), "min": min(v), "max": max(v)} for cur, v in salaries.items()
        },
    }


# --------------------------------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------------------------------

_RESEARCHER_INSTRUCTION = """\
You are a technical labour-market researcher. Use Google Search to answer, with current sources (prefer
the last 6 months; say when data is older):

1. Which languages, frameworks and infrastructure are most in demand for software engineers with 2-4
   years of experience in (a) Delhi NCR, (b) India overall, (c) global remote roles open to India?
2. Which AI / LLM / agent-engineering skills (RAG, agent frameworks, evals, vector databases, LLM ops)
   are employers asking for at that level, and how fast is that demand growing?
3. Current salary bands for 2-4 YOE full-stack / backend / AI engineers in Delhi NCR, India (remote) and
   global remote roles hiring from India. Give currency and period exactly as sources state them.

Write concise research notes: one section per question, bullet points, each bullet ending with the
source name in brackets. Report numbers exactly as published; never estimate or average sources yourself.
If sources disagree, say so."""


def _researcher_instruction(_: ReadonlyContext) -> str:
    return _RESEARCHER_INSTRUCTION


_SYNTH_INSTRUCTION = """\
You turn research into a weekly strategy report for one job seeker and for the outreach platform that
works for them. You get:
- RESEARCH NOTES from web search (with sources),
- CANDIDATE: their skills and projects,
- JOB MARKET SEEN BY THE PLATFORM: stacks, locations and salaries from real postings it collected,
- PLATFORM FUNNEL: its own outreach results with sample sizes.

Rules:
- `market`: combine the web notes (if any) with the platform's own posting data (the latter is first-hand:
  say so when they agree or conflict). If web research is disabled, base the market view only on the
  platform's postings and say that in `summary`. For each trend, state whether the candidate has it,
  partially has it or is missing it. Salary bands must come from the notes or from the platform's posted
  salaries (keep currency and period, give n); if neither has data, leave `salary_bands` empty.
- `platform`: interpret only the numbers given. If a breakdown has fewer than 20 sends, call it
  anecdotal in `data_sufficiency` and do not base a high-priority recommendation on it alone. With no
  sends yet, recommend what to measure first.
- Recommendations must be concrete and actionable (which prompt, which role filter, which skill, which
  send hour), each with a rationale tied to the data.

RESEARCH NOTES:
{notes}

INPUT DATA (JSON):
{data}"""


def _synth_instruction(ctx: ReadonlyContext) -> str:
    # Instruction providers bypass ADK templating, so plain str.format is safe here.
    return _SYNTH_INSTRUCTION.format(
        notes=ctx.state.get(NOTES_KEY, "(none: web research is disabled or failed; use the platform's postings)"),
        data=ctx.state.get(INPUT_KEY, "{}"),
    )


def build_market_research_agent(settings: Settings | None = None) -> SequentialAgent | LlmAgent:
    """Web research + synthesis, or synthesis only when RESEARCH_WEB_SEARCH=false (free tier)."""
    s = settings or default_settings
    synthesizer = LlmAgent(
        name="research_synthesizer",
        description="Synthesises research and platform metrics into a structured weekly report.",
        model=build_model(s.gemini_pro_model, s, gemini_timeout_s=max(300.0, s.gemini_timeout_seconds)),  # long report
        instruction=_synth_instruction,
        output_schema=ResearchSynthesis,
        output_key=OUTPUT_KEY,
        include_contents="none",
        generate_content_config=gen_config(temperature=0.2, max_output_tokens=16384),
    )
    if not s.research_web_search or not s.gemini_configured:
        return synthesizer  # google_search is a Gemini tool; without Gemini the report uses platform data only
    researcher = LlmAgent(
        name="market_researcher",
        description="Researches current market demand and salary bands with Google Search.",
        model=s.gemini_fast_model,
        instruction=_researcher_instruction,
        tools=[google_search],
        output_key=NOTES_KEY,
        include_contents="none",
        generate_content_config=gen_config(temperature=0.2, max_output_tokens=8192),
    )
    return SequentialAgent(
        name="market_research_agent",
        description="Weekly market intelligence and platform optimisation audit.",
        sub_agents=[researcher, synthesizer],
    )


async def run_market_research(
    settings: Settings | None = None, *, period_days: int = 7, triggered_by: str = "schedule"
) -> list[int]:
    """Collect data, run the agent, store both reports. Returns the new research_reports ids."""
    from app.core.database import session_scope

    s = settings or default_settings
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=period_days)
    profile = load_profile(settings=s)

    async with session_scope() as session:
        platform = await collect_platform_stats(session, since, s.timezone)
        # Market view uses a longer window: one week of postings is a thin sample.
        job_market = await collect_job_market_stats(session, now - timedelta(days=max(30, period_days)))

    data = {
        "period": {"start": since.date().isoformat(), "end": now.date().isoformat()},
        "candidate": {
            "years_experience": profile.years_experience,
            "skills": profile.skills,
            "projects": [{"name": e.name, "tech_stack": e.tech_stack} for e in profile.evidence_bank],
            "target_roles": profile.target_roles,
            "location": profile.location,
        },
        "job_market_seen_by_platform": job_market,
        "platform_funnel": platform,
    }
    run: AgentRun[ResearchSynthesis] = await run_agent(
        build_market_research_agent(s),
        "Run this week's market research and platform audit.",
        output_key=OUTPUT_KEY,
        output_model=ResearchSynthesis,
        settings=s,
        timeout_s=600,
        initial_state={INPUT_KEY: json.dumps(data, default=str, ensure_ascii=False)},
    )
    synthesis = run.output
    model_version = run.model_version or s.gemini_pro_model
    period_start, period_end = since.date(), now.date()

    async with session_scope() as session:
        market = ResearchReport(
            report_type=ResearchReportType.MARKET_INTELLIGENCE,
            period_start=period_start,
            period_end=period_end,
            summary=synthesis.market.summary,
            findings={**synthesis.market.model_dump(exclude={"summary", "recommendations"}), "platform_postings": job_market},
            recommendations=[r.model_dump() for r in synthesis.market.recommendations],
            sources=run.sources,
            model_version=model_version,
            triggered_by=triggered_by,
        )
        audit = ResearchReport(
            report_type=ResearchReportType.PLATFORM_OPTIMIZATION,
            period_start=period_start,
            period_end=period_end,
            summary=synthesis.platform.summary,
            findings={**synthesis.platform.model_dump(exclude={"summary", "recommendations"}), "metrics": platform},
            recommendations=[r.model_dump() for r in synthesis.platform.recommendations],
            sources=[],
            model_version=model_version,
            triggered_by=triggered_by,
        )
        session.add_all([market, audit])
        await session.flush()
        ids = [market.id, audit.id]
    log.info("Market research stored reports %s (%d web sources)", ids, len(run.sources))
    return ids

