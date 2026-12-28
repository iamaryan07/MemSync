"""Universal event normalization, persistence and retrieval services."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_data
from app.database.models import Event
from app.schemas.event import EventCreate, EventType
from app.services.agent_service import get_agent_by_name
from app.services.project_service import get_project
from app.services.session_service import get_session

logger = get_logger(__name__)

MAX_LIST_LIMIT = 500
DEFAULT_LIST_LIMIT = 100


def generate_event_id() -> str:
    """Generate a unique external event id for adapters/MCP/CLI callers."""
    return f"evt_{uuid.uuid4().hex}"


def _event_query():
    """Base query that eagerly loads the agent relationship."""
    return select(Event).options(joinedload(Event.agent))


async def record_event(session: AsyncSession, data: EventCreate) -> tuple[Event, bool]:
    """Validate, normalize, redact and persist a universal event.

    Returns ``(event, created)`` where ``created`` is False when an event with
    the same ``event_id`` already exists for the same project (idempotent
    duplicate). Duplicate prevention is race-safe via ``ON CONFLICT DO NOTHING``.

    Raises:
    - NotFoundError: unknown project, agent or session.
    - InvalidDataError: session belongs to another project/agent.
    - ConflictError: event_id already used by a different project.
    """
    project = await get_project(session, data.project_id)
    agent = await get_agent_by_name(session, data.agent)
    project_id = project.id
    agent_id = agent.id

    if data.session_id is not None:
        event_session = await get_session(session, data.session_id)
        if event_session.project_id != project_id:
            raise InvalidDataError(
                f"Session {data.session_id} does not belong to project {project_id}."
            )
        if event_session.agent_id != agent_id:
            raise InvalidDataError(
                f"Session {data.session_id} does not belong to agent {agent.name!r}."
            )

    # Redact obvious secrets before anything is persisted (normalization step).
    sanitized_payload: dict[str, Any] = redact_data(data.payload)

    statement = (
        pg_insert(Event)
        .values(
            event_id=data.event_id,
            project_id=project_id,
            session_id=data.session_id,
            agent_id=agent_id,
            event_type=data.event_type.value,
            payload=sanitized_payload,
            timestamp=data.timestamp,
        )
        .on_conflict_do_nothing(index_elements=[Event.event_id])
        .returning(Event.id)
    )
    inserted_id = await session.scalar(statement)

    if inserted_id is None:
        # Duplicate event_id: return the existing event only if it belongs to
        # the same project; never leak another project's event.
        existing = await session.scalar(
            _event_query().where(Event.event_id == data.event_id)
        )
        if existing is None:  # pragma: no cover - very unlikely concurrent delete
            raise ConflictError(
                f"event_id {data.event_id!r} conflicted but no existing event was found."
            )
        if existing.project_id != project_id:
            raise ConflictError(
                f"event_id {data.event_id!r} is already used by another project."
            )
        await session.commit()
        logger.debug("Duplicate event ignored: %s", data.event_id)
        return existing, False

    await session.commit()
    stored = await get_event(session, inserted_id)
    logger.info(
        "Recorded event %s (%s) for project %s",
        stored.event_id,
        stored.event_type,
        project_id,
    )
    return stored, True


async def get_event(session: AsyncSession, internal_id: uuid.UUID) -> Event:
    """Return an event by internal UUID with its agent loaded."""
    event = await session.scalar(_event_query().where(Event.id == internal_id))
    if event is None:
        raise NotFoundError(f"Event {internal_id} not found.")
    return event


async def get_event_by_external_id(
    session: AsyncSession, event_id: str
) -> Event | None:
    """Return an event by its universal ``event_id``, or None if absent."""
    return await session.scalar(
        _event_query().where(Event.event_id == event_id.strip())
    )


async def list_events(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    session_id: uuid.UUID | None = None,
    event_type: EventType | str | None = None,
    agent: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[Event]:
    """List events for a project only, newest first, with optional filters.

    Raises NotFoundError if the project (or agent filter) is unknown and
    InvalidDataError for an invalid limit or time range.
    """
    if limit < 1 or limit > MAX_LIST_LIMIT:
        raise InvalidDataError(f"limit must be between 1 and {MAX_LIST_LIMIT}.")

    await get_project(session, project_id)

    query = _event_query().where(Event.project_id == project_id)

    if session_id is not None:
        query = query.where(Event.session_id == session_id)

    if event_type is not None:
        resolved_type = (
            event_type.value if isinstance(event_type, EventType) else str(event_type)
        )
        try:
            resolved_type = EventType(resolved_type).value
        except ValueError as exc:
            allowed = ", ".join(item.value for item in EventType)
            raise InvalidDataError(
                f"Unknown event_type {resolved_type!r}. Allowed: {allowed}."
            ) from exc
        query = query.where(Event.event_type == resolved_type)

    if agent is not None:
        agent_row = await get_agent_by_name(session, agent)
        query = query.where(Event.agent_id == agent_row.id)

    if since is not None:
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        query = query.where(Event.timestamp >= since.astimezone(timezone.utc))

    if until is not None:
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        query = query.where(Event.timestamp <= until.astimezone(timezone.utc))

    if since is not None and until is not None and since > until:
        raise InvalidDataError("since must not be later than until.")

    query = query.order_by(Event.timestamp.desc(), Event.created_at.desc(), Event.id.desc())
    query = query.limit(limit)

    result = await session.execute(query)
    return list(result.scalars().all())
