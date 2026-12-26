"""Application Assistant: drafts answers to an application form's custom questions, grounded in the profile.

The Chrome extension reads the form in the user's own browser, fills the standard fields itself (name, email,
phone, links, resume) and sends the remaining questions here. This module:

  1. Routes questions deterministically first (free, instant):
       - sensitive  -> EEO / diversity, salary, visa / work authorisation, notice period, relocation, age,
                       background checks. Always left for the user. Never guessed by a model.
       - consent    -> privacy / terms / "I certify" checkboxes. The user must tick these themselves.
       - profile    -> answerable from the profile without a model (years of experience, current location).
       - custom     -> everything else goes to the ADK agent.
  2. Runs one ADK agent call for all custom questions, with the profile's verified evidence as the only
     source of facts.
  3. Validates every answer: a choice must be one of the offered options, numbers must appear in the profile
     or job description, banned phrases are flagged, and confidence below JEV_CONFIDENCE_THRESHOLD marks the
     answer `needs_user` (it is still pre-filled so the user can edit it, but highlighted).

Nothing here submits anything. The extension never clicks Submit; the user does.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from google.adk.agents import LlmAgent
from pydantic import BaseModel, Field

from app.agents.adk_agents._runtime import AgentRunError, GeminiNotConfigured, gen_config, run_agent
from app.agents.adk_agents.qa_language_guard_agent import GLOBAL_BANNED, _numbers
from app.core.config import Settings, settings as default_settings
from app.models.schemas import CandidateProfile
from app.services.llm_providers import build_model

log = logging.getLogger(__name__)

OUTPUT_KEY = "application_answers"
MAX_QUESTIONS = 30

QuestionKind = Literal["text", "textarea", "select", "radio", "checkbox", "number", "other"]


class FormQuestion(BaseModel):
    id: str = Field(max_length=200)
    label: str = Field(max_length=1000)
    kind: QuestionKind = "text"
    options: list[str] = Field(default_factory=list, max_length=200)
    required: bool = False
    max_length: int | None = Field(default=None, ge=1, le=20000)


class DraftAnswer(BaseModel):
    """One answer as the model returns it."""

    id: str = Field(description="The question id, copied exactly")
    answer: str = Field(
        description="The answer text. For select/radio: one option copied exactly. Empty string if unknown."
    )
    confidence: float = Field(ge=0.0, le=1.0, description="How sure you are the answer is accurate and grounded")
    evidence_slugs: list[str] = Field(default_factory=list, description="Evidence slugs the answer relies on")


class DraftAnswers(BaseModel):
    answers: list[DraftAnswer]


class AnswerOut(BaseModel):
    """One answer as returned to the extension."""

    id: str
    label: str
    answer: str = ""
    needs_user: bool = False
    category: str = "custom"  # custom | profile | sensitive:<topic> | consent
    reason: str | None = None
    confidence: float | None = None


class AnswersResult(BaseModel):
    answers: list[AnswerOut]
    model_version: str | None = None
    latency_ms: float | None = None


# --------------------------------------------------------------------------------------------------
# 1. Deterministic routing
# --------------------------------------------------------------------------------------------------

SENSITIVE_TOPICS: dict[str, str] = {
    "eeo": (
        r"\bgender\b|\bsex\b|pronoun|\brace\b|ethnic|hispanic|latin[oax]|veteran|disabilit|sexual orientation|"
        r"transgender|\beeo\b|equal (?:employment|opportunity)|diversity|self[- ]identif|caste|religio|"
        r"marital|date of birth|\bage\b|how old"
    ),
    "salary": r"salary|compensation|\bctc\b|\bpay\b|expected (?:pay|package)|current package|remuneration|\blpa\b",
    "visa": (
        r"visa|sponsor|work (?:permit|authori[sz]ation)|authori[sz]ed to work|right to work|citizenship|"
        r"citizen\b|immigration|\bh-?1b\b|green card"
    ),
    "notice": r"notice period|start date|when can you (?:start|join)|earliest (?:start|joining)|availability to start",
    "relocation": r"relocat|willing to (?:move|commute)|commut",
    "background": r"criminal|convict|background check|drug (?:test|screen)|felony",
    "referral": r"refer(?:red|ral)\b|who referred|employee referral",
}
_SENSITIVE_RX = {topic: re.compile(rx, re.I) for topic, rx in SENSITIVE_TOPICS.items()}

_CONSENT_RX = re.compile(
    r"\bconsent\b|\bi agree\b|\bagree to\b|privacy (?:policy|notice)|terms (?:and|&) conditions|\bterms of\b|"
    r"\bi certify\b|\bi acknowledge\b|\backnowledge\b|\bgdpr\b|data (?:processing|retention)|"
    r"accurate (?:and|&) complete|true (?:and|&) correct",
    re.I,
)

# "Years of (professional) experience" / "Total experience" — but not "years of experience WITH React".
_YEARS_TOTAL_RX = re.compile(
    r"\byears?\s+of\s+(?:(?:total|professional|relevant|overall|industry|work|working|full[- ]time|software|"
    r"engineering|development)\s+)*experience\b|\btotal\s+(?:years\s+of\s+)?experience\b|^experience \(years\)$",
    re.I,
)
_SKILL_SCOPE_RX = re.compile(r"\b(?:with|using|in|on)\s+(?!total\b|the industry\b|industry\b|this\b|years?\b)[\w.+#]", re.I)
_LOCATION_RX = re.compile(
    r"(?:current|where).{0,20}(?:location|city|based|live|reside|located)|^location$|^city$", re.I
)


def route_question(q: FormQuestion) -> str:
    """'sensitive:<topic>' | 'consent' | 'profile' | 'custom'."""
    label = q.label.strip()
    if q.kind == "checkbox" and _CONSENT_RX.search(label):
        return "consent"
    for topic, rx in _SENSITIVE_RX.items():
        if rx.search(label):
            return f"sensitive:{topic}"
    if _CONSENT_RX.search(label) and q.kind in ("checkbox", "radio", "select"):
        return "consent"
    if _YEARS_TOTAL_RX.search(label) and not _SKILL_SCOPE_RX.search(label):
        return "profile"
    if _LOCATION_RX.search(label) and q.kind in ("text", "other"):
        return "profile"
    return "custom"


_SENSITIVE_REASON = {
    "eeo": "Diversity / personal question: optional and yours to answer.",
    "salary": "Salary expectations: only you should set this.",
    "visa": "Work authorisation / sponsorship: answer it yourself.",
    "notice": "Notice period / start date: answer it yourself.",
    "relocation": "Relocation / commute: answer it yourself.",
    "background": "Background-check question: answer it yourself.",
    "referral": "Referral question: answer it yourself.",
}


def pick_option(options: list[str], wanted: str) -> str | None:
    """Return the option that matches `wanted` (exact, then case-insensitive, then a unique containment)."""
    if not options:
        return wanted or None
    if wanted in options:
        return wanted
    low = wanted.strip().lower()
    for opt in options:
        if opt.strip().lower() == low:
            return opt
    contains = [o for o in options if low and (low in o.lower() or o.lower() in low) and o.strip()]
    return contains[0] if len(contains) == 1 else None


def _years_option(options: list[str], years: int) -> str | None:
    """Pick a range option like '1-3 years' / '2+' / '3 to 5' that contains `years`."""
    if not options:
        return str(years)
    for opt in options:
        nums = [int(n) for n in re.findall(r"\d+", opt)]
        if not nums:
            continue
        if re.search(r"(?:less than|under|<)", opt, re.I) and years < nums[0]:
            return opt
        if re.search(r"\+|more than|over|>|above", opt, re.I) and len(nums) == 1 and years >= nums[0]:
            # prefer the highest "N+" that still applies
            best = max(
                (o for o in options if re.search(r"\+|more than|over|>|above", o, re.I) and re.findall(r"\d+", o)
                 and int(re.findall(r"\d+", o)[0]) <= years),
                key=lambda o: int(re.findall(r"\d+", o)[0]),
                default=opt,
            )
            return best
        if len(nums) >= 2 and nums[0] <= years <= nums[1]:
            return opt
        if len(nums) == 1 and nums[0] == years:
            return opt
    return None


def profile_answer(q: FormQuestion, profile: CandidateProfile) -> AnswerOut:
    label = q.label
    if _YEARS_TOTAL_RX.search(label):
        value = _years_option(q.options, profile.years_experience)
        if value is None:
            return AnswerOut(id=q.id, label=label, needs_user=True, category="profile",
                             reason="No option matches your years of experience.")
        return AnswerOut(id=q.id, label=label, answer=value, category="profile", confidence=1.0)
    location = str(profile.location.get("current") or "")
    if not location:
        return AnswerOut(id=q.id, label=label, needs_user=True, category="profile", reason="No location in profile.")
    return AnswerOut(id=q.id, label=label, answer=location, category="profile", confidence=1.0)


# --------------------------------------------------------------------------------------------------
# 2. ADK agent for custom questions
# --------------------------------------------------------------------------------------------------

INSTRUCTION = """\
You fill in a job application form on behalf of the candidate, who will review every answer before they
submit it themselves. You receive the job, the candidate profile (with verified evidence) and a list of
questions. Return one answer per question id.

