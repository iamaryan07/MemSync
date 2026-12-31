"""Schemas for memory consolidation."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from app.schemas.memory import MemoryRead


class ConsolidationGroup(BaseModel):
    """Memories that state the same knowledge in a compatible context."""

    category: str
    memory_type: str
    memory_ids: list[uuid.UUID]
    #: Versions seen by the scan, for optimistic locking.
    versions: dict[uuid.UUID, int]
    previews: list[str] = Field(default_factory=list)


class ConsolidationResult(BaseModel):
    """A consolidated memory and the originals it replaced."""

    project_id: uuid.UUID
    memory: MemoryRead
    original_memory_ids: list[uuid.UUID]
    evidence_count: int
    memory_revision: int


class ProjectConsolidationResponse(BaseModel):
    """Outcome of consolidating every compatible group of a project."""

    project_id: uuid.UUID
    consolidated: list[ConsolidationResult] = Field(default_factory=list)
    #: Groups that changed between the scan and the merge; nothing was written.
    skipped: list[ConsolidationGroup] = Field(default_factory=list)
