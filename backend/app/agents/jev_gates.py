"""Reusable Jev decision gates: Tech-Fit, QA Pass/Fail (with Spam Risk), and Reply Classifier.

Each gate asks all of its questions in ONE System One call (Jev answers them in parallel), interprets the
calibrated answers with explicit rules, and returns a typed decision. Every question is logged to
`jev_decision_logs` by JevService.

Rules shared by every gate:
  * A gate never acts on an answer whose confidence is below JEV_CONFIDENCE_THRESHOLD: it returns
    `escalate=True` and the orchestrator routes to the Human Review Queue.
  * A Jev outage (`result=None`) is treated as "unknown", never as "pass". The reply classifier goes one
    step further and fails SAFE: any doubt stops the follow-up sequence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.core.config import Settings, settings as default_settings
from app.models.entities import FitTier, ReplyClassification
from app.models.schemas import CandidateProfile, EmailDraft, JobBrief, SelectedProject
from app.services.jev_service import ChoiceQ, JevBatch, JevService, NoulQ, ScoreQ

JD_EXCERPT_CHARS = 6000
REPLY_EXCERPT_CHARS = 4000


def _candidate_summary(profile: CandidateProfile) -> dict[str, Any]:
    return {
        "headline": profile.headline,
        "years_experience": profile.years_experience,
        "location": profile.location,
        "target_roles": profile.target_roles,
        "skills": profile.skills,
        "projects": [{"name": e.name, "summary": e.summary} for e in profile.evidence_bank],
    }


# --------------------------------------------------------------------------------------------------
# 1. Tech-Fit Gate (steps 2 and 3; step 1 is the deterministic filter in the orchestrator)
# --------------------------------------------------------------------------------------------------

TECH_FIT_QUESTIONS = {
    "jd_match": NoulQ(
        instructions=(
            "Does this job description realistically match the candidate: a Full Stack / AI engineer with "
            "about 2 years of professional experience working mainly with Node.js, Python, React and SQL? "
            "Judge real engineering fit (stack overlap, experience band, scope, location/remote viability), "
            "not keyword overlap."
        ),
        yes="A hiring manager would seriously consider this candidate for the role.",
        no="Wrong seniority, a different core stack, or an unworkable location/remote setup.",
    ),
    "priority_tier": ChoiceQ(
        instructions="How should the candidate prioritise this role?",
        labels={
            FitTier.TIER_1_MUST_APPLY.value: (
                "Strong fit: stack, 1-4 years band and location all work, and at least one of the candidate's "
                "projects maps directly onto the team's problems."
            ),
            FitTier.TIER_2_BACKUP.value: (
                "Workable fit with a gap: partial stack overlap, a stretch on seniority, or a weaker domain match."
            ),
            FitTier.REJECT.value: "Not a fit: seniority, core stack, role type or location rules it out.",
        },
    ),
}


@dataclass(frozen=True, slots=True)
class TechFitDecision:
    passed: bool | None  # None = undecided, a human must review
    tier: FitTier | None
    match_probability: float | None
    escalate: bool
    reason: str
    batch: dict[str, Any] = field(default_factory=dict)

    def as_state(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "tier": self.tier.value if self.tier else None,
            "match_probability": self.match_probability,
            "escalate": self.escalate,
            "reason": self.reason,
            "jev": self.batch,
        }


def interpret_tech_fit(batch: JevBatch) -> TechFitDecision:
    match, tier = batch["jd_match"], batch["priority_tier"]
    snapshot = batch.as_dict()
    p_match = match.raw_score
    tier_label = FitTier(tier.result) if tier.result else None

    if not batch.ok:
        return TechFitDecision(None, tier_label, p_match, True, f"Jev unavailable: {match.error or tier.error}", snapshot)

    confident_no = match.result is False and not match.escalate
    confident_reject = tier_label is FitTier.REJECT and not tier.escalate
    confident_yes = match.result is True and not match.escalate
    confident_tier = tier_label in (FitTier.TIER_1_MUST_APPLY, FitTier.TIER_2_BACKUP) and not tier.escalate

    if confident_no and confident_reject:
        return TechFitDecision(False, FitTier.REJECT, p_match, False, "JD does not match and tier is REJECT", snapshot)
    if (confident_no and confident_tier) or (confident_yes and confident_reject):
        return TechFitDecision(None, tier_label, p_match, True, "match and tier answers disagree", snapshot)
    if confident_no or confident_reject:
        # One confident negative answer is enough to skip; the other answer was uncertain, not positive.
        return TechFitDecision(False, FitTier.REJECT, p_match, False, "confident negative fit signal", snapshot)
    if confident_yes and confident_tier:
        return TechFitDecision(True, tier_label, p_match, False, f"fit confirmed as {tier_label.value}", snapshot)
    return TechFitDecision(None, tier_label, p_match, True, "confidence below threshold", snapshot)


async def tech_fit_gate(jev: JevService, job: JobBrief, profile: CandidateProfile) -> TechFitDecision:
    state = {
        "job": {
            "company": job.company,
            "title": job.title,
            "location": job.location,
            "remote_type": job.remote_type.value,
            "years_required": {
                "min": job.min_years_required,
                "max": job.max_years_required,
                "preferred_only": job.years_preferred_only,
            },
            "detected_stack": job.tech_stack,
            "description": job.jd_text[:JD_EXCERPT_CHARS],
        },
        "candidate": _candidate_summary(profile),
    }
    batch = await jev.ask("tech_fit", state, TECH_FIT_QUESTIONS, subject=("job", job.job_id))
    return interpret_tech_fit(batch)


# --------------------------------------------------------------------------------------------------
# 2. QA Pass/Fail Gate (+ Spam Risk Gate)
# --------------------------------------------------------------------------------------------------

SPAM_RISK_QUESTION = NoulQ(
    instructions=(
        "Would this email likely be filtered as spam or read as a mass cold email? Consider spam trigger words, "
        "hype, excessive links or punctuation, ALL CAPS, generic templated phrasing and pushy calls to action."
    ),
    yes="Likely to be filtered or ignored as spam / a template.",
    no="Reads like a short personal note from one engineer to another.",
)

QA_QUESTIONS = {
    "fulfills_user_needs": ScoreQ(
        instructions=(
            "Does the draft address this exact role: the job's real stack and problems, the right recipient, "
            "and a clear, low-pressure ask? Score against the rubric."
        ),
        rubric=[
            "Generic: could be sent to any company; ignores the job's stack and problems",
            "Mentions the company or role but the content is mostly generic",
            "Relevant to the role but misses its main technical problem or has a weak ask",
            "Clearly tailored: ties a relevant project to the job's stack/problem, clear ask",
            "Precisely tailored: opens on a specific JD problem, maps the best evidence to it, crisp ask",
        ],
    ),
    "no_hallucinated_claims": NoulQ(
        instructions=(
            "Is every claim the sender makes about themselves (projects, metrics, clients, technologies, years "
            "of experience) explicitly supported by EVIDENCE? Statements about the recipient's company that "
            "paraphrase the job description are fine."
        ),
        yes="Every self-claim is supported by EVIDENCE.",
        no="At least one metric, project, client, technology or experience claim is missing from EVIDENCE.",
    ),
    "language_and_tone_quality": ScoreQ(
        instructions=(
            "Rate the English and tone: natural, crisp, grammatically clean, peer-level engineer to engineer, "
            "no corporate filler or buzzwords."
        ),
        rubric=[
            "Broken English or offensive/unprofessional tone",
            "Awkward phrasing, grammar errors, or heavy corporate filler",
            "Understandable but stiff, wordy or templated",
            "Clean and natural with minor stiffness",
            "Crisp, natural and specific; reads like a senior engineer wrote it",
        ],
    ),
    "spam_risk": SPAM_RISK_QUESTION,
}


@dataclass(frozen=True, slots=True)
class QAGateResult:
    fulfillment_score: float | None
    language_score: float | None
    hallucination_risk: float | None
    spam_risk: float | None
    escalate: bool
    error: str | None
    request_id: str
    batch: dict[str, Any]

    def passes(self, threshold: float) -> bool:
        if self.error is not None:
            return False
        values = (self.fulfillment_score, self.language_score, self.hallucination_risk, self.spam_risk)
        if any(v is None for v in values):
            return False
        return (
            self.fulfillment_score >= threshold  # type: ignore[operator]
            and self.language_score >= threshold  # type: ignore[operator]
            and self.hallucination_risk <= 1 - threshold  # type: ignore[operator]
            and self.spam_risk <= 1 - threshold  # type: ignore[operator]
        )


def _evidence_state(projects: list[SelectedProject], profile: CandidateProfile) -> dict[str, Any]:
    return {
        "years_experience": profile.years_experience,
        "skills": profile.all_skills,
        "projects_in_this_email": [
            {"name": p.name, "summary": p.summary, "tech_stack": p.tech_stack, "verified_claims": p.verified_claims}
            for p in projects
        ],
        "all_verified_claims": profile.all_verified_claims,
    }


async def qa_gate(
    jev: JevService,
    draft: EmailDraft,
    job: JobBrief,
    projects: list[SelectedProject],
    profile: CandidateProfile,
    *,
    subject: tuple[str, int] | None = None,
) -> QAGateResult:
    state = {
        "DRAFT": {"subject": draft.subject, "body": draft.body},
        "JOB": {"company": job.company, "title": job.title, "stack": job.tech_stack, "description": job.jd_text[:3000]},
        "EVIDENCE": _evidence_state(projects, profile),
    }
    batch = await jev.ask("qa_language_guard", state, QA_QUESTIONS, subject=subject)
    hall = batch["no_hallucinated_claims"]
    spam = batch["spam_risk"]
    errors = [r.error for r in batch.results.values() if r.error]
    return QAGateResult(
        fulfillment_score=batch["fulfills_user_needs"].result,
        language_score=batch["language_and_tone_quality"].result,
        hallucination_risk=None if hall.raw_score is None else 1 - hall.raw_score,
        spam_risk=spam.raw_score,
        escalate=batch.escalate,
        error=errors[0] if errors else None,
        request_id=str(batch.request_id),
        batch=batch.as_dict(),
    )


async def spam_risk_gate(
    jev: JevService, subject_line: str, body: str, *, subject: tuple[str, int] | None = None
) -> tuple[float | None, bool]:
    """Standalone Spam Risk Gate (e.g. for human-edited drafts). Returns (p(spam), escalate)."""
    result = await jev.ask(
        "spam_risk", {"subject": subject_line, "body": body}, {"spam_risk": SPAM_RISK_QUESTION}, subject=subject
    )
    answer = result["spam_risk"]
    return answer.raw_score, answer.escalate


# --------------------------------------------------------------------------------------------------
# 3. Reply Classifier
# --------------------------------------------------------------------------------------------------

REPLY_QUESTION = ChoiceQ(
    instructions=(
        "Classify the reply to the candidate's cold email. Use AUTO_REPLY_OOO only for automatic "
        "out-of-office / vacation / mailbox auto-responses written by no human."
    ),
    labels={
        ReplyClassification.INTERVIEW_INVITE.value: "Invites the candidate to a call, interview or next round.",
        ReplyClassification.TECHNICAL_ASSIGNMENT.value: "Sends or announces a take-home, coding test or assignment.",
        ReplyClassification.REQUEST_FOR_INFO.value: "Asks for a resume, availability, salary expectations or details.",
        ReplyClassification.REJECTION.value: "Declines, says the role is filled, or asks not to be contacted.",
        ReplyClassification.AUTO_REPLY_OOO.value: "Automatic out-of-office or auto-response; no human wrote it.",
        ReplyClassification.OTHER.value: "A human reply that fits none of the above (e.g. forwarding, a question).",
    },
)


@dataclass(frozen=True, slots=True)
class ReplyDecision:
    label: ReplyClassification | None
    confidence: float
    escalate: bool
    # Stop all follow-ups on this thread. True for every human reply AND whenever we are unsure.
    kill_switch: bool
    request_id: str
    probabilities: dict[str, float] | None
    error: str | None = None


def interpret_reply(batch: JevBatch) -> ReplyDecision:
    answer = batch["classification"]
    label = ReplyClassification(answer.result) if answer.result else None
    confident_ooo = label is ReplyClassification.AUTO_REPLY_OOO and not answer.escalate and answer.ok
    return ReplyDecision(
        label=label,
        confidence=answer.confidence,
        escalate=answer.escalate,
        kill_switch=not confident_ooo,
        request_id=str(batch.request_id),
        probabilities=answer.probabilities,
        error=answer.error,
    )


async def classify_reply(
    jev: JevService,
    *,
    subject_line: str | None,
    body: str,
    from_address: str,
    auto_reply_headers: bool,
    our_last_message: str | None = None,
    message_id: int | None = None,
) -> ReplyDecision:
    state = {
        "reply": {
            "from": from_address,
            "subject": subject_line or "",
            "body": body[:REPLY_EXCERPT_CHARS],
            "auto_reply_headers_present": auto_reply_headers,
        },
        "our_previous_email": (our_last_message or "")[:1500],
    }
    batch = await jev.ask(
        "reply_classifier",
        state,
        {"classification": REPLY_QUESTION},
        subject=("email_message", message_id) if message_id is not None else None,
    )
    return interpret_reply(batch)


def qa_threshold(settings: Settings | None = None) -> float:
    return (settings or default_settings).qa_score_threshold
