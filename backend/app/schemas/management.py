"""Contracts of the Phase 2 management surface shared by HTTP and MCP."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import ORMBaseModel
from app.schemas.conflict import ConflictRead, MemoryEvidenceRead
from app.schemas.consolidation import ConsolidationGroup
from app.schemas.memory import MemoryRead, MemoryTransitionRead, MemoryVersionRead
from app.schemas.processing_job import ProcessingJobStatus

#: Newest versions/transitions/evidence/conflicts returned by memory details.
MAX_DETAIL_ROWS = 100
MAX_JOB_PAGE = 100
MAX_PROCESS_LIMIT = 100


class RankedMemory(BaseModel):
    memory: MemoryRead
    score: float
    signals: dict[str, float]


class MemoryPage(BaseModel):
    """One ranked page of hybrid retrieval."""

    project_id: uuid.UUID
    query: str | None
    count: int
    #: Ranked candidates, bounded by the retrieval candidate limit.
    total: int
    limit: int
    offset: int
    has_more: bool
    semantic_used: bool
    semantic_error: str | None
    results: list[RankedMemory]


class MemoryDetail(BaseModel):
    """A memory with its provenance and lifecycle history."""

    memory: MemoryRead
    evidence: list[MemoryEvidenceRead]
    versions: list[MemoryVersionRead]
    transitions: list[MemoryTransitionRead]
    conflicts: list[ConflictRead]


class ProcessingJobSummary(ORMBaseModel):
    """Job state without its payload or lease fencing token."""

    id: uuid.UUID
    job_type: str
    status: ProcessingJobStatus
    attempts: int
    retry_count: int
    max_attempts: int
    last_error: str | None
    next_retry_at: datetime | None
    processing_started_at: datetime | None
    processing_finished_at: datetime | None
    lease_expires_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ProcessingStatus(BaseModel):
    project_id: uuid.UUID
    #: Totals for every status, independent of the listed page.
    counts: dict[ProcessingJobStatus, int]
    jobs: list[ProcessingJobSummary]


class ProcessPendingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=10, ge=1, le=MAX_PROCESS_LIMIT)
    #: Also run queued LLM extraction jobs (may be slow).
    include_llm: bool = False


class ProcessingResult(BaseModel):
    project_id: uuid.UUID
    claimed_count: int
    completed_job_ids: list[uuid.UUID]
    failed_job_ids: list[uuid.UUID]
    created_memory_ids: list[uuid.UUID]
    #: LLM jobs that fell back to deterministic extraction.
    fallback_job_ids: list[uuid.UUID]


class ConsolidationCandidates(BaseModel):
    project_id: uuid.UUID
    count: int
    groups: list[ConsolidationGroup]


class ConsolidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_ids: list[uuid.UUID]
    expected_versions: dict[uuid.UUID, int] | None = None
    actor: str = Field(default="api", min_length=1, max_length=100)
    reason: str | None = None


class RetentionRecord(BaseModel):
    """Retention state of a user-deleted memory; never its content."""

    memory_id: uuid.UUID
    deleted_at: datetime
    deleted_by: str | None
    purge_after: datetime | None
    purge_eligible: bool


class RetentionStatus(BaseModel):
    project_id: uuid.UUID
    count: int
    deleted: list[RetentionRecord]


class MemoryListing(BaseModel):
    """One page of an administrative (unranked) memory listing."""

    project_id: uuid.UUID
    total: int
    limit: int
    offset: int
    items: list[MemoryRead]


class MemoryStats(BaseModel):
    """Project totals. Memory counts exclude user-deleted records."""

    project_id: uuid.UUID
    memory_revision: int
    total: int
    by_status: dict[str, int]
    by_category: dict[str, int]
    by_type: dict[str, int]
    #: Embedded memories per "provider/model".
    embedded: dict[str, int]
    open_conflicts: int
    deleted_retained: int
    purge_eligible: int
    jobs: dict[ProcessingJobStatus, int]
