from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import InvalidDataError, NotFoundError
from app.core.redaction import REDACTED
from app.database.models import Memory, MemoryRelation, MemoryVersion, Project
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryRead, MemoryType, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.schemas.session import SessionCreate
from app.services import event_service, memory_service, project_service, session_service


async def _create_project(session: AsyncSession, name: str) -> Project:
    return await project_service.create_project(
        session, ProjectCreate(name=name, root_path=f"/tmp/memory-{name.lower()}")
    )


async def _create_memory(
    session: AsyncSession, project: Project, **overrides
) -> Memory:
    values = {
        "project_id": project.id,
        "title": "Memory title",
        "content": "Memory content",
        "memory_type": MemoryType.NOTE,
    }
    values.update(overrides)
    return await memory_service.create_memory(session, MemoryCreate(**values))


async def _versions(session: AsyncSession, memory_id: uuid.UUID) -> list[MemoryVersion]:
    result = await session.execute(
        select(MemoryVersion)
        .where(MemoryVersion.memory_id == memory_id)
        .order_by(MemoryVersion.version)
    )
    return list(result.scalars().all())


async def test_create_get_memory_with_provenance_redaction_and_version_one(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "CreateMemory")
    secret = "sk-1234567890abcdefghijklmnop"

    memory = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="  JWT authentication decision  ",
            content=f"Use JWT bearer tokens. api_key={secret}",
            memory_type="decision",  # type: ignore[arg-type]
            source_agent="  Claude ",
        ),
    )

    assert memory.project_id == project.id
    assert memory.title == "JWT authentication decision"
    assert secret not in memory.content
    assert REDACTED in memory.content
    assert memory.memory_type == MemoryType.DECISION.value
    assert memory.source_agent_id is not None
    assert memory.source_agent_name == "claude"
    assert memory.source_event_id is None
    assert memory.embedding is None
    assert memory.created_at is not None
    assert memory.updated_at is not None

    serialized = MemoryRead.model_validate(memory)
    assert serialized.source_agent == "claude"
    assert serialized.memory_type == MemoryType.DECISION

    versions = await _versions(db_session, memory.id)
    assert len(versions) == 1
    assert versions[0].version == 1
    assert versions[0].title == memory.title
    assert versions[0].content == memory.content
    assert versions[0].memory_type == "decision"
    assert versions[0].source_agent_id == memory.source_agent_id
    assert versions[0].source_event_id is None

    fetched = await memory_service.get_memory(db_session, memory.id)
    assert fetched.id == memory.id
    assert MemoryRead.model_validate(fetched).source_agent == "claude"

    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.get_memory(db_session, uuid.uuid4())


def test_memory_schema_validation() -> None:
    project_id = uuid.uuid4()

    with pytest.raises(ValidationError):
        MemoryCreate(project_id=project_id, title="   ", content="content")
    with pytest.raises(ValidationError):
        MemoryCreate(project_id=project_id, title="title", content="   ")
    with pytest.raises(ValidationError):
        MemoryCreate(project_id=project_id, title="x" * 501, content="content")
    with pytest.raises(ValidationError):
        MemoryCreate(
            project_id=project_id,
            title="title",
            content="content",
            memory_type="unsupported",  # type: ignore[arg-type]
        )

    defaults = MemoryCreate(project_id=project_id, title=" note ", content=" body ")
    assert defaults.title == "note"
    assert defaults.content == "body"
    assert defaults.memory_type == MemoryType.NOTE
    assert defaults.source_agent is None
    assert defaults.source_event_id is None

    blank_agent = MemoryCreate(
        project_id=project_id, title="t", content="c", source_agent="   "
    )
    assert blank_agent.source_agent is None

    with pytest.raises(ValidationError, match="At least one"):
        MemoryUpdate()
    with pytest.raises(ValidationError):
        MemoryUpdate(title="   ")
    with pytest.raises(ValidationError):
        MemoryUpdate(content="   ")
    with pytest.raises(ValidationError):
        MemoryUpdate(memory_type="unsupported")  # type: ignore[arg-type]


