"""Tests for deterministic event grouping and extraction (Milestone 6).

Covers: event grouping by project/session/activity/window, working/semantic/
episodic classification, deterministic extraction without any provider,
idempotent reprocessing, candidate-vs-explicit-active behavior and the
evidence-based auto-activation policy, missing-evidence and project-mismatch
rejection, redaction before persistence, and event-recording success despite
extraction/job failures.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.redaction import REDACTED
from app.database.models import (
    Agent,
    Event,
    EventGroup,
    EventGroupMember,
    ExtractionOutcome,
    ExtractionRun,
    Memory,
    MemoryEvidence,
    MemoryLifecycleTransition,
    MemoryVersion,
    ProcessingJob,
    Project,
)
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryType
from app.schemas.project import ProjectCreate
from app.schemas.session import SessionCreate
from app.services import (
    event_service,
    extraction_service,
    memory_service,
    processing_job_service,
    project_service,
    session_service,
)

BASE_TIME = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)
SECRET = "sk-1234567890abcdefghijklmnop"


async def _create_project(session: AsyncSession, name: str) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(
            name=f"{name}-{suffix}",
            root_path=f"/tmp/{name.lower()}-{suffix}",
        ),
    )


async def _create_session(
    session: AsyncSession, project: Project, agent: str = "claude"
):
    return await session_service.create_session(
        session, SessionCreate(project_id=project.id, agent=agent)
    )


def _event(
    project_id: uuid.UUID,
    *,
    event_type: EventType,
    payload: dict,
    timestamp: datetime,
    session_id: uuid.UUID | None = None,
    agent: str = "claude",
) -> EventCreate:
    return EventCreate(
        event_id=f"evt_{uuid.uuid4().hex}",
        project_id=project_id,
        session_id=session_id,
        agent=agent,
        event_type=event_type,
        payload=payload,
        timestamp=timestamp,
    )


async def _groups_for_project(
    session: AsyncSession, project_id: uuid.UUID
) -> list[EventGroup]:
    result = await session.execute(
        select(EventGroup)
        .where(EventGroup.project_id == project_id)
        .order_by(EventGroup.first_event_at, EventGroup.id)
    )
    return list(result.scalars().all())


@pytest.fixture
def no_inline_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep extraction jobs pending so tests can drive workers explicitly."""

    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        extraction_service, "run_inline_extraction", _noop, raising=True
    )


# --- Event grouping ---------------------------------------------------------


