"""Job-alert emails -> jobs. Reads the alerts LinkedIn, Naukri, Wellfound, Indeed & co. already send to YOUR inbox.

No job site is visited or scraped: the only input is email you received (read-only Gmail access). Each alert
email is parsed for job links; the text around each link gives title, company and location. Jobs then go
through the same filters as every other source (target roles, seniority, 7-day age) and are saved with
source `email_alert`. The full description is not in the email, so the posting link is what you open.

Parsing is deliberately generic (links + nearby text) because alert layouts change often; known job-link
patterns per site make it precise.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from app.core.config import Settings, settings as default_settings
from app.models.entities import JobSource
from app.models.schemas import NormalizedJob
from app.services.ats_connectors import (
    build_job,
    detect_remote_type,
    html_to_text,
    is_target_role,
    parse_relative_age,
)

log = logging.getLogger(__name__)

SEEN_KEY = "jobpilot:alerts_seen"
LAST_RUN_KEY = "jobpilot:alerts_last"

# (site, regex on the full URL, function(match) -> canonical URL). First match wins.
_LINK_RULES: list[tuple[str, re.Pattern[str], Any]] = [
    ("LinkedIn", re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(?:[\w-]*?-)?(\d{6,})", re.I),
     lambda m: f"https://www.linkedin.com/jobs/view/{m.group(1)}/"),
    ("Naukri", re.compile(r"naukri\.com/(job-listings-[\w-]+?)(?:[?#&]|$)", re.I),
     lambda m: f"https://www.naukri.com/{m.group(1)}"),
    ("Wellfound", re.compile(r"(?:wellfound\.com|angel\.co)/(?:company/[\w-]+/)?jobs/(\d+[\w-]*)", re.I),
     lambda m: f"https://wellfound.com/jobs/{m.group(1)}"),
    ("Indeed", re.compile(r"indeed\.[a-z.]+/(?:rc/clk|viewjob|pagead/clk|m/viewjob)\?[^\s\"']*?\bjk=([0-9a-f]{8,})", re.I),
     lambda m: f"https://in.indeed.com/viewjob?jk={m.group(1)}"),
    ("Instahyre", re.compile(r"instahyre\.com/job-(\d+)[\w-]*", re.I),
     lambda m: f"https://www.instahyre.com/job-{m.group(1)}/"),
    ("Foundit", re.compile(r"foundit\.in/job/([\w-]+?-\d+)(?:[?#&/]|$)", re.I),
     lambda m: f"https://www.foundit.in/job/{m.group(1)}"),
    ("Glassdoor", re.compile(r"glassdoor\.[a-z.]+/(?:job-listing|partner/jobListing\.htm)[^\s\"']*?[?&](?:jl|jobListingId)=(\d+)", re.I),
     lambda m: f"https://www.glassdoor.co.in/job-listing/x?jl={m.group(1)}"),
    ("Cutshort", re.compile(r"cutshort\.io/job/([\w-]+)", re.I), lambda m: f"https://cutshort.io/job/{m.group(1)}"),
    ("Hirist", re.compile(r"hirist\.(?:tech|com)/j/([\w-]+?-\d+)", re.I), lambda m: f"https://www.hirist.tech/j/{m.group(1)}"),
    ("iimjobs", re.compile(r"iimjobs\.com/j/([\w-]+?-\d+)", re.I), lambda m: f"https://www.iimjobs.com/j/{m.group(1)}"),
]

_NOISE_LINE = re.compile(
    r"^(?:view(?: job| all| more| similar jobs)?|apply(?: now)?|easy apply|see (?:all|more) jobs|promoted|"
    r"actively (?:recruiting|hiring)|be an early applicant|\d+ (?:applicants?|connections?|alumni)|"
    r"\d+\+? (?:minutes?|hours?|days?|weeks?) ago|new|save|share|unsubscribe|manage (?:alerts?|settings)|"
    r"job alert|your job alert|why am i seeing this|recommended for you|top job picks?|"
    r"you have a (?:preferred|matching) skill(?: badge)?|.*school alum.*|.*works here.*|fast growing|"
    r"(?:\d+|one) company alumni?|responses? managed off \w+|\d+ (?:school|company) alumni|in your network)$",
    re.I,
)
_LOCATION_HINT = re.compile(
    r"remote|hybrid|on-?site|india|bengaluru|bangalore|gurgaon|gurugram|noida|delhi|ncr|mumbai|pune|hyderabad|"
    r"chennai|kolkata|ahmedabad|jaipur|chandigarh|kochi|indore|,\s*[A-Z]",
    re.I,
)
_SPLIT = re.compile(r"\s+[·•|]\s+|\s+-\s+(?=[A-Z])")
_GENERIC_ANCHOR = re.compile(r"^(?:view(?: job)?|apply(?: now)?|see job|details|more|learn more|job)$", re.I)


@dataclass
class AlertJob:
    site: str
    url: str
    title: str
    company: str
    location: str | None
    posted_at: datetime | None


@dataclass
class _Record:
    site: str
    url: str
    anchors: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


class _Tokens(HTMLParser):
    """Linear stream of ("text", str) and ("link", href, anchor_text) tokens."""

    BLOCK = {"p", "div", "br", "li", "tr", "td", "table", "h1", "h2", "h3", "h4", "span"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple[str, ...]] = []
        self._href: str | None = None
        self._anchor: list[str] = []
        self._text: list[str] = []
        self._skip = 0

    def _flush_text(self) -> None:
        t = re.sub(r"\s+", " ", "".join(self._text)).strip()
        if t:
            self.tokens.append(("text", t))
        self._text = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag == "a":
            self._flush_text()
            self._href = dict(attrs).get("href") or ""
            self._anchor = []
        elif tag in self.BLOCK:
            if self._href is not None:
                self._anchor.append(" | ")
            else:
                self._flush_text()

    def handle_endtag(self, tag: str) -> None:
        if tag in ("style", "script", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._href is not None:
            text = re.sub(r"\s+", " ", "".join(self._anchor)).strip(" |")
            self.tokens.append(("link", self._href, text))
            self._href = None
        elif tag in self.BLOCK and self._href is None:
            self._flush_text()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        (self._anchor if self._href is not None else self._text).append(data)

    def close(self) -> None:
        super().close()
        self._flush_text()


def _unwrap(url: str) -> str:
    """Tracking redirects often carry the real URL in a query parameter."""
    url = url.strip()
    try:
        q = parse_qs(urlparse(url).query)
    except ValueError:
        return url
    for key in ("url", "u", "redirect", "redirect_url", "target", "dest", "destination", "link"):
        for value in q.get(key, []):
            value = unquote(value)
            if value.startswith("http"):
                return value
    return url


def match_job_link(url: str) -> tuple[str, str] | None:
    """(site, canonical URL) for a job-posting link, else None."""
    for candidate in (url, _unwrap(url), unquote(url)):
        for site, rx, canon in _LINK_RULES:
            m = rx.search(candidate)
            if m:
                return site, canon(m)
    return None


def _tokens_from_text(text: str) -> list[tuple[str, ...]]:
    tokens: list[tuple[str, ...]] = []
    for line in text.splitlines():
        urls = re.findall(r"https?://\S+", line)
        rest = re.sub(r"https?://\S+", "", line).strip(" :-–|<>")
        if urls:
            if rest:
                tokens.append(("text", rest))
            tokens.extend(("link", u.rstrip(">)."), "") for u in urls)
        elif line.strip():
            tokens.append(("text", line.strip()))
        else:
            tokens.append(("break",))  # blank line: the next job's block starts after it
    return tokens


def _clean_lines(lines: list[str]) -> list[str]:
    out = []
    for raw in lines:
        for piece in raw.split(" | "):
            t = piece.strip(" ·•|-–")
            if t and not _NOISE_LINE.match(t) and len(t) <= 160 and not t.startswith("http"):
                out.append(t)
    return out


def _to_job(rec: _Record, email_date: datetime) -> AlertJob | None:
    anchor_lines = _clean_lines(rec.anchors)
    lines = _clean_lines(rec.lines)
    candidates = [a for a in anchor_lines if not _GENERIC_ANCHOR.match(a)]
    title = candidates[0] if candidates else (lines.pop(0) if lines else "")
    rest = candidates[1:] + lines
    rest = [r for r in rest if r.lower() != title.lower()]
    company = location = None
    for line in rest[:4]:
        parts = [p.strip() for p in _SPLIT.split(line) if p.strip()]
        if company is None and len(parts) >= 2:
            company, location = parts[0], location or parts[1]
            break
        if company is None and not _LOCATION_HINT.search(line):
            company = line
        elif location is None and _LOCATION_HINT.search(line):
            location = line
        if company and location:
            break
    # "Machine Learning Engineer - Atlan" / "Backend Engineer at Plivo": the company is in the title line.
    split = re.split(r"\s+(?:-|–|at|@)\s+", title, maxsplit=1)
    if len(split) == 2 and (company is None or _LOCATION_HINT.search(company)) and not _LOCATION_HINT.search(split[1]):
        if company and location is None:
            location = company
        title, company = split[0].strip(), split[1].strip()
    if not title or not company or len(title) < 3:
        return None
    joined = " ".join(rec.lines)
    posted = parse_relative_age(joined, now=email_date) or email_date
    return AlertJob(site=rec.site, url=rec.url, title=title[:300], company=company[:200],
                    location=(location or None) and location[:300], posted_at=posted)


def parse_alert_email(html_body: str, text_body: str = "", email_date: datetime | None = None) -> list[AlertJob]:
    """Every job in one alert email."""
    date = email_date or datetime.now(timezone.utc)
    if html_body:
        parser = _Tokens()
        parser.feed(html_body)
        parser.close()
        tokens = parser.tokens
    else:
        tokens = _tokens_from_text(text_body)

    records: list[_Record] = []
    by_url: dict[str, _Record] = {}
    current: _Record | None = None
    # HTML alerts put the details after (or inside) the link; plain-text alerts put them before the URL.
    before_mode = not html_body
    pending: list[str] = []
    for tok in tokens:
        if tok[0] == "break":
            pending = []
            continue
        if tok[0] == "link":
            hit = match_job_link(tok[1])
            if hit:
                site, url = hit
                rec = by_url.get(url)
                if rec is None:
                    rec = by_url[url] = _Record(site, url)
                    records.append(rec)
                if tok[2]:
                    rec.anchors.append(tok[2])
                if before_mode and pending:
                    rec.lines.extend(pending)
                pending = []
                current = rec
                continue
            text = tok[2]
        else:
            text = tok[1]
        if not text:
            continue
        if before_mode:
            pending.append(text)
        elif current is not None:
            current.lines.append(text)
    jobs = [j for j in (_to_job(r, date) for r in records) if j]
    return jobs


def to_normalized(job: AlertJob) -> NormalizedJob:
    jd = (
        f"{job.title} at {job.company}" + (f" ({job.location})" if job.location else "") + ".\n"
        f"From your {job.site} job alert email. The full description is on the posting: {job.url}"
    )
    return build_job(
        source=JobSource.EMAIL_ALERT,
        source_job_id=f"{job.site.lower()}:{job.url}"[:250],
        source_url=job.url,
        apply_url=job.url,
        company_name=job.company,
        title=job.title,
        jd_text=jd,
        location=job.location,
        remote_type=detect_remote_type(job.location, job.title),
        posted_at=job.posted_at,
    )


def gmail_query(settings: Settings) -> str:
    senders = " OR ".join(f"from:{d}" for d in settings.job_alert_senders)
    return f"newer_than:{settings.job_alerts_lookback_days}d ({senders}) -in:sent -in:drafts"


async def sync_job_alerts(settings: Settings | None = None, *, gmail: Any = None, redis: Any = None) -> dict[str, Any]:
    """Read new alert emails, save matching jobs. Returns counts for the dashboard."""
    from app.agents.adk_agents.hunter_agent import persist_jobs
    from app.core.database import session_scope

    s = settings or default_settings
    stats: dict[str, Any] = {"emails": 0, "jobs_found": 0, "not_target_role": 0, "too_old": 0, "new_jobs": 0,
                             "already_known": 0, "by_site": {}, "ran_at": datetime.now(timezone.utc).isoformat()}
    if not s.job_alerts_enabled:
        stats["skipped"] = "JOB_ALERTS_ENABLED=false"
        return stats
    if gmail is None:
        from app.services.gmail_service import get_gmail_service

        gmail = get_gmail_service()

    ids = await gmail.search_message_ids(gmail_query(s), max_results=150)
    seen: set[str] = set()
    if redis is not None:
        try:
            seen = {m.decode() if isinstance(m, bytes) else m for m in await redis.smembers(SEEN_KEY)}
        except Exception:
            seen = set()
    new_ids = [i for i in ids if i not in seen]
    cutoff = datetime.now(timezone.utc) - timedelta(days=s.max_job_age_days) if s.max_job_age_days else None

    keep: dict[str, NormalizedJob] = {}
    for mid in new_ids:
        try:
            msg = await gmail.get_message_bodies(mid)
        except Exception as exc:  # one bad message never stops the sync
            log.warning("could not read alert email %s: %s", mid, exc)
            continue
        stats["emails"] += 1
        for job in parse_alert_email(msg["html"], msg["text"] or html_to_text(msg["html"]), msg["date"]):
            stats["jobs_found"] += 1
            stats["by_site"][job.site] = stats["by_site"].get(job.site, 0) + 1
            if not is_target_role(job.title, exclude_senior=s.exclude_senior_titles):
                stats["not_target_role"] += 1
                continue
            if cutoff and job.posted_at and job.posted_at < cutoff:
                stats["too_old"] += 1
                continue
            nj = to_normalized(job)
            keep.setdefault(nj.dedup_hash, nj)

    if keep:
        from app.models.entities import Job

        async with session_scope() as session:
            new, known = await persist_jobs(session, list(keep.values()))
            for jid in new:
                row = await session.get(Job, jid)
                if row is not None:
                    row.fit_rationale = {**(row.fit_rationale or {}), "outreach_mode": "referral"}
        stats["new_jobs"], stats["already_known"] = len(new), known
        stats["new_job_ids"] = new
    if redis is not None and new_ids:
        try:
            await redis.sadd(SEEN_KEY, *new_ids)
            await redis.expire(SEEN_KEY, 60 * 60 * 24 * 45)
        except Exception:
            log.debug("could not record processed alert emails", exc_info=True)
    return stats
