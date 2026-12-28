from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.redaction import REDACTED
from app.database.models import Event, Project
from app.schemas.event import EventCreate, EventRead, EventType
from app.schemas.project import ProjectCreate
from app.schemas.session import SessionCreate
from app.services import event_service, project_service, session_service


async def _create_project(session: AsyncSession, name: str) -> Project:
    return await project_service.create_project(
        session, ProjectCreate(name=name, root_path=f"/tmp/events-{name.lower()}")
    )


async def _create_session(session: AsyncSession, project: Project, agent: str = "claude"):
    return await session_service.create_session(
        session, SessionCreate(project_id=project.id, agent=agent)
    )


def _event_data(project_id: uuid.UUID, **overrides) -> EventCreate:
    values = {
        "event_id": f"evt_{uuid.uuid4().hex}",
        "project_id": project_id,
        "agent": "claude",
        "event_type": EventType.TASK_COMPLETED,
        "payload": {"task": "Implemented JWT authentication"},
        "timestamp": datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return EventCreate(**values)


async def test_record_event_normalizes_and_redacts_payload(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "Normalize")

    data = EventCreate(
        event_id="  evt_001  ",
        project_id=project.id,
        agent="  Claude ",
        event_type="task_completed",  # type: ignore[arg-type]
        payload={
            "task": "Implemented JWT authentication",
            "files_changed": ["src/auth.js", "src/middleware.js"],
            "api_key": "sk-1234567890abcdefghijklmnop",
            "nested": {"note": "password=hunter2"},
        },
        timestamp=datetime(2026, 12, 28, 10, 30),  # naive -> UTC
    )

    event, created = await event_service.record_event(db_session, data)

    assert created is True
    assert event.event_id == "evt_001"
    assert event.project_id == project.id
    assert event.session_id is None
    assert event.event_type == EventType.TASK_COMPLETED.value
    assert event.created_at is not None
    assert event.timestamp == datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)
    assert event.timestamp.tzinfo == timezone.utc
    assert event.payload["api_key"] == REDACTED
    assert "hunter2" not in event.payload["nested"]["note"]
    assert REDACTED in event.payload["nested"]["note"]
    assert event.payload["files_changed"] == ["src/auth.js", "src/middleware.js"]

    serialized = EventRead.model_validate(event)
    assert serialized.agent == "claude"
    assert serialized.event_type == EventType.TASK_COMPLETED
    assert serialized.event_id == "evt_001"
    assert serialized.id == event.id


async def test_duplicate_event_is_idempotent_and_not_overwritten(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Duplicate")
    first, created_first = await event_service.record_event(
        db_session, _event_data(project.id, event_id="evt_dup_1", payload={"task": "first"})
    )
    assert created_first is True

    second, created_second = await event_service.record_event(
        db_session, _event_data(project.id, event_id="evt_dup_1", payload={"task": "second"})
    )

    assert created_second is False
    assert second.id == first.id
    assert second.payload == {"task": "first"}
    assert EventRead.model_validate(second).agent == "claude"

    count = await db_session.scalar(
        select(func.count()).select_from(Event).where(Event.event_id == "evt_dup_1")
    )
    assert count == 1


async def test_same_event_id_in_another_project_conflicts(
    db_session: AsyncSession,
) -> None:
    project_a = await _create_project(db_session, "EventA")
    project_b = await _create_project(db_session, "EventB")
    project_a_id, project_b_id = project_a.id, project_b.id
    await event_service.record_event(
        db_session, _event_data(project_a_id, event_id="evt_cross_project")
    )

    with pytest.raises(ConflictError, match="another project"):
        await event_service.record_event(
            db_session, _event_data(project_b_id, event_id="evt_cross_project")
        )
    # No event leaked into project B.
    assert await event_service.list_events(db_session, project_b_id) == []
    events = await event_service.list_events(db_session, project_a_id)
    assert len(events) == 1


async def test_all_supported_event_types_are_recorded(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "AllTypes")
    for event_type in EventType:
        event, created = await event_service.record_event(
            db_session,
            _event_data(
                project.id,
                event_id=f"evt_type_{event_type.value}",
                event_type=event_type,
                payload={"type": event_type.value},
            ),
        )
        assert created is True
        assert event.event_type == event_type.value

    events = await event_service.list_events(db_session, project.id)
    assert {event.event_type for event in events} == {item.value for item in EventType}


def test_event_schema_validation_and_normalization() -> None:
    project_id = uuid.uuid4()
    base = {
        "event_id": "evt_validate",
        "project_id": project_id,
        "agent": "claude",
        "event_type": "task_started",
        "payload": {},
        "timestamp": datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc),
    }

    parsed = EventCreate(**{**base, "event_id": " evt_x ", "agent": " Codex "})
    assert parsed.event_id == "evt_x"
    assert parsed.agent == "codex"

    offset = timezone(timedelta(hours=5))
    converted = EventCreate(
        **{**base, "timestamp": datetime(2026, 12, 28, 15, 0, tzinfo=offset)}
    )
    assert converted.timestamp == datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)

    invalid_variants = [
        {"event_id": ""},
        {"event_id": "   "},
        {"event_id": "x" * 201},
        {"agent": "   "},
        {"event_type": "terminal_output"},
        {"payload": ["not", "a", "dict"]},
        {"timestamp": "not-a-timestamp"},
    ]
    for variant in invalid_variants:
        with pytest.raises(ValidationError):
            EventCreate(**{**base, **variant})

    missing_timestamp = dict(base)
    del missing_timestamp["timestamp"]
    with pytest.raises(ValidationError):
        EventCreate(**missing_timestamp)


