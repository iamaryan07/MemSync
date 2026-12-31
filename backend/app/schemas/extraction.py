"""Schemas for deterministic event grouping and extraction (Milestone 6)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import Field

from app.schemas.common import ORMBaseModel
from app.schemas.memory import ExtractionMethod, MemoryCategory, MemoryType


class EventGroupActivity(str, Enum):
    """Deterministic activity buckets used for event grouping."""

    SESSION = "session"
    TASK = "task"
    CHANGE = "change"
    DECISION = "decision"
    BUGFIX = "bugfix"
    OTHER = "other"


class ExtractionRunStatus(str, Enum):
    """Terminal states of an extraction run."""

    COMPLETED = "completed"
    FAILED = "failed"


class ExtractionOutcomeType(str, Enum):
    """Result of considering one event/candidate during a run."""

    MEMORY_CREATED = "memory_created"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"


class EventGroupRead(ORMBaseModel):
    """Serialized deterministic event group."""

    id: uuid.UUID
    project_id: uuid.UUID
    session_id: uuid.UUID | None
    agent_id: uuid.UUID | None
    group_key: str
    activity_type: str
    event_count: int
    first_event_at: datetime
    last_event_at: datetime
    created_at: datetime
    updated_at: datetime


class EventGroupMemberRead(ORMBaseModel):
    """Serialized membership of one event in one group."""

    id: uuid.UUID
    group_id: uuid.UUID
    event_id: uuid.UUID
    project_id: uuid.UUID
    created_at: datetime


class ExtractionRunRead(ORMBaseModel):
    """Serialized idempotent extraction run."""

    id: uuid.UUID
    group_id: uuid.UUID
    project_id: uuid.UUID
    run_key: str
    method: ExtractionMethod = ExtractionMethod.DETERMINISTIC
    status: ExtractionRunStatus
    covered_event_count: int
    created_count: int
    duplicate_count: int
    rejected_count: int
    skipped_count: int
    started_at: datetime
    finished_at: datetime | None
    error: str | None
    created_at: datetime
    updated_at: datetime


class ExtractionOutcomeRead(ORMBaseModel):
    """Serialized per-candidate extraction outcome."""

    id: uuid.UUID
    run_id: uuid.UUID
    group_id: uuid.UUID
    project_id: uuid.UUID
    outcome: ExtractionOutcomeType
    memory_id: uuid.UUID | None
    event_id: uuid.UUID | None
    title: str | None
    category: MemoryCategory | None = None
    memory_type: MemoryType | None = None
    confidence: float | None
    reason: str | None
    metadata: dict[str, Any] = Field(
        default_factory=dict, validation_alias="outcome_metadata"
    )
    created_at: datetime
