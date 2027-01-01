"""Optional memory embeddings: generation, validated storage and backfill.

Nothing here runs unless an embedding provider is configured (or passed in).
Every stored vector carries its ``(provider, model)`` identity and bumps the
project memory revision in the same transaction. Provider calls never happen
while memory rows are locked, and a vector computed for an outdated version is
discarded.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.models import Memory
from app.providers import embedding
from app.services import lifecycle_service
from app.services.project_service import get_project

logger = get_logger(__name__)

MAX_EMBEDDING_INPUT_CHARS = 8000
MAX_BACKFILL_LIMIT = 1000
#: Lifecycle states worth embedding by default (history is embedded on request).
DEFAULT_BACKFILL_STATUSES = ("active", "candidate", "disputed")


@dataclass(frozen=True)
class EmbeddingBackfillResult:
    embedded: int = 0
    skipped: int = 0  # changed or deleted while the provider was running
    failed: int = 0
    error: str | None = None


def embedding_text(title: str, content: str) -> str:
    """Return the redacted, bounded text sent to a provider."""
    return redact_text(f"{title}\n\n{content}")[:MAX_EMBEDDING_INPUT_CHARS]


def _sanitized(exc: Exception) -> str:
    return redact_text(str(exc))[:300]


async def set_memory_embedding(
    session: AsyncSession,
    memory_id: uuid.UUID,
    vector: Sequence[float],
    *,
    provider: str,
    model: str,
    expected_version: int | None = None,
) -> None:
    """Validate and store one vector with its embedding-space identity."""
    provider_name = (provider or "").strip().lower()
    model_name = (model or "").strip()
    if not provider_name or not model_name:
        raise InvalidDataError("Embedding provider and model identity are required.")
    try:
        values = embedding.validate_vector(vector)
    except embedding.EmbeddingProviderResponseError as exc:
        raise InvalidDataError(str(exc)) from exc

    try:
        memory = await lifecycle_service.lock_memory(session, memory_id)
        if expected_version is not None and int(memory.version) != expected_version:
            raise ConflictError(
                f"Memory {memory_id} version conflict: expected version "
                f"{expected_version}, current version {memory.version}."
            )
        await session.execute(
            update(Memory)
            .where(Memory.id == memory_id)
            .values(
                embedding=values,
                embedding_provider=provider_name,
                embedding_model=model_name,
                # Indexing is not an edit: keep recency ranking unaffected.
                updated_at=Memory.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        await lifecycle_service.increment_project_revision(session, memory.project_id)
        await session.commit()
    except Exception:
        await session.rollback()
        raise


async def embed_memory_best_effort(
    session: AsyncSession, memory_id: uuid.UUID
) -> bool:
    """Embed a committed memory if a provider is configured; never raise."""
    try:
        provider = embedding.build_embedding_provider()
        if provider is None:
            return False
        row = (
            await session.execute(
                select(Memory.title, Memory.content, Memory.version).where(
                    Memory.id == memory_id, Memory.deleted_at.is_(None)
                )
            )
        ).one_or_none()
        if row is None:
            return False
        await session.commit()  # do not hold a transaction during the call
        [vector] = await provider.embed([embedding_text(row.title, row.content)])
        name, model = provider.identity
        await set_memory_embedding(
            session,
            memory_id,
            vector,
            provider=name,
            model=model,
            expected_version=row.version,
        )
        return True
    except Exception as exc:
        await session.rollback()
        logger.warning("Embedding failed for memory %s: %s", memory_id, _sanitized(exc))
        return False


async def embed_memories_best_effort(
    session: AsyncSession, memory_ids: Sequence[uuid.UUID]
) -> int:
    """Embed newly extracted memories; stop at the first failure.

    Anything left over is picked up by ``embed_pending_memories``.
    """
    embedded = 0
    for memory_id in memory_ids:
        if not await embed_memory_best_effort(session, memory_id):
            break
        embedded += 1
    return embedded


async def embed_pending_memories(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    provider: embedding.EmbeddingProvider | None = None,
    limit: int = 100,
    batch_size: int = 16,
    statuses: Sequence[str] = DEFAULT_BACKFILL_STATUSES,
) -> EmbeddingBackfillResult:
    """Embed memories lacking a vector in the current provider/model space.

    Also re-embeds vectors from another provider or model, so switching models
    is a matter of running this again. Stops at the first provider failure.
    """
    if limit < 1 or limit > MAX_BACKFILL_LIMIT:
        raise InvalidDataError(f"limit must be between 1 and {MAX_BACKFILL_LIMIT}.")
    if batch_size < 1:
        raise InvalidDataError("batch_size must be at least 1.")
    status_values = [lifecycle_service.coerce_status(item).value for item in statuses]
    await get_project(session, project_id)
    provider = provider or embedding.build_embedding_provider()
    if provider is None:
        return EmbeddingBackfillResult()
    name, model = provider.identity

    rows = (
        await session.execute(
            select(Memory.id, Memory.title, Memory.content, Memory.version)
            .where(
                Memory.project_id == project_id,
                Memory.deleted_at.is_(None),
                Memory.status.in_(status_values),
                or_(
                    Memory.embedding.is_(None),
                    Memory.embedding_provider.is_(None),
                    Memory.embedding_model.is_(None),
                    func.lower(Memory.embedding_provider) != name,
                    Memory.embedding_model != model,
                ),
            )
            .order_by(Memory.updated_at.desc(), Memory.id)
            .limit(limit)
        )
    ).all()
    await session.commit()

    embedded = skipped = 0
    for start in range(0, len(rows), batch_size):
        batch = rows[start : start + batch_size]
        try:
            vectors = await provider.embed(
                [embedding_text(row.title, row.content) for row in batch]
            )
        except embedding.EmbeddingProviderError as exc:
            logger.warning("Embedding backfill stopped: %s", _sanitized(exc))
            return EmbeddingBackfillResult(
                embedded, skipped, len(rows) - start, _sanitized(exc)
            )
        for row, vector in zip(batch, vectors, strict=True):
            try:
                await set_memory_embedding(
                    session,
                    row.id,
                    vector,
                    provider=name,
                    model=model,
                    expected_version=row.version,
                )
                embedded += 1
            except (ConflictError, NotFoundError):
                skipped += 1
    return EmbeddingBackfillResult(embedded, skipped)
