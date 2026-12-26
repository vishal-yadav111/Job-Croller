"""LinkedIn Outreach Assistant: who to contact for a job, and what to say. YOU send every message.

LinkedIn has no public messaging API and forbids automating its site, so this agent never touches LinkedIn.
It produces:
  - 2-3 target roles per job (engineering manager, an engineer on the team, a recruiter), each with a LinkedIn
    people-search link you open yourself to pick the right person;
  - a connection note (<= LINKEDIN_NOTE_MAX_CHARS, default 200 for free accounts), a message for after they
    accept, and one follow-up — written from your verified evidence only.

`{first_name}` in the drafts is replaced with the person's first name when you copy the text.
If the LLM chain is unavailable, deterministic templates are used so you are never blocked.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlencode

from google.adk.agents import LlmAgent
from pydantic import BaseModel, Field

from app.agents.adk_agents._runtime import AgentRunError, GeminiNotConfigured, gen_config, run_agent
from app.agents.adk_agents.qa_language_guard_agent import GLOBAL_BANNED, _numbers
from app.core.config import Settings, settings as default_settings
from app.models.schemas import CandidateProfile
from app.services.llm_providers import build_model

log = logging.getLogger(__name__)

OUTPUT_KEY = "linkedin_drafts"
PLACEHOLDER = "{first_name}"
MESSAGE_MAX = 600
FOLLOWUP_MAX = 350


class Target(BaseModel):
    role: str
    why: str
    keywords: str

    @property
    def search_url(self) -> str:
        return "https://www.linkedin.com/search/results/people/?" + urlencode(
            {"keywords": self.keywords, "origin": "GLOBAL_SEARCH_HEADER"}
        )


class DraftSet(BaseModel):
    target_role: str = Field(description="Copied exactly from the target")
    connection_note: str = Field(description="Starts with 'Hi {first_name},'. Hard limit: max_note_chars characters")
    message_after_accept: str = Field(description="Starts with 'Hi {first_name},'. 3-5 short sentences, max 600 chars")
    followup_message: str = Field(description="Short polite nudge, max 350 characters, no guilt-tripping")
    evidence_slugs: list[str] = Field(default_factory=list)


class LinkedInDrafts(BaseModel):
    drafts: list[DraftSet]


_AI = re.compile(r"\b(?:ai|ml|machine learning|genai|generative|llm|data scien)", re.I)
_FRONT = re.compile(r"front[- ]?end|react|ui engineer", re.I)
_BACK = re.compile(r"back[- ]?end|node|python|api|platform", re.I)


def pick_targets(title: str, company: str) -> list[Target]:
    """Who is most likely to help for this role. Deterministic and explainable."""
    if _AI.search(title):
        team, manager = "machine learning engineer", "AI engineering manager"
    elif _FRONT.search(title):
        team, manager = "frontend engineer", "engineering manager frontend"
    elif _BACK.search(title):
        team, manager = "backend engineer", "engineering manager"
    else:
        team, manager = "software engineer", "engineering manager"
    return [
        Target(role="Engineering Manager", why="Usually the hiring manager; can move your application forward.",
               keywords=f"{manager} {company}"),
        Target(role="Engineer on the team", why="Can tell you about the work and often refers good fits.",
               keywords=f"{team} {company}"),
        Target(role="Technical Recruiter", why="Owns the hiring pipeline; can check your application's status.",
               keywords=f"technical recruiter talent acquisition {company}"),
    ]


INSTRUCTION = """\
You write LinkedIn messages that the candidate will copy and send by hand to people at a company where they
applied (or are about to apply). For each target in `targets`, write three texts:

1. connection_note: must start with "Hi {first_name}," and be at most `max_note_chars` characters INCLUDING
   spaces. Mention the specific role and one concrete, relevant thing the candidate built. No ask for a job or referral
   in the note; just a reason to connect.
2. message_after_accept: starts with "Hi {first_name}," — 3 to 5 short sentences, max 600 characters. Thank
   them for connecting, say they applied for the role, map one or two projects to what the job needs (with the
   verified result), and ask one easy question tailored to the target (manager: whether their background fits
   what the team needs; engineer: what the team is working on / whether a referral is possible; recruiter:
   who is the right person / the status of the application).
3. followup_message: max 350 characters, sent ~4 days later if there is no reply. Polite, short, no guilt.

Rules:
- Keep the literal placeholder {first_name}; do not invent a name.
- Use ONLY facts from `candidate`. Never invent numbers, employers, titles or results.
- Plain, direct English, like one engineer to another. No "I hope this finds you well", no "passionate",
  no "cutting-edge", no flattery, no emojis, no hashtags.
- Do not paste the job description back. Do not attach links unless given.
"""


def build_linkedin_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="linkedin_outreach",
        description="Drafts LinkedIn connection notes and messages the candidate sends by hand.",
        model=build_model(s.gemini_fast_model, s),
        # A callable: ADK would otherwise treat the literal {first_name} placeholder as a session-state variable.
        instruction=lambda _ctx: INSTRUCTION,
        output_schema=LinkedInDrafts,
        output_key=OUTPUT_KEY,
        include_contents="none",
        generate_content_config=gen_config(temperature=0.5, max_output_tokens=8192),
    )


def fit_length(text: str, limit: int) -> str:
    """Trim to `limit` characters at a sentence end if possible, else at a word boundary."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    if end >= limit * 0.6:
        return cut[: end + 1]
    return cut.rsplit(" ", 1)[0].rstrip(",;:") + ("." if not cut.endswith(".") else "")


