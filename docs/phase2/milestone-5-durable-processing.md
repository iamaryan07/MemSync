# Phase 2 — Milestone 5 Durable Processing Job/Outbox Foundation

- **Date:** 2026-12-30
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Specification:** `prompts/phase2.md`
- **Migration:** `0003_phase2_processing_jobs` (revises immutable
  `0002_phase2_memory_schema`)
- **Service:** `backend/app/services/processing_job_service.py`

## Scope implemented

Milestone 5 adds MemSync's persistent, retryable PostgreSQL-backed job/outbox
foundation. No Redis, Kafka, broker or other external queue is introduced.
Unfinished work is stored in the `processing_jobs` table and survives
application restarts because every queue transition is committed to
PostgreSQL.

This milestone provides the storage and worker primitives; it does not add a
background worker daemon, scheduler, HTTP/MCP job endpoints or automatic
extraction yet. Milestone 6 builds transactional extraction enqueueing and a
failure-isolated background processing path on this foundation.

### `processing_jobs` schema

`0003_phase2_processing_jobs` creates `processing_jobs` with:

| Column | Purpose |
|---|---|
| `id` | UUID primary key. |
| `project_id` | Optional project FK (`ON DELETE CASCADE`) for project-scoped jobs; `NULL` represents a global job. |
| `job_type` | Short job identifier such as `extract_events` (max 100 characters). |
| `payload` | JSONB job input (defaults to `{}`), redacted and JSON-validated before storage. |
| `deduplication_key` | Optional idempotency key (max 255 characters). |
| `status` | One of `pending`, `processing`, `completed`, `failed`. |
| `attempts` | Number of claims/attempts started (`0 <= attempts <= max_attempts`). |
| `retry_count` | Number of retries scheduled after failed or lease-expired attempts. |
| `max_attempts` | Per-job attempt bound (default `3`). |
| `last_error` | Last redacted failure/lease-expiry reason, bounded to 2000 characters. |
| `next_retry_at` | Earliest time the pending job may be claimed again. |
| `processing_started_at` | Start time of the current/latest processing attempt. |
| `processing_finished_at` | Completion or failure time of the latest attempt. |
| `worker_id` | Latest worker owner (retained as history on completed/failed rows). |
| `lease_token` | Random UUID fencing token held only while processing. |
| `lease_expires_at` | Lease expiry used for stale-lease recovery. |
| `created_at`, `updated_at` | UTC creation and last-update timestamps. |

Database constraints enforce valid states, non-negative counters,
`max_attempts >= 1`, `attempts <= max_attempts`, the bounded error length, the
project foreign key and partial unique deduplication indexes. Indexes support
claiming due pending work, scanning expired leases, project/status inspection
and job-type filtering.

Deduplication is **project-scoped** for project jobs: the partial unique index
`uq_processing_jobs_project_dedup` covers
`(project_id, job_type, deduplication_key)` where both project and key are
present. A separate partial unique index `uq_processing_jobs_global_dedup`
covers `(job_type, deduplication_key)` for jobs without a project. Jobs with a
`NULL` deduplication key are never conflated, and two projects can use the same
key independently without suppressing each other's work.

## State model and transitions

| From | Operation | Result |
|---|---|---|
| `pending` | `claim_next_job` (due and attempts remain) | `processing`, `attempts += 1`, new `lease_token`/`worker_id`, `processing_started_at = now`, `processing_finished_at = NULL`, `next_retry_at = NULL` |
| `processing` | `renew_lease` (matching token) | `processing`, `lease_expires_at = now + lease_seconds` |
| `processing` | `complete_job` (matching token) | `completed`, `processing_finished_at = now`, lease/token/next-retry cleared, error cleared |
| `processing` | `fail_job` (`retryable=True`, `attempts < max_attempts`) | `pending`, `retry_count += 1`, `next_retry_at = now + backoff`, lease cleared, worker cleared |
| `processing` | `fail_job` (non-retryable or `attempts >= max_attempts`) | `failed`, `processing_finished_at = now`, lease/token cleared, `next_retry_at = NULL` |
| `processing` | stale-lease recovery (`lease_expires_at <= now`, attempts remain) | `pending`, `retry_count += 1`, `next_retry_at = now`, lease cleared, `last_error` records lease expiry |
| `processing` | stale-lease recovery (attempts exhausted) | `failed`, `processing_finished_at = now`, lease cleared, `last_error` records lease expiry after maximum attempts |
| `completed` / `failed` | claim/complete/fail | Terminal; claim skips and token operations return `409` |

