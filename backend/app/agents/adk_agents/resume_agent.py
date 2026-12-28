"""Resume agents.

ResumeReader:  uploaded resume text -> structured profile fields (you review before anything is saved).
ResumeTailor:  your profile + one job -> resume lines re-worded for that job, from your own facts only.
               Every AI line goes through resume_builder.apply_ai (no new numbers, no new tools); lines that
               fail are dropped and the original wording is kept.

Both fall back to the no-AI versions in resume_builder when the LLM chain is unavailable.
"""

from __future__ import annotations

import logging
from typing import Any

from google.adk.agents import LlmAgent
from pydantic import BaseModel, Field

from app.agents.adk_agents._runtime import AgentRunError, gen_config, run_agent
from app.core.config import Settings, settings as default_settings
from app.models.schemas import CandidateProfile, EducationEntry, WorkEntry
from app.services import resume_builder as rb
from app.services.llm_providers import build_model

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------------------------------
# Reader
# --------------------------------------------------------------------------------------------------


class SkillGroup(BaseModel):
    group: str = Field(description="Heading as on the resume, e.g. 'Languages', 'Frameworks', 'Databases'")
    items: list[str]


class ParsedProject(BaseModel):
    name: str
    summary: str = Field(default="", description="One sentence: what it is, copied or condensed from the resume")
    tech_stack: list[str] = Field(default_factory=list)
    highlights: list[str] = Field(default_factory=list, description="The resume's bullet points for this project, verbatim")
    url: str = ""


class ParsedResume(BaseModel):
    full_name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""
    headline: str = Field(default="", description="Their own headline/title line if the resume has one, else empty")
    summary: str = ""
    years_experience: float | None = Field(default=None, description="Only if the resume states it or dates make it exact")
    skills: list[SkillGroup] = Field(default_factory=list)
    experience: list[WorkEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    projects: list[ParsedProject] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)


READER_INSTRUCTION = """\
You turn the text of a resume into structured fields. The text was extracted from a PDF or Word file, so
columns may be interleaved and lines broken; reconstruct the structure carefully.

Rules:
- Copy facts exactly as written. Never invent, improve, summarise away, or add anything: no new numbers,
  employers, titles, dates, tools or results. If a field isn't on the resume, leave it empty.
- experience: one entry per job or internship, most recent first. `bullets` are that job's bullet points,
  verbatim (fix only broken line wraps). `tech_stack`: tools named in that job's bullets.
- projects: personal / academic / work projects listed under a projects section, with their bullets as
  `highlights` (verbatim) and the tools they name as `tech_stack`.
- skills: keep the resume's own grouping and headings.
- Dates as written ("Jan 2024", "2023"); `end` is "Present" for a current role.
- URLs: full linkedin.com/in/... and github.com/... links if present.
"""


def build_reader_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="resume_reader",
        description="Reads an uploaded resume into structured profile fields.",
        model=build_model(s.gemini_fast_model, s),
        instruction=lambda _ctx: READER_INSTRUCTION,
        output_schema=ParsedResume,
        output_key="parsed_resume",
        include_contents="none",
        generate_content_config=gen_config(temperature=0.0, max_output_tokens=8192),
    )


async def read_resume(text: str, settings: Settings | None = None) -> tuple[dict[str, Any], str, list[str]]:
    """Return (parsed fields, parsed_by "ai"|"rules", warnings)."""
    s = settings or default_settings
    warnings: list[str] = []
    try:
        run = await run_agent(build_reader_agent(s), {"resume_text": text[:30000]}, output_key="parsed_resume",
                              output_model=ParsedResume, timeout_s=150, settings=s)
        parsed = run.output.model_dump()
        parsed["skills"] = [g for g in parsed["skills"] if g["items"]]
        return parsed, "ai", warnings
    except (AgentRunError, Exception) as exc:  # noqa: BLE001 - any model failure falls back to rules
        log.warning("Resume reader fell back to rules: %s", exc)
        warnings.append("The AI reader was unavailable, so the resume was read with simple rules: check every section.")
        return rb.parse_resume_rules(text), "rules", warnings


