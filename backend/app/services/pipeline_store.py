"""Persistence used by the orchestrator graph.

The graph talks to Postgres only through `PipelineStore`, which keeps nodes small and lets the whole graph
run offline in tests against an in-memory store. Every write here is idempotent: LangGraph re-executes a
node after a crash or retry, and re-executes a node containing interrupt() when it is resumed.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from sqlalchemy import func, select

from app.core.config import FOLLOWUP_SCHEDULE_DAYS
from app.core.database import session_scope
from app.models.entities import (
    ApprovalKind,
    ApprovalRequest,
    ApprovalStatus,
    Company,
    Contact,
    ContactSource,
    ContactType,
    EmailThread,
    FitTier,
    Job,
    Outreach,
    OutreachStatus,
    PipelineStatus,
    QAAudit,
    QAReviewer,
    SequenceStep,
    ThreadStatus,
    VerificationStatus,
)
from app.models.schemas import JobBrief

SEQUENCE: tuple[SequenceStep, ...] = (SequenceStep.INITIAL, SequenceStep.FOLLOWUP_DAY4, SequenceStep.FINAL_DAY10)
ACTIVE_OUTREACH = {
    OutreachStatus.AWAITING_APPROVAL,
    OutreachStatus.APPROVED,
    OutreachStatus.SCHEDULED,
    OutreachStatus.SENT,
}
_LOCKED_OUTREACH = {OutreachStatus.APPROVED, OutreachStatus.SCHEDULED, OutreachStatus.SENT, OutreachStatus.DRY_RUN_DRAFTED}


def next_followup(completed: SequenceStep, initial_sent_at: datetime) -> tuple[SequenceStep | None, datetime | None]:
    """Day offsets are measured from the INITIAL send: Day 4 and Day 10."""
    idx = SEQUENCE.index(completed)
    if idx + 1 >= len(SEQUENCE):
        return None, None
    return SEQUENCE[idx + 1], initial_sent_at + timedelta(days=FOLLOWUP_SCHEDULE_DAYS[idx])


def qa_rows(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """QAReport dumps (one per writer attempt) -> rows for save_qa_audits."""
    return [
        {
            "attempt": h["attempt"],
            "reviewer": QAReviewer.JEV.value,
            "passed": h["passed"],
            "fulfillment_score": h.get("fulfillment_score"),
            "language_score": h.get("language_score"),
            "hallucination_risk": h.get("hallucination_risk"),
            "spam_risk": h.get("spam_risk"),
            "word_count_ok": h["deterministic"]["word_count_ok"],
            "critique": h.get("critique_text"),
            "unsupported_claims": h["deterministic"]["unsupported_numbers"]
            + ((h.get("critique") or {}).get("unsupported_claims") or []),
            "jev_request_id": h.get("jev_request_id") if not h.get("jev_error") else None,
        }
        for h in history
    ]


def brief_from(job: Job, company: Company) -> JobBrief:
    rationale = job.fit_rationale or {}
    return JobBrief(
        job_id=job.id,
        company_id=company.id,
        company=company.name,
        company_domain=company.domain,
        employee_count=company.employee_count,
        title=job.title,
        normalized_title=job.normalized_title,
        location=job.location,
        normalized_location=job.normalized_location,
        remote_type=job.remote_type,
        min_years_required=job.min_years_required,
        max_years_required=job.max_years_required,
        years_preferred_only=bool(rationale.get("years_preferred_only", False)),
        tech_stack=list(job.tech_stack or []),
        jd_text=job.jd_text,
        source_url=job.source_url,
        apply_url=job.apply_url,
        outreach_mode="referral" if rationale.get("outreach_mode") == "referral" else "direct",
        force_draft=bool(rationale.get("force_draft", False)),
        raw_title=rationale.get("raw_title"),
        domain_hints=[str(h) for h in (rationale.get("domain_hints") or []) if h][:5],
        hiring_team=[t for t in (rationale.get("hiring_team") or []) if isinstance(t, dict)][:5],
    )


def contact_to_dict(c: Contact) -> dict[str, Any]:
    return {
        "id": c.id,
        "email": c.email,
        "full_name": c.full_name,
        "first_name": c.first_name,
        "role_title": c.role_title,
        "contact_type": c.contact_type.value,
        "source": c.source.value,
        "verification_status": c.verification_status.value,
        "do_not_contact": c.do_not_contact,
    }


class PipelineStore(Protocol):
    async def load_job(self, job_id: int) -> JobBrief | None: ...
    async def set_thread_id(self, job_id: int, thread_id: str) -> None: ...
    async def set_job_status(self, job_id: int, status: PipelineStatus) -> None: ...
    async def record_deterministic(self, job_id: int, passed: bool, reason: str | None) -> None: ...
    async def record_fit(self, job_id: int, decision: dict[str, Any]) -> None: ...
    async def find_reusable_contact(self, company_id: int) -> dict[str, Any] | None: ...
    async def contact_in_active_sequence(self, contact_id: int, exclude_job_id: int, days: int = 30) -> bool: ...
    async def save_contact(self, company_id: int, candidate: dict[str, Any]) -> dict[str, Any]: ...
    async def open_approval(
        self, kind: ApprovalKind, *, job_id: int, thread_id: str, reason: str, payload: dict[str, Any],
        outreach_id: int | None = None,
    ) -> int: ...
    async def close_approval(
        self, approval_id: int, status: ApprovalStatus, *, decided_by: str | None, note: str | None,
        edited_payload: dict[str, Any] | None = None,
    ) -> None: ...
    async def save_outreach_draft(
        self, *, job_id: int, contact_id: int, step: SequenceStep, subject: str, body: str, word_count: int,
        evidence_slugs: list[str], attempt: int, dry_run: bool, sender_inbox: str,
    ) -> int: ...
    async def save_qa_audits(self, outreach_id: int, reports: list[dict[str, Any]]) -> None: ...
    async def approve_outreach(
        self, outreach_id: int, *, subject: str, body: str, word_count: int, approved_by: str
    ) -> None: ...
    async def cancel_outreach(self, outreach_id: int, reason: str) -> None: ...
    async def mark_dry_run_drafted(self, outreach_id: int, draft_id: str | None, gmail_thread_id: str | None) -> None: ...
    async def schedule_delivery(self, outreach_id: int, when: datetime) -> None: ...
    async def schedule_next_followup(
        self, gmail_thread_id: str, completed: SequenceStep, initial_sent_at: datetime
    ) -> datetime | None: ...


class SqlPipelineStore:
    async def load_job(self, job_id: int) -> JobBrief | None:
        async with session_scope() as session:
            row = (
                await session.execute(select(Job, Company).join(Company, Company.id == Job.company_id).where(Job.id == job_id))
            ).one_or_none()
            if row is None:
                return None
            return brief_from(*row)

    async def set_thread_id(self, job_id: int, thread_id: str) -> None:
        async with session_scope() as session:
            job = await session.get(Job, job_id)
            if job is not None and job.langgraph_thread_id != thread_id:
                job.langgraph_thread_id = thread_id

    async def set_job_status(self, job_id: int, status: PipelineStatus) -> None:
        async with session_scope() as session:
            job = await session.get(Job, job_id)
            if job is not None:
                job.status = status

    async def record_deterministic(self, job_id: int, passed: bool, reason: str | None) -> None:
        async with session_scope() as session:
            job = await session.get(Job, job_id)
            if job is None:
                return
            job.deterministic_pass = passed
            job.deterministic_reject_reason = reason
            if not passed:
                job.status = PipelineStatus.REJECTED

    async def record_fit(self, job_id: int, decision: dict[str, Any]) -> None:
        async with session_scope() as session:
            job = await session.get(Job, job_id)
            if job is None:
                return
            tier = decision.get("tier")
            job.fit_tier = FitTier(tier) if tier else None
            job.fit_probability = decision.get("match_probability")
            job.fit_rationale = {**(job.fit_rationale or {}), "jev_fit": decision}
            if decision.get("passed") is False:
                job.status = PipelineStatus.REJECTED

    async def record_enrichment(
        self, job_id: int, found_contacts: list[dict[str, Any]], errors: list[str]
    ) -> None:
        async with session_scope() as session:
            job = await session.get(Job, job_id)
            if job is None:
                return
            job.fit_rationale = {
                **(job.fit_rationale or {}),
                "found_contacts": found_contacts,
                "enrichment_errors": errors,
            }

    async def set_company_domain(
        self, company_id: int, job_id: int, domain: str, source: str, confidence: float
    ) -> str | None:
        """Save a domain found for a company that had none. If another company row already owns that domain
        (unique), leave the rows alone: the domain is still used for this job's lookup."""
        async with session_scope() as session:
            company = await session.get(Company, company_id)
            owner = await session.scalar(select(Company.id).where(Company.domain == domain))
            if company is not None and not company.domain and owner is None:
                company.domain = domain
            job = await session.get(Job, job_id)
            if job is not None:
                job.fit_rationale = {
                    **(job.fit_rationale or {}),
                    "domain_found": {"domain": domain, "source": source, "confidence": confidence},
                }
        return domain

    async def record_draft_preview(self, job_id: int, draft: dict[str, Any]) -> None:
        async with session_scope() as session:
            job = await session.get(Job, job_id)
            if job is None:
                return
            job.fit_rationale = {**(job.fit_rationale or {}), "draft_preview": draft}

    async def find_reusable_contact(self, company_id: int) -> dict[str, Any] | None:
        """A contact we already found for this company (saves enrichment credits)."""
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(Contact).where(
                        Contact.company_id == company_id,
                        Contact.do_not_contact.is_(False),
                        Contact.verification_status != VerificationStatus.INVALID,
                        Contact.contact_type != ContactType.GENERIC_INBOX,
                    )
                )
            ).scalars().all()
            if not rows:
                return None
            rank = {VerificationStatus.VERIFIED: 0, VerificationStatus.ACCEPT_ALL: 1, VerificationStatus.UNVERIFIED: 2}
            return contact_to_dict(min(rows, key=lambda c: rank.get(c.verification_status, 3)))

    async def contact_in_active_sequence(self, contact_id: int, exclude_job_id: int, days: int = 30) -> bool:
        """Emailing the same person about two roles in a month reads as spam."""
        since = datetime.now(timezone.utc) - timedelta(days=days)
        async with session_scope() as session:
            count = (
                await session.execute(
                    select(func.count(Outreach.id)).where(
                        Outreach.contact_id == contact_id,
                        Outreach.job_id != exclude_job_id,
                        Outreach.status.in_(ACTIVE_OUTREACH),
                        Outreach.created_at >= since,
                    )
                )
            ).scalar_one()
            return count > 0

    async def save_contact(self, company_id: int, candidate: dict[str, Any]) -> dict[str, Any]:
        email = str(candidate["email"]).lower()
        async with session_scope() as session:
            contact = (await session.execute(select(Contact).where(Contact.email == email))).scalar_one_or_none()
            if contact is None:
                contact = Contact(
                    company_id=company_id,
                    email=email,
                    contact_type=ContactType(candidate.get("contact_type") or ContactType.RECRUITER),
                    source=ContactSource(candidate.get("source") or ContactSource.MANUAL),
                )
                session.add(contact)
            for attr in ("full_name", "first_name", "role_title", "linkedin_url", "source_confidence"):
                if candidate.get(attr) is not None:
                    setattr(contact, attr, candidate[attr])
            if candidate.get("verification_status"):
                contact.verification_status = VerificationStatus(candidate["verification_status"])
            await session.flush()
            return contact_to_dict(contact)

    async def open_approval(
        self, kind: ApprovalKind, *, job_id: int, thread_id: str, reason: str, payload: dict[str, Any],
        outreach_id: int | None = None,
    ) -> int:
        async with session_scope() as session:
            existing = (
                await session.execute(
                    select(ApprovalRequest).where(
                        ApprovalRequest.job_id == job_id,
                        ApprovalRequest.kind == kind,
                        ApprovalRequest.status == ApprovalStatus.PENDING,
                        ApprovalRequest.outreach_id.is_(None) if outreach_id is None else ApprovalRequest.outreach_id == outreach_id,
                    )
                )
            ).scalars().first()
            if existing is not None:
                existing.payload, existing.reason, existing.langgraph_thread_id = payload, reason, thread_id
                return existing.id
            approval = ApprovalRequest(
                kind=kind, job_id=job_id, outreach_id=outreach_id, langgraph_thread_id=thread_id,
                reason=reason, payload=payload,
            )
            session.add(approval)
            await session.flush()
            return approval.id

    async def close_approval(
        self, approval_id: int, status: ApprovalStatus, *, decided_by: str | None, note: str | None,
        edited_payload: dict[str, Any] | None = None,
    ) -> None:
        async with session_scope() as session:
            approval = await session.get(ApprovalRequest, approval_id)
            if approval is None or approval.status != ApprovalStatus.PENDING:
                return  # already decided (node re-run): keep the first decision
            approval.status = status
            approval.decided_at = datetime.now(timezone.utc)
            approval.decided_by = decided_by
            approval.decision_note = note
            approval.edited_payload = edited_payload

    async def save_outreach_draft(
        self, *, job_id: int, contact_id: int, step: SequenceStep, subject: str, body: str, word_count: int,
        evidence_slugs: list[str], attempt: int, dry_run: bool, sender_inbox: str,
    ) -> int:
        async with session_scope() as session:
            outreach = (
                await session.execute(
                    select(Outreach).where(
                        Outreach.job_id == job_id, Outreach.contact_id == contact_id, Outreach.sequence_step == step
                    ).with_for_update()
                )
            ).scalar_one_or_none()
            if outreach is not None and outreach.status in _LOCKED_OUTREACH:
                return outreach.id  # already approved/sent: never overwrite what a human signed off
            if outreach is None:
                outreach = Outreach(job_id=job_id, contact_id=contact_id, sequence_step=step)
                session.add(outreach)
            outreach.status = OutreachStatus.AWAITING_APPROVAL
            outreach.subject, outreach.body, outreach.word_count = subject, body, word_count
            outreach.selected_evidence_slugs = evidence_slugs
            outreach.writer_attempt = attempt
            outreach.dry_run = dry_run
            outreach.sender_inbox = sender_inbox
            await session.flush()
            return outreach.id

    async def save_qa_audits(self, outreach_id: int, reports: list[dict[str, Any]]) -> None:
        async with session_scope() as session:
            done = set(
                (
                    await session.execute(select(QAAudit.attempt, QAAudit.reviewer).where(QAAudit.outreach_id == outreach_id))
                ).all()
            )
            for r in reports:
                reviewer = QAReviewer(r.get("reviewer", QAReviewer.JEV.value))
                if (r["attempt"], reviewer) in done:
                    continue
                session.add(
                    QAAudit(
                        outreach_id=outreach_id,
                        attempt=r["attempt"],
                        reviewer=reviewer,
                        passed=r["passed"],
                        fulfillment_score=r.get("fulfillment_score"),
                        language_score=r.get("language_score"),
                        hallucination_risk=r.get("hallucination_risk"),
                        spam_risk=r.get("spam_risk"),
                        word_count_ok=r.get("word_count_ok"),
                        critique=r.get("critique"),
                        unsupported_claims=r.get("unsupported_claims", []),
                        jev_request_id=uuid.UUID(str(r["jev_request_id"])) if r.get("jev_request_id") else None,
                    )
                )

    async def approve_outreach(
        self, outreach_id: int, *, subject: str, body: str, word_count: int, approved_by: str
    ) -> None:
        async with session_scope() as session:
            outreach = await session.get(Outreach, outreach_id, with_for_update=True)
            if outreach is None or outreach.status in _LOCKED_OUTREACH:
                return
            outreach.subject, outreach.body, outreach.word_count = subject, body, word_count
            outreach.status = OutreachStatus.APPROVED
            outreach.approved_at = datetime.now(timezone.utc)
            outreach.approved_by = approved_by

    async def cancel_outreach(self, outreach_id: int, reason: str) -> None:
        async with session_scope() as session:
            outreach = await session.get(Outreach, outreach_id, with_for_update=True)
            if outreach is None or outreach.status == OutreachStatus.SENT:
                return
            outreach.status = OutreachStatus.CANCELLED
            outreach.cancelled_reason = reason[:255]

    async def mark_dry_run_drafted(self, outreach_id: int, draft_id: str | None, gmail_thread_id: str | None) -> None:
        async with session_scope() as session:
            outreach = await session.get(Outreach, outreach_id, with_for_update=True)
            if outreach is None:
                return
            outreach.status = OutreachStatus.DRY_RUN_DRAFTED
            outreach.gmail_draft_id = draft_id or outreach.gmail_draft_id
            outreach.gmail_thread_id = gmail_thread_id or outreach.gmail_thread_id

    async def schedule_delivery(self, outreach_id: int, when: datetime) -> None:
        async with session_scope() as session:
            outreach = await session.get(Outreach, outreach_id, with_for_update=True)
            if outreach is None or outreach.status not in (OutreachStatus.APPROVED, OutreachStatus.SCHEDULED):
                return
            if outreach.status == OutreachStatus.SCHEDULED and outreach.scheduled_for is not None:
                return  # keep the original slot (and its jitter) on node re-runs
            outreach.status = OutreachStatus.SCHEDULED
            outreach.scheduled_for = when

    async def schedule_next_followup(
        self, gmail_thread_id: str, completed: SequenceStep, initial_sent_at: datetime
    ) -> datetime | None:
        async with session_scope() as session:
            thread = (
                await session.execute(
                    select(EmailThread).where(EmailThread.gmail_thread_id == gmail_thread_id).with_for_update()
                )
            ).scalar_one_or_none()
            if thread is None:
                return None
            step, due = next_followup(completed, initial_sent_at)
            if thread.status != ThreadStatus.ACTIVE or thread.kill_switch_triggered_at is not None:
                step, due = None, None  # a reply already arrived: the sequence is over
            thread.next_followup_step, thread.next_followup_due_at = step, due
            return due
