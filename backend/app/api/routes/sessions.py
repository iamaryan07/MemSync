"""Session endpoints."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.connection import get_db_session
from app.database.models import Session as DBSession
from app.schemas.session import SessionCreate, SessionRead
from app.services import session_service

router = APIRouter(tags=["sessions"])


@router.post("/sessions", response_model=SessionRead, status_code=status.HTTP_201_CREATED)
async def create_session(
    payload: SessionCreate,
    db: AsyncSession = Depends(get_db_session),
) -> DBSession:
    return await session_service.create_session(db, payload)


@router.get("/sessions/{session_id}", response_model=SessionRead)
async def get_session(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> DBSession:
    return await session_service.get_session(db, session_id)


@router.get("/projects/{project_id}/sessions", response_model=list[SessionRead])
async def list_project_sessions(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db_session),
) -> list[DBSession]:
    return await session_service.list_sessions(db, project_id)
