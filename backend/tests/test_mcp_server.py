"""MCP server tests: tool schemas, service-backed behavior, errors and stdio."""

from __future__ import annotations

import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import REPO_ROOT
from app.core.exceptions import ConfigurationError
from app.database.models import Project
from app.mcp_server.server import TOOL_NAMES, create_mcp_server
from app.schemas.project import ProjectCreate
from app.schemas.session import SessionCreate
from app.services import project_service, session_service

SECRET = "sk-1234567890abcdefghijklmnop"
EXPECTED_TOOLS = [
    "get_project_context",
    "search_memory",
    "save_memory",
    "record_event",
    "get_recent_activity",
]


def _server_for(session: AsyncSession) -> MCPServer:
    @asynccontextmanager
    async def _scope() -> AsyncIterator[AsyncSession]:
        yield session

    return create_mcp_server(_scope)


def _texts(result: Any) -> str:
    return "\n".join(getattr(block, "text", "") for block in (result.content or []))


def _structured(result: Any) -> dict[str, Any]:
    assert result.is_error is False, _texts(result)
    assert result.structured_content is not None, _texts(result)
    return result.structured_content


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def _create_project(
    session: AsyncSession, name: str
) -> Project:
    return await project_service.create_project(
        session, ProjectCreate(name=name, root_path=f"/tmp/mcp-{uuid.uuid4().hex}")
    )


async def test_mcp_lists_core_and_management_tools_with_schemas(db_session: AsyncSession) -> None:
    server = _server_for(db_session)
    async with Client(server) as client:
        listed = await client.list_tools()

    tools = listed.tools
    # The original five stay first; Phase 2 tools are additive.
    assert [tool.name for tool in tools][:5] == EXPECTED_TOOLS
    assert [tool.name for tool in tools] == list(TOOL_NAMES)
    by_name = {tool.name: tool for tool in tools}
    for tool in tools:
        assert tool.description
        assert tool.input_schema["type"] == "object"
        assert tool.output_schema is not None
        assert tool.output_schema["type"] == "object"

    required = {
        name: set(by_name[name].input_schema.get("required", []))
        for name in EXPECTED_TOOLS
    }
    assert required == {
        "get_project_context": {"project_id"},
        "search_memory": {"project_id", "query"},
        "save_memory": {"project_id", "title", "content"},
        "record_event": {"project_id", "agent", "event_type"},
        "get_recent_activity": {"project_id"},
    }

    save_props = by_name["save_memory"].input_schema["properties"]
    assert {"project_id", "title", "content", "memory_type", "source_agent", "source_event_id"} <= set(save_props)
    event_props = by_name["record_event"].input_schema["properties"]
    assert {
        "project_id",
        "agent",
        "event_type",
        "payload",
        "event_id",
        "session_id",
        "timestamp",
    } <= set(event_props)
    assert {"project_id", "query", "memory_type", "limit"} <= set(
        by_name["search_memory"].input_schema["properties"]
    )


