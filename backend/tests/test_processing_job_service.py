from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.redaction import REDACTED
from app.database.connection import create_database_engine
from app.database.models import Agent, Event, ProcessingJob, Project
from app.schemas.processing_job import (
    ProcessingJobCreate,
    ProcessingJobRead,
    ProcessingJobStatus,
)
from app.schemas.project import ProjectCreate
from app.services import processing_job_service as jobs
from app.services import project_service

BASE_TIME = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


async def _create_project(session: AsyncSession, name: str) -> Project:
    suffix = uuid.uuid4().hex[:8]
    return await project_service.create_project(
        session,
        ProjectCreate(
            name=f"{name}-{suffix}",
            root_path=f"/tmp/{name.lower()}-{suffix}",
        ),
    )


async def _enqueue(
    session: AsyncSession,
    project_id: uuid.UUID | None,
    *,
    job_type: str = "extract_events",
    payload: dict | None = None,
    deduplication_key: str | None = None,
    max_attempts: int | None = None,
    now: datetime = BASE_TIME,
    commit: bool = True,
):
    return await jobs.enqueue_job(
        session,
        ProcessingJobCreate(
            project_id=project_id,
            job_type=job_type,
            payload=payload if payload is not None else {"event_id": "evt_1"},
            deduplication_key=deduplication_key,
            max_attempts=max_attempts,
        ),
        commit=commit,
        now=now,
    )


def test_processing_job_policy_validation_and_backoff() -> None:
    policy = jobs.ProcessingJobPolicy(
        max_attempts=3,
        lease_seconds=60,
        retry_base_seconds=30,
        retry_max_seconds=100,
    )
    assert policy.retry_delay(0) == timedelta(0)
    assert policy.retry_delay(1) == timedelta(seconds=30)
    assert policy.retry_delay(2) == timedelta(seconds=60)
    assert policy.retry_delay(3) == timedelta(seconds=100)
    assert policy.retry_delay(20) == timedelta(seconds=100)

    zero_base = jobs.ProcessingJobPolicy(
        retry_base_seconds=0, retry_max_seconds=0
    )
    assert zero_base.retry_delay(1) == timedelta(0)

    invalid_kwargs = [
        {"max_attempts": 0},
        {"max_attempts": True},
        {"max_attempts": 101},
        {"lease_seconds": 0},
        {"lease_seconds": True},
        {"lease_seconds": jobs.MAX_LEASE_SECONDS + 1},
        {"retry_base_seconds": -1},
        {"retry_base_seconds": True},
        {"retry_base_seconds": 10, "retry_max_seconds": 9},
        {"retry_base_seconds": 10, "retry_max_seconds": True},
    ]
    for overrides in invalid_kwargs:
        with pytest.raises(InvalidDataError):
            jobs.ProcessingJobPolicy(**overrides)


