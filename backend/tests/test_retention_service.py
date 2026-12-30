"""Expiration policy, soft deletion, retention and purge tests."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.redaction import REDACTED
from app.database.models import (
    Memory,
    MemoryEvidence,
    MemoryLifecycleTransition,
    MemoryRelation,
    MemoryVersion,
    Project,
)
from app.schemas.memory import (
    MemoryCategory,
    MemoryCreate,
    MemoryStatus,
    MemoryType,
    MemoryUpdate,
)
from app.schemas.project import ProjectCreate
from app.services import lifecycle_service, memory_service, project_service

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
SECRET = "sk-1234567890abcdefghijklmnop"
OTHER_SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"


async def _create_project(session: AsyncSession, name: str) -> Project:
    return await project_service.create_project(
        session,
        ProjectCreate(
            name=name,
            root_path=f"/tmp/retention-{name.lower()}-{uuid.uuid4().hex}",
        ),
    )


async def _create_memory(
    session: AsyncSession, project_id: uuid.UUID, **overrides
) -> Memory:
    values = {
        "project_id": project_id,
        "title": "Retention memory",
        "content": "Retention body",
        "memory_type": MemoryType.NOTE,
    }
    values.update(overrides)
    return await memory_service.create_memory(session, MemoryCreate(**values))


async def _create_initialized_memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    title: str,
    content: str,
    memory_type: str = "note",
    category: str = "semantic",
    status: str = "active",
    importance: float = 0.5,
    actor: str = "extractor",
) -> Memory:
    memory = Memory(
        project_id=project_id,
        title=title,
        content=content,
        memory_type=memory_type,
        category=category,
        status=status,
        confidence=0.9,
        importance=importance,
        extraction_method="deterministic",
        user_confirmed=False,
        version=1,
    )
    await lifecycle_service.initialize_memory(session, memory, actor=actor)
    await session.commit()
    return await memory_service.get_memory(session, memory.id)


async def _set_updated_at(
    session: AsyncSession, memory_id: uuid.UUID, value: datetime
) -> None:
    await session.execute(
        update(Memory)
        .where(Memory.id == memory_id)
        .values(updated_at=value)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    session.expire_all()


async def _versions(
    session: AsyncSession, memory_id: uuid.UUID
) -> list[MemoryVersion]:
    result = await session.execute(
        select(MemoryVersion)
        .where(MemoryVersion.memory_id == memory_id)
        .order_by(MemoryVersion.version)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _revision(session: AsyncSession, project_id: uuid.UUID) -> int:
    value = await session.scalar(
        select(Project.memory_revision).where(Project.id == project_id)
    )
    assert value is not None
    return int(value)


def _bare_memory(
    *,
    category: str,
    memory_type: str,
    importance: float = 0.5,
    status: str = "active",
    updated_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> Memory:
    return Memory(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        title="Policy memory",
        content="Policy content",
        memory_type=memory_type,
        category=category,
        status=status,
        importance=importance,
        confidence=0.9,
        deleted_at=deleted_at,
        created_at=updated_at or NOW,
        updated_at=updated_at or NOW,
        version=1,
    )


def test_expiration_policy_windows_type_relevance_and_validation() -> None:
    settings = Settings(
        _env_file=None,
        working_memory_expiration_hours=24,
        episodic_memory_expiration_days=10,
        semantic_memory_expiration_days=30,
        memory_expiration_protect_importance=0.75,
    )
    policy = lifecycle_service.build_expiration_policy(settings)
    assert policy.category_windows[MemoryCategory.WORKING] == timedelta(hours=24)
    assert policy.category_windows[MemoryCategory.EPISODIC] == timedelta(days=10)
    assert policy.category_windows[MemoryCategory.SEMANTIC] == timedelta(days=30)
    assert policy.memory_type_windows["task"] == timedelta(hours=24)
    assert policy.memory_type_windows["bugfix"] == timedelta(days=10)
    assert policy.protect_importance_at_or_above == pytest.approx(0.75)

    working = _bare_memory(
        category="working",
        memory_type="task",
        updated_at=NOW - timedelta(hours=25),
    )
    decision = lifecycle_service.evaluate_expiration_policy(
        working, now=NOW, policy=policy
    )
    assert decision.eligible is True
    assert decision.due is True
    assert decision.window == timedelta(hours=24)
    assert decision.window_seconds == 86400
    assert decision.protected_by_importance is False
    assert "window elapsed" in decision.reason

    fresh = _bare_memory(
        category="working",
        memory_type="task",
        updated_at=NOW - timedelta(hours=23),
    )
    assert not lifecycle_service.evaluate_expiration_policy(
        fresh, now=NOW, policy=policy
    ).due

    protected = _bare_memory(
        category="working",
        memory_type="task",
        importance=0.75,
        updated_at=NOW - timedelta(days=30),
    )
    protected_decision = lifecycle_service.evaluate_expiration_policy(
        protected, now=NOW, policy=policy
    )
    assert protected_decision.eligible is True
    assert protected_decision.due is False
    assert protected_decision.protected_by_importance is True

    episodic = _bare_memory(
        category="episodic",
        memory_type="bugfix",
        updated_at=NOW - timedelta(days=11),
    )
    assert lifecycle_service.evaluate_expiration_policy(
        episodic, now=NOW, policy=policy
    ).due
    semantic = _bare_memory(
        category="semantic",
        memory_type="decision",
        updated_at=NOW - timedelta(days=31),
    )
    assert lifecycle_service.evaluate_expiration_policy(
        semantic, now=NOW, policy=policy
    ).due

    # Default semantic expiration is disabled; working/episodic stay configured.
    defaults = lifecycle_service.build_expiration_policy(Settings(_env_file=None))
    assert defaults.category_windows[MemoryCategory.SEMANTIC] is None
    assert not lifecycle_service.evaluate_expiration_policy(
        semantic, now=NOW, policy=defaults
    ).due

    # A memory type override wins over its category window, and protection can
    # be disabled explicitly for a custom policy.
    custom = lifecycle_service.ExpirationPolicy(
        category_windows={
            MemoryCategory.WORKING: timedelta(hours=24),
            MemoryCategory.EPISODIC: timedelta(days=10),
            MemoryCategory.SEMANTIC: None,
        },
        memory_type_windows={"bugfix": timedelta(days=1)},
        protect_importance_at_or_above=None,
    )
    recent_bugfix = _bare_memory(
        category="episodic",
        memory_type="bugfix",
        importance=1.0,
        updated_at=NOW - timedelta(days=2),
    )
    custom_decision = lifecycle_service.evaluate_expiration_policy(
        recent_bugfix, now=NOW, policy=custom
    )
    assert custom_decision.due is True
    assert custom_decision.window == timedelta(days=1)
    assert custom_decision.protected_by_importance is False

    expired = _bare_memory(
        category="working",
        memory_type="task",
        status="expired",
        updated_at=NOW - timedelta(days=100),
    )
    expired_decision = lifecycle_service.evaluate_expiration_policy(
        expired, now=NOW, policy=policy
    )
    assert expired_decision.eligible is False
    assert expired_decision.due is False

    deleted = _bare_memory(
        category="working",
        memory_type="task",
        updated_at=NOW - timedelta(days=100),
        deleted_at=NOW - timedelta(days=1),
    )
    deleted_decision = lifecycle_service.evaluate_expiration_policy(
        deleted, now=NOW, policy=policy
    )
    assert deleted_decision.eligible is False
    assert "user-deleted" in deleted_decision.reason

    with pytest.raises(InvalidDataError, match="positive"):
        lifecycle_service.ExpirationPolicy(
            category_windows={MemoryCategory.WORKING: timedelta(0)}
        )
    with pytest.raises(InvalidDataError, match="protect_importance"):
        lifecycle_service.ExpirationPolicy(
            category_windows={MemoryCategory.WORKING: timedelta(hours=1)},
            protect_importance_at_or_above=1.5,
        )


async def test_expiration_policy_changes_status_without_deleting_history(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "ExpirationPolicy")
    project_id = project.id
    task = await _create_memory(
        db_session,
        project_id,
        title="Working task memory",
        content="Temporary implementation task",
        memory_type=MemoryType.TASK,
    )
    bugfix = await _create_memory(
        db_session,
        project_id,
        title="Episodic bugfix memory",
        content="Fixed a regression",
        memory_type=MemoryType.BUGFIX,
    )
    decision = await _create_memory(
        db_session,
        project_id,
        title="Semantic decision memory",
        content="Use PostgreSQL",
        memory_type=MemoryType.DECISION,
    )
    candidate = await _create_initialized_memory(
        db_session,
        project_id,
        title="Candidate working memory",
        content="Extracted task candidate",
        memory_type="task",
        category="working",
        status="candidate",
        importance=0.4,
    )
    protected = await _create_initialized_memory(
        db_session,
        project_id,
        title="High relevance task",
        content="Critical temporary task",
        memory_type="task",
        category="working",
        importance=0.95,
    )
    assert task.category == "working"
    assert bugfix.category == "episodic"
    assert decision.category == "semantic"
    task_id = task.id
    bugfix_id = bugfix.id
    decision_id = decision.id
    candidate_id = candidate.id
    protected_id = protected.id

    await _set_updated_at(db_session, task_id, NOW - timedelta(days=3))
    await _set_updated_at(db_session, candidate_id, NOW - timedelta(days=3))
    await _set_updated_at(db_session, protected_id, NOW - timedelta(days=30))
    await _set_updated_at(db_session, bugfix_id, NOW - timedelta(days=20))
    await _set_updated_at(db_session, decision_id, NOW - timedelta(days=400))
    revision_before = await _revision(db_session, project_id)

    settings = Settings(
        _env_file=None,
        working_memory_expiration_hours=24,
        episodic_memory_expiration_days=10,
        semantic_memory_expiration_days=0,
        memory_expiration_protect_importance=0.8,
    )
    policy = lifecycle_service.build_expiration_policy(settings)

    dry_run = await lifecycle_service.expire_due_memories(
        db_session, project_id=project_id, now=NOW, policy=policy, dry_run=True
    )
    assert dry_run.dry_run is True
    assert set(dry_run.expired_memory_ids) == {task_id, bugfix_id, candidate_id}
    assert dry_run.expired_count == 3
    assert await _revision(db_session, project_id) == revision_before
    assert (await memory_service.get_memory(db_session, task_id)).status == "active"

    result = await lifecycle_service.expire_due_memories(
        db_session, project_id=project_id, now=NOW, policy=policy
    )
    assert result.dry_run is False
    assert set(result.expired_memory_ids) == {task_id, bugfix_id, candidate_id}
    assert result.expired_count == 3
    assert await _revision(db_session, project_id) == revision_before + 3

    for memory_id, previous_status in (
        (task_id, "active"),
        (bugfix_id, "active"),
        (candidate_id, "candidate"),
    ):
        stored = await memory_service.get_memory(db_session, memory_id)
        assert stored.status == "expired"
        assert stored.deleted_at is None
        assert stored.purge_after is None
        assert stored.version == 2
        versions = await _versions(db_session, memory_id)
        assert [version.version for version in versions] == [1, 2]
        assert [version.status for version in versions] == [previous_status, "expired"]
        transitions = await lifecycle_service.list_transitions(db_session, memory_id)
        assert [row.action for row in transitions] == ["create", "expire"]
        expire_row = transitions[-1]
        assert expire_row.from_status == previous_status
        assert expire_row.to_status == "expired"
        assert expire_row.memory_version == 2
        assert expire_row.transition_metadata["operation"] == "expiration"
        assert expire_row.transition_metadata["category"] == stored.category
        assert expire_row.transition_metadata["window_seconds"] > 0
        assert expire_row.transition_metadata["expired_at"] == NOW.isoformat()

    for untouched_id in (decision_id, protected_id):
        stored = await memory_service.get_memory(db_session, untouched_id)
        assert stored.status == "active"
        assert stored.version == 1
        assert len(await _versions(db_session, untouched_id)) == 1

    # Repeated runs are idempotent for already-expired/terminal memories.
    rerun = await lifecycle_service.expire_due_memories(
        db_session, project_id=project_id, now=NOW + timedelta(days=500), policy=policy
    )
    assert rerun.expired_count == 0
    assert await _revision(db_session, project_id) == revision_before + 3

    # Explicit expiration also uses the centralized lifecycle service, redacts
    # audit metadata and never physically removes the record.
    explicit = await lifecycle_service.expire_memory(
        db_session,
        decision_id,
        actor=f"reviewer token={SECRET}",
        reason=f"no longer valid {OTHER_SECRET}",
        expected_version=1,
        now=NOW,
    )
    assert explicit.status == "expired"
    assert explicit.version == 2
    assert explicit.deleted_at is None
    explicit_transitions = await lifecycle_service.list_transitions(
        db_session, decision_id
    )
    assert explicit_transitions[-1].action == "expire"
    assert SECRET not in (explicit_transitions[-1].actor or "")
    assert OTHER_SECRET not in (explicit_transitions[-1].reason or "")
    assert REDACTED in (explicit_transitions[-1].actor or "")
    assert REDACTED in (explicit_transitions[-1].reason or "")
    assert len(await _versions(db_session, decision_id)) == 2

    with pytest.raises(ConflictError, match="Invalid memory lifecycle transition"):
        await lifecycle_service.expire_memory(db_session, decision_id)
    with pytest.raises(NotFoundError, match="Project"):
        await lifecycle_service.expire_due_memories(
            db_session, project_id=uuid.uuid4(), now=NOW, policy=policy
        )
    with pytest.raises(InvalidDataError, match="limit"):
        await lifecycle_service.expire_due_memories(
            db_session, project_id=project_id, now=NOW, policy=policy, limit=0
        )


async def test_user_deletion_metadata_redaction_retention_and_purge(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "UserDeletion")
    project_id = project.id
    memory = await _create_memory(
        db_session,
        project_id,
        title="Retained deletion target",
        content="Searchable deletion body",
    )
    memory_id = memory.id
    other = await _create_memory(
        db_session,
        project_id,
        title="Visible retention sibling",
        content="Still visible",
    )
    updated = await memory_service.update_memory(
        db_session, memory_id, MemoryUpdate(title="Retained deletion target v2")
    )
    assert updated.version == 2
    db_session.add(
        MemoryRelation(
            from_memory_id=memory_id,
            to_memory_id=other.id,
            relation_type="related_to",
        )
    )
    db_session.add(
        MemoryEvidence(
            memory_id=memory_id,
            project_id=project_id,
            evidence_type="test",
            quote="evidence retained until purge",
        )
    )
    await db_session.commit()
    revision_before_delete = await _revision(db_session, project_id)

    deleted = await lifecycle_service.soft_delete_memory(
        db_session,
        memory_id,
        actor=f"user token={SECRET}",
        reason=f"remove memory {OTHER_SECRET}",
        now=NOW,
        retention_days=7,
    )
    assert deleted.deleted_at == NOW
    assert deleted.purge_after == NOW + timedelta(days=7)
    assert deleted.deleted_by is not None
    assert SECRET not in deleted.deleted_by
    assert REDACTED in deleted.deleted_by
    assert deleted.deletion_reason is not None
    assert OTHER_SECRET not in deleted.deletion_reason
    assert REDACTED in deleted.deletion_reason
    # Deletion is distinct from expiration/supersession: status and version are
    # preserved and no extra lifecycle version snapshot is fabricated.
    assert deleted.status == "active"
    assert deleted.version == 2
    assert await _revision(db_session, project_id) == revision_before_delete + 1

    versions = await _versions(db_session, memory_id)
    assert [version.version for version in versions] == [1, 2]
    assert [version.status for version in versions] == ["active", "active"]
    assert await db_session.scalar(
        select(MemoryEvidence.id).where(MemoryEvidence.memory_id == memory_id)
    ) is not None
    assert await db_session.scalar(
        select(MemoryRelation.id).where(
            MemoryRelation.from_memory_id == memory_id
        )
    ) is not None

    transitions = await lifecycle_service.list_transitions(db_session, memory_id)
    assert [row.action for row in transitions] == ["create", "delete"]
    delete_row = transitions[-1]
    assert delete_row.from_status == "active"
    assert delete_row.to_status == "active"
    assert delete_row.memory_version == 2
    assert delete_row.memory_title == "Retained deletion target v2"
    assert delete_row.actor is not None and SECRET not in delete_row.actor
    assert delete_row.reason is not None and OTHER_SECRET not in delete_row.reason
    assert REDACTED in delete_row.actor
    assert REDACTED in delete_row.reason
    assert delete_row.transition_metadata["operation"] == "user_deletion"
    assert delete_row.transition_metadata["deleted_at"] == NOW.isoformat()
    assert delete_row.transition_metadata["purge_after"] == (
        NOW + timedelta(days=7)
    ).isoformat()
    assert delete_row.transition_metadata["retention_days"] == 7
    assert delete_row.transition_metadata["deleted_by"] == delete_row.actor
    assert delete_row.transition_metadata["deletion_reason"] == delete_row.reason
    assert SECRET not in str(delete_row.transition_metadata)
    assert OTHER_SECRET not in str(delete_row.transition_metadata)
    delete_row_reason = delete_row.reason

    # Ordinary reads, mutations, search and context hide the deleted memory.
    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.get_memory(db_session, memory_id)
    retained = await memory_service.get_memory(
        db_session, memory_id, include_deleted=True
    )
    assert retained.deleted_at == NOW
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.list_versions(db_session, memory_id, include_deleted=False)
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.list_transitions(db_session, memory_id, include_deleted=False)
    assert len(await lifecycle_service.list_versions(db_session, memory_id)) == 2
    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.update_memory(
            db_session, memory_id, MemoryUpdate(title="Should not update")
        )
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.transition_memory(db_session, memory_id, "disputed")
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.soft_delete_memory(db_session, memory_id)
    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.delete_memory(db_session, memory_id)

    assert await memory_service.search_memory(
        db_session, project_id, "deletion"
    ) == []
    assert await memory_service.search_memory(
        db_session, project_id, "deletion", statuses=[MemoryStatus.ACTIVE]
    ) == []
    context = await memory_service.get_project_context(db_session, project_id)
    assert [item.id for item in context.memories] == [other.id]
    assert context.counts.total_memories == 1

    deleted_list = await lifecycle_service.list_deleted_memories(
        db_session, project_id=project_id, now=NOW
    )
    assert [item.id for item in deleted_list] == [memory_id]
    assert (
        await lifecycle_service.list_deleted_memories(
            db_session, project_id=project_id, eligible_only=True, now=NOW
        )
        == []
    )
    assert lifecycle_service.is_purge_eligible(retained, now=NOW) is False
    assert (
        lifecycle_service.is_purge_eligible(
            retained, now=NOW + timedelta(days=7)
        )
        is True
    )

    # Premature purge is rejected and leaves every retained artifact intact.
    revision_before_premature = await _revision(db_session, project_id)
    with pytest.raises(ConflictError, match="not purge-eligible"):
        await lifecycle_service.purge_memory(db_session, memory_id, now=NOW)
    assert await _revision(db_session, project_id) == revision_before_premature
    assert (await memory_service.get_memory(db_session, memory_id, include_deleted=True)).id == memory_id
    assert len(await _versions(db_session, memory_id)) == 2

    # Once retention elapses, administrative purge permanently removes the
    # memory and retained child data while keeping a distinct purge audit.
    purge_time = NOW + timedelta(days=7)
    purge_audit = await lifecycle_service.purge_memory(
        db_session,
        memory_id,
        now=purge_time,
        actor=f"admin token={SECRET}",
        reason=f"retention elapsed {OTHER_SECRET}",
    )
    assert purge_audit.action == "purge"
    assert purge_audit.memory_id is None
    assert purge_audit.project_id == project_id
    assert purge_audit.from_status == "active"
    assert purge_audit.to_status is None
    assert purge_audit.memory_version == 2
    assert purge_audit.memory_title == "Retained deletion target v2"
    assert purge_audit.actor is not None and REDACTED in purge_audit.actor
    assert purge_audit.reason is not None and REDACTED in purge_audit.reason
    assert SECRET not in str(purge_audit.actor)
    assert OTHER_SECRET not in str(purge_audit.reason)
    assert purge_audit.transition_metadata["operation"] == "administrative_purge"
    assert purge_audit.transition_metadata["purged_at"] == purge_time.isoformat()
    assert purge_audit.transition_metadata["purge_after"] == (
        NOW + timedelta(days=7)
    ).isoformat()
    assert purge_audit.transition_metadata["deletion_reason"] == delete_row_reason
    assert SECRET not in str(purge_audit.transition_metadata)
    assert OTHER_SECRET not in str(purge_audit.transition_metadata)

    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.get_memory(db_session, memory_id, include_deleted=True)
    assert await _versions(db_session, memory_id) == []
    assert await db_session.scalar(
        select(MemoryEvidence.id).where(MemoryEvidence.memory_id == memory_id)
    ) is None
    assert await db_session.scalar(
        select(MemoryRelation.id).where(
            MemoryRelation.from_memory_id == memory_id
        )
    ) is None
    assert await lifecycle_service.list_deleted_memories(
        db_session, project_id=project_id
    ) == []
    assert await _revision(db_session, project_id) == revision_before_delete + 2

    project_audit = await lifecycle_service.list_project_transitions(
        db_session, project_id
    )
    actions = [row.action for row in project_audit]
    assert actions.count("create") == 2
    assert actions.count("delete") == 1
    assert actions.count("purge") == 1
    assert all(row.project_id == project_id for row in project_audit)
    delete_audit = [row for row in project_audit if row.action == "delete"][0]
    assert delete_audit.memory_id is None
    purge_only = await lifecycle_service.list_project_transitions(
        db_session, project_id, actions=["purge"]
    )
    assert [row.id for row in purge_only] == [purge_audit.id]
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.purge_memory(db_session, memory_id, now=purge_time)


async def test_purge_eligible_batch_project_scope_and_rollback_consistency(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _create_project(db_session, "PurgeBatch")
    project_id = project.id
    other_project = await _create_project(db_session, "PurgeBatchOther")
    other_project_id = other_project.id
    first = await _create_memory(
        db_session, project_id, title="First deleted", content="First"
    )
    second = await _create_memory(
        db_session, project_id, title="Second deleted", content="Second"
    )
    foreign = await _create_memory(
        db_session, other_project_id, title="Foreign deleted", content="Foreign"
    )
    active = await _create_memory(
        db_session, project_id, title="Active target", content="Active"
    )
    first_id, second_id, foreign_id, active_id = first.id, second.id, foreign.id, active.id

    await lifecycle_service.soft_delete_memory(
        db_session, first_id, now=NOW, retention_days=1
    )
    await lifecycle_service.soft_delete_memory(
        db_session, second_id, now=NOW, retention_days=3
    )
    await lifecycle_service.soft_delete_memory(
        db_session, foreign_id, now=NOW, retention_days=0
    )
    revision_before_purge = await _revision(db_session, project_id)

    result = await lifecycle_service.purge_eligible_memories(
        db_session, project_id=project_id, now=NOW + timedelta(days=2)
    )
    assert result.purged_count == 1
    assert result.purged_memory_ids == (first_id,)
    assert result.project_id == project_id
    assert await _revision(db_session, project_id) == revision_before_purge + 1

    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.get_memory(
            db_session, first_id, include_deleted=True
        )
    remaining = await lifecycle_service.list_deleted_memories(
        db_session, project_id=project_id
    )
    assert [item.id for item in remaining] == [second_id]
    assert len(await _versions(db_session, second_id)) == 1
    # Another project is untouched by the project-scoped sweep.
    assert (
        await memory_service.get_memory(db_session, foreign_id, include_deleted=True)
    ).deleted_at == NOW

    with pytest.raises(ConflictError, match="not user-deleted"):
        await lifecycle_service.purge_memory(db_session, active_id, now=NOW)
    with pytest.raises(NotFoundError, match="Memory"):
        await lifecycle_service.purge_memory(db_session, uuid.uuid4(), now=NOW)
    with pytest.raises(InvalidDataError, match="limit"):
        await lifecycle_service.purge_eligible_memories(
            db_session, project_id=project_id, now=NOW, limit=0
        )
    with pytest.raises(NotFoundError, match="Project"):
        await lifecycle_service.purge_eligible_memories(
            db_session, project_id=uuid.uuid4(), now=NOW
        )

    # Soft-delete failure after fields were mutated rolls back metadata, audit
    # and project revision together.
    rollback_delete = await _create_memory(
        db_session, project_id, title="Rollback delete", content="Keep me"
    )
    rollback_delete_id = rollback_delete.id
    revision_before_failure = await _revision(db_session, project_id)
    original_increment = lifecycle_service.increment_project_revision

    async def _fail_increment(session: AsyncSession, project_id: uuid.UUID) -> int:
        raise RuntimeError("simulated revision failure")

    monkeypatch.setattr(
        lifecycle_service, "increment_project_revision", _fail_increment
    )
    try:
        with pytest.raises(RuntimeError, match="simulated revision failure"):
            await memory_service.delete_memory(db_session, rollback_delete_id)
    finally:
        monkeypatch.setattr(
            lifecycle_service, "increment_project_revision", original_increment
        )
    restored = await memory_service.get_memory(db_session, rollback_delete_id)
    assert restored.deleted_at is None
    assert restored.version == 1
    assert len(await _versions(db_session, rollback_delete_id)) == 1
    assert [
        row.action
        for row in await lifecycle_service.list_transitions(
            db_session, rollback_delete_id
        )
    ] == ["create"]
    assert await _revision(db_session, project_id) == revision_before_failure

    # Purge failure rolls back the staged deletion and audit row, leaving the
    # retained record intact and purge-eligible later.
    rollback_purge = await _create_memory(
        db_session, project_id, title="Rollback purge", content="Keep retained"
    )
    rollback_purge_id = rollback_purge.id
    await lifecycle_service.soft_delete_memory(
        db_session, rollback_purge_id, now=NOW, retention_days=0
    )
    revision_before_purge_failure = await _revision(db_session, project_id)
    monkeypatch.setattr(
        lifecycle_service, "increment_project_revision", _fail_increment
    )
    try:
        with pytest.raises(RuntimeError, match="simulated revision failure"):
            await lifecycle_service.purge_memory(
                db_session, rollback_purge_id, now=NOW
            )
    finally:
        monkeypatch.setattr(
            lifecycle_service, "increment_project_revision", original_increment
        )
    retained = await memory_service.get_memory(
        db_session, rollback_purge_id, include_deleted=True
    )
    assert retained.deleted_at == NOW
    assert len(await _versions(db_session, rollback_purge_id)) == 1
    assert await _revision(db_session, project_id) == revision_before_purge_failure
    assert [
        row.action
        for row in await lifecycle_service.list_project_transitions(
            db_session, project_id
        )
        if row.memory_id == rollback_purge_id
    ] == ["create", "delete"]
    purged_rollback = await lifecycle_service.purge_memory(
        db_session, rollback_purge_id, now=NOW
    )
    assert purged_rollback.action == "purge"

    # Cleanup the other project's retained row through the dedicated service.
    await lifecycle_service.purge_memory(db_session, foreign_id, now=NOW)
    assert await _revision(db_session, other_project_id) == 3
