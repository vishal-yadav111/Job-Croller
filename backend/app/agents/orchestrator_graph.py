"""LangGraph master orchestrator: one durable thread per job (`job-<id>`), checkpointed in Postgres.

    hunter -> deterministic_filter -> jev_tech_fit
        REJECT                         -> END
        low confidence                 -> fit_review (interrupt: human decides)
        PASS -> enrich_contact
                    no contact         -> manual_contact (interrupt: human supplies one, or skips)
                -> rag_select_projects -> outreach_writer -> qa_language_guard
                                              ^                    |
                                              +---- retry (<= QA_MAX_RETRIES)
                -> prepare_approval -> human_approval (interrupt: approve / edit / reject)
                -> gmail_sender
                       DRY_RUN_MODE    -> Gmail draft only -> END
                       live            -> schedules a guarded send (jitter, window, daily cap)
                -> await_delivery (interrupt: resumed by the send worker with the real send result)
                -> schedule_followups (Day 4 / Day 10 anchored to the actual send time) -> END

The `hunter` node loads a job that the Hunter agent already discovered and stored; batch discovery runs
outside the graph so each job gets its own thread, checkpoint and approval gate.

Nothing in this graph sends email. `gmail_sender` only creates a draft (dry run) or a SCHEDULED outreach
row; the worker sends it later through OutboundGuard.acquire(), which re-checks every guardrail
(approval, dry run, kill-switches, window, daily cap, sequence limit) at send time.

Interrupt resume values (sent by the API with Command(resume=...)). An invalid value does not raise: the node
re-interrupts with an "error" field and keeps waiting (see ask_human):
  fit_review       {"decision": "approve" | "reject", "decided_by": str, "note": str?}
  manual_contact   {"action": "provide_contact", "email": str, "full_name"?: str, "role_title"?: str}
                   | {"action": "skip" | "applied_manually", "note"?: str}
  human_approval   {"decision": "approve" | "edit" | "reject", "subject"?: str, "body"?: str,
                    "decided_by": str, "note"?: str}
  await_delivery   {"delivered": true, "sent_at": iso8601, "gmail_thread_id": str, "gmail_message_id": str}
                   | {"delivered": false, "reason": str}
"""

from __future__ import annotations

import logging
import operator
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Required, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy, interrupt
from pydantic import BaseModel, EmailStr, ValidationError, model_validator

from app.agents.adk_agents._runtime import AgentRunError, GeminiNotConfigured
from app.agents.adk_agents.outreach_writer_agent import OutreachWriter, full_body
from app.agents.adk_agents.qa_language_guard_agent import QALanguageGuard, count_words
from app.agents.jev_gates import tech_fit_gate
from app.agents.langchain_rag import EvidenceRAG, load_profile
from app.core.config import Settings, settings as default_settings
from app.core.security import OutboundGuard
from app.models.entities import (
    ApprovalKind,
    ApprovalStatus,
    ContactSource,
    ContactType,
    PipelineStatus,
    QAReviewer,
    RemoteType,
    SequenceStep,
    VerificationStatus,
)
from app.models.schemas import CandidateProfile, EmailDraft, JDProblems, JobBrief, QAReport, SelectedProject
from app.services.ats_connectors import extract_tech_stack, is_target_role
from app.services.criteria import remote_region_restriction
from app.services.enrichment_service import contacts_from_text
from app.services.pipeline_store import PipelineStore, qa_rows

log = logging.getLogger(__name__)

Status = Literal[
    "discovered", "rejected", "drafted", "qa_failed", "awaiting_approval", "sent", "followup_scheduled",
    "replied", "closed",
]


class JobPilotState(TypedDict, total=False):
    # --- spec fields -------------------------------------------------------------------------------
    job_id: Required[int]
    company: str
    title: str
    jd_text: str
    source_url: str
    deterministic_pass: bool
    jev_fit_decision: dict[str, Any]
    selected_projects: list[dict[str, Any]]
    contact: dict[str, Any] | None
    email_draft: dict[str, Any]
    qa_audit: dict[str, Any]  # passed, language_score, fulfillment_score, hallucination_risk, critique, ...
    retry_count: int
    human_approved: bool
    thread_id: str | None  # Gmail threadId once sent (or drafted in dry run)
    status: Status
    # --- operational fields ------------------------------------------------------------------------
    job: dict[str, Any]  # JobBrief
    reject_reason: str | None
    jd_problems: dict[str, Any]
    qa_decision: Literal["pass", "retry", "review"]
    qa_history: Annotated[list[dict[str, Any]], operator.add]
    outreach_id: int | None
    approval_id: int | None
    approval_payload: dict[str, Any]  # what the Approval Queue shows
    dry_run: bool
    delivery: dict[str, Any] | None
    errors: Annotated[list[str], operator.add]


# --------------------------------------------------------------------------------------------------
# Step 1 of the Tech-Fit Gate: deterministic filter (no tokens spent)
# --------------------------------------------------------------------------------------------------