async def test_event_grouping_by_project_session_activity_and_window(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Grouping")
    other_project = await _create_project(db_session, "GroupingOther")
    session_a = await _create_session(db_session, project)
    session_b = await _create_session(db_session, project)

    async def record(
        project_id: uuid.UUID,
        session_id: uuid.UUID | None,
        event_type: EventType,
        timestamp: datetime,
        payload: dict | None = None,
    ) -> None:
        await event_service.record_event(
            db_session,
            _event(
                project_id,
                event_type=event_type,
                payload=payload or {"summary": "work"},
                timestamp=timestamp,
                session_id=session_id,
            ),
        )

    # Default grouping window is 120 minutes.
    await record(project.id, session_a.id, EventType.FILE_MODIFIED, BASE_TIME)
    await record(
        project.id, session_a.id, EventType.FILE_MODIFIED, BASE_TIME + timedelta(minutes=119)
    )
    # Same activity but a different session -> a different group.
    await record(
        project.id, session_b.id, EventType.FILE_MODIFIED, BASE_TIME + timedelta(minutes=10)
    )
    # Same session but a different activity -> a different group.
    await record(
        project.id, session_a.id, EventType.DECISION_RECORDED, BASE_TIME + timedelta(minutes=20)
    )
    # Same session and activity, but outside the window -> a new group.
    await record(
        project.id, session_a.id, EventType.FILE_MODIFIED, BASE_TIME + timedelta(minutes=240)
    )
    # Another project is fully isolated.
    await record(other_project.id, None, EventType.FILE_MODIFIED, BASE_TIME)
    # Events without a session group together per activity.
    await record(project.id, None, EventType.GIT_CHANGE, BASE_TIME)
    await record(project.id, None, EventType.GIT_CHANGE, BASE_TIME + timedelta(minutes=5))

    groups = await _groups_for_project(db_session, project.id)
    summaries = sorted(
        (group.activity_type, group.session_id == session_a.id, group.event_count)
        for group in groups
    )
    # Sorted by (activity, session-A-membership, count): session-less
    # git_change group (2 events), session B file_modified (1 event),
    # session A file_modified outside the window (1 event), session A
    # file_modified within the window (2 events), decision (1 event).
    assert summaries == [
        ("change", False, 1),
        ("change", False, 2),
        ("change", True, 1),
        ("change", True, 2),
        ("decision", True, 1),
    ]

    change_groups = [
        group
        for group in groups
        if group.activity_type == "change" and group.session_id == session_a.id
    ]
    assert len(change_groups) == 2
    within_window = next(g for g in change_groups if g.event_count == 2)
    outside_window = next(g for g in change_groups if g.event_count == 1)
    assert within_window.group_key != outside_window.group_key
    assert outside_window.first_event_at == BASE_TIME + timedelta(minutes=240)

    other_groups = await _groups_for_project(db_session, other_project.id)
    assert [group.activity_type for group in other_groups] == ["change"]
    assert other_groups[0].session_id is None

    # Every event belongs to exactly one group and group/project agree.
    member_count = await db_session.scalar(
        select(func.count()).select_from(EventGroupMember)
    )
    assert member_count == 8
    for group in groups + other_groups:
        assert group.event_count >= 1
        mismatches = await db_session.scalar(
            select(func.count())
            .select_from(EventGroupMember)
            .where(
                EventGroupMember.group_id == group.id,
                EventGroupMember.project_id != group.project_id,
            )
        )
        assert mismatches == 0


async def test_grouping_policy_validation_and_activity_mapping() -> None:
    with pytest.raises(Exception, match="window_minutes"):
        extraction_service.GroupingPolicy(window_minutes=-1)
    with pytest.raises(Exception, match="window_minutes"):
        extraction_service.GroupingPolicy(window_minutes=True)  # type: ignore[arg-type]
    policy = extraction_service.GroupingPolicy(window_minutes=0)
    assert policy.window == timedelta(0)
    assert extraction_service.build_grouping_policy(
        Settings(_env_file=None, extraction_group_window_minutes=5)
    ).window == timedelta(minutes=5)
    assert extraction_service.activity_for_event_type("decision_recorded") == "decision"
    assert extraction_service.activity_for_event_type("error_resolved") == "bugfix"
    assert extraction_service.activity_for_event_type("nonsense") == "other"
    assert len(extraction_service.build_group_key(
        uuid.uuid4(), None, "decision", BASE_TIME, uuid.uuid4()
    )) == 40


# --- Classification and deterministic extraction ---------------------------


async def test_extraction_classifies_working_semantic_and_episodic(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Classify")
    session = await _create_session(db_session, project)

    decision_event, _ = await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Use PostgreSQL 17 with pgvector"},
            timestamp=BASE_TIME,
            session_id=session.id,
        ),
    )
    task_event, _ = await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.TASK_COMPLETED,
            payload={"task": "Implement JWT authentication"},
            timestamp=BASE_TIME + timedelta(minutes=5),
            session_id=session.id,
        ),
    )
    error_event, _ = await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.ERROR_ENCOUNTERED,
            payload={"error": "Connection pool exhaustion"},
            timestamp=BASE_TIME + timedelta(minutes=10),
            session_id=session.id,
        ),
    )
    resolved_event, _ = await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.ERROR_RESOLVED,
            payload={
                "error": "Connection pool exhaustion",
                "resolution": "Raised pool size to 20",
            },
            timestamp=BASE_TIME + timedelta(minutes=15),
            session_id=session.id,
        ),
    )

    memories = (
        (
            await db_session.execute(
                select(Memory)
                .where(Memory.project_id == project.id)
                .order_by(Memory.created_at, Memory.id)
            )
        )
        .scalars()
        .all()
    )
    # Deterministic extraction works with no LLM/embedding provider configured.
    settings = Settings(_env_file=None)
    assert settings.llm_provider == "disabled"
    assert settings.embedding_provider == "disabled"
    assert len(memories) == 3

    by_type = {memory.memory_type: memory for memory in memories}
    decision = by_type["decision"]
    task = by_type["task"]
    bugfix = by_type["bugfix"]

    # Classification: durable decisions are semantic, completed tasks are
    # temporary working knowledge, resolved errors are episodic.
    assert decision.category == "semantic"
    assert task.category == "working"
    assert bugfix.category == "episodic"

    for memory in memories:
        assert memory.status == "candidate"
        assert memory.extraction_method == "deterministic"
        assert memory.user_confirmed is False
        assert memory.version == 1
        assert memory.source_session_id == session.id
        assert memory.source_event_id is not None

    assert decision.content == "Use PostgreSQL 17 with pgvector"
    assert decision.confidence == pytest.approx(0.9)
    assert decision.importance == pytest.approx(0.7)
    assert decision.source_event_id == decision_event.id

    assert task.content == "Implement JWT authentication"
    assert task.confidence == pytest.approx(0.7)
    assert task.source_event_id == task_event.id

    assert "Connection pool exhaustion" in bugfix.content
    assert "Raised pool size to 20" in bugfix.content
    assert bugfix.source_event_id == error_event.id

    # Multi-source evidence: the bugfix links both the error and its resolution.
    evidence = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(MemoryEvidence)
                .where(MemoryEvidence.memory_id == bugfix.id)
            )
        ).scalar()
    )
    assert evidence == 2
    bugfix_event_ids = set(
        (
            await db_session.execute(
                select(MemoryEvidence.event_id).where(
                    MemoryEvidence.memory_id == bugfix.id
                )
            )
        ).scalars().all()
    )
    assert bugfix_event_ids == {error_event.id, resolved_event.id}

    # Lifecycle bookkeeping went through the centralized lifecycle service.
    for memory in memories:
        transitions = (
            (
                await db_session.execute(
                    select(func.count())
                    .select_from(MemoryLifecycleTransition)
                    .where(MemoryLifecycleTransition.memory_id == memory.id)
                )
            ).scalar()
        )
        assert transitions == 1
        versions = (
            (
                await db_session.execute(
                    select(func.count())
                    .select_from(MemoryVersion)
                    .where(MemoryVersion.memory_id == memory.id)
                )
            ).scalar()
        )
        assert versions == 1

    runs = (
        (
            await db_session.execute(
                select(ExtractionRun).where(ExtractionRun.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    assert runs
    assert all(run.status == "completed" for run in runs)
    assert all(run.method == "deterministic" for run in runs)
    assert sum(run.created_count for run in runs) == 3


async def test_extracted_candidates_are_candidate_while_explicit_saves_are_active(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "CandidatePolicy")

    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Adopt FastAPI for the HTTP API"},
            timestamp=BASE_TIME,
        ),
    )
    explicit = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="Explicit decision",
            content="We use FastAPI for the HTTP API",
            memory_type=MemoryType.DECISION,
        ),
    )
    assert explicit.status == "active"
    assert explicit.extraction_method == "explicit"
    assert explicit.user_confirmed is True

    extracted = (
        (
            await db_session.execute(
                select(Memory).where(
                    Memory.project_id == project.id,
                    Memory.extraction_method == "deterministic",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(extracted) == 1
    assert extracted[0].status == "candidate"
    assert extracted[0].user_confirmed is False

    # Ordinary retrieval only sees the explicit active memory.
    context = await memory_service.get_project_context(db_session, project.id)
    assert [memory.id for memory in context.memories] == [explicit.id]
    assert context.counts.total_memories == 1
    search = await memory_service.search_memory(db_session, project.id, "FastAPI")
    assert [memory.id for memory in search] == [explicit.id]

    # Specialized retrieval can still ask for candidates explicitly.
    candidates = await memory_service.search_memory(
        db_session, project.id, "FastAPI", statuses=["candidate"]
    )
    assert [memory.id for memory in candidates] == [extracted[0].id]


# --- Auto-activation policy -------------------------------------------------


async def test_auto_activation_policy_configurable_and_evidence_based(
    db_session: AsyncSession,
    no_inline_extraction: None,
) -> None:
    project = await _create_project(db_session, "AutoActivation")

    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Use Redis for caching"},
            timestamp=BASE_TIME,
        ),
    )
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.TASK_COMPLETED,
            payload={"task": "Write the migration"},
            timestamp=BASE_TIME + timedelta(minutes=1),
        ),
    )

    pending = (
        (
            await db_session.execute(
                select(ProcessingJob).where(
                    ProcessingJob.project_id == project.id,
                    ProcessingJob.job_type == extraction_service.EXTRACTION_JOB_TYPE,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(pending) == 2

    result = await extraction_service.process_pending_jobs(
        db_session,
        "worker-activate",
        project_id=project.id,
        limit=5,
        settings=Settings(_env_file=None, auto_activate_deterministic=True),
    )
    assert result.claimed_count == 2
    assert result.completed_count == 2

    memories = (
        (
            await db_session.execute(
                select(Memory).where(Memory.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    by_type = {memory.memory_type: memory for memory in memories}
    # High-confidence deterministic decision (0.9 >= threshold) auto-activates.
    assert by_type["decision"].status == "active"
    # Temporary working task knowledge (0.7) stays a candidate.
    assert by_type["task"].status == "candidate"

    outcome = await db_session.scalar(
        select(ExtractionOutcome).where(
            ExtractionOutcome.memory_id == by_type["decision"].id
        )
    )
    assert outcome is not None
    assert outcome.outcome == "memory_created"
    assert outcome.outcome_metadata["auto_activated"] is True


async def test_auto_activation_disabled_by_default_and_never_from_llm_confidence(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "AutoActivationOff")
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Always candidates by default"},
            timestamp=BASE_TIME,
        ),
    )
    memories = (
        (
            await db_session.execute(
                select(Memory).where(Memory.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(memories) == 1
    assert memories[0].status == "candidate"

    enabled = extraction_service.build_activation_policy(
        Settings(_env_file=None, auto_activate_deterministic=True)
    )
    disabled = extraction_service.build_activation_policy(
        Settings(_env_file=None, auto_activate_deterministic=False)
    )
    assert disabled.enabled is False
    with pytest.raises(Exception, match="min_confidence"):
        extraction_service.ActivationPolicy(enabled=True, min_confidence=1.5)
    with pytest.raises(Exception, match="boolean"):
        extraction_service.ActivationPolicy(enabled="yes")  # type: ignore[arg-type]

    # Policy guards: LLM confidence alone never authorizes activation.
    assert (
        extraction_service.should_auto_activate(
            enabled, method="llm", confidence=0.99, evidence_count=3
        )
        is False
    )
    assert (
        extraction_service.should_auto_activate(
            disabled, method="deterministic", confidence=0.99, evidence_count=3
        )
        is False
    )
    assert (
        extraction_service.should_auto_activate(
            enabled, method="deterministic", confidence=0.99, evidence_count=0
        )
        is False
    )
    assert (
        extraction_service.should_auto_activate(
            enabled, method="deterministic", confidence=0.89, evidence_count=1
        )
        is False
    )
    assert (
        extraction_service.should_auto_activate(
            enabled, method="deterministic", confidence=0.9, evidence_count=1
        )
        is True
    )


# --- Idempotency ------------------------------------------------------------


async def test_idempotent_reprocessing_of_the_same_event_group(
    db_session: AsyncSession,
    no_inline_extraction: None,
) -> None:
    project = await _create_project(db_session, "Idempotent")

    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Idempotent extraction decision"},
            timestamp=BASE_TIME,
        ),
    )
    group = (await _groups_for_project(db_session, project.id))[0]

    first = await extraction_service.process_group(db_session, group.id)
    assert first.idempotent is False
    assert first.created_count == 1

    # Reprocessing the same unchanged group is a no-op.
    second = await extraction_service.process_group(db_session, group.id)
    assert second.idempotent is True
    assert second.run_id == first.run_id
    assert second.created_count == 0
    assert second.created_memory_ids == ()

    runs = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(ExtractionRun)
                .where(ExtractionRun.group_id == group.id)
            )
        ).scalar()
    )
    assert runs == 1
    memories = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(Memory)
                .where(Memory.project_id == project.id)
            )
        ).scalar()
    )
    assert memories == 1
    evidence = (
        (
            await db_session.execute(
                select(func.count()).select_from(MemoryEvidence)
            )
        ).scalar()
    )
    assert evidence == 1

    # A new event grows the group: a new run processes only the new content and
    # the duplicate check prevents re-creating the first memory.
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Idempotent extraction decision"},
            timestamp=BASE_TIME + timedelta(minutes=30),
        ),
    )
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "A brand new durable decision"},
            timestamp=BASE_TIME + timedelta(minutes=40),
        ),
    )
    refreshed = (await _groups_for_project(db_session, project.id))[0]
    assert refreshed.id == group.id
    assert refreshed.event_count == 3

    third = await extraction_service.process_group(db_session, group.id)
    assert third.idempotent is False
    assert third.created_count == 1
    # Both reprocessed copies of the first decision are suppressed as
    # duplicates of the memory created by the first run.
    assert third.duplicate_count == 2

    memories = (
        (
            await db_session.execute(
                select(Memory)
                .where(Memory.project_id == project.id)
                .order_by(Memory.created_at, Memory.id)
            )
        )
        .scalars()
        .all()
    )
    assert {memory.content for memory in memories} == {
        "Idempotent extraction decision",
        "A brand new durable decision",
    }
    duplicate_outcomes = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(ExtractionOutcome)
                .where(ExtractionOutcome.outcome == "duplicate")
            )
        ).scalar()
    )
    assert duplicate_outcomes == 2


