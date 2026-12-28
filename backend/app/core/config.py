"""Typed, validated application settings loaded from the environment / .env.

Safety-critical limits (daily send cap, follow-up cadence, confidence thresholds) are validated here so
that a bad .env fails at startup instead of silently sending more email than intended.
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Hard ceilings that no .env value can raise. Changing these is a code change, reviewed like one.
HARD_MAX_DAILY_SENDS = 25
FOLLOWUP_SCHEDULE_DAYS: tuple[int, ...] = (4, 10)  # initial email, then Day 4 follow-up, then Day 10 final nudge
MAX_EMAILS_PER_THREAD = 1 + len(FOLLOWUP_SCHEDULE_DAYS)

CsvList = Annotated[list[str], NoDecode]

# Repo root (backend/app/core/config.py -> parents[3]). .env and relative paths resolve from here, so every
# process (API, workers, scripts) finds the same files whatever folder it was started from.
PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


def _rewrite_query(url: str, rename: dict[str, str], drop: set[str]) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    query = [(rename.get(k, k), v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in drop]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _to_asyncpg_url(url: str) -> str:
    """postgres:// | postgresql:// | postgresql+psycopg:// -> postgresql+asyncpg://, sslmode -> ssl."""
    scheme, sep, rest = url.strip().partition("://")
    if not sep or scheme.split("+")[0] not in ("postgres", "postgresql"):
        return url
    # asyncpg takes `ssl=require` and has no channel_binding option (Neon adds both to its URLs).
    return _rewrite_query(f"postgresql+asyncpg://{rest}", {"sslmode": "ssl"}, {"channel_binding"})


