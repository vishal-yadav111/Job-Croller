"""Typed, validated application settings loaded from the environment / .env.

Safety-critical limits (daily send cap, follow-up cadence, confidence thresholds) are validated here so
that a bad .env fails at startup instead of silently sending more email than intended.
"""

from __future__ import annotations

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


def _split_csv(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Runtime ---------------------------------------------------------------
    app_name: str = "JobPilot OS"
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    dry_run_mode: bool = True
    timezone: str = "Asia/Kolkata"
    cors_origins: CsvList = Field(default_factory=lambda: ["http://localhost:3000"])

    # --- Storage / queue -------------------------------------------------------
    database_url: str = "postgresql+asyncpg://jobpilot:jobpilot@localhost:5432/jobpilot"
    checkpoint_database_url: str = "postgresql://jobpilot:jobpilot@localhost:5432/jobpilot"
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_echo: bool = False
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # --- Gemini (ADK + LangChain) ---------------------------------------------
    google_api_key: SecretStr | None = None
    google_genai_use_vertexai: bool = False
    gemini_fast_model: str = "gemini-2.5-flash"
    gemini_pro_model: str = "gemini-2.5-pro"
    gemini_embedding_model: str = "gemini-embedding-001"
    # 768 keeps pgvector HNSW indexes possible (limit 2000 dims) and is supported by Gemini embeddings.
    embedding_dim: int = Field(default=768, ge=64, le=2000)

    # --- TypeSafe Jev ----------------------------------------------------------
    typesafe_api_key: SecretStr | None = None
    jev_model: str = "jev-latest"
    jev_confidence_threshold: float = Field(default=0.70, ge=0.5, le=0.99)
    jev_timeout_seconds: float = Field(default=15.0, gt=0, le=120)

    # --- QA loop ---------------------------------------------------------------
    qa_score_threshold: float = Field(default=0.80, ge=0.5, le=1.0)
    qa_max_retries: int = Field(default=2, ge=0, le=5)
    email_min_words: int = Field(default=80, ge=30)
    email_max_words: int = Field(default=120, le=200)

    # --- Deterministic tech-fit filter ----------------------------------------
    candidate_years_experience: int = Field(default=2, ge=0, le=40)
    max_required_years: int = Field(default=4, ge=1, le=40)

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

    # --- Discovery & enrichment -----------------------------------------------
    greenhouse_boards: CsvList = Field(default_factory=list)
    lever_boards: CsvList = Field(default_factory=list)
    ashby_boards: CsvList = Field(default_factory=list)
    workable_boards: CsvList = Field(default_factory=list)
    rss_feeds: CsvList = Field(default_factory=list)
    serpapi_api_key: SecretStr | None = None
    hunter_api_key: SecretStr | None = None
    apollo_api_key: SecretStr | None = None
    http_timeout_seconds: float = Field(default=20.0, gt=0, le=120)

    # --- Candidate -------------------------------------------------------------
    candidate_profile_path: Path = Path("./data/candidate_profile.json")

    @field_validator(
        "cors_origins",
        "gmail_scopes",
        "greenhouse_boards",
        "lever_boards",
        "ashby_boards",
        "workable_boards",
        "rss_feeds",
        mode="before",
    )
    @classmethod
    def _parse_csv(cls, value: object) -> object:
        return _split_csv(value)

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
        if self.max_required_years < self.candidate_years_experience:
            raise ValueError("MAX_REQUIRED_YEARS cannot be lower than CANDIDATE_YEARS_EXPERIENCE")
        if not self.database_url.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must use the postgresql+asyncpg:// driver")
        if self.checkpoint_database_url.startswith("postgresql+"):
            raise ValueError("CHECKPOINT_DATABASE_URL must be a plain postgresql:// URL (psycopg 3)")
        if self.app_env == "production" and not self.dry_run_mode:
            missing = [
                name
                for name, value in (
                    ("GMAIL_SENDER_EMAIL", self.gmail_sender_email),
                    ("GMAIL_PUBSUB_TOPIC", self.gmail_pubsub_topic),
                    ("PUBSUB_PUSH_AUDIENCE", self.pubsub_push_audience),
                )
                if not value
            ]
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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
