"""Project-scoped operations shared by the HTTP API and the MCP server.

Domain behaviour stays in the underlying services. This module only enforces
project ownership for by-id operations and assembles response contracts, so
both interfaces behave identically.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.database.models import Memory, ProcessingJob
from app.schemas.conflict import (
    ConflictListResponse,
    ConflictRead,
    ConflictStatus,
    MemoryEvidenceRead,
)
from app.schemas.management import (
    MAX_DETAIL_ROWS,
    ConsolidationCandidates,
    MemoryDetail,
    MemoryPage,
    ProcessingJobSummary,
    ProcessingResult,
    ProcessingStatus,
    RankedMemory,
    RetentionRecord,
    RetentionStatus,
)
from app.schemas.memory import (
    MemoryRead,
    MemoryStatus,
    MemoryTransitionRead,
    MemoryTransitionResult,
    MemoryUpdate,
    MemoryVersionRead,
)
from app.schemas.processing_job import ProcessingJobStatus
from app.services import (
    conflict_service,
    consolidation_service,
    extraction_service,
    lifecycle_service,
    memory_service,
    processing_job_service,
    retrieval_service,
)
from app.services.project_service import get_project


async def require_project_memory(
    session: AsyncSession, project_id: uuid.UUID, memory_id: uuid.UUID
) -> Memory:
    """Return a live memory of this project; anything else is "not found"."""
    await get_project(session, project_id)
    memory = await memory_service.get_memory(session, memory_id)
    if memory.project_id != project_id:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return memory


async def retrieve_page(
    session: AsyncSession,
    project_id: uuid.UUID,
    query: str | None = None,
    *,
    filters: retrieval_service.RetrievalFilters | None = None,
    limit: int = 20,
    offset: int = 0,
) -> MemoryPage:
    await get_project(session, project_id)
    result = await retrieval_service.retrieve_memories(
        session, project_id, query, filters=filters, limit=limit, offset=offset
    )
    return MemoryPage(
        project_id=project_id,
        query=query.strip() if query is not None else None,
        count=len(result.items),
        total=result.total,
        limit=result.limit,
        offset=result.offset,
        has_more=result.has_more,
        semantic_used=result.semantic_used,
        semantic_error=result.semantic_error,
        results=[
            RankedMemory(
                memory=MemoryRead.model_validate(item.memory),
                score=item.score,
                signals=item.signals,
            )
            for item in result.items
        ],
    )


async def get_memory_details(
    session: AsyncSession, project_id: uuid.UUID, memory_id: uuid.UUID
) -> MemoryDetail:
    memory = await require_project_memory(session, project_id, memory_id)
    read = MemoryRead.model_validate(memory)
    evidence = await conflict_service.list_evidence(session, memory_id)
    versions = await lifecycle_service.list_versions(
        session, memory_id, include_deleted=False
    )
    transitions = await lifecycle_service.list_transitions(
        session, memory_id, include_deleted=False
    )
    conflicts = await conflict_service.list_conflicts(
        session, project_id, memory_id=memory_id, limit=MAX_DETAIL_ROWS
    )
    return MemoryDetail(
        memory=read,
        evidence=[
            MemoryEvidenceRead.model_validate(row)
            for row in evidence[-MAX_DETAIL_ROWS:]
        ],
        versions=[
            MemoryVersionRead.model_validate(row)
            for row in versions[-MAX_DETAIL_ROWS:]
        ],
        transitions=[
            MemoryTransitionRead.model_validate(row)
            for row in transitions[-MAX_DETAIL_ROWS:]
        ],
        conflicts=conflicts,
    )


async def update_project_memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    memory_id: uuid.UUID,
    data: MemoryUpdate,
) -> MemoryRead:
    await require_project_memory(session, project_id, memory_id)
    memory = await memory_service.update_memory(session, memory_id, data)
    return MemoryRead.model_validate(memory)


async def transition_project_memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    memory_id: uuid.UUID,
    to_status: MemoryStatus,
    *,
    actor: str,
    reason: str | None = None,
    expected_version: int | None = None,
    replacement_memory_id: uuid.UUID | None = None,
) -> MemoryTransitionResult:
    await require_project_memory(session, project_id, memory_id)
    memory, transition = await lifecycle_service.transition_memory_record(
        session,
        memory_id,
        to_status,
        actor=actor,
        reason=reason,
        expected_version=expected_version,
        replacement_memory_id=replacement_memory_id,
    )
    return MemoryTransitionResult(
        memory=MemoryRead.model_validate(memory),
        transition=MemoryTransitionRead.model_validate(transition),
    )


async def get_processing_status(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    status: ProcessingJobStatus | None = None,
    limit: int = 20,
) -> ProcessingStatus:
    jobs = await processing_job_service.list_jobs(
        session, project_id=project_id, status=status, limit=limit
    )
    summaries = [ProcessingJobSummary.model_validate(job) for job in jobs]
    rows = await session.execute(
        select(ProcessingJob.status, func.count())
        .where(ProcessingJob.project_id == project_id)
        .group_by(ProcessingJob.status)
    )
    counts = {state: 0 for state in ProcessingJobStatus}
    counts.update({ProcessingJobStatus(state): total for state, total in rows.all()})
    return ProcessingStatus(project_id=project_id, counts=counts, jobs=summaries)


async def process_pending(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    worker_id: str,
    limit: int = 10,
    include_llm: bool = False,
) -> ProcessingResult:
    """Run one bounded worker pass over this project's queued extraction."""
    await get_project(session, project_id)
    workers: list[Any] = [extraction_service.process_pending_jobs]
    if include_llm:
        workers.append(extraction_service.process_pending_llm_jobs)
    passes = [
        await worker(session, worker_id, project_id=project_id, limit=limit)
        for worker in workers
    ]
    return ProcessingResult(
        project_id=project_id,
        claimed_count=sum(item.claimed_count for item in passes),
        completed_job_ids=[i for item in passes for i in item.completed_job_ids],
        failed_job_ids=[i for item in passes for i in item.failed_job_ids],
        created_memory_ids=[i for item in passes for i in item.created_memory_ids],
        fallback_job_ids=[i for item in passes for i in item.fallback_job_ids],
    )


async def list_project_conflicts(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    status: ConflictStatus | None = None,
    memory_id: uuid.UUID | None = None,
    limit: int = 100,
    offset: int = 0,
) -> ConflictListResponse:
    conflicts: list[ConflictRead] = await conflict_service.list_conflicts(
        session,
        project_id,
        status=status,
        memory_id=memory_id,
        limit=limit,
        offset=offset,
    )
    return ConflictListResponse(
        project_id=project_id, count=len(conflicts), conflicts=conflicts
    )


async def get_consolidation_candidates(
    session: AsyncSession, project_id: uuid.UUID, *, limit: int = 100
) -> ConsolidationCandidates:
    groups = await consolidation_service.find_consolidation_groups(
        session, project_id, limit=limit
    )
    return ConsolidationCandidates(
        project_id=project_id, count=len(groups), groups=groups
    )


async def get_retention_status(
    session: AsyncSession, project_id: uuid.UUID, *, limit: int = 100
) -> RetentionStatus:
    memories = await lifecycle_service.list_deleted_memories(
        session, project_id=project_id, limit=limit
    )
    records = [
        RetentionRecord(
            memory_id=memory.id,
            deleted_at=memory.deleted_at,
            deleted_by=memory.deleted_by,
            purge_after=memory.purge_after,
            purge_eligible=lifecycle_service.is_purge_eligible(memory),
        )
        for memory in memories
    ]
    return RetentionStatus(project_id=project_id, count=len(records), deleted=records)
