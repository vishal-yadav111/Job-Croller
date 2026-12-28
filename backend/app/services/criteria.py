"""Your job-search criteria in one place, re-computed every week.

What the hunt looks for (all of it is applied before any model call, so it costs nothing):
  * Role families: AI / ML, full stack, backend and frontend, in the Python and MERN (JS/TS) domains.
  * Experience band: your years of experience + EXPERIENCE_STRETCH_YEARS (default +1). With
    CAREER_START_DATE set, your experience grows by itself: the weekly refresh picks up the new year.
  * Freshness: postings older than MAX_JOB_AGE_DAYS (default 7) are ignored.
  * Location: India (any city) or remote. Remote roles limited to other countries ("US only", "Remote - EU")
    are skipped, because you cannot take them from India.

`refresh_criteria()` runs weekly (Celery beat) and stores a snapshot in Redis, which the dashboard shows.
When your experience crosses a year boundary, the snapshot records the change and an event is published.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from app.core.config import Settings, settings as default_settings

CRITERIA_KEY = "jobpilot:criteria"

ROLE_FAMILIES: dict[str, list[str]] = {
    "AI / ML": ["AI Engineer", "ML Engineer", "GenAI / LLM Engineer", "NLP", "Computer Vision", "MLOps", "Data Scientist"],
    "Full stack": ["Full Stack Developer", "MERN Stack Developer", "Software Engineer", "SDE"],
    "Backend": ["Backend Developer (Node.js / Express / NestJS)", "Python Developer (FastAPI / Django / Flask)"],
    "Frontend": ["Frontend Developer (React / Next.js)", "JavaScript / TypeScript Developer"],
}
STACK_DOMAINS: dict[str, list[str]] = {
    "Python": ["Python", "FastAPI", "Django", "Flask"],
    "MERN / JS": ["MongoDB", "Express.js", "React", "Node.js", "Next.js", "NestJS", "TypeScript"],
    "AI": ["LLM", "RAG", "LangChain", "LangGraph", "AI Agents", "Vector DB", "OpenCV", "PyTorch"],
}
EXCLUDED: list[str] = [
    "Staff / Principal / Manager / Architect / Director titles",
    "Mobile (Android, iOS, Flutter, React Native), DevOps / SRE, Data Engineering, QA, Embedded",
    "Stacks outside yours when the title names no stack of yours (Java, .NET, PHP, Go, Ruby, Angular- or Vue-only)",
]

# Remote roles: the location must be open to someone working from India.
_INDIA_PLACES = (
    r"india|delhi|ncr|noida|gurgaon|gurugram|faridabad|ghaziabad|bangalore|bengaluru|mumbai|navi mumbai|thane|"
    r"pune|pimpri|hyderabad|secunderabad|chennai|kolkata|ahmedabad|jaipur|chandigarh|kochi|indore|trivandrum|"
    r"coimbatore|andhra pradesh|visakhapatnam|vizag|vijayawada|tirupati|amaravati|guntur"
)
_OPEN_TO_INDIA = re.compile(
    rf"worldwide|anywhere|global|international|all countries|any location|\bapac\b|\basia\b|{_INDIA_PLACES}",
    re.I,
)
# Words in a location that say nothing about where you may live.
_GENERIC_LOCATION = re.compile(
    r"remote|hybrid|on-?site|in-?office|work from home|wfh|home[- ]?based|distributed|flexible|full[- ]?time|"
    r"part[- ]?time|contract(?:or)?|permanent|freelance|time ?zones?|utc|gmt|est|pst|cst|cet|ist|hours?|overlap|"
    r"only|based|preferred|friendly|first|optional|required|must|within|with|from|and|the|any|none|null|n/a|tbd|"
    r"locations?|region|countries|country|office|offices|multiple|various|relocation|possible|plus|eastern|"
    r"pacific|central|mountain|async|asynchronous",
    re.I,
)
# In titles (and as a backstop in locations): places and codes that exclude India.
_RESTRICTED_NAMES = re.compile(
    r"\b(?:united states|u\.s\.a?\.?|canada|united kingdom|great britain|england|europe|european union|"
    r"germany|france|spain|portugal|netherlands|poland|ireland|sweden|switzerland|brazil|mexico|argentina|"
    r"colombia|latin america|north america|south america|americas|australia|new zealand|israel)\b",
    re.I,
)
_RESTRICTED_CODES = re.compile(r"\b(?:US|USA|UK|EU|EMEA|LATAM|NA|AU|NZ|CA)\b")  # upper case only: not "us" / "na"


def remote_region_restriction(location: str | None, title: str | None = None) -> str | None:
    """Where a remote role is limited to, when that excludes India; None when it is open to you.

    A remote location that names any place other than India / Asia / APAC / worldwide ("USA", "Europe",
    "Armenia", "Remote - Canada") counts as restricted. Generic words ("Remote", "Full-time", "UTC+2") do not.
    """
    loc = (location or "").strip()
    if loc and _OPEN_TO_INDIA.search(loc):
        return None
    if loc:
        code = _RESTRICTED_CODES.search(loc) or _RESTRICTED_NAMES.search(loc)
        if code:
            return code.group(0)
        leftover = re.findall(r"[a-z]{3,}", _GENERIC_LOCATION.sub(" ", loc.lower()))
        if leftover:
            return loc[:60]
    if title:
        if re.search(rf"\b(?:india|apac|asia)\b|{_INDIA_PLACES}", title, re.I):
            return None
        m = _RESTRICTED_CODES.search(title) or _RESTRICTED_NAMES.search(title)
        if m:
            return m.group(0)
    return None


def search_criteria(settings: Settings | None = None) -> dict[str, Any]:
    """The criteria the hunt uses right now, as plain data for the dashboard and the weekly snapshot."""
    s = settings or default_settings
    sources = ["We Work Remotely / Himalayas / Jobicy and other RSS feeds"] if s.rss_feeds else []
    boards = len(s.greenhouse_boards) + len(s.lever_boards) + len(s.ashby_boards) + len(s.workable_boards)
    if boards:
        sources.append(f"{boards} company career boards (Greenhouse / Lever / Ashby / Workable)")
    if s.remotive_categories:
        sources.append("Remotive")
    if s.arbeitnow_enabled:
        sources.append("Arbeitnow")
    if s.working_nomads_enabled:
        sources.append("Working Nomads")
    if s.jobicy_tags:
        sources.append("Jobicy API")
    if s.remoteok_enabled:
        sources.append("RemoteOK")
    if s.himalayas_enabled:
        sources.append("Himalayas API")
    if s.the_muse_enabled:
        sources.append("The Muse API")
    if s.smartrecruiters_boards:
        sources.append(f"{len(s.smartrecruiters_boards)} SmartRecruiters boards")
    if s.recruitee_boards:
        sources.append(f"{len(s.recruitee_boards)} Recruitee boards")
    if s.hn_whos_hiring:
        sources.append("Hacker News 'Who is hiring?'")
    if s.adzuna_app_id and s.adzuna_app_key:
        sources.append("Adzuna (Indian and global job boards)")
    if s.serpapi_api_key:
        sources.append("Google Jobs (via SerpAPI)")
    return {
        "experience_years": s.experience_years,
        "experience_source": "career start date" if s.career_start_date else "CANDIDATE_YEARS_EXPERIENCE",
        "career_start_date": s.career_start_date.isoformat() if s.career_start_date else None,
        "stretch_years": s.experience_stretch_years,
        "max_required_years": s.required_years_limit,
        "max_job_age_days": s.max_job_age_days,
        "exclude_senior_titles": s.exclude_senior_titles,
        "role_families": ROLE_FAMILIES,
        "stack_domains": STACK_DOMAINS,
        "excluded": EXCLUDED + (["Senior / Sr. / Lead titles"] if s.exclude_senior_titles else []),
        "locations": "India (any city) or remote open to India",
        "sources": sources,
    }


async def refresh_criteria(redis: Any, settings: Settings | None = None) -> dict[str, Any]:
    """Re-compute the criteria, store the snapshot, and report what changed since the last one."""
    current = search_criteria(settings)
    previous_raw = await redis.get(CRITERIA_KEY)
    previous = json.loads(previous_raw) if previous_raw else None
    changes: list[str] = []
    if previous:
        for key, label in (("experience_years", "experience"), ("max_required_years", "max years asked"),
                           ("max_job_age_days", "max posting age (days)")):
            if previous.get(key) != current[key]:
                changes.append(f"{label}: {previous.get(key)} -> {current[key]}")
        if previous.get("sources") != current["sources"]:
            changes.append("job sources changed")
    snapshot = {
        **current,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "changes": changes,
        "previous_updated_at": previous.get("updated_at") if previous else None,
    }
    await redis.set(CRITERIA_KEY, json.dumps(snapshot))
    return snapshot
