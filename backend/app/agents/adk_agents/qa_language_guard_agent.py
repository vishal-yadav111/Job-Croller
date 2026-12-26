"""QA, Fulfillment & Language Guard: deterministic checks + Jev dual-check + ADK reviewer sub-agent.

Order of operations for every draft:
  1. Deterministic checks (free, instant): word count, banned phrases, spam triggers, numbers that do not
     appear in the evidence bank, unknown evidence slugs, subject-line rules.
  2. Jev QA gate (one call): fulfills_user_needs (Score), no_hallucinated_claims (Noul),
     language_and_tone_quality (Score), spam_risk (Noul). Pass = every score >= QA_SCORE_THRESHOLD and
     every risk <= 1 - threshold.
  3. Only if the draft failed: the ADK reviewer turns the failures into a structured critique that the
     orchestrator feeds back to the writer (at most QA_MAX_RETRIES rewrites, then human review).

A draft passes only if steps 1 and 2 both pass. Jev being unavailable is never a pass.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext

from app.agents.adk_agents._runtime import AgentRunError, gen_config, run_agent
from app.agents.adk_agents.outreach_writer_agent import word_bounds
from app.agents.jev_gates import qa_gate
from app.core.config import Settings, settings as default_settings
from app.services.llm_providers import build_model
from app.models.entities import SequenceStep
from app.models.schemas import (
    CandidateProfile,
    DeterministicQA,
    EmailDraft,
    JobBrief,
    QAReport,
    ReviewerCritique,
    SelectedProject,
)
from app.services.jev_service import JevService

log = logging.getLogger(__name__)

REVIEW_KEY = "qa_critique"

GLOBAL_BANNED = (
    "i hope this email finds you well",
    "i am writing to express",
    "to whom it may concern",
    "dear sir/madam",
    "dear hiring manager",
    "cutting-edge",
    "cutting edge",
    "synergy",
    "leverage my",
    "rockstar",
    "ninja",
    "guru",
    "go-getter",
    "passionate",
)

SPAM_PATTERNS = {
    "guarantee": r"\bguarantee(?:d)?\b",
    "urgent": r"\burgent(?:ly)?\b",
    "act now": r"\bact now\b",
    "limited time": r"\blimited time\b",
    "click here": r"\bclick here\b",
    "100%": r"\b100\s?%",
    "risk-free": r"\brisk[- ]free\b",
    "no obligation": r"\bno obligation\b",
    "winner": r"\bwinner\b",
    "$$$": r"\$\$\$",
}
_SPAM_RX = {name: re.compile(rx, re.I) for name, rx in SPAM_PATTERNS.items()}

# Acronyms that are fine in caps. Anything else 4+ letters in ALL CAPS reads as shouting.
_ALLOWED_CAPS = {"HTTP", "REST", "JSON", "AWS", "GCP", "SQL", "RBAC", "CI/CD", "LLM", "LLMS", "NCR", "DPI", "IDS", "IPS"}

_WORD_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’+#./-]*")
# A number with optional unit: 70%, 100+, 3x, 1.5k, 2,000
_NUMBER_RX = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s*(%|\+|x\b|k\b|m\b)?", re.I)
# Durations in the ask ("a 15-minute call") are not claims.
_DURATION_RX = re.compile(r"\b\d+\s*-?\s*(?:min(?:ute)?s?|hours?|hrs?)\b", re.I)


def count_words(text: str) -> int:
    return len(_WORD_RX.findall(text))


def _numbers(text: str) -> set[str]:
    cleaned = _DURATION_RX.sub(" ", text)
    return {m.group(1).replace(",", "") for m in _NUMBER_RX.finditer(cleaned)}


def allowed_numbers(profile: CandidateProfile, job: JobBrief) -> set[str]:
    allowed = _numbers(" ".join(profile.all_verified_claims))
    allowed |= _numbers(job.jd_text) | _numbers(job.title)
    allowed.add(str(profile.years_experience))
    return allowed


def deterministic_checks(
    draft: EmailDraft,
    *,
    job: JobBrief,
    projects: list[SelectedProject],
    profile: CandidateProfile,
    step: SequenceStep = SequenceStep.INITIAL,
    settings: Settings | None = None,
) -> DeterministicQA:
    lo, hi = word_bounds(step, settings)
    body_lower = draft.body.lower()
    words = count_words(draft.body)

    banned = sorted(
        {p for p in (*GLOBAL_BANNED, *(b.lower() for b in profile.outreach_preferences.banned_phrases)) if p in body_lower}
    )
    spam = [name for name, rx in _SPAM_RX.items() if rx.search(draft.body) or rx.search(draft.subject)]
    if draft.body.count("!") > 1:
        spam.append("multiple exclamation marks")
    shouting = [w for w in re.findall(r"\b[A-Z]{4,}\b", draft.body) if w not in _ALLOWED_CAPS]
    if shouting:
        spam.append(f"ALL CAPS: {', '.join(sorted(set(shouting))[:3])}")

    unsupported = sorted(_numbers(draft.body) - allowed_numbers(profile, job), key=lambda n: (len(n), n))
    selected_slugs = {p.slug for p in projects}
    unknown_slugs = [s for s in draft.evidence_slugs if s not in selected_slugs]

    subject_issues: list[str] = []
    subject = draft.subject.strip()
    if not subject:
        subject_issues.append("subject is empty")
    elif step is SequenceStep.INITIAL:
        if count_words(subject) > 8:
            subject_issues.append(f"subject has {count_words(subject)} words; max 8")
        if re.search(r"\bapplication for\b|\bjob application\b", subject, re.I):
            subject_issues.append("subject reads like a form application")
        if "!" in subject or subject.isupper():
            subject_issues.append("subject uses '!' or ALL CAPS")

    return DeterministicQA(
        word_count=words,
        min_words=lo,
        max_words=hi,
        word_count_ok=lo <= words <= hi,
        banned_phrases=banned,
        spam_terms=spam,
        unsupported_numbers=unsupported,
        unknown_evidence_slugs=unknown_slugs,
        too_many_projects=len(set(draft.evidence_slugs)) > 2,
        subject_issues=subject_issues,
    )


# --------------------------------------------------------------------------------------------------
# ADK reviewer sub-agent
# --------------------------------------------------------------------------------------------------

_REVIEWER_INSTRUCTION = """\
You are the quality reviewer for cold emails a software engineer sends to hiring teams. A draft failed
automated QA. You receive the draft, the job, the only evidence the sender may cite, the deterministic
check failures and the QA scores (0-1; passing is >= the threshold for quality scores and <= 1 - threshold
for risks).

