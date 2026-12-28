"""Project management services."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.database.models import Project
from app.schemas.project import ProjectCreate

logger = get_logger(__name__)


async def create_project(session: AsyncSession, data: ProjectCreate) -> Project:
    """Register a new project.

    Raises ConflictError when a project with the same root_path already exists.
    """
    if data.root_path is not None:
        existing = await get_project_by_root_path(session, data.root_path)
        if existing is not None:
            raise ConflictError(
                f"A project rooted at {data.root_path!r} is already registered "
                f"(id={existing.id})."
            )

    project = Project(
        name=data.name,
        root_path=data.root_path,
        description=data.description,
    )
    session.add(project)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if data.root_path is not None:
            # Handle a race between the pre-check and the insert.
            existing = await get_project_by_root_path(session, data.root_path)
            if existing is not None:
                raise ConflictError(
                    f"A project rooted at {data.root_path!r} is already registered "
                    f"(id={existing.id})."
                ) from exc
        raise
    await session.refresh(project)
    logger.info("Created project %s (%s)", project.id, project.name)
    return project


async def get_project(session: AsyncSession, project_id: uuid.UUID) -> Project:
    """Return a project by id or raise NotFoundError."""
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError(f"Project {project_id} not found.")
    return project


async def get_project_by_root_path(
    session: AsyncSession, root_path: str
) -> Project | None:
    """Return the project registered for a root path, if any."""
    return await session.scalar(select(Project).where(Project.root_path == root_path))


async def list_projects(session: AsyncSession) -> list[Project]:
    """Return all registered projects ordered by creation time."""
    result = await session.execute(
        select(Project).order_by(Project.created_at, Project.name)
    )
    return list(result.scalars().all())