UNRELATED_CORE_STACKS = {"Java", "Spring", "C#", ".NET", "Golang", "Rust", "PHP", "Ruby", "Angular", "Vue"}
INDIA_LOCATION_TOKENS = (
    "india", "delhi", "ncr", "noida", "gurgaon", "gurugram", "faridabad", "ghaziabad",
    "bangalore", "bengaluru", "mumbai", "navi mumbai", "thane", "pune", "pimpri",
    "hyderabad", "secunderabad", "chennai", "kolkata", "ahmedabad", "jaipur",
    "chandigarh", "kochi", "indore", "trivandrum", "coimbatore",
    "andhra pradesh", "visakhapatnam", "vizag", "vijayawada", "tirupati", "amaravati", "guntur",
)


def deterministic_fit(job: JobBrief, profile: CandidateProfile, settings: Settings) -> tuple[bool, str | None]:
    """Cheap, explainable rejections. Anything ambiguous passes through to Jev."""
    if not is_target_role(job.title, exclude_senior=settings.exclude_senior_titles):
        from app.services.ats_connectors import SENIOR_TITLE

        if settings.exclude_senior_titles and SENIOR_TITLE.search(job.title):
            return False, f"senior/lead title '{job.title}' is excluded (your limit: {settings.required_years_limit} yrs)"
        return False, f"title '{job.title}' is not a target role"

    limit = settings.required_years_limit  # your experience + EXPERIENCE_STRETCH_YEARS
    if job.min_years_required is not None:
        if not job.years_preferred_only and job.min_years_required > limit:
            return False, f"requires {job.min_years_required}+ years (limit {limit})"
        if job.years_preferred_only and job.min_years_required > limit + 2:
            return False, f"prefers {job.min_years_required}+ years (limit {limit + 2} for 'preferred')"

    candidate_stack = set(extract_tech_stack(" ".join(profile.all_skills)))
    job_stack = set(job.tech_stack)
    unrelated = job_stack & UNRELATED_CORE_STACKS
    if unrelated and not (job_stack & candidate_stack):
        return False, f"core stack {sorted(unrelated)} with no overlap with the candidate's stack"

    # Remote, or work mode not stated (remote boards often omit it): the location must be open to India.
    if job.remote_type in (RemoteType.REMOTE, RemoteType.UNKNOWN):
        region = remote_region_restriction(job.location, job.title)
        if region:
            return False, f"limited to candidates in {region} (not open to India)"

    location = (job.normalized_location or "unknown").lower()
    if job.remote_type is not RemoteType.REMOTE and location not in ("", "unknown"):
        if not any(token in location for token in INDIA_LOCATION_TOKENS):
            return False, f"{job.remote_type.value} role in '{job.location}' (outside India, not remote)"
    return True, None


# --------------------------------------------------------------------------------------------------
# Resume payloads
# --------------------------------------------------------------------------------------------------


class FitReviewDecision(BaseModel):
    decision: Literal["approve", "reject"]
    decided_by: str = "owner"
    note: str | None = None


class ContactDecision(BaseModel):
    action: Literal["provide_contact", "skip", "applied_manually"]
    email: EmailStr | None = None
    full_name: str | None = None
    role_title: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def _email_when_providing(self) -> ContactDecision:
        if self.action == "provide_contact" and self.email is None:
            raise ValueError("provide_contact requires an email")
        return self


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "edit", "reject"]
    subject: str | None = None
    body: str | None = None
    decided_by: str = "owner"
    note: str | None = None

    @model_validator(mode="after")
    def _no_blank_edits(self) -> ApprovalDecision:
        if self.decision == "edit" and not ((self.subject or "").strip() or (self.body or "").strip()):
            raise ValueError("edit requires a non-empty subject or body")
        if (self.subject is not None and not self.subject.strip()) or (self.body is not None and not self.body.strip()):
            raise ValueError("subject and body cannot be blank")
        return self


class DeliveryResult(BaseModel):
    delivered: bool
    sent_at: datetime | None = None
    gmail_thread_id: str | None = None
    gmail_message_id: str | None = None
    reason: str | None = None


def ask_human(model: type[BaseModel], payload: dict[str, Any]) -> Any:
    """interrupt() until the resume value validates against `model`.

    Never raise after interrupt() returns: LangGraph stores the resume value with the task, so an exception
    here would replay the same bad value on every later resume and wedge the thread. Instead an invalid
    answer re-interrupts with the validation error, and the thread stays paused for a corrected answer.
    """
    prompt = payload
    while True:
        value = interrupt(prompt)
        try:
            return model.model_validate(value)
        except ValidationError as exc:
            errors = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'payload'}: {e['msg']}" for e in exc.errors())
            prompt = payload | {"error": f"Invalid response: {errors}"}


# --------------------------------------------------------------------------------------------------
# Graph
# --------------------------------------------------------------------------------------------------


