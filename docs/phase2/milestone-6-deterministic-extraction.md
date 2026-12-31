# Phase 2 — Milestone 6 Deterministic Event Grouping and Extraction

- **Date:** 2026-12-31
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Specification:** `prompts/phase2.md`
- **Migration:** `0004_phase2_extraction` (revises immutable
  `0003_phase2_processing_jobs`)
- **Service:** `backend/app/services/extraction_service.py`

## Scope implemented

Milestone 6 turns recorded universal events into deterministic activity groups
and candidate memories without an LLM, embedding provider, external broker or
background daemon. Grouping and job enqueueing happen transactionally with
event recording; after commit, a lightweight, failure-isolated inline trigger
processes at most one pending extraction job for that project. The durable
`processing_jobs` rows created by Milestone 5 remain the source of truth for
retry and later processing.

Extracted memories are `candidate` rows by default. Explicit memories created
through `save_memory`/`memory_service.create_memory` stay `active`. A
configurable evidence-based policy can auto-activate only high-confidence
deterministic extractions backed by real source events; LLM confidence alone
is never sufficient.

### `0004_phase2_extraction` schema

The migration creates four tables and leaves `0001`–`0003` unmodified:

| Table | Purpose |
|---|---|
| `event_groups` | Deterministic activity bucket keyed by `(project_id, group_key)`. Stores project/session/agent scope, `activity_type`, `event_count`, `first_event_at` and `last_event_at`, with indexes for project/session/activity/time lookup. `project_id` cascades; `session_id` is `SET NULL`; `agent_id` is `RESTRICT`. |
| `event_group_members` | Joins an event to exactly one group. `UNIQUE(group_id, event_id)` and `UNIQUE(event_id)` guarantee one group per event; `group_id`, `event_id` and `project_id` cascade on deletion. |
| `extraction_runs` | One deterministic/LLM extraction pass per group. `UNIQUE(group_id, run_key)` deduplicates passes over the same event set; stores `method` (`deterministic`/`llm`), `status` (`completed`/`failed`), covered/created/duplicate/rejected/skipped counters, start/finish timestamps and a bounded error. |
| `extraction_outcomes` | Per-candidate diagnostics (`memory_created`, `duplicate`, `rejected`) linking optional memory/event references, title, category, memory type, confidence, reason and JSONB metadata. Memory/event references are `SET NULL`; runs, groups and projects cascade. |

Check constraints enforce non-negative counters, valid extraction methods and
statuses, valid outcome types and bounded error/outcome fields.

## Grouping

`extraction_service.assign_event_to_group` buckets a newly recorded event by
project, session and activity derived from its known event type:

| Event type | Activity |
|---|---|
| `session_started`, `session_ended` | `session` |
| `task_started`, `task_completed` | `task` |
| `file_modified`, `git_change` | `change` |
| `decision_recorded` | `decision` |
| `error_encountered`, `error_resolved` | `bugfix` |
| anything else | `other` |

Within a bucket, an event joins the most recent existing group whose timestamp
gap stays inside `MEMSYNC_EXTRACTION_GROUP_WINDOW_MINUTES` (default `120`):
`last_event_at >= event_timestamp - window` and
`first_event_at <= event_timestamp + window`. Joining updates `event_count`,
`first_event_at` and `last_event_at`. Otherwise a new group is created with a
deterministic key derived from `sha256(project_id | session_id | activity |
anchor_timestamp | event_uuid)` truncated to 40 hex characters. Rows are locked
with `FOR UPDATE` and new groups use `ON CONFLICT DO NOTHING` on
`(project_id, group_key)`, so concurrent recorders append safely.
`event_group_members` makes membership idempotent per event.

The grouping window accepts `0`–`44640` minutes (31 days). Invalid policy
values raise `InvalidDataError`; grouping, activity mapping and key derivation
are pure/deterministic and require no provider configuration.

## Deterministic extraction and classification

