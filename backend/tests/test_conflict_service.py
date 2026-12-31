"""Conflict detection, resolution and LLM assistance (Milestone 8).

Uses real PostgreSQL. The concurrency tests commit through separate
connections and remove their project afterwards.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.database.models import (
    Agent,
    Event,
    Memory,
    MemoryConflict,
    MemoryEvidence,
    MemoryRelation,
    Project,
)
from app.providers.llm import DeterministicLLMProvider, LLMProviderUnavailableError
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryType, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.services import (
    conflict_llm_service,
    conflict_service,
    event_service,
    lifecycle_service,
    memory_service,
    project_service,
)
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

POSTGRES = "The primary database is PostgreSQL"
MYSQL = "The primary database is MySQL"
_CLOCK = itertools.count()


@pytest.fixture(autouse=True)
def _detection_only_on_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests drive detection themselves; save-time checks would race them."""

    async def _skip(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(memory_service, "_check_conflicts", _skip)


async def _stamp(session: AsyncSession, memory: Memory) -> datetime:
    """Give memories increasing timestamps.

    The test fixture runs in one outer transaction, so ``now()`` never moves.
    """
    created_at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(
        minutes=next(_CLOCK)
    )
    await session.execute(
        update(Memory).where(Memory.id == memory.id).values(created_at=created_at)
    )
    await session.commit()
    await session.refresh(memory)
    return created_at


async def _project(session: AsyncSession) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(name=f"conflict-{suffix}", root_path=f"/tmp/conflict-{suffix}"),
    )


async def _explicit(
    session: AsyncSession,
    project: Project,
    content: str,
    memory_type: MemoryType = MemoryType.ARCHITECTURE,
) -> Memory:
    memory = await memory_service.create_memory(
        session,
        MemoryCreate(
            project_id=project.id,
            title="Fact",
            content=content,
            memory_type=memory_type,
        ),
    )
    await _stamp(session, memory)
    return memory


async def _inferred(
    session: AsyncSession,
    project: Project,
    content: str,
    *,
    status: str = "active",
    method: str = "deterministic",
    evidence_events: int = 0,
) -> Memory:
    memory = Memory(
        project_id=project.id,
        title="Fact",
        content=content,
        memory_type="architecture",
        category="semantic",
        status=status,
        confidence=0.8,
        importance=0.5,
        extraction_method=method,
        user_confirmed=False,
        version=1,
    )
    await lifecycle_service.initialize_memory(session, memory, actor="test")
    created_at = await _stamp(session, memory)
    for _ in range(evidence_events):
        event = Event(
            event_id=f"evt_{uuid.uuid4().hex}",
            project_id=project.id,
            agent_id=await session.scalar(
                select(Agent.id).where(Agent.name == "claude")
            ),
            event_type="decision_recorded",
            payload={"decision": content},
            timestamp=created_at,
        )
        session.add(event)
        await session.flush()
        session.add(
            MemoryEvidence(
                memory_id=memory.id,
                project_id=project.id,
                event_id=event.id,
                evidence_type="event",
            )
        )
    await session.commit()
    return memory


async def _status(session: AsyncSession, memory: Memory) -> str:
    return await session.scalar(select(Memory.status).where(Memory.id == memory.id))


async def _detect_one(session: AsyncSession, project: Project):
    result = await conflict_service.detect_conflicts(session, project.id)
    assert len(result.conflicts) == 1
    return result.conflicts[0]


# --- deterministic rules --------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "rule"),
    [
        ("The API uses JWT", "The API does not use JWT", "negation"),
        ("Caching works offline", "Caching doesn't work offline", "negation"),
        ("Token expiry is 24 hours", "Token expiry is 12 hours", "numeric_value"),
        (POSTGRES, MYSQL, "exclusive_alternative"),
        ("Rate limiting is enabled", "Rate limiting is disabled", "exclusive_alternative"),
    ],
)
def test_contradiction_rules(first: str, second: str, rule: str) -> None:
    found = conflict_service.detect_contradiction(first, second)
    assert found is not None and found[0] == rule


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Backend uses FastAPI", "Backend uses FastAPI."),
        ("Backend uses FastAPI", "Backend uses PostgreSQL"),
        ("The primary database is Postgres", POSTGRES),
        ("Dev database is SQLite", "Test database is MySQL"),
        ("Step 1", "Step 2"),
        ("Do not log secrets", "Do not log tokens"),
    ],
)
def test_compatible_statements_are_not_contradictions(first: str, second: str) -> None:
    assert conflict_service.detect_contradiction(first, second) is None


