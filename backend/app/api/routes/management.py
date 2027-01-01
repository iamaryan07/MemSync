"""Phase 2 endpoints: context, retrieval, provenance, processing, conflicts,
consolidation and retention. Everything is scoped to the project in the path.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.connection import get_db_session
from app.schemas.conflict import (
    ConflictDetail,
    ConflictDetectionResponse,
    ConflictDetectRequest,
    ConflictListResponse,
    ConflictResolutionResponse,
    ConflictResolveRequest,
    ConflictStatus,
)
from app.schemas.consolidation import ConsolidationResult, ProjectConsolidationResponse
from app.schemas.context import AssembledContext
from app.schemas.llm_conflict import (
    ConflictLLMAnalysisResponse,
    ConflictLLMDetectionResponse,
)
from app.schemas.management import (
    MAX_JOB_PAGE,
    ConsolidateRequest,
    ConsolidationCandidates,
    MemoryDetail,
    MemoryPage,
    ProcessingResult,
    ProcessingStatus,
    ProcessPendingRequest,
    RetentionStatus,
)
from app.schemas.memory import MemoryCategory, MemoryStatus, MemoryType
from app.schemas.processing_job import ProcessingJobStatus
from app.services import (
    conflict_llm_service,
    conflict_service,
    consolidation_service,
    context_service,
    embedding_service,
    management_service,
    retrieval_service,
)
from app.services.embedding_service import EmbeddingBackfillResult

router = APIRouter(prefix="/projects/{project_id}", tags=["management"])


@router.get("/context/assembled", response_model=AssembledContext)
async def assemble_context(
    project_id: uuid.UUID,
    q: str | None = Query(default=None, description="Current task, used for ordering"),
    token_budget: int | None = Query(default=None, ge=1, le=context_service.MAX_TOKEN_BUDGET),
    max_chars: int | None = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db_session),
) -> AssembledContext:
    return await context_service.assemble_context(
        db, project_id, q, token_budget=token_budget, max_chars=max_chars
    )


@router.get("/memories/retrieve", response_model=MemoryPage)
async def retrieve_memories(
    project_id: uuid.UUID,
    q: str | None = None,
    status: list[MemoryStatus] | None = Query(default=None),
    memory_type: list[MemoryType] | None = Query(default=None),
    category: list[MemoryCategory] | None = Query(default=None),
    source_agent: list[str] | None = Query(default=None),
    min_importance: float | None = Query(default=None, ge=0, le=1),
    min_confidence: float | None = Query(default=None, ge=0, le=1),
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    updated_after: datetime | None = None,
    updated_before: datetime | None = None,
    related_to: uuid.UUID | None = None,
    limit: int = Query(default=20, ge=1, le=retrieval_service.MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db_session),
) -> MemoryPage:
    filters = retrieval_service.RetrievalFilters(
        statuses=status,
        memory_types=memory_type,
        categories=category,
        source_agents=source_agent,
        min_importance=min_importance,
        min_confidence=min_confidence,
        created_after=created_after,
        created_before=created_before,
        updated_after=updated_after,
        updated_before=updated_before,
        related_to=related_to,
    )
    return await management_service.retrieve_page(
        db, project_id, q, filters=filters, limit=limit, offset=offset
    )


@router.get("/memories/{memory_id}/details", response_model=MemoryDetail)
async def get_memory_details(
    project_id: uuid.UUID,
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> MemoryDetail:
    return await management_service.get_memory_details(db, project_id, memory_id)


@router.get("/processing", response_model=ProcessingStatus)
async def get_processing_status(
    project_id: uuid.UUID,
    status: ProcessingJobStatus | None = None,
    limit: int = Query(default=20, ge=1, le=MAX_JOB_PAGE),
    db: AsyncSession = Depends(get_db_session),
) -> ProcessingStatus:
    return await management_service.get_processing_status(
        db, project_id, status=status, limit=limit
    )


@router.post("/processing/run", response_model=ProcessingResult)
async def process_pending(
    project_id: uuid.UUID,
    payload: ProcessPendingRequest | None = None,
    db: AsyncSession = Depends(get_db_session),
) -> ProcessingResult:
    request = payload or ProcessPendingRequest()
    return await management_service.process_pending(
        db,
        project_id,
        worker_id=f"api-{uuid.uuid4().hex[:12]}",
        limit=request.limit,
        include_llm=request.include_llm,
    )


@router.post("/conflicts/detect", response_model=ConflictDetectionResponse)
async def detect_conflicts(
    project_id: uuid.UUID,
    payload: ConflictDetectRequest | None = None,
    db: AsyncSession = Depends(get_db_session),
) -> ConflictDetectionResponse:
    request = payload or ConflictDetectRequest()
    return await conflict_service.detect_conflicts(
        db,
        project_id,
        memory_id=request.memory_id,
        auto_resolve=request.auto_resolve,
    )


@router.post("/conflicts/detect-llm", response_model=ConflictLLMDetectionResponse)
async def detect_conflicts_with_llm(
    project_id: uuid.UUID, db: AsyncSession = Depends(get_db_session)
) -> ConflictLLMDetectionResponse:
    return await conflict_llm_service.detect_conflicts_with_llm(db, project_id)


@router.post(
    "/conflicts/{conflict_id}/analyze", response_model=ConflictLLMAnalysisResponse
)
async def analyze_conflict(
    project_id: uuid.UUID,
    conflict_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> ConflictLLMAnalysisResponse:
    return await conflict_llm_service.analyze_conflict_with_llm(
        db, conflict_id, project_id=project_id
    )


@router.post("/embeddings/backfill", response_model=EmbeddingBackfillResult)
async def backfill_embeddings(
    project_id: uuid.UUID,
    limit: int = Query(
        default=100, ge=1, le=embedding_service.MAX_BACKFILL_LIMIT
    ),
    db: AsyncSession = Depends(get_db_session),
) -> EmbeddingBackfillResult:
    return await embedding_service.embed_pending_memories(
        db, project_id, limit=limit
    )


@router.get("/conflicts", response_model=ConflictListResponse)
async def list_conflicts(
    project_id: uuid.UUID,
    status: ConflictStatus | None = None,
    memory_id: uuid.UUID | None = None,
    limit: int = Query(default=100, ge=1, le=conflict_service.MAX_LIST_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db_session),
) -> ConflictListResponse:
    return await management_service.list_project_conflicts(
        db,
        project_id,
        status=status,
        memory_id=memory_id,
        limit=limit,
        offset=offset,
    )


@router.get("/conflicts/{conflict_id}", response_model=ConflictDetail)
async def inspect_conflict(
    project_id: uuid.UUID,
    conflict_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> ConflictDetail:
    return await conflict_service.inspect_conflict(
        db, conflict_id, project_id=project_id
    )


@router.post(
    "/conflicts/{conflict_id}/resolve", response_model=ConflictResolutionResponse
)
async def resolve_conflict(
    project_id: uuid.UUID,
    conflict_id: uuid.UUID,
    payload: ConflictResolveRequest,
    db: AsyncSession = Depends(get_db_session),
) -> ConflictResolutionResponse:
    return await conflict_service.resolve_conflict(
        db,
        conflict_id,
        payload.action,
        project_id=project_id,
        expected_version=payload.expected_version,
        expected_older_version=payload.expected_older_version,
        expected_newer_version=payload.expected_newer_version,
        actor=payload.actor,
        reason=payload.reason,
        metadata=payload.metadata,
    )


@router.get("/consolidation/candidates", response_model=ConsolidationCandidates)
async def find_consolidation_candidates(
    project_id: uuid.UUID,
    limit: int = Query(default=100, ge=1, le=100),
    db: AsyncSession = Depends(get_db_session),
) -> ConsolidationCandidates:
    return await management_service.get_consolidation_candidates(
        db, project_id, limit=limit
    )


@router.post("/consolidation", response_model=ConsolidationResult)
async def consolidate_memories(
    project_id: uuid.UUID,
    payload: ConsolidateRequest,
    db: AsyncSession = Depends(get_db_session),
) -> ConsolidationResult:
    return await consolidation_service.consolidate_memories(
        db,
        project_id,
        payload.memory_ids,
        expected_versions=payload.expected_versions,
        actor=payload.actor,
        reason=payload.reason,
    )


@router.post("/consolidation/run", response_model=ProjectConsolidationResponse)
async def consolidate_project(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> ProjectConsolidationResponse:
    return await consolidation_service.consolidate_project(
        db, project_id, actor="api"
    )


@router.get("/retention", response_model=RetentionStatus)
async def get_retention_status(
    project_id: uuid.UUID,
    limit: int = Query(default=100, ge=1, le=1000),
    db: AsyncSession = Depends(get_db_session),
) -> RetentionStatus:
    return await management_service.get_retention_status(db, project_id, limit=limit)