async def test_enqueue_claim_complete_lifecycle(db_session: AsyncSession) -> None:
    project = await _create_project(db_session, "JobLifecycle")
    project_id = project.id
    job, created = await _enqueue(
        db_session,
        project_id,
        payload={
            "event_id": "evt_1",
            "api_key": "sk-1234567890abcdefghijklmnop",
            "note": "password=hunter2",
        },
        deduplication_key="event:evt_1",
        max_attempts=4,
        now=BASE_TIME,
    )
    job_id = job.id

    assert created is True
    assert job.status == "pending"
    assert job.attempts == 0
    assert job.retry_count == 0
    assert job.max_attempts == 4
    assert job.last_error is None
    assert job.next_retry_at is None
    assert job.processing_started_at is None
    assert job.processing_finished_at is None
    assert job.worker_id is None
    assert job.lease_token is None
    assert job.lease_expires_at is None
    assert job.created_at == BASE_TIME
    assert job.updated_at == BASE_TIME
    assert job.payload["api_key"] == REDACTED
    assert "hunter2" not in str(job.payload)
    assert REDACTED in job.payload["note"]

    listed = await jobs.list_jobs(
        db_session,
        project_id=project_id,
        status=ProcessingJobStatus.PENDING,
        job_type="extract_events",
    )
    assert [item.id for item in listed] == [job_id]
    assert await jobs.get_job(db_session, job_id) is not None

    claim_time = BASE_TIME + timedelta(seconds=5)
    claimed = await jobs.claim_next_job(
        db_session,
        "worker-1",
        now=claim_time,
        lease_seconds=30,
        project_id=project_id,
    )
    assert claimed is not None
    assert claimed.id == job_id
    assert claimed.status == "processing"
    assert claimed.attempts == 1
    assert claimed.worker_id == "worker-1"
    assert claimed.lease_token is not None
    assert claimed.lease_expires_at == claim_time + timedelta(seconds=30)
    assert claimed.processing_started_at == claim_time
    assert claimed.processing_finished_at is None
    assert claimed.next_retry_at is None
    assert claimed.updated_at == claim_time
    lease_token = claimed.lease_token

    # Another worker cannot claim a job that is already processing.
    assert (
        await jobs.claim_next_job(
            db_session,
            "worker-2",
            now=claim_time + timedelta(seconds=1),
            project_id=project_id,
        )
        is None
    )

    renewed = await jobs.renew_lease(
        db_session,
        job_id,
        lease_token,
        now=claim_time + timedelta(seconds=10),
        lease_seconds=120,
    )
    assert renewed.lease_expires_at == claim_time + timedelta(seconds=130)
    serialized = ProcessingJobRead.model_validate(renewed)
    assert serialized.status is ProcessingJobStatus.PROCESSING
    assert serialized.lease_token == lease_token

    completed_at = claim_time + timedelta(seconds=20)
    completed = await jobs.complete_job(
        db_session, job_id, lease_token, now=completed_at
    )
    assert completed.status == "completed"
    assert completed.attempts == 1
    assert completed.retry_count == 0
    assert completed.worker_id == "worker-1"
    assert completed.last_error is None
    assert completed.next_retry_at is None
    assert completed.processing_started_at == claim_time
    assert completed.processing_finished_at == completed_at
    assert completed.lease_token is None
    assert completed.lease_expires_at is None
    assert completed.updated_at == completed_at

    # Completed jobs are terminal and cannot be claimed or completed again.
    assert (
        await jobs.claim_next_job(
            db_session, "worker-3", now=completed_at, project_id=project_id
        )
        is None
    )
    with pytest.raises(ConflictError):
        await jobs.complete_job(
            db_session, job_id, lease_token, now=completed_at + timedelta(seconds=1)
        )

    stored = await jobs.get_job(db_session, job_id)
    assert stored.status == "completed"
    assert stored.processing_finished_at == completed_at
    with pytest.raises(NotFoundError):
        await jobs.get_job(db_session, uuid.uuid4())


async def test_enqueue_idempotency_scope_and_validation(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "JobIdempotency")
    other_project = await _create_project(db_session, "JobIdempotencyOther")
    project_id = project.id
    other_project_id = other_project.id

    first, created = await _enqueue(
        db_session,
        project_id,
        deduplication_key="event:evt_idem",
        payload={"original": True},
        max_attempts=3,
    )
    first_id = first.id
    duplicate, created_again = await _enqueue(
        db_session,
        project_id,
        deduplication_key="event:evt_idem",
        payload={"original": False},
        max_attempts=1,
    )
    assert created is True
    assert created_again is False
    assert duplicate.id == first_id
    assert duplicate.payload == {"original": True}
    assert duplicate.max_attempts == 3

    # Same key in another job type or another project is independent.
    other_type, other_type_created = await _enqueue(
        db_session,
        project_id,
        job_type="embed_memories",
        deduplication_key="event:evt_idem",
    )
    other_project_job, other_project_created = await _enqueue(
        db_session,
        other_project_id,
        deduplication_key="event:evt_idem",
    )
    assert other_type_created is True
    assert other_project_created is True
    assert other_type.id != first_id
    assert other_project_job.id != first_id

    # Jobs without a deduplication key are never conflated.
    no_key_a, created_a = await _enqueue(db_session, project_id)
    no_key_b, created_b = await _enqueue(db_session, project_id)
    assert created_a is True and created_b is True
    assert no_key_a.id != no_key_b.id

    # Jobs without a project use the global deduplication scope.
    global_a, global_created_a = await _enqueue(
        db_session, None, deduplication_key="global:key"
    )
    global_b, global_created_b = await _enqueue(
        db_session, None, deduplication_key="global:key"
    )
    assert global_created_a is True
    assert global_created_b is False
    assert global_b.id == global_a.id

    with pytest.raises(NotFoundError):
        await _enqueue(db_session, uuid.uuid4())

    with pytest.raises(InvalidDataError, match="JSON-serializable"):
        await jobs.enqueue_job(
            db_session,
            ProcessingJobCreate(
                project_id=project_id,
                job_type="invalid_payload",
                payload={"bad": float("nan")},
            ),
            commit=False,
        )

    with pytest.raises(InvalidDataError):
        await jobs.list_jobs(db_session, project_id=project_id, status="unknown")
    with pytest.raises(InvalidDataError):
        await jobs.list_jobs(db_session, project_id=project_id, limit=0)
    with pytest.raises(NotFoundError):
        await jobs.list_jobs(db_session, project_id=uuid.uuid4())


