from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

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
    MemoryRelation,
    MemoryVersion,
    OPENCODE_AGENT_ID,
    ProcessingJob,
    Project,
    Session,
)

EXPECTED_TABLES = {
    "projects",
    "agents",
    "sessions",
    "events",
    "memories",
    "memory_evidence",
    "memory_lifecycle_transitions",
    "memory_versions",
    "memory_relations",
    "processing_jobs",
    "event_groups",
    "event_group_members",
    "extraction_runs",
    "extraction_outcomes",
    "memory_conflicts",
}


async def _get_agent(session: AsyncSession, name: str = "claude") -> Agent:
    agent = await session.scalar(select(Agent).where(Agent.name == name))
    assert agent is not None, f"Seeded agent {name!r} is missing"
    return agent


async def _create_project(session: AsyncSession, name: str = "Demo") -> Project:
    project = Project(name=name, root_path=f"/tmp/{name.lower()}")
    session.add(project)
    await session.commit()
    await session.refresh(project)
    return project


async def test_all_tables_extension_and_seed_agents_exist(db_session: AsyncSession) -> None:
    tables = set(
        (
            await db_session.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        ).scalars()
    )
    assert EXPECTED_TABLES <= tables
    assert "alembic_version" in tables

    extension_version = await db_session.scalar(
        text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    )
    assert extension_version is not None

    agent_names = (
        await db_session.execute(select(Agent.name).order_by(Agent.name))
    ).scalars().all()
    assert list(agent_names) == ["claude", "codex", "opencode"]


async def test_project_session_event_jsonb_roundtrip(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "Roundtrip")
    assert isinstance(project.id, uuid.UUID)
    assert project.created_at is not None
    assert project.updated_at is not None

    claude = await _get_agent(db_session, "claude")
    session_row = Session(
        project_id=project.id,
        agent_id=claude.id,
        external_session_id="ext-123",
        session_metadata={"cwd": "/tmp/roundtrip", "nested": {"attempt": 2}},
    )
    db_session.add(session_row)
    await db_session.commit()
    await db_session.refresh(session_row)
    assert session_row.id != project.id
    assert session_row.session_metadata == {
        "cwd": "/tmp/roundtrip",
        "nested": {"attempt": 2},
    }

    event = Event(
        event_id="evt_roundtrip_1",
        project_id=project.id,
        session_id=session_row.id,
        agent_id=claude.id,
        event_type="task_completed",
        payload={
            "task": "Implemented JWT authentication",
            "files_changed": ["src/auth.js", "src/middleware.js"],
        },
        timestamp=datetime.now(timezone.utc),
    )
    db_session.add(event)
    await db_session.commit()
    await db_session.refresh(event)
    assert event.payload["files_changed"] == ["src/auth.js", "src/middleware.js"]
    assert event.timestamp.tzinfo is not None


async def test_duplicate_event_id_is_rejected(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "Dedup")
    claude = await _get_agent(db_session, "claude")
    base_kwargs = dict(
        event_id="evt_dup_1",
        project_id=project.id,
        agent_id=claude.id,
        event_type="task_completed",
        payload={"task": "first"},
        timestamp=datetime.now(timezone.utc),
    )
    db_session.add(Event(**base_kwargs))
    await db_session.commit()

    db_session.add(Event(**{**base_kwargs, "payload": {"task": "second"}}))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    count = await db_session.scalar(
        select(func.count()).select_from(Event).where(Event.event_id == "evt_dup_1")
    )
    assert count == 1


