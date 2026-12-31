"""Phase 1 acceptance tests (workflow Tests 1-7 from ``prompts/phase1.md``).

These tests exercise the real PostgreSQL test database and the actual entry
points (CLI commands, FastAPI app, MCP stdio server and agent config writers).
Test 1 additionally restarts the Docker Compose PostgreSQL container and is
skipped only when the ``memsync-postgres`` container is not available.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from app.agents.claude import ClaudeAdapter
from app.agents.claude_hook import main as hook_main
from app.agents.codex import CodexAdapter
from app.agents.hooks import process_hook
from app.api.app import create_app
from app.core.config import REPO_ROOT, get_settings
from app.database.connection import create_database_engine, dispose_engine
from app.database.models import Event, Project
from app.mcp_server.server import TOOL_NAMES, create_mcp_server
from app.schemas.context import ProjectContext
from app.schemas.memory import MemoryCreate
from app.schemas.project import ProjectCreate
from app.services import event_service, memory_service, project_service
from memsync_cli.main import app as cli_app

runner = CliRunner()
API = "/api/v1"
SECRET = "sk-1234567890abcdefghijklmnop"
CONTAINER_NAME = "memsync-postgres"
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)

_CONFIG_ENV_VARS = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "MEMSYNC_API_URL",
    "MEMSYNC_API_HOST",
    "MEMSYNC_API_PORT",
    "MEMSYNC_LOG_LEVEL",
)


# ---------------------------------------------------------------------------
# Helpers and fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def acceptance_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    test_database_url: str,
) -> Iterator[dict[str, Path]]:
    """Isolated MemSync/Claude/Codex config directories against the test DB."""
    paths = {
        "config_dir": tmp_path / "memsync-config",
        "env_file": tmp_path / "memsync.env",
        "claude_dir": tmp_path / "claude-config",
        "codex_dir": tmp_path / "codex-home",
    }
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", test_database_url)
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(paths["config_dir"]))
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(paths["env_file"]))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(paths["claude_dir"]))
    monkeypatch.setenv("CODEX_HOME", str(paths["codex_dir"]))
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        yield paths
    finally:
        get_settings.cache_clear()


@pytest.fixture
def committed_project_roots(test_database_url: str) -> Iterator[list[str]]:
    """Collect project roots created through committed sessions and remove them."""
    roots: list[str] = []
    yield roots
    if not roots:
        return

    async def _cleanup() -> None:
        engine = create_database_engine(test_database_url, pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as session:
                await session.execute(
                    delete(Project).where(Project.root_path.in_(roots))
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_cleanup())


def _write_test_env_file(path: Path, database_url: str) -> None:
    """Write a private .env pointing at the real test database."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"MEMSYNC_DATABASE_URL={database_url}\n", encoding="utf-8")
    path.chmod(0o600)


def _texts(result: Any) -> str:
    return "\n".join(getattr(block, "text", "") for block in (result.content or []))


def _structured(result: Any) -> dict[str, Any]:
    assert result.is_error is False, _texts(result)
    assert result.structured_content is not None, _texts(result)
    return result.structured_content


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _stdio_mcp_params(env: dict[str, str]) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server"],
        cwd=str(REPO_ROOT / "backend"),
        env={
            "PYTHONPATH": str(REPO_ROOT / "backend"),
            "MEMSYNC_LOG_LEVEL": "WARNING",
            **env,
        },
    )