async def test_memory_provenance_from_source_event(db_session: AsyncSession) -> None:
    project_a = await _create_project(db_session, "ProvA")
    project_b = await _create_project(db_session, "ProvB")

    codex_event, _ = await event_service.record_event(
        db_session,
        EventCreate(
            event_id="evt_prov_codex",
            project_id=project_a.id,
            agent="codex",
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Use PostgreSQL"},
            timestamp=datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc),
        ),
    )
    inferred = await _create_memory(
        db_session,
        project_a,
        title="Use PostgreSQL",
        content="Decision recorded by Codex",
        source_event_id=codex_event.id,
    )
    assert inferred.source_agent_id == codex_event.agent_id
    assert inferred.source_agent_name == "codex"
    assert inferred.source_event_id == codex_event.id
    versions = await _versions(db_session, inferred.id)
    assert versions[0].source_agent_id == codex_event.agent_id
    assert versions[0].source_event_id == codex_event.id

    explicit_matching = await _create_memory(
        db_session,
        project_a,
        title="Explicit matching agent",
        content="content",
        source_agent="codex",
        source_event_id=codex_event.id,
    )
    assert explicit_matching.source_agent_name == "codex"

    with pytest.raises(InvalidDataError, match="does not match"):
        await _create_memory(
            db_session,
            project_a,
            source_agent="claude",
            source_event_id=codex_event.id,
        )

    # An event from project A cannot be used as provenance for project B.
    second_a_event, _ = await event_service.record_event(
        db_session,
        EventCreate(
            event_id="evt_prov_a2",
            project_id=project_a.id,
            agent="claude",
            event_type=EventType.TASK_COMPLETED,
            payload={"task": "done"},
            timestamp=datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc),
        ),
    )
    with pytest.raises(InvalidDataError, match="another project"):
        await _create_memory(
            db_session,
            project_b,
            source_event_id=second_a_event.id,
        )

    with pytest.raises(NotFoundError, match="Event"):
        await _create_memory(
            db_session, project_a, source_event_id=uuid.uuid4()
        )
    with pytest.raises(NotFoundError, match="Unknown agent"):
        await _create_memory(db_session, project_a, source_agent="copilot")
    with pytest.raises(NotFoundError, match="Project"):
        await memory_service.create_memory(
            db_session,
            MemoryCreate(
                project_id=uuid.uuid4(), title="t", content="c"
            ),
        )


async def test_update_memory_creates_versions_and_redacts(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "UpdateMemory")
    memory = await _create_memory(
        db_session,
        project,
        title="Original title",
        content="Original content",
        source_agent="claude",
    )
    memory_id = memory.id
    source_agent_id = memory.source_agent_id

    updated_title = await memory_service.update_memory(
        db_session, memory_id, MemoryUpdate(title="Updated title")
    )
    assert updated_title.title == "Updated title"
    assert updated_title.content == "Original content"
    assert updated_title.memory_type == "note"
    assert updated_title.source_agent_id == source_agent_id
    assert MemoryRead.model_validate(updated_title).source_agent == "claude"

    updated_content = await memory_service.update_memory(
        db_session,
        memory_id,
        MemoryUpdate(
            content="New content with token=ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            memory_type=MemoryType.ARCHITECTURE,
        ),
    )
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in updated_content.content
    assert REDACTED in updated_content.content
    assert updated_content.memory_type == "architecture"
    assert updated_content.title == "Updated title"

    versions = await _versions(db_session, memory_id)
    assert [version.version for version in versions] == [1, 2, 3]
    assert versions[0].title == "Original title"
    assert versions[0].content == "Original content"
    assert versions[1].title == "Updated title"
    assert versions[1].content == "Original content"
    assert versions[2].title == "Updated title"
    assert versions[2].content == updated_content.content
    assert versions[2].memory_type == "architecture"
    assert versions[2].source_agent_id == source_agent_id

    # No-op update does not create another version.
    same = await memory_service.update_memory(
        db_session, memory_id, MemoryUpdate(title="Updated title")
    )
    assert same.id == memory_id
    assert len(await _versions(db_session, memory_id)) == 3

    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.update_memory(
            db_session, uuid.uuid4(), MemoryUpdate(title="missing")
        )


async def test_delete_memory_soft_deletes_and_preserves_versions_and_relations(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "DeleteMemory")
    memory_a = await _create_memory(db_session, project, title="A", content="A body")
    memory_b = await _create_memory(db_session, project, title="B", content="B body")
    memory_a_id, memory_b_id = memory_a.id, memory_b.id

    db_session.add(
        MemoryRelation(
            from_memory_id=memory_a_id,
            to_memory_id=memory_b_id,
            relation_type="related_to",
        )
    )
    await db_session.commit()

    await memory_service.delete_memory(db_session, memory_a_id)

    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.get_memory(db_session, memory_a_id)

    retained = await memory_service.get_memory(
        db_session, memory_a_id, include_deleted=True
    )
    assert retained.deleted_at is not None
    assert retained.deleted_by == "user"
    assert retained.purge_after is not None
    assert retained.status == "active"
    assert retained.version == 1
    assert len(await _versions(db_session, memory_a_id)) == 1
    remaining_relations = await db_session.scalar(
        select(func.count()).select_from(MemoryRelation)
    )
    assert remaining_relations == 1
    assert (await memory_service.get_memory(db_session, memory_b_id)).title == "B"
    assert len(await _versions(db_session, memory_b_id)) == 1

    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.delete_memory(db_session, memory_a_id)
    with pytest.raises(NotFoundError, match="Memory"):
        await memory_service.delete_memory(db_session, uuid.uuid4())