def _ensure_greeting(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^(hi|hello|hey)\s+[A-Z][\w-]*\s*,", f"Hi {PLACEHOLDER},", text, flags=re.I)
    return text if PLACEHOLDER in text else f"Hi {PLACEHOLDER}, {text[0].lower() + text[1:] if text else ''}"


def issues(text: str, *, allowed_numbers: set[str], banned: tuple[str, ...]) -> list[str]:
    out = []
    bad_numbers = sorted(_numbers(text) - allowed_numbers)
    if bad_numbers:
        out.append(f"numbers not in your profile: {', '.join(bad_numbers[:3])}")
    hits = [b for b in banned if b in text.lower()]
    if hits:
        out.append(f"reword: {', '.join(hits[:2])}")
    return out


def template_drafts(target: Target, *, title: str, company: str, profile: CandidateProfile, max_note: int) -> DraftSet:
    project = profile.evidence_bank[0] if profile.evidence_bank else None
    built = f"I built {project.name}" if project else f"I work as a {profile.headline}"
    claim = project.verified_claims[0] if project and project.verified_claims else None
    note = fit_length(f"Hi {PLACEHOLDER}, I'm applying for the {title} role at {company}. {built}. Would be glad to connect.", max_note)
    ask = {
        "Engineering Manager": "Would my background be useful for what your team is building?",
        "Engineer on the team": "What is the team focused on right now, and would you be open to referring me if it looks like a fit?",
        "Technical Recruiter": "Could you tell me who is hiring for this role, or where my application stands?",
    }.get(target.role, "Would you be open to a short chat?")
    message = fit_length(
        f"Hi {PLACEHOLDER}, thanks for connecting. I applied for the {title} role at {company}. {built}"
        + (f" ({claim})" if claim else "") + f". {ask}",
        MESSAGE_MAX,
    )
    followup = fit_length(
        f"Hi {PLACEHOLDER}, just following up on my note about the {title} role. Happy to share more about my work if useful. Thanks!",
        FOLLOWUP_MAX,
    )
    return DraftSet(target_role=target.role, connection_note=note, message_after_accept=message, followup_message=followup)


class LinkedInAssistant:
    def __init__(self, settings: Settings | None = None, agent: LlmAgent | None = None) -> None:
        self.settings = settings or default_settings
        self._agent = agent

    @property
    def agent(self) -> LlmAgent:
        if self._agent is None:
            self._agent = build_linkedin_agent(self.settings)
        return self._agent

    async def draft(self, *, job: dict[str, Any], profile: CandidateProfile) -> dict[str, Any]:
        """{targets: [{target, drafts, flags}], model_version}"""
        title, company = str(job.get("title") or "this"), str(job.get("company") or "your company")
        targets = pick_targets(title, company)
        max_note = self.settings.linkedin_note_max_chars
        model_version: str | None = None
        drafted: dict[str, DraftSet] = {}
        try:
            run = await run_agent(
                self.agent,
                {
                    "job": {"title": title, "company": company, "location": job.get("location"),
                            "description": str(job.get("description") or "")[:5000]},
                    "targets": [{"target_role": t.role, "why": t.why} for t in targets],
                    "max_note_chars": max_note,
                    "candidate": {
                        "headline": profile.headline,
                        "years_experience": profile.years_experience,
                        "skills": profile.skills,
                        "evidence": [
                            {"slug": e.slug, "name": e.name, "summary": e.summary, "verified_claims": e.verified_claims}
                            for e in profile.evidence_bank
                        ],
                    },
                },
                output_key=OUTPUT_KEY,
                output_model=LinkedInDrafts,
                settings=self.settings,
                timeout_s=90,
            )
            drafted = {d.target_role: d for d in run.output.drafts}
            model_version = run.model_version
        except Exception as exc:  # any model / provider failure -> grounded templates, never an error page
            log.warning("LinkedIn drafts fell back to templates: %s: %s", type(exc).__name__, exc)
            model_version = "template"

        allowed = _numbers(" ".join(profile.all_verified_claims)) | _numbers(str(job.get("description") or ""))
        allowed |= _numbers(title) | {str(profile.years_experience)}
        banned = (*GLOBAL_BANNED, *(b.lower() for b in profile.outreach_preferences.banned_phrases))
        out = []
        for t in targets:
            d = drafted.get(t.role)
            flags: list[str] = []
            if d is not None:
                d = d.model_copy(update={
                    "connection_note": fit_length(_ensure_greeting(d.connection_note), max_note),
                    "message_after_accept": fit_length(_ensure_greeting(d.message_after_accept), MESSAGE_MAX),
                    "followup_message": fit_length(_ensure_greeting(d.followup_message), FOLLOWUP_MAX),
                })
                for text in (d.connection_note, d.message_after_accept, d.followup_message):
                    flags += issues(text, allowed_numbers=allowed, banned=banned)
            if d is None or flags:
                # An ungrounded or off-tone draft is replaced, not shown.
                if flags:
                    log.info("LinkedIn draft for %s replaced by template: %s", t.role, flags)
                d = template_drafts(t, title=title, company=company, profile=profile, max_note=max_note)
            out.append({"target": t, "drafts": d})
        return {"targets": out, "model_version": model_version}
