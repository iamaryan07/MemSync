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


class MemoryCategory(str, Enum):
    """Primary Phase 2 memory categories."""

    WORKING = "working"
    SEMANTIC = "semantic"
    EPISODIC = "episodic"


class MemoryStatus(str, Enum):
    """Memory lifecycle states."""

    CANDIDATE = "candidate"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    DISPUTED = "disputed"
    EXPIRED = "expired"


class ExtractionMethod(str, Enum):
    """How a memory was produced."""

    EXPLICIT = "explicit"
    DETERMINISTIC = "deterministic"
    LLM = "llm"


def category_for_memory_type(memory_type: MemoryType | str) -> MemoryCategory:
    """Map a Phase 1 memory type to its Phase 2 primary category."""
    raw = memory_type.value if isinstance(memory_type, MemoryType) else str(memory_type)
    if raw == MemoryType.TASK.value:
        return MemoryCategory.WORKING
    if raw == MemoryType.BUGFIX.value:
        return MemoryCategory.EPISODIC
    return MemoryCategory.SEMANTIC


class MemoryCreate(BaseModel):
    """Payload for explicitly creating a memory."""

    model_config = ConfigDict(str_strip_whitespace=True)

    project_id: uuid.UUID
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1)
    memory_type: MemoryType = MemoryType.NOTE
    source_agent: str | None = Field(default=None, max_length=50)
    source_event_id: uuid.UUID | None = None
    #: Whether the user stated or approved this. When omitted, only a save with
    #: no agent behind it counts as confirmed.
    user_confirmed: bool | None = None

    @field_validator("source_agent")
    @classmethod
    def _normalize_source_agent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        return normalized or None


