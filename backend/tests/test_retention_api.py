"""HTTP API tests for expiration, soft deletion, retention and admin purge."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from httpx import AsyncClient

from app.core.redaction import REDACTED

API = "/api/v1"
SECRET = "sk-1234567890abcdefghijklmnop"
OTHER_SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


async def _create_project(client: AsyncClient, name: str) -> dict[str, Any]:
    response = await client.post(
        f"{API}/projects",
        json={
            "name": name,
            "root_path": f"/tmp/retention-api-{uuid.uuid4().hex}",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_memory(
    client: AsyncClient, project_id: str, **overrides: Any
) -> dict[str, Any]:
    payload = {
        "project_id": project_id,
        "title": "Retention memory",
        "content": "Retention memory content",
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


async def test_delete_compatibility_soft_deletion_retention_and_purge_endpoints(
    api_client: AsyncClient,
) -> None:
    project = await _create_project(api_client, "Retention API")
    project_id = project["id"]
    other_project = await _create_project(api_client, "Retention API Other")

    target = await _create_memory(
        api_client,
        project_id,
        title="Retention target memory",
        content="Searchable soft deletion content",
    )
    sibling = await _create_memory(
        api_client,
        project_id,
        title="Visible sibling memory",
        content="Remains available",
    )
    target_id = target["id"]
    sibling_id = sibling["id"]

    patched = await api_client.patch(
        f"{API}/memories/{target_id}",
        json={"title": "Retention target memory v2"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert await _project_revision(api_client, project_id) == 3

    # Existing DELETE contract: empty 204 response and 404 on a second delete.
    deleted = await api_client.request(
        "DELETE",
        f"{API}/memories/{target_id}",
        json={
            "actor": f"user token={SECRET}",
            "reason": f"cleanup requested {OTHER_SECRET}",
            "retention_days": 0,
        },
    )
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""
    assert SECRET not in deleted.text
    assert OTHER_SECRET not in deleted.text
    assert await _project_revision(api_client, project_id) == 4
    assert (
        await api_client.delete(f"{API}/memories/{target_id}")
    ).status_code == 404

    # Ordinary reads, updates, search, context and history exclude deleted data.
    assert (await api_client.get(f"{API}/memories/{target_id}")).status_code == 404
    assert (
        await api_client.patch(
            f"{API}/memories/{target_id}", json={"title": "Should fail"}
        )
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/memories/{target_id}/versions")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/memories/{target_id}/transitions")
    ).status_code == 404

    search = await api_client.get(
        f"{API}/projects/{project_id}/memories/search",
        params={"q": "Searchable soft deletion"},
    )
    assert search.status_code == 200, search.text
    assert search.json() == []
    active_search = await api_client.get(
        f"{API}/projects/{project_id}/memories/search",
        params={"q": "Retention", "status": "active"},
    )
    assert active_search.status_code == 200
    assert active_search.json() == []

    context = await api_client.get(f"{API}/projects/{project_id}/context")
    assert context.status_code == 200, context.text
    context_body = context.json()
    assert [memory["id"] for memory in context_body["memories"]] == [sibling_id]
    assert context_body["counts"]["total_memories"] == 1

    # Administrative inspection exposes retained rows and metadata only there.
    inspected = await api_client.get(f"{API}/admin/memories/{target_id}")
    assert inspected.status_code == 200, inspected.text
    retained = inspected.json()
    assert retained["id"] == target_id
    assert retained["status"] == "active"
    assert retained["version"] == 2
    assert retained["deleted_at"] is not None
    assert retained["deleted_by"] is not None
    assert REDACTED in retained["deleted_by"]
    assert retained["deletion_reason"] is not None
    assert REDACTED in retained["deletion_reason"]
    assert retained["purge_after"] == retained["deleted_at"]
    assert retained["purge_eligible"] is True
    assert SECRET not in retained["deleted_by"]
    assert OTHER_SECRET not in retained["deletion_reason"]

    admin_versions = await api_client.get(
        f"{API}/admin/memories/{target_id}/versions"
    )
    assert admin_versions.status_code == 200
    assert [row["version"] for row in admin_versions.json()] == [1, 2]
    admin_transitions = await api_client.get(
        f"{API}/admin/memories/{target_id}/transitions"
    )
    assert admin_transitions.status_code == 200
    assert [row["action"] for row in admin_transitions.json()] == [
        "create",
        "delete",
    ]
    delete_audit = admin_transitions.json()[-1]
    assert delete_audit["from_status"] == "active"
    assert delete_audit["to_status"] == "active"
    assert delete_audit["memory_version"] == 2
    assert delete_audit["metadata"]["operation"] == "user_deletion"
    assert delete_audit["metadata"]["retention_days"] == 0
    assert REDACTED in delete_audit["actor"]
    assert REDACTED in delete_audit["reason"]
    assert SECRET not in str(delete_audit)
    assert OTHER_SECRET not in str(delete_audit)

    listed = await api_client.get(
        f"{API}/admin/projects/{project_id}/deleted-memories"
    )
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()] == [target_id]
    eligible_listed = await api_client.get(
        f"{API}/admin/projects/{project_id}/deleted-memories",
        params={"eligible_only": "true"},
    )
    assert eligible_listed.status_code == 200
    assert [row["id"] for row in eligible_listed.json()] == [target_id]
    foreign_listing = await api_client.get(
        f"{API}/admin/projects/{other_project['id']}/deleted-memories"
    )
    assert foreign_listing.status_code == 200
    assert foreign_listing.json() == []

    # Purging is an explicit administrative action with a distinct audit record.
    purge_response = await api_client.post(
        f"{API}/admin/memories/{target_id}/purge",
        json={
            "actor": f"admin token={SECRET}",
            "reason": f"retention elapsed {OTHER_SECRET}",
        },
    )
    assert purge_response.status_code == 200, purge_response.text
    purge_body = purge_response.json()
    assert purge_body["memory_id"] == target_id
    assert purge_body["purged"] is True
    purge_audit = purge_body["audit"]
    assert purge_audit["action"] == "purge"
    assert purge_audit["memory_id"] is None
    assert purge_audit["project_id"] == project_id
    assert purge_audit["from_status"] == "active"
    assert purge_audit["to_status"] is None
    assert purge_audit["memory_version"] == 2
    assert purge_audit["memory_title"] == "Retention target memory v2"
    assert purge_audit["metadata"]["operation"] == "administrative_purge"
    assert REDACTED in purge_audit["actor"]
    assert REDACTED in purge_audit["reason"]
    assert SECRET not in str(purge_audit)
    assert OTHER_SECRET not in str(purge_audit)
    assert await _project_revision(api_client, project_id) == 5

    assert (
        await api_client.get(f"{API}/admin/memories/{target_id}")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/admin/memories/{target_id}/versions")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/admin/memories/{target_id}/transitions")
    ).status_code == 404
    assert (
        await api_client.post(f"{API}/admin/memories/{target_id}/purge")
    ).status_code == 404
    assert (
        await api_client.get(
            f"{API}/admin/projects/{project_id}/deleted-memories"
        )
    ).json() == []

    # Project audit retains delete and purge provenance after permanent removal.
    audit = await api_client.get(f"{API}/admin/projects/{project_id}/audit")
    assert audit.status_code == 200, audit.text
    rows = audit.json()
    delete_rows = [row for row in rows if row["action"] == "delete"]
    purge_rows = [row for row in rows if row["action"] == "purge"]
    assert len(delete_rows) == 1
    assert len(purge_rows) == 1
    assert delete_rows[0]["memory_id"] is None
    assert delete_rows[0]["memory_title"] == "Retention target memory v2"
    assert delete_rows[0]["metadata"]["operation"] == "user_deletion"
    assert purge_rows[0]["memory_id"] is None
    assert purge_rows[0]["memory_version"] == 2
    assert purge_rows[0]["metadata"]["operation"] == "administrative_purge"
    filtered = await api_client.get(
        f"{API}/admin/projects/{project_id}/audit",
        params=[("action", "delete"), ("action", "purge")],
    )
    assert filtered.status_code == 200
    assert sorted(row["action"] for row in filtered.json()) == ["delete", "purge"]

    # Query-parameter deletion metadata is supported too and defaults to the
    # configured retention window without leaking supplied secrets.
    query_target = await _create_memory(
        api_client,
        project_id,
        title="Query deleted memory",
        content="Deleted via query parameters",
    )
    query_delete = await api_client.request(
        "DELETE",
        f"{API}/memories/{query_target['id']}",
        params={
            "actor": f"cli token={SECRET}",
            "reason": f"remove {OTHER_SECRET}",
        },
    )
    assert query_delete.status_code == 204
    query_inspected = await api_client.get(
        f"{API}/admin/memories/{query_target['id']}"
    )
    assert query_inspected.status_code == 200, query_inspected.text
    query_retained = query_inspected.json()
    assert REDACTED in query_retained["deleted_by"]
    assert REDACTED in query_retained["deletion_reason"]
    deleted_at = datetime.fromisoformat(query_retained["deleted_at"])
    purge_after = datetime.fromisoformat(query_retained["purge_after"])
    assert purge_after - deleted_at == timedelta(days=30)
    assert query_retained["purge_eligible"] is False
    assert SECRET not in query_inspected.text
    assert OTHER_SECRET not in query_inspected.text


async def test_expiration_status_retrieval_and_distinct_operation_audit(
    api_client: AsyncClient,
) -> None:
    project = await _create_project(api_client, "Expiration API")
    project_id = project["id"]

    ephemeral_task = await _create_memory(
        api_client,
        project_id,
        title="Ephemeral working task",
        content="Temporary task details",
        memory_type="task",
    )
    durable_decision = await _create_memory(
        api_client,
        project_id,
        title="Durable architecture decision",
        content="Use PostgreSQL as source of truth",
        memory_type="decision",
    )
    replacement = await _create_memory(
        api_client,
        project_id,
        title="Replacement architecture decision",
        content="Use PostgreSQL 17",
        memory_type="decision",
    )
    deleted_task = await _create_memory(
        api_client,
        project_id,
        title="Deleted working task",
        content="Soft-deleted before expiration",
        memory_type="task",
    )
    assert ephemeral_task["category"] == "working"
    assert durable_decision["category"] == "semantic"
    task_id = ephemeral_task["id"]
    decision_id = durable_decision["id"]
    replacement_id = replacement["id"]
    deleted_task_id = deleted_task["id"]

    # User deletion excludes the memory from later expiration policies.
    delete_response = await api_client.request(
        "DELETE",
        f"{API}/memories/{deleted_task_id}",
        json={"retention_days": 30},
    )
    assert delete_response.status_code == 204
    revision_before_expire = await _project_revision(api_client, project_id)

    future = (datetime.now(timezone.utc) + timedelta(days=3650)).isoformat()
    dry_run = await api_client.post(
        f"{API}/admin/projects/{project_id}/expire",
        json={"now": future, "dry_run": True},
    )
    assert dry_run.status_code == 200, dry_run.text
    dry_body = dry_run.json()
    assert dry_body["dry_run"] is True
    assert dry_body["expired_memory_ids"] == [task_id]
    assert dry_body["expired_count"] == 1
    assert await _project_revision(api_client, project_id) == revision_before_expire
    unchanged = await api_client.get(f"{API}/memories/{task_id}")
    assert unchanged.status_code == 200
    assert unchanged.json()["status"] == "active"

    expired = await api_client.post(
        f"{API}/admin/projects/{project_id}/expire",
        json={
            "now": future,
            "actor": "policy token=" + SECRET,
            "reason": "window elapsed " + OTHER_SECRET,
        },
    )
    assert expired.status_code == 200, expired.text
    expired_body = expired.json()
    assert expired_body["dry_run"] is False
    assert expired_body["expired_memory_ids"] == [task_id]
    assert expired_body["expired_count"] == 1
    assert await _project_revision(api_client, project_id) == revision_before_expire + 1

    stored_task = await api_client.get(f"{API}/memories/{task_id}")
    assert stored_task.status_code == 200, stored_task.text
    task_body = stored_task.json()
    assert task_body["status"] == "expired"
    assert task_body["version"] == 2
    assert task_body["deleted_at"] is None
    assert task_body["deleted_by"] is None
    assert task_body["deletion_reason"] is None
    assert task_body["purge_after"] is None

    task_versions = await api_client.get(f"{API}/memories/{task_id}/versions")
    assert task_versions.status_code == 200
    assert [row["status"] for row in task_versions.json()] == ["active", "expired"]
    task_transitions = await api_client.get(
        f"{API}/memories/{task_id}/transitions"
    )
    assert task_transitions.status_code == 200
    expire_audit = task_transitions.json()[-1]
    assert expire_audit["action"] == "expire"
    assert expire_audit["from_status"] == "active"
    assert expire_audit["to_status"] == "expired"
    assert expire_audit["metadata"]["operation"] == "expiration"
    assert expire_audit["metadata"]["category"] == "working"
    assert expire_audit["metadata"]["memory_type"] == "task"
    assert REDACTED in expire_audit["actor"]
    assert REDACTED in expire_audit["reason"]
    assert SECRET not in str(expire_audit)
    assert OTHER_SECRET not in str(expire_audit)

    # Active-by-default search/context hide expired and deleted rows; explicit
    # specialized status retrieval returns expired rows but never deleted ones.
    ordinary_search = await api_client.get(
        f"{API}/projects/{project_id}/memories/search",
        params={"q": "Ephemeral"},
    )
    assert ordinary_search.status_code == 200
    assert ordinary_search.json() == []
    expired_search = await api_client.get(
        f"{API}/projects/{project_id}/memories/search",
        params={"q": "task", "status": "expired"},
    )
    assert expired_search.status_code == 200
    assert [row["id"] for row in expired_search.json()] == [task_id]
    deleted_search = await api_client.get(
        f"{API}/projects/{project_id}/memories/search",
        params={"q": "Deleted working task", "status": "expired"},
    )
    assert deleted_search.status_code == 200
    assert deleted_search.json() == []

    ordinary_context = await api_client.get(f"{API}/projects/{project_id}/context")
    assert ordinary_context.status_code == 200
    ordinary_ids = {
        memory["id"] for memory in ordinary_context.json()["memories"]
    }
    assert task_id not in ordinary_ids
    assert deleted_task_id not in ordinary_ids
    assert decision_id in ordinary_ids
    assert replacement_id in ordinary_ids
    assert ordinary_context.json()["counts"]["total_memories"] == 2
    expired_context = await api_client.get(
        f"{API}/projects/{project_id}/context",
        params={"status": "expired"},
    )
    assert expired_context.status_code == 200
    assert [memory["id"] for memory in expired_context.json()["memories"]] == [
        task_id
    ]
    assert expired_context.json()["counts"]["total_memories"] == 1

    # A rerun does not re-expire terminal memories or alter revisions.
    rerun = await api_client.post(
        f"{API}/admin/projects/{project_id}/expire",
        json={"now": future},
    )
    assert rerun.status_code == 200
    assert rerun.json()["expired_count"] == 0
    assert (
        await _project_revision(api_client, project_id)
        == revision_before_expire + 1
    )
    retained_task = await api_client.get(
        f"{API}/admin/memories/{deleted_task_id}"
    )
    assert retained_task.status_code == 200
    assert retained_task.json()["deleted_at"] is not None
    assert retained_task.json()["purge_after"] is not None
    assert retained_task.json()["status"] == "active"

    # Supersede and purge complete the four distinct audited operations.
    superseded = await api_client.post(
        f"{API}/memories/{decision_id}/transitions",
        json={
            "to_status": "superseded",
            "expected_version": 1,
            "actor": "reviewer",
            "reason": "newer decision",
            "replacement_memory_id": replacement_id,
        },
    )
    assert superseded.status_code == 201, superseded.text
    assert superseded.json()["transition"]["action"] == "supersede"

    eligible_deleted_task = await _create_memory(
        api_client,
        project_id,
        title="Purgeable deleted memory",
        content="Delete and purge",
    )
    purge_target_id = eligible_deleted_task["id"]
    deleted = await api_client.request(
        "DELETE",
        f"{API}/memories/{purge_target_id}",
        json={"retention_days": 0, "reason": "disposable"},
    )
    assert deleted.status_code == 204
    purge = await api_client.post(
        f"{API}/admin/memories/{purge_target_id}/purge",
        json={"reason": "retention elapsed"},
    )
    assert purge.status_code == 200, purge.text
    assert purge.json()["audit"]["action"] == "purge"

    audit = await api_client.get(f"{API}/admin/projects/{project_id}/audit")
    assert audit.status_code == 200, audit.text
    rows = audit.json()
    by_action = {
        action: [row for row in rows if row["action"] == action]
        for action in ("expire", "supersede", "delete", "purge")
    }
    assert len(by_action["expire"]) == 1
    assert len(by_action["supersede"]) == 1
    assert len(by_action["delete"]) == 2
    assert len(by_action["purge"]) == 1
    assert by_action["expire"][0]["metadata"]["operation"] == "expiration"
    assert by_action["supersede"][0]["to_status"] == "superseded"
    assert by_action["supersede"][0]["metadata"]["replacement_memory_id"] == (
        replacement_id
    )
    for delete_row in by_action["delete"]:
        assert delete_row["metadata"]["operation"] == "user_deletion"
        assert delete_row["from_status"] == "active"
        assert delete_row["to_status"] == "active"
    assert sorted(row["memory_title"] for row in by_action["delete"]) == [
        "Deleted working task",
        "Purgeable deleted memory",
    ]
    assert by_action["purge"][0]["metadata"]["operation"] == "administrative_purge"
    assert by_action["purge"][0]["to_status"] is None
    supersede_filter = await api_client.get(
        f"{API}/admin/projects/{project_id}/audit",
        params={"action": "supersede"},
    )
    assert [row["action"] for row in supersede_filter.json()] == ["supersede"]


async def test_admin_endpoints_validation_conflicts_and_project_isolation(
    api_client: AsyncClient,
) -> None:
    project = await _create_project(api_client, "Retention Guardrails")
    other_project = await _create_project(api_client, "Retention Guardrails Other")
    project_id = project["id"]
    memory = await _create_memory(
        api_client,
        project_id,
        title="Protected active memory",
        content="Must not be purged while active",
    )
    memory_id = memory["id"]
    revision_before = await _project_revision(api_client, project_id)

    inspect_active = await api_client.get(f"{API}/admin/memories/{memory_id}")
    assert inspect_active.status_code == 200
    assert inspect_active.json()["deleted_at"] is None
    assert inspect_active.json()["purge_eligible"] is False

    # Active memories can never be administratively purged.
    active_purge = await api_client.post(
        f"{API}/admin/memories/{memory_id}/purge",
        json={"reason": f"attempt {SECRET}"},
    )
    assert active_purge.status_code == 409
    assert "not user-deleted" in active_purge.json()["detail"]
    assert SECRET not in active_purge.text
    assert await _project_revision(api_client, project_id) == revision_before
    assert (await api_client.get(f"{API}/memories/{memory_id}")).status_code == 200

    # Fresh soft-deleted records require the configured retention window.
    premature_target = await _create_memory(
        api_client,
        project_id,
        title="Premature purge target",
        content="Still within retention",
    )
    premature_id = premature_target["id"]
    deleted = await api_client.request(
        "DELETE",
        f"{API}/memories/{premature_id}",
        json={"retention_days": 5},
    )
    assert deleted.status_code == 204
    revision_after_delete = await _project_revision(api_client, project_id)
    premature_purge = await api_client.post(
        f"{API}/admin/memories/{premature_id}/purge"
    )
    assert premature_purge.status_code == 409
    assert "not purge-eligible yet" in premature_purge.json()["detail"]
    assert await _project_revision(api_client, project_id) == revision_after_delete
    assert (
        await api_client.get(f"{API}/admin/memories/{premature_id}")
    ).status_code == 200
    eligible_only = await api_client.get(
        f"{API}/admin/projects/{project_id}/deleted-memories",
        params={"eligible_only": "true"},
    )
    assert eligible_only.status_code == 200
    assert eligible_only.json() == []

    # Another project's deleted records are not visible in this project's
    # administrative listing; project-scoped sweeps do not cross projects.
    foreign_memory = await _create_memory(
        api_client,
        other_project["id"],
        title="Foreign deleted memory",
        content="Other project only",
    )
    foreign_id = foreign_memory["id"]
    assert (
        await api_client.request(
            "DELETE", f"{API}/memories/{foreign_id}", json={"retention_days": 0}
        )
    ).status_code == 204
    listing = await api_client.get(
        f"{API}/admin/projects/{project_id}/deleted-memories"
    )
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [premature_id]
    sweep = await api_client.post(
        f"{API}/admin/projects/{project_id}/purge"
    )
    assert sweep.status_code == 200
    assert sweep.json()["purged_count"] == 0
    assert sweep.json()["purged_memory_ids"] == []
    assert (
        await api_client.get(f"{API}/admin/memories/{foreign_id}")
    ).status_code == 200

    # Missing entities and invalid inputs map to clear 404/409/422 responses.
    missing = uuid.uuid4()
    assert (
        await api_client.get(f"{API}/admin/memories/{missing}")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/admin/memories/{missing}/versions")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/admin/memories/{missing}/transitions")
    ).status_code == 404
    assert (
        await api_client.post(f"{API}/admin/memories/{missing}/purge")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/admin/projects/{missing}/deleted-memories")
    ).status_code == 404
    assert (
        await api_client.post(f"{API}/admin/projects/{missing}/purge")
    ).status_code == 404
    assert (
        await api_client.post(f"{API}/admin/projects/{missing}/expire")
    ).status_code == 404
    assert (
        await api_client.get(f"{API}/admin/projects/{missing}/audit")
    ).status_code == 404

    negative_retention = await api_client.request(
        "DELETE",
        f"{API}/memories/{memory_id}",
        json={"retention_days": -1, "reason": f"bad {SECRET}"},
    )
    assert negative_retention.status_code == 422
    assert SECRET not in negative_retention.text
    blank_actor = await api_client.request(
        "DELETE",
        f"{API}/memories/{memory_id}",
        json={"actor": "   ", "reason": f"bad {SECRET}"},
    )
    assert blank_actor.status_code == 422
    assert SECRET not in blank_actor.text
    # The failed validation attempts did not delete the active memory.
    assert (await api_client.get(f"{API}/memories/{memory_id}")).status_code == 200

    invalid_purge = await api_client.post(
        f"{API}/admin/memories/{premature_id}/purge",
        json={"actor": "x" * 101, "reason": f"bad {SECRET}"},
    )
    assert invalid_purge.status_code == 422
    assert SECRET not in invalid_purge.text
    invalid_expire = await api_client.post(
        f"{API}/admin/projects/{project_id}/expire",
        json={"now": "not-a-datetime", "limit": 0, "reason": f"bad {SECRET}"},
    )
    assert invalid_expire.status_code == 422
    assert SECRET not in invalid_expire.text
    invalid_limit = await api_client.post(
        f"{API}/admin/projects/{project_id}/expire",
        json={"limit": 0},
    )
    assert invalid_limit.status_code == 422
    invalid_list_limit = await api_client.get(
        f"{API}/admin/projects/{project_id}/deleted-memories",
        params={"limit": 0},
    )
    assert invalid_list_limit.status_code == 422
    invalid_audit_filter = await api_client.get(
        f"{API}/admin/projects/{project_id}/audit",
        params={"action": ""},
    )
    assert invalid_audit_filter.status_code == 422

    # Search/context status validation and compatibility.
    assert (
        await api_client.get(
            f"{API}/projects/{project_id}/memories/search",
            params={"q": "memory", "status": "bogus"},
        )
    ).status_code == 422
    assert (
        await api_client.get(
            f"{API}/projects/{project_id}/context",
            params={"status": "bogus"},
        )
    ).status_code == 422
