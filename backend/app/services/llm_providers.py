"""LLM provider chain: Gemini -> Groq -> local Ollama.

Every ADK agent and the LLM judge get their model from `build_model()`. When Gemini fails with a quota,
outage, auth or "model not found" error, the same request goes to Groq, and then to a local model served
by Ollama. A provider is part of the chain only when it is configured (GOOGLE_API_KEY, GROQ_API_KEY,
OLLAMA_MODEL), so the chain can be any subset, in that order.

Groq and Ollama both speak the OpenAI chat-completions protocol, so one small adapter (`OpenAICompatLlm`)
serves both. It is an ADK `BaseLlm`, which lets ADK's own `FallbackModel` do the switching.

Structured output: Gemini enforces the agent's `output_schema` natively. For the OpenAI-compatible
providers the JSON schema is appended to the system prompt and JSON mode is switched on; ADK then
validates the reply against the same Pydantic model, so a malformed answer still fails loudly (and the
graph's retry policy retries it) instead of slipping through.

Tool-calling agents (board discovery with its probe tool, web research with google_search) stay on Gemini:
those tools are Gemini features. `build_model(..., tools=True)` therefore returns Gemini only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import warnings
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from google.adk.models import BaseLlm, Gemini, LlmRequest, LlmResponse
from google.adk.models._capabilities import LlmCapabilities
from google.genai import types
from pydantic import BaseModel

from app.core.config import Settings, settings as default_settings

log = logging.getLogger(__name__)

# FallbackModel is marked experimental in ADK 2.x (enabled by default); the notice would print on every agent
# build. Its behaviour is pinned by our tests, so the notice adds nothing.
warnings.filterwarnings("ignore", message=r".*FALLBACK_MODEL.*", category=UserWarning)

# Status codes that move a request on to the next provider. On top of ADK's defaults (429 and 5xx), a
# provider that rejects the key (400/401/403) or no longer serves the model (404) is skipped: the next
# provider can still answer, which beats failing the job.
FALLBACK_STATUS_CODES = frozenset({400, 401, 403, 404, 408, 409, 413, 422, 429, 500, 502, 503, 504, 529})

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


class ProviderUnavailable(RuntimeError):
    """The provider could not be reached or did not answer in time. Carries a status so it falls back."""

    def __init__(self, message: str, status_code: int = 503) -> None:
        super().__init__(message)
        self.status_code = status_code


def _schema_of(schema: Any) -> dict[str, Any] | None:
    if schema is None:
        return None
    if isinstance(schema, type) and issubclass(schema, BaseModel):
        return schema.model_json_schema()
    if isinstance(schema, dict):
        return schema
    if isinstance(schema, types.Schema):
        return schema.model_dump(mode="json", exclude_none=True)
    try:  # list[Model] and other TypeAdapter-able annotations
        from pydantic import TypeAdapter

        return TypeAdapter(schema).json_schema()
    except Exception:  # pragma: no cover - unknown schema type; the prompt still asks for JSON
        return None


def _text_of(value: Any) -> str:
    """System instructions arrive as str, Content, Part or a list of those."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, types.Part):
        return value.text or ""
    if isinstance(value, types.Content):
        return "".join(p.text or "" for p in value.parts or [] if not p.thought)
    if isinstance(value, list):
        return "\n".join(_text_of(v) for v in value)
    return str(value)


def clean_json_text(text: str) -> str:
    """Strip reasoning blocks and code fences some local models wrap around their JSON."""
    text = _THINK.sub("", text).strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    if not text.startswith(("{", "[")):
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            text = text[start : end + 1]
    return text


def schema_instruction(schema: dict[str, Any]) -> str:
    return (
        "\n\nOUTPUT FORMAT: reply with a single JSON object and nothing else (no prose, no code fences). "
        "It must validate against this JSON Schema; include every required field:\n"
        + json.dumps(schema, ensure_ascii=False)
    )


class OpenAICompatLlm(BaseLlm):
    """ADK model for any OpenAI-compatible chat-completions endpoint (Groq, Ollama, LM Studio, vLLM)."""

    model: str
    base_url: str
    api_key: str | None = None
    provider: str = "openai-compat"
    timeout_s: float = 90.0
    # Reasoning models (gpt-oss, qwen3) spend output tokens on thinking; give them headroom.
    min_output_tokens: int = 4096
    reasoning_effort: str | None = None

    @property
    def capabilities(self) -> LlmCapabilities:
        return LlmCapabilities(output_schema_and_tools=False)

    def _payload(self, llm_request: LlmRequest) -> dict[str, Any]:
        config = llm_request.config or types.GenerateContentConfig()
        system = _text_of(config.system_instruction)
        schema = _schema_of(config.response_schema) or (
            config.response_json_schema if isinstance(config.response_json_schema, dict) else None
        )
        wants_json = schema is not None or config.response_mime_type == "application/json"
        if schema is not None:
            system += schema_instruction(schema)
        elif wants_json:
            system += "\n\nReply with a single JSON object and nothing else."

        messages: list[dict[str, str]] = []
        if system.strip():
            messages.append({"role": "system", "content": system.strip()})
        for content in llm_request.contents or []:
            text = "".join(p.text or "" for p in content.parts or [] if p.text and not p.thought)
            if not text:
                continue
            role = "assistant" if content.role == "model" else "user"
            if messages and messages[-1]["role"] == role and role != "system":
                messages[-1]["content"] += "\n\n" + text
            else:
                messages.append({"role": role, "content": text})
        if not messages or messages[-1]["role"] != "user":
            messages.append({"role": "user", "content": "Continue."})

        payload: dict[str, Any] = {"model": self.model, "messages": messages, "stream": False}
        if config.temperature is not None:
            payload["temperature"] = config.temperature
        if config.top_p is not None:
            payload["top_p"] = config.top_p
        payload["max_tokens"] = max(config.max_output_tokens or 0, self.min_output_tokens)
        if wants_json:
            payload["response_format"] = {"type": "json_object"}
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        return payload

    async def chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = self.base_url.rstrip("/") + "/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_s, connect=10.0)) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderUnavailable(f"{self.provider} timed out after {self.timeout_s:.0f}s", 504) from exc
        except httpx.TransportError as exc:
            raise ProviderUnavailable(f"{self.provider} unreachable at {self.base_url}: {exc}") from exc
        if resp.status_code >= 400:
            # Keep the provider's reason (quota, bad key, unknown model) in the log, never the key.
            log.warning("%s returned %s: %s", self.provider, resp.status_code, resp.text[:300])
            resp.raise_for_status()
        return resp.json()

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        payload = self._payload(llm_request)
        wants_json = "response_format" in payload
        data = await self.chat(payload)
        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        if wants_json:
            text = clean_json_text(text)
        else:
            text = _THINK.sub("", text).strip()
        if not text:
            raise ProviderUnavailable(f"{self.provider} returned an empty answer", 502)
        usage = data.get("usage") or {}
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=text)]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=usage.get("prompt_tokens"),
                candidates_token_count=usage.get("completion_tokens"),
                total_token_count=usage.get("total_tokens"),
            ),
            model_version=f"{self.provider}:{data.get('model') or self.model}",
            finish_reason=types.FinishReason.MAX_TOKENS
            if choice.get("finish_reason") == "length"
            else types.FinishReason.STOP,
        )


