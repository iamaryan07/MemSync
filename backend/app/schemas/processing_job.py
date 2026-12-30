"""Schemas for durable processing jobs/outbox."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import ORMBaseModel


class ProcessingJobStatus(str, Enum):
    """Durable processing job states."""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class ProcessingJobCreate(BaseModel):
    """Payload for enqueueing a durable processing job."""

    model_config = ConfigDict(str_strip_whitespace=True)

    project_id: uuid.UUID | None = None
    job_type: str = Field(min_length=1, max_length=100)
    payload: dict[str, Any] = Field(default_factory=dict)
    deduplication_key: str | None = Field(default=None, max_length=255)
    max_attempts: int | None = Field(default=None, ge=1, le=100)


class ProcessingJobRead(ORMBaseModel):
    """Serialized durable processing job state."""

    id: uuid.UUID
    project_id: uuid.UUID | None
    job_type: str
    payload: dict[str, Any]
    deduplication_key: str | None
    status: ProcessingJobStatus
    attempts: int
    retry_count: int
    max_attempts: int
    last_error: str | None
    next_retry_at: datetime | None
    processing_started_at: datetime | None
    processing_finished_at: datetime | None
    worker_id: str | None
    lease_token: uuid.UUID | None
    lease_expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
