"""Find a real person to email at a company: Hunter.io, Apollo.io, GetProspect and an MX sanity check.

Preference order (a real person always beats a role inbox):
  small companies (<= 50 people): CTO / founder > engineering manager > tech lead > technical recruiter
  larger companies:                engineering manager > tech lead > technical recruiter > CTO > recruiter
  careers@ / jobs@ only when no person is found; noreply@ and similar are never used.
Verification outweighs one rank step: a verified engineering manager beats an unverified CTO, because a
bounce costs sender reputation (and with it every future email) more than a less senior recipient does.

Credit notes
  * Hunter domain search costs 1 credit per 10 emails without filters, but 1 credit PER EMAIL with
    seniority/department filters, so we search unfiltered (type=personal) and filter locally.
  * Apollo people search is free but returns no emails; each `people/match` enrichment costs a credit, so
    only the top `max_enrich` candidates are enriched.
  * GetProspect people search (filtered by company domain) is free and returns names, titles and LinkedIn;
    revealing an email via the Email Finder costs 1 credit per VALID email (not_found is free), so only the
    best GETPROSPECT_MAX_EMAILS people by role are revealed. Official API only: api.getprospect.com/v2.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx

from pydantic import ValidationError

from app.core.config import Settings, settings as default_settings
from app.models.entities import ContactSource, ContactType, VerificationStatus
from app.models.schemas import ContactCandidate, EnrichmentResult, ProviderError
from app.services.ats_connectors import get_json, make_http_client

log = logging.getLogger(__name__)

HUNTER_BASE = "https://api.hunter.io/v2"
APOLLO_BASE = "https://api.apollo.io/api/v1"
GETPROSPECT_BASE = "https://api.getprospect.com/v2"

NEVER_CONTACT_LOCAL = re.compile(
    r"^(?:no-?reply|do-?not-?reply|donotreply|mailer-daemon|postmaster|abuse|privacy|legal|security|"
    r"support|help|billing|invoices?|sales|press|media|webmaster|admin|unsubscribe)\b",
    re.I,
)
GENERIC_INBOX_LOCAL = re.compile(r"^(?:careers?|jobs?|hr|talent|recruit(?:ing|ment)?|hiring|people|hello|info|contact|team)\b", re.I)

_TITLE_RULES: tuple[tuple[re.Pattern[str], ContactType], ...] = (
    (re.compile(r"\bcto\b|chief technology|chief technical", re.I), ContactType.CTO),
    (re.compile(r"engineering manager|manager,? (?:software )?engineering|head of (?:engineering|technology|product engineering)|"
                r"vp,? (?:of )?engineering|vice president,? engineering|director,? (?:of )?engineering|"
                r"engineering director|hiring manager", re.I), ContactType.HIRING_MANAGER),
    (re.compile(r"tech(?:nical)? lead|engineering lead|lead (?:software )?(?:engineer|developer)|staff engineer|principal engineer|"
                r"\barchitect\b|team lead", re.I), ContactType.ENGINEERING_LEAD),
    (re.compile(r"(?:technical|tech|engineering|it) (?:recruit|talent)|talent acquisition.*(?:tech|engineer)", re.I),
     ContactType.TECHNICAL_RECRUITER),
    (re.compile(r"recruit|talent acquisition|talent partner|\bhr\b|human resources|people (?:ops|partner)", re.I),
     ContactType.RECRUITER),
    (re.compile(r"\bfounder\b|co-founder|\bceo\b", re.I), ContactType.CTO),  # small-company decision makers
    # Engineers on the team: they can refer you. Last, so managers / recruiters above always win.
    (re.compile(r"(?:software|backend|back-end|frontend|front-end|full[- ]?stack|ml|machine learning|ai|data|platform|"
                r"devops|cloud|web|mobile|python|java|node|react)\s*(?:engineer|developer)|\bsde\b|\bswe\b|"
                r"\bmember of technical staff\b|\bdeveloper\b", re.I), ContactType.PEER_ENGINEER),
)

_PRIORITY_SMALL = {
    ContactType.CTO: 100,
    ContactType.HIRING_MANAGER: 90,
    ContactType.ENGINEERING_LEAD: 80,
    ContactType.TECHNICAL_RECRUITER: 70,
    ContactType.RECRUITER: 50,
    ContactType.PEER_ENGINEER: 30,
    ContactType.GENERIC_INBOX: 10,
}
_PRIORITY_LARGE = {
    ContactType.HIRING_MANAGER: 100,
    ContactType.ENGINEERING_LEAD: 90,
    ContactType.TECHNICAL_RECRUITER: 85,
    ContactType.CTO: 70,
    ContactType.RECRUITER: 60,
    ContactType.PEER_ENGINEER: 40,
    ContactType.GENERIC_INBOX: 10,
}
_VERIFICATION_BONUS = {
    VerificationStatus.VERIFIED: 25,
    VerificationStatus.ACCEPT_ALL: 8,
    VerificationStatus.UNVERIFIED: 0,
    VerificationStatus.INVALID: -1000,
}

_HUNTER_STATUS = {
    "valid": VerificationStatus.VERIFIED,
    "accept_all": VerificationStatus.ACCEPT_ALL,
    "invalid": VerificationStatus.INVALID,
    "disposable": VerificationStatus.INVALID,
    "webmail": VerificationStatus.UNVERIFIED,
    "unknown": VerificationStatus.UNVERIFIED,
}
_APOLLO_STATUS = {
    "verified": VerificationStatus.VERIFIED,
    "likely to engage": VerificationStatus.ACCEPT_ALL,
    "unverified": VerificationStatus.UNVERIFIED,
    "unavailable": VerificationStatus.INVALID,
}

GETPROSPECT_TITLES = (
    "engineering manager", "head of engineering", "vp engineering", "director of engineering", "cto",
    "chief technology", "founder", "tech lead", "technical recruiter", "talent acquisition", "recruiter",
    "software engineer", "developer",
)

APOLLO_TITLES = (
    "engineering manager",
    "head of engineering",
    "vp engineering",
    "director of engineering",
    "cto",
    "tech lead",
    "technical recruiter",
    "talent acquisition",
)


def classify_title(title: str | None) -> ContactType | None:
    if not title:
        return None
    for pattern, contact_type in _TITLE_RULES:
        if pattern.search(title):
            return contact_type
    return None


def normalize_domain(domain: str) -> str:
    d = domain.strip().lower()
    d = re.sub(r"^https?://", "", d).split("/", 1)[0]
    return d.removeprefix("www.")


def is_contactable(email: str, domain: str) -> bool:
    local, _, email_domain = email.lower().partition("@")
    if not local or NEVER_CONTACT_LOCAL.match(local):
        return False
    # Same company domain (or a subdomain of it), never a personal webmail address.
    return email_domain == domain or email_domain.endswith("." + domain)


_EMAIL_IN_TEXT = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w-])")
_FIRST_LAST = re.compile(r"^([a-z]{2,})[._]([a-z]{2,})$")


def contacts_from_text(text: str, domain: str | None, company_name: str = "") -> list[ContactCandidate]:
    """Emails the company itself published in the job posting (free, no API call).

    Kept only if they are contactable at the company's own domain (never noreply@, support@, webmail or a
    third-party agency). Without a known domain, the email domain must contain the company's name.
    """
    slug = re.sub(r"[^a-z0-9]", "", company_name.lower())
    out: list[ContactCandidate] = []
    for raw in dict.fromkeys(m.group(0).rstrip(".").lower() for m in _EMAIL_IN_TEXT.finditer(text or "")):
        local, _, email_domain = raw.partition("@")
        if domain:
            if not is_contactable(raw, normalize_domain(domain)):
                continue
        elif NEVER_CONTACT_LOCAL.match(local) or not slug or slug not in email_domain.replace("-", "").replace(".", ""):
            continue
        generic = bool(GENERIC_INBOX_LOCAL.match(local))
        names = _FIRST_LAST.match(local)
        try:
            candidate = ContactCandidate(
                email=raw,
                first_name=names.group(1).capitalize() if names and not generic else None,
                full_name=f"{names.group(1).capitalize()} {names.group(2).capitalize()}" if names and not generic else None,
                contact_type=ContactType.GENERIC_INBOX if generic else ContactType.RECRUITER,
                source=ContactSource.ATS_LISTING,
                verification_status=VerificationStatus.UNVERIFIED,
                source_confidence=0.6 if not generic else 0.4,
            )
        except ValidationError:
            continue
        out.append(candidate)
    # A named person in the posting beats a careers@ inbox.
    return sorted(out, key=lambda c: c.contact_type == ContactType.GENERIC_INBOX)


def rank_candidates(candidates: list[ContactCandidate], employee_count: int | None) -> list[ContactCandidate]:
    priority = _PRIORITY_SMALL if employee_count is not None and employee_count <= 50 else _PRIORITY_LARGE
    ranked = [
        c.model_copy(
            update={
                "rank_score": priority[c.contact_type]
                + _VERIFICATION_BONUS[c.verification_status]
                + 10 * (c.source_confidence or 0)
                + (3 if c.full_name else 0)
            }
        )
        for c in candidates
        if c.verification_status != VerificationStatus.INVALID
    ]
    return sorted(ranked, key=lambda c: c.rank_score, reverse=True)


def _merge(candidates: list[ContactCandidate]) -> list[ContactCandidate]:
    """One candidate per email; keep the better-verified, more complete record."""
    by_email: dict[str, ContactCandidate] = {}
    for c in candidates:
        key = c.email.lower()
        prev = by_email.get(key)
        if prev is None or (_VERIFICATION_BONUS[c.verification_status], bool(c.full_name)) > (
            _VERIFICATION_BONUS[prev.verification_status],
            bool(prev.full_name),
        ):
            by_email[key] = c
    return list(by_email.values())


class EnrichmentService:
    def __init__(self, settings: Settings | None = None, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings or default_settings
        self._client = client

    # --- MX ----------------------------------------------------------------------------------------

    @staticmethod
    async def check_mx(domain: str) -> bool | None:
        """True: accepts mail. False: domain has no MX/doesn't exist. None: DNS inconclusive."""
        try:
            answer = await dns.asyncresolver.resolve(domain, "MX", lifetime=5.0)
            return any(str(r.exchange).rstrip(".") for r in answer)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoNameservers):
            return False
        except dns.exception.DNSException:
            return None

    # --- Hunter ------------------------------------------------------------------------------------

    def _hunter_headers(self) -> dict[str, str]:
        assert self.settings.hunter_api_key is not None
        return {"X-API-Key": self.settings.hunter_api_key.get_secret_value()}

    async def hunter_domain_search(
        self, client: httpx.AsyncClient, domain: str, *, email_type: str = "personal", limit: int = 10
    ) -> list[ContactCandidate]:
        data = await get_json(
            client,
            f"{HUNTER_BASE}/domain-search",
            params={"domain": domain, "type": email_type, "limit": limit},
            headers=self._hunter_headers(),
        )
        out: list[ContactCandidate] = []
        for e in (data.get("data") or {}).get("emails", []):
            email = e.get("value")
            if not email or not is_contactable(email, domain):
                continue
            local = email.split("@", 1)[0]
            if e.get("type") == "generic" or GENERIC_INBOX_LOCAL.match(local):
                contact_type: ContactType | None = ContactType.GENERIC_INBOX
            else:
                contact_type = classify_title(e.get("position"))
            if contact_type is None:
                continue  # a person in an unrelated role (sales, finance, ...)
            first, last = e.get("first_name"), e.get("last_name")
            status = ((e.get("verification") or {}).get("status") or "unknown").lower()
            out.append(
                ContactCandidate(
                    email=email,
                    full_name=" ".join(x for x in (first, last) if x) or None,
                    first_name=first,
                    role_title=e.get("position"),
                    contact_type=contact_type,
                    source=ContactSource.HUNTER,
                    verification_status=_HUNTER_STATUS.get(status, VerificationStatus.UNVERIFIED),
                    source_confidence=min(max((e.get("confidence") or 0) / 100, 0.0), 1.0),
                    linkedin_url=e.get("linkedin"),
                )
            )
        return out

    async def hunter_verify(self, client: httpx.AsyncClient, email: str) -> VerificationStatus:
        data = await get_json(
            client, f"{HUNTER_BASE}/email-verifier", params={"email": email}, headers=self._hunter_headers()
        )
        status = ((data.get("data") or {}).get("status") or "unknown").lower()
        return _HUNTER_STATUS.get(status, VerificationStatus.UNVERIFIED)

    # --- Apollo ------------------------------------------------------------------------------------

    def _apollo_headers(self) -> dict[str, str]:
        assert self.settings.apollo_api_key is not None
        return {
            "x-api-key": self.settings.apollo_api_key.get_secret_value(),
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
        }

    async def apollo_search_and_enrich(
        self, client: httpx.AsyncClient, domain: str, *, max_enrich: int
    ) -> list[ContactCandidate]:
        params: list[tuple[str, str | int]] = [("q_organization_domains_list[]", domain), ("per_page", 25), ("page", 1)]
        params += [("person_titles[]", t) for t in APOLLO_TITLES]
        resp = await client.post(f"{APOLLO_BASE}/mixed_people/api_search", params=params, headers=self._apollo_headers())
        resp.raise_for_status()
        people = [p for p in resp.json().get("people", []) if p.get("has_email") and classify_title(p.get("title"))]
        # Enrich the most relevant first: rank by title priority before spending credits.
        people.sort(key=lambda p: _PRIORITY_LARGE[classify_title(p.get("title")) or ContactType.RECRUITER], reverse=True)

        out: list[ContactCandidate] = []
        for p in people[:max_enrich]:
            person_id = p.get("id") or p.get("person_id")
            if not person_id:
                continue
            r = await client.post(
                f"{APOLLO_BASE}/people/match",
                params={"id": person_id, "reveal_personal_emails": "false"},
                headers=self._apollo_headers(),
            )
            if r.status_code >= 400:
                log.info("Apollo enrichment failed for a candidate at %s: HTTP %s", domain, r.status_code)
                continue
            person = r.json().get("person") or {}
            email = person.get("email")
            if not email or "email_not_unlocked" in email or not is_contactable(email, domain):
                continue
            contact_type = classify_title(person.get("title")) or classify_title(p.get("title"))
            if contact_type is None:
                continue
            status = (person.get("email_status") or "unverified").lower()
            confidence = {"high": 0.9, "medium": 0.6, "low": 0.3}.get(str(person.get("match_confidence")).lower())
            out.append(
                ContactCandidate(
                    email=email,
                    full_name=person.get("name"),
                    first_name=person.get("first_name"),
                    role_title=person.get("title"),
                    contact_type=contact_type,
                    source=ContactSource.APOLLO,
                    verification_status=_APOLLO_STATUS.get(status, VerificationStatus.UNVERIFIED),
                    source_confidence=confidence,
                    linkedin_url=person.get("linkedin_url"),
                )
            )
        return out

    # --- GetProspect --------------------------------------------------------------------------------

    def _gp_headers(self) -> dict[str, str]:
        assert self.settings.getprospect_api_key is not None
        return {"x-api-key": self.settings.getprospect_api_key.get_secret_value(), "Content-Type": "application/json"}

    @staticmethod
    def _gp_people(payload: Any) -> list[dict[str, Any]]:
        data = (payload or {}).get("data", payload)
        if isinstance(data, dict):
            data = data.get("people") or data.get("items") or data.get("results") or []
        return [p for p in data if isinstance(p, dict)] if isinstance(data, list) else []

    async def getprospect_search(
        self, client: httpx.AsyncClient, domain: str, *, max_reveal: int
    ) -> list[ContactCandidate]:
        """People at `domain` (free search), then reveal emails for the best few by role (1 credit each)."""
        base_filters: dict[str, Any] = {"company": {"domain": {"include": [domain]}}}
        body = {
            "filters": {**base_filters, "person_job_title": {"include": list(GETPROSPECT_TITLES), "match_mode": "CONTAINS"}},
            "page": 1,
            "per_page": 25,
        }
        resp = await client.post(f"{GETPROSPECT_BASE}/people/search", json=body, headers=self._gp_headers(), timeout=60)
        if resp.status_code == 400:  # filter shape not accepted: plain company search, filter titles locally
            resp = await client.post(
                f"{GETPROSPECT_BASE}/people/search", json={"filters": base_filters, "page": 1, "per_page": 25},
                headers=self._gp_headers(), timeout=60,
            )
        resp.raise_for_status()
        people = []
        for p in self._gp_people(resp.json()):
            pos = p.get("primary_position") or {}
            title = pos.get("job_title") or pos.get("normalized_job_title") or p.get("job_title") or p.get("title")
            contact_type = classify_title(title)
            if contact_type is None:
                continue
            people.append((p, title, contact_type))
        people.sort(key=lambda x: _PRIORITY_LARGE[x[2]], reverse=True)

        out: list[ContactCandidate] = []
        revealed = 0
        for p, title, contact_type in people:
            first, last = p.get("first_name"), p.get("last_name")
            full = p.get("full_name") or " ".join(x for x in (first, last) if x) or None
            email_obj = p.get("email") if isinstance(p.get("email"), dict) else {}
            email = email_obj.get("address") if email_obj.get("revealed", True) else None
            status = str(email_obj.get("status") or "").lower()
            if not email and revealed < max_reveal and (full or (first and last)):
                revealed += 1
                find = {"data": {"domain": domain, **({"first_name": first, "last_name": last} if first and last else {"full_name": full})}}
                r = await client.post(f"{GETPROSPECT_BASE}/email/find", json=find, headers=self._gp_headers(), timeout=95)
                if r.status_code == 200:
                    d = (r.json() or {}).get("data") or {}
                    email, status = d.get("email"), str(d.get("status") or "").lower()
                elif r.status_code in (401, 402, 429):
                    r.raise_for_status()  # bad key / out of credits / rate limited: stop and report
            if not email or not is_contactable(email, domain):
                continue
            out.append(
                ContactCandidate(
                    email=email,
                    full_name=full,
                    first_name=first,
                    role_title=title,
                    contact_type=contact_type,
                    source=ContactSource.GETPROSPECT,
                    verification_status={"valid": VerificationStatus.VERIFIED, "accept_all": VerificationStatus.ACCEPT_ALL,
                                         "invalid": VerificationStatus.INVALID}.get(status, VerificationStatus.UNVERIFIED),
                    source_confidence=0.85 if status == "valid" else 0.5,
                    linkedin_url=p.get("linkedin_url"),
                )
            )
        return out

    async def find_named_people(
        self, people: list[dict[str, Any]], domain: str, *, limit: int = 3
    ) -> tuple[list[ContactCandidate], list[ProviderError]]:
        """Work email for people named on the job page (e.g. LinkedIn's "Meet the hiring team"), by name + domain.
        GetProspect Email Finder (1 credit per valid email) or, without a GetProspect key, Hunter Email Finder."""
        domain = normalize_domain(domain)
        has_gp = self.settings.getprospect_api_key is not None
        has_hunter = self.settings.hunter_api_key is not None
        errors: list[ProviderError] = []
        if not people or not (has_gp or has_hunter):
            return [], errors
        own_client = self._client is None
        client = self._client or make_http_client(self.settings)
        out: list[ContactCandidate] = []
        try:
            for person in people[:limit]:
                name = re.sub(r"\s+", " ", str(person.get("name") or "")).strip()
                parts = name.split(" ")
                if len(parts) < 2:
                    continue
                first, last = parts[0], parts[-1]
                email, status, source = None, "", ContactSource.GETPROSPECT if has_gp else ContactSource.HUNTER
                try:
                    if has_gp:
                        r = await client.post(
                            f"{GETPROSPECT_BASE}/email/find", headers=self._gp_headers(), timeout=95,
                            json={"data": {"first_name": first, "last_name": last, "domain": domain}},
                        )
                        if r.status_code in (401, 402, 429):
                            r.raise_for_status()
                        d = ((r.json() or {}).get("data") or {}) if r.status_code == 200 else {}
                        email, status = d.get("email"), str(d.get("status") or "").lower()
                    else:
                        data = await get_json(
                            client, f"{HUNTER_BASE}/email-finder", headers=self._hunter_headers(),
                            params={"domain": domain, "first_name": first, "last_name": last},
                        )
                        d = data.get("data") or {}
                        email = d.get("email")
                        status = str((d.get("verification") or {}).get("status") or "").lower()
                except Exception as exc:
                    errors.append(ProviderError(provider=source.value, error=f"email finder: {exc}"[:500]))
                    break
                if not email or not is_contactable(email, domain):
                    continue
                title = person.get("title") or None
                out.append(
                    ContactCandidate(
                        email=email, full_name=name, first_name=first, role_title=title,
                        contact_type=classify_title(title) or ContactType.RECRUITER, source=source,
                        verification_status={"valid": VerificationStatus.VERIFIED, "accept_all": VerificationStatus.ACCEPT_ALL,
                                             "invalid": VerificationStatus.INVALID}.get(status, VerificationStatus.UNVERIFIED),
                        source_confidence=0.9 if status == "valid" else 0.6,
                        linkedin_url=person.get("profile_url") or None,
                    )
                )
        finally:
            if own_client:
                await client.aclose()
        return out, errors

    # --- pipeline ----------------------------------------------------------------------------------

    async def find_contacts(
        self, domain: str, *, employee_count: int | None = None, max_enrich: int = 2
    ) -> EnrichmentResult:
        domain = normalize_domain(domain)
        result = EnrichmentResult(domain=domain)
        result.domain_has_mx = await self.check_mx(domain)
        if result.domain_has_mx is False:
            result.errors.append(ProviderError(provider="dns", error="domain has no MX records"))
            return result

        has_hunter = self.settings.hunter_api_key is not None
        has_apollo = self.settings.apollo_api_key is not None
        has_gp = self.settings.getprospect_api_key is not None
        if not (has_hunter or has_apollo or has_gp):
            result.errors.append(ProviderError(provider="config", error="no HUNTER_API_KEY, APOLLO_API_KEY or GETPROSPECT_API_KEY"))
            return result

        own_client = self._client is None
        client = self._client or make_http_client(self.settings)
        try:
            calls: dict[str, Any] = {}
            if has_hunter:
                calls["hunter"] = self.hunter_domain_search(client, domain)
            if has_apollo:
                calls["apollo"] = self.apollo_search_and_enrich(client, domain, max_enrich=max_enrich)
            if has_gp:
                calls["getprospect"] = self.getprospect_search(client, domain, max_reveal=self.settings.getprospect_max_emails)
            outcomes = await asyncio.gather(*calls.values(), return_exceptions=True)

            found: list[ContactCandidate] = []
            for provider, outcome in zip(calls, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    result.errors.append(ProviderError(provider=provider, error=f"{type(outcome).__name__}: {outcome}"[:500]))
                else:
                    found.extend(outcome)

            if has_hunter and not any(c.contact_type != ContactType.GENERIC_INBOX for c in found):
                try:
                    found.extend(await self.hunter_domain_search(client, domain, email_type="generic", limit=5))
                except Exception as exc:
                    result.errors.append(ProviderError(provider="hunter", error=f"generic search: {exc}"[:500]))

            ranked = rank_candidates(_merge(found), employee_count)

            # Verify the front-runner(s) before committing to them; drop any that come back invalid.
            if has_hunter:
                for idx, cand in enumerate(ranked[:3]):
                    if cand.verification_status == VerificationStatus.VERIFIED:
                        break
                    try:
                        status = await self.hunter_verify(client, cand.email)
                    except Exception as exc:
                        result.errors.append(ProviderError(provider="hunter", error=f"verify: {exc}"[:500]))
                        break
                    ranked[idx] = cand.model_copy(update={"verification_status": status})
                    if status != VerificationStatus.INVALID:
                        break
                ranked = rank_candidates(ranked, employee_count)

            if not ranked:
                bounced = sum(1 for c in _merge(found) if c.verification_status == VerificationStatus.INVALID)
                if bounced:
                    result.errors.append(ProviderError(
                        provider="verify",
                        error=(f"{bounced} {'person' if bounced == 1 else 'people'} found at {domain}, but every email failed "
                               "verification (it would bounce), so none were kept"),
                    ))
            result.candidates = ranked
            result.best = ranked[0] if ranked else None
            return result
        finally:
            if own_client:
                await client.aclose()


_enrichment_service: EnrichmentService | None = None


def get_enrichment_service() -> EnrichmentService:
    global _enrichment_service
    if _enrichment_service is None:
        _enrichment_service = EnrichmentService()
    return _enrichment_service
