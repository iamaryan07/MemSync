"""Composite project context schema."""

from __future__ import annotations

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
