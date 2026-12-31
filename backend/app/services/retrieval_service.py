"""Hybrid retrieval: structured filters, full-text search and pgvector.

Every query is scoped to one project. Two bounded candidate sets (keyword and,
when a compatible provider is configured, semantic) are merged, deduplicated,
ranked by a weighted sum of signals and paginated. Without a provider, or when
it fails, retrieval is keyword-only.

Rankings are cached per project memory revision (see ``retrieval_cache``), so
repeating a query costs one revision lookup and one primary-key read.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, case, cast, exists, func, literal, null, or_, select, union
from sqlalchemy.dialects.postgresql import REGCONFIG
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.models import Agent, Memory, MemoryRelation, Project
from app.providers import embedding
from app.schemas.memory import MemoryCategory, MemoryStatus, MemoryType
from app.services import lifecycle_service, retrieval_cache

logger = get_logger(__name__)

MAX_PAGE_SIZE = 100
RECENCY_HALF_LIFE_DAYS = 30.0
STATUS_SCORES = {
    "active": 1.0,
    "candidate": 0.6,
    "disputed": 0.5,
    "superseded": 0.3,
    "expired": 0.2,
}
CATEGORY_SCORES = {"semantic": 1.0, "working": 0.9, "episodic": 0.8}


@dataclass(frozen=True)
class RetrievalFilters:
    """Structured filters, combined with AND. ``None`` means unrestricted.

    ``statuses=None`` retrieves active memories only.
    """

    statuses: Sequence[MemoryStatus | str] | None = None
    memory_types: Sequence[MemoryType | str] | None = None
    categories: Sequence[MemoryCategory | str] | None = None
    source_agents: Sequence[str] | None = None
    min_importance: float | None = None
    min_confidence: float | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    updated_after: datetime | None = None
    updated_before: datetime | None = None
    #: Only memories linked (in either direction) to this memory.
    related_to: uuid.UUID | None = None


@dataclass(frozen=True)
class RetrievedMemory:
    memory: Memory
    score: float
    signals: dict[str, float]


@dataclass(frozen=True)
class RetrievalResult:
    items: list[RetrievedMemory]
    #: Ranked, deduplicated candidates (bounded by the candidate limit).
    total: int
    limit: int
    offset: int
    has_more: bool
    semantic_used: bool = False
    #: Sanitized reason semantic retrieval was skipped after a failure.
    semantic_error: str | None = None
    #: Whether the ranking was served from the retrieval cache.
    cached: bool = False


@dataclass
class _Candidate:
    memory: Memory
    lexical: bool = False
    text_rank: float = 0.0
    distance: float | None = None
    signals: dict[str, float] = field(default_factory=dict)
    score: float = 0.0


def _escape_like(value: str) -> str:
    """Escape ILIKE wildcard characters so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _values(items: Any, convert: Any, label: str) -> list[str]:
    if isinstance(items, str):  # includes str enums
        items = [items]
    resolved = [convert(item) for item in items]
    if not resolved:
        raise InvalidDataError(f"{label} must contain at least one value.")
    return resolved


def _enum_value(enum: type, label: str) -> Any:
    def convert(item: Any) -> str:
        try:
            return enum(getattr(item, "value", item)).value
        except ValueError as exc:
            allowed = ", ".join(member.value for member in enum)
            raise InvalidDataError(
                f"Unknown {label} {item!r}. Allowed: {allowed}."
            ) from exc

    return convert


