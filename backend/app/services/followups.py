"""Day 4 follow-up and Day 10 final nudge.

When a thread's `next_followup_due_at` passes (it is anchored to the actual send time of the initial
email and cleared by the reply kill-switch), the follow-up is drafted, QA'd with the same writer/QA loop as
the initial email, and put in the Approval Queue. It is sent only after you approve it, through the same
guarded delivery path (which re-checks the kill-switch at send time).

Rejecting a follow-up skips that step; the next step (if any) is still scheduled.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, update

from app.agents.adk_agents.outreach_writer_agent import OutreachWriter, full_body
from app.agents.adk_agents.qa_language_guard_agent import QALanguageGuard
from app.agents.orchestrator_graph import thread_id_for
from app.core.config import Settings
from app.core.database import session_scope
from app.core.events import publish_event
from app.core.security import OutboundGuard
from app.models.entities import (
    ApprovalKind,
    Contact,
    EmailThread,
    Outreach,
    OutreachStatus,
    SequenceStep,
    ThreadStatus,
)
from app.models.schemas import CandidateProfile, QAReport, SelectedProject
from app.services.pipeline_store import PipelineStore, contact_to_dict, qa_rows

log = logging.getLogger(__name__)

RETRY_AFTER_FAILURE = timedelta(hours=1)


@dataclass(slots=True)
class FollowupDeps:
    settings: Settings
    store: PipelineStore
    writer: OutreachWriter
    qa: QALanguageGuard
    guard: OutboundGuard
    gmail: Any | None
    profile_loader: Any


@dataclass(frozen=True, slots=True)
class FollowupClaim:
    thread_db_id: int
    gmail_thread_id: str
    job_id: int
    contact_id: int
    step: SequenceStep


async def claim_due_threads(limit: int = 5, now: datetime | None = None) -> list[FollowupClaim]:
    """Take ownership of due follow-ups (clearing the due date) so two workers never draft the same one."""
    now = now or datetime.now(timezone.utc)
    async with session_scope() as session:
        threads = (
            await session.execute(
                select(EmailThread)
                .where(
                    EmailThread.status == ThreadStatus.ACTIVE,
                    EmailThread.kill_switch_triggered_at.is_(None),
                    EmailThread.next_followup_step.is_not(None),
                    EmailThread.next_followup_due_at <= now,
                    EmailThread.job_id.is_not(None),
                    EmailThread.contact_id.is_not(None),
                )
                .order_by(EmailThread.next_followup_due_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        claims = []
        for t in threads:
            claims.append(FollowupClaim(t.id, t.gmail_thread_id, t.job_id, t.contact_id, t.next_followup_step))
            t.next_followup_due_at = None  # claimed; the step stays recorded for visibility
        return claims


async def _release_claim(claim: FollowupClaim) -> None:
    async with session_scope() as session:
        await session.execute(
            update(EmailThread)
            .where(EmailThread.id == claim.thread_db_id, EmailThread.status == ThreadStatus.ACTIVE)
            .values(next_followup_step=claim.step, next_followup_due_at=datetime.now(timezone.utc) + RETRY_AFTER_FAILURE)
        )


def _projects_for(slugs: list[str], profile: CandidateProfile) -> list[SelectedProject]:
    out = []
    for slug in slugs:
        entry = profile.evidence(slug)
        if entry is not None:
            out.append(
                SelectedProject(
                    slug=entry.slug, name=entry.name, summary=entry.summary, tech_stack=entry.tech_stack,
                    verified_claims=entry.verified_claims, relevance=1.0,
                )
            )
    return out or [
        SelectedProject(
            slug=e.slug, name=e.name, summary=e.summary, tech_stack=e.tech_stack,
            verified_claims=e.verified_claims, relevance=0.5,
        )
        for e in profile.evidence_bank[:1]
    ]


async def draft_followup(deps: FollowupDeps, claim: FollowupClaim) -> int | None:
    """Draft + QA one follow-up and queue it for approval. Returns the approval id."""
    s, store = deps.settings, deps.store
    async with session_scope() as session:
        thread_row = await session.get(EmailThread, claim.thread_db_id)
        if thread_row is None or thread_row.status != ThreadStatus.ACTIVE or thread_row.kill_switch_triggered_at is not None:
            log.info("Follow-up %s for thread %s cancelled (thread no longer active)", claim.step, claim.gmail_thread_id)
            return None
        sent = (
            await session.execute(
                select(Outreach)
                .where(
                    Outreach.job_id == claim.job_id,
                    Outreach.contact_id == claim.contact_id,
                    Outreach.status == OutreachStatus.SENT,
                )
                .order_by(Outreach.sent_at)
            )
        ).scalars().all()
        contact_row = await session.get(Contact, claim.contact_id)
        contact = contact_to_dict(contact_row) if contact_row else None
    initial = next((o for o in sent if o.sequence_step == SequenceStep.INITIAL), None)
    if initial is None or not sent or contact is None or contact["do_not_contact"]:
        log.info("Follow-up %s for thread %s dropped (no initial send or contact unavailable)", claim.step, claim.gmail_thread_id)
        return None
    previous = sent[-1]
    job = await store.load_job(claim.job_id)
    if job is None:
        return None
    profile: CandidateProfile = deps.profile_loader()
    projects = _projects_for(list(initial.selected_evidence_slugs or []), profile)

    reports: list[QAReport] = []
    critique = previous_draft = None
    for attempt in range(1, s.qa_max_retries + 2):
        request = deps.writer.build_request(
            job=job, contact=contact, projects=projects, profile=profile, step=claim.step,
            previous_email={"subject": previous.subject, "body": previous.body, "sent_at": previous.sent_at.isoformat()},
            critique=critique, previous_draft=previous_draft,
        )
        draft = (await deps.writer.draft(request)).output
        report = await deps.qa.review(draft, job=job, projects=projects, profile=profile, attempt=attempt, step=claim.step)
        reports.append(report)
        if report.passed or not report.retryable:
            break
        critique, previous_draft = report.critique_text(), draft

    final = reports[-1]
    body = full_body(draft.body, profile)
    outreach_id = await store.save_outreach_draft(
        job_id=claim.job_id, contact_id=claim.contact_id, step=claim.step,
        subject=initial.subject,  # same subject; the MIME layer adds "Re:" and threads it
        body=body, word_count=final.deterministic.word_count,
        evidence_slugs=[p.slug for p in projects], attempt=final.attempt,
        dry_run=s.dry_run_mode, sender_inbox=s.gmail_sender_email or "dry-run@localhost",
    )
    async with session_scope() as session:
        await session.execute(
            update(Outreach)
            .where(Outreach.id == outreach_id)
            .values(thread_id=claim.thread_db_id, gmail_thread_id=claim.gmail_thread_id)
        )
    dumps = [r.model_dump(mode="json") | {"critique_text": None if r.passed else r.critique_text()} for r in reports]
    await store.save_qa_audits(outreach_id, qa_rows(dumps))

    flags = []
    if not final.passed:
        flags.append("qa_exhausted" if final.retryable else "qa_failed_unretryable")
    if final.jev_error:
        flags.append("jev_unavailable")
    if final.escalate:
        flags.append("low_confidence")
    payload = {
        "type": "send_followup",
        "outreach_id": outreach_id,
        "step": claim.step.value,
        "dry_run": s.dry_run_mode,
        "flags": flags,
        "job": {"id": job.job_id, "company": job.company, "title": job.title, "url": job.source_url},
        "contact": {k: contact.get(k) for k in ("email", "full_name", "role_title", "contact_type", "verification_status")},
        "previous_email": {"subject": previous.subject, "body": previous.body, "sent_at": previous.sent_at.isoformat()},
        "draft": {"subject": initial.subject, "body": body},
        "qa": {k: dumps[-1].get(k) for k in ("passed", "fulfillment_score", "language_score", "hallucination_risk", "spam_risk", "critique_text", "attempt")},
    }
    approval_id = await store.open_approval(
        ApprovalKind.SEND_EMAIL if final.passed else ApprovalKind.QA_EXHAUSTED,
        job_id=claim.job_id, thread_id=thread_id_for(claim.job_id), outreach_id=outreach_id,
        reason=f"Approve {claim.step.value.replace('_', ' ')} before sending", payload=payload,
    )
    await publish_event("approval_created", approval_id=approval_id, job_id=claim.job_id, kind="send_followup")
    return approval_id


async def generate_due_followups(deps: FollowupDeps, limit: int = 5) -> list[int]:
    approvals: list[int] = []
    for claim in await claim_due_threads(limit):
        try:
            approval_id = await draft_followup(deps, claim)
        except Exception:
            log.exception("Drafting %s for thread %s failed; will retry", claim.step, claim.gmail_thread_id)
            await _release_claim(claim)
            continue
        if approval_id is not None:
            approvals.append(approval_id)
    return approvals
