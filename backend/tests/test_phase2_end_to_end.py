"""Milestone 17: end-to-end verification across real processes.

The other suites test one layer at a time, mostly inside one rolled-back
transaction. These tests start the installed executables (``memsync``,
``memsync-mcp``, ``memsync-hook`` and a real HTTP server) against a dedicated
database that they commit to, and verify the populated-Phase-1 migration path
with the current services on the migrated data.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command as alembic_command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.connection import create_database_engine
from app.database.models import OPENCODE_AGENT_ID, Base
from app.schemas.event import EventCreate
from app.schemas.memory import MemoryCreate, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.services import (
    context_service,
    event_service,
    memory_service,
    project_service,
)
from tests.test_migration_phase2 import (
    HEAD_REVISION,
    PHASE1_REVISION,
    PHASE2_REVISION,
    PHASE3_REVISION,
    PHASE4_REVISION,
    PHASE5_REVISION,
    PHASE6_REVISION,
    _alembic_config,
    _drop_database,
    _phase1_snapshot,
    _recreate_database,
    _seed_phase1,
)

E2E_DATABASE_NAME = "memsync_e2e_test"
BIN = Path(sys.executable).parent
API = "/api/v1"
SECRET = "sk-1234567890abcdefghijklmnop"
REVISIONS = (
    PHASE1_REVISION,
    PHASE2_REVISION,
    PHASE3_REVISION,
    PHASE4_REVISION,
    PHASE5_REVISION,
    PHASE6_REVISION,
)


@pytest.fixture
def e2e_url(test_database_url: str) -> Iterator[str]:
    url = make_url(test_database_url).set(database=E2E_DATABASE_NAME)
    asyncio.run(_recreate_database(test_database_url, E2E_DATABASE_NAME))
    try:
        yield url.render_as_string(hide_password=False)
    finally:
        asyncio.run(_drop_database(test_database_url, E2E_DATABASE_NAME))


def _environment(url: str, tmp_path: Path, **extra: str) -> dict[str, str]:
    """A clean MemSync environment: no inherited settings, providers disabled."""
    env_file = tmp_path / "memsync.env"
    env_file.touch()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MEMSYNC_", "POSTGRES_"))
    }
    env.update(
        MEMSYNC_DATABASE_URL=url,
        MEMSYNC_ENV_FILE=str(env_file),
        MEMSYNC_CONFIG_DIR=str(tmp_path / "config"),
        MEMSYNC_LLM_PROVIDER="disabled",
        MEMSYNC_EMBEDDING_PROVIDER="disabled",
        MEMSYNC_CONTEXT_TOKENIZER="chars",
    )
    env.update(extra)
    return env


@pytest.fixture
def env(e2e_url: str, tmp_path: Path) -> dict[str, str]:
    alembic_command.upgrade(_alembic_config(e2e_url), "head")
    return _environment(e2e_url, tmp_path)


def _cli(env: dict[str, str], *args: str) -> str:
    done = subprocess.run(
        [str(BIN / "memsync"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, f"memsync {args}: {done.stdout}{done.stderr}"
    return done.stdout


def _hook(env: dict[str, str], agent: str, name: str, cwd: Path, **extra: Any) -> str:
    payload = {
        "hook_event_name": name,
        "session_id": f"e2e-{agent}",
        "cwd": str(cwd),
        **extra,
    }
    done = subprocess.run(
        [str(BIN / "memsync-hook"), agent],
        input=json.dumps(payload),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


@asynccontextmanager
async def _mcp(env: dict[str, str]) -> AsyncIterator[Client]:
    """A real ``memsync-mcp`` subprocess, as an agent would start it."""
    server = StdioServerParameters(command=str(BIN / "memsync-mcp"), env=env)
    async with Client(server) as client:
        yield client


async def _call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


@asynccontextmanager
async def _http(env: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    """A real uvicorn server on a free loopback port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", timeout=30
        ) as client:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if (await client.get(f"{API}/health")).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                assert time.monotonic() < deadline, "API server did not start"
                await asyncio.sleep(0.1)
            yield client
    finally:
        server.terminate()
        server.wait(timeout=15)


@asynccontextmanager
async def _session(url: str) -> AsyncIterator[AsyncSession]:
    engine = create_database_engine(url, pool_size=2, max_overflow=0)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _rows(url: str, sql: str) -> list[Any]:
    async with _session(url) as session:
        return list((await session.execute(text(sql))).all())


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "shared-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo.resolve()


