"""Project schemas."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.common import ORMBaseModel


class ProjectCreate(BaseModel):
    """Payload for registering a project."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    root_path: str | None = Field(default=None, max_length=1024)
    description: str | None = Field(default=None, max_length=10000)

    @field_validator("root_path", "description")
    @classmethod
    def _empty_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value or None


class ProjectRead(ORMBaseModel):
    """Serialized project returned by the API and services."""

    id: uuid.UUID
    name: str
    root_path: str | None
    description: str | None
    memory_revision: int = 0
    created_at: datetime
    updated_at: datetime
