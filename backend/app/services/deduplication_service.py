"""Content normalization and exact/near-duplicate detection (Milestone 8).

Duplicate checks combine:

- normalized exact match (case, punctuation, whitespace and Unicode NFKC
  differences are ignored for comparison only; stored content is untouched.
  Meaningful symbols such as ``C++``, ``C#``, ``<=`` and ``1.5`` are kept),
- lexical similarity on normalized text/tokens,
- PostgreSQL full-text search: candidate retrieval (``memories.search_vector``)
  and stemmed lexeme overlap (``using``/``uses`` count as the same word),
- pgvector cosine similarity only when both memories carry the exact same
  embedding provider/model identity and a valid ``vector(1536)`` embedding.

Incompatible embedding spaces are never compared. The service is read-only;
callers decide whether a duplicate should be suppressed, recorded or inspected.
"""

from __future__ import annotations

import math
import re
import unicodedata
import uuid
from difflib import SequenceMatcher

from sqlalchemy import func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import InvalidDataError, NotFoundError
from app.database.models import EMBEDDING_DIMENSION, Memory
from app.schemas.conflict import DuplicateCheckResponse, DuplicateMatchRead
from app.services.project_service import get_project

DEFAULT_NEAR_DUPLICATE_THRESHOLD = 0.72
DEFAULT_SEMANTIC_MAX_DISTANCE = 0.45
#: Minimum overlap of stemmed full-text lexemes to call two texts near-duplicates.
FTS_NEAR_DUPLICATE_OVERLAP = 0.75
DEFAULT_CANDIDATE_LIMIT = 50
MAX_CANDIDATE_LIMIT = 100
DEFAULT_STATUSES = ("active", "candidate", "disputed")

_WORD_RE = re.compile(
    r"(?<![\w.])-\d+(?:\.\d+)*"  # negative numbers
    r"|\d+(?:\.\d+)+"  # decimals and dotted versions
    r"|[^\W_]+(?:\+\+|#)?"  # words, including c++ and c#
    r"|==|!=|<=|>=|<|>",  # comparison operators
    re.UNICODE,
)
# SQL prefilter: alphanumerics only. Matches are confirmed in Python with the
# stricter ``normalize_memory_content``.
_SQL_LOOSE_CONTENT = func.btrim(
    func.regexp_replace(
        func.lower(func.normalize(Memory.content, literal_column("NFKC"))),
        r"[^[:alnum:]]+",
        " ",
        "g",
    )
)


def normalize_memory_content(text: str) -> str:
    """Return canonical comparison text: NFKC, case-folded tokens.

    Whitespace, punctuation and case differences do not affect equality while
    the stored memory content itself is never rewritten.
    """
    value = unicodedata.normalize("NFKC", str(text)).casefold()
    return " ".join(_WORD_RE.findall(value))


def _loose_normalize(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text)).lower()
    return " ".join(re.findall(r"[^\W_]+", value))


def _token_set(normalized: str) -> set[str]:
    return {token for token in normalized.split() if token}


def _lexical_similarity_normalized(first: str, second: str) -> float:
    if not first or not second:
        return 0.0
    if first == second:
        return 1.0
    sequence = SequenceMatcher(None, first, second).ratio()
    first_tokens = _token_set(first)
    second_tokens = _token_set(second)
    union = first_tokens | second_tokens
    if not union:
        return 0.0
    shared = first_tokens & second_tokens
    jaccard = len(shared) / len(union)
    containment = len(shared) / min(len(first_tokens), len(second_tokens))
    combined = 0.5 * sequence + 0.3 * jaccard + 0.2 * containment
    return max(0.0, min(1.0, max(sequence, combined)))


def lexical_similarity(first: str, second: str) -> float:
    """Deterministic lexical similarity in ``[0, 1]`` for arbitrary text."""
    return _lexical_similarity_normalized(
        normalize_memory_content(first), normalize_memory_content(second)
    )


def _tsquery_text(normalized: str) -> str | None:
    tokens: list[str] = []
    seen: set[str] = set()
    for token in normalized.split():
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)
        if len(tokens) >= 40:
            break
    if not tokens:
        return None
    # Quoted lexemes prevent tsquery operators in user text from being parsed.
    return " | ".join("'" + token.replace("'", "''") + "'" for token in tokens)


