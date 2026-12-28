"""Memory schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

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
    source_agent: str | None = Field(
        validation_alias=AliasChoices("source_agent_name", "source_agent")
    )
    source_event_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
