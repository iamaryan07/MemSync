"""Universal event endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.database.connection import get_db_session
from app.database.models import Event
from app.schemas.event import EventCreate, EventRead, EventRecordResponse, EventType
from app.services import event_service

router = APIRouter(tags=["events"])


@router.post(
    "/events",
    response_model=EventRecordResponse,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": EventRecordResponse, "description": "Duplicate event (idempotent)"}},
)
async def record_event(
    payload: EventCreate,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
) -> EventRecordResponse:
    """Persist an event. Returns 201 when created, 200 for an idempotent duplicate."""
    event, created = await event_service.record_event(db, payload)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return EventRecordResponse(event=EventRead.model_validate(event), created=created)


@router.get("/events/{event_id}", response_model=EventRead)
async def get_event(
    event_id: str,
    db: AsyncSession = Depends(get_db_session),
) -> Event:
    """Retrieve an event by internal UUID or external ``event_id``."""
    parsed: uuid.UUID | None
    try:
        parsed = uuid.UUID(event_id)
    except ValueError:
        parsed = None

    if parsed is not None:
        try:
            return await event_service.get_event(db, parsed)
        except NotFoundError:
            pass  # Fall back to treating the value as an external event id.

    event = await event_service.get_event_by_external_id(db, event_id)
    if event is None:
        raise NotFoundError(f"Event {event_id!r} not found.")
    return event


@router.get("/projects/{project_id}/events", response_model=list[EventRead])
async def list_project_events(
    project_id: uuid.UUID,
    session_id: uuid.UUID | None = None,
    event_type: EventType | None = None,
    agent: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(
        default=event_service.DEFAULT_LIST_LIMIT,
        ge=1,
        le=event_service.MAX_LIST_LIMIT,
    ),
    db: AsyncSession = Depends(get_db_session),
) -> list[Event]:
    return await event_service.list_events(
        db,
        project_id,
        session_id=session_id,
        event_type=event_type,
        agent=agent,
        since=since,
        until=until,
        limit=limit,
    )
