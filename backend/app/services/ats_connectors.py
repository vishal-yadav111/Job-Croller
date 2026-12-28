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
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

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
    "C#": r"\bc#|(?<![\w.])\.net\b",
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
    "PHP": r"\bphp\b|\blaravel\b",
    "Ruby": r"\bruby\b|\brails\b",
    # "company.net" in a URL is not .NET: require no word character or dot before it.
    ".NET": r"(?<![\w.])(?:asp\.net|\.net(?:\s?core)?|dotnet)\b",
}
_TECH_COMPILED = {name: re.compile(pattern, re.I) for name, pattern in _TECH_PATTERNS.items()}


def extract_tech_stack(text: str) -> tuple[str, ...]:
    return tuple(name for name, rx in _TECH_COMPILED.items() if rx.search(text))


# Target role families: AI / ML, full stack, backend, frontend, in the Python and MERN (JS/TS) domains.
# A title must hit one include term and no exclude term; years of experience are judged later.
ROLE_INCLUDE = re.compile(
    r"software|full[\s-]?stack|back[\s-]?end|front[\s-]?end|web (?:developer|engineer)|\bmern\b|"
    r"node|nest|express|python|django|fastapi|flask|react|next\.?js|javascript|typescript|"
    r"\bsde\b|\bswe\b|\bai\b|\bml\b|machine learning|deep learning|gen ?ai|generative ai|llm|\bnlp\b|"
    r"computer vision|mlops|data scien|applied scien|prompt engineer|"
    r"applications? engineer|platform engineer|product engineer|developer|programmer",
    re.I,
)
# Role types you are not targeting, whatever the stack.
ROLE_EXCLUDE = re.compile(
    r"\b(?:staff|principal|director|head of|vp|vice president|manager|architect|distinguished|intern(?:ship)?|"
    r"sales|account executive|recruit|marketing|designer|support engineer|qa|test engineer|android|ios|"
    r"mobile|flutter|react native|embedded|firmware|hardware|salesforce|sap|mainframe|devops|sre|"
    r"site reliability|data engineer|etl|security engineer|network engineer|"
    r"blockchain|solidity|web3|unity|unreal|game developer|"
    # AI data-labelling / model-training gigs ("Freelance AI Data Contributor", "AI Trainer"), not engineering
    r"annotat\w*|labell?(?:ing|er)|data contributor|ai (?:trainer|tutor)|rater|evaluator|transcri\w*|freelance)\b",
    re.I,
)
SENIOR_TITLE = re.compile(r"\b(?:senior|sr\.?|lead)\b", re.I)
# A title that names a stack outside yours is skipped, unless it also names one of yours
# ("Full Stack Developer (React / Angular)" stays).
OFF_STACK_TITLE = re.compile(
    r"\b(?:java|php|laravel|wordpress|drupal|magento|shopify|dotnet|golang|ruby|rails|angular|"
    r"vue(?:\.?js)?|scala|kotlin|swift|cobol|rpa|uipath|servicenow|sharepoint|power bi|tableau)\b"
    r"|\basp\.net\b|(?<![\w.])\.net\b|\bc#(?!\w)",  # ".NET" and "C#" start / end with a symbol, so \b cannot frame them
    re.I,
)
IN_STACK_TITLE = re.compile(
    r"\b(?:react|node|next\.?js|mern|express|python|django|fastapi|flask|javascript|typescript|ai|ml|llm|"
    r"gen ?ai|machine learning)\b",
    re.I,
)


def is_target_role(title: str, *, exclude_senior: bool = True) -> bool:
    if not ROLE_INCLUDE.search(title) or ROLE_EXCLUDE.search(title):
        return False
    if exclude_senior and SENIOR_TITLE.search(title):
        return False
    return not (OFF_STACK_TITLE.search(title) and not IN_STACK_TITLE.search(title))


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

    @staticmethod
    def _feed_field(entry: Any, *suffixes: str) -> str | None:
        """A namespaced job field (feedparser flattens <ns:companyName> to `ns_companyname`)."""
        for suffix in suffixes:
            for key, value in entry.items():
                if key.endswith(suffix) and isinstance(value, str) and value.strip():
                    return value.strip()
        return None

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
            # Job feeds such as Himalayas (himalayasJobs:companyName) and Jobicy (job_listing:company) name
            # the employer in their own field; that beats guessing it from the title.
            explicit = self._feed_field(e, "_companyname", "_company_name", "_company")
            if explicit:
                title, company = raw_title, explicit
            else:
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
                    location=e.get("location") or self._feed_field(e, "_locationrestriction", "_location"),
                    remote_type=detect_remote_type(raw_title, jd[:600]),
                    posted_at=datetime(*published[:6], tzinfo=timezone.utc) if published else None,
                )
            )
        return jobs


_AGGREGATOR_HOST = re.compile(
    r"linkedin|indeed|naukri|glassdoor|foundit|monster|shine\.com|ziprecruiter|jooble|adzuna|talent\.com|"
    r"simplyhired|wellfound|angel\.co|instahyre|bebee|jobrapido|learn4good",
    re.I,
)


def pick_apply_link(links: Sequence[str | None]) -> str | None:
    """Best link to apply on: the company's own ATS page (JobPilot can fill it), then any non-job-board page,
    then whatever is left."""
    from app.services.apply_targets import is_supported

    urls = [u for u in links if u]
    return (
        next((u for u in urls if is_supported(u)), None)
        or next((u for u in urls if not _AGGREGATOR_HOST.search(urlparse(u).netloc or "")), None)
        or (urls[0] if urls else None)
    )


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
            apply = pick_apply_link([o.get("link") for o in options]) or r.get("share_link")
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
                    posted_at=parse_relative_age(ext.get("posted_at")),
                )
            )
        return jobs


