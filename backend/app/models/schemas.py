"""Pydantic v2 schemas shared by services, agents and the API.

Discovery / enrichment contracts (Phase 2), agent I/O contracts (Phase 3). API request/response schemas
are added alongside the endpoints.

Schemas used as ADK `output_schema` (EmailDraft, ReviewerCritique, BoardDiscovery, ResearchSynthesis) avoid
numeric/length constraints: Gemini structured output supports only a subset of JSON Schema, so limits are
enforced in code (QA deterministic checks) rather than in the schema.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.entities import (
    ATSType,
    ContactSource,
    ContactType,
    JobSource,
    RemoteType,
    SequenceStep,
    VerificationStatus,
)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# --------------------------------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------------------------------


class YearsRequirement(_Frozen):
    min_years: int | None = None
    max_years: int | None = None
    # The sentence fragment the numbers came from, so the deterministic filter (and a human) can audit it.
    evidence: str | None = None
    # True when the binding requirement is phrased as "preferred"/"nice to have" rather than required.
    preferred_only: bool = False


class NormalizedJob(_Frozen):
    source: JobSource
    source_job_id: str | None
    source_url: str
    apply_url: str | None = None

    company_name: str
    company_domain: str | None = None
    # Stable company identity for dedup: the domain when known, otherwise "<ats>:<board token>".
    company_key: str
    ats_type: ATSType | None = None
    board_token: str | None = None

    title: str
    normalized_title: str
    location: str | None = None
    normalized_location: str
    remote_type: RemoteType = RemoteType.UNKNOWN
    department: str | None = None
    employment_type: str | None = None
    jd_text: str
    posted_at: datetime | None = None

    years: YearsRequirement = Field(default_factory=YearsRequirement)
    tech_stack: tuple[str, ...] = ()
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str | None = None
    salary_text: str | None = None

    dedup_hash: str


class BoardError(_Frozen):
    source: JobSource
    board: str
    error: str


class FetchReport(BaseModel):
    jobs: list[NormalizedJob] = Field(default_factory=list)
    errors: list[BoardError] = Field(default_factory=list)
    fetched_total: int = 0  # before the role filter and in-batch dedup
    filtered_out: int = 0
    too_old: int = 0  # posted more than MAX_JOB_AGE_DAYS ago
    duplicates_in_batch: int = 0
    skipped_sources: list[str] = Field(default_factory=list)  # throttled this run (quota-limited sources)
    rejected_samples: list[dict[str, str]] = Field(default_factory=list)  # sample of rejected jobs with exact reason


# --------------------------------------------------------------------------------------------------
# Enrichment
# --------------------------------------------------------------------------------------------------


class ContactCandidate(_Frozen):
    email: EmailStr
    full_name: str | None = None
    first_name: str | None = None
    role_title: str | None = None
    contact_type: ContactType
    source: ContactSource
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    source_confidence: float | None = Field(default=None, ge=0, le=1)
    linkedin_url: str | None = None
    rank_score: float = 0.0  # higher is better; see enrichment_service.rank_candidates


class ProviderError(_Frozen):
    provider: str
    error: str


class EnrichmentResult(BaseModel):
    domain: str
    domain_has_mx: bool | None = None
    best: ContactCandidate | None = None
    candidates: list[ContactCandidate] = Field(default_factory=list)
    errors: list[ProviderError] = Field(default_factory=list)


# --------------------------------------------------------------------------------------------------
# Candidate profile (data/candidate_profile.json)
# --------------------------------------------------------------------------------------------------


class Identity(BaseModel):
    full_name: str = ""
    first_name: str = ""
    email: str = ""
    phone: str = ""
    linkedin_url: str = ""
    github_url: str = ""
    portfolio_url: str = ""
    resume_url: str = ""


class EvidenceEntry(BaseModel):
    slug: str
    name: str
    summary: str
    tech_stack: list[str] = Field(default_factory=list)
    problem_domains: list[str] = Field(default_factory=list)
    verified_claims: list[str] = Field(default_factory=list)


class WorkEntry(BaseModel):
    """One job on the resume. `bullets` are things you did, in your own words: the source of truth for resume lines."""

    model_config = ConfigDict(extra="ignore")
    company: str
    title: str
    location: str = ""
    start: str = ""  # free text as on the resume: "Jan 2024", "2023"
    end: str = ""  # "" or "Present"
    bullets: list[str] = Field(default_factory=list)
    tech_stack: list[str] = Field(default_factory=list)


class EducationEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")
    school: str
    degree: str = ""
    field: str = ""
    start: str = ""
    end: str = ""
    score: str = ""  # "8.1 CGPA", "78%"


class OutreachPreferences(BaseModel):
    tone: str = ""
    max_projects_per_email: int = Field(default=2, ge=1, le=2)
    banned_phrases: list[str] = Field(default_factory=list)


class CandidateProfile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    identity: Identity = Field(default_factory=Identity)
    headline: str
    years_experience: int
    location: dict[str, Any] = Field(default_factory=dict)
    target_roles: list[str] = Field(default_factory=list)
    skills: dict[str, list[str]] = Field(default_factory=dict)
    evidence_bank: list[EvidenceEntry]
    outreach_preferences: OutreachPreferences = Field(default_factory=OutreachPreferences)
    # Resume sections (filled from an uploaded resume on the Profile page). Optional: outreach works without them.
    summary: str = ""
    experience: list[WorkEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)

    @property
    def all_skills(self) -> list[str]:
        return [s for group in self.skills.values() for s in group]

    @property
    def all_verified_claims(self) -> list[str]:
        return [c for e in self.evidence_bank for c in e.verified_claims]

    def evidence(self, slug: str) -> EvidenceEntry | None:
        return next((e for e in self.evidence_bank if e.slug == slug), None)


# --------------------------------------------------------------------------------------------------
# Pipeline (LangGraph state payloads)
# --------------------------------------------------------------------------------------------------


class JobBrief(BaseModel):
    """Everything the per-job pipeline needs about a job, loaded once from Postgres."""

    job_id: int
    company_id: int
    company: str
    company_domain: str | None = None
    employee_count: int | None = None
    title: str
    normalized_title: str
    location: str | None = None
    normalized_location: str = "unknown"
    remote_type: RemoteType = RemoteType.UNKNOWN
    min_years_required: int | None = None
    max_years_required: int | None = None
    years_preferred_only: bool = False
    tech_stack: list[str] = Field(default_factory=list)
    jd_text: str
    source_url: str
    apply_url: str | None = None
    outreach_mode: Literal["direct", "referral"] = "direct"
    force_draft: bool = False
    raw_title: str | None = None  # the headline as the page showed it, before clean_job_title
    domain_hints: list[str] = Field(default_factory=list)  # e.g. the LinkedIn company URL seen on the page
    hiring_team: list[dict[str, Any]] = Field(default_factory=list)  # people the job page named: name, title, profile_url


class JDProblems(BaseModel):
    """The engineering problems a JD describes (LangChain structured extraction)."""

    problems: list[str] = Field(
        default_factory=list,
        description="3-6 concrete technical problems or responsibilities the team needs solved, in plain words",
    )
    core_stack: list[str] = Field(default_factory=list, description="Technologies the role uses day to day")
    product_domain: str = Field(default="", description="Product or business domain, e.g. 'B2B payments'")


class SelectedProject(BaseModel):
    slug: str
    name: str
    summary: str
    tech_stack: list[str] = Field(default_factory=list)
    verified_claims: list[str] = Field(default_factory=list)
    relevance: float = Field(ge=0, le=1)
    semantic_score: float | None = None
    lexical_score: float = 0.0
    matched_on: list[str] = Field(default_factory=list)  # overlapping tech / domains, for the reviewer


class EmailDraft(BaseModel):
    """Outreach writer output. The signature is appended in code, never written by the model."""

    subject: str = Field(description="Plain subject line, at most 8 words, no clickbait, no emoji")
    body: str = Field(description="Email body only: greeting, 3-5 short sentences, a low-pressure ask. No signature.")
    evidence_slugs: list[str] = Field(
        default_factory=list, description="Slugs of the evidence-bank projects the email mentions"
    )
    personalization_hook: str = Field(
        default="", description="The specific detail from the JD the opening line responds to"
    )


class ReviewerCritique(BaseModel):
    """ADK reviewer output, fed back to the writer on retry."""

    summary: str = Field(description="One sentence: the main reason the draft failed")
    issues: list[str] = Field(default_factory=list, description="Specific problems, each quoting the offending text")
    rewrite_instructions: list[str] = Field(
        default_factory=list, description="Concrete, actionable instructions for the next draft"
    )
    unsupported_claims: list[str] = Field(
        default_factory=list, description="Claims in the draft that the evidence does not support, quoted"
    )


class DeterministicQA(BaseModel):
    word_count: int
    min_words: int
    max_words: int
    word_count_ok: bool
    banned_phrases: list[str] = Field(default_factory=list)
    spam_terms: list[str] = Field(default_factory=list)
    unsupported_numbers: list[str] = Field(default_factory=list)
    unknown_evidence_slugs: list[str] = Field(default_factory=list)
    too_many_projects: bool = False
    subject_issues: list[str] = Field(default_factory=list)

    @property
    def issues(self) -> list[str]:
        out: list[str] = []
        if not self.word_count_ok:
            out.append(f"body has {self.word_count} words; must be {self.min_words}-{self.max_words}")
        out += [f"banned phrase: '{p}'" for p in self.banned_phrases]
        out += [f"spam trigger: '{s}'" for s in self.spam_terms]
        out += [f"number not in the evidence bank: '{n}'" for n in self.unsupported_numbers]
        out += [f"unknown evidence slug: '{s}'" for s in self.unknown_evidence_slugs]
        if self.too_many_projects:
            out.append("mentions more than 2 projects")
        out += self.subject_issues
        return out

    @property
    def ok(self) -> bool:
        return not self.issues


class QAReport(BaseModel):
    attempt: int
    passed: bool
    # True when a rewrite could plausibly fix the failure (as opposed to Jev being unavailable).
    retryable: bool
    fulfillment_score: float | None = None
    language_score: float | None = None
    hallucination_risk: float | None = None  # 1 - p(no unsupported claims)
    spam_risk: float | None = None
    escalate: bool = False  # a Jev answer had confidence below JEV_CONFIDENCE_THRESHOLD
    deterministic: DeterministicQA
    critique: ReviewerCritique | None = None
    jev: dict[str, Any] | None = None
    jev_request_id: str | None = None
    jev_error: str | None = None
    reviewer_error: str | None = None

    @property
    def unsupported_claims(self) -> list[str]:
        claims = list(self.deterministic.unsupported_numbers)
        if self.critique:
            claims += self.critique.unsupported_claims
        return claims

    def critique_text(self) -> str:
        """Plain-text critique for the writer's next attempt."""
        lines = [f"- {i}" for i in self.deterministic.issues]
        if self.critique:
            lines.insert(0, f"Summary: {self.critique.summary}")
            lines += [f"- {i}" for i in self.critique.issues]
            lines += [f"- Fix: {r}" for r in self.critique.rewrite_instructions]
        for name, value, bad in (
            ("fulfillment", self.fulfillment_score, lambda v: v is not None and v < 0.8),
            ("language/tone", self.language_score, lambda v: v is not None and v < 0.8),
            ("hallucination risk", self.hallucination_risk, lambda v: v is not None and v > 0.2),
            ("spam risk", self.spam_risk, lambda v: v is not None and v > 0.2),
        ):
            if bad(value):
                lines.append(f"- {name} score {value:.2f} is outside the passing range")
        return "\n".join(lines) or "No specific issues recorded."