@asynccontextmanager
async def _fresh_engine(test_database_url: str) -> AsyncIterator[AsyncSession]:
    engine = create_database_engine(test_database_url, pool_size=1, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@asynccontextmanager
async def _real_api_client() -> AsyncIterator[AsyncClient]:
    """FastAPI client backed by the process settings database (not a test override)."""
    await dispose_engine()
    application = create_app()
    transport = ASGITransport(app=application, raise_app_exceptions=False)
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client
    finally:
        await dispose_engine()


def _in_process_mcp(session: AsyncSession):
    @asynccontextmanager
    async def _scope() -> AsyncIterator[AsyncSession]:
        yield session

    return create_mcp_server(_scope)


async def _api_create_project(
    client: AsyncClient, name: str, root_path: str
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/projects", json={"name": name, "root_path": root_path}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_project_direct(
    test_database_url: str, name: str, root_path: str
) -> str:
    async with _fresh_engine(test_database_url) as session:
        project = await project_service.create_project(
            session, ProjectCreate(name=name, root_path=root_path)
        )
        return str(project.id)


async def _create_memory_direct(
    test_database_url: str,
    project_id: str,
    *,
    title: str,
    content: str,
    memory_type: str,
    source_agent: str,
) -> str:
    async with _fresh_engine(test_database_url) as session:
        memory = await memory_service.create_memory(
            session,
            MemoryCreate(
                project_id=uuid.UUID(project_id),
                title=title,
                content=content,
                memory_type=memory_type,
                source_agent=source_agent,
            ),
        )
        return str(memory.id)


async def _wait_for_database(database_url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        engine = create_database_engine(database_url, pool_size=1, max_overflow=0)
        try:
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            return
        except (SQLAlchemyError, OSError, TimeoutError) as exc:
            last_error = exc
            await asyncio.sleep(0.5)
        finally:
            await engine.dispose()
    raise AssertionError(
        f"PostgreSQL did not become ready within {timeout:g}s after restart: {last_error}"
    )


def _require_docker_container() -> str:
    docker = shutil.which("docker")
    if not docker:
        pytest.skip(
            "Test 1 requires the Docker CLI and the Docker Compose PostgreSQL "
            f"container '{CONTAINER_NAME}'."
        )
    inspect = subprocess.run(
        [docker, "inspect", "-f", "{{.State.Running}}", CONTAINER_NAME],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if inspect.returncode != 0 or inspect.stdout.strip() != "true":
        pytest.skip(
            f"Test 1 requires the running Docker Compose container '{CONTAINER_NAME}' "
            "(start it with `docker compose up -d`)."
        )
    return docker


def _restart_database_container() -> None:
    docker = _require_docker_container()
    restarted = subprocess.run(
        [docker, "restart", CONTAINER_NAME],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert restarted.returncode == 0, (
        f"`docker restart {CONTAINER_NAME}` failed: {restarted.stderr.strip()}"
    )


# ---------------------------------------------------------------------------
# Test 1: Database persistence
# ---------------------------------------------------------------------------


def test_acceptance_1_database_persistence_survives_container_restart(
    acceptance_env: dict[str, Path],
    committed_project_roots: list[str],
    test_database_url: str,
    tmp_path: Path,
) -> None:
    paths = acceptance_env
    _write_test_env_file(paths["env_file"], test_database_url)

    # 1-2. PostgreSQL is running (fixture) and MemSync initializes.
    initialized = runner.invoke(cli_app, ["init"])
    assert initialized.exit_code == 0, initialized.output
    assert "Initialized MemSync config" in initialized.output
    assert "connected and up to date" in initialized.output

    # 3. Create a project (via CLI) and a memory.
    repo = tmp_path / "persistent-project"
    repo.mkdir()
    created = runner.invoke(cli_app, ["project", "init", "--path", str(repo)])
    assert created.exit_code == 0, created.output
    match = _UUID_RE.search(created.output)
    assert match is not None
    project_id = match.group(0)
    committed_project_roots.append(str(repo.resolve()))

    memory_title = "Persistence decision"
    memory_content = "Project knowledge must survive PostgreSQL restarts."
    memory_id = asyncio.run(
        _create_memory_direct(
            test_database_url,
            project_id,
            title=memory_title,
            content=memory_content,
            memory_type="decision",
            source_agent="claude",
        )
    )

    # 4. Restart the database container.
    _restart_database_container()
    asyncio.run(_wait_for_database(test_database_url))

    # 5. Retrieve the same memory through the MCP server using the env file.
    async def _retrieve_after_restart() -> dict[str, Any]:
        params = _stdio_mcp_params({"MEMSYNC_ENV_FILE": str(paths["env_file"])})
        async with Client(params, read_timeout_seconds=20) as client:
            context = _structured(
                await client.call_tool(
                    "get_project_context", {"project_id": project_id}
                )
            )
            search = _structured(
                await client.call_tool(
                    "search_memory",
                    {"project_id": project_id, "query": "PostgreSQL restarts"},
                )
            )
            return {"context": context, "search": search}

    retrieved = asyncio.run(_retrieve_after_restart())
    context = retrieved["context"]
    assert context["project"]["id"] == project_id
    assert [memory["id"] for memory in context["memories"]] == [memory_id]
    assert context["memories"][0]["title"] == memory_title
    assert context["memories"][0]["content"] == memory_content
    assert context["memories"][0]["source_agent"] == "claude"
    assert [memory["id"] for memory in retrieved["search"]["memories"]] == [memory_id]


# ---------------------------------------------------------------------------
# Test 2: Memory sharing (Claude/API -> Codex config -> MCP retrieval)
# ---------------------------------------------------------------------------


def test_acceptance_2_memory_created_via_api_is_retrievable_by_configured_codex(
    acceptance_env: dict[str, Path],
    committed_project_roots: list[str],
    test_database_url: str,
    tmp_path: Path,
) -> None:
    paths = acceptance_env
    _write_test_env_file(paths["env_file"], test_database_url)
    repo = tmp_path / "shared-project"
    repo.mkdir()

    # 1. Create a memory through the MemSync HTTP API.
    async def _seed_via_api() -> tuple[str, dict[str, Any]]:
        async with _real_api_client() as client:
            project = await _api_create_project(
                client, "Shared Project", str(repo.resolve())
            )
            response = await client.post(
                f"{API}/memories",
                json={
                    "project_id": project["id"],
                    "title": "Shared architecture decision",
                    "content": "Use the local PostgreSQL + pgvector store password=hunter2",
                    "memory_type": "decision",
                    "source_agent": "claude",
                },
            )
            assert response.status_code == 201, response.text
            return project["id"], response.json()

    project_id, memory = asyncio.run(_seed_via_api())
    committed_project_roots.append(str(repo.resolve()))
    assert memory["title"] == "Shared architecture decision"
    assert "hunter2" not in memory["content"]

    # 2. Connect Codex to MemSync (writes config.toml + hooks.json and verifies).
    connected = runner.invoke(cli_app, ["connect", "codex"])
    assert connected.exit_code == 0, connected.output
    assert "Codex MCP configuration written and verified." in connected.output
    assert "required MemSync tools" in connected.output
    assert "Codex hooks written and verified." in connected.output

    config_file = paths["codex_dir"] / "config.toml"
    configured = tomllib.loads(config_file.read_text(encoding="utf-8"))
    entry = configured["mcp_servers"]["memsync"]
    assert entry["command"]
    assert isinstance(entry["args"], list)
    assert entry["env"]["MEMSYNC_ENV_FILE"] == str(paths["env_file"].resolve())

    hooks_file = paths["codex_dir"] / "hooks.json"
    hooks_data = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert sorted(hooks_data["hooks"]) == [
        "PostToolUse",
        "SessionEnd",
        "SessionStart",
        "Stop",
    ]

    # 3. Launch the MCP server exactly as written in the Codex config and
    #    retrieve project context (what Codex calls through its MCP client).
    async def _codex_retrieve_context() -> dict[str, Any]:
        params = StdioServerParameters(
            command=entry["command"],
            args=list(entry.get("args", [])),
            env=dict(entry.get("env", {})),
        )
        async with Client(params, read_timeout_seconds=20) as client:
            return _structured(
                await client.call_tool(
                    "get_project_context", {"project_id": project_id}
                )
            )

    context = asyncio.run(_codex_retrieve_context())
    assert context["project"]["id"] == project_id
    # 4. Codex's configured server returned the memory saved earlier.
    assert [item["id"] for item in context["memories"]] == [memory["id"]]
    assert context["memories"][0]["title"] == "Shared architecture decision"
    assert "PostgreSQL + pgvector" in context["memories"][0]["content"]


# ---------------------------------------------------------------------------
# Test 3: Project isolation
# ---------------------------------------------------------------------------


async def test_acceptance_3_project_context_is_isolated(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    project_a = await _api_create_project(
        api_client,
        "Isolation A",
        f"/tmp/acceptance-isolation-a-{uuid.uuid4().hex}",
    )
    project_b = await _api_create_project(
        api_client,
        "Isolation B",
        f"/tmp/acceptance-isolation-b-{uuid.uuid4().hex}",
    )

    server = _in_process_mcp(db_session)
    async with Client(server) as client:
        memory_a = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": project_a["id"],
                    "title": "Shared term alpha decision",
                    "content": "Alpha-only knowledge",
                    "memory_type": "decision",
                },
            )
        )
        memory_b = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": project_b["id"],
                    "title": "Shared term beta decision",
                    "content": "Beta-only knowledge",
                    "memory_type": "decision",
                },
            )
        )
        event_b = _structured(
            await client.call_tool(
                "record_event",
                {
                    "project_id": project_b["id"],
                    "agent": "codex",
                    "event_type": "decision_recorded",
                    "event_id": f"evt_isolation_{uuid.uuid4().hex}",
                    "payload": {"decision": "Beta-only event"},
                },
            )
        )

        context_a = _structured(
            await client.call_tool(
                "get_project_context", {"project_id": project_a["id"]}
            )
        )
        assert [item["id"] for item in context_a["memories"]] == [memory_a["id"]]
        assert memory_b["id"] not in {item["id"] for item in context_a["memories"]}
        assert "Beta-only knowledge" not in json.dumps(context_a)
        assert context_a["recent_events"] == []

        search_a = _structured(
            await client.call_tool(
                "search_memory",
                {"project_id": project_a["id"], "query": "knowledge"},
            )
        )
        assert [item["id"] for item in search_a["memories"]] == [memory_a["id"]]

        activity_a = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": project_a["id"]}
            )
        )
        assert activity_a["events"] == []

        context_b = _structured(
            await client.call_tool(
                "get_project_context", {"project_id": project_b["id"]}
            )
        )
        assert [item["id"] for item in context_b["memories"]] == [memory_b["id"]]
        assert [item["id"] for item in context_b["recent_events"]] == [
            event_b["event"]["id"]
        ]

    # The HTTP API enforces the same boundary.
    api_context_a = await api_client.get(f"{API}/projects/{project_a['id']}/context")
    assert api_context_a.status_code == 200, api_context_a.text
    assert [item["id"] for item in api_context_a.json()["memories"]] == [
        memory_a["id"]
    ]
    assert "Beta-only" not in api_context_a.text

    api_search_a = await api_client.get(
        f"{API}/projects/{project_a['id']}/memories/search",
        params={"q": "knowledge"},
    )
    assert api_search_a.status_code == 200, api_search_a.text
    assert [item["id"] for item in api_search_a.json()] == [memory_a["id"]]

    api_events_a = await api_client.get(f"{API}/projects/{project_a['id']}/events")
    assert api_events_a.status_code == 200
    assert api_events_a.json() == []