@dataclass(slots=True)
class GraphDeps:
    settings: Settings
    store: PipelineStore
    jev: Any  # JevService
    enrichment: Any  # EnrichmentService (find_contacts)
    rag: EvidenceRAG
    writer: OutreachWriter
    qa: QALanguageGuard
    guard: OutboundGuard
    gmail: Any | None  # GmailService, None when Gmail is not configured
    profile_loader: Callable[[], CandidateProfile]
    # async (company, *, title, jd_text, urls, hints, allow_hunter) -> DomainGuess | None ; None = don't look up
    domain_resolver: Any = None


def _transient(exc: Exception) -> bool:
    if isinstance(exc, GeminiNotConfigured):
        return False
    return isinstance(exc, (AgentRunError, httpx.HTTPError, TimeoutError, ConnectionError))


AGENT_RETRY = RetryPolicy(max_attempts=3, initial_interval=2.0, retry_on=_transient)


def thread_id_for(job_id: int) -> str:
    return f"job-{job_id}"


def build_graph(deps: GraphDeps) -> StateGraph:
    s, store = deps.settings, deps.store

    def brief(state: JobPilotState) -> JobBrief:
        return JobBrief.model_validate(state["job"])

    async def status(state: JobPilotState, value: Status) -> dict[str, Any]:
        await store.set_job_status(state["job_id"], PipelineStatus(value))
        return {"status": value}

    # --- nodes ------------------------------------------------------------------------------------

    async def hunter(state: JobPilotState) -> dict[str, Any]:
        job = await store.load_job(state["job_id"])
        if job is None:
            return {"status": "rejected", "reject_reason": "job not found", "errors": [f"job {state['job_id']} not found"]}
        await store.set_thread_id(job.job_id, thread_id_for(job.job_id))
        return {
            "job": job.model_dump(mode="json"),
            "company": job.company,
            "title": job.title,
            "jd_text": job.jd_text,
            "source_url": job.source_url,
            "status": "discovered",
            "retry_count": state.get("retry_count", 0),
            "human_approved": False,
            "dry_run": s.dry_run_mode,
        }

    async def deterministic_filter(state: JobPilotState) -> dict[str, Any]:
        job = brief(state)
        passed, reason = deterministic_fit(job, deps.profile_loader(), s)
        if not passed and job.force_draft:
            await store.record_deterministic(state["job_id"], True, f"overridden (force_draft): {reason}")
            return {
                "deterministic_pass": True,
                "reject_reason": reason,
                "errors": [f"rule filter overridden by Save Anyway: {reason}"],
            }
        await store.record_deterministic(state["job_id"], passed, reason)
        update: dict[str, Any] = {"deterministic_pass": passed, "reject_reason": reason}
        if not passed:
            update["status"] = "rejected"
        return update

    async def jev_tech_fit(state: JobPilotState) -> dict[str, Any]:
        job = brief(state)
        decision = await tech_fit_gate(deps.jev, job, deps.profile_loader())
        payload = decision.as_state()
        if job.force_draft and decision.passed is not True:
            payload = {**payload, "raw_passed": decision.passed, "passed": True, "force_draft": True}
            if not payload.get("tier"):
                payload["tier"] = "TIER_2_BACKUP"
            await store.record_fit(state["job_id"], payload)
            return {
                "jev_fit_decision": payload,
                "errors": [f"fit gate noted ({decision.reason}), continuing because Save Anyway was requested"],
            }
        await store.record_fit(state["job_id"], payload)
        update: dict[str, Any] = {"jev_fit_decision": payload}
        if decision.passed is False:
            update |= {"status": "rejected", "reject_reason": f"tech fit: {decision.reason}"}
        return update

    async def fit_review(state: JobPilotState) -> dict[str, Any]:
        job = brief(state)
        payload = {
            "type": "fit_review",
            "job": {"id": job.job_id, "company": job.company, "title": job.title, "url": job.source_url},
            "jev_fit_decision": state.get("jev_fit_decision"),
            "question": "Jev was not confident about this job's fit. Pursue it?",
        }
        approval_id = await store.open_approval(
            ApprovalKind.LOW_CONFIDENCE, job_id=job.job_id, thread_id=thread_id_for(job.job_id),
            reason=f"Tech-fit confidence below threshold: {state.get('jev_fit_decision', {}).get('reason')}",
            payload=payload,
        )
        decision: FitReviewDecision = ask_human(FitReviewDecision, payload | {"approval_id": approval_id})
        approved = decision.decision == "approve"
        await store.close_approval(
            approval_id, ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED,
            decided_by=decision.decided_by, note=decision.note,
        )
        fit = {**state.get("jev_fit_decision", {}), "passed": approved, "human_override": True}
        if approved and not fit.get("tier"):
            fit["tier"] = "TIER_2_BACKUP"
        await store.record_fit(job.job_id, fit)
        update: dict[str, Any] = {"jev_fit_decision": fit}
        if not approved:
            update |= {"status": "rejected", "reject_reason": "rejected in fit review"}
        return update

    async def enrich_contact(state: JobPilotState) -> dict[str, Any]:
        job = brief(state)
        errors: list[str] = []
        found_contacts: list[dict[str, Any]] = []
        seen_emails: set[str] = set()

        def remember(c: dict[str, Any]) -> None:
            em = str(c.get("email") or "").lower()
            if em and em not in seen_emails:
                seen_emails.add(em)
                found_contacts.append({
                    "email": em,
                    "full_name": c.get("full_name"),
                    "first_name": c.get("first_name"),
                    "role_title": c.get("role_title"),
                    "contact_type": c.get("contact_type"),
                    "source": c.get("source"),
                    "verification_status": c.get("verification_status"),
                    "linkedin_url": c.get("linkedin_url"),
                })

        # No company domain means no email lookup at all: find the website first (free checks first; Hunter's
        # company search only when paid lookups are allowed for this job).
        if not job.company_domain and deps.domain_resolver is not None:
            fit_now = state.get("jev_fit_decision") or {}
            paid_ok = fit_now.get("tier") in s.enrichment_tiers or fit_now.get("human_override") or job.force_draft
            try:
                guess = await deps.domain_resolver(
                    job.company,
                    title=" ".join(t for t in (job.raw_title, job.title) if t),
                    jd_text=job.jd_text,
                    urls=[job.apply_url, job.source_url],
                    hints=job.domain_hints,
                    allow_hunter=bool(paid_ok) and s.domain_lookup_hunter,
                )
            except Exception as exc:  # the lookup is best effort; the job continues without it
                guess = None
                errors.append(f"domain lookup failed: {exc}"[:300])
            if guess is not None:
                if hasattr(store, "set_company_domain"):
                    await store.set_company_domain(job.company_id, job.job_id, guess.domain, guess.source, guess.confidence)
                job = job.model_copy(update={"company_domain": guess.domain})

        # Cheapest source first: a contact we already have, then emails the posting itself publishes (free),
        # then paid providers (Hunter/Apollo credits), only for the fit tiers in ENRICHMENT_TIERS (or force_draft).
        contact = await store.find_reusable_contact(job.company_id)
        if contact is not None:
            remember(contact)
        published = contacts_from_text(job.jd_text, job.company_domain, job.company)
        for cand in published:
            saved = await store.save_contact(job.company_id, cand.model_dump(mode="json"))
            remember(cand.model_dump(mode="json") | {"id": saved.get("id")})
            if contact is None:
                contact = saved
        fit = state.get("jev_fit_decision") or {}
        tier = fit.get("tier")
        # A job you approved by hand in fit review or clicked "Save Anyway" on runs lookup regardless of tier.
        allow_paid = tier in s.enrichment_tiers or fit.get("human_override") or job.force_draft
        if contact is None and not allow_paid:
            errors.append(f"paid contact lookup skipped for {tier} (ENRICHMENT_TIERS={','.join(s.enrichment_tiers)})")
        elif job.company_domain and (contact is None or job.force_draft):
            if job.hiring_team and hasattr(deps.enrichment, "find_named_people"):
                named, named_errors = await deps.enrichment.find_named_people(job.hiring_team, job.company_domain)
                errors += [f"{e.provider}: {e.error}" for e in named_errors]
                for cand in named:
                    saved = await store.save_contact(job.company_id, cand.model_dump(mode="json"))
                    remember(cand.model_dump(mode="json") | {"id": saved.get("id")})
                    if contact is None:
                        contact = saved
            result = await deps.enrichment.find_contacts(job.company_domain, employee_count=job.employee_count)
            errors += [f"{e.provider}: {e.error}" for e in result.errors]
            for cand in result.candidates:
                saved = await store.save_contact(job.company_id, cand.model_dump(mode="json"))
                remember(cand.model_dump(mode="json") | {"id": saved.get("id")})
            if contact is None and result.best is not None:
                contact = await store.save_contact(job.company_id, result.best.model_dump(mode="json"))
        elif contact is None:
            errors.append("company website not found: add the company domain (e.g. acme.com) on the job to search for people")
        if hasattr(store, "record_enrichment"):
            await store.record_enrichment(job.job_id, found_contacts, errors)
        if contact is not None and contact.get("do_not_contact"):
            contact = None
            errors.append("best contact is marked do-not-contact")
        if contact is not None and await store.contact_in_active_sequence(contact["id"], job.job_id):
            await store.set_job_status(job.job_id, PipelineStatus.CLOSED)
            return {
                "contact": contact, "status": "closed",
                "reject_reason": "contact already has an active sequence for another role",
                "errors": errors,
            }
        return {"contact": contact, "errors": errors}

    async def manual_contact(state: JobPilotState) -> dict[str, Any]:
        job = brief(state)
        draft_preview: dict[str, Any] | None = None
        # When the user clicked "Save Anyway & Draft Referral", draft the email from the full JD FIRST
        # so they can see & copy it immediately even before a contact email is supplied!
        if job.force_draft:
            try:
                problems, projects = await deps.rag.select_projects(job)
                if projects:
                    request = deps.writer.build_request(
                        job=job,
                        contact={},
                        projects=projects,
                        profile=deps.profile_loader(),
                        jd_problems=problems,
                        outreach_mode=job.outreach_mode,
                    )
                    run = await deps.writer.draft(request)
                    body_full = full_body(run.output.body, deps.profile_loader())
                    draft_preview = {
                        "subject": run.output.subject,
                        "body": body_full,
                        "evidence_slugs": list(run.output.evidence_slugs or [p.slug for p in projects]),
                        "model_version": run.model_version,
                        "status": "draft_preview",
                    }
                    if hasattr(store, "record_draft_preview"):
                        await store.record_draft_preview(job.job_id, draft_preview)
            except Exception as exc:
                log.warning("Draft preview failed for job %s: %s", job.job_id, exc)
        payload: dict[str, Any] = {
            "type": "contact_needed",
            "job": {"id": job.job_id, "company": job.company, "title": job.title, "url": job.source_url},
            "apply_url": job.apply_url or job.source_url,
            "enrichment_errors": state.get("errors", [])[-5:],
            "question": "No contact found. Provide one, apply via the form (extension autofill), or skip.",
        }
        if draft_preview is not None:
            payload["draft"] = {"subject": draft_preview["subject"], "body": draft_preview["body"]}
            payload["question"] = "Referral email drafted from the JD. Provide a recipient email below to queue it, or copy the draft now."
        approval_id = await store.open_approval(
            ApprovalKind.SUBMIT_APPLICATION, job_id=job.job_id, thread_id=thread_id_for(job.job_id),
            reason="Referral draft ready — contact email needed" if draft_preview else "No verified contact found",
            payload=payload,
        )
        decision: ContactDecision = ask_human(ContactDecision, payload | {"approval_id": approval_id})
        if decision.action == "provide_contact":
            contact = await store.save_contact(
                job.company_id,
                {
                    "email": str(decision.email),
                    "full_name": decision.full_name,
                    "first_name": (decision.full_name or "").split(" ")[0] or None,
                    "role_title": decision.role_title,
                    "contact_type": ContactType.HIRING_MANAGER.value,
                    "source": ContactSource.MANUAL.value,
                    "verification_status": VerificationStatus.UNVERIFIED.value,
                },
            )
            await store.close_approval(approval_id, ApprovalStatus.APPROVED, decided_by="owner", note=decision.note)
            return {"contact": contact}
        await store.close_approval(approval_id, ApprovalStatus.REJECTED, decided_by="owner", note=decision.action)
        await store.set_job_status(job.job_id, PipelineStatus.CLOSED)
        return {"contact": None, "status": "closed", "reject_reason": decision.action}

    async def rag_select_projects(state: JobPilotState) -> dict[str, Any]:
        problems, projects = await deps.rag.select_projects(brief(state))
        if not projects:
            raise RuntimeError("evidence bank is empty: fill data/candidate_profile.json")
        return {
            "jd_problems": problems.model_dump(mode="json"),
            "selected_projects": [p.model_dump(mode="json") for p in projects],
        }

    async def outreach_writer(state: JobPilotState) -> dict[str, Any]:
        last = state.get("qa_audit")
        retry = bool(last) and state.get("qa_decision") == "retry"
        job_brief = brief(state)
        request = deps.writer.build_request(
            job=job_brief,
            contact=state["contact"] or {},
            projects=[SelectedProject.model_validate(p) for p in state["selected_projects"]],
            profile=deps.profile_loader(),
            jd_problems=JDProblems.model_validate(state["jd_problems"]) if state.get("jd_problems") else None,
            outreach_mode=job_brief.outreach_mode,
            critique=QAReport.model_validate(last).critique_text() if retry else None,
            previous_draft=EmailDraft.model_validate(state["email_draft"]) if retry else None,
        )
        run = await deps.writer.draft(request)
        await store.set_job_status(state["job_id"], PipelineStatus.DRAFTED)
        return {
            "email_draft": run.output.model_dump(mode="json") | {"model_version": run.model_version},
            "status": "drafted",
        }

    async def qa_language_guard(state: JobPilotState) -> dict[str, Any]:
        attempt = state.get("retry_count", 0) + 1
        report = await deps.qa.review(
            EmailDraft.model_validate({k: v for k, v in state["email_draft"].items() if k != "model_version"}),
            job=brief(state),
            projects=[SelectedProject.model_validate(p) for p in state["selected_projects"]],
            profile=deps.profile_loader(),
            attempt=attempt,
        )
        dumped = report.model_dump(mode="json") | {"critique_text": None if report.passed else report.critique_text()}
        update: dict[str, Any] = {"qa_audit": dumped, "qa_history": [dumped]}
        if report.passed:
            return update | {"qa_decision": "pass"}
        if report.retryable and state.get("retry_count", 0) < s.qa_max_retries:
            await store.set_job_status(state["job_id"], PipelineStatus.QA_FAILED)
            return update | {"qa_decision": "retry", "retry_count": state.get("retry_count", 0) + 1, "status": "qa_failed"}
        await store.set_job_status(state["job_id"], PipelineStatus.QA_FAILED)
        return update | {"qa_decision": "review", "status": "qa_failed"}

    async def prepare_approval(state: JobPilotState) -> dict[str, Any]:
        job, profile, contact = brief(state), deps.profile_loader(), state["contact"] or {}
        draft = state["email_draft"]
        qa = state["qa_audit"]
        body = full_body(draft["body"], profile)
        outreach_id = await store.save_outreach_draft(
            job_id=job.job_id,
            contact_id=contact["id"],
            step=SequenceStep.INITIAL,
            subject=draft["subject"],
            body=body,
            word_count=qa["deterministic"]["word_count"],
            evidence_slugs=list(draft.get("evidence_slugs") or [p["slug"] for p in state["selected_projects"]]),
            attempt=qa["attempt"],
            dry_run=s.dry_run_mode,
            sender_inbox=s.gmail_sender_email or "dry-run@localhost",
        )
        await store.save_qa_audits(outreach_id, qa_rows(state.get("qa_history", [])))
        flags = []
        if not qa["passed"]:
            flags.append("qa_exhausted" if qa.get("retryable") else "qa_failed_unretryable")
        if qa.get("jev_error"):
            flags.append("jev_unavailable")
        if qa.get("escalate"):
            flags.append("low_confidence")
        kind = ApprovalKind.SEND_EMAIL if qa["passed"] else ApprovalKind.QA_EXHAUSTED
        payload = {
            "type": "send_email",
            "outreach_id": outreach_id,
            "dry_run": s.dry_run_mode,
            "flags": flags,
            "job": {"id": job.job_id, "company": job.company, "title": job.title, "url": job.source_url},
            "contact": {k: contact.get(k) for k in ("email", "full_name", "role_title", "contact_type", "verification_status")},
            "draft": {"subject": draft["subject"], "body": body},
            "evidence": [{"slug": p["slug"], "name": p["name"], "relevance": p["relevance"], "matched_on": p["matched_on"]} for p in state["selected_projects"]],
            "qa": {k: qa.get(k) for k in ("passed", "fulfillment_score", "language_score", "hallucination_risk", "spam_risk", "critique_text", "attempt")},
            "jev_fit_decision": {k: (state.get("jev_fit_decision") or {}).get(k) for k in ("tier", "match_probability", "reason")},
        }
        approval_id = await store.open_approval(
            kind, job_id=job.job_id, thread_id=thread_id_for(job.job_id), outreach_id=outreach_id,
            reason="Approve before sending" if qa["passed"] else "QA did not pass after retries: review carefully",
            payload=payload,
        )
        await store.set_job_status(job.job_id, PipelineStatus.AWAITING_APPROVAL)
        return {"outreach_id": outreach_id, "approval_id": approval_id, "status": "awaiting_approval", "approval_payload": payload}

    async def human_approval(state: JobPilotState) -> dict[str, Any]:
        payload = state["approval_payload"]
        decision: ApprovalDecision = ask_human(ApprovalDecision, payload | {"approval_id": state["approval_id"]})
        outreach_id, approval_id = state["outreach_id"], state["approval_id"]
        if decision.decision == "reject":
            await store.close_approval(approval_id, ApprovalStatus.REJECTED, decided_by=decision.decided_by, note=decision.note)
            await store.cancel_outreach(outreach_id, f"rejected by {decision.decided_by}: {decision.note or ''}")
            await store.set_job_status(state["job_id"], PipelineStatus.CLOSED)
            return {"human_approved": False, "status": "closed"}

        subject = (decision.subject or payload["draft"]["subject"]).strip()
        body = (decision.body or payload["draft"]["body"]).strip()
        edited = decision.decision == "edit" and (subject != payload["draft"]["subject"] or body != payload["draft"]["body"])
        await store.approve_outreach(outreach_id, subject=subject, body=body, word_count=count_words(body), approved_by=decision.decided_by)
        await store.close_approval(
            approval_id,
            ApprovalStatus.EDITED_AND_APPROVED if edited else ApprovalStatus.APPROVED,
            decided_by=decision.decided_by,
            note=decision.note,
            edited_payload={"subject": subject, "body": body} if edited else None,
        )
        if edited:
            await store.save_qa_audits(
                outreach_id,
                [{"attempt": 99, "reviewer": QAReviewer.HUMAN.value, "passed": True, "critique": decision.note or "edited by human"}],
            )
        return {
            "human_approved": True,
            "email_draft": {**state["email_draft"], "subject": subject, "approved_body": body, "edited_by_human": edited},
        }

    async def gmail_sender(state: JobPilotState) -> dict[str, Any]:
        outreach_id = state["outreach_id"]
        contact = state["contact"] or {}
        draft = state["email_draft"]
        if s.dry_run_mode:
            draft_id = gmail_thread = None
            errors: list[str] = []
            if deps.gmail is not None:
                from app.services.gmail_service import OutgoingEmail

                try:
                    created = await deps.gmail.create_draft(
                        OutgoingEmail(
                            to=contact["email"], subject=draft["subject"], body_text=draft["approved_body"],
                            outreach_id=outreach_id, to_name=contact.get("full_name"),
                        ),
                        sender_name=deps.profile_loader().identity.full_name or None,
                    )
                    draft_id, gmail_thread = created.draft_id, created.gmail_thread_id
                except Exception as exc:  # a missing draft must not lose the approved email
                    log.warning("Gmail draft creation failed for outreach %s", outreach_id, exc_info=True)
                    errors.append(f"gmail draft failed: {type(exc).__name__}: {exc}")
            await store.mark_dry_run_drafted(outreach_id, draft_id, gmail_thread)
            await store.set_job_status(state["job_id"], PipelineStatus.CLOSED)
            return {
                "status": "closed",
                "thread_id": gmail_thread,
                "delivery": {"mode": "dry_run", "gmail_draft_id": draft_id},
                "errors": errors,
            }

        when = deps.guard.schedule_time(datetime.now(timezone.utc))
        await store.schedule_delivery(outreach_id, when)
        return {"delivery": {"mode": "scheduled", "scheduled_for": when.isoformat(), "outreach_id": outreach_id}}

    async def await_delivery(state: JobPilotState) -> dict[str, Any]:
        result: DeliveryResult = ask_human(
            DeliveryResult,
            {"type": "awaiting_delivery", "outreach_id": state["outreach_id"], **(state.get("delivery") or {})},
        )
        if not result.delivered:
            await store.set_job_status(state["job_id"], PipelineStatus.CLOSED)
            return {"status": "closed", "delivery": {**(state.get("delivery") or {}), "delivered": False, "reason": result.reason}}
        await store.set_job_status(state["job_id"], PipelineStatus.SENT)
        return {
            "status": "sent",
            "thread_id": result.gmail_thread_id,
            "delivery": {**(state.get("delivery") or {}), **result.model_dump(mode="json")},
        }

    async def schedule_followups(state: JobPilotState) -> dict[str, Any]:
        delivery = state.get("delivery") or {}
        if not delivery.get("sent_at") or not state.get("thread_id"):
            return await status(state, "sent")
        sent_at = datetime.fromisoformat(delivery["sent_at"])
        due = await store.schedule_next_followup(state["thread_id"], SequenceStep.INITIAL, sent_at)
        if due is None:  # a reply landed before we got here: the kill-switch already ended the sequence
            return await status(state, "replied")
        return {**(await status(state, "followup_scheduled")), "delivery": {**delivery, "next_followup_due_at": due.isoformat()}}

    # --- routing ----------------------------------------------------------------------------------

    def after_hunter(state: JobPilotState) -> str:
        return END if state.get("status") == "rejected" else "deterministic_filter"

    def after_filter(state: JobPilotState) -> str:
        return "jev_tech_fit" if state.get("deterministic_pass") else END

    def after_fit(state: JobPilotState) -> str:
        passed = (state.get("jev_fit_decision") or {}).get("passed")
        if passed is True:
            return "enrich_contact"
        return END if passed is False else "fit_review"

    def after_fit_review(state: JobPilotState) -> str:
        return "enrich_contact" if (state.get("jev_fit_decision") or {}).get("passed") else END

    def after_enrich(state: JobPilotState) -> str:
        if state.get("status") == "closed":
            return END
        return "rag_select_projects" if state.get("contact") else "manual_contact"

    def after_manual(state: JobPilotState) -> str:
        return "rag_select_projects" if state.get("contact") else END

    def after_qa(state: JobPilotState) -> str:
        return "outreach_writer" if state.get("qa_decision") == "retry" else "prepare_approval"

    def after_approval(state: JobPilotState) -> str:
        return "gmail_sender" if state.get("human_approved") else END

    def after_sender(state: JobPilotState) -> str:
        return "await_delivery" if (state.get("delivery") or {}).get("mode") == "scheduled" else END

    def after_delivery(state: JobPilotState) -> str:
        return "schedule_followups" if state.get("status") == "sent" else END

    g = StateGraph(JobPilotState)
    g.add_node("hunter", hunter)
    g.add_node("deterministic_filter", deterministic_filter)
    g.add_node("jev_tech_fit", jev_tech_fit)
    g.add_node("fit_review", fit_review)
    g.add_node("enrich_contact", enrich_contact, retry_policy=AGENT_RETRY)
    g.add_node("manual_contact", manual_contact)
    g.add_node("rag_select_projects", rag_select_projects, retry_policy=AGENT_RETRY)
    g.add_node("outreach_writer", outreach_writer, retry_policy=AGENT_RETRY)
    g.add_node("qa_language_guard", qa_language_guard, retry_policy=AGENT_RETRY)
    g.add_node("prepare_approval", prepare_approval)
    g.add_node("human_approval", human_approval)
    g.add_node("gmail_sender", gmail_sender)
    g.add_node("await_delivery", await_delivery)
    g.add_node("schedule_followups", schedule_followups)

    g.add_edge(START, "hunter")
    g.add_conditional_edges("hunter", after_hunter, ["deterministic_filter", END])
    g.add_conditional_edges("deterministic_filter", after_filter, ["jev_tech_fit", END])
    g.add_conditional_edges("jev_tech_fit", after_fit, ["enrich_contact", "fit_review", END])
    g.add_conditional_edges("fit_review", after_fit_review, ["enrich_contact", END])
    g.add_conditional_edges("enrich_contact", after_enrich, ["rag_select_projects", "manual_contact", END])
    g.add_conditional_edges("manual_contact", after_manual, ["rag_select_projects", END])
    g.add_edge("rag_select_projects", "outreach_writer")
    g.add_edge("outreach_writer", "qa_language_guard")
    g.add_conditional_edges("qa_language_guard", after_qa, ["outreach_writer", "prepare_approval"])
    g.add_edge("prepare_approval", "human_approval")
    g.add_conditional_edges("human_approval", after_approval, ["gmail_sender", END])
    g.add_conditional_edges("gmail_sender", after_sender, ["await_delivery", END])
    g.add_conditional_edges("await_delivery", after_delivery, ["schedule_followups", END])
    g.add_edge("schedule_followups", END)
    return g


