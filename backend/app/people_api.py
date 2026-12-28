"""People & pages: every page the extension scanned, every person/email found, "find people now", company
domains, and a plain answer to "why wasn't anything sent?".

Nothing here sends a message. Sending still needs: your approval of a drafted email in the Queue, Gmail
connected, DRY_RUN_MODE=false, and the daily cap / send window / kill switch (checked again at send time).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, literal_column, or_, select

from app.core.config import settings
from app.core.database import session_scope
from app.models.entities import ApprovalRequest, ApprovalStatus, Company, Contact, Job, Outreach, PageCapture
from app.services.job_text import clean_job_title

router = APIRouter()

_SITES = (
    ("linkedin", "linkedin."), ("naukri", "naukri.com"), ("indeed", "indeed."), ("wellfound", "wellfound.com"),
    ("wellfound", "angel.co"), ("glassdoor", "glassdoor."), ("instahyre", "instahyre.com"), ("foundit", "foundit."),
    ("cutshort", "cutshort.io"), ("hirist", "hirist."), ("iimjobs", "iimjobs.com"), ("internshala", "internshala.com"),
    ("greenhouse", "greenhouse.io"), ("lever", "lever.co"), ("ashby", "ashbyhq.com"), ("workable", "workable.com"),
    ("smartrecruiters", "smartrecruiters.com"), ("hasjob", "hasjob.co"), ("ycombinator", "ycombinator.com"),
)


def site_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return next((name for name, needle in _SITES if needle in host), "other")


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _enum(v: Any) -> Any:
    return getattr(v, "value", v)


async def quick_domain(company: str, *, title: str, jd_text: str, urls: list[str | None], hints: list[str | None]) -> Any:
    """Free, fast domain check (page hints, text, links; DNS only). The pipeline does the slower guessing."""
    from app.services.domain_resolver import resolve_company_domain

    try:
        return await resolve_company_domain(
            company, title=title, jd_text=jd_text, urls=urls, hints=hints, allow_guess=False, allow_hunter=False
        )
    except Exception:
        return None


# --------------------------------------------------------------------------------------------------
# Page captures (extension)
# --------------------------------------------------------------------------------------------------


class CaptureIn(BaseModel):
    url: str = Field(min_length=8, max_length=4000)
    title: str = Field(default="", max_length=500)
    company_name: str = Field(default="", max_length=255)
    company_domain: str = Field(default="", max_length=255)
    company_linkedin_url: str = Field(default="", max_length=1000)
    location: str = Field(default="", max_length=500)
    jd_text: str = Field(default="", max_length=60000)
    data: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/extension/capture", status_code=201)
async def save_capture(body: CaptureIn) -> dict[str, Any]:
    if not re.match(r"^https?://", body.url, re.I):
        raise HTTPException(422, "url must be http(s)")
    title = clean_job_title(body.title, body.company_name) if body.title else ""
    domain = (body.company_domain or "").strip().lower().removeprefix("www.") or None
    domain_source = "page" if domain else None
    if not domain and body.company_name.strip():
        guess = await quick_domain(
            body.company_name, title=body.title, jd_text=body.jd_text, urls=[body.url, body.data.get("apply_url")],
            hints=[body.company_linkedin_url, *(body.data.get("domain_hints") or [])],
        )
        if guess is not None:
            domain, domain_source = guess.domain, guess.source
    data = {k: v for k, v in body.data.items() if k != "jd_text"}
    data |= {"company_linkedin_url": body.company_linkedin_url or None, "domain_source": domain_source}
    async with session_scope() as session:
        row = PageCapture(
            url=body.url[:4000], site=site_of(body.url), title_raw=body.title[:500] or None, title=title[:500] or None,
            company_name=body.company_name[:255] or None, company_domain=domain, location=body.location[:500] or None,
            jd_text=body.jd_text or None, data=data,
        )
        session.add(row)
        await session.flush()
        capture_id = row.id
    return {
        "capture_id": capture_id, "title": title, "title_raw": body.title, "company_domain": domain,
        "domain_source": domain_source, "site": site_of(body.url),
    }


@router.get("/api/captures")
async def list_captures(
    q: str = Query(default="", max_length=200), site: str = Query(default="", max_length=40),
    limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    stmt = select(PageCapture)
    if site:
        stmt = stmt.where(PageCapture.site == site)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(PageCapture.title.ilike(like), PageCapture.title_raw.ilike(like), PageCapture.company_name.ilike(like)))
    async with session_scope() as session:
        total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = (await session.execute(stmt.order_by(PageCapture.id.desc()).offset(offset).limit(limit))).scalars().all()
        by_site = dict((await session.execute(select(PageCapture.site, func.count()).group_by(PageCapture.site))).all())
    return {
        "total": total or 0,
        "by_site": by_site,
        "items": [
            {
                "id": r.id, "url": r.url, "site": r.site, "title": r.title, "title_raw": r.title_raw,
                "company_name": r.company_name, "company_domain": r.company_domain, "location": r.location,
                "jd_chars": len(r.jd_text or ""), "jd_text": (r.jd_text or "")[:4000], "data": r.data,
                "job_id": r.job_id, "captured_at": _iso(r.captured_at),
            }
            for r in rows
        ],
    }


# --------------------------------------------------------------------------------------------------
# People found
# --------------------------------------------------------------------------------------------------


def contact_row(c: Contact, company: Company | None) -> dict[str, Any]:
    return {
        "id": c.id, "email": c.email, "full_name": c.full_name, "first_name": c.first_name, "role_title": c.role_title,
        "contact_type": _enum(c.contact_type), "source": _enum(c.source), "verification_status": _enum(c.verification_status),
        "linkedin_url": c.linkedin_url, "do_not_contact": bool(c.do_not_contact),
        "company_id": c.company_id, "company": company.name if company else None,
        "company_domain": company.domain if company else None, "found_at": _iso(getattr(c, "created_at", None)),
    }


@router.get("/api/contacts")
async def list_contacts(
    q: str = Query(default="", max_length=200), company_id: int | None = None, job_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    stmt = select(Contact, Company).join(Company, Company.id == Contact.company_id)
    if job_id is not None:  # people at the company behind this job
        stmt = stmt.where(Contact.company_id == select(Job.company_id).where(Job.id == job_id).scalar_subquery())
    if company_id is not None:
        stmt = stmt.where(Contact.company_id == company_id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Contact.email.ilike(like), Contact.full_name.ilike(like), Company.name.ilike(like), Contact.role_title.ilike(like)))
    async with session_scope() as session:
        rows = (await session.execute(stmt.order_by(Contact.id.desc()).limit(limit))).all()
        company_ids = {c.company_id for c, _ in rows}
        jobs = (
            await session.execute(
                select(Job.id, Job.title, Job.company_id, Job.status).where(Job.company_id.in_(company_ids)).order_by(Job.id.desc())
            )
        ).all() if company_ids else []
        total = await session.scalar(select(func.count()).select_from(Contact))
        with_email = await session.scalar(select(func.count()).select_from(Contact).where(Contact.email.is_not(None)))
    jobs_by_company: dict[int, list[dict[str, Any]]] = {}
    for jid, title, cid, st in jobs:
        jobs_by_company.setdefault(cid, []).append({"job_id": jid, "title": title, "status": _enum(st)})
    return {
        "total": total or 0, "with_email": with_email or 0,
        "items": [contact_row(c, co) | {"jobs": jobs_by_company.get(c.company_id, [])[:5]} for c, co in rows],
    }


class DomainIn(BaseModel):
    domain: str = Field(min_length=3, max_length=255)


@router.post("/api/companies/{company_id}/domain")
async def set_domain(company_id: int, body: DomainIn) -> dict[str, Any]:
    from app.services.domain_resolver import registrable, usable

    raw = body.domain.strip().lower()
    host = urlparse(raw if "://" in raw else f"https://{raw}").hostname or ""
    domain = registrable(host)
    if not usable(domain) or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
        raise HTTPException(422, f"'{body.domain}' is not a company website domain")
    async with session_scope() as session:
        company = await session.get(Company, company_id)
        if company is None:
            raise HTTPException(404, "company not found")
        owner = await session.scalar(select(Company.id).where(Company.domain == domain, Company.id != company_id))
        if owner is not None:
            raise HTTPException(409, f"{domain} already belongs to company #{owner}")
        company.domain = domain
    return {"company_id": company_id, "domain": domain}


@router.post("/api/jobs/{job_id}/find-people")
async def find_people_now(job_id: int) -> dict[str, Any]:
    """Look up the company website (if missing) and people + emails at the company, right now.
    Uses Hunter / Apollo / GetProspect credits for this one company. Sends nothing."""
    from app.services.domain_resolver import resolve_company_domain
    from app.services.enrichment_service import contacts_from_text, get_enrichment_service
    from app.services.pipeline_store import SqlPipelineStore

    store = SqlPipelineStore()
    brief = await store.load_job(job_id)
    if brief is None:
        raise HTTPException(404, "job not found")
    notes: list[str] = []
    domain = brief.company_domain
    domain_source = "saved" if domain else None
    if not domain:
        guess = await resolve_company_domain(
            brief.company, title=" ".join(t for t in (brief.raw_title, brief.title) if t), jd_text=brief.jd_text,
            urls=[brief.apply_url, brief.source_url], hints=brief.domain_hints,
            allow_guess=settings.domain_guessing, allow_hunter=settings.domain_lookup_hunter,
        )
        if guess is not None:
            domain, domain_source = guess.domain, guess.source
            await store.set_company_domain(brief.company_id, job_id, guess.domain, guess.source, guess.confidence)
        else:
            notes.append("Company website not found. Add it on the job page (e.g. acme.com) and try again.")
    found: list[dict[str, Any]] = []
    for cand in contacts_from_text(brief.jd_text, domain, brief.company):
        found.append(await store.save_contact(brief.company_id, cand.model_dump(mode="json")))
    if domain and brief.hiring_team:
        named, named_errors = await get_enrichment_service().find_named_people(brief.hiring_team, domain)
        notes += [f"{e.provider}: {e.error}" for e in named_errors]
        for cand in named:
            found.append(await store.save_contact(brief.company_id, cand.model_dump(mode="json")))
    if domain:
        result = await get_enrichment_service().find_contacts(domain, employee_count=brief.employee_count)
        notes += [f"{e.provider}: {e.error}" for e in result.errors]
        for cand in result.candidates:
            found.append(await store.save_contact(brief.company_id, cand.model_dump(mode="json")))
    if domain and not found and not notes:
        notes.append(f"No one with a work email was found at {domain}. Add a contact by hand on the job, or skip it.")
    await store.record_enrichment(job_id, [{k: v for k, v in f.items() if k != "id"} for f in found], notes)
    return {"job_id": job_id, "company_domain": domain, "domain_source": domain_source, "people": found, "notes": notes}


# --------------------------------------------------------------------------------------------------
# Why wasn't anything sent?
# --------------------------------------------------------------------------------------------------


@router.get("/api/outbound/readiness")
async def outbound_readiness() -> dict[str, Any]:
    from app.core.security import OutboundGuard

    gmail_connected = bool(settings.gmail_sender_email) and settings.gmail_token_path.exists()
    providers = {
        "hunter": settings.hunter_api_key is not None,
        "apollo": settings.apollo_api_key is not None,
        "getprospect": settings.getprospect_api_key is not None,
    }
    guard = OutboundGuard()
    async with session_scope() as session:
        paused = await guard.is_outbound_paused(session)
        try:
            sent_today = await guard.sends_today_db(session, settings.gmail_sender_email or "")
        except Exception:
            sent_today = None
        # Group by the select's position: a bound "type" key in both clauses becomes $1 and $3, which Postgres
        # treats as different expressions.
        kind = ApprovalRequest.payload["type"].astext.label("kind")
        pending = (
            await session.execute(
                select(kind, func.count()).where(ApprovalRequest.status == ApprovalStatus.PENDING).group_by(literal_column("1"))
            )
        ).all()
        outreach = dict((await session.execute(select(Outreach.status, func.count()).group_by(Outreach.status))).all())
        contacts = await session.scalar(select(func.count()).select_from(Contact).where(Contact.email.is_not(None)))
    waiting = {str(t or "other"): n for t, n in pending}
    blockers: list[dict[str, str]] = []
    if settings.dry_run_mode:
        blockers.append({"key": "dry_run", "text": "DRY_RUN_MODE is on: approved emails are saved as Gmail drafts (or previews) and never sent.",
                         "fix": "Set DRY_RUN_MODE=false in .env and restart when you want real sending."})
    if not gmail_connected:
        blockers.append({"key": "gmail", "text": "Gmail is not connected, so nothing can be drafted in or sent from your inbox.",
                         "fix": "Connect Gmail (SETUP.md section 8: scripts/gmail_authorize.py) and set GMAIL_SENDER_EMAIL."})
    if paused:
        blockers.append({"key": "paused", "text": "Outbound is paused (kill switch).", "fix": "Resume outbound on the Queue page."})
    if not any(providers.values()):
        blockers.append({"key": "providers", "text": "No email-finder key: people can only come from emails printed in the job post.",
                         "fix": "Add GETPROSPECT_API_KEY (free plan) or HUNTER_API_KEY to .env."})
    if waiting.get("contact_needed"):
        blockers.append({"key": "contact_needed", "text": f"{waiting['contact_needed']} job(s) are waiting for a person to email: no contact was found.",
                         "fix": "Open the job, click 'Find people now' (or add the company website), then pick a person in the Queue."})
    if not contacts:
        blockers.append({"key": "no_contacts", "text": "No contact with an email has been found yet, so no email could be written to anyone.",
                         "fix": "Fit-review approvals only say a job fits; an email is drafted after a person is found."})
    return {
        "can_send": not (settings.dry_run_mode or not gmail_connected or paused),
        "dry_run": settings.dry_run_mode, "gmail_connected": gmail_connected, "paused": paused,
        "daily_cap": settings.daily_send_cap, "sent_today": sent_today,
        "providers": providers, "waiting": waiting,
        "outreach": {str(_enum(k)): v for k, v in outreach.items()}, "contacts_with_email": contacts or 0,
        "blockers": blockers,
    }
