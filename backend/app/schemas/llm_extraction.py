"""Strict structured-output schemas for optional LLM extraction (Milestone 7).

LLM output is untrusted input: these models forbid unexpected fields, enforce
bounded types/ranges and never expose lifecycle status, activation, deletion
or project-ownership fields that could bypass MemSync policies.
"""

from __future__ import annotations

import math
import uuid
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.memory import (
    MemoryCategory,
    MemoryType,
    category_for_memory_type,
)

MAX_TITLE_LENGTH = 500
MAX_CONTENT_LENGTH = 20000
MAX_QUOTE_LENGTH = 2000
MAX_EVIDENCE_PER_MEMORY = 20
MAX_RELATIONSHIPS_PER_MEMORY = 20
MAX_MEMORIES_PER_RESPONSE = 50


class LLMRelationType(str, Enum):
    """Safe relationship types an LLM may propose between memories."""

    RELATED_TO = "related_to"
    SUPPORTS = "supports"
    DEPENDS_ON = "depends_on"
    REFINES = "refines"


class LLMEvidenceReference(BaseModel):
    """One source-event evidence reference with an exact quoted excerpt."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True
    )

    event_id: uuid.UUID
    quote: str = Field(min_length=1, max_length=MAX_QUOTE_LENGTH)


class LLMRelationship(BaseModel):
    """A proposed typed relationship to an existing memory in the project."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True
    )

    target_memory_id: uuid.UUID
    relation_type: LLMRelationType


class LLMMemoryExtraction(BaseModel):
    """One validated-shape memory proposal from an LLM."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True
    )

    title: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    content: str = Field(min_length=1, max_length=MAX_CONTENT_LENGTH)
    memory_type: MemoryType
    category: MemoryCategory
    confidence: float = Field(ge=0.0, le=1.0)
    importance: float = Field(ge=0.0, le=1.0)
    evidence: list[LLMEvidenceReference] = Field(
        min_length=1, max_length=MAX_EVIDENCE_PER_MEMORY
    )
    relationships: list[LLMRelationship] = Field(
        default_factory=list, max_length=MAX_RELATIONSHIPS_PER_MEMORY
    )

    @field_validator("confidence", "importance", mode="before")
    @classmethod
    def _reject_bool_and_non_finite(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("must be a finite number between 0 and 1")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("must be finite")
        return value

    @model_validator(mode="after")
    def _category_matches_memory_type(self) -> LLMMemoryExtraction:
        expected = category_for_memory_type(self.memory_type)
        if self.category != expected:
            raise ValueError(
                f"category {self.category.value!r} does not match memory_type "
                f"{self.memory_type.value!r} (expected {expected.value!r})"
            )
        return self


class LLMMemoryExtractionBatch(BaseModel):
    """Top-level strict structured output expected from an LLM extraction call."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True
    )

    project_id: uuid.UUID
    memories: list[LLMMemoryExtraction] = Field(
        max_length=MAX_MEMORIES_PER_RESPONSE
    )