class MemoryUpdate(BaseModel):
    """Payload for updating a memory.

    Provenance fields are immutable. ``expected_version`` enables optimistic
    locking: when supplied, the update is rejected with a conflict if the
    memory's current version differs.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=500)
    content: str | None = Field(default=None, min_length=1)
    memory_type: MemoryType | None = None
    expected_version: int | None = Field(default=None, ge=1)
    #: None keeps the flag. False applies only if the title or content changes.
    user_confirmed: bool | None = None

    @model_validator(mode="after")
    def _require_at_least_one_field(self) -> MemoryUpdate:
        if self.title is None and self.content is None and self.memory_type is None:
            raise ValueError(
                "At least one of title, content or memory_type must be provided."
            )
        return self


class MemoryTransitionCreate(BaseModel):
    """Payload for requesting a validated memory lifecycle transition."""

    model_config = ConfigDict(str_strip_whitespace=True)

    to_status: MemoryStatus
    expected_version: int | None = Field(default=None, ge=1)
    actor: str | None = Field(default=None, max_length=100)
    reason: str | None = None
    metadata: dict[str, Any] | None = None
    replacement_memory_id: uuid.UUID | None = None


class MemoryTransitionRead(ORMBaseModel):
    """Serialized lifecycle transition audit record."""

    id: uuid.UUID
    memory_id: uuid.UUID | None
    project_id: uuid.UUID
    action: str
    from_status: MemoryStatus | None
    to_status: MemoryStatus | None
    actor: str | None
    reason: str | None
    memory_version: int | None
    memory_title: str | None = None
    metadata: dict[str, Any] = Field(
        default_factory=dict, validation_alias="transition_metadata"
    )
    created_at: datetime


class MemoryVersionRead(ORMBaseModel):
    """Serialized immutable memory version snapshot with provenance."""

    id: uuid.UUID
    memory_id: uuid.UUID
    version: int
    title: str
    content: str
    memory_type: MemoryType
    category: MemoryCategory
    status: MemoryStatus
    confidence: float
    importance: float
    extraction_method: ExtractionMethod
    user_confirmed: bool
    source_agent_id: uuid.UUID | None
    source_event_id: uuid.UUID | None
    source_session_id: uuid.UUID | None
    created_at: datetime


class MemoryRead(ORMBaseModel):
    """Serialized memory with provenance and Phase 2 metadata."""

    id: uuid.UUID
    project_id: uuid.UUID
    title: str
    content: str
    memory_type: MemoryType
    category: MemoryCategory = MemoryCategory.SEMANTIC
    status: MemoryStatus = MemoryStatus.ACTIVE
    confidence: float = 1.0
    importance: float = 0.5
    extraction_method: ExtractionMethod = ExtractionMethod.EXPLICIT
    user_confirmed: bool = True
    source_agent_id: uuid.UUID | None
    source_agent: str | None
    source_event_id: uuid.UUID | None
    source_session_id: uuid.UUID | None = None
    embedding_provider: str | None = None
    embedding_model: str | None = None
    version: int = 1
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    deletion_reason: str | None = None
    purge_after: datetime | None = None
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
            "category": data.category,
            "status": data.status,
            "confidence": data.confidence,
            "importance": data.importance,
            "extraction_method": data.extraction_method,
            "user_confirmed": data.user_confirmed,
            "source_agent_id": data.source_agent_id,
            "source_agent": data.source_agent_name,
            "source_event_id": data.source_event_id,
            "source_session_id": data.source_session_id,
            "embedding_provider": data.embedding_provider,
            "embedding_model": data.embedding_model,
            "version": data.version,
            "deleted_at": data.deleted_at,
            "deleted_by": data.deleted_by,
            "deletion_reason": data.deletion_reason,
            "purge_after": data.purge_after,
            "created_at": data.created_at,
            "updated_at": data.updated_at,
        }


class MemoryTransitionResult(ORMBaseModel):
    """Response for a successfully applied lifecycle transition."""

    memory: MemoryRead
    transition: MemoryTransitionRead


class MemoryDeleteRequest(BaseModel):
    """Optional metadata for a user-initiated memory deletion."""

    model_config = ConfigDict(str_strip_whitespace=True)

    actor: str = Field(default="user", min_length=1, max_length=100)
    reason: str | None = None
    retention_days: int | None = Field(default=None, ge=0)


class RetainedMemoryRead(MemoryRead):
    """Administrative view of a retained user-deleted memory."""

    purge_eligible: bool = False


class MemoryPurgeRequest(BaseModel):
    """Optional administrative metadata for purging one eligible memory."""

    model_config = ConfigDict(str_strip_whitespace=True)

    actor: str = Field(default="admin", min_length=1, max_length=100)
    reason: str | None = None


class MemoryPurgeResponse(ORMBaseModel):
    """Result of permanently purging one eligible memory."""

    memory_id: uuid.UUID
    purged: bool = True
    audit: MemoryTransitionRead


class ProjectPurgeRequest(BaseModel):
    """Optional administrative metadata for a project purge sweep."""

    model_config = ConfigDict(str_strip_whitespace=True)

    actor: str = Field(default="admin", min_length=1, max_length=100)
    reason: str | None = None
    limit: int = Field(default=1000, ge=1, le=10000)


class ProjectPurgeResponse(ORMBaseModel):
    """Summary of a project-scoped purge sweep."""

    project_id: uuid.UUID
    purged_count: int
    purged_memory_ids: list[uuid.UUID]
    cutoff: datetime


class ProjectExpirationRequest(BaseModel):
    """Optional controls for a policy-driven expiration sweep."""

    model_config = ConfigDict(str_strip_whitespace=True)

    now: datetime | None = None
    actor: str = Field(default="expiration_policy", min_length=1, max_length=100)
    reason: str | None = None
    limit: int = Field(default=1000, ge=1, le=10000)
    dry_run: bool = False


class ProjectExpirationResponse(ORMBaseModel):
    """Summary of an expiration policy run."""

    project_id: uuid.UUID
    expired_count: int
    expired_memory_ids: list[uuid.UUID]
    evaluated_at: datetime
    dry_run: bool = False
