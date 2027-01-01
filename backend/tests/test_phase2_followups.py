"""Fixes after the Phase 2 review: capture, embeddings, LLM conflicts, worker."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter
from app.agents.hooks import process_hook
from app.agents.statements import MAX_STATEMENTS, extract_statements
from app.core.config import get_settings
from app.database.models import Memory, Project
from app.providers import embedding
from app.providers.llm import DeterministicLLMProvider, LLMProvider, LLMResponse
from app.schemas.event import EventCreate
from app.schemas.memory import MemoryCreate, MemoryType, MemoryUpdate
from app.schemas.project import ProjectCreate
from app.services import (
    conflict_llm_service,
    conflict_service,
    event_service,
    management_service,
    memory_service,
    project_service,
    worker_service,
)

REPLY = """I added JWT middleware.

- Decision: use refresh tokens because sessions must survive restarts
- **Fixed:** login crash caused by an expired pool connection

```
Decision: this is example code and must not be captured
```
"""


async def _project(session: AsyncSession) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(name=f"fu-{suffix}", root_path=f"/tmp/fu-{suffix}"),
    )


async def _memories(session: AsyncSession, project_id: uuid.UUID) -> list[Memory]:
    return list(
        (
            await session.execute(
                select(Memory)
                .where(Memory.project_id == project_id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )


def _use_embeddings(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = embedding.DeterministicEmbeddingProvider()
    monkeypatch.setattr(
        embedding, "build_embedding_provider", lambda *a, **k: provider
    )


async def _record_decision(
    session: AsyncSession, project_id: uuid.UUID, text: str
) -> None:
    await event_service.record_event(
        session,
        EventCreate(
            event_id=f"fu-{uuid.uuid4().hex}",
            project_id=project_id,
            agent="claude",
            event_type="decision_recorded",
            payload={"decision": text},
            timestamp=datetime.now(timezone.utc),
        ),
        process_inline=False,
    )


# --- capture ---------------------------------------------------------------


def test_statements_are_taken_from_markers_and_clear_phrasings() -> None:
    found = [payload for _, payload, _ in extract_statements(REPLY)]
    assert [p.get("decision") or p.get("error") for p in found] == [
        "use refresh tokens because sessions must survive restarts",
        "login crash caused by an expired pool connection",
    ]
    cued = extract_statements(
        "I decided to keep PostgreSQL for the queue. "
        "I fixed the race condition bug in the worker."
    )
    assert [kind.value for kind, _, _ in cued] == [
        "decision_recorded",
        "error_resolved",
    ]


@pytest.mark.parametrize(
    "reply",
    [
        "I updated the file and ran the tests. Everything passes.",
        "Should I have decided to use Redis here?",
        "Decision: should we use Redis?",
        "Fixed: typo",
        "We could decide to use Redis later.",
    ],
)
def test_ordinary_replies_are_not_captured(reply: str) -> None:
    assert extract_statements(reply) == []


def test_statements_are_bounded_and_redacted() -> None:
    reply = "\n".join(f"Decision: keep module number {i}" for i in range(20))
    assert len(extract_statements(reply)) == MAX_STATEMENTS
    [(_, payload, _)] = extract_statements(
        "Decision: authenticate with ghp_" + "a" * 36
    )
    assert "ghp_" not in payload["decision"]


@pytest.mark.parametrize("adapter", [ClaudeAdapter, CodexAdapter])
async def test_stop_hook_alone_yields_candidates(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    adapter,
) -> None:
    # Even the most permissive policy must not activate text parsed from chat.
    monkeypatch.setenv("MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE", "0")
    get_settings.cache_clear()
    try:
        payload = {
            "hook_event_name": "Stop",
            "session_id": "fu-stop",
            "cwd": str(tmp_path),
            "last_assistant_message": REPLY,
        }
        first = await process_hook(adapter(), payload, db_session)
        await process_hook(adapter(), payload, db_session)  # repeated hook
    finally:
        get_settings.cache_clear()
    memories = await _memories(db_session, first.project_id)
    assert sorted((m.category, m.status) for m in memories) == [
        ("episodic", "candidate"),
        ("semantic", "candidate"),
    ]


# --- conflicts -------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("The backend uses Flask.", "We migrated the backend from Flask to FastAPI."),
        (
            "Auth tokens expire after 1 hour.",
            "Auth tokens now expire after 24 hours.",
        ),
    ],
)
def test_reworded_changes_are_contradictions(first: str, second: str) -> None:
    assert conflict_service.detect_contradiction(first, second) is not None


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("The frontend uses Flask.", "We migrated the backend from Flask to FastAPI."),
        ("The backend uses Django.", "We migrated the backend from Flask to FastAPI."),
    ],
)
def test_unrelated_migrations_are_not_contradictions(first: str, second: str) -> None:
    assert conflict_service.detect_contradiction(first, second) is None


class _AgreeingProvider(LLMProvider):
    """Says every pair conflicts, quoting each side."""

    provider_name = "test"

    def __init__(self) -> None:
        super().__init__(model="agreeing")

    async def generate(self, request):
        data = json.loads(request.user_prompt)
        older, newer = data["older_memory"], data["newer_memory"]
        return LLMResponse(
            text=json.dumps(
                {
                    "project_id": data["project_id"],
                    "older_memory_id": older["memory_id"],
                    "newer_memory_id": newer["memory_id"],
                    "is_conflict": True,
                    "conflict_type": "contradiction",
                    "recommendation": "supersede_older",
                    "reason": "The two describe different session stores.",
                    "confidence": 1.0,
                    "evidence": [
                        {"memory_id": m["memory_id"], "quote": m["content"]}
                        for m in (older, newer)
                    ],
                }
            ),
            provider="test",
            model="agreeing",
        )


async def _two_memories(session: AsyncSession) -> uuid.UUID:
    project = await _project(session)
    for content in (
        "Sessions are kept in server memory.",
        "Redis holds all sessions.",
    ):
        await memory_service.create_memory(
            session,
            MemoryCreate(
                project_id=project.id,
                title="Sessions",
                content=content,
                memory_type=MemoryType.ARCHITECTURE,
            ),
        )
    return project.id


async def test_llm_detection_disputes_but_never_resolves(
    db_session: AsyncSession,
) -> None:
    project_id = await _two_memories(db_session)
    result = await conflict_llm_service.detect_conflicts_with_llm(
        db_session, project_id, provider=_AgreeingProvider()
    )
    assert [c.status.value for c in result.conflicts] == ["disputed"]
    assert {m.status for m in await _memories(db_session, project_id)} == {"disputed"}
    again = await conflict_llm_service.detect_conflicts_with_llm(
        db_session, project_id, provider=_AgreeingProvider()
    )
    assert again.conflicts == []


async def test_invalid_llm_output_changes_nothing(db_session: AsyncSession) -> None:
    project_id = await _two_memories(db_session)
    result = await conflict_llm_service.detect_conflicts_with_llm(
        db_session, project_id, provider=DeterministicLLMProvider("not json")
    )
    assert result.conflicts == [] and result.errors
    assert {m.status for m in await _memories(db_session, project_id)} == {"active"}


async def test_llm_endpoints(api_client, db_session: AsyncSession) -> None:
    project_id = await _two_memories(db_session)
    disabled = await api_client.post(f"/api/v1/projects/{project_id}/conflicts/detect-llm")
    assert disabled.status_code == 422, disabled.text
    missing = await api_client.post(
        f"/api/v1/projects/{project_id}/conflicts/{uuid.uuid4()}/analyze"
    )
    assert missing.status_code == 404
    backfill = await api_client.post(f"/api/v1/projects/{project_id}/embeddings/backfill")
    assert backfill.json()["embedded"] == 0


# --- embeddings and worker -------------------------------------------------


async def test_extracted_candidates_are_embedded(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    _use_embeddings(monkeypatch)
    await _record_decision(db_session, project.id, "Queue jobs in PostgreSQL")
    await management_service.process_pending(db_session, project.id, worker_id="t")
    [memory] = await _memories(db_session, project.id)
    assert memory.embedding is not None and memory.embedding_model


async def test_stop_hook_embeds_what_it_extracts(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_embeddings(monkeypatch)
    outcome = await process_hook(
        ClaudeAdapter(),
        {
            "hook_event_name": "Stop",
            "session_id": "fu-embed",
            "cwd": str(tmp_path),
            "last_assistant_message": "Decision: queue jobs in PostgreSQL",
        },
        db_session,
    )
    [memory] = await _memories(db_session, outcome.project_id)
    assert memory.embedding is not None


async def test_worker_cycle_extracts_embeds_and_expires(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _project(db_session)
    stale = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="Task",
            content="Currently wiring the login form",
            memory_type=MemoryType.TASK,
        ),
    )
    await db_session.execute(
        update(Memory)
        .where(Memory.id == stale.id)
        .values(updated_at=datetime.now(timezone.utc) - timedelta(days=30))
    )
    await db_session.commit()
    await _record_decision(db_session, project.id, "Queue jobs in PostgreSQL")
    _use_embeddings(monkeypatch)

    cycle = await worker_service.run_cycle(db_session, project_id=project.id)

    assert (cycle.extracted, cycle.expired, cycle.errors) == (1, 1, [])
    assert cycle.embedded == 1


async def test_session_start_expires_stale_working_memory(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    payload = {
        "hook_event_name": "SessionStart",
        "session_id": "fu-start",
        "cwd": str(tmp_path),
        "source": "startup",
    }
    project_id = (await process_hook(ClaudeAdapter(), payload, db_session)).project_id
    stale = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project_id,
            title="Task",
            content="Currently wiring the login form",
            memory_type=MemoryType.TASK,
        ),
    )
    await db_session.execute(
        update(Memory)
        .where(Memory.id == stale.id)
        .values(updated_at=datetime.now(timezone.utc) - timedelta(days=30))
    )
    await db_session.commit()

    outcome = await process_hook(ClaudeAdapter(), payload, db_session)

    context = outcome.output["hookSpecificOutput"]["additionalContext"]
    assert "login form" not in context
    [memory] = await _memories(db_session, project_id)
    assert memory.status == "expired"


# --- confirmation and duplicates -------------------------------------------


@pytest.mark.parametrize(
    ("agent", "flag", "expected"),
    [(None, None, True), ("claude", None, False), ("claude", True, True)],
)
async def test_agent_saves_are_not_user_confirmed_by_default(
    db_session: AsyncSession, agent, flag, expected: bool
) -> None:
    project = await _project(db_session)
    memory = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="Queue",
            content="Jobs are queued in PostgreSQL.",
            source_agent=agent,
            user_confirmed=flag,
        ),
    )
    assert (memory.status, memory.user_confirmed) == ("active", expected)


async def test_rewriting_a_confirmed_memory_drops_the_confirmation(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    memory = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id, title="Queue", content="Jobs use PostgreSQL."
        ),
    )
    retyped = await memory_service.update_memory(
        db_session,
        memory.id,
        MemoryUpdate(memory_type=MemoryType.DECISION, user_confirmed=False),
    )
    assert retyped.user_confirmed
    reworded = await memory_service.update_memory(
        db_session,
        memory.id,
        MemoryUpdate(content="Jobs use Redis.", user_confirmed=False),
    )
    assert not reworded.user_confirmed


async def test_event_about_a_saved_memory_adds_no_candidate(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    saved = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id, title="Money", content="Money is in paise."
        ),
    )
    await event_service.record_event(
        db_session,
        EventCreate(
            event_id=f"fu-{uuid.uuid4().hex}",
            project_id=project.id,
            agent="opencode",
            event_type="decision_recorded",
            payload={"decision": "Store money in paise", "memory_id": str(saved.id)},
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert [m.id for m in await _memories(db_session, project.id)] == [saved.id]


@pytest.mark.parametrize(
    ("agent", "summary", "candidates"),
    [
        (
            "opencode",
            "Recorded the decision: money amounts are stored as integer paise, "
            "never floats.",
            0,
        ),
        (
            "opencode",
            "Recorded user-confirmed UTC timestamp storage decision; no code changes.",
            0,
        ),
        ("opencode", "Added the checkout endpoint for integer paise totals.", 1),
        ("claude", "Money amounts are stored as integer paise, never floats.", 1),
    ],
)
async def test_task_summary_restating_a_save_is_not_a_candidate(
    db_session: AsyncSession, agent: str, summary: str, candidates: int
) -> None:
    project = await _project(db_session)
    await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="All money amounts stored as integer paise, never floats",
            content="Avoids rounding errors.",
            source_agent="opencode",
        ),
    )
    await event_service.record_event(
        db_session,
        EventCreate(
            event_id=f"fu-{uuid.uuid4().hex}",
            project_id=project.id,
            agent=agent,
            event_type="task_completed",
            payload={"summary": summary},
            timestamp=datetime.now(timezone.utc),
        ),
    )
    assert len(await _memories(db_session, project.id)) == 1 + candidates
