"""Evidence-bank RAG: match a JD's actual technical problems to the candidate's 1-2 most relevant projects.

Pipeline (LangChain):
  1. JD problem extraction: ChatPromptTemplate -> ChatGoogleGenerativeAI.with_structured_output(JDProblems).
     JD_EXTRACTION_MODE=rules (default, free-tier friendly) or no Gemini key: a deterministic extractor.
  2. Retrieval: `EvidenceRetriever` (a LangChain BaseRetriever) runs a pgvector cosine search over
     `evidence_items.embedding` with a Gemini RETRIEVAL_QUERY embedding of the problems.
  3. Hybrid re-rank: 0.65 x semantic similarity + 0.35 x lexical overlap (tech stack + problem domains),
     so a project that literally uses the job's stack is not outranked by a vaguely similar one.
  4. Selection: always the best project; the second only when it is close (>= 80% of the best score).
     Never more than `max_projects_per_email` (<= 2).

The evidence bank in data/candidate_profile.json is the single source of truth. `sync_evidence_bank`
mirrors it into Postgres and re-embeds only entries whose content changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForRetrieverRun, CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict

from app.core.config import Settings, settings as default_settings
from app.models.schemas import CandidateProfile, EvidenceEntry, JDProblems, JobBrief, SelectedProject
from app.services.ats_connectors import extract_tech_stack

log = logging.getLogger(__name__)

SEMANTIC_WEIGHT = 0.65
LEXICAL_WEIGHT = 0.35
SECOND_PROJECT_RATIO = 0.80
MIN_SECOND_PROJECT_SCORE = 0.30

# --------------------------------------------------------------------------------------------------
# Candidate profile
# --------------------------------------------------------------------------------------------------

_profile_cache: dict[Path, tuple[float, CandidateProfile]] = {}


def load_profile(path: Path | None = None, settings: Settings | None = None) -> CandidateProfile:
    """Load and validate candidate_profile.json, re-reading it when the file changes."""
    s = settings or default_settings
    path = (path or s.candidate_profile_path).resolve()
    # The cache key includes the computed experience, so a new year is picked up without a file change.
    stamp = (path.stat().st_mtime, s.experience_years if s.career_start_date else None)
    cached = _profile_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    profile = CandidateProfile.model_validate(json.loads(path.read_text(encoding="utf-8")))
    if s.career_start_date is not None:
        # CAREER_START_DATE is the source of truth: emails and fit checks use the up-to-date number.
        profile = profile.model_copy(update={"years_experience": s.experience_years})
    _profile_cache[path] = (stamp, profile)
    return profile


def evidence_text(entry: EvidenceEntry) -> str:
    """The text that gets embedded for a project."""
    return (
        f"{entry.name}. {entry.summary}\n"
        f"Problem domains: {', '.join(entry.problem_domains)}\n"
        f"Tech: {', '.join(entry.tech_stack)}\n"
        f"Verified: {'; '.join(entry.verified_claims)}"
    )


def evidence_hash(entry: EvidenceEntry, model: str, dim: int) -> str:
    payload = json.dumps([entry.model_dump(), model, dim], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


# --------------------------------------------------------------------------------------------------
# Embeddings
# --------------------------------------------------------------------------------------------------


def gemini_configured(settings: Settings | None = None) -> bool:
    s = settings or default_settings
    return s.google_api_key is not None or s.google_genai_use_vertexai


def make_embeddings(settings: Settings | None = None) -> Any:
    from langchain_google_genai import GoogleGenerativeAIEmbeddings

    s = settings or default_settings
    kwargs: dict[str, Any] = {"model": s.gemini_embedding_model, "output_dimensionality": s.embedding_dim}
    if s.google_api_key is not None:
        kwargs["google_api_key"] = s.google_api_key
    if s.google_genai_use_vertexai:
        kwargs["vertexai"] = True
    return GoogleGenerativeAIEmbeddings(**kwargs)


async def sync_evidence_bank(settings: Settings | None = None, embeddings: Any | None = None) -> dict[str, int]:
    """Mirror the profile's evidence bank into `evidence_items`, embedding new or changed entries."""
    from sqlalchemy import delete, select

    from app.core.database import session_scope
    from app.models.entities import EvidenceItem

    s = settings or default_settings
    profile = load_profile(settings=s)
    emb = embeddings if embeddings is not None else (make_embeddings(s) if gemini_configured(s) else None)
    stats = {"inserted": 0, "updated": 0, "unchanged": 0, "deleted": 0, "embedded": 0}

    async with session_scope() as session:
        existing = {row.slug: row for row in (await session.execute(select(EvidenceItem))).scalars()}
        to_embed: list[tuple[EvidenceItem, EvidenceEntry]] = []
        for entry in profile.evidence_bank:
            digest = evidence_hash(entry, s.gemini_embedding_model, s.embedding_dim)
            row = existing.pop(entry.slug, None)
            if row is not None and row.content_hash == digest and row.embedding is not None:
                stats["unchanged"] += 1
                continue
            if row is None:
                row = EvidenceItem(slug=entry.slug)
                session.add(row)
                stats["inserted"] += 1
            else:
                stats["updated"] += 1
            row.name, row.summary = entry.name, entry.summary
            row.tech_stack, row.verified_claims = entry.tech_stack, entry.verified_claims
            row.problem_domains, row.content_hash = entry.problem_domains, digest
            row.embedding = None
            to_embed.append((row, entry))

        if to_embed and emb is not None:
            vectors = await emb.aembed_documents(
                [evidence_text(e) for _, e in to_embed],
                task_type="RETRIEVAL_DOCUMENT",
                titles=[e.name for _, e in to_embed],
                output_dimensionality=s.embedding_dim,
            )
            for (row, _), vector in zip(to_embed, vectors, strict=True):
                row.embedding = vector
            stats["embedded"] = len(vectors)

        if existing:  # slugs removed from the profile
            await session.execute(delete(EvidenceItem).where(EvidenceItem.slug.in_(list(existing))))
            stats["deleted"] = len(existing)
    log.info("Evidence bank synced: %s", stats)
    return stats


