# Phase 2 — Milestone 1 Baseline Audit

- **Date:** 2026-12-29
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Baseline commit:** `72580d7`
- **Specification:** `prompts/phase2.md`

## Baseline test gate

The Phase 1 test suite was run against the real PostgreSQL 17 + pgvector test
database using:

```bash
uv run pytest -o addopts="" -q
```

Result:

```text
187 passed in 158.80s (0:02:38)
```

PostgreSQL was running and healthy as the Docker Compose service
`memsync-postgres` (`pgvector/pgvector:pg17`) on `127.0.0.1:5432`.

One unrelated workspace-only line-ending difference was observed in
`backend/tests/test_event_service.py` (CRLF vs repository LF). It was left
untouched and excluded from the milestone commit.

## Phase 1 implementation status

Phase 1 is complete against `prompts/phase1.md` and the README:

- PostgreSQL 17 + pgvector with the seven Phase 1 tables, managed by the
  `0001_initial_schema` Alembic revision
- Projects, agents, sessions, events, memories, memory versions and memory
  relations
- Universal event ingestion with validation, redaction and race-safe
  idempotency
- Explicit memory CRUD, version snapshots, provenance, literal search and
  bounded project context
- FastAPI HTTP API, stdio MCP server with five tools and Typer CLI
- Claude Code and Codex MCP configuration and lifecycle hook integrations
- Real-PostgreSQL unit, integration, protocol and acceptance tests

No incomplete Phase 1 functionality was identified. Current limitations
(extraction, classification, lifecycle, hybrid retrieval, conflict handling,
consolidation, OpenCode integration and instruction templates) are Phase 2
scope.

## Existing contracts that must be preserved

- **Database:** existing Phase 1 tables, columns, relationships and
  `0001_initial_schema`; all new schema work must use new Alembic revisions.
- **Memory API:** existing create, get, update, delete, search and project
  context routes and response shapes, including `DELETE` returning HTTP `204`.
- **MCP:** the five existing tools and their input/output contracts:
  `get_project_context`, `search_memory`, `save_memory`, `record_event` and
  `get_recent_activity`.
- **CLI:** existing commands `init`, `db setup`, `db status`, `connect claude`,
  `connect codex`, `project init`, `project list`, `status`, `doctor` and
  `version`.
- **Reliability and privacy:** project isolation, provenance, redaction before
  persistence, event idempotency, non-blocking hook behavior and
  credential-free errors.
- **Integrations:** verified Claude Code and Codex configuration formats and
  supported hook behavior.

## Phase 2 gaps and required schema work

The detailed implementation sequence is in `prompts/phase2.md`, Milestones 1–17.
Required work includes:

- Memory categories and lifecycle statuses, confidence/importance, extraction
  method, explicit/user-confirmed vs inferred metadata and source session
- Multi-event evidence, lifecycle transition history and embedding provider/model
  metadata
- Optimistic lock version, deletion/retention/purge metadata and project memory
  revision
- PostgreSQL full-text search vector/index
- Event groups, extraction runs/outcomes, conflict records and durable
  processing job/outbox state
- Backfill of existing memories while preserving historical provenance

## Milestone sequence confirmed

1. Baseline audit and test gate
2. Phase 2 schema foundation and backfill
3. Lifecycle service, versioning and optimistic locking
4. Expiration, deletion, retention and purge
5. Durable processing job/outbox foundation
6. Deterministic event grouping and extraction
7. Optional provider interfaces and LLM extraction
8. Deduplication, conflict detection and resolution
9. Memory consolidation
10. Hybrid retrieval and embedding compatibility
11. Retrieval caching and performance
12. Layered context assembly and hard token budgets
13. FastAPI and MCP extensions
14. CLI administration and diagnostics
15. Instruction templates and OpenCode integration
16. Claude Code and Codex hook enhancements
17. End-to-end verification, migration matrix and documentation

## Milestone 1 decision

The baseline is green. No feature code, schema changes or migrations were made in
Milestone 1. The project is cleared to proceed to Milestone 2.
