"""Shared runtime for the Google ADK agents.

Every agent in this package is a stateless function of its input: one fresh in-memory session per call,
the input passed as a single JSON user message, the result read back from session state (`output_key`).
Durable state lives in Postgres and in the LangGraph checkpointer, never in ADK sessions, so a worker
restart loses nothing.

Instructions are passed as callables. ADK only applies `{placeholder}` templating to plain-string
instructions, so prompts containing literal braces (JSON examples) stay intact.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from google.adk.agents import BaseAgent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, ValidationError

from app.core.config import Settings, settings as default_settings
from app.services.llm_providers import fallback_timeout_s

log = logging.getLogger(__name__)

M = TypeVar("M", bound=BaseModel)

APP_NAME = "jobpilot_os"
_USER_ID = "jobpilot"


class AgentRunError(RuntimeError):
    """The agent produced no usable structured output (model error, timeout or schema mismatch)."""


class GeminiNotConfigured(AgentRunError):
    """No LLM provider is configured (or the agent needs Gemini tools and Gemini is not configured)."""


def ensure_gemini_env(settings: Settings | None = None, *, require_gemini: bool = False) -> None:
    """ADK and google-genai read credentials from the environment; mirror the validated settings there.

    Raises GeminiNotConfigured when no provider of the Gemini -> Groq -> Ollama chain is configured, or,
    with `require_gemini`, when Gemini itself is missing (agents that use Gemini-only tools).
    """
    s = settings or default_settings
    if s.google_genai_use_vertexai:
        os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
        return
    if s.google_api_key is not None:
        # .env wins over a stale GOOGLE_API_KEY left in the Windows environment.
        os.environ["GOOGLE_API_KEY"] = s.google_api_key.get_secret_value()
        return
    if os.environ.get("GOOGLE_API_KEY"):
        return
    if require_gemini:
        raise GeminiNotConfigured("this agent uses Gemini tools: set GOOGLE_API_KEY in .env")
    if not s.llm_providers:
        raise GeminiNotConfigured("no LLM configured: set GOOGLE_API_KEY, GROQ_API_KEY or OLLAMA_MODEL in .env")


@dataclass(slots=True)
class AgentRun(Generic[M]):
    output: M
    model_version: str | None
    latency_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Web sources the model grounded on (google_search), as {"title": ..., "uri": ...}.
    sources: list[dict[str, str]] = field(default_factory=list)
    text: str | None = None  # final free-text answer, for agents without an output schema


def _to_message(payload: str | dict[str, Any] | BaseModel) -> types.Content:
    if isinstance(payload, BaseModel):
        text = payload.model_dump_json(indent=2)
    elif isinstance(payload, dict):
        text = json.dumps(payload, indent=2, ensure_ascii=False, default=str)
    else:
        text = payload
    return types.Content(role="user", parts=[types.Part(text=text)])


async def run_agent(
    agent: BaseAgent,
    payload: str | dict[str, Any] | BaseModel,
    *,
    output_key: str,
    output_model: type[M] | None = None,
    timeout_s: float = 120.0,
    settings: Settings | None = None,
    initial_state: dict[str, Any] | None = None,
    require_gemini: bool = False,
) -> AgentRun[Any]:
    """Run `agent` once on `payload` and return what it wrote to `state[output_key]`.

    With `output_model`, the value is validated into that Pydantic model (ADK already enforces the schema;
    this re-validation also covers sequential pipelines whose last agent wrote the key).
    """
    s = settings or default_settings
    ensure_gemini_env(s, require_gemini=require_gemini)
    if not require_gemini and s.gemini_configured and fallback_timeout_s(s):
        # Gemini may use its whole deadline before a backup takes over; the backups then need their own time.
        timeout_s = max(timeout_s, s.gemini_timeout_seconds) + fallback_timeout_s(s)
    elif not require_gemini:
        timeout_s += fallback_timeout_s(s)
    session_service = InMemorySessionService()
    runner = Runner(app_name=APP_NAME, agent=agent, session_service=session_service)
    session = await session_service.create_session(
        app_name=APP_NAME, user_id=_USER_ID, session_id=uuid.uuid4().hex, state=dict(initial_state or {})
    )

    model_version: str | None = None
    input_tokens = output_tokens = 0
    sources: dict[str, dict[str, str]] = {}
    final_text: list[str] = []
    errors: list[str] = []
    started = time.perf_counter()

    async def consume() -> None:
        nonlocal model_version, input_tokens, output_tokens
        async for event in runner.run_async(
            user_id=_USER_ID, session_id=session.id, new_message=_to_message(payload)
        ):
            if event.error_code:
                errors.append(f"{event.error_code}: {event.error_message}")
            model_version = getattr(event, "model_version", None) or model_version
            usage = event.usage_metadata
            if usage is not None:
                input_tokens += usage.prompt_token_count or 0
                output_tokens += usage.candidates_token_count or 0
            grounding = event.grounding_metadata
            if grounding is not None and grounding.grounding_chunks:
                for chunk in grounding.grounding_chunks:
                    if chunk.web and chunk.web.uri:
                        sources[chunk.web.uri] = {"title": chunk.web.title or "", "uri": chunk.web.uri}
            if event.is_final_response() and event.content and event.content.parts:
                final_text.extend(p.text for p in event.content.parts if p.text and not p.thought)

    try:
        await asyncio.wait_for(consume(), timeout=timeout_s)
    except TimeoutError as exc:
        raise AgentRunError(f"{agent.name} timed out after {timeout_s:.0f}s") from exc
    except ValidationError as exc:
        # ADK validates output_schema itself; truncated or malformed model JSON surfaces here. Wrapping it
        # makes it retryable by the graph's RetryPolicy instead of failing the job outright.
        raise AgentRunError(f"{agent.name} returned output that does not match its schema: {exc}") from exc
    finally:
        await runner.close()

    latency_ms = (time.perf_counter() - started) * 1000
    final = await session_service.get_session(app_name=APP_NAME, user_id=_USER_ID, session_id=session.id)
    raw = final.state.get(output_key) if final is not None else None
    if raw is None:
        detail = "; ".join(errors) or "no output written"
        raise AgentRunError(f"{agent.name} produced no `{output_key}`: {detail}")

    output: Any = raw
    if output_model is not None:
        try:
            output = output_model.model_validate_json(raw) if isinstance(raw, str) else output_model.model_validate(raw)
        except ValidationError as exc:
            raise AgentRunError(f"{agent.name} output failed validation: {exc}") from exc

    log.info(
        "ADK agent %s finished in %.0f ms (model=%s, tokens in/out=%s/%s)",
        agent.name,
        latency_ms,
        model_version,
        input_tokens,
        output_tokens,
    )
    return AgentRun(
        output=output,
        model_version=model_version,
        latency_ms=latency_ms,
        input_tokens=input_tokens or None,
        output_tokens=output_tokens or None,
        sources=list(sources.values()),
        text="".join(final_text) or None,
    )


def gen_config(temperature: float, max_output_tokens: int = 2048) -> types.GenerateContentConfig:
    return types.GenerateContentConfig(temperature=temperature, max_output_tokens=max_output_tokens)