def _to_psycopg_url(url: str) -> str:
    """Plain postgresql:// for psycopg 3 (LangGraph checkpointer), with `ssl` back to `sslmode`."""
    scheme, sep, rest = url.strip().partition("://")
    if not sep or scheme.split("+")[0] not in ("postgres", "postgresql"):
        return url
    return _rewrite_query(f"postgresql://{rest}", {"ssl": "sslmode"}, set())


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # `KEY=` (blank, as in a freshly copied .env.example) means "not set", not an empty secret.
        env_ignore_empty=True,
    )

    # --- Runtime ---------------------------------------------------------------
    app_name: str = "JobPilot OS"
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    dry_run_mode: bool = True
    timezone: str = "Asia/Kolkata"
    cors_origins: CsvList = Field(default_factory=lambda: ["http://localhost:3000"])
    # Bearer token for the REST API, WebSocket and Chrome extension. Required in production (the API can
    # approve emails). In development, unset = no auth (the API only listens on 127.0.0.1).
    api_token: SecretStr | None = None

    # --- Storage / queue -------------------------------------------------------
    # Paste any Postgres URL (e.g. Neon's "postgresql://...?sslmode=require"); it is normalised to the asyncpg
    # driver, and the psycopg URL for LangGraph's checkpointer is derived from it unless set explicitly.
    database_url: str = "postgresql+asyncpg://jobpilot:jobpilot@localhost:5432/jobpilot"
    # Written by `neon init` next to the pooled DATABASE_URL. Used instead of a pooled Neon URL (see below).
    database_url_unpooled: str | None = None
    checkpoint_database_url: str | None = None
    db_pool_size: int = Field(default=5, ge=1, le=100)  # per process; free Postgres plans cap connections
    db_max_overflow: int = Field(default=5, ge=0, le=100)
    db_echo: bool = False
    # One Redis URL is enough: Celery reuses it (free Redis plans offer a single database).
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str | None = None
    celery_result_backend: str | None = None

    # --- Gemini (ADK + LangChain) ---------------------------------------------
    google_api_key: SecretStr | None = None
    google_genai_use_vertexai: bool = False
    # gemini-2.5-* were shut down on 2026-12-01. gemini-3.8-flash is the current stable model on the free tier.
    # No Pro model is free: the "pro" slot (weekly research synthesis) defaults to flash too. On a paid key,
    # set GEMINI_PRO_MODEL to a Pro/Gemini 4 model.
    gemini_fast_model: str = "gemini-3.8-flash"
    gemini_pro_model: str = "gemini-3.8-flash"

    # --- LLM fallbacks: Gemini -> Groq -> local Ollama ---------------------------
    # Each provider is used only when configured. A provider that fails (quota, outage, retired model,
    # bad key) hands the same request to the next one; which provider answered is logged per call.
    # A Gemini call with no answer after this long is handed to the next provider (Gemini can hang under load).
    gemini_timeout_seconds: float = Field(default=60.0, gt=0, le=900)
    groq_api_key: SecretStr | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_timeout_seconds: float = Field(default=90.0, gt=0, le=600)
    ollama_model: str | None = None  # e.g. qwen3:8b after `ollama pull qwen3:8b`; empty = no local model
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_timeout_seconds: float = Field(default=300.0, gt=0, le=1800)  # CPU inference is slow
    gemini_embedding_model: str = "gemini-embedding-001"
    # 768 keeps pgvector HNSW indexes possible (limit 2000 dims) and is supported by Gemini embeddings.
    embedding_dim: int = Field(default=768, ge=64, le=2000)

    # --- Decision layer (TypeSafe Jev, or the free LLM judge) ------------------
    # auto: TypeSafe Jev when TYPESAFE_API_KEY is set, otherwise the LLM judge (Gemini -> Groq -> Ollama).
    # "gemini" is still accepted as an older name for "llm".
    jev_backend: Literal["auto", "typesafe", "llm", "gemini"] = "auto"
    # The LLM judge reports self-assessed probabilities, which are less calibrated than Jev's, so it uses
    # a stricter escalation threshold: more borderline decisions come to you.
    judge_model: str | None = None  # Gemini model for the judge; defaults to GEMINI_FAST_MODEL
    judge_confidence_threshold: float = Field(default=0.80, ge=0.5, le=0.99)
    typesafe_api_key: SecretStr | None = None
    jev_model: str = "jev-latest"
    jev_confidence_threshold: float = Field(default=0.70, ge=0.5, le=0.99)
    jev_timeout_seconds: float = Field(default=15.0, gt=0, le=120)

    # --- QA loop ---------------------------------------------------------------
    qa_score_threshold: float = Field(default=0.80, ge=0.5, le=1.0)
    qa_max_retries: int = Field(default=2, ge=0, le=5)
    email_min_words: int = Field(default=80, ge=30)
    email_max_words: int = Field(default=120, le=200)

    # --- Free-tier switches ----------------------------------------------------
    # rules: extract JD problems with regex (no Gemini call); llm: Gemini structured extraction.
    jd_extraction_mode: Literal["rules", "llm"] = "rules"
    # Google Search grounding is not on the Gemini free tier. Off: research uses the platform's own postings.
    research_web_search: bool = False
    # Paid contact lookups (Hunter/Apollo) run only for these fit tiers, to stretch free credits.
    enrichment_tiers: CsvList = Field(default_factory=lambda: ["TIER_1_MUST_APPLY"])

    # --- Scheduling & throughput (keeps Gemini free-tier usage bounded) -------
    hunt_interval_hours: int = Field(default=6, ge=1, le=24)
    # Jobs that pass the free deterministic filter and get a full pipeline run (Gemini calls), per day.
    max_pipelines_per_day: int = Field(default=20, ge=1, le=500)
    pipeline_batch_size: int = Field(default=5, ge=1, le=50)  # started per scheduler tick (every 20 min)
    pipeline_jobs_per_hour: int = Field(default=10, ge=1, le=600)  # Celery rate limit per worker
    research_weekday: int = Field(default=0, ge=0, le=6)  # 0 = Monday
    research_hour: int = Field(default=8, ge=0, le=23)

    # --- Search criteria (re-computed weekly; see `search_criteria()` in app/services/criteria.py) ----------
    # Experience: from CAREER_START_DATE when set (grows on its own as time passes), else the fixed number.
    candidate_years_experience: int = Field(default=2, ge=0, le=40)
    career_start_date: date | None = None  # YYYY-MM or YYYY-MM-DD of your first full-time role
    # Hunt one step above your level: 2 years of experience -> jobs asking for up to 3 years.
    experience_stretch_years: int = Field(default=1, ge=0, le=5)
    max_required_years: int | None = Field(default=None, ge=1, le=40)  # fixed override; empty = experience + stretch
    max_job_age_days: int = Field(default=7, ge=0, le=90)  # postings older than this are ignored (0 = no limit)
    # "Senior", "Sr." and "Lead" titles usually ask for 4-5+ years; skip them unless you turn this off.
    exclude_senior_titles: bool = True
    criteria_refresh_hour: int = Field(default=7, ge=0, le=23)  # weekly, on RESEARCH_WEEKDAY, before the report

    # --- Outbound guardrails ---------------------------------------------------
    daily_send_cap: int = Field(default=20, ge=1, le=HARD_MAX_DAILY_SENDS)
    send_jitter_min_seconds: int = Field(default=90, ge=30)
    send_jitter_max_seconds: int = Field(default=420, ge=60, le=3600)
    send_window_start_hour: int = Field(default=9, ge=0, le=23)
    send_window_end_hour: int = Field(default=18, ge=1, le=24)
    send_weekdays_only: bool = True

    # --- Gmail -----------------------------------------------------------------
    gmail_sender_email: str | None = None
    gmail_credentials_path: Path = Path("./secrets/credentials.json")
    gmail_token_path: Path = Path("./secrets/token.json")
    gmail_pubsub_topic: str | None = None
    pubsub_push_audience: str | None = None
    pubsub_push_service_account: str | None = None
    gmail_scopes: CsvList = Field(
        default_factory=lambda: [
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.modify",
        ]
    )
    # Gmail watches expire after 7 days; renew well before.
    gmail_watch_renew_days: int = Field(default=6, ge=1, le=6)
    # poll: check users.history.list every GMAIL_POLL_INTERVAL_SECONDS (free; no Pub/Sub, no public URL).
    # push: users.watch + Pub/Sub push to /webhooks/gmail (needs a GCP billing account and a public HTTPS URL).
    reply_detection_mode: Literal["poll", "push"] = "poll"
    gmail_poll_interval_seconds: int = Field(default=120, ge=30, le=900)

    # --- Discovery & enrichment -----------------------------------------------
    greenhouse_boards: CsvList = Field(default_factory=list)
    lever_boards: CsvList = Field(default_factory=list)
    ashby_boards: CsvList = Field(default_factory=list)
    workable_boards: CsvList = Field(default_factory=list)
    smartrecruiters_boards: CsvList = Field(default_factory=list)
    smartrecruiters_country: str = "in"  # only postings in this country (ISO code); empty = all countries
    recruitee_boards: CsvList = Field(default_factory=list)
    rss_feeds: CsvList = Field(default_factory=list)
    serpapi_api_key: SecretStr | None = None
    serpapi_interval_hours: int = Field(default=24, ge=1, le=168)  # Google Jobs searches use a monthly quota
    # More public job sources (no scraping: each is an official API or feed).
    remotive_categories: CsvList = Field(default_factory=lambda: ["software-dev"])  # empty = off
    hn_whos_hiring: bool = True  # Hacker News monthly "Ask HN: Who is hiring?" thread
    arbeitnow_enabled: bool = True  # Free public JSON API (remote & EU/global tech roles, no key)
    working_nomads_enabled: bool = True  # Free public JSON API (remote dev jobs, no key)
    jobicy_tags: CsvList = Field(default_factory=lambda: ["dev", "python", "ai"])  # Free public JSON API (no key)
    remoteok_enabled: bool = True  # Free public JSON API (remoteok.com/api, no key)
    himalayas_enabled: bool = True  # Free public JSON API (himalayas.app/jobs/api, no key)
    the_muse_enabled: bool = False  # themuse.com/api/public/jobs answers 404 since Dec 2026 (API retired); kept for if it returns
    hasjob_enabled: bool = True  # hasjob.co public feed: Indian tech startups (no key)
    python_jobs_enabled: bool = True  # python.org/jobs public feed (no key)
    hn_jobs_enabled: bool = True  # Hacker News job posts, mostly YC startups (official HN API, no key)
    # Jooble job search API (free key: jooble.org/api/about). Aggregates thousands of boards, strong in India.
    jooble_api_key: SecretStr | None = None
    jooble_location: str = "India"
    jooble_interval_hours: int = Field(default=12, ge=1, le=168)
    # JSearch on RapidAPI (free tier): Google-for-Jobs data from LinkedIn, Indeed, Glassdoor, company sites.
    jsearch_api_key: SecretStr | None = None
    jsearch_country: str = "in"
    jsearch_interval_hours: int = Field(default=24, ge=1, le=168)
    # LinkedIn outreach assistant: drafts only, you send. Free accounts allow ~200-character invitation notes.
    linkedin_note_max_chars: int = Field(default=200, ge=100, le=300)
    linkedin_followup_days: int = Field(default=4, ge=2, le=14)
    # LinkedIn assist: most messages / notes the extension will fill per day (you still press Send).
    linkedin_daily_limit: int = Field(default=5, ge=1, le=20)
    # AI scout: Claude Code / Codex (ChatGPT) / Gemini CLI search the web through the JobPilot connector (MCP).
    ai_scout_enabled: bool = True
    ai_scout_agents: CsvList = Field(default_factory=lambda: ["claude", "codex", "gemini"])  # each installed one runs
    ai_scout_hour: int = Field(default=8, ge=0, le=23)  # daily, local time
    ai_scout_timeout_minutes: int = Field(default=20, ge=3, le=90)
    ai_scout_max_new_jobs: int = Field(default=15, ge=1, le=50)  # per agent per run
    ai_scout_max_budget_usd: float = Field(default=3.0, gt=0, le=50)  # Claude Code stops a run at this cost
    claude_cli_path: str | None = None  # auto-detected (PATH, then the VS Code / Antigravity extension)
    codex_cli_path: str | None = None
    gemini_cli_path: str | None = None
    # Job-alert emails in your own Gmail (LinkedIn / Naukri / Wellfound / Indeed alerts) become jobs.
    job_alerts_enabled: bool = True
    job_alerts_lookback_days: int = Field(default=8, ge=1, le=30)
    job_alert_senders: CsvList = Field(
        default_factory=lambda: [
            "linkedin.com", "naukri.com", "wellfound.com", "angel.co", "indeed.com", "instahyre.com",
            "foundit.in", "glassdoor.com", "cutshort.io", "hirist.tech", "iimjobs.com",
        ]
    )
    adzuna_app_id: str | None = None  # free key at developer.adzuna.com; aggregates Indian job boards
    adzuna_app_key: SecretStr | None = None
    adzuna_country: str = "in"
    target_cities: CsvList = Field(
        default_factory=lambda: [
            "Delhi", "NCR", "Gurgaon", "Pune", "Mumbai", "Bengaluru", "Hyderabad", "Chennai", "Andhra Pradesh",
        ]
    )
    hunter_api_key: SecretStr | None = None
    apollo_api_key: SecretStr | None = None
    # GetProspect (getprospect.com, official API, free plan): people at a company + their work email.
    # People search is free; each revealed valid email costs 1 credit, so only the best few are revealed.
    getprospect_api_key: SecretStr | None = None
    getprospect_max_emails: int = Field(default=3, ge=0, le=10)
    # Find the company's website when a job didn't give it: guess name.com/.ai/... and check the homepage.
    domain_guessing: bool = True
    domain_lookup_hunter: bool = True  # last resort: Hunter domain search by company name (1 search credit)
    http_timeout_seconds: float = Field(default=20.0, gt=0, le=120)

    # --- Candidate -------------------------------------------------------------
    candidate_profile_path: Path = Path("./data/candidate_profile.json")
    # PDF the Chrome extension attaches to application forms (you still review and submit yourself).
    resume_path: Path = Path("./data/resume.pdf")

    @field_validator(
        "cors_origins",
        "gmail_scopes",
        "greenhouse_boards",
        "lever_boards",
        "ashby_boards",
        "workable_boards",
        "smartrecruiters_boards",
        "recruitee_boards",
        "rss_feeds",
        "job_alert_senders",
        "ai_scout_agents",
        "enrichment_tiers",
        "remotive_categories",
        "jobicy_tags",
        "target_cities",
        mode="before",
    )
    @classmethod
    def _parse_csv(cls, value: object) -> object:
        return _split_csv(value)

    @model_validator(mode="before")
    @classmethod
    def _prefer_direct_neon_url(cls, data: object) -> object:
        """Neon's pooled endpoint (PgBouncer, transaction mode) breaks the LangGraph checkpointer and schema
        setup, and this app's own pool is small, so it always connects directly. `neon init` writes both
        DATABASE_URL (pooled) and DATABASE_URL_UNPOOLED; a pooled URL without the unpooled one is converted by
        dropping `-pooler` from the host, which is Neon's naming for the direct endpoint."""
        if not isinstance(data, dict):
            return data
        url = data.get("database_url")
        if isinstance(url, str) and "-pooler." in url:
            direct = data.get("database_url_unpooled")
            data = {**data, "database_url": direct if isinstance(direct, str) and direct else url.replace("-pooler.", ".", 1)}
        return data

    @field_validator("database_url", mode="before")
    @classmethod
    def _asyncpg_url(cls, value: object) -> object:
        return _to_asyncpg_url(value) if isinstance(value, str) else value

    @field_validator("checkpoint_database_url", mode="before")
    @classmethod
    def _psycopg_url(cls, value: object) -> object:
        return _to_psycopg_url(value) if isinstance(value, str) and value else value

    @field_validator("candidate_profile_path", "resume_path", "gmail_credentials_path", "gmail_token_path", mode="after")
    @classmethod
    def _from_project_root(cls, value: Path) -> Path:
        return value if value.is_absolute() else (PROJECT_ROOT / value).resolve()

    @field_validator("career_start_date", mode="before")
    @classmethod
    def _year_month(cls, value: object) -> object:
        if isinstance(value, str) and len(value.strip()) == 7:  # "2024-06" -> first of that month
            return f"{value.strip()}-01"
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown TIMEZONE {value!r}; use an IANA name such as Asia/Kolkata") from exc
        return value

    @model_validator(mode="after")
    def _cross_field_checks(self) -> Settings:
        if self.send_jitter_min_seconds >= self.send_jitter_max_seconds:
            raise ValueError("SEND_JITTER_MIN_SECONDS must be lower than SEND_JITTER_MAX_SECONDS")
        if self.send_window_start_hour >= self.send_window_end_hour:
            raise ValueError("SEND_WINDOW_START_HOUR must be earlier than SEND_WINDOW_END_HOUR")
        if self.email_min_words >= self.email_max_words:
            raise ValueError("EMAIL_MIN_WORDS must be lower than EMAIL_MAX_WORDS")
        if self.max_required_years is not None and self.max_required_years < self.experience_years:
            raise ValueError("MAX_REQUIRED_YEARS cannot be lower than your years of experience")
        if self.career_start_date is not None and self.career_start_date > date.today():
            raise ValueError("CAREER_START_DATE is in the future")
        if not self.database_url.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL (postgresql://...)")
        self.checkpoint_database_url = self.checkpoint_database_url or _to_psycopg_url(self.database_url)
        self.celery_broker_url = self.celery_broker_url or self.redis_url
        self.celery_result_backend = self.celery_result_backend or self.redis_url
        if self.app_env == "production" and self.api_token is None:
            raise ValueError("API_TOKEN is required when APP_ENV=production")
        if self.app_env == "production" and not self.dry_run_mode:
            required = [("GMAIL_SENDER_EMAIL", self.gmail_sender_email)]
            if self.reply_detection_mode == "push":
                required += [
                    ("GMAIL_PUBSUB_TOPIC", self.gmail_pubsub_topic),
                    ("PUBSUB_PUSH_AUDIENCE", self.pubsub_push_audience),
                ]
            missing = [name for name, value in required if not value]
            if missing:
                # Sending without reply detection would break the reply kill-switch.
                raise ValueError(f"Live sending requires reply detection to be configured; missing: {missing}")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def followup_schedule_days(self) -> tuple[int, ...]:
        return FOLLOWUP_SCHEDULE_DAYS

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def experience_years(self) -> int:
        """Whole years of experience: from CAREER_START_DATE when set, else CANDIDATE_YEARS_EXPERIENCE."""
        if self.career_start_date is None:
            return self.candidate_years_experience
        today = date.today()
        start = self.career_start_date
        years = today.year - start.year - ((today.month, today.day) < (start.month, start.day))
        return max(0, years)

    @property
    def required_years_limit(self) -> int:
        """Jobs requiring more years than this are rejected before any model call."""
        return self.max_required_years or self.experience_years + self.experience_stretch_years

    @property
    def gemini_configured(self) -> bool:
        return self.google_api_key is not None or self.google_genai_use_vertexai

    @property
    def llm_providers(self) -> list[str]:
        """Configured LLM providers, in fallback order."""
        chain = []
        if self.gemini_configured:
            chain.append("gemini")
        if self.groq_api_key is not None:
            chain.append("groq")
        if self.ollama_model:
            chain.append("ollama")
        return chain

    @property
    def decision_backend(self) -> Literal["typesafe", "llm", "none"]:
        """Which decision layer answers Jev questions."""
        if self.jev_backend == "typesafe":
            return "typesafe" if self.typesafe_api_key else "none"
        llm_ok = bool(self.llm_providers)
        if self.jev_backend in ("llm", "gemini"):
            return "llm" if llm_ok else "none"
        if self.typesafe_api_key:
            return "typesafe"
        return "llm" if llm_ok else "none"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
