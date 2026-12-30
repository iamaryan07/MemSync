"""Administrative retention, expiration, purge and audit endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.connection import get_db_session
from app.database.models import Memory, MemoryLifecycleTransition, MemoryVersion
from app.schemas.memory import (
    MemoryPurgeRequest,
    MemoryPurgeResponse,
    MemoryRead,
    MemoryTransitionRead,
    MemoryVersionRead,
    ProjectExpirationRequest,
    ProjectExpirationResponse,
    ProjectPurgeRequest,
    ProjectPurgeResponse,
    RetainedMemoryRead,
)
from app.services import lifecycle_service, memory_service

router = APIRouter(prefix="/admin", tags=["administration"])


def _retained_read(memory: Memory) -> RetainedMemoryRead:
    data = MemoryRead.model_validate(memory).model_dump()
    return RetainedMemoryRead(
        **data,
        purge_eligible=lifecycle_service.is_purge_eligible(memory),
    )


@router.get("/memories/{memory_id}", response_model=RetainedMemoryRead)
async def inspect_memory_retention(
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> RetainedMemoryRead:
    memory = await memory_service.get_memory(db, memory_id, include_deleted=True)
    return _retained_read(memory)


@router.get(
    "/memories/{memory_id}/versions", response_model=list[MemoryVersionRead]
)
async def admin_list_memory_versions(
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> list[MemoryVersion]:
    return await lifecycle_service.list_versions(
        db, memory_id, include_deleted=True
    )


@router.get(
    "/memories/{memory_id}/transitions",
    response_model=list[MemoryTransitionRead],
)
async def admin_list_memory_transitions(
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> list[MemoryLifecycleTransition]:
    return await lifecycle_service.list_transitions(
        db, memory_id, include_deleted=True
    )


@router.get(
    "/projects/{project_id}/deleted-memories",
    response_model=list[RetainedMemoryRead],
)
async def list_deleted_memories(
    project_id: uuid.UUID,
    eligible_only: bool = Query(default=False),
    limit: int = Query(default=500, ge=1, le=5000),
    db: AsyncSession = Depends(get_db_session),
) -> list[RetainedMemoryRead]:
    memories = await lifecycle_service.list_deleted_memories(
        db,
        project_id=project_id,
        eligible_only=eligible_only,
        limit=limit,
    )
    return [_retained_read(memory) for memory in memories]


@router.post(
    "/memories/{memory_id}/purge",
    response_model=MemoryPurgeResponse,
)
async def purge_memory(
    memory_id: uuid.UUID,
    payload: MemoryPurgeRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db_session),
) -> MemoryPurgeResponse:
    request = payload or MemoryPurgeRequest()
    audit = await lifecycle_service.purge_memory(
        db,
        memory_id,
        actor=request.actor,
        reason=request.reason,
    )
    return MemoryPurgeResponse(
        memory_id=memory_id,
        purged=True,
        audit=MemoryTransitionRead.model_validate(audit),
    )


@router.post(
    "/projects/{project_id}/purge",
    response_model=ProjectPurgeResponse,
)
async def purge_project_memories(
    project_id: uuid.UUID,
    payload: ProjectPurgeRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db_session),
) -> ProjectPurgeResponse:
    request = payload or ProjectPurgeRequest()
    result = await lifecycle_service.purge_eligible_memories(
        db,
        project_id=project_id,
        limit=request.limit,
        actor=request.actor,
        reason=request.reason,
    )
    return ProjectPurgeResponse(
        project_id=project_id,
        purged_count=result.purged_count,
        purged_memory_ids=list(result.purged_memory_ids),
        cutoff=result.cutoff,
    )


@router.post(
    "/projects/{project_id}/expire",
    response_model=ProjectExpirationResponse,
)
async def expire_project_memories(
    project_id: uuid.UUID,
    payload: ProjectExpirationRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db_session),
) -> ProjectExpirationResponse:
    request = payload or ProjectExpirationRequest()
    result = await lifecycle_service.expire_due_memories(
        db,
        project_id=project_id,
        now=request.now,
        limit=request.limit,
        actor=request.actor,
        reason=request.reason,
        dry_run=request.dry_run,
    )
    return ProjectExpirationResponse(
        project_id=project_id,
        expired_count=result.expired_count,
        expired_memory_ids=list(result.expired_memory_ids),
        evaluated_at=result.evaluated_at,
        dry_run=result.dry_run,
    )


@router.get(
    "/projects/{project_id}/audit",
    response_model=list[MemoryTransitionRead],
)
async def list_project_audit(
    project_id: uuid.UUID,
    action: list[str] | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    db: AsyncSession = Depends(get_db_session),
) -> list[MemoryLifecycleTransition]:
    return await lifecycle_service.list_project_transitions(
        db, project_id, actions=action, limit=limit
    )