_RELATIVE_AGE = re.compile(r"(\d+)\+?\s*(minute|hour|day|week|month)s?\s+ago", re.I)


def parse_relative_age(text: str | None, now: datetime | None = None) -> datetime | None:
    """'3 days ago' / '5 hours ago' / 'just posted' -> an approximate UTC timestamp."""
    if not text:
        return None
    now = now or datetime.now(timezone.utc)
    if re.search(r"just posted|today|just now", text, re.I):
        return now
    m = _RELATIVE_AGE.search(text)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    delta = {"minute": timedelta(minutes=n), "hour": timedelta(hours=n), "day": timedelta(days=n),
             "week": timedelta(weeks=n), "month": timedelta(days=30 * n)}[unit]
    return now - delta


class RemotiveConnector(Connector):
    """remotive.com public API (remote jobs). `board.token` is a category such as software-dev.
    Remotive asks clients to fetch at most a few times a day; fetch_all throttles it to every 6 hours."""

    source = JobSource.REMOTIVE

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(self.client, "https://remotive.com/api/remote-jobs", params={"category": board.token})
        jobs = []
        for r in data.get("jobs", []):
            if not r.get("url") or not r.get("title") or not r.get("company_name"):
                continue
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("id") or r["url"]),
                    source_url=r["url"],
                    apply_url=r["url"],
                    company_name=r["company_name"],
                    title=r["title"],
                    jd_text=html_to_text(r.get("description")),
                    location=r.get("candidate_required_location") or None,
                    remote_type=RemoteType.REMOTE,
                    employment_type=r.get("job_type"),
                    posted_at=_parse_dt(r.get("publication_date")),
                    salary_text=r.get("salary") or None,
                )
            )
        return jobs


class HackerNewsConnector(Connector):
    """The monthly 'Ask HN: Who is hiring?' thread, read through the public HN Algolia API.
    Each top-level comment is one company: 'Company | Role(s) | Location | Remote ...' then details, often
    with the hiring person's own email (picked up later as a free published contact)."""

    source = JobSource.HACKER_NEWS
    _NOT_COMPANY_HOSTS = re.compile(
        r"ycombinator\.com|linkedin\.|github\.com|medium\.com|notion\.|docs\.google|forms\.|google\.com|"
        r"youtube\.|twitter\.|x\.com|greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|wellfound|angel\.co|"
        r"bit\.ly|calendly|typeform|airtable|workatastartup",
        re.I,
    )

    def __init__(self, client: httpx.AsyncClient, *, exclude_senior: bool = True) -> None:
        super().__init__(client)
        self.exclude_senior = exclude_senior

    def _pick_title(self, segments: list[str]) -> str | None:
        for seg in segments:
            if not ROLE_INCLUDE.search(seg):
                continue
            # Split role lists on , ; & "and" but not "/" ("AI/ML Engineer", "Frontend/Backend Developer").
            pieces = [p.strip() for p in re.split(r",|;|\band\b|&", seg) if p.strip()]
            for piece in pieces:
                if is_target_role(piece, exclude_senior=self.exclude_senior):
                    return piece[:200]
            return seg[:200]
        return None

    def _company_domain(self, markup: str) -> str | None:
        for href in re.findall(r'href="([^"]+)"', html.unescape(markup)):
            host = urlparse(href).hostname or ""
            if host and not self._NOT_COMPANY_HOSTS.search(host):
                return host.lower().removeprefix("www.")
        return None

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        stories = await get_json(
            self.client, "https://hn.algolia.com/api/v1/search_by_date",
            params={"tags": "story,author_whoishiring", "hitsPerPage": 10},
        )
        story = next(
            (h for h in stories.get("hits", []) if (h.get("title") or "").lower().startswith("ask hn: who is hiring")),
            None,
        )
        if story is None:
            return []
        thread = await get_json(self.client, f"https://hn.algolia.com/api/v1/items/{story['objectID']}")
        jobs = []
        for c in thread.get("children", []):
            markup = c.get("text") or ""
            text = html_to_text(markup)
            header = next((line.strip() for line in text.splitlines() if line.strip()), "")
            if "|" not in header:
                continue  # unstructured post: no reliable company / role
            segments = [seg.strip() for seg in header.split("|") if seg.strip()]
            company = re.sub(r"\s*\(.*?\)\s*", " ", segments[0]).strip()
            title = self._pick_title(segments[1:])
            if not company or not title or len(company) > 80:
                continue
            rest = " | ".join(
                seg for seg in segments[1:]
                if title not in seg and not re.search(r"[$€£₹\d]|https?:|visa|equity|salary|intern", seg, re.I)
            )
            created = c.get("created_at_i")
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(c["id"]),
                    source_url=f"https://news.ycombinator.com/item?id={c['id']}",
                    apply_url=f"https://news.ycombinator.com/item?id={c['id']}",
                    company_name=company,
                    company_domain=self._company_domain(markup),
                    title=title,
                    jd_text=text,
                    location=rest[:200] or None,
                    remote_type=detect_remote_type(rest),
                    posted_at=datetime.fromtimestamp(created, tz=timezone.utc) if created else None,
                )
            )
        return jobs