class TimedGemini(Gemini):
    """Gemini with a deadline. Under heavy load Gemini sometimes accepts a request and never answers; a hang
    carries no status code, so FallbackModel would wait forever instead of moving on. This turns it into a 504."""

    timeout_s: float = 90.0

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        responses: list[LlmResponse] = []
        try:
            # Collected first, yielded after: a deadline must not stay armed while the caller holds a yield.
            async with asyncio.timeout(self.timeout_s):
                async for response in super().generate_content_async(llm_request, stream):
                    responses.append(response)
        except TimeoutError as exc:
            raise ProviderUnavailable(f"gemini gave no answer within {self.timeout_s:.0f}s", 504) from exc
        except httpx.TimeoutException as exc:
            raise ProviderUnavailable(f"gemini timed out: {exc}", 504) from exc
        for response in responses:
            yield response


def groq_llm(settings: Settings) -> OpenAICompatLlm | None:
    if settings.groq_api_key is None:
        return None
    return OpenAICompatLlm(
        model=settings.groq_model,
        base_url=settings.groq_base_url,
        api_key=settings.groq_api_key.get_secret_value(),
        provider="groq",
        timeout_s=settings.groq_timeout_seconds,
        reasoning_effort="low" if "gpt-oss" in settings.groq_model else None,
    )


def ollama_llm(settings: Settings) -> OpenAICompatLlm | None:
    if not settings.ollama_model:
        return None
    return OpenAICompatLlm(
        model=settings.ollama_model,
        base_url=settings.ollama_base_url,
        api_key="ollama",  # ignored by Ollama, required by some OpenAI-compatible servers
        provider="ollama",
        timeout_s=settings.ollama_timeout_seconds,
    )


def fallback_llms(settings: Settings) -> list[OpenAICompatLlm]:
    return [m for m in (groq_llm(settings), ollama_llm(settings)) if m is not None]


def build_model(
    gemini_model: str, settings: Settings | None = None, *, tools: bool = False, gemini_timeout_s: float | None = None
) -> str | BaseLlm:
    """The model for an ADK agent: `gemini_model` first, then Groq, then Ollama (whichever are configured).

    With `tools=True` the agent relies on Gemini tools, so only Gemini is returned. Never raises: with no
    provider configured it returns the Gemini name and `run_agent` reports what to set.
    `gemini_timeout_s` (default GEMINI_TIMEOUT_SECONDS): how long Gemini may take before a backup takes over.
    """
    s = settings or default_settings
    if tools:
        return gemini_model
    backups = fallback_llms(s)
    if not s.gemini_configured:
        if not backups:
            return gemini_model
        if len(backups) == 1:
            return backups[0]
        chain: list[str | BaseLlm] = list(backups)
    elif not backups:
        return gemini_model  # nothing to fall back to: the agent's own timeout applies
    else:
        chain = [TimedGemini(model=gemini_model, timeout_s=gemini_timeout_s or s.gemini_timeout_seconds), *backups]
    from google.adk.models import FallbackModel

    return FallbackModel(models=chain, retriable_status_codes=FALLBACK_STATUS_CODES)


def fallback_timeout_s(settings: Settings | None = None) -> float:
    """Extra time an agent run may need when the primary provider fails and the backups take over."""
    s = settings or default_settings
    backups = fallback_llms(s)
    if not s.gemini_configured and backups:
        backups = backups[1:]  # the first backup is the primary; the caller's own timeout covers it
    return sum(m.timeout_s for m in backups)


def is_fallback_error(exc: BaseException) -> bool:
    """Whether a provider error should hand the request to the next provider (used by the judge)."""
    code = getattr(exc, "status_code", None)
    if not isinstance(code, int):
        code = getattr(exc, "code", None)
    if not isinstance(code, int):
        code = getattr(getattr(exc, "response", None), "status_code", None)
    return isinstance(code, int) and code in FALLBACK_STATUS_CODES