def _validate_embedding(
    embedding: list[float] | tuple[float, ...] | None,
    provider: str | None,
    model: str | None,
) -> tuple[list[float] | None, str | None, str | None]:
    """Validate embedding dimension/finiteness and identity completeness."""
    normalized_provider = (
        provider.strip().lower()
        if isinstance(provider, str) and provider.strip()
        else None
    )
    normalized_model = (
        model.strip() if isinstance(model, str) and model.strip() else None
    )
    if embedding is None:
        return None, normalized_provider, normalized_model
    if len(embedding) != EMBEDDING_DIMENSION:
        raise InvalidDataError(
            f"embedding must contain exactly {EMBEDDING_DIMENSION} values."
        )
    values: list[float] = []
    for raw in embedding:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise InvalidDataError("embedding values must be finite numbers.")
        value = float(raw)
        if not math.isfinite(value):
            raise InvalidDataError("embedding values must be finite numbers.")
        values.append(value)
    if normalized_provider is None or normalized_model is None:
        # Without both provider and model identity the vector belongs to an
        # unknown embedding space and must not be compared semantically.
        return values, None, None
    return values, normalized_provider, normalized_model


def _validate_similarity_threshold(value: float, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= 1.0
    ):
        raise InvalidDataError(f"{label} must be between 0 and 1.")
    return float(value)


def _validate_semantic_distance(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not 0.0 <= float(value) <= 2.0
    ):
        raise InvalidDataError("semantic_max_distance must be between 0 and 2.")
    return float(value)


async def _fetch_exact(
    session: AsyncSession,
    project_id: uuid.UUID,
    content: str,
    statuses: tuple[str, ...],
    exclude_memory_id: uuid.UUID | None,
    limit: int,
) -> list[Memory]:
    statement = select(Memory).where(
        Memory.project_id == project_id,
        Memory.deleted_at.is_(None),
        Memory.status.in_(statuses),
        _SQL_LOOSE_CONTENT == _loose_normalize(content),
    )
    if exclude_memory_id is not None:
        statement = statement.where(Memory.id != exclude_memory_id)
    result = await session.execute(
        statement.order_by(Memory.updated_at.desc(), Memory.id.desc())
    )
    normalized = normalize_memory_content(content)
    return [
        memory
        for memory in result.scalars().all()
        if normalize_memory_content(memory.content) == normalized
    ][:limit]


async def exact_duplicate_exists(
    session: AsyncSession,
    project_id: uuid.UUID,
    content: str,
    *,
    exclude_memory_id: uuid.UUID | None = None,
    statuses: tuple[str, ...] | list[str] | None = None,
) -> uuid.UUID | None:
    """Return a non-deleted memory id whose normalized content equals ``content``."""
    if not normalize_memory_content(content):
        return None
    rows = await _fetch_exact(
        session,
        project_id,
        content,
        tuple(statuses) if statuses else DEFAULT_STATUSES,
        exclude_memory_id,
        1,
    )
    return rows[0].id if rows else None


async def _lexemes(
    session: AsyncSession, texts: dict[uuid.UUID | None, str]
) -> dict[uuid.UUID | None, set[str]]:
    """Return PostgreSQL english lexeme sets (stemmed, stop words removed)."""
    keys = list(texts)
    columns = [
        func.tsvector_to_array(func.to_tsvector("english", texts[key]))
        for key in keys
    ]
    row = (await session.execute(select(*columns))).one()
    return {key: set(value or ()) for key, value in zip(keys, row)}


async def _fetch_fts_candidates(
    session: AsyncSession,
    project_id: uuid.UUID,
    normalized: str,
    statuses: tuple[str, ...],
    exclude_memory_id: uuid.UUID | None,
    limit: int,
) -> dict[uuid.UUID, tuple[Memory, float]]:
    query_text = _tsquery_text(normalized)
    if query_text is None:
        return {}
    tsquery = func.to_tsquery("english", query_text)
    rank = func.ts_rank(Memory.search_vector, tsquery).label("rank")
    statement = (
        select(Memory, rank)
        .where(
            Memory.project_id == project_id,
            Memory.deleted_at.is_(None),
            Memory.status.in_(statuses),
            Memory.search_vector.op("@@")(tsquery),
        )
        .order_by(rank.desc(), Memory.updated_at.desc(), Memory.id.desc())
        .limit(limit)
    )
    if exclude_memory_id is not None:
        statement = statement.where(Memory.id != exclude_memory_id)
    rows = (await session.execute(statement)).all()
    return {
        memory.id: (memory, float(rank_value or 0.0))
        for memory, rank_value in rows
    }


