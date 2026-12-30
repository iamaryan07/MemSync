# Phase 2 — Milestone 4 Expiration, Deletion, Retention and Purge

- **Date:** 2026-12-30
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Specification:** `prompts/phase2.md`
- **Schema:** uses the existing `0002_phase2_memory_schema` columns and audit
  table; no new migration is required for this milestone.

## Scope implemented

This milestone implements four behaviorally and auditably distinct operations:

1. **Expiration** changes lifecycle status to `expired` under a configurable
   policy based on memory category, memory type and relevance. It appends a
   version snapshot and transition audit row but never deletes the memory or
   writes deletion metadata.
2. **Supersession** (Milestone 3) changes status to `superseded`, optionally
   links a same-project replacement through a `superseded_by` relation and
   preserves the older record.
3. **User deletion** marks a memory deleted with separate
   `deleted_at`/`deleted_by`/`deletion_reason`/`purge_after` metadata, hides it
   immediately from ordinary reads, search, context and specialized retrieval,
   and preserves its versions, evidence, relations and audit history during the
   retention window.
4. **Administrative purge** permanently removes only user-deleted memories
   whose retention window has elapsed, cascades their retained child data, and
   preserves a distinct project-scoped `purge` audit record with the memory id
   set to `NULL`.

All four paths go through the centralized `lifecycle_service`. Status changes,
version snapshots, audit rows and project memory-revision increments remain
transactional. Actor/reason/metadata inputs are redacted before persistence and
never echoed in error responses.

## Expiration policy

`lifecycle_service.build_expiration_policy` builds a policy from runtime
settings. `ExpirationPolicy` is also directly constructible with custom
`category_windows`, `memory_type_windows` and an importance protection
threshold.

| Dimension | Default behavior |
|---|---|
| Category | `working` = 168 hours, `episodic` = 180 days, `semantic` disabled (`0`). A category window of `0` disables automatic expiration for that category; `None` also disables it in custom policies. |
| Memory type | `task` uses the `working` window; `bugfix` uses the `episodic` window. Custom `memory_type_windows` entries override their category window (including disabling a type with `None`). Other types inherit their category window. |
| Relevance | Age is measured from `updated_at` (falling back to `created_at`), so recently revised memories receive a fresh window. Memories whose persisted `importance` is at or above `memory_expiration_protect_importance` (default `0.8`, inclusive) are protected from automatic expiration. Set a custom threshold to `None` to disable protection. |

Eligibility and effects:

- Only non-deleted memories in `candidate`, `active` or `disputed` status are
  eligible. Terminal `superseded`/`expired` rows, user-deleted rows and records
  with a disabled window are skipped.
- `evaluate_expiration_policy(memory, ...)` returns an `ExpirationDecision`
  with eligibility, due state, effective window, age, due timestamp, protection
  flag and reason.
- `expire_due_memories(..., dry_run=True)` reports due memory ids without
  mutating rows or bumping revisions. A real run applies transitions in one
  transaction: any failure rolls back every transition and revision in the
  batch. Repeated runs are idempotent because expired rows are terminal.
- Expiration marks `status = 'expired'`, increments `version`, appends a
  `memory_versions` snapshot and writes an `expire` audit row with
  `metadata.operation = 'expiration'`, policy/category/type/importance/window
  details and `expired_at`. It leaves `deleted_at`, `deleted_by`,
  `deletion_reason` and `purge_after` null and keeps the memory row, evidence
  and relations intact.
- `expire_memory` exposes one-memory expiration through the same lifecycle
  transition primitive and optimistic-lock/revision rules.

## User deletion and retention policy

`memory_service.delete_memory` and `lifecycle_service.delete_user_memory` /
`soft_delete_memory` perform a soft delete:

- `deleted_at` records the UTC deletion timestamp.
- `deleted_by` records the redacted actor (default `user`, max 100 characters).
- `deletion_reason` records the optional redacted reason.
- `purge_after = deleted_at + retention_days`, where the retention period is
  `deleted_memory_retention_days` (default `30`) unless the delete request
  supplies a non-negative `retention_days` override. A value of `0` makes the
  memory immediately purge-eligible after deletion.