async def test_mcp_save_memory_and_get_project_context(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "MCP Context")
    other_project = await _create_project(db_session, "MCP Context Other")
    project_id, other_project_id = str(project.id), str(other_project.id)

    server = _server_for(db_session)
    async with Client(server) as client:
        saved_result = await client.call_tool(
            "save_memory",
            {
                "project_id": project_id,
                "title": "  JWT authentication decision  ",
                "content": f"Use RS256 tokens. api_key={SECRET}",
                "memory_type": "decision",
                "source_agent": " Claude ",
            },
        )
        saved = _structured(saved_result)
        assert saved["title"] == "JWT authentication decision"
        assert SECRET not in str(saved_result.model_dump())
        assert "[REDACTED]" in saved["content"]
        assert saved["memory_type"] == "decision"
        assert saved["source_agent"] == "claude"
        assert saved["project_id"] == project_id
        assert saved["source_event_id"] is None
        assert saved["created_at"] and saved["updated_at"]
        memory_id = saved["id"]

        other_saved = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": other_project_id,
                    "title": "Other project note",
                    "content": "Other project content",
                },
            )
        )
        assert other_saved["memory_type"] == "note"
        assert other_saved["source_agent"] is None

        context = _structured(
            await client.call_tool(
                "get_project_context", {"project_id": project_id}
            )
        )
        assert context["project"]["id"] == project_id
        assert context["project"]["name"] == "MCP Context"
        assert [memory["id"] for memory in context["memories"]] == [memory_id]
        assert all(memory["project_id"] == project_id for memory in context["memories"])
        assert other_saved["id"] not in {memory["id"] for memory in context["memories"]}
        assert context["recent_events"] == []
        assert context["counts"] == {
            "total_memories": 1,
            "total_events": 0,
            "total_sessions": 0,
        }

        decisions = _structured(
            await client.call_tool(
                "get_project_context",
                {"project_id": project_id, "memory_type": "decision"},
            )
        )
        assert [memory["id"] for memory in decisions["memories"]] == [memory_id]
        notes = _structured(
            await client.call_tool(
                "get_project_context",
                {"project_id": project_id, "memory_type": "note"},
            )
        )
        assert notes["memories"] == []

        bounded = _structured(
            await client.call_tool(
                "get_project_context",
                {"project_id": project_id, "memory_limit": 1, "event_limit": 0},
            )
        )
        assert len(bounded["memories"]) == 1
        assert bounded["recent_events"] == []

        missing = await client.call_tool(
            "get_project_context", {"project_id": str(uuid.uuid4())}
        )
        assert missing.is_error is True
        assert "not found" in _texts(missing)

        bad_limit = await client.call_tool(
            "get_project_context",
            {"project_id": project_id, "memory_limit": 0},
        )
        assert bad_limit.is_error is True
        assert "memory_limit" in _texts(bad_limit)


async def test_mcp_search_memory_scoping_and_validation(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "MCP Search")
    other_project = await _create_project(db_session, "MCP Search Other")
    project_id, other_project_id = str(project.id), str(other_project.id)

    server = _server_for(db_session)
    async with Client(server) as client:
        jwt = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": project_id,
                    "title": "JWT authentication middleware",
                    "content": "Use bearer tokens with src/auth.js",
                    "memory_type": "architecture",
                },
            )
        )
        database = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": project_id,
                    "title": "Database decision",
                    "content": "Use PostgreSQL with pgvector",
                    "memory_type": "decision",
                },
            )
        )
        other = _structured(
            await client.call_tool(
                "save_memory",
                {
                    "project_id": other_project_id,
                    "title": "JWT authentication middleware",
                    "content": "Other project bearer tokens",
                },
            )
        )

        search = _structured(
            await client.call_tool(
                "search_memory", {"project_id": project_id, "query": "  JWT  "}
            )
        )
        assert search["project_id"] == project_id
        assert search["query"] == "JWT"
        assert search["count"] == 1
        assert [memory["id"] for memory in search["memories"]] == [jwt["id"]]
        assert other["id"] not in {memory["id"] for memory in search["memories"]}

        multi_term = _structured(
            await client.call_tool(
                "search_memory",
                {"project_id": project_id, "query": "JWT middleware"},
            )
        )
        assert [memory["id"] for memory in multi_term["memories"]] == [jwt["id"]]

        no_match = _structured(
            await client.call_tool(
                "search_memory",
                {"project_id": project_id, "query": "jwt postgresql"},
            )
        )
        assert no_match["count"] == 0
        assert no_match["memories"] == []

        by_type = _structured(
            await client.call_tool(
                "search_memory",
                {
                    "project_id": project_id,
                    "query": "use",
                    "memory_type": "decision",
                },
            )
        )
        assert [memory["id"] for memory in by_type["memories"]] == [database["id"]]

        limited = _structured(
            await client.call_tool(
                "search_memory",
                {"project_id": project_id, "query": "use", "limit": 1},
            )
        )
        assert limited["count"] == 1
        assert len(limited["memories"]) == 1

        other_search = _structured(
            await client.call_tool(
                "search_memory",
                {"project_id": other_project_id, "query": "jwt"},
            )
        )
        assert [memory["id"] for memory in other_search["memories"]] == [other["id"]]

        for arguments, expected_fragment in [
            ({"project_id": project_id, "query": "   "}, "query must not be empty"),
            ({"project_id": project_id, "query": ""}, "query"),
            ({"project_id": project_id, "query": "jwt", "limit": 0}, "limit"),
            ({"project_id": project_id, "query": "jwt", "limit": 101}, "limit"),
            ({"project_id": project_id, "query": "jwt", "memory_type": "bogus"}, "memory_type"),
            ({"project_id": str(uuid.uuid4()), "query": "jwt"}, "not found"),
        ]:
            error = await client.call_tool("search_memory", arguments)
            assert error.is_error is True, arguments
            assert expected_fragment in _texts(error), (arguments, _texts(error))