# ---------------------------------------------------------------------------
# Cross-agent workflow over hooks, MCP, HTTP and CLI
# ---------------------------------------------------------------------------


async def test_cross_agent_workflow_over_real_processes(
    env: dict[str, str], e2e_url: str, tmp_path: Path
) -> None:
    repo = _repo(tmp_path)

    # A Claude Code session starts; the hook registers the project.
    _hook(env, "claude", "SessionStart", repo, source="startup")
    ((project_id,),) = await _rows(e2e_url, "SELECT id::text FROM projects")

    # An MCP client records a decision; extraction proposes a candidate.
    async with _mcp(env) as mcp:
        recorded = await _call(
            mcp,
            "record_event",
            project_id=project_id,
            agent="claude",
            event_type="decision_recorded",
            payload={"decision": f"Sign tokens with RS256, never {SECRET}"},
            event_id="e2e-decision",
        )
        assert recorded["created"] is True
        candidates = await _call(
            mcp, "hybrid_search", project_id=project_id, statuses=["candidate"]
        )
        (candidate,) = [hit["memory"] for hit in candidates["results"]]
        assert candidate["category"] == "semantic"
        assert candidate["extraction_method"] == "deterministic"
        assert SECRET not in json.dumps(candidates)
        unreviewed = await _call(
            mcp, "search_memory", project_id=project_id, query="RS256"
        )
        assert unreviewed["count"] == 0

    assert candidate["id"] in _cli(
        env, "memory", "list", "--status", "candidate", "--project", project_id
    )

    # The user's review happens over HTTP, with provenance available.
    async with _http(env) as http:
        details = await http.get(
            f"{API}/projects/{project_id}/memories/{candidate['id']}/details"
        )
        assert details.status_code == 200
        assert "e2e-decision" in details.text
        activated = await http.post(
            f"{API}/memories/{candidate['id']}/transitions",
            json={"to_status": "active", "expected_version": candidate["version"]},
        )
        assert activated.status_code == 201, activated.text
        stale = await http.patch(
            f"{API}/memories/{candidate['id']}",
            json={"content": "stale write", "expected_version": candidate["version"]},
        )
        assert stale.status_code == 409

    # Codex, in new processes, receives it at session start and can search it.
    injected = json.loads(
        _hook(env, "codex", "SessionStart", repo, source="startup")
    )["hookSpecificOutput"]["additionalContext"]
    assert "RS256" in injected and SECRET not in injected
    async with _mcp(env) as mcp:
        found = await _call(mcp, "search_memory", project_id=project_id, query="RS256")
        assert [item["id"] for item in found["memories"]] == [candidate["id"]]
        context = await _call(mcp, "get_project_context", project_id=project_id)
        assert context["project"]["id"] == project_id

    # Session end drains anything queued and the shared history is intact.
    _hook(env, "codex", "Stop", repo, turn_id="t1", last_assistant_message="Done")
    _hook(env, "claude", "SessionEnd", repo, reason="exit")
    assert "RS256" in _cli(env, "context", "show", "--project", project_id)
    unfinished = await _rows(
        e2e_url, "SELECT id FROM processing_jobs WHERE status <> 'completed'"
    )
    assert unfinished == []
    dump = await _rows(
        e2e_url,
        "SELECT payload::text FROM events UNION ALL SELECT content FROM memories",
    )
    assert SECRET not in "".join(row[0] for row in dump)


# ---------------------------------------------------------------------------
# Durable processing: restarts, leases and concurrent worker processes
# ---------------------------------------------------------------------------

_SUBJECTS = (
    "routing logging caching auth billing search uploads exports queues "
    "metrics tracing sessions"
).split()

#: Claims one job with a short lease and then hangs, to be killed by the test.
_DOOMED_WORKER = """
import asyncio
from app.database.connection import get_session_factory
from app.services import processing_job_service as jobs

async def main():
    async with get_session_factory()() as session:
        job = await jobs.claim_next_job(session, "doomed", lease_seconds=1)
        print(job.id, flush=True)
        await asyncio.sleep(120)

asyncio.run(main())
"""


async def _queue_decisions(url: str) -> str:
    """Record one decision per subject, leaving every extraction job pending."""
    async with _session(url) as session:
        project = await project_service.create_project(
            session, ProjectCreate(name="workers", root_path="/tmp/e2e-workers")
        )
        start = datetime.now(timezone.utc) - timedelta(days=10)
        for index, subject in enumerate(_SUBJECTS):
            await event_service.record_event(
                session,
                EventCreate(
                    event_id=f"e2e-worker-{subject}",
                    project_id=project.id,
                    agent="claude",
                    event_type="decision_recorded",
                    payload={"decision": f"The {subject} module owns its own tables"},
                    # Far enough apart to form one activity group each.
                    timestamp=start + timedelta(hours=6 * index),
                ),
                process_inline=False,
            )
        return str(project.id)