# --- detection -------------------------------------------------------------


async def test_unresolved_conflict_disputes_both_and_preserves_history(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    older = await _explicit(db_session, project, POSTGRES)
    newer = await _explicit(db_session, project, MYSQL)

    conflict = await _detect_one(db_session, project)

    assert conflict.status == "disputed"
    assert (conflict.older_memory_id, conflict.newer_memory_id) == (older.id, newer.id)
    assert await _status(db_session, older) == "disputed"
    assert await _status(db_session, newer) == "disputed"
    detail = await conflict_service.inspect_conflict(db_session, conflict.id)
    assert detail.older_memory.content == POSTGRES
    assert detail.newer_memory.content == MYSQL
    assert [v.status for v in detail.older_versions] == ["active", "disputed"]
    assert detail.older_provenance.verification_level == "user_confirmed"
    assert detail.older_provenance.claim_timestamp <= (
        detail.newer_provenance.claim_timestamp
    )
    assert detail.older_transitions[-1].metadata["conflict_id"] == str(conflict.id)
    relation = await db_session.scalar(
        select(MemoryRelation.relation_type).where(
            MemoryRelation.from_memory_id == newer.id,
            MemoryRelation.to_memory_id == older.id,
        )
    )
    assert relation == "conflicts_with"
    # Disputed knowledge is not ordinary active knowledge.
    assert await memory_service.search_memory(db_session, project.id, "database") == []


async def test_detection_is_idempotent(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    await _explicit(db_session, project, POSTGRES)
    await _explicit(db_session, project, MYSQL)
    await _detect_one(db_session, project)

    again = await conflict_service.detect_conflicts(db_session, project.id)

    assert (again.created_count, again.existing_count) == (0, 1)
    assert await db_session.scalar(
        select(func.count())
        .select_from(MemoryConflict)
        .where(MemoryConflict.project_id == project.id)
    ) == 1


@pytest.mark.parametrize(
    "newer_kwargs", [{"explicit": True}, {"explicit": False, "evidence_events": 2}]
)
async def test_verified_newer_memory_supersedes_unverified_older(
    db_session: AsyncSession, newer_kwargs: dict
) -> None:
    project = await _project(db_session)
    older = await _inferred(db_session, project, POSTGRES)
    if newer_kwargs["explicit"]:
        newer = await _explicit(db_session, project, MYSQL)
    else:
        newer = await _inferred(db_session, project, MYSQL, evidence_events=2)

    conflict = await _detect_one(db_session, project)

    assert conflict.status == "resolved"
    assert conflict.resolution == "supersede_older"
    assert conflict.resolved_by == "conflict_policy"
    assert await _status(db_session, older) == "superseded"
    assert await _status(db_session, newer) == "active"
    versions = await lifecycle_service.list_versions(db_session, older.id)
    assert [v.content for v in versions] == [POSTGRES, POSTGRES]


@pytest.mark.parametrize("method", ["deterministic", "llm"])
async def test_weak_claim_cannot_hide_verified_knowledge(
    db_session: AsyncSession, method: str
) -> None:
    project = await _project(db_session)
    verified = await _explicit(db_session, project, POSTGRES)
    claim = await _inferred(
        db_session,
        project,
        MYSQL,
        status="candidate",
        method=method,
        evidence_events=1,
    )

    conflict = await _detect_one(db_session, project)

    assert conflict.status == "disputed"
    assert await _status(db_session, verified) == "active"
    assert await _status(db_session, claim) == "disputed"


async def test_verified_but_unactivated_candidate_is_not_auto_applied(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    older = await _inferred(db_session, project, POSTGRES)
    candidate = await _inferred(
        db_session, project, MYSQL, status="candidate", evidence_events=2
    )

    conflict = await _detect_one(db_session, project)

    assert conflict.status == "disputed"
    assert await _status(db_session, older) == "disputed"
    assert await _status(db_session, candidate) == "candidate"


async def test_episodic_other_category_and_other_project_are_not_compared(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    other = await _project(db_session)
    await _explicit(db_session, project, POSTGRES, MemoryType.BUGFIX)
    await _explicit(db_session, project, MYSQL, MemoryType.BUGFIX)
    await _explicit(db_session, project, "Retry limit is 3", MemoryType.TASK)
    await _explicit(db_session, project, "Retry limit is 5")
    await _explicit(db_session, project, "Worker count is 2")
    await _explicit(db_session, other, "Worker count is 4")

    result = await conflict_service.detect_conflicts(db_session, project.id)

    assert result.conflicts == []


# --- resolution ------------------------------------------------------------


async def _disputed_pair(session: AsyncSession):
    project = await _project(session)
    older = await _explicit(session, project, POSTGRES)
    newer = await _explicit(session, project, MYSQL)
    return project, older, newer, await _detect_one(session, project)


@pytest.mark.parametrize(
    ("action", "older_status", "newer_status"),
    [
        ("supersede_older", "superseded", "active"),
        ("supersede_newer", "active", "superseded"),
        ("keep_both", "active", "active"),
        ("dismiss", "active", "active"),
    ],
)
async def test_resolution_actions(
    db_session: AsyncSession, action: str, older_status: str, newer_status: str
) -> None:
    project, older, newer, conflict = await _disputed_pair(db_session)
    revision = await db_session.scalar(
        select(Project.memory_revision).where(Project.id == project.id)
    )

    result = await conflict_service.resolve_conflict(
        db_session,
        conflict.id,
        action,
        expected_version=conflict.version,
        actor="reviewer",
        reason="checked the config",
        metadata={"ticket": "A-1"},
    )

    assert result.older_memory.status == older_status
    assert result.newer_memory.status == newer_status
    assert result.older_memory.content == POSTGRES
    assert result.conflict.version == conflict.version + 1
    assert result.conflict.resolved_by == "reviewer"
    assert result.conflict.metadata["resolution_metadata"] == {"ticket": "A-1"}
    assert result.conflict.status == ("dismissed" if action == "dismiss" else "resolved")
    assert await db_session.scalar(
        select(Project.memory_revision).where(Project.id == project.id)
    ) > revision


async def test_dismiss_restores_candidate_without_activating_it(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    await _explicit(db_session, project, POSTGRES)
    claim = await _inferred(db_session, project, MYSQL, status="candidate")
    conflict = await _detect_one(db_session, project)

    await conflict_service.resolve_conflict(db_session, conflict.id, "dismiss")

    assert await _status(db_session, claim) == "candidate"
    again = await conflict_service.detect_conflicts(db_session, project.id)
    assert again.created_count == 0
    assert await _status(db_session, claim) == "candidate"


async def test_disputed_cannot_be_moved_to_candidate_publicly(
    db_session: AsyncSession,
) -> None:
    _, older, _, _ = await _disputed_pair(db_session)
    with pytest.raises(ConflictError):
        await lifecycle_service.transition_memory(db_session, older.id, "candidate")


async def test_stale_and_repeated_resolutions_change_nothing(
    db_session: AsyncSession,
) -> None:
    _, older, newer, conflict = await _disputed_pair(db_session)
    ids = (conflict.id, older.id, newer.id)

    for kwargs in ({"expected_version": 9}, {"expected_older_version": 1}):
        with pytest.raises(ConflictError):
            await conflict_service.resolve_conflict(
                db_session, ids[0], "supersede_older", **kwargs
            )
    assert (await conflict_service.get_conflict(db_session, ids[0])).version == 1

    await conflict_service.resolve_conflict(db_session, ids[0], "keep_both")
    with pytest.raises(ConflictError):
        await conflict_service.resolve_conflict(db_session, ids[0], "supersede_older")


async def test_memory_stays_disputed_until_every_conflict_is_closed(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    postgres = await _explicit(db_session, project, POSTGRES)
    mysql = await _explicit(db_session, project, MYSQL)
    sqlite = await _explicit(db_session, project, "The primary database is SQLite")
    await conflict_service.detect_conflicts(db_session, project.id)
    conflicts = await conflict_service.list_conflicts(db_session, project.id)
    assert len(conflicts) == 3
    pair = next(
        item
        for item in conflicts
        if {item.older_memory_id, item.newer_memory_id} == {postgres.id, mysql.id}
    )
    action = (
        "supersede_older" if pair.older_memory_id == mysql.id else "supersede_newer"
    )

    await conflict_service.resolve_conflict(db_session, pair.id, action)

    # postgres won, but still conflicts with sqlite; mysql's conflicts are moot.
    assert await _status(db_session, mysql) == "superseded"
    assert await _status(db_session, postgres) == "disputed"
    assert await _status(db_session, sqlite) == "disputed"
    open_rows = await conflict_service.list_conflicts(
        db_session, project.id, status="disputed"
    )
    assert len(open_rows) == 1
    await conflict_service.resolve_conflict(db_session, open_rows[0].id, "keep_both")
    assert await _status(db_session, postgres) == "active"
    assert await _status(db_session, sqlite) == "active"


async def test_auto_resolution_closes_other_conflicts_of_the_loser(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    postgres = await _inferred(db_session, project, POSTGRES)
    sqlite = await _inferred(db_session, project, "The primary database is SQLite")
    await _detect_one(db_session, project)
    mysql = await _explicit(db_session, project, MYSQL)

    await conflict_service.detect_conflicts(
        db_session, project.id, memory_id=mysql.id
    )

    assert await _status(db_session, mysql) == "active"
    assert await _status(db_session, postgres) == "superseded"
    assert await _status(db_session, sqlite) == "superseded"
    assert (
        await conflict_service.list_conflicts(
            db_session, project.id, status="disputed"
        )
        == []
    )


async def test_deleted_side_is_protected(db_session: AsyncSession) -> None:
    _, older, newer, conflict = await _disputed_pair(db_session)
    older_id, newer_id = older.id, newer.id
    await memory_service.delete_memory(db_session, older_id)

    with pytest.raises(NotFoundError):
        await conflict_service.inspect_conflict(db_session, conflict.id)
    with pytest.raises(ConflictError):
        await conflict_service.resolve_conflict(
            db_session, conflict.id, "supersede_newer"
        )
    # Deletion already dismissed the conflict and restored the other side.
    stored = await conflict_service.get_conflict(db_session, conflict.id)
    assert stored.status == "dismissed"
    assert (
        await db_session.scalar(select(Memory.status).where(Memory.id == newer_id))
        == "active"
    )


async def test_record_list_scope_and_validation(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    other = await _project(db_session)
    first = await _explicit(db_session, project, "Backend uses Flask")
    second = await _explicit(db_session, project, "Backend has been migrated to FastAPI")
    foreign = await _explicit(db_session, other, "Backend uses Django")
    ids = (project.id, other.id, first.id, second.id, foreign.id)

    with pytest.raises(InvalidDataError):
        await conflict_service.record_conflict(db_session, ids[0], ids[2], ids[2])
    with pytest.raises(NotFoundError):
        await conflict_service.record_conflict(db_session, ids[0], ids[2], ids[4])
    conflict = await conflict_service.record_conflict(
        db_session, ids[0], ids[2], ids[3], conflict_type="supersession",
        reason="password=hunter2secret changed",
    )

    assert conflict.detected_by == "manual"
    assert "hunter2secret" not in conflict.reason
    listed = await conflict_service.list_conflicts(
        db_session, ids[0], memory_id=ids[3]
    )
    assert [item.id for item in listed] == [conflict.id]
    assert await conflict_service.list_conflicts(db_session, ids[1]) == []
    with pytest.raises(NotFoundError):
        await conflict_service.get_conflict(db_session, conflict.id, project_id=ids[1])


async def test_extraction_detects_conflicts_for_new_candidates(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    verified = await _explicit(db_session, project, POSTGRES, MemoryType.DECISION)
    project_id, verified_id = project.id, verified.id

    await event_service.record_event(
        db_session,
        EventCreate(
            event_id=f"evt_{uuid.uuid4().hex}",
            project_id=project_id,
            agent="claude",
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": MYSQL},
            timestamp=datetime.now(timezone.utc),
        ),
    )

    conflicts = await conflict_service.list_conflicts(db_session, project_id)
    assert [item.status for item in conflicts] == ["disputed"]
    detail = await conflict_service.inspect_conflict(db_session, conflicts[0].id)
    assert detail.older_memory.id == verified_id
    assert detail.older_memory.status == "active"
    assert detail.newer_memory.status == "disputed"
    assert detail.newer_evidence


# --- concurrency -----------------------------------------------------------


@pytest.mark.parametrize("second_action", ["supersede_newer", "keep_both"])
async def test_concurrent_resolutions_cannot_overwrite_each_other(
    db_engine: AsyncEngine, second_action: str
) -> None:
    def new_session() -> AsyncSession:
        return AsyncSession(db_engine, expire_on_commit=False, autoflush=False)

    async with new_session() as session:
        project, older, newer, conflict = await _disputed_pair(session)
        project_id = project.id

    async def resolve(action: str):
        async with new_session() as session:
            return await conflict_service.resolve_conflict(
                session, conflict.id, action, expected_version=1
            )

    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                resolve("supersede_older"),
                resolve(second_action),
                return_exceptions=True,
            ),
            timeout=30,
        )
        winners = [item for item in results if not isinstance(item, BaseException)]
        losers = [item for item in results if isinstance(item, BaseException)]
        assert len(winners) == 1
        assert len(losers) == 1 and isinstance(losers[0], ConflictError)
        async with new_session() as session:
            stored = await conflict_service.get_conflict(session, conflict.id)
            assert stored.version == 2
            assert stored.resolution == winners[0].conflict.resolution
            assert await _status(session, older) == winners[0].older_memory.status
            assert await _status(session, newer) == winners[0].newer_memory.status
    finally:
        async with new_session() as session:
            await session.execute(delete(Project).where(Project.id == project_id))
            await session.commit()


async def test_concurrent_detection_records_one_conflict(
    db_engine: AsyncEngine,
) -> None:
    def new_session() -> AsyncSession:
        return AsyncSession(db_engine, expire_on_commit=False, autoflush=False)

    async with new_session() as session:
        project = await _project(session)
        project_id = project.id
        await _explicit(session, project, POSTGRES)
        await _explicit(session, project, MYSQL)

    async def detect():
        async with new_session() as session:
            return await conflict_service.detect_conflicts(session, project_id)

    try:
        first, second = await asyncio.wait_for(
            asyncio.gather(detect(), detect()), timeout=30
        )
        assert first.created_count + second.created_count == 1
    finally:
        async with new_session() as session:
            await session.execute(delete(Project).where(Project.id == project_id))
            await session.commit()


async def test_update_after_dispute_respects_memory_version(
    db_session: AsyncSession,
) -> None:
    _, older, _, conflict = await _disputed_pair(db_session)
    older_id = older.id
    await memory_service.update_memory(
        db_session, older_id, MemoryUpdate(content="Primary database is Postgres 17")
    )
    with pytest.raises(ConflictError):
        await conflict_service.resolve_conflict(
            db_session, conflict.id, "supersede_newer", expected_older_version=2
        )


# --- optional LLM assistance ----------------------------------------------


def _proposal(project_id, older_id, newer_id, /, **overrides) -> str:
    data = {
        "project_id": str(project_id),
        "older_memory_id": str(older_id),
        "newer_memory_id": str(newer_id),
        "is_conflict": True,
        "conflict_type": "contradiction",
        "recommendation": "supersede_older",
        "reason": "The database changed.",
        "confidence": 0.99,
        "evidence": [{"memory_id": str(newer_id), "quote": "database is MySQL"}],
    }
    data.update(overrides)
    return json.dumps(data)


async def test_valid_llm_proposal_is_advisory_only(db_session: AsyncSession) -> None:
    project, older, newer, conflict = await _disputed_pair(db_session)
    provider = DeterministicLLMProvider([_proposal(project.id, older.id, newer.id)])

    result = await conflict_llm_service.analyze_conflict_with_llm(
        db_session, conflict.id, provider=provider
    )

    assert result.accepted and not result.applied
    assert result.proposal.recommendation == "supersede_older"
    assert (await conflict_service.get_conflict(db_session, conflict.id)).version == 1
    assert await _status(db_session, older) == "disputed"


@pytest.mark.parametrize(
    "overrides",
    [
        {"project_id": str(uuid.uuid4())},
        {"older_memory_id": str(uuid.uuid4())},
        {"evidence": [{"memory_id": str(uuid.uuid4()), "quote": "database"}]},
        {"evidence": []},
        {"status": "active"},
        {"confidence": 4},
        {"is_conflict": False},
    ],
)
async def test_invalid_llm_proposals_are_rejected(
    db_session: AsyncSession, overrides: dict
) -> None:
    project, older, newer, conflict = await _disputed_pair(db_session)
    provider = DeterministicLLMProvider(
        [_proposal(project.id, older.id, newer.id, **overrides)]
    )

    result = await conflict_llm_service.analyze_conflict_with_llm(
        db_session, conflict.id, provider=provider
    )

    assert not result.accepted
    assert result.proposal is None and result.validation_error


async def test_fabricated_quote_provider_failure_and_disabled_provider(
    db_session: AsyncSession,
) -> None:
    project, older, newer, conflict = await _disputed_pair(db_session)
    fabricated = _proposal(
        project.id,
        older.id,
        newer.id,
        evidence=[{"memory_id": str(older.id), "quote": "database is MySQL"}],
    )
    providers = [
        DeterministicLLMProvider([fabricated]),
        DeterministicLLMProvider([LLMProviderUnavailableError("offline")]),
        None,
    ]
    settings = Settings(
        _env_file=None,
        MEMSYNC_DATABASE_URL=get_settings().resolved_database_url,
        MEMSYNC_LLM_PROVIDER="disabled",
    )

    for provider in providers:
        result = await conflict_llm_service.analyze_conflict_with_llm(
            db_session, conflict.id, provider=provider, settings=settings
        )
        assert not result.accepted and result.validation_error
    with pytest.raises(NotFoundError):
        await conflict_llm_service.analyze_conflict_with_llm(
            db_session, conflict.id, project_id=uuid.uuid4()
        )


# --- extraction integration ------------------------------------------------


async def _record_decision(
    session: AsyncSession, project_id: uuid.UUID, decision: str
) -> None:
    await event_service.record_event(
        session,
        EventCreate(
            event_id=f"evt_{uuid.uuid4().hex}",
            project_id=project_id,
            agent="claude",
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": decision},
            timestamp=datetime.now(timezone.utc),
        ),
    )


async def _memory_count(session: AsyncSession, project_id: uuid.UUID) -> int:
    return await session.scalar(
        select(func.count())
        .select_from(Memory)
        .where(Memory.project_id == project_id)
    )


async def test_extraction_skips_punctuation_only_duplicates(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    project_id = project.id
    await _explicit(db_session, project, "Use PostgreSQL, always")

    await _record_decision(db_session, project_id, "use postgresql always!")

    assert await _memory_count(db_session, project_id) == 1


async def test_detection_failure_never_loses_extracted_memories(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    project_id = project.id

    async def _fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(conflict_service, "detect_conflicts", _fail)

    await _record_decision(db_session, project_id, MYSQL)

    assert await _memory_count(db_session, project_id) == 1