async def test_enqueue_is_atomic_with_domain_write_and_rolls_back(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "JobAtomicEnqueue")
    project_id = project.id
    agent = await db_session.scalar(select(Agent).where(Agent.name == "claude"))
    assert agent is not None
    agent_id = agent.id

    rolled_back_event_id = f"evt_{uuid.uuid4().hex}"
    event = Event(
        event_id=rolled_back_event_id,
        project_id=project_id,
        agent_id=agent_id,
        event_type="decision_recorded",
        payload={"decision": "Use PostgreSQL"},
        timestamp=BASE_TIME,
    )
    db_session.add(event)
    job, created = await _enqueue(
        db_session,
        project_id,
        deduplication_key=f"event:{rolled_back_event_id}",
        payload={"event_id": rolled_back_event_id},
        commit=False,
    )
    assert created is True
    assert await db_session.scalar(
        select(ProcessingJob.id).where(ProcessingJob.id == job.id)
    ) == job.id
    assert await db_session.scalar(
        select(Event.id).where(Event.event_id == rolled_back_event_id)
    ) is not None

    await db_session.rollback()
    assert await db_session.scalar(
        select(Event.id).where(Event.event_id == rolled_back_event_id)
    ) is None
    assert await db_session.scalar(
        select(ProcessingJob.id).where(
            ProcessingJob.deduplication_key == f"event:{rolled_back_event_id}"
        )
    ) is None

    # Rolling back the transaction also releases the deduplication key so the
    # same work can be enqueued atomically with a later retry.
    committed_event_id = f"evt_{uuid.uuid4().hex}"
    committed_event = Event(
        event_id=committed_event_id,
        project_id=project_id,
        agent_id=agent_id,
        event_type="decision_recorded",
        payload={"decision": "Use PostgreSQL"},
        timestamp=BASE_TIME,
    )
    db_session.add(committed_event)
    committed_job, committed_created = await _enqueue(
        db_session,
        project_id,
        deduplication_key=f"event:{committed_event_id}",
        payload={"event_id": committed_event_id},
        commit=False,
    )
    assert committed_created is True
    committed_job_id = committed_job.id
    committed_event_internal_id = committed_event.id
    await db_session.commit()

    assert await db_session.scalar(
        select(Event.id).where(Event.id == committed_event_internal_id)
    ) == committed_event_internal_id
    stored_job = await jobs.get_job(db_session, committed_job_id)
    assert stored_job.status == "pending"
    assert stored_job.payload == {"event_id": committed_event_id}


