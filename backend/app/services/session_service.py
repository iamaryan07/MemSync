"""Session management services."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.database.models import Session
from app.schemas.session import SessionCreate
from app.services.agent_service import get_agent_by_name
from app.services.project_service import get_project

logger = get_logger(__name__)


def _session_query():
    """Base query that eagerly loads the agent relationship."""
    return select(Session).options(joinedload(Session.agent))


async def create_session(session: AsyncSession, data: SessionCreate) -> Session:
    """Create a session for an existing project and registered agent.

    Raises NotFoundError for unknown project/agent and ConflictError when the
    external session id is already registered for the same project and agent.
    """
    project = await get_project(session, data.project_id)
    agent = await get_agent_by_name(session, data.agent)
    project_id = project.id
    agent_id = agent.id

    if data.external_session_id is not None:
        existing = await find_session_by_external_id(
            session, project_id, agent_id, data.external_session_id
        )
        if existing is not None:
            raise ConflictError(
                f"Session with external_session_id {data.external_session_id!r} "
                f"already exists for project {project_id} and agent {agent.name!r} "
                f"(id={existing.id})."
            )

    session_row = Session(
        project_id=project_id,
        agent=agent,
        external_session_id=data.external_session_id,
        started_at=data.started_at,
        session_metadata=data.metadata,
    )
    session.add(session_row)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if data.external_session_id is not None:
            existing = await find_session_by_external_id(
                session, project_id, agent_id, data.external_session_id
            )
            if existing is not None:
                raise ConflictError(
                    f"Session with external_session_id "
                    f"{data.external_session_id!r} already exists for project "
                    f"{project_id} and agent {agent.name!r} (id={existing.id})."
                ) from exc
        raise

    await session.refresh(session_row)
    # Re-attach the already-loaded agent so serialization never triggers lazy IO.
    session_row.agent = agent
    logger.info("Created session %s for project %s", session_row.id, project_id)
    return session_row


async def get_session(session: AsyncSession, session_id: uuid.UUID) -> Session:
    """Return a session by id with its agent loaded, or raise NotFoundError."""
    row = await session.scalar(_session_query().where(Session.id == session_id))
    if row is None:
        raise NotFoundError(f"Session {session_id} not found.")
    return row


async def find_session_by_external_id(
    session: AsyncSession,
    project_id: uuid.UUID,
    agent_id: uuid.UUID,
    external_session_id: str,
) -> Session | None:
    """Find a session by its agent-assigned external session id."""
    return await session.scalar(
        _session_query().where(
            Session.project_id == project_id,
            Session.agent_id == agent_id,
            Session.external_session_id == external_session_id,
        )
    )


async def list_sessions(session: AsyncSession, project_id: uuid.UUID) -> list[Session]:
    """List sessions for a project (newest first). Raises NotFoundError if the project is unknown."""
    await get_project(session, project_id)
    result = await session.execute(
        _session_query()
        .where(Session.project_id == project_id)
        .order_by(Session.started_at.desc(), Session.created_at.desc())
    )
    return list(result.scalars().all())
