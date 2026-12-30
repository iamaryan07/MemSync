"""HTTP API tests for lifecycle transitions, version history and conflicts."""

from __future__ import annotations

import uuid
from typing import Any

from httpx import AsyncClient

from app.core.redaction import REDACTED

API = "/api/v1"
SECRET = "sk-1234567890abcdefghijklmnop"


async def _create_project(client: AsyncClient, name: str) -> dict[str, Any]:
    response = await client.post(
        f"{API}/projects",
        json={
            "name": name,
            "root_path": f"/tmp/lifecycle-api-{uuid.uuid4().hex}",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_memory(
    client: AsyncClient, project_id: str, **overrides: Any
) -> dict[str, Any]:
    payload = {
        "project_id": project_id,
        "title": "Lifecycle memory",
        "content": "Lifecycle memory content",
        "memory_type": "note",
    }
    payload.update(overrides)
    response = await client.post(f"{API}/memories", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def _project_revision(client: AsyncClient, project_id: str) -> int:
    response = await client.get(f"{API}/projects/{project_id}")
    assert response.status_code == 200, response.text
    return int(response.json()["memory_revision"])


async def test_lifecycle_transition_versions_and_optimistic_lock_endpoints(
    api_client: AsyncClient,
) -> None:
    project = await _create_project(api_client, "Lifecycle API")
    project_id = project["id"]
    assert await _project_revision(api_client, project_id) == 0

    memory = await _create_memory(
        api_client,
        project_id,
        title="API lifecycle memory",
        content="Original content",
    )
    memory_id = memory["id"]
    assert memory["status"] == "active"
    assert memory["category"] == "semantic"
    assert memory["version"] == 1
    assert await _project_revision(api_client, project_id) == 1

    versions = await api_client.get(f"{API}/memories/{memory_id}/versions")
    assert versions.status_code == 200, versions.text
    version_rows = versions.json()
    assert len(version_rows) == 1
    assert version_rows[0]["version"] == 1
    assert version_rows[0]["status"] == "active"
    assert version_rows[0]["title"] == "API lifecycle memory"
    assert version_rows[0]["content"] == "Original content"
    assert version_rows[0]["memory_type"] == "note"
    assert version_rows[0]["category"] == "semantic"
    assert version_rows[0]["confidence"] == 1.0
    assert version_rows[0]["importance"] == 0.5
    assert version_rows[0]["extraction_method"] == "explicit"
    assert version_rows[0]["user_confirmed"] is True

    transitions = await api_client.get(f"{API}/memories/{memory_id}/transitions")
    assert transitions.status_code == 200, transitions.text
    transition_rows = transitions.json()
    assert len(transition_rows) == 1
    assert transition_rows[0]["action"] == "create"
    assert transition_rows[0]["from_status"] is None
    assert transition_rows[0]["to_status"] == "active"
    assert transition_rows[0]["actor"] == "explicit"
    assert transition_rows[0]["memory_version"] == 1
    assert transition_rows[0]["memory_title"] == "API lifecycle memory"
    assert transition_rows[0]["metadata"] == {}

    patched = await api_client.patch(
        f"{API}/memories/{memory_id}",
        json={"title": "Updated via expected version", "expected_version": 1},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["title"] == "Updated via expected version"
    assert await _project_revision(api_client, project_id) == 2

    stale_patch = await api_client.patch(
        f"{API}/memories/{memory_id}",
        json={"title": f"Stale {SECRET}", "expected_version": 1},
    )
    assert stale_patch.status_code == 409
    assert "version conflict" in stale_patch.json()["detail"]
    assert SECRET not in stale_patch.text
    fetched = await api_client.get(f"{API}/memories/{memory_id}")
    assert fetched.status_code == 200
    assert fetched.json()["title"] == "Updated via expected version"
    assert fetched.json()["version"] == 2
    assert await _project_revision(api_client, project_id) == 2

    invalid_expected = await api_client.patch(
        f"{API}/memories/{memory_id}",
        json={"title": "Invalid version", "expected_version": 0},
    )
    assert invalid_expected.status_code == 422
    assert SECRET not in invalid_expected.text

    transitioned = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={
            "to_status": "disputed",
            "expected_version": 2,
            "actor": "reviewer",
            "reason": "conflicting evidence",
            "metadata": {"source": "test"},
        },
    )
    assert transitioned.status_code == 201, transitioned.text
    body = transitioned.json()
    assert body["memory"]["id"] == memory_id
    assert body["memory"]["status"] == "disputed"
    assert body["memory"]["version"] == 3
    assert body["transition"]["action"] == "dispute"
    assert body["transition"]["from_status"] == "active"
    assert body["transition"]["to_status"] == "disputed"
    assert body["transition"]["actor"] == "reviewer"
    assert body["transition"]["reason"] == "conflicting evidence"
    assert body["transition"]["memory_version"] == 3
    assert body["transition"]["metadata"] == {"source": "test"}
    assert await _project_revision(api_client, project_id) == 3

    versions = (
        await api_client.get(f"{API}/memories/{memory_id}/versions")
    ).json()
    assert [row["version"] for row in versions] == [1, 2, 3]
    assert [row["status"] for row in versions] == ["active", "active", "disputed"]
    transitions = (
        await api_client.get(f"{API}/memories/{memory_id}/transitions")
    ).json()
    assert [row["action"] for row in transitions] == ["create", "dispute"]
    assert [row["memory_version"] for row in transitions] == [1, 3]

    stale_transition = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={
            "to_status": "active",
            "expected_version": 2,
            "reason": f"stale {SECRET}",
        },
    )
    assert stale_transition.status_code == 409
    assert "version conflict" in stale_transition.json()["detail"]
    assert SECRET not in stale_transition.text
    fetched = await api_client.get(f"{API}/memories/{memory_id}")
    assert fetched.json()["status"] == "disputed"
    assert fetched.json()["version"] == 3

    invalid_transition = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={"to_status": "candidate", "expected_version": 3},
    )
    assert invalid_transition.status_code == 409
    assert "Invalid memory lifecycle transition" in invalid_transition.json()["detail"]

    invalid_status = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={"to_status": "archived", "expected_version": 3},
    )
    assert invalid_status.status_code == 422
    assert SECRET not in invalid_status.text

    replacement = await _create_memory(
        api_client,
        project_id,
        title="Replacement memory",
        content="Replacement content",
    )
    superseded = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={
            "to_status": "superseded",
            "expected_version": 3,
            "actor": "reviewer",
            "metadata": {"note": "newer information"},
            "replacement_memory_id": replacement["id"],
        },
    )
    assert superseded.status_code == 201, superseded.text
    superseded_body = superseded.json()
    assert superseded_body["memory"]["status"] == "superseded"
    assert superseded_body["memory"]["version"] == 4
    assert superseded_body["transition"]["action"] == "supersede"
    assert superseded_body["transition"]["metadata"]["note"] == "newer information"
    assert (
        superseded_body["transition"]["metadata"]["replacement_memory_id"]
        == replacement["id"]
    )
    assert await _project_revision(api_client, project_id) == 5

    terminal = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={"to_status": "expired", "expected_version": 4},
    )
    assert terminal.status_code == 409
    assert await _project_revision(api_client, project_id) == 5

    missing = uuid.uuid4()
    assert (
        await api_client.get(f"{API}/memories/{missing}/transitions")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/memories/{missing}/versions")
    ).status_code == 404
    assert (
        await api_client.post(
            f"{API}/memories/{missing}/transitions",
            json={"to_status": "active"},
        )
    ).status_code == 404

    deleted = await api_client.delete(f"{API}/memories/{memory_id}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert (await api_client.get(f"{API}/memories/{memory_id}")).status_code == 404
    assert await _project_revision(api_client, project_id) == 6


async def test_transition_api_redaction_and_paths(api_client: AsyncClient) -> None:
    schema = (await api_client.get("/openapi.json")).json()
    assert f"{API}/memories/{{memory_id}}/transitions" in schema["paths"]
    assert f"{API}/memories/{{memory_id}}/versions" in schema["paths"]

    project = await _create_project(api_client, "Lifecycle Redaction")
    project_id = project["id"]
    memory = await _create_memory(
        api_client, project_id, title="Redaction memory", content="Safe content"
    )
    memory_id = memory["id"]

    response = await api_client.post(
        f"{API}/memories/{memory_id}/transitions",
        json={
            "to_status": "disputed",
            "expected_version": 1,
            "actor": f"reviewer token={SECRET}",
            "reason": f"conflict token={SECRET}",
            "metadata": {
                "token": SECRET,
                "nested": {
                    "note": f"api_key={SECRET}",
                    "items": [SECRET, "safe"],
                },
                "visible": "kept",
            },
        },
    )
    assert response.status_code == 201, response.text
    assert SECRET not in response.text
    body = response.json()
    transition = body["transition"]
    assert REDACTED in transition["actor"]
    assert REDACTED in transition["reason"]
    assert transition["metadata"]["token"] == REDACTED
    assert REDACTED in transition["metadata"]["nested"]["note"]
    assert transition["metadata"]["nested"]["items"][0] == REDACTED
    assert transition["metadata"]["nested"]["items"][1] == "safe"
    assert transition["metadata"]["visible"] == "kept"
    assert SECRET not in transition["actor"]
    assert SECRET not in transition["reason"]
    assert SECRET not in str(transition["metadata"])

    history = await api_client.get(f"{API}/memories/{memory_id}/transitions")
    assert history.status_code == 200
    assert SECRET not in history.text
    versions = await api_client.get(f"{API}/memories/{memory_id}/versions")
    assert versions.status_code == 200
    assert SECRET not in versions.text
    assert versions.json()[-1]["status"] == "disputed"

    # Invalid replacement targets map to clear 404/422 responses and leave the
    # original memory untouched.
    other_project = await _create_project(api_client, "Lifecycle Redaction Other")
    other_memory = await _create_memory(
        api_client, other_project["id"], title="Foreign", content="Foreign content"
    )
    cross_project = await api_client.post(
        f"{API}/memories/{other_memory['id']}/transitions",
        json={
            "to_status": "superseded",
            "expected_version": 1,
            "replacement_memory_id": memory_id,
        },
    )
    assert cross_project.status_code == 422
    assert "another project" in cross_project.json()["detail"]
    missing_replacement = await api_client.post(
        f"{API}/memories/{other_memory['id']}/transitions",
        json={
            "to_status": "superseded",
            "expected_version": 1,
            "replacement_memory_id": str(uuid.uuid4()),
        },
    )
    assert missing_replacement.status_code == 404
    stored = await api_client.get(f"{API}/memories/{other_memory['id']}")
    assert stored.json()["status"] == "active"
    assert stored.json()["version"] == 1