# --------------------------------------------------------------------------------------------------
# Runtime helpers
# --------------------------------------------------------------------------------------------------


def default_deps(settings: Settings | None = None) -> GraphDeps:
    import functools

    from app.services.domain_resolver import resolve_company_domain
    from app.services.enrichment_service import get_enrichment_service
    from app.services.gmail_service import get_gmail_service
    from app.services.jev_service import get_jev_service
    from app.services.pipeline_store import SqlPipelineStore

    s = settings or default_settings
    jev = get_jev_service()
    gmail_ready = bool(s.gmail_sender_email) and s.gmail_token_path.exists()
    return GraphDeps(
        settings=s,
        store=SqlPipelineStore(),
        jev=jev,
        enrichment=get_enrichment_service(),
        domain_resolver=functools.partial(resolve_company_domain, settings=s, allow_guess=s.domain_guessing),
        rag=EvidenceRAG(s),
        writer=OutreachWriter(s),
        qa=QALanguageGuard(jev, s),
        guard=OutboundGuard(s),
        gmail=get_gmail_service() if gmail_ready else None,
        profile_loader=lambda: load_profile(settings=s),
    )


@asynccontextmanager
async def postgres_checkpointer(settings: Settings | None = None) -> AsyncIterator[Any]:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    s = settings or default_settings
    async with AsyncPostgresSaver.from_conn_string(s.checkpoint_database_url) as saver:
        await saver.setup()  # idempotent: creates/migrates the checkpoint tables
        yield saver


