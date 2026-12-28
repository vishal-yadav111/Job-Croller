"""Outreach Writer Agent (Google ADK): short, peer-level engineer-to-engineer emails.

Grounding rules are structural, not just prompt text:
  * The writer only ever sees the 1-2 projects RAG selected plus their verified claims, so it has nothing
    else to cite. QA then rejects any number or project not in the evidence bank.
  * The signature (name, links) is appended in code from candidate_profile.json, never generated.
  * Word limits are enforced by the QA gate; the instruction states them so the first draft usually fits.
"""

from __future__ import annotations

from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext

from app.agents.adk_agents._runtime import AgentRun, gen_config, run_agent
from app.core.config import Settings, settings as default_settings
from app.services.llm_providers import build_model
from app.models.entities import SequenceStep
from app.models.schemas import (
    CandidateProfile,
    EmailDraft,
    JDProblems,
    JobBrief,
    SelectedProject,
    WriterRequest,
)

OUTPUT_KEY = "email_draft"

# Follow-ups are shorter than the initial email.
FOLLOWUP_WORD_BOUNDS = (25, 70)


def word_bounds(step: SequenceStep, settings: Settings | None = None) -> tuple[int, int]:
    s = settings or default_settings
    if step is SequenceStep.INITIAL:
        return s.email_min_words, s.email_max_words
    return FOLLOWUP_WORD_BOUNDS


_BASE_RULES = """\
You write cold emails from a software engineer to an engineer, engineering manager, CTO or technical
recruiter at a company that is hiring. You will receive one JSON object describing the job, the recipient,
the evidence you may cite, and constraints. Return the email as structured output.

Hard rules (a QA gate rejects drafts that break them):
1. Length: the body must be between `min_words` and `max_words` words. Count them.
2. Evidence only: every claim about the sender (projects, metrics, clients, technologies, years of
   experience) must come from `projects[].verified_claims`, `projects[].tech_stack` or
   `candidate.years_experience`. Do not invent, round or embellish numbers. Do not mention projects that are
   not in `projects`. If a claim is not in the evidence, leave it out.
3. Mention at most 2 projects; list the slugs you mention in `evidence_slugs`.
4. No signature, no sign-off name, no links: they are added automatically. End the body with the ask.
5. Never use these phrases: see `banned_phrases`. Also avoid buzzwords (passionate, synergy, leverage,
   cutting-edge, rockstar), exclamation marks, ALL CAPS, emoji and "I hope this email finds you well".
6. Subject: at most 8 words, specific to the role, lowercase-friendly, no clickbait, no "Application for".

Style:
- Address the recipient by first name if given, otherwise "Hi there".
- Open with one sentence that responds to a specific technical problem from `jd_problems` or the job
  description (fill `personalization_hook` with that detail). Do not open with who you are.
- Your projects carry the email: name each project from `projects` explicitly and, for each, say what was
  built, the stack, and its verified result, then why that maps to this role. Projects come before any
  mention of years of experience or general skills.
- Plain, direct English. Short sentences. Write like a peer, not a supplicant.
- Close with a low-pressure ask (e.g. a 15-minute call, or whether they are the right person), one line.
"""

_INITIAL = "This is the FIRST email in the sequence."

_REFERRAL_INITIAL = """\
This is a REFERRAL REQUEST email. You are asking the recipient (an engineer, hiring manager, or recruiter
at the company) if they would be open to referring you for the exact role in `job.title` — NOT just sending
a generic cold application. You have already applied (or are applying) through the company's form.
- Open with one crisp line naming the role and the technical problem that caught your eye.
- The projects are the core of this email: at least half of the body. Cover EVERY project in `projects`
  by its name, one or two sentences each: what you built, the stack, the verified result, and the part of
  this job it maps to.
- Close with a polite, zero-pressure ask: whether they would be open to referring you for `job.title` or
  pointing you to the right person on the team."""

_FOLLOWUP_DAY4 = """\
This is a short FOLLOW-UP to `previous_email`, sent 4 days later in the same thread. Do not repeat the
first email. Add one new, relevant angle from the evidence (or a sharper one-line version of the fit), and
re-state the ask in one line. Subject: reuse the previous subject (it is threaded automatically)."""

_FINAL_DAY10 = """\
This is the FINAL nudge, sent 10 days after `previous_email`, in the same thread. Two to four sentences:
acknowledge they are busy, restate the fit in one line, and close the loop politely (e.g. ask whether
someone else owns hiring for this role). No guilt-tripping. Subject: reuse the previous subject."""

_RETRY = """\
Your previous draft (`previous_draft`) FAILED quality review. Fix every point in `critique`. Keep what was
good; change what was criticised. Do not introduce any new claims."""


def _instruction(ctx: ReadonlyContext) -> str:
    step = ctx.state.get("sequence_step", SequenceStep.INITIAL.value)
    mode = ctx.state.get("outreach_mode", "direct")
    parts = [_BASE_RULES]
    if step == SequenceStep.FOLLOWUP_DAY4.value:
        parts.append(_FOLLOWUP_DAY4)
    elif step == SequenceStep.FINAL_DAY10.value:
        parts.append(_FINAL_DAY10)
    elif mode == "referral":
        parts.append(_REFERRAL_INITIAL)
    else:
        parts.append(_INITIAL)
    if ctx.state.get("is_retry"):
        parts.append(_RETRY)
    return "\n\n".join(parts)