class AdzunaConnector(Connector):
    """Adzuna job search API (free developer key). Aggregates many job boards and company sites, including
    Indian ones. `board.token` is the search query."""

    source = JobSource.ADZUNA

    def __init__(self, client: httpx.AsyncClient, app_id: str, app_key: str, country: str, max_days_old: int) -> None:
        super().__init__(client)
        self.app_id, self.app_key, self.country, self.max_days_old = app_id, app_key, country, max_days_old

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        params: dict[str, Any] = {
            "app_id": self.app_id, "app_key": self.app_key, "what": board.token,
            "results_per_page": 50, "sort_by": "date", "content-type": "application/json",
        }
        if self.max_days_old:
            params["max_days_old"] = self.max_days_old
        if board.domain:
            params["where"] = board.domain
        data = await get_json(self.client, f"https://api.adzuna.com/v1/api/jobs/{self.country}/search/1", params=params)
        jobs = []
        for r in data.get("results", []):
            company = (r.get("company") or {}).get("display_name")
            url = r.get("redirect_url")
            title = html_to_text(r.get("title"))
            if not company or not url or not title:
                continue
            real_salary = str(r.get("salary_is_predicted", "1")) == "0"  # skip Adzuna's own estimates
            description = html_to_text(r.get("description"))
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("id") or url),
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    title=title,
                    jd_text=description,
                    location=(r.get("location") or {}).get("display_name"),
                    remote_type=detect_remote_type(title, description[:400]),
                    employment_type=r.get("contract_time"),
                    posted_at=_parse_dt(r.get("created")),
                    salary_min=int(r["salary_min"]) if real_salary and r.get("salary_min") else None,
                    salary_max=int(r["salary_max"]) if real_salary and r.get("salary_max") else None,
                    salary_currency="INR" if real_salary and self.country == "in" else None,
                )
            )
        return jobs


class JoobleConnector(Connector):
    """Jooble REST API (free key). Aggregates thousands of job boards and company sites. `board.token` is the
    search keywords, `board.domain` the location."""

    source = JobSource.JOOBLE

    def __init__(self, client: httpx.AsyncClient, api_key: str, max_days_old: int) -> None:
        super().__init__(client)
        self.api_key, self.max_days_old = api_key, max_days_old

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        body: dict[str, Any] = {"keywords": board.token, "location": board.domain or "India", "page": "1"}
        if self.max_days_old:
            since = datetime.now(timezone.utc) - timedelta(days=self.max_days_old)
            body["datecreatedfrom"] = since.strftime("%Y-%m-%d")
        resp = await self.client.post(f"https://jooble.org/api/{self.api_key}", json=body)
        if resp.status_code in (401, 403):
            raise RuntimeError(f"Jooble rejected the API key (HTTP {resp.status_code})")
        resp.raise_for_status()
        jobs = []
        for r in resp.json().get("jobs", []):
            title, company, url = html_to_text(r.get("title")), (r.get("company") or "").strip(), r.get("link")
            if not title or not company or not url:
                continue
            snippet = html_to_text(r.get("snippet"))
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("id") or url),
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    title=title,
                    jd_text=snippet,
                    location=r.get("location") or None,
                    remote_type=detect_remote_type(r.get("location"), title, snippet[:300]),
                    employment_type=r.get("type") or None,
                    posted_at=_parse_dt(r.get("updated")),
                )
            )
        return jobs


class ArbeitnowConnector(Connector):
    """Arbeitnow free public JSON API (remote & global tech jobs, no API key required)."""

    source = JobSource.ARBEITNOW

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(self.client, "https://www.arbeitnow.com/api/job-board-api")
        jobs = []
        for r in (data or {}).get("data") or []:
            title = (r.get("title") or "").strip()
            company = (r.get("company_name") or "").strip()
            url = (r.get("url") or "").strip()
            if not title or not company or not url:
                continue
            jd = html_to_text(r.get("description"))
            location = (r.get("location") or "").strip() or None
            is_remote = bool(r.get("remote"))
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("slug") or url),
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    title=title,
                    jd_text=jd,
                    location=f"Remote - {location}" if is_remote and location else ("Remote" if is_remote else location),
                    remote_type=RemoteType.REMOTE if is_remote else detect_remote_type(location, title, jd[:400]),
                    posted_at=_parse_dt(r.get("created_at")),
                )
            )
        return jobs


class WorkingNomadsConnector(Connector):
    """Working Nomads free public JSON API (remote developer jobs, no API key required)."""

    source = JobSource.WORKING_NOMADS

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(self.client, "https://www.workingnomads.com/api/exposed_jobs/")
        rows = data if isinstance(data, list) else []
        jobs = []
        for r in rows[:150]:
            title = (r.get("title") or "").strip()
            company = (r.get("company_name") or "").strip()
            url = (r.get("url") or "").strip()
            if not title or not company or not url:
                continue
            location = (r.get("location") or "").strip() or "Remote"
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=url,
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    title=title,
                    jd_text=html_to_text(r.get("description")),
                    location=location,
                    remote_type=RemoteType.REMOTE,
                    department=r.get("category_name") or None,
                    posted_at=_parse_dt(r.get("pub_date")),
                )
            )
        return jobs


class JobicyConnector(Connector):
    """Jobicy free public JSON API (remote jobs, no API key required). `board.token` is a tag (e.g. dev, python, ai)."""

    source = JobSource.JOBICY

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(
            self.client, "https://jobicy.com/api/v2/remote-jobs", params={"count": "50", "tag": board.token}
        )
        jobs = []
        for r in (data or {}).get("jobs") or []:
            title = html_to_text(r.get("jobTitle"))
            company = html_to_text(r.get("companyName"))
            url = (r.get("url") or "").strip()
            if not title or not company or not url:
                continue
            geo = (r.get("jobGeo") or "").strip() or "Remote"
            sal_min = r.get("annualSalaryMin")
            sal_max = r.get("annualSalaryMax")
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("id") or url),
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    title=title,
                    jd_text=html_to_text(r.get("jobDescription") or r.get("jobExcerpt")),
                    location=geo,
                    remote_type=RemoteType.REMOTE,
                    employment_type=", ".join(r.get("jobType") or []) or None,
                    posted_at=_parse_dt(r.get("pubDate")),
                    salary_min=int(sal_min) if str(sal_min or "").isdigit() else None,
                    salary_max=int(sal_max) if str(sal_max or "").isdigit() else None,
                    salary_currency=r.get("salaryCurrency") or None,
                )
            )
        return jobs


