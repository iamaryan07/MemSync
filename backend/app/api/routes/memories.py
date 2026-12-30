"""Memory and project-context endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Body, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.connection import get_db_session
from app.database.models import Memory, MemoryLifecycleTransition, MemoryVersion
from app.schemas.context import ProjectContext
from app.schemas.memory import (
    MemoryCreate,
    MemoryDeleteRequest,
    MemoryRead,
    MemoryStatus,
    MemoryTransitionCreate,
    MemoryTransitionRead,
    MemoryTransitionResult,
    MemoryType,
    MemoryUpdate,
    MemoryVersionRead,
)
from app.services import lifecycle_service, memory_service

router = APIRouter(tags=["memories"])


@router.post("/memories", response_model=MemoryRead, status_code=status.HTTP_201_CREATED)
async def create_memory(
    payload: MemoryCreate,
    db: AsyncSession = Depends(get_db_session),
) -> Memory:
    return await memory_service.create_memory(db, payload)


@router.get("/memories/{memory_id}", response_model=MemoryRead)
async def get_memory(
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> Memory:
    return await memory_service.get_memory(db, memory_id)


@router.patch("/memories/{memory_id}", response_model=MemoryRead)
async def update_memory(
    memory_id: uuid.UUID,
    payload: MemoryUpdate,
    db: AsyncSession = Depends(get_db_session),
) -> Memory:
    return await memory_service.update_memory(db, memory_id, payload)


@router.get(
    "/memories/{memory_id}/transitions",
    response_model=list[MemoryTransitionRead],
)
async def list_memory_transitions(
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> list[MemoryLifecycleTransition]:
    return await lifecycle_service.list_transitions(
        db, memory_id, include_deleted=False
    )


@router.post(
    "/memories/{memory_id}/transitions",
    response_model=MemoryTransitionResult,
    status_code=status.HTTP_201_CREATED,
)
async def transition_memory(
    memory_id: uuid.UUID,
    payload: MemoryTransitionCreate,
    db: AsyncSession = Depends(get_db_session),
) -> MemoryTransitionResult:
    memory, transition = await lifecycle_service.transition_memory_record(
        db,
        memory_id,
        payload.to_status,
        actor=payload.actor or "api",
        reason=payload.reason,
        expected_version=payload.expected_version,
        metadata=payload.metadata,
        replacement_memory_id=payload.replacement_memory_id,
    )
    return MemoryTransitionResult(
        memory=MemoryRead.model_validate(memory),
        transition=MemoryTransitionRead.model_validate(transition),
    )


@router.get(
    "/memories/{memory_id}/versions",
    response_model=list[MemoryVersionRead],
)
async def list_memory_versions(
    memory_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> list[MemoryVersion]:
    return await lifecycle_service.list_versions(
        db, memory_id, include_deleted=False
    )


@router.delete("/memories/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_memory(
    memory_id: uuid.UUID,
    payload: MemoryDeleteRequest | None = Body(default=None),
    actor: str | None = Query(default=None, max_length=100),
    reason: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    fields_set = payload.model_fields_set if payload is not None else set()
    effective_actor = (
        payload.actor
        if payload is not None and "actor" in fields_set
        else (actor or "user")
    )
    effective_reason = (
        payload.reason
        if payload is not None and "reason" in fields_set
        else reason
    )
    effective_retention = (
        payload.retention_days
        if payload is not None and "retention_days" in fields_set
        else None
    )
    await memory_service.delete_memory(
        db,
        memory_id,
        actor=effective_actor,
        reason=effective_reason,
        retention_days=effective_retention,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/projects/{project_id}/memories/search", response_model=list[MemoryRead])
async def search_memory(
    project_id: uuid.UUID,
    q: str = Query(min_length=1, description="Case-insensitive search terms"),
    memory_type: MemoryType | None = None,
    status: MemoryStatus | None = None,
    limit: int = Query(
        default=memory_service.DEFAULT_SEARCH_LIMIT,
        ge=1,
        le=memory_service.MAX_SEARCH_LIMIT,
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[Memory]:
    return await memory_service.search_memory(
        db,
        project_id,
        q,
        memory_type=memory_type,
        statuses=[status] if status is not None else None,
        limit=limit,
    )


@router.get("/projects/{project_id}/context", response_model=ProjectContext)
async def get_project_context(
    project_id: uuid.UUID,
    memory_limit: int = Query(
        default=memory_service.DEFAULT_CONTEXT_MEMORIES,
        ge=1,
        le=memory_service.MAX_CONTEXT_MEMORIES,
    ),
    event_limit: int = Query(
        default=memory_service.DEFAULT_CONTEXT_EVENTS,
        ge=0,
        le=memory_service.MAX_CONTEXT_EVENTS,
    ),
    memory_type: MemoryType | None = None,
    status: MemoryStatus | None = None,
    db: AsyncSession = Depends(get_db_session),
) -> ProjectContext:
    return await memory_service.get_project_context(
        db,
        project_id,
        memory_limit=memory_limit,
        event_limit=event_limit,
        memory_type=memory_type,
        statuses=[status] if status is not None else None,
    )
