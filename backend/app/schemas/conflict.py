"""Schemas for duplicate detection, conflict records and conflict resolution."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.database.models import EMBEDDING_DIMENSION
from app.schemas.common import ORMBaseModel
from app.schemas.memory import (
    MemoryRead,
    MemoryStatus,
    MemoryTransitionRead,
    MemoryVersionRead,
)


class ConflictType(str, Enum):
    """Supported conflict categories."""

    CONTRADICTION = "contradiction"
    DUPLICATE = "duplicate"
    SUPERSESSION = "supersession"
    TEMPORAL = "temporal"
    OTHER = "other"


class ConflictStatus(str, Enum):
    """Lifecycle of a conflict record."""

    DISPUTED = "disputed"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class ConflictDetectedBy(str, Enum):
    """How a conflict record was produced."""

    DETERMINISTIC = "deterministic"
    LLM = "llm"
    MANUAL = "manual"


class ConflictResolutionAction(str, Enum):
    """Actions available when resolving a conflict."""

    SUPERSEDE_OLDER = "supersede_older"
    SUPERSEDE_NEWER = "supersede_newer"
    KEEP_BOTH = "keep_both"
    DISMISS = "dismiss"


class MemoryEvidenceRead(ORMBaseModel):
    """Serialized source evidence for a memory."""

    id: uuid.UUID
    memory_id: uuid.UUID
    project_id: uuid.UUID
    event_id: uuid.UUID | None
    event_external_id: str | None
    source_session_id: uuid.UUID | None
    source_agent_id: uuid.UUID | None
    evidence_type: str
    quote: str | None
    metadata: dict[str, Any] = Field(
        default_factory=dict, validation_alias="evidence_metadata"
    )
    created_at: datetime


class ProvenanceSummary(BaseModel):
    """Compact, comparable provenance snapshot for one side of a conflict."""

    memory_id: uuid.UUID
    status: MemoryStatus
    version: int
    extraction_method: str
    user_confirmed: bool
    confidence: float
    source_agent_id: uuid.UUID | None = None
    source_event_id: uuid.UUID | None = None
    source_session_id: uuid.UUID | None = None
    evidence_count: int = 0
    distinct_evidence_events: int = 0
    distinct_source_agents: int = 0
    distinct_source_sessions: int = 0
    earliest_evidence_at: datetime | None = None
    latest_evidence_at: datetime | None = None
    claim_timestamp: datetime
    verification_level: str
    verified: bool


class ConflictRead(ORMBaseModel):
    """Serialized conflict record."""

    id: uuid.UUID
    project_id: uuid.UUID
    older_memory_id: uuid.UUID
    newer_memory_id: uuid.UUID
    conflict_type: ConflictType
    status: ConflictStatus
    resolution: ConflictResolutionAction | None = None
    detected_by: ConflictDetectedBy
    rule: str | None = None
    reason: str | None = None
    confidence: float | None = None
    resolved_by: str | None = None
    resolution_reason: str | None = None
    resolved_at: datetime | None = None
    version: int
    metadata: dict[str, Any] = Field(
        default_factory=dict, validation_alias="conflict_metadata"
    )
    created_at: datetime
    updated_at: datetime


class ConflictDetail(BaseModel):
    """Full inspection view of a conflict and both preserved memories."""

    conflict: ConflictRead
    older_memory: MemoryRead
    newer_memory: MemoryRead
    older_provenance: ProvenanceSummary
    newer_provenance: ProvenanceSummary
    older_evidence: list[MemoryEvidenceRead] = Field(default_factory=list)
    newer_evidence: list[MemoryEvidenceRead] = Field(default_factory=list)
    older_versions: list[MemoryVersionRead] = Field(default_factory=list)
    newer_versions: list[MemoryVersionRead] = Field(default_factory=list)
    older_transitions: list[MemoryTransitionRead] = Field(default_factory=list)
    newer_transitions: list[MemoryTransitionRead] = Field(default_factory=list)


class ConflictDetectRequest(BaseModel):
    """Request to detect contradictions for one memory or a whole project."""

    model_config = ConfigDict(str_strip_whitespace=True)

    memory_id: uuid.UUID | None = None
    auto_resolve: bool = True


class ConflictDetectionResponse(BaseModel):
    """Result of one conflict detection pass."""

    project_id: uuid.UUID
    created_count: int = 0
    existing_count: int = 0
    resolved_count: int = 0
    disputed_count: int = 0
    conflicts: list[ConflictRead] = Field(default_factory=list)


class ConflictResolveRequest(BaseModel):
    """Request to resolve a conflict with optimistic concurrency checks."""

    model_config = ConfigDict(str_strip_whitespace=True)

    action: ConflictResolutionAction
    expected_version: int | None = Field(default=None, ge=1)
    expected_older_version: int | None = Field(default=None, ge=1)
    expected_newer_version: int | None = Field(default=None, ge=1)
    actor: str = Field(default="user", min_length=1, max_length=100)
    reason: str | None = None
    metadata: dict[str, Any] | None = None


class ConflictResolutionResponse(BaseModel):
    """Result of resolving a conflict."""

    conflict: ConflictRead
    older_memory: MemoryRead
    newer_memory: MemoryRead
    transitions: list[MemoryTransitionRead] = Field(default_factory=list)


class ConflictListResponse(BaseModel):
    """Bounded list of conflicts."""

    project_id: uuid.UUID
    count: int
    conflicts: list[ConflictRead]


class DuplicateCheckRequest(BaseModel):
    """Request to check one memory or candidate content for duplicates."""

    model_config = ConfigDict(str_strip_whitespace=True)

    memory_id: uuid.UUID | None = None
    content: str | None = Field(default=None, min_length=1)
    exclude_memory_id: uuid.UUID | None = None
    embedding: list[float] | None = None
    embedding_provider: str | None = Field(default=None, max_length=100)
    embedding_model: str | None = Field(default=None, max_length=200)
    threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    semantic_max_distance: float = Field(default=0.45, ge=0.0, le=2.0)
    include_semantic: bool = True
    limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def _require_source(self) -> DuplicateCheckRequest:
        if self.memory_id is None and self.content is None:
            raise ValueError("Provide either memory_id or content.")
        if self.memory_id is not None and self.content is not None:
            raise ValueError("Provide either memory_id or content, not both.")
        return self

    @field_validator("embedding")
    @classmethod
    def _validate_embedding(cls, value: list[float] | None) -> list[float] | None:
        if value is None:
            return None
        if len(value) != EMBEDDING_DIMENSION:
            raise ValueError(
                f"embedding must contain exactly {EMBEDDING_DIMENSION} numbers."
            )
        return value


class DuplicateMatchRead(BaseModel):
    """One matching memory returned by duplicate detection."""

    memory_id: uuid.UUID
    title: str
    content_preview: str
    score: float
    methods: list[str] = Field(default_factory=list)
    exact: bool = False
    near_duplicate: bool = False
    lexical_similarity: float = 0.0
    fts_rank: float | None = None
    semantic_distance: float | None = None
    embedding_provider: str | None = None
    embedding_model: str | None = None


class DuplicateCheckResponse(BaseModel):
    """Result of duplicate detection."""

    project_id: uuid.UUID
    normalized_content: str
    duplicate_found: bool
    matches: list[DuplicateMatchRead] = Field(default_factory=list)
