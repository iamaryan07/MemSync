# Phase 2 — Milestone 2 Schema Foundation and Backfill

- **Date:** 2026-12-30
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Specification:** `prompts/phase2.md`
- **Migration:** `0002_phase2_memory_schema` (revises immutable `0001_initial_schema`)

## Scope implemented

This milestone adds the persistent Phase 2 memory schema and conservatively
backfills existing Phase 1 data. It intentionally does not implement the
lifecycle service, extraction pipeline, retrieval/ranking engine, context
assembler, conflict handling or consolidation logic assigned to later
milestones.

### Schema changes

- **`projects`**
  - `memory_revision BIGINT NOT NULL DEFAULT 0` for transaction-safe,
    project-keyed cache invalidation in later milestones.
- **`memories`**
  - Classification/lifecycle: `category` (`working`, `semantic`, `episodic`),
    `status` (`candidate`, `active`, `superseded`, `disputed`, `expired`).
  - Quality/metadata: `confidence`, `importance`, `extraction_method`
    (`explicit`, `deterministic`, `llm`), `user_confirmed`.
  - Provenance/embedding identity: `source_session_id`,
    `embedding_provider`, `embedding_model`.
  - Concurrency/retention: optimistic lock `version`, `deleted_at`,
    `deleted_by`, `deletion_reason`, `purge_after`.
  - Search: generated stored `search_vector` using
    `to_tsvector('english', coalesce(title, '') || ' ' || coalesce(content, ''))`
    with a GIN index.
  - Indexes for project/status, project/category, project/source-agent,
    deleted timestamp, embedding provider/model space and full-text search.
  - Range/validity check constraints for category, status, extraction method,
    confidence/importance (`0..1`) and `version >= 1`.
  - Existing `embedding vector(1536)` column and HNSW index are preserved.
- **`memory_versions`**
  - Snapshot metadata: `category`, `status`, `confidence`, `importance`,
    `extraction_method`, `user_confirmed`, `source_session_id`, with matching
    validation constraints and a session foreign key. Existing snapshots and
    relationships are unchanged.
- **`memory_evidence`** (new)
  - Multiple provenance/evidence rows per memory: project, optional internal
    and external event identifiers, source session/agent, `evidence_type`,
    optional quote and JSONB metadata.
  - Unique `(memory_id, event_id, evidence_type)` with `NULLS NOT DISTINCT` so
    duplicate evidence cannot be inserted for either event-backed or
    provenance-only rows.
- **`memory_lifecycle_transitions`** (new)
  - Append-only audit fields: memory (nullable on purge), project, action,
    from/to status, actor, reason, memory version/title snapshot and JSONB
    metadata. `ON DELETE SET NULL` for the memory reference retains the audit
    record and title snapshot after administrative purge.
- **`agents`**
  - Seed `opencode` with UUID `00000000-0000-4000-8000-000000000003` using
    `ON CONFLICT (name) DO NOTHING`.

### Backfill rules

Existing Phase 1 rows were created only through explicit `save_memory` / API /
service creation, so they are migrated as follows:

- `memory_type = 'task'` → `category = 'working'`.
- `memory_type = 'bugfix'` → `category = 'episodic'`.
- All other durable Phase 1 types (decision, architecture, convention,
  reference, note, other) → `category = 'semantic'`.
- `status = 'active'`, `extraction_method = 'explicit'`, `user_confirmed = true`,
  `confidence = 1.0`, `importance = 0.5`.
- `memories.version` is set to the highest existing `memory_versions.version`
  (or `1` when no snapshot exists).
- `source_session_id` is derived from the source event's session when present.
- Each historical `memory_versions` row is classified from its own
  `memory_type`, marked active/explicit/user-confirmed, and given its source
  session from its own event or the current memory event.
- One `backfill` evidence row per memory preserves event/agent/session
  provenance and records `{migration, backfilled: true, original_memory_type}`
  in metadata.
- One `backfill` lifecycle transition per memory records the conservative
  `NULL → active` migration action, actor `migration`, version and title.

No Phase 1 columns, rows, IDs, timestamps, version snapshots or
`memory_relations` links are rewritten or removed.

### Compatibility and service updates

- Explicit memory creation remains active by default with deterministic
  `category` mapping, confidence `1.0`, importance `0.5`, extraction method
  `explicit`, `user_confirmed = true`, snapshot metadata and `source_session_id`
  propagation from source events.
- Memory updates keep snapshots synchronized with category/metadata and lock the
  row while allocating the next version.
- `MemoryRead` and `ProjectRead` expose additive JSON fields
  (`category`, `status`, confidence/importance, extraction method,
  user_confirmation, source session, embedding identity, version,
  deletion/retention metadata, project `memory_revision`). Existing Phase 1
  fields and `DELETE → 204` behavior remain intact.
- `Settings` now defines Phase 2 policy/provider/retrieval/context defaults.
  LLM and embedding providers default to `disabled`; no external service is
  required.

### Rollback

`alembic downgrade 0001_initial_schema` removes the Phase 2 tables, columns,
indexes and constraints while preserving all Phase 1 rows, version snapshots and
relations. The seeded `opencode` row is removed only when nothing references it;
if user data references it, the row is retained to avoid breaking Phase 1
foreign keys. Re-upgrading re-applies the schema and backfill cleanly.

## Verification

Commands run against real PostgreSQL 17 + pgvector:

```bash
uv run pytest -o addopts="" -q backend/tests/test_database_models.py \
  backend/tests/test_memory_service.py backend/tests/test_migration_phase2.py
# 22 passed

uv run pytest -o addopts="" -q
# 192 passed
```

The migration test (`backend/tests/test_migration_phase2.py`) creates a
dedicated `memsync_migration_test` database, applies `0001_initial_schema`,
inserts projects/sessions/events/memories/versions/relations, upgrades to head
and verifies:

- all Phase 1 tables/columns/rows/timestamps/relationships are unchanged;
- memory and per-version backfill classification, metadata and session
  provenance;
- conservative `backfill` evidence and lifecycle transition rows;
- `projects.memory_revision`, generated full-text search and maintained updates;
- OpenCode seed presence;
- downgrade restores the Phase 1 schema without losing Phase 1 data; and
- a subsequent upgrade to head succeeds again.

Existing Phase 1 API, MCP, CLI, integration, hook and acceptance tests remain
green. `backend/tests/test_config.py` verifies that Phase 2 policy defaults are
safe, LLM/embedding providers are disabled by default and environment overrides
are loaded through the documented `MEMSYNC_*` aliases.

## Follow-up milestones

This milestone deliberately stops at schema foundation and backfill. Lifecycle
transition services and optimistic locking (Milestone 3), expiration/deletion
retention and purge (Milestone 4), durable jobs (Milestone 5), extraction,
providers, retrieval, context, conflict, consolidation, expanded interfaces and
agent integrations are implemented in subsequent milestones.
