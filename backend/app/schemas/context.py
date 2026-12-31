"""Composite project context schema."""

from __future__ import annotations

import uuid
from enum import Enum

from pydantic import BaseModel

from app.schemas.event import EventRead
from app.schemas.memory import MemoryRead
from app.schemas.project import ProjectRead


class ProjectCounts(BaseModel):
    """Project-scoped totals."""

    total_memories: int
    total_events: int
    total_sessions: int


class ProjectContext(BaseModel):
    """Bounded, project-scoped context for an agent or developer."""

    project: ProjectRead
    memories: list[MemoryRead]
    recent_events: list[EventRead]
    counts: ProjectCounts


class ContextLayerName(str, Enum):
    """The four layers of an assembled context, in priority order."""

    OVERVIEW = "project_overview"
    KNOWLEDGE = "long_term_knowledge"
    WORKING = "current_work"
    HISTORY = "history"


class ContextItem(BaseModel):
    """Provenance of one line included in the assembled text.

    The content itself appears only in ``AssembledContext.text``.
    """

    kind: str  # "project", "memory" or "event"
    id: uuid.UUID
    source_agent: str | None = None
    source_event_id: uuid.UUID | None = None
    source_session_id: uuid.UUID | None = None
    memory_type: str | None = None
    extraction_method: str | None = None
    confidence: float | None = None
    version: int | None = None
    #: The line was shortened to fit the budget.
    compacted: bool = False


class ContextLayer(BaseModel):
    name: ContextLayerName
    title: str
    items: list[ContextItem]


class AssembledContext(BaseModel):
    """A layered context package whose ``text`` never exceeds its budget."""

    project_id: uuid.UUID
    project_name: str
    query: str | None
    text: str
    token_count: int
    token_budget: int
    tokenizer: str
    layers: list[ContextLayer]
    #: Candidates left out because they did not fit.
    omitted: int