- Lifecycle status and version are intentionally unchanged; deleting is not
  modeled as expiration or supersession and does not fabricate a version
  snapshot. Existing snapshots, `memory_evidence` rows and `memory_relations`
  rows remain intact.
- A `delete` audit row is written with `from_status = to_status = <current
  status>`, the preserved version, redacted actor/reason/title and
  `metadata.operation = 'user_deletion'`, plus deletion timestamp, actor,
  reason, `purge_after` and `retention_days`. The project revision increments
  in the same transaction.
- Deletion is one-way: deleting an already-deleted or missing memory raises
  `NotFoundError` (`404`). Use administrative purge for eligible retained
  records.

**Immediate exclusion from retrieval:** ordinary `GET /memories/{id}`,
`PATCH /memories/{id}`, lifecycle transitions, public transition/version
history endpoints, search and project context all exclude rows with
`deleted_at IS NOT NULL`. Search and context default to active, non-deleted
rows; an explicit `status` filter enables specialized retrieval (for example
`status=expired` or `status=disputed`), but user-deleted rows are excluded even
when their underlying status matches. Service-level administrative calls can
opt in with `include_deleted=True`.

## Administrative inspection and purge

Retained deleted memories are available only through administrative service
calls and `/api/v1/admin/...` endpoints:

- `GET /api/v1/admin/memories/{memory_id}` returns retained metadata plus
  `purge_eligible` for any existing memory (deleted or not).
- `GET /api/v1/admin/memories/{memory_id}/versions` and
  `/transitions` return preserved history while the row still exists.
- `GET /api/v1/admin/projects/{project_id}/deleted-memories` lists retained
  deleted memories for one project; `eligible_only=true` filters to
  `purge_after <= now`; `limit` is bounded.
- `POST /api/v1/admin/memories/{memory_id}/purge` permanently purges one
  eligible memory.
- `POST /api/v1/admin/projects/{project_id}/purge` purges up to `limit`
  eligible deleted memories in that project using row locks with
  `SKIP LOCKED`, returning purged ids and the cutoff timestamp.
- `POST /api/v1/admin/projects/{project_id}/expire` runs the expiration policy
  for one project with optional `now`, `limit`, `dry_run`, `actor` and
  `reason`.
- `GET /api/v1/admin/projects/{project_id}/audit` returns chronological
  project audit history, optionally filtered by one or more `action` values.

Purge guardrails:

- Only `deleted_at IS NOT NULL` rows with `purge_after <= now` can be purged.
  Active, expired-only, superseded, disputed, candidate and not-yet-eligible
  records are rejected with `ConflictError` (`409`) without changing state or
  revision.
- Permanent deletion removes the memory row and its associated versions,
  evidence and relations through the schema's cascading foreign keys. Audit
  rows are retained because the memory FK uses `ON DELETE SET NULL`; the purge
  audit itself is stored with `memory_id = NULL`, preserving project id,
  action `purge`, prior status, memory version, redacted title, actor/reason
  and metadata (`operation = 'administrative_purge'`, deletion metadata and
  `purged_at`).
- A batch purge is transactional: failure rolls back every staged deletion,
  audit row and revision increment. Empty batches do not bump revisions.
- Purge never targets non-deleted rows, so expiration or a fresh user deletion
  cannot accidentally become a permanent purge.

## Distinct operation audit model

| Operation | Audit `action` | Status change | Version snapshot | Deletion metadata | Row after operation |
|---|---|---|---|---|---|
| Expiration | `expire` | eligible state → `expired` | Yes, next version | None | Retained historical record |
| Supersession | `supersede` | eligible state → `superseded` | Yes, next version | None | Retained historical record, optional `superseded_by` link |
| User deletion | `delete` | Unchanged | No new snapshot; prior snapshots preserved | `deleted_at`, redacted `deleted_by`, `deletion_reason`, `purge_after` | Soft-deleted, hidden from ordinary retrieval, retained until purge |
| Administrative purge | `purge` | Previous status → `NULL` in audit | No new snapshot; final version metadata retained | Recorded in purge metadata | Permanently removed; audit row remains with `memory_id = NULL` |

Audit rows use application-side insertion timestamps so events written within
one PostgreSQL transaction keep deterministic chronological order. The project
revision increments exactly once for each successful expiration, deletion or
purged memory; failed or no-op operations do not bump it.

