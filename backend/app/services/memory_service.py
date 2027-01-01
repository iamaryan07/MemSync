"""Deterministic memory management services (Phase 1: no LLM extraction)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.config import get_settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.models import Agent, Event, Memory, Session as DBSession
from app.schemas.context import ProjectContext, ProjectCounts
from app.schemas.event import EventRead
from app.schemas.memory import (
    ExtractionMethod,
    MemoryCreate,
    MemoryRead,
    MemoryStatus,
    MemoryType,
    MemoryUpdate,
    category_for_memory_type,
)
from app.schemas.project import ProjectRead
from app.services import (
    conflict_service,
    embedding_service,
    event_service,
    lifecycle_service,
    retrieval_service,
)
from app.services.agent_service import get_agent_by_name
from app.services.event_service import get_event
from app.services.project_service import get_project

logger = get_logger(__name__)

MAX_SEARCH_LIMIT = 100
DEFAULT_SEARCH_LIMIT = 20
MAX_CONTEXT_MEMORIES = 200
DEFAULT_CONTEXT_MEMORIES = 50
MAX_CONTEXT_EVENTS = 100
DEFAULT_CONTEXT_EVENTS = 10


def _memory_query():
    """Base query that eagerly loads the source agent relationship."""
    return select(Memory).options(joinedload(Memory.source_agent))


def _resolve_memory_type(memory_type: MemoryType | str) -> str:
    raw = memory_type.value if isinstance(memory_type, MemoryType) else str(memory_type)
    try:
        return MemoryType(raw).value
    except ValueError as exc:
        allowed = ", ".join(item.value for item in MemoryType)
        raise InvalidDataError(
            f"Unknown memory_type {raw!r}. Allowed: {allowed}."
        ) from exc


async def create_memory(session: AsyncSession, data: MemoryCreate) -> Memory:
    """Create a memory explicitly, writing version 1 snapshot and provenance.

    Secrets in title/content are redacted before persistence. If
    ``source_event_id`` is given, the event must belong to the project and its
    agent becomes the source agent (an explicit ``source_agent`` must match).
    """
    project = await get_project(session, data.project_id)
    project_id = project.id

    source_agent: Agent | None = None
    source_event_id: uuid.UUID | None = None
    source_session_id: uuid.UUID | None = None

    if data.source_event_id is not None:
        source_event = await get_event(session, data.source_event_id)
        if source_event.project_id != project_id:
            raise InvalidDataError(
                f"Source event {source_event.id} belongs to another project."
            )
        source_event_id = source_event.id
        source_session_id = source_event.session_id
        source_agent = source_event.agent
        if data.source_agent is not None:
            explicit_agent = await get_agent_by_name(session, data.source_agent)
            if explicit_agent.id != source_agent.id:
                raise InvalidDataError(
                    f"source_agent {explicit_agent.name!r} does not match source "
                    f"event agent {source_agent.name!r}."
                )
    elif data.source_agent is not None:
        source_agent = await get_agent_by_name(session, data.source_agent)

    source_agent_id = source_agent.id if source_agent is not None else None
    title = redact_text(data.title)
    content = redact_text(data.content)
    memory_type = data.memory_type.value
    category = category_for_memory_type(memory_type).value

    memory = Memory(
        project_id=project_id,
        title=title,
        content=content,
        memory_type=memory_type,
        category=category,
        status=MemoryStatus.ACTIVE.value,
        confidence=1.0,
        importance=0.5,
        extraction_method=ExtractionMethod.EXPLICIT.value,
        user_confirmed=(
            data.user_confirmed
            if data.user_confirmed is not None
            else data.source_agent is None
        ),
        source_agent_id=source_agent_id,
        source_event_id=source_event_id,
        source_session_id=source_session_id,
        version=1,
    )
    try:
        await lifecycle_service.initialize_memory(
            session, memory, actor=ExtractionMethod.EXPLICIT.value
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    created_id = memory.id
    await embedding_service.embed_memory_best_effort(session, created_id)
    await _check_conflicts(session, project_id, created_id)
    stored = await get_memory(session, created_id)
    logger.info("Created memory %s for project %s", stored.id, project_id)
    return stored


async def _check_conflicts(
    session: AsyncSession, project_id: uuid.UUID, memory_id: uuid.UUID
) -> None:
    """Run conflict detection on a committed write without ever failing it."""
    try:
        await conflict_service.detect_conflicts(
            session, project_id, memory_id=memory_id
        )
    except Exception as exc:
        await session.rollback()
        logger.warning(
            "Conflict detection failed for memory %s: %s",
            memory_id,
            redact_text(str(exc))[:300],
        )


async def get_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    include_deleted: bool = False,
) -> Memory:
    """Return a memory with its source agent loaded, or raise NotFoundError.

    Soft-deleted memories are hidden from ordinary reads. Administrative
    retention inspection can explicitly pass ``include_deleted=True``.
    """
    statement = (
        _memory_query()
        .where(Memory.id == memory_id)
        .execution_options(populate_existing=True)
    )
    if not include_deleted:
        statement = statement.where(Memory.deleted_at.is_(None))
    memory = await session.scalar(statement)
    if memory is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return memory


async def update_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    data: MemoryUpdate,
    *,
    expected_version: int | None = None,
) -> Memory:
    """Update memory fields and append a new version snapshot.

    The memory row is locked (SELECT ... FOR UPDATE) so concurrent updates
    create sequential version numbers without unique constraint collisions.
    When ``expected_version`` (or ``data.expected_version``) is supplied, a
    stale version raises ``ConflictError`` without modifying the memory.
    """
    if (
        expected_version is not None
        and data.expected_version is not None
        and expected_version != data.expected_version
    ):
        raise InvalidDataError(
            "Conflicting expected_version values were provided."
        )
    effective_expected = lifecycle_service.normalize_expected_version(
        expected_version
        if expected_version is not None
        else data.expected_version
    )

    next_version: int | None = None
    project_id: uuid.UUID | None = None
    try:
        memory = await lifecycle_service.lock_memory(session, memory_id)
        if (
            effective_expected is not None
            and int(memory.version) != effective_expected
        ):
            raise ConflictError(
                f"Memory {memory_id} version conflict: expected version "
                f"{effective_expected}, current version {memory.version}."
            )

        new_title = (
            redact_text(data.title) if data.title is not None else memory.title
        )
        new_content = (
            redact_text(data.content) if data.content is not None else memory.content
        )
        new_type = (
            data.memory_type.value
            if data.memory_type is not None
            else memory.memory_type
        )
        new_category = (
            category_for_memory_type(new_type).value
            if data.memory_type is not None
            else memory.category
        )

        # A confirmation covers the text the user saw, not a later rewrite.
        reworded = (new_title, new_content) != (memory.title, memory.content)
        new_confirmed = memory.user_confirmed
        if data.user_confirmed or (data.user_confirmed is False and reworded):
            new_confirmed = data.user_confirmed

        if (new_title, new_content, new_type, new_category, new_confirmed) != (
            memory.title,
            memory.content,
            memory.memory_type,
            memory.category,
            memory.user_confirmed,
        ):
            memory.user_confirmed = new_confirmed
            memory.title = new_title
            memory.content = new_content
            memory.memory_type = new_type
            memory.category = new_category
            snapshot = await lifecycle_service.record_memory_update(
                session, memory
            )
            next_version = int(snapshot.version)
            project_id = memory.project_id

        await session.commit()
    except Exception:
        await session.rollback()
        raise

    if project_id is not None:
        await embedding_service.embed_memory_best_effort(session, memory_id)
        await _check_conflicts(session, project_id, memory_id)
    stored = await get_memory(session, memory_id)
    if next_version is not None:
        logger.info("Updated memory %s to version %s", memory_id, next_version)
    return stored


async def delete_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    actor: str = "user",
    reason: str | None = None,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> None:
    """User-delete a memory with retention metadata; never hard-delete here.

    The existing API contract (``DELETE → 204``) is preserved. The memory is
    immediately hidden from ordinary retrieval while its row, versions,
    evidence, relations and deletion audit remain retained until an explicit
    administrative purge after ``purge_after``.
    """
    await lifecycle_service.delete_user_memory(
        session,
        memory_id,
        actor=actor,
        reason=reason,
        now=now,
        retention_days=retention_days,
    )
    logger.info("User-deleted memory %s", memory_id)


def _resolve_status_filter(
    statuses: Sequence[MemoryStatus | str] | None,
) -> list[str]:
    if statuses is None:
        return [MemoryStatus.ACTIVE.value]
    if isinstance(statuses, (str, MemoryStatus)):
        statuses = [statuses]
    resolved = [lifecycle_service.coerce_status(status).value for status in statuses]
    if not resolved:
        raise InvalidDataError("statuses must contain at least one memory status.")
    return resolved


async def search_memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    query: str,
    *,
    memory_type: MemoryType | str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
    statuses: Sequence[MemoryStatus | str] | None = None,
) -> list[Memory]:
    """Project-scoped hybrid search returning the best-ranked memories.

    Every whitespace-separated term must match the title or content (literally,
    or as a stemmed word); LIKE wildcards are matched literally. With an
    embedding provider configured, semantically close memories are included
    too. Results are ranked (see ``retrieval_service``), newest-updated first
    among equals. Active, non-deleted memories are returned by default;
    explicit ``statuses`` enable specialized lifecycle retrieval.
    """
    if limit < 1 or limit > MAX_SEARCH_LIMIT:
        raise InvalidDataError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}.")
    cleaned = (query or "").strip()
    if not cleaned:
        raise InvalidDataError("query must not be empty.")
    settings = get_settings()
    result = await retrieval_service.retrieve_memories(
        session,
        project_id,
        cleaned,
        filters=retrieval_service.RetrievalFilters(
            statuses=_resolve_status_filter(statuses),
            memory_types=(
                None if memory_type is None else [_resolve_memory_type(memory_type)]
            ),
        ),
        limit=limit,
        # A large ``limit`` must not be cut short by a small candidate bound.
        settings=settings.model_copy(
            update={
                "retrieval_candidate_limit": max(
                    settings.retrieval_candidate_limit, limit
                )
            }
        ),
    )
    return [item.memory for item in result.items]


async def _context_memories(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    statuses: list[str],
    memory_type: MemoryType | str | None,
    limit: int,
) -> list[Memory]:
    """Select the best-ranked memories, returned newest-updated first."""
    settings = get_settings()
    settings = settings.model_copy(
        update={
            "retrieval_candidate_limit": max(settings.retrieval_candidate_limit, limit)
        }
    )
    filters = retrieval_service.RetrievalFilters(
        statuses=statuses,
        memory_types=(
            None if memory_type is None else [_resolve_memory_type(memory_type)]
        ),
    )
    memories: list[Memory] = []
    while len(memories) < limit:
        page = await retrieval_service.retrieve_memories(
            session,
            project_id,
            filters=filters,
            limit=min(limit - len(memories), retrieval_service.MAX_PAGE_SIZE),
            offset=len(memories),
            settings=settings,
        )
        memories.extend(item.memory for item in page.items)
        if not page.has_more:
            break
    return sorted(
        memories,
        key=lambda item: (item.updated_at, item.created_at, item.id),
        reverse=True,
    )


async def get_project_context(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    memory_limit: int = DEFAULT_CONTEXT_MEMORIES,
    event_limit: int = DEFAULT_CONTEXT_EVENTS,
    memory_type: MemoryType | str | None = None,
    statuses: Sequence[MemoryStatus | str] | None = None,
) -> ProjectContext:
    """Return bounded, strictly project-scoped context for an agent.

    Includes project metadata, active non-deleted memories (optionally filtered
    by type or explicit lifecycle statuses), recent events and project-scoped
    totals. When more than ``memory_limit`` memories match, the retrieval
    engine selects the best-ranked ones (identical copies once); they are
    listed newest-updated first. Never includes another project's data or user-deleted memories.
    """
    if memory_limit < 1 or memory_limit > MAX_CONTEXT_MEMORIES:
        raise InvalidDataError(
            f"memory_limit must be between 1 and {MAX_CONTEXT_MEMORIES}."
        )
    if event_limit < 0 or event_limit > MAX_CONTEXT_EVENTS:
        raise InvalidDataError(
            f"event_limit must be between 0 and {MAX_CONTEXT_EVENTS}."
        )
    status_values = _resolve_status_filter(statuses)

    project = await get_project(session, project_id)

    memories = await _context_memories(
        session,
        project_id,
        statuses=status_values,
        memory_type=memory_type,
        limit=memory_limit,
    )

    recent_events = (
        await event_service.list_events(session, project_id, limit=event_limit)
        if event_limit > 0
        else []
    )

    total_memories = await session.scalar(
        select(func.count())
        .select_from(Memory)
        .where(
            Memory.project_id == project_id,
            Memory.deleted_at.is_(None),
            Memory.status.in_(status_values),
        )
    )
    total_events = await session.scalar(
        select(func.count()).select_from(Event).where(Event.project_id == project_id)
    )
    total_sessions = await session.scalar(
        select(func.count())
        .select_from(DBSession)
        .where(DBSession.project_id == project_id)
    )

    return ProjectContext(
        project=ProjectRead.model_validate(project),
        memories=[MemoryRead.model_validate(memory) for memory in memories],
        recent_events=[EventRead.model_validate(event) for event in recent_events],
        counts=ProjectCounts(
            total_memories=int(total_memories or 0),
            total_events=int(total_events or 0),
            total_sessions=int(total_sessions or 0),
        ),
    )
