"""Phase 2 deterministic event grouping and extraction schema.

Revision ID: 0004_phase2_extraction
Revises: 0003_phase2_processing_jobs
Create Date: 2026-12-30 13:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_phase2_extraction"
down_revision: str | Sequence[str] | None = "0003_phase2_processing_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create event groups, membership, extraction runs and outcomes."""
    # --- event_groups: deterministic activity buckets ---------------------
    op.create_table(
        "event_groups",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("session_id", sa.UUID(), nullable=True),
        sa.Column("agent_id", sa.UUID(), nullable=True),
        sa.Column("group_key", sa.String(length=100), nullable=False),
        sa.Column("activity_type", sa.String(length=50), nullable=False),
        sa.Column(
            "event_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("first_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_count >= 0", name=op.f("ck_event_groups_event_count_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_event_groups_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["sessions.id"],
            name=op.f("fk_event_groups_session_id_sessions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.id"],
            name=op.f("fk_event_groups_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_groups")),
        sa.UniqueConstraint(
            "project_id",
            "group_key",
            name=op.f("uq_event_groups_project_group_key"),
        ),
    )
    op.create_index(
        "ix_event_groups_lookup",
        "event_groups",
        ["project_id", "session_id", "activity_type", "last_event_at"],
        unique=False,
    )
    op.create_index(
        "ix_event_groups_project_activity",
        "event_groups",
        ["project_id", "activity_type", "last_event_at"],
        unique=False,
    )

    # --- event_group_members: single-group membership per event ------------
    op.create_table(
        "event_group_members",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["event_groups.id"],
            name=op.f("fk_event_group_members_group_id_event_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["events.id"],
            name=op.f("fk_event_group_members_event_id_events"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_event_group_members_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_group_members")),
        sa.UniqueConstraint(
            "group_id",
            "event_id",
            name=op.f("uq_event_group_members_group_event"),
        ),
        sa.UniqueConstraint("event_id", name=op.f("uq_event_group_members_event")),
    )
    op.create_index(
        "ix_event_group_members_group_id",
        "event_group_members",
        ["group_id"],
        unique=False,
    )
    op.create_index(
        "ix_event_group_members_project_id",
        "event_group_members",
        ["project_id"],
        unique=False,
    )

    # --- extraction_runs: idempotent processing passes --------------------
    op.create_table(
        "extraction_runs",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("run_key", sa.String(length=100), nullable=False),
        sa.Column(
            "method",
            sa.String(length=20),
            server_default=sa.text("'deterministic'"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column(
            "covered_event_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "created_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "duplicate_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "rejected_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "skipped_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "method IN ('deterministic', 'llm')",
            name=op.f("ck_extraction_runs_method_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('completed', 'failed')",
            name=op.f("ck_extraction_runs_status_valid"),
        ),
        sa.CheckConstraint(
            "covered_event_count >= 0",
            name=op.f("ck_extraction_runs_covered_event_count_non_negative"),
        ),
        sa.CheckConstraint(
            "created_count >= 0",
            name=op.f("ck_extraction_runs_created_count_non_negative"),
        ),
        sa.CheckConstraint(
            "duplicate_count >= 0",
            name=op.f("ck_extraction_runs_duplicate_count_non_negative"),
        ),
        sa.CheckConstraint(
            "rejected_count >= 0",
            name=op.f("ck_extraction_runs_rejected_count_non_negative"),
        ),
        sa.CheckConstraint(
            "skipped_count >= 0",
            name=op.f("ck_extraction_runs_skipped_count_non_negative"),
        ),
        sa.CheckConstraint(
            "error IS NULL OR char_length(error) <= 2000",
            name=op.f("ck_extraction_runs_error_bounded"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["event_groups.id"],
            name=op.f("fk_extraction_runs_group_id_event_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_extraction_runs_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_extraction_runs")),
        sa.UniqueConstraint(
            "group_id",
            "run_key",
            name=op.f("uq_extraction_runs_group_run_key"),
        ),
    )
    op.create_index(
        "ix_extraction_runs_project_created",
        "extraction_runs",
        ["project_id", "created_at"],
        unique=False,
    )

    # --- extraction_outcomes: per-candidate audit -------------------------
    op.create_table(
        "extraction_outcomes",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("outcome", sa.String(length=30), nullable=False),
        sa.Column("memory_id", sa.UUID(), nullable=True),
        sa.Column("event_id", sa.UUID(), nullable=True),
        sa.Column("title", sa.String(length=500), nullable=True),
        sa.Column("category", sa.String(length=20), nullable=True),
        sa.Column("memory_type", sa.String(length=50), nullable=True),
        sa.Column("confidence", sa.Double(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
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
        sa.CheckConstraint(
            "outcome IN ('memory_created', 'duplicate', 'rejected')",
            name=op.f("ck_extraction_outcomes_outcome_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["extraction_runs.id"],
            name=op.f("fk_extraction_outcomes_run_id_extraction_runs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["event_groups.id"],
            name=op.f("fk_extraction_outcomes_group_id_event_groups"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_extraction_outcomes_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["memory_id"],
            ["memories.id"],
            name=op.f("fk_extraction_outcomes_memory_id_memories"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["events.id"],
            name=op.f("fk_extraction_outcomes_event_id_events"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_extraction_outcomes")),
    )
    op.create_index(
        "ix_extraction_outcomes_run_id",
        "extraction_outcomes",
        ["run_id"],
        unique=False,
    )
    op.create_index(
        "ix_extraction_outcomes_project_created",
        "extraction_outcomes",
        ["project_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_extraction_outcomes_memory_id",
        "extraction_outcomes",
        ["memory_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the deterministic grouping and extraction tables."""
    op.drop_index(
        "ix_extraction_outcomes_memory_id", table_name="extraction_outcomes"
    )
    op.drop_index(
        "ix_extraction_outcomes_project_created", table_name="extraction_outcomes"
    )
    op.drop_index("ix_extraction_outcomes_run_id", table_name="extraction_outcomes")
    op.drop_table("extraction_outcomes")
    op.drop_index(
        "ix_extraction_runs_project_created", table_name="extraction_runs"
    )
    op.drop_table("extraction_runs")
    op.drop_index(
        "ix_event_group_members_project_id", table_name="event_group_members"
    )
    op.drop_index("ix_event_group_members_group_id", table_name="event_group_members")
    op.drop_table("event_group_members")
    op.drop_index(
        "ix_event_groups_project_activity", table_name="event_groups"
    )
    op.drop_index("ix_event_groups_lookup", table_name="event_groups")
    op.drop_table("event_groups")