def _conditions(project_id: uuid.UUID, filters: RetrievalFilters) -> list[Any]:
    statuses = (
        ["active"]
        if filters.statuses is None
        else _values(
            filters.statuses,
            lambda item: lifecycle_service.coerce_status(item).value,
            "statuses",
        )
    )
    conditions: list[Any] = [
        Memory.project_id == project_id,
        Memory.deleted_at.is_(None),
        Memory.status.in_(statuses),
    ]
    if filters.memory_types is not None:
        conditions.append(
            Memory.memory_type.in_(
                _values(
                    filters.memory_types,
                    _enum_value(MemoryType, "memory_type"),
                    "memory_types",
                )
            )
        )
    if filters.categories is not None:
        conditions.append(
            Memory.category.in_(
                _values(
                    filters.categories,
                    _enum_value(MemoryCategory, "category"),
                    "categories",
                )
            )
        )
    if filters.source_agents is not None:
        names = _values(
            filters.source_agents,
            lambda item: str(item).strip().lower(),
            "source_agents",
        )
        conditions.append(
            Memory.source_agent_id.in_(select(Agent.id).where(Agent.name.in_(names)))
        )
    for column, bound, label in (
        (Memory.importance, filters.min_importance, "min_importance"),
        (Memory.confidence, filters.min_confidence, "min_confidence"),
    ):
        if bound is not None:
            if not 0.0 <= bound <= 1.0:
                raise InvalidDataError(f"{label} must be between 0 and 1.")
            conditions.append(column >= bound)
    for column, after, before in (
        (Memory.created_at, filters.created_after, filters.created_before),
        (Memory.updated_at, filters.updated_after, filters.updated_before),
    ):
        if after is not None:
            conditions.append(column >= after)
        if before is not None:
            conditions.append(column <= before)
    if filters.related_to is not None:
        related = union(
            select(MemoryRelation.to_memory_id).where(
                MemoryRelation.from_memory_id == filters.related_to
            ),
            select(MemoryRelation.from_memory_id).where(
                MemoryRelation.to_memory_id == filters.related_to
            ),
        )
        conditions.append(Memory.id.in_(related))
    return conditions


def _lexical_match(term: str) -> Any:
    """Literal substring match, plus stemmed full-text match for plain words.

    Terms with punctuation (``100%``, ``snake_case``, ``src/auth.js``) stay
    literal because full-text tokenization would loosen them.
    """
    pattern = f"%{_escape_like(term)}%"
    matches = [
        Memory.title.ilike(pattern, escape="\\"),
        Memory.content.ilike(pattern, escape="\\"),
    ]
    if term.isalnum():
        matches.append(Memory.search_vector.op("@@")(_tsquery(term)))
    return or_(*matches)


def _tsquery(text: str) -> Any:
    return func.plainto_tsquery(cast(literal("english"), REGCONFIG), text)


def _compatible(identity: tuple[str, str]) -> Any:
    provider, model = identity
    return and_(
        Memory.embedding.is_not(None),
        func.lower(Memory.embedding_provider) == provider,
        Memory.embedding_model == model,
    )


async def _embed_query(
    session: AsyncSession,
    query: str,
    conditions: list[Any],
    provider: embedding.EmbeddingProvider | None,
    settings: Settings,
) -> tuple[list[float] | None, tuple[str, str] | None, str | None]:
    """Return ``(vector, identity, error)``; never raise for provider failures."""
    try:
        provider = provider or embedding.build_embedding_provider(settings)
        if provider is None:
            return None, None, None
        identity = provider.identity
        # Skip the provider call when nothing in this space could match.
        comparable = await session.scalar(
            select(exists().where(*conditions, _compatible(identity)))
        )
        if not comparable:
            return None, None, None
        [vector] = await provider.embed([redact_text(query)])
    except Exception as exc:
        error = redact_text(str(exc))[:300]
        logger.warning("Semantic retrieval unavailable: %s", error)
        return None, None, error
    return vector, identity, None


def _rank(
    candidate: _Candidate, terms: list[str], settings: Settings, now: datetime
) -> None:
    memory = candidate.memory
    keyword = 0.0
    if candidate.lexical:
        title = memory.title.casefold()
        in_title = sum(term.casefold() in title for term in terms) / len(terms)
        keyword = 0.5 + 0.25 * in_title + 0.25 * candidate.text_rank
    semantic = 0.0
    if (
        candidate.distance is not None
        and candidate.distance <= settings.semantic_max_distance
    ):
        semantic = max(0.0, min(1.0, 1.0 - candidate.distance))
    age_days = max(0.0, (now - memory.updated_at).total_seconds() / 86400.0)
    candidate.signals = {
        "keyword": keyword,
        "semantic": semantic,
        "importance": float(memory.importance),
        "confidence": float(memory.confidence),
        "recency": 1.0 / (1.0 + age_days / RECENCY_HALF_LIFE_DAYS),
        "status": STATUS_SCORES.get(memory.status, 0.0),
        "category": CATEGORY_SCORES.get(memory.category, 0.0),
    }
    candidate.score = sum(
        getattr(settings, f"retrieval_weight_{name}") * value
        for name, value in candidate.signals.items()
    )