`extraction_service.process_group` locks the group row, loads its events in
timestamp order and verifies every member event belongs to the group's project.
Membership rows pointing at another project's event are rejected as
`"event belongs to another project"` and never extracted.

Deterministic rules map events to memories without any LLM:

| Source event | Extraction | Classification | Confidence | Importance |
|---|---|---|---|---|
| `decision_recorded` with `decision` or `summary` text | Durable decision memory | `memory_type=decision`, `category=semantic` | `0.90` | `0.70` |
| `error_resolved` with `error`/`summary` text (or paired with an earlier `error_encountered` in the same group) | Bugfix memory `Fixed: …` plus optional `resolution`/`detail`; both events become evidence when paired | `memory_type=bugfix`, `category=episodic` | `0.85` paired, `0.60` unpaired | `0.60` |
| `task_completed` with `task` or `summary` text | Temporary completed-task memory | `memory_type=task`, `category=working` | `0.70` | `0.50` |

Session lifecycle, task start, file/git changes, unresolved errors and other
event types are skipped as not durable knowledge and counted in
`skipped_count`. Extractable event types whose required text is empty or
whitespace are rejected with reason `missing_evidence` and produce a `rejected`
outcome with no memory.

Every created candidate is persisted through
`lifecycle_service.initialize_memory`, which owns version-1 snapshots,
lifecycle transition audit rows, redaction and the transactional project
`memory_revision` increment. Created memories carry:

- `extraction_method=deterministic`, `user_confirmed=false` (inferred, not
  explicitly confirmed),
- source agent/event/session provenance taken from the primary source event,
- `memory_evidence` rows of type `source_event` with the internal and external
  event ids, session/agent, a redacted bounded quote (≤2000 characters) and
  redacted metadata,
- a redacted title/content; secrets are redacted both at event ingestion and
  again before extraction persistence, evidence and outcome writes.

### Quality checks

- **Usefulness:** only durable decision, resolved-error and completed-task
  outcomes are extracted; noise/lifecycle/file events are skipped.
- **Evidence:** extracted candidates require non-empty source text; at least
  one real event backs every candidate. Missing text is rejected and never
  fabricated.
- **Project identity:** events and membership are checked against the group's
  project; mismatched events are rejected without leaking content.
- **Duplication:** normalized content (lowercase, whitespace collapsed) is
  compared against non-deleted project memories and memories created earlier in
  the same run. Duplicates produce a `duplicate` outcome and no memory.
- **Temporality:** working tasks, durable semantic decisions and episodic
  bugfixes receive deterministic categories for later expiration/consolidation
  rules.
- **Provenance:** deterministic method, `user_confirmed=false`, source event and
  multi-event evidence distinguish inferred candidates from explicit user
  saves.

### Activation policy

`ActivationPolicy` reads `MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC` (default
`false`) and `MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE` (default `0.9`).
`should_auto_activate` returns true only when:

1. the policy is enabled,
2. the method is `deterministic` (LLM output never activates),
3. at least one real evidence event backs the candidate, and
4. the deterministic confidence is in `[0, 1]` and at least the configured
   minimum.

Auto-activated memories are created directly as `active` with
`user_confirmed=false`, `extraction_method=deterministic` and lifecycle metadata
`auto_activated=true`; otherwise extracted memories are `candidate`. Explicit
`save_memory`/`create_memory` behavior is unchanged and remains `active`.

## Idempotency, jobs and failure isolation

Each pass computes `run_key = sha256(sorted event UUIDs | method)[:40]` and
records an `extraction_runs` row with per-candidate `extraction_outcomes`.
Reprocessing an unchanged group returns the existing run with
`idempotent=true` and performs no new memory/evidence writes. When new events
join a group, the event set changes, a new run is created, and the full group
is reconsidered while duplication checks prevent duplicate memories. A failed
run row (if present) is retried in place after clearing its diagnostic
outcomes.