async def test_search_memory_deterministic_project_scoped(
    db_session: AsyncSession,
) -> None:
    project_a = await _create_project(db_session, "SearchA")
    project_b = await _create_project(db_session, "SearchB")

    jwt_memory = await _create_memory(
        db_session,
        project_a,
        title="JWT authentication middleware",
        content="Use bearer tokens with src/auth.js",
        memory_type=MemoryType.ARCHITECTURE,
        source_agent="claude",
    )
    migrations_memory = await _create_memory(
        db_session,
        project_a,
        title="Database migrations",
        content="Use Alembic for schema changes",
        memory_type=MemoryType.DECISION,
    )
    percent_memory = await _create_memory(
        db_session, project_a, title="100% coverage target", content="Keep tests fast"
    )
    thousand_memory = await _create_memory(
        db_session, project_a, title="1000 coverage target", content="Different number"
    )
    underscore_memory = await _create_memory(
        db_session, project_a, title="snake_case helper", content="literal underscore"
    )
    await _create_memory(
        db_session, project_a, title="snakeXcase helper", content="not underscore"
    )
    other_project_memory = await _create_memory(
        db_session,
        project_b,
        title="JWT authentication middleware",
        content="Use bearer tokens",
    )
    assert other_project_memory.id != jwt_memory.id

    jwt_results = await memory_service.search_memory(db_session, project_a.id, "jwt")
    assert [memory.id for memory in jwt_results] == [jwt_memory.id]
    assert MemoryRead.model_validate(jwt_results[0]).source_agent == "claude"

    multi_term = await memory_service.search_memory(
        db_session, project_a.id, "JWT middleware"
    )
    assert [memory.id for memory in multi_term] == [jwt_memory.id]
    assert await memory_service.search_memory(db_session, project_a.id, "jwt alembic") == []

    content_match = await memory_service.search_memory(
        db_session, project_a.id, "BEARER TOKENS"
    )
    assert [memory.id for memory in content_match] == [jwt_memory.id]

    by_type = await memory_service.search_memory(
        db_session, project_a.id, "database", memory_type=MemoryType.DECISION
    )
    assert [memory.id for memory in by_type] == [migrations_memory.id]
    assert (
        await memory_service.search_memory(
            db_session, project_a.id, "database", memory_type=MemoryType.TASK
        )
        == []
    )

    # LIKE wildcards are treated literally.
    percent_results = await memory_service.search_memory(db_session, project_a.id, "100%")
    assert [memory.id for memory in percent_results] == [percent_memory.id]
    assert thousand_memory.id not in {memory.id for memory in percent_results}

    underscore_results = await memory_service.search_memory(
        db_session, project_a.id, "snake_case"
    )
    assert [memory.id for memory in underscore_results] == [underscore_memory.id]

    with pytest.raises(InvalidDataError, match="query"):
        await memory_service.search_memory(db_session, project_a.id, "   ")
    with pytest.raises(InvalidDataError, match="limit"):
        await memory_service.search_memory(db_session, project_a.id, "coverage", limit=0)
    with pytest.raises(InvalidDataError, match="limit"):
        await memory_service.search_memory(
            db_session, project_a.id, "coverage", limit=101
        )
    with pytest.raises(InvalidDataError, match="Unknown memory_type"):
        await memory_service.search_memory(
            db_session, project_a.id, "coverage", memory_type="bogus"
        )
    with pytest.raises(NotFoundError, match="Project"):
        await memory_service.search_memory(db_session, uuid.uuid4(), "coverage")


async def test_search_orders_by_updated_at(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "SearchOrder")
    first = await _create_memory(
        db_session, project, title="common alpha", content="shared keyword"
    )
    second = await _create_memory(
        db_session, project, title="common beta", content="shared keyword"
    )
    first_id, second_id = first.id, second.id

    base = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    await db_session.execute(
        update(Memory).where(Memory.id == first_id).values(updated_at=base)
    )
    await db_session.execute(
        update(Memory)
        .where(Memory.id == second_id)
        .values(updated_at=base + timedelta(minutes=5))
    )
    await db_session.commit()

    results = await memory_service.search_memory(db_session, project.id, "common")
    assert [memory.id for memory in results] == [second_id, first_id]

    limited = await memory_service.search_memory(
        db_session, project.id, "common", limit=1
    )
    assert [memory.id for memory in limited] == [second_id]


