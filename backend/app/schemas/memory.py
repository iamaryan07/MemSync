"""Memory schemas."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import ORMBaseModel


class MemoryType(str, Enum):
    """Deterministic memory categories available in Phase 1."""

    NOTE = "note"
    DECISION = "decision"
    TASK = "task"
    ARCHITECTURE = "architecture"
    BUGFIX = "bugfix"
    CONVENTION = "convention"
    REFERENCE = "reference"
    OTHER = "other"


class MemoryCreate(BaseModel):
    """Payload for explicitly creating a memory."""

    model_config = ConfigDict(str_strip_whitespace=True)

    project_id: uuid.UUID
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1)
    memory_type: MemoryType = MemoryType.NOTE
    source_agent: str | None = Field(default=None, max_length=50)
    source_event_id: uuid.UUID | None = None

    @field_validator("source_agent")
    @classmethod
    def _normalize_source_agent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        return normalized or None


class MemoryUpdate(BaseModel):
    """Payload for updating a memory. Provenance fields are immutable."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=500)
    content: str | None = Field(default=None, min_length=1)
    memory_type: MemoryType | None = None

    @model_validator(mode="after")
    def _require_at_least_one_field(self) -> MemoryUpdate:
        if self.title is None and self.content is None and self.memory_type is None:
            raise ValueError(
                "At least one of title, content or memory_type must be provided."
            )
        return self


class MemoryRead(ORMBaseModel):
    """Serialized memory with provenance."""

    id: uuid.UUID
    project_id: uuid.UUID
    title: str
    content: str
    memory_type: MemoryType
    source_agent_id: uuid.UUID | None
    source_agent: str | None
    source_event_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_orm(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return data
        # Map the ORM helper onto the plain schema field so JSON schema,
        # serialization and validation all use ``source_agent``.
        return {
            "id": data.id,
            "project_id": data.project_id,
            "title": data.title,
            "content": data.content,
            "memory_type": data.memory_type,
            "source_agent_id": data.source_agent_id,
            "source_agent": data.source_agent_name,
            "source_event_id": data.source_event_id,
            "created_at": data.created_at,
            "updated_at": data.updated_at,
        }
