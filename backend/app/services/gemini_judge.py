"""Free stand-in for TypeSafe Jev: answers Choice / Score / Noul questions with one LLM call.

Provider chain: Gemini, then Groq, then a local Ollama model (whichever are configured). The model that
answered is recorded in `model` (e.g. "groq:openai/gpt-oss-120b (llm-judge)") and so in jev_decision_logs.

`GeminiJudgeClient.system_one()` has the same shape as the TypeSafe SDK call and returns a real
`SystemOneResponse`, so JevService, the gates, decision logging and escalation work unchanged.

How the answers are produced: the model returns a probability for every option of every question (structured
JSON, temperature 0). From those:
  Choice  label = most likely option, confidence = its probability
  Score   score = expected rubric level, confidence = 1 - std / (levels - 1) / 2 (how peaked the distribution is)
  Noul    p(yes)

Caveat, stated plainly: these are the model's self-reported probabilities, which are less calibrated than
Jev's. That is why JevService applies JUDGE_CONFIDENCE_THRESHOLD (default 0.80, stricter than Jev's 0.70)
when this backend is active: more borderline decisions are routed to you instead of acted on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Mapping
from typing import Any

from google import genai
from google.genai import types
from typesafe_sdk import Choice, ChoiceAnswer, Noul, NoulAnswer, Score, ScoreAnswer, SystemOneResponse, Usage

from app.core.config import Settings, settings as default_settings
from app.services.llm_providers import (
    ProviderUnavailable,
    clean_json_text,
    fallback_llms,
    is_fallback_error,
    schema_instruction,
)

log = logging.getLogger(__name__)

_SYSTEM = """\
You are a careful, calibrated decision model. You receive a STATE (JSON) and QUESTIONS. For every question,
assign a probability to every listed option. Probabilities for one question must sum to 1.