async def test_event_session_association_validation(db_session: AsyncSession) -> None:
    project_a = await _create_project(db_session, "AssocA")
    project_b = await _create_project(db_session, "AssocB")
    claude_session = await _create_session(db_session, project_a, "claude")
    codex_session = await _create_session(db_session, project_a, "codex")
    other_project_session = await _create_session(db_session, project_b, "claude")

    event, created = await event_service.record_event(
        db_session,
        _event_data(
            project_a.id,
            session_id=claude_session.id,
            event_type=EventType.SESSION_STARTED,
        ),
    )
    assert created is True
    assert event.session_id == claude_session.id
    assert EventRead.model_validate(event).session_id == claude_session.id

    # Session belonging to another project is rejected.
    with pytest.raises(InvalidDataError, match="does not belong to project"):
        await event_service.record_event(
            db_session,
            _event_data(project_a.id, session_id=other_project_session.id),
        )

    # Session belonging to another agent is rejected.
    with pytest.raises(InvalidDataError, match="does not belong to agent"):
        await event_service.record_event(
            db_session,
            _event_data(project_a.id, agent="claude", session_id=codex_session.id),
        )

    # Unknown session / project / agent.
    with pytest.raises(NotFoundError, match="Session"):
        await event_service.record_event(
            db_session, _event_data(project_a.id, session_id=uuid.uuid4())
        )
    with pytest.raises(NotFoundError, match="Project"):
        await event_service.record_event(db_session, _event_data(uuid.uuid4()))
    with pytest.raises(NotFoundError, match="Unknown agent"):
        await event_service.record_event(
            db_session, _event_data(project_a.id, agent="copilot")
        )


