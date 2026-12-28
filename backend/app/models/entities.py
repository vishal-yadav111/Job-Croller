"""ORM entities for JobPilot OS.

Tables
------
companies, jobs, contacts            what was discovered and who to contact
evidence_items                       the candidate's evidence bank (RAG source of truth, with embeddings)
outreach                             one row per email in a sequence (initial / Day 4 / Day 10)
email_threads, email_messages        Gmail threads and their messages, including the reply kill-switch state
approval_requests                    the Human-in-the-Loop queue (approvals + low-confidence escalations)
qa_audits                            QA/language-guard verdicts per draft attempt
research_reports                     market-intelligence and platform-optimisation reports
jev_decision_logs                    one row per Jev question: result, confidence, pinned model, latency
gmail_sync_state                     users.watch expiry and the last processed historyId
system_flags                         global switches, e.g. the outbound kill-switch
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import settings
from app.core.database import Base, TimestampMixin

EMBEDDING_DIM = settings.embedding_dim


# --------------------------------------------------------------------------------------------------
# Enums. Stored as VARCHAR + CHECK (native_enum=False) so adding a value never needs an ALTER TYPE.
# --------------------------------------------------------------------------------------------------


class StrEnum(str, enum.Enum):
    def __str__(self) -> str:
        return self.value


def _enum_column(enum_cls: type[enum.Enum], length: int = 40) -> Enum:
    return Enum(
        enum_cls,
        native_enum=False,
        length=length,
        values_callable=lambda members: [m.value for m in members],
        validate_strings=True,
        create_constraint=True,
        name=f"{enum_cls.__name__.lower()}_enum",
    )


class ATSType(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKABLE = "workable"
    OTHER = "other"


class JobSource(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    WORKABLE = "workable"
    RSS = "rss"
    SERPAPI = "serpapi"
    REMOTIVE = "remotive"
    HACKER_NEWS = "hackernews"
    ARBEITNOW = "arbeitnow"
    WORKING_NOMADS = "workingnomads"
    JOBICY = "jobicy"
    REMOTEOK = "remoteok"
    HIMALAYAS = "himalayas"
    THE_MUSE = "themuse"
    SMARTRECRUITERS = "smartrecruiters"
    RECRUITEE = "recruitee"
    HASJOB = "hasjob"  # hasjob.co public Atom feed (Indian tech jobs)
    PYTHON_JOBS = "pythonjobs"  # python.org/jobs public RSS feed
    HN_JOBS = "hnjobs"  # Hacker News job posts (mostly YC startups), official HN API
    ADZUNA = "adzuna"
    JOOBLE = "jooble"
    JSEARCH = "jsearch"
    AI_SCOUT = "ai_scout"  # found by Claude / Codex / Gemini through the JobPilot connector, then verified
    EMAIL_ALERT = "email_alert"  # parsed from job-alert emails in your own inbox (LinkedIn, Naukri, Wellfound ...)
    TAVILY = "tavily"
    MANUAL = "manual"


class RemoteType(StrEnum):
    REMOTE = "remote"
    HYBRID = "hybrid"
    ONSITE = "onsite"
    UNKNOWN = "unknown"


class PipelineStatus(StrEnum):
    """Mirrors the LangGraph state `status` literal."""

    DISCOVERED = "discovered"
    REJECTED = "rejected"
    DRAFTED = "drafted"
    QA_FAILED = "qa_failed"
    AWAITING_APPROVAL = "awaiting_approval"
    SENT = "sent"
    FOLLOWUP_SCHEDULED = "followup_scheduled"
    REPLIED = "replied"
    CLOSED = "closed"


class FitTier(StrEnum):
    TIER_1_MUST_APPLY = "TIER_1_MUST_APPLY"
    TIER_2_BACKUP = "TIER_2_BACKUP"
    REJECT = "REJECT"


class ApplicationStatus(StrEnum):
    """A job application the HUMAN submits. JobPilot fills the form in their browser; it never clicks Submit."""

    READY = "ready"  # fit decided, waiting for the user to open it
    OPENED = "opened"  # the application page was opened from JobPilot
    FILLED = "filled"  # the extension filled the form; the user is reviewing it
    SUBMITTED = "submitted"  # the user clicked Submit themselves (or marked it applied)
    SKIPPED = "skipped"  # the user decided not to apply


class LinkedInTaskStatus(StrEnum):
    """A LinkedIn message YOU send by hand. JobPilot drafts and reminds; it never touches LinkedIn."""

    SUGGESTED = "suggested"  # drafted, not sent yet
    NOTE_SENT = "note_sent"  # you sent the connection request with the note
    CONNECTED = "connected"  # they accepted
    MESSAGED = "messaged"  # you sent the follow-up message
    REPLIED = "replied"
    SKIPPED = "skipped"


class ContactType(StrEnum):
    HIRING_MANAGER = "hiring_manager"
    ENGINEERING_LEAD = "engineering_lead"
    CTO = "cto"
    TECHNICAL_RECRUITER = "technical_recruiter"
    RECRUITER = "recruiter"
    PEER_ENGINEER = "peer_engineer"  # an engineer on the team: the person most likely to refer you
    GENERIC_INBOX = "generic_inbox"  # careers@ / jobs@: only used when no real person is found


class ContactSource(StrEnum):
    HUNTER = "hunter"
    APOLLO = "apollo"
    ATS_LISTING = "ats_listing"
    MANUAL = "manual"
    GETPROSPECT = "getprospect"


class VerificationStatus(StrEnum):
    VERIFIED = "verified"
    ACCEPT_ALL = "accept_all"
    UNVERIFIED = "unverified"
    INVALID = "invalid"


class SequenceStep(StrEnum):
    INITIAL = "initial"
    FOLLOWUP_DAY4 = "followup_day4"
    FINAL_DAY10 = "final_day10"


class OutreachStatus(StrEnum):
    DRAFT = "draft"
    QA_FAILED = "qa_failed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    SCHEDULED = "scheduled"
    SENT = "sent"
    DRY_RUN_DRAFTED = "dry_run_drafted"  # Gmail draft created, never sent (DRY_RUN_MODE)
    CANCELLED = "cancelled"  # e.g. by the reply kill-switch
    FAILED = "failed"


class ThreadStatus(StrEnum):
    ACTIVE = "active"
    REPLIED = "replied"
    CLOSED = "closed"


class MessageDirection(StrEnum):
    OUTBOUND = "outbound"
    INBOUND = "inbound"


class ReplyClassification(StrEnum):
    INTERVIEW_INVITE = "INTERVIEW_INVITE"
    TECHNICAL_ASSIGNMENT = "TECHNICAL_ASSIGNMENT"
    REQUEST_FOR_INFO = "REQUEST_FOR_INFO"
    REJECTION = "REJECTION"
    AUTO_REPLY_OOO = "AUTO_REPLY_OOO"
    OTHER = "OTHER"


class ApprovalKind(StrEnum):
    SEND_EMAIL = "send_email"  # mandatory HITL gate before any send
    SUBMIT_APPLICATION = "submit_application"  # extension autofill payload, human submits
    LOW_CONFIDENCE = "low_confidence"  # Jev confidence below threshold
    QA_EXHAUSTED = "qa_exhausted"  # writer retries used up


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    EDITED_AND_APPROVED = "edited_and_approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class QAReviewer(StrEnum):
    JEV = "jev"
    ADK = "adk"
    HUMAN = "human"


class ResearchReportType(StrEnum):
    MARKET_INTELLIGENCE = "market_intelligence"
    PLATFORM_OPTIMIZATION = "platform_optimization"


class JevPrimitive(StrEnum):
    CHOICE = "choice"
    SCORE = "score"
    NOUL = "noul"


# --------------------------------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------------------------------


class Company(TimestampMixin, Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    domain: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)
    careers_url: Mapped[str | None] = mapped_column(Text)
    ats_type: Mapped[ATSType | None] = mapped_column(_enum_column(ATSType))
    ats_board_token: Mapped[str | None] = mapped_column(String(255))
    hq_location: Mapped[str | None] = mapped_column(String(255))
    employee_count: Mapped[int | None] = mapped_column(Integer)
    industry: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))

    jobs: Mapped[list[Job]] = relationship(back_populates="company")
    contacts: Mapped[list[Contact]] = relationship(back_populates="company")

    __table_args__ = (UniqueConstraint("ats_type", "ats_board_token"),)


class Job(TimestampMixin, Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)

    source: Mapped[JobSource] = mapped_column(_enum_column(JobSource), nullable=False)
    source_job_id: Mapped[str | None] = mapped_column(String(255))
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    apply_url: Mapped[str | None] = mapped_column(Text)

    title: Mapped[str] = mapped_column(String(500), nullable=False)
    normalized_title: Mapped[str] = mapped_column(String(500), nullable=False)
    location: Mapped[str | None] = mapped_column(String(500))
    normalized_location: Mapped[str] = mapped_column(String(255), nullable=False, default="unknown")
    remote_type: Mapped[RemoteType] = mapped_column(
        _enum_column(RemoteType), default=RemoteType.UNKNOWN, server_default=RemoteType.UNKNOWN.value
    )
    department: Mapped[str | None] = mapped_column(String(255))
    jd_text: Mapped[str] = mapped_column(Text, nullable=False)
    jd_embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))

    # Extracted facts used by the deterministic filter.
    min_years_required: Mapped[int | None] = mapped_column(Integer)
    max_years_required: Mapped[int | None] = mapped_column(Integer)
    tech_stack: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    salary_min: Mapped[int | None] = mapped_column(Integer)
    salary_max: Mapped[int | None] = mapped_column(Integer)
    salary_currency: Mapped[str | None] = mapped_column(String(8))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # sha256(company_domain | normalized_title | normalized_location)
    dedup_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)

    # Pipeline.
    status: Mapped[PipelineStatus] = mapped_column(
        _enum_column(PipelineStatus),
        default=PipelineStatus.DISCOVERED,
        server_default=PipelineStatus.DISCOVERED.value,
        index=True,
    )
    deterministic_pass: Mapped[bool | None] = mapped_column(Boolean)
    deterministic_reject_reason: Mapped[str | None] = mapped_column(Text)
    fit_tier: Mapped[FitTier | None] = mapped_column(_enum_column(FitTier), index=True)
    fit_probability: Mapped[float | None] = mapped_column(Float)
    fit_rationale: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    langgraph_thread_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))

    company: Mapped[Company] = relationship(back_populates="jobs")
    outreach: Mapped[list[Outreach]] = relationship(back_populates="job")

    __table_args__ = (
        UniqueConstraint("source", "source_job_id"),
        Index("ix_jobs_status_fit_tier", "status", "fit_tier"),
        Index(
            "ix_jobs_jd_embedding_hnsw",
            "jd_embedding",
            postgresql_using="hnsw",
            postgresql_ops={"jd_embedding": "vector_cosine_ops"},
        ),
    )


class Contact(TimestampMixin, Base):
    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    full_name: Mapped[str | None] = mapped_column(String(255))
    first_name: Mapped[str | None] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    role_title: Mapped[str | None] = mapped_column(String(255))
    contact_type: Mapped[ContactType] = mapped_column(_enum_column(ContactType), nullable=False)
    source: Mapped[ContactSource] = mapped_column(_enum_column(ContactSource), nullable=False)
    verification_status: Mapped[VerificationStatus] = mapped_column(
        _enum_column(VerificationStatus),
        default=VerificationStatus.UNVERIFIED,
        server_default=VerificationStatus.UNVERIFIED.value,
    )
    source_confidence: Mapped[float | None] = mapped_column(Float)  # provider score normalised to 0..1
    linkedin_url: Mapped[str | None] = mapped_column(Text)
    # Set by an explicit opt-out, a bounce, or a REJECTION reply. Checked before every send.
    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    do_not_contact_reason: Mapped[str | None] = mapped_column(String(255))

    company: Mapped[Company] = relationship(back_populates="contacts")


# --------------------------------------------------------------------------------------------------
# Evidence bank (RAG)
# --------------------------------------------------------------------------------------------------


class EvidenceItem(TimestampMixin, Base):
    """A shipped project from candidate_profile.json. The only source of claims the writer may use."""

    __tablename__ = "evidence_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    tech_stack: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    # Each entry is a claim the QA gate will accept verbatim, e.g. "reduced SQL Server load by 70%".
    verified_claims: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    problem_domains: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # re-embed only when changed

    __table_args__ = (
        Index(
            "ix_evidence_items_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


# --------------------------------------------------------------------------------------------------
# Outreach and Gmail
# --------------------------------------------------------------------------------------------------


class Outreach(TimestampMixin, Base):
    __tablename__ = "outreach"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[int | None] = mapped_column(ForeignKey("email_threads.id", ondelete="SET NULL"), index=True)

    sequence_step: Mapped[SequenceStep] = mapped_column(_enum_column(SequenceStep), nullable=False)
    status: Mapped[OutreachStatus] = mapped_column(
        _enum_column(OutreachStatus),
        default=OutreachStatus.DRAFT,
        server_default=OutreachStatus.DRAFT.value,
        index=True,
    )
    sender_inbox: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str] = mapped_column(String(300), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    word_count: Mapped[int] = mapped_column(Integer, nullable=False)
    selected_evidence_slugs: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    writer_attempt: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False)

    gmail_draft_id: Mapped[str | None] = mapped_column(String(255))
    gmail_message_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    gmail_thread_id: Mapped[str | None] = mapped_column(String(255), index=True)

    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    celery_task_id: Mapped[str | None] = mapped_column(String(255))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    # Hour of day in the configured timezone at send time; feeds the platform-optimisation report.
    send_hour_local: Mapped[int | None] = mapped_column(Integer)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[str | None] = mapped_column(String(255))
    cancelled_reason: Mapped[str | None] = mapped_column(String(255))
    error: Mapped[str | None] = mapped_column(Text)

    job: Mapped[Job] = relationship(back_populates="outreach")
    contact: Mapped[Contact] = relationship()
    thread: Mapped[EmailThread | None] = relationship(back_populates="outreach")
    qa_audits: Mapped[list[QAAudit]] = relationship(back_populates="outreach", order_by="QAAudit.attempt")

    __table_args__ = (
        # One email per step per (job, contact): the sequence cannot exceed initial + Day 4 + Day 10.
        UniqueConstraint("job_id", "contact_id", "sequence_step"),
        # Daily-cap counting: sends per inbox per day.
        Index("ix_outreach_sender_inbox_sent_at", "sender_inbox", "sent_at"),
        CheckConstraint("word_count >= 0", name="word_count_non_negative"),
    )


class EmailThread(TimestampMixin, Base):
    __tablename__ = "email_threads"

    id: Mapped[int] = mapped_column(primary_key=True)
    gmail_thread_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"), index=True)
    status: Mapped[ThreadStatus] = mapped_column(
        _enum_column(ThreadStatus), default=ThreadStatus.ACTIVE, server_default=ThreadStatus.ACTIVE.value
    )
    reply_classification: Mapped[ReplyClassification | None] = mapped_column(_enum_column(ReplyClassification))
    reply_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set the moment a non-OOO reply lands; every pending follow-up for this thread is cancelled.
    kill_switch_triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_history_id: Mapped[int | None] = mapped_column(BigInteger)
    # Next sequence step and when it falls due, anchored to the actual send time of the previous email.
    # Cleared by the kill-switch and when the sequence is exhausted.
    next_followup_step: Mapped[SequenceStep | None] = mapped_column(_enum_column(SequenceStep))
    next_followup_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)

    outreach: Mapped[list[Outreach]] = relationship(back_populates="thread")
    messages: Mapped[list[EmailMessage]] = relationship(
        back_populates="thread", order_by="EmailMessage.internal_date"
    )


class EmailMessage(Base):
    __tablename__ = "email_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("email_threads.id", ondelete="CASCADE"), index=True)
    gmail_message_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    direction: Mapped[MessageDirection] = mapped_column(_enum_column(MessageDirection), nullable=False)
    from_address: Mapped[str | None] = mapped_column(String(320))
    to_address: Mapped[str | None] = mapped_column(String(320))
    subject: Mapped[str | None] = mapped_column(String(500))
    snippet: Mapped[str | None] = mapped_column(Text)
    body_text: Mapped[str | None] = mapped_column(Text)
    internal_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # RFC 822 Message-ID, used as In-Reply-To/References so follow-ups thread in the recipient's client.
    rfc822_message_id: Mapped[str | None] = mapped_column(String(998))
    classification: Mapped[ReplyClassification | None] = mapped_column(_enum_column(ReplyClassification))
    classification_confidence: Mapped[float | None] = mapped_column(Float)
    jev_request_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    thread: Mapped[EmailThread] = relationship(back_populates="messages")


class GmailSyncState(TimestampMixin, Base):
    """One row per watched inbox: users.watch expiry and the last historyId processed."""

    __tablename__ = "gmail_sync_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    email_address: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    history_id: Mapped[int | None] = mapped_column(BigInteger)
    watch_expiration: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_renewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------------------------------
# Human-in-the-loop, QA, research, decision logs
# --------------------------------------------------------------------------------------------------


class ApprovalRequest(TimestampMixin, Base):
    __tablename__ = "approval_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[ApprovalKind] = mapped_column(_enum_column(ApprovalKind), nullable=False)
    status: Mapped[ApprovalStatus] = mapped_column(
        _enum_column(ApprovalStatus),
        default=ApprovalStatus.PENDING,
        server_default=ApprovalStatus.PENDING.value,
        index=True,
    )
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    outreach_id: Mapped[int | None] = mapped_column(ForeignKey("outreach.id", ondelete="CASCADE"), index=True)
    # The LangGraph thread to resume with Command(resume=...) once a human decides.
    langgraph_thread_id: Mapped[str | None] = mapped_column(String(255), index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    # Snapshot shown in the queue: draft, Jev decisions, QA grades, contact, JD excerpt.
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    edited_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[str | None] = mapped_column(String(255))
    decision_note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        # At most one open approval per outreach row.
        Index(
            "uq_approval_requests_open_per_outreach",
            "outreach_id",
            unique=True,
            postgresql_where=text("status = 'pending' AND outreach_id IS NOT NULL"),
        ),
    )


class QAAudit(Base):
    __tablename__ = "qa_audits"

    id: Mapped[int] = mapped_column(primary_key=True)
    outreach_id: Mapped[int] = mapped_column(ForeignKey("outreach.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    reviewer: Mapped[QAReviewer] = mapped_column(_enum_column(QAReviewer), nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    fulfillment_score: Mapped[float | None] = mapped_column(Float)
    language_score: Mapped[float | None] = mapped_column(Float)
    # Probability that the draft contains a claim absent from the evidence bank (lower is better).
    hallucination_risk: Mapped[float | None] = mapped_column(Float)
    spam_risk: Mapped[float | None] = mapped_column(Float)
    word_count_ok: Mapped[bool | None] = mapped_column(Boolean)
    critique: Mapped[str | None] = mapped_column(Text)
    unsupported_claims: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    jev_request_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    outreach: Mapped[Outreach] = relationship(back_populates="qa_audits")

    __table_args__ = (
        UniqueConstraint("outreach_id", "attempt", "reviewer"),
        *(
            CheckConstraint(f"{col} IS NULL OR ({col} >= 0 AND {col} <= 1)", name=f"{col}_unit_range")
            for col in ("fulfillment_score", "language_score", "hallucination_risk", "spam_risk")
        ),
    )


class ResearchReport(Base):
    __tablename__ = "research_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    report_type: Mapped[ResearchReportType] = mapped_column(_enum_column(ResearchReportType), nullable=False)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    # Structured output: trending skills, salary bands, conversion breakdowns, etc.
    findings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    recommendations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    sources: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    model_version: Mapped[str] = mapped_column(String(120), nullable=False)
    triggered_by: Mapped[str] = mapped_column(String(40), default="schedule", server_default="schedule")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    __table_args__ = (CheckConstraint("period_end >= period_start", name="period_order"),)


class JevDecisionLog(Base):
    """One row per Jev question. Questions sent in the same API call share `request_id`."""

    __tablename__ = "jev_decision_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    gate_name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)  # e.g. "tech_fit"
    question_name: Mapped[str] = mapped_column(String(120), nullable=False)  # e.g. "priority_tier"
    primitive: Mapped[JevPrimitive] = mapped_column(_enum_column(JevPrimitive), nullable=False)

    # What the decision was about (polymorphic, no FK): ("job", 42), ("outreach", 7), ("email_message", 3)
    subject_type: Mapped[str | None] = mapped_column(String(40))
    subject_id: Mapped[int | None] = mapped_column(Integer)

    # Choice: label; Noul: bool at the 0.5 boundary; Score: expected score normalised to 0..1.
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    probabilities: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    confidence_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    escalated: Mapped[bool] = mapped_column(Boolean, nullable=False, index=True)

    model_requested: Mapped[str] = mapped_column(String(120), nullable=False)
    model_version: Mapped[str] = mapped_column(String(120), nullable=False)  # as reported by the API
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    state_sha256: Mapped[str] = mapped_column(String(64), nullable=False)  # hash of the state, not the PII
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    __table_args__ = (
        Index("ix_jev_decision_logs_subject", "subject_type", "subject_id"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_unit_range"),
    )


class Application(TimestampMixin, Base):
    """One manual application per job. Answers are drafts the user can edit in the form before submitting."""

    __tablename__ = "applications"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[ApplicationStatus] = mapped_column(
        _enum_column(ApplicationStatus),
        default=ApplicationStatus.READY,
        server_default=ApplicationStatus.READY.value,
        index=True,
    )
    page_url: Mapped[str | None] = mapped_column(Text)
    # [{question, answer, needs_user, reason}] as last drafted for this form
    answers: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    filled_fields: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    left_for_user: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    model_version: Mapped[str | None] = mapped_column(String(120))
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    filled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    skipped_reason: Mapped[str | None] = mapped_column(String(255))

    job: Mapped[Job] = relationship()


class LinkedInTask(TimestampMixin, Base):
    """One person to reach on LinkedIn for one job. Text is copied and sent by the user, never automated."""

    __tablename__ = "linkedin_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    target_role: Mapped[str] = mapped_column(String(120), nullable=False)  # "Engineering Manager", ...
    why: Mapped[str | None] = mapped_column(Text)
    search_url: Mapped[str] = mapped_column(Text, nullable=False)  # LinkedIn people-search link the user opens
    person_name: Mapped[str | None] = mapped_column(String(255))
    profile_url: Mapped[str | None] = mapped_column(Text)
    connection_note: Mapped[str] = mapped_column(Text, nullable=False)  # <= 300 characters
    message_after_accept: Mapped[str] = mapped_column(Text, nullable=False)
    followup_message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[LinkedInTaskStatus] = mapped_column(
        _enum_column(LinkedInTaskStatus),
        default=LinkedInTaskStatus.SUGGESTED,
        server_default=LinkedInTaskStatus.SUGGESTED.value,
        index=True,
    )
    note_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    messaged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    followup_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    remind_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    model_version: Mapped[str | None] = mapped_column(String(120))

    job: Mapped[Job] = relationship()

    __table_args__ = (UniqueConstraint("job_id", "target_role"),)


class ScoutRun(Base):
    """One AI-scout run: an AI assistant (Claude Code, Codex, Gemini CLI) searched the web through the JobPilot
    connector. It can only read, check fit, add jobs and draft; it cannot send or submit anything."""

    __tablename__ = "scout_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    agent: Mapped[str] = mapped_column(String(40), nullable=False)  # claude | codex | gemini | interactive
    trigger: Mapped[str] = mapped_column(String(40), nullable=False, default="schedule")  # schedule | manual | chat
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")  # running | ok | failed | skipped
    jobs_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    jobs_rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    summary: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SystemFlag(Base):
    """Global switches. `outbound_paused` = true stops every send and follow-up immediately."""

    __tablename__ = "system_flags"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


OUTBOUND_PAUSED_FLAG = "outbound_paused"


class PageCapture(Base):
    """Everything the browser extension read from one job page you opened and scanned (your click, one tab).
    Kept even if you never save the job, so nothing you looked at is lost."""

    __tablename__ = "page_captures"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    site: Mapped[str] = mapped_column(String(60), nullable=False, index=True)  # linkedin | naukri | greenhouse | other ...
    title_raw: Mapped[str | None] = mapped_column(String(500))
    title: Mapped[str | None] = mapped_column(String(500))  # after clean_job_title
    company_name: Mapped[str | None] = mapped_column(String(255), index=True)
    company_domain: Mapped[str | None] = mapped_column(String(255))
    location: Mapped[str | None] = mapped_column(String(500))
    jd_text: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)  # every extracted field
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), index=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class TailoredResume(Base):
    """A resume version made for one job: your profile's facts, re-ordered and re-worded for that job's description.
    `content` is the structured resume (rendered to HTML / PDF on request); every line traces back to the profile."""

    __tablename__ = "tailored_resumes"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    match_before: Mapped[float | None] = mapped_column(Float)  # keyword match of your base profile, 0-100
    match_after: Mapped[float | None] = mapped_column(Float)  # keyword match of this tailored version
    model_version: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
