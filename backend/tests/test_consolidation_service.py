"""Memory consolidation (Milestone 9), against real PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.database.models import (
    Agent,
    Event,
    Memory,
    MemoryEvidence,
    MemoryRelation,
    MemoryVersion,
    Project,
)
from app.schemas.memory import MemoryCreate, MemoryType, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.services import (
    conflict_service,
    consolidation_service,
    lifecycle_service,
    memory_service,
    project_service,
)
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

FASTAPI = "Backend uses FastAPI."
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _project(session: AsyncSession) -> uuid.UUID:
    suffix = uuid.uuid4().hex[:8]
    project = await project_service.create_project(
        session,
        ProjectCreate(name=f"merge-{suffix}", root_path=f"/tmp/merge-{suffix}"),
    )
    return project.id


async def _memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    content: str = FASTAPI,
    *,
    title: str = "Stack",
    memory_type: str = "architecture",
    category: str = "semantic",
    status: str = "active",
    confirmed: bool = False,
    method: str = "deterministic",
    at: datetime = START,
    events: int = 0,
) -> uuid.UUID:
    """Insert an extracted-style memory with ``events`` evidence rows."""
    memory = Memory(
        project_id=project_id,
        title=title,
        content=content,
        memory_type=memory_type,
        category=category,
        status=status,
        confidence=0.7,
        importance=0.5,
        extraction_method=method,
        user_confirmed=confirmed,
        created_at=at,
    )
    await lifecycle_service.initialize_memory(session, memory, actor="test")
    agent = await session.scalar(select(Agent).where(Agent.name == "claude"))
    for _ in range(events):
        event = Event(
            event_id=uuid.uuid4().hex,
            project_id=project_id,
            agent_id=agent.id,
            event_type="decision_made",
            payload={},
            timestamp=at,
        )
        session.add(event)
        await session.flush()
        session.add(
            MemoryEvidence(
                memory_id=memory.id,
                project_id=project_id,
                event_id=event.id,
                event_external_id=event.event_id,
                source_agent_id=agent.id,
                evidence_type="extraction",
                quote=content,
            )
        )
    await session.commit()
    return memory.id


async def _load(session: AsyncSession, memory_id: uuid.UUID) -> Memory:
    return await session.scalar(
        select(Memory)
        .where(Memory.id == memory_id)
        .execution_options(populate_existing=True)
    )


async def _count(session: AsyncSession, model, *where) -> int:
    return await session.scalar(select(func.count()).select_from(model).where(*where))


async def _revision(session: AsyncSession, project_id: uuid.UUID) -> int:
    return await session.scalar(
        select(Project.memory_revision).where(Project.id == project_id)
    )


async def test_rephrasings_are_grouped_and_consolidated(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    ids = [
        await _memory(
            db_session,
            project_id,
            content,
            title="FastAPI",
            events=1,
            at=START + timedelta(days=day),
        )
        for day, content in enumerate(
            (
                FASTAPI,
                "The server is built with FastAPI.",
                "FastAPI is used for backend development.",
            )
        )
    ]
    await _memory(db_session, project_id, "The frontend uses React.", title="React")

    groups = await consolidation_service.find_consolidation_groups(
        db_session, project_id
    )
    assert [set(group.memory_ids) for group in groups] == [set(ids)]

    before = await _revision(db_session, project_id)
    result = await consolidation_service.consolidate_memories(
        db_session, project_id, ids, expected_versions=groups[0].versions
    )

    assert result.memory.id not in ids
    assert result.memory.content == FASTAPI
    assert result.memory.status == "active"
    assert result.evidence_count == 3
    assert result.memory_revision == await _revision(db_session, project_id) > before
    provenance = await conflict_service.build_provenance(
        db_session, await _load(db_session, result.memory.id)
    )
    assert provenance.distinct_evidence_events == 3
    for memory_id in ids:
        original = await _load(db_session, memory_id)
        assert (original.status, original.version) == ("superseded", 2)
        versions = await lifecycle_service.list_versions(db_session, memory_id)
        assert [row.content for row in versions] == [original.content] * 2
        assert await _count(
            db_session, MemoryEvidence, MemoryEvidence.memory_id == memory_id
        ) == 1
        for source, target, kind in (
            (result.memory.id, memory_id, "consolidated_from"),
            (memory_id, result.memory.id, "superseded_by"),
        ):
            assert await _count(
                db_session,
                MemoryRelation,
                MemoryRelation.from_memory_id == source,
                MemoryRelation.to_memory_id == target,
                MemoryRelation.relation_type == kind,
            ) == 1

    found = await memory_service.search_memory(db_session, project_id, "FastAPI")
    assert [memory.id for memory in found] == [result.memory.id]
    assert await consolidation_service.find_consolidation_groups(
        db_session, project_id
    ) == []


async def test_explicit_provenance_and_shared_events_are_not_lost(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    first = await _memory(db_session, project_id, events=1)
    second = await _memory(db_session, project_id, confirmed=True, method="explicit")
    row = await db_session.scalar(
        select(MemoryEvidence).where(MemoryEvidence.memory_id == first)
    )
    third = await _memory(db_session, project_id)
    db_session.add(
        MemoryEvidence(
            memory_id=third,
            project_id=project_id,
            event_id=row.event_id,
            evidence_type="extraction",
            quote="second quote",
        )
    )
    await db_session.execute(
        update(Memory).where(Memory.id == second).values(source_event_id=row.event_id)
    )
    await db_session.commit()

    result = await consolidation_service.consolidate_memories(
        db_session, project_id, [first, second, third]
    )

    # The explicit, user-confirmed original provides the representation.
    assert result.memory.user_confirmed
    assert result.memory.source_event_id == row.event_id
    rows = list(
        (
            await db_session.execute(
                select(MemoryEvidence).where(
                    MemoryEvidence.memory_id == result.memory.id
                )
            )
        ).scalars()
    )
    assert {item.evidence_type for item in rows} == {"extraction", "source_event"}
    merged = next(item for item in rows if item.evidence_type == "extraction")
    quotes = [merged.quote] + [
        item["quote"] for item in merged.evidence_metadata["merged_evidence"]
    ]
    assert sorted(quotes) == sorted([FASTAPI, "second quote"])


async def test_candidates_stay_candidates(db_session: AsyncSession) -> None:
    project_id = await _project(db_session)
    ids = [
        await _memory(db_session, project_id, status="candidate") for _ in range(2)
    ]
    result = await consolidation_service.consolidate_memories(
        db_session, project_id, ids
    )
    assert result.memory.status == "candidate"
    assert not result.memory.user_confirmed


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({}, {"content": "Backend used FastAPI."}),
        ({}, {"content": "Backend uses Flask."}),
        ({}, {"content": "Test backend uses FastAPI."}),
        ({}, {"content": "Backend uses FastAPI in production."}),
        ({}, {"content": "Backend does not use FastAPI."}),
        ({"content": "Run with --force"}, {"content": "Run with force"}),
        ({"title": "Staging"}, {"title": "Production"}),
        ({}, {"memory_type": "decision"}),
        (
            {"memory_type": "bugfix", "category": "episodic"},
            {"memory_type": "bugfix", "category": "episodic"},
        ),
        (
            {"memory_type": "task", "category": "working"},
            {
                "memory_type": "task",
                "category": "working",
                "at": START + timedelta(days=30),
            },
        ),
        (
            {"content": "We are currently on v1"},
            {"content": "We are currently on v1", "at": START + timedelta(days=30)},
        ),
    ],
)
async def test_similar_but_distinct_memories_are_refused(
    db_session: AsyncSession, first: dict, second: dict
) -> None:
    project_id = await _project(db_session)
    ids = [
        await _memory(db_session, project_id, **first),
        await _memory(db_session, project_id, **second),
    ]
    before = await _revision(db_session, project_id)

    assert await consolidation_service.find_consolidation_groups(
        db_session, project_id
    ) == []
    with pytest.raises(ConflictError):
        await consolidation_service.consolidate_memories(db_session, project_id, ids)
    assert await _revision(db_session, project_id) == before
    assert await _count(db_session, Memory, Memory.project_id == project_id) == 2


async def test_stale_deleted_foreign_and_disputed_inputs_are_refused(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    other_project = await _project(db_session)
    first = await _memory(db_session, project_id)
    second = await _memory(db_session, project_id)
    foreign = await _memory(db_session, other_project)
    merge = consolidation_service.consolidate_memories

    with pytest.raises(InvalidDataError):
        await merge(db_session, project_id, [first, first])
    with pytest.raises(NotFoundError):
        await merge(db_session, project_id, [first, foreign])

    await memory_service.update_memory(db_session, first, MemoryUpdate(title="Stack "))
    await memory_service.update_memory(db_session, first, MemoryUpdate(title="stack"))
    with pytest.raises(ConflictError, match="version"):
        await merge(
            db_session, project_id, [first, second], expected_versions={first: 1}
        )

    opposing = await _memory(db_session, project_id, "Backend uses Flask.")
    await conflict_service.record_conflict(db_session, project_id, first, opposing)
    with pytest.raises(ConflictError):
        await merge(db_session, project_id, [first, second])

    await lifecycle_service.soft_delete_memory(db_session, second)
    with pytest.raises(NotFoundError):
        await merge(db_session, project_id, [second, first])


async def test_settled_conflict_decisions_are_kept(db_session: AsyncSession) -> None:
    project_id = await _project(db_session)
    first = await _memory(db_session, project_id)
    second = await _memory(db_session, project_id)
    other = await _memory(db_session, project_id, "Backend uses Flask.")
    conflict = await conflict_service.record_conflict(
        db_session, project_id, first, other
    )
    await conflict_service.resolve_conflict(db_session, conflict.id, "keep_both")

    result = await consolidation_service.consolidate_memories(
        db_session, project_id, [first, second]
    )
    detection = await conflict_service.detect_conflicts(
        db_session, project_id, memory_id=result.memory.id
    )

    assert detection.created_count == 0
    assert (await _load(db_session, other)).status == "active"
    assert (await _load(db_session, result.memory.id)).status == "active"


async def test_dismissed_duplicate_pair_is_never_merged(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    ids = [await _memory(db_session, project_id) for _ in range(2)]
    conflict = await conflict_service.record_conflict(
        db_session, project_id, *ids, conflict_type="duplicate"
    )
    await conflict_service.resolve_conflict(db_session, conflict.id, "dismiss")

    assert await consolidation_service.find_consolidation_groups(
        db_session, project_id
    ) == []
    with pytest.raises(ConflictError):
        await consolidation_service.consolidate_memories(db_session, project_id, ids)


async def test_failure_rolls_back_everything(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = await _project(db_session)
    ids = [await _memory(db_session, project_id, events=1) for _ in range(2)]
    before = await _revision(db_session, project_id)

    async def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(lifecycle_service, "apply_transition_record", fail)
    with pytest.raises(RuntimeError):
        await consolidation_service.consolidate_memories(db_session, project_id, ids)

    assert await _revision(db_session, project_id) == before
    assert await _count(db_session, Memory, Memory.project_id == project_id) == 2
    assert await _count(
        db_session, MemoryEvidence, MemoryEvidence.project_id == project_id
    ) == 2


async def test_project_consolidation_uses_saved_memories(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    for _ in range(2):
        await memory_service.create_memory(
            db_session,
            MemoryCreate(
                project_id=project_id,
                title="FastAPI",
                content=FASTAPI,
                memory_type=MemoryType.ARCHITECTURE,
            ),
        )

    response = await consolidation_service.consolidate_project(db_session, project_id)

    assert len(response.consolidated) == 1 and not response.skipped
    context = await memory_service.get_project_context(db_session, project_id)
    assert [item.id for item in context.memories] == [
        response.consolidated[0].memory.id
    ]


async def test_concurrent_consolidation_merges_once(db_engine: AsyncEngine) -> None:
    def new_session() -> AsyncSession:
        return AsyncSession(db_engine, expire_on_commit=False, autoflush=False)

    async with new_session() as session:
        project_id = await _project(session)
        ids = [await _memory(session, project_id) for _ in range(2)]

    async def merge(order: list[uuid.UUID]):
        async with new_session() as session:
            return await consolidation_service.consolidate_memories(
                session, project_id, order
            )

    try:
        results = await asyncio.wait_for(
            asyncio.gather(merge(ids), merge(ids[::-1]), return_exceptions=True),
            timeout=30,
        )
        failures = [item for item in results if isinstance(item, BaseException)]
        assert len(failures) == 1 and isinstance(failures[0], ConflictError)
        async with new_session() as session:
            assert await _count(session, Memory, Memory.project_id == project_id) == 3
            assert await _count(
                session, MemoryVersion, MemoryVersion.memory_id.in_(ids)
            ) == 4
    finally:
        async with new_session() as session:
            await session.execute(delete(Project).where(Project.id == project_id))
            await session.commit()

