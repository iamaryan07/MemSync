"""FastAPI endpoint tests against the real PostgreSQL test database."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.database.connection import get_db_session

API = "/api/v1"
SECRET = "sk-1234567890abcdefghijklmnop"
SET_KEYS = {"loc", "msg", "type"}


def _parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def _create_project(
    client: AsyncClient,
    name: str = "API Project",
    *,
    root_path: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "root_path": root_path if root_path is not None else f"/tmp/api-{name.lower().replace(' ', '-')}",
    }
    if description is not None:
        payload["description"] = description
    response = await client.post(f"{API}/projects", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _create_session(
    client: AsyncClient, project_id: str, agent: str = "claude", **extra: Any
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/sessions", json={"project_id": project_id, "agent": agent, **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _event_payload(project_id: str, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_id": f"evt_{uuid.uuid4().hex}",
        "project_id": project_id,
        "agent": "claude",
        "event_type": "task_completed",
        "payload": {"task": "Implemented JWT authentication"},
        "timestamp": "2026-12-28T10:30:00Z",
    }
    payload.update(overrides)
    return payload


async def _create_event(
    client: AsyncClient, project_id: str, **overrides: Any
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/events", json=_event_payload(project_id, **overrides)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_memory(
    client: AsyncClient, project_id: str, **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "project_id": project_id,
        "title": "Memory title",
        "content": "Memory content",
        "memory_type": "note",
    }
    payload.update(overrides)
    response = await client.post(f"{API}/memories", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# --- Health, docs and infrastructure errors --------------------------------


async def test_health_and_openapi(api_client: AsyncClient) -> None:
    response = await api_client.get(f"{API}/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "database": "connected",
        "version": "0.1.0",
    }

    schema = (await api_client.get("/openapi.json")).json()
    paths = schema["paths"]
    for path in (
        f"{API}/health",
        f"{API}/projects",
        f"{API}/projects/{{project_id}}",
        f"{API}/sessions",
        f"{API}/sessions/{{session_id}}",
        f"{API}/events",
        f"{API}/events/{{event_id}}",
        f"{API}/memories",
        f"{API}/memories/{{memory_id}}",
        f"{API}/projects/{{project_id}}/memories/search",
        f"{API}/projects/{{project_id}}/context",
    ):
        assert path in paths


async def test_health_reports_database_failure(api_app: FastAPI) -> None:
    class _BrokenSession:
        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    async def _override():
        yield _BrokenSession()

    api_app.dependency_overrides[get_db_session] = _override
    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"{API}/health")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "database": "disconnected",
        "version": "0.1.0",
    }


async def test_database_error_maps_to_503_without_credentials(api_app: FastAPI) -> None:
    async def _failing_db():
        raise OperationalError(
            "SELECT 1",
            {},
            Exception("could not connect to postgresql://user:supersecret@localhost/db"),
        )
        yield  # pragma: no cover

    api_app.dependency_overrides[get_db_session] = _failing_db
    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"{API}/projects")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Database is unavailable. Check that PostgreSQL is running and migrated."
    }
    assert "supersecret" not in response.text
    assert "postgresql://" not in response.text


async def test_unexpected_error_maps_to_generic_500(api_app: FastAPI) -> None:
    async def _exploding_db():
        raise RuntimeError(f"boom api_key={SECRET}")
        yield  # pragma: no cover

    api_app.dependency_overrides[get_db_session] = _exploding_db
    transport = ASGITransport(app=api_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"{API}/projects")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error."}
    assert SECRET not in response.text
    assert "boom" not in response.text


# --- Projects --------------------------------------------------------------


async def test_project_endpoints(api_client: AsyncClient) -> None:
    created = await _create_project(api_client, "Alpha", description="First project")
    assert created["name"] == "Alpha"
    assert created["description"] == "First project"
    assert created["root_path"] == "/tmp/api-alpha"
    assert uuid.UUID(created["id"])
    assert created["created_at"] and created["updated_at"]

    # Root path is optional and empty optional strings become null.
    optional = await api_client.post(
        f"{API}/projects",
        json={"name": "  No Path  ", "root_path": "   ", "description": ""},
    )
    assert optional.status_code == 201, optional.text
    assert optional.json()["name"] == "No Path"
    assert optional.json()["root_path"] is None
    assert optional.json()["description"] is None

    fetched = await api_client.get(f"{API}/projects/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == created

    listed = await api_client.get(f"{API}/projects")
    assert listed.status_code == 200
    assert {project["id"] for project in listed.json()} == {
        created["id"],
        optional.json()["id"],
    }

    duplicate = await api_client.post(
        f"{API}/projects", json={"name": "Duplicate", "root_path": "/tmp/api-alpha"}
    )
    assert duplicate.status_code == 409
    assert "already registered" in duplicate.json()["detail"]

    missing = uuid.uuid4()
    assert (await api_client.get(f"{API}/projects/{missing}")).status_code == 404
    assert (await api_client.get(f"{API}/projects/{missing}")).json()["detail"] == (
        f"Project {missing} not found."
    )
    assert (await api_client.get(f"{API}/projects/not-a-uuid")).status_code == 422

    invalid = await api_client.post(
        f"{API}/projects", json={"name": "", "description": f"api_key={SECRET}"}
    )
    assert invalid.status_code == 422
    detail = invalid.json()["detail"]
    assert isinstance(detail, list) and detail
    assert {"loc", "msg", "type"} <= set(detail[0])
    assert "input" not in detail[0]
    assert SECRET not in invalid.text


# --- Sessions --------------------------------------------------------------


async def test_session_endpoints(api_client: AsyncClient) -> None:
    project = await _create_project(api_client, "Sessions")
    other_project = await _create_project(api_client, "SessionsOther")

    created = await _create_session(
        api_client,
        project["id"],
        agent="  Claude ",
        external_session_id="claude-ext-1",
        started_at="2026-12-28T10:30:00Z",
        metadata={"cwd": "/tmp/api-sessions", "model": "claude"},
    )
    assert created["project_id"] == project["id"]
    assert created["agent"] == "claude"
    assert created["external_session_id"] == "claude-ext-1"
    assert created["ended_at"] is None
    assert _parse_dt(created["started_at"]) == datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)
    assert created["metadata"] == {"cwd": "/tmp/api-sessions", "model": "claude"}
    assert uuid.UUID(created["agent_id"])

    defaulted = await _create_session(api_client, project["id"], agent="codex")
    assert defaulted["agent"] == "codex"
    assert defaulted["external_session_id"] is None
    assert defaulted["metadata"] == {}
    assert defaulted["started_at"] is not None

    conflict = await api_client.post(
        f"{API}/sessions",
        json={
            "project_id": project["id"],
            "agent": "claude",
            "external_session_id": "claude-ext-1",
        },
    )
    assert conflict.status_code == 409
    assert "already exists" in conflict.json()["detail"]

    fetched = await api_client.get(f"{API}/sessions/{created['id']}")
    assert fetched.status_code == 200
    assert fetched.json() == created

    listed = await api_client.get(f"{API}/projects/{project['id']}/sessions")
    assert listed.status_code == 200
    assert {row["id"] for row in listed.json()} == {created["id"], defaulted["id"]}
    assert (await api_client.get(f"{API}/projects/{other_project['id']}/sessions")).json() == []

    assert (await api_client.get(f"{API}/sessions/{uuid.uuid4()}")).status_code == 404
    assert (await api_client.get(f"{API}/projects/{uuid.uuid4()}/sessions")).status_code == 404

    unknown_project = await api_client.post(
        f"{API}/sessions", json={"project_id": str(uuid.uuid4()), "agent": "claude"}
    )
    assert unknown_project.status_code == 404

    unknown_agent = await api_client.post(
        f"{API}/sessions", json={"project_id": project["id"], "agent": "copilot"}
    )
    assert unknown_agent.status_code == 404
    assert "Unknown agent" in unknown_agent.json()["detail"]

    invalid = await api_client.post(
        f"{API}/sessions",
        json={
            "project_id": project["id"],
            "agent": "claude",
            "external_session_id": "x" * 256,
            "metadata": ["not", "an", "object"],
        },
    )
    assert invalid.status_code == 422
    invalid_locs = {tuple(error["loc"]) for error in invalid.json()["detail"]}
    assert ("body", "external_session_id") in invalid_locs
    assert ("body", "metadata") in invalid_locs


# --- Events ----------------------------------------------------------------


async def test_event_endpoints_dedup_retrieval_and_validation(
    api_client: AsyncClient,
) -> None:
    project = await _create_project(api_client, "Events")
    other_project = await _create_project(api_client, "EventsOther")
    session = await _create_session(api_client, project["id"], agent="claude")
    codex_session = await _create_session(api_client, project["id"], agent="codex")

    payload = _event_payload(
        project["id"],
        event_id="  evt_api_1  ",
        agent=" Claude ",
        session_id=session["id"],
        event_type="decision_recorded",
        payload={
            "decision": "Use PostgreSQL",
            "files_changed": ["src/app.py"],
            "api_key": SECRET,
        },
        timestamp="2026-12-28T10:30:00",
    )
    response = await api_client.post(f"{API}/events", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    event = body["event"]
    assert event["event_id"] == "evt_api_1"
    assert event["project_id"] == project["id"]
    assert event["session_id"] == session["id"]
    assert event["agent"] == "claude"
    assert event["event_type"] == "decision_recorded"
    assert event["payload"] == {
        "decision": "Use PostgreSQL",
        "files_changed": ["src/app.py"],
        "api_key": "[REDACTED]",
    }
    assert SECRET not in response.text
    assert _parse_dt(event["timestamp"]) == datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)

    # Duplicate submission is idempotent: 200, created=false, original preserved.
    duplicate = await api_client.post(
        f"{API}/events",
        json=_event_payload(project["id"], event_id="evt_api_1", payload={"task": "changed"}),
    )
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["created"] is False
    assert duplicate.json()["event"]["id"] == event["id"]
    assert duplicate.json()["event"]["payload"] == event["payload"]

    stored_events = await api_client.get(f"{API}/projects/{project['id']}/events")
    assert stored_events.status_code == 200
    assert [row["event_id"] for row in stored_events.json()] == ["evt_api_1"]

    # Same event_id in a different project conflicts and leaks nothing.
    cross_project = await api_client.post(
        f"{API}/events",
        json=_event_payload(other_project["id"], event_id="evt_api_1"),
    )
    assert cross_project.status_code == 409
    assert "another project" in cross_project.json()["detail"]
    assert (await api_client.get(f"{API}/projects/{other_project['id']}/events")).json() == []

    # Retrieval by external event_id or internal UUID.
    by_external = await api_client.get(f"{API}/events/evt_api_1")
    assert by_external.status_code == 200
    assert by_external.json() == event
    by_internal = await api_client.get(f"{API}/events/{event['id']}")
    assert by_internal.status_code == 200
    assert by_internal.json() == event
    assert (await api_client.get(f"{API}/events/evt_missing")).status_code == 404
    assert (await api_client.get(f"{API}/events/{uuid.uuid4()}")).status_code == 404

    # Session association checks.
    wrong_agent = await api_client.post(
        f"{API}/events",
        json=_event_payload(project["id"], agent="claude", session_id=codex_session["id"]),
    )
    assert wrong_agent.status_code == 422
    assert "does not belong to agent" in wrong_agent.json()["detail"]

    foreign_session = await _create_session(api_client, other_project["id"], agent="claude")
    wrong_project = await api_client.post(
        f"{API}/events",
        json=_event_payload(project["id"], session_id=foreign_session["id"]),
    )
    assert wrong_project.status_code == 422
    assert "does not belong to project" in wrong_project.json()["detail"]

    unknown_session = await api_client.post(
        f"{API}/events", json=_event_payload(project["id"], session_id=str(uuid.uuid4()))
    )
    assert unknown_session.status_code == 404
    unknown_agent = await api_client.post(
        f"{API}/events", json=_event_payload(project["id"], agent="copilot")
    )
    assert unknown_agent.status_code == 404
    unknown_project = await api_client.post(
        f"{API}/events", json=_event_payload(str(uuid.uuid4()))
    )
    assert unknown_project.status_code == 404

    # Schema validation: invalid event type is rejected without echoing input.
    invalid_type = await api_client.post(
        f"{API}/events",
        json=_event_payload(project["id"], event_type=f"terminal_output {SECRET}"),
    )
    assert invalid_type.status_code == 422
    assert SECRET not in invalid_type.text
    assert SET_KEYS <= set(invalid_type.json()["detail"][0])

    missing_timestamp = _event_payload(project["id"])
    del missing_timestamp["timestamp"]
    assert (await api_client.post(f"{API}/events", json=missing_timestamp)).status_code == 422

    bad_payload = await api_client.post(
        f"{API}/events", json=_event_payload(project["id"], payload=["not", "an", "object"])
    )
    assert bad_payload.status_code == 422


async def test_event_listing_filters_and_project_isolation(
    api_client: AsyncClient,
) -> None:
    project = await _create_project(api_client, "EventList")
    other_project = await _create_project(api_client, "EventListOther")
    claude_session = await _create_session(api_client, project["id"], agent="claude")
    codex_session = await _create_session(api_client, project["id"], agent="codex")

    older = await _create_event(
        api_client,
        project["id"],
        event_id="evt_list_older",
        agent="claude",
        session_id=claude_session["id"],
        event_type="task_started",
        timestamp="2026-12-28T10:00:00Z",
    )
    newer = await _create_event(
        api_client,
        project["id"],
        event_id="evt_list_newer",
        agent="codex",
        session_id=codex_session["id"],
        event_type="task_completed",
        timestamp="2026-12-28T11:00:00Z",
    )
    other = await _create_event(
        api_client,
        other_project["id"],
        event_id="evt_list_other",
        timestamp="2026-12-28T12:00:00Z",
    )

    all_rows = (await api_client.get(f"{API}/projects/{project['id']}/events")).json()
    assert [row["id"] for row in all_rows] == [newer["event"]["id"], older["event"]["id"]]

    other_rows = (await api_client.get(f"{API}/projects/{other_project['id']}/events")).json()
    assert [row["id"] for row in other_rows] == [other["event"]["id"]]

    async def _ids(params: dict[str, Any]) -> list[str]:
        response = await api_client.get(
            f"{API}/projects/{project['id']}/events", params=params
        )
        assert response.status_code == 200, response.text
        return [row["id"] for row in response.json()]

    assert await _ids({"event_type": "task_started"}) == [older["event"]["id"]]
    assert await _ids({"agent": "codex"}) == [newer["event"]["id"]]
    assert await _ids({"session_id": claude_session["id"]}) == [older["event"]["id"]]
    assert await _ids({"since": "2026-12-28T10:30:00Z"}) == [newer["event"]["id"]]
    assert await _ids({"until": "2026-12-28T10:30:00Z"}) == [older["event"]["id"]]
    assert await _ids({"limit": 1}) == [newer["event"]["id"]]

    for params in (
        {"limit": 0},
        {"limit": 501},
        {"event_type": "bogus"},
        {"since": "not-a-date"},
    ):
        response = await api_client.get(
            f"{API}/projects/{project['id']}/events", params=params
        )
        assert response.status_code == 422, (params, response.text)

    reversed_range = await api_client.get(
        f"{API}/projects/{project['id']}/events",
        params={"since": "2026-12-28T12:00:00Z", "until": "2026-12-28T10:00:00Z"},
    )
    assert reversed_range.status_code == 422
    assert "since" in reversed_range.json()["detail"]

    unknown_agent = await api_client.get(
        f"{API}/projects/{project['id']}/events", params={"agent": "copilot"}
    )
    assert unknown_agent.status_code == 404
    assert (
        await api_client.get(f"{API}/projects/{uuid.uuid4()}/events")
    ).status_code == 404


# --- Memories --------------------------------------------------------------


async def test_memory_crud_and_validation_endpoints(api_client: AsyncClient) -> None:
    project = await _create_project(api_client, "Memories")
    other_project = await _create_project(api_client, "MemoriesOther")

    source_event = (
        await _create_event(api_client, project["id"], agent="codex", event_type="decision_recorded")
    )["event"]
    foreign_event = (
        await _create_event(api_client, other_project["id"], agent="codex")
    )["event"]

    created = await _create_memory(
        api_client,
        project["id"],
        title="  JWT authentication decision  ",
        content=f"Use JWT bearer tokens. api_key={SECRET}",
        memory_type="decision",
        source_event_id=source_event["id"],
    )
    assert created["title"] == "JWT authentication decision"
    assert SECRET not in created["content"]
    assert "[REDACTED]" in created["content"]
    assert created["memory_type"] == "decision"
    assert created["source_agent"] == "codex"
    assert created["source_agent_id"] == source_event["agent_id"]
    assert created["source_event_id"] == source_event["id"]
    memory_id = created["id"]

    fetched = await api_client.get(f"{API}/memories/{memory_id}")
    assert fetched.status_code == 200
    assert fetched.json() == created

    title_updated = await api_client.patch(
        f"{API}/memories/{memory_id}", json={"title": "Updated title"}
    )
    assert title_updated.status_code == 200, title_updated.text
    assert title_updated.json()["title"] == "Updated title"
    assert title_updated.json()["content"] == created["content"]
    assert title_updated.json()["source_agent"] == "codex"

    content_updated = await api_client.patch(
        f"{API}/memories/{memory_id}",
        json={
            "content": "Use RS256 tokens. token=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "memory_type": "architecture",
        },
    )
    assert content_updated.status_code == 200, content_updated.text
    assert content_updated.json()["title"] == "Updated title"
    assert content_updated.json()["memory_type"] == "architecture"
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in content_updated.text
    assert "[REDACTED]" in content_updated.json()["content"]

    # Memory is independent of the agent that created it.
    with_source_agent = await _create_memory(
        api_client, project["id"], title="Explicit agent", content="body", source_agent="claude"
    )
    assert with_source_agent["source_agent"] == "claude"
    assert with_source_agent["source_event_id"] is None

    # Validation errors do not echo submitted secrets.
    bad_type = await api_client.post(
        f"{API}/memories",
        json={
            "project_id": project["id"],
            "title": "Bad type",
            "content": "body",
            "memory_type": f"bogus {SECRET}",
        },
    )
    assert bad_type.status_code == 422
    assert SECRET not in bad_type.text
    assert SET_KEYS <= set(bad_type.json()["detail"][0])

    for bad_body in (
        {"project_id": project["id"], "title": "", "content": "body"},
        {"project_id": project["id"], "title": "title", "content": "   "},
        {"project_id": "not-a-uuid", "title": "title", "content": "body"},
        {"title": "title", "content": "body"},
    ):
        response = await api_client.post(f"{API}/memories", json=bad_body)
        assert response.status_code == 422, (bad_body, response.text)

    empty_patch = await api_client.patch(f"{API}/memories/{memory_id}", json={})
    assert empty_patch.status_code == 422
    assert "At least one" in empty_patch.json()["detail"][0]["msg"]

    blank_patch = await api_client.patch(f"{API}/memories/{memory_id}", json={"title": "  "})
    assert blank_patch.status_code == 422

    invalid_patch_type = await api_client.patch(
        f"{API}/memories/{memory_id}", json={"memory_type": "unsupported"}
    )
    assert invalid_patch_type.status_code == 422

    # Service-level errors.
    assert (
        await api_client.post(
            f"{API}/memories",
            json={"project_id": str(uuid.uuid4()), "title": "t", "content": "c"},
        )
    ).status_code == 404
    assert (
        await api_client.post(
            f"{API}/memories",
            json={
                "project_id": project["id"],
                "title": "t",
                "content": "c",
                "source_agent": "copilot",
            },
        )
    ).status_code == 404
    foreign_source = await api_client.post(
        f"{API}/memories",
        json={
            "project_id": project["id"],
            "title": "t",
            "content": "c",
            "source_event_id": foreign_event["id"],
        },
    )
    assert foreign_source.status_code == 422
    assert "another project" in foreign_source.json()["detail"]
    mismatched_agent = await api_client.post(
        f"{API}/memories",
        json={
            "project_id": project["id"],
            "title": "t",
            "content": "c",
            "source_agent": "claude",
            "source_event_id": source_event["id"],
        },
    )
    assert mismatched_agent.status_code == 422
    assert "does not match" in mismatched_agent.json()["detail"]

    missing = uuid.uuid4()
    assert (await api_client.get(f"{API}/memories/{missing}")).status_code == 404
    assert (
        await api_client.patch(f"{API}/memories/{missing}", json={"title": "x"})
    ).status_code == 404

    deleted = await api_client.delete(f"{API}/memories/{memory_id}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert (await api_client.get(f"{API}/memories/{memory_id}")).status_code == 404
    assert (await api_client.delete(f"{API}/memories/{memory_id}")).status_code == 404


async def test_memory_search_and_context_endpoints(api_client: AsyncClient) -> None:
    project = await _create_project(api_client, "Context")
    other_project = await _create_project(api_client, "ContextOther")

    await _create_session(api_client, project["id"], agent="claude")
    await _create_session(api_client, other_project["id"], agent="codex")

    jwt_memory = await _create_memory(
        api_client,
        project["id"],
        title="JWT authentication middleware",
        content="Use bearer tokens with src/auth.js",
        memory_type="architecture",
        source_agent="claude",
    )
    decision_memory = await _create_memory(
        api_client,
        project["id"],
        title="Database decision",
        content="Use PostgreSQL with pgvector",
        memory_type="decision",
    )
    note_memory = await _create_memory(
        api_client, project["id"], title="Scratch note", content="Remember 100% coverage"
    )
    other_memory = await _create_memory(
        api_client,
        other_project["id"],
        title="JWT authentication middleware",
        content="Other project secret",
    )

    older_event = (
        await _create_event(
            api_client,
            project["id"],
            event_id="evt_ctx_api_1",
            event_type="task_started",
            timestamp="2026-12-28T10:00:00Z",
        )
    )["event"]
    newer_event = (
        await _create_event(
            api_client,
            project["id"],
            event_id="evt_ctx_api_2",
            event_type="task_completed",
            timestamp="2026-12-28T11:00:00Z",
        )
    )["event"]
    await _create_event(
        api_client,
        other_project["id"],
        event_id="evt_ctx_api_other",
        timestamp="2026-12-28T12:00:00Z",
    )

    # --- Search ---
    search = await api_client.get(
        f"{API}/projects/{project['id']}/memories/search", params={"q": "jwt"}
    )
    assert search.status_code == 200
    assert [row["id"] for row in search.json()] == [jwt_memory["id"]]

    multi_term = await api_client.get(
        f"{API}/projects/{project['id']}/memories/search",
        params={"q": "JWT middleware"},
    )
    assert [row["id"] for row in multi_term.json()] == [jwt_memory["id"]]

    by_type = await api_client.get(
        f"{API}/projects/{project['id']}/memories/search",
        params={"q": "use", "memory_type": "decision"},
    )
    assert by_type.status_code == 200
    assert [row["id"] for row in by_type.json()] == [decision_memory["id"]]

    literal_percent = await api_client.get(
        f"{API}/projects/{project['id']}/memories/search", params={"q": "100%"}
    )
    assert [row["id"] for row in literal_percent.json()] == [note_memory["id"]]

    limited = await api_client.get(
        f"{API}/projects/{project['id']}/memories/search",
        params={"q": "use", "limit": 1},
    )
    assert len(limited.json()) == 1

    other_search = await api_client.get(
        f"{API}/projects/{other_project['id']}/memories/search", params={"q": "jwt"}
    )
    assert [row["id"] for row in other_search.json()] == [other_memory["id"]]

    for params in (
        {},
        {"q": "   "},
        {"q": "jwt", "limit": 0},
        {"q": "jwt", "limit": 101},
        {"q": "jwt", "memory_type": "bogus"},
    ):
        response = await api_client.get(
            f"{API}/projects/{project['id']}/memories/search", params=params
        )
        assert response.status_code == 422, (params, response.text)

    assert (
        await api_client.get(
            f"{API}/projects/{uuid.uuid4()}/memories/search", params={"q": "jwt"}
        )
    ).status_code == 404

    # --- Context ---
    context = await api_client.get(f"{API}/projects/{project['id']}/context")
    assert context.status_code == 200, context.text
    body = context.json()
    assert body["project"]["id"] == project["id"]
    assert {row["id"] for row in body["memories"]} == {
        jwt_memory["id"],
        decision_memory["id"],
        note_memory["id"],
    }
    assert [row["id"] for row in body["recent_events"]] == [
        newer_event["id"],
        older_event["id"],
    ]
    assert all(row["project_id"] == project["id"] for row in body["memories"])
    assert all(row["project_id"] == project["id"] for row in body["recent_events"])
    assert body["counts"] == {
        "total_memories": 3,
        "total_events": 2,
        "total_sessions": 1,
    }

    decisions_context = await api_client.get(
        f"{API}/projects/{project['id']}/context", params={"memory_type": "decision"}
    )
    assert decisions_context.status_code == 200
    assert [row["id"] for row in decisions_context.json()["memories"]] == [
        decision_memory["id"]
    ]
    assert decisions_context.json()["counts"]["total_memories"] == 3

    bounded = await api_client.get(
        f"{API}/projects/{project['id']}/context",
        params={"memory_limit": 1, "event_limit": 0},
    )
    assert bounded.status_code == 200
    assert len(bounded.json()["memories"]) == 1
    assert bounded.json()["recent_events"] == []

    other_context = await api_client.get(
        f"{API}/projects/{other_project['id']}/context", params={"event_limit": 0}
    )
    assert other_context.status_code == 200
    assert [row["id"] for row in other_context.json()["memories"]] == [other_memory["id"]]
    assert other_context.json()["counts"]["total_memories"] == 1
    assert other_context.json()["counts"]["total_events"] == 1

    for params in (
        {"memory_limit": 0},
        {"memory_limit": 201},
        {"event_limit": -1},
        {"event_limit": 101},
        {"memory_type": "bogus"},
    ):
        response = await api_client.get(
            f"{API}/projects/{project['id']}/context", params=params
        )
        assert response.status_code == 422, (params, response.text)

    assert (
        await api_client.get(f"{API}/projects/{uuid.uuid4()}/context")
    ).status_code == 404