# --------------------------------------------------------------------------------------------------
# JD problem extraction
# --------------------------------------------------------------------------------------------------

JD_PROBLEMS_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You read job descriptions like a senior engineer. Extract the concrete engineering problems the "
            "team needs solved, the stack they use day to day, and the product domain. Ignore benefits, "
            "culture statements, EEO text and generic soft-skill requirements. Be specific and terse.",
        ),
        ("human", "Company: {company}\nRole: {title}\n\nJob description:\n{jd_text}"),
    ]
)

_RESPONSIBILITY_RX = re.compile(
    r"\b(?:you(?:'ll| will)|build|design|own|develop|implement|scale|ship|maintain|integrate|architect|optimi[sz]e)\b",
    re.I,
)


def extract_problems_deterministic(job: JobBrief) -> JDProblems:
    sentences = re.split(r"(?<=[.!?])\s+|\n+", job.jd_text)
    problems = [s.strip(" -•*\t")[:200] for s in sentences if _RESPONSIBILITY_RX.search(s) and len(s.split()) >= 5]
    return JDProblems(
        problems=problems[:6],
        core_stack=list(job.tech_stack or extract_tech_stack(job.jd_text)),
        product_domain="",
    )


class JDProblemExtractor:
    def __init__(self, settings: Settings | None = None, llm: Any | None = None) -> None:
        self.settings = settings or default_settings
        self._llm = llm

    def _chain(self) -> Any:
        if self._llm is None:
            from langchain_google_genai import ChatGoogleGenerativeAI

            self._llm = ChatGoogleGenerativeAI(
                model=self.settings.gemini_fast_model,
                temperature=0,
                max_retries=2,
                timeout=60,
                google_api_key=self.settings.google_api_key,
            )
        return JD_PROBLEMS_PROMPT | self._llm.with_structured_output(JDProblems)

    async def extract(self, job: JobBrief) -> JDProblems:
        if self._llm is None and (self.settings.jd_extraction_mode == "rules" or not gemini_configured(self.settings)):
            return extract_problems_deterministic(job)  # JD_EXTRACTION_MODE=rules saves one Gemini call per job
        try:
            result = await self._chain().ainvoke(
                {"company": job.company, "title": job.title, "jd_text": job.jd_text[:12000]}
            )
            problems = result if isinstance(result, JDProblems) else JDProblems.model_validate(result)
            if not problems.problems:
                return extract_problems_deterministic(job)
            return problems
        except Exception:
            log.warning("JD problem extraction failed for job %s; using deterministic fallback", job.job_id, exc_info=True)
            return extract_problems_deterministic(job)