class RemoteOkConnector(Connector):
    """RemoteOK free public JSON API (remote tech/AI roles, no API key required)."""

    source = JobSource.REMOTEOK

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(self.client, "https://remoteok.com/api")
        rows = data if isinstance(data, list) else []
        jobs = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("position") or not r.get("company"):
                continue  # first element is RemoteOK's legal metadata dict
            url = (r.get("apply_url") or r.get("url") or "").strip()
            if not url:
                continue
            if url.startswith("/"):
                url = f"https://remoteok.com{url}"
            location = (r.get("location") or "").strip() or "Remote"
            sal_min = r.get("salary_min")
            sal_max = r.get("salary_max")
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("id") or url),
                    source_url=(r.get("url") or url),
                    apply_url=url,
                    company_name=str(r["company"]).strip(),
                    title=str(r["position"]).strip(),
                    jd_text=html_to_text(r.get("description") or ""),
                    location=location,
                    remote_type=RemoteType.REMOTE,
                    posted_at=_parse_dt(r.get("date") or r.get("epoch")),
                    salary_min=int(sal_min) if str(sal_min or "").isdigit() and int(sal_min) > 0 else None,
                    salary_max=int(sal_max) if str(sal_max or "").isdigit() and int(sal_max) > 0 else None,
                    salary_currency="USD" if (sal_min or sal_max) else None,
                )
            )
        return jobs


class HimalayasConnector(Connector):
    """Himalayas free public JSON API (structured remote jobs, no API key required)."""

    source = JobSource.HIMALAYAS

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(self.client, "https://himalayas.app/jobs/api", params={"limit": "50"})
        jobs = []
        for r in (data or {}).get("jobs") or []:
            title = (r.get("title") or "").strip()
            company = (r.get("companyName") or "").strip()
            url = (r.get("applicationLink") or r.get("guid") or "").strip()
            if not title or not company or not url:
                continue
            restrictions = r.get("locationRestrictions") or []
            location = ", ".join(str(x) for x in restrictions if x) or "Remote Worldwide"
            sal_min = r.get("minSalary")
            sal_max = r.get("maxSalary")
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("guid") or url),
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    title=title,
                    jd_text=html_to_text(r.get("description") or r.get("excerpt") or ""),
                    location=location,
                    remote_type=RemoteType.REMOTE,
                    employment_type=r.get("employmentType") or None,
                    posted_at=_parse_dt(r.get("pubDate")),
                    salary_min=int(sal_min) if isinstance(sal_min, (int, float)) and sal_min > 0 else None,
                    salary_max=int(sal_max) if isinstance(sal_max, (int, float)) and sal_max > 0 else None,
                    salary_currency=r.get("currency") or None,
                )
            )
        return jobs


class TheMuseConnector(Connector):
    """The Muse official public JSON API (no API key required). `board.token` is a category name."""

    source = JobSource.THE_MUSE

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        jobs = []
        for page in (1, 2):
            data = await get_json(
                self.client,
                "https://www.themuse.com/api/public/jobs",
                params={"category": board.token, "page": str(page)},
            )
            results = (data or {}).get("results") or []
            if not results:
                break
            for r in results:
                title = (r.get("name") or "").strip()
                company = ((r.get("company") or {}).get("name") or "").strip()
                url = ((r.get("refs") or {}).get("landing_page") or "").strip()
                if not title or not company or not url:
                    continue
                locs = [loc.get("name") for loc in (r.get("locations") or []) if loc.get("name")]
                location = " / ".join(locs) or None
                jd = html_to_text(r.get("contents") or "")
                jobs.append(
                    build_job(
                        source=self.source,
                        source_job_id=str(r.get("id") or url),
                        source_url=url,
                        apply_url=url,
                        company_name=company,
                        title=title,
                        jd_text=jd,
                        location=location,
                        remote_type=detect_remote_type(location, title, jd[:400]),
                        posted_at=_parse_dt(r.get("publication_date")),
                    )
                )
        return jobs


class SmartRecruitersConnector(Connector):
    """SmartRecruiters official public Postings API (no API key required). `board.token` is the company slug."""

    source = JobSource.SMARTRECRUITERS

    def __init__(self, client: httpx.AsyncClient, *, country: str | None = None) -> None:
        super().__init__(client)
        self.country = (country or "").strip().lower() or None  # big employers post worldwide: keep one country

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        postings: list[dict[str, Any]] = []
        for offset in (0, 100, 200):  # large employers (Bosch: 500+ in India) need a few pages
            params = {"limit": "100", "offset": str(offset)}
            if self.country:
                params["country"] = self.country
            data = await get_json(
                self.client,
                f"https://api.smartrecruiters.com/v1/companies/{board.token}/postings",
                params=params,
            )
            page = (data or {}).get("content") or []
            postings += page
            if len(page) < 100 or len(postings) >= int((data or {}).get("totalFound") or 0):
                break
        jobs = []
        for r in postings:
            title = (r.get("name") or "").strip()
            pid = r.get("id")
            if not title or not pid:
                continue
            company = ((r.get("company") or {}).get("name") or board.token).strip()
            loc_obj = r.get("location") or {}
            location = ", ".join(x for x in (loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")) if x) or None
            is_remote = bool(loc_obj.get("remote"))
            url = f"https://jobs.smartrecruiters.com/{board.token}/{pid}"
            dept = ((r.get("department") or {}).get("label") or "").strip() or None
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(pid),
                    source_url=url,
                    apply_url=url,
                    company_name=company,
                    company_domain=board.domain,
                    title=title,
                    jd_text=f"{title} at {company}" + (f" ({location})" if location else "") + (f" — {dept}" if dept else ""),
                    location=f"Remote - {location}" if is_remote and location else ("Remote" if is_remote else location),
                    remote_type=RemoteType.REMOTE if is_remote else detect_remote_type(location, title),
                    department=dept,
                    employment_type=((r.get("typeOfEmployment") or {}).get("label") or None),
                    posted_at=_parse_dt(r.get("releasedDate")),
                )
            )
        return jobs