Event recording integrates as follows:

1. The event row is inserted idempotently (`ON CONFLICT DO NOTHING`). A duplicate
   `event_id` in the same project returns the original event with
   `created=false` and creates no group, job or extraction work.
2. In a savepoint, the event is assigned to a group and an `extract_events`
   job is enqueued transactionally with payload
   `{group_id, event_id, activity_type}` and deduplication key
   `group:{group_id}:{event_count}`.
3. Grouping or enqueue errors roll back only that savepoint and are logged; the
   event itself is still committed.
4. After commit, `run_inline_extraction` calls `process_pending_jobs` with
   `limit=1` for the project using worker id `inline-extractor`. Every error,
   including database errors, is caught, logged (redacted) and swallowed after
   rollback; event recording succeeds regardless.

`process_pending_jobs(session, worker_id, project_id=None, limit=3, ...)`
claims `extract_events` jobs through the Milestone 5
`claim_next_job`/`complete_job`/`fail_job` primitives. Extraction writes and
job completion commit atomically; a processing exception rolls back the
savepoint/transaction and records a retryable failure with redacted error and
exponential backoff via `fail_job`. Invalid payloads (missing/non-UUID
`group_id`) and missing groups fail non-retryably. Limits are bounded to
`1`–`100`. Failure of extraction never affects the already-recorded event or
its durable job trigger.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_EXTRACTION_GROUP_WINDOW_MINUTES` | `120` | Maximum timestamp gap for events to share an activity group (`0`–`44640`). |
| `MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC` | `false` | Enable evidence-based deterministic auto-activation. |
| `MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE` | `0.9` | Minimum deterministic confidence when auto-activation is enabled (`0`–`1`). |

All three settings are optional; deterministic grouping and extraction work
with no LLM or embedding provider configured.

## Verification

Commands run against real PostgreSQL 17 + pgvector:

```bash
uv run pytest -o addopts="" -q backend/tests/test_extraction_service.py
# 14 passed

uv run pytest -o addopts="" -q
# 236 passed
```

`backend/tests/test_extraction_service.py` covers grouping by
project/session/activity/window, policy validation and activity mapping,
working/semantic/episodic classification, deterministic extraction without a
provider, idempotent reprocessing and duplicate suppression, candidate vs
explicit-active behavior and evidence-based auto-activation (including the LLM
guard), missing/incomplete evidence and project-mismatch rejection, redaction
before persistence, transactional extraction enqueue/duplicate events,
event-recording survival across grouping/enqueue/trigger/processing failures,
and worker failure handling for invalid payloads and missing groups.

`backend/tests/test_database_models.py` verifies the new tables' uniqueness
constraints, check constraints and cascade behavior.
`backend/tests/test_migration_phase2.py` verifies `0004` schema creation at
head, complete rollback and the `0003`↔`0004` round-trip. CLI/acceptance
expectations report schema head `0004_phase2_extraction`.

## Compatibility and limitations

- Immutable migrations `0001_initial_schema`, `0002_phase2_memory_schema` and
  `0003_phase2_processing_jobs` remain unmodified.
- Existing memory, event, API, MCP (exactly five tools), CLI and agent
  integration contracts are preserved; this milestone adds no HTTP/MCP/CLI
  surface for groups/runs.
- No LLM or embedding provider is called; extraction is deterministic and
  provider-independent.
- The inline trigger processes at most one pending extraction job per recorded
  event and runs after commit; there is still no long-running background worker
  daemon or scheduler. `process_pending_jobs` and the Milestone 5 job primitives
  are available for explicit/batch processing and future worker milestones.
- Duplicate suppression is exact after lowercase/whitespace normalization, not
  near-duplicate or semantic deduplication; conflict detection and consolidation
  are later milestones.
- Only decision, resolved-error and completed-task events produce memory
  candidates; session/file/git/start/unresolved-error events remain groupable
  activity without memory creation.
