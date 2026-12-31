"""Phase 2 migration tests against a populated Phase 1 PostgreSQL database.

These tests use a dedicated temporary database (separate from the shared
``memsync_test`` database) so Alembic upgrade/downgrade can run without
disturbing the transactional test fixtures.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import asyncpg
import pytest
from alembic import command as alembic_command
from alembic.autogenerate import compare_metadata
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import REPO_ROOT
from app.database.models import OPENCODE_AGENT_ID, Base

MIGRATION_DATABASE_NAME = "memsync_migration_test"
PHASE1_REVISION = "0001_initial_schema"
PHASE2_REVISION = "0002_phase2_memory_schema"
PHASE3_REVISION = "0003_phase2_processing_jobs"
PHASE4_REVISION = "0004_phase2_extraction"
PHASE5_REVISION = "0005_phase2_conflicts"
PHASE6_REVISION = "0006_phase2_retrieval_indexes"
HEAD_REVISION = PHASE6_REVISION


def _alembic_config(database_url: str) -> AlembicConfig:
    config = AlembicConfig(str(REPO_ROOT / "backend" / "alembic.ini"))
    config.attributes["database_url"] = database_url
    return config


async def _recreate_database(base_url: str, database_name: str) -> None:
    parsed = make_url(base_url)
    admin = await asyncpg.connect(
        user=parsed.username,
        password=parsed.password,
        host=parsed.host or "127.0.0.1",
        port=parsed.port or 5432,
        database="postgres",
    )
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{database_name}"')
    finally:
        await admin.close()


async def _drop_database(base_url: str, database_name: str) -> None:
    parsed = make_url(base_url)
    admin = await asyncpg.connect(
        user=parsed.username,
        password=parsed.password,
        host=parsed.host or "127.0.0.1",
        port=parsed.port or 5432,
        database="postgres",
    )
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')
    finally:
        await admin.close()


@pytest.fixture
def migration_database_url(test_database_url: str) -> Iterator[str]:
    parsed = make_url(test_database_url)
    url = parsed.set(database=MIGRATION_DATABASE_NAME).render_as_string(
        hide_password=False
    )
    asyncio.run(_recreate_database(test_database_url, MIGRATION_DATABASE_NAME))
    try:
        yield url
    finally:
        asyncio.run(_drop_database(test_database_url, MIGRATION_DATABASE_NAME))


async def _seed_phase1(database_url: str) -> dict[str, Any]:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.begin() as conn:
            claude_id = await conn.scalar(
                text("SELECT id::text FROM agents WHERE name = 'claude'")
            )
            codex_id = await conn.scalar(
                text("SELECT id::text FROM agents WHERE name = 'codex'")
            )
            assert claude_id and codex_id

            project_id = await conn.scalar(
                text(
                    """
                    INSERT INTO projects (name, root_path, description)
                    VALUES (:name, :root_path, :description)
                    RETURNING id::text
                    """
                ),
                {
                    "name": "Migrated Phase 1",
                    "root_path": "/tmp/migrated-phase1",
                    "description": "Populated before Phase 2 migrations",
                },
            )
            claude_session_id = await conn.scalar(
                text(
                    """
                    INSERT INTO sessions (project_id, agent_id, external_session_id)
                    VALUES (CAST(:project_id AS uuid), CAST(:agent_id AS uuid), :external_id)
                    RETURNING id::text
                    """
                ),
                {
                    "project_id": project_id,
                    "agent_id": claude_id,
                    "external_id": "phase1-claude-session",
                },
            )
            codex_session_id = await conn.scalar(
                text(
                    """
                    INSERT INTO sessions (project_id, agent_id, external_session_id)
                    VALUES (CAST(:project_id AS uuid), CAST(:agent_id AS uuid), :external_id)
                    RETURNING id::text
                    """
                ),
                {
                    "project_id": project_id,
                    "agent_id": codex_id,
                    "external_id": "phase1-codex-session",
                },
            )
            decision_event_id = await conn.scalar(
                text(
                    """
                    INSERT INTO events (
                        event_id, project_id, session_id, agent_id,
                        event_type, payload, timestamp
                    )
                    VALUES (
                        :event_id, CAST(:project_id AS uuid),
                        CAST(:session_id AS uuid), CAST(:agent_id AS uuid),
                        :event_type, CAST(:payload AS jsonb), :timestamp
                    )
                    RETURNING id::text
                    """
                ),
                {
                    "event_id": "evt_phase1_decision",
                    "project_id": project_id,
                    "session_id": claude_session_id,
                    "agent_id": claude_id,
                    "event_type": "decision_recorded",
                    "payload": json.dumps({"decision": "Use PostgreSQL"}),
                    "timestamp": datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc),
                },
            )
            bugfix_event_id = await conn.scalar(
                text(
                    """
                    INSERT INTO events (
                        event_id, project_id, session_id, agent_id,
                        event_type, payload, timestamp
                    )
                    VALUES (
                        :event_id, CAST(:project_id AS uuid),
                        CAST(:session_id AS uuid), CAST(:agent_id AS uuid),
                        :event_type, CAST(:payload AS jsonb), :timestamp
                    )
                    RETURNING id::text
                    """
                ),
                {
                    "event_id": "evt_phase1_bugfix",
                    "project_id": project_id,
                    "session_id": codex_session_id,
                    "agent_id": codex_id,
                    "event_type": "error_resolved",
                    "payload": json.dumps({"error": "Connection pool exhaustion"}),
                    "timestamp": datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc),
                },
            )

            async def insert_memory(
                *,
                title: str,
                content: str,
                memory_type: str,
                source_agent_id: str | None,
                source_event_id: str | None,
            ) -> str:
                return await conn.scalar(
                    text(
                        """
                        INSERT INTO memories (
                            project_id, title, content, memory_type,
                            source_agent_id, source_event_id
                        )
                        VALUES (
                            CAST(:project_id AS uuid), :title, :content, :memory_type,
                            CAST(:source_agent_id AS uuid),
                            CAST(:source_event_id AS uuid)
                        )
                        RETURNING id::text
                        """
                    ),
                    {
                        "project_id": project_id,
                        "title": title,
                        "content": content,
                        "memory_type": memory_type,
                        "source_agent_id": source_agent_id,
                        "source_event_id": source_event_id,
                    },
                )

            decision_memory_id = await insert_memory(
                title="Authentication decision",
                content="Use PostgreSQL with pgvector",
                memory_type="decision",
                source_agent_id=claude_id,
                source_event_id=decision_event_id,
            )
            task_memory_id = await insert_memory(
                title="Implement login",
                content="Current task: add login endpoint",
                memory_type="task",
                source_agent_id=codex_id,
                source_event_id=None,
            )
            bugfix_memory_id = await insert_memory(
                title="Pool exhaustion fix",
                content="Fixed connection pooling bug",
                memory_type="bugfix",
                source_agent_id=codex_id,
                source_event_id=bugfix_event_id,
            )
            architecture_memory_id = await insert_memory(
                title="Backend architecture",
                content="FastAPI service backed by SQLAlchemy",
                memory_type="architecture",
                source_agent_id=claude_id,
                source_event_id=None,
            )

            async def insert_version(
                *,
                memory_id: str,
                version: int,
                title: str,
                content: str,
                memory_type: str,
                source_agent_id: str | None,
                source_event_id: str | None,
            ) -> None:
                await conn.execute(
                    text(
                        """
                        INSERT INTO memory_versions (
                            memory_id, version, title, content, memory_type,
                            source_agent_id, source_event_id
                        )
                        VALUES (
                            CAST(:memory_id AS uuid), :version, :title, :content,
                            :memory_type, CAST(:source_agent_id AS uuid),
                            CAST(:source_event_id AS uuid)
                        )
                        """
                    ),
                    {
                        "memory_id": memory_id,
                        "version": version,
                        "title": title,
                        "content": content,
                        "memory_type": memory_type,
                        "source_agent_id": source_agent_id,
                        "source_event_id": source_event_id,
                    },
                )

            # The current type differs from version 1 on purpose: version
            # backfill classification must follow each snapshot's own type.
            await insert_version(
                memory_id=decision_memory_id,
                version=1,
                title="Initial auth work",
                content="Task to choose auth strategy",
                memory_type="task",
                source_agent_id=claude_id,
                source_event_id=decision_event_id,
            )
            await insert_version(
                memory_id=decision_memory_id,
                version=2,
                title="Authentication decision",
                content="Use PostgreSQL with pgvector",
                memory_type="decision",
                source_agent_id=claude_id,
                source_event_id=decision_event_id,
            )
            await insert_version(
                memory_id=task_memory_id,
                version=1,
                title="Implement login",
                content="Current task: add login endpoint",
                memory_type="task",
                source_agent_id=codex_id,
                source_event_id=None,
            )
            await insert_version(
                memory_id=bugfix_memory_id,
                version=1,
                title="Investigate pool exhaustion",
                content="Investigating connection pool errors",
                memory_type="task",
                source_agent_id=codex_id,
                source_event_id=None,
            )
            await insert_version(
                memory_id=bugfix_memory_id,
                version=2,
                title="Pool exhaustion fix",
                content="Fixed connection pooling bug",
                memory_type="bugfix",
                source_agent_id=codex_id,
                source_event_id=bugfix_event_id,
            )
            await insert_version(
                memory_id=architecture_memory_id,
                version=1,
                title="Backend architecture",
                content="FastAPI service backed by SQLAlchemy",
                memory_type="architecture",
                source_agent_id=claude_id,
                source_event_id=None,
            )

            relation_id = await conn.scalar(
                text(
                    """
                    INSERT INTO memory_relations (
                        from_memory_id, to_memory_id, relation_type
                    )
                    VALUES (
                        CAST(:from_memory_id AS uuid),
                        CAST(:to_memory_id AS uuid),
                        :relation_type
                    )
                    RETURNING id::text
                    """
                ),
                {
                    "from_memory_id": decision_memory_id,
                    "to_memory_id": architecture_memory_id,
                    "relation_type": "related_to",
                },
            )

        return {
            "project_id": project_id,
            "claude_agent_id": claude_id,
            "codex_agent_id": codex_id,
            "claude_session_id": claude_session_id,
            "codex_session_id": codex_session_id,
            "decision_event_id": decision_event_id,
            "bugfix_event_id": bugfix_event_id,
            "decision_memory_id": decision_memory_id,
            "task_memory_id": task_memory_id,
            "bugfix_memory_id": bugfix_memory_id,
            "architecture_memory_id": architecture_memory_id,
            "relation_id": relation_id,
        }
    finally:
        await engine.dispose()


async def _phase1_snapshot(database_url: str) -> dict[str, list[dict[str, Any]]]:
    """Snapshot all Phase 1 columns/tables that must survive unchanged."""
    queries = {
        "projects": (
            "SELECT id::text, name, root_path, description "
            "FROM projects ORDER BY id"
        ),
        "agents": (
            "SELECT id::text, name, display_name FROM agents "
            "WHERE name IN ('claude', 'codex') ORDER BY name"
        ),
        "sessions": (
            "SELECT id::text, project_id::text, agent_id::text, external_session_id, "
            "started_at, ended_at, metadata::text, created_at, updated_at "
            "FROM sessions ORDER BY id"
        ),
        "events": (
            "SELECT id::text, event_id, project_id::text, session_id::text, "
            "agent_id::text, event_type, payload::text, timestamp, created_at "
            "FROM events ORDER BY id"
        ),
        "memories": (
            "SELECT id::text, project_id::text, title, content, memory_type, "
            "source_agent_id::text, source_event_id::text, embedding::text, "
            "created_at, updated_at FROM memories ORDER BY id"
        ),
        "memory_versions": (
            "SELECT id::text, memory_id::text, version, title, content, "
            "memory_type, source_agent_id::text, source_event_id::text, created_at "
            "FROM memory_versions ORDER BY memory_id, version"
        ),
        "memory_relations": (
            "SELECT id::text, from_memory_id::text, to_memory_id::text, "
            "relation_type, created_at FROM memory_relations ORDER BY id"
        ),
    }
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        snapshot: dict[str, list[dict[str, Any]]] = {}
        async with engine.connect() as conn:
            for name, sql in queries.items():
                result = await conn.execute(text(sql))
                snapshot[name] = [dict(row._mapping) for row in result]
        return snapshot
    finally:
        await engine.dispose()


async def _fetch_rows(
    conn: Any, sql: str, params: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    result = await conn.execute(text(sql), params or {})
    return [dict(row._mapping) for row in result]


async def _assert_phase2_migration(
    database_url: str, ids: dict[str, Any], phase1_snapshot: dict[str, list[dict[str, Any]]]
) -> None:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
            assert revision == HEAD_REVISION

            # --- Durable processing jobs schema ---------------------------
            tables = {
                row["tablename"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
                )
            }
            assert "processing_jobs" in tables
            job_columns = {
                row["column_name"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'processing_jobs'",
                )
            }
            assert {
                "id",
                "project_id",
                "job_type",
                "payload",
                "deduplication_key",
                "status",
                "attempts",
                "retry_count",
                "max_attempts",
                "last_error",
                "next_retry_at",
                "processing_started_at",
                "processing_finished_at",
                "worker_id",
                "lease_token",
                "lease_expires_at",
                "created_at",
                "updated_at",
            } <= job_columns
            job_indexes = {
                row["indexname"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'processing_jobs'",
                )
            }
            assert {
                "uq_processing_jobs_project_dedup",
                "uq_processing_jobs_global_dedup",
                "ix_processing_jobs_claim",
                "ix_processing_jobs_status_lease",
                "ix_processing_jobs_project_status",
                "ix_processing_jobs_type_status",
            } <= job_indexes
            assert await conn.scalar(text("SELECT COUNT(*) FROM processing_jobs")) == 0

            # --- Deterministic grouping and extraction schema ---------------
            for table_name, expected_columns in (
                (
                    "event_groups",
                    {
                        "id",
                        "project_id",
                        "session_id",
                        "agent_id",
                        "group_key",
                        "activity_type",
                        "event_count",
                        "first_event_at",
                        "last_event_at",
                        "created_at",
                        "updated_at",
                    },
                ),
                (
                    "event_group_members",
                    {"id", "group_id", "event_id", "project_id", "created_at"},
                ),
                (
                    "extraction_runs",
                    {
                        "id",
                        "group_id",
                        "project_id",
                        "run_key",
                        "method",
                        "status",
                        "covered_event_count",
                        "created_count",
                        "duplicate_count",
                        "rejected_count",
                        "skipped_count",
                        "started_at",
                        "finished_at",
                        "error",
                        "created_at",
                        "updated_at",
                    },
                ),
                (
                    "extraction_outcomes",
                    {
                        "id",
                        "run_id",
                        "group_id",
                        "project_id",
                        "outcome",
                        "memory_id",
                        "event_id",
                        "title",
                        "category",
                        "memory_type",
                        "confidence",
                        "reason",
                        "metadata",
                        "created_at",
                    },
                ),
            ):
                assert table_name in tables
                columns = {
                    row["column_name"]
                    for row in await _fetch_rows(
                        conn,
                        "SELECT column_name FROM information_schema.columns "
                        f"WHERE table_schema = 'public' AND table_name = '{table_name}'",
                    )
                }
                assert expected_columns <= columns, table_name
                assert (
                    await conn.scalar(
                        text(f"SELECT COUNT(*) FROM {table_name}")
                    )
                    == 0
                )

            group_indexes = {
                row["indexname"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'event_groups'",
                )
            }
            assert {
                "uq_event_groups_project_group_key",
                "ix_event_groups_lookup",
                "ix_event_groups_project_activity",
            } <= group_indexes
            member_indexes = {
                row["indexname"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'event_group_members'",
                )
            }
            assert {
                "uq_event_group_members_group_event",
                "uq_event_group_members_event",
            } <= member_indexes
            run_indexes = {
                row["indexname"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'extraction_runs'",
                )
            }
            assert "uq_extraction_runs_group_run_key" in run_indexes
            outcome_indexes = {
                row["indexname"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename = 'extraction_outcomes'",
                )
            }
            assert {
                "ix_extraction_outcomes_run_id",
                "ix_extraction_outcomes_project_created",
                "ix_extraction_outcomes_memory_id",
            } <= outcome_indexes

            # --- Phase 1 data and relationships remain intact -------------
            current_phase1 = await _phase1_snapshot(database_url)
            assert current_phase1 == phase1_snapshot

            project = (
                await _fetch_rows(
                    conn,
                    "SELECT id::text, memory_revision FROM projects WHERE id = CAST(:id AS uuid)",
                    {"id": ids["project_id"]},
                )
            )[0]
            assert project["memory_revision"] == 0

            opencode = await _fetch_rows(
                conn,
                "SELECT id::text, name, display_name FROM agents WHERE name = 'opencode'",
            )
            assert opencode == [
                {
                    "id": OPENCODE_AGENT_ID,
                    "name": "opencode",
                    "display_name": "OpenCode",
                }
            ]

            # --- Memory backfill classification/lifecycle -----------------
            memories = {
                row["id"]: row
                for row in await _fetch_rows(
                    conn,
                    """
                    SELECT id::text, title, content, memory_type, category, status,
                           confidence, importance, extraction_method, user_confirmed,
                           version, source_session_id::text, deleted_at, deleted_by,
                           deletion_reason, purge_after, embedding_provider,
                           embedding_model, search_vector IS NOT NULL AS has_search
                    FROM memories
                    """,
                )
            }
            expected_memories = {
                ids["decision_memory_id"]: ("semantic", 2, ids["claude_session_id"]),
                ids["task_memory_id"]: ("working", 1, None),
                ids["bugfix_memory_id"]: ("episodic", 2, ids["codex_session_id"]),
                ids["architecture_memory_id"]: ("semantic", 1, None),
            }
            assert set(memories) == set(expected_memories)
            for memory_id, (category, version, session_id) in expected_memories.items():
                row = memories[memory_id]
                assert row["category"] == category
                assert row["status"] == "active"
                assert row["confidence"] == 1.0
                assert row["importance"] == 0.5
                assert row["extraction_method"] == "explicit"
                assert row["user_confirmed"] is True
                assert row["version"] == version
                assert row["source_session_id"] == session_id
                assert row["deleted_at"] is None
                assert row["deleted_by"] is None
                assert row["deletion_reason"] is None
                assert row["purge_after"] is None
                assert row["embedding_provider"] is None
                assert row["embedding_model"] is None
                assert row["has_search"] is True

            # --- Version backfill metadata --------------------------------
            versions = await _fetch_rows(
                conn,
                """
                SELECT memory_id::text, version, memory_type, category, status,
                       confidence, importance, extraction_method, user_confirmed,
                       source_session_id::text
                FROM memory_versions
                ORDER BY memory_id, version
                """,
            )
            expected_versions = {
                (ids["decision_memory_id"], 1): ("task", "working", ids["claude_session_id"]),
                (ids["decision_memory_id"], 2): (
                    "decision",
                    "semantic",
                    ids["claude_session_id"],
                ),
                (ids["task_memory_id"], 1): ("task", "working", None),
                (ids["bugfix_memory_id"], 1): (
                    "task",
                    "working",
                    ids["codex_session_id"],
                ),
                (ids["bugfix_memory_id"], 2): (
                    "bugfix",
                    "episodic",
                    ids["codex_session_id"],
                ),
                (ids["architecture_memory_id"], 1): (
                    "architecture",
                    "semantic",
                    None,
                ),
            }
            assert {(row["memory_id"], row["version"]) for row in versions} == set(
                expected_versions
            )
            for row in versions:
                memory_type, category, session_id = expected_versions[
                    (row["memory_id"], row["version"])
                ]
                assert row["memory_type"] == memory_type
                assert row["category"] == category
                assert row["status"] == "active"
                assert row["confidence"] == 1.0
                assert row["importance"] == 0.5
                assert row["extraction_method"] == "explicit"
                assert row["user_confirmed"] is True
                assert row["source_session_id"] == session_id

            # --- Conservative backfill evidence ---------------------------
            evidence = await _fetch_rows(
                conn,
                """
                SELECT memory_id::text, project_id::text, event_id::text,
                       event_external_id, source_session_id::text,
                       source_agent_id::text, evidence_type, quote, metadata::text
                FROM memory_evidence
                ORDER BY memory_id
                """,
            )
            assert len(evidence) == 4
            evidence_by_memory = {row["memory_id"]: row for row in evidence}
            expected_evidence = {
                ids["decision_memory_id"]: {
                    "event_id": ids["decision_event_id"],
                    "event_external_id": "evt_phase1_decision",
                    "source_session_id": ids["claude_session_id"],
                    "source_agent_id": ids["claude_agent_id"],
                    "original_memory_type": "decision",
                },
                ids["task_memory_id"]: {
                    "event_id": None,
                    "event_external_id": None,
                    "source_session_id": None,
                    "source_agent_id": ids["codex_agent_id"],
                    "original_memory_type": "task",
                },
                ids["bugfix_memory_id"]: {
                    "event_id": ids["bugfix_event_id"],
                    "event_external_id": "evt_phase1_bugfix",
                    "source_session_id": ids["codex_session_id"],
                    "source_agent_id": ids["codex_agent_id"],
                    "original_memory_type": "bugfix",
                },
                ids["architecture_memory_id"]: {
                    "event_id": None,
                    "event_external_id": None,
                    "source_session_id": None,
                    "source_agent_id": ids["claude_agent_id"],
                    "original_memory_type": "architecture",
                },
            }
            for memory_id, expected in expected_evidence.items():
                row = evidence_by_memory[memory_id]
                assert row["project_id"] == ids["project_id"]
                assert row["evidence_type"] == "backfill"
                assert row["quote"] is None
                assert row["event_id"] == expected["event_id"]
                assert row["event_external_id"] == expected["event_external_id"]
                assert row["source_session_id"] == expected["source_session_id"]
                assert row["source_agent_id"] == expected["source_agent_id"]
                metadata = json.loads(row["metadata"])
                assert metadata["migration"] == PHASE2_REVISION
                assert metadata["backfilled"] is True
                assert metadata["original_memory_type"] == expected["original_memory_type"]

            # --- Backfill lifecycle history -------------------------------
            transitions = await _fetch_rows(
                conn,
                """
                SELECT memory_id::text, project_id::text, action, from_status,
                       to_status, actor, reason, memory_version, memory_title,
                       metadata::text
                FROM memory_lifecycle_transitions
                ORDER BY memory_id
                """,
            )
            assert len(transitions) == 4
            transitions_by_memory = {row["memory_id"]: row for row in transitions}
            for memory_id, row in transitions_by_memory.items():
                memory = memories[memory_id]
                assert row["project_id"] == ids["project_id"]
                assert row["action"] == "backfill"
                assert row["from_status"] is None
                assert row["to_status"] == "active"
                assert row["actor"] == "migration"
                assert "Phase 1 memory migrated" in row["reason"]
                assert row["memory_version"] == memory["version"]
                assert row["memory_title"] == memory["title"]
                metadata = json.loads(row["metadata"])
                assert metadata == {"migration": PHASE2_REVISION}

            # --- Full-text search vector is generated and maintained ------
            matches = await conn.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM memories
                    WHERE id = CAST(:id AS uuid)
                      AND search_vector @@ websearch_to_tsquery('english', 'PostgreSQL')
                    """
                ),
                {"id": ids["decision_memory_id"]},
            )
            assert matches == 1
            matches = await conn.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM memories
                    WHERE id = CAST(:id AS uuid)
                      AND search_vector @@ websearch_to_tsquery('english', 'FastAPI')
                    """
                ),
                {"id": ids["architecture_memory_id"]},
            )
            assert matches == 1

        # Generated search_vector updates when title/content are updated.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE memories SET content = :content WHERE id = CAST(:id AS uuid)"
                ),
                {
                    "id": ids["architecture_memory_id"],
                    "content": "FastAPI service with Celery workers",
                },
            )
        async with engine.connect() as conn:
            matches = await conn.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM memories
                    WHERE id = CAST(:id AS uuid)
                      AND search_vector @@ websearch_to_tsquery('english', 'Celery')
                    """
                ),
                {"id": ids["architecture_memory_id"]},
            )
            assert matches == 1
    finally:
        await engine.dispose()


