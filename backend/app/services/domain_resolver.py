"""Find a company's website domain when the job didn't say it (needed before any email lookup).

Cheapest and surest first:
  1. hints   - a domain-like company slug from the page (LinkedIn company URL "parsewave-ai" -> parsewave.ai)
  2. text    - a domain or email in the title / company / description that matches the company name
               ("Hiring Python Developers - Parsewave.ai", "apply at careers@acme.in")
  3. links   - the apply / posting link when it is the company's own site (careers.acme.com -> acme.com)
  4. guess   - <name>.com / .ai / .io / .in / .co ... : must resolve in DNS AND its homepage must name the
               company (parked / for-sale pages are rejected)
  5. hunter  - Hunter's domain search by company name (1 search credit), only when allowed

Every candidate must exist in DNS. Job boards, ATS hosts, social sites and webmail are never a company domain.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlparse

import dns.asyncresolver
import dns.exception
import httpx

from app.core.config import Settings, settings as default_settings
from app.services.job_text import company_slugs

log = logging.getLogger(__name__)

NOT_A_COMPANY = re.compile(
    r"(?:^|\.)(?:linkedin|indeed|naukri|glassdoor|wellfound|angel|instahyre|foundit|monster|shine|internshala|cutshort|"
    r"hirist|iimjobs|hasjob|ziprecruiter|jooble|adzuna|talent|simplyhired|weworkremotely|remoteok|remotive|himalayas|"
    r"jobicy|workingnomads|arbeitnow|jobspresso|nodesk|realworkfromanywhere|python|ycombinator|workatastartup|"
    r"greenhouse|lever|ashbyhq|workable|smartrecruiters|recruitee|breezy|bamboohr|personio|myworkdayjobs|workday|"
    r"icims|taleo|successfactors|jobvite|keka|darwinbox|zohorecruit|freshteam|teamtailor|pinpointhq|rippling|"
    # webmail, link shorteners, form/booking tools and shared hosting: never the employer's own domain
    # (real employers such as Google or Zoho still match by name: only these exact hosts are excluded)
    r"gmail|googlemail|yahoo|outlook|hotmail|live|icloud|proton|protonmail|rediffmail|aol|"
    r"bit|tinyurl|t|lnkd|wa|forms|calendly|typeform|amazonaws|cloudfront|herokuapp|blogspot|example)\.[a-z.]+$",
    re.I,
)
PARKED = re.compile(
    r"domain (?:is )?(?:for sale|parked)|buy this domain|this domain may be for sale|hugedomains|sedo\b|dan\.com|"
    r"afternic|godaddy\.com/domainsearch|domain has expired|parkingcrew|bodis",
    re.I,
)
_DOMAIN_IN_TEXT = re.compile(
    r"(?<![\w@.-])(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+(?:com|ai|io|in|co|dev|app|tech|org|net|so|xyz|co\.in|us|uk|de|sg))\b",
    re.I,
)
_EMAIL_DOMAIN = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})")
GUESS_TLDS = ("com", "ai", "io", "in", "co", "co.in", "tech", "dev", "app")
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "edu"}


@dataclass(frozen=True, slots=True)
class DomainGuess:
    domain: str
    source: str  # hint | text | link | guess | hunter
    confidence: float


def registrable(host: str) -> str:
    """careers.acme.co.in -> acme.co.in ; jobs.acme.com -> acme.com (good enough without the PSL)."""
    labels = host.lower().strip(".").removeprefix("www.").split(".")
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else host.lower()


def _label(domain: str) -> str:
    return re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())


def matches_company(domain: str, slugs: set[str]) -> bool:
    label = _label(registrable(domain))
    return bool(label) and any(
        label == s or (len(label) >= 4 and s.startswith(label)) or (len(s) >= 4 and label.startswith(s)) for s in slugs
    )


def usable(domain: str) -> bool:
    d = domain.lower().strip(".")
    return "." in d and not NOT_A_COMPANY.search(d) and len(d) <= 253


def text_candidates(company: str, texts: Iterable[str]) -> list[str]:
    slugs = company_slugs(company)
    found: list[str] = []
    for text in texts:
        if not text:
            continue
        chunk = text[:30000]
        for m in list(_DOMAIN_IN_TEXT.finditer(chunk)) + list(_EMAIL_DOMAIN.finditer(chunk)):
            d = registrable(m.group(1))
            if usable(d) and matches_company(d, slugs) and d not in found:
                found.append(d)
    return found


def link_candidates(company: str, urls: Iterable[str | None]) -> list[str]:
    slugs = company_slugs(company)
    out: list[str] = []
    for u in urls:
        host = (urlparse(u or "").hostname or "").lower()
        if not host:
            continue
        d = registrable(host)
        if usable(d) and matches_company(d, slugs) and d not in out:
            out.append(d)
    return out


def hint_candidates(hints: Iterable[str | None]) -> list[str]:
    """'parsewave-ai' (a LinkedIn company slug) -> 'parsewave.ai'; a plain domain passes through."""
    out: list[str] = []
    for h in hints:
        h = (h or "").strip().lower().rstrip("/")
        if not h:
            continue
        h = urlparse(h).hostname or h if "://" in h else h
        m = re.fullmatch(r"([a-z0-9][a-z0-9-]*?)[-.](ai|io|com|in|co|dev|app|tech)", h)
        cand = f"{m.group(1)}.{m.group(2)}" if m else (h if "." in h else "")
        if cand and usable(cand) and cand not in out:
            out.append(registrable(cand))
    return out


def guess_candidates(company: str) -> list[str]:
    core = sorted(company_slugs(company), key=len)  # the stripped name first
    words = [w for w in re.split(r"[^a-z0-9]+", company.lower()) if w]
    hyphen = "-".join(words) if len(words) > 1 else ""
    names = list(dict.fromkeys([*core, *([hyphen] if hyphen else [])]))
    return [f"{n}.{tld}" for n in names[:2] for tld in GUESS_TLDS][:14]


async def resolves(domain: str) -> bool:
    for rtype in ("A", "AAAA", "MX"):
        try:
            answer = await dns.asyncresolver.resolve(domain, rtype, lifetime=4.0)
            if len(answer):
                return True
        except (dns.exception.DNSException, OSError):
            continue
    return False


def _page_names_company(html: str, company: str) -> bool:
    head = html[:60000]
    if PARKED.search(head):
        return False
    title = " ".join(re.findall(r"<title[^>]*>(.*?)</title>", head, re.I | re.S))
    site = " ".join(re.findall(r'<meta[^>]+(?:og:site_name|og:title|application-name)[^>]+content="([^"]*)"', head, re.I))
    hay = re.sub(r"[^a-z0-9]", "", f"{title} {site} {head[:8000]}".lower())
    return any(s in hay for s in company_slugs(company))


async def homepage_matches(client: httpx.AsyncClient, domain: str, company: str) -> bool:
    for url in (f"https://{domain}/", f"http://{domain}/"):
        try:
            resp = await client.get(url, headers={"Accept": "text/html"}, timeout=8.0)
        except httpx.HTTPError:
            continue
        final_host = registrable(resp.url.host or domain)
        if final_host != registrable(domain) and not matches_company(final_host, company_slugs(company)):
            return False  # redirected to some other business (or a parking page)
        if resp.status_code < 400 and _page_names_company(resp.text, company):
            return True
    return False


async def _hunter_lookup(client: httpx.AsyncClient, company: str, settings: Settings) -> str | None:
    if settings.hunter_api_key is None:
        return None
    resp = await client.get(
        "https://api.hunter.io/v2/domain-search",
        params={"company": company, "limit": 1},
        headers={"X-API-Key": settings.hunter_api_key.get_secret_value()},
    )
    if resp.status_code != 200:
        return None
    d = ((resp.json() or {}).get("data") or {}).get("domain")
    return registrable(d) if d and usable(d) else None


async def resolve_company_domain(
    company: str,
    *,
    title: str = "",
    jd_text: str = "",
    urls: Iterable[str | None] = (),
    hints: Iterable[str | None] = (),
    client: httpx.AsyncClient | None = None,
    settings: Settings | None = None,
    allow_guess: bool = True,
    allow_hunter: bool = False,
) -> DomainGuess | None:
    company = (company or "").strip()
    if not company_slugs(company):
        return None
    s = settings or default_settings
    ordered: list[tuple[str, str, float]] = []
    for d in hint_candidates(hints):
        ordered.append((d, "hint", 0.9))
    for d in text_candidates(company, [title, company, jd_text]):
        ordered.append((d, "text", 0.9))
    for d in link_candidates(company, urls):
        ordered.append((d, "link", 0.85))
    seen: set[str] = set()
    for d, source, conf in ordered:
        if d in seen:
            continue
        seen.add(d)
        if await resolves(d):
            return DomainGuess(d, source, conf)

    if not (allow_guess or allow_hunter):
        return None
    own = client is None
    http = client or httpx.AsyncClient(
        follow_redirects=True, timeout=8.0,
        headers={"User-Agent": "Mozilla/5.0 (compatible; JobSearchClient/1.0)"},
    )
    try:
        if allow_guess:
            guesses = [g for g in guess_candidates(company) if g not in seen]
            alive = await asyncio.gather(*(resolves(g) for g in guesses))
            sem = asyncio.Semaphore(4)

            async def check(domain: str) -> bool:
                async with sem:
                    return await homepage_matches(http, domain, company)

            live = [g for g, ok in zip(guesses, alive, strict=True) if ok]
            results = await asyncio.gather(*(check(g) for g in live))
            for g, ok in zip(live, results, strict=True):
                if ok:
                    return DomainGuess(g, "guess", 0.75)
        if allow_hunter:
            try:
                d = await _hunter_lookup(http, company, s)
            except httpx.HTTPError as exc:
                log.info("Hunter company lookup failed: %s", exc)
                d = None
            if d and await resolves(d):
                return DomainGuess(d, "hunter", 0.8)
    finally:
        if own:
            await http.aclose()
    return None
