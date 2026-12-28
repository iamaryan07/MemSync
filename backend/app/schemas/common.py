"""Shared Pydantic base configuration."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ORMBaseModel(BaseModel):
    """Base model for schemas validated from SQLAlchemy ORM objects."""

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