Produce a critique the writer can act on in one rewrite:
- `summary`: the single most important reason it failed.
- `issues`: each specific problem, quoting the offending words.
- `rewrite_instructions`: concrete edits (what to cut, what to say instead, which evidence to use). Never
  suggest adding a claim, metric or project that is not in `evidence`.
- `unsupported_claims`: every claim about the sender that `evidence` does not support, quoted exactly.
Be strict about invented facts and generic filler; ignore style preferences that do not affect quality."""


def _reviewer_instruction(_: ReadonlyContext) -> str:
    return _REVIEWER_INSTRUCTION


def build_qa_reviewer_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="qa_language_guard_reviewer",
        description="Turns QA failures into a structured, actionable critique for the outreach writer.",
        model=build_model(s.gemini_fast_model, s),
        instruction=_reviewer_instruction,
        output_schema=ReviewerCritique,
        output_key=REVIEW_KEY,
        include_contents="none",
        generate_content_config=gen_config(temperature=0.1, max_output_tokens=8192),
    )


class QALanguageGuard:
    def __init__(
        self,
        jev: JevService,
        settings: Settings | None = None,
        reviewer: LlmAgent | None = None,
    ) -> None:
        self.jev = jev
        self.settings = settings or default_settings
        self.reviewer = reviewer or build_qa_reviewer_agent(self.settings)

    async def review(
        self,
        draft: EmailDraft,
        *,
        job: JobBrief,
        projects: list[SelectedProject],
        profile: CandidateProfile,
        attempt: int,
        step: SequenceStep = SequenceStep.INITIAL,
    ) -> QAReport:
        threshold = self.settings.qa_score_threshold
        det = deterministic_checks(draft, job=job, projects=projects, profile=profile, step=step, settings=self.settings)
        jev_result = await qa_gate(self.jev, draft, job, projects, profile, subject=("job", job.job_id))
        jev_pass = jev_result.passes(threshold)
        passed = det.ok and jev_pass

        report = QAReport(
            attempt=attempt,
            passed=passed,
            # Rewrites fix content problems. They cannot fix a Jev outage, so with deterministic checks clean
            # and Jev down, retrying would only burn writer calls.
            retryable=not passed and (not det.ok or (jev_result.error is None and not jev_pass)),
            fulfillment_score=jev_result.fulfillment_score,
            language_score=jev_result.language_score,
            hallucination_risk=jev_result.hallucination_risk,
            spam_risk=jev_result.spam_risk,
            escalate=jev_result.escalate,
            deterministic=det,
            jev=jev_result.batch,
            jev_request_id=jev_result.request_id,
            jev_error=jev_result.error,
        )
        if not passed:
            report.critique, report.reviewer_error = await self._critique(draft, job, projects, profile, report, threshold)
        return report

    async def _critique(
        self,
        draft: EmailDraft,
        job: JobBrief,
        projects: list[SelectedProject],
        profile: CandidateProfile,
        report: QAReport,
        threshold: float,
    ) -> tuple[ReviewerCritique | None, str | None]:
        payload: dict[str, Any] = {
            "draft": draft.model_dump(),
            "job": {"company": job.company, "title": job.title, "stack": job.tech_stack, "description": job.jd_text[:3000]},
            "evidence": {
                "years_experience": profile.years_experience,
                "projects": [p.model_dump(include={"slug", "name", "summary", "tech_stack", "verified_claims"}) for p in projects],
            },
            "deterministic_failures": report.deterministic.issues,
            "qa_scores": {
                "threshold": threshold,
                "fulfillment": report.fulfillment_score,
                "language_and_tone": report.language_score,
                "hallucination_risk": report.hallucination_risk,
                "spam_risk": report.spam_risk,
                "jev_error": report.jev_error,
            },
        }
        try:
            run = await run_agent(
                self.reviewer, payload, output_key=REVIEW_KEY, output_model=ReviewerCritique, settings=self.settings, timeout_s=90
            )
            return run.output, None
        except AgentRunError as exc:
            log.warning("QA reviewer unavailable for job %s: %s", job.job_id, exc)
            return None, str(exc)
