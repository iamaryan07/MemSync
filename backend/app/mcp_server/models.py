"""Structured result models returned by MemSync MCP tools."""

from __future__ import annotations

import uuid

from pydantic import BaseModel

from app.schemas.event import EventRead
from app.schemas.memory import MemoryRead


class MemorySearchResult(BaseModel):
    """Result of the ``search_memory`` tool."""

    project_id: uuid.UUID
    query: str
    count: int
    memories: list[MemoryRead]


class RecentActivityResult(BaseModel):
    """Result of the ``get_recent_activity`` tool (newest event first)."""

    project_id: uuid.UUID
    count: int
    events: list[EventRead]
