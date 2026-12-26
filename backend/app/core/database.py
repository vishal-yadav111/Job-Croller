"""Async SQLAlchemy engine, session factory and schema bootstrap (PostgreSQL + pgvector)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, MetaData, func, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.config import settings

log = logging.getLogger(__name__)

# Deterministic constraint names, so future Alembic autogenerate diffs stay stable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


engine: AsyncEngine = create_async_engine(
    settings.database_url,
    echo=settings.db_echo,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_pre_ping=True,
    pool_recycle=1800,
)

SessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    engine, expire_on_commit=False, autoflush=False
)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, rolled back on error."""
    async with SessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Unit of work for workers and agents: commits on success, rolls back on error."""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Create the pgvector extension and all tables. Idempotent; safe to call at every startup.

    Adequate for a single-user deployment. Once the schema starts changing under real data,
    switch to Alembic migrations (alembic is already in requirements.txt).
    """
    from app.models import entities  # noqa: F401  (registers every model on Base.metadata)

    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)
        await _sync_enum_checks(conn)


async def _sync_enum_checks(conn: Any) -> None:
    """Enum columns are VARCHAR + CHECK constraints. create_all never alters an existing table, so when a
    value is added to an enum (a new job source, say) the old CHECK would reject it. Rebuild any CHECK whose
    allowed values no longer match the code. The values come from the code's own enums, never from input."""
    from sqlalchemy import Enum as SAEnum

    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            col_type = column.type
            if not isinstance(col_type, SAEnum) or col_type.native_enum or not col_type.create_constraint:
                continue
            name = f"ck_{table.name}_{col_type.name}"
            current = (
                await conn.execute(
                    text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n AND conrelid = CAST(:t AS regclass)"),
                    {"n": name, "t": table.name},
                )
            ).scalar_one_or_none()
            values = list(col_type.enums)
            if current is not None and all(f"'{v}'" in current for v in values):
                continue
            allowed = ", ".join("'" + v.replace("'", "''") + "'" for v in values)
            await conn.execute(text(f'ALTER TABLE "{table.name}" DROP CONSTRAINT IF EXISTS "{name}"'))
            await conn.execute(text(f'ALTER TABLE "{table.name}" ADD CONSTRAINT "{name}" CHECK ("{column.name}" IN ({allowed}))'))
            log.info("Updated allowed values for %s.%s", table.name, column.name)


async def check_db() -> bool:
    """Liveness probe for /health."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return True


async def dispose_db() -> None:
    await engine.dispose()