`processing_started_at` records the latest attempt start and
`processing_finished_at` records the latest attempt end; completion/failure
outcomes are identified by `status`. Failed attempts preserve `last_error` such
that operators can inspect why the job is waiting to retry or why it failed.
Attempts are charged when a job is claimed, not when it succeeds, so a crashed
worker cannot be retried forever.

## Service API and transaction model

All queue behavior lives in `backend/app/services/processing_job_service.py`:

- `enqueue_job(session, data, *, commit=True, now=None)` inserts a job and
  returns `(job, created)`. With `commit=False`, it participates in the
  caller's current transaction without committing or rolling back, flushes
  caller-owned domain writes first so new projects/events are visible, and
  allows atomic enqueueing with domain records. A repeated
  `(project, job_type, deduplication_key)` returns the existing job with
  `created=False` and preserves the original payload. With `commit=True`, the
  service commits on success and rolls back on failure.
- `claim_next_job(session, worker_id, *, now=None, lease_seconds=None,
  project_id=None, job_types=None)` recovers matching expired leases and then
  claims one due `pending` job in a single committed worker transaction.
- `renew_lease`, `complete_job` and `fail_job` lock the job row and require the
  current `lease_token`, committing their own short transaction. A stale or
  wrong token raises `ConflictError` without mutating the job.
- `recover_stale_jobs(session, *, now=None, limit=100, project_id=None,
  job_types=None)` performs a bounded recovery pass and returns
  `StaleRecoveryResult(recovered_job_ids, failed_job_ids)`.
- `get_job` and `list_jobs` provide bounded inspection APIs for services,
  workers and tests.

Processing is isolated from the original domain transaction. Domain recording
and job enqueue can share one transaction via `commit=False`; once committed,
claiming, execution, completion/failure and retry scheduling each run in
separate transactions. A failed or crashed processing attempt only changes the
job row (and any domain work explicitly written by that worker) — it never
rolls back or invalidates the event/domain transaction that originally
enqueued the job. The test suite verifies both atomic enqueue rollback and
terminal processing failure with the original event remaining intact.

## Concurrency, leases and stale recovery

- Claims use PostgreSQL row locking with `FOR UPDATE SKIP LOCKED` over due
  `pending` jobs ordered by next retry time, creation time and id. Concurrent
  workers cannot claim the same job; if enough jobs exist, each worker claims a
  distinct job.
- Stale-lease recovery also selects expired `processing` rows with
  `FOR UPDATE SKIP LOCKED`, so concurrent workers/recovery passes do not fight
  over the same job row. Expired rows with attempts left return to `pending`
  and become immediately claimable; exhausted rows become `failed`.
- Each claim generates a fresh UUID `lease_token`. Completion, failure and lease
  renewal use `FOR UPDATE` plus token validation. Once a crashed worker's lease
  is recovered and the job is reassigned, the old worker's token is rejected,
  so a late completion/failure cannot overwrite the new owner's state.
- Claim, completion, failure and recovery use timezone-aware UTC timestamps.
  The service defaults `now` to the current UTC time; accepting an explicit
  `now` makes lease expiry, backoff and restart behavior deterministic in tests
  without sleeping.
- `processing_job_lease_seconds` sets the default claim lease. A worker can
  renew while processing; if it crashes, the next recovery/claim pass after
  `lease_expires_at` reclaims the job up to `max_attempts`.

## Retry and failure policy

