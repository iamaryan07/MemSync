"""Milestone 10: hybrid retrieval, embeddings and space compatibility."""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.database.models import Memory, MemoryRelation, Project
from app.providers import embedding, llm
from app.schemas.memory import MemoryCreate, MemoryStatus, MemoryType, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.services import (
    embedding_service,
    memory_service,
    project_service,
    retrieval_service,
)
from app.services.retrieval_service import RetrievalFilters

pytestmark = pytest.mark.asyncio

API = "/api/v1"


def vec(*head: float, size: int = 1536) -> list[float]:
    return [float(value) for value in head] + [0.0] * (size - len(head))


def scripted(mapping: dict[str, list[float]]) -> embedding.DeterministicEmbeddingProvider:
    """Embed by the first matching keyword; unknown text is far from everything."""

    def handler(text: str) -> list[float]:
        for word, vector in mapping.items():
            if word in text.casefold():
                return vector
        return vec(0, 0, 0, 1)

    return embedding.DeterministicEmbeddingProvider(handler=handler)


def use_provider(monkeypatch: pytest.MonkeyPatch, provider) -> None:
    monkeypatch.setattr(
        embedding, "build_embedding_provider", lambda settings=None: provider
    )


@pytest.fixture(autouse=True)
def _provider_disabled(monkeypatch: pytest.MonkeyPatch):
    """Never let a developer's .env enable a real provider in these tests."""
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "disabled")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _project(session: AsyncSession, name: str = "Retrieval") -> uuid.UUID:
    project = await project_service.create_project(
        session, ProjectCreate(name=f"{name}-{uuid.uuid4().hex[:8]}")
    )
    return project.id


async def _memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    title: str,
    content: str = "details",
    **fields,
) -> uuid.UUID:
    agent = fields.pop("source_agent", None)
    memory_type = fields.pop("memory_type", MemoryType.NOTE)
    memory = await memory_service.create_memory(
        session,
        MemoryCreate(
            project_id=project_id,
            title=title,
            content=content,
            memory_type=memory_type,
            source_agent=agent,
        ),
    )
    memory_id = memory.id
    if fields:
        await session.execute(
            update(Memory).where(Memory.id == memory_id).values(**fields)
        )
        await session.commit()
    return memory_id


async def _set(session, memory_id, vector, provider="deterministic_test", model=None):
    await embedding_service.set_memory_embedding(
        session,
        memory_id,
        vector,
        provider=provider,
        model=model or "deterministic-test-embedding",
    )


def _ids(result) -> list[uuid.UUID]:
    return [item.memory.id for item in result.items]


async def _retrieve(session, project_id, query=None, **kwargs):
    return await retrieval_service.retrieve_memories(
        session, project_id, query, **kwargs
    )


async def _revision(session, project_id) -> int:
    return await session.scalar(
        select(Project.memory_revision).where(Project.id == project_id)
    )


async def _stored(session, memory_id) -> Memory:
    return await memory_service.get_memory(session, memory_id)


# --- structured and full-text retrieval ------------------------------------