class WriterRequest(BaseModel):
    """Input to the outreach writer."""

    sequence_step: SequenceStep = SequenceStep.INITIAL
    outreach_mode: Literal["direct", "referral"] = "direct"
    job: JobBrief
    jd_problems: JDProblems | None = None
    contact: dict[str, Any]
    projects: list[SelectedProject]
    candidate: dict[str, Any]
    min_words: int
    max_words: int
    banned_phrases: list[str] = Field(default_factory=list)
    previous_email: dict[str, Any] | None = None  # follow-ups: the email being followed up
    critique: str | None = None  # retries: what QA rejected last time
    previous_draft: EmailDraft | None = None


# --------------------------------------------------------------------------------------------------
# Hunter board discovery and market research (ADK output schemas)
# --------------------------------------------------------------------------------------------------


class DiscoveredBoard(BaseModel):
    company: str
    ats: str = Field(description="greenhouse, lever, ashby or workable")
    board_token: str
    open_jobs: int
    config_entry: str = Field(description="Value to append to the matching *_BOARDS setting")


class BoardDiscovery(BaseModel):
    boards: list[DiscoveredBoard] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list, description="Companies with no public board found")


class TrendItem(BaseModel):
    name: str
    evidence: str = Field(description="Why this is trending, with numbers where the sources give them")
    relevance_to_candidate: str = Field(description="have / partial / missing, and what that means")


class SalaryBand(BaseModel):
    market: str = Field(description="e.g. 'Delhi NCR', 'India remote', 'Global remote'")
    role: str
    yoe_band: str
    range_text: str = Field(description="The band as the source states it, with currency and period")
    source_note: str = Field(description="Which source and how recent")


class Recommendation(BaseModel):
    area: str = Field(description="prompts, target_roles, skills, sequence, send_timing or evidence")
    action: str
    rationale: str
    priority: str = Field(description="high, medium or low")


class MarketIntelligence(BaseModel):
    summary: str
    trending_stacks: list[TrendItem] = Field(default_factory=list)
    ai_agent_skills: list[TrendItem] = Field(default_factory=list)
    salary_bands: list[SalaryBand] = Field(default_factory=list)
    skill_gaps: list[str] = Field(default_factory=list)
    recommendations: list[Recommendation] = Field(default_factory=list)


class PlatformAudit(BaseModel):
    summary: str
    data_sufficiency: str = Field(description="Whether sample sizes support conclusions, and which do not")
    findings: list[str] = Field(default_factory=list)
    recommendations: list[Recommendation] = Field(default_factory=list)


class ResearchSynthesis(BaseModel):
    market: MarketIntelligence
    platform: PlatformAudit