async def test_session_external_id_unique_with_nulls_allowed(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Sessions")
    codex = await _get_agent(db_session, "codex")
    project_id, codex_id = project.id, codex.id

    first = Session(project_id=project_id, agent_id=codex_id, external_session_id="same")
    db_session.add(first)
    await db_session.commit()

    db_session.add(
        Session(project_id=project_id, agent_id=codex_id, external_session_id="same")
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # PostgreSQL treats NULLs as distinct in unique constraints.
    db_session.add_all(
        [
            Session(project_id=project_id, agent_id=codex_id, external_session_id=None)
            for _ in range(2)
        ]
    )
    await db_session.commit()


async def test_project_root_path_unique(db_session: AsyncSession) -> None:
    await _create_project(db_session, "UniquePath")

    db_session.add(Project(name="Other", root_path="/tmp/uniquepath"))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_memory_embedding_optional_and_vector_roundtrip(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Vectors")

    plain = Memory(
        project_id=project.id,
        title="No embedding",
        content="Phase 1 memories have no embeddings.",
        memory_type="note",
    )
    with_embedding = Memory(
        project_id=project.id,
        title="With embedding",
        content="Prepared for Phase 2 semantic search.",
        memory_type="architecture",
        embedding=[0.1] * 1536,
    )
    db_session.add_all([plain, with_embedding])
    await db_session.commit()
    await db_session.refresh(plain)
    await db_session.refresh(with_embedding)

    assert plain.embedding is None
    assert with_embedding.embedding is not None
    assert len(with_embedding.embedding) == 1536
    assert float(with_embedding.embedding[0]) == pytest.approx(0.1, abs=1e-6)


async def test_memory_version_and_relation_constraints(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Constraints")
    memory_a = Memory(project_id=project.id, title="A", content="A content", memory_type="note")
    memory_b = Memory(project_id=project.id, title="B", content="B content", memory_type="note")
    db_session.add_all([memory_a, memory_b])
    await db_session.commit()
    memory_a_id, memory_b_id = memory_a.id, memory_b.id

    version = MemoryVersion(
        memory_id=memory_a_id,
        version=1,
        title="A",
        content="A content",
        memory_type="note",
    )
    db_session.add(version)
    await db_session.commit()

    db_session.add(
        MemoryVersion(
            memory_id=memory_a_id,
            version=1,
            title="duplicate",
            content="duplicate",
            memory_type="note",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    db_session.add(
        MemoryRelation(
            from_memory_id=memory_a_id,
            to_memory_id=memory_a_id,
            relation_type="related_to",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    db_session.add(
        MemoryRelation(
            from_memory_id=memory_a_id,
            to_memory_id=memory_b_id,
            relation_type="related_to",
        )
    )
    await db_session.commit()

    db_session.add(
        MemoryRelation(
            from_memory_id=memory_a_id,
            to_memory_id=memory_b_id,
            relation_type="related_to",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_foreign_keys_are_enforced(db_session: AsyncSession) -> None:
    claude = await _get_agent(db_session, "claude")
    db_session.add(
        Event(
            event_id="evt_missing_project",
            project_id=uuid.uuid4(),
            agent_id=claude.id,
            event_type="task_started",
            payload={},
            timestamp=datetime.now(timezone.utc),
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_deleting_project_cascades_to_related_records(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Cascade")
    claude = await _get_agent(db_session, "claude")

    session_row = Session(project_id=project.id, agent_id=claude.id)
    db_session.add(session_row)
    await db_session.commit()

    event = Event(
        event_id="evt_cascade_1",
        project_id=project.id,
        session_id=session_row.id,
        agent_id=claude.id,
        event_type="decision_recorded",
        payload={"decision": "Use PostgreSQL"},
        timestamp=datetime.now(timezone.utc),
    )
    db_session.add(event)
    await db_session.commit()

    memory_a = Memory(
        project_id=project.id,
        title="Decision A",
        content="Use PostgreSQL",
        memory_type="decision",
        source_agent_id=claude.id,
        source_event_id=event.id,
    )
    memory_b = Memory(
        project_id=project.id,
        title="Decision B",
        content="Use pgvector later",
        memory_type="decision",
    )
    db_session.add_all([memory_a, memory_b])
    await db_session.commit()

    db_session.add(
        MemoryVersion(
            memory_id=memory_a.id,
            version=1,
            title=memory_a.title,
            content=memory_a.content,
            memory_type=memory_a.memory_type,
        )
    )
    db_session.add(
        MemoryRelation(
            from_memory_id=memory_a.id,
            to_memory_id=memory_b.id,
            relation_type="related_to",
        )
    )
    await db_session.commit()

    await db_session.delete(project)
    await db_session.commit()

    for model in (Session, Event, Memory, MemoryVersion, MemoryRelation):
        remaining = await db_session.scalar(select(func.count()).select_from(model))
        assert remaining == 0, f"{model.__name__} rows survived project deletion"

    # Agents are global reference data and must not be removed.
    agent_count = await db_session.scalar(select(func.count()).select_from(Agent))
    assert agent_count == 3


async def test_phase2_memory_defaults_constraints_and_search_vector(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Phase2Defaults")
    project_id = project.id
    assert project.memory_revision == 0

    memory = Memory(
        project_id=project_id,
        title="JWT authentication",
        content="Use PostgreSQL full text search for tokens",
        memory_type="architecture",
        category="semantic",
        embedding_provider="test",
        embedding_model="test-model",
    )
    db_session.add(memory)
    await db_session.commit()
    await db_session.refresh(memory)

    assert memory.status == "active"
    assert memory.confidence == 1.0
    assert memory.importance == 0.5
    assert memory.extraction_method == "explicit"
    assert memory.user_confirmed is True
    assert memory.version == 1
    assert memory.deleted_at is None
    assert memory.purge_after is None
    assert memory.embedding_provider == "test"
    assert memory.embedding_model == "test-model"
    assert memory.search_vector is not None
    memory_id = memory.id
    matches = await db_session.scalar(
        select(func.count())
        .select_from(Memory)
        .where(
            Memory.id == memory_id,
            text("search_vector @@ websearch_to_tsquery('english', 'PostgreSQL')"),
        )
    )
    assert matches == 1

    invalid_memories = [
        {"category": "unknown"},
        {"status": "deleted"},
        {"confidence": 1.1},
        {"confidence": -0.1},
        {"importance": 1.1},
        {"importance": -0.1},
        {"extraction_method": "backfill"},
        {"version": 0},
    ]
    for overrides in invalid_memories:
        db_session.add(
            Memory(
                project_id=project_id,
                title="Invalid",
                content="Invalid",
                memory_type="note",
                **overrides,
            )
        )
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()

    invalid_version = MemoryVersion(
        memory_id=memory_id,
        version=2,
        title="Invalid",
        content="Invalid",
        memory_type="note",
        status="deleted",
    )
    db_session.add(invalid_version)
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_phase2_evidence_and_lifecycle_models(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Phase2Provenance")
    project_id = project.id
    claude = await _get_agent(db_session, "claude")
    agent_id = claude.id
    session_row = Session(project_id=project_id, agent_id=agent_id)
    db_session.add(session_row)
    await db_session.commit()
    session_id = session_row.id

    event = Event(
        event_id="evt_phase2_evidence_1",
        project_id=project_id,
        session_id=session_id,
        agent_id=agent_id,
        event_type="decision_recorded",
        payload={"decision": "Use FastAPI"},
        timestamp=datetime.now(timezone.utc),
    )
    memory = Memory(
        project_id=project_id,
        title="FastAPI",
        content="Use FastAPI",
        memory_type="decision",
        source_agent_id=agent_id,
        source_session_id=session_id,
    )
    db_session.add_all([event, memory])
    await db_session.commit()
    event_id = event.id
    external_event_id = event.event_id
    memory_id = memory.id

    evidence = MemoryEvidence(
        memory_id=memory_id,
        project_id=project_id,
        event_id=event_id,
        event_external_id=external_event_id,
        source_session_id=session_id,
        source_agent_id=agent_id,
        evidence_type="explicit",
        quote="Use FastAPI",
        evidence_metadata={"channel": "test"},
    )
    transition = MemoryLifecycleTransition(
        memory_id=memory_id,
        project_id=project_id,
        action="create",
        from_status=None,
        to_status="active",
        actor="test",
        memory_version=1,
        memory_title=memory.title,
        transition_metadata={"source": "test"},
    )
    db_session.add_all([evidence, transition])
    await db_session.commit()
    await db_session.refresh(evidence)
    await db_session.refresh(transition)
    transition_id = transition.id

    assert evidence.memory_id == memory_id
    assert evidence.event_external_id == external_event_id
    assert evidence.evidence_metadata == {"channel": "test"}
    assert transition.memory_id == memory_id
    assert transition.transition_metadata == {"source": "test"}

    # The same evidence type for the same memory/event is rejected, including
    # NULL-event evidence (NULLS NOT DISTINCT).
    db_session.add(
        MemoryEvidence(
            memory_id=memory_id,
            project_id=project_id,
            event_id=event_id,
            evidence_type="explicit",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    db_session.add_all(
        [
            MemoryEvidence(
                memory_id=memory_id,
                project_id=project_id,
                event_id=None,
                evidence_type="note",
            ),
            MemoryEvidence(
                memory_id=memory_id,
                project_id=project_id,
                event_id=None,
                evidence_type="note",
            ),
        ]
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    assert OPENCODE_AGENT_ID == "00000000-0000-4000-8000-000000000003"
    opencode = await _get_agent(db_session, "opencode")
    assert str(opencode.id) == OPENCODE_AGENT_ID

    # Deleting a memory preserves the append-only transition via SET NULL.
    stored_memory = await db_session.get(Memory, memory_id)
    assert stored_memory is not None
    await db_session.delete(stored_memory)
    await db_session.commit()
    remaining = await db_session.get(MemoryLifecycleTransition, transition_id)
    assert remaining is not None
    assert remaining.memory_id is None
    assert remaining.memory_title == "FastAPI"


async def test_processing_job_model_defaults_constraints_and_dedup(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "ProcessingJobs")
    project_id = project.id
    job = ProcessingJob(
        project_id=project_id,
        job_type="extract_events",
        payload={"event_id": "evt_1"},
        deduplication_key="event:evt_1",
    )
    db_session.add(job)
    # Multiple jobs without a deduplication key are allowed.
    db_session.add_all(
        [
            ProcessingJob(
                project_id=project_id,
                job_type="extract_events",
                payload={"sequence": 1},
            ),
            ProcessingJob(
                project_id=project_id,
                job_type="extract_events",
                payload={"sequence": 2},
            ),
        ]
    )
    await db_session.commit()
    await db_session.refresh(job)
    assert job.status == "pending"
    assert job.attempts == 0
    assert job.retry_count == 0
    assert job.max_attempts == 3
    assert job.last_error is None
    assert job.next_retry_at is None
    assert job.processing_started_at is None
    assert job.processing_finished_at is None
    assert job.worker_id is None
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert job.payload == {"event_id": "evt_1"}

    # Deduplication keys are unique within a project.
    db_session.add(
        ProcessingJob(
            project_id=project_id,
            job_type="extract_events",
            deduplication_key="event:evt_1",
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # The same key may be used independently by another project.
    other_project = await _create_project(db_session, "ProcessingJobsOther")
    db_session.add(
        ProcessingJob(
            project_id=other_project.id,
            job_type="extract_events",
            deduplication_key="event:evt_1",
        )
    )
    await db_session.commit()

    invalid_jobs = [
        ProcessingJob(project_id=project_id, job_type="bad_status", status="unknown"),
        ProcessingJob(
            project_id=project_id, job_type="zero_attempts", max_attempts=0
        ),
        ProcessingJob(
            project_id=project_id, job_type="negative_attempts", attempts=-1
        ),
        ProcessingJob(
            project_id=project_id,
            job_type="attempts_over_max",
            attempts=4,
            max_attempts=3,
        ),
        ProcessingJob(
            project_id=project_id,
            job_type="negative_retries",
            retry_count=-1,
        ),
        ProcessingJob(
            project_id=project_id,
            job_type="long_error",
            last_error="x" * 2001,
        ),
    ]
    for invalid_job in invalid_jobs:
        db_session.add(invalid_job)
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()

    # Deleting a project cascades its processing jobs.
    await db_session.execute(delete(Project).where(Project.id == project_id))
    await db_session.commit()
    remaining_jobs = await db_session.scalar(
        select(func.count())
        .select_from(ProcessingJob)
        .where(ProcessingJob.project_id == project_id)
    )
    assert remaining_jobs == 0


async def test_event_group_membership_run_and_outcome_models(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Extraction")
    project_id = project.id
    claude = await _get_agent(db_session, "claude")
    claude_id = claude.id
    session_row = Session(project_id=project_id, agent_id=claude_id)
    db_session.add(session_row)
    await db_session.commit()
    session_row_id = session_row.id

    event_timestamp = datetime.now(timezone.utc)
    event = Event(
        event_id="evt_group_model_1",
        project_id=project_id,
        session_id=session_row_id,
        agent_id=claude_id,
        event_type="decision_recorded",
        payload={"decision": "Use PostgreSQL"},
        timestamp=event_timestamp,
    )
    db_session.add(event)
    await db_session.commit()
    event_id = event.id

    group = EventGroup(
        project_id=project_id,
        session_id=session_row_id,
        agent_id=claude_id,
        group_key="key-1",
        activity_type="decision",
        event_count=1,
        first_event_at=event_timestamp,
        last_event_at=event_timestamp,
    )
    db_session.add(group)
    await db_session.commit()
    group_id = group.id
    assert group.event_count == 1

    # Group keys are unique per project but reusable across projects.
    db_session.add(
        EventGroup(
            project_id=project_id,
            group_key="key-1",
            activity_type="decision",
            first_event_at=event_timestamp,
            last_event_at=event_timestamp,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
    other_project = await _create_project(db_session, "ExtractionOther")
    other_project_id = other_project.id
    db_session.add(
        EventGroup(
            project_id=other_project_id,
            group_key="key-1",
            activity_type="decision",
            first_event_at=event_timestamp,
            last_event_at=event_timestamp,
        )
    )
    await db_session.commit()

    # One event belongs to at most one group; membership is unique per group.
    db_session.add(
        EventGroupMember(group_id=group_id, event_id=event_id, project_id=project_id)
    )
    await db_session.commit()
    db_session.add(
        EventGroupMember(group_id=group_id, event_id=event_id, project_id=project_id)
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    second_event = Event(
        event_id="evt_group_model_2",
        project_id=project_id,
        agent_id=claude_id,
        event_type="task_started",
        payload={},
        timestamp=event_timestamp,
    )
    db_session.add(second_event)
    await db_session.commit()
    second_event_id = second_event.id

    # A different event may join the same group...
    db_session.add(
        EventGroupMember(
            group_id=group_id, event_id=second_event_id, project_id=project_id
        )
    )
    await db_session.commit()

    # ...but one event can never belong to two groups.
    second_group = EventGroup(
        project_id=project_id,
        group_key="key-2",
        activity_type="decision",
        first_event_at=event_timestamp,
        last_event_at=event_timestamp,
    )
    db_session.add(second_group)
    await db_session.commit()
    second_group_id = second_group.id
    db_session.add(
        EventGroupMember(
            group_id=second_group_id, event_id=event_id, project_id=project_id
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Extraction runs are idempotent per (group, run_key).
    run = ExtractionRun(
        group_id=group_id,
        project_id=project_id,
        run_key="run-key-1",
        status="completed",
        covered_event_count=2,
        started_at=event_timestamp,
        finished_at=event_timestamp,
    )
    db_session.add(run)
    await db_session.commit()
    run_id = run.id
    db_session.add(
        ExtractionRun(
            group_id=group_id,
            project_id=project_id,
            run_key="run-key-1",
            status="failed",
            started_at=event_timestamp,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    memory = Memory(
        project_id=project_id,
        title="Decision",
        content="Use PostgreSQL",
        memory_type="decision",
    )
    db_session.add(memory)
    await db_session.commit()
    memory_id = memory.id

    outcome = ExtractionOutcome(
        run_id=run_id,
        group_id=group_id,
        project_id=project_id,
        outcome="memory_created",
        memory_id=memory_id,
        event_id=event_id,
        title="Decision: Use PostgreSQL",
        category="semantic",
        memory_type="decision",
        confidence=0.9,
        outcome_metadata={"auto_activated": False},
    )
    db_session.add(outcome)
    await db_session.commit()
    await db_session.refresh(outcome)
    assert outcome.outcome_metadata == {"auto_activated": False}

    invalid_rows = [
        ExtractionRun(
            group_id=group_id,
            project_id=project_id,
            run_key="bad-method",
            method="heuristic",
            status="completed",
            started_at=event_timestamp,
        ),
        ExtractionRun(
            group_id=group_id,
            project_id=project_id,
            run_key="bad-status",
            status="queued",
            started_at=event_timestamp,
        ),
        ExtractionRun(
            group_id=group_id,
            project_id=project_id,
            run_key="bad-count",
            status="completed",
            created_count=-1,
            started_at=event_timestamp,
        ),
        ExtractionRun(
            group_id=group_id,
            project_id=project_id,
            run_key="bad-error",
            status="failed",
            error="x" * 2001,
            started_at=event_timestamp,
        ),
        ExtractionOutcome(
            run_id=run_id,
            group_id=group_id,
            project_id=project_id,
            outcome="activated",
        ),
    ]
    for invalid_row in invalid_rows:
        db_session.add(invalid_row)
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()

    # Deleting the project cascades groups, membership, runs and outcomes
    # (the other project's reusable group key is untouched).
    await db_session.execute(delete(Project).where(Project.id == project_id))
    await db_session.commit()
    for model in (EventGroup, EventGroupMember, ExtractionRun, ExtractionOutcome):
        remaining = await db_session.scalar(
            select(func.count()).select_from(model).where(model.project_id == project_id)
        )
        assert remaining == 0, f"{model.__name__} rows survived project deletion"
    other_group_count = await db_session.scalar(
        select(func.count())
        .select_from(EventGroup)
        .where(EventGroup.project_id == other_project_id)
    )
    assert other_group_count == 1
