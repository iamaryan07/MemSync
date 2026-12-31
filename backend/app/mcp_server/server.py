"""MemSync MCP server exposing the core memory engine to coding agents.

The server is intentionally separate from the FastAPI HTTP server: it speaks
the Model Context Protocol over stdio (the process's stdout carries only MCP
JSON-RPC messages; all MemSync logging goes to stderr). Every tool delegates
to the service layer and runs in its own database session/transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.core.exceptions import (
    DATABASE_EXCEPTIONS,
    ConfigurationError,
    ConflictError,
    InvalidDataError,
    NotFoundError,
)
from app.core.logging import get_logger, setup_logging
from app.database.connection import session_scope
from app.mcp_server.models import MemorySearchResult, RecentActivityResult
from app.schemas.context import ProjectContext
from app.schemas.event import EventCreate, EventRead, EventRecordResponse, EventType
from app.schemas.memory import MemoryCreate, MemoryRead, MemoryType
from app.services import event_service, memory_service

logger = get_logger(__name__)

SessionScopeProvider = Callable[[], AbstractAsyncContextManager[AsyncSession]]

#: The exact MCP tools exposed by MemSync, in registration order.
TOOL_NAMES: tuple[str, ...] = (
    "get_project_context",
    "search_memory",
    "save_memory",
    "record_event",
    "get_recent_activity",
)

SERVER_INSTRUCTIONS = (
    "MemSync is a local-first shared memory engine for coding agents. All tools are "
    "scoped to a registered project UUID. Use get_project_context or search_memory to "
    "recall project knowledge, save_memory to explicitly store durable decisions or "
    "notes, record_event to append a useful universal event, and get_recent_activity "
    "to inspect the latest stored events. Obvious secrets in memory text and event "
    "payloads are redacted before persistence."
)


@asynccontextmanager
async def _translated_tool_errors() -> AsyncIterator[None]:
    """Convert domain/infrastructure failures into clear MCP ``ToolError``s.

    Anticipated failures reach the client as ``isError: true`` with a readable
    message. Unexpected bugs are left to the SDK, which returns a generic error
    to the client and logs the details locally.
    """
    try:
        yield
    except ToolError:
        raise
    except (NotFoundError, ConflictError, InvalidDataError) as exc:
        raise ToolError(str(exc) or "Request failed.") from exc
    except ValidationError as exc:
        # Field locations and messages only: never echo submitted values.
        details = "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', ())) or 'input'}: "
            f"{error.get('msg', 'Invalid value')}"
            for error in exc.errors()
        )
        raise ToolError(f"Invalid input: {details}") from exc
    except ConfigurationError as exc:
        logger.error("MemSync configuration error during MCP tool call")
        raise ToolError(
            "MemSync is not configured correctly. Check the database configuration."
        ) from exc
    except DATABASE_EXCEPTIONS as exc:
        logger.error(
            "Database unavailable during MCP tool call (%s)", exc.__class__.__name__
        )
        raise ToolError(
            "Database is unavailable. Check that PostgreSQL is running and migrated."
        ) from exc


def create_mcp_server(
    session_scope_provider: SessionScopeProvider = session_scope,
) -> MCPServer:
    """Build the MemSync MCP server with its five tools registered.

    ``session_scope_provider`` yields async database sessions; tests inject a
    provider bound to the transactional test session.
    """
    server = MCPServer(
        name="memsync",
        title="MemSync",
        description="Local-first shared memory engine for AI coding agents.",
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        log_level=None,
    )

    @server.tool()
    async def get_project_context(
        project_id: uuid.UUID,
        memory_limit: Annotated[
            int, Field(ge=1, le=memory_service.MAX_CONTEXT_MEMORIES)
        ] = memory_service.DEFAULT_CONTEXT_MEMORIES,
        event_limit: Annotated[
            int, Field(ge=0, le=memory_service.MAX_CONTEXT_EVENTS)
        ] = memory_service.DEFAULT_CONTEXT_EVENTS,
        memory_type: MemoryType | None = None,
    ) -> ProjectContext:
        """Return bounded context for one project: project details, most
        relevant memories, recent events and project totals. Never includes other
        projects' data."""
        async with _translated_tool_errors():
            async with session_scope_provider() as session:
                return await memory_service.get_project_context(
                    session,
                    project_id,
                    memory_limit=memory_limit,
                    event_limit=event_limit,
                    memory_type=memory_type,
                )

    @server.tool()
    async def search_memory(
        project_id: uuid.UUID,
        query: Annotated[
            str,
            Field(
                min_length=1,
                description=(
                    "Search terms; every whitespace-separated term must match the "
                    "title or content (case-insensitive, literal substring)."
                ),
            ),
        ],
        memory_type: MemoryType | None = None,
        limit: Annotated[
            int, Field(ge=1, le=memory_service.MAX_SEARCH_LIMIT)
        ] = memory_service.DEFAULT_SEARCH_LIMIT,
    ) -> MemorySearchResult:
        """Search memories in one project. Every query word must match (literally
        or as a word stem); if embeddings are configured, semantically similar
        memories are included too. Results are ordered by relevance."""
        async with _translated_tool_errors():
            async with session_scope_provider() as session:
                memories = await memory_service.search_memory(
                    session,
                    project_id,
                    query,
                    memory_type=memory_type,
                    limit=limit,
                )
                items = [MemoryRead.model_validate(memory) for memory in memories]
                return MemorySearchResult(
                    project_id=project_id,
                    query=query.strip(),
                    count=len(items),
                    memories=items,
                )

    @server.tool()
    async def save_memory(
        project_id: uuid.UUID,
        title: Annotated[str, Field(min_length=1, max_length=500)],
        content: Annotated[str, Field(min_length=1)],
        memory_type: MemoryType = MemoryType.NOTE,
        source_agent: str | None = None,
        source_event_id: uuid.UUID | None = None,
    ) -> MemoryRead:
        """Explicitly save a memory in a project. The memory is independent of
        the agent that created it; provenance (source agent and/or source event)
        is preserved and obvious secrets are redacted before storage."""
        async with _translated_tool_errors():
            async with session_scope_provider() as session:
                memory = await memory_service.create_memory(
                    session,
                    MemoryCreate(
                        project_id=project_id,
                        title=title,
                        content=content,
                        memory_type=memory_type,
                        source_agent=source_agent,
                        source_event_id=source_event_id,
                    ),
                )
                return MemoryRead.model_validate(memory)

    @server.tool()
    async def record_event(
        project_id: uuid.UUID,
        agent: Annotated[
            str,
            Field(
                min_length=1,
                max_length=50,
                description="Registered agent slug, e.g. 'claude' or 'codex'.",
            ),
        ],
        event_type: EventType,
        payload: dict[str, Any] | None = None,
        event_id: Annotated[
            str,
            Field(
                min_length=1,
                max_length=200,
                description=(
                    "Idempotency key. Re-submitting the same event_id within a project "
                    "returns the original event with created=false. Generated when omitted."
                ),
            ),
        ]
        | None = None,
        session_id: uuid.UUID | None = None,
        timestamp: datetime | None = None,
    ) -> EventRecordResponse:
        """Record one useful universal project event (not raw terminal output).
        Duplicate event_ids are ignored idempotently; obvious secrets in the
        payload are redacted before persistence."""
        async with _translated_tool_errors():
            data = EventCreate(
                event_id=event_id or event_service.generate_event_id(),
                project_id=project_id,
                session_id=session_id,
                agent=agent,
                event_type=event_type,
                payload=payload if payload is not None else {},
                timestamp=timestamp or datetime.now(timezone.utc),
            )
            async with session_scope_provider() as session:
                event, created = await event_service.record_event(session, data)
                return EventRecordResponse(
                    event=EventRead.model_validate(event),
                    created=created,
                )

    @server.tool()
    async def get_recent_activity(
        project_id: uuid.UUID,
        limit: Annotated[
            int, Field(ge=1, le=event_service.MAX_LIST_LIMIT)
        ] = 20,
        event_type: EventType | None = None,
        agent: str | None = None,
        session_id: uuid.UUID | None = None,
    ) -> RecentActivityResult:
        """Return the most recent stored events for one project, newest first,
        optionally filtered by event type, agent slug or session."""
        async with _translated_tool_errors():
            async with session_scope_provider() as session:
                events = await event_service.list_events(
                    session,
                    project_id,
                    session_id=session_id,
                    event_type=event_type,
                    agent=agent,
                    limit=limit,
                )
                items = [EventRead.model_validate(event) for event in events]
                return RecentActivityResult(
                    project_id=project_id,
                    count=len(items),
                    events=items,
                )

    return server


def main() -> None:
    """Run the MemSync MCP server over stdio (stdout is reserved for MCP)."""
    setup_logging()
    server = create_mcp_server()
    server.run("stdio")


__all__ = ["SessionScopeProvider", "TOOL_NAMES", "create_mcp_server", "main"]
