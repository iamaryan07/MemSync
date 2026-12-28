"""Session schemas."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common import ORMBaseModel


class SessionCreate(BaseModel):
    """Payload for creating an agent working session in a project."""

    model_config = ConfigDict(str_strip_whitespace=True)

    project_id: uuid.UUID
    agent: str = Field(min_length=1, max_length=50)
    external_session_id: str | None = Field(default=None, max_length=255)
    started_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("agent")
    @classmethod
    def _normalize_agent(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            raise ValueError("agent must not be empty")
        return normalized

    @field_validator("external_session_id")
    @classmethod
    def _empty_external_id_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value or None

    @field_validator("started_at")
    @classmethod
    def _ensure_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class SessionRead(ORMBaseModel):
    """Serialized session. ``agent`` is the agent slug (e.g. ``claude``)."""

    id: uuid.UUID
    project_id: uuid.UUID
    agent_id: uuid.UUID
    agent: str
    external_session_id: str | None
    started_at: datetime
    ended_at: datetime | None
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _from_orm(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            return data
        # Map ORM helper attributes onto plain schema field names so JSON
        # schema, serialization and validation all agree on ``agent``/``metadata``.
        return {
            "id": data.id,
            "project_id": data.project_id,
            "agent_id": data.agent_id,
            "agent": data.agent_name,
            "external_session_id": data.external_session_id,
            "started_at": data.started_at,
            "ended_at": data.ended_at,
            "metadata": data.session_metadata,
            "created_at": data.created_at,
            "updated_at": data.updated_at,
        }