async def test_mcp_record_event_dedup_and_recent_activity(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "MCP Events")
    other_project = await _create_project(db_session, "MCP Events Other")
    project_id, other_project_id = str(project.id), str(other_project.id)

    claude_session = await session_service.create_session(
        db_session, SessionCreate(project_id=project.id, agent="claude")
    )
    codex_session = await session_service.create_session(
        db_session, SessionCreate(project_id=project.id, agent="codex")
    )

    server = _server_for(db_session)
    async with Client(server) as client:
        auto_result = await client.call_tool(
            "record_event",
            {
                "project_id": project_id,
                "agent": "claude",
                "event_type": "session_started",
                "session_id": str(claude_session.id),
                "timestamp": "2026-12-28T09:00:00Z",
                "payload": {"cwd": "/tmp/mcp-events", "api_key": SECRET},
            },
        )
        auto = _structured(auto_result)
        assert auto["created"] is True
        auto_event = auto["event"]
        assert auto_event["event_id"].startswith("evt_")
        assert auto_event["agent"] == "claude"
        assert auto_event["session_id"] == str(claude_session.id)
        assert auto_event["payload"] == {"cwd": "/tmp/mcp-events", "api_key": "[REDACTED]"}
        assert SECRET not in str(auto_result.model_dump())
        assert _parse_dt(auto_event["timestamp"]) == datetime(
            2026, 12, 28, 9, 0, tzinfo=timezone.utc
        )

        first_result = await client.call_tool(
            "record_event",
            {
                "project_id": project_id,
                "agent": " Claude ",
                "event_type": "task_completed",
                "event_id": "  evt_mcp_1  ",
                "timestamp": "2026-12-28T10:30:00Z",
                "payload": {
                    "task": "Implemented JWT authentication",
                    "files_changed": ["src/auth.js", "src/middleware.js"],
                },
            },
        )
        first = _structured(first_result)
        assert first["created"] is True
        first_event = first["event"]
        assert first_event["event_id"] == "evt_mcp_1"
        assert first_event["agent"] == "claude"
        assert first_event["event_type"] == "task_completed"

        duplicate = _structured(
            await client.call_tool(
                "record_event",
                {
                    "project_id": project_id,
                    "agent": "claude",
                    "event_type": "task_completed",
                    "event_id": "evt_mcp_1",
                    "payload": {"task": "changed payload must be ignored"},
                },
            )
        )
        assert duplicate["created"] is False
        assert duplicate["event"]["id"] == first_event["id"]
        assert duplicate["event"]["payload"] == first_event["payload"]

        third = _structured(
            await client.call_tool(
                "record_event",
                {
                    "project_id": project_id,
                    "agent": "codex",
                    "event_type": "decision_recorded",
                    "event_id": "evt_mcp_2",
                    "session_id": str(codex_session.id),
                    "timestamp": "2026-12-28T11:30:00Z",
                    "payload": {"decision": "Use PostgreSQL"},
                },
            )
        )["event"]

        other = _structured(
            await client.call_tool(
                "record_event",
                {
                    "project_id": other_project_id,
                    "agent": "claude",
                    "event_type": "task_started",
                    "event_id": "evt_mcp_other",
                    "timestamp": "2026-12-28T12:00:00Z",
                },
            )
        )["event"]

        activity = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": project_id}
            )
        )
        assert activity["project_id"] == project_id
        assert activity["count"] == 3
        assert [event["id"] for event in activity["events"]] == [
            third["id"],
            first_event["id"],
            auto_event["id"],
        ]
        assert all(event["project_id"] == project_id for event in activity["events"])
        assert other["id"] not in {event["id"] for event in activity["events"]}

        limited = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": project_id, "limit": 2}
            )
        )
        assert [event["id"] for event in limited["events"]] == [
            third["id"],
            first_event["id"],
        ]

        by_type = _structured(
            await client.call_tool(
                "get_recent_activity",
                {"project_id": project_id, "event_type": "task_completed"},
            )
        )
        assert [event["id"] for event in by_type["events"]] == [first_event["id"]]

        by_agent = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": project_id, "agent": "codex"}
            )
        )
        assert [event["id"] for event in by_agent["events"]] == [third["id"]]

        by_session = _structured(
            await client.call_tool(
                "get_recent_activity",
                {"project_id": project_id, "session_id": str(claude_session.id)},
            )
        )
        assert [event["id"] for event in by_session["events"]] == [auto_event["id"]]

        other_activity = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": other_project_id}
            )
        )
        assert [event["id"] for event in other_activity["events"]] == [other["id"]]

        # Error paths -------------------------------------------------------
        cross_project = await client.call_tool(
            "record_event",
            {
                "project_id": other_project_id,
                "agent": "claude",
                "event_type": "task_completed",
                "event_id": "evt_mcp_1",
            },
        )
        assert cross_project.is_error is True
        assert "another project" in _texts(cross_project)
        other_after = _structured(
            await client.call_tool(
                "get_recent_activity", {"project_id": other_project_id}
            )
        )
        assert [event["id"] for event in other_after["events"]] == [other["id"]]

        wrong_agent = await client.call_tool(
            "record_event",
            {
                "project_id": project_id,
                "agent": "claude",
                "event_type": "task_started",
                "session_id": str(codex_session.id),
            },
        )
        assert wrong_agent.is_error is True
        assert "does not belong to agent" in _texts(wrong_agent)

        wrong_project = await client.call_tool(
            "record_event",
            {
                "project_id": other_project_id,
                "agent": "claude",
                "event_type": "task_started",
                "session_id": str(codex_session.id),
            },
        )
        assert wrong_project.is_error is True
        assert "does not belong to project" in _texts(wrong_project)

        for arguments, expected_fragment in [
            (
                {
                    "project_id": project_id,
                    "agent": "claude",
                    "event_type": "task_started",
                    "session_id": str(uuid.uuid4()),
                },
                "not found",
            ),
            (
                {
                    "project_id": project_id,
                    "agent": "copilot",
                    "event_type": "task_started",
                },
                "Unknown agent",
            ),
            (
                {
                    "project_id": str(uuid.uuid4()),
                    "agent": "claude",
                    "event_type": "task_started",
                },
                "not found",
            ),
            (
                {
                    "project_id": project_id,
                    "agent": "claude",
                    "event_type": "terminal_output",
                },
                "event_type",
            ),
            (
                {
                    "project_id": project_id,
                    "agent": "claude",
                    "event_type": "task_started",
                    "payload": ["not", "an", "object"],
                },
                "payload",
            ),
        ]:
            error = await client.call_tool("record_event", arguments)
            assert error.is_error is True, arguments
            assert expected_fragment in _texts(error), (arguments, _texts(error))

        for arguments, expected_fragment in [
            ({"project_id": project_id, "limit": 0}, "limit"),
            ({"project_id": project_id, "limit": 501}, "limit"),
            ({"project_id": project_id, "event_type": "bogus"}, "event_type"),
            ({"project_id": project_id, "agent": "copilot"}, "Unknown agent"),
            ({"project_id": str(uuid.uuid4())}, "not found"),
        ]:
            error = await client.call_tool("get_recent_activity", arguments)
            assert error.is_error is True, arguments
            assert expected_fragment in _texts(error), (arguments, _texts(error))


