"""Strict structured-output schemas for optional LLM conflict assistance.

LLM output is untrusted input. These models forbid unexpected fields and
bounded numeric ranges; they deliberately contain no lifecycle, activation,
deletion or version fields. A proposal is never applied automatically.
"""

from __future__ import annotations

import math
import uuid
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.conflict import ConflictRead, ConflictType

MAX_EVIDENCE_PER_PROPOSAL = 10
MAX_REASON_LENGTH = 2000
MAX_QUOTE_LENGTH = 2000


class LLMConflictRecommendation(str, Enum):
    """Non-binding recommendation an LLM may offer for human review."""

    DISPUTED = "disputed"
    SUPERSEDE_OLDER = "supersede_older"
    SUPERSEDE_NEWER = "supersede_newer"
    KEEP_BOTH = "keep_both"
    NO_CONFLICT = "no_conflict"
    UNCERTAIN = "uncertain"


class LLMConflictEvidenceReference(BaseModel):
    """A quoted excerpt tied to one side of the conflict."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True
    )

    memory_id: uuid.UUID
    quote: str = Field(min_length=1, max_length=MAX_QUOTE_LENGTH)


class LLMConflictProposal(BaseModel):
    """One validated-shape conflict analysis proposal from an LLM."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True
    )

    project_id: uuid.UUID
    older_memory_id: uuid.UUID
    newer_memory_id: uuid.UUID
    is_conflict: bool
    conflict_type: ConflictType
    recommendation: LLMConflictRecommendation
    reason: str = Field(min_length=1, max_length=MAX_REASON_LENGTH)
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[LLMConflictEvidenceReference] = Field(
        min_length=1, max_length=MAX_EVIDENCE_PER_PROPOSAL
    )

    @field_validator("confidence", mode="before")
    @classmethod
    def _reject_bool_and_non_finite(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("must be a finite number between 0 and 1")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("must be finite")
        return value


class ConflictLLMAnalysisResponse(BaseModel):
    """Result of an optional, non-applying LLM conflict analysis."""

    conflict_id: uuid.UUID
    project_id: uuid.UUID
    accepted: bool
    provider_name: str
    model: str
    proposal: LLMConflictProposal | None = None
    validation_error: str | None = None
    applied: bool = False


class ConflictLLMDetectionResponse(BaseModel):
    """Conflicts recorded by one explicit LLM detection pass."""

    project_id: uuid.UUID
    checked_pairs: int
    conflicts: list[ConflictRead]
    errors: list[str] = Field(default_factory=list)