def _duplicate_key(memory: Memory) -> tuple[str, str, str, str]:
    return (
        memory.status,
        memory.memory_type,
        " ".join(memory.title.casefold().split()),
        " ".join(memory.content.casefold().split()),
    )


async def _project_state(
    session: AsyncSession, project_id: uuid.UUID
) -> tuple[int, bool]:
    """Return the project's revision and whether this transaction has written."""
    row = (
        await session.execute(
            select(
                Project.memory_revision,
                func.pg_current_xact_id_if_assigned().is_not(None),
            ).where(Project.id == project_id)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"Project {project_id} not found.")
    return int(row[0]), bool(row[1])


def _canonical(value: Any) -> Any:
    """Order- and enum-independent form of a filter value."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):  # includes str enums
        return str(getattr(value, "value", value))
    if isinstance(value, Sequence):
        return sorted({str(_canonical(item)).strip().lower() for item in value})
    return str(value)


def _fingerprint(
    query: str | None,
    filters: RetrievalFilters,
    settings: Settings,
    identity: tuple[str, str] | None,
) -> str:
    """Hash of everything besides stored memories that shapes a ranking."""
    values = {item.name: getattr(filters, item.name) for item in fields(filters)}
    if values["statuses"] is None:
        values["statuses"] = ["active"]
    for name in ("statuses", "memory_types", "categories", "source_agents"):
        if isinstance(values[name], str):
            values[name] = [values[name]]
    payload = {
        "query": query,
        "filters": {name: _canonical(value) for name, value in values.items()},
        "config": {
            name: getattr(settings, name)
            for name in sorted(type(settings).model_fields)
            if name.startswith(("retrieval_", "semantic_"))
        },
        "embedding": identity,
    }
    encoded = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


async def _from_cache(
    session: AsyncSession,
    key: retrieval_cache.CacheKey,
    statement: Any,
    conditions: list[Any],
    limit: int,
    offset: int,
) -> RetrievalResult | None:
    """Rebuild one page from a cached ranking, re-reading its rows."""
    ranking = retrieval_cache.cache.get(key)
    if ranking is None:
        return None
    page = ranking.items[offset : offset + limit]
    memories: dict[uuid.UUID, Memory] = {}
    if page:
        statement = statement.where(
            Memory.id.in_([item[0] for item in page]), *conditions
        )
        memories = {m.id: m for m in (await session.execute(statement)).scalars()}
    if len(memories) != len(page):
        # Rows changed without a revision bump (or just now): rank again.
        retrieval_cache.cache.discard(key)
        return None
    return RetrievalResult(
        items=[
            RetrievedMemory(memories[memory_id], score, dict(signals))
            for memory_id, score, signals in page
        ],
        total=len(ranking.items),
        limit=limit,
        offset=offset,
        has_more=offset + limit < len(ranking.items),
        semantic_used=ranking.semantic_used,
        cached=True,
    )


async def retrieve_memories(
    session: AsyncSession,
    project_id: uuid.UUID,
    query: str | None = None,
    *,
    filters: RetrievalFilters | None = None,
    limit: int = 20,
    offset: int = 0,
    provider: embedding.EmbeddingProvider | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> RetrievalResult:
    """Return one ranked page of a project's memories.

    Without ``query`` the filtered memories are ranked on their stored signals.
    At most ``retrieval_candidate_limit`` candidates per source are considered,
    so pagination ends there. All pages of one query share a cached ranking.
    Passing ``now``, or calling inside a transaction that has already written,
    bypasses the cache.
    """
    if limit < 1 or limit > MAX_PAGE_SIZE:
        raise InvalidDataError(f"limit must be between 1 and {MAX_PAGE_SIZE}.")
    if offset < 0:
        raise InvalidDataError("offset must not be negative.")
    settings = settings or get_settings()
    terms: list[str] = []
    if query is not None:
        terms = query.split()
        if not terms:
            raise InvalidDataError("query must not be empty.")
    filters = filters or RetrievalFilters()
    conditions = _conditions(project_id, filters)
    revision, has_written = await _project_state(session, project_id)

    base = select(Memory).options(joinedload(Memory.source_agent))
    key: retrieval_cache.CacheKey | None = None
    if (
        now is None
        and not has_written
        and not (session.new or session.dirty or session.deleted)
        and settings.retrieval_cache_ttl_seconds > 0
        and settings.retrieval_cache_max_entries > 0
    ):
        # Refresh rows this session loaded before another commit changed them.
        base = base.execution_options(populate_existing=True)
        try:
            if query is not None:
                provider = provider or embedding.build_embedding_provider(settings)
            identity_used = (
                provider.identity if query is not None and provider else None
            )
        except Exception:
            pass  # _embed_query reports it; degraded results are not cached
        else:
            key = retrieval_cache.CacheKey(
                session.get_bind().engine.url.render_as_string(hide_password=True),
                project_id,
                revision,
                _fingerprint(query, filters, settings, identity_used),
            )
            found_page = await _from_cache(
                session, key, base, conditions, limit, offset
            )
            if found_page is not None:
                return found_page

    window = settings.retrieval_candidate_limit

    vector = identity = error = None
    if query is not None:
        vector, identity, error = await _embed_query(
            session, query, conditions, provider, settings
        )
    distance: Any = null()
    if vector is not None:
        distance = Memory.embedding.cosine_distance(vector)

    candidates: dict[uuid.UUID, _Candidate] = {}

    if terms:
        # Normalization 32 maps the rank into [0, 1).
        text_rank = func.ts_rank(Memory.search_vector, _tsquery(" ".join(terms)), 32)
        comparable = (
            case((_compatible(identity), distance), else_=None)
            if identity is not None
            else null()
        )
        statement = (
            base.add_columns(text_rank.label("text_rank"), comparable.label("distance"))
            .where(*conditions, *[_lexical_match(term) for term in terms])
            .order_by(text_rank.desc(), Memory.importance.desc())
        )
    else:
        statement = base.add_columns(
            literal(0.0).label("text_rank"), null().label("distance")
        ).where(*conditions)
        statement = statement.order_by(
            Memory.importance.desc(), Memory.confidence.desc()
        )
    statement = statement.order_by(Memory.updated_at.desc(), Memory.id.desc())
    for memory, rank, found in (await session.execute(statement.limit(window))).all():
        candidates[memory.id] = _Candidate(
            memory,
            lexical=bool(terms),
            text_rank=float(rank or 0.0),
            distance=None if found is None else float(found),
        )

    if identity is not None:
        # "+ 0" keeps this an exact scan of the project's compatible vectors:
        # an HNSW scan filters after the fact and can miss a small project.
        statement = (
            base.add_columns(distance.label("distance"))
            .where(
                *conditions,
                _compatible(identity),
                distance <= settings.semantic_max_distance,
            )
            .order_by(distance + 0, Memory.id)
            .limit(window)
        )
        for memory, found in (await session.execute(statement)).all():
            candidate = candidates.setdefault(memory.id, _Candidate(memory))
            candidate.distance = float(found)

    now = now or datetime.now(timezone.utc)
    for candidate in candidates.values():
        _rank(candidate, terms, settings, now)
    ranked = sorted(
        candidates.values(),
        key=lambda item: (
            item.score,
            item.memory.updated_at,
            item.memory.created_at,
            item.memory.id,
        ),
        reverse=True,
    )
    unique: dict[tuple[str, str, str, str], _Candidate] = {}
    for candidate in ranked:  # keeps the best-ranked copy of identical text
        unique.setdefault(_duplicate_key(candidate.memory), candidate)
    results = list(unique.values())

    if key is not None and error is None:
        retrieval_cache.cache.put(
            key,
            retrieval_cache.CachedRanking(
                items=tuple(
                    (item.memory.id, item.score, tuple(item.signals.items()))
                    for item in results
                ),
                semantic_used=identity is not None,
            ),
            ttl=settings.retrieval_cache_ttl_seconds,
            max_entries=settings.retrieval_cache_max_entries,
        )

    return RetrievalResult(
        items=[
            RetrievedMemory(item.memory, item.score, item.signals)
            for item in results[offset : offset + limit]
        ],
        total=len(results),
        limit=limit,
        offset=offset,
        has_more=offset + limit < len(results),
        semantic_used=identity is not None,
        semantic_error=error,
    )
