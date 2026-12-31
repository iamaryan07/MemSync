"""Normalization and duplicate detection against real PostgreSQL (Milestone 8)."""

from __future__ import annotations

import uuid

import pytest
from app.core.exceptions import InvalidDataError, NotFoundError
from app.database.models import EMBEDDING_DIMENSION, Memory, Project
from app.schemas.memory import MemoryCreate, MemoryType
from app.schemas.project import ProjectCreate
from app.services import deduplication_service, memory_service, project_service
from sqlalchemy.ext.asyncio import AsyncSession

normalize = deduplication_service.normalize_memory_content


async def _project(session: AsyncSession) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(name=f"dedup-{suffix}", root_path=f"/tmp/dedup-{suffix}"),
    )


async def _memory(session: AsyncSession, project: Project, content: str) -> Memory:
    return await memory_service.create_memory(
        session,
        MemoryCreate(
            project_id=project.id,
            title="Fact",
            content=content,
            memory_type=MemoryType.ARCHITECTURE,
        ),
    )


def _vector(*head: float) -> list[float]:
    return list(head) + [0.0] * (EMBEDDING_DIMENSION - len(head))


async def _embed(
    session: AsyncSession, memory: Memory, values: list[float], model: str = "m1"
) -> None:
    memory.embedding = values
    memory.embedding_provider = "test"
    memory.embedding_model = model
    await session.commit()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Backend uses FastAPI.", "  backend   USES fastapi  "),
        ("Use PostgreSQL, always!", "use postgresql always"),
        ("ＦａｓｔＡＰＩ", "fastapi"),
    ],
)
def test_normalization_ignores_formatting(first: str, second: str) -> None:
    assert normalize(first) == normalize(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("We use C++", "We use C#"),
        ("We use C#", "We use C"),
        ("timeout <= 5", "timeout >= 5"),
        ("version 1.5", "version 1 5"),
        ("offset is -1", "offset is 1"),
    ],
)
def test_normalization_keeps_meaningful_symbols(first: str, second: str) -> None:
    assert normalize(first) != normalize(second)


async def test_identical_and_near_duplicates(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    original = await _memory(db_session, project, "Backend uses FastAPI.")
    stemmed = await _memory(db_session, project, "The backend is using FastAPI")
    await _memory(db_session, project, "Frontend is written with React")

    result = await deduplication_service.check_duplicates(
        db_session, project.id, content="backend USES fastapi"
    )
    matches = {item.memory_id: item for item in result.matches}

    assert result.duplicate_found
    assert set(matches) == {original.id, stemmed.id}
    assert matches[original.id].exact and matches[original.id].score == 1.0
    assert matches[stemmed.id].near_duplicate
    assert "fts" in matches[stemmed.id].methods
    assert result.matches[0].memory_id == original.id


async def test_shared_common_words_are_not_duplicates(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    await _memory(db_session, project, "Deployment scripts live in the ops folder")

    result = await deduplication_service.check_duplicates(
        db_session, project.id, content="Unit tests live in the spec directory"
    )

    assert not result.duplicate_found


async def test_scope_excludes_self_deleted_and_other_projects(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    other = await _project(db_session)
    source = await _memory(db_session, project, "Backend uses FastAPI")
    deleted = await _memory(db_session, project, "Backend uses FastAPI!")
    await _memory(db_session, other, "Backend uses FastAPI")
    await memory_service.delete_memory(db_session, deleted.id)

    result = await deduplication_service.check_duplicates(
        db_session, project.id, memory_id=source.id
    )

    assert result.matches == []
    with pytest.raises(NotFoundError):
        await deduplication_service.check_duplicates(
            db_session, other.id, memory_id=source.id
        )


async def test_semantic_matching_only_within_one_embedding_space(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    source = await _memory(db_session, project, "Persistence layer choice")
    same_space = await _memory(db_session, project, "Where rows are kept")
    other_model = await _memory(db_session, project, "Durable storage engine")
    await _embed(db_session, source, _vector(1.0))
    await _embed(db_session, same_space, _vector(0.99, 0.01))
    await _embed(db_session, other_model, _vector(1.0), model="m2")

    result = await deduplication_service.check_duplicates(
        db_session, project.id, memory_id=source.id
    )

    assert [item.memory_id for item in result.matches] == [same_space.id]
    assert result.matches[0].methods == ["semantic"]
    disabled = await deduplication_service.check_duplicates(
        db_session, project.id, memory_id=source.id, include_semantic=False
    )
    assert disabled.matches == []


async def test_invalid_input_is_rejected(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    with pytest.raises(InvalidDataError):
        await deduplication_service.check_duplicates(db_session, project.id)
    with pytest.raises(InvalidDataError):
        await deduplication_service.check_duplicates(
            db_session, project.id, content="x", embedding=[1.0]
        )
    with pytest.raises(InvalidDataError):
        await deduplication_service.check_duplicates(
            db_session, project.id, content="..."
        )