async def test_extraction_duplicate_against_explicit_memory(
    db_session: AsyncSession,
    no_inline_extraction: None,
) -> None:
    project = await _create_project(db_session, "DuplicateExplicit")
    await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="Already known",
            content="Use PostgreSQL   for storage",  # different whitespace/case
            memory_type=MemoryType.DECISION,
        ),
    )
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "use postgresql FOR storage"},
            timestamp=BASE_TIME,
        ),
    )
    group = (await _groups_for_project(db_session, project.id))[0]
    result = await extraction_service.process_group(db_session, group.id)
    assert result.created_count == 0
    assert result.duplicate_count == 1

    total = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(Memory)
                .where(Memory.project_id == project.id)
            )
        ).scalar()
    )
    assert total == 1


# --- Quality checks: evidence, project identity, usefulness -----------------


async def test_missing_evidence_rejected_and_non_useful_events_skipped(
    db_session: AsyncSession,
    no_inline_extraction: None,
) -> None:
    project = await _create_project(db_session, "Quality")
    session = await _create_session(db_session, project)

    for event_type in (EventType.SESSION_STARTED, EventType.TASK_STARTED):
        await event_service.record_event(
            db_session,
            _event(
                project.id,
                event_type=event_type,
                payload={"detail": "not useful on its own"},
                timestamp=BASE_TIME,
                session_id=session.id,
            ),
        )
    # Extractable types but with no usable text -> rejected.
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={},
            timestamp=BASE_TIME + timedelta(minutes=1),
            session_id=session.id,
        ),
    )
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.TASK_COMPLETED,
            payload={"task": "   "},
            timestamp=BASE_TIME + timedelta(minutes=2),
            session_id=session.id,
        ),
    )
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.FILE_MODIFIED,
            payload={"file_path": "src/a.py"},
            timestamp=BASE_TIME + timedelta(minutes=3),
            session_id=session.id,
        ),
    )

    groups = await _groups_for_project(db_session, project.id)
    # session (session_started), decision (decision_recorded), task
    # (task_started/task_completed) and change (file_modified) activities form
    # separate groups.
    by_activity = {group.activity_type: group for group in groups}
    assert set(by_activity) == {"session", "decision", "task", "change"}

    total_memories = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(Memory)
                .where(Memory.project_id == project.id)
            )
        ).scalar()
    )
    assert total_memories == 0

    for activity, group in by_activity.items():
        result = await extraction_service.process_group(db_session, group.id)
        assert result.created_count == 0
        if activity == "task":
            assert result.rejected_count == 1
            assert result.skipped_count == 1
        elif activity == "decision":
            assert result.rejected_count == 1
            assert result.skipped_count == 0
        else:
            assert result.skipped_count >= 1
        assert result.rejected_count + result.skipped_count >= 1

    rejected = (
        (
            await db_session.execute(
                select(ExtractionOutcome)
                .where(ExtractionOutcome.outcome == "rejected")
                .order_by(ExtractionOutcome.created_at)
            )
        )
        .scalars()
        .all()
    )
    assert len(rejected) == 2
    assert all(outcome.reason == "missing_evidence" for outcome in rejected)
    assert all(outcome.memory_id is None for outcome in rejected)

    memories = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(Memory)
                .where(Memory.project_id == project.id)
            )
        ).scalar()
    )
    assert memories == 0