async def test_structured_filters(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    old = datetime(2025, 1, 1, tzinfo=timezone.utc)
    arch = await _memory(
        db_session,
        project,
        "Arch",
        memory_type=MemoryType.ARCHITECTURE,
        source_agent="claude",
        importance=0.9,
    )
    task = await _memory(
        db_session,
        project,
        "Task",
        memory_type=MemoryType.TASK,
        source_agent="codex",
        confidence=0.4,
        created_at=old,
        updated_at=old,
    )
    candidate = await _memory(
        db_session, project, "Maybe", status=MemoryStatus.CANDIDATE.value
    )

    async def found(**kwargs) -> set[uuid.UUID]:
        return set(
            _ids(
                await _retrieve(db_session, project, filters=RetrievalFilters(**kwargs))
            )
        )

    assert await found() == {arch, task}
    assert await found(statuses=["candidate"]) == {candidate}
    assert await found(statuses=MemoryStatus.CANDIDATE) == {candidate}
    assert await found(memory_types=[MemoryType.TASK]) == {task}
    assert await found(categories=["working"]) == {task}
    assert await found(source_agents=["Claude"]) == {arch}
    assert await found(min_importance=0.8) == {arch}
    assert await found(min_confidence=0.5) == {arch}
    cutoff = old + timedelta(days=1)
    assert await found(created_before=cutoff) == {task}
    assert await found(created_after=cutoff) == {arch}
    assert await found(updated_before=cutoff) == {task}
    assert await found(updated_after=cutoff) == {arch}

    db_session.add(
        MemoryRelation(from_memory_id=task, to_memory_id=arch, relation_type="relates")
    )
    await db_session.commit()
    assert await found(related_to=arch) == {task}
    assert await found(related_to=task) == {arch}

    for bad in (
        {"statuses": []},
        {"categories": ["nope"]},
        {"memory_types": ["nope"]},
        {"min_importance": 2.0},
    ):
        with pytest.raises(InvalidDataError):
            await found(**bad)


async def test_full_text_stemming_and_literal_terms(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    migrations = await _memory(db_session, project, "Schema migrations", "Use Alembic")
    percent = await _memory(db_session, project, "Coverage", "target is 100%")
    await _memory(db_session, project, "Users", "we have 100 users")

    assert _ids(await _retrieve(db_session, project, "migrating")) == [migrations]
    assert _ids(await _retrieve(db_session, project, "100%")) == [percent]
    # Operators and stopwords are inert text, not query syntax.
    assert _ids(await _retrieve(db_session, project, "alembic | users")) == []
    assert _ids(await _retrieve(db_session, project, "the:*&!")) == []


# --- semantic retrieval ------------------------------------------------------


async def test_semantic_disabled_by_default(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    memory = await _memory(db_session, project, "Sign-in", "bearer tokens")
    await _set(db_session, memory, vec(1))

    result = await _retrieve(db_session, project, "authentication")
    assert result.items == []
    assert not result.semantic_used
    assert result.semantic_error is None


async def test_semantic_matches_different_wording(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    other = await _project(db_session, "Other")
    provider = scripted({"sign-in": vec(1), "authentication": vec(1, 0.1)})
    use_provider(monkeypatch, provider)
    near = await _memory(db_session, project, "Sign-in", "bearer tokens")
    await _memory(db_session, project, "Deploys", "weekly")  # beyond max distance
    await _memory(db_session, other, "Sign-in", "bearer tokens")

    result = await _retrieve(db_session, project, "authentication")
    assert result.semantic_used
    assert _ids(result) == [near]
    assert result.items[0].signals["keyword"] == 0.0
    assert result.items[0].signals["semantic"] > 0.9
    # The existing search contract uses the same engine.
    assert [
        memory.id
        for memory in await memory_service.search_memory(
            db_session, project, "authentication"
        )
    ] == [near]


async def test_incompatible_spaces_are_never_compared(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    wrong_provider = await _memory(db_session, project, "A")
    wrong_model = await _memory(db_session, project, "B")
    await _set(db_session, wrong_provider, vec(1), provider="ollama")
    await _set(db_session, wrong_model, vec(1), model="another-model")
    provider = scripted({"zzz": vec(1), "details": vec(1)})

    result = await _retrieve(db_session, project, "zzz", provider=provider)
    assert result.items == []
    assert not result.semantic_used
    assert provider.requests == []  # nothing comparable: provider not called

    compatible = await _memory(db_session, project, "C")
    await _set(db_session, compatible, vec(1))
    result = await _retrieve(db_session, project, "zzz", provider=provider)
    assert _ids(result) == [compatible]

    # A keyword hit from another space gets no semantic credit.
    result = await _retrieve(db_session, project, "details", provider=provider)
    scores = {item.memory.id: item.signals["semantic"] for item in result.items}
    assert scores == {compatible: 1.0, wrong_provider: 0.0, wrong_model: 0.0}


@pytest.mark.parametrize(
    "failure",
    [
        lambda text: vec(1, size=768),
        lambda text: vec(math.nan),
        lambda text: vec(0),
        lambda text: (_ for _ in ()).throw(
            embedding.EmbeddingProviderUnavailableError("down api_key=sk-secret123456")
        ),
    ],
)
async def test_provider_failure_degrades_to_keyword(
    db_session: AsyncSession, failure
) -> None:
    project = await _project(db_session)
    memory = await _memory(db_session, project, "Tokens")
    await _set(db_session, memory, vec(1))
    provider = embedding.DeterministicEmbeddingProvider(handler=failure)

    result = await _retrieve(db_session, project, "tokens", provider=provider)
    assert _ids(result) == [memory]
    assert not result.semantic_used
    assert result.semantic_error
    assert "sk-secret123456" not in result.semantic_error


async def test_misconfigured_provider_degrades(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    memory = await _memory(db_session, project, "Tokens")
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "mystery")
    get_settings.cache_clear()

    assert [
        item.id
        for item in await memory_service.search_memory(db_session, project, "tokens")
    ] == [memory]
    # Saving still works too.
    await _memory(db_session, project, "Still saved")


# --- ranking, pagination, bounds --------------------------------------------


async def test_ranking_signals_and_weights(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    now = datetime.now(timezone.utc)
    stable = await _memory(
        db_session,
        project,
        "Database",
        "PostgreSQL is the store",
        importance=0.9,
        updated_at=now - timedelta(days=365),
    )
    recent = await _memory(
        db_session,
        project,
        "Scratch",
        "PostgreSQL was restarted",
        importance=0.2,
        confidence=0.5,
    )
    # Recency alone does not override importance and confidence.
    assert _ids(await _retrieve(db_session, project, "postgresql")) == [stable, recent]
    assert _ids(await _retrieve(db_session, project)) == [stable, recent]

    recency_only = Settings(
        MEMSYNC_RETRIEVAL_WEIGHT_RECENCY=5.0,
        MEMSYNC_RETRIEVAL_WEIGHT_IMPORTANCE=0.0,
    )
    assert _ids(
        await _retrieve(db_session, project, "postgresql", settings=recency_only)
    ) == [recent, stable]

    # A title hit outranks a body-only hit when everything else is equal.
    in_title = await _memory(
        db_session, project, "Redis cache", "x", updated_at=now - timedelta(days=2)
    )
    in_body = await _memory(db_session, project, "Cache", "we use redis")
    assert _ids(await _retrieve(db_session, project, "redis")) == [in_title, in_body]


async def test_status_score_ranks_active_above_other_statuses(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    active = await _memory(db_session, project, "cache one")
    candidate = await _memory(
        db_session, project, "cache two", status=MemoryStatus.CANDIDATE.value
    )
    result = await _retrieve(
        db_session,
        project,
        "cache",
        filters=RetrievalFilters(statuses=["active", "candidate"]),
    )
    assert _ids(result) == [active, candidate]


async def test_deduplication_across_sources_and_copies(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    first = await _memory(db_session, project, "Cache", "Redis cache")
    second = await _memory(db_session, project, "cache", "redis   cache")
    await _set(db_session, first, vec(1))
    await _set(db_session, second, vec(1))

    result = await _retrieve(
        db_session, project, "redis", provider=scripted({"redis": vec(1)})
    )
    assert result.total == 1
    assert len(result.items) == 1


async def test_pagination_and_candidate_bounds(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    for index in range(7):
        await _memory(db_session, project, f"item {index}")

    pages = [
        await _retrieve(db_session, project, "item", limit=3, offset=offset)
        for offset in (0, 3, 6, 9)
    ]
    assert [len(page.items) for page in pages] == [3, 3, 1, 0]
    assert [page.has_more for page in pages] == [True, True, False, False]
    assert {page.total for page in pages} == {7}
    assert len({memory_id for page in pages for memory_id in _ids(page)}) == 7

    bounded = Settings(MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT=4)
    result = await _retrieve(db_session, project, "item", settings=bounded)
    assert result.total == 4

    for kwargs in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
        with pytest.raises(InvalidDataError):
            await _retrieve(db_session, project, "item", **kwargs)
    with pytest.raises(InvalidDataError):
        await _retrieve(db_session, project, "  ")
    with pytest.raises(NotFoundError):
        await _retrieve(db_session, uuid.uuid4(), "item")


async def test_search_limit_is_not_cut_by_candidate_limit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    for index in range(5):
        await _memory(db_session, project, f"item {index}")
    monkeypatch.setenv("MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT", "2")
    get_settings.cache_clear()

    found = await memory_service.search_memory(db_session, project, "item", limit=5)
    assert len(found) == 5


async def test_deleted_memories_are_excluded(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    memory = await _memory(db_session, project, "Secret plan")
    await _set(db_session, memory, vec(1))
    await memory_service.delete_memory(db_session, memory)

    provider = scripted({"secret": vec(1)})
    assert (await _retrieve(db_session, project, "secret", provider=provider)).items == []


# --- embedding storage -------------------------------------------------------


async def test_set_embedding_validates_and_bumps_revision(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    memory = await _memory(db_session, project, "A")
    before = await _stored(db_session, memory)
    updated_at, version = before.updated_at, before.version
    revision = await _revision(db_session, project)

    for bad in (vec(1, size=1535), vec(1, size=1537), vec(math.inf), vec(0)):
        with pytest.raises(InvalidDataError):
            await _set(db_session, memory, bad)
    with pytest.raises(InvalidDataError):
        await _set(db_session, memory, vec(1), provider=" ")
    with pytest.raises(ConflictError):
        await embedding_service.set_memory_embedding(
            db_session,
            memory,
            vec(1),
            provider="p",
            model="m",
            expected_version=version + 1,
        )
    assert await _revision(db_session, project) == revision

    await _set(db_session, memory, vec(1), provider="OLLAMA", model="m")
    stored = await _stored(db_session, memory)
    assert (stored.embedding_provider, stored.embedding_model) == ("ollama", "m")
    assert (stored.updated_at, stored.version) == (updated_at, version)
    assert await _revision(db_session, project) == revision + 1


async def test_writes_embed_and_content_changes_drop_stale_vectors(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    provider = scripted({"first": vec(1), "second": vec(0, 1)})
    use_provider(monkeypatch, provider)
    memory = await _memory(db_session, project, "first")
    assert (await _stored(db_session, memory)).embedding[0] == 1.0

    await memory_service.update_memory(
        db_session, memory, MemoryUpdate(title="second")
    )
    assert (await _stored(db_session, memory)).embedding[1] == 1.0

    # A type-only change keeps the vector, even with the provider switched off.
    use_provider(monkeypatch, None)
    await memory_service.update_memory(
        db_session, memory, MemoryUpdate(memory_type=MemoryType.DECISION)
    )
    assert (await _stored(db_session, memory)).embedding is not None

    await memory_service.update_memory(
        db_session, memory, MemoryUpdate(content="rewritten")
    )
    stored = await _stored(db_session, memory)
    assert stored.embedding is None
    assert stored.embedding_provider is None
    assert stored.embedding_model is None


async def test_embedding_failure_does_not_fail_the_write(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    use_provider(
        monkeypatch,
        embedding.DeterministicEmbeddingProvider(handler=lambda text: [1.0]),
    )
    memory = await _memory(db_session, project, "kept")
    assert (await _stored(db_session, memory)).embedding is None


async def test_backfill_embeds_missing_and_other_spaces(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    memories = [await _memory(db_session, project, f"m{i}") for i in range(3)]
    await _set(db_session, memories[0], vec(1), model="old-model")
    provider = embedding.DeterministicEmbeddingProvider()

    disabled = await embedding_service.embed_pending_memories(db_session, project)
    assert disabled.embedded == 0

    result = await embedding_service.embed_pending_memories(
        db_session, project, provider=provider, batch_size=2
    )
    assert (result.embedded, result.failed, result.error) == (3, 0, None)
    assert [len(batch) for batch in provider.requests] == [2, 1]
    for memory_id in memories:
        stored = await _stored(db_session, memory_id)
        assert stored.embedding_model == provider.model

    again = await embedding_service.embed_pending_memories(
        db_session, project, provider=provider
    )
    assert again.embedded == 0
    with pytest.raises(InvalidDataError):
        await embedding_service.embed_pending_memories(db_session, project, limit=0)


async def test_backfill_reports_provider_failure(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    for index in range(3):
        await _memory(db_session, project, f"m{index}")
    provider = embedding.DeterministicEmbeddingProvider(handler=lambda text: [1.0])

    result = await embedding_service.embed_pending_memories(
        db_session, project, provider=provider
    )
    assert (result.embedded, result.failed) == (0, 3)
    assert "1536" in result.error


async def test_backfill_discards_vectors_for_changed_memories(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    memory = await _memory(db_session, project, "before")

    class ConcurrentEdit(embedding.DeterministicEmbeddingProvider):
        async def _embed(self, texts):
            await memory_service.update_memory(
                db_session, memory, MemoryUpdate(content="after")
            )
            return await super()._embed(texts)

    result = await embedding_service.embed_pending_memories(
        db_session, project, provider=ConcurrentEdit()
    )
    assert (result.embedded, result.skipped) == (0, 1)
    assert (await _stored(db_session, memory)).embedding is None


# --- providers ---------------------------------------------------------------


async def test_ollama_provider_request_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def post(url, payload, headers, timeout):
        calls.append((url, payload, timeout))
        return {"embeddings": [vec(1) for _ in payload["input"]]}

    monkeypatch.setattr(llm, "_post_json", post)
    provider = embedding.OllamaEmbeddingProvider(model=" m ", timeout_seconds=5)
    assert provider.identity == ("ollama", "m")
    assert await provider.embed([]) == []
    assert len(await provider.embed(["a", "b"])) == 2
    assert calls == [
        (
            "http://127.0.0.1:11434/api/embed",
            {"model": "m", "input": ["a", "b"], "dimensions": 1536},
            5.0,
        )
    ]

    for response in ({}, {"embeddings": []}, {"embeddings": [vec(1, size=768)]}):
        monkeypatch.setattr(llm, "_post_json", lambda *a, r=response: r)
        with pytest.raises(embedding.EmbeddingProviderResponseError):
            await provider.embed(["a"])

    def down(*args):
        raise llm.LLMProviderUnavailableError("LLM provider is unavailable: refused")

    monkeypatch.setattr(llm, "_post_json", down)
    with pytest.raises(
        embedding.EmbeddingProviderUnavailableError, match="Embedding provider"
    ):
        await provider.embed(["a"])


async def test_provider_factory() -> None:
    assert embedding.build_embedding_provider(Settings()) is None
    built = embedding.build_embedding_provider(
        Settings(MEMSYNC_EMBEDDING_PROVIDER="ollama", MEMSYNC_EMBEDDING_MODEL="m")
    )
    assert isinstance(built, embedding.OllamaEmbeddingProvider)
    for overrides in (
        {"MEMSYNC_EMBEDDING_PROVIDER": "ollama"},
        {"MEMSYNC_EMBEDDING_PROVIDER": "mystery", "MEMSYNC_EMBEDDING_MODEL": "m"},
        {
            "MEMSYNC_EMBEDDING_PROVIDER": "ollama",
            "MEMSYNC_EMBEDDING_MODEL": "m",
            "MEMSYNC_EMBEDDING_BASE_URL": "http://user:pw@host",
        },
    ):
        with pytest.raises(embedding.EmbeddingProviderConfigurationError):
            embedding.build_embedding_provider(Settings(**overrides))


# --- public contract ---------------------------------------------------------


async def test_api_search_keeps_contract_with_semantic_provider(
    api_client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await _project(db_session)
    use_provider(monkeypatch, scripted({"sign-in": vec(1), "login": vec(1)}))
    memory = await _memory(db_session, project, "Sign-in", "bearer tokens")

    response = await api_client.get(
        f"{API}/projects/{project}/memories/search", params={"q": "login"}
    )
    assert response.status_code == 200
    [row] = response.json()
    assert row["id"] == str(memory)
    assert row["embedding_model"] == "deterministic-test-embedding"
    assert "embedding" not in row
    assert "score" not in row