async def test_get_project_context_is_project_scoped_and_bounded(
    db_session: AsyncSession,
) -> None:
    project_a = await _create_project(db_session, "ContextA")
    project_b = await _create_project(db_session, "ContextB")
    empty_project = await _create_project(db_session, "ContextEmpty")

    await session_service.create_session(
        db_session, SessionCreate(project_id=project_a.id, agent="claude")
    )
    await session_service.create_session(
        db_session, SessionCreate(project_id=project_b.id, agent="codex")
    )

    memory_a1 = await _create_memory(
        db_session, project_a, title="Decision one", content="Use Postgres",
        memory_type=MemoryType.DECISION, source_agent="claude",
    )
    memory_a2 = await _create_memory(
        db_session, project_a, title="Note two", content="Other note"
    )
    memory_a3 = await _create_memory(
        db_session, project_a, title="Decision three", content="JWT auth",
        memory_type=MemoryType.DECISION,
    )
    memory_b = await _create_memory(
        db_session, project_b, title="Other project memory", content="secret B"
    )

    event_a1, _ = await event_service.record_event(
        db_session,
        EventCreate(
            event_id="evt_ctx_a1",
            project_id=project_a.id,
            agent="claude",
            event_type=EventType.TASK_STARTED,
            payload={"task": "A1"},
            timestamp=datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc),
        ),
    )
    event_a2, _ = await event_service.record_event(
        db_session,
        EventCreate(
            event_id="evt_ctx_a2",
            project_id=project_a.id,
            agent="claude",
            event_type=EventType.TASK_COMPLETED,
            payload={"task": "A2"},
            timestamp=datetime(2026, 12, 28, 11, 0, tzinfo=timezone.utc),
        ),
    )
    await event_service.record_event(
        db_session,
        EventCreate(
            event_id="evt_ctx_b1",
            project_id=project_b.id,
            agent="codex",
            event_type=EventType.TASK_STARTED,
            payload={"task": "B1"},
            timestamp=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        ),
    )

    context_a = await memory_service.get_project_context(db_session, project_a.id)

    assert context_a.project.id == project_a.id
    assert context_a.project.name == "ContextA"
    assert {memory.id for memory in context_a.memories} == {
        memory_a1.id,
        memory_a2.id,
        memory_a3.id,
    }
    assert memory_b.id not in {memory.id for memory in context_a.memories}
    assert [event.event_id for event in context_a.recent_events] == [
        "evt_ctx_a2",
        "evt_ctx_a1",
    ]
    assert context_a.recent_events[0].id == event_a2.id
    assert context_a.recent_events[1].id == event_a1.id
    assert context_a.counts.total_memories == 3
    assert context_a.counts.total_events == 2
    assert context_a.counts.total_sessions == 1

    decisions = await memory_service.get_project_context(
        db_session, project_a.id, memory_type="decision"
    )
    assert {memory.id for memory in decisions.memories} == {memory_a1.id, memory_a3.id}
    # Counts are project totals, independent of filters.
    assert decisions.counts.total_memories == 3

    bounded = await memory_service.get_project_context(
        db_session, project_a.id, memory_limit=1, event_limit=0
    )
    assert len(bounded.memories) == 1
    assert bounded.recent_events == []

    context_b = await memory_service.get_project_context(
        db_session, project_b.id, event_limit=0
    )
    assert [memory.id for memory in context_b.memories] == [memory_b.id]
    assert context_b.counts.total_sessions == 1

    empty_context = await memory_service.get_project_context(db_session, empty_project.id)
    assert empty_context.memories == []
    assert empty_context.recent_events == []
    assert empty_context.counts.total_memories == 0
    assert empty_context.counts.total_events == 0
    assert empty_context.counts.total_sessions == 0

    with pytest.raises(NotFoundError, match="Project"):
        await memory_service.get_project_context(db_session, uuid.uuid4())
    with pytest.raises(InvalidDataError, match="memory_limit"):
        await memory_service.get_project_context(db_session, project_a.id, memory_limit=0)
    with pytest.raises(InvalidDataError, match="memory_limit"):
        await memory_service.get_project_context(
            db_session, project_a.id, memory_limit=201
        )
    with pytest.raises(InvalidDataError, match="event_limit"):
        await memory_service.get_project_context(db_session, project_a.id, event_limit=-1)
    with pytest.raises(InvalidDataError, match="event_limit"):
        await memory_service.get_project_context(db_session, project_a.id, event_limit=101)
    with pytest.raises(InvalidDataError, match="Unknown memory_type"):
        await memory_service.get_project_context(
            db_session, project_a.id, memory_type="bogus"
        )