async def test_processing_failure_is_isolated_from_domain_transaction(
    db_engine,
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    project_id: uuid.UUID | None = None
    event_internal_id: uuid.UUID | None = None
    try:
        async with factory() as setup:
            project = await _create_project(setup, "JobFailureIsolation")
            project_id = project.id
            agent_id = await setup.scalar(
                select(Agent.id).where(Agent.name == "claude")
            )
            assert agent_id is not None

        async with factory() as domain:
            external_event_id = f"evt_{uuid.uuid4().hex}"
            event = Event(
                event_id=external_event_id,
                project_id=project_id,
                agent_id=agent_id,
                event_type="decision_recorded",
                payload={"decision": "Keep event recording independent"},
                timestamp=BASE_TIME,
            )
            domain.add(event)
            job, created = await _enqueue(
                domain,
                project_id,
                deduplication_key=f"event:{external_event_id}",
                payload={"event_id": external_event_id},
                max_attempts=1,
                commit=False,
            )
            assert created is True
            job_id = job.id
            event_internal_id = event.id
            await domain.commit()

        # Processing runs in its own transaction and fails terminally. The
        # committed event and atomic outbox row remain untouched.
        async with factory() as worker:
            claimed = await jobs.claim_next_job(
                worker, "worker-failing", now=BASE_TIME + timedelta(seconds=1)
            )
            assert claimed is not None
            assert claimed.id == job_id
            failed = await jobs.fail_job(
                worker,
                claimed.id,
                claimed.lease_token,
                RuntimeError("extraction failed with token=supersecret123"),
                retryable=False,
                now=BASE_TIME + timedelta(seconds=2),
            )
            assert failed.status == "failed"
            assert failed.last_error is not None
            assert "supersecret123" not in failed.last_error
            assert REDACTED in failed.last_error

        async with factory() as verify:
            stored_event = await verify.scalar(
                select(Event).where(Event.id == event_internal_id)
            )
            assert stored_event is not None
            assert stored_event.event_id == external_event_id
            assert stored_event.payload == {
                "decision": "Keep event recording independent"
            }
            stored_job = await jobs.get_job(verify, job_id)
            assert stored_job.status == "failed"
            assert stored_job.attempts == 1
            assert stored_job.retry_count == 0
            assert stored_job.lease_token is None
    finally:
        if project_id is not None:
            async with factory() as cleanup:
                await cleanup.execute(
                    delete(Project).where(Project.id == project_id)
                )
                await cleanup.commit()


async def test_multiple_workers_cannot_claim_same_job_concurrently(
    db_engine,
) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False, autoflush=False)
    project_id: uuid.UUID | None = None
    try:
        async with factory() as setup:
            project = await _create_project(setup, "JobConcurrentClaim")
            project_id = project.id
            job, _ = await _enqueue(setup, project_id, max_attempts=2)
            job_id = job.id

        async with factory() as worker_a, factory() as worker_b:
            results = await asyncio.gather(
                jobs.claim_next_job(
                    worker_a,
                    "worker-a",
                    now=BASE_TIME + timedelta(seconds=1),
                    project_id=project_id,
                ),
                jobs.claim_next_job(
                    worker_b,
                    "worker-b",
                    now=BASE_TIME + timedelta(seconds=1),
                    project_id=project_id,
                ),
            )

        claimed = [result for result in results if result is not None]
        assert len(claimed) == 1
        assert claimed[0].id == job_id
        assert claimed[0].status == "processing"
        assert claimed[0].attempts == 1
        assert claimed[0].lease_token is not None
        assert results.count(None) == 1

        async with factory() as verify:
            stored = await jobs.get_job(verify, job_id)
            assert stored.status == "processing"
            assert stored.attempts == 1
            assert stored.worker_id in {"worker-a", "worker-b"}

        # With two due jobs and two workers, each worker claims a distinct job.
        async with factory() as setup_more:
            second, _ = await _enqueue(
                setup_more,
                project_id,
                job_type="embed_memories",
                payload={"sequence": 2},
                now=BASE_TIME + timedelta(seconds=2),
            )
            third, _ = await _enqueue(
                setup_more,
                project_id,
                job_type="embed_memories",
                payload={"sequence": 3},
                now=BASE_TIME + timedelta(seconds=3),
            )
            second_id, third_id = second.id, third.id

        async with factory() as worker_c, factory() as worker_d:
            pair = await asyncio.gather(
                jobs.claim_next_job(
                    worker_c,
                    "worker-c",
                    now=BASE_TIME + timedelta(seconds=4),
                    project_id=project_id,
                    job_types=["embed_memories"],
                ),
                jobs.claim_next_job(
                    worker_d,
                    "worker-d",
                    now=BASE_TIME + timedelta(seconds=4),
                    project_id=project_id,
                    job_types=["embed_memories"],
                ),
            )
        assert all(item is not None for item in pair)
        assert {item.id for item in pair} == {second_id, third_id}
    finally:
        if project_id is not None:
            async with factory() as cleanup:
                await cleanup.execute(
                    delete(Project).where(Project.id == project_id)
                )
                await cleanup.commit()


