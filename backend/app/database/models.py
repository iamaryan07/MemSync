"""SQLAlchemy ORM models for the MemSync Phase 1 schema.

Tables:
- projects: registered repositories/projects.
- agents: known coding agents (claude, codex, ...).
- sessions: an agent working session inside a project.
- events: universal event log with idempotent external event IDs.
- memories: project knowledge with provenance and optional embeddings.
- memory_versions: immutable snapshots for memory provenance.
- memory_relations: typed links between memories.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    DateTime,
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
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, MappedColumn, mapped_column, relationship

EMBEDDING_DIMENSION = 1536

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
        Index(
            "ix_memories_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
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
    # Embeddings are optional in Phase 1; pgvector is ready for Phase 2.
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIMENSION), nullable=True
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    project: Mapped[Project] = relationship(back_populates="memories")
    source_agent: Mapped[Agent | None] = relationship()
    source_event: Mapped[Event | None] = relationship()
    versions: Mapped[list[MemoryVersion]] = relationship(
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
    created_at: Mapped[datetime] = _created_at()

    memory: Mapped[Memory] = relationship(back_populates="versions")
    source_agent: Mapped[Agent | None] = relationship()
    source_event: Mapped[Event | None] = relationship()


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