- `fail_job` redacts obvious secrets from exception/error text using
  `core.redaction.redact_text`, includes the exception type for exception
  objects, and truncates persisted errors to at most 2000 characters.
- Retryable failures schedule bounded exponential backoff:
  `delay = min(retry_max_seconds, retry_base_seconds * 2^(retry_count - 1))`
  using the 1-based retry count just scheduled. `next_retry_at` blocks earlier
  claims; once due, the job is claimable again.
- Non-retryable failures transition immediately to `failed` without scheduling
  a retry. Retryable failures transition to `failed` once `attempts` reaches
  `max_attempts`.
- Stale-lease recovery does not wait through a backoff window; the recovered
  job is made immediately due for its next attempt. It still consumes an
  attempt and increments `retry_count`, so repeated crashes eventually
  terminalize as `failed` at the attempt bound.
- Payloads are redacted recursively before JSONB storage, and JSON
  serialization rejects non-finite values. Invalid job types, payloads, limits,
  lease durations, retry settings and worker ids raise `InvalidDataError`;
  missing projects/jobs raise `NotFoundError`.

## Configuration

These existing Phase 2 settings drive the service defaults:

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_PROCESSING_JOB_MAX_ATTEMPTS` | `3` | Default `max_attempts` for newly enqueued jobs (1–100 accepted). |
| `MEMSYNC_PROCESSING_JOB_LEASE_SECONDS` | `60` | Default worker lease duration in seconds. |
| `MEMSYNC_PROCESSING_JOB_RETRY_BASE_SECONDS` | `30` | Base delay for exponential retry backoff. |
| `MEMSYNC_PROCESSING_JOB_RETRY_MAX_SECONDS` | `3600` | Maximum backoff delay; must be at least the base delay. |

Invalid policy values fail validation in the service with `InvalidDataError`.
Recent tests also verify environment overrides parse through `Settings` in
`backend/tests/test_config.py`.

## Verification

Commands run against real PostgreSQL 17 + pgvector:

```bash
uv run pytest -o addopts="" -q backend/tests/test_processing_job_service.py
# 9 passed

uv run pytest -o addopts="" -q backend/tests/test_processing_job_service.py \
  backend/tests/test_database_models.py backend/tests/test_config.py \
  backend/tests/test_migration_phase2.py
# 34 passed

uv run pytest -o addopts="" -q
# 220 passed
```

`backend/tests/test_processing_job_service.py` covers policy validation/backoff,
enqueue/claim/renew/complete lifecycle, project-scoped and global
deduplication, validation, transactional enqueue with domain writes and
rollback, failure isolation from the original event transaction, concurrent
worker exclusion and distinct claims, retry/backoff/max-attempt/non-retryable
policies, error redaction/truncation, stale-lease recovery, token fencing,
auto-recovery during claim, restart persistence across fresh engines and
idempotent retries. `backend/tests/test_database_models.py` verifies table
constraints, deduplication indexes and project cascade behavior.
`backend/tests/test_migration_phase2.py` verifies migration `0003` schema
creation at head, complete rollback to Phase 1 and downward/upward round-trip
between `0002` and `0003`.

## Compatibility and limitations

- `0001_initial_schema` and `0002_phase2_memory_schema` remain unmodified.
- Existing memory/event/API/MCP/CLI contracts are unchanged; this milestone adds
  no new public HTTP, MCP or CLI surface.
- No external queue, broker or service dependency is added.
- There is no long-running background worker process, scheduler, job
  result/document storage beyond `payload`/`status`/`last_error`, dead-letter
  console or retention pruning yet. Completed/failed rows are retained for
  inspection; project deletion cascades its jobs.
- The default `now` uses the service process's UTC clock; PostgreSQL row locks
  and leases enforce concurrency safety. Single-host local MemSync deployments
  are the current target; a future multi-host deployment should revisit clock
  synchronization and database-time leases.
- Milestone 6 wires transactional extraction job enqueueing and lightweight
  deterministic processing on this foundation.