class RecruiteeConnector(Connector):
    """Recruitee official public Offers API (no API key required). `board.token` is the company subdomain."""

    source = JobSource.RECRUITEE

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        data = await get_json(self.client, f"https://{board.token}.recruitee.com/api/offers")
        jobs = []
        for r in (data or {}).get("offers") or []:
            title = (r.get("title") or "").strip()
            url = (r.get("careers_url") or r.get("careers_apply_url") or "").strip()
            if not title or not url:
                continue
            company = (r.get("company_name") or board.token).strip()
            location = (r.get("location") or "").strip() or None
            is_remote = bool(r.get("remote"))
            jd = html_to_text((r.get("description") or "") + "\n\n" + (r.get("requirements") or ""))
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("id") or url),
                    source_url=url,
                    apply_url=r.get("careers_apply_url") or url,
                    company_name=company,
                    company_domain=board.domain,
                    title=title,
                    jd_text=jd,
                    location=f"Remote - {location}" if is_remote and location else ("Remote" if is_remote else location),
                    remote_type=RemoteType.REMOTE if is_remote else detect_remote_type(location, title, jd[:400]),
                    department=(r.get("department") or None),
                    employment_type=(r.get("employment_type_code") or None),
                    posted_at=_parse_dt(r.get("published_at") or r.get("created_at")),
                )
            )
        return jobs


class _FeedConnector(Connector):
    """Shared fetch for sources that publish one public RSS / Atom feed."""

    FEED = ""

    async def _entries(self, board: BoardSpec) -> list[Any]:
        url = board.token if board.token.startswith("http") else self.FEED
        resp = await self.client.get(url, headers={"Accept": "application/rss+xml, application/atom+xml, application/xml, */*"})
        if resp.status_code == 404:
            raise SourceNotFound(url)
        resp.raise_for_status()
        return list(feedparser.parse(resp.content).entries)

    @staticmethod
    def _published(e: Any) -> datetime | None:
        published = e.get("published_parsed") or e.get("updated_parsed")
        return datetime(*published[:6], tzinfo=timezone.utc) if published else None


class HasjobConnector(_FeedConnector):
    """Hasjob (hasjob.co, run by HasGeek): Indian tech startups post jobs there. Public Atom feed.
    The employer is the bold name at the top of each entry: <strong><a href="site">Company</a></strong>."""

    source = JobSource.HASJOB
    FEED = "https://hasjob.co/feed"
    _COMPANY_RX = re.compile(
        r"<strong>\s*(?:<a[^>]*?href=\"(?P<href>[^\"]*)\"[^>]*>)?\s*(?P<name>[^<]+?)\s*(?:</a>)?\s*</strong>", re.I
    )
    _NO_SITE = re.compile(r"nowebsiteyet|example\.com|hasjob\.co", re.I)

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        jobs = []
        for e in await self._entries(board):
            title, link = (e.get("title") or "").strip(), e.get("link")
            summary = e.get("summary") or e.get("description") or ""
            m = self._COMPANY_RX.search(summary)
            if not title or not link or not m:
                continue
            company = html.unescape(m.group("name")).strip()
            host = (urlparse(m.group("href") or "").hostname or "").lower().removeprefix("www.")
            location = (e.get("location") or "").strip() or None
            jd = html_to_text(summary)
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=e.get("id") or link,
                    source_url=link,
                    apply_url=link,
                    company_name=company,
                    company_domain=host if host and not self._NO_SITE.search(host) else None,
                    title=title,
                    jd_text=jd,
                    location=location,
                    remote_type=detect_remote_type(location, title, jd[:600]),
                    posted_at=self._published(e),
                )
            )
        return jobs


class PythonJobsConnector(_FeedConnector):
    """The official Python.org job board (python.org/jobs). Public RSS feed: titles are 'Role, Company'
    and the first line of each description is the location. The feed carries no dates."""

    source = JobSource.PYTHON_JOBS
    FEED = "https://www.python.org/jobs/feed/rss/"
    _POSTED_RX = re.compile(r'Posted\s*(?:<[^>]+>\s*)*?<time[^>]*datetime="([^"]+)"', re.I | re.S)

    async def _posted_dates(self, links: list[str]) -> dict[str, datetime | None | bool]:
        """The feed has no dates, so read 'Posted <time datetime=...>' from each job page (about 20 small
        pages, a few at a time), so the 7-day age rule applies to these jobs too. False = page gone (404):
        the job was taken down but is still in the feed."""
        sem = asyncio.Semaphore(4)

        async def one(link: str) -> tuple[str, datetime | None | bool]:
            async with sem:
                try:
                    resp = await self.client.get(link, headers={"Accept": "text/html"})
                    if resp.status_code in (404, 410):
                        return link, False
                    m = self._POSTED_RX.search(resp.text) if resp.status_code == 200 else None
                    return link, _parse_dt(m.group(1)) if m else None
                except httpx.HTTPError:
                    return link, None

        return dict(await asyncio.gather(*(one(link) for link in links)))

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        jobs = []
        entries = await self._entries(board)
        dates = await self._posted_dates([e.get("link") for e in entries if e.get("link")])
        for e in entries:
            raw, link = (e.get("title") or "").strip(), e.get("link")
            title, sep, company = raw.rpartition(", ")
            if not link or not sep or not title.strip() or not company.strip() or dates.get(link) is False:
                continue
            posted = dates.get(link)
            summary = e.get("summary") or e.get("description") or ""
            first, _, rest = summary.partition("\n")
            location = html_to_text(first).strip() or None
            jd = html_to_text(rest or summary)
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=link,
                    source_url=link,
                    apply_url=link,
                    company_name=company.strip(),
                    title=title.strip(),
                    jd_text=jd,
                    location=location,
                    remote_type=detect_remote_type(location, title, jd[:600]),
                    posted_at=self._published(e) or (posted if isinstance(posted, datetime) else None),
                )
            )
        return jobs