Calibration rules:
- Judge only from the STATE. Do not assume facts that are not there.
- Reserve probabilities above 0.9 for cases the STATE makes clear.
- When evidence is mixed or missing, spread probability across the plausible options.
Return only the JSON object described by the schema."""


def _options(q: Choice | Score | Noul) -> list[str]:
    if isinstance(q, Choice):
        return list(q.criteria)
    if isinstance(q, Score):
        return [str(i) for i in range(len(q.criteria))]
    return ["true", "false"]


def _describe(name: str, q: Choice | Score | Noul) -> str:
    lines = [f"### {name}", q.instructions or ""]
    if isinstance(q, Choice):
        lines.append("Options (pick-one label -> when it applies):")
        lines += [f'- "{label}": {desc or ""}' for label, desc in q.criteria.items()]
    elif isinstance(q, Score):
        lines.append("Rubric levels, worst (0) to best:")
        lines += [f'- "{i}": {desc}' for i, desc in enumerate(q.criteria)]
    else:
        crit = q.criteria or {}
        lines.append("Options:")
        lines.append(f'- "true": {crit.get("true", "the statement is true")}')
        lines.append(f'- "false": {crit.get("false", "the statement is false")}')
    return "\n".join(line for line in lines if line)


def _schema(questions: Mapping[str, Choice | Score | Noul]) -> dict[str, Any]:
    props = {
        name: {
            "type": "object",
            "properties": {opt: {"type": "number"} for opt in _options(q)},
            "required": _options(q),
        }
        for name, q in questions.items()
    }
    return {"type": "object", "properties": props, "required": list(questions)}


def _normalise(raw: Mapping[str, Any], options: list[str]) -> dict[str, float]:
    values = {}
    for opt in options:
        try:
            v = float(raw.get(opt, 0.0))
        except (TypeError, ValueError):
            v = 0.0
        values[opt] = v if math.isfinite(v) and v > 0 else 0.0
    total = sum(values.values())
    if total <= 0:
        return {opt: 1.0 / len(options) for opt in options}  # no information: uniform -> low confidence
    return {opt: v / total for opt, v in values.items()}


def to_answer(q: Choice | Score | Noul, probs: dict[str, float]) -> ChoiceAnswer | ScoreAnswer | NoulAnswer:
    if isinstance(q, Choice):
        label = max(probs, key=probs.__getitem__)
        return ChoiceAnswer(choice=label, confidence=probs[label], probabilities=probs)
    if isinstance(q, Score):
        levels = {int(k): v for k, v in probs.items()}
        mean = sum(i * p for i, p in levels.items())
        std = math.sqrt(sum(p * (i - mean) ** 2 for i, p in levels.items()))
        top = max(len(levels) - 1, 1)
        confidence = max(0.0, min(1.0, 1.0 - std / (top / 2)))
        return ScoreAnswer(
            score=mean,
            confidence=confidence,
            legend=dict(enumerate(q.criteria)),
            probabilities=levels,
        )
    return NoulAnswer(noul=probs["true"])


class LlmJudgeClient:
    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self.settings = settings or default_settings
        self.model = self.settings.judge_model or self.settings.gemini_fast_model
        if client is None and self.settings.gemini_configured:
            key = self.settings.google_api_key
            client = genai.Client(
                api_key=key.get_secret_value() if key else None,
                vertexai=self.settings.google_genai_use_vertexai or None,
            )
        self._client = client  # None: no Gemini, start with the backups
        self._backups = fallback_llms(self.settings)

    async def _gemini(self, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], str, Any]:
        try:
            return await asyncio.wait_for(self._gemini_call(prompt, schema), timeout=self.settings.gemini_timeout_seconds)
        except TimeoutError as exc:
            raise ProviderUnavailable(f"gemini gave no answer within {self.settings.gemini_timeout_seconds:.0f}s", 504) from exc

    async def _gemini_call(self, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], str, Any]:
        response = await self._client.aio.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=_SYSTEM,
                temperature=0.0,
                response_mime_type="application/json",
                response_json_schema=schema,
                max_output_tokens=4096,
            ),
        )
        usage = response.usage_metadata
        return (
            json.loads(response.text or "{}"),
            getattr(response, "model_version", None) or self.model,
            (usage.prompt_token_count, usage.candidates_token_count) if usage else (None, None),
        )

    async def _backup(self, llm: Any, prompt: str, schema: dict[str, Any]) -> tuple[dict[str, Any], str, Any]:
        data = await llm.chat(
            {
                "model": llm.model,
                "messages": [
                    {"role": "system", "content": _SYSTEM + schema_instruction(schema)},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.0,
                "max_tokens": llm.min_output_tokens,
                "response_format": {"type": "json_object"},
                **({"reasoning_effort": llm.reasoning_effort} if llm.reasoning_effort else {}),
            }
        )
        text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "{}"
        usage = data.get("usage") or {}
        return (
            json.loads(clean_json_text(text)),
            f"{llm.provider}:{data.get('model') or llm.model}",
            (usage.get("prompt_tokens"), usage.get("completion_tokens")),
        )

    async def system_one(
        self, state: Any, questions: Mapping[str, Choice | Score | Noul], model: str | None = None
    ) -> SystemOneResponse:
        prompt = (
            "STATE:\n"
            + (state if isinstance(state, str) else json.dumps(state, indent=2, ensure_ascii=False, default=str))
            + "\n\nQUESTIONS:\n\n"
            + "\n\n".join(_describe(name, q) for name, q in questions.items())
        )
        schema = _schema(questions)
        attempts: list[Any] = ([None] if self._client is not None else []) + list(self._backups)
        if not attempts:
            raise RuntimeError("no LLM configured for the judge: set GOOGLE_API_KEY, GROQ_API_KEY or OLLAMA_MODEL")
        for i, llm in enumerate(attempts):
            last = i == len(attempts) - 1
            try:
                if llm is None:
                    data, answered_by, (tin, tout) = await self._gemini(prompt, schema)
                else:
                    data, answered_by, (tin, tout) = await self._backup(llm, prompt, schema)
                break
            except json.JSONDecodeError:
                if last:
                    raise
                log.warning("judge provider %s returned invalid JSON; trying the next one", getattr(llm, "provider", "gemini"))
            except Exception as exc:
                if last or not is_fallback_error(exc):
                    raise
                log.warning("judge provider %s failed (%s); trying the next one", getattr(llm, "provider", "gemini"), exc)
        answers = {
            name: to_answer(q, _normalise(data.get(name) or {}, _options(q))) for name, q in questions.items() if name in data
        }
        return SystemOneResponse(
            model=f"{answered_by} (llm-judge)",
            usage=Usage(input_tokens=tin, output_tokens=tout),
            answers=answers,
        )

    async def aclose(self) -> None:
        return None


GeminiJudgeClient = LlmJudgeClient  # older name
