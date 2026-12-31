"""Indexes for ordered, bounded retrieval of a project's memories.

Revision ID: 0006_phase2_retrieval_indexes
Revises: 0005_phase2_conflicts
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_phase2_retrieval_indexes"
down_revision: str | None = "0005_phase2_conflicts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = {
    "ix_memories_retrieval_rank": [
        "project_id",
        "status",
        "importance",
        "confidence",
        "updated_at",
        "id",
    ],
    "ix_memories_retrieval_recent": [
        "project_id",
        "status",
        "updated_at",
        "created_at",
        "id",
    ],
}


def upgrade() -> None:
    for name, columns in _INDEXES.items():
        op.create_index(
            name,
            "memories",
            columns,
            postgresql_where=sa.text("deleted_at IS NULL"),
        )


def downgrade() -> None:
    for name in _INDEXES:
        op.drop_index(name, table_name="memories")