async def test_retry_backoff_failure_policy_and_redaction(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "JobRetries")
    project_id = project.id
    job, _ = await _enqueue(db_session, project_id, max_attempts=3)
    job_id = job.id

    claimed = await jobs.claim_next_job(
        db_session,
        "worker-1",
        now=BASE_TIME,
        lease_seconds=60,
        project_id=project_id,
    )
    assert claimed is not None
    first_token = claimed.lease_token
    assert first_token is not None

    # A wrong lease token cannot fail or renew somebody else's job.
    with pytest.raises(ConflictError):
        await jobs.fail_job(
            db_session,
            job_id,
            uuid.uuid4(),
            "wrong worker",
            now=BASE_TIME + timedelta(seconds=1),
        )
    with pytest.raises(ConflictError):
        await jobs.renew_lease(
            db_session,
            job_id,
            uuid.uuid4(),
            now=BASE_TIME + timedelta(seconds=1),
        )
    assert (await jobs.get_job(db_session, job_id)).status == "processing"

    long_secret_error = (
        "Authorization: Bearer supersecrettoken123456 password=hunter2 "
        + "x" * 2500
    )
    failed_once = await jobs.fail_job(
        db_session,
        job_id,
        first_token,
        long_secret_error,
        retryable=True,
        now=BASE_TIME + timedelta(seconds=1),
        retry_base_seconds=10,
        retry_max_seconds=15,
    )
    assert failed_once.status == "pending"
    assert failed_once.attempts == 1
    assert failed_once.retry_count == 1
    assert failed_once.next_retry_at == BASE_TIME + timedelta(seconds=11)
    assert failed_once.processing_finished_at == BASE_TIME + timedelta(seconds=1)
    assert failed_once.lease_token is None
    assert failed_once.lease_expires_at is None
    assert failed_once.worker_id is None
    assert failed_once.last_error is not None
    assert len(failed_once.last_error) <= jobs.MAX_ERROR_LENGTH
    assert failed_once.last_error.endswith("...")
    assert "supersecrettoken123456" not in failed_once.last_error
    assert "hunter2" not in failed_once.last_error
    assert REDACTED in failed_once.last_error

    # Job is not claimable before its next retry time.
    assert (
        await jobs.claim_next_job(
            db_session,
            "worker-2",
            now=BASE_TIME + timedelta(seconds=10),
            project_id=project_id,
        )
        is None
    )

    second = await jobs.claim_next_job(
        db_session,
        "worker-2",
        now=BASE_TIME + timedelta(seconds=11),
        lease_seconds=60,
        project_id=project_id,
    )
    assert second is not None
    assert second.id == job_id
    assert second.status == "processing"
    assert second.attempts == 2
    assert second.worker_id == "worker-2"
    assert second.next_retry_at is None
    assert second.processing_finished_at is None
    assert second.last_error == failed_once.last_error
    second_token = second.lease_token
    assert second_token is not None and second_token != first_token

    failed_twice = await jobs.fail_job(
        db_session,
        job_id,
        second_token,
        RuntimeError("provider temporarily unavailable"),
        retryable=True,
        now=BASE_TIME + timedelta(seconds=12),
        retry_base_seconds=10,
        retry_max_seconds=15,
    )
    assert failed_twice.status == "pending"
    assert failed_twice.attempts == 2
    assert failed_twice.retry_count == 2
    # Capped exponential backoff: min(15, 10 * 2) = 15 seconds.
    assert failed_twice.next_retry_at == BASE_TIME + timedelta(seconds=27)
    assert failed_twice.last_error == (
        "RuntimeError: provider temporarily unavailable"
    )

    assert (
        await jobs.claim_next_job(
            db_session,
            "worker-3",
            now=BASE_TIME + timedelta(seconds=26),
            project_id=project_id,
        )
        is None
    )
    third = await jobs.claim_next_job(
        db_session,
        "worker-3",
        now=BASE_TIME + timedelta(seconds=27),
        lease_seconds=60,
        project_id=project_id,
    )
    assert third is not None
    assert third.attempts == 3
    third_token = third.lease_token
    assert third_token is not None

    terminal = await jobs.fail_job(
        db_session,
        job_id,
        third_token,
        "final failure",
        retryable=True,
        now=BASE_TIME + timedelta(seconds=28),
        retry_base_seconds=10,
        retry_max_seconds=15,
    )
    assert terminal.status == "failed"
    assert terminal.attempts == 3
    assert terminal.retry_count == 2
    assert terminal.next_retry_at is None
    assert terminal.lease_token is None
    assert terminal.lease_expires_at is None
    assert terminal.processing_finished_at == BASE_TIME + timedelta(seconds=28)
    assert terminal.worker_id == "worker-3"
    assert terminal.last_error == "final failure"
    assert (
        await jobs.claim_next_job(
            db_session,
            "worker-4",
            now=BASE_TIME + timedelta(days=1),
            project_id=project_id,
        )
        is None
    )

    # Non-retryable failures fail immediately without consuming retries.
    non_retryable, _ = await _enqueue(
        db_session,
        project_id,
        deduplication_key="non-retryable",
        max_attempts=5,
        now=BASE_TIME + timedelta(seconds=30),
    )
    non_retryable_id = non_retryable.id
    claimed_nr = await jobs.claim_next_job(
        db_session,
        "worker-5",
        now=BASE_TIME + timedelta(seconds=31),
        project_id=project_id,
    )
    assert claimed_nr is not None and claimed_nr.id == non_retryable_id
    permanent = await jobs.fail_job(
        db_session,
        non_retryable_id,
        claimed_nr.lease_token,
        ValueError("invalid input"),
        retryable=False,
        now=BASE_TIME + timedelta(seconds=32),
    )
    assert permanent.status == "failed"
    assert permanent.attempts == 1
    assert permanent.retry_count == 0
    assert permanent.next_retry_at is None
    assert permanent.lease_token is None
    assert permanent.processing_finished_at == BASE_TIME + timedelta(seconds=32)
    assert permanent.last_error == "ValueError: invalid input"


