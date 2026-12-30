"""Phase 2 durable processing job/outbox schema.

Revision ID: 0003_phase2_processing_jobs
Revises: 0002_phase2_memory_schema
Create Date: 2026-12-30 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_phase2_processing_jobs"
down_revision: str | Sequence[str] | None = "0002_phase2_memory_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create durable PostgreSQL-backed processing jobs/outbox table."""
    op.create_table(
        "processing_jobs",
        sa.Column(
            "id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("project_id", sa.UUID(), nullable=True),
        sa.Column("job_type", sa.String(length=100), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("deduplication_key", sa.String(length=255), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "retry_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "max_attempts",
            sa.Integer(),
            server_default=sa.text("3"),
            nullable=False,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processing_finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worker_id", sa.String(length=200), nullable=True),
        sa.Column("lease_token", sa.UUID(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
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
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name=op.f("ck_processing_jobs_status_valid"),
        ),
        sa.CheckConstraint(
            "attempts >= 0", name=op.f("ck_processing_jobs_attempts_non_negative")
        ),
        sa.CheckConstraint(
            "retry_count >= 0",
            name=op.f("ck_processing_jobs_retry_count_non_negative"),
        ),
        sa.CheckConstraint(
            "max_attempts >= 1",
            name=op.f("ck_processing_jobs_max_attempts_positive"),
        ),
        sa.CheckConstraint(
            "attempts <= max_attempts",
            name=op.f("ck_processing_jobs_attempts_within_max"),
        ),
        sa.CheckConstraint(
            "last_error IS NULL OR char_length(last_error) <= 2000",
            name=op.f("ck_processing_jobs_last_error_bounded"),
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["projects.id"],
            name=op.f("fk_processing_jobs_project_id_projects"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_processing_jobs")),
    )
    op.create_index(
        "uq_processing_jobs_project_dedup",
        "processing_jobs",
        ["project_id", "job_type", "deduplication_key"],
        unique=True,
        postgresql_where=sa.text(
            "project_id IS NOT NULL AND deduplication_key IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_processing_jobs_global_dedup",
        "processing_jobs",
        ["job_type", "deduplication_key"],
        unique=True,
        postgresql_where=sa.text(
            "project_id IS NULL AND deduplication_key IS NOT NULL"
        ),
    )
    op.create_index(
        "ix_processing_jobs_claim",
        "processing_jobs",
        ["status", "next_retry_at", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_processing_jobs_status_lease",
        "processing_jobs",
        ["status", "lease_expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_processing_jobs_project_status",
        "processing_jobs",
        ["project_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_processing_jobs_type_status",
        "processing_jobs",
        ["job_type", "status"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the durable processing jobs/outbox table."""
    op.drop_index("ix_processing_jobs_type_status", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_project_status", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_status_lease", table_name="processing_jobs")
    op.drop_index("ix_processing_jobs_claim", table_name="processing_jobs")
    op.drop_index("uq_processing_jobs_global_dedup", table_name="processing_jobs")
    op.drop_index("uq_processing_jobs_project_dedup", table_name="processing_jobs")
    op.drop_table("processing_jobs")