async def _assert_phase1_rollback(
    database_url: str, ids: dict[str, Any], phase1_snapshot: dict[str, list[dict[str, Any]]]
) -> None:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
            assert revision == PHASE1_REVISION

            tables = {
                row["tablename"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
                )
            }
            assert "memories" in tables
            assert "memory_versions" in tables
            assert "memory_relations" in tables
            assert "memory_evidence" not in tables
            assert "memory_lifecycle_transitions" not in tables
            assert "processing_jobs" not in tables

            memory_columns = {
                row["column_name"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'memories'",
                )
            }
            assert {"id", "project_id", "title", "content", "memory_type"} <= memory_columns
            for removed in (
                "category",
                "status",
                "confidence",
                "importance",
                "extraction_method",
                "user_confirmed",
                "source_session_id",
                "embedding_provider",
                "embedding_model",
                "version",
                "deleted_at",
                "deleted_by",
                "deletion_reason",
                "purge_after",
                "search_vector",
            ):
                assert removed not in memory_columns

            version_columns = {
                row["column_name"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'memory_versions'",
                )
            }
            for removed in (
                "category",
                "status",
                "confidence",
                "importance",
                "extraction_method",
                "user_confirmed",
                "source_session_id",
            ):
                assert removed not in version_columns

            project_columns = {
                row["column_name"]
                for row in await _fetch_rows(
                    conn,
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'projects'",
                )
            }
            assert "memory_revision" not in project_columns

            agents = await _fetch_rows(
                conn,
                "SELECT id::text, name, display_name FROM agents ORDER BY name",
            )
            assert [row["name"] for row in agents] == ["claude", "codex"]

            # The one content update made during the upgrade test is expected
            # to remain because rollback only removes Phase 2 schema objects.
            expected = json.loads(json.dumps(phase1_snapshot, default=str))
            expected["memories"] = [
                {
                    **row,
                    "content": (
                        "FastAPI service with Celery workers"
                        if row["id"] == ids["architecture_memory_id"]
                        else row["content"]
                    ),
                }
                for row in expected["memories"]
            ]
            current = await _phase1_snapshot(database_url)
            current_serializable = json.loads(json.dumps(current, default=str))
            assert current_serializable == expected
    finally:
        await engine.dispose()


