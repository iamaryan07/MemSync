"""Service-backed hook ingestion shared by agent adapters.

A hook process is started by the agent (for example by Claude Code). It reads
one JSON payload from stdin, translates it with an adapter, resolves the
project from the working directory, records useful events and optionally emits
bounded project context for injection. Hook failures are non-blocking for the
agent: the command reports a readable, secret-free error on stderr and exits 1.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.base import AgentAdapter
from app.core.config import get_settings
from app.core.exceptions import (
    DATABASE_EXCEPTIONS,
    ConflictError,
    InvalidDataError,
    MemSyncError,
)
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.connection import create_database_engine
from app.schemas.event import EventCreate
from app.schemas.project import ProjectCreate
from app.schemas.session import SessionCreate
from app.services import (
    agent_service,
    context_service,
    event_service,
    project_service,
    session_service,
)

logger = get_logger(__name__)

HOOK_CONTEXT_MEMORY_LIMIT = 20
HOOK_CONTEXT_EVENT_LIMIT = 5
#: Character ceiling on injected context, on top of the token budget.
HOOK_CONTEXT_MAX_CHARS = 6000
HOOK_OPERATION_TIMEOUT_SECONDS = 8.0
HOOK_DB_POOL_SIZE = 1

_URL_CREDENTIALS = re.compile(r"(://)[^@\s/]+@")
_HOOK_DB_EXCEPTIONS: tuple[type[BaseException], ...] = (
    SQLAlchemyError,
    asyncpg.PostgresError,
    *DATABASE_EXCEPTIONS,
)


class HookExecutionError(MemSyncError):
    """Raised when a hook cannot be processed due to runtime infrastructure."""


@dataclass(frozen=True)
class HookOutcome:
    """Result of processing one agent hook payload."""

    hook_name: str | None = None
    project_id: uuid.UUID | None = None
    project_name: str | None = None
    session_id: uuid.UUID | None = None
    event_ids: tuple[str, ...] = ()
    created_event_ids: tuple[str, ...] = ()
    output: dict[str, Any] | None = None
    ignored: bool = False


def format_hook_error(exc: BaseException) -> str:
    """Return a one-line, credential-free description of a hook failure."""
    if isinstance(exc, MemSyncError):
        base: BaseException = exc
    else:
        base = exc
        seen: set[int] = set()
        while True:
            seen.add(id(base))
            if base.__cause__ is not None and id(base.__cause__) not in seen:
                base = base.__cause__
                continue
            if base.__context__ is not None and id(base.__context__) not in seen:
                base = base.__context__
                continue
            break

    raw = " ".join(str(base).split()) or "no additional details"
    raw = _URL_CREDENTIALS.sub(r"\1***@", raw)
    raw = redact_text(raw)
    if len(raw) > 300:
        raw = raw[:297] + "..."
    if isinstance(exc, MemSyncError):
        return raw
    return f"{base.__class__.__name__}: {raw}"


def resolve_project_root(cwd: str | None) -> Path:
    """Resolve a hook working directory to its Git repository root."""
    candidate = Path(cwd).expanduser() if cwd and cwd.strip() else Path.cwd()
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise InvalidDataError(
            f"Could not resolve hook working directory {cwd!r}: {exc}"
        ) from exc
    if not resolved.exists() or not resolved.is_dir():
        raise InvalidDataError(f"Hook working directory does not exist: {resolved}")

    try:
        completed = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return resolved
    if completed.returncode == 0 and completed.stdout.strip():
        try:
            return Path(completed.stdout.strip()).resolve()
        except OSError:  # pragma: no cover - defensive
            return resolved
    return resolved


async def _get_or_create_project(
    session: AsyncSession, root_path: str
) -> tuple[uuid.UUID, str]:
    project = await project_service.get_project_by_root_path(session, root_path)
    if project is None:
        name = Path(root_path).name or root_path
        try:
            project = await project_service.create_project(
                session, ProjectCreate(name=name, root_path=root_path)
            )
        except ConflictError:
            project = await project_service.get_project_by_root_path(
                session, root_path
            )
            if project is None:  # pragma: no cover - race cleanup
                raise
    return project.id, project.name


async def _get_or_create_session(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    agent_identifier: str,
    external_session_id: str,
    started_at: datetime,
    metadata: dict[str, Any],
) -> uuid.UUID:
    agent = await agent_service.get_agent_by_name(session, agent_identifier)
    agent_id = agent.id
    existing = await session_service.find_session_by_external_id(
        session, project_id, agent_id, external_session_id
    )
    if existing is not None:
        return existing.id
    try:
        created = await session_service.create_session(
            session,
            SessionCreate(
                project_id=project_id,
                agent=agent_identifier,
                external_session_id=external_session_id,
                started_at=started_at,
                metadata=metadata,
            ),
        )
        return created.id
    except ConflictError:
        existing = await session_service.find_session_by_external_id(
            session, project_id, agent_id, external_session_id
        )
        if existing is None:  # pragma: no cover - race cleanup
            raise
        return existing.id


async def process_hook(
    adapter: AgentAdapter,
    payload: Mapping[str, Any],
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> HookOutcome:
    """Translate and persist one hook payload using ``session``.

    Translating and persisting are separated so tests and future adapters can
    reuse the same service-backed runner.
    """
    result = adapter.translate_hook(payload, now=now)
    if result is None:
        return HookOutcome(ignored=True)

    root = resolve_project_root(result.cwd)
    root_path = str(root)
    project_id, project_name = await _get_or_create_project(session, root_path)
    timestamp = now or datetime.now(timezone.utc)
    started_at = result.events[0].timestamp if result.events else timestamp

    session_id = await _get_or_create_session(
        session,
        project_id=project_id,
        agent_identifier=adapter.agent,
        external_session_id=result.session_external_id,
        started_at=started_at,
        metadata={"project_root": root_path},
    )

    output: dict[str, Any] | None = None
    if result.include_context:
        settings = get_settings()
        context = await context_service.assemble_context(
            session,
            project_id,
            token_budget=settings.hook_context_token_budget,
            max_chars=HOOK_CONTEXT_MAX_CHARS,
            layer_limit=HOOK_CONTEXT_MEMORY_LIMIT,
            event_limit=HOOK_CONTEXT_EVENT_LIMIT,
            settings=settings,
        )
        if context.text:  # a tiny budget injects nothing
            output = {
                "hookSpecificOutput": {
                    "hookEventName": result.hook_name,
                    "additionalContext": context.text,
                }
            }

    event_ids: list[str] = []
    created_ids: list[str] = []
    for draft in result.events:
        event, created = await event_service.record_event(
            session,
            EventCreate(
                event_id=draft.event_id,
                project_id=project_id,
                session_id=session_id,
                agent=adapter.agent,
                event_type=draft.event_type,
                payload=draft.payload,
                timestamp=draft.timestamp,
            ),
        )
        event_ids.append(event.event_id)
        if created:
            created_ids.append(event.event_id)

    return HookOutcome(
        hook_name=result.hook_name,
        project_id=project_id,
        project_name=project_name,
        session_id=session_id,
        event_ids=tuple(event_ids),
        created_event_ids=tuple(created_ids),
        output=output,
    )


def run_hook(
    adapter: AgentAdapter,
    payload: Mapping[str, Any],
    *,
    timeout: float = HOOK_OPERATION_TIMEOUT_SECONDS,
) -> HookOutcome:
    """Run :func:`process_hook` in an isolated engine/session for a hook process."""
    database_url = get_settings().resolved_database_url

    async def _runner() -> HookOutcome:
        engine = create_database_engine(
            database_url, pool_size=HOOK_DB_POOL_SIZE, max_overflow=0
        )
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as session:
                return await process_hook(adapter, payload, session)
        finally:
            await engine.dispose()

    try:
        return asyncio.run(asyncio.wait_for(_runner(), timeout=timeout))
    except MemSyncError:
        raise
    except TimeoutError as exc:
        raise HookExecutionError(
            f"Timed out after {timeout:g}s while processing the hook."
        ) from exc
    except _HOOK_DB_EXCEPTIONS as exc:
        logger.warning(
            "Hook database operation failed (%s)", exc.__class__.__name__
        )
        raise HookExecutionError(
            "MemSync database is unavailable. Check that PostgreSQL is running "
            "(`docker compose up -d`) and migrated (`memsync db setup`). "
            + format_hook_error(exc)
        ) from exc


__all__ = [
    "HOOK_CONTEXT_EVENT_LIMIT",
    "HOOK_CONTEXT_MAX_CHARS",
    "HOOK_CONTEXT_MEMORY_LIMIT",
    "HookExecutionError",
    "HookOutcome",
    "format_hook_error",
    "process_hook",
    "resolve_project_root",
    "run_hook",
]
