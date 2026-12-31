"""Regression tests for defects found reviewing Phase 2 Milestones 1-8."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.database.models import EventGroup, Memory, ProcessingJob, Project
from app.providers.llm import (
    DeterministicLLMProvider,
    LLMRequest,
    OllamaLLMProvider,
    OpenAICompatibleLLMProvider,
)
from app.schemas.event import STOP_HOOK_ORIGIN, EventCreate, EventType
from app.schemas.llm_extraction import LLMMemoryExtractionBatch
from app.schemas.memory import MemoryCreate, MemoryType, MemoryUpdate
from app.schemas.processing_job import ProcessingJobCreate
from app.schemas.project import ProjectCreate
from app.services import (
    conflict_service,
    event_service,
    extraction_service,
    lifecycle_service,
    memory_service,
    processing_job_service,
    project_service,
)
from memsync_cli.database import get_overview

NOW = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)


async def _project(session: AsyncSession) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(name=f"fix-{suffix}", root_path=f"/tmp/fix-{suffix}"),
    )


async def _record(
    session: AsyncSession,
    project: Project,
    payload: dict,
    *,
    event_type: EventType = EventType.DECISION_RECORDED,
    minutes: int = 0,
):
    event, _ = await event_service.record_event(
        session,
        EventCreate(
            event_id=f"evt_{uuid.uuid4().hex}",
            project_id=project.id,
            agent="claude",
            event_type=event_type,
            payload=payload,
            timestamp=NOW + timedelta(minutes=minutes),
        ),
    )
    return event


async def _memories(session: AsyncSession, project: Project) -> list[Memory]:
    result = await session.execute(
        select(Memory)
        .where(Memory.project_id == project.id)
        .order_by(Memory.created_at, Memory.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _save(session: AsyncSession, project: Project, content: str) -> Memory:
    return await memory_service.create_memory(
        session,
        MemoryCreate(
            project_id=project.id,
            title=content,
            content=content,
            memory_type=MemoryType.ARCHITECTURE,
        ),
    )


@pytest.mark.parametrize("removal", ["delete", "purge", "edit"])
async def test_removed_or_edited_memory_is_not_extracted_again(
    db_session: AsyncSession, removal: str
) -> None:
    project = await _project(db_session)
    await _record(db_session, project, {"decision": "Use tabs"})
    (original,) = await _memories(db_session, project)
    original_id = original.id

    if removal == "edit":
        await memory_service.update_memory(
            db_session, original_id, MemoryUpdate(content="Use spaces")
        )
    else:
        await memory_service.delete_memory(db_session, original_id, retention_days=0)
    if removal == "purge":
        await lifecycle_service.purge_memory(db_session, original_id)

    await _record(db_session, project, {"decision": "Use ruff"}, minutes=1)

    contents = [
        memory.content
        for memory in await _memories(db_session, project)
        if memory.deleted_at is None
    ]
    expected = ["Use spaces", "Use ruff"] if removal == "edit" else ["Use ruff"]
    assert sorted(contents) == sorted(expected)


async def test_llm_does_not_recreate_a_deleted_memory(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    event = await _record(db_session, project, {"decision": "Use tabs"})
    (original,) = await _memories(db_session, project)
    await memory_service.delete_memory(db_session, original.id)
    group_id = await db_session.scalar(
        select(EventGroup.id).where(EventGroup.project_id == project.id)
    )
    provider = DeterministicLLMProvider(
        [_proposal(project.id, event.id, "Use tabs", "Use tabs")]
    )

    result = await extraction_service.process_group_with_llm(
        db_session, group_id, provider=provider
    )

    assert (result.created_count, result.duplicate_count) == (0, 1)


def _proposal(project_id, event_id, content: str, quote: str) -> str:
    return json.dumps(
        {
            "project_id": str(project_id),
            "memories": [
                {
                    "title": content,
                    "content": content,
                    "memory_type": "decision",
                    "category": "semantic",
                    "confidence": 0.9,
                    "importance": 0.5,
                    "evidence": [{"event_id": str(event_id), "quote": quote}],
                }
            ],
        }
    )


@pytest.mark.parametrize("quote", ["e", "Postgr", "decision_recorded"])
async def test_llm_evidence_quote_must_be_real(
    db_session: AsyncSession, quote: str
) -> None:
    project = await _project(db_session)
    event = await _record(db_session, project, {"decision": "Use PostgreSQL 17"})
    group_id = await db_session.scalar(
        select(EventGroup.id).where(EventGroup.project_id == project.id)
    )
    provider = DeterministicLLMProvider(
        [_proposal(project.id, event.id, "Something invented", quote)]
    )

    result = await extraction_service.process_group_with_llm(
        db_session, group_id, provider=provider
    )

    assert (result.created_count, result.rejected_count) == (0, 1)


async def test_event_group_is_not_locked_while_provider_runs(
    db_engine: AsyncEngine,
) -> None:
    """Needs real commits: a second connection must be able to lock the group."""
    async with AsyncSession(db_engine, expire_on_commit=False, autoflush=False) as session:
        project = await _project(session)
        project_id = project.id
        try:
            event = await _record(session, project, {"decision": "Use uv"})
            group_id = await session.scalar(
                select(EventGroup.id).where(EventGroup.project_id == project_id)
            )
            locked_elsewhere: list[uuid.UUID] = []

            async def _provide(request: LLMRequest) -> str:
                async with db_engine.connect() as other:
                    row = await other.execute(
                        text(
                            "SELECT id FROM event_groups WHERE id = :id "
                            "FOR UPDATE NOWAIT"
                        ),
                        {"id": group_id},
                    )
                    locked_elsewhere.append(row.scalar_one())
                    await other.rollback()
                return _proposal(project_id, event.id, "Project uses uv", "Use uv")

            result = await extraction_service.process_group_with_llm(
                session, group_id, provider=DeterministicLLMProvider(handler=_provide)
            )
            await session.commit()

            assert locked_elsewhere == [group_id]
            assert result.created_count == 1
        finally:
            await session.rollback()
            # Events restrict agent deletion only; the project cascades the rest.
            await session.execute(
                text("DELETE FROM projects WHERE id = :id"), {"id": project_id}
            )
            await session.commit()


async def test_due_retry_is_claimed_before_newer_jobs(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)

    async def _enqueue(key: str, at: datetime) -> uuid.UUID:
        job, _ = await processing_job_service.enqueue_job(
            db_session,
            ProcessingJobCreate(
                project_id=project.id, job_type="test", deduplication_key=key
            ),
        )
        await db_session.execute(
            text("UPDATE processing_jobs SET created_at = :at WHERE id = :id"),
            {"at": at, "id": job.id},
        )
        await db_session.commit()
        return job.id

    retried = await _enqueue("retried", NOW)
    await db_session.execute(
        text("UPDATE processing_jobs SET next_retry_at = :at WHERE id = :id"),
        {"at": NOW + timedelta(minutes=1), "id": retried},
    )
    await db_session.commit()
    await _enqueue("newer", NOW + timedelta(minutes=2))

    claimed = await processing_job_service.claim_next_job(
        db_session, "worker", project_id=project.id, now=NOW + timedelta(minutes=3)
    )

    assert claimed is not None and claimed.id == retried
    assert (await db_session.get(ProcessingJob, retried)).status == "processing"


@pytest.mark.parametrize("how", ["delete", "supersede", "activate", "expire_batch"])
async def test_settling_one_side_releases_the_other(
    db_session: AsyncSession, how: str
) -> None:
    project = await _project(db_session)
    first = await _save(db_session, project, "Backend uses Flask")
    second = await _save(db_session, project, "Backend uses FastAPI")
    first_id, second_id = first.id, second.id
    assert second.status == "disputed"

    if how == "delete":
        await memory_service.delete_memory(db_session, first_id)
    elif how == "supersede":
        await lifecycle_service.transition_memory(db_session, first_id, "superseded")
    elif how == "activate":
        await lifecycle_service.transition_memory(db_session, first_id, "active")
    else:
        await db_session.execute(
            text("UPDATE memories SET importance = 0.1 WHERE id = :id"),
            {"id": first_id},
        )
        await db_session.commit()
        policy = lifecycle_service.ExpirationPolicy(
            category_windows={"semantic": timedelta(days=1)},
            protect_importance_at_or_above=0.4,
        )
        run = await lifecycle_service.expire_due_memories(
            db_session,
            project_id=project.id,
            policy=policy,
            now=datetime.now(timezone.utc) + timedelta(days=2),
        )
        assert run.expired_memory_ids == (first_id,)

    statuses = {
        memory.id: memory.status for memory in await _memories(db_session, project)
    }
    assert statuses[second_id] == "active"
    (conflict,) = await conflict_service.list_conflicts(db_session, project.id)
    assert conflict.status == "dismissed"


async def test_both_sides_expiring_together(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    await _save(db_session, project, "Backend uses Flask")
    await _save(db_session, project, "Backend uses FastAPI")

    run = await lifecycle_service.expire_due_memories(
        db_session,
        project_id=project.id,
        now=datetime.now(timezone.utc) + timedelta(days=4000),
        policy=lifecycle_service.ExpirationPolicy(
            category_windows={"semantic": timedelta(days=1)}
        ),
    )

    assert run.expired_count == 2
    assert {m.status for m in await _memories(db_session, project)} == {"expired"}


async def test_update_that_creates_a_contradiction_is_flagged(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    await _save(db_session, project, "Backend uses Flask")
    other = await _save(db_session, project, "Frontend uses React")

    updated = await memory_service.update_memory(
        db_session, other.id, MemoryUpdate(content="Backend uses FastAPI")
    )

    assert updated.status == "disputed"


async def test_migration_wording_is_detected(db_session: AsyncSession) -> None:
    project = await _project(db_session)
    await _save(db_session, project, "Backend uses Flask")
    newer = await _save(db_session, project, "Backend has been migrated to FastAPI")

    assert newer.status == "disputed"


@pytest.mark.parametrize(
    ("first", "second", "conflicts"),
    [
        ("Completed step 1 of the migration", "Completed step 2 of the migration", False),
        ("Worker 1 handles the email queue", "Worker 2 handles the email queue", False),
        ("The API port is 8000", "The API port is 9000", True),
        ("Project targets Python 3.11", "Project targets Python 3.12", True),
        ("Request timeout is 30 seconds", "Request timeout is 60 seconds", True),
    ],
)
def test_numeric_contradictions(first: str, second: str, conflicts: bool) -> None:
    found = conflict_service.detect_contradiction(first, second)
    assert (found is not None) is conflicts


@pytest.mark.parametrize(
    ("payload", "created"),
    [
        ({"summary": "That function parses dates.", "origin": STOP_HOOK_ORIGIN}, 0),
        ({"task": "Add date parsing"}, 1),
        ({"summary": "Added date parsing"}, 1),
    ],
)
async def test_stop_hook_summaries_are_not_memories(
    db_session: AsyncSession, payload: dict, created: int
) -> None:
    project = await _project(db_session)
    await _record(db_session, project, payload, event_type=EventType.TASK_COMPLETED)

    assert len(await _memories(db_session, project)) == created


async def test_overview_counts_only_current_memories(
    db_session: AsyncSession,
) -> None:
    project = await _project(db_session)
    before = (await get_overview(db_session, None)).memory_count
    await _save(db_session, project, "Kept")
    gone = await _save(db_session, project, "Removed")
    await memory_service.delete_memory(db_session, gone.id)

    assert (await get_overview(db_session, None)).memory_count == before + 1


def test_openai_schema_satisfies_strict_mode() -> None:
    request = LLMRequest(
        system_prompt="s",
        user_prompt="u",
        response_schema=LLMMemoryExtractionBatch.model_json_schema(),
    )
    provider = OpenAICompatibleLLMProvider(model="m")
    schema = provider._build_payload(request)["response_format"]["json_schema"]["schema"]

    def _check(node: object) -> None:
        if isinstance(node, dict):
            assert "default" not in node
            if "properties" in node:
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                _check(value)
        elif isinstance(node, list):
            for value in node:
                _check(value)

    _check(schema)


def test_ollama_requests_a_context_window() -> None:
    settings = Settings(_env_file=None)
    provider = OllamaLLMProvider(model="m", context_window=settings.llm_context_window)
    request = LLMRequest(system_prompt="s", user_prompt="u", response_schema={})

    assert provider._build_payload(request)["options"]["num_ctx"] == 16384