# --------------------------------------------------------------------------------------------------
# Tailor
# --------------------------------------------------------------------------------------------------


class SectionBullets(BaseModel):
    ref: str = Field(description="Copied exactly from the item: 'project:<slug>' or 'job:<index>'")
    bullets: list[str]


class TailorOutput(BaseModel):
    summary: str = Field(description="2-3 sentences, max 60 words, only facts from the candidate data")
    skills_first: list[str] = Field(default_factory=list, description="Up to 10 skills copied exactly from `skills`, most relevant first")
    project_order: list[str] = Field(default_factory=list, description="Project slugs, most relevant first (max 4)")
    sections: list[SectionBullets] = Field(default_factory=list)


TAILOR_INSTRUCTION = """\
You tailor a candidate's resume to one job. You may select, re-order and re-word. You may NOT add facts.

For each item in `projects` and `experience`, write bullets for this job using ONLY that item's `facts`
and `tech_stack`:
- Start each bullet with a strong past-tense verb (Built, Designed, Cut, Shipped...). Max 28 words.
- Lead with what this job cares about; use the job's wording for a skill only when the item's facts or
  tech_stack already contain that skill.
- Never introduce a number, percentage, tool, employer, title, user count or result that is not in that
  item's facts. Never move a tool from one item to another. If facts are thin, write fewer bullets.
- Projects: 2-4 bullets each. Jobs: up to 5 bullets each.
- No clichés ("passionate", "results-driven", "team player", "cutting-edge", "proven track record").

summary: 2-3 plain sentences, max 60 words, built from the candidate's headline, years of experience and
the facts above. skills_first: the candidate's skills most relevant to this job, copied exactly.
project_order: the most relevant project slugs first. Return `ref` exactly as given.
"""


def build_tailor_agent(settings: Settings | None = None) -> LlmAgent:
    s = settings or default_settings
    return LlmAgent(
        name="resume_tailor",
        description="Re-words resume lines for one job from the candidate's own facts.",
        model=build_model(s.gemini_fast_model, s),
        instruction=lambda _ctx: TAILOR_INSTRUCTION,
        output_schema=TailorOutput,
        output_key="tailored",
        include_contents="none",
        generate_content_config=gen_config(temperature=0.3, max_output_tokens=6144),
    )


def tailor_payload(p: CandidateProfile, *, title: str, company: str, jd_text: str) -> dict[str, Any]:
    return {
        "job": {"title": title, "company": company, "description": jd_text[:7000]},
        "candidate": {"headline": p.headline, "years_experience": p.years_experience, "summary": p.summary},
        "skills": p.all_skills,
        "projects": [{"ref": f"project:{e.slug}", "slug": e.slug, "name": e.name, "facts": [e.summary, *e.verified_claims],
                      "tech_stack": e.tech_stack} for e in p.evidence_bank],
        "experience": [{"ref": f"job:{i}", "title": w.title, "company": w.company, "facts": w.bullets, "tech_stack": w.tech_stack}
                       for i, w in enumerate(p.experience)],
    }


async def tailor_resume(p: CandidateProfile, *, title: str, company: str, jd_text: str, use_ai: bool = True,
                        settings: Settings | None = None) -> tuple[dict[str, Any], str | None]:
    """Return (resume content, model_version). Rules version if AI is off or fails."""
    s = settings or default_settings
    rules = rb.tailor_rules(p, title=title, company=company, jd_text=jd_text)
    if not use_ai:
        return rules, None
    try:
        run = await run_agent(build_tailor_agent(s), tailor_payload(p, title=title, company=company, jd_text=jd_text),
                              output_key="tailored", output_model=TailorOutput, timeout_s=120, settings=s)
    except (AgentRunError, Exception) as exc:  # noqa: BLE001
        log.warning("Resume tailor fell back to rules: %s", exc)
        rules["changes"].append("AI was unavailable: re-ordered your own lines without re-wording")
        return rules, None
    return rb.apply_ai(p, rules, run.output), run.model_version