def test_populated_phase1_upgrade_backfill_and_rollback(
    migration_database_url: str,
) -> None:
    config = _alembic_config(migration_database_url)
    alembic_command.upgrade(config, PHASE1_REVISION)

    ids = asyncio.run(_seed_phase1(migration_database_url))
    phase1_snapshot = asyncio.run(_phase1_snapshot(migration_database_url))

    alembic_command.upgrade(config, "head")
    asyncio.run(_assert_phase2_migration(migration_database_url, ids, phase1_snapshot))

    alembic_command.downgrade(config, PHASE1_REVISION)
    asyncio.run(_assert_phase1_rollback(migration_database_url, ids, phase1_snapshot))

    # The rollback leaves a valid Phase 1 database that can upgrade again.
    alembic_command.upgrade(config, "head")
    engine_url = migration_database_url

    async def _count_backfill() -> tuple[str, int]:
        engine = create_async_engine(engine_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                revision = await conn.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                count = await conn.scalar(
                    text("SELECT COUNT(*) FROM memory_evidence")
                )
                return revision, int(count or 0)
        finally:
            await engine.dispose()

    revision, evidence_count = asyncio.run(_count_backfill())
    assert revision == HEAD_REVISION
    assert evidence_count == 4


def test_processing_jobs_migration_downgrade_to_phase2(
    migration_database_url: str,
) -> None:
    config = _alembic_config(migration_database_url)
    alembic_command.upgrade(config, "head")

    async def _insert_job() -> None:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        """
                        INSERT INTO processing_jobs (
                            job_type, payload, deduplication_key, status,
                            attempts, retry_count, max_attempts, worker_id,
                            lease_token, lease_expires_at
                        )
                        VALUES (
                            'extract_events', CAST('{"event_id": "evt_1"}' AS jsonb),
                            'project:evt_1', 'processing', 1, 0, 3, 'worker-1',
                            gen_random_uuid(), now() + interval '1 minute'
                        )
                        """
                    )
                )
                count = await conn.scalar(text("SELECT COUNT(*) FROM processing_jobs"))
                assert count == 1
        finally:
            await engine.dispose()

    asyncio.run(_insert_job())
    alembic_command.downgrade(config, PHASE2_REVISION)

    async def _check_removed() -> None:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                revision = await conn.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                assert revision == PHASE2_REVISION
                table = await conn.scalar(
                    text(
                        "SELECT to_regclass('public.processing_jobs') IS NOT NULL"
                    )
                )
                assert table is False
                memories_table = await conn.scalar(
                    text("SELECT to_regclass('public.memories') IS NOT NULL")
                )
                assert memories_table is True
        finally:
            await engine.dispose()

    asyncio.run(_check_removed())
    alembic_command.upgrade(config, "head")

    async def _check_recreated() -> None:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                revision = await conn.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                assert revision == HEAD_REVISION
                assert (
                    await conn.scalar(text("SELECT COUNT(*) FROM processing_jobs"))
                    == 0
                )
        finally:
            await engine.dispose()

    asyncio.run(_check_recreated())


