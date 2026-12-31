"""Integration tests for optional LLM extraction and durable jobs (Milestone 7).

Runs against real PostgreSQL with a deterministic in-process provider; no
Ollama or external network service is required.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.redaction import REDACTED
from app.database.models import (
    Event,
    EventGroup,
    ExtractionOutcome,
    ExtractionRun,
    Memory,
    MemoryEvidence,
    MemoryLifecycleTransition,
    MemoryRelation,
    ProcessingJob,
    Project,
)
from app.providers.llm import (
    DeterministicLLMProvider,
    LLMProviderUnavailableError,
)
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryType
from app.schemas.processing_job import ProcessingJobCreate
from app.schemas.project import ProjectCreate
from app.services import (
    event_service,
    extraction_service,
    memory_service,
    processing_job_service,
    project_service,
)

BASE_TIME = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)
SECRET = "sk-1234567890abcdefghijklmnop"


async def _create_project(session: AsyncSession, name: str) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(
            name=f"{name}-{suffix}",
            root_path=f"/tmp/{name.lower()}-{suffix}",
        ),
    )


def _event(
    project_id: uuid.UUID,
    *,
    event_type: EventType = EventType.DECISION_RECORDED,
    payload: dict | None = None,
    timestamp: datetime = BASE_TIME,
) -> EventCreate:
    return EventCreate(
        event_id=f"evt_{uuid.uuid4().hex}",
        project_id=project_id,
        agent="claude",
        event_type=event_type,
        payload=payload if payload is not None else {"decision": "Use PostgreSQL 17"},
        timestamp=timestamp,
    )


async def _record_decision(
    session: AsyncSession,
    project: Project,
    decision: str = "Use PostgreSQL 17",
    *,
    timestamp: datetime = BASE_TIME,
) -> Event:
    event, created = await event_service.record_event(
        session, _event(project.id, payload={"decision": decision}, timestamp=timestamp)
    )
    assert created is True
    return event


async def _group_for(session: AsyncSession, project_id: uuid.UUID) -> EventGroup:
    groups = (
        (
            await session.execute(
                select(EventGroup)
                .where(EventGroup.project_id == project_id)
                .order_by(EventGroup.first_event_at, EventGroup.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(groups) == 1
    return groups[0]


def _batch(
    project_id: uuid.UUID,
    event: Event,
    *,
    title: str = "Use PostgreSQL 17",
    content: str = "Use PostgreSQL 17 for durable project storage",
    memory_type: str = "decision",
    category: str = "semantic",
    confidence: float = 0.91,
    importance: float = 0.75,
    quote: str | None = None,
    relationships: list[dict] | None = None,
    evidence: list[dict] | None = None,
) -> dict:
    decision = event.payload.get("decision", "") if isinstance(event.payload, dict) else ""
    return {
        "project_id": str(project_id),
        "memories": [
            {
                "title": title,
                "content": content,
                "memory_type": memory_type,
                "category": category,
                "confidence": confidence,
                "importance": importance,
                "evidence": evidence
                if evidence is not None
                else [{"event_id": str(event.id), "quote": quote or decision}],
                "relationships": relationships or [],
            }
        ],
    }


@pytest.fixture
def no_inline_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        extraction_service, "run_inline_extraction", _noop, raising=True
    )


async def _memories(session: AsyncSession, project_id: uuid.UUID) -> list[Memory]:
    return list(
        (
            await session.execute(
                select(Memory)
                .where(Memory.project_id == project_id)
                .order_by(Memory.created_at, Memory.id)
            )
        )
        .scalars()
        .all()
    )


# --- Validated LLM extraction ----------------------------------------------


async def test_llm_extraction_creates_candidate_with_provenance_and_idempotency(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMValid")
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    provider = DeterministicLLMProvider([_batch(project.id, event)])

    result = await extraction_service.process_group_with_llm(
        db_session,
        group.id,
        provider=provider,
        now=BASE_TIME,
        settings=Settings(_env_file=None),
    )
    assert result.created_count == 1
    assert result.created_memory_ids
    assert result.provider_name == "deterministic_test"
    assert result.model == "deterministic-test-model"
    assert result.fallback_used is False
    assert result.provider_error is None
    assert result.validation_error is None

    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    memory = memories[0]
    assert memory.id == result.created_memory_ids[0]
    assert memory.status == "candidate"
    assert memory.extraction_method == "llm"
    assert memory.user_confirmed is False
    assert memory.memory_type == "decision"
    assert memory.category == "semantic"
    assert memory.confidence == pytest.approx(0.91)
    assert memory.importance == pytest.approx(0.75)
    assert memory.source_event_id == event.id
    assert memory.version == 1

    evidence = (
        (
            await db_session.execute(
                select(MemoryEvidence).where(MemoryEvidence.memory_id == memory.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(evidence) == 1
    assert evidence[0].event_id == event.id
    assert evidence[0].quote == "Use PostgreSQL 17"
    assert evidence[0].evidence_metadata["provider"] == "deterministic_test"
    assert evidence[0].evidence_metadata["llm_validated"] is True

    transition = await db_session.scalar(
        select(MemoryLifecycleTransition).where(
            MemoryLifecycleTransition.memory_id == memory.id
        )
    )
    assert transition is not None
    assert transition.actor == extraction_service.LLM_EXTRACTION_ACTOR
    assert transition.transition_metadata["llm_validated"] is True
    assert transition.transition_metadata["provider"] == "deterministic_test"
    assert transition.transition_metadata["auto_activated"] is False

    run = await db_session.get(ExtractionRun, result.run_id)
    assert run is not None
    assert run.method == "llm"
    assert run.status == "completed"
    assert run.created_count == 1
    assert run.error is None
    outcome = await db_session.scalar(
        select(ExtractionOutcome).where(ExtractionOutcome.run_id == run.id)
    )
    assert outcome is not None
    assert outcome.outcome == "memory_created"
    assert outcome.outcome_metadata["provider"] == "deterministic_test"
    assert outcome.outcome_metadata["llm_validated"] is True

    # Reprocessing the same unchanged group/provider is idempotent and does not
    # call the provider or create duplicate rows.
    replay = await extraction_service.process_group_with_llm(
        db_session,
        group.id,
        provider=provider,
        now=BASE_TIME + timedelta(minutes=5),
        settings=Settings(_env_file=None),
    )
    assert replay.idempotent is True
    assert replay.run_id == result.run_id
    assert replay.created_count == 0
    assert provider.call_count == 1
    assert len(await _memories(db_session, project.id)) == 1


async def test_llm_duplicate_content_is_suppressed(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMDuplicate")
    explicit = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="Existing decision",
            content="Use PostgreSQL 17 for durable project storage",
            memory_type=MemoryType.DECISION,
        ),
    )
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    provider = DeterministicLLMProvider([_batch(project.id, event)])

    result = await extraction_service.process_group_with_llm(
        db_session, group.id, provider=provider, settings=Settings(_env_file=None)
    )
    assert result.created_count == 0
    assert result.duplicate_count == 1
    memories = await _memories(db_session, project.id)
    assert [memory.id for memory in memories] == [explicit.id]
    outcome = await db_session.scalar(
        select(ExtractionOutcome).where(ExtractionOutcome.run_id == result.run_id)
    )
    assert outcome is not None
    assert outcome.outcome == "duplicate"


async def test_llm_relationships_validated_and_created(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMRelationship")
    other_project = await _create_project(db_session, "LLMRelationshipOther")
    target = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=project.id,
            title="Related architecture",
            content="FastAPI owns the HTTP interface",
            memory_type=MemoryType.ARCHITECTURE,
        ),
    )
    foreign_target = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=other_project.id,
            title="Foreign target",
            content="Must never be linked",
            memory_type=MemoryType.NOTE,
        ),
    )
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)

    provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event,
                relationships=[
                    {
                        "target_memory_id": str(target.id),
                        "relation_type": "supports",
                    }
                ],
            )
        ]
    )
    result = await extraction_service.process_group_with_llm(
        db_session, group.id, provider=provider, settings=Settings(_env_file=None)
    )
    assert result.created_count == 1
    relation = await db_session.scalar(
        select(MemoryRelation).where(
            MemoryRelation.from_memory_id == result.created_memory_ids[0]
        )
    )
    assert relation is not None
    assert relation.to_memory_id == target.id
    assert relation.relation_type == "supports"

    # A relationship to a memory in another project rejects the whole proposal.
    event_two = await _record_decision(
        db_session,
        project,
        "Another decision in a new group",
        timestamp=BASE_TIME + timedelta(hours=5),
    )
    group_two = (
        (
            await db_session.execute(
                select(EventGroup)
                .where(
                    EventGroup.project_id == project.id,
                    EventGroup.id != group.id,
                )
                .order_by(EventGroup.first_event_at)
            )
        )
        .scalars()
        .first()
    )
    assert group_two is not None
    provider_two = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event_two,
                content="Attempted foreign relationship",
                relationships=[
                    {
                        "target_memory_id": str(foreign_target.id),
                        "relation_type": "related_to",
                    }
                ],
            )
        ],
        model="relationship-blocked",
    )
    rejected = await extraction_service.process_group_with_llm(
        db_session,
        group_two.id,
        provider=provider_two,
        settings=Settings(_env_file=None),
    )
    assert rejected.created_count == 0
    assert rejected.rejected_count == 1
    outcome = await db_session.scalar(
        select(ExtractionOutcome).where(ExtractionOutcome.run_id == rejected.run_id)
    )
    assert outcome is not None
    assert outcome.outcome == "rejected"
    assert "relationship target" in (outcome.reason or "")
    # Only the pre-existing target and the first validated LLM memory remain.
    assert len(await _memories(db_session, project.id)) == 2
    assert {memory.id for memory in await _memories(db_session, project.id)} == {
        target.id,
        result.created_memory_ids[0],
    }


async def test_llm_rejects_missing_foreign_quote_and_project_mismatches(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMReject")
    other_project = await _create_project(db_session, "LLMRejectOther")
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    foreign_event = await _record_decision(
        db_session,
        other_project,
        "Foreign secret decision must not leak",
        timestamp=BASE_TIME + timedelta(minutes=10),
    )

    # 1. Missing/non-existent evidence event.
    missing_provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event,
                content="Memory with invented evidence",
                evidence=[{"event_id": str(uuid.uuid4()), "quote": "invented"}],
            )
        ],
        model="missing-evidence",
    )
    missing = await extraction_service.process_group_with_llm(
        db_session,
        group.id,
        provider=missing_provider,
        settings=Settings(_env_file=None),
    )
    assert missing.created_count == 0
    assert missing.rejected_count == 1

    # 2. Evidence event from another project.
    foreign_provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event,
                content="Memory citing foreign event",
                evidence=[
                    {
                        "event_id": str(foreign_event.id),
                        "quote": "Foreign secret decision must not leak",
                    }
                ],
            )
        ],
        model="foreign-evidence",
    )
    foreign = await extraction_service.process_group_with_llm(
        db_session,
        group.id,
        provider=foreign_provider,
        settings=Settings(_env_file=None),
    )
    assert foreign.created_count == 0
    assert foreign.rejected_count == 1
    assert "Foreign secret decision" not in foreign_provider.requests[0].user_prompt

    # 3. Quote that does not appear in the source event payload.
    quote_provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event,
                content="Memory with fabricated quote",
                quote="A quote that was never recorded",
            )
        ],
        model="bad-quote",
    )
    bad_quote = await extraction_service.process_group_with_llm(
        db_session,
        group.id,
        provider=quote_provider,
        settings=Settings(_env_file=None),
    )
    assert bad_quote.created_count == 0
    assert bad_quote.rejected_count == 1

    outcomes = (
        (
            await db_session.execute(
                select(ExtractionOutcome).where(
                    ExtractionOutcome.run_id.in_(
                        [missing.run_id, foreign.run_id, bad_quote.run_id]
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    reasons = {outcome.reason for outcome in outcomes}
    assert "missing_evidence" in reasons
    assert "evidence event belongs to another project" in reasons
    assert "evidence quote does not match source event" in reasons
    assert await _memories(db_session, project.id) == []

    # 4. Top-level project identity mismatch rejects the entire batch and
    #    falls back to deterministic extraction.
    mismatch_provider = DeterministicLLMProvider(
        [_batch(other_project.id, event)],
        model="wrong-project",
    )
    mismatch = await extraction_service.process_group_with_llm(
        db_session,
        group.id,
        provider=mismatch_provider,
        settings=Settings(_env_file=None),
    )
    assert mismatch.created_count == 1  # deterministic fallback only
    assert mismatch.validation_error is not None
    assert "project identity mismatch" in mismatch.validation_error
    assert mismatch.fallback_used is True
    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"
    llm_run = await db_session.get(ExtractionRun, mismatch.run_id)
    assert llm_run is not None
    assert llm_run.status == "failed"
    assert "project identity mismatch" in (llm_run.error or "")


async def test_llm_rejects_incomplete_multi_evidence_and_cross_group_event(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMIncomplete")
    event_one = await _record_decision(db_session, project, "First decision")
    group_one = await _group_for(db_session, project.id)
    # A second group in the same project (outside the grouping window).
    event_two = await _record_decision(
        db_session,
        project,
        "Second decision in another group",
        timestamp=BASE_TIME + timedelta(hours=5),
    )
    groups = (
        (
            await db_session.execute(
                select(EventGroup)
                .where(EventGroup.project_id == project.id)
                .order_by(EventGroup.first_event_at, EventGroup.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(groups) == 2
    group_two = next(group for group in groups if group.id != group_one.id)

    # One valid evidence reference plus one fabricated quote invalidates the
    # whole proposal (incomplete/no partial acceptance).
    mixed_provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event_one,
                content="Partially grounded memory",
                evidence=[
                    {"event_id": str(event_one.id), "quote": "First decision"},
                    {"event_id": str(event_one.id), "quote": "not recorded"},
                ],
            )
        ],
        model="mixed-evidence",
    )
    mixed = await extraction_service.process_group_with_llm(
        db_session,
        group_one.id,
        provider=mixed_provider,
        settings=Settings(_env_file=None),
    )
    assert mixed.created_count == 0
    assert mixed.rejected_count == 1
    mixed_outcome = await db_session.scalar(
        select(ExtractionOutcome).where(ExtractionOutcome.run_id == mixed.run_id)
    )
    assert mixed_outcome is not None
    assert mixed_outcome.reason == "evidence quote does not match source event"

    # An event that exists in the same project but belongs to a different
    # group is not valid evidence for this extraction pass.
    cross_group_provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event_one,
                content="Memory citing another group",
                evidence=[
                    {
                        "event_id": str(event_two.id),
                        "quote": "Second decision in another group",
                    }
                ],
            )
        ],
        model="cross-group-evidence",
    )
    cross_group = await extraction_service.process_group_with_llm(
        db_session,
        group_one.id,
        provider=cross_group_provider,
        settings=Settings(_env_file=None),
    )
    assert cross_group.created_count == 0
    assert cross_group.rejected_count == 1
    cross_outcome = await db_session.scalar(
        select(ExtractionOutcome).where(ExtractionOutcome.run_id == cross_group.run_id)
    )
    assert cross_outcome is not None
    assert cross_outcome.reason == "evidence event is not part of the extraction group"
    assert await _memories(db_session, project.id) == []
    # The second group remains unaffected and can be processed normally.
    assert group_two.id != group_one.id


async def test_llm_invalid_structured_output_falls_back_without_memory(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMInvalid")
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    provider = DeterministicLLMProvider(["{not valid json"], model="invalid-json")

    result = await extraction_service.process_group_with_llm(
        db_session, group.id, provider=provider, settings=Settings(_env_file=None)
    )
    assert result.validation_error is not None
    assert result.validation_error.startswith("invalid structured output")
    assert result.fallback_used is True
    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"
    assert memories[0].status == "candidate"
    run = await db_session.get(ExtractionRun, result.run_id)
    assert run is not None
    assert run.status == "failed"
    assert run.created_count == 0
    assert "invalid structured output" in (run.error or "")


async def test_llm_cannot_bypass_activation_policy(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMActivation")
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    provider = DeterministicLLMProvider(
        [_batch(project.id, event, confidence=1.0, importance=1.0)]
    )
    settings = Settings(
        _env_file=None,
        auto_activate_deterministic=True,
        auto_activate_min_confidence=0.0,
    )
    result = await extraction_service.process_group_with_llm(
        db_session, group.id, provider=provider, settings=settings
    )
    assert result.created_count == 1
    memory = (await _memories(db_session, project.id))[0]
    assert memory.extraction_method == "llm"
    assert memory.status == "candidate"
    assert memory.user_confirmed is False
    assert memory.confidence == pytest.approx(1.0)
    transition = await db_session.scalar(
        select(MemoryLifecycleTransition).where(
            MemoryLifecycleTransition.memory_id == memory.id
        )
    )
    assert transition is not None
    assert transition.transition_metadata["auto_activated"] is False


async def test_llm_unavailable_provider_falls_back_and_redacts_secrets(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMFallback")
    event = await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    provider = DeterministicLLMProvider(
        [
            LLMProviderUnavailableError(
                f"offline api_key={SECRET} password=hunter2"
            )
        ]
    )
    result = await extraction_service.process_group_with_llm(
        db_session, group.id, provider=provider, settings=Settings(_env_file=None)
    )
    assert result.provider_error is not None
    assert SECRET not in result.provider_error
    assert "hunter2" not in result.provider_error
    assert REDACTED in result.provider_error
    assert result.fallback_used is True
    assert result.created_count == 1

    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"
    assert memories[0].status == "candidate"
    assert memories[0].content == "Use PostgreSQL 17"

    llm_run = await db_session.get(ExtractionRun, result.run_id)
    assert llm_run is not None
    assert llm_run.status == "failed"
    assert llm_run.error is not None
    assert SECRET not in llm_run.error
    assert "hunter2" not in llm_run.error
    deterministic_run = await db_session.scalar(
        select(ExtractionRun).where(
            ExtractionRun.group_id == group.id,
            ExtractionRun.method == "deterministic",
        )
    )
    assert deterministic_run is not None
    assert deterministic_run.status == "completed"
    assert deterministic_run.created_count == 1
    # The originally recorded event remains untouched and readable.
    stored_event = await db_session.get(Event, event.id)
    assert stored_event is not None
    assert stored_event.event_id == event.event_id


async def test_llm_prompt_is_redacted_and_output_is_redacted_before_persistence(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMRedaction")
    event = await _record_decision(
        db_session,
        project,
        f"Store token api_key={SECRET} password=hunter2",
    )
    stored_event = await db_session.get(Event, event.id)
    assert stored_event is not None
    assert SECRET not in str(stored_event.payload)
    assert "hunter2" not in str(stored_event.payload)
    group = await _group_for(db_session, project.id)

    provider = DeterministicLLMProvider(
        [
            _batch(
                project.id,
                event,
                title=f"Store token api_key={SECRET}",
                content=f"Keep token password=hunter2 for later",
                quote="Store token",
            )
        ]
    )
    result = await extraction_service.process_group_with_llm(
        db_session, group.id, provider=provider, settings=Settings(_env_file=None)
    )
    assert result.created_count == 1
    prompt = provider.requests[0].user_prompt
    assert SECRET not in prompt
    assert "hunter2" not in prompt
    assert str(project.id) in prompt
    assert str(event.id) in prompt

    memory = (await _memories(db_session, project.id))[0]
    assert SECRET not in memory.title
    assert SECRET not in memory.content
    assert "hunter2" not in memory.content
    assert REDACTED in memory.title
    assert REDACTED in memory.content
    outcome = await db_session.scalar(
        select(ExtractionOutcome).where(ExtractionOutcome.run_id == result.run_id)
    )
    assert outcome is not None
    assert outcome.title is not None
    assert SECRET not in outcome.title


# --- Durable LLM job routing and worker behavior ---------------------------


async def test_llm_job_only_enqueued_when_configured_and_not_run_inline(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _create_project(db_session, "LLMQueue")
    monkeypatch.setenv("MEMSYNC_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("MEMSYNC_LLM_MODEL", "qwen2.5-coder")
    get_settings.cache_clear()
    try:
        event, created = await event_service.record_event(
            db_session, _event(project.id, payload={"decision": "Queue LLM work"})
        )
        assert created is True
        jobs = (
            (
                await db_session.execute(
                    select(ProcessingJob)
                    .where(ProcessingJob.project_id == project.id)
                    .order_by(ProcessingJob.created_at)
                )
            )
            .scalars()
            .all()
        )
        assert {job.job_type for job in jobs} == {
            extraction_service.EXTRACTION_JOB_TYPE,
            extraction_service.LLM_EXTRACTION_JOB_TYPE,
        }
        deterministic_job = next(
            job for job in jobs if job.job_type == extraction_service.EXTRACTION_JOB_TYPE
        )
        llm_job = next(
            job for job in jobs if job.job_type == extraction_service.LLM_EXTRACTION_JOB_TYPE
        )
        # The post-commit deterministic trigger processed only extract_events;
        # expensive LLM extraction remains pending for an explicit worker.
        assert deterministic_job.status == "completed"
        assert llm_job.status == "pending"
        assert llm_job.attempts == 0
        assert llm_job.deduplication_key is not None
        assert llm_job.deduplication_key.startswith("llm-group:")

        # An explicit LLM worker can now claim and complete it with an injected
        # deterministic test provider (no Ollama/network required).
        group = await _group_for(db_session, project.id)
        provider = DeterministicLLMProvider(
            [
                _batch(
                    project.id,
                    event,
                    title="Queue LLM extraction through durable jobs",
                    content="Route expensive LLM extraction through a durable job",
                    quote="Queue LLM work",
                )
            ]
        )
        result = await extraction_service.process_pending_llm_jobs(
            db_session,
            "llm-worker",
            provider=provider,
            project_id=project.id,
            limit=5,
            settings=Settings(_env_file=None),
        )
        assert result.claimed_count == 1
        assert result.completed_count == 1
        assert result.completed_job_ids == (llm_job.id,)
        assert result.created_count == 1
        stored_llm_job = await processing_job_service.get_job(db_session, llm_job.id)
        assert stored_llm_job.status == "completed"
        assert stored_llm_job.attempts == 1
        memories = await _memories(db_session, project.id)
        # Deterministic inline extraction and validated LLM extraction coexist.
        assert {memory.extraction_method for memory in memories} == {
            "deterministic",
            "llm",
        }
    finally:
        get_settings.cache_clear()


async def test_llm_enqueue_failure_does_not_block_event_or_deterministic_processing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await _create_project(db_session, "LLMEnqueueIsolation")
    monkeypatch.setattr(
        extraction_service,
        "should_enqueue_llm_extraction",
        lambda settings=None: True,
    )
    original_enqueue = processing_job_service.enqueue_job

    async def flaky_enqueue(session, job, **kwargs):
        if job.job_type == extraction_service.LLM_EXTRACTION_JOB_TYPE:
            raise RuntimeError("optional LLM queue unavailable")
        return await original_enqueue(session, job, **kwargs)

    monkeypatch.setattr(processing_job_service, "enqueue_job", flaky_enqueue)

    event, created = await event_service.record_event(
        db_session, _event(project.id, payload={"decision": "Keep deterministic work durable"})
    )
    assert created is True
    assert (await db_session.get(Event, event.id)) is not None

    jobs = (
        (
            await db_session.execute(
                select(ProcessingJob).where(ProcessingJob.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    assert {job.job_type for job in jobs} == {extraction_service.EXTRACTION_JOB_TYPE}
    deterministic_job = jobs[0]
    assert deterministic_job.status == "completed"
    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"
    assert memories[0].status == "candidate"


async def test_llm_job_not_enqueued_when_provider_disabled(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMDisabled")
    await _record_decision(db_session, project)
    jobs = (
        (
            await db_session.execute(
                select(ProcessingJob).where(ProcessingJob.project_id == project.id)
            )
        )
        .scalars()
        .all()
    )
    assert [job.job_type for job in jobs] == [extraction_service.EXTRACTION_JOB_TYPE]


async def test_llm_worker_retries_provider_failure_then_succeeds(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMRetry")
    event = await _record_decision(db_session, project, "Use Redis for caching")
    group = await _group_for(db_session, project.id)
    job, _ = await processing_job_service.enqueue_job(
        db_session,
        ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.LLM_EXTRACTION_JOB_TYPE,
            payload={"group_id": str(group.id)},
            deduplication_key="llm-retry",
        ),
    )
    provider = DeterministicLLMProvider(
        [
            LLMProviderUnavailableError(
                f"temporary outage api_key={SECRET} password=hunter2"
            ),
            _batch(
                project.id,
                event,
                title="Redis 7 caching",
                content="Adopt Redis 7 with AOF persistence for caching",
                quote="Use Redis for caching",
            ),
        ]
    )
    settings = Settings(_env_file=None)
    first = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=provider,
        project_id=project.id,
        limit=5,
        now=BASE_TIME,
        settings=settings,
    )
    assert first.claimed_count == 1
    assert first.failed_count == 1
    assert first.fallback_count == 1
    pending = await processing_job_service.get_job(db_session, job.id)
    assert pending.status == "pending"
    assert pending.attempts == 1
    assert pending.retry_count == 1
    assert pending.next_retry_at is not None
    assert pending.last_error is not None
    assert SECRET not in pending.last_error
    assert "hunter2" not in pending.last_error
    assert REDACTED in pending.last_error
    fallback_memories = await _memories(db_session, project.id)
    assert len(fallback_memories) == 1
    assert fallback_memories[0].extraction_method == "deterministic"
    assert fallback_memories[0].status == "candidate"

    # Retry delay not elapsed: job is not claimable yet.
    not_due = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=provider,
        project_id=project.id,
        limit=5,
        now=BASE_TIME + timedelta(seconds=1),
        settings=settings,
    )
    assert not_due.claimed_count == 0

    # Once due, the retry succeeds and creates a validated LLM candidate.
    second = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=provider,
        project_id=project.id,
        limit=5,
        now=BASE_TIME + timedelta(seconds=31),
        settings=settings,
    )
    assert second.claimed_count == 1
    assert second.completed_count == 1
    assert second.failed_count == 0
    assert second.created_count == 1
    completed = await processing_job_service.get_job(db_session, job.id)
    assert completed.status == "completed"
    assert completed.attempts == 2
    assert completed.retry_count == 1
    assert completed.last_error is None
    memories = await _memories(db_session, project.id)
    assert {memory.extraction_method for memory in memories} == {
        "deterministic",
        "llm",
    }
    llm_memory = next(memory for memory in memories if memory.extraction_method == "llm")
    assert llm_memory.status == "candidate"
    assert llm_memory.content == "Adopt Redis 7 with AOF persistence for caching"
    provider_runs = (
        (
            await db_session.execute(
                select(ExtractionRun).where(
                    ExtractionRun.group_id == group.id,
                    ExtractionRun.method == "llm",
                )
            )
        )
        .scalars()
        .all()
    )
    # One LLM run retried in place and now completed.
    assert len(provider_runs) == 1
    assert provider_runs[0].status == "completed"
    assert provider_runs[0].created_count == 1


async def test_llm_worker_terminal_failure_after_max_attempts(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMTerminal")
    await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    job, _ = await processing_job_service.enqueue_job(
        db_session,
        ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.LLM_EXTRACTION_JOB_TYPE,
            payload={"group_id": str(group.id)},
            deduplication_key="llm-terminal",
            max_attempts=2,
        ),
    )
    provider = DeterministicLLMProvider(
        [
            LLMProviderUnavailableError(f"offline {SECRET}"),
            LLMProviderUnavailableError(f"still offline {SECRET}"),
        ]
    )
    settings = Settings(_env_file=None)
    first = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=provider,
        project_id=project.id,
        now=BASE_TIME,
        settings=settings,
    )
    assert first.failed_count == 1
    second = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=provider,
        project_id=project.id,
        now=BASE_TIME + timedelta(seconds=31),
        settings=settings,
    )
    assert second.failed_count == 1
    stored = await processing_job_service.get_job(db_session, job.id)
    assert stored.status == "failed"
    assert stored.attempts == 2
    assert stored.next_retry_at is None
    assert stored.last_error is not None
    assert SECRET not in stored.last_error
    assert REDACTED in stored.last_error
    memories = await _memories(db_session, project.id)
    # Deterministic fallback produced one candidate and was not duplicated.
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"
    assert all(memory.extraction_method != "llm" for memory in memories)


async def test_llm_worker_invalid_output_fails_nonretryable_with_fallback(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMInvalidWorker")
    await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    job, _ = await processing_job_service.enqueue_job(
        db_session,
        ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.LLM_EXTRACTION_JOB_TYPE,
            payload={"group_id": str(group.id)},
            deduplication_key="llm-invalid",
        ),
    )
    provider = DeterministicLLMProvider(["not json at all"])
    result = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=provider,
        project_id=project.id,
        now=BASE_TIME,
        settings=Settings(_env_file=None),
    )
    assert result.claimed_count == 1
    assert result.failed_count == 1
    assert result.fallback_count == 1
    stored = await processing_job_service.get_job(db_session, job.id)
    assert stored.status == "failed"
    assert stored.attempts == 1
    assert stored.retry_count == 0
    assert stored.next_retry_at is None
    assert "invalid structured output" in (stored.last_error or "")
    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"


async def test_llm_worker_bad_payload_and_missing_group_fail_nonretryable(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMBadPayload")
    bad_payload_job, _ = await processing_job_service.enqueue_job(
        db_session,
        ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.LLM_EXTRACTION_JOB_TYPE,
            payload={"event_id": "missing-group"},
            deduplication_key="llm-bad-payload",
        ),
    )
    missing_group_job, _ = await processing_job_service.enqueue_job(
        db_session,
        ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.LLM_EXTRACTION_JOB_TYPE,
            payload={"group_id": str(uuid.uuid4())},
            deduplication_key="llm-missing-group",
        ),
    )
    result = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        provider=DeterministicLLMProvider([]),
        project_id=project.id,
        limit=5,
        settings=Settings(_env_file=None),
    )
    assert result.claimed_count == 2
    assert result.failed_count == 2
    assert sorted(result.failed_job_ids) == sorted(
        [bad_payload_job.id, missing_group_job.id]
    )
    for job_id in (bad_payload_job.id, missing_group_job.id):
        stored = await processing_job_service.get_job(db_session, job_id)
        assert stored.status == "failed"
        assert stored.attempts == 1
        assert stored.next_retry_at is None
        assert stored.last_error is not None


async def test_llm_worker_falls_back_when_provider_disabled(
    db_session: AsyncSession, no_inline_extraction: None
) -> None:
    project = await _create_project(db_session, "LLMWorkerDisabled")
    await _record_decision(db_session, project)
    group = await _group_for(db_session, project.id)
    job, _ = await processing_job_service.enqueue_job(
        db_session,
        ProcessingJobCreate(
            project_id=project.id,
            job_type=extraction_service.LLM_EXTRACTION_JOB_TYPE,
            payload={"group_id": str(group.id)},
            deduplication_key="llm-disabled-worker",
        ),
    )
    result = await extraction_service.process_pending_llm_jobs(
        db_session,
        "llm-worker",
        project_id=project.id,
        now=BASE_TIME,
        settings=Settings(_env_file=None),
    )
    assert result.failed_count == 1
    assert result.fallback_count == 1
    stored = await processing_job_service.get_job(db_session, job.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    memories = await _memories(db_session, project.id)
    assert len(memories) == 1
    assert memories[0].extraction_method == "deterministic"
    # Stats sanity: only the expected memory rows exist in the database.
    total = await db_session.scalar(
        select(func.count()).select_from(Memory).where(Memory.project_id == project.id)
    )
    assert total == 1