async def test_stale_lease_recovery_fencing_and_exhaustion(
    db_session: AsyncSession,
) -> None:
    project = await _create_project(db_session, "JobLeaseRecovery")
    project_id = project.id
    job, _ = await _enqueue(db_session, project_id, max_attempts=2)
    job_id = job.id

    claimed = await jobs.claim_next_job(
        db_session,
        "worker-crashed",
        now=BASE_TIME,
        lease_seconds=10,
        project_id=project_id,
    )
    assert claimed is not None
    old_token = claimed.lease_token
    assert old_token is not None
    assert claimed.lease_expires_at == BASE_TIME + timedelta(seconds=10)

    # Before expiry the lease is still valid and no recovery happens.
    early = await jobs.recover_stale_jobs(
        db_session,
        now=BASE_TIME + timedelta(seconds=9),
        project_id=project_id,
    )
    assert early.recovered_count == 0
    assert early.failed_count == 0
    assert (
        await jobs.claim_next_job(
            db_session,
            "worker-waiting",
            now=BASE_TIME + timedelta(seconds=9),
            project_id=project_id,
        )
        is None
    )

    recover_time = BASE_TIME + timedelta(seconds=10)
    recovered = await jobs.recover_stale_jobs(
        db_session,
        now=recover_time,
        project_id=project_id,
    )
    assert recovered.recovered_job_ids == (job_id,)
    assert recovered.failed_job_ids == ()
    assert recovered.recovered_count == 1
    assert recovered.failed_count == 0

    stored = await jobs.get_job(db_session, job_id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.retry_count == 1
    assert stored.worker_id is None
    assert stored.lease_token is None
    assert stored.lease_expires_at is None
    assert stored.processing_started_at == BASE_TIME
    assert stored.processing_finished_at == recover_time
    assert stored.next_retry_at == recover_time
    assert stored.last_error is not None
    assert "lease expired" in stored.last_error.lower()

    reclaimed = await jobs.claim_next_job(
        db_session,
        "worker-replacement",
        now=recover_time,
        lease_seconds=20,
        project_id=project_id,
    )
    assert reclaimed is not None
    assert reclaimed.id == job_id
    assert reclaimed.status == "processing"
    assert reclaimed.attempts == 2
    assert reclaimed.worker_id == "worker-replacement"
    new_token = reclaimed.lease_token
    assert new_token is not None and new_token != old_token
    assert reclaimed.processing_started_at == recover_time
    assert reclaimed.processing_finished_at is None

    # The crashed worker's fencing token is rejected after ownership moved on.
    with pytest.raises(ConflictError):
        await jobs.complete_job(
            db_session,
            job_id,
            old_token,
            now=recover_time + timedelta(seconds=1),
        )
    with pytest.raises(ConflictError):
        await jobs.fail_job(
            db_session,
            job_id,
            old_token,
            "stale worker late failure",
            now=recover_time + timedelta(seconds=1),
        )
    still_processing = await jobs.get_job(db_session, job_id)
    assert still_processing.status == "processing"
    assert still_processing.worker_id == "worker-replacement"
    assert still_processing.lease_token == new_token
    assert still_processing.processing_finished_at is None

    completed = await jobs.complete_job(
        db_session,
        job_id,
        new_token,
        now=recover_time + timedelta(seconds=2),
    )
    assert completed.status == "completed"
    assert completed.attempts == 2

    # An expired lease on the final allowed attempt terminalizes as failed.
    exhausted, _ = await _enqueue(
        db_session,
        project_id,
        deduplication_key="exhausted",
        max_attempts=1,
        now=BASE_TIME + timedelta(seconds=20),
    )
    exhausted_id = exhausted.id
    claimed_exhausted = await jobs.claim_next_job(
        db_session,
        "worker-final-attempt",
        now=BASE_TIME + timedelta(seconds=21),
        lease_seconds=5,
        project_id=project_id,
    )
    assert claimed_exhausted is not None and claimed_exhausted.id == exhausted_id
    exhausted_recovery = await jobs.recover_stale_jobs(
        db_session,
        now=BASE_TIME + timedelta(seconds=26),
        project_id=project_id,
    )
    assert exhausted_recovery.recovered_job_ids == ()
    assert exhausted_recovery.failed_job_ids == (exhausted_id,)
    failed_job = await jobs.get_job(db_session, exhausted_id)
    assert failed_job.status == "failed"
    assert failed_job.attempts == 1
    assert failed_job.retry_count == 0
    assert failed_job.lease_token is None
    assert failed_job.lease_expires_at is None
    assert failed_job.next_retry_at is None
    assert failed_job.processing_finished_at == BASE_TIME + timedelta(seconds=26)
    assert failed_job.last_error is not None
    assert "maximum attempts" in failed_job.last_error.lower()

    # claim_next_job also performs stale recovery automatically.
    auto, _ = await _enqueue(
        db_session,
        project_id,
        deduplication_key="auto-recovery",
        max_attempts=2,
        now=BASE_TIME + timedelta(seconds=30),
    )
    auto_id = auto.id
    first_claim = await jobs.claim_next_job(
        db_session,
        "worker-crashed-again",
        now=BASE_TIME + timedelta(seconds=31),
        lease_seconds=5,
        project_id=project_id,
    )
    assert first_claim is not None and first_claim.id == auto_id
    first_token = first_claim.lease_token
    assert first_token is not None
    second_claim = await jobs.claim_next_job(
        db_session,
        "worker-recovery-claim",
        now=BASE_TIME + timedelta(seconds=36),
        lease_seconds=5,
        project_id=project_id,
    )
    assert second_claim is not None
    assert second_claim.id == auto_id
    assert second_claim.attempts == 2
    assert second_claim.worker_id == "worker-recovery-claim"
    second_token = second_claim.lease_token
    assert second_token is not None
    with pytest.raises(ConflictError):
        await jobs.complete_job(
            db_session,
            auto_id,
            first_token,
            now=BASE_TIME + timedelta(seconds=37),
        )
    auto_completed = await jobs.complete_job(
        db_session,
        auto_id,
        second_token,
        now=BASE_TIME + timedelta(seconds=37),
    )
    assert auto_completed.status == "completed"
    assert auto_completed.retry_count == 1


async def test_restart_persistence_and_idempotent_retries(
    test_database_url: str,
) -> None:
    def _factory(engine):
        return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    def _engine():
        return create_database_engine(
            test_database_url, pool_size=1, max_overflow=0
        )

    engine1 = _engine()
    factory1 = _factory(engine1)
    engine2 = None
    engine3 = None
    engine4 = None
    project_id: uuid.UUID | None = None
    try:
        async with factory1() as setup:
            project = await _create_project(setup, "JobRestart")
            project_id = project.id

        async with factory1() as session:
            job, created = await _enqueue(
                session,
                project_id,
                deduplication_key="restart:job-1",
                payload={"event_id": "evt_restart_1"},
                max_attempts=2,
                now=BASE_TIME,
            )
            job_id = job.id
            assert created is True
            duplicate, duplicate_created = await _enqueue(
                session,
                project_id,
                deduplication_key="restart:job-1",
                payload={"event_id": "evt_restart_duplicate"},
                max_attempts=2,
                now=BASE_TIME + timedelta(seconds=1),
            )
            assert duplicate_created is False
            assert duplicate.id == job_id

        # Simulate a full process restart before any worker starts.
        await engine1.dispose()
        engine2 = _engine()
        factory2 = _factory(engine2)
        async with factory2() as session:
            persisted = await jobs.get_job(session, job_id)
            assert persisted.status == "pending"
            assert persisted.payload == {"event_id": "evt_restart_1"}
            claimed = await jobs.claim_next_job(
                session,
                "worker-before-crash",
                now=BASE_TIME + timedelta(seconds=2),
                lease_seconds=10,
                project_id=project_id,
            )
            assert claimed is not None
            assert claimed.id == job_id
            assert claimed.attempts == 1
            old_token = claimed.lease_token
            assert old_token is not None

        # Simulate a crash mid-processing (no completion/failure recorded) and
        # another restart after the lease expires.
        await engine2.dispose()
        engine3 = _engine()
        factory3 = _factory(engine3)
        async with factory3() as session:
            reclaimed = await jobs.claim_next_job(
                session,
                "worker-after-restart",
                now=BASE_TIME + timedelta(seconds=12),
                lease_seconds=30,
                project_id=project_id,
            )
            assert reclaimed is not None
            assert reclaimed.id == job_id
            assert reclaimed.status == "processing"
            assert reclaimed.attempts == 2
            assert reclaimed.retry_count == 1
            assert reclaimed.worker_id == "worker-after-restart"
            assert reclaimed.lease_token is not None
            assert reclaimed.lease_token != old_token
            new_token = reclaimed.lease_token
            with pytest.raises(ConflictError):
                await jobs.complete_job(
                    session,
                    job_id,
                    old_token,
                    now=BASE_TIME + timedelta(seconds=13),
                )
            completed = await jobs.complete_job(
                session,
                job_id,
                new_token,
                now=BASE_TIME + timedelta(seconds=14),
            )
            assert completed.status == "completed"

            # Re-enqueueing the same logical work after completion is
            # idempotent and does not create a duplicate job.
            after_restart, after_restart_created = await _enqueue(
                session,
                project_id,
                deduplication_key="restart:job-1",
                payload={"event_id": "evt_restart_1"},
                max_attempts=2,
                now=BASE_TIME + timedelta(seconds=15),
            )
            assert after_restart_created is False
            assert after_restart.id == job_id
            assert after_restart.status == "completed"

            # A retryable failure persists its schedule across another restart.
            retry_job, retry_created = await _enqueue(
                session,
                project_id,
                deduplication_key="restart:job-2",
                payload={"event_id": "evt_restart_2"},
                max_attempts=2,
                now=BASE_TIME + timedelta(seconds=16),
            )
            retry_job_id = retry_job.id
            assert retry_created is True
            retry_claim = await jobs.claim_next_job(
                session,
                "worker-before-retry-restart",
                now=BASE_TIME + timedelta(seconds=17),
                project_id=project_id,
            )
            assert retry_claim is not None and retry_claim.id == retry_job_id
            retry_failed = await jobs.fail_job(
                session,
                retry_job_id,
                retry_claim.lease_token,
                "transient extraction failure",
                retryable=True,
                now=BASE_TIME + timedelta(seconds=18),
                retry_base_seconds=10,
                retry_max_seconds=30,
            )
            assert retry_failed.status == "pending"
            assert retry_failed.next_retry_at == BASE_TIME + timedelta(seconds=28)

        await engine3.dispose()
        engine4 = _engine()
        factory4 = _factory(engine4)
        async with factory4() as session:
            scheduled = await jobs.get_job(session, retry_job_id)
            assert scheduled.status == "pending"
            assert scheduled.retry_count == 1
            assert scheduled.next_retry_at == BASE_TIME + timedelta(seconds=28)
            assert (
                await jobs.claim_next_job(
                    session,
                    "worker-too-early",
                    now=BASE_TIME + timedelta(seconds=27),
                    project_id=project_id,
                )
                is None
            )
            retry_after_restart = await jobs.claim_next_job(
                session,
                "worker-after-retry-restart",
                now=BASE_TIME + timedelta(seconds=28),
                project_id=project_id,
            )
            assert retry_after_restart is not None
            assert retry_after_restart.id == retry_job_id
            assert retry_after_restart.attempts == 2
            retry_lease_token = retry_after_restart.lease_token
            assert retry_lease_token is not None
            completed_retry = await jobs.complete_job(
                session,
                retry_job_id,
                retry_lease_token,
                now=BASE_TIME + timedelta(seconds=29),
            )
            assert completed_retry.status == "completed"
    finally:
        for engine in (engine1, engine2, engine3, engine4):
            if engine is not None:
                await engine.dispose()
        if project_id is not None:
            cleanup_engine = _engine()
            cleanup_factory = _factory(cleanup_engine)
            try:
                async with cleanup_factory() as cleanup:
                    await cleanup.execute(
                        delete(Project).where(Project.id == project_id)
                    )
                    await cleanup.commit()
            finally:
                await cleanup_engine.dispose()
