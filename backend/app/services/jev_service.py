"""TypeSafe Jev (System One) decision layer.

Jev answers typed questions about a state in one parallel call, with calibrated probabilities:

    Choice  -> one label from a fixed set, plus per-label probabilities and a confidence
    Score   -> expected value over an ordered rubric (we normalise it to 0..1), plus a confidence
    Noul    -> probability that a yes/no statement is true

Rules this module enforces:
  * Every question asked produces exactly one `jev_decision_logs` row: result, confidence, the model we
    requested and the concrete model the API reports back, latency and token usage.
  * Confidence below `JEV_CONFIDENCE_THRESHOLD` marks the result `escalate=True`. Callers must route those
    to the Human Review Queue instead of acting on them.
  * Failure is never silent and never autonomous: a missing key, timeout or API error yields
    `result=None, confidence=0.0, escalate=True` (and is logged), so the graph keeps running and a human
    decides.

Backends: TypeSafe Jev (TYPESAFE_API_KEY), or the free LLM judge (Gemini -> Groq -> Ollama, app/services/gemini_judge.py) when no
TypeSafe key is set (JEV_BACKEND=auto). The judge uses JUDGE_CONFIDENCE_THRESHOLD (stricter by default).

Confidence for Noul: the API returns only p(yes). We use max(p, 1 - p): 0.5 means "no idea" and 1.0 means
"certain". With the default 0.70 threshold, 0.30 < p(yes) < 0.70 escalates.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeAlias, TypeVar

from typesafe_sdk import (
    AsyncTypeSafeClient,
    Choice,
    ChoiceAnswer,
    Noul,
    NoulAnswer,
    RetryPolicy,
    Score,
    ScoreAnswer,
    SystemOneResponse,
    TypeSafeError,
)

from app.core.config import Settings, settings as default_settings
from app.models.entities import JevDecisionLog, JevPrimitive

log = logging.getLogger(__name__)

T = TypeVar("T")

# --------------------------------------------------------------------------------------------------
# Question specs (framework-neutral, so gates don't import the SDK directly)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChoiceQ:
    """Pick exactly one label. Map each label to a description of when it applies (or None)."""

    labels: Mapping[str, str | None]
    instructions: str | None = None

    def __post_init__(self) -> None:
        if len(self.labels) < 2:
            raise ValueError("ChoiceQ needs at least two labels")
        if len(self.labels) > 255:
            raise ValueError("Jev supports at most 255 choice labels")


@dataclass(frozen=True, slots=True)
class ScoreQ:
    """Score against an ordered rubric: rubric[0] is the worst level, rubric[-1] the best."""

    rubric: Sequence[str]
    instructions: str | None = None

    def __post_init__(self) -> None:
        if not 2 <= len(self.rubric) <= 256:
            raise ValueError("ScoreQ rubric needs 2..256 levels")


@dataclass(frozen=True, slots=True)
class NoulQ:
    """A yes/no question or statement. `yes` / `no` optionally describe what counts as each outcome."""

    instructions: str
    yes: str | None = None
    no: str | None = None


JevQuestion: TypeAlias = ChoiceQ | ScoreQ | NoulQ


def _primitive_of(question: JevQuestion) -> JevPrimitive:
    if isinstance(question, ChoiceQ):
        return JevPrimitive.CHOICE
    if isinstance(question, ScoreQ):
        return JevPrimitive.SCORE
    return JevPrimitive.NOUL


def _to_sdk(question: JevQuestion) -> Choice | Score | Noul:
    if isinstance(question, ChoiceQ):
        return Choice(instructions=question.instructions, criteria=dict(question.labels))
    if isinstance(question, ScoreQ):
        return Score(instructions=question.instructions, criteria=list(question.rubric))
    criteria = {k: v for k, v in (("true", question.yes), ("false", question.no)) if v is not None}
    return Noul(instructions=question.instructions, criteria=criteria or None)


# --------------------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class JevResult(Generic[T]):
    """One answered question.

    result:     Choice -> label (str); Score -> normalised 0..1 (float); Noul -> bool (p(yes) >= 0.5).
    raw_score:  Score -> expected rubric level; Noul -> p(yes); Choice -> None.
    """

    question_name: str
    primitive: JevPrimitive
    result: T | None
    confidence: float
    model_version: str
    latency_ms: float
    escalate: bool
    request_id: uuid.UUID
    probabilities: dict[str, float] | None = None
    raw_score: float | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.result is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question_name,
            "primitive": self.primitive.value,
            "result": self.result,
            "confidence": round(self.confidence, 4),
            "model_version": self.model_version,
            "latency_ms": round(self.latency_ms, 1),
            "escalate": self.escalate,
            "probabilities": self.probabilities,
            "raw_score": self.raw_score,
            "error": self.error,
            "request_id": str(self.request_id),
        }


@dataclass(frozen=True, slots=True)
class JevBatch:
    """All answers from one System One call."""

    request_id: uuid.UUID
    gate_name: str
    model_version: str
    latency_ms: float
    results: dict[str, JevResult[Any]] = field(default_factory=dict)

    @property
    def escalate(self) -> bool:
        return any(r.escalate for r in self.results.values())

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results.values())

    def __getitem__(self, name: str) -> JevResult[Any]:
        return self.results[name]

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_id": str(self.request_id),
            "gate": self.gate_name,
            "model_version": self.model_version,
            "latency_ms": round(self.latency_ms, 1),
            "escalate": self.escalate,
            "results": {k: v.as_dict() for k, v in self.results.items()},
        }


DecisionLogSink = Callable[[list[JevDecisionLog]], Awaitable[None]]


async def _persist_logs(rows: list[JevDecisionLog]) -> None:
    from app.core.database import session_scope

    async with session_scope() as session:
        session.add_all(rows)


def _state_sha256(state: Any) -> str:
    encoded = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


# --------------------------------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------------------------------


class JevService:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        log_sink: DecisionLogSink | None = None,
        client_factory: Callable[[], AsyncTypeSafeClient] | None = None,
    ) -> None:
        self._settings = settings or default_settings
        self._log_sink = log_sink or _persist_logs
        self._client_factory = client_factory
        self._client: AsyncTypeSafeClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def backend(self) -> str:
        return self._settings.decision_backend

    @property
    def threshold(self) -> float:
        if self.backend == "llm":
            return self._settings.judge_confidence_threshold
        return self._settings.jev_confidence_threshold

    @property
    def requested_model(self) -> str:
        if self.backend == "llm":
            s = self._settings
            if s.gemini_configured:
                return s.judge_model or s.gemini_fast_model
            return s.groq_model if s.groq_api_key is not None else (s.ollama_model or "none")
        return self._settings.jev_model

    @property
    def configured(self) -> bool:
        return self._client_factory is not None or self.backend != "none"

    def _get_client(self) -> AsyncTypeSafeClient:
        # httpx connection pools are bound to the event loop that created them. Celery tasks run each job
        # in a fresh loop, so the client is recreated whenever the running loop changes.
        loop = asyncio.get_running_loop()
        if self._client is None or self._client_loop is not loop:
            if self._client_factory is not None:
                self._client = self._client_factory()
            elif self.backend == "llm":
                from app.services.gemini_judge import LlmJudgeClient

                self._client = LlmJudgeClient(self._settings)  # type: ignore[assignment]
            else:
                key = self._settings.typesafe_api_key
                assert key is not None  # guarded by `configured`
                self._client = AsyncTypeSafeClient(
                    api_key=key.get_secret_value(),
                    model=self._settings.jev_model,
                    timeout=self._settings.jev_timeout_seconds,
                    retry=RetryPolicy(max_retries=2),
                )
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._client_loop is asyncio.get_running_loop():
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    # --- public API ---------------------------------------------------------------------------------

    async def ask(
        self,
        gate_name: str,
        state: str | Mapping[str, Any] | Sequence[Any],
        questions: Mapping[str, JevQuestion],
        *,
        subject: tuple[str, int] | None = None,
        threshold: float | None = None,
    ) -> JevBatch:
        """Ask several questions about one state in a single call (Jev answers them in parallel)."""
        if not questions:
            raise ValueError("ask() needs at least one question")
        threshold = self.threshold if threshold is None else threshold
        request_id = uuid.uuid4()
        state_hash = _state_sha256(state)
        started = time.perf_counter()

        response: SystemOneResponse | None = None
        error: str | None = None
        if not self.configured:
            error = "No decision backend: set TYPESAFE_API_KEY or GOOGLE_API_KEY"
        else:
            try:
                response = await self._get_client().system_one(
                    state=state,  # type: ignore[arg-type]
                    questions={name: _to_sdk(q) for name, q in questions.items()},
                    model=self.requested_model,
                )
            except TypeSafeError as exc:
                error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:  # network stack / unexpected: still fail closed
                log.exception("Unexpected Jev failure in gate %s", gate_name)
                error = f"{type(exc).__name__}: {exc}"

        latency_ms = (time.perf_counter() - started) * 1000
        model_version = response.model if response is not None else "unavailable"

        results: dict[str, JevResult[Any]] = {}
        for name, question in questions.items():
            answer = response.answers.get(name) if response is not None else None
            results[name] = self._interpret(
                name, question, answer, error, threshold, model_version, latency_ms, request_id
            )

        batch = JevBatch(
            request_id=request_id,
            gate_name=gate_name,
            model_version=model_version,
            latency_ms=latency_ms,
            results=results,
        )
        await self._log_sink(
            [
                self._log_row(batch, r, questions[r.question_name], subject, threshold, state_hash, response)
                for r in results.values()
            ]
        )
        if batch.escalate:
            log.info(
                "Jev gate %s escalated (request %s): %s",
                gate_name,
                request_id,
                {k: (v.confidence, v.error) for k, v in results.items() if v.escalate},
            )
        return batch

    async def choice(
        self,
        gate_name: str,
        state: str | Mapping[str, Any],
        labels: Mapping[str, str | None],
        *,
        instructions: str | None = None,
        question_name: str = "choice",
        subject: tuple[str, int] | None = None,
        threshold: float | None = None,
    ) -> JevResult[str]:
        batch = await self.ask(
            gate_name, state, {question_name: ChoiceQ(labels, instructions)}, subject=subject, threshold=threshold
        )
        return batch[question_name]

    async def score(
        self,
        gate_name: str,
        state: str | Mapping[str, Any],
        rubric: Sequence[str],
        *,
        instructions: str | None = None,
        question_name: str = "score",
        subject: tuple[str, int] | None = None,
        threshold: float | None = None,
    ) -> JevResult[float]:
        batch = await self.ask(
            gate_name, state, {question_name: ScoreQ(rubric, instructions)}, subject=subject, threshold=threshold
        )
        return batch[question_name]

    async def noul(
        self,
        gate_name: str,
        state: str | Mapping[str, Any],
        instructions: str,
        *,
        yes: str | None = None,
        no: str | None = None,
        question_name: str = "noul",
        subject: tuple[str, int] | None = None,
        threshold: float | None = None,
    ) -> JevResult[bool]:
        batch = await self.ask(
            gate_name, state, {question_name: NoulQ(instructions, yes, no)}, subject=subject, threshold=threshold
        )
        return batch[question_name]

    # --- internals ----------------------------------------------------------------------------------

    @staticmethod
    def _interpret(
        name: str,
        question: JevQuestion,
        answer: object,
        error: str | None,
        threshold: float,
        model_version: str,
        latency_ms: float,
        request_id: uuid.UUID,
    ) -> JevResult[Any]:
        primitive = _primitive_of(question)
        common = {
            "question_name": name,
            "primitive": primitive,
            "model_version": model_version,
            "latency_ms": latency_ms,
            "request_id": request_id,
        }
        if error is None and answer is None:
            error = "API response did not include an answer for this question"
        if error is None and isinstance(question, ChoiceQ) and isinstance(answer, ChoiceAnswer):
            if answer.choice not in question.labels:
                error = f"API returned unknown label {answer.choice!r}"
            else:
                conf = float(answer.confidence)
                return JevResult(
                    result=answer.choice,
                    confidence=conf,
                    escalate=conf < threshold,
                    probabilities={k: float(v) for k, v in answer.probabilities.items()},
                    **common,
                )
        elif error is None and isinstance(question, ScoreQ) and isinstance(answer, ScoreAnswer):
            top = len(question.rubric) - 1
            normalised = min(max(float(answer.score) / top, 0.0), 1.0)
            conf = float(answer.confidence)
            return JevResult(
                result=normalised,
                confidence=conf,
                escalate=conf < threshold,
                probabilities={str(k): float(v) for k, v in answer.probabilities.items()},
                raw_score=float(answer.score),
                **common,
            )
        elif error is None and isinstance(question, NoulQ) and isinstance(answer, NoulAnswer):
            p_yes = float(answer.noul)
            conf = max(p_yes, 1.0 - p_yes)
            return JevResult(
                result=p_yes >= 0.5,
                confidence=conf,
                escalate=conf < threshold,
                probabilities={"yes": p_yes, "no": 1.0 - p_yes},
                raw_score=p_yes,
                **common,
            )
        elif error is None:
            error = f"Answer type {type(answer).__name__} does not match a {primitive.value} question"

        return JevResult(result=None, confidence=0.0, escalate=True, error=error, **common)

    def _log_row(
        self,
        batch: JevBatch,
        result: JevResult[Any],
        question: JevQuestion,
        subject: tuple[str, int] | None,
        threshold: float,
        state_hash: str,
        response: SystemOneResponse | None,
    ) -> JevDecisionLog:
        usage = response.usage if response is not None else None
        return JevDecisionLog(
            request_id=batch.request_id,
            gate_name=batch.gate_name,
            question_name=result.question_name,
            primitive=result.primitive,
            subject_type=subject[0] if subject else None,
            subject_id=subject[1] if subject else None,
            result={"value": result.result, "raw_score": result.raw_score},
            probabilities=result.probabilities,
            confidence=result.confidence,
            confidence_threshold=threshold,
            escalated=result.escalate,
            model_requested=self.requested_model,
            model_version=batch.model_version,
            latency_ms=batch.latency_ms,
            # Token usage is per request; record it once, on the first question of the batch.
            input_tokens=usage.input_tokens if usage and result.question_name == next(iter(batch.results)) else None,
            output_tokens=usage.output_tokens if usage and result.question_name == next(iter(batch.results)) else None,
            state_sha256=state_hash,
            error=result.error,
        )


_jev_service: JevService | None = None


def get_jev_service() -> JevService:
    global _jev_service
    if _jev_service is None:
        _jev_service = JevService()
    return _jev_service