# --------------------------------------------------------------------------------------------------
# Retriever
# --------------------------------------------------------------------------------------------------


class EvidenceRetriever(BaseRetriever):
    """pgvector cosine search over the evidence bank. Documents carry `slug` and `similarity` metadata."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    embeddings: Any
    k: int = 4
    settings: Any = None

    def _get_relevant_documents(self, query: str, *, run_manager: CallbackManagerForRetrieverRun) -> list[Document]:
        raise NotImplementedError("EvidenceRetriever is async-only; use ainvoke()")

    async def _aget_relevant_documents(
        self, query: str, *, run_manager: AsyncCallbackManagerForRetrieverRun
    ) -> list[Document]:
        from sqlalchemy import select

        from app.core.database import session_scope
        from app.models.entities import EvidenceItem

        s = self.settings or default_settings
        vector = await self.embeddings.aembed_query(
            query, task_type="RETRIEVAL_QUERY", output_dimensionality=s.embedding_dim
        )
        distance = EvidenceItem.embedding.cosine_distance(vector)
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(EvidenceItem, distance.label("distance"))
                    .where(EvidenceItem.embedding.is_not(None))
                    .order_by(distance)
                    .limit(self.k)
                )
            ).all()
        return [
            Document(
                page_content=f"{item.name}. {item.summary}",
                metadata={"slug": item.slug, "similarity": max(0.0, 1.0 - float(dist))},
            )
            for item, dist in rows
        ]


# --------------------------------------------------------------------------------------------------
# Hybrid scoring and selection
# --------------------------------------------------------------------------------------------------

# Profile tech names -> the canonical names ats_connectors.extract_tech_stack emits.
_TECH_ALIASES = {
    "gemini flash": "LLM",
    "multi-agent systems": "AI Agents",
    "pinecone": "Vector DB",
    "react.js": "React",
    "postgres": "PostgreSQL",
    "mongo": "MongoDB",
}


# Relational databases transfer: "optimise PostgreSQL queries" is evidenced by SQL Server tuning work.
_FAMILIES = {"postgresql": "sql", "mysql": "sql", "sql server": "sql"}


def _canon(tech: str) -> str:
    name = _TECH_ALIASES.get(tech.lower(), tech).lower()
    return _FAMILIES.get(name, name)


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z][a-z0-9+#.-]{2,}", text.lower()) if t not in _STOPWORDS}


_STOPWORDS = {
    "and", "the", "for", "with", "systems", "system", "platform", "engineering", "data", "real", "time",
    "based", "using", "over", "built", "high", "automation",
}


@dataclass(frozen=True, slots=True)
class _Scored:
    entry: EvidenceEntry
    lexical: float
    semantic: float | None
    matched_on: tuple[str, ...]

    @property
    def score(self) -> float:
        if self.semantic is None:
            return self.lexical
        return SEMANTIC_WEIGHT * self.semantic + LEXICAL_WEIGHT * self.lexical


def lexical_score(entry: EvidenceEntry, job_stack: Sequence[str], problems: JDProblems, jd_text: str) -> tuple[float, list[str]]:
    """Overlap of the project's stack and domains with the job. 0..1."""
    job_tech = {_canon(t) for t in job_stack} | {_canon(t) for t in problems.core_stack}
    proj_tech = {_canon(t) for t in entry.tech_stack} | {_canon(t) for t in extract_tech_stack(" ".join(entry.tech_stack))}
    tech_hits = sorted(job_tech & proj_tech)
    tech_part = len(tech_hits) / max(1, min(len(proj_tech), 5))

    problem_tokens = _tokens(" ".join(problems.problems) + " " + problems.product_domain + " " + jd_text[:4000])
    domain_hits = [d for d in entry.problem_domains if _tokens(d) and _tokens(d) <= problem_tokens]
    partial_hits = [d for d in entry.problem_domains if d not in domain_hits and _tokens(d) & problem_tokens]
    domain_part = (len(domain_hits) + 0.4 * len(partial_hits)) / max(1, len(entry.problem_domains))

    score = min(1.0, 0.6 * tech_part + 0.4 * domain_part)
    return score, [*tech_hits, *domain_hits, *partial_hits]


