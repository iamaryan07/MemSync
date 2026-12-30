"""Lifecycle service, versioning, optimistic locking and transaction tests."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.redaction import REDACTED
from app.database.models import (
    Memory,
    MemoryLifecycleTransition,
    MemoryRelation,
    MemoryVersion,
    Project,
)
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import (
    MemoryCreate,
    MemoryStatus,
    MemoryType,
    MemoryUpdate,
)
from app.schemas.project import ProjectCreate
from app.schemas.session import SessionCreate
from app.services import (
    event_service,
    lifecycle_service,
    memory_service,
    project_service,
    session_service,
)

SECRET = "sk-1234567890abcdefghijklmnop"
OTHER_SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


async def _create_project(session: AsyncSession, name: str) -> Project:
    return await project_service.create_project(
        session,
        ProjectCreate(
            name=name,
            root_path=f"/tmp/lifecycle-{name.lower()}-{uuid.uuid4().hex}",
        ),
    )


async def _create_memory_for_project(
    session: AsyncSession, project_id: uuid.UUID, **overrides
) -> Memory:
    values = {
        "project_id": project_id,
        "title": "Memory title",
        "content": "Memory content",
        "memory_type": MemoryType.NOTE,
    }
    values.update(overrides)
    return await memory_service.create_memory(session, MemoryCreate(**values))


async def _create_memory(
    session: AsyncSession, project: Project, **overrides
) -> Memory:
    return await _create_memory_for_project(session, project.id, **overrides)


async def _create_candidate_memory(
    session: AsyncSession,
    project: Project,
    *,
    title: str = "Candidate title",
    content: str = "Candidate content",
    reason: str | None = None,
    metadata: dict | None = None,
    source_agent_id: uuid.UUID | None = None,
    source_event_id: uuid.UUID | None = None,
    source_session_id: uuid.UUID | None = None,
) -> Memory:
    memory = Memory(
        project_id=project.id,
        title=title,
        content=content,
        memory_type="note",
        category="semantic",
        status=MemoryStatus.CANDIDATE.value,
        confidence=0.75,
        importance=0.4,
        extraction_method="deterministic",
        user_confirmed=False,
        source_agent_id=source_agent_id,
        source_event_id=source_event_id,
        source_session_id=source_session_id,
        version=1,
    )
    await lifecycle_service.initialize_memory(
        session,
        memory,
        actor="extractor",
        reason=reason,
        metadata=metadata,
    )
    await session.commit()
    return await memory_service.get_memory(session, memory.id)


async def _versions(
    session: AsyncSession, memory_id: uuid.UUID
) -> list[MemoryVersion]:
    result = await session.execute(
        select(MemoryVersion)
        .where(MemoryVersion.memory_id == memory_id)
        .order_by(MemoryVersion.version)
    )
    return list(result.scalars().all())


async def _transitions(
    session: AsyncSession, memory_id: uuid.UUID
) -> list[MemoryLifecycleTransition]:
    result = await session.execute(
        select(MemoryLifecycleTransition)
        .where(MemoryLifecycleTransition.memory_id == memory_id)
        .order_by(
            MemoryLifecycleTransition.created_at,
            MemoryLifecycleTransition.memory_version,
            MemoryLifecycleTransition.id,
        )
    )
    return list(result.scalars().all())


async def _revision(session: AsyncSession, project_id: uuid.UUID) -> int:
    value = await session.scalar(
        select(Project.memory_revision).where(Project.id == project_id)
    )
    assert value is not None
    return int(value)


def test_allowed_transition_matrix_and_validation() -> None:
    assert lifecycle_service.allowed_transitions("candidate") == (
        MemoryStatus.ACTIVE,
        MemoryStatus.DISPUTED,
        MemoryStatus.EXPIRED,
        MemoryStatus.SUPERSEDED,
    )
    assert lifecycle_service.allowed_transitions("active") == (
        MemoryStatus.DISPUTED,
        MemoryStatus.EXPIRED,
        MemoryStatus.SUPERSEDED,
    )
    assert lifecycle_service.allowed_transitions("disputed") == (
        MemoryStatus.ACTIVE,
        MemoryStatus.EXPIRED,
        MemoryStatus.SUPERSEDED,
    )
    assert lifecycle_service.allowed_transitions("superseded") == ()
    assert lifecycle_service.allowed_transitions("expired") == ()

    lifecycle_service.validate_transition("candidate", "active")
    lifecycle_service.validate_transition("disputed", "active")
    with pytest.raises(ConflictError, match="Invalid memory lifecycle transition"):
        lifecycle_service.validate_transition("expired", "active")
    with pytest.raises(InvalidDataError, match="Unknown memory status"):
        lifecycle_service.coerce_status("archived")
    with pytest.raises(InvalidDataError, match="expected_version"):
        lifecycle_service.normalize_expected_version(0)
    with pytest.raises(InvalidDataError, match="expected_version"):
        lifecycle_service.normalize_expected_version(True)


async def test_valid_lifecycle_transitions_versions_and_terminal_states(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "LifecycleMatrix")
    project_id = project.id
    assert await _revision(db_session, project_id) == 0

    candidate = await _create_candidate_memory(db_session, project)
    candidate_id = candidate.id
    assert candidate.status == "candidate"
    assert candidate.version == 1
    assert await _revision(db_session, project_id) == 1
    initial_transitions = await lifecycle_service.list_transitions(
        db_session, candidate.id
    )
    assert len(initial_transitions) == 1
    assert initial_transitions[0].action == "create"
    assert initial_transitions[0].from_status is None
    assert initial_transitions[0].to_status == "candidate"
    assert initial_transitions[0].actor == "extractor"
    assert initial_transitions[0].memory_version == 1

    active = await lifecycle_service.transition_memory(
        db_session,
        candidate_id,
        MemoryStatus.ACTIVE,
        actor="reviewer",
        reason="verified against source",
        expected_version=1,
    )
    assert active.status == "active"
    assert active.version == 2
    assert await _revision(db_session, project_id) == 2

    disputed = await lifecycle_service.transition_memory(
        db_session,
        candidate_id,
        "disputed",
        actor="reviewer",
        reason="conflicting evidence",
        expected_version=2,
    )
    assert disputed.status == "disputed"
    assert disputed.version == 3

    reactivated = await lifecycle_service.transition_memory(
        db_session,
        candidate_id,
        "active",
        actor="reviewer",
        reason="conflict resolved",
        expected_version=3,
    )
    assert reactivated.status == "active"
    assert reactivated.version == 4
    assert await _revision(db_session, project_id) == 4

    versions = await _versions(db_session, candidate_id)
    assert [item.version for item in versions] == [1, 2, 3, 4]
    assert [item.status for item in versions] == [
        "candidate",
        "active",
        "disputed",
        "active",
    ]
    transitions = await lifecycle_service.list_transitions(db_session, candidate_id)
    assert [item.action for item in transitions] == [
        "create",
        "activate",
        "dispute",
        "activate",
    ]
    assert [item.from_status for item in transitions] == [
        None,
        "candidate",
        "active",
        "disputed",
    ]
    assert [item.to_status for item in transitions] == [
        "candidate",
        "active",
        "disputed",
        "active",
    ]
    assert [item.memory_version for item in transitions] == [1, 2, 3, 4]

    old = await _create_memory_for_project(
        db_session, project_id, title="Old decision", content="Use MySQL"
    )
    old_id = old.id
    replacement = await _create_memory_for_project(
        db_session, project_id, title="New decision", content="Use PostgreSQL"
    )
    replacement_id = replacement.id
    revision_before_supersede = await _revision(db_session, project_id)
    superseded = await lifecycle_service.transition_memory(
        db_session,
        old_id,
        "superseded",
        actor="user",
        reason="replaced by newer decision",
        expected_version=1,
        metadata={"replacement_note": "verified migration"},
        replacement_memory_id=replacement.id,
    )
    assert superseded.status == "superseded"
    assert superseded.version == 2
    assert await _revision(db_session, project_id) == revision_before_supersede + 1
    relation = await db_session.scalar(
        select(MemoryRelation).where(
            MemoryRelation.from_memory_id == old_id,
            MemoryRelation.to_memory_id == replacement_id,
            MemoryRelation.relation_type
            == lifecycle_service.SUPERSEDED_BY_RELATION,
        )
    )
    assert relation is not None
    supersede_transition = await lifecycle_service.get_transition_for_version(
        db_session, old_id, 2
    )
    assert supersede_transition.action == "supersede"
    assert supersede_transition.from_status == "active"
    assert supersede_transition.to_status == "superseded"
    assert supersede_transition.memory_title == "Old decision"
    assert supersede_transition.transition_metadata == {
        "replacement_note": "verified migration",
        "replacement_memory_id": str(replacement_id),
    }

    expired = await lifecycle_service.transition_memory(
        db_session,
        replacement_id,
        "expired",
        actor="user",
        reason="no longer valid",
        expected_version=1,
    )
    assert expired.status == "expired"
    assert expired.version == 2

    terminal_revision = await _revision(db_session, project_id)
    for memory_id in (old_id, replacement_id):
        for target in MemoryStatus:
            with pytest.raises(ConflictError, match="Invalid memory lifecycle transition"):
                await lifecycle_service.transition_memory(
                    db_session,
                    memory_id,
                    target,
                    expected_version=2,
                )

    active_memory = await _create_memory_for_project(
        db_session, project_id, title="Active only", content="Still active"
    )
    active_memory_id = active_memory.id
    revision_before_invalid = await _revision(db_session, project_id)
    assert terminal_revision < revision_before_invalid
    for target in (MemoryStatus.ACTIVE, MemoryStatus.CANDIDATE):
        with pytest.raises(ConflictError, match="Invalid memory lifecycle transition"):
            await lifecycle_service.transition_memory(
                db_session, active_memory_id, target, expected_version=1
            )
    assert await _revision(db_session, project_id) == revision_before_invalid
    unchanged = await memory_service.get_memory(db_session, active_memory_id)
    assert unchanged.status == "active"
    assert unchanged.version == 1
    assert len(await _versions(db_session, active_memory_id)) == 1
    assert len(await _transitions(db_session, active_memory_id)) == 1

    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.transition_memory(
            db_session, uuid.uuid4(), "active"
        )
    with pytest.raises(InvalidDataError, match="Unknown memory status"):
        await lifecycle_service.transition_memory(
            db_session, active_memory_id, "archived"
        )


async def test_invalid_transition_arguments_do_not_mutate_state(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "InvalidTransitions")
    project_id = project.id
    other_project = await _create_project(db_session, "InvalidOther")
    memory = await _create_memory(
        db_session, project, title="Stable", content="Unchanged"
    )
    memory_id = memory.id
    other_memory = await _create_memory(
        db_session, other_project, title="Foreign", content="Other project"
    )
    other_memory_id = other_memory.id
    revision_before = await _revision(db_session, project_id)

    with pytest.raises(ConflictError, match="version conflict"):
        await lifecycle_service.transition_memory(
            db_session, memory_id, "disputed", expected_version=99
        )
    with pytest.raises(InvalidDataError, match="expected_version"):
        await lifecycle_service.transition_memory(
            db_session, memory_id, "disputed", expected_version=0
        )
    with pytest.raises(InvalidDataError, match="expected_version"):
        await lifecycle_service.transition_memory(
            db_session, memory_id, "disputed", expected_version=True  # type: ignore[arg-type]
        )
    with pytest.raises(InvalidDataError, match="actor"):
        await lifecycle_service.transition_memory(
            db_session, memory_id, "disputed", actor="x" * 101
        )
    with pytest.raises(InvalidDataError, match="action"):
        await lifecycle_service.transition_memory(
            db_session, memory_id, "disputed", action="x" * 51
        )
    with pytest.raises(InvalidDataError, match="metadata"):
        await lifecycle_service.transition_memory(
            db_session,
            memory_id,
            "disputed",
            metadata=["not", "an", "object"],  # type: ignore[arg-type]
        )
    with pytest.raises(InvalidDataError, match="replacement_memory_id"):
        await lifecycle_service.transition_memory(
            db_session,
            memory_id,
            "disputed",
            replacement_memory_id=other_memory_id,
        )
    with pytest.raises(InvalidDataError, match="itself"):
        await lifecycle_service.transition_memory(
            db_session,
            memory_id,
            "superseded",
            replacement_memory_id=memory_id,
        )
    with pytest.raises(InvalidDataError, match="another project"):
        await lifecycle_service.transition_memory(
            db_session,
            memory_id,
            "superseded",
            replacement_memory_id=other_memory_id,
        )
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.transition_memory(
            db_session,
            memory_id,
            "superseded",
            replacement_memory_id=uuid.uuid4(),
        )

    stored = await memory_service.get_memory(db_session, memory_id)
    assert stored.status == "active"
    assert stored.version == 1
    assert await _revision(db_session, project_id) == revision_before
    assert len(await _versions(db_session, memory_id)) == 1
    assert len(await _transitions(db_session, memory_id)) == 1


async def test_version_history_provenance_and_redaction(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Provenance")
    claude_session = await session_service.create_session(
        db_session, SessionCreate(project_id=project.id, agent="claude")
    )
    event, created = await event_service.record_event(
        db_session,
        EventCreate(
            event_id=f"evt_lifecycle_{uuid.uuid4().hex}",
            project_id=project.id,
            session_id=claude_session.id,
            agent="claude",
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Use PostgreSQL"},
            timestamp=datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
        ),
    )
    assert created is True

    memory = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="  Database decision  ",
            content=f"Use PostgreSQL. api_key={SECRET}",
            memory_type=MemoryType.DECISION,
            source_event_id=event.id,
        ),
    )
    assert SECRET not in memory.content
    assert REDACTED in memory.content

    created_transitions = await lifecycle_service.list_transitions(db_session, memory.id)
    assert len(created_transitions) == 1
    create_transition = created_transitions[0]
    assert create_transition.action == "create"
    assert create_transition.from_status is None
    assert create_transition.to_status == "active"
    assert create_transition.actor == "explicit"
    assert create_transition.memory_version == 1
    assert create_transition.memory_title == "Database decision"
    assert create_transition.transition_metadata == {}

    updated = await memory_service.update_memory(
        db_session,
        memory.id,
        MemoryUpdate(
            title="Updated database decision",
            content=f"Use PostgreSQL 17. token={OTHER_SECRET}",
            memory_type=MemoryType.ARCHITECTURE,
            expected_version=1,
        ),
    )
    assert updated.version == 2
    assert OTHER_SECRET not in updated.content
    assert REDACTED in updated.content

    actor = f"reviewer token={SECRET}"
    reason = f"conflict with authorization: Bearer {OTHER_SECRET}"
    metadata = {
        "token": SECRET,
        "nested": {
            "note": f"api_key={SECRET}",
            "items": [SECRET, "safe"],
        },
        "visible": "kept",
    }
    disputed = await lifecycle_service.transition_memory(
        db_session,
        memory.id,
        "disputed",
        actor=actor,
        reason=reason,
        expected_version=2,
        metadata=metadata,
    )
    assert disputed.status == "disputed"
    assert disputed.version == 3

    transitions = await lifecycle_service.list_transitions(db_session, memory.id)
    assert len(transitions) == 2
    dispute = transitions[1]
    assert dispute.action == "dispute"
    assert dispute.from_status == "active"
    assert dispute.to_status == "disputed"
    assert dispute.memory_version == 3
    assert dispute.memory_title == "Updated database decision"
    assert dispute.actor is not None and SECRET not in dispute.actor
    assert REDACTED in dispute.actor
    assert dispute.reason is not None
    assert SECRET not in dispute.reason and OTHER_SECRET not in dispute.reason
    assert REDACTED in dispute.reason
    assert dispute.transition_metadata["token"] == REDACTED
    assert dispute.transition_metadata["nested"]["note"].count(REDACTED) >= 1
    assert SECRET not in str(dispute.transition_metadata)
    assert OTHER_SECRET not in str(dispute.transition_metadata)
    assert dispute.transition_metadata["nested"]["items"][0] == REDACTED
    assert dispute.transition_metadata["nested"]["items"][1] == "safe"
    assert dispute.transition_metadata["visible"] == "kept"

    versions = await lifecycle_service.list_versions(db_session, memory.id)
    assert [version.version for version in versions] == [1, 2, 3]
    assert [version.status for version in versions] == [
        "active",
        "active",
        "disputed",
    ]
    assert [version.title for version in versions] == [
        "Database decision",
        "Updated database decision",
        "Updated database decision",
    ]
    assert all(
        version.source_agent_id == event.agent_id
        and version.source_event_id == event.id
        and version.source_session_id == claude_session.id
        and version.extraction_method == "explicit"
        and version.user_confirmed is True
        and version.confidence == 1.0
        and version.importance == 0.5
        for version in versions
    )

    assert (
        await lifecycle_service.get_transition_for_version(db_session, memory.id, 1)
    ).action == "create"
    assert (
        await lifecycle_service.get_transition_for_version(db_session, memory.id, 3)
    ).action == "dispute"
    with pytest.raises(NotFoundError, match="No lifecycle transition"):
        await lifecycle_service.get_transition_for_version(db_session, memory.id, 99)
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.list_versions(db_session, uuid.uuid4())
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.list_transitions(db_session, uuid.uuid4())

    candidate = await _create_candidate_memory(
        db_session,
        project,
        title=f"Candidate {SECRET}",
        content=f"Candidate body {SECRET}",
        reason=f"candidate extraction token={SECRET}",
        metadata={"token": SECRET},
        source_agent_id=event.agent_id,
        source_event_id=event.id,
        source_session_id=claude_session.id,
    )
    assert SECRET not in candidate.title
    assert REDACTED in candidate.title
    assert SECRET not in candidate.content
    assert REDACTED in candidate.content
    candidate_versions = await lifecycle_service.list_versions(
        db_session, candidate.id
    )
    assert len(candidate_versions) == 1
    candidate_version = candidate_versions[0]
    assert candidate_version.status == "candidate"
    assert candidate_version.category == "semantic"
    assert candidate_version.confidence == 0.75
    assert candidate_version.importance == 0.4
    assert candidate_version.extraction_method == "deterministic"
    assert candidate_version.user_confirmed is False
    assert candidate_version.source_agent_id == event.agent_id
    assert candidate_version.source_event_id == event.id
    assert candidate_version.source_session_id == claude_session.id
    candidate_transitions = await lifecycle_service.list_transitions(
        db_session, candidate.id
    )
    assert len(candidate_transitions) == 1
    assert candidate_transitions[0].to_status == "candidate"
    assert candidate_transitions[0].actor == "extractor"
    assert candidate_transitions[0].reason is not None
    assert SECRET not in candidate_transitions[0].reason
    assert REDACTED in candidate_transitions[0].reason
    assert candidate_transitions[0].transition_metadata["token"] == REDACTED
    assert candidate_transitions[0].memory_title == candidate.title


async def test_expected_version_updates_and_stale_conflicts(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "OptimisticUpdates")
    project_id = project.id
    memory = await _create_memory(
        db_session, project, title="Original", content="v1"
    )
    memory_id = memory.id
    assert await _revision(db_session, project_id) == 1

    first_update = await memory_service.update_memory(
        db_session,
        memory_id,
        MemoryUpdate(content="v2", expected_version=1),
    )
    assert first_update.version == 2
    assert first_update.content == "v2"
    assert await _revision(db_session, project_id) == 2

    with pytest.raises(ConflictError, match="expected version 1.*current version 2"):
        await memory_service.update_memory(
            db_session,
            memory_id,
            MemoryUpdate(title="stale", expected_version=1),
        )

    stored = await memory_service.get_memory(db_session, memory_id)
    assert stored.title == "Original"
    assert stored.content == "v2"
    assert stored.version == 2
    assert [version.version for version in await _versions(db_session, memory_id)] == [
        1,
        2,
    ]
    assert await _revision(db_session, project_id) == 2

    with pytest.raises(InvalidDataError, match="Conflicting expected_version"):
        await memory_service.update_memory(
            db_session,
            memory_id,
            MemoryUpdate(title="conflict", expected_version=2),
            expected_version=1,
        )
    with pytest.raises(InvalidDataError, match="expected_version"):
        await memory_service.update_memory(
            db_session,
            memory_id,
            MemoryUpdate(title="invalid", expected_version=2),
            expected_version=0,
        )

    # A no-op update with the current version changes nothing, while a stale
    # expected version still conflicts even when the requested fields match.
    noop = await memory_service.update_memory(
        db_session,
        memory_id,
        MemoryUpdate(title="Original", expected_version=2),
    )
    assert noop.version == 2
    assert await _revision(db_session, project_id) == 2
    with pytest.raises(ConflictError, match="version conflict"):
        await memory_service.update_memory(
            db_session,
            memory_id,
            MemoryUpdate(title="Original", expected_version=1),
        )

    third_update = await memory_service.update_memory(
        db_session,
        memory_id,
        MemoryUpdate(title="v3 title"),
        expected_version=2,
    )
    assert third_update.version == 3
    assert await _revision(db_session, project_id) == 3

    disputed = await lifecycle_service.transition_memory(
        db_session,
        memory_id,
        "disputed",
        expected_version=3,
        actor="reviewer",
    )
    assert disputed.version == 4
    assert disputed.status == "disputed"
    assert await _revision(db_session, project_id) == 4

    with pytest.raises(ConflictError, match="expected version 3, current version 4"):
        await lifecycle_service.transition_memory(
            db_session,
            memory_id,
            "active",
            expected_version=3,
        )
    stored = await memory_service.get_memory(db_session, memory_id)
    assert stored.status == "disputed"
    assert stored.version == 4
    assert await _revision(db_session, project_id) == 4
    assert [
        version.version for version in await _versions(db_session, memory_id)
    ] == [1, 2, 3, 4]
    assert [
        transition.memory_version
        for transition in await _transitions(db_session, memory_id)
    ] == [1, 4]

    resolved = await lifecycle_service.transition_memory(
        db_session,
        memory_id,
        "active",
        expected_version=4,
        actor="reviewer",
    )
    assert resolved.status == "active"
    assert resolved.version == 5
    assert await _revision(db_session, project_id) == 5


async def test_transition_and_update_rollback_consistency(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await _create_project(db_session, "RollbackConsistency")
    memory = await _create_memory(
        db_session, project, title="Initial", content="Initial body"
    )
    project_id = project.id
    memory_id = memory.id
    assert await _revision(db_session, project_id) == 1

    # apply_transition participates in the caller's transaction: an explicit
    # rollback removes the status/version/revision/audit changes together.
    applied = await lifecycle_service.apply_transition(
        db_session,
        memory_id,
        "disputed",
        expected_version=1,
        actor="reviewer",
        reason="rolled back",
    )
    assert applied.status == "disputed"
    assert applied.version == 2
    await db_session.flush()
    assert await _revision(db_session, project_id) == 2
    await db_session.rollback()

    restored = await memory_service.get_memory(db_session, memory_id)
    assert restored.status == "active"
    assert restored.version == 1
    assert [version.version for version in await _versions(db_session, memory_id)] == [1]
    assert [row.action for row in await _transitions(db_session, memory_id)] == [
        "create"
    ]
    assert await _revision(db_session, project_id) == 1

    # Failure after mutation while committing transition_memory rolls back.
    original_increment = lifecycle_service.increment_project_revision

    async def _fail_increment(session: AsyncSession, pid: uuid.UUID) -> int:
        raise RuntimeError("simulated revision failure")

    monkeypatch.setattr(lifecycle_service, "increment_project_revision", _fail_increment)
    try:
        with pytest.raises(RuntimeError, match="simulated revision failure"):
            await lifecycle_service.transition_memory(
                db_session,
                memory_id,
                "disputed",
                expected_version=1,
                actor="reviewer",
            )
    finally:
        monkeypatch.setattr(
            lifecycle_service, "increment_project_revision", original_increment
        )

    restored = await memory_service.get_memory(db_session, memory_id)
    assert restored.status == "active"
    assert restored.version == 1
    assert [version.version for version in await _versions(db_session, memory_id)] == [1]
    assert [row.action for row in await _transitions(db_session, memory_id)] == [
        "create"
    ]
    assert await _revision(db_session, project_id) == 1

    # Failure after mutation while committing update_memory rolls back fields,
    # version snapshot and revision together.
    async def _fail_record_update(session: AsyncSession, memory: Memory) -> MemoryVersion:
        raise RuntimeError("simulated update failure")

    original_record_update = lifecycle_service.record_memory_update
    monkeypatch.setattr(
        lifecycle_service, "record_memory_update", _fail_record_update
    )
    try:
        with pytest.raises(RuntimeError, match="simulated update failure"):
            await memory_service.update_memory(
                db_session,
                memory_id,
                MemoryUpdate(title="Should not persist", content="Should not persist"),
                expected_version=1,
            )
    finally:
        monkeypatch.setattr(
            lifecycle_service, "record_memory_update", original_record_update
        )

    restored = await memory_service.get_memory(db_session, memory_id)
    assert restored.title == "Initial"
    assert restored.content == "Initial body"
    assert restored.version == 1
    assert [version.version for version in await _versions(db_session, memory_id)] == [1]
    assert await _revision(db_session, project_id) == 1


async def test_concurrent_expected_version_updates_one_winner_no_lost_update(
    db_engine,
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    project_id: uuid.UUID | None = None
    try:
        async with factory() as setup:
            project = await _create_project(setup, "ConcurrentOptimistic")
            project_id = project.id
        async with factory() as setup_memory:
            memory = await _create_memory(
                setup_memory, project, title="Concurrent", content="v1"
            )
            memory_id = memory.id

        async with factory() as s1, factory() as s2:
            results = await asyncio.gather(
                memory_service.update_memory(
                    s1,
                    memory_id,
                    MemoryUpdate(content="left", expected_version=1),
                ),
                memory_service.update_memory(
                    s2,
                    memory_id,
                    MemoryUpdate(content="right", expected_version=1),
                ),
                return_exceptions=True,
            )

        successes = [result for result in results if not isinstance(result, BaseException)]
        conflicts = [result for result in results if isinstance(result, ConflictError)]
        assert len(successes) == 1, results
        assert len(conflicts) == 1, results
        winner = successes[0]
        assert isinstance(winner, Memory)

        async with factory() as check:
            stored = await memory_service.get_memory(check, memory_id)
            assert stored.version == 2
            assert stored.content == winner.content
            versions = await _versions(check, memory_id)
            assert [version.version for version in versions] == [1, 2]
            assert versions[1].content == winner.content
            assert len(await lifecycle_service.list_transitions(check, memory_id)) == 1
            assert await _revision(check, project_id) == 2
    finally:
        if project_id is not None:
            async with factory() as cleanup:
                await cleanup.execute(
                    delete(Project).where(Project.id == project_id)
                )
                await cleanup.commit()


async def test_concurrent_transitions_keep_revisions_and_versions_consistent(
    db_engine,
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    project_id: uuid.UUID | None = None
    try:
        async with factory() as setup:
            project = await _create_project(setup, "ConcurrentTransitions")
            project_id = project.id
        async with factory() as setup_m1, factory() as setup_m2:
            memory_a = await _create_memory(
                setup_m1, project, title="A", content="A body"
            )
            memory_b = await _create_memory(
                setup_m2, project, title="B", content="B body"
            )
            memory_a_id, memory_b_id = memory_a.id, memory_b.id

        async with factory() as s1, factory() as s2:
            results = await asyncio.gather(
                lifecycle_service.transition_memory(
                    s1,
                    memory_a_id,
                    "disputed",
                    expected_version=1,
                    actor="reviewer-a",
                ),
                lifecycle_service.transition_memory(
                    s2,
                    memory_b_id,
                    "expired",
                    expected_version=1,
                    actor="reviewer-b",
                ),
            )
        assert {result.status for result in results} == {"disputed", "expired"}

        async with factory() as check:
            a = await memory_service.get_memory(check, memory_a_id)
            b = await memory_service.get_memory(check, memory_b_id)
            assert (a.status, a.version) == ("disputed", 2)
            assert (b.status, b.version) == ("expired", 2)
            assert [
                version.status
                for version in await _versions(check, memory_a_id)
            ] == ["active", "disputed"]
            assert [
                version.status for version in await _versions(check, memory_b_id)
            ] == ["active", "expired"]
            # Two creations plus two transitions.
            assert await _revision(check, project_id) == 4
    finally:
        if project_id is not None:
            async with factory() as cleanup:
                await cleanup.execute(
                    delete(Project).where(Project.id == project_id)
                )
                await cleanup.commit()
