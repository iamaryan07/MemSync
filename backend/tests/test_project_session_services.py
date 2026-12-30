from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError
from app.database.models import Agent, Project, Session
from app.schemas.project import ProjectCreate, ProjectRead
from app.schemas.session import SessionCreate, SessionRead
from app.services import agent_service, project_service, session_service


async def _create_project(session: AsyncSession, name: str = "Demo") -> Project:
    return await project_service.create_project(
        session,
        ProjectCreate(name=name, root_path=f"/tmp/{name.lower()}", description="test project"),
    )


# --- Project service -------------------------------------------------------


async def test_create_get_list_project(db_session: AsyncSession) -> None:
    created = await _create_project(db_session, "Alpha")

    assert isinstance(created.id, uuid.UUID)
    assert created.created_at is not None
    assert created.updated_at is not None

    fetched = await project_service.get_project(db_session, created.id)
    assert fetched.id == created.id
    assert fetched.name == "Alpha"
    assert fetched.root_path == "/tmp/alpha"
    assert ProjectRead.model_validate(fetched).name == "Alpha"

    listed = await project_service.list_projects(db_session)
    assert [project.id for project in listed] == [created.id]


async def test_duplicate_root_path_raises_conflict(db_session: AsyncSession) -> None:
    created = await _create_project(db_session, "Unique")

    with pytest.raises(ConflictError, match="already registered"):
        await project_service.create_project(
            db_session, ProjectCreate(name="Again", root_path="/tmp/unique")
        )

    # Session remains usable after the failed conflict check.
    projects = await project_service.list_projects(db_session)
    assert [project.id for project in projects] == [created.id]


async def test_projects_without_root_path_can_coexist(db_session: AsyncSession) -> None:
    first = await project_service.create_project(db_session, ProjectCreate(name="One"))
    second = await project_service.create_project(db_session, ProjectCreate(name="Two"))

    assert first.id != second.id
    assert first.root_path is None
    assert second.root_path is None
    assert await project_service.get_project_by_root_path(db_session, "/tmp/none") is None


async def test_get_project_not_found(db_session: AsyncSession) -> None:
    missing_id = uuid.uuid4()
    with pytest.raises(NotFoundError, match=str(missing_id)):
        await project_service.get_project(db_session, missing_id)


async def test_get_project_by_root_path(db_session: AsyncSession) -> None:
    created = await _create_project(db_session, "Lookup")
    found = await project_service.get_project_by_root_path(db_session, "/tmp/lookup")
    assert found is not None
    assert found.id == created.id


def test_project_create_validation() -> None:
    with pytest.raises(ValidationError):
        ProjectCreate(name="   ")
    with pytest.raises(ValidationError):
        ProjectCreate(name="x" * 201)

    cleaned = ProjectCreate(name="  Trimmed  ", root_path="   ", description="  ")
    assert cleaned.name == "Trimmed"
    assert cleaned.root_path is None
    assert cleaned.description is None


# --- Agent lookup ----------------------------------------------------------


async def test_agent_lookup(db_session: AsyncSession) -> None:
    agents = await agent_service.list_agents(db_session)
    assert [agent.name for agent in agents] == ["claude", "codex", "opencode"]

    claude = await agent_service.get_agent_by_name(db_session, "  Claude ")
    assert isinstance(claude, Agent)
    assert claude.name == "claude"

    with pytest.raises(NotFoundError, match="Unknown agent"):
        await agent_service.get_agent_by_name(db_session, "unknown-agent")


# --- Session service -------------------------------------------------------


async def test_create_get_list_session(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "SessionsDemo")
    other_project = await _create_project(db_session, "OtherProject")
    started = datetime(2026, 12, 28, 10, 30, tzinfo=timezone.utc)

    created = await session_service.create_session(
        db_session,
        SessionCreate(
            project_id=project.id,
            agent="claude",
            external_session_id="claude-session-1",
            started_at=started,
            metadata={"cwd": "/tmp/sessionsdemo", "model": "claude"},
        ),
    )

    assert created.id != project.id
    assert created.project_id == project.id
    assert created.agent_name == "claude"
    assert created.started_at == started
    assert created.started_at.tzinfo is not None
    assert created.session_metadata["cwd"] == "/tmp/sessionsdemo"
    assert created.created_at is not None

    serialized = SessionRead.model_validate(created)
    assert serialized.agent == "claude"
    assert serialized.metadata == {
        "cwd": "/tmp/sessionsdemo",
        "model": "claude",
    }

    fetched = await session_service.get_session(db_session, created.id)
    assert fetched.id == created.id
    assert SessionRead.model_validate(fetched).agent == "claude"

    project_sessions = await session_service.list_sessions(db_session, project.id)
    assert [row.id for row in project_sessions] == [created.id]
    # Project isolation: other project's listing does not include the session.
    assert await session_service.list_sessions(db_session, other_project.id) == []