async def test_project_mismatch_membership_is_rejected(
    db_session: AsyncSession,
    no_inline_extraction: None,
) -> None:
    project = await _create_project(db_session, "MismatchA")
    other_project = await _create_project(db_session, "MismatchB")

    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Legitimate project decision"},
            timestamp=BASE_TIME,
        ),
    )
    # A foreign event recorded outside the grouping pipeline (as if written by
    # a buggy or malicious writer directly into the other project).
    claude_id = (
        (
            await db_session.execute(
                select(Agent.id).where(Agent.name == "claude")
            )
        ).scalar()
    )
    foreign_event = Event(
        event_id=f"evt_foreign_{uuid.uuid4().hex[:8]}",
        project_id=other_project.id,
        agent_id=claude_id,
        event_type=EventType.DECISION_RECORDED.value,
        payload={"decision": "Foreign decision that must not leak"},
        timestamp=BASE_TIME + timedelta(minutes=1),
    )
    db_session.add(foreign_event)
    await db_session.commit()
    group = (await _groups_for_project(db_session, project.id))[0]

    # Simulate corrupted membership: the other project's event is (buggy or
    # malicious) part of this project's group.
    db_session.add(
        EventGroupMember(
            group_id=group.id,
            event_id=foreign_event.id,
            project_id=other_project.id,
        )
    )
    await db_session.commit()

    result = await extraction_service.process_group(db_session, group.id)
    assert result.created_count == 1
    assert result.rejected_count == 1

    memories = (
        (
            await db_session.execute(
                select(Memory).where(Memory.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    assert [memory.content for memory in memories] == [
        "Legitimate project decision"
    ]

    rejected = (
        (
            await db_session.execute(
                select(ExtractionOutcome).where(
                    ExtractionOutcome.outcome == "rejected",
                    ExtractionOutcome.event_id == foreign_event.id,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rejected) == 1
    assert "another project" in rejected[0].reason

    other_memories = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(Memory)
                .where(Memory.project_id == other_project.id)
            )
        ).scalar()
    )
    assert other_memories == 0


# --- Redaction --------------------------------------------------------------


async def test_redaction_before_persistence(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "RedactExtraction")
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={
                "decision": f"Store tokens via api_key={SECRET} password=hunter2"
            },
            timestamp=BASE_TIME,
        ),
    )

    memory = (
        (
            await db_session.execute(
                select(Memory).where(Memory.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )[0]
    assert memory.status == "candidate"
    assert SECRET not in memory.content
    assert "hunter2" not in memory.content
    assert REDACTED in memory.content

    evidence = (
        (
            await db_session.execute(
                select(MemoryEvidence).where(MemoryEvidence.memory_id == memory.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(evidence) == 1
    assert SECRET not in (evidence[0].quote or "")
    assert "hunter2" not in (evidence[0].quote or "")
    assert REDACTED in (evidence[0].quote or "")

    outcome = await db_session.scalar(
        select(ExtractionOutcome).where(
            ExtractionOutcome.memory_id == memory.id
        )
    )
    assert outcome is not None
    assert outcome.title is not None
    assert SECRET not in outcome.title
    assert "hunter2" not in outcome.title

    transition = await db_session.scalar(
        select(MemoryLifecycleTransition).where(
            MemoryLifecycleTransition.memory_id == memory.id
        )
    )
    assert transition is not None
    assert transition.transition_metadata["group_id"] is not None
    assert SECRET not in str(transition.transition_metadata)


# --- Durable jobs and failure isolation --------------------------------------


async def test_record_event_enqueues_extraction_job_transactionally(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Transactional")
    event, created = await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Transactional enqueue"},
            timestamp=BASE_TIME,
        ),
    )
    assert created is True

    jobs = (
        (
            await db_session.execute(
                select(ProcessingJob).where(
                    ProcessingJob.project_id == project.id,
                    ProcessingJob.job_type == extraction_service.EXTRACTION_JOB_TYPE,
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(jobs) == 1
    assert jobs[0].payload["event_id"] == str(event.id)
    assert jobs[0].payload["activity_type"] == "decision"
    assert jobs[0].deduplication_key is not None
    assert jobs[0].deduplication_key.startswith("group:")
    # The inline post-commit trigger processed the job deterministically.
    assert jobs[0].status == "completed"
    assert jobs[0].processing_finished_at is not None

    # A duplicate event submission is idempotent: no extra group, job or work.
    duplicate, created_duplicate = await event_service.record_event(
        db_session,
        EventCreate(
            event_id=event.event_id,
            project_id=project.id,
            agent="claude",
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Transactional enqueue"},
            timestamp=BASE_TIME,
        ),
    )
    assert created_duplicate is False
    assert duplicate.id == event.id
    job_count = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(ProcessingJob)
                .where(ProcessingJob.project_id == project.id)
            )
        ).scalar()
    )
    assert job_count == 1


async def test_event_recording_survives_extraction_failures(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await _create_project(db_session, "Isolation")
    data = _event(
        project.id,
        event_type=EventType.DECISION_RECORDED,
        payload={"decision": "Survives extraction failures"},
        timestamp=BASE_TIME,
    )

    # 1. Grouping failure: the event is still recorded.
    async def _boom_group(*args: object, **kwargs: object) -> None:
        raise RuntimeError("grouping exploded")

    monkeypatch.setattr(
        extraction_service, "assign_event_to_group", _boom_group, raising=True
    )
    event, created = await event_service.record_event(db_session, data)
    assert created is True
    assert event.event_id == data.event_id
    groups = await _groups_for_project(db_session, project.id)
    assert groups == []
    monkeypatch.undo()

    # 2. Enqueue failure: the event is still recorded, and the savepoint rolls
    #    back the whole extraction bookkeeping (group and job) with it.
    data_two = _event(
        project.id,
        event_type=EventType.DECISION_RECORDED,
        payload={"decision": "Survives enqueue failures"},
        timestamp=BASE_TIME + timedelta(minutes=5),
    )

    async def _boom_enqueue(*args: object, **kwargs: object) -> None:
        raise RuntimeError("enqueue exploded")

    monkeypatch.setattr(
        processing_job_service, "enqueue_job", _boom_enqueue, raising=True
    )
    event_two, created_two = await event_service.record_event(db_session, data_two)
    assert created_two is True
    monkeypatch.undo()
    groups = await _groups_for_project(db_session, project.id)
    assert groups == []
    job_count = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(ProcessingJob)
                .where(ProcessingJob.project_id == project.id)
            )
        ).scalar()
    )
    assert job_count == 0

    # 3. Inline trigger failure: the event is recorded and the durable job
    #    survives for a later worker.
    data_three = _event(
        project.id,
        event_type=EventType.DECISION_RECORDED,
        payload={"decision": "Survives trigger failures"},
        timestamp=BASE_TIME + timedelta(minutes=10),
    )

    async def _boom_trigger(*args: object, **kwargs: object) -> None:
        raise RuntimeError("trigger exploded")

    monkeypatch.setattr(
        extraction_service, "run_inline_extraction", _boom_trigger, raising=True
    )
    event_three, created_three = await event_service.record_event(db_session, data_three)
    assert created_three is True
    assert event_three.event_id == data_three.event_id
    monkeypatch.undo()
    pending = (
        (
            await db_session.execute(
                select(ProcessingJob).where(
                    ProcessingJob.project_id == project.id,
                    ProcessingJob.status == "pending",
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(pending) == 1

    # 4. Extraction processing failure inside the worker: the job records the
    #    redacted error and schedules a retry; the event itself is untouched.
    data_four = _event(
        project.id,
        event_type=EventType.DECISION_RECORDED,
        payload={"decision": "Survives processing failures"},
        timestamp=BASE_TIME + timedelta(minutes=15),
    )

    async def _boom_process(*args: object, **kwargs: object) -> None:
        raise RuntimeError("processing exploded")

    monkeypatch.setattr(
        extraction_service, "process_group", _boom_process, raising=True
    )
    event_four, created_four = await event_service.record_event(db_session, data_four)
    assert created_four is True
    assert event_four.event_id == data_four.event_id
    monkeypatch.undo()

    failed_or_retrying = (
        (
            await db_session.execute(
                select(ProcessingJob).where(
                    ProcessingJob.project_id == project.id,
                    ProcessingJob.status.in_(["pending", "failed"]),
                    ProcessingJob.last_error.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    # The inline batch also picks up the job left over from the failed trigger.
    assert len(failed_or_retrying) == 2
    for job in failed_or_retrying:
        assert "processing exploded" in (job.last_error or "")
        assert job.status == "pending"
        assert job.retry_count == 1
        assert job.next_retry_at is not None

    events = (
        (
            await db_session.execute(
                select(func.count())
                .select_from(Event)
                .where(Event.project_id == project.id)
            )
        ).scalar()
    )
    assert events == 4


async def test_worker_fail_job_on_invalid_payload_and_missing_group(
    db_session: AsyncSession,
    no_inline_extraction: None,
) -> None:
    project = await _create_project(db_session, "BadPayload")
    group = EventGroup(
        project_id=project.id,
        group_key="bad-payload-group",
        activity_type="decision",
        first_event_at=BASE_TIME,
        last_event_at=BASE_TIME,
    )
    db_session.add(group)
    await db_session.commit()

    bad_payload_job, _ = await processing_job_service.enqueue_job(
        db_session,
        processing_job_service.ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.EXTRACTION_JOB_TYPE,
            payload={"event_id": "evt_missing_group"},
            deduplication_key="bad-payload",
        ),
    )
    missing_group_job, _ = await processing_job_service.enqueue_job(
        db_session,
        processing_job_service.ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.EXTRACTION_JOB_TYPE,
            payload={"group_id": str(uuid.uuid4())},
            deduplication_key="missing-group",
        ),
    )

    result = await extraction_service.process_pending_jobs(
        db_session, "worker-bad-payload", project_id=project.id, limit=5
    )
    assert result.claimed_count == 2
    assert result.completed_count == 0
    assert result.failed_count == 2
    assert sorted(result.failed_job_ids) == sorted(
        [bad_payload_job.id, missing_group_job.id]
    )

    for job_id in (bad_payload_job.id, missing_group_job.id):
        stored = await processing_job_service.get_job(db_session, job_id)
        assert stored.status == "failed"
        assert stored.last_error is not None
        assert stored.next_retry_at is None

    # The legitimate group job still processes normally afterwards.
    await event_service.record_event(
        db_session,
        _event(
            project.id,
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Valid after bad payloads"},
            timestamp=BASE_TIME,
        ),
    )
    good = await extraction_service.process_pending_jobs(
        db_session, "worker-good", project_id=project.id, limit=5
    )
    assert good.completed_count == 1
    assert len(good.created_memory_ids) == 1