async def test_mcp_translates_database_configuration_and_unexpected_errors() -> None:
    @asynccontextmanager
    async def _db_down() -> AsyncIterator[AsyncSession]:
        raise OperationalError(
            "SELECT 1",
            {},
            Exception("could not connect to postgresql://user:supersecret@localhost/db"),
        )
        yield  # pragma: no cover

    server = create_mcp_server(_db_down)
    async with Client(server) as client:
        result = await client.call_tool(
            "get_recent_activity", {"project_id": str(uuid.uuid4())}
        )
    assert result.is_error is True
    assert "Database is unavailable" in _texts(result)
    assert "supersecret" not in _texts(result)
    assert "postgresql://" not in _texts(result)

    @asynccontextmanager
    async def _config_error() -> AsyncIterator[AsyncSession]:
        raise ConfigurationError("POSTGRES_PASSWORD is missing")
        yield  # pragma: no cover

    server = create_mcp_server(_config_error)
    async with Client(server) as client:
        result = await client.call_tool(
            "search_memory", {"project_id": str(uuid.uuid4()), "query": "x"}
        )
    assert result.is_error is True
    assert "not configured" in _texts(result)
    assert "POSTGRES_PASSWORD" not in _texts(result)

    @asynccontextmanager
    async def _boom() -> AsyncIterator[AsyncSession]:
        raise RuntimeError(f"boom api_key={SECRET}")
        yield  # pragma: no cover

    server = create_mcp_server(_boom)
    async with Client(server) as client:
        result = await client.call_tool(
            "save_memory",
            {
                "project_id": str(uuid.uuid4()),
                "title": "title",
                "content": "content",
            },
        )
    assert result.is_error is True
    assert "Error executing tool save_memory" in _texts(result)
    assert SECRET not in _texts(result)
    assert "boom" not in _texts(result)


