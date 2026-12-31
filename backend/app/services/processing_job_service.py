"""Durable PostgreSQL-backed processing jobs/outbox service.

Jobs are persisted in ``processing_jobs`` so pending work survives application
restarts. Enqueueing can participate in the caller's transaction (``commit=False``)
for atomic outbox-style writes with domain records; claiming, completion,
failure handling and stale-lease recovery each own a short worker transaction.
All errors persisted on jobs are redacted and bounded before storage.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_data, redact_text
from app.database.models import ProcessingJob, Project
from app.schemas.processing_job import ProcessingJobCreate, ProcessingJobStatus

logger = get_logger(__name__)

MAX_JOB_TYPE_LENGTH = 100
MAX_DEDUPLICATION_KEY_LENGTH = 255
MAX_WORKER_ID_LENGTH = 200
MAX_ERROR_LENGTH = 2000
MAX_ATTEMPTS_LIMIT = 100
MAX_LEASE_SECONDS = 604800
MAX_LIST_LIMIT = 1000
DEFAULT_LIST_LIMIT = 100
MAX_RECOVERY_LIMIT = 10000


@dataclass(frozen=True)
class ProcessingJobPolicy:
    """Validated durable-job settings used by queue and worker operations."""

    max_attempts: int = 3
    lease_seconds: int = 60
    retry_base_seconds: int = 30
    retry_max_seconds: int = 3600

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= MAX_ATTEMPTS_LIMIT
        ):
            raise InvalidDataError(
                f"max_attempts must be an integer between 1 and {MAX_ATTEMPTS_LIMIT}."
            )
        if (
            isinstance(self.lease_seconds, bool)
            or not isinstance(self.lease_seconds, int)
            or not 1 <= self.lease_seconds <= MAX_LEASE_SECONDS
        ):
            raise InvalidDataError(
                f"lease_seconds must be an integer between 1 and {MAX_LEASE_SECONDS}."
            )
        if (
            isinstance(self.retry_base_seconds, bool)
            or not isinstance(self.retry_base_seconds, int)
            or self.retry_base_seconds < 0
        ):
            raise InvalidDataError(
                "retry_base_seconds must be a non-negative integer."
            )
        if (
            isinstance(self.retry_max_seconds, bool)
            or not isinstance(self.retry_max_seconds, int)
            or self.retry_max_seconds < self.retry_base_seconds
        ):
            raise InvalidDataError(
                "retry_max_seconds must be an integer at least retry_base_seconds."
            )

    def retry_delay(self, retry_count: int) -> timedelta:
        """Return exponential backoff for the 1-based retry just scheduled."""
        if retry_count <= 0 or self.retry_base_seconds == 0:
            return timedelta(0)
        exponent = min(retry_count - 1, 30)
        delay = min(
            self.retry_max_seconds,
            self.retry_base_seconds * (2**exponent),
        )
        return timedelta(seconds=delay)


@dataclass(frozen=True)
class StaleRecoveryResult:
    """Summary of an expired-lease recovery run."""

    recovered_job_ids: tuple[uuid.UUID, ...]
    failed_job_ids: tuple[uuid.UUID, ...]

    @property
    def recovered_count(self) -> int:
        return len(self.recovered_job_ids)

    @property
    def failed_count(self) -> int:
        return len(self.failed_job_ids)


def build_processing_job_policy(
    settings: Settings | None = None,
) -> ProcessingJobPolicy:
    """Build and validate the durable processing policy from settings."""
    resolved = settings or get_settings()
    return ProcessingJobPolicy(
        max_attempts=resolved.processing_job_max_attempts,
        lease_seconds=resolved.processing_job_lease_seconds,
        retry_base_seconds=resolved.processing_job_retry_base_seconds,
        retry_max_seconds=resolved.processing_job_retry_max_seconds,
    )


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise InvalidDataError("now must be a datetime.")
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _normalize_job_type(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidDataError("job_type must be a string.")
    normalized = redact_text(value.strip())
    if not normalized:
        raise InvalidDataError("job_type must not be empty.")
    if len(normalized) > MAX_JOB_TYPE_LENGTH:
        raise InvalidDataError(
            f"job_type must be at most {MAX_JOB_TYPE_LENGTH} characters."
        )
    return normalized


def _normalize_deduplication_key(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidDataError("deduplication_key must be a string or None.")
    normalized = redact_text(value.strip())
    if not normalized:
        return None
    if len(normalized) > MAX_DEDUPLICATION_KEY_LENGTH:
        raise InvalidDataError(
            "deduplication_key must be at most "
            f"{MAX_DEDUPLICATION_KEY_LENGTH} characters."
        )
    return normalized


def _normalize_payload(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise InvalidDataError("payload must be a JSON object.")
    redacted = redact_data(dict(payload))
    if not isinstance(redacted, dict):  # pragma: no cover - defensive
        raise InvalidDataError("payload must be a JSON object.")
    try:
        # Validate JSON compatibility and canonicalize tuples/mapping keys.
        return json.loads(json.dumps(redacted, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise InvalidDataError(
            f"payload must contain only JSON-serializable values: {exc}"
        ) from exc


def _normalize_max_attempts(value: int | None) -> int:
    if value is None:
        return build_processing_job_policy().max_attempts
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_ATTEMPTS_LIMIT
    ):
        raise InvalidDataError(
            f"max_attempts must be between 1 and {MAX_ATTEMPTS_LIMIT}."
        )
    return value


def _normalize_worker_id(worker_id: str) -> str:
    if not isinstance(worker_id, str):
        raise InvalidDataError("worker_id must be a string.")
    normalized = redact_text(worker_id.strip())
    if not normalized:
        raise InvalidDataError("worker_id must not be empty.")
    if len(normalized) > MAX_WORKER_ID_LENGTH:
        raise InvalidDataError(
            f"worker_id must be at most {MAX_WORKER_ID_LENGTH} characters."
        )
    return normalized


def _normalize_lease_seconds(value: int | None) -> int:
    if value is None:
        return build_processing_job_policy().lease_seconds
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= MAX_LEASE_SECONDS
    ):
        raise InvalidDataError(
            f"lease_seconds must be between 1 and {MAX_LEASE_SECONDS}."
        )
    return value


def _normalize_lease_token(lease_token: uuid.UUID | str) -> uuid.UUID:
    if isinstance(lease_token, uuid.UUID):
        return lease_token
    if not isinstance(lease_token, str):
        raise InvalidDataError("lease_token must be a UUID.")
    try:
        return uuid.UUID(lease_token)
    except ValueError as exc:
        raise InvalidDataError("lease_token must be a valid UUID.") from exc


def _normalize_limit(limit: int, *, maximum: int = MAX_LIST_LIMIT) -> int:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= maximum
    ):
        raise InvalidDataError(f"limit must be between 1 and {maximum}.")
    return limit


def _normalize_job_types(
    job_types: Sequence[str] | str | None,
) -> list[str] | None:
    if job_types is None:
        return None
    if isinstance(job_types, str):
        items: Sequence[str] = [job_types]
    else:
        items = job_types
    normalized: list[str] = []
    for item in items:
        value = _normalize_job_type(item)
        if value not in normalized:
            normalized.append(value)
    if not normalized:
        raise InvalidDataError("job_types must contain at least one job type.")
    return normalized


def _coerce_status(status: ProcessingJobStatus | str) -> ProcessingJobStatus:
    if isinstance(status, ProcessingJobStatus):
        return status
    try:
        return ProcessingJobStatus(str(status))
    except ValueError as exc:
        allowed = ", ".join(item.value for item in ProcessingJobStatus)
        raise InvalidDataError(
            f"Unknown processing job status {status!r}. Allowed: {allowed}."
        ) from exc


def _normalize_error(error: BaseException | str) -> str:
    if isinstance(error, BaseException):
        detail = str(error).strip()
        raw = f"{type(error).__name__}: {detail}" if detail else type(error).__name__
    elif isinstance(error, str):
        raw = error
    else:
        raw = str(error)
    normalized = redact_text(raw.strip())
    if not normalized:
        normalized = "Processing job failed."
    if len(normalized) > MAX_ERROR_LENGTH:
        normalized = f"{normalized[: MAX_ERROR_LENGTH - 3]}..."
    return normalized


async def _ensure_project_exists(
    session: AsyncSession, project_id: uuid.UUID
) -> None:
    exists = await session.scalar(select(Project.id).where(Project.id == project_id))
    if exists is None:
        raise NotFoundError(f"Project {project_id} not found.")


def _job_query():
    return select(ProcessingJob)


async def _load_job(session: AsyncSession, job_id: uuid.UUID) -> ProcessingJob:
    job = await session.scalar(
        _job_query()
        .where(ProcessingJob.id == job_id)
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise NotFoundError(f"Processing job {job_id} not found.")
    return job


async def _lock_job(session: AsyncSession, job_id: uuid.UUID) -> ProcessingJob:
    job = await session.scalar(
        _job_query()
        .where(ProcessingJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise NotFoundError(f"Processing job {job_id} not found.")
    return job


async def get_job(session: AsyncSession, job_id: uuid.UUID) -> ProcessingJob:
    """Return a durable processing job by id or raise NotFoundError."""
    return await _load_job(session, job_id)


async def list_jobs(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    status: ProcessingJobStatus | str | None = None,
    job_type: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
) -> list[ProcessingJob]:
    """List processing jobs for bounded operator/test inspection."""
    validated_limit = _normalize_limit(limit)
    if project_id is not None:
        await _ensure_project_exists(session, project_id)
    statement = _job_query().execution_options(populate_existing=True)
    if project_id is not None:
        statement = statement.where(ProcessingJob.project_id == project_id)
    if status is not None:
        statement = statement.where(
            ProcessingJob.status == _coerce_status(status).value
        )
    if job_type is not None:
        statement = statement.where(
            ProcessingJob.job_type == _normalize_job_type(job_type)
        )
    statement = (
        statement.order_by(
            ProcessingJob.created_at.desc(), ProcessingJob.id.desc()
        )
        .limit(validated_limit)
    )
    result = await session.execute(statement)
    return list(result.scalars().all())


async def enqueue_job(
    session: AsyncSession,
    data: ProcessingJobCreate,
    *,
    commit: bool = True,
    now: datetime | None = None,
) -> tuple[ProcessingJob, bool]:
    """Persist a processing job, optionally inside the caller's transaction.

    When ``commit=False`` the job insert participates in the current
    transaction and no commit/rollback is issued, allowing atomic enqueueing
    with domain writes. A non-empty ``deduplication_key`` makes enqueueing
    idempotent per project and ``job_type`` (or globally for jobs without a
    project); the existing job is returned with ``created=False``. Keys are
    project-scoped, so one project can never suppress another project's work.
    """
    resolved_now = _normalize_now(now)
    job_type = _normalize_job_type(data.job_type)
    payload = _normalize_payload(data.payload)
    deduplication_key = _normalize_deduplication_key(data.deduplication_key)
    max_attempts = _normalize_max_attempts(data.max_attempts)
    project_id = data.project_id
    try:
        # Flush caller-owned domain writes first so a newly-created project or
        # event is visible to existence checks and foreign-key validation.
        await session.flush()
        if project_id is not None:
            await _ensure_project_exists(session, project_id)

        if project_id is None:
            conflict_elements = [
                ProcessingJob.job_type,
                ProcessingJob.deduplication_key,
            ]
            conflict_where = (
                ProcessingJob.project_id.is_(None)
                & ProcessingJob.deduplication_key.is_not(None)
            )
        else:
            conflict_elements = [
                ProcessingJob.project_id,
                ProcessingJob.job_type,
                ProcessingJob.deduplication_key,
            ]
            conflict_where = (
                ProcessingJob.project_id.is_not(None)
                & ProcessingJob.deduplication_key.is_not(None)
            )

        insert_statement = (
            pg_insert(ProcessingJob)
            .values(
                project_id=project_id,
                job_type=job_type,
                payload=payload,
                deduplication_key=deduplication_key,
                status=ProcessingJobStatus.PENDING.value,
                attempts=0,
                retry_count=0,
                max_attempts=max_attempts,
                created_at=resolved_now,
                updated_at=resolved_now,
            )
            .on_conflict_do_nothing(
                index_elements=conflict_elements,
                index_where=conflict_where,
            )
            .returning(ProcessingJob.id)
        )
        inserted_id = await session.scalar(insert_statement)
        if inserted_id is None:
            existing = await session.scalar(
                _job_query()
                .where(
                    ProcessingJob.job_type == job_type,
                    ProcessingJob.deduplication_key == deduplication_key,
                    ProcessingJob.project_id == project_id,
                )
                .execution_options(populate_existing=True)
            )
            if existing is None:  # pragma: no cover - concurrent delete edge
                raise ConflictError(
                    "Processing job deduplication key conflicted but no existing "
                    "job was found."
                )
            job_id = existing.id
            created = False
        else:
            job_id = inserted_id
            created = True
        if commit:
            await session.commit()
    except Exception:
        if commit:
            await session.rollback()
        raise

    stored = await _load_job(session, job_id)
    if created:
        logger.info(
            "Enqueued processing job %s (%s) for project %s",
            job_id,
            job_type,
            project_id,
        )
    return stored, created


async def _recover_stale_in_transaction(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int,
    project_id: uuid.UUID | None,
    job_types: list[str] | None,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    statement = (
        _job_query()
        .where(
            ProcessingJob.status == ProcessingJobStatus.PROCESSING.value,
            ProcessingJob.lease_expires_at.is_not(None),
            ProcessingJob.lease_expires_at <= now,
        )
        .order_by(ProcessingJob.lease_expires_at, ProcessingJob.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if project_id is not None:
        statement = statement.where(ProcessingJob.project_id == project_id)
    if job_types is not None:
        statement = statement.where(ProcessingJob.job_type.in_(job_types))
    result = await session.execute(statement)
    recovered: list[uuid.UUID] = []
    failed: list[uuid.UUID] = []
    for job in result.scalars().all():
        attempts = int(job.attempts)
        if attempts >= int(job.max_attempts):
            job.status = ProcessingJobStatus.FAILED.value
            job.last_error = _normalize_error(
                "Worker lease expired after maximum attempts."
            )
            job.next_retry_at = None
            job.processing_finished_at = now
            job.lease_token = None
            job.lease_expires_at = None
            job.updated_at = now
            failed.append(job.id)
            continue

        job.status = ProcessingJobStatus.PENDING.value
        job.retry_count = int(job.retry_count) + 1
        job.last_error = _normalize_error(
            "Worker lease expired before completion; recovered for retry."
        )
        job.next_retry_at = now
        job.processing_finished_at = now
        job.worker_id = None
        job.lease_token = None
        job.lease_expires_at = None
        job.updated_at = now
        recovered.append(job.id)
    if recovered or failed:
        await session.flush()
    return recovered, failed


async def recover_stale_jobs(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    limit: int = 100,
    project_id: uuid.UUID | None = None,
    job_types: Sequence[str] | str | None = None,
) -> StaleRecoveryResult:
    """Recover processing jobs whose worker lease expired.

    Expired jobs with attempts remaining return to ``pending`` and become
    immediately claimable on the next poll; expired jobs that already consumed
    their maximum attempts transition to ``failed``.
    """
    resolved_now = _normalize_now(now)
    validated_limit = _normalize_limit(limit, maximum=MAX_RECOVERY_LIMIT)
    normalized_types = _normalize_job_types(job_types)
    try:
        if project_id is not None:
            await _ensure_project_exists(session, project_id)
        recovered, failed = await _recover_stale_in_transaction(
            session,
            now=resolved_now,
            limit=validated_limit,
            project_id=project_id,
            job_types=normalized_types,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    if recovered or failed:
        logger.info(
            "Recovered %s stale jobs and failed %s exhausted jobs",
            len(recovered),
            len(failed),
        )
    return StaleRecoveryResult(
        recovered_job_ids=tuple(recovered),
        failed_job_ids=tuple(failed),
    )


async def claim_next_job(
    session: AsyncSession,
    worker_id: str,
    *,
    now: datetime | None = None,
    lease_seconds: int | None = None,
    project_id: uuid.UUID | None = None,
    job_types: Sequence[str] | str | None = None,
) -> ProcessingJob | None:
    """Atomically claim one due pending job using ``FOR UPDATE SKIP LOCKED``.

    Stale expired leases matching the worker's filters are recovered first in
    the same worker transaction. The returned job is owned by ``worker_id``
    and carries a fresh fencing ``lease_token`` until completion/failure.
    """
    resolved_now = _normalize_now(now)
    worker = _normalize_worker_id(worker_id)
    resolved_lease = _normalize_lease_seconds(lease_seconds)
    normalized_types = _normalize_job_types(job_types)
    try:
        if project_id is not None:
            await _ensure_project_exists(session, project_id)
        await _recover_stale_in_transaction(
            session,
            now=resolved_now,
            limit=100,
            project_id=project_id,
            job_types=normalized_types,
        )

        statement = (
            _job_query()
            .where(
                ProcessingJob.status == ProcessingJobStatus.PENDING.value,
                ProcessingJob.attempts < ProcessingJob.max_attempts,
                or_(
                    ProcessingJob.next_retry_at.is_(None),
                    ProcessingJob.next_retry_at <= resolved_now,
                ),
            )
            # Order by when each job became due so new jobs never starve
            # retries.
            .order_by(
                func.coalesce(
                    ProcessingJob.next_retry_at, ProcessingJob.created_at
                ),
                ProcessingJob.created_at,
                ProcessingJob.id,
            )
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if project_id is not None:
            statement = statement.where(ProcessingJob.project_id == project_id)
        if normalized_types is not None:
            statement = statement.where(ProcessingJob.job_type.in_(normalized_types))
        job = await session.scalar(statement)
        if job is None:
            await session.commit()
            return None

        job_id = job.id
        job.status = ProcessingJobStatus.PROCESSING.value
        job.attempts = int(job.attempts) + 1
        job.worker_id = worker
        job.lease_token = uuid.uuid4()
        job.lease_expires_at = resolved_now + timedelta(seconds=resolved_lease)
        job.processing_started_at = resolved_now
        job.processing_finished_at = None
        job.next_retry_at = None
        job.updated_at = resolved_now
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await _load_job(session, job_id)
    logger.info(
        "Claimed processing job %s (attempt %s) by worker %s",
        stored.id,
        stored.attempts,
        worker,
    )
    return stored


async def renew_lease(
    session: AsyncSession,
    job_id: uuid.UUID,
    lease_token: uuid.UUID | str,
    *,
    now: datetime | None = None,
    lease_seconds: int | None = None,
) -> ProcessingJob:
    """Extend the lease for a currently-processing job owned by the token."""
    resolved_now = _normalize_now(now)
    resolved_lease = _normalize_lease_seconds(lease_seconds)
    token = _normalize_lease_token(lease_token)
    try:
        job = await _lock_job(session, job_id)
        if job.status != ProcessingJobStatus.PROCESSING.value:
            raise ConflictError(
                f"Processing job {job_id} is not processing (status={job.status!r})."
            )
        if job.lease_token != token:
            raise ConflictError(
                f"Processing job {job_id} lease token does not match."
            )
        job.lease_expires_at = resolved_now + timedelta(seconds=resolved_lease)
        job.updated_at = resolved_now
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return await _load_job(session, job_id)


async def complete_job(
    session: AsyncSession,
    job_id: uuid.UUID,
    lease_token: uuid.UUID | str,
    *,
    now: datetime | None = None,
) -> ProcessingJob:
    """Mark a leased processing job completed using its fencing token."""
    resolved_now = _normalize_now(now)
    token = _normalize_lease_token(lease_token)
    try:
        job = await _lock_job(session, job_id)
        if job.status != ProcessingJobStatus.PROCESSING.value:
            raise ConflictError(
                f"Processing job {job_id} is not processing (status={job.status!r})."
            )
        if job.lease_token != token:
            raise ConflictError(
                f"Processing job {job_id} lease token does not match."
            )
        job.status = ProcessingJobStatus.COMPLETED.value
        job.last_error = None
        job.next_retry_at = None
        job.processing_finished_at = resolved_now
        job.lease_token = None
        job.lease_expires_at = None
        job.updated_at = resolved_now
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    stored = await _load_job(session, job_id)
    logger.info("Completed processing job %s", job_id)
    return stored


async def fail_job(
    session: AsyncSession,
    job_id: uuid.UUID,
    lease_token: uuid.UUID | str,
    error: BaseException | str,
    *,
    retryable: bool = True,
    now: datetime | None = None,
    retry_base_seconds: int | None = None,
    retry_max_seconds: int | None = None,
) -> ProcessingJob:
    """Record a processing failure with bounded retry/backoff policy.

    Failed attempts with retries remaining return to ``pending`` with an
    exponential ``next_retry_at`` delay and increment ``retry_count``. After
    ``max_attempts`` (or for a non-retryable error) the job transitions to
    terminal ``failed``. The error is redacted and truncated before storage.
    """
    resolved_now = _normalize_now(now)
    token = _normalize_lease_token(lease_token)
    if not isinstance(retryable, bool):
        raise InvalidDataError("retryable must be a boolean.")
    normalized_error = _normalize_error(error)
    policy = build_processing_job_policy()
    base = (
        policy.retry_base_seconds
        if retry_base_seconds is None
        else retry_base_seconds
    )
    maximum = (
        policy.retry_max_seconds if retry_max_seconds is None else retry_max_seconds
    )
    retry_policy = ProcessingJobPolicy(
        max_attempts=policy.max_attempts,
        lease_seconds=policy.lease_seconds,
        retry_base_seconds=base,
        retry_max_seconds=maximum,
    )
    try:
        job = await _lock_job(session, job_id)
        if job.status != ProcessingJobStatus.PROCESSING.value:
            raise ConflictError(
                f"Processing job {job_id} is not processing (status={job.status!r})."
            )
        if job.lease_token != token:
            raise ConflictError(
                f"Processing job {job_id} lease token does not match."
            )
        job.last_error = normalized_error
        job.processing_finished_at = resolved_now
        job.updated_at = resolved_now
        job.lease_token = None
        job.lease_expires_at = None
        if retryable and int(job.attempts) < int(job.max_attempts):
            job.status = ProcessingJobStatus.PENDING.value
            job.retry_count = int(job.retry_count) + 1
            delay = retry_policy.retry_delay(int(job.retry_count))
            job.next_retry_at = resolved_now + delay
            job.worker_id = None
        else:
            job.status = ProcessingJobStatus.FAILED.value
            job.next_retry_at = None
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    stored = await _load_job(session, job_id)
    logger.warning(
        "Processing job %s failed (status=%s, attempts=%s): %s",
        job_id,
        stored.status,
        stored.attempts,
        stored.last_error,
    )
    return stored