def choose_projects(scored: list[_Scored], max_projects: int, *, prefer_two: bool = False) -> list[_Scored]:
    """The best project, plus a second one if it is close enough. `prefer_two` (referral requests, where your
    projects are the whole pitch) takes the runner-up whenever it matches the job at all."""
    ranked = sorted(scored, key=lambda s: s.score, reverse=True)
    if not ranked:
        return []
    chosen = [ranked[0]]
    if max_projects >= 2 and len(ranked) > 1:
        second = ranked[1]
        close = second.score >= MIN_SECOND_PROJECT_SCORE and second.score >= SECOND_PROJECT_RATIO * ranked[0].score
        if close or (prefer_two and second.score > 0):
            chosen.append(second)
    return chosen


class EvidenceRAG:
    """Selects the 1-2 projects an outreach email should mention for a job."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        extractor: JDProblemExtractor | None = None,
        retriever: BaseRetriever | None = None,
        profile_loader: Any = None,
    ) -> None:
        self.settings = settings or default_settings
        self.extractor = extractor or JDProblemExtractor(self.settings)
        self._retriever = retriever
        self._profile_loader = profile_loader or (lambda: load_profile(settings=self.settings))

    def _get_retriever(self) -> BaseRetriever | None:
        if self._retriever is None and gemini_configured(self.settings):
            self._retriever = EvidenceRetriever(embeddings=make_embeddings(self.settings), settings=self.settings)
        return self._retriever

    async def _semantic_scores(self, query: str) -> dict[str, float]:
        retriever = self._get_retriever()
        if retriever is None:
            return {}
        try:
            docs = await retriever.ainvoke(query)
        except Exception:
            log.warning("Evidence retrieval failed; using lexical scoring only", exc_info=True)
            return {}
        return {d.metadata["slug"]: float(d.metadata.get("similarity", 0.0)) for d in docs}

    async def select_projects(self, job: JobBrief, problems: JDProblems | None = None) -> tuple[JDProblems, list[SelectedProject]]:
        profile = self._profile_loader()
        problems = problems or await self.extractor.extract(job)
        query = f"{job.title}. " + " ".join(problems.problems) + " " + ", ".join(problems.core_stack or job.tech_stack)
        semantic = await self._semantic_scores(query)

        scored: list[_Scored] = []
        for entry in profile.evidence_bank:
            lex, matched = lexical_score(entry, job.tech_stack, problems, job.jd_text)
            # A project the vector search did not return at all gets semantic 0 (when search ran).
            sem = semantic.get(entry.slug, 0.0) if semantic else None
            scored.append(_Scored(entry, lex, sem, tuple(matched)))

        chosen = choose_projects(scored, profile.outreach_preferences.max_projects_per_email,
                                 prefer_two=job.outreach_mode == "referral")
        return problems, [
            SelectedProject(
                slug=c.entry.slug,
                name=c.entry.name,
                summary=c.entry.summary,
                tech_stack=c.entry.tech_stack,
                verified_claims=c.entry.verified_claims,
                relevance=round(min(1.0, max(0.0, c.score)), 4),
                semantic_score=None if c.semantic is None else round(c.semantic, 4),
                lexical_score=round(c.lexical, 4),
                matched_on=list(c.matched_on),
            )
            for c in chosen
        ]