async def _fetch_semantic_candidates(
    session: AsyncSession,
    project_id: uuid.UUID,
    embedding: list[float],
    provider: str,
    model: str,
    statuses: tuple[str, ...],
    exclude_memory_id: uuid.UUID | None,
    limit: int,
) -> dict[uuid.UUID, tuple[Memory, float]]:
    """Fetch candidates only within the exact same embedding provider/model."""
    distance = Memory.embedding.cosine_distance(embedding).label("distance")
    statement = (
        select(Memory, distance)
        .where(
            Memory.project_id == project_id,
            Memory.deleted_at.is_(None),
            Memory.status.in_(statuses),
            Memory.embedding.is_not(None),
            Memory.embedding_provider.is_not(None),
            Memory.embedding_model.is_not(None),
            # Compare normalized identities: provider identifiers are
            # case-insensitive; model identifiers stay exact after trim.
            func.lower(Memory.embedding_provider) == provider,
            Memory.embedding_model == model,
        )
        .order_by(distance.asc(), Memory.id)
        .limit(limit)
    )
    if exclude_memory_id is not None:
        statement = statement.where(Memory.id != exclude_memory_id)
    rows = (await session.execute(statement)).all()
    return {
        memory.id: (memory, float(distance_value))
        for memory, distance_value in rows
        if distance_value is not None
    }


def _preview(content: str, limit: int = 200) -> str:
    compact = " ".join(content.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3].rstrip() + "..."


