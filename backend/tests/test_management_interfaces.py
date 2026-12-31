"""Milestone 13: FastAPI and MCP extensions over the shared service layer."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient
from mcp import Client
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import IntegrationError
from app.integrations import mcp_config
from app.mcp_server.management_tools import MANAGEMENT_TOOL_NAMES
from app.mcp_server.server import CORE_TOOL_NAMES, TOOL_NAMES, create_mcp_server
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryType
from app.schemas.project import ProjectCreate
from app.services import (
    context_service,
    event_service,
    management_service,
    memory_service,
    project_service,
)

SECRET = "sk-1234567890abcdefghijklmnop"


@pytest.fixture(autouse=True)
def _providers_disabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "disabled")
    monkeypatch.setenv("MEMSYNC_LLM_PROVIDER", "disabled")
    monkeypatch.setenv("MEMSYNC_CONTEXT_TOKENIZER", "chars")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _project(session: AsyncSession) -> uuid.UUID:
    suffix = uuid.uuid4().hex[:8]
    project = await project_service.create_project(
        session,
        ProjectCreate(name=f"m13-{suffix}", root_path=f"/tmp/m13-{suffix}"),
    )
    return project.id


async def _memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    content: str,
    *,
    title: str = "Stack",
    memory_type: MemoryType = MemoryType.ARCHITECTURE,
) -> str:
    memory = await memory_service.create_memory(
        session,
        MemoryCreate(
            project_id=project_id,
            title=title,
            content=content,
            memory_type=memory_type,
        ),
    )
    return str(memory.id)


@asynccontextmanager
async def _mcp(session: AsyncSession) -> AsyncIterator[Client]:
    @asynccontextmanager
    async def _scope() -> AsyncIterator[AsyncSession]:
        yield session

    async with Client(create_mcp_server(_scope)) as client:
        yield client


async def _call(client: Client, name: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(name, arguments)
    assert result.is_error is False, _text(result)
    return result.structured_content


async def _fail(client: Client, name: str, **arguments: Any) -> str:
    result = await client.call_tool(name, arguments)
    assert result.is_error is True, result.structured_content
    return _text(result)


def _text(result: Any) -> str:
    return "\n".join(getattr(block, "text", "") for block in result.content or [])


def _url(project_id: uuid.UUID, path: str) -> str:
    return f"/api/v1/projects/{project_id}{path}"


# --- additive tool set -----------------------------------------------------


async def test_tool_set_is_additive_and_described(db_session: AsyncSession) -> None:
    assert TOOL_NAMES == CORE_TOOL_NAMES + MANAGEMENT_TOOL_NAMES
    assert len(set(TOOL_NAMES)) == len(TOOL_NAMES)
    async with _mcp(db_session) as client:
        tools = (await client.list_tools()).tools
    assert [tool.name for tool in tools] == list(TOOL_NAMES)
    for tool in tools:
        assert tool.description
        assert tool.output_schema["type"] == "object"
        assert "project_id" in tool.input_schema["required"]
    assert not {"delete_memory", "purge_memory"} & {tool.name for tool in tools}


@pytest.mark.parametrize(
    ("names", "missing"),
    [
        (list(TOOL_NAMES), None),
        ([*reversed(TOOL_NAMES), "extra_tool"], None),
        (list(CORE_TOOL_NAMES), "get_assembled_context"),
        (list(TOOL_NAMES[1:]), "get_project_context"),
    ],
)
def test_verification_requires_tools_as_a_set(
    monkeypatch: pytest.MonkeyPatch, names: list[str], missing: str | None
) -> None:
    async def _fake(spec: object, timeout: float) -> list[str]:
        return names

    monkeypatch.setattr(mcp_config, "_list_tools", _fake)
    spec = mcp_config.McpLaunchSpec(command="unused", args=(), env={})
    if missing is None:
        assert mcp_config.verify_launch(spec) == tuple(names)
    else:
        with pytest.raises(IntegrationError, match=missing):
            mcp_config.verify_launch(spec)


# --- context, retrieval, details, lifecycle --------------------------------


async def test_context_search_and_details_match_across_interfaces(
    db_session: AsyncSession, api_client: AsyncClient
) -> None:
    project_id = await _project(db_session)
    memory_id = await _memory(db_session, project_id, "The backend uses FastAPI.")

    async with _mcp(db_session) as client:
        context = await _call(
            client, "get_assembled_context", project_id=str(project_id)
        )
        page = await _call(
            client,
            "hybrid_search",
            project_id=str(project_id),
            query="fastapi",
            categories=["semantic"],
        )
        detail = await _call(
            client,
            "get_memory_details",
            project_id=str(project_id),
            memory_id=memory_id,
        )

    response = await api_client.get(_url(project_id, "/context/assembled"))
    assert response.status_code == 200
    assert response.json() == context
    assert "FastAPI" in context["text"]
    assert context["token_count"] <= context["token_budget"]

    response = await api_client.get(
        _url(project_id, "/memories/retrieve"),
        params={"q": "fastapi", "category": "semantic"},
    )
    assert response.status_code == 200
    assert [r["memory"]["id"] for r in response.json()["results"]] == [memory_id]
    assert [r["memory"]["id"] for r in page["results"]] == [memory_id]
    assert page["results"][0]["score"] > 0
    assert page["semantic_used"] is False

    response = await api_client.get(_url(project_id, f"/memories/{memory_id}/details"))
    assert response.status_code == 200
    assert response.json() == detail
    assert [v["version"] for v in detail["versions"]] == [1]
    assert detail["transitions"]
    assert detail["conflicts"] == []


async def test_tiny_budget_and_pagination(
    db_session: AsyncSession, api_client: AsyncClient
) -> None:
    project_id = await _project(db_session)
    await _memory(db_session, project_id, "The backend uses FastAPI.")
    await _memory(db_session, project_id, "Data lives in PostgreSQL.", title="Data")

    response = await api_client.get(
        _url(project_id, "/context/assembled"), params={"token_budget": 1}
    )
    assert response.json()["text"] == ""

    first = (
        await api_client.get(
            _url(project_id, "/memories/retrieve"), params={"limit": 1}
        )
    ).json()
    second = (
        await api_client.get(
            _url(project_id, "/memories/retrieve"), params={"limit": 1, "offset": 1}
        )
    ).json()
    assert first["has_more"] is True and first["total"] == 2
    assert second["has_more"] is False
    assert first["results"][0]["memory"]["id"] != second["results"][0]["memory"]["id"]


async def test_update_and_status_changes_over_mcp(db_session: AsyncSession) -> None:
    project_id = str(await _project(db_session))
    memory_id = await _memory(db_session, uuid.UUID(project_id), "Uses FastAPI.")
    ids = {"project_id": project_id, "memory_id": memory_id}

    async with _mcp(db_session) as client:
        updated = await _call(
            client,
            "update_memory",
            **ids,
            content=f"Uses FastAPI. token={SECRET}",
            expected_version=1,
        )
        assert updated["version"] == 2
        assert SECRET not in updated["content"]
        stale = await _fail(
            client, "update_memory", **ids, title="x", expected_version=1
        )
        assert "version" in stale
        assert "At least one" in await _fail(client, "update_memory", **ids)

        moved = await _call(
            client, "set_memory_status", **ids, to_status="superseded"
        )
        assert moved["memory"]["status"] == "superseded"
        assert moved["transition"]["actor"] == "mcp"
        await _fail(client, "set_memory_status", **ids, to_status="candidate")

        hidden = await _call(client, "hybrid_search", project_id=project_id)
        assert hidden["results"] == []
        shown = await _call(
            client,
            "hybrid_search",
            project_id=project_id,
            statuses=["superseded"],
        )
        assert [r["memory"]["id"] for r in shown["results"]] == [memory_id]


# --- processing ------------------------------------------------------------


async def test_processing_status_and_run(
    db_session: AsyncSession,
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep the job queued so the explicit worker pass has something to do.
    async def _skip(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(event_service.extraction_service, "run_inline_extraction", _skip)
    project_id = await _project(db_session)
    other_id = await _project(db_session)
    for target in (project_id, other_id):
        await event_service.record_event(
            db_session,
            EventCreate(
                event_id=f"m13-{uuid.uuid4().hex}",
                project_id=target,
                agent="claude",
                event_type=EventType.DECISION_RECORDED,
                payload={"decision": "Use PostgreSQL for all persistent storage."},
                timestamp="2026-12-30T10:00:00Z",
            ),
        )

    status = (await api_client.get(_url(project_id, "/processing"))).json()
    assert status["counts"]["pending"] == 1
    assert len(status["jobs"]) == 1
    assert not {"lease_token", "payload"} & set(status["jobs"][0])

    async with _mcp(db_session) as client:
        run = await _call(
            client, "process_pending_extraction", project_id=str(project_id)
        )
        assert run["claimed_count"] == 1
        assert len(run["created_memory_ids"]) == 1
        after = await _call(
            client, "get_processing_status", project_id=str(project_id)
        )
        assert after["counts"]["completed"] == 1

    # The other project's job was not touched; a repeat run finds nothing.
    other = (await api_client.get(_url(other_id, "/processing"))).json()
    assert other["counts"]["pending"] == 1
    again = await api_client.post(
        _url(project_id, "/processing/run"), json={"include_llm": True}
    )
    assert again.status_code == 200
    assert again.json()["claimed_count"] == 0

    detail = (
        await api_client.get(
            _url(project_id, f"/memories/{run['created_memory_ids'][0]}/details")
        )
    ).json()
    assert detail["memory"]["status"] == "candidate"
    assert detail["evidence"]


# --- conflicts and consolidation -------------------------------------------


async def test_conflicts_inspect_and_resolve(
    db_session: AsyncSession,
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _skip(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(memory_service, "_check_conflicts", _skip)
    project_id = await _project(db_session)
    await _memory(db_session, project_id, "The backend uses Flask.")
    await _memory(db_session, project_id, "The backend uses FastAPI.")

    response = await api_client.post(
        _url(project_id, "/conflicts/detect"), json={"auto_resolve": False}
    )
    assert response.status_code == 200
    assert response.json()["created_count"] == 1
    conflict_id = response.json()["conflicts"][0]["id"]

    listed = (
        await api_client.get(
            _url(project_id, "/conflicts"), params={"status": "disputed"}
        )
    ).json()
    assert listed["count"] == 1

    async with _mcp(db_session) as client:
        ids = {"project_id": str(project_id), "conflict_id": conflict_id}
        detail = await _call(client, "get_conflict", **ids)
        assert detail["older_memory"]["status"] == "disputed"
        stale = await _fail(
            client, "resolve_conflict", **ids, action="keep_both", expected_version=99
        )
        assert "version conflict" in stale

    url = _url(project_id, f"/conflicts/{conflict_id}/resolve")
    resolved = await api_client.post(url, json={"action": "keep_both"})
    assert resolved.status_code == 200
    assert resolved.json()["conflict"]["status"] == "resolved"
    assert (await api_client.post(url, json={"action": "keep_both"})).status_code == 409


async def test_consolidation_over_both_interfaces(
    db_session: AsyncSession, api_client: AsyncClient
) -> None:
    project_id = await _project(db_session)
    ids = [
        await _memory(db_session, project_id, "The backend uses FastAPI."),
        await _memory(db_session, project_id, "The backend uses FastAPI"),
    ]
    candidates = (
        await api_client.get(_url(project_id, "/consolidation/candidates"))
    ).json()
    assert candidates["count"] == 1
    assert sorted(candidates["groups"][0]["memory_ids"]) == sorted(ids)

    stale = await api_client.post(
        _url(project_id, "/consolidation"),
        json={"memory_ids": ids, "expected_versions": {ids[0]: 9}},
    )
    assert stale.status_code == 409

    async with _mcp(db_session) as client:
        found = await _call(
            client, "find_consolidation_candidates", project_id=str(project_id)
        )
        assert found["count"] == 1
        merged = await _call(
            client,
            "consolidate_memories",
            project_id=str(project_id),
            memory_ids=ids,
        )
        assert sorted(merged["original_memory_ids"]) == sorted(ids)

    run = await api_client.post(_url(project_id, "/consolidation/run"))
    assert run.status_code == 200
    assert run.json()["consolidated"] == []


async def test_retention_status_never_exposes_content(
    db_session: AsyncSession, api_client: AsyncClient
) -> None:
    project_id = await _project(db_session)
    memory_id = await _memory(db_session, project_id, "Highly specific content.")
    assert (await api_client.delete(f"/api/v1/memories/{memory_id}")).status_code == 204

    response = await api_client.get(_url(project_id, "/retention"))
    assert response.status_code == 200
    assert [r["memory_id"] for r in response.json()["deleted"]] == [memory_id]
    assert "specific content" not in response.text

    async with _mcp(db_session) as client:
        status = await _call(
            client, "get_retention_status", project_id=str(project_id)
        )
        assert status["count"] == 1
        assert "specific content" not in str(status)
        assert "not found" in await _fail(
            client,
            "get_memory_details",
            project_id=str(project_id),
            memory_id=memory_id,
        )


# --- isolation, errors, shared services ------------------------------------


async def test_by_id_operations_are_project_isolated(
    db_session: AsyncSession, api_client: AsyncClient
) -> None:
    owner = await _project(db_session)
    other = await _project(db_session)
    memory_id = await _memory(db_session, owner, "The backend uses FastAPI.")
    mine = await _memory(db_session, other, "The backend uses FastAPI.")

    response = await api_client.get(_url(other, f"/memories/{memory_id}/details"))
    assert response.status_code == 404
    response = await api_client.post(
        _url(other, "/consolidation"), json={"memory_ids": [memory_id, mine]}
    )
    assert response.status_code == 404
    response = await api_client.post(
        _url(other, "/conflicts/detect"), json={"memory_id": memory_id}
    )
    assert response.status_code == 404

    async with _mcp(db_session) as client:
        ids = {"project_id": str(other), "memory_id": memory_id}
        for name, extra in (
            ("get_memory_details", {}),
            ("update_memory", {"title": "hijack"}),
            ("set_memory_status", {"to_status": "expired"}),
        ):
            assert "not found" in await _fail(client, name, **ids, **extra)
        own = await _call(
            client, "get_memory_details", project_id=str(owner), memory_id=memory_id
        )
    assert own["memory"]["version"] == 1 and own["memory"]["status"] == "active"


@pytest.mark.parametrize(
    "path",
    [
        "/context/assembled",
        "/memories/retrieve",
        "/processing",
        "/conflicts",
        "/consolidation/candidates",
        "/retention",
    ],
)
async def test_unknown_project_is_404(api_client: AsyncClient, path: str) -> None:
    response = await api_client.get(_url(uuid.uuid4(), path))
    assert response.status_code == 404
    assert "not found" in response.json()["detail"]


async def test_invalid_input_is_rejected_without_echoing_values(
    db_session: AsyncSession, api_client: AsyncClient
) -> None:
    project_id = await _project(db_session)
    response = await api_client.post(
        _url(project_id, "/consolidation"),
        json={"memory_ids": SECRET, "unknown": SECRET},
    )
    assert response.status_code == 422
    assert SECRET not in response.text
    response = await api_client.get(
        _url(project_id, "/memories/retrieve"), params={"q": "   "}
    )
    assert response.status_code == 422

    async with _mcp(db_session) as client:
        error = await _fail(
            client,
            "consolidate_memories",
            project_id=str(project_id),
            memory_ids=SECRET,
        )
        assert SECRET not in error
        error = await _fail(
            client, "hybrid_search", project_id=str(project_id), limit=1000
        )
        assert "limit" in error


async def test_new_tools_translate_database_failures() -> None:
    @asynccontextmanager
    async def _down() -> AsyncIterator[AsyncSession]:
        raise OperationalError(
            "SELECT 1", {}, Exception("postgresql://user:supersecret@localhost/db")
        )
        yield  # pragma: no cover

    project_id = str(uuid.uuid4())
    async with Client(create_mcp_server(_down)) as client:
        for name in ("get_assembled_context", "get_processing_status"):
            error = await _fail(client, name, project_id=project_id)
            assert "Database is unavailable" in error
            assert "supersecret" not in error


async def test_interfaces_delegate_to_shared_services(
    db_session: AsyncSession,
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = await _project(db_session)
    calls: list[str] = []

    def _spy(module: Any, name: str) -> None:
        original = getattr(module, name)

        async def _wrapped(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return await original(*args, **kwargs)

        monkeypatch.setattr(module, name, _wrapped)

    _spy(context_service, "assemble_context")
    _spy(management_service, "retrieve_page")

    await api_client.get(_url(project_id, "/context/assembled"))
    await api_client.get(_url(project_id, "/memories/retrieve"))
    async with _mcp(db_session) as client:
        await _call(client, "get_assembled_context", project_id=str(project_id))
        await _call(client, "hybrid_search", project_id=str(project_id))

    assert calls == ["assemble_context", "retrieve_page"] * 2
