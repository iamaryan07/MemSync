# Phase 2 — Milestone 3 Lifecycle Service, Versioning and Optimistic Locking

- **Date:** 2026-12-30
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Specification:** `prompts/phase2.md`
- **Schema:** uses the existing `0002_phase2_memory_schema` tables/columns; no
  new migration is required for this milestone.

## Scope implemented

This milestone adds a centralized lifecycle service that owns valid status
transitions, immutable version snapshots, transition-history audit records,
project memory-revision increments and optimistic-lock conflict handling. Memory
creation, updates, transitions and deletion now delegate these concerns to the
service. Existing Phase 1 memory CRUD/search/context behavior and
`DELETE → 204` remain compatible.

Automatic extraction (including candidate creation policy), expiration/deletion
retention and purge policies, retrieval/ranking, context assembly, conflict
workflows, consolidation, durable jobs and provider integrations remain assigned
to later milestones.

### State machine

`backend/app/services/lifecycle_service.py` defines and enforces:

| From | Valid targets |
|---|---|
| `candidate` | `active`, `disputed`, `expired`, `superseded` |
| `active` | `disputed`, `expired`, `superseded` |
| `disputed` | `active`, `expired`, `superseded` |
| `superseded` | none (terminal historical state) |
| `expired` | none (terminal historical state) |

Self-transitions, transitions to `candidate`, and transitions out of terminal
states raise `ConflictError` and map to HTTP `409`. Unknown statuses raise
`InvalidDataError` and map to HTTP `422`.

### Centralized lifecycle service

All writes that change lifecycle status, append permission/audit history or bump
the project revision go through `lifecycle_service`:

- **`initialize_memory`** persists a new memory at its initial status (`active`
  for explicit saves, or `candidate` for future extracted candidates), redacts
  title/content, writes the version 1 snapshot, writes the `create` transition
  with actor/reason/redacted metadata, and increments the project revision in
  the same transaction.
- **`apply_transition`** is the transaction-neutral transition primitive. It
  locks the memory row with `SELECT ... FOR UPDATE`, validates any optional
  `expected_version`, validates the state-machine transition, redacts actor,
  reason, title and JSON metadata before persistence, appends the next version
  snapshot, inserts a lifecycle transition audit row, optionally links a
  same-project replacement memory through a `superseded_by` relation, and
  increments the project revision. Callers own commit/rollback.
- **`transition_memory`** wraps the transition logic in a transaction and rolls
  back on any failure. **`transition_memory_record`** does the same and returns
  the updated memory together with its persisted transition audit row for the
  HTTP transition response.
- **`record_memory_update`** appends an immutable snapshot after an effective
  field update, re-redacts title/content as defense in depth, and increments the
  project revision.
- **`increment_project_revision`** performs an atomic
  `UPDATE projects SET memory_revision = memory_revision + 1 RETURNING ...`, so
  concurrent writers serialize and a rolled-back transaction cannot leave the
  revision incremented.
- **`lock_memory`** / **`normalize_expected_version`** / **`validate_transition`**
  expose the shared row-locking and validation primitives.
- **`list_versions`**, **`list_transitions`** and
  **`get_transition_for_version`** expose version history and transition
  provenance. Missing memories map to `404`.

`memory_service.create_memory`, `update_memory`, `delete_memory` and
`search_memory`/`get_project_context` keep their Phase 1 contracts. Memory
creation, effective updates, transitions and deletion increment
`projects.memory_revision`; no-op updates and failed operations do not.

### Version history and provenance

- Every memory creation, effective update and lifecycle transition appends an
  immutable `memory_versions` snapshot.
- Snapshots retain title, content, memory type, category, status, confidence,
  importance, extraction method, user-confirmation flag, source agent, source
  event and source session provenance.
- Every status transition appends a `memory_lifecycle_transitions` row with
  `action`, `from_status`, `to_status`, `actor`, `reason`, `memory_version`,
  redacted `memory_title` and redacted JSON metadata. The initial creation
  records a `create` transition (`NULL → initial status`).
- Superseding a memory with `replacement_memory_id` creates a
  `superseded_by` relation to a replacement in the same project and records the
  replacement id in transition metadata. Self-replacement, cross-project
  replacement and missing replacement targets are rejected.
- Transition reasons, actors, metadata values and memory text are redacted
  before persistence so obvious secrets never reach version snapshots or audit
  records.

### Optimistic locking and conflict responses

- `MemoryUpdate` and the `update_memory` service accept optional
  `expected_version` (`MemoryUpdate.expected_version` / keyword argument).
  Updates lock the row, compare the stored version, and reject stale versions
  with `ConflictError` before mutating anything.
- Lifecycle transitions accept optional `expected_version` as well.
- A stale update or transition maps to HTTP `409` with a readable
  version-conflict message and no echoed request payload/secrets.
- Concurrent updates without an explicit version remain serialized by the row
  lock and produce sequential versions; concurrent updates with the same
  expected version let exactly one writer win and return `409` to the other.
- Failed transitions, conflict rollbacks and simulated failures after mutation
  roll back the memory fields, snapshot, transition row and project revision
  together.

### Additive HTTP endpoints

- `PATCH /api/v1/memories/{memory_id}` now accepts optional
  `expected_version`; stale values return `409`.
- `POST /api/v1/memories/{memory_id}/transitions` accepts `to_status`,
  optional `expected_version`, `actor`, `reason`, `metadata` and
  `replacement_memory_id`. It returns `201` with
  `{memory, transition}` after applying the transition transactionally.
- `GET /api/v1/memories/{memory_id}/transitions` returns transition history in
  chronological order.
- `GET /api/v1/memories/{memory_id}/versions` returns immutable version
  snapshots with provenance.
- Existing memory endpoints, MCP tools (still exactly five) and CLI behavior are
  unchanged.

### Compatibility notes

- No existing migration was modified and no new migration is needed.
- At this checkpoint, existing Phase 1 `DELETE` still physically removed the
  memory and cascaded its versions/relations while preserving the append-only
  transition audit row via `ON DELETE SET NULL`. Milestone 4 supersedes that
  behavior with soft user deletion (separate deletion/retention metadata and
  preserved versions/relations) and explicit administrative purge. The HTTP
  `DELETE → 204` contract remains unchanged.
- Existing search/context behavior remains deterministic and unchanged in this
  milestone; status-based retrieval filtering is implemented with the retrieval
  milestones.

## Verification

Commands run against real PostgreSQL 17 + pgvector:

```bash
uv run pytest -o addopts="" -q backend/tests/test_lifecycle_service.py
# 8 passed

uv run pytest -o addopts="" -q backend/tests/test_lifecycle_api.py
# 2 passed

uv run pytest -o addopts="" -q
# 202 passed (96.57s)
```

`backend/tests/test_lifecycle_service.py` covers the transition matrix, invalid
transitions and arguments, terminal states, version/transition provenance,
redaction, optimistic locking/stale conflicts, rollback consistency, concurrent
stale updates (one winner, no lost version), concurrent transitions with
consistent project revisions, and preservation of existing memory CRUD
behavior. `backend/tests/test_lifecycle_api.py` covers HTTP lifecycle endpoints,
version/transition history, `409` conflict responses, redaction and error
mapping.

## Follow-up milestones

Milestone 4 implements expiration, user deletion, retention and administrative
purge. Later milestones add durable extraction jobs, deterministic/LLM
extraction, confidence/activation policy, retrieval/ranking, layered context,
conflict detection, consolidation, expanded interfaces and agent integrations.