class HNJobsConnector(Connector):
    """Job posts on Hacker News (news.ycombinator.com/jobs), mostly Y Combinator startups, read through the
    official HN Firebase API. Titles look like 'Acme (YC S21) Is Hiring a Founding Full-Stack Engineer (Remote)'."""

    source = JobSource.HN_JOBS
    API = "https://hacker-news.firebaseio.com/v0"
    _TITLE_RX = re.compile(r"^(?P<company>.+?)\s*(?:\(\s*YC[^)]*\))?\s+(?:is|are)\s+hiring\b[\s:,\-–]*(?P<rest>.*)$", re.I)
    _LOC_RX = re.compile(r"\s+in\s+(?P<loc>[A-Z][\w .,'/-]*?)\s*$")

    def __init__(self, client: httpx.AsyncClient, *, limit: int = 60) -> None:
        super().__init__(client)
        self.limit = limit

    @classmethod
    def parse_title(cls, raw: str) -> tuple[str, str, str | None] | None:
        """(company, role, location) from an HN job title; role is '' when the title names none."""
        m = cls._TITLE_RX.match(raw.strip())
        if not m:
            return None
        company, rest = m.group("company").strip(" -–|"), m.group("rest").strip()
        location = None
        paren = re.search(r"\(([^)]*)\)\s*$", rest)
        if paren:
            location, rest = paren.group(1).strip(), rest[: paren.start()].strip()
        lm = cls._LOC_RX.search(" " + rest)
        if lm:
            location = location or lm.group("loc").strip(" ,")
            rest = (" " + rest)[: lm.start()].strip()
        role = re.sub(r"^(?:an?|our|the)\s+", "", rest, flags=re.I).strip(" ,.-–")
        return company, role, location

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        ids = (await get_json(self.client, f"{self.API}/jobstories.json") or [])[: self.limit]
        sem = asyncio.Semaphore(8)

        async def item(item_id: int) -> dict[str, Any] | None:
            async with sem:
                try:
                    return await get_json(self.client, f"{self.API}/item/{item_id}.json")
                except Exception:  # one missing item never sinks the source
                    return None

        jobs = []
        for it in await asyncio.gather(*(item(i) for i in ids)):
            if not it or it.get("type") != "job" or it.get("dead") or it.get("deleted"):
                continue
            raw = html.unescape(it.get("title") or "").strip()
            parsed = self.parse_title(raw)
            if not parsed:
                continue
            company, role, location = parsed
            hn_url = f"https://news.ycombinator.com/item?id={it['id']}"
            url = it.get("url") or hn_url
            host = (urlparse(url).hostname or "").lower().removeprefix("www.")
            text = html_to_text(it.get("text"))
            jd = f"{raw}\n\n{text}".strip()
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(it["id"]),
                    source_url=hn_url,
                    apply_url=url,
                    company_name=company,
                    company_domain=host if host and not HackerNewsConnector._NOT_COMPANY_HOSTS.search(host) else None,
                    title=role or raw,
                    jd_text=jd,
                    location=location,
                    remote_type=detect_remote_type(location, raw, text[:600]),
                    posted_at=_parse_dt(it.get("time")),
                )
            )
        return jobs


class JSearchConnector(Connector):
    """JSearch on RapidAPI (free tier): Google-for-Jobs data, i.e. listings from LinkedIn, Indeed, Glassdoor and
    company career pages, with the direct apply links. `board.token` is the query."""

    source = JobSource.JSEARCH
    HOST = "jsearch.p.rapidapi.com"

    def __init__(self, client: httpx.AsyncClient, api_key: str, country: str, max_days_old: int) -> None:
        super().__init__(client)
        self.api_key, self.country, self.max_days_old = api_key, country, max_days_old

    def _date_posted(self) -> str:
        days = self.max_days_old or 30
        return "today" if days <= 1 else "3days" if days <= 3 else "week" if days <= 7 else "month"

    async def fetch(self, board: BoardSpec) -> list[NormalizedJob]:
        params = {"query": board.token, "page": "1", "num_pages": "1", "country": self.country,
                  "date_posted": self._date_posted()}
        headers = {"X-RapidAPI-Key": self.api_key, "X-RapidAPI-Host": self.HOST}
        data = await get_json(self.client, f"https://{self.HOST}/search", params=params, headers=headers)
        if isinstance(data, dict) and data.get("status") not in (None, "OK") and not data.get("data"):
            raise RuntimeError(f"JSearch: {data.get('message') or data.get('error') or data.get('status')}")
        jobs = []
        for r in (data or {}).get("data") or []:
            title, company = (r.get("job_title") or "").strip(), (r.get("employer_name") or "").strip()
            links = [r.get("job_apply_link")] + [o.get("apply_link") for o in r.get("apply_options") or []]
            apply = pick_apply_link(links)
            if not title or not company or not apply:
                continue
            location = ", ".join(x for x in (r.get("job_city"), r.get("job_state"), r.get("job_country")) if x) or None
            if r.get("job_is_remote"):
                location = f"Remote{f' - {location}' if location else ''}"
            website = r.get("employer_website") or ""
            jobs.append(
                build_job(
                    source=self.source,
                    source_job_id=str(r.get("job_id") or apply),
                    source_url=apply,
                    apply_url=apply,
                    company_name=company,
                    company_domain=(urlparse(website).hostname or "").removeprefix("www.") or None,
                    title=title,
                    jd_text=r.get("job_description") or "",
                    location=location,
                    remote_type=detect_remote_type(bool(r.get("job_is_remote")), location),
                    employment_type=r.get("job_employment_type"),
                    posted_at=_parse_dt(r.get("job_posted_at_datetime_utc") or r.get("job_posted_at_timestamp")),
                    salary_min=int(r["job_min_salary"]) if r.get("job_min_salary") else None,
                    salary_max=int(r["job_max_salary"]) if r.get("job_max_salary") else None,
                    salary_currency=r.get("job_salary_currency"),
                )
            )
        return jobs