async def test_killed_worker_is_recovered_and_concurrent_workers_never_duplicate(
    env: dict[str, str], e2e_url: str
) -> None:
    await _queue_decisions(e2e_url)

    doomed = subprocess.Popen(
        [sys.executable, "-c", _DOOMED_WORKER],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert doomed.stdout is not None
        abandoned = doomed.stdout.readline().strip()
        assert abandoned
    finally:
        doomed.kill()
        doomed.wait(timeout=15)
    ((status, owner),) = await _rows(
        e2e_url,
        f"SELECT status, worker_id FROM processing_jobs WHERE id = '{abandoned}'",
    )
    assert (status, owner) == ("processing", "doomed")
    await asyncio.sleep(1.2)  # the dead worker's lease expires

    workers = [
        subprocess.Popen(
            [str(BIN / "memsync"), "jobs", "process", "--limit", "100"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    for worker in workers:
        _, errors = worker.communicate(timeout=60)
        assert worker.returncode == 0, errors

    jobs = await _rows(e2e_url, "SELECT id::text, status, attempts FROM processing_jobs")
    assert len(jobs) == len(_SUBJECTS)
    assert {row.status for row in jobs} == {"completed"}
    assert {row.id: row.attempts for row in jobs} == {
        row.id: 2 if row.id == abandoned else 1 for row in jobs
    }
    ((memories, distinct),) = await _rows(
        e2e_url, "SELECT count(*), count(DISTINCT content) FROM memories"
    )
    assert memories == distinct == len(_SUBJECTS)
    ((runs,),) = await _rows(e2e_url, "SELECT count(*) FROM extraction_runs")
    assert runs == len(_SUBJECTS)


# ---------------------------------------------------------------------------
# Unavailable providers and constrained resources
# ---------------------------------------------------------------------------


async def test_unavailable_providers_and_tight_limits_keep_core_working(
    env: dict[str, str], e2e_url: str
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{probe.getsockname()[1]}"
    env.update(
        MEMSYNC_LLM_PROVIDER="ollama",
        MEMSYNC_LLM_MODEL="absent",
        MEMSYNC_LLM_BASE_URL=closed,
        MEMSYNC_LLM_TIMEOUT_SECONDS="2",
        MEMSYNC_EMBEDDING_PROVIDER="ollama",
        MEMSYNC_EMBEDDING_MODEL="absent",
        MEMSYNC_EMBEDDING_BASE_URL=closed,
        MEMSYNC_EMBEDDING_TIMEOUT_SECONDS="2",
        MEMSYNC_RETRIEVAL_CACHE_MAX_ENTRIES="0",
        MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT="2",
    )
    async with _session(e2e_url) as session:
        project = await project_service.create_project(
            session, ProjectCreate(name="offline", root_path="/tmp/e2e-offline")
        )
        project_id = str(project.id)

    async with _mcp(env) as mcp:
        for subject in _SUBJECTS[:4]:
            await _call(
                mcp,
                "save_memory",
                project_id=project_id,
                title=f"{subject} storage",
                content=f"The {subject} module stores rows in PostgreSQL",
            )
        recorded = await _call(
            mcp,
            "record_event",
            project_id=project_id,
            agent="codex",
            event_type="error_resolved",
            payload={"error": "Pool exhausted", "resolution": "Raise pool size"},
        )
        assert recorded["created"] is True
        search = await _call(
            mcp, "search_memory", project_id=project_id, query="PostgreSQL"
        )
        assert search["count"] == 4  # the requested limit widens the bound
        page = await _call(
            mcp, "hybrid_search", project_id=project_id, query="PostgreSQL", limit=1
        )
        assert len(page["results"]) == 1
        beyond = await _call(
            mcp, "hybrid_search", project_id=project_id, query="PostgreSQL", offset=2
        )
        assert beyond["results"] == []  # ranking stops at the candidate limit
        context = await _call(
            mcp, "get_assembled_context", project_id=project_id, token_budget=60
        )
        assert context["token_count"] <= 60

    output = _cli(env, "jobs", "process", "--project", project_id)
    assert "Traceback" not in output
    # Deterministic work is done; the LLM job is kept for a later retry.
    jobs = await _rows(
        e2e_url,
        "SELECT job_type, status, attempts, last_error FROM processing_jobs "
        "ORDER BY job_type",
    )
    assert [(job.job_type, job.status, job.attempts) for job in jobs] == [
        ("extract_events", "completed", 1),
        ("llm_extract_events", "pending", 1),
    ]
    assert "unavailable" in jobs[1].last_error.lower()
    ((llm_memories,),) = await _rows(
        e2e_url, "SELECT count(*) FROM memories WHERE extraction_method = 'llm'"
    )
    assert llm_memories == 0
    ((bugfixes,),) = await _rows(
        e2e_url, "SELECT count(*) FROM memories WHERE memory_type = 'bugfix'"
    )
    assert bugfixes == 1


# ---------------------------------------------------------------------------
# Migration matrix on a populated Phase 1 database
# ---------------------------------------------------------------------------


async def _use_migrated_data(url: str, ids: dict[str, Any]) -> None:
    """The current services read and change rows created before Phase 2."""
    project_id = uuid.UUID(ids["project_id"])
    memory_id = uuid.UUID(ids["decision_memory_id"])
    async with _session(url) as session:
        hits = await memory_service.search_memory(session, project_id, "pgvector")
        assert [item.id for item in hits] == [memory_id]
        assembled = await context_service.assemble_context(
            session, project_id, query="authentication"
        )
        assert "Use PostgreSQL with pgvector" in assembled.text
        updated = await memory_service.update_memory(
            session,
            memory_id,
            MemoryUpdate(content="Use PostgreSQL 17 with pgvector", expected_version=2),
        )
        assert updated.version == 3
        await memory_service.delete_memory(
            session, uuid.UUID(ids["task_memory_id"]), actor="e2e"
        )
        await event_service.record_event(
            session,
            EventCreate(
                event_id="e2e-after-upgrade",
                project_id=project_id,
                agent="opencode",
                event_type="decision_recorded",
                payload={"decision": "Keep audit rows for one year"},
                timestamp=datetime.now(timezone.utc),
            ),
        )
        await memory_service.create_memory(
            session,
            MemoryCreate(
                project_id=project_id,
                title="New after upgrade",
                content="Created by Phase 2 code",
                source_agent="opencode",
            ),
        )


def test_every_revision_step_upgrades_and_rolls_back_populated_phase1_data(
    e2e_url: str,
) -> None:
    config = _alembic_config(e2e_url)
    alembic_command.upgrade(config, PHASE1_REVISION)
    ids = asyncio.run(_seed_phase1(e2e_url))
    original = asyncio.run(_phase1_snapshot(e2e_url))

    for lower, upper in zip(REVISIONS, REVISIONS[1:]):
        for step in (upper, lower, upper):
            if step == lower:
                alembic_command.downgrade(config, step)
            else:
                alembic_command.upgrade(config, step)
            assert asyncio.run(_phase1_snapshot(e2e_url)) == original, step
    assert REVISIONS[-1] == HEAD_REVISION

    asyncio.run(_use_migrated_data(e2e_url, ids))

    # Rollback after Phase 2 writes: Phase 1 rows and new rows survive.
    alembic_command.downgrade(config, PHASE1_REVISION)
    rolled_back = asyncio.run(_phase1_snapshot(e2e_url))
    titles = {row["title"] for row in rolled_back["memories"]}
    assert "New after upgrade" in titles
    assert {row["id"] for row in original["events"]} < {
        row["id"] for row in rolled_back["events"]
    }
    # Documented hazards: deletion metadata is dropped, so a user-deleted row is
    # visible to Phase 1 code again, and the referenced OpenCode agent stays.
    assert ids["task_memory_id"] in {row["id"] for row in rolled_back["memories"]}
    agents = asyncio.run(_rows(e2e_url, "SELECT id::text FROM agents"))
    assert OPENCODE_AGENT_ID in {row.id for row in agents}

    alembic_command.upgrade(config, "head")


def test_migrated_schema_matches_the_models(e2e_url: str) -> None:
    alembic_command.upgrade(_alembic_config(e2e_url), "head")

    def _diff(connection: Any) -> list[Any]:
        return compare_metadata(MigrationContext.configure(connection), Base.metadata)

    async def _compare() -> list[Any]:
        engine = create_database_engine(e2e_url, pool_size=1, max_overflow=0)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(_diff)
        finally:
            await engine.dispose()

    assert asyncio.run(_compare()) == []
