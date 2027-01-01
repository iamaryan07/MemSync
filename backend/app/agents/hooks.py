"""Service-backed hook ingestion shared by agent adapters.

A hook process is started by the agent (for example by Claude Code). It reads
one JSON payload from stdin, translates it with an adapter, resolves the
project from the working directory, records useful events and optionally emits
bounded project context for injection. Hook failures are non-blocking for the
agent: the command reports a readable, secret-free error on stderr and exits 1.

Every hook runs against a deadline derived from the timeout MemSync installs for
it. Events and their durable extraction jobs are committed first; deterministic
extraction then uses only the time that is left. ``Stop`` and ``SessionEnd``
drain the backlog. LLM extraction jobs are never processed here.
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
from app.agents.hook_timeouts import CLAUDE_HOOK_TIMEOUTS, CODEX_HOOK_TIMEOUTS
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
    embedding_service,
    event_service,
    lifecycle_service,
    extraction_service,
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
#: Codex truncates hook output above roughly this many tokens.
HOOK_CONTEXT_TOKEN_CEILING = 2500
#: Part of the agent's timeout taken by process start-up and shutdown.
HOOK_STARTUP_MARGIN_SECONDS = 1.4
#: Kept free after extraction to close the database and write the output.
HOOK_SHUTDOWN_RESERVE_SECONDS = 0.4
#: Hooks marking the end of a turn or session, where the backlog is drained.
HOOK_DRAIN_EVENTS = frozenset({"Stop", "SessionEnd"})
HOOK_DRAIN_JOB_LIMIT = 100

_HOOK_TIMEOUTS = {"claude": CLAUDE_HOOK_TIMEOUTS, "codex": CODEX_HOOK_TIMEOUTS}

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


def hook_time_budget(agent: str, hook_name: str | None) -> float:
    """Seconds one hook may spend working before the agent would kill it."""
    installed = _HOOK_TIMEOUTS.get(agent, {}).get(hook_name or "")
    if installed is None:
        return HOOK_OPERATION_TIMEOUT_SECONDS
    return min(HOOK_OPERATION_TIMEOUT_SECONDS, installed - HOOK_STARTUP_MARGIN_SECONDS)


def resolve_project_root(cwd: str | None, *, timeout: float = 5.0) -> Path:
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
            timeout=timeout,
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


async def _expire_due(session: AsyncSession, project_id: uuid.UUID) -> None:
    """Expire stale memories before they are injected; never fail the hook."""
    try:
        await lifecycle_service.expire_due_memories(
            session, project_id=project_id, limit=100
        )
    except Exception as exc:
        logger.warning("Hook expiration skipped: %s", format_hook_error(exc))
        await session.rollback()


async def _context_output(
    session: AsyncSession, project_id: uuid.UUID, hook_name: str
) -> dict[str, Any] | None:
    """Build the injection output; a failure never stops event capture."""
    try:
        settings = get_settings()
        context = await context_service.assemble_context(
            session,
            project_id,
            token_budget=min(
                settings.hook_context_token_budget, HOOK_CONTEXT_TOKEN_CEILING
            ),
            max_chars=HOOK_CONTEXT_MAX_CHARS,
            layer_limit=HOOK_CONTEXT_MEMORY_LIMIT,
            event_limit=HOOK_CONTEXT_EVENT_LIMIT,
            settings=settings,
        )
    except Exception as exc:
        logger.warning("Hook context unavailable: %s", format_hook_error(exc))
        await session.rollback()
        return None
    if not context.text:  # a tiny budget injects nothing
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": hook_name,
            "additionalContext": context.text,
        }
    }


async def _extract_within(
    session: AsyncSession, project_id: uuid.UUID, hook_name: str, deadline: float
) -> None:
    """Process durable deterministic jobs in the time left before ``deadline``.

    Running out of time or failing leaves the jobs durable for a later hook or
    worker; it never fails the hook.
    """
    remaining = (
        deadline - asyncio.get_running_loop().time() - HOOK_SHUTDOWN_RESERVE_SECONDS
    )
    if remaining <= 0:
        return
    limit = (
        HOOK_DRAIN_JOB_LIMIT
        if hook_name in HOOK_DRAIN_EVENTS
        else extraction_service.DEFAULT_PENDING_JOB_LIMIT
    )
    async def _work() -> None:
        result = await extraction_service.run_inline_extraction(
            session,
            project_id=project_id,
            limit=limit,
            # Stop claiming early so the job in progress can finish.
            time_budget_seconds=remaining * 0.7,
        )
        # Only at the end of a turn or session: a provider call is slow.
        if result is not None and hook_name in HOOK_DRAIN_EVENTS:
            await embedding_service.embed_memories_best_effort(
                session, result.created_memory_ids
            )

    try:
        await asyncio.wait_for(
            _work(),
            timeout=remaining,
        )
    except Exception as exc:
        logger.warning(
            "Hook extraction deferred (%s); jobs remain queued.",
            exc.__class__.__name__,
        )


async def process_hook(
    adapter: AgentAdapter,
    payload: Mapping[str, Any],
    session: AsyncSession,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
) -> HookOutcome:
    """Translate and persist one hook payload using ``session``.

    Translating and persisting are separated so tests and future adapters can
    reuse the same service-backed runner. ``deadline`` is an event-loop time;
    it defaults to the budget of this agent's hook.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = adapter.translate_hook(payload, now=now)
    if result is None:
        return HookOutcome(ignored=True)

    if deadline is None:
        deadline = started + hook_time_budget(adapter.agent, result.hook_name)
    root = resolve_project_root(
        result.cwd, timeout=max(0.5, (deadline - loop.time()) / 2)
    )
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
        await _expire_due(session, project_id)
        output = await _context_output(session, project_id, result.hook_name)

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
            process_inline=False,
        )
        event_ids.append(event.event_id)
        if created:
            created_ids.append(event.event_id)

    if created_ids or result.hook_name in HOOK_DRAIN_EVENTS:
        await _extract_within(session, project_id, result.hook_name, deadline)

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
    timeout: float | None = None,
) -> HookOutcome:
    """Run :func:`process_hook` in an isolated engine/session for a hook process."""
    database_url = get_settings().resolved_database_url
    if timeout is None:
        hook_name = payload.get("hook_event_name")
        timeout = hook_time_budget(
            adapter.agent, hook_name.strip() if isinstance(hook_name, str) else None
        )

    async def _runner() -> HookOutcome:
        engine = create_database_engine(
            database_url, pool_size=HOOK_DB_POOL_SIZE, max_overflow=0
        )
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            async with factory() as session:
                return await process_hook(
                    adapter, payload, session, deadline=deadline
                )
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
    "HOOK_CONTEXT_TOKEN_CEILING",
    "HOOK_DRAIN_EVENTS",
    "HOOK_DRAIN_JOB_LIMIT",
    "HookExecutionError",
    "HookOutcome",
    "format_hook_error",
    "hook_time_budget",
    "process_hook",
    "resolve_project_root",
    "run_hook",
]