# --------------------------------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------------------------------

# Searches for the query-based sources (Google Jobs, Adzuna, Jooble): AI/GenAI first, then Python / MERN.
ROLE_SEARCH_QUERIES: tuple[str, ...] = (
    "ai engineer",
    "generative ai engineer",
    "llm engineer",
    "machine learning engineer",
    "full stack developer",
    "python developer",
    "backend developer node.js",
    "frontend developer react",
)
# Google Jobs / JSearch use a monthly search quota, so the AI / GenAI searches come first.
DEFAULT_SEARCH_QUERIES: tuple[tuple[str, str], ...] = (
    ("ai engineer generative ai llm", "India"),
    ("ai agents python langchain rag", "India"),
    ("full stack developer mern python", "India"),
    ("backend developer python node.js", "India"),
)


_THROTTLE_KEY = "jobpilot:source_last:{}"


async def _source_due(settings: Settings, source: JobSource) -> bool:
    """False while a quota-limited source is inside its interval. Redis down -> fetch anyway (fail open)."""
    try:
        from redis.asyncio import from_url

        async with from_url(settings.redis_url) as r:
            return not await r.exists(_THROTTLE_KEY.format(source.value))
    except Exception:
        return True


async def _mark_fetched(settings: Settings, source: JobSource, hours: int) -> None:
    try:
        from redis.asyncio import from_url

        async with from_url(settings.redis_url) as r:
            # 5 minutes of slack so a run that starts a little early on the next schedule tick is not skipped.
            await r.set(_THROTTLE_KEY.format(source.value), "1", ex=max(60, hours * 3600 - 300))
    except Exception:
        log.warning("could not record the fetch time for %s; it may be fetched again early", source.value)