def test_extraction_migration_downgrade_to_phase3(
    migration_database_url: str,
) -> None:
    config = _alembic_config(migration_database_url)
    alembic_command.upgrade(config, "head")

    async def _insert_extraction_rows() -> str:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.begin() as conn:
                project_id = await conn.scalar(
                    text(
                        "INSERT INTO projects (name, root_path) "
                        "VALUES ('Extraction Migration', '/tmp/extraction-migration') "
                        "RETURNING id::text"
                    )
                )
                agent_id = await conn.scalar(
                    text("SELECT id::text FROM agents WHERE name = 'claude'")
                )
                session_id = await conn.scalar(
                    text(
                        "INSERT INTO sessions (project_id, agent_id) "
                        "VALUES (CAST(:project_id AS uuid), CAST(:agent_id AS uuid)) "
                        "RETURNING id::text"
                    ),
                    {"project_id": project_id, "agent_id": agent_id},
                )
                event_id = await conn.scalar(
                    text(
                        """
                        INSERT INTO events (
                            event_id, project_id, session_id, agent_id,
                            event_type, payload, timestamp
                        )
                        VALUES (
                            'evt_extraction_migration', CAST(:project_id AS uuid),
                            CAST(:session_id AS uuid), CAST(:agent_id AS uuid),
                            'decision_recorded',
                            CAST('{"decision": "Use PostgreSQL"}' AS jsonb),
                            now()
                        )
                        RETURNING id::text
                        """
                    ),
                    {
                        "project_id": project_id,
                        "session_id": session_id,
                        "agent_id": agent_id,
                    },
                )
                group_id = await conn.scalar(
                    text(
                        """
                        INSERT INTO event_groups (
                            project_id, session_id, agent_id, group_key,
                            activity_type, event_count, first_event_at, last_event_at
                        )
                        VALUES (
                            CAST(:project_id AS uuid), CAST(:session_id AS uuid),
                            CAST(:agent_id AS uuid), 'key-1', 'decision', 1,
                            now(), now()
                        )
                        RETURNING id::text
                        """
                    ),
                    {
                        "project_id": project_id,
                        "session_id": session_id,
                        "agent_id": agent_id,
                    },
                )
                await conn.execute(
                    text(
                        """
                        INSERT INTO event_group_members (group_id, event_id, project_id)
                        VALUES (
                            CAST(:group_id AS uuid), CAST(:event_id AS uuid),
                            CAST(:project_id AS uuid)
                        )
                        """
                    ),
                    {
                        "group_id": group_id,
                        "event_id": event_id,
                        "project_id": project_id,
                    },
                )
                run_id = await conn.scalar(
                    text(
                        """
                        INSERT INTO extraction_runs (
                            group_id, project_id, run_key, method, status,
                            covered_event_count, created_count, started_at
                        )
                        VALUES (
                            CAST(:group_id AS uuid), CAST(:project_id AS uuid),
                            'run-key-1', 'deterministic', 'completed', 1, 0, now()
                        )
                        RETURNING id::text
                        """
                    ),
                    {"group_id": group_id, "project_id": project_id},
                )
                await conn.execute(
                    text(
                        """
                        INSERT INTO extraction_outcomes (
                            run_id, group_id, project_id, outcome, event_id
                        )
                        VALUES (
                            CAST(:run_id AS uuid), CAST(:group_id AS uuid),
                            CAST(:project_id AS uuid), 'rejected',
                            CAST(:event_id AS uuid)
                        )
                        """
                    ),
                    {
                        "run_id": run_id,
                        "group_id": group_id,
                        "project_id": project_id,
                        "event_id": event_id,
                    },
                )
                return project_id
        finally:
            await engine.dispose()

    project_id = asyncio.run(_insert_extraction_rows())
    alembic_command.downgrade(config, PHASE3_REVISION)

    async def _check_removed() -> None:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                revision = await conn.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                assert revision == PHASE3_REVISION
                for table_name in (
                    "event_groups",
                    "event_group_members",
                    "extraction_runs",
                    "extraction_outcomes",
                ):
                    exists = await conn.scalar(
                        text(f"SELECT to_regclass('public.{table_name}') IS NOT NULL")
                    )
                    assert exists is False, table_name
                # Phase 3 state remains intact.
                assert (
                    await conn.scalar(
                        text("SELECT to_regclass('public.processing_jobs') IS NOT NULL")
                    )
                    is True
                )
                assert (
                    await conn.scalar(text("SELECT COUNT(*) FROM events"))
                    == 1
                )
        finally:
            await engine.dispose()

    asyncio.run(_check_removed())
    alembic_command.upgrade(config, "head")

    async def _check_recreated() -> None:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                revision = await conn.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                assert revision == HEAD_REVISION
                for table_name in (
                    "event_groups",
                    "event_group_members",
                    "extraction_runs",
                    "extraction_outcomes",
                ):
                    count = await conn.scalar(
                        text(f"SELECT COUNT(*) FROM {table_name}")
                    )
                    assert count == 0, table_name
        finally:
            await engine.dispose()

    asyncio.run(_check_recreated())


