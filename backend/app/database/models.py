"""SQLAlchemy ORM models for the MemSync Phase 2 schema.

Phase 1 tables (preserved):
- projects: registered repositories/projects (+ Phase 2 memory revision).
- agents: known coding agents (claude, codex, opencode, ...).
- sessions: an agent working session inside a project.
- events: universal event log with idempotent external event IDs.
- memories: project knowledge with classification, lifecycle, provenance and
  optional embeddings.
- memory_versions: immutable snapshots for memory provenance.
- memory_relations: typed links between memories.

Phase 2 additions:
- memory_evidence: multiple source events/provenance per memory.
- memory_lifecycle_transitions: audit trail of lifecycle/deletion actions.
- Full-text search vector on memories.
- processing_jobs: durable PostgreSQL-backed processing job/outbox state.
- event_groups/event_group_members: deterministic activity grouping of events.
- extraction_runs/extraction_outcomes: idempotent extraction run bookkeeping.
- memory_conflicts: conflicting memory pairs, resolution state and audit metadata.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, MappedColumn, mapped_column, relationship

EMBEDDING_DIMENSION = 1536
OPENCODE_AGENT_ID = "00000000-0000-4000-8000-000000000003"

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_name)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with a deterministic constraint naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _uuid_pk() -> MappedColumn[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> MappedColumn[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


def _updated_at() -> MappedColumn[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


MEMORY_SEARCH_EXPRESSION = (
    "to_tsvector('english'::regconfig, "
    "coalesce(title, '') || ' ' || coalesce(content, ''))"
)


class Agent(Base):
    """A coding agent that can produce events and memories."""

    __tablename__ = "agents"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class Project(Base):
    """A registered project, typically associated with a Git repository root."""

    __tablename__ = "projects"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    root_path: Mapped[str | None] = mapped_column(String(1024), nullable=True, unique=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Incremented in the same transaction as every memory-affecting write.
    memory_revision: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    sessions: Mapped[list[Session]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    events: Mapped[list[Event]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    memories: Mapped[list[Memory]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Session(Base):
    """A working session of an agent within a project."""

    __tablename__ = "sessions"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "agent_id",
            "external_session_id",
            name="uq_sessions_project_agent_external_session",
        ),
        Index("ix_sessions_project_started", "project_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="RESTRICT"),
        nullable=False,
    )
    external_session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # ``metadata`` is reserved by SQLAlchemy's DeclarativeBase; map it explicitly.
    session_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    project: Mapped[Project] = relationship(back_populates="sessions")
    agent: Mapped[Agent] = relationship()
    events: Mapped[list[Event]] = relationship(back_populates="session", passive_deletes=True)

    @property
    def agent_name(self) -> str:
        """Agent slug (e.g. ``claude``) for schema serialization."""
        return self.agent.name


class Event(Base):
    """A universal event emitted by an agent adapter."""

    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_project_timestamp", "project_id", "timestamp"),
        Index("ix_events_project_type", "project_id", "event_type"),
        Index("ix_events_payload_gin", "payload", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # External idempotency key from the universal event format (e.g. "evt_001").
    event_id: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    project: Mapped[Project] = relationship(back_populates="events")
    session: Mapped[Session | None] = relationship(back_populates="events")
    agent: Mapped[Agent] = relationship()

    @property
    def agent_name(self) -> str:
        """Agent slug (e.g. ``claude``) for schema serialization."""
        return self.agent.name


class Memory(Base):
    """A piece of project knowledge shared across agents."""

    __tablename__ = "memories"
    __table_args__ = (
        Index("ix_memories_project_type", "project_id", "memory_type"),
        Index("ix_memories_project_updated", "project_id", "updated_at"),
        Index("ix_memories_project_status", "project_id", "status"),
        Index("ix_memories_project_category", "project_id", "category"),
        Index("ix_memories_project_source_agent", "project_id", "source_agent_id"),
        Index("ix_memories_deleted_at", "deleted_at"),
        Index("ix_memories_embedding_space", "project_id", "embedding_provider", "embedding_model"),
        Index(
            "ix_memories_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_memories_search_vector_gin", "search_vector", postgresql_using="gin"),
        Index(
            "ix_memories_retrieval_rank",
            "project_id",
            "status",
            "importance",
            "confidence",
            "updated_at",
            "id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_memories_retrieval_recent",
            "project_id",
            "status",
            "updated_at",
            "created_at",
            "id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "category IN ('working', 'semantic', 'episodic')", name="category_valid"
        ),
        CheckConstraint(
            "status IN ('candidate', 'active', 'superseded', 'disputed', 'expired')",
            name="status_valid",
        ),
        CheckConstraint(
            "extraction_method IN ('explicit', 'deterministic', 'llm')",
            name="extraction_method_valid",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        CheckConstraint("importance >= 0 AND importance <= 1", name="importance_range"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    memory_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="note",
        server_default=text("'note'"),
    )
    category: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="semantic",
        server_default=text("'semantic'"),
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="active",
        server_default=text("'active'"),
    )
    confidence: Mapped[float] = mapped_column(
        Double, nullable=False, default=1.0, server_default=text("1.0")
    )
    importance: Mapped[float] = mapped_column(
        Double, nullable=False, default=0.5, server_default=text("0.5")
    )
    extraction_method: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="explicit",
        server_default=text("'explicit'"),
    )
    user_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    source_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Embeddings are optional; pgvector remains vector(1536) in Phase 2.
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSION), nullable=True
    )
    embedding_provider: Mapped[str | None] = mapped_column(String(100), nullable=True)
    embedding_model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    deletion_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    search_vector: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed(MEMORY_SEARCH_EXPRESSION, persisted=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    project: Mapped[Project] = relationship(back_populates="memories")
    source_agent: Mapped[Agent | None] = relationship()
    source_event: Mapped[Event | None] = relationship()
    source_session: Mapped[Session | None] = relationship(foreign_keys=[source_session_id])
    versions: Mapped[list[MemoryVersion]] = relationship(
        back_populates="memory",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    evidence: Mapped[list[MemoryEvidence]] = relationship(
        back_populates="memory",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    relations_from: Mapped[list[MemoryRelation]] = relationship(
        foreign_keys="MemoryRelation.from_memory_id",
        back_populates="from_memory",
        passive_deletes=True,
    )
    relations_to: Mapped[list[MemoryRelation]] = relationship(
        foreign_keys="MemoryRelation.to_memory_id",
        back_populates="to_memory",
        passive_deletes=True,
    )

    @property
    def source_agent_name(self) -> str | None:
        """Source agent slug (e.g. ``claude``) for schema serialization."""
        if self.source_agent is None:
            return None
        return self.source_agent.name


class MemoryVersion(Base):
    """Immutable snapshot of a memory at a given version number."""

    __tablename__ = "memory_versions"
    __table_args__ = (
        UniqueConstraint("memory_id", "version", name="uq_memory_versions_memory_version"),
        CheckConstraint(
            "category IN ('working', 'semantic', 'episodic')", name="category_valid"
        ),
        CheckConstraint(
            "status IN ('candidate', 'active', 'superseded', 'disputed', 'expired')",
            name="status_valid",
        ),
        CheckConstraint(
            "extraction_method IN ('explicit', 'deterministic', 'llm')",
            name="extraction_method_valid",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        CheckConstraint("importance >= 0 AND importance <= 1", name="importance_range"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    memory_type: Mapped[str] = mapped_column(String(50), nullable=False)
    category: Mapped[str] = mapped_column(
        String(20), nullable=False, default="semantic", server_default=text("'semantic'")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="active", server_default=text("'active'")
    )
    confidence: Mapped[float] = mapped_column(
        Double, nullable=False, default=1.0, server_default=text("1.0")
    )
    importance: Mapped[float] = mapped_column(
        Double, nullable=False, default=0.5, server_default=text("0.5")
    )
    extraction_method: Mapped[str] = mapped_column(
        String(20), nullable=False, default="explicit", server_default=text("'explicit'")
    )
    user_confirmed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    source_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = _created_at()

    memory: Mapped[Memory] = relationship(back_populates="versions")
    source_agent: Mapped[Agent | None] = relationship()
    source_event: Mapped[Event | None] = relationship()
    source_session: Mapped[Session | None] = relationship(foreign_keys=[source_session_id])


class MemoryRelation(Base):
    """A typed directed relation between two memories."""

    __tablename__ = "memory_relations"
    __table_args__ = (
        UniqueConstraint(
            "from_memory_id",
            "to_memory_id",
            "relation_type",
            name="uq_memory_relations_from_to_type",
        ),
        CheckConstraint(
            "from_memory_id <> to_memory_id",
            name="from_memory_differs_from_to_memory",
        ),
        Index("ix_memory_relations_to_memory_id", "to_memory_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    from_memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    to_memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    relation_type: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    from_memory: Mapped[Memory] = relationship(
        foreign_keys=[from_memory_id], back_populates="relations_from"
    )
    to_memory: Mapped[Memory] = relationship(
        foreign_keys=[to_memory_id], back_populates="relations_to"
    )


class MemoryConflict(Base):
    """A detected contradiction between two project memories.

    Both memories are always preserved. Unresolved conflicts have status
    ``disputed``; every side without strictly stronger verification is marked
    ``disputed`` through the lifecycle service. Resolving a conflict supersedes at most one side and
    keeps the other as the active replacement. ``version`` provides optimistic
    locking for concurrent resolutions.
    """

    __tablename__ = "memory_conflicts"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "older_memory_id",
            "newer_memory_id",
            "conflict_type",
            name="uq_memory_conflicts_project_pair_type",
        ),
        CheckConstraint(
            "older_memory_id <> newer_memory_id", name="memories_differ"
        ),
        CheckConstraint(
            "conflict_type IN ('contradiction', 'duplicate', 'supersession', "
            "'temporal', 'other')",
            name="conflict_type_valid",
        ),
        CheckConstraint(
            "status IN ('disputed', 'resolved', 'dismissed')",
            name="status_valid",
        ),
        CheckConstraint(
            "resolution IS NULL OR resolution IN ('supersede_older', "
            "'supersede_newer', 'keep_both', 'dismiss')",
            name="resolution_valid",
        ),
        CheckConstraint(
            "detected_by IN ('deterministic', 'llm', 'manual')",
            name="detected_by_valid",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="confidence_range",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index(
            "ix_memory_conflicts_project_status", "project_id", "status"
        ),
        Index("ix_memory_conflicts_older_memory", "older_memory_id"),
        Index("ix_memory_conflicts_newer_memory", "newer_memory_id"),
        Index(
            "ix_memory_conflicts_project_created", "project_id", "created_at"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    older_memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    newer_memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    conflict_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="contradiction",
        server_default=text("'contradiction'"),
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="disputed",
        server_default=text("'disputed'"),
    )
    resolution: Mapped[str | None] = mapped_column(String(50), nullable=True)
    detected_by: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="deterministic",
        server_default=text("'deterministic'"),
    )
    rule: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Double, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    resolution_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    conflict_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    older_memory: Mapped[Memory] = relationship(foreign_keys=[older_memory_id])
    newer_memory: Mapped[Memory] = relationship(foreign_keys=[newer_memory_id])


class MemoryEvidence(Base):
    """Provenance/evidence link between a memory and one source event/activity."""

    __tablename__ = "memory_evidence"
    __table_args__ = (
        Index("ix_memory_evidence_memory_id", "memory_id"),
        Index("ix_memory_evidence_project_id", "project_id"),
        Index("ix_memory_evidence_event_id", "event_id"),
        UniqueConstraint(
            "memory_id",
            "event_id",
            "evidence_type",
            name="uq_memory_evidence_memory_event_type",
            postgresql_nulls_not_distinct=True,
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    memory_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_external_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    source_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="SET NULL"),
        nullable=True,
    )
    evidence_type: Mapped[str] = mapped_column(String(30), nullable=False)
    quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = _created_at()

    memory: Mapped[Memory] = relationship(back_populates="evidence")
    event: Mapped[Event | None] = relationship()
    source_agent: Mapped[Agent | None] = relationship()
    source_session: Mapped[Session | None] = relationship(foreign_keys=[source_session_id])


class MemoryLifecycleTransition(Base):
    """Append-only audit trail for creation, lifecycle, deletion and purge actions."""

    __tablename__ = "memory_lifecycle_transitions"
    __table_args__ = (
        Index("ix_memory_lifecycle_transitions_memory_created", "memory_id", "created_at"),
        Index("ix_memory_lifecycle_transitions_project_created", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    memory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="SET NULL"),
        nullable=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    action: Mapped[str] = mapped_column(String(50), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    memory_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    memory_title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    transition_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = _created_at()

    memory: Mapped[Memory | None] = relationship()


class ProcessingJob(Base):
    """Durable PostgreSQL-backed processing job/outbox record."""

    __tablename__ = "processing_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name="status_valid",
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("retry_count >= 0", name="retry_count_non_negative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        CheckConstraint(
            "attempts <= max_attempts", name="attempts_within_max"
        ),
        CheckConstraint(
            "last_error IS NULL OR char_length(last_error) <= 2000",
            name="last_error_bounded",
        ),
        Index(
            "uq_processing_jobs_project_dedup",
            "project_id",
            "job_type",
            "deduplication_key",
            unique=True,
            postgresql_where=text(
                "project_id IS NOT NULL AND deduplication_key IS NOT NULL"
            ),
        ),
        Index(
            "uq_processing_jobs_global_dedup",
            "job_type",
            "deduplication_key",
            unique=True,
            postgresql_where=text(
                "project_id IS NULL AND deduplication_key IS NOT NULL"
            ),
        ),
        Index(
            "ix_processing_jobs_claim",
            "status",
            "next_retry_at",
            "created_at",
        ),
        Index(
            "ix_processing_jobs_status_lease",
            "status",
            "lease_expires_at",
        ),
        Index(
            "ix_processing_jobs_project_status",
            "project_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_processing_jobs_type_status",
            "job_type",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=True,
    )
    job_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    deduplication_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3, server_default=text("3")
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processing_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    worker_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    lease_token: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class EventGroup(Base):
    """A deterministic development-activity group of related events.

    Events are bucketed per project, session and activity type; events in the
    same bucket whose timestamps stay inside the configurable grouping window
    join the same group. ``group_key`` is a deterministic hash so group creation
    is idempotent and race-safe.
    """

    __tablename__ = "event_groups"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "group_key",
            name="uq_event_groups_project_group_key",
        ),
        Index(
            "ix_event_groups_lookup",
            "project_id",
            "session_id",
            "activity_type",
            "last_event_at",
        ),
        Index(
            "ix_event_groups_project_activity",
            "project_id",
            "activity_type",
            "last_event_at",
        ),
        CheckConstraint("event_count >= 0", name="event_count_non_negative"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="RESTRICT"),
        nullable=True,
    )
    group_key: Mapped[str] = mapped_column(String(100), nullable=False)
    activity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    event_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    first_event_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_event_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    project: Mapped[Project] = relationship()
    session: Mapped[Session | None] = relationship()
    agent: Mapped[Agent | None] = relationship()
    members: Mapped[list[EventGroupMember]] = relationship(
        back_populates="group",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class EventGroupMember(Base):
    """Membership of one event in exactly one deterministic event group."""

    __tablename__ = "event_group_members"
    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "event_id",
            name="uq_event_group_members_group_event",
        ),
        # One event belongs to at most one group (deterministic grouping).
        UniqueConstraint("event_id", name="uq_event_group_members_event"),
        Index("ix_event_group_members_group_id", "group_id"),
        Index("ix_event_group_members_project_id", "project_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("event_groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at: Mapped[datetime] = _created_at()

    group: Mapped[EventGroup] = relationship(back_populates="members")
    event: Mapped[Event] = relationship()


class ExtractionRun(Base):
    """One idempotent extraction pass over an event group.

    ``run_key`` deterministically fingerprints the group's event set and the
    extraction method, so reprocessing an unchanged group short-circuits
    instead of duplicating memories or provenance.
    """

    __tablename__ = "extraction_runs"
    __table_args__ = (
        UniqueConstraint(
            "group_id", "run_key", name="uq_extraction_runs_group_run_key"
        ),
        CheckConstraint("method IN ('deterministic', 'llm')", name="method_valid"),
        CheckConstraint("status IN ('completed', 'failed')", name="status_valid"),
        CheckConstraint(
            "covered_event_count >= 0", name="covered_event_count_non_negative"
        ),
        CheckConstraint("created_count >= 0", name="created_count_non_negative"),
        CheckConstraint("duplicate_count >= 0", name="duplicate_count_non_negative"),
        CheckConstraint("rejected_count >= 0", name="rejected_count_non_negative"),
        CheckConstraint("skipped_count >= 0", name="skipped_count_non_negative"),
        CheckConstraint(
            "error IS NULL OR char_length(error) <= 2000",
            name="error_bounded",
        ),
        Index("ix_extraction_runs_project_created", "project_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("event_groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_key: Mapped[str] = mapped_column(String(100), nullable=False)
    method: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="deterministic",
        server_default=text("'deterministic'"),
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    covered_event_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    created_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    duplicate_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    rejected_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    skipped_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    group: Mapped[EventGroup] = relationship()
    outcomes: Mapped[list[ExtractionOutcome]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class ExtractionOutcome(Base):
    """Per-candidate outcome of one extraction run.

    Records why each considered event became a memory candidate, a duplicate
    or a rejection so extraction decisions stay auditable.
    """

    __tablename__ = "extraction_outcomes"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('memory_created', 'duplicate', 'rejected')",
            name="outcome_valid",
        ),
        Index("ix_extraction_outcomes_run_id", "run_id"),
        Index("ix_extraction_outcomes_project_created", "project_id", "created_at"),
        Index("ix_extraction_outcomes_memory_id", "memory_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("extraction_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("event_groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    memory_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("memories.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("events.id", ondelete="SET NULL"),
        nullable=True,
    )
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    category: Mapped[str | None] = mapped_column(String(20), nullable=True)
    memory_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Double, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    outcome_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = _created_at()

    run: Mapped[ExtractionRun] = relationship(back_populates="outcomes")
    memory: Mapped[Memory | None] = relationship()
    event: Mapped[Event | None] = relationship()
