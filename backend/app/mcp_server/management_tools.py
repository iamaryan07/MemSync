"""Phase 2 MCP tools, registered after the original five.

Every tool is scoped to a project UUID and delegates to the same services as
the HTTP API. Deletion and permanent purge are deliberately not exposed to
agents; they remain HTTP administration.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp_server.errors import translated_tool_errors
from app.schemas.conflict import (
    ConflictDetail,
    ConflictDetectionResponse,
    ConflictListResponse,
    ConflictResolutionAction,
    ConflictResolutionResponse,
    ConflictStatus,
)
from app.schemas.consolidation import ConsolidationResult
from app.schemas.context import AssembledContext
from app.schemas.management import (
    MAX_JOB_PAGE,
    MAX_PROCESS_LIMIT,
    ConsolidationCandidates,
    MemoryDetail,
    MemoryPage,
    ProcessingResult,
    ProcessingStatus,
    RetentionStatus,
)
from app.schemas.memory import (
    MemoryCategory,
    MemoryRead,
    MemoryStatus,
    MemoryTransitionResult,
    MemoryType,
    MemoryUpdate,
)
from app.schemas.processing_job import ProcessingJobStatus
from app.schemas.llm_conflict import (
    ConflictLLMAnalysisResponse,
    ConflictLLMDetectionResponse,
)
from app.services.embedding_service import EmbeddingBackfillResult
from app.services import (
    conflict_llm_service,
    embedding_service,
    conflict_service,
    consolidation_service,
    context_service,
    management_service,
    retrieval_service,
)

#: Additive tools, in registration order.
MANAGEMENT_TOOL_NAMES: tuple[str, ...] = (
    "get_assembled_context",
    "hybrid_search",
    "get_memory_details",
    "update_memory",
    "set_memory_status",
    "get_processing_status",
    "process_pending_extraction",
    "detect_conflicts",
    "detect_conflicts_with_llm",
    "analyze_conflict",
    "embed_pending_memories",
    "list_conflicts",
    "get_conflict",
    "resolve_conflict",
    "find_consolidation_candidates",
    "consolidate_memories",
    "get_retention_status",
)

_ACTOR = "mcp"


def register_management_tools(
    server: MCPServer,
    session_scope_provider: Callable[[], AbstractAsyncContextManager[AsyncSession]],
) -> None:
    @server.tool()
    async def get_assembled_context(
        project_id: uuid.UUID,
        query: str | None = None,
        token_budget: Annotated[int, Field(ge=1, le=context_service.MAX_TOKEN_BUDGET)] | None = None,
        max_chars: Annotated[int, Field(ge=1)] | None = None,
    ) -> AssembledContext:
        """Return a compact, layered context package for the current task that
        never exceeds its token budget."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await context_service.assemble_context(
                    session,
                    project_id,
                    query,
                    token_budget=token_budget,
                    max_chars=max_chars,
                )

    @server.tool()
    async def hybrid_search(
        project_id: uuid.UUID,
        query: str | None = None,
        statuses: list[MemoryStatus] | None = None,
        memory_types: list[MemoryType] | None = None,
        categories: list[MemoryCategory] | None = None,
        source_agents: list[str] | None = None,
        min_importance: Annotated[float, Field(ge=0, le=1)] | None = None,
        min_confidence: Annotated[float, Field(ge=0, le=1)] | None = None,
        related_to: uuid.UUID | None = None,
        limit: Annotated[int, Field(ge=1, le=retrieval_service.MAX_PAGE_SIZE)] = 20,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> MemoryPage:
        """Ranked, paginated retrieval with scores and filters. Returns active
        memories unless other statuses are requested. Without a query, lists
        the filtered memories by importance, confidence and recency."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.retrieve_page(
                    session,
                    project_id,
                    query,
                    filters=retrieval_service.RetrievalFilters(
                        statuses=statuses,
                        memory_types=memory_types,
                        categories=categories,
                        source_agents=source_agents,
                        min_importance=min_importance,
                        min_confidence=min_confidence,
                        related_to=related_to,
                    ),
                    limit=limit,
                    offset=offset,
                )

    @server.tool()
    async def get_memory_details(
        project_id: uuid.UUID, memory_id: uuid.UUID
    ) -> MemoryDetail:
        """Return one memory with its evidence, versions, lifecycle history and
        conflicts."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.get_memory_details(
                    session, project_id, memory_id
                )

    @server.tool()
    async def update_memory(
        project_id: uuid.UUID,
        memory_id: uuid.UUID,
        title: Annotated[str, Field(min_length=1, max_length=500)] | None = None,
        content: Annotated[str, Field(min_length=1)] | None = None,
        memory_type: MemoryType | None = None,
        expected_version: Annotated[int, Field(ge=1)] | None = None,
        user_confirmed: bool = False,
    ) -> MemoryRead:
        """Update an existing memory, keeping the previous version. Pass
        expected_version to reject the write if someone else changed it. Set
        user_confirmed only if the user stated or approved the new text."""
        async with translated_tool_errors():
            data = MemoryUpdate(
                title=title,
                content=content,
                memory_type=memory_type,
                expected_version=expected_version,
                user_confirmed=user_confirmed,
            )
            async with session_scope_provider() as session:
                return await management_service.update_project_memory(
                    session, project_id, memory_id, data
                )

    @server.tool()
    async def set_memory_status(
        project_id: uuid.UUID,
        memory_id: uuid.UUID,
        to_status: MemoryStatus,
        expected_version: Annotated[int, Field(ge=1)] | None = None,
        reason: str | None = None,
        replacement_memory_id: uuid.UUID | None = None,
    ) -> MemoryTransitionResult:
        """Apply a validated, audited lifecycle transition, for example to
        confirm a candidate or supersede outdated knowledge."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.transition_project_memory(
                    session,
                    project_id,
                    memory_id,
                    to_status,
                    actor=_ACTOR,
                    reason=reason,
                    expected_version=expected_version,
                    replacement_memory_id=replacement_memory_id,
                )

    @server.tool()
    async def get_processing_status(
        project_id: uuid.UUID,
        status: ProcessingJobStatus | None = None,
        limit: Annotated[int, Field(ge=1, le=MAX_JOB_PAGE)] = 20,
    ) -> ProcessingStatus:
        """Inspect queued and finished extraction jobs."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.get_processing_status(
                    session, project_id, status=status, limit=limit
                )

    @server.tool()
    async def process_pending_extraction(
        project_id: uuid.UUID,
        limit: Annotated[int, Field(ge=1, le=MAX_PROCESS_LIMIT)] = 10,
        include_llm: bool = False,
    ) -> ProcessingResult:
        """Process this project's pending extraction jobs. LLM jobs run only
        when include_llm is true and may be slow."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.process_pending(
                    session,
                    project_id,
                    worker_id=f"{_ACTOR}-{uuid.uuid4().hex[:12]}",
                    limit=limit,
                    include_llm=include_llm,
                )

    @server.tool()
    async def detect_conflicts(
        project_id: uuid.UUID,
        memory_id: uuid.UUID | None = None,
        auto_resolve: bool = True,
    ) -> ConflictDetectionResponse:
        """Detect contradicting memories. Both sides are preserved; only
        verified changes are resolved automatically."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await conflict_service.detect_conflicts(
                    session,
                    project_id,
                    memory_id=memory_id,
                    auto_resolve=auto_resolve,
                )

    @server.tool()
    async def detect_conflicts_with_llm(
        project_id: uuid.UUID,
    ) -> ConflictLLMDetectionResponse:
        """Ask the configured LLM about reworded contradictions. Slow. Found
        pairs are only marked disputed; nothing is resolved."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await conflict_llm_service.detect_conflicts_with_llm(
                    session, project_id
                )

    @server.tool()
    async def analyze_conflict(
        project_id: uuid.UUID, conflict_id: uuid.UUID
    ) -> ConflictLLMAnalysisResponse:
        """Get the configured LLM's validated, advisory opinion on a conflict.
        Nothing is changed; apply a decision with resolve_conflict."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await conflict_llm_service.analyze_conflict_with_llm(
                    session, conflict_id, project_id=project_id
                )

    @server.tool()
    async def embed_pending_memories(
        project_id: uuid.UUID,
        limit: Annotated[
            int, Field(ge=1, le=embedding_service.MAX_BACKFILL_LIMIT)
        ] = 100,
    ) -> EmbeddingBackfillResult:
        """Embed memories that have no vector for the configured provider."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await embedding_service.embed_pending_memories(
                    session, project_id, limit=limit
                )

    @server.tool()
    async def list_conflicts(
        project_id: uuid.UUID,
        status: ConflictStatus | None = None,
        memory_id: uuid.UUID | None = None,
        limit: Annotated[int, Field(ge=1, le=conflict_service.MAX_LIST_LIMIT)] = 100,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> ConflictListResponse:
        """List a project's conflicts, newest first."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.list_project_conflicts(
                    session,
                    project_id,
                    status=status,
                    memory_id=memory_id,
                    limit=limit,
                    offset=offset,
                )

    @server.tool()
    async def get_conflict(
        project_id: uuid.UUID, conflict_id: uuid.UUID
    ) -> ConflictDetail:
        """Return one conflict with both memories and their provenance."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await conflict_service.inspect_conflict(
                    session, conflict_id, project_id=project_id
                )

    @server.tool()
    async def resolve_conflict(
        project_id: uuid.UUID,
        conflict_id: uuid.UUID,
        action: ConflictResolutionAction,
        expected_version: Annotated[int, Field(ge=1)] | None = None,
        expected_older_version: Annotated[int, Field(ge=1)] | None = None,
        expected_newer_version: Annotated[int, Field(ge=1)] | None = None,
        reason: str | None = None,
    ) -> ConflictResolutionResponse:
        """Resolve an open conflict. Use only when the correct knowledge is
        established; stale expected versions are rejected."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await conflict_service.resolve_conflict(
                    session,
                    conflict_id,
                    action,
                    project_id=project_id,
                    expected_version=expected_version,
                    expected_older_version=expected_older_version,
                    expected_newer_version=expected_newer_version,
                    actor=_ACTOR,
                    reason=reason,
                )

    @server.tool()
    async def find_consolidation_candidates(
        project_id: uuid.UUID,
        limit: Annotated[int, Field(ge=1, le=100)] = 100,
    ) -> ConsolidationCandidates:
        """List groups of memories that state the same knowledge (read-only)."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.get_consolidation_candidates(
                    session, project_id, limit=limit
                )

    @server.tool()
    async def consolidate_memories(
        project_id: uuid.UUID,
        memory_ids: list[uuid.UUID],
        expected_versions: dict[uuid.UUID, int] | None = None,
        reason: str | None = None,
    ) -> ConsolidationResult:
        """Merge compatible memories into one, preserving the originals and
        their evidence. Incompatible memories are rejected."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await consolidation_service.consolidate_memories(
                    session,
                    project_id,
                    memory_ids,
                    expected_versions=expected_versions,
                    actor=_ACTOR,
                    reason=reason,
                )

    @server.tool()
    async def get_retention_status(
        project_id: uuid.UUID,
        limit: Annotated[int, Field(ge=1, le=1000)] = 100,
    ) -> RetentionStatus:
        """List user-deleted memories awaiting purge (identifiers and dates
        only, never their content)."""
        async with translated_tool_errors():
            async with session_scope_provider() as session:
                return await management_service.get_retention_status(
                    session, project_id, limit=limit
                )