@asynccontextmanager
async def open_graph(settings: Settings | None = None, deps: GraphDeps | None = None) -> AsyncIterator[Any]:
    """Compiled graph with the Postgres checkpointer, for one worker task or API request."""
    async with postgres_checkpointer(settings) as saver:
        yield build_graph(deps or default_deps(settings)).compile(checkpointer=saver)


@dataclass(slots=True)
class PipelineSnapshot:
    job_id: int
    status: str | None
    next_nodes: tuple[str, ...]
    interrupts: list[dict[str, Any]]
    values: dict[str, Any]

    @property
    def waiting(self) -> bool:
        return bool(self.interrupts)


def _config(job_id: int) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id_for(job_id)}}


async def snapshot(graph: Any, job_id: int) -> PipelineSnapshot:
    state = await graph.aget_state(_config(job_id))
    return PipelineSnapshot(
        job_id=job_id,
        status=state.values.get("status") if state.values else None,
        next_nodes=tuple(state.next),
        interrupts=[{"id": i.id, "value": i.value} for i in state.interrupts],
        values=dict(state.values or {}),
    )


async def start_job(graph: Any, job_id: int) -> PipelineSnapshot:
    """Run a job's pipeline until it finishes or pauses. Safe to call twice: an existing thread is not restarted."""
    current = await snapshot(graph, job_id)
    if current.values:
        return current
    await graph.ainvoke({"job_id": job_id, "status": "discovered", "retry_count": 0}, _config(job_id))
    return await snapshot(graph, job_id)


async def resume_job(graph: Any, job_id: int, value: dict[str, Any]) -> PipelineSnapshot:
    """Answer the pending interrupt (approval, contact, fit review or delivery result)."""
    current = await snapshot(graph, job_id)
    if not current.interrupts:
        raise RuntimeError(f"job {job_id} is not waiting for input (status={current.status})")
    await graph.ainvoke(Command(resume=value), _config(job_id))
    return await snapshot(graph, job_id)


async def retry_job(graph: Any, job_id: int) -> PipelineSnapshot:
    """Re-run a thread whose last node failed after exhausting its RetryPolicy (e.g. Gemini outage).

    Continues from the last checkpoint; completed nodes are not repeated.
    """
    current = await snapshot(graph, job_id)
    if not current.next_nodes:
        raise RuntimeError(f"job {job_id} has nothing to retry (status={current.status})")
    if current.interrupts:
        raise RuntimeError(f"job {job_id} is waiting for input, not failed; use resume_job")
    await graph.ainvoke(None, _config(job_id))
    return await snapshot(graph, job_id)
