"""Job discovery from open, public sources only: ATS board APIs, RSS feeds and search APIs.

No scraping of LinkedIn / Indeed / Naukri and no headless browsers. Every source here is an endpoint its
operator publishes for programmatic reading:

    Greenhouse  GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
    Lever       GET https://api.lever.co/v0/postings/{site}?mode=json      (EU: api.eu.lever.co)
    Ashby       GET https://api.ashbyhq.com/posting-api/job-board/{board}?includeCompensation=true
    Workable    GET https://apply.workable.com/api/v1/widget/accounts/{subdomain}?details=true
    RSS         any feed URL in RSS_FEEDS
    SerpAPI     GET https://serpapi.com/search.json?engine=google_jobs

Board config entries may carry the company domain, which improves dedup and contact enrichment:
    GREENHOUSE_BOARDS=gitlab=gitlab.com,stripe=stripe.com,vercel
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

import feedparser
import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.core.config import Settings, settings as default_settings
from app.models.entities import ATSType, JobSource, RemoteType
from app.models.schemas import BoardError, FetchReport, NormalizedJob, YearsRequirement

log = logging.getLogger(__name__)

USER_AGENT = "JobPilotOS/0.1 (personal job search; reads public job board APIs)"

# --------------------------------------------------------------------------------------------------
# Text normalisation
# --------------------------------------------------------------------------------------------------

_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str | None) -> str:
    """HTML (or entity-escaped HTML, as Greenhouse returns) to readable plain text."""
    if not markup:
        return ""
    if "&lt;" in markup and "<" not in markup:
        markup = html.unescape(markup)
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_TITLE_NOISE = re.compile(r"\((?:[^)]*\d{3,}[^)]*|remote|hybrid|on-?site|contract|full[- ]time)\)", re.I)


def normalize_title(title: str) -> str:
    t = _TITLE_NOISE.sub(" ", title.lower())
    t = re.sub(r"\b(?:req|job id|jr|r)[-#:\s]*\d{3,}\b", " ", t)
    t = t.replace("full-stack", "full stack").replace("fullstack", "full stack").replace("back-end", "backend")
    t = t.replace("front-end", "frontend").replace("sr.", "senior").replace("node.js", "nodejs")
    t = re.sub(r"[^a-z0-9+#. ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_location(location: str | None, remote_type: RemoteType) -> str:
    if remote_type == RemoteType.REMOTE and not location:
        return "remote"
    if not location:
        return "unknown"
    # Fold accents (Île-de-France -> ile-de-france) before stripping punctuation.
    loc = unicodedata.normalize("NFKD", location).encode("ascii", "ignore").decode().lower()
    loc = re.sub(r"\b(gurugram)\b", "gurgaon", loc)
    loc = re.sub(r"\b(new delhi|delhi ncr|ncr)\b", "delhi", loc)
    loc = re.sub(r"\b(bengaluru)\b", "bangalore", loc)
    loc = re.sub(r"[^a-z0-9, ]+", " ", loc)
    return re.sub(r"\s+", " ", loc).strip(" ,") or "unknown"


def detect_remote_type(*hints: str | bool | None) -> RemoteType:
    """First decisive hint wins. Accepts ATS workplace fields and free text."""
    for hint in hints:
        if hint is None:
            continue
        if isinstance(hint, bool):
            if hint:
                return RemoteType.REMOTE
            continue
        h = hint.lower()
        if "hybrid" in h:
            return RemoteType.HYBRID
        if "remote" in h or "work from home" in h or "wfh" in h:
            return RemoteType.REMOTE
        if re.search(r"on-?site|in[- ]office|onsite", h):
            return RemoteType.ONSITE
    return RemoteType.UNKNOWN


# "3+ years", "3-5 years", "3 to 5 yrs", "minimum of 4 years", "at least 5 years"
_YEARS_RE = re.compile(
    r"(?P<lead>minimum(?: of)?|at least|min\.?)?\s*"
    r"(?P<min>\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(?P<max>\d{1,2})\s*\+?)?\s*"
    r"(?:years?|yrs?)\b(?P<tail>[^.\n]{0,80})",
    re.I,
)
_PREFERRED_RE = re.compile(r"prefer|nice to have|bonus|\ba plus\b|ideally|desirable", re.I)
_EXPERIENCE_RE = re.compile(r"experience|exp\b|industry|professional|hands-on|working", re.I)


def extract_years_required(text: str) -> YearsRequirement:
    """Binding experience requirement = the highest minimum stated in an experience context.

    Mentions outside an experience context ("founded 12 years ago") and implausible values (>15) are
    ignored. If every match is phrased as preferred, `preferred_only=True` so the filter can be lenient.
    """
    best: tuple[int, int | None, str, bool] | None = None
    for m in _YEARS_RE.finditer(text):
        lo = int(m.group("min"))
        hi = int(m.group("max")) if m.group("max") else None
        if lo > 15 or (hi is not None and (hi > 20 or hi < lo)):
            continue
        start = max(0, m.start() - 60)
        window = text[start : m.end()]
        if not (_EXPERIENCE_RE.search(m.group("tail") or "") or _EXPERIENCE_RE.search(window) or m.group("lead")):
            continue
        preferred = bool(_PREFERRED_RE.search(window))
        evidence = re.sub(r"\s+", " ", window).strip()
        # Prefer required over preferred; among equals, the higher minimum binds.
        rank = (not preferred, lo)
        if best is None or rank > (not best[3], best[0]):
            best = (lo, hi, evidence, preferred)
    if best is None:
        return YearsRequirement()
    return YearsRequirement(min_years=best[0], max_years=best[1], evidence=best[2][:240], preferred_only=best[3])


# Canonical skill -> pattern. Word boundaries matter: "Go" and "R" are omitted on purpose (too noisy).
_TECH_PATTERNS: dict[str, str] = {
    "Node.js": r"\bnode(?:\.?js)?\b",
    "NestJS": r"\bnest\.?js\b",
    "Express.js": r"\bexpress\.?js\b|\bnode(?:\.js)?\s*/\s*express\b|\bexpress framework\b",
    "TypeScript": r"\btypescript\b",
    "JavaScript": r"\bjavascript\b|\bes6\b",
    "Python": r"\bpython\b",
    "FastAPI": r"\bfastapi\b",
    "Django": r"\bdjango\b",
    "Flask": r"\bflask\b",
    "React": r"\breact(?:\.?js)?\b",
    "Next.js": r"\bnext\.?js\b",
    "Vue": r"\bvue(?:\.?js)?\b",
    "Angular": r"\bangular\b",
    "Java": r"\bjava\b(?!script)",
    "Spring": r"\bspring(?: boot)?\b",
    "Golang": r"\bgolang\b",
    "Rust": r"\brust\b",
    "C++": r"\bc\+\+",
    "C#": r"\bc#|\.net\b",
    "SQL": r"\bsql\b",
    "PostgreSQL": r"\bpostgres(?:ql)?\b",
    "SQL Server": r"\bsql server\b|\bmssql\b",
    "MySQL": r"\bmysql\b",
    "MongoDB": r"\bmongo(?:db)?\b",
    "Redis": r"\bredis\b",
    "Kafka": r"\bkafka\b",
    "GraphQL": r"\bgraphql\b",
    "Docker": r"\bdocker\b",
    "Kubernetes": r"\bkubernetes\b|\bk8s\b",
    "AWS": r"\baws\b|amazon web services",
    "GCP": r"\bgcp\b|google cloud",
    "Azure": r"\bazure\b",
    "LLM": r"\bllms?\b|large language model",
    "RAG": r"\brag\b|retrieval[- ]augmented",
    "LangChain": r"\blangchain\b",
    "LangGraph": r"\blanggraph\b",
    "AI Agents": r"\bagentic\b|\bai agents?\b|multi-agent",
    "Vector DB": r"\bpinecone\b|\bpgvector\b|\bweaviate\b|\bqdrant\b|\bvector (?:db|database|store)",
    "OpenCV": r"\bopencv\b|computer vision",
    "PyTorch": r"\bpytorch\b",
    "TensorFlow": r"\btensorflow\b",
    "WebSockets": r"\bwebsockets?\b",
    "Microservices": r"\bmicro-?services?\b",
}
_TECH_COMPILED = {name: re.compile(pattern, re.I) for name, pattern in _TECH_PATTERNS.items()}


def extract_tech_stack(text: str) -> tuple[str, ...]:
    return tuple(name for name, rx in _TECH_COMPILED.items() if rx.search(text))


# Title must hit one include term and no exclude term. Seniority is judged later by the years filter.
ROLE_INCLUDE = re.compile(
    r"software|full ?stack|backend|back end|frontend|web developer|node|nest|python|fastapi|react|next\.?js|"
    r"\bsde\b|\bswe\b|\bai\b|\bml\b|machine learning|genai|gen ai|llm|applications? engineer|platform engineer|"
    r"product engineer|developer",
    re.I,
)
ROLE_EXCLUDE = re.compile(
    r"\b(?:staff|principal|director|head of|vp|vice president|manager|architect|distinguished|intern(?:ship)?|"
    r"sales|account executive|recruit|marketing|designer|support engineer|qa|test engineer|android|ios|"
    r"embedded|firmware|hardware|salesforce|sap|mainframe)\b",
    re.I,
)


def is_target_role(title: str) -> bool:
    return bool(ROLE_INCLUDE.search(title)) and not ROLE_EXCLUDE.search(title)


def compute_dedup_hash(company_key: str, normalized_title: str, normalized_location: str) -> str:
    raw = f"{company_key.lower()}|{normalized_title}|{normalized_location}"
    return hashlib.sha256(raw.encode()).hexdigest()



def _parse_dt(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            ts = float(value)
            return datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, tz=timezone.utc)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def build_job(
    *,
    source: JobSource,
    source_job_id: str | None,
    source_url: str,
    company_name: str,
    title: str,
    jd_text: str,
    company_domain: str | None = None,
    ats_type: ATSType | None = None,
    board_token: str | None = None,
    apply_url: str | None = None,
    location: str | None = None,
    remote_type: RemoteType = RemoteType.UNKNOWN,
    department: str | None = None,
    employment_type: str | None = None,
    posted_at: datetime | None = None,
    salary_min: int | None = None,
    salary_max: int | None = None,
    salary_currency: str | None = None,
    salary_text: str | None = None,
) -> NormalizedJob:
    company_key = company_domain or (f"{ats_type.value}:{board_token}" if ats_type and board_token else company_name)
    norm_title = normalize_title(title)
    norm_loc = normalize_location(location, remote_type)
    full_text = f"{title}\n{jd_text}"
    return NormalizedJob(
        source=source,
        source_job_id=source_job_id,
        source_url=source_url,
        apply_url=apply_url,
        company_name=company_name,
        company_domain=company_domain,
        company_key=company_key.lower(),
        ats_type=ats_type,
        board_token=board_token,
        title=title.strip(),
        normalized_title=norm_title,
        location=location,
        normalized_location=norm_loc,
        remote_type=remote_type,
        department=department,
        employment_type=employment_type,
        jd_text=jd_text,
        posted_at=posted_at,
        years=extract_years_required(jd_text),
        tech_stack=extract_tech_stack(full_text),
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_currency,
        salary_text=salary_text,
        dedup_hash=compute_dedup_hash(company_key, norm_title, norm_loc),
    )


# --------------------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------------------


class SourceNotFound(Exception):
    """Board token / feed does not exist (404). Not retried."""


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, (httpx.TransportError, httpx.TimeoutException))


async def get_json(client: httpx.AsyncClient, url: str, **kwargs: Any) -> Any:
    async for attempt in AsyncRetrying(
        retry=retry_if_exception(_retryable),
        stop=stop_after_attempt(4),
        wait=wait_exponential_jitter(initial=1, max=20),
        reraise=True,
    ):
        with attempt:
            resp = await client.get(url, **kwargs)
            if resp.status_code == 404:
                raise SourceNotFound(url)
            resp.raise_for_status()
            return resp.json()
    raise AssertionError("unreachable")


def make_http_client(settings: Settings | None = None) -> httpx.AsyncClient:
    s = settings or default_settings
    return httpx.AsyncClient(
        timeout=s.http_timeout_seconds,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        follow_redirects=True,
        limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
    )


# --------------------------------------------------------------------------------------------------
# Connectors
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BoardSpec:
    token: str
    domain: str | None = None

    _DOMAIN_RX = re.compile(r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$")

    @classmethod
    def parse(cls, entry: str) -> BoardSpec:
        """'token' or 'token=domain'. Feed URLs may contain '=' in their query string, so only a trailing
        '=<something that looks like a domain>' is treated as the company domain."""
        entry = entry.strip()
        token, sep, maybe_domain = entry.rpartition("=")
        candidate = maybe_domain.strip().lower()
        if sep and token and cls._DOMAIN_RX.match(candidate):
            return cls(token=token.strip(), domain=candidate.removeprefix("www."))
        return cls(token=entry, domain=None)


class Connector(ABC):
    source: JobSource

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    @abstractmethod
    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]: ...


class GreenhouseConnector(Connector):
    source = JobSource.GREENHOUSE

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(
            self.client, f"https://boards-api.greenhouse.io/v1/boards/{board.token}/jobs", params={"content": "true"}
        )
        jobs = []
        for j in data.get("jobs", []):
            location = (j.get("location") or {}).get("name")
            jd = html_to_text(j.get("content"))
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(j["id"]),
                    source_url=j["absolute_url"],
                    apply_url=j["absolute_url"],
                    company_name=j.get("company_name") or board.token,
                    company_domain=board.domain,
                    ats_type=ATSType.GREENHOUSE,
                    board_token=board.token,
                    title=j["title"],
                    jd_text=jd,
                    location=location,
                    remote_type=detect_remote_type(location, jd[:600]),
                    department=", ".join(d["name"] for d in j.get("departments", []) if d.get("name")) or None,
                    posted_at=_parse_dt(j.get("first_published") or j.get("updated_at")),
                )
            )
        return jobs


class LeverConnector(Connector):
    source = JobSource.LEVER
    _HOSTS = ("https://api.lever.co", "https://api.eu.lever.co")

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data: list[dict[str, Any]] | None = None
        for host in self._HOSTS:
            try:
                data = await get_json(self.client, f"{host}/v0/postings/{board.token}", params={"mode": "json"})
                break
            except SourceNotFound:
                continue
        if data is None:
            raise SourceNotFound(f"lever:{board.token}")

        jobs = []
        for p in data:
            cats = p.get("categories") or {}
            sections = [p.get("descriptionPlain") or html_to_text(p.get("description"))]
            for lst in p.get("lists", []):
                sections.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content'))}")
            sections.append(p.get("additionalPlain") or html_to_text(p.get("additional")))
            jd = "\n\n".join(s for s in sections if s).strip()
            salary = p.get("salaryRange") or {}
            location = cats.get("location") or ", ".join(cats.get("allLocations") or []) or None
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=p["id"],
                    source_url=p["hostedUrl"],
                    apply_url=p.get("applyUrl"),
                    company_name=board.token,
                    company_domain=board.domain,
                    ats_type=ATSType.LEVER,
                    board_token=board.token,
                    title=p["text"],
                    jd_text=jd,
                    location=location,
                    remote_type=detect_remote_type(
                        None if p.get("workplaceType") in (None, "unspecified") else p.get("workplaceType"), location
                    ),
                    department=cats.get("team") or cats.get("department"),
                    employment_type=cats.get("commitment"),
                    posted_at=_parse_dt(p.get("createdAt")),
                    salary_min=salary.get("min"),
                    salary_max=salary.get("max"),
                    salary_currency=salary.get("currency"),
                )
            )
        return jobs


class AshbyConnector(Connector):
    source = JobSource.ASHBY

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(
            self.client,
            f"https://api.ashbyhq.com/posting-api/job-board/{board.token}",
            params={"includeCompensation": "true"},
        )
        jobs = []
        for j in data.get("jobs", []):
            if j.get("isListed") is False:
                continue
            locations = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or []]
            location = " / ".join(loc for loc in locations if loc) or None
            comp = j.get("compensation") or {}
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=j.get("id"),
                    source_url=j["jobUrl"],
                    apply_url=j.get("applyUrl"),
                    company_name=board.token,
                    company_domain=board.domain,
                    ats_type=ATSType.ASHBY,
                    board_token=board.token,
                    title=j["title"],
                    jd_text=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
                    location=location,
                    remote_type=detect_remote_type(j.get("workplaceType"), bool(j.get("isRemote")), location),
                    department=j.get("team") or j.get("department"),
                    employment_type=j.get("employmentType"),
                    posted_at=_parse_dt(j.get("publishedAt")),
                    salary_text=comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary"),
                )
            )
        return jobs


class WorkableConnector(Connector):
    source = JobSource.WORKABLE

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(
            self.client,
            f"https://apply.workable.com/api/v1/widget/accounts/{board.token}",
            params={"details": "true"},
        )
        company = data.get("name") or board.token
        jobs = []
        for j in data.get("jobs", []):
            location = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x) or None
            jd = html_to_text(j.get("description"))
            if j.get("experience"):
                jd = f"Experience level: {j['experience']}\n\n{jd}"
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=j.get("shortcode"),
                    source_url=j.get("url") or j.get("shortlink"),
                    apply_url=j.get("application_url"),
                    company_name=company,
                    company_domain=board.domain,
                    ats_type=ATSType.WORKABLE,
                    board_token=board.token,
                    title=j["title"],
                    jd_text=jd,
                    location=location,
                    remote_type=detect_remote_type(bool(j.get("telecommuting")), location),
                    department=j.get("department") or j.get("function"),
                    employment_type=j.get("employment_type"),
                    posted_at=_parse_dt(j.get("published_on") or j.get("created_at")),
                )
            )
        return jobs


class RSSConnector(Connector):
    source = JobSource.RSS
    # "Title at Company", "Title | Company"  or  "Company: Title" (We Work Remotely style)
    _AT_COMPANY = re.compile(r"^(?P<title>.+?)\s+(?:at|@|-|\|)\s+(?P<company>[^|\-@]+)$")
    _COMPANY_COLON = re.compile(r"^(?P<company>[^:]{2,60}):\s+(?P<title>.+)$")

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        resp = await self.client.get(board.token, headers={"Accept": "application/rss+xml, application/xml, */*"})
        if resp.status_code == 404:
            raise SourceNotFound(board.token)
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
        jobs = []
        for e in feed.entries:
            raw_title = e.get("title", "").strip()
            link = e.get("link")
            if not raw_title or not link:
                continue
            m = self._COMPANY_COLON.match(raw_title) or self._AT_COMPANY.match(raw_title)
            title, company = (m.group("title").strip(), m.group("company").strip()) if m else (raw_title, None)
            company = company or e.get("author")
            if not company:
                # Aggregator feeds without a parseable employer: the feed's own domain is not the employer,
                # and a job with no company can't be deduplicated or reached, so skip it.
                continue
            jd = html_to_text(e.get("summary") or e.get("description"))
            published = e.get("published_parsed") or e.get("updated_parsed")
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=e.get("id") or link,
                    source_url=link,
                    apply_url=link,
                    company_name=company,
                    company_domain=board.domain,
                    title=title,
                    jd_text=jd,
                    location=e.get("location"),
                    remote_type=detect_remote_type(raw_title, jd[:600]),
                    posted_at=datetime(*published[:6], tzinfo=timezone.utc) if published else None,
                )
            )
        return jobs


class SerpApiJobsConnector(Connector):
    """Google Jobs via SerpAPI. `board.token` is the search query; `board.domain` is reused as location."""

    source = JobSource.SERPAPI

    def __init__(self, client: httpx.AsyncClient, api_key: str) -> None:
        super().__init__(client)
        self.api_key = api_key

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        params = {"engine": "google_jobs", "q": board.token, "api_key": self.api_key, "hl": "en"}
        if board.domain:
            params["location"] = board.domain
        data = await get_json(self.client, "https://serpapi.com/search.json", params=params)
        if "error" in data and not data.get("jobs_results"):
            raise RuntimeError(f"SerpAPI: {data['error']}")
        jobs = []
        for r in data.get("jobs_results", []):
            ext = r.get("detected_extensions") or {}
            options = r.get("apply_options") or []
            # Prefer the employer's own careers page / ATS over aggregators.
            apply = next(
                (o["link"] for o in options if not re.search(r"linkedin|indeed|naukri|glassdoor", o.get("link", ""), re.I)),
                options[0]["link"] if options else r.get("share_link"),
            )
            url = apply or r.get("share_link") or ""
            if not url:
                continue
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=r.get("job_id"),
                    source_url=url,
                    apply_url=apply,
                    company_name=r.get("company_name") or "unknown",
                    title=r["title"],
                    jd_text=r.get("description", ""),
                    location=r.get("location"),
                    remote_type=detect_remote_type(bool(ext.get("work_from_home")), r.get("location")),
                    employment_type=ext.get("schedule_type"),
                )
            )
        return jobs


# --------------------------------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------------------------------

DEFAULT_SEARCH_QUERIES: tuple[tuple[str, str], ...] = (
    ("full stack engineer node.js react", "Delhi, India"),
    ("backend engineer python fastapi", "Delhi, India"),
    ("ai engineer llm rag", "India"),
    ("full stack developer remote", "India"),
)


async def fetch_all(
    settings: Settings | None = None,
    *,
    search_queries: Sequence[tuple[str, str]] | None = None,
    role_filter: bool = True,
    concurrency: int = 6,
    client: httpx.AsyncClient | None = None,
) -> FetchReport:
    """Poll every configured board, feed and search query. One failing source never sinks the run."""
    s = settings or default_settings
    own_client = client is None
    http = client or make_http_client(s)

    plan: list[tuple[Connector, BoardSpec]] = []
    for connector_cls, entries in (
        (GreenhouseConnector, s.greenhouse_boards),
        (LeverConnector, s.lever_boards),
        (AshbyConnector, s.ashby_boards),
        (WorkableConnector, s.workable_boards),
        (RSSConnector, s.rss_feeds),
    ):
        connector = connector_cls(http)
        plan.extend((connector, BoardSpec.parse(e) if connector_cls is not RSSConnector else BoardSpec(e)) for e in entries)
    if s.serpapi_api_key:
        serp = SerpApiJobsConnector(http, s.serpapi_api_key.get_secret_value())
        plan.extend((serp, BoardSpec(q, loc)) for q, loc in (search_queries or DEFAULT_SEARCH_QUERIES))

    sem = asyncio.Semaphore(concurrency)
    report = FetchReport()

    async def run(connector: Connector, board: BoardSpec) -> list[NormalizedJob]:
        async with sem:
            try:
                return await connector.fetch(board)
            except Exception as exc:  # isolate: record and continue
                label = "query" if isinstance(connector, SerpApiJobsConnector) else "board"
                log.warning("%s %s %r failed: %s", connector.source.value, label, board.token, exc)
                report.errors.append(BoardError(source=connector.source, board=board.token, error=str(exc)[:500]))
                return []

    try:
        batches = await asyncio.gather(*(run(c, b) for c, b in plan))
    finally:
        if own_client:
            await http.aclose()

    seen: set[str] = set()
    for job in (j for batch in batches for j in batch):
        report.fetched_total += 1
        if role_filter and not is_target_role(job.title):
            report.filtered_out += 1
            continue
        if job.dedup_hash in seen:
            report.duplicates_in_batch += 1
            continue
        seen.add(job.dedup_hash)
        report.jobs.append(job)
    return report