# ---------------------------------------------------------------------------
# Test 4: Duplicate prevention
# ---------------------------------------------------------------------------


async def test_acceptance_4_duplicate_event_is_stored_once(
    api_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    project = await _api_create_project(
        api_client, "Duplicates", f"/tmp/acceptance-dupes-{uuid.uuid4().hex}"
    )
    project_id = project["id"]
    event_id = f"evt_duplicate_{uuid.uuid4().hex}"
    event_payload = {
        "event_id": event_id,
        "project_id": project_id,
        "agent": "claude",
        "event_type": "task_completed",
        "payload": {"task": "Implemented shared memory", "files_changed": ["src/a.py"]},
        "timestamp": "2026-12-29T10:30:00Z",
    }

    first = await api_client.post(f"{API}/events", json=event_payload)
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["created"] is True
    stored_event = first_body["event"]
    assert stored_event["event_id"] == event_id

    second = await api_client.post(
        f"{API}/events",
        json={**event_payload, "payload": {"task": "must not overwrite"}},
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["created"] is False
    assert second_body["event"]["id"] == stored_event["id"]
    assert second_body["event"]["payload"] == stored_event["payload"]

    # The MCP tool uses the same event service and idempotency contract.
    server = _in_process_mcp(db_session)
    async with Client(server) as client:
        duplicate = _structured(
            await client.call_tool(
                "record_event",
                {
                    "project_id": project_id,
                    "agent": "claude",
                    "event_type": "task_completed",
                    "event_id": event_id,
                    "payload": {"task": "mcp payload must be ignored"},
                },
            )
        )
    assert duplicate["created"] is False
    assert duplicate["event"]["id"] == stored_event["id"]
    assert duplicate["event"]["payload"] == stored_event["payload"]

    listed = await api_client.get(f"{API}/projects/{project_id}/events")
    assert listed.status_code == 200
    assert [row["event_id"] for row in listed.json()] == [event_id]
    count = await db_session.scalar(
        select(func.count()).select_from(Event).where(Event.event_id == event_id)
    )
    assert count == 1


# ---------------------------------------------------------------------------
# Test 5: MCP functionality
# ---------------------------------------------------------------------------


async def test_acceptance_5_all_five_mcp_tools_work_over_stdio(
    test_database_url: str,
    committed_project_roots: list[str],
    tmp_path: Path,
) -> None:
    root = str((tmp_path / "mcp-project").resolve())
    Path(root).mkdir()
    project_id = await _create_project_direct(
        test_database_url, "MCP Acceptance", root
    )
    committed_project_roots.append(root)

    params = _stdio_mcp_params(
        {
            "MEMSYNC_DATABASE_URL": test_database_url,
            "MEMSYNC_ENV_FILE": str(tmp_path / "missing.env"),
        }
    )
    async with Client(params, read_timeout_seconds=20) as client:
        listed = await client.list_tools()
        assert [tool.name for tool in listed.tools] == list(TOOL_NAMES)
        for tool in listed.tools:
            assert tool.description
            assert tool.input_schema["type"] == "object"
            assert tool.output_schema is not None
            assert tool.output_schema["type"] == "object"

        saved = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": project_id,
                    "title": "Project architecture",
                    "content": f"Use PostgreSQL with pgvector. api_key={SECRET}",
                    "memory_type": "decision",
                    "source_agent": "claude",
                },
            )
        )
        assert set(saved) >= {
            "id",
            "project_id",
            "title",
            "content",
            "memory_type",
            "source_agent",
            "source_event_id",
            "created_at",
            "updated_at",
        }
        assert saved["project_id"] == project_id
        assert saved["title"] == "Project architecture"
        assert saved["memory_type"] == "decision"
        assert saved["source_agent"] == "claude"
        assert "[REDACTED]" in saved["content"]
        assert SECRET not in json.dumps(saved)
        uuid.UUID(saved["id"])

        event_id = f"evt_acceptance_mcp_{uuid.uuid4().hex}"
        recorded = _structured(
            await client.call_tool(
                "record_event",
                {
                    "project_id": project_id,
                    "agent": "codex",
                    "event_type": "decision_recorded",
                    "event_id": event_id,
                    "timestamp": "2026-12-29T10:30:00Z",
                    "payload": {"decision": "Use pgvector", "api_key": SECRET},
                },
            )
        )
        assert set(recorded) == {"event", "created"}
        assert recorded["created"] is True
        event = recorded["event"]
        assert set(event) >= {
            "id",
            "event_id",
            "project_id",
            "session_id",
            "agent_id",
            "agent",
            "event_type",
            "payload",
            "timestamp",
            "created_at",
        }
        assert event["event_id"] == event_id
        assert event["project_id"] == project_id
        assert event["agent"] == "codex"
        assert event["event_type"] == "decision_recorded"
        assert event["payload"] == {
            "decision": "Use pgvector",
            "api_key": "[REDACTED]",
        }
        assert SECRET not in json.dumps(recorded)
        assert _parse_dt(event["timestamp"]) == datetime(
            2026, 12, 29, 10, 30, tzinfo=timezone.utc
        )

        search = _structured(
            await client.call_tool(
                "search_memory", {"project_id": project_id, "query": "PostgreSQL"}
            )
        )
        assert set(search) == {"project_id", "query", "count", "memories"}
        assert search["project_id"] == project_id
        assert search["query"] == "PostgreSQL"
        assert search["count"] == 1
        assert [item["id"] for item in search["memories"]] == [saved["id"]]

        context = _structured(
            await client.call_tool(
                "get_project_context", {"project_id": project_id}
            )
        )
        ProjectContext.model_validate(context)
        assert context["project"]["id"] == project_id
        assert [item["id"] for item in context["memories"]] == [saved["id"]]
        assert [item["id"] for item in context["recent_events"]] == [event["id"]]
        assert context["counts"] == {
            "total_memories": 1,
            "total_events": 1,
            "total_sessions": 0,
        }

        activity = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": project_id}
            )
        )
        assert set(activity) == {"project_id", "count", "events"}
        assert activity["project_id"] == project_id
        assert activity["count"] == 1
        assert [item["event_id"] for item in activity["events"]] == [event_id]
        assert activity["events"][0]["payload"] == event["payload"]


