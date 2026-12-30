"""Phase 2 memory schema: classification, lifecycle, provenance, revisions, FTS.

Revision ID: 0002_phase2_memory_schema
Revises: 0001_initial_schema
Create Date: 2026-12-30 09:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_phase2_memory_schema"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OPENCODE_AGENT_ID = "00000000-0000-4000-8000-000000000003"
MEMORY_SEARCH_EXPRESSION = (
    "to_tsvector('english'::regconfig, "
    "coalesce(title, '') || ' ' || coalesce(content, ''))"
)


def upgrade() -> None:
    """Add Phase 2 memory metadata, provenance and lifecycle tables."""
    op.add_column(
        "projects",
        sa.Column(
            "memory_revision",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    # --- memories ---------------------------------------------------------
    op.add_column(
        "memories",
        sa.Column(
            "category",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'semantic'"),
        ),
    )
    op.add_column(
        "memories",
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
    )
    op.add_column(
        "memories",
        sa.Column(
            "confidence",
            sa.Double(),
            nullable=False,
            server_default=sa.text("1.0"),
        ),
    )
    op.add_column(
        "memories",
        sa.Column(
            "importance",
            sa.Double(),
            nullable=False,
            server_default=sa.text("0.5"),
        ),
    )
    op.add_column(
        "memories",
        sa.Column(
            "extraction_method",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'explicit'"),
        ),
    )
    op.add_column(
        "memories",
        sa.Column(
            "user_confirmed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column("memories", sa.Column("source_session_id", sa.UUID(), nullable=True))
    op.add_column(
        "memories", sa.Column("embedding_provider", sa.String(length=100), nullable=True)
    )
    op.add_column(
        "memories", sa.Column("embedding_model", sa.String(length=200), nullable=True)
    )
    op.add_column(
        "memories",
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "memories",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "memories", sa.Column("deleted_by", sa.String(length=100), nullable=True)
    )
    op.add_column("memories", sa.Column("deletion_reason", sa.Text(), nullable=True))
    op.add_column(
        "memories",
        sa.Column("purge_after", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "memories",
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(MEMORY_SEARCH_EXPRESSION, persisted=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        op.f("fk_memories_source_session_id_sessions"),
        "memories",
        "sessions",
        ["source_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_memories_project_status", "memories", ["project_id", "status"], unique=False
    )
    op.create_index(
        "ix_memories_project_category",
        "memories",
        ["project_id", "category"],
        unique=False,
    )
    op.create_index(
        "ix_memories_project_source_agent",
        "memories",
        ["project_id", "source_agent_id"],
        unique=False,
    )
    op.create_index("ix_memories_deleted_at", "memories", ["deleted_at"], unique=False)
    op.create_index(
        "ix_memories_embedding_space",
        "memories",
        ["project_id", "embedding_provider", "embedding_model"],
        unique=False,
    )
    op.create_index(
        "ix_memories_search_vector_gin",
        "memories",
        ["search_vector"],
        unique=False,
        postgresql_using="gin",
    )

    # --- memory_versions: snapshot classification/lifecycle metadata ------
    op.add_column(
        "memory_versions",
        sa.Column(
            "category",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'semantic'"),
        ),
    )
    op.add_column(
        "memory_versions",
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
    )
    op.add_column(
        "memory_versions",
        sa.Column(
            "confidence",
            sa.Double(),
            nullable=False,
            server_default=sa.text("1.0"),
        ),
    )
    op.add_column(
        "memory_versions",
        sa.Column(
            "importance",
            sa.Double(),
            nullable=False,
            server_default=sa.text("0.5"),
        ),
    )
    op.add_column(
        "memory_versions",
        sa.Column(
            "extraction_method",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'explicit'"),
        ),
    )
    op.add_column(
        "memory_versions",
        sa.Column(
            "user_confirmed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "memory_versions", sa.Column("source_session_id", sa.UUID(), nullable=True)
    )
    op.create_foreign_key(
        op.f("fk_memory_versions_source_session_id_sessions"),
        "memory_versions",
        "sessions",
        ["source_session_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # --- memory_evidence --------------------------------------------------
    op.create_table(
        "memory_evidence",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("memory_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=True),
        sa.Column("event_external_id", sa.String(length=200), nullable=True),
        sa.Column("source_session_id", sa.UUID(), nullable=True),
        sa.Column("source_agent_id", sa.UUID(), nullable=True),
        sa.Column("evidence_type", sa.String(length=30), nullable=False),
        sa.Column("quote", sa.Text(), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["memory_id"],
            ["memories.id"],
            name=op.f("fk_memory_evidence_memory_id_memories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_memory_evidence_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["events.id"],
            name=op.f("fk_memory_evidence_event_id_events"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["source_session_id"],
            ["sessions.id"],
            name=op.f("fk_memory_evidence_source_session_id_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["source_agent_id"],
            ["agents.id"],
            name=op.f("fk_memory_evidence_source_agent_id_agents"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_evidence")),
        sa.UniqueConstraint(
            "memory_id",
            "event_id",
            "evidence_type",
            name="uq_memory_evidence_memory_event_type",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_index(
        "ix_memory_evidence_memory_id", "memory_evidence", ["memory_id"], unique=False
    )
    op.create_index(
        "ix_memory_evidence_project_id", "memory_evidence", ["project_id"], unique=False
    )
    op.create_index(
        "ix_memory_evidence_event_id", "memory_evidence", ["event_id"], unique=False
    )

    # --- memory_lifecycle_transitions -------------------------------------
    op.create_table(
        "memory_lifecycle_transitions",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("memory_id", sa.UUID(), nullable=True),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("action", sa.String(length=50), nullable=False),
        sa.Column("from_status", sa.String(length=20), nullable=True),
        sa.Column("to_status", sa.String(length=20), nullable=True),
        sa.Column("actor", sa.String(length=100), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("memory_version", sa.Integer(), nullable=True),
        sa.Column("memory_title", sa.String(length=500), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["memory_id"],
            ["memories.id"],
            name=op.f("fk_memory_lifecycle_transitions_memory_id_memories"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_memory_lifecycle_transitions_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_lifecycle_transitions")),
    )
    op.create_index(
        "ix_memory_lifecycle_transitions_memory_created",
        "memory_lifecycle_transitions",
        ["memory_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_memory_lifecycle_transitions_project_created",
        "memory_lifecycle_transitions",
        ["project_id", "created_at"],
        unique=False,
    )

    # --- constraints on memories and versions -----------------------------
    for table in ("memories", "memory_versions"):
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_category_valid "
            "CHECK (category IN ('working', 'semantic', 'episodic'))"
        )
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_status_valid "
            "CHECK (status IN ('candidate', 'active', 'superseded', 'disputed', 'expired'))"
        )
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_extraction_method_valid "
            "CHECK (extraction_method IN ('explicit', 'deterministic', 'llm'))"
        )
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_confidence_range "
            "CHECK (confidence >= 0 AND confidence <= 1)"
        )
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_importance_range "
            "CHECK (importance >= 0 AND importance <= 1)"
        )
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_version_positive "
            "CHECK (version >= 1)"
        )

    # --- conservative backfill of existing Phase 1 data ------------------
    # Phase 1 only had explicit creation/save_memory, so all existing rows are
    # treated as user-confirmed explicit memories in the active state. The
    # migration origin is recorded separately in memory_evidence and
    # memory_lifecycle_transitions rather than muddying extraction_method.
    # Classification follows the Phase 2 mapping.
    op.execute(
        """
        UPDATE memories
        SET category = CASE
                WHEN memory_type = 'task' THEN 'working'
                WHEN memory_type = 'bugfix' THEN 'episodic'
                ELSE 'semantic'
            END,
            status = 'active',
            extraction_method = 'explicit',
            user_confirmed = true,
            confidence = 1.0,
            importance = 0.5,
            version = COALESCE(
                (SELECT MAX(mv.version) FROM memory_versions mv WHERE mv.memory_id = memories.id),
                1
            ),
            source_session_id = COALESCE(
                (SELECT e.session_id FROM events e WHERE e.id = memories.source_event_id),
                NULL
            )
        """
    )
    op.execute(
        """
        UPDATE memory_versions mv
        SET category = CASE
                WHEN mv.memory_type = 'task' THEN 'working'
                WHEN mv.memory_type = 'bugfix' THEN 'episodic'
                ELSE 'semantic'
            END,
            status = 'active',
            extraction_method = 'explicit',
            user_confirmed = true,
            confidence = 1.0,
            importance = 0.5,
            source_session_id = COALESCE(
                (SELECT e.session_id FROM events e WHERE e.id = mv.source_event_id),
                (SELECT e.session_id FROM events e WHERE e.id = m.source_event_id),
                NULL
            )
        FROM memories m
        WHERE mv.memory_id = m.id
        """
    )

    # One backfill evidence row per existing memory. Event provenance is kept
    # when present; otherwise a provenance-only row records the migration.
    op.execute(
        """
        INSERT INTO memory_evidence (
            memory_id, project_id, event_id, event_external_id,
            source_session_id, source_agent_id, evidence_type, quote, metadata
        )
        SELECT m.id,
               m.project_id,
               m.source_event_id,
               e.event_id,
               COALESCE(m.source_session_id, e.session_id),
               COALESCE(m.source_agent_id, e.agent_id),
               'backfill',
               NULL,
               jsonb_build_object(
                   'migration', '0002_phase2_memory_schema',
                   'backfilled', true,
                   'original_memory_type', m.memory_type
               )
        FROM memories m
        LEFT JOIN events e ON e.id = m.source_event_id
        """
    )

    # Record the backfill lifecycle transition for auditability.
    op.execute(
        """
        INSERT INTO memory_lifecycle_transitions (
            memory_id, project_id, action, from_status, to_status,
            actor, reason, memory_version, memory_title, metadata
        )
        SELECT m.id,
               m.project_id,
               'backfill',
               NULL,
               'active',
               'migration',
               'Phase 1 memory migrated to Phase 2 lifecycle active state',
               m.version,
               m.title,
               jsonb_build_object('migration', '0002_phase2_memory_schema')
        FROM memories m
        """
    )

    # Seed OpenCode as a built-in agent (idempotent if already present).
    op.execute(
        sa.text(
            "INSERT INTO agents (id, name, display_name) VALUES "
            f"('{OPENCODE_AGENT_ID}', 'opencode', 'OpenCode') "
            "ON CONFLICT (name) DO NOTHING"
        )
    )


def downgrade() -> None:
    """Remove Phase 2 memory metadata/tables; Phase 1 rows remain intact."""
    op.drop_table("memory_lifecycle_transitions")
    op.drop_index("ix_memory_evidence_event_id", table_name="memory_evidence")
    op.drop_index("ix_memory_evidence_project_id", table_name="memory_evidence")
    op.drop_index("ix_memory_evidence_memory_id", table_name="memory_evidence")
    op.drop_table("memory_evidence")

    for constraint in (
        "ck_memory_versions_version_positive",
        "ck_memory_versions_importance_range",
        "ck_memory_versions_confidence_range",
        "ck_memory_versions_extraction_method_valid",
        "ck_memory_versions_status_valid",
        "ck_memory_versions_category_valid",
    ):
        op.execute(f"ALTER TABLE memory_versions DROP CONSTRAINT {constraint}")
    op.drop_constraint(
        op.f("fk_memory_versions_source_session_id_sessions"),
        "memory_versions",
        type_="foreignkey",
    )
    for column in (
        "source_session_id",
        "user_confirmed",
        "extraction_method",
        "importance",
        "confidence",
        "status",
        "category",
    ):
        op.drop_column("memory_versions", column)

    for constraint in (
        "ck_memories_version_positive",
        "ck_memories_extraction_method_valid",
        "ck_memories_importance_range",
        "ck_memories_confidence_range",
        "ck_memories_status_valid",
        "ck_memories_category_valid",
    ):
        op.execute(f"ALTER TABLE memories DROP CONSTRAINT {constraint}")
    op.drop_index("ix_memories_search_vector_gin", table_name="memories")
    op.drop_index("ix_memories_embedding_space", table_name="memories")
    op.drop_index("ix_memories_deleted_at", table_name="memories")
    op.drop_index("ix_memories_project_source_agent", table_name="memories")
    op.drop_index("ix_memories_project_category", table_name="memories")
    op.drop_index("ix_memories_project_status", table_name="memories")
    op.drop_constraint(
        op.f("fk_memories_source_session_id_sessions"), "memories", type_="foreignkey"
    )
    for column in (
        "search_vector",
        "purge_after",
        "deletion_reason",
        "deleted_by",
        "deleted_at",
        "version",
        "embedding_model",
        "embedding_provider",
        "source_session_id",
        "user_confirmed",
        "extraction_method",
        "importance",
        "confidence",
        "status",
        "category",
    ):
        op.drop_column("memories", column)

    op.drop_column("projects", "memory_revision")

    # Remove the seeded OpenCode agent on rollback unless user data referenced
    # it. Leaving a referenced row avoids breaking Phase 1 provenance FKs.
    op.execute(
        f"""
        DELETE FROM agents a
        WHERE a.id = '{OPENCODE_AGENT_ID}'
          AND a.name = 'opencode'
          AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.agent_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM events e WHERE e.agent_id = a.id)
          AND NOT EXISTS (SELECT 1 FROM memories m WHERE m.source_agent_id = a.id)
          AND NOT EXISTS (
              SELECT 1 FROM memory_versions mv WHERE mv.source_agent_id = a.id
          )
        """
    )