async def test_concurrent_memory_updates_create_sequential_versions(db_engine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    project_id: uuid.UUID | None = None

    async with factory() as setup_session:
        project = await project_service.create_project(
            setup_session,
            ProjectCreate(name="ConcurrentMemory", root_path=f"/tmp/cm-{uuid.uuid4().hex}"),
        )
        project_id = project.id

    try:
        async with factory() as setup_memory_session:
            memory = await _create_memory(
                setup_memory_session, project, title="Concurrent", content="v1"
            )
            memory_id = memory.id

        async with factory() as s1, factory() as s2:
            results = await asyncio.gather(
                memory_service.update_memory(
                    s1, memory_id, MemoryUpdate(content="first update")
                ),
                memory_service.update_memory(
                    s2, memory_id, MemoryUpdate(content="second update")
                ),
            )

        assert results[0].content in {"first update", "second update"}
        assert results[1].content in {"first update", "second update"}

        async with factory() as check_session:
            versions = await _versions(check_session, memory_id)
            assert [version.version for version in versions] == [1, 2, 3]
            assert {version.content for version in versions[1:]} == {
                "first update",
                "second update",
            }
    finally:
        if project_id is not None:
            async with factory() as cleanup_session:
                await cleanup_session.execute(
                    delete(Project).where(Project.id == project_id)
                )
                await cleanup_session.commit()


async def test_phase2_memory_metadata_classification_and_versions(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Phase2Metadata")
    claude_session = await session_service.create_session(
        db_session, SessionCreate(project_id=project.id, agent="claude")
    )
    event, created = await event_service.record_event(
        db_session,
        EventCreate(
            event_id="evt_phase2_metadata_1",
            project_id=project.id,
            session_id=claude_session.id,
            agent="claude",
            event_type=EventType.TASK_COMPLETED,
            payload={"task": "Implement metadata"},
            timestamp=datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc),
        ),
    )
    assert created is True

    task = await _create_memory(
        db_session,
        project,
        title="Implement auth",
        content="Working on auth",
        memory_type=MemoryType.TASK,
        source_event_id=event.id,
    )
    assert task.category == "working"
    assert task.status == "active"
    assert task.extraction_method == "explicit"
    assert task.user_confirmed is True
    assert task.confidence == 1.0
    assert task.importance == 0.5
    assert task.version == 1
    assert task.source_session_id == claude_session.id

    serialized = MemoryRead.model_validate(task)
    assert serialized.category.value == "working"
    assert serialized.status.value == "active"
    assert serialized.extraction_method.value == "explicit"
    assert serialized.user_confirmed is True
    assert serialized.version == 1
    assert serialized.source_session_id == claude_session.id

    task_versions = await _versions(db_session, task.id)
    assert len(task_versions) == 1
    assert task_versions[0].category == "working"
    assert task_versions[0].status == "active"
    assert task_versions[0].extraction_method == "explicit"
    assert task_versions[0].user_confirmed is True
    assert task_versions[0].confidence == 1.0
    assert task_versions[0].importance == 0.5
    assert task_versions[0].source_session_id == claude_session.id

    bugfix = await _create_memory(
        db_session, project, memory_type=MemoryType.BUGFIX, title="Fix", content="Fix bug"
    )
    decision = await _create_memory(
        db_session,
        project,
        memory_type=MemoryType.DECISION,
        title="Decision",
        content="Use PostgreSQL",
    )
    architecture = await _create_memory(
        db_session,
        project,
        memory_type=MemoryType.ARCHITECTURE,
        title="Architecture",
        content="FastAPI backend",
    )
    assert bugfix.category == "episodic"
    assert decision.category == "semantic"
    assert architecture.category == "semantic"

    updated = await memory_service.update_memory(
        db_session,
        task.id,
        MemoryUpdate(title="Fix auth", memory_type=MemoryType.BUGFIX),
    )
    assert updated.version == 2
    assert updated.category == "episodic"
    assert updated.status == "active"
    assert updated.extraction_method == "explicit"
    assert updated.user_confirmed is True
    assert updated.source_session_id == claude_session.id

    task_versions = await _versions(db_session, task.id)
    assert [version.version for version in task_versions] == [1, 2]
    assert [version.category for version in task_versions] == ["working", "episodic"]
    assert all(version.source_session_id == claude_session.id for version in task_versions)
    assert all(version.extraction_method == "explicit" for version in task_versions)
