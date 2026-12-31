"""Universal event schemas shared by all agent adapters."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import ORMBaseModel


#: ``payload["origin"]`` of turn-finished events that agent Stop hooks generate.
STOP_HOOK_ORIGIN = "stop_hook"


class EventType(str, Enum):
    """Useful project event types captured by Phase 1 integrations."""

    SESSION_STARTED = "session_started"
    SESSION_ENDED = "session_ended"
    TASK_STARTED = "task_started"
    TASK_COMPLETED = "task_completed"
    FILE_MODIFIED = "file_modified"
    DECISION_RECORDED = "decision_recorded"
    ERROR_ENCOUNTERED = "error_encountered"
    ERROR_RESOLVED = "error_resolved"
    GIT_CHANGE = "git_change"


class EventCreate(BaseModel):
    """Validated universal event submitted by an adapter or API client.

    Normalization performed here:
    - whitespace is stripped from ``event_id`` / ``agent``;
    - ``agent`` is lowercased to its slug;
    - ``timestamp`` is normalized to UTC (naive timestamps are treated as UTC).
    Secret redaction of ``payload`` happens in ``event_service.record_event``.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    event_id: str = Field(min_length=1, max_length=200)
    project_id: uuid.UUID
    session_id: uuid.UUID | None = None
    agent: str = Field(min_length=1, max_length=50)
    event_type: EventType
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime

    @field_validator("agent")
    @classmethod
    def _normalize_agent(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("agent must not be empty")
        return normalized

    @field_validator("event_id")
    @classmethod
    def _validate_event_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("event_id must not be empty")
        return normalized

    @field_validator("timestamp")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class EventRead(ORMBaseModel):
    """Serialized stored event. ``id`` is the internal UUID; ``event_id`` is the
    external idempotency key from the universal format."""

    id: uuid.UUID
    event_id: str
    project_id: uuid.UUID
    session_id: uuid.UUID | None
    agent_id: uuid.UUID
    agent: str
    event_type: EventType
    payload: dict[str, Any]
    timestamp: datetime
    created_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_orm(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return data
        # Map the ORM relationship helper onto the plain schema field so JSON
        # schema, serialization and validation all use ``agent``.
        return {
            "id": data.id,
            "event_id": data.event_id,
            "project_id": data.project_id,
            "session_id": data.session_id,
            "agent_id": data.agent_id,
            "agent": data.agent_name,
            "event_type": data.event_type,
            "payload": data.payload,
            "timestamp": data.timestamp,
            "created_at": data.created_at,
        }


class EventRecordResponse(BaseModel):
    """Result of recording an event.

    ``created`` is False when the submission was an idempotent duplicate of an
    existing event (same ``event_id`` in the same project); ``event`` is the
    originally stored event in that case.
    """

    event: EventRead
    created: bool
