"""Human-in-the-Loop decisions.

Every pending item in `approval_requests` carries `payload.type`:
  fit_review | contact_needed | send_email   -> answered by resuming that job's LangGraph thread
  send_followup                              -> applied directly here (the job's graph has finished)

The API validates a decision against the same Pydantic models the graph uses BEFORE resuming, so a bad
request is a 422 for the caller rather than a re-prompt inside the graph.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ValidationError
from app.agents.adk_agents.qa_language_guard_agent import count_words
from app.agents.orchestrator_graph import ApprovalDecision, ContactDecision, FitReviewDecision
from app.core.config import Settings
from app.core.database import session_scope
from app.core.events import publish_event
from app.core.security import OutboundGuard
from app.models.entities import ApprovalRequest, ApprovalStatus, Outreach, QAReviewer
from app.services.outreach_delivery import initial_sent_at
from app.services.pipeline_store import PipelineStore

GRAPH_DECISIONS: dict[str, type[BaseModel]] = {
    "fit_review": FitReviewDecision,
    "contact_needed": ContactDecision,
    "send_email": ApprovalDecision,
}
FOLLOWUP = "send_followup"


class DecisionError(ValueError):
    pass


async def load_pending(approval_id: int) -> ApprovalRequest:
    async with session_scope() as session:
        approval = await session.get(ApprovalRequest, approval_id)
    if approval is None:
        raise LookupError(f"approval {approval_id} not found")
    if approval.status != ApprovalStatus.PENDING:
        raise DecisionError(f"approval {approval_id} is already {approval.status.value}")
    return approval


def validate_decision(approval: ApprovalRequest, body: dict[str, Any]) -> BaseModel:
    kind = (approval.payload or {}).get("type")
    model = ApprovalDecision if kind == FOLLOWUP else GRAPH_DECISIONS.get(kind or "")
    if model is None:
        raise DecisionError(f"approval {approval.id} has unknown type {kind!r}")
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        raise DecisionError("; ".join(f"{'.'.join(map(str, e['loc'])) or 'body'}: {e['msg']}" for e in exc.errors())) from exc


async def apply_followup_decision(
    approval: ApprovalRequest,
    decision: ApprovalDecision,
    *,
    store: PipelineStore,
    guard: OutboundGuard,
    gmail: Any | None,
    settings: Settings,
    sender_name: str | None = None,
) -> dict[str, Any]:
    outreach_id = approval.outreach_id
    async with session_scope() as session:
        outreach = await session.get(Outreach, outreach_id)
    if outreach is None:
        raise DecisionError("follow-up outreach no longer exists")
    payload = approval.payload

    if decision.decision == "reject":
        await store.close_approval(approval.id, ApprovalStatus.REJECTED, decided_by=decision.decided_by, note=decision.note)
        await store.cancel_outreach(outreach_id, f"follow-up rejected by {decision.decided_by}")
        first_sent = await initial_sent_at(outreach.job_id, outreach.contact_id)
        next_due = None
        if first_sent and outreach.gmail_thread_id:
            next_due = await store.schedule_next_followup(outreach.gmail_thread_id, outreach.sequence_step, first_sent)
        await publish_event("approval_decided", approval_id=approval.id, decision="reject")
        return {"status": "rejected", "next_followup_due_at": next_due.isoformat() if next_due else None}

    subject = (decision.subject or payload["draft"]["subject"]).strip()
    body = (decision.body or payload["draft"]["body"]).strip()
    edited = subject != payload["draft"]["subject"] or body != payload["draft"]["body"]
    await store.approve_outreach(outreach_id, subject=subject, body=body, word_count=count_words(body), approved_by=decision.decided_by)
    await store.close_approval(
        approval.id,
        ApprovalStatus.EDITED_AND_APPROVED if edited else ApprovalStatus.APPROVED,
        decided_by=decision.decided_by, note=decision.note,
        edited_payload={"subject": subject, "body": body} if edited else None,
    )
    if edited:
        await store.save_qa_audits(
            outreach_id, [{"attempt": 99, "reviewer": QAReviewer.HUMAN.value, "passed": True, "critique": decision.note or "edited by human"}]
        )

    if outreach.dry_run or settings.dry_run_mode:
        draft_id = None
        draft_error: str | None = None
        if gmail is not None:
            from app.services.gmail_service import OutgoingEmail

            try:
                created = await gmail.create_draft(
                    OutgoingEmail(
                        to=payload["contact"]["email"], subject=subject, body_text=body, outreach_id=outreach_id,
                        to_name=payload["contact"].get("full_name"), gmail_thread_id=outreach.gmail_thread_id,
                    ),
                    sender_name=sender_name,
                )
                draft_id = created.draft_id
            except Exception as exc:
                draft_error = f"gmail draft failed: {type(exc).__name__}: {exc}"
        await store.mark_dry_run_drafted(outreach_id, draft_id, None)
        result = {"status": "dry_run_drafted", "gmail_draft_id": draft_id, **({"warning": draft_error} if draft_error else {})}
    else:
        when = guard.schedule_time(datetime.now(timezone.utc))
        await store.schedule_delivery(outreach_id, when)
        result = {"status": "scheduled", "scheduled_for": when.isoformat()}
    await publish_event("approval_decided", approval_id=approval.id, decision=decision.decision, **result)
    return result