async def check_duplicates(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    memory_id: uuid.UUID | None = None,
    content: str | None = None,
    exclude_memory_id: uuid.UUID | None = None,
    embedding: list[float] | None = None,
    embedding_provider: str | None = None,
    embedding_model: str | None = None,
    threshold: float = DEFAULT_NEAR_DUPLICATE_THRESHOLD,
    semantic_max_distance: float | None = None,
    include_semantic: bool = True,
    limit: int = 20,
    statuses: tuple[str, ...] | list[str] | None = None,
    settings: Settings | None = None,
) -> DuplicateCheckResponse:
    """Check one stored memory or candidate content for exact/near duplicates."""
    await get_project(session, project_id)
    threshold_value = _validate_similarity_threshold(threshold, "threshold")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise InvalidDataError("limit must be between 1 and 100.")
    if memory_id is not None and content is not None:
        raise InvalidDataError("Provide either memory_id or content, not both.")

    source_memory: Memory | None = None
    if memory_id is not None:
        source_memory = await session.scalar(
            select(Memory).where(
                Memory.id == memory_id,
                Memory.project_id == project_id,
                Memory.deleted_at.is_(None),
            )
        )
        if source_memory is None:
            raise NotFoundError(f"Memory {memory_id} not found.")
        content = source_memory.content
        embedding = (
            [float(value) for value in source_memory.embedding]
            if source_memory.embedding is not None
            else None
        )
        embedding_provider = source_memory.embedding_provider
        embedding_model = source_memory.embedding_model
        if exclude_memory_id is None:
            exclude_memory_id = source_memory.id
    elif content is None:
        raise InvalidDataError("Provide either memory_id or content.")

    normalized = normalize_memory_content(content or "")
    if not normalized:
        raise InvalidDataError("content must contain at least one word.")

    validated_embedding, resolved_provider, resolved_model = _validate_embedding(
        embedding, embedding_provider, embedding_model
    )
    if semantic_max_distance is None:
        semantic_max_distance = (
            settings.semantic_max_distance
            if settings is not None
            else DEFAULT_SEMANTIC_MAX_DISTANCE
        )
    semantic_distance_value = _validate_semantic_distance(semantic_max_distance)
    status_values = (
        tuple(statuses) if statuses else DEFAULT_STATUSES
    )
    candidate_limit = min(
        max(limit * 4, DEFAULT_CANDIDATE_LIMIT), MAX_CANDIDATE_LIMIT
    )

    exact_rows = await _fetch_exact(
        session,
        project_id,
        content or "",
        status_values,
        exclude_memory_id,
        min(limit, 20),
    )
    fts_rows = await _fetch_fts_candidates(
        session,
        project_id,
        normalized,
        status_values,
        exclude_memory_id,
        candidate_limit,
    )
    semantic_rows: dict[uuid.UUID, tuple[Memory, float]] = {}
    if (
        include_semantic
        and validated_embedding is not None
        and resolved_provider is not None
        and resolved_model is not None
    ):
        semantic_rows = await _fetch_semantic_candidates(
            session,
            project_id,
            validated_embedding,
            resolved_provider,
            resolved_model,
            status_values,
            exclude_memory_id,
            candidate_limit,
        )

    candidates: dict[uuid.UUID, Memory] = {}
    for memory in exact_rows:
        candidates[memory.id] = memory
    for memory, _rank_value in fts_rows.values():
        candidates[memory.id] = memory
    for memory, _distance in semantic_rows.values():
        candidates[memory.id] = memory

    lexemes = await _lexemes(
        session,
        {None: content or "", **{key: item.content for key, item in candidates.items()}},
    )

    match_rows: list[DuplicateMatchRead] = []
    for candidate in candidates.values():
        candidate_normalized = normalize_memory_content(candidate.content)
        exact = candidate_normalized == normalized
        lexical = _lexical_similarity_normalized(normalized, candidate_normalized)
        fts_present = candidate.id in fts_rows
        fts_rank = fts_rows[candidate.id][1] if fts_present else None
        semantic_distance = (
            semantic_rows[candidate.id][1]
            if candidate.id in semantic_rows
            else None
        )
        lexical_near = lexical >= threshold_value
        union = lexemes[None] | lexemes[candidate.id]
        fts_near = bool(union) and (
            len(lexemes[None] & lexemes[candidate.id]) / len(union)
            >= FTS_NEAR_DUPLICATE_OVERLAP
        )
        semantic_near = (
            semantic_distance is not None
            and semantic_distance <= semantic_distance_value
        )
        near = lexical_near or fts_near or semantic_near
        if not (exact or near):
            continue

        methods: list[str] = []
        if exact:
            methods.append("exact")
        if (fts_present and exact) or fts_near:
            methods.append("fts")
        if exact or lexical_near:
            methods.append("lexical")
        if semantic_near:
            methods.append("semantic")

        score = 1.0 if exact else 0.0
        score = max(score, lexical)
        if fts_near:
            score = max(score, FTS_NEAR_DUPLICATE_OVERLAP)
        if semantic_distance is not None:
            # Cosine distance = 1 - cosine similarity for normalized vectors.
            score = max(score, max(0.0, min(1.0, 1.0 - semantic_distance)))
        match_rows.append(
            DuplicateMatchRead(
                memory_id=candidate.id,
                title=candidate.title,
                content_preview=_preview(candidate.content),
                score=round(max(0.0, min(1.0, score)), 6),
                methods=methods,
                exact=exact,
                near_duplicate=near and not exact,
                lexical_similarity=round(lexical, 6),
                fts_rank=round(fts_rank, 8) if fts_rank is not None else None,
                semantic_distance=(
                    round(semantic_distance, 6)
                    if semantic_distance is not None
                    else None
                ),
                embedding_provider=candidate.embedding_provider,
                embedding_model=candidate.embedding_model,
            )
        )

    match_rows.sort(
        key=lambda item: (
            0 if item.exact else 1,
            -item.score,
            str(item.memory_id),
        )
    )
    matches = match_rows[:limit]
    return DuplicateCheckResponse(
        project_id=project_id,
        normalized_content=normalized,
        duplicate_found=bool(matches),
        matches=matches,
    )


__all__ = [
    "DEFAULT_NEAR_DUPLICATE_THRESHOLD",
    "DEFAULT_SEMANTIC_MAX_DISTANCE",
    "check_duplicates",
    "exact_duplicate_exists",
    "lexical_similarity",
    "normalize_memory_content",
]