async def test_session_defaults_and_multiple_null_external_ids(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "Defaults")

    first = await session_service.create_session(
        db_session, SessionCreate(project_id=project.id, agent="codex")
    )
    second = await session_service.create_session(
        db_session, SessionCreate(project_id=project.id, agent="codex")
    )

    assert first.id != second.id
    assert first.external_session_id is None
    assert first.started_at.tzinfo is not None
    assert first.session_metadata == {}
    listed = await session_service.list_sessions(db_session, project.id)
    assert {row.id for row in listed} == {first.id, second.id}


async def test_session_listing_order_and_agent_loading(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "Ordering")
    base = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    older = await session_service.create_session(
        db_session,
        SessionCreate(project_id=project.id, agent="claude", started_at=base),
    )
    newer = await session_service.create_session(
        db_session,
        SessionCreate(
            project_id=project.id,
            agent="codex",
            started_at=base + timedelta(hours=1),
        ),
    )

    listed = await session_service.list_sessions(db_session, project.id)
    assert [row.id for row in listed] == [newer.id, older.id]
    assert [SessionRead.model_validate(row).agent for row in listed] == ["codex", "claude"]


async def test_duplicate_external_session_id_conflicts(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "DupSession")
    other_project = await _create_project(db_session, "DupSessionOther")

    first = await session_service.create_session(
        db_session,
        SessionCreate(
            project_id=project.id,
            agent="claude",
            external_session_id="same-external-id",
        ),
    )

    with pytest.raises(ConflictError, match="already exists"):
        await session_service.create_session(
            db_session,
            SessionCreate(
                project_id=project.id,
                agent="claude",
                external_session_id="same-external-id",
            ),
        )

    # Same external id is allowed for a different agent or project.
    codex_session = await session_service.create_session(
        db_session,
        SessionCreate(
            project_id=project.id,
            agent="codex",
            external_session_id="same-external-id",
        ),
    )
    other_project_session = await session_service.create_session(
        db_session,
        SessionCreate(
            project_id=other_project.id,
            agent="claude",
            external_session_id="same-external-id",
        ),
    )
    assert codex_session.id != first.id
    assert other_project_session.id != first.id

    found = await session_service.find_session_by_external_id(
        db_session, project.id, first.agent_id, "same-external-id"
    )
    assert found is not None
    assert found.id == first.id


async def test_create_session_unknown_project_or_agent(db_session: AsyncSession) -> None:
    with pytest.raises(NotFoundError, match="Project"):
        await session_service.create_session(
            db_session, SessionCreate(project_id=uuid.uuid4(), agent="claude")
        )

    project = await _create_project(db_session, "UnknownAgent")
    with pytest.raises(NotFoundError, match="Unknown agent"):
        await session_service.create_session(
            db_session, SessionCreate(project_id=project.id, agent="copilot")
        )


async def test_get_session_not_found_and_unknown_project_listing(
    db_session: AsyncSession,
) -> None:
    missing = uuid.uuid4()
    with pytest.raises(NotFoundError, match=str(missing)):
        await session_service.get_session(db_session, missing)

    with pytest.raises(NotFoundError, match="Project"):
        await session_service.list_sessions(db_session, missing)


async def test_session_create_validation_normalizes_fields() -> None:
    project_id = uuid.uuid4()
    naive = datetime(2026, 12, 28, 10, 30)

    data = SessionCreate(
        project_id=project_id,
        agent="  Claude ",
        external_session_id="   ",
        started_at=naive,
    )
    assert data.agent == "claude"
    assert data.external_session_id is None
    assert data.started_at is not None
    assert data.started_at.tzinfo == timezone.utc
    assert data.metadata == {}

    with pytest.raises(ValidationError):
        SessionCreate(project_id=project_id, agent="   ")
    with pytest.raises(ValidationError):
        SessionCreate(project_id=project_id, agent="claude", external_session_id="x" * 256)

    offset = timezone(timedelta(hours=5))
    aware = SessionCreate(
        project_id=project_id,
        agent="claude",
        started_at=datetime(2026, 12, 28, 15, 30, tzinfo=offset),
    )
    assert aware.started_at is not None
    assert aware.started_at.utcoffset() == timedelta(0)
    assert aware.started_at.hour == 10