async def test_list_events_project_isolation_filters_order_and_limit(
    db_session: AsyncSession,
) -> None:
    project_a = await _create_project(db_session, "ListA")
    project_b = await _create_project(db_session, "ListB")
    claude_session = await _create_session(db_session, project_a, "claude")
    codex_session = await _create_session(db_session, project_a, "codex")

    old_time = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    new_time = old_time + timedelta(hours=1)
    other_time = new_time + timedelta(hours=1)

    older, _ = await event_service.record_event(
        db_session,
        _event_data(
            project_a.id,
            event_id="evt_older",
            session_id=claude_session.id,
            agent="claude",
            event_type=EventType.TASK_STARTED,
            timestamp=old_time,
        ),
    )
    newer, _ = await event_service.record_event(
        db_session,
        _event_data(
            project_a.id,
            event_id="evt_newer",
            session_id=codex_session.id,
            agent="codex",
            event_type=EventType.DECISION_RECORDED,
            payload={"decision": "Use PostgreSQL"},
            timestamp=new_time,
        ),
    )
    await event_service.record_event(
        db_session,
        _event_data(
            project_b.id,
            event_id="evt_other_project",
            agent="claude",
            timestamp=other_time,
        ),
    )

    all_a = await event_service.list_events(db_session, project_a.id)
    assert [event.id for event in all_a] == [newer.id, older.id]
    assert [EventRead.model_validate(event).agent for event in all_a] == ["codex", "claude"]

    all_b = await event_service.list_events(db_session, project_b.id)
    assert [event.event_id for event in all_b] == ["evt_other_project"]

    by_session = await event_service.list_events(
        db_session, project_a.id, session_id=codex_session.id
    )
    assert [event.id for event in by_session] == [newer.id]

    by_type = await event_service.list_events(
        db_session, project_a.id, event_type=EventType.TASK_STARTED
    )
    assert [event.id for event in by_type] == [older.id]

    by_type_string = await event_service.list_events(
        db_session, project_a.id, event_type="decision_recorded"
    )
    assert [event.id for event in by_type_string] == [newer.id]

    by_agent = await event_service.list_events(db_session, project_a.id, agent="codex")
    assert [event.id for event in by_agent] == [newer.id]

    since = await event_service.list_events(
        db_session, project_a.id, since=old_time + timedelta(minutes=30)
    )
    assert [event.id for event in since] == [newer.id]

    until = await event_service.list_events(
        db_session, project_a.id, until=old_time + timedelta(minutes=30)
    )
    assert [event.id for event in until] == [older.id]

    limited = await event_service.list_events(db_session, project_a.id, limit=1)
    assert [event.id for event in limited] == [newer.id]

    with pytest.raises(InvalidDataError, match="limit"):
        await event_service.list_events(db_session, project_a.id, limit=0)
    with pytest.raises(InvalidDataError, match="limit"):
        await event_service.list_events(
            db_session, project_a.id, limit=event_service.MAX_LIST_LIMIT + 1
        )
    with pytest.raises(InvalidDataError, match="Unknown event_type"):
        await event_service.list_events(db_session, project_a.id, event_type="bogus")
    with pytest.raises(InvalidDataError, match="since"):
        await event_service.list_events(
            db_session, project_a.id, since=new_time, until=old_time
        )
    with pytest.raises(NotFoundError, match="Unknown agent"):
        await event_service.list_events(db_session, project_a.id, agent="copilot")
    with pytest.raises(NotFoundError, match="Project"):
        await event_service.list_events(db_session, uuid.uuid4())


async def test_get_event_by_internal_and_external_id(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "GetEvent")
    stored, _ = await event_service.record_event(
        db_session, _event_data(project.id, event_id="evt_lookup")
    )

    by_id = await event_service.get_event(db_session, stored.id)
    assert by_id.id == stored.id
    assert EventRead.model_validate(by_id).agent == "claude"

    by_external = await event_service.get_event_by_external_id(db_session, " evt_lookup ")
    assert by_external is not None
    assert by_external.id == stored.id
    assert await event_service.get_event_by_external_id(db_session, "evt_missing") is None

    with pytest.raises(NotFoundError, match="Event"):
        await event_service.get_event(db_session, uuid.uuid4())


def test_generate_event_id_is_unique() -> None:
    ids = {event_service.generate_event_id() for _ in range(100)}
    assert len(ids) == 100
    assert all(event_id.startswith("evt_") for event_id in ids)


async def test_concurrent_duplicate_event_insertion(db_engine) -> None:
    """Two separate sessions submit the same event_id simultaneously."""
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)

    async with factory() as setup_session:
        project = await project_service.create_project(
            setup_session,
            ProjectCreate(name="Concurrent", root_path=f"/tmp/concurrent-{uuid.uuid4().hex}"),
        )
        project_id = project.id

    data = _event_data(project_id, event_id="evt_concurrent_1")
    try:
        async with factory() as s1, factory() as s2:
            results = await asyncio.gather(
                event_service.record_event(s1, data),
                event_service.record_event(s2, data),
            )

        created_flags = sorted(created for _, created in results)
        assert created_flags == [False, True]
        assert results[0][0].id == results[1][0].id

        async with factory() as check_session:
            count = await check_session.scalar(
                select(func.count())
                .select_from(Event)
                .where(Event.event_id == "evt_concurrent_1")
            )
            assert count == 1
    finally:
        async with factory() as cleanup_session:
            await cleanup_session.execute(delete(Project).where(Project.id == project_id))
            await cleanup_session.commit()