# ---------------------------------------------------------------------------
# Test 6: CLI functionality
# ---------------------------------------------------------------------------


def test_acceptance_6_cli_init_db_project_connect_status_and_doctor(
    acceptance_env: dict[str, Path],
    committed_project_roots: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = acceptance_env

    initialized = runner.invoke(cli_app, ["init"])
    assert initialized.exit_code == 0, initialized.output
    assert "Created environment file" in initialized.output
    assert "Initialized MemSync config" in initialized.output
    assert "connected and up to date" in initialized.output
    assert paths["env_file"].is_file()
    assert (paths["config_dir"] / "config.json").is_file()

    db_status = runner.invoke(cli_app, ["db", "status"])
    assert db_status.exit_code == 0, db_status.output
    assert "Database: connected" in db_status.output
    assert "Schema: current (0006_phase2_retrieval_indexes)" in db_status.output

    repo = tmp_path / "cli-project"
    repo.mkdir()
    project_init = runner.invoke(cli_app, ["project", "init", "--path", str(repo)])
    assert project_init.exit_code == 0, project_init.output
    match = _UUID_RE.search(project_init.output)
    assert match is not None
    project_id = match.group(0)
    committed_project_roots.append(str(repo.resolve()))

    project_list = runner.invoke(cli_app, ["project", "list"])
    assert project_list.exit_code == 0, project_list.output
    assert project_id in project_list.output
    assert "cli-project" in project_list.output
    assert str(repo.resolve()) in project_list.output

    connect_claude = runner.invoke(cli_app, ["connect", "claude"])
    assert connect_claude.exit_code == 0, connect_claude.output
    assert "Claude Code MCP configuration written and verified." in connect_claude.output
    assert "Claude Code hooks written and verified." in connect_claude.output

    connect_codex = runner.invoke(cli_app, ["connect", "codex"])
    assert connect_codex.exit_code == 0, connect_codex.output
    assert "Codex MCP configuration written and verified." in connect_codex.output
    assert "Codex hooks written and verified." in connect_codex.output
    assert "Trust required" in connect_codex.output and "/hooks" in connect_codex.output

    monkeypatch.chdir(repo)
    status = runner.invoke(cli_app, ["status"])
    assert status.exit_code == 0, status.output
    assert "Config: initialized" in status.output
    assert "Database: connected" in status.output
    assert "Schema: current (0006_phase2_retrieval_indexes)" in status.output
    assert f"Current project: cli-project ({project_id})" in status.output
    assert "Claude Code: configured in" in status.output
    assert "Claude Code hooks: configured in" in status.output
    assert "Codex: configured in" in status.output
    assert "Codex hooks: configured in" in status.output

    doctor = runner.invoke(cli_app, ["doctor"])
    assert doctor.exit_code == 0, doctor.output
    assert "[OK] Local config" in doctor.output
    assert "[OK] Database connection" in doctor.output
    assert "[OK] Database schema" in doctor.output
    assert "[OK] MCP server" in doctor.output
    assert "[OK] Claude Code integration" in doctor.output
    assert "[OK] Claude Code hooks" in doctor.output
    assert "[OK] Codex integration" in doctor.output
    assert "[OK] Codex hooks" in doctor.output
    assert "All checks passed." in doctor.output


# ---------------------------------------------------------------------------
# Test 7: Failure handling
# ---------------------------------------------------------------------------


def test_acceptance_7_unavailable_postgres_reports_clear_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad_url = "postgresql+asyncpg://memsync:supersecret@127.0.0.1:1/memsync"
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", bad_url)
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        db_status = runner.invoke(cli_app, ["db", "status"])
        assert db_status.exit_code == 1
        assert "Database: unavailable" in db_status.output
        assert "docker compose up -d" in db_status.output
        assert "supersecret" not in db_status.output
        assert "Traceback" not in db_status.output

        db_setup = runner.invoke(cli_app, ["db", "setup"])
        assert db_setup.exit_code == 1
        assert "Could not apply database migrations" in db_setup.output
        assert "docker compose up -d" in db_setup.output
        assert "supersecret" not in db_setup.output
        assert "Traceback" not in db_setup.output

        project_list = runner.invoke(cli_app, ["project", "list"])
        assert project_list.exit_code == 1
        assert "Database operation failed" in project_list.output
        assert "supersecret" not in project_list.output
        assert "Traceback" not in project_list.output

        status = runner.invoke(cli_app, ["status"])
        assert status.exit_code == 1
        assert "Database: unavailable" in status.output
        assert "supersecret" not in status.output
        assert "Traceback" not in status.output

        doctor = runner.invoke(cli_app, ["doctor"])
        assert doctor.exit_code == 1
        assert "[FAIL] Database connection" in doctor.output
        assert "docker compose up -d" in doctor.output
        assert "supersecret" not in doctor.output
        assert "Traceback" not in doctor.output

        async def _api_call() -> Any:
            async with _real_api_client() as client:
                return await client.get(f"{API}/projects")

        api_response = asyncio.run(_api_call())
        assert api_response.status_code == 503
        assert api_response.json() == {
            "detail": "Database is unavailable. Check that PostgreSQL is running and migrated."
        }
        assert "supersecret" not in api_response.text
        assert "postgresql://" not in api_response.text

        async def _mcp_call() -> Any:
            params = _stdio_mcp_params(
                {
                    "MEMSYNC_DATABASE_URL": bad_url,
                    "MEMSYNC_ENV_FILE": str(tmp_path / "missing.env"),
                }
            )
            async with Client(params, read_timeout_seconds=20) as client:
                return await client.call_tool(
                    "get_recent_activity", {"project_id": str(uuid.uuid4())}
                )

        mcp_result = asyncio.run(_mcp_call())
        assert mcp_result.is_error is True
        assert "Database is unavailable" in _texts(mcp_result)
        assert "supersecret" not in str(mcp_result.model_dump())
        assert "Traceback" not in _texts(mcp_result)

        import io

        repo = tmp_path / "hook-repo"
        repo.mkdir(exist_ok=True)
        payload = {
            "hook_event_name": "SessionStart",
            "session_id": f"claude-{uuid.uuid4().hex}",
            "cwd": str(repo),
            "source": "startup",
        }
        hook_stdout = io.StringIO()
        hook_stderr = io.StringIO()
        hook_code = hook_main(
            ["claude"],
            stdin=io.StringIO(json.dumps(payload)),
            stdout=hook_stdout,
            stderr=hook_stderr,
        )
        assert hook_code == 1  # Non-blocking failure for the agent.
        assert hook_stdout.getvalue() == ""
        assert "memsync-hook:" in hook_stderr.getvalue()
        assert "database is unavailable" in hook_stderr.getvalue().lower()
        assert "supersecret" not in hook_stderr.getvalue()
        assert "Traceback" not in hook_stderr.getvalue()
    finally:
        get_settings.cache_clear()


def test_acceptance_7_invalid_integration_config_reports_clear_errors(
    acceptance_env: dict[str, Path],
) -> None:
    paths = acceptance_env
    initialized = runner.invoke(cli_app, ["init"])
    assert initialized.exit_code == 0, initialized.output

    claude_dir = paths["claude_dir"]
    claude_dir.mkdir(parents=True, exist_ok=True)
    claude_config = claude_dir / ".claude.json"
    claude_settings = claude_dir / "settings.json"
    claude_config.write_text("{ this is not json", encoding="utf-8")
    claude_settings.write_text("{ this is not json", encoding="utf-8")

    codex_dir = paths["codex_dir"]
    codex_dir.mkdir(parents=True, exist_ok=True)
    codex_config = codex_dir / "config.toml"
    codex_hooks = codex_dir / "hooks.json"
    codex_config.write_text("model = [unterminated\n", encoding="utf-8")
    codex_hooks.write_text("{ this is not json", encoding="utf-8")

    connect_claude = runner.invoke(cli_app, ["connect", "claude"])
    assert connect_claude.exit_code == 1
    assert "not valid JSON" in connect_claude.output
    assert "written and verified" not in connect_claude.output
    assert "Traceback" not in connect_claude.output
    assert claude_config.read_text(encoding="utf-8") == "{ this is not json"
    assert claude_settings.read_text(encoding="utf-8") == "{ this is not json"

    connect_codex = runner.invoke(cli_app, ["connect", "codex"])
    assert connect_codex.exit_code == 1
    assert "not valid TOML" in connect_codex.output
    assert "written and verified" not in connect_codex.output
    assert "Traceback" not in connect_codex.output
    assert codex_config.read_text(encoding="utf-8") == "model = [unterminated\n"
    assert codex_hooks.read_text(encoding="utf-8") == "{ this is not json"

    doctor = runner.invoke(cli_app, ["doctor"])
    assert doctor.exit_code == 1, doctor.output
    assert "[FAIL] Claude Code integration" in doctor.output
    assert "[FAIL] Claude Code hooks" in doctor.output
    assert "[FAIL] Codex integration" in doctor.output
    assert "[FAIL] Codex hooks" in doctor.output
    assert "not valid JSON" in doctor.output
    assert "not valid TOML" in doctor.output
    assert "Traceback" not in doctor.output

    status = runner.invoke(cli_app, ["status"])
    assert "Claude Code: invalid configuration" in status.output
    assert "Claude Code hooks: invalid configuration" in status.output
    assert "Codex: invalid configuration" in status.output
    assert "Codex hooks: invalid configuration" in status.output


# ---------------------------------------------------------------------------
# Adapter sanity checks kept close to the acceptance workflows
# ---------------------------------------------------------------------------


async def test_acceptance_adapters_emit_universal_redacted_events(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    repo = tmp_path / "hook-project"
    repo.mkdir()
    claude_session = await process_hook(
        ClaudeAdapter(),
        {
            "hook_event_name": "SessionStart",
            "session_id": "acceptance-claude-1",
            "cwd": str(repo),
            "source": "startup",
        },
        db_session,
    )
    assert claude_session.project_id is not None
    assert claude_session.created_event_ids == (
        "claude:acceptance-claude-1:session_started:startup",
    )

    codex_start = await process_hook(
        CodexAdapter(),
        {
            "hook_event_name": "SessionStart",
            "session_id": "acceptance-codex-1",
            "cwd": str(repo),
            "source": "startup",
        },
        db_session,
    )
    assert codex_start.project_id == claude_session.project_id
    assert codex_start.created_event_ids == (
        "codex:acceptance-codex-1:session_started:startup",
    )

    await process_hook(
        ClaudeAdapter(),
        {
            "hook_event_name": "PostToolUse",
            "session_id": "acceptance-claude-1",
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": "src/app.py"},
            "tool_use_id": "toolu_acceptance_1",
        },
        db_session,
    )
    await process_hook(
        CodexAdapter(),
        {
            "hook_event_name": "PostToolUse",
            "session_id": "acceptance-codex-1",
            "cwd": str(repo),
            "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n*** Update File: src/app.py\n*** End Patch"},
            "tool_use_id": "call_acceptance_1",
        },
        db_session,
    )

    events = await event_service.list_events(db_session, claude_session.project_id)
    assert len(events) == 4
    assert {event.agent_name for event in events} == {"claude", "codex"}
    # No raw tool input or patch content is persisted.
    assert all("Begin Patch" not in json.dumps(event.payload) for event in events)