def build_outreach_writer_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="outreach_writer",
        description="Drafts concise engineer-to-engineer cold emails grounded in the evidence bank.",
        model=build_model(s.gemini_fast_model, s),
        instruction=_instruction,
        output_schema=EmailDraft,
        output_key=OUTPUT_KEY,
        include_contents="none",
        generate_content_config=gen_config(temperature=0.5, max_output_tokens=8192),
    )


def candidate_context(profile: CandidateProfile) -> dict[str, Any]:
    return {
        "first_name": profile.identity.first_name or None,
        "headline": profile.headline,
        "years_experience": profile.years_experience,
        "location": profile.location.get("current"),
        "open_to_remote": profile.location.get("open_to_remote"),
        "tone": profile.outreach_preferences.tone,
    }


def compose_signature(profile: CandidateProfile) -> str:
    ident = profile.identity
    lines = [ident.full_name or ident.first_name]
    lines += [u for u in (ident.linkedin_url, ident.github_url, ident.portfolio_url) if u]
    return "\n".join(line for line in lines if line)


def full_body(draft_body: str, profile: CandidateProfile) -> str:
    """Body as sent: the model's text plus the code-generated signature."""
    signature = compose_signature(profile)
    return f"{draft_body.rstrip()}\n\n{signature}" if signature else draft_body.rstrip()


def build_short_referral_dm(
    *,
    job_title: str,
    company: str,
    apply_url: str | None,
    profile: CandidateProfile,
    project_names: list[str] | None = None,
    contact_first_name: str | None = None,
    matched_stack: list[str] | None = None,
    project_claims: dict[str, str] | None = None,
) -> str:
    """Short, grounded referral DM (for LinkedIn/Slack/manual messaging when email isn't available).
    Led by your projects: each named with one verified result from your profile."""
    greeting = f"Hi {contact_first_name}," if contact_first_name else "Hi,"
    proj = ""
    if project_names:
        claims = project_claims or {}
        bits = [f"{n} ({claims[n].rstrip('.')})" if claims.get(n) else n for n in project_names[:2]]
        proj = f" I built {' and '.join(bits)}"
        if matched_stack:
            proj += f", working with {', '.join(matched_stack[:3])}"
        proj += "."
    elif matched_stack:
        proj = f" I work regularly with {', '.join(matched_stack[:3])}."
    link = f" ({apply_url})" if apply_url else ""
    name = profile.identity.first_name or profile.identity.full_name
    signoff = f"\n\nThanks,\n{name}" if name else "\n\nThanks!"
    background = f"{profile.headline}, {profile.years_experience} yrs"
    if proj:  # projects first: they are the pitch
        middle = f"{proj.strip()} That work lines up closely with this role ({background})."
    else:
        middle = f"It lines up closely with my background ({background})."
    return (
        f"{greeting} I saw the {job_title} opening at {company}{link}. {middle} "
        f"If you're open to it, I'd really appreciate a referral or a pointer to the right person on the team.{signoff}"
    )


class OutreachWriter:
    def __init__(self, settings: Settings | None = None, agent: LlmAgent | None = None) -> None:
        self.settings = settings or default_settings
        self.agent = agent or build_outreach_writer_agent(self.settings)

    def build_request(
        self,
        *,
        job: JobBrief,
        contact: dict[str, Any],
        projects: list[SelectedProject],
        profile: CandidateProfile,
        jd_problems: JDProblems | None = None,
        step: SequenceStep = SequenceStep.INITIAL,
        outreach_mode: str | None = None,
        previous_email: dict[str, Any] | None = None,
        critique: str | None = None,
        previous_draft: EmailDraft | None = None,
    ) -> WriterRequest:
        lo, hi = word_bounds(step, self.settings)
        mode = outreach_mode or job.outreach_mode
        return WriterRequest(
            sequence_step=step,
            outreach_mode="referral" if mode == "referral" else "direct",
            job=job.model_copy(update={"jd_text": job.jd_text[:6000]}),
            jd_problems=jd_problems,
            contact={
                "first_name": contact.get("first_name"),
                "role_title": contact.get("role_title"),
                "contact_type": contact.get("contact_type"),
            },
            projects=projects,
            candidate=candidate_context(profile),
            min_words=lo,
            max_words=hi,
            banned_phrases=profile.outreach_preferences.banned_phrases,
            previous_email=previous_email,
            critique=critique,
            previous_draft=previous_draft,
        )

    async def draft(self, request: WriterRequest) -> AgentRun[EmailDraft]:
        return await run_agent(
            self.agent,
            request,
            output_key=OUTPUT_KEY,
            output_model=EmailDraft,
            settings=self.settings,
            initial_state={
                "sequence_step": request.sequence_step.value,
                "outreach_mode": request.outreach_mode,
                "is_retry": bool(request.critique),
            },
        )


# `adk eval` / `adk web` entry point (see evals/). Built lazily so importing this module needs no API key.
def __getattr__(name: str) -> Any:
    if name == "root_agent":
        return build_outreach_writer_agent()
    raise AttributeError(name)
