"""Milestone 11: project-revision-keyed retrieval caching.

The cache is bypassed inside transactions that have already written, so these
tests commit for real and delete their project afterwards.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import REPO_ROOT, Settings, get_settings
from app.core.exceptions import NotFoundError
from app.database.models import Memory, Project
from app.providers import embedding
from app.schemas.memory import MemoryCreate, MemoryStatus, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.services import (
    conflict_service,
    consolidation_service,
    embedding_service,
    lifecycle_service,
    memory_service,
    project_service,
    retrieval_cache,
    retrieval_service,
)
from app.services.retrieval_service import RetrievalFilters

pytestmark = pytest.mark.asyncio

cache = retrieval_cache.cache


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "disabled")
    get_settings.cache_clear()
    cache.clear()
    yield
    cache.clear()
    get_settings.cache_clear()


Sessions = Callable[[], AsyncSession]


@pytest.fixture
def sessions(db_engine: AsyncEngine) -> Sessions:
    return lambda: AsyncSession(db_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture
async def project_id(sessions: Sessions) -> AsyncIterator[uuid.UUID]:
    async with sessions() as session:
        project = await project_service.create_project(
            session, ProjectCreate(name=f"cache-{uuid.uuid4().hex}")
        )
    yield project.id
    async with sessions() as session:
        await session.execute(delete(Project).where(Project.id == project.id))
        await session.commit()


async def _add(
    sessions: Sessions, project_id: uuid.UUID, title: str, content: str = "details"
) -> uuid.UUID:
    async with sessions() as session:
        memory = await memory_service.create_memory(
            session,
            MemoryCreate(project_id=project_id, title=title, content=content),
        )
        return memory.id


async def _retrieve(
    sessions: Sessions, project_id: uuid.UUID, query: str | None = "cache", **kwargs
) -> retrieval_service.RetrievalResult:
    async with sessions() as session:
        return await retrieval_service.retrieve_memories(
            session, project_id, query, **kwargs
        )


def _ids(result: retrieval_service.RetrievalResult) -> list[uuid.UUID]:
    return [item.memory.id for item in result.items]


async def _warm(sessions: Sessions, project_id: uuid.UUID, **kwargs):
    await _retrieve(sessions, project_id, **kwargs)
    result = await _retrieve(sessions, project_id, **kwargs)
    assert result.cached
    return result


@contextmanager
def _statements(engine: AsyncEngine) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def test_hit_returns_the_same_ranking_with_bounded_queries(
    sessions: Sessions, project_id: uuid.UUID, db_engine: AsyncEngine
) -> None:
    for index in range(5):
        await _add(sessions, project_id, f"cache note {index}", f"body {index}")
    first = await _retrieve(sessions, project_id)
    with _statements(db_engine) as seen:
        second = await _retrieve(sessions, project_id)

    assert not first.cached and second.cached
    assert (cache.hits, cache.misses) == (1, 1)
    assert _ids(second) == _ids(first)
    assert [(i.score, i.signals) for i in second.items] == [
        (i.score, i.signals) for i in first.items
    ]
    assert (second.total, second.has_more) == (first.total, first.has_more)
    assert second.items[0].memory.source_agent is None  # loaded, not lazy
    assert len(seen) == 2  # revision lookup and primary-key read
    assert "ILIKE" not in " ".join(seen).upper()


async def test_pages_share_one_ranking_and_reads_are_page_sized(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    for index in range(5):
        await _add(sessions, project_id, f"cache note {index}", f"body {index}")
    full = await _retrieve(sessions, project_id)
    page = await _retrieve(sessions, project_id, limit=2, offset=2)
    past_end = await _retrieve(sessions, project_id, limit=2, offset=50)

    assert page.cached and past_end.cached
    assert _ids(page) == _ids(full)[2:4]
    assert page.has_more and page.total == 5
    assert past_end.items == [] and not past_end.has_more


async def test_key_covers_query_filters_and_configuration(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)

    base = get_settings()
    variants = [
        {"query": "note"},
        {"query": None},
        {"filters": RetrievalFilters(categories=["semantic"])},
        {"filters": RetrievalFilters(statuses=["active", "candidate"])},
        {"filters": RetrievalFilters(min_importance=0.1)},
        {"filters": RetrievalFilters(created_before=datetime.now(timezone.utc))},
        {"settings": base.model_copy(update={"retrieval_weight_recency": 0.5})},
        {"settings": base.model_copy(update={"retrieval_candidate_limit": 7})},
    ]
    for variant in variants:
        assert not (await _retrieve(sessions, project_id, **variant)).cached, variant

    # Equivalent filters share an entry regardless of order or enum form.
    same = RetrievalFilters(statuses=[MemoryStatus.CANDIDATE, "active"])
    assert (await _retrieve(sessions, project_id, filters=same)).cached
    default = RetrievalFilters(statuses="active")
    assert (await _retrieve(sessions, project_id, filters=default)).cached


async def test_projects_do_not_share_entries(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)
    with pytest.raises(NotFoundError):
        await _retrieve(sessions, uuid.uuid4())


async def test_ttl_expiry_and_disabling(
    sessions: Sessions, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(cache, "clock", lambda: now[0])
    await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)
    now[0] += get_settings().retrieval_cache_ttl_seconds - 1
    assert (await _retrieve(sessions, project_id)).cached
    now[0] += 2
    assert not (await _retrieve(sessions, project_id)).cached

    for name in ("retrieval_cache_ttl_seconds", "retrieval_cache_max_entries"):
        cache.clear()
        disabled = get_settings().model_copy(update={name: 0})
        for _ in range(2):
            result = await _retrieve(sessions, project_id, settings=disabled)
            assert not result.cached
        assert len(cache) == 0


async def test_size_is_bounded_least_recently_used(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    await _add(sessions, project_id, "cache note details")
    small = get_settings().model_copy(update={"retrieval_cache_max_entries": 2})
    for query in ("cache", "note", "cache", "details"):
        await _retrieve(sessions, project_id, query, settings=small)
    assert len(cache) == 2
    assert (await _retrieve(sessions, project_id, "cache", settings=small)).cached
    assert not (await _retrieve(sessions, project_id, "note", settings=small)).cached


async def test_invalid_cache_settings_are_rejected() -> None:
    for values in (
        {"retrieval_cache_ttl_seconds": -1},
        {"retrieval_cache_max_entries": -1},
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **values)


async def test_create_update_and_delete_invalidate(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    first = await _add(sessions, project_id, "cache first")
    await _warm(sessions, project_id)

    second = await _add(sessions, project_id, "cache second")
    assert len(cache) == 0  # evicted on commit
    result = await _warm(sessions, project_id)
    assert set(_ids(result)) == {first, second}

    async with sessions() as session:
        await memory_service.update_memory(
            session, first, MemoryUpdate(title="renamed")
        )
    result = await _warm(sessions, project_id)
    assert _ids(result) == [second]

    async with sessions() as session:
        await memory_service.delete_memory(session, second)
    assert _ids(await _retrieve(sessions, project_id)) == []


async def test_transitions_expiration_and_purge_invalidate(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    memory_id = await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)
    async with sessions() as session:
        await lifecycle_service.expire_memory(session, memory_id)
    assert _ids(await _retrieve(sessions, project_id)) == []

    history = RetrievalFilters(statuses=["expired"])
    await _warm(sessions, project_id, filters=history)
    async with sessions() as session:
        await lifecycle_service.soft_delete_memory(
            session, memory_id, retention_days=0
        )
    await _warm(sessions, project_id, filters=history)
    async with sessions() as session:
        before = (await session.get(Project, project_id)).memory_revision
    async with sessions() as session:
        await lifecycle_service.purge_memory(session, memory_id)
    async with sessions() as session:
        assert (await session.get(Project, project_id)).memory_revision > before
    result = await _retrieve(sessions, project_id, filters=history)
    assert not result.cached and result.items == []


async def test_consolidation_invalidates(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    ids = [
        await _add(sessions, project_id, "cache layer", "Redis is not used.")
        for _ in range(2)
    ]
    await _warm(sessions, project_id)
    async with sessions() as session:
        merged = await consolidation_service.consolidate_memories(
            session, project_id, ids
        )
    assert _ids(await _retrieve(sessions, project_id)) == [merged.memory.id]


async def test_conflicts_and_their_resolution_invalidate(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    older = await _add(sessions, project_id, "cache alpha", "first")
    newer = await _add(sessions, project_id, "cache beta", "second")
    await _warm(sessions, project_id)

    async with sessions() as session:
        conflict = await conflict_service.record_conflict(
            session, project_id, older, newer
        )
    assert set(_ids(await _retrieve(sessions, project_id))) != {older, newer}

    await _warm(sessions, project_id)
    async with sessions() as session:
        await conflict_service.resolve_conflict(session, conflict.id, "keep_both")
    assert set(_ids(await _retrieve(sessions, project_id))) == {older, newer}


async def test_new_relation_without_transition_invalidates(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    first = await _add(sessions, project_id, "cache alpha", "first")
    second = await _add(sessions, project_id, "cache beta", "second")
    third = await _add(sessions, project_id, "cache gamma", "third")
    async with sessions() as session:
        await conflict_service.record_conflict(session, project_id, first, second)
        await conflict_service.record_conflict(session, project_id, third, second)
    related = RetrievalFilters(statuses=["disputed"], related_to=first)
    assert third not in _ids(await _warm(sessions, project_id, filters=related))

    # Both sides are already disputed, so only the relation is new.
    async with sessions() as session:
        await conflict_service.record_conflict(session, project_id, first, third)
    assert third in _ids(await _retrieve(sessions, project_id, filters=related))


async def test_embedding_updates_invalidate(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    memory_id = await _add(sessions, project_id, "storage choice", "PostgreSQL")
    provider = embedding.DeterministicEmbeddingProvider(
        handler=lambda value: [1.0] + [0.0] * 1535
    )
    assert _ids(await _warm(sessions, project_id, query="database",
                            provider=provider)) == []
    async with sessions() as session:
        name, model = provider.identity
        await embedding_service.set_memory_embedding(
            session, memory_id, [1.0] + [0.0] * 1535, provider=name, model=model
        )
    result = await _retrieve(sessions, project_id, "database", provider=provider)
    assert not result.cached and result.semantic_used
    assert _ids(result) == [memory_id]


async def test_hits_skip_the_provider_and_failures_are_not_cached(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    await _add(sessions, project_id, "cache note")
    calls: list[str] = []
    fail = [True]

    def handler(value: str) -> list[float]:
        calls.append(value)
        if value == "cache" and fail[0]:
            raise embedding.EmbeddingProviderError("down")
        return [1.0] + [0.0] * 1535

    provider = embedding.DeterministicEmbeddingProvider(handler=handler)
    async with sessions() as session:
        await embedding_service.embed_pending_memories(
            session, project_id, provider=provider
        )
    calls.clear()

    for _ in range(2):
        degraded = await _retrieve(sessions, project_id, provider=provider)
        assert degraded.semantic_error and not degraded.cached
    fail[0] = False
    recovered = await _warm(sessions, project_id, provider=provider)
    assert recovered.semantic_used and recovered.semantic_error is None
    assert len(calls) == 3  # two failures, one success, none for the hit
    # A keyword-only ranking is a separate entry from the semantic one.
    assert not (await _retrieve(sessions, project_id)).cached


async def test_rollback_keeps_committed_cache_state(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    memory_id = await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)

    async with sessions() as session:
        memory = await lifecycle_service.lock_memory(session, memory_id)
        memory.title = "cache uncommitted"
        await lifecycle_service.record_memory_update(session, memory)
        await session.flush()
        # A writing transaction sees its own changes and caches nothing.
        inside = await retrieval_service.retrieve_memories(
            session, project_id, "cache"
        )
        assert not inside.cached
        assert inside.items[0].memory.title == "cache uncommitted"
        assert len(cache) == 1
        await session.rollback()
        await session.commit()  # must not evict for the rolled-back write

    assert len(cache) == 1
    result = await _retrieve(sessions, project_id)
    assert result.cached and result.items[0].memory.title == "cache note"

    # The rolled-back revision number is reused by the next committed write.
    async with sessions() as session:
        await memory_service.update_memory(
            session, memory_id, MemoryUpdate(title="cache committed")
        )
    result = await _retrieve(sessions, project_id)
    assert not result.cached
    assert result.items[0].memory.title == "cache committed"


async def test_savepoint_release_does_not_evict(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)
    async with sessions() as session:
        async with session.begin_nested():
            await lifecycle_service.increment_project_revision(session, project_id)
        assert len(cache) == 1
        await session.commit()
    assert len(cache) == 0


async def test_revision_alone_prevents_stale_results(
    sessions: Sessions, project_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory_id = await _add(sessions, project_id, "cache note")
    monkeypatch.setattr(cache, "invalidate_project", lambda _project: None)
    async with sessions() as reader:
        for _ in range(2):
            await retrieval_service.retrieve_memories(reader, project_id, "cache")
            await reader.commit()
        async with sessions() as session:
            await memory_service.update_memory(
                session, memory_id, MemoryUpdate(content="changed")
            )
        # The reader's identity map still holds the old row.
        result = await retrieval_service.retrieve_memories(
            reader, project_id, "cache"
        )
    assert not result.cached and result.items[0].memory.content == "changed"


async def test_change_from_another_process_is_visible(
    sessions: Sessions, project_id: uuid.UUID, test_database_url: str
) -> None:
    memory_id = await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)
    script = (
        "import asyncio, sys, uuid\n"
        "from app.database.connection import session_scope, dispose_engine\n"
        "from app.services import memory_service\n"
        "async def main():\n"
        "    async with session_scope() as session:\n"
        "        await memory_service.delete_memory(session, uuid.UUID(sys.argv[1]))\n"
        "    await dispose_engine()\n"
        "asyncio.run(main())\n"
    )
    env = {
        **os.environ,
        "MEMSYNC_DATABASE_URL": test_database_url,
        "PYTHONPATH": str(REPO_ROOT / "backend"),
    }
    await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, str(memory_id)],
        env=env,
        check=True,
        timeout=60,
    )
    assert len(cache) == 1  # this process was never told
    result = await _retrieve(sessions, project_id)
    assert not result.cached and result.items == []


async def test_unbumped_row_removal_is_not_served_from_cache(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    memory_id = await _add(sessions, project_id, "cache note")
    await _warm(sessions, project_id)
    async with sessions() as session:
        await session.execute(
            update(Memory)
            .where(Memory.id == memory_id)
            .values(deleted_at=datetime.now(timezone.utc))
        )
        await session.commit()
    result = await _retrieve(sessions, project_id)
    assert not result.cached and result.items == []


async def test_ordered_reads_use_the_retrieval_indexes(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    async with sessions() as session:
        await session.execute(text("SET LOCAL enable_seqscan = off"))
        await session.execute(text("SET LOCAL enable_sort = off"))
        await session.execute(text("SET LOCAL enable_bitmapscan = off"))
        for index, order in (
            (
                "ix_memories_retrieval_rank",
                "importance DESC, confidence DESC, updated_at DESC, id DESC",
            ),
            (
                "ix_memories_retrieval_recent",
                "updated_at DESC, created_at DESC, id DESC",
            ),
        ):
            plan = await session.scalars(
                text(
                    "EXPLAIN SELECT id FROM memories WHERE project_id = "
                    f"'{project_id}' AND status = 'active' AND deleted_at IS NULL "
                    f"ORDER BY {order} LIMIT 10"
                )
            )
            assert index in "\n".join(plan)
        await session.rollback()


async def test_search_memory_uses_the_cache(
    sessions: Sessions, project_id: uuid.UUID
) -> None:
    memory_id = await _add(sessions, project_id, "cache note")
    for _ in range(2):
        async with sessions() as session:
            found = await memory_service.search_memory(session, project_id, "cache")
        assert [memory.id for memory in found] == [memory_id]
    assert cache.hits == 1
    async with sessions() as session:
        assert await session.scalar(
            select(Project.memory_revision).where(Project.id == project_id)
        )