## API compatibility and endpoints

Existing Phase 1 contracts remain intact:

- `DELETE /api/v1/memories/{memory_id}` still returns an empty `204` response
  and `404` for missing/already-deleted memories. It now performs the soft
  delete described above. Optional metadata can be supplied as a JSON body
  (`actor`, `reason`, `retention_days`) or query parameters (`actor`, `reason`);
  body fields take precedence when explicitly supplied, otherwise query values
  are used, with defaults `actor=user` and configured retention.
- `POST /api/v1/memories`, `GET/PATCH /api/v1/memories/{id}` retain their
  response shapes; deletion metadata fields remain present (null until
  deleted).
- Public lifecycle transition/version endpoints continue to work for
  non-deleted memories (including expired ones) and return `404` for
  user-deleted rows.
- `GET /api/v1/projects/{project_id}/memories/search` and
  `GET /api/v1/projects/{project_id}/context` accept an optional additive
  `status` query parameter; default behavior remains active, non-deleted
  memories.

New/updated admin endpoints require no duplicate business logic: they call the
same `lifecycle_service`/`memory_service` functions. As with the rest of
MemSync, the HTTP API has no authentication layer and binds to `127.0.0.1` by
default; administrative purge is an explicit local operator action and must
not be exposed to untrusted networks without an external authorization layer.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_WORKING_MEMORY_EXPIRATION_HOURS` | `168` | Age window for `working` category / `task` type memories; `0` disables. |
| `MEMSYNC_EPISODIC_MEMORY_EXPIRATION_DAYS` | `180` | Age window for `episodic` category / `bugfix` type memories; `0` disables. |
| `MEMSYNC_SEMANTIC_MEMORY_EXPIRATION_DAYS` | `0` | Age window for `semantic` category memories; `0` (default) disables automatic semantic expiration. |
| `MEMSYNC_MEMORY_EXPIRATION_PROTECT_IMPORTANCE` | `0.8` | Minimum `importance` (inclusive) protected from automatic expiration; must be between `0` and `1` for env/config use. |
| `MEMSYNC_DELETED_MEMORY_RETENTION_DAYS` | `30` | Default retention before user-deleted memories become purge-eligible; `0` allows immediate eligibility. |

Invalid policy windows/thresholds and invalid retention/limit values raise
`InvalidDataError` (`422` through the API). Environment parsing remains in
`app.core.config`; policy validation happens in the lifecycle service.

## Verification

Commands run against real PostgreSQL 17 + pgvector:

```bash
uv run pytest -o addopts="" -q backend/tests/test_retention_service.py backend/tests/test_retention_api.py
# 7 passed

uv run pytest -o addopts="" -q
# 209 passed
```

`backend/tests/test_retention_service.py` covers expiration policy settings,
type/category/relevance behavior, dry runs, status-only expiration and history
retention, idempotent reruns, soft-deletion metadata/redaction/version and
relation preservation, retrieval exclusion, retention eligibility, premature
purge conflicts, single and batch purge guardrails, project scoping, rollback
consistency and audit distinctions. `backend/tests/test_retention_api.py` covers
`DELETE → 204` compatibility with body/query metadata, admin inspection,
deleted listing/purge endpoints, expiration dry-run/real runs, specialized
status retrieval, project isolation, validation/conflict mappings, credential
redaction and distinct expire/supersede/delete/purge audit records.
`backend/tests/test_config.py` verifies the new policy settings and overrides.

## Limitations and follow-up milestones

- No background scheduler is added in this milestone; expiration and retention
  sweeps are invoked through the lifecycle service or admin endpoints and can
  be scheduled by later processing/workflow milestones.
- There is no restore/undelete operation; user deletion hides and schedules
  retention, and administrative purge permanently removes eligible rows.
- Deletion of a memory is represented in its row and audit history, not as a
  lifecycle status value; the five lifecycle statuses remain unchanged.
- MCP admin tools and CLI retention/purge commands remain assigned to the
  expanded interface milestones (13–14). Original five MCP tool contracts are
  unchanged and inherit soft-deletion exclusion through the service layer.
- Durable processing jobs, extraction/activation policy, retrieval/ranking,
  context assembly, conflicts, consolidation and provider integrations remain
  upcoming milestones.