async def fetch_all(
    settings: Settings | None = None,
    *,
    search_queries: Sequence[tuple[str, str]] | None = None,
    role_filter: bool = True,
    concurrency: int = 6,
    client: httpx.AsyncClient | None = None,
    throttle: bool = True,
    on_source_event: Any = None,
) -> FetchReport:
    """Poll every configured board, feed and search query. One failing source never sinks the run."""
    s = settings or default_settings
    own_client = client is None
    http = client or make_http_client(s)

    from app.services.board_catalog import load_discovered_boards

    extra = load_discovered_boards()
    plan: list[tuple[Connector, BoardSpec]] = []
    for connector_cls, entries, extra_key in (
        (GreenhouseConnector, s.greenhouse_boards, "greenhouse"),
        (LeverConnector, s.lever_boards, "lever"),
        (AshbyConnector, s.ashby_boards, "ashby"),
        (WorkableConnector, s.workable_boards, "workable"),
        (SmartRecruitersConnector, s.smartrecruiters_boards, None),
        (RecruiteeConnector, s.recruitee_boards, None),
        (RSSConnector, s.rss_feeds, None),
    ):
        connector = (
            SmartRecruitersConnector(http, country=s.smartrecruiters_country)
            if connector_cls is SmartRecruitersConnector
            else connector_cls(http)
        )
        merged = list(dict.fromkeys([*entries, *(extra.get(extra_key, []) if extra_key else [])]))
        plan.extend((connector, BoardSpec.parse(e) if connector_cls is not RSSConnector else BoardSpec(e)) for e in merged)
    report = FetchReport()
    # Quota-limited sources run at most once per interval (hours), tracked in Redis across runs and workers.
    intervals = {
        JobSource.SERPAPI: s.serpapi_interval_hours,
        JobSource.REMOTIVE: 6,
        JobSource.ARBEITNOW: 6,
        JobSource.WORKING_NOMADS: 6,
        JobSource.JOBICY: 6,
        JobSource.REMOTEOK: 6,
        JobSource.HIMALAYAS: 6,
        JobSource.THE_MUSE: 6,
        JobSource.HASJOB: 6,
        JobSource.PYTHON_JOBS: 12,
        JobSource.HN_JOBS: 6,
        JobSource.ADZUNA: 12,
        JobSource.JOOBLE: s.jooble_interval_hours,
        JobSource.JSEARCH: s.jsearch_interval_hours,
    }
    due = {src: (await _source_due(s, src)) if throttle else True for src in intervals}
    for src, ok in due.items():
        if not ok:
            report.skipped_sources.append(src.value)

    if s.serpapi_api_key and due[JobSource.SERPAPI]:
        serp = SerpApiJobsConnector(http, s.serpapi_api_key.get_secret_value())
        plan.extend((serp, BoardSpec(q, loc)) for q, loc in (search_queries or DEFAULT_SEARCH_QUERIES))
    if s.remotive_categories and due[JobSource.REMOTIVE]:
        remotive = RemotiveConnector(http)
        plan.extend((remotive, BoardSpec(cat)) for cat in s.remotive_categories)
    if s.arbeitnow_enabled and due[JobSource.ARBEITNOW]:
        plan.append((ArbeitnowConnector(http), BoardSpec("global")))
    if s.working_nomads_enabled and due[JobSource.WORKING_NOMADS]:
        plan.append((WorkingNomadsConnector(http), BoardSpec("remote-dev")))
    if s.jobicy_tags and due[JobSource.JOBICY]:
        jobicy = JobicyConnector(http)
        plan.extend((jobicy, BoardSpec(tag)) for tag in s.jobicy_tags)
    if s.remoteok_enabled and due[JobSource.REMOTEOK]:
        plan.append((RemoteOkConnector(http), BoardSpec("remote")))
    if s.himalayas_enabled and due[JobSource.HIMALAYAS]:
        plan.append((HimalayasConnector(http), BoardSpec("remote")))
    if s.the_muse_enabled and due[JobSource.THE_MUSE]:
        plan.append((TheMuseConnector(http), BoardSpec("Software Engineering")))
    if s.hasjob_enabled and due[JobSource.HASJOB]:
        plan.append((HasjobConnector(http), BoardSpec(HasjobConnector.FEED)))
    if s.python_jobs_enabled and due[JobSource.PYTHON_JOBS]:
        plan.append((PythonJobsConnector(http), BoardSpec(PythonJobsConnector.FEED)))
    if s.hn_jobs_enabled and due[JobSource.HN_JOBS]:
        plan.append((HNJobsConnector(http), BoardSpec("jobstories")))
    if s.hn_whos_hiring:
        plan.append((HackerNewsConnector(http, exclude_senior=s.exclude_senior_titles), BoardSpec("whoishiring")))
    if s.adzuna_app_id and s.adzuna_app_key and due[JobSource.ADZUNA]:
        adzuna = AdzunaConnector(
            http, s.adzuna_app_id, s.adzuna_app_key.get_secret_value(), s.adzuna_country, s.max_job_age_days
        )
        plan.extend((adzuna, BoardSpec(q)) for q in ROLE_SEARCH_QUERIES)
        if s.adzuna_country.lower() == "in":
            for city in s.target_cities:
                plan.append((adzuna, BoardSpec("software developer python node react ai", city)))
    if s.jooble_api_key and due[JobSource.JOOBLE]:
        jooble = JoobleConnector(http, s.jooble_api_key.get_secret_value(), s.max_job_age_days)
        plan.extend((jooble, BoardSpec(q, s.jooble_location)) for q in ROLE_SEARCH_QUERIES)
        for city in s.target_cities:
            plan.append((jooble, BoardSpec("software developer OR full stack OR ai engineer OR python", city)))
    if s.jsearch_api_key and due[JobSource.JSEARCH]:
        jsearch = JSearchConnector(http, s.jsearch_api_key.get_secret_value(), s.jsearch_country, s.max_job_age_days)
        # Free tier is ~200 requests/month: the four broad searches once a day stay well inside it.
        plan.extend((jsearch, BoardSpec(f"{q} in {loc}")) for q, loc in DEFAULT_SEARCH_QUERIES)

    if on_source_event is not None:
        await on_source_event("plan", [(c.source.value, b.token) for c, b in plan])

    sem = asyncio.Semaphore(concurrency)
    succeeded: set[JobSource] = set()

    async def run(connector: Connector, board: BoardSpec) -> list[NormalizedJob]:
        async with sem:
            try:
                jobs = await connector.fetch(board)
                succeeded.add(connector.source)
                if on_source_event is not None:
                    await on_source_event("ok", connector.source.value, board.token, len(jobs), None)
                return jobs
            except Exception as exc:  # isolate: record and continue
                label = "query" if isinstance(connector, (SerpApiJobsConnector, JoobleConnector, JSearchConnector, AdzunaConnector)) else "board"
                log.warning("%s %s %r failed: %s", connector.source.value, label, board.token, exc)
                err_text = str(exc)[:500]
                report.errors.append(BoardError(source=connector.source, board=board.token, error=err_text))
                if on_source_event is not None:
                    await on_source_event("error", connector.source.value, board.token, 0, err_text)
                return []

    try:
        batches = await asyncio.gather(*(run(c, b) for c, b in plan))
    finally:
        if own_client:
            await http.aclose()

    if throttle:
        for src, hours in intervals.items():
            if src in succeeded:
                await _mark_fetched(s, src, hours)

    cutoff = datetime.now(timezone.utc) - timedelta(days=s.max_job_age_days) if s.max_job_age_days else None
    seen: set[str] = set()
    max_samples = 80
    for job in (j for batch in batches for j in batch):
        report.fetched_total += 1
        if role_filter and not is_target_role(job.title, exclude_senior=s.exclude_senior_titles):
            report.filtered_out += 1
            if len(report.rejected_samples) < max_samples:
                reason = (
                    "Senior/Lead title excluded"
                    if s.exclude_senior_titles and SENIOR_TITLE.search(job.title)
                    else "Outside target roles / stack"
                )
                report.rejected_samples.append({
                    "title": job.title[:160],
                    "company": job.company_name[:120],
                    "source": job.source.value,
                    "location": (job.location or "")[:100],
                    "stage": "role_filter",
                    "reason": reason,
                })
            continue
        if cutoff and job.posted_at and job.posted_at < cutoff:
            report.too_old += 1
            if len(report.rejected_samples) < max_samples:
                report.rejected_samples.append({
                    "title": job.title[:160],
                    "company": job.company_name[:120],
                    "source": job.source.value,
                    "location": (job.location or "")[:100],
                    "stage": "age_filter",
                    "reason": f"Older than {s.max_job_age_days} days",
                })
            continue
        if job.dedup_hash in seen:
            report.duplicates_in_batch += 1
            continue
        seen.add(job.dedup_hash)
        report.jobs.append(job)
    return report