async def test_mcp_direct_call_raises_tool_error_for_anticipated_failures() -> None:
    @asynccontextmanager
    async def _db_down() -> AsyncIterator[AsyncSession]:
        raise OperationalError("SELECT 1", {}, Exception("refused"))
        yield  # pragma: no cover

    server = create_mcp_server(_db_down)
    try:
        await server.call_tool(
            "get_project_context", {"project_id": str(uuid.uuid4())}
        )
    except ToolError as exc:
        assert "Database is unavailable" in str(exc)
    else:  # pragma: no cover - failure path
        raise AssertionError("Expected ToolError for database failure")


async def test_mcp_stdio_server_subprocess_protocol(test_database_url: str) -> None:
    """Spawn the real stdio server and speak MCP to it over pipes."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server"],
        cwd=str(REPO_ROOT / "backend"),
        env={
            "MEMSYNC_DATABASE_URL": test_database_url,
            "PYTHONPATH": str(REPO_ROOT / "backend"),
            "MEMSYNC_LOG_LEVEL": "DEBUG",
        },
    )
    async with Client(params, read_timeout_seconds=20) as client:
        listed = await client.list_tools()
        assert [tool.name for tool in listed.tools] == list(TOOL_NAMES)

        missing = await client.call_tool(
            "get_project_context", {"project_id": str(uuid.uuid4())}
        )
        assert missing.is_error is True
        assert "not found" in _texts(missing)

        invalid = await client.call_tool(
            "get_recent_activity", {"project_id": str(uuid.uuid4()), "limit": 0}
        )
        assert invalid.is_error is True
        assert "limit" in _texts(invalid)