Hard rules:
- Use ONLY facts in `candidate`. Never invent employers, dates, numbers, degrees, certifications, tools or
  results. A number may appear only if it is in the evidence or the job description.
- If the profile does not contain what a question asks for, return an empty answer with confidence <= 0.3.
- For a skill / tool question ("Do you have experience with X?"): answer Yes only if X is in the candidate's
  skills or evidence; otherwise answer honestly that it is not something they have used in production.
- For select / radio questions: `answer` must be one of `options`, copied exactly. Never pick an option the
  profile does not support.
- Respect `max_length` (characters) when given. Keep textarea answers to 60-150 words unless the question
  asks for more; short text answers to one line.
- Write in first person, plain direct English, like an engineer. Name the concrete project and the verified
  result. No buzzwords, no "passionate", no "cutting-edge", no "I am writing to". No keyword stuffing.
- "Why this company / role" questions: connect a specific responsibility from the job description to one
  or two relevant projects. Do not flatter the company or claim knowledge about it that is not in the JD.
- `confidence` is how sure you are that the answer is accurate and fully supported by the profile.
- Put the evidence slugs you relied on in `evidence_slugs`.
"""


def build_application_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="application_assistant",
        description="Drafts grounded answers to job-application questions; the human reviews and submits.",
        model=build_model(s.gemini_fast_model, s),
        instruction=lambda _ctx: INSTRUCTION,  # callable: no ADK {state} templating of the prompt
        output_schema=DraftAnswers,
        output_key=OUTPUT_KEY,
        include_contents="none",
        generate_content_config=gen_config(temperature=0.3, max_output_tokens=8192),
    )


def _candidate(profile: CandidateProfile) -> dict[str, Any]:
    return {
        "name": profile.identity.full_name or profile.identity.first_name,
        "headline": profile.headline,
        "years_experience": profile.years_experience,
        "location": profile.location.get("current"),
        "open_to_remote": profile.location.get("open_to_remote"),
        "skills": profile.skills,
        "evidence": [
            {
                "slug": e.slug,
                "name": e.name,
                "summary": e.summary,
                "tech_stack": e.tech_stack,
                "verified_claims": e.verified_claims,
            }
            for e in profile.evidence_bank
        ],
    }


def validate_answer(
    q: FormQuestion,
    draft: DraftAnswer | None,
    *,
    allowed_numbers: set[str],
    banned: tuple[str, ...],
    threshold: float,
) -> AnswerOut:
    base = AnswerOut(id=q.id, label=q.label, category="custom")
    if draft is None or not draft.answer.strip():
        return base.model_copy(update={"needs_user": True, "reason": "Your profile does not cover this; answer it yourself."})

    answer = draft.answer.strip()
    reasons: list[str] = []
    if q.kind in ("select", "radio"):
        picked = pick_option(q.options, answer)
        if picked is None:
            return base.model_copy(update={"needs_user": True, "confidence": draft.confidence,
                                           "reason": f"Suggested '{answer[:60]}' is not one of the options."})
        answer = picked
    if q.max_length and len(answer) > q.max_length:
        answer = answer[: q.max_length].rsplit(" ", 1)[0]
        reasons.append("shortened to fit the field")

    unsupported = sorted(_numbers(answer) - allowed_numbers)
    if unsupported:
        reasons.append(f"check numbers not in your profile: {', '.join(unsupported[:3])}")
    lowered = answer.lower()
    hits = [p for p in banned if p in lowered]
    if hits:
        reasons.append(f"reword: {', '.join(hits[:2])}")
    low_conf = draft.confidence < threshold
    if low_conf:
        reasons.append(f"low confidence ({draft.confidence:.2f})")

    needs_user = bool(unsupported or hits or low_conf)
    return base.model_copy(update={
        "answer": answer,
        "confidence": draft.confidence,
        "needs_user": needs_user,
        "reason": "; ".join(reasons) or None,
    })


class ApplicationAssistant:
    def __init__(self, settings: Settings | None = None, agent: LlmAgent | None = None) -> None:
        self.settings = settings or default_settings
        self._agent = agent

    @property
    def agent(self) -> LlmAgent:
        if self._agent is None:
            self._agent = build_application_agent(self.settings)
        return self._agent

    async def answer(
        self,
        questions: list[FormQuestion],
        *,
        profile: CandidateProfile,
        job: dict[str, Any],
    ) -> AnswersResult:
        questions = questions[:MAX_QUESTIONS]
        out: dict[str, AnswerOut] = {}
        custom: list[FormQuestion] = []
        for q in questions:
            route = route_question(q)
            if route.startswith("sensitive:"):
                topic = route.split(":", 1)[1]
                out[q.id] = AnswerOut(id=q.id, label=q.label, needs_user=True, category=route,
                                      reason=_SENSITIVE_REASON[topic])
            elif route == "consent":
                out[q.id] = AnswerOut(id=q.id, label=q.label, needs_user=True, category="consent",
                                      reason="Read it and tick it yourself.")
            elif route == "profile":
                out[q.id] = profile_answer(q, profile)
            else:
                custom.append(q)

        model_version = latency = None
        if custom:
            drafts: dict[str, DraftAnswer] = {}
            failure: str | None = None
            try:
                run = await run_agent(
                    self.agent,
                    {
                        "job": {**job, "description": str(job.get("description") or "")[:6000]},
                        "candidate": _candidate(profile),
                        "questions": [q.model_dump(exclude_none=True) for q in custom],
                    },
                    output_key=OUTPUT_KEY,
                    output_model=DraftAnswers,
                    settings=self.settings,
                    timeout_s=90,
                )
                drafts = {d.id: d for d in run.output.answers}
                model_version, latency = run.model_version, run.latency_ms
            except Exception as exc:  # any model / provider failure -> the user answers; never an error page
                log.warning("application assistant failed: %s: %s", type(exc).__name__, exc)
                failure = f"AI writer unavailable ({type(exc).__name__}); answer it yourself."

            allowed = _numbers(" ".join(profile.all_verified_claims)) | _numbers(str(job.get("description") or ""))
            allowed |= _numbers(str(job.get("title") or "")) | {str(profile.years_experience)}
            banned = (*GLOBAL_BANNED, *(b.lower() for b in profile.outreach_preferences.banned_phrases))
            for q in custom:
                if failure:
                    out[q.id] = AnswerOut(id=q.id, label=q.label, needs_user=True, reason=failure)
                    continue
                out[q.id] = validate_answer(
                    q, drafts.get(q.id), allowed_numbers=allowed, banned=banned,
                    threshold=self.settings.jev_confidence_threshold,
                )

        return AnswersResult(
            answers=[out[q.id] for q in questions if q.id in out], model_version=model_version, latency_ms=latency
        )
