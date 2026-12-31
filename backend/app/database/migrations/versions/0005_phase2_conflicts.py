"""Phase 2 conflict detection and resolution records.

Revision ID: 0005_phase2_conflicts
Revises: 0004_phase2_extraction
Create Date: 2026-12-31 11:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_phase2_conflicts"
down_revision: str | Sequence[str] | None = "0004_phase2_extraction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the append-friendly conflict record table and indexes."""
    op.create_table(
        "memory_conflicts",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("older_memory_id", sa.UUID(), nullable=False),
        sa.Column("newer_memory_id", sa.UUID(), nullable=False),
        sa.Column(
            "conflict_type",
            sa.String(length=50),
            server_default=sa.text("'contradiction'"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'disputed'"),
            nullable=False,
        ),
        sa.Column("resolution", sa.String(length=50), nullable=True),
        sa.Column(
            "detected_by",
            sa.String(length=30),
            server_default=sa.text("'deterministic'"),
            nullable=False,
        ),
        sa.Column("rule", sa.String(length=100), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("confidence", sa.Double(), nullable=True),
        sa.Column("resolved_by", sa.String(length=100), nullable=True),
        sa.Column("resolution_reason", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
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
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "older_memory_id <> newer_memory_id",
            name=op.f("ck_memory_conflicts_memories_differ"),
        ),
        sa.CheckConstraint(
            "conflict_type IN ('contradiction', 'duplicate', 'supersession', "
            "'temporal', 'other')",
            name=op.f("ck_memory_conflicts_conflict_type_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('disputed', 'resolved', 'dismissed')",
            name=op.f("ck_memory_conflicts_status_valid"),
        ),
        sa.CheckConstraint(
            "resolution IS NULL OR resolution IN ('supersede_older', "
            "'supersede_newer', 'keep_both', 'dismiss')",
            name=op.f("ck_memory_conflicts_resolution_valid"),
        ),
        sa.CheckConstraint(
            "detected_by IN ('deterministic', 'llm', 'manual')",
            name=op.f("ck_memory_conflicts_detected_by_valid"),
        ),
        sa.CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name=op.f("ck_memory_conflicts_confidence_range"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_memory_conflicts_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_memory_conflicts_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["older_memory_id"],
            ["memories.id"],
            name=op.f("fk_memory_conflicts_older_memory_id_memories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["newer_memory_id"],
            ["memories.id"],
            name=op.f("fk_memory_conflicts_newer_memory_id_memories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_memory_conflicts")),
        sa.UniqueConstraint(
            "project_id",
            "older_memory_id",
            "newer_memory_id",
            "conflict_type",
            name="uq_memory_conflicts_project_pair_type",
        ),
    )
    op.create_index(
        "ix_memory_conflicts_project_status",
        "memory_conflicts",
        ["project_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_memory_conflicts_older_memory",
        "memory_conflicts",
        ["older_memory_id"],
        unique=False,
    )
    op.create_index(
        "ix_memory_conflicts_newer_memory",
        "memory_conflicts",
        ["newer_memory_id"],
        unique=False,
    )
    op.create_index(
        "ix_memory_conflicts_project_created",
        "memory_conflicts",
        ["project_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Remove conflict records and their indexes."""
    op.drop_index(
        "ix_memory_conflicts_project_created", table_name="memory_conflicts"
    )
    op.drop_index(
        "ix_memory_conflicts_newer_memory", table_name="memory_conflicts"
    )
    op.drop_index(
        "ix_memory_conflicts_older_memory", table_name="memory_conflicts"
    )
    op.drop_index(
        "ix_memory_conflicts_project_status", table_name="memory_conflicts"
    )
    op.drop_table("memory_conflicts")
