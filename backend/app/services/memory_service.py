"""Deterministic memory management services (Phase 1: no LLM extraction)."""

from __future__ import annotations

import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.exceptions import InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.models import Agent, Event, Memory, MemoryVersion, Session as DBSession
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
from app.services import event_service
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


def _escape_like(value: str) -> str:
    """Escape ILIKE wildcard characters so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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
        user_confirmed=True,
        source_agent_id=source_agent_id,
        source_event_id=source_event_id,
        source_session_id=source_session_id,
        version=1,
    )
    memory.versions.append(
        MemoryVersion(
            version=1,
            title=title,
            content=content,
            memory_type=memory_type,
            category=category,
            status=MemoryStatus.ACTIVE.value,
            confidence=1.0,
            importance=0.5,
            extraction_method=ExtractionMethod.EXPLICIT.value,
            user_confirmed=True,
            source_agent_id=source_agent_id,
            source_event_id=source_event_id,
            source_session_id=source_session_id,
        )
    )
    session.add(memory)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await get_memory(session, memory.id)
    logger.info("Created memory %s for project %s", stored.id, project_id)
    return stored


async def get_memory(session: AsyncSession, memory_id: uuid.UUID) -> Memory:
    """Return a memory with its source agent loaded, or raise NotFoundError."""
    memory = await session.scalar(
        _memory_query()
        .where(Memory.id == memory_id)
        .execution_options(populate_existing=True)
    )
    if memory is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return memory


async def update_memory(
    session: AsyncSession, memory_id: uuid.UUID, data: MemoryUpdate
) -> Memory:
    """Update memory fields and append a new version snapshot.

    The memory row is locked (SELECT ... FOR UPDATE) so concurrent updates
    create sequential version numbers without unique constraint collisions.
    """
    locked_id = await session.scalar(
        select(Memory.id).where(Memory.id == memory_id).with_for_update()
    )
    if locked_id is None:
        raise NotFoundError(f"Memory {memory_id} not found.")

    memory = await get_memory(session, memory_id)

    new_title = redact_text(data.title) if data.title is not None else memory.title
    new_content = (
        redact_text(data.content) if data.content is not None else memory.content
    )
    new_type = (
        data.memory_type.value if data.memory_type is not None else memory.memory_type
    )
    new_category = (
        category_for_memory_type(new_type).value
        if data.memory_type is not None
        else memory.category
    )

    if (new_title, new_content, new_type, new_category) == (
        memory.title,
        memory.content,
        memory.memory_type,
        memory.category,
    ):
        # No effective change: release the row lock and return current state.
        await session.commit()
        return await get_memory(session, memory_id)

    next_version = memory.version + 1
    source_agent_id = memory.source_agent_id
    source_event_id = memory.source_event_id
    source_session_id = memory.source_session_id
    status = memory.status
    confidence = memory.confidence
    importance = memory.importance
    extraction_method = memory.extraction_method
    user_confirmed = memory.user_confirmed

    memory.title = new_title
    memory.content = new_content
    memory.memory_type = new_type
    memory.category = new_category
    memory.version = next_version
    session.add(
        MemoryVersion(
            memory_id=memory_id,
            version=next_version,
            title=new_title,
            content=new_content,
            memory_type=new_type,
            category=new_category,
            status=status,
            confidence=confidence,
            importance=importance,
            extraction_method=extraction_method,
            user_confirmed=user_confirmed,
            source_agent_id=source_agent_id,
            source_event_id=source_event_id,
            source_session_id=source_session_id,
        )
    )
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await get_memory(session, memory_id)
    logger.info("Updated memory %s to version %s", memory_id, next_version)
    return stored


async def delete_memory(session: AsyncSession, memory_id: uuid.UUID) -> None:
    """Delete a memory and (via DB cascade) its versions and relations."""
    memory = await session.get(Memory, memory_id)
    if memory is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    await session.delete(memory)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    logger.info("Deleted memory %s", memory_id)


async def search_memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    query: str,
    *,
    memory_type: MemoryType | str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
) -> list[Memory]:
    """Deterministic, project-scoped case-insensitive substring search.

    Every whitespace-separated term must match the title or content. LIKE
    wildcards in the query are matched literally. Results are newest-updated
    first. Embeddings/semantic search are intentionally not used in Phase 1.
    """
    if limit < 1 or limit > MAX_SEARCH_LIMIT:
        raise InvalidDataError(f"limit must be between 1 and {MAX_SEARCH_LIMIT}.")
    cleaned = (query or "").strip()
    if not cleaned:
        raise InvalidDataError("query must not be empty.")

    await get_project(session, project_id)

    statement = _memory_query().where(Memory.project_id == project_id)
    if memory_type is not None:
        statement = statement.where(Memory.memory_type == _resolve_memory_type(memory_type))

    for term in cleaned.split():
        pattern = f"%{_escape_like(term)}%"
        statement = statement.where(
            or_(
                Memory.title.ilike(pattern, escape="\\"),
                Memory.content.ilike(pattern, escape="\\"),
            )
        )

    statement = statement.order_by(
        Memory.updated_at.desc(), Memory.created_at.desc(), Memory.id.desc()
    ).limit(limit)
    result = await session.execute(statement)
    return list(result.scalars().all())


async def get_project_context(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    memory_limit: int = DEFAULT_CONTEXT_MEMORIES,
    event_limit: int = DEFAULT_CONTEXT_EVENTS,
    memory_type: MemoryType | str | None = None,
) -> ProjectContext:
    """Return bounded, strictly project-scoped context for an agent.

    Includes project metadata, memories (optionally filtered by type), recent
    events and project-scoped totals. Never includes another project's data.
    """
    if memory_limit < 1 or memory_limit > MAX_CONTEXT_MEMORIES:
        raise InvalidDataError(
            f"memory_limit must be between 1 and {MAX_CONTEXT_MEMORIES}."
        )
    if event_limit < 0 or event_limit > MAX_CONTEXT_EVENTS:
        raise InvalidDataError(
            f"event_limit must be between 0 and {MAX_CONTEXT_EVENTS}."
        )

    project = await get_project(session, project_id)

    memory_statement = _memory_query().where(Memory.project_id == project_id)
    if memory_type is not None:
        memory_statement = memory_statement.where(
            Memory.memory_type == _resolve_memory_type(memory_type)
        )
    memory_statement = memory_statement.order_by(
        Memory.updated_at.desc(), Memory.created_at.desc(), Memory.id.desc()
    ).limit(memory_limit)
    memories = list((await session.execute(memory_statement)).scalars().all())

    recent_events = (
        await event_service.list_events(session, project_id, limit=event_limit)
        if event_limit > 0
        else []
    )

    total_memories = await session.scalar(
        select(func.count()).select_from(Memory).where(Memory.project_id == project_id)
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
