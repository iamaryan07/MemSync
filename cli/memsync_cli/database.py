"""Database helpers for CLI commands (connectivity, migrations, queries)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

import asyncpg
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import REPO_ROOT, Settings, get_settings
from app.core.exceptions import (
    DATABASE_EXCEPTIONS,
    ConfigurationError,
    MemSyncError,
)
from app.core.redaction import redact_text
from app.database.connection import create_database_engine
from app.database.models import Event, Memory, Project

T = TypeVar("T")
_URL_CREDENTIALS = re.compile(r"(://)[^@\s/]+@")
_CONNECT_TIMEOUT = 5.0


class DatabaseOperationError(MemSyncError):
    """Raised when a CLI database operation fails for infrastructure reasons."""


@dataclass(frozen=True)
class DatabaseStatus:
    """Connectivity and migration state of the configured database."""

    configured: bool
    url: str | None
    connected: bool
    current_revision: str | None = None
    head_revision: str | None = None
    schema_current: bool = False
    error: str | None = None
    guidance: str | None = None

    @property
    def ready(self) -> bool:
        return self.connected and self.schema_current


@dataclass(frozen=True)
class ProjectSummary:
    id: str
    name: str
    root_path: str | None


@dataclass(frozen=True)
class MemSyncOverview:
    project_count: int
    memory_count: int
    event_count: int
    current_project: ProjectSummary | None


def describe_database_error(exc: BaseException) -> str:
    """Return a one-line, credential-free description of a database error."""
    root: BaseException = exc
    seen: set[int] = set()
    while True:
        seen.add(id(root))
        if root.__cause__ is not None and id(root.__cause__) not in seen:
            root = root.__cause__
            continue
        if root.__context__ is not None and id(root.__context__) not in seen:
            root = root.__context__
            continue
        break

    raw = " ".join(str(root).split())
    if not raw:
        raw = "no additional details"
    raw = _URL_CREDENTIALS.sub(r"\1***@", raw)
    raw = redact_text(raw)
    if len(raw) > 300:
        raw = raw[:297] + "..."
    return f"{root.__class__.__name__}: {raw}"


def _alembic_config(database_url: str) -> AlembicConfig:
    ini_path: Path = REPO_ROOT / "backend" / "alembic.ini"
    if not ini_path.is_file():
        raise ConfigurationError(
            f"Alembic configuration not found at {ini_path}. "
            "Run MemSync from a source checkout or install the backend migrations."
        )
    config = AlembicConfig(str(ini_path))
    config.attributes["database_url"] = database_url
    return config


def _head_revision(config: AlembicConfig) -> str | None:
    heads = ScriptDirectory.from_config(config).get_heads()
    if not heads:
        return None
    return ",".join(heads)


def _is_known_revision(config: AlembicConfig, revision: str) -> bool:
    try:
        ScriptDirectory.from_config(config).get_revision(revision)
    except CommandError:
        return False
    return True


async def _connect_and_read_revision(database_url: str) -> str | None:
    engine = create_database_engine(database_url, pool_size=1, max_overflow=0)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

            def _current(sync_connection: Any) -> str | None:
                context = MigrationContext.configure(sync_connection)
                return context.get_current_revision()

            return await connection.run_sync(_current)
    finally:
        await engine.dispose()


def check_database_status(settings: Settings | None = None) -> DatabaseStatus:
    """Check connectivity and whether Alembic migrations are at head."""
    settings = settings or get_settings()
    try:
        database_url = settings.resolved_database_url
    except ConfigurationError as exc:
        return DatabaseStatus(
            configured=False,
            url=None,
            connected=False,
            error=str(exc),
            guidance=(
                "Set MEMSYNC_DATABASE_URL or POSTGRES_* in .env, or run "
                "`memsync init`."
            ),
        )

    redacted_url = settings.redacted_database_url
    try:
        config = _alembic_config(database_url)
        head = _head_revision(config)
    except ConfigurationError as exc:
        return DatabaseStatus(
            configured=True,
            url=redacted_url,
            connected=False,
            error=str(exc),
        )

    try:
        current = asyncio.run(
            asyncio.wait_for(
                _connect_and_read_revision(database_url), timeout=_CONNECT_TIMEOUT
            )
        )
    except TimeoutError:
        return DatabaseStatus(
            configured=True,
            url=redacted_url,
            connected=False,
            head_revision=head,
            error=f"Timed out after {_CONNECT_TIMEOUT:g}s connecting to PostgreSQL.",
            guidance=(
                "Check that PostgreSQL is running (`docker compose up -d`) and "
                "that the database settings are correct."
            ),
        )
    except Exception as exc:  # noqa: BLE001 - converted to a readable status
        return DatabaseStatus(
            configured=True,
            url=redacted_url,
            connected=False,
            head_revision=head,
            error=describe_database_error(exc),
            guidance=(
                "Check that PostgreSQL is running (`docker compose up -d`) and "
                "that the database settings are correct."
            ),
        )

    guidance = None
    if current != head:
        guidance = "Run `memsync db setup` to apply pending database migrations."
        if current is not None and not _is_known_revision(config, current):
            guidance = (
                "The database was migrated by a different MemSync version; "
                "upgrade this installation."
            )

    return DatabaseStatus(
        configured=True,
        url=redacted_url,
        connected=True,
        current_revision=current,
        head_revision=head,
        schema_current=(current is not None and current == head),
        guidance=guidance,
    )


def run_db_setup(settings: Settings | None = None) -> DatabaseStatus:
    """Apply all pending Alembic migrations, then return the resulting status."""
    settings = settings or get_settings()
    try:
        database_url = settings.resolved_database_url
    except ConfigurationError as exc:
        raise DatabaseOperationError(str(exc)) from exc

    config = _alembic_config(database_url)
    try:
        alembic_command.upgrade(config, "head")
    except Exception as exc:  # noqa: BLE001 - converted to a readable error
        raise DatabaseOperationError(
            "Could not apply database migrations. Check that PostgreSQL is "
            "running (`docker compose up -d`) and the database settings are "
            "correct. " + describe_database_error(exc)
        ) from exc

    status = check_database_status(settings)
    if not status.connected:
        raise DatabaseOperationError(
            status.error or "Database became unavailable after migrations."
        )
    if not status.schema_current:
        raise DatabaseOperationError(
            "Migrations ran but the database is not at the latest revision "
            f"(current={status.current_revision!r}, head={status.head_revision!r})."
        )
    return status


def run_with_db(
    operation: Callable[[AsyncSession], Awaitable[T]],
    settings: Settings | None = None,
) -> T:
    """Run an async service operation in its own engine/session."""
    settings = settings or get_settings()
    try:
        database_url = settings.resolved_database_url
    except ConfigurationError as exc:
        raise DatabaseOperationError(str(exc)) from exc

    async def _runner() -> T:
        engine = create_database_engine(database_url, pool_size=2, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as session:
                return await operation(session)
        finally:
            await engine.dispose()

    try:
        return asyncio.run(_runner())
    except MemSyncError:
        raise
    except (*DATABASE_EXCEPTIONS, SQLAlchemyError, asyncpg.PostgresError) as exc:
        raise DatabaseOperationError(
            "Database operation failed. Check that PostgreSQL is running "
            "(`docker compose up -d`), configured correctly and migrated "
            "(`memsync db setup`). " + describe_database_error(exc)
        ) from exc


async def get_projects(session: AsyncSession) -> list[ProjectSummary]:
    result = await session.execute(
        select(Project).order_by(Project.created_at, Project.name)
    )
    return [
        ProjectSummary(
            id=str(project.id), name=project.name, root_path=project.root_path
        )
        for project in result.scalars().all()
    ]


async def get_overview(
    session: AsyncSession, root_path: str | None
) -> MemSyncOverview:
    project_count = await session.scalar(select(func.count()).select_from(Project))
    memory_count = await session.scalar(
        select(func.count())
        .select_from(Memory)
        .where(
            Memory.deleted_at.is_(None),
            Memory.status.in_(("active", "candidate", "disputed")),
        )
    )
    event_count = await session.scalar(select(func.count()).select_from(Event))
    current_project: ProjectSummary | None = None
    if root_path is not None:
        project = await session.scalar(
            select(Project).where(Project.root_path == root_path)
        )
        if project is not None:
            current_project = ProjectSummary(
                id=str(project.id), name=project.name, root_path=project.root_path
            )
    return MemSyncOverview(
        project_count=int(project_count or 0),
        memory_count=int(memory_count or 0),
        event_count=int(event_count or 0),
        current_project=current_project,
    )


__all__ = [
    "DatabaseOperationError",
    "DatabaseStatus",
    "MemSyncOverview",
    "ProjectSummary",
    "check_database_status",
    "describe_database_error",
    "get_overview",
    "get_projects",
    "run_db_setup",
    "run_with_db",
]
