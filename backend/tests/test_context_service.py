"""Milestone 12: layered context assembly and hard token budgets."""

from __future__ import annotations

import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.claude import ClaudeAdapter
from app.agents.hooks import HOOK_CONTEXT_MAX_CHARS, process_hook
from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidDataError, NotFoundError
from app.core.redaction import REDACTED
from app.core.tokens import CharTokenCounter, build_token_counter
from app.database.models import Memory
from app.providers import embedding
from app.schemas.context import ContextLayerName
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryStatus, MemoryType
from app.schemas.project import ProjectCreate
from app.services import (
    context_service,
    event_service,
    lifecycle_service,
    memory_service,
    project_service,
)

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
OVERVIEW = ContextLayerName.OVERVIEW
KNOWLEDGE = ContextLayerName.KNOWLEDGE
WORKING = ContextLayerName.WORKING
HISTORY = ContextLayerName.HISTORY


@pytest.fixture(autouse=True)
def _default_settings(monkeypatch: pytest.MonkeyPatch):
    """Keep a developer's .env and tokenizer cache out of these tests."""
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "disabled")
    monkeypatch.setenv("MEMSYNC_CONTEXT_TOKENIZER", "chars")
    monkeypatch.setenv("MEMSYNC_CONTEXT_FALLBACK_CHARS_PER_TOKEN", "4")
    monkeypatch.delenv("TIKTOKEN_CACHE_DIR", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _project(session: AsyncSession, description: str | None = None) -> uuid.UUID:
    project = await project_service.create_project(
        session,
        ProjectCreate(name=f"Ctx-{uuid.uuid4().hex[:8]}", description=description),
    )
    return project.id


async def _memory(
    session: AsyncSession,
    project_id: uuid.UUID,
    title: str,
    content: str | None = None,
    memory_type: MemoryType = MemoryType.NOTE,
    agent: str | None = None,
) -> Memory:
    return await memory_service.create_memory(
        session,
        MemoryCreate(
            project_id=project_id,
            title=title,
            content=content or f"details about {title}",
            memory_type=memory_type,
            source_agent=agent,
        ),
    )


async def _event(
    session: AsyncSession,
    project_id: uuid.UUID,
    event_type: EventType,
    payload: dict,
    minutes: int = 0,
):
    event, _ = await event_service.record_event(
        session,
        EventCreate(
            event_id=event_service.generate_event_id(),
            project_id=project_id,
            agent="codex",
            event_type=event_type,
            payload=payload,
            timestamp=NOW + timedelta(minutes=minutes),
        ),
    )
    return event


async def _four_layers(session: AsyncSession) -> tuple[uuid.UUID, dict[str, Memory]]:
    project_id = await _project(session, "A Python service backed by PostgreSQL")
    memories = {
        key: await _memory(session, project_id, title, memory_type=kind, agent=agent)
        for key, title, kind, agent in (
            ("arch", "Layered design", MemoryType.ARCHITECTURE, "claude"),
            ("rule", "Naming rule", MemoryType.CONVENTION, None),
            ("task", "Add rate limits", MemoryType.TASK, None),
            ("fix", "Pool exhaustion fix", MemoryType.BUGFIX, None),
        )
    }
    await _event(
        session, project_id, EventType.FILE_MODIFIED, {"file_path": "src/limits.py"}
    )
    return project_id, memories


def _ids(context, name: ContextLayerName) -> list[uuid.UUID]:
    return [item.id for layer in context.layers if layer.name is name for item in layer.items]


async def test_four_layers_are_composed_in_order_with_provenance(
    db_session: AsyncSession,
) -> None:
    project_id, memories = await _four_layers(db_session)
    context = await context_service.assemble_context(db_session, project_id)

    assert [layer.name for layer in context.layers] == [
        OVERVIEW,
        KNOWLEDGE,
        WORKING,
        HISTORY,
    ]
    assert _ids(context, OVERVIEW) == [project_id, memories["arch"].id]
    assert _ids(context, KNOWLEDGE) == [memories["rule"].id]
    assert _ids(context, WORKING)[0] == memories["task"].id
    assert _ids(context, HISTORY) == [memories["fix"].id]
    positions = [
        context.text.index(f"{layer.title}:") for layer in context.layers
    ]
    assert positions == sorted(positions)
    assert "A Python service backed by PostgreSQL" in context.text
    assert "src/limits.py" in context.text

    arch = context.layers[0].items[1]
    assert (arch.kind, arch.source_agent, arch.version) == ("memory", "claude", 1)
    assert arch.extraction_method == "explicit" and arch.confidence == 1.0
    assert f"(mem {str(arch.id)[:8]}, claude)" in context.text
    event = context.layers[2].items[1]
    assert event.kind == "event" and event.source_agent == "codex"
    assert context.omitted == 0
    assert context.tokenizer == "chars/4"
    assert context.token_count == CharTokenCounter(4).count(context.text)
    assert context.token_budget == get_settings().context_token_budget


async def test_budget_is_a_hard_ceiling_at_every_size(
    db_session: AsyncSession,
) -> None:
    project_id, _ = await _four_layers(db_session)
    for index in range(6):
        await _memory(db_session, project_id, f"Note {index}", "word " * 200)
    counter = CharTokenCounter(4)
    full = await context_service.assemble_context(
        db_session, project_id, token_budget=100_000
    )
    for budget in [1, 2, 5, 10, 25, 26, 40, 60, 90, 130, 200, 350, 600]:
        context = await context_service.assemble_context(
            db_session, project_id, token_budget=budget
        )
        assert counter.count(context.text) == context.token_count <= budget
        assert (context.text == "") == (budget < counter.count(full.text.split("\n")[0]))
        assert context.omitted > 0 or budget > 200

    tiny = await context_service.assemble_context(db_session, project_id, token_budget=1)
    assert tiny.text == "" and tiny.token_count == 0
    assert all(not layer.items for layer in tiny.layers)


async def test_layers_take_turns_and_long_lines_are_compacted(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    for index in range(8):
        await _memory(db_session, project_id, f"Note {index}", f"{index} " + "n" * 600)
    fix = await _memory(
        db_session, project_id, "Old fix", memory_type=MemoryType.BUGFIX
    )

    context = await context_service.assemble_context(
        db_session, project_id, token_budget=260
    )
    # The last layer still gets its turn although knowledge alone overflows.
    assert _ids(context, HISTORY) == [fix.id]
    knowledge = context.layers[1].items
    assert 1 <= len(knowledge) < 8
    assert any(item.compacted for item in knowledge)
    assert f"({context.omitted} more item(s) omitted" in context.text


async def test_duplicates_and_noise_are_left_out(db_session: AsyncSession) -> None:
    project_id = await _project(db_session)
    await _memory(db_session, project_id, "Retry", "Use backoff")
    await _memory(db_session, project_id, "retry", "use   BACKOFF", MemoryType.TASK)
    await _event(
        db_session, project_id, EventType.DECISION_RECORDED, {"decision": "Use backoff"}
    )
    await _event(db_session, project_id, EventType.SESSION_STARTED, {"source": "x"})
    for minutes in (1, 2):
        await _event(
            db_session, project_id, EventType.TASK_STARTED, {"task": "Tune it"}, minutes
        )

    context = await context_service.assemble_context(db_session, project_id)
    assert context.text.casefold().count("backoff") == 1
    assert context.text.count("Tune it") == 1
    assert "session_started" not in context.text


async def test_only_active_undeleted_memories_of_the_project_are_used(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    other = await _project(db_session, "Other project description")
    await _memory(db_session, other, "Other secret plan")
    await _event(db_session, other, EventType.TASK_STARTED, {"task": "Other task"})
    await _memory(db_session, project_id, "Kept")
    deleted = await _memory(db_session, project_id, "Removed")
    await memory_service.delete_memory(db_session, deleted.id)
    stale = await _memory(db_session, project_id, "Outdated")
    await lifecycle_service.transition_memory(
        db_session, stale.id, MemoryStatus.EXPIRED, actor="test", reason="old"
    )

    context = await context_service.assemble_context(db_session, project_id)
    assert "Kept" in context.text
    for absent in ("Other", "Removed", "Outdated"):
        assert absent not in context.text
    with pytest.raises(NotFoundError):
        await context_service.assemble_context(db_session, uuid.uuid4())


async def test_query_prioritizes_relevant_knowledge(db_session: AsyncSession) -> None:
    project_id = await _project(db_session)
    wanted = await _memory(db_session, project_id, "Invoice rounding")
    for index in range(3):
        await _memory(db_session, project_id, f"Unrelated {index}")

    exact = await context_service.assemble_context(
        db_session, project_id, "invoice rounding"
    )
    partial = await context_service.assemble_context(
        db_session, project_id, "fix the invoice export"
    )
    assert _ids(exact, KNOWLEDGE)[0] == wanted.id
    assert _ids(partial, KNOWLEDGE)[0] == wanted.id
    assert len(_ids(partial, KNOWLEDGE)) == 4


async def test_stored_secrets_are_redacted_in_the_package(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session, "password=hunter2")
    memory = await _memory(db_session, project_id, "Config")
    await db_session.execute(
        update(Memory).where(Memory.id == memory.id).values(content="api_key=abc12345xyz")
    )
    context = await context_service.assemble_context(db_session, project_id)
    assert REDACTED in context.text
    assert "hunter2" not in context.text and "abc12345xyz" not in context.text


async def test_empty_project_and_invalid_arguments(db_session: AsyncSession) -> None:
    project_id = await _project(db_session)
    context = await context_service.assemble_context(db_session, project_id)
    assert "none stored yet" in context.text
    for kwargs in (
        {"token_budget": 0},
        {"token_budget": context_service.MAX_TOKEN_BUDGET + 1},
        {"max_chars": 0},
        {"layer_limit": 0},
        {"layer_limit": 101},
        {"event_limit": -1},
    ):
        with pytest.raises(InvalidDataError):
            await context_service.assemble_context(db_session, project_id, **kwargs)


async def test_custom_counter_and_semantic_provider_are_honoured(
    db_session: AsyncSession,
) -> None:
    class Words:
        name = "words"

        def count(self, text: str) -> int:
            return len(text.split())

    project_id = await _project(db_session)
    for index in range(5):
        await _memory(db_session, project_id, f"Note {index}")
    context = await context_service.assemble_context(
        db_session,
        project_id,
        "note",
        token_budget=30,
        counter=Words(),
        provider=embedding.DeterministicEmbeddingProvider(),
    )
    assert context.tokenizer == "words"
    assert context.token_count == len(context.text.split()) <= 30


async def test_character_fallback_is_deterministic_and_conservative() -> None:
    counter = CharTokenCounter(4)
    assert counter.count("") == 0
    assert counter.count("abcde") == 2
    assert counter.count("é漢🙂") == 2 + 3 + 4
    with pytest.raises(ValueError):
        CharTokenCounter(0)


async def test_tokenizer_selection_and_missing_tokenizer_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def counter(choice: str) -> str:
        return build_token_counter(
            Settings(_env_file=None, MEMSYNC_CONTEXT_TOKENIZER=choice)
        ).name

    monkeypatch.setitem(sys.modules, "tiktoken", None)  # not installed
    for choice in ("chars", "auto", "tiktoken", "tiktoken:cl100k_base", "bogus"):
        assert counter(choice) == "chars/4"

    fake = types.ModuleType("tiktoken")
    fake.get_encoding = lambda name: types.SimpleNamespace(
        encode=lambda text, **_: text.split()
    )
    monkeypatch.setitem(sys.modules, "tiktoken", fake)
    assert counter("auto") == "chars/4"  # never downloads by default
    assert counter("tiktoken") == "tiktoken:cl100k_base"
    assert counter("tiktoken:other") == "tiktoken:other"
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", "/nonexistent-cache")
    assert counter("auto") == "tiktoken:cl100k_base"

    for name in (
        "MEMSYNC_CONTEXT_TOKEN_BUDGET",
        "MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET",
        "MEMSYNC_CONTEXT_FALLBACK_CHARS_PER_TOKEN",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{name: 0})


@pytest.mark.parametrize("budget", [1, 80, 100_000])
async def test_session_start_hook_respects_token_and_character_limits(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    budget: int,
) -> None:
    monkeypatch.setenv("MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET", str(budget))
    get_settings.cache_clear()
    payload = {
        "hook_event_name": "SessionStart",
        "session_id": f"ctx-{uuid.uuid4().hex}",
        "cwd": str(tmp_path),
        "source": "startup",
    }
    start = await process_hook(ClaudeAdapter(), payload, db_session, now=NOW)
    for index in range(20):
        await _memory(db_session, start.project_id, f"Note {index}", "z" * 1000)

    outcome = await process_hook(ClaudeAdapter(), payload, db_session, now=NOW)
    if budget == 1:
        assert outcome.output is None and outcome.event_ids
        return
    text = outcome.output["hookSpecificOutput"]["additionalContext"]
    assert CharTokenCounter(4).count(text) <= budget
    assert len(text) <= HOOK_CONTEXT_MAX_CHARS
    assert "Note " in text
    if budget > 80:  # cut by the character limit, and says so
        assert "more item(s) omitted" in text


async def test_project_context_keeps_its_contract_with_ranked_selection(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    important = await _memory(db_session, project_id, "Important")
    await db_session.execute(
        update(Memory).where(Memory.id == important.id).values(importance=1.0)
    )
    for index in range(3):
        await _memory(db_session, project_id, f"Later {index}")

    bounded = await memory_service.get_project_context(
        db_session, project_id, memory_limit=2
    )
    assert important.id in {memory.id for memory in bounded.memories}
    assert len(bounded.memories) == 2
    assert bounded.counts.total_memories == 4
    stamps = [memory.updated_at for memory in bounded.memories]
    assert stamps == sorted(stamps, reverse=True)
    assert set(bounded.model_dump()) == {
        "project",
        "memories",
        "recent_events",
        "counts",
    }


async def test_project_context_pages_beyond_one_retrieval_page(
    db_session: AsyncSession,
) -> None:
    project_id = await _project(db_session)
    db_session.add_all(
        Memory(
            project_id=project_id,
            title=f"Bulk {index}",
            content="c",
            memory_type="note",
            category="semantic",
            status="active",
        )
        for index in range(130)
    )
    await db_session.commit()

    context = await memory_service.get_project_context(
        db_session, project_id, memory_limit=120
    )
    assert len({memory.id for memory in context.memories}) == 120
