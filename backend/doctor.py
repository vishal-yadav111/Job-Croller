"""Check your .env before starting:  backend\\.venv\\Scripts\\python backend\\doctor.py

Exit code 0 when everything required works; prints what to fix otherwise. start.bat runs it first.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

OK, WARN, FAIL = "  OK  ", "  !!  ", "  XX  "
failures = 0


def report(level: str, msg: str) -> None:
    global failures
    failures += level == FAIL
    print(f"{level}{msg}")


async def check_postgres(settings) -> None:  # type: ignore[no-untyped-def]
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    host = settings.database_url.split("@")[-1].split("/")[0]
    engine = create_async_engine(settings.database_url, pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as conn:
            version = (await conn.execute(text("SHOW server_version"))).scalar()
            vector = (await conn.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"))).scalar()
        report(OK, f"Postgres {version} at {host}")
        if vector:
            report(OK, "pgvector extension available")
        else:
            report(FAIL, "pgvector is not available on this Postgres. Use Neon or Supabase (both include it).")
    except Exception as exc:
        report(FAIL, f"Postgres connection failed ({host}): {type(exc).__name__}: {str(exc)[:200]}")
        report(WARN, "Check DATABASE_URL in .env (paste the full connection string, including ?sslmode=require).")
    finally:
        await engine.dispose()

    try:
        import psycopg

        async with await psycopg.AsyncConnection.connect(settings.checkpoint_database_url, connect_timeout=15) as conn:
            await conn.execute("SELECT 1")
        report(OK, "Pipeline checkpoint connection (psycopg) works")
    except Exception as exc:
        report(FAIL, f"Checkpoint connection failed: {type(exc).__name__}: {str(exc)[:200]}")


async def check_redis(settings) -> None:  # type: ignore[no-untyped-def]
    from redis.asyncio import Redis

    host = settings.redis_url.split("@")[-1]
    client = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=10)
    try:
        await client.ping()
        await client.eval("return 1", 0)  # the send guard uses a Lua script
        report(OK, f"Redis at {host} (Lua scripting works)")
    except Exception as exc:
        report(FAIL, f"Redis failed ({host}): {type(exc).__name__}: {str(exc)[:200]}")
        report(WARN, "Check REDIS_URL in .env, e.g. redis://default:PASSWORD@HOST:PORT")
    finally:
        await client.aclose()

    for name, url in (("CELERY_BROKER_URL", settings.celery_broker_url), ("CELERY_RESULT_BACKEND", settings.celery_result_backend)):
        if url == settings.redis_url:
            continue
        other = Redis.from_url(url, socket_connect_timeout=10)
        try:
            await other.ping()
            report(OK, f"{name} reachable")
        except Exception as exc:
            report(FAIL, f"{name} unreachable ({type(exc).__name__}). Delete that line from .env to reuse REDIS_URL.")
        finally:
            await other.aclose()


def _get_models(base_url: str, api_key: str | None) -> list[str]:
    import httpx

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    resp = httpx.get(base_url.rstrip("/") + "/models", headers=headers, timeout=10)
    resp.raise_for_status()
    return [m.get("id", "") for m in resp.json().get("data", [])]


def check_llms(settings) -> None:  # type: ignore[no-untyped-def]
    """The LLM chain: Gemini -> Groq -> Ollama. One working provider is enough to run."""
    if settings.gemini_configured:
        report(OK, f"Gemini configured ({settings.gemini_fast_model}); also used for embeddings and web research")
    else:
        report(WARN, "GOOGLE_API_KEY empty: no Gemini (board discovery and web research need it; evidence search falls back to keywords). Free key: https://aistudio.google.com/apikey")

    if settings.groq_api_key is not None:
        try:
            models = _get_models(settings.groq_base_url, settings.groq_api_key.get_secret_value())
            if settings.groq_model in models:
                report(OK, f"Groq reachable, model {settings.groq_model} available (step {settings.llm_providers.index('groq') + 1} of the LLM chain)")
            else:
                report(WARN, f"Groq key works but GROQ_MODEL={settings.groq_model} is not offered; pick one of: {', '.join(sorted(models)[:8])}")
        except Exception as exc:
            report(WARN, f"Groq check failed ({type(exc).__name__}: {str(exc)[:120]}). Check GROQ_API_KEY.")
    else:
        report(OK, "Groq not configured (optional fallback; free key at https://console.groq.com/keys)")

    if settings.ollama_model:
        try:
            models = _get_models(settings.ollama_base_url, None)
            if any(m == settings.ollama_model or m.split(":")[0] == settings.ollama_model for m in models):
                report(OK, f"Ollama running with {settings.ollama_model} (last-resort local model)")
            else:
                report(WARN, f"Ollama is running but {settings.ollama_model} is not pulled: run  ollama pull {settings.ollama_model}")
        except Exception:
            report(WARN, f"OLLAMA_MODEL is set but Ollama is not running at {settings.ollama_base_url}. Start the Ollama app (or run  ollama serve).")
    else:
        report(OK, "Local model not configured (optional; see SETUP.md, step 4b)")

    if not settings.llm_providers:
        report(WARN, "No LLM at all: jobs are hunted, but nothing is scored or drafted. Set GOOGLE_API_KEY or GROQ_API_KEY.")
    else:
        report(OK, "LLM chain: " + " -> ".join(settings.llm_providers))


def main() -> int:
    print("JobPilot OS - environment check\n")
    try:
        from app.core.config import PROJECT_ROOT, Settings

        settings = Settings()
    except Exception as exc:
        report(FAIL, f".env has an invalid value: {exc}")
        return 1

    env_file = PROJECT_ROOT / ".env"
    report(OK if env_file.exists() else FAIL, f".env {'found' if env_file.exists() else 'missing'} at {env_file}")

    from app.core.aio import run

    run(check_postgres(settings))
    run(check_redis(settings))

    check_llms(settings)
    report(OK if settings.decision_backend != "none" else WARN, f"Decision layer: {settings.decision_backend}")
    if settings.dry_run_mode:
        report(OK, "Dry run: approved emails become drafts, nothing is sent")
    else:
        report(WARN, "DRY_RUN_MODE=false: approved emails WILL be sent")

    try:
        import json

        profile = json.loads(settings.candidate_profile_path.read_text(encoding="utf-8"))
        if profile.get("identity", {}).get("full_name"):
            report(OK, f"Profile: {profile['identity']['full_name']}")
        else:
            report(WARN, f"Fill the identity block (name, email, links) in {settings.candidate_profile_path}")
    except Exception as exc:
        report(FAIL, f"Cannot read candidate profile: {exc}")

    if settings.gmail_token_path.exists() and settings.gmail_sender_email:
        report(OK, f"Gmail connected as {settings.gmail_sender_email}")
    else:
        report(WARN, "Gmail not connected (optional): run  backend\\.venv\\Scripts\\python scripts\\gmail_authorize.py  and set GMAIL_SENDER_EMAIL")

    boards = len(settings.greenhouse_boards + settings.lever_boards + settings.ashby_boards + settings.workable_boards)
    report(OK if boards or settings.rss_feeds else WARN, f"Job sources: {boards} ATS boards, {len(settings.rss_feeds)} RSS feeds")

    print()
    if failures:
        print(f"{failures} problem(s) must be fixed before starting.")
        return 1
    print("Ready to start.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