def test_conflict_migration_downgrade_and_matches_models(
    migration_database_url: str,
) -> None:
    config = _alembic_config(migration_database_url)
    alembic_command.upgrade(config, "head")

    def _diff(connection: Any) -> list[Any]:
        context = MigrationContext.configure(connection)
        return [
            item
            for item in compare_metadata(context, Base.metadata)
            if "memory_conflicts" in repr(item)
        ]

    async def _inspect() -> tuple[bool, list[Any]]:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                exists = await conn.scalar(
                    text("SELECT to_regclass('public.memory_conflicts') IS NOT NULL")
                )
                return exists, await conn.run_sync(_diff) if exists else []
        finally:
            await engine.dispose()

    assert asyncio.run(_inspect()) == (True, [])
    alembic_command.downgrade(config, PHASE4_REVISION)
    assert asyncio.run(_inspect()) == (False, [])
    alembic_command.upgrade(config, "head")
    assert asyncio.run(_inspect()) == (True, [])


def test_retrieval_index_migration_downgrade_and_matches_models(
    migration_database_url: str,
) -> None:
    config = _alembic_config(migration_database_url)
    alembic_command.upgrade(config, "head")
    names = {"ix_memories_retrieval_rank", "ix_memories_retrieval_recent"}

    def _diff(connection: Any) -> list[Any]:
        context = MigrationContext.configure(connection)
        return [
            item
            for item in compare_metadata(context, Base.metadata)
            if "ix_memories_retrieval" in repr(item)
        ]

    async def _inspect() -> tuple[set[str], list[Any]]:
        engine = create_async_engine(migration_database_url, pool_pre_ping=True)
        try:
            async with engine.connect() as conn:
                found = set(
                    await conn.scalars(
                        text(
                            "SELECT indexname FROM pg_indexes "
                            "WHERE indexname LIKE 'ix_memories_retrieval%'"
                        )
                    )
                )
                return found, await conn.run_sync(_diff) if found else []
        finally:
            await engine.dispose()

    assert asyncio.run(_inspect()) == (names, [])
    alembic_command.downgrade(config, PHASE5_REVISION)
    assert asyncio.run(_inspect()) == (set(), [])
    alembic_command.upgrade(config, "head")
    assert asyncio.run(_inspect()) == (names, [])
