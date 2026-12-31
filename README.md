# MemSync

**One memory. Every AI coding agent.**

MemSync is a local-first, agent-independent memory layer for AI coding
assistants such as Claude Code and OpenAI Codex. Project knowledge is stored in
a local PostgreSQL 17 database (with pgvector for optional semantic
search) and shared through a FastAPI service, a standalone MCP server and a
CLI. Knowledge saved while using one assistant can be retrieved by another
without repeating project context.

Phase 1 focuses on reliable capture, storage and retrieval. Memory extraction
and search are deterministic and explicit; no LLM calls, external APIs,
telemetry or frontend are required.

## What Phase 1 includes

- **PostgreSQL 17 + pgvector** via Docker Compose, exposed on `127.0.0.1` only
  with a persistent Docker volume. Schema managed by Alembic (Phase 1 baseline
  plus Phase 2 migrations `0002_phase2_memory_schema`,
  `0003_phase2_processing_jobs`, `0004_phase2_extraction`,
  `0005_phase2_conflicts` and `0006_phase2_retrieval_indexes`).
- **Universal event system** with validation, normalization, project/session
  association, race-safe duplicate prevention (`event_id` unique) and secret
  redaction before persistence.
- **Deterministic memory management**: create, get, update, delete, search and
  bounded project context, with provenance and version history.
- **FastAPI REST API** (optional for basic usage) with consistent error mapping
  and credential-free error responses.
- **MCP server** over stdio with five stable core tools
  (`get_project_context`, `search_memory`, `save_memory`, `record_event`,
  `get_recent_activity`) plus the additive Phase 2 tools listed under
  [MCP server](#mcp-server).
- **Typer CLI** for initialization, database setup/status, project registration,
  agent connection/verification, status and diagnostics.
- **Claude Code and Codex integrations**: verified user-scope MCP server
  configuration plus real lifecycle hook wiring, with agent-specific details
  isolated in adapters and integration modules.
- **Automated tests** covering services, API, MCP protocol (including a real
  stdio subprocess), CLI, both adapters/hook runners, integration config
  writers, the Phase 1 acceptance workflows (Tests 1–7) and Phase 2 migration
  upgrade/backfill/rollback against a populated database.

### Phase 2 progress

Milestone 2 (Phase 2 schema foundation and backfill) is implemented in
`0002_phase2_memory_schema`. It adds memory categories, lifecycle statuses,
confidence/importance, extraction method and user-confirmation metadata,
source-session provenance, embedding provider/model identity, optimistic-lock
versioning, deletion/retention metadata, project memory revision, full-text
search indexing, multi-source evidence, lifecycle transition history and the
seeded `opencode` agent. Existing Phase 1 rows and relationships are preserved
and backfilled conservatively.

Milestone 3 adds the centralized lifecycle service
(`backend/app/services/lifecycle_service.py`). It owns the
`candidate`/`active`/`superseded`/`disputed`/`expired` transition matrix,
immutable version snapshots, transition-history provenance, redaction before
persistence, atomic project memory-revision increments and optimistic locking.
Memory updates and lifecycle transitions accept optional `expected_version`
values; stale writes return `409`. New additive endpoints expose transition and
version history plus transactional lifecycle transitions. Existing Phase 1
memory CRUD, MCP and CLI contracts remain compatible. See
`docs/phase2/milestone-3-lifecycle-versioning.md`.

Milestone 4 builds expiration, deletion, retention and administrative purge on
the lifecycle service. Expiration policies use memory category, memory type and
importance/relevance to mark `candidate`/`active`/`disputed` memories `expired`
without deleting records. User deletion is a soft delete with separate
`deleted_at`, redacted `deleted_by`/`deletion_reason` and `purge_after`
metadata, immediate exclusion from ordinary reads, search, context and
specialized status retrieval, and preserved versions, evidence, relations and
audit history. Administrative endpoints inspect retained records and purge only
user-deleted, retention-eligible rows; purge records a distinct audit event
with preserved title/version after the memory row is permanently removed.
`DELETE /memories/{id}` remains an empty `204` response. See
`docs/phase2/milestone-4-expiration-deletion-retention.md`.

Milestone 5 adds the PostgreSQL-backed durable processing job/outbox
foundation in migration `0003_phase2_processing_jobs` and
`backend/app/services/processing_job_service.py`. `processing_jobs` tracks
`pending`/`processing`/`completed`/`failed` state, attempts, retry count,
redacted bounded errors, next retry time, processing timestamps, worker
ownership, lease expiry and a fencing lease token. Enqueueing supports
project-scoped deduplication and can participate atomically in caller
transactions (`commit=False`), while claiming uses `FOR UPDATE SKIP LOCKED`,
bounded retries with exponential backoff, token-checked completion/failure and
stale-lease recovery. No external queue is required. See
`docs/phase2/milestone-5-durable-processing.md`.

Milestone 6 adds deterministic event grouping and extraction in migration
`0004_phase2_extraction` and
`backend/app/services/extraction_service.py`. Recorded events are bucketed by
project/session/activity within a configurable time window, linked through
`event_group_members`, and processed into candidate memories using no LLM:
decisions become semantic, resolved errors become episodic bugfixes and
completed tasks become working memories, backed by `memory_evidence` rows.
Grouping and durable `extract_events` job enqueueing happen transactionally
with event recording; after commit a failure-isolated inline trigger processes
at most one pending job. Extraction is idempotent per group/event set via
`extraction_runs`/`extraction_outcomes`, rejects missing evidence and
project-mismatched membership, suppresses duplicates and redacts before
persistence. Extracted candidates stay `candidate` by default while explicit
saves remain `active`; optional evidence-based deterministic auto-activation
(`MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC`, `MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE`)
never activates on LLM confidence alone. See
`docs/phase2/milestone-6-deterministic-extraction.md`.

Milestone 7 adds optional provider interfaces and validated LLM extraction in
`backend/app/providers/` and `backend/app/schemas/llm_extraction.py`, without a
new migration. Providers remain disabled by default and core MemSync works
without Ollama or any external service. The provider-independent async
interface includes `OllamaLLMProvider` (`POST /api/chat` with JSON-schema
`format`), an optional `OpenAICompatibleLLMProvider` (`POST
/chat/completions` with strict `json_schema`) and a deterministic in-process
test provider. LLM output is untrusted until parsed by strict Pydantic schemas
(extra fields/lifecycle fields forbidden, bounded content/confidence/
importance/evidence/relationships) and verified against the group's project,
real source events with matching quotes, same-project non-deleted relationship
targets and duplicate checks. Accepted LLM memories are always `candidate`,
`user_confirmed=false`, `extraction_method=llm`; confidence can never trigger
activation. Expensive LLM extraction is routed through a separate durable
`llm_extract_events` job that the synchronous post-commit hook never claims
(`process_pending_llm_jobs` is the explicit worker entry point); provider
unavailability or invalid output falls back gracefully to deterministic
processing without affecting event recording. Prompt/output/error data is
redacted and provider credentials are never persisted or logged. See
`docs/phase2/milestone-7-optional-llm-extraction.md`.

Milestone 8 adds duplicate detection, conflict records and conflict resolution
in migration `0005_phase2_conflicts`, `deduplication_service`,
`conflict_service` and `conflict_llm_service`:

- **Duplicates** are found by normalized exact match, lexical similarity,
  stemmed PostgreSQL full-text overlap and, only within the same embedding
  provider/model, vector distance. Detection is read-only.
- **Contradictions** are flagged deterministically when two same-category,
  non-episodic memories differ only by a negation, a numeric value or a
  mutually exclusive term. Other pairs can be recorded manually.
- **Evidence decides**: a newer active memory that is user-confirmed (or
  corroborated by two or more events) supersedes a weaker older one. Otherwise
  each side that is not strictly stronger is marked `disputed`, so an
  unverified claim never hides verified knowledge.
- **Resolution** (`supersede_older`, `supersede_newer`, `keep_both`,
  `dismiss`) checks optional expected versions and never rewrites content.
- Optional LLM analysis is validated against both memories and is advisory
  only.

Extraction checks new candidates, and explicit saves and updates check the
written memory, after committing. Two contradicting explicit saves are therefore
both marked `disputed` and leave default search and context. Deleting, expiring,
superseding or activating one side dismisses the conflict and restores the
other. Conflicts are resolved over HTTP or MCP (Milestone 13). See
`docs/phase2/milestone-8-deduplication-conflicts.md`.

Milestone 9 adds non-destructive memory consolidation in
`consolidation_service`, without a migration. Only provably identical
statements (or a few fixed rephrasings) with compatible type, title context and
time period are merged, never merely similar ones. A new memory receives the
union of the evidence and `consolidated_from` links; the originals are kept as
`superseded`. Expected versions and row locks protect concurrent merges, and
the project memory revision is bumped in the same transaction. It runs only
when called (over HTTP or MCP since Milestone 13). See
`docs/phase2/milestone-9-consolidation.md`.

Milestone 10 replaces literal-only search with hybrid retrieval, without a
migration: structured filters, PostgreSQL full-text search and, when an
embedding provider is configured, pgvector similarity within the same
provider/model only, combined by configurable ranking with deduplication and
bounded pagination. Embeddings are disabled by default; Ollama is the first
supported provider and the model must produce exactly 1536 dimensions. See
`docs/phase2/milestone-10-hybrid-retrieval.md`.

Milestone 11 caches retrieval rankings in each process, keyed by the project's
memory revision plus the query, filters and ranking configuration. Every
memory-affecting write increments that revision in its own transaction, so
committed changes from any process are visible on the next search and rolled
back writes change nothing. Only ids and scores are cached; rows are re-read
from PostgreSQL. Migration `0006_phase2_retrieval_indexes` adds two indexes for
ordered reads (run `memsync db setup` to apply it). See
`docs/phase2/milestone-11-retrieval-caching.md`.

Milestone 12 adds layered context assembly
(`backend/app/services/context_service.py`): project overview, long-term
knowledge, current working context and history, within a hard token budget,
with provenance for every line. Claude Code and Codex session-start hooks
inject it. `get_project_context` keeps its response shape and now selects
memories through the retrieval engine. No schema change. See
`docs/phase2/milestone-12-context-assembly.md`.

Milestone 13 exposes assembled context, hybrid search, memory provenance,
processing state, conflicts, consolidation and retention state through both
HTTP and MCP, using the same services. The five original MCP tools are
unchanged. No schema change. See
`docs/phase2/milestone-13-api-mcp-extensions.md`.

Milestone 14 adds CLI administration (`memsync memory | jobs | conflicts |
consolidate | context`) over the same services, plus provider, policy, job and
schema diagnostics. No schema change. See
`docs/phase2/milestone-14-cli-administration.md`.

Milestone 15 adds instruction templates for Claude Code, Codex and OpenCode
and a safe OpenCode project setup. No schema change. See
`docs/phase2/milestone-15-instructions-opencode.md`.

Milestone 16 bounds Claude Code and Codex hooks by their installed timeouts and
drains queued deterministic extraction at `Stop` and `SessionEnd`. No schema
change and no reconnect needed. See `docs/phase2/milestone-16-hook-lifecycle.md`.

End-to-end verification remains the final Phase 2 milestone.

## Stack

- Python 3.11+, FastAPI, SQLAlchemy 2 (async), Alembic, Pydantic
- PostgreSQL 17 with pgvector (Docker Compose)
- Official Python MCP SDK (stdio transport)
- Typer CLI
- Pytest
- Git CLI for repository root resolution

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (recommended workspace manager)
- Docker and Docker Compose
- Git
- Optional: Claude Code and/or Codex CLI to use the agent integrations

### Windows / WSL note

The generated Claude Code and Codex configuration points at the absolute path
of the Python environment that ran `memsync connect` (for example
`/home/you/MemSync/.venv/bin/memsync-mcp`). When MemSync is installed inside
WSL, start Claude Code and Codex **inside the same WSL environment** so they
can launch those commands. `memsync connect` prints a reminder when it detects
WSL from Linux; it does not translate paths between WSL and Windows.

## Quick start

```bash
git clone https://github.com/iamaryan07/MemSync.git
cd MemSync

# 1. Install the workspace (backend, CLI, tests).
uv sync

# 2. Initialize local configuration. This creates a private .env with a random
#    local database password and ~/.memsync/config.json (non-secret settings).
uv run memsync init

# 3. Start PostgreSQL 17 + pgvector and apply migrations.
docker compose up -d
uv run memsync db setup
uv run memsync db status

# 4. Register a project (use --path for another repository).
uv run memsync project init --path /path/to/your/project

# 5. Connect and verify agent integrations.
uv run memsync connect claude
uv run memsync connect codex

# 6. Inspect overall health.
uv run memsync status
uv run memsync doctor
```

`uv run` must be executed from the MemSync repository root. If you prefer plain
`memsync ...` commands, activate the virtual environment or put
`MemSync/.venv/bin` on your `PATH`.

If you prefer to create `.env` manually, copy `.env.example` and set
`POSTGRES_PASSWORD` to a strong local value before running `docker compose up
-d`. If an existing PostgreSQL volume was initialized with different
credentials, either update `.env` to match the volume or reset the local
development volume with `docker compose down -v` (this deletes local MemSync
data).

## CLI reference

| Command | Purpose |
|---|---|
| `memsync init` | Create `.env` and `~/.memsync/config.json` if missing, then report database readiness and next steps. Never overwrites an existing `.env`. |
| `memsync db setup` | Apply Alembic migrations (`upgrade head`) and report the resulting schema revision. |
| `memsync db status` | Show database connectivity and schema status (exit `1` when not ready). |
| `memsync project init [--path PATH] [--name NAME] [--description TEXT]` | Register a repository root (resolved to its Git top-level directory when inside a Git repository) and print its project UUID. |
| `memsync project list` | List registered projects with IDs and root paths. |
| `memsync connect claude` | Write and verify the Claude Code user-scope MCP server entry and hook entries. |
| `memsync connect codex` | Write and verify the Codex user-scope MCP server entry and hook entries, and print the Codex `/hooks` trust reminder. |
| `memsync connect opencode [--path DIR]` | Add MemSync to a registered project's `opencode.json` and `AGENTS.md`, and verify the server. |
| `memsync instructions install AGENT` / `show AGENT` / `status` | Install, print or inspect the agent instructions (`claude`, `codex`, `opencode`). |
| `memsync status` | Show local config, database/schema, project counts, current-directory project, and Claude/Codex integration summaries. |
| `memsync jobs process` | Process queued extraction jobs, including optional LLM extraction (`--limit`, default 20; `--project` to restrict). |
| `memsync jobs status` | Job totals and recent jobs of a project (`--status`, `--limit`). |
| `memsync memory stats` / `list` / `show ID` | Totals; all memories filtered by `--status`, `--category`, `--type`; one memory with provenance and history. |
| `memsync memory delete ID` / `deleted` / `expire` / `purge [ID]` | Soft delete, retention status, expiration policy (`--dry-run`) and irreversible purge of eligible deletions. |
| `memsync conflicts list` / `show ID` / `detect` / `resolve ID ACTION` | Inspect disputed memories and resolve conflicts (`supersede_older`, `supersede_newer`, `keep_both`, `dismiss`). |
| `memsync consolidate candidates` / `merge ID ID...` / `run` | Inspect and merge compatible memories; originals are preserved. |
| `memsync context show` | Print the assembled context (`--query`, `--token-budget`, `--max-chars`, `--sources`). |
| `memsync doctor` | Run diagnostics for config, environment file, database connection/schema, MCP stdio handshake + required tools, agent MCP configs and agent hook commands. |
| `memsync version` | Print the CLI version. |

Project administration commands use the current directory's registered project
unless `--project ID` is given (`jobs process` covers all projects by default).
`memory delete` and `memory purge` ask for confirmation; `--yes` skips it.

Connection commands never claim success unless verification actually succeeds:
`connect` writes the configuration atomically (mode `0600`), starts the
configured MCP server over stdio and checks the handshake and that every required tool is
exposed (extra tools are allowed), and runs each hook command with `--self-test`. Unrelated existing
configuration is preserved, existing MemSync entries are replaced
idempotently, and the previous file contents are restored if verification
fails. Failures print clear, credential-free messages without tracebacks.

## Configuration

Settings are loaded with this precedence (highest first):

1. Process environment variables.
2. `.env` in the current working directory.
3. `.env` at the MemSync repository root.
4. Non-secret defaults (local API host/port, log level, config directory).

Set `MEMSYNC_ENV_FILE` to load a single explicit `.env` file instead of the
cwd/repository lookup. Database credentials belong only in environment
variables or `.env`; nothing secret is written to `~/.memsync/config.json` or
logged.

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_DATABASE_URL` | — | Explicit async PostgreSQL URL, e.g. `postgresql+asyncpg://user:pass@127.0.0.1:5432/memsync`. Takes precedence over `POSTGRES_*`. |
| `POSTGRES_USER` | — (required without URL) | PostgreSQL user used by Docker Compose and MemSync. |
| `POSTGRES_PASSWORD` | — (required without URL) | PostgreSQL password. Never hardcode or commit it. |
| `POSTGRES_DB` | — (required without URL) | PostgreSQL database name. |
| `POSTGRES_HOST` | `127.0.0.1` | PostgreSQL host. |
| `POSTGRES_PORT` | `5432` | PostgreSQL port. |
| `MEMSYNC_API_HOST` | `127.0.0.1` | FastAPI bind host. |
| `MEMSYNC_API_PORT` | `8000` | FastAPI bind port. |
| `MEMSYNC_API_URL` | `http://127.0.0.1:8000` | Local API URL stored as non-secret CLI metadata. |
| `MEMSYNC_LOG_LEVEL` | `INFO` | Logging level (`DEBUG`–`CRITICAL`); logs go to stderr. |
| `MEMSYNC_CONFIG_DIR` | `~/.memsync` | Directory for the non-secret CLI `config.json`. |
| `MEMSYNC_ENV_FILE` | — | Explicit `.env` file path used by MemSync and embedded into generated MCP/hook commands when set. |
| `MEMSYNC_TEST_DATABASE_URL` | derived `memsync_test` | Optional pytest database URL; the database name must end with `_test` because the suite recreates it. |

### Phase 2 policy settings

These optional settings define Phase 2 safety and resource defaults. External
providers remain disabled by default, and core MemSync behavior works without
them.

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC` | `false` | Allow evidence-based auto-activation of deterministic extracted facts (LLM confidence alone never activates). |
| `MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE` | `0.9` | Minimum deterministic confidence for auto-activation when enabled. |
| `MEMSYNC_WORKING_MEMORY_EXPIRATION_HOURS` | `168` | Default `working` category / `task` type expiration window (age since `updated_at`); `0` disables. |
| `MEMSYNC_EPISODIC_MEMORY_EXPIRATION_DAYS` | `180` | Default `episodic` category / `bugfix` type expiration window; `0` disables. |
| `MEMSYNC_SEMANTIC_MEMORY_EXPIRATION_DAYS` | `0` | Default `semantic` category expiration window; `0` (default) disables automatic semantic expiration. |
| `MEMSYNC_MEMORY_EXPIRATION_PROTECT_IMPORTANCE` | `0.8` | Minimum `importance` (inclusive) protected from automatic expiration. |
| `MEMSYNC_DELETED_MEMORY_RETENTION_DAYS` | `30` | Retention period before user-deleted memories become purge-eligible (`0` allows immediate eligibility). |
| `MEMSYNC_PROCESSING_JOB_MAX_ATTEMPTS` | `3` | Maximum durable processing attempts. |
| `MEMSYNC_PROCESSING_JOB_LEASE_SECONDS` | `60` | Worker lease duration for durable jobs. |
| `MEMSYNC_PROCESSING_JOB_RETRY_BASE_SECONDS` | `30` | Base delay for retry backoff. |
| `MEMSYNC_PROCESSING_JOB_RETRY_MAX_SECONDS` | `3600` | Maximum retry delay. |
| `MEMSYNC_EXTRACTION_GROUP_WINDOW_MINUTES` | `120` | Event grouping window for extraction. |
| `MEMSYNC_LLM_PROVIDER` | `disabled` | Optional LLM provider: `disabled`, `ollama` or `openai_compatible`. |
| `MEMSYNC_LLM_MODEL` | empty | Model name required when an LLM provider is enabled. |
| `MEMSYNC_LLM_BASE_URL` | `http://127.0.0.1:11434` | Local Ollama-compatible endpoint (or OpenAI-compatible base URL). |
| `MEMSYNC_LLM_API_KEY` | unset | Optional bearer key for an explicitly configured provider; never logged or stored in memories. |
| `MEMSYNC_LLM_TIMEOUT_SECONDS` | `30` | LLM request timeout. |
| `MEMSYNC_LLM_CONTEXT_WINDOW` | `16384` | Context window (`num_ctx`) requested from Ollama. |
| `MEMSYNC_EMBEDDING_PROVIDER` | `disabled` | Optional embedding provider; semantic retrieval stays off while disabled. |
| `MEMSYNC_EMBEDDING_MODEL` | empty | Optional embedding model identity stored with vectors. |
| `MEMSYNC_EMBEDDING_BASE_URL` | `http://127.0.0.1:11434` | Local Ollama-compatible embedding endpoint. |
| `MEMSYNC_EMBEDDING_TIMEOUT_SECONDS` | `30` | Embedding request timeout. |
| `MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT` | `100` | Bounded candidate set for hybrid retrieval. |
| `MEMSYNC_RETRIEVAL_CACHE_TTL_SECONDS` | `60` | Project-revision-keyed retrieval cache TTL; `0` disables the cache. |
| `MEMSYNC_RETRIEVAL_CACHE_MAX_ENTRIES` | `512` | In-process retrieval cache size bound (least recently used); `0` disables the cache. |
| `MEMSYNC_RETRIEVAL_WEIGHT_KEYWORD` / `_SEMANTIC` / `_IMPORTANCE` / `_CONFIDENCE` / `_RECENCY` | `0.40` / `0.30` / `0.15` / `0.10` / `0.05` | Hybrid ranking signal weights. |
| `MEMSYNC_RETRIEVAL_WEIGHT_STATUS` / `_CATEGORY` | `0.10` / `0.05` | Ranking weights for lifecycle status and category. |
| `MEMSYNC_SEMANTIC_MAX_DISTANCE` | `0.45` | Maximum cosine distance for semantic matches. |
| `MEMSYNC_CONTEXT_TOKEN_BUDGET` | `2000` | Hard token budget for assembled context. |
| `MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET` | `1200` | Smaller hard token budget for hook context injection. |
| `MEMSYNC_CONTEXT_TOKENIZER` | `auto` | `auto`, `chars` or `tiktoken[:encoding]`. `tiktoken` is optional and installed separately; `auto` uses it only with `TIKTOKEN_CACHE_DIR` set, else the deterministic fallback. |
| `MEMSYNC_CONTEXT_FALLBACK_CHARS_PER_TOKEN` | `4` | Fallback count: ASCII characters divided by this, plus one token per non-ASCII UTF-8 byte. |

LLM extraction is disabled by default and never runs synchronously in hooks.
To opt into local Ollama, set `MEMSYNC_LLM_PROVIDER=ollama` and
`MEMSYNC_LLM_MODEL=<model>` (optionally `MEMSYNC_LLM_BASE_URL`); an
OpenAI-compatible endpoint uses `MEMSYNC_LLM_PROVIDER=openai_compatible` with
its base URL, model and optional API key. When enabled, event recording
enqueues durable `llm_extract_events` jobs; `extraction_service.process_pending_llm_jobs`
is the explicit worker path (run it with `memsync jobs process`) that validates
structured output and falls back to deterministic extraction on provider failure. See
`docs/phase2/milestone-7-optional-llm-extraction.md`.

Docker Compose binds PostgreSQL to `127.0.0.1:${POSTGRES_PORT:-5432}:5432` and
stores data in the named volume `memsync_pgdata`.

## Architecture and data flow

```text
Claude Code hooks ──> memsync-hook claude ──┐
Codex hooks       ──> memsync-hook codex  ──┤
                                            ├─> Agent adapter (Claude/Codex)
Claude/Codex MCP client ──> memsync-mcp ────┤       │
                                            │       ▼
Optional HTTP client ──> FastAPI app ───────┼─> Service layer (project/session/event/memory)
                                            │       │
CLI (memsync) ──────────────────────────────┘       ▼
                                             PostgreSQL 17 + pgvector
```

- **Agent adapters** (`backend/app/agents/`) translate agent-specific hook
  payloads into the universal event format. Agent-specific code stays inside
  the adapters; the core engine knows only the universal format.
- **Hook bridge** (`memsync-hook`) reads one JSON payload from stdin,
  translates and persists useful events, optionally emits one JSON object on
  stdout (`SessionStart` context injection), sends diagnostics to stderr, and
  always fails non-blockingly with exit `1` (never `2`, which Claude Code
  treats as blocking).
- **MCP server** is a separate stdio process (`memsync-mcp`). Its stdout
  carries only MCP JSON-RPC; logging goes to stderr. Every tool calls the
  service layer in its own session/transaction; it shares no HTTP server state.
- **FastAPI** exposes the same service layer over HTTP for optional REST use.
- **Services** own validation, normalization, secret redaction, transactions,
  duplicate prevention and project isolation. Routes, MCP tools, CLI commands
  and hooks do not bypass them.
- **Optional providers** (`backend/app/providers/`) sit behind a
  provider-independent async interface. LLM providers are disabled by default
  and only return raw text; the extraction service validates and redacts every
  proposal before persistence.

### Database schema

`0001_initial_schema` creates the seven Phase 1 tables and remains immutable:

1. `projects` — registered projects with optional unique Git root path.
2. `agents` — seeded `claude` and `codex` agent rows.
3. `sessions` — project- and agent-scoped sessions with optional external ID.
4. `events` — universal events with globally unique `event_id`, JSONB payload
   and timestamp.
5. `memories` — explicit project memories with type and optional source
   agent/event provenance.
6. `memory_versions` — immutable snapshots created on memory creation/update.
7. `memory_relations` — typed links between memories.

`0002_phase2_memory_schema` adds Phase 2 schema foundations without changing
the Phase 1 migration:

- `projects.memory_revision` for transactional revision-based invalidation.
- Memory classification/lifecycle fields: `category` (`working`, `semantic`,
  `episodic`), `status` (`candidate`, `active`, `superseded`, `disputed`,
  `expired`), `confidence`, `importance`, `extraction_method`
  (`explicit`, `deterministic`, `llm`), `user_confirmed`, `source_session_id`,
  `embedding_provider`, `embedding_model`, `version`, and deletion/retention
  fields `deleted_at`, `deleted_by`, `deletion_reason`, `purge_after`.
- Matching metadata snapshots on `memory_versions`.
- A generated PostgreSQL full-text `search_vector` (title + content) with a GIN
  index, plus lifecycle/category/source-agent/deleted/embedding-space indexes.
- `memory_evidence` for multiple provenance/evidence links with an
  evidence-type/memory/event uniqueness constraint.
- `memory_lifecycle_transitions` as an append-only lifecycle/deletion/purge
  audit trail (retains title/version when a memory is later purged).
- The seeded `opencode` agent row.

Existing Phase 1 memories are backfilled conservatively: `task` becomes
`working`, `bugfix` becomes `episodic`, and durable types become `semantic`;
all existing rows are user-confirmed `active` explicit memories with confidence
`1.0`, importance `0.5`, and `version` equal to the highest snapshot version.
Backfill provenance is recorded in both new audit tables. The existing
`vector(1536)` embedding column is preserved; embeddings remain optional and
are not generated by default. The Milestone 3 lifecycle service uses these
tables to persist version snapshots, lifecycle transition audit rows and
transactional `projects.memory_revision` increments for every memory-affecting
write. Milestone 4 reuses the same deletion/retention columns and audit table
for policy expiration, soft deletion, retained administration and explicit
permanent purge.

`0003_phase2_processing_jobs` adds `processing_jobs`, the durable
PostgreSQL-backed job/outbox table used by Milestone 5 and later extraction
workflows:

- State (`pending`, `processing`, `completed`, `failed`), attempts, retry
  count, per-job `max_attempts`, redacted/bounded `last_error`, `next_retry_at`,
  processing start/finish timestamps, worker id, lease token and lease expiry.
- Optional `project_id` FK with `ON DELETE CASCADE`, JSONB payload,
  `job_type` and optional `deduplication_key`.
- Check constraints for valid states, counters, attempt bounds and error
  length, plus claim/lease/project/type indexes.
- Partial unique deduplication indexes scoped per project (and a separate
  global index for jobs without a project), so keys are idempotent without
  leaking across projects and jobs without keys can repeat.

`0004_phase2_extraction` adds deterministic grouping and extraction
bookkeeping:

- `event_groups` — project/session/activity buckets with a deterministic
  `group_key` unique per project, `event_count`, `first_event_at`,
  `last_event_at` and lookup indexes.
- `event_group_members` — one group per event (unique `event_id`) and unique
  `(group_id, event_id)` membership, cascading with groups/events/projects.
- `extraction_runs` — idempotent passes per `(group_id, run_key)` recording
  method (`deterministic`/`llm`), completion/failure status, covered/created/
  duplicate/rejected/skipped counts, timestamps and a bounded error.
- `extraction_outcomes` — per-candidate `memory_created`/`duplicate`/`rejected`
  diagnostics with optional memory/event links, classification, confidence,
  reason and JSONB metadata.

Milestone 6 populates these tables from `event_service.record_event`
(transactional grouping and `extract_events` job enqueue inside a savepoint,
then a failure-isolated post-commit inline trigger) and processes them through
`extraction_service.process_group` / `process_pending_jobs` using the durable
job primitives. Milestone 7 reuses the same tables with `method='llm'` and
`extraction_method='llm'` for optional provider-backed extraction; expensive
LLM work uses a separate durable `llm_extract_events` job processed by
`extraction_service.process_pending_llm_jobs`, while deterministic extraction
remains the provider-free default and fallback. No LLM or embedding provider
is required.

`0005_phase2_conflicts` adds `memory_conflicts`: the older/newer memory pair,
conflict type, status (`disputed`, `resolved`, `dismissed`), resolution and
audit fields, an optimistic-lock `version` and JSONB metadata, unique per
project, pair and type.

`0006_phase2_retrieval_indexes` adds two partial indexes on non-deleted
memories for ranked and most-recent reads; it changes no data.

### Universal events and privacy

Supported event types:

`session_started`, `session_ended`, `task_started`, `task_completed`,
`file_modified`, `decision_recorded`, `error_encountered`, `error_resolved`,
`git_change`.

Only useful lifecycle facts are captured; raw terminal output, prompts and
full file contents are not. Obvious secrets (API keys, tokens, password
assignments, credential-bearing URLs) are redacted before events and memories
are saved, and error/log output is redacted and credential-free. No provider
authentication tokens are intercepted, stored or reused. The optional FastAPI
server and MCP stdio server have no authentication layer, so keep the API bound
to `127.0.0.1` (the default) and treat local database credentials and `.env` as
private files.

## MCP server

The MCP server is launched as `memsync-mcp` (installed console script) or
`python -m app.mcp_server` from the `backend` directory. It speaks MCP over
stdio and is intentionally separate from the FastAPI HTTP server.

| Tool | Key inputs | Result |
|---|---|---|
| `get_project_context` | `project_id` (required); optional `memory_limit` 1–200 (default 50), `event_limit` 0–100 (default 10), `memory_type` | `{project, memories, recent_events, counts}` scoped to one project |
| `search_memory` | `project_id`, `query` (required); optional `memory_type`, `limit` 1–100 (default 20) | `{project_id, query, count, memories}` — every whitespace-separated query term must match the title or content (literally or as a word stem), plus semantically similar memories when embeddings are configured; ordered by relevance |
| `save_memory` | `project_id`, `title`, `content` (required); optional `memory_type` (default `note`), `source_agent`, `source_event_id` | Full memory object with provenance; secrets redacted |
| `record_event` | `project_id`, `agent`, `event_type` (required); optional `payload`, `event_id`, `session_id`, `timestamp` | `{event, created}`; duplicate `event_id` in the same project returns the original event with `created: false` |
| `get_recent_activity` | `project_id` (required); optional `limit` 1–500 (default 20), `event_type`, `agent`, `session_id` | `{project_id, count, events}` newest first |

Milestone 13 adds these tools; all take `project_id` and only reach that
project's data:

| Tool | Purpose |
|---|---|
| `get_assembled_context` | Layered context within a hard token budget (`query`, `token_budget`, `max_chars`) |
| `hybrid_search` | Ranked, filtered, paginated retrieval with scores; active memories unless `statuses` says otherwise |
| `get_memory_details` | Memory with evidence, versions, lifecycle history and conflicts |
| `update_memory` | Versioned update with optional `expected_version` |
| `set_memory_status` | Validated, audited lifecycle transition |
| `get_processing_status` | Extraction job counts and recent jobs |
| `process_pending_extraction` | One bounded worker pass; LLM jobs only with `include_llm` |
| `detect_conflicts`, `list_conflicts`, `get_conflict`, `resolve_conflict` | Conflict detection, inspection and resolution |
| `find_consolidation_candidates`, `consolidate_memories` | Non-destructive consolidation |
| `get_retention_status` | Deleted-memory identifiers and purge dates, never content |

Deletion and permanent purge are not exposed to agents.

All tools require an existing registered project UUID. Tool failures are
returned as structured MCP tool errors with readable, secret-free messages.

### Verified MCP configuration examples

Both examples assume MemSync is installed at `/home/you/MemSync`; replace paths
with the absolute path of your checkout. `memsync connect claude` and
`memsync connect codex` generate the exact entries for your machine, including
correct path quoting and escaping.

**Claude Code** — user-scope `~/.claude.json` (or
`$CLAUDE_CONFIG_DIR/.claude.json`; verified against Claude Code 2.1.224):

```json
{
  "mcpServers": {
    "memsync": {
      "type": "stdio",
      "command": "/home/you/MemSync/.venv/bin/memsync-mcp",
      "args": [],
      "env": {
        "MEMSYNC_ENV_FILE": "/home/you/MemSync/.env"
      }
    }
  }
}
```

**Codex** — user-scope `$CODEX_HOME/config.toml` (default
`~/.codex/config.toml`; verified against codex-cli 0.163.0). Codex uses TOML
tables, not the Claude JSON shape:

```toml
[mcp_servers.memsync]
command = "/home/you/MemSync/.venv/bin/memsync-mcp"
args = []

[mcp_servers.memsync.env]
"MEMSYNC_ENV_FILE" = "/home/you/MemSync/.env"
```

If `MEMSYNC_ENV_FILE` is not set when running `connect`, the Claude `env`
object is empty and Codex omits the `[mcp_servers.memsync.env]` table; MemSync
then loads `.env` from the working directory or repository root at runtime.
Use absolute paths for `command`; `connect` does this automatically.

## Claude Code integration

`memsync connect claude` updates these user-scope files, preserving unrelated
settings:

- `$CLAUDE_CONFIG_DIR/.claude.json` (or `~/.claude.json`) — MCP server entry.
- `$CLAUDE_CONFIG_DIR/settings.json` (or `~/.claude/settings.json`) — hooks.

Hooks use exec-form command handlers (`command` + `args`, verified against
Claude Code 2.1.224). The generated hook structure is:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact|fork",
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook",
            "args": ["claude"],
            "timeout": 15
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Write|Edit|MultiEdit|NotebookEdit",
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook",
            "args": ["claude"],
            "timeout": 10
          }
        ]
      }
    ],
    "PostToolUseFailure": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook",
            "args": ["claude"],
            "timeout": 10
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook",
            "args": ["claude"],
            "timeout": 15
          }
        ]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook",
            "args": ["claude"],
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

If `connect` ran with `MEMSYNC_ENV_FILE` set, `args` starts with
`["--env-file", "/absolute/path/.env"]` before `"claude"` so hook processes
load the same credentials. If the console script is unavailable, `connect`
falls back to `python -m app.agents.claude_hook`.

Claude adapter mapping (verified against Claude Code 2.1.224 hook payloads):

| Hook event | Captured universal event |
|---|---|
| `SessionStart` | `session_started` (with source/model if present) + injected layered context within `MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET` |
| `PostToolUse` for `Write`, `Edit`, `MultiEdit`, `NotebookEdit` | `file_modified` with file path and tool name (no file content) |
| `PostToolUseFailure` for `Bash` (non-interrupt) | `error_encountered` with tool name and a short redacted excerpt (first and last lines) of the error |
| `Stop` | `task_completed` with bounded, redacted summary (not extracted as a memory) |
| `SessionEnd` | `session_ended` with reason |

### Hook time limits and extraction

Both agents' hooks work to a deadline below the installed timeout (at most 8 s;
1.6 s for Codex `SessionEnd`, which Codex caps at 3 s). Events and their
extraction jobs are committed first, then deterministic extraction uses the
time left: a few jobs after most hooks, the whole backlog at `Stop` and
`SessionEnd`. Unfinished jobs are picked up later. LLM extraction is never run
by a hook, and a context or extraction failure does not fail the hook.

After connecting, restart Claude Code and verify with `claude mcp get memsync`
or `/mcp`.

## Codex integration

`memsync connect codex` updates these user-scope files, preserving unrelated
settings:

- `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) — MCP server table.
- `$CODEX_HOME/hooks.json` (default `~/.codex/hooks.json`) — hooks.

Codex hooks were verified against codex-cli 0.163.0 and the official hooks
documentation. Top-level keys are limited to `description` (optional) and
`hooks`. Handlers use `type: "command"` with a **shell command string** in
`command` (no `args` key) and a timeout in seconds:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact|fork",
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook codex",
            "timeout": 15
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "apply_patch",
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook codex",
            "timeout": 10
          }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook codex",
            "timeout": 15
          }
        ]
      }
    ],
    "SessionEnd": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "/home/you/MemSync/.venv/bin/memsync-hook codex",
            "timeout": 3
          }
        ]
      }
    ]
  }
}
```

`connect` writes the command with proper shell quoting (`shlex.join` on POSIX,
`list2cmdline` on Windows) and includes `--env-file <path> codex` when
`MEMSYNC_ENV_FILE` is set. Codex caps `SessionEnd` hook timeouts at 3 seconds,
so MemSync uses 3. Codex also does not execute non-managed hooks until the
developer reviews and trusts them.

**Required trust step:** after `memsync connect codex`, restart Codex, open
`/hooks`, review the MemSync hooks, and trust them. Until then the hooks are
configured but will not run. `memsync status` reports the hook configuration,
`memsync doctor` verifies the hook command and reminds you to review and trust
the hooks in Codex `/hooks`, and `memsync connect codex` prints the same
reminder; MemSync intentionally does not forge Codex's internal hook trust
state.

Codex adapter mapping:

| Hook event | Captured universal event |
|---|---|
| `SessionStart` | `session_started` (with source/model if present) + injected layered context within `MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET` |
| `PostToolUse` for `apply_patch` | `file_modified` with the list of added/updated/deleted/moved paths extracted from patch headers; patch contents are never stored |
| `Stop` | `task_completed` with bounded, redacted summary (deterministic per turn when `turn_id` is present; not extracted as a memory) |
| `SessionEnd` | `session_ended` with reason |

After connecting, restart Codex and verify with `codex mcp list` or `/mcp` (and
complete the `/hooks` trust step above).

## OpenCode and agent instructions

A connected MCP server is only available; agents call its tools when told to.
From a registered project:

```bash
memsync connect opencode              # opencode.json + AGENTS.md
memsync instructions install claude   # CLAUDE.md
memsync instructions install codex    # AGENTS.md (shared with OpenCode)
opencode mcp list                     # memsync should be "connected"
```

Only a marked block and the `mcp.servers.memsync` entry are written; other
content is preserved, differing or hand-edited MemSync settings need
`--replace`, and failed verification restores the files. MemSync installs no
OpenCode hooks or plugins, so nothing is injected or recorded automatically
there. `opencode.json` holds local absolute paths and the instructions a local
project ID, so review them before committing. Details and limitations:
`docs/phase2/milestone-15-instructions-opencode.md`.

## Memory sharing workflow

1. In a project registered with `memsync project init`, start Claude Code
   (or use the MemSync API/MCP tools) and save a memory:
   `save_memory(project_id, title="Auth decision", content="Use JWT httpOnly cookies", memory_type="decision")`.
   Claude hooks also capture lifecycle/file events automatically.
2. Switch to Codex. Its configured MemSync MCP server exposes
   `get_project_context` and `search_memory` for the same registered project
   UUID (hooks auto-register the project from the Git root when a session
   starts).
3. Codex calls `get_project_context(project_id)` or searches for the topic and
   receives the memory saved by Claude, without sharing provider credentials or
   conversation transcripts.

Both agents talk to the same local PostgreSQL database through MemSync's
service layer. Projects, sessions, events and memories are isolated by project
UUID.

## Optional FastAPI server

Basic functionality works without running HTTP. To run the optional REST API:

```bash
uv run python -m app.main
# or: uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Base path: `/api/v1` (interactive docs at `/docs` while the server runs).

- `GET /api/v1/health` — database connectivity check (`503` when unavailable).
- `POST /projects`, `GET /projects`, `GET /projects/{project_id}`
- `POST /sessions`, `GET /sessions/{session_id}`,
  `GET /projects/{project_id}/sessions`
- `POST /events`, `GET /events/{event_id}` (internal UUID or external
  `event_id`), `GET /projects/{project_id}/events`
- `POST /memories`, `GET /memories/{memory_id}`,
  `PATCH /memories/{memory_id}`, `DELETE /memories/{memory_id}`
- `POST /memories/{memory_id}/transitions` — transactional lifecycle transition
  with optional `expected_version`, `actor`, `reason`, `metadata` and
  `replacement_memory_id`; returns `201` with `{memory, transition}`
- `GET /memories/{memory_id}/transitions` — chronological transition history
- `GET /memories/{memory_id}/versions` — immutable version snapshots and
  provenance
- `GET /projects/{project_id}/memories/search?q=...` (optional `status`,
  default `active`)
- `GET /projects/{project_id}/context` (optional `status`, default `active`)
- `GET /admin/memories/{memory_id}` — administrative retention inspection with
  `purge_eligible`
- `GET /admin/memories/{memory_id}/versions` and `/transitions` — retained
  history, including soft-deleted records
- `GET /admin/projects/{project_id}/deleted-memories` — retained deleted rows
  for a project (`eligible_only`, `limit`)
- `POST /admin/memories/{memory_id}/purge` — purge one eligible user-deleted
  memory and return its distinct purge audit record
- `POST /admin/projects/{project_id}/purge` — purge eligible deleted memories
  for one project
- `POST /admin/projects/{project_id}/expire` — run the configurable expiration
  policy for one project (`dry_run`, `now`, `limit`, `actor`, `reason`)
- `GET /admin/projects/{project_id}/audit` — chronological project audit trail
  with optional repeated `action` filters

`PATCH /memories/{memory_id}` and transition requests accept optional
`expected_version`; stale writes return `409` without modifying state. Invalid
lifecycle transitions return `409`, unknown statuses or inconsistent arguments
return `422` and missing memories return `404`. `DELETE /memories/{memory_id}`
continues to return an empty `204`, but now performs a soft delete with
immediate retrieval exclusion and retention metadata; optional JSON body fields
(`actor`, `reason`, `retention_days`) or `actor`/`reason` query parameters are
supported. Public reads, search, context and history return `404` or omit
deleted memories; admin endpoints expose retained data until an eligible record
is purged. Purge of an active or not-yet-eligible memory returns `409`. As with
the rest of the HTTP API, admin endpoints have no authentication layer and must
stay on the local loopback interface unless protected externally. See
`docs/phase2/milestone-4-expiration-deletion-retention.md`.

Milestone 13 adds, under `/projects/{project_id}`:

- `GET /context/assembled` (`q`, `token_budget`, `max_chars`)
- `GET /memories/retrieve` — hybrid search with scores, filters (`status`,
  `memory_type`, `category`, `source_agent`, importance/confidence, dates,
  `related_to`) and `limit`/`offset`
- `GET /memories/{memory_id}/details`
- `GET /processing`, `POST /processing/run`
- `POST /conflicts/detect`, `GET /conflicts`, `GET /conflicts/{conflict_id}`,
  `POST /conflicts/{conflict_id}/resolve`
- `GET /consolidation/candidates`, `POST /consolidation`,
  `POST /consolidation/run`
- `GET /retention`

Event groups and extraction runs/outcomes are still inspected only in
PostgreSQL. Queued jobs can also be run with `memsync jobs process`. Recording an event now enqueues extraction
work, optionally enqueues an isolated durable LLM job when a provider is
configured, and triggers lightweight deterministic processing after commit;
provider/enqueue failures never block event recording.

`POST /events` returns `201` with `{"event": ..., "created": true}` on first
insert and `200` with `created: false` for an idempotent duplicate; reuse of an
`event_id` from another project returns `409`. Domain/infrastructure errors map
to JSON errors with no stack traces, SQL or credentials.

## Testing

Start PostgreSQL first, then run the suite:

```bash
docker compose up -d
uv run pytest -q
```

The suite uses a real PostgreSQL database named `memsync_test` (never SQLite).
It is recreated and migrated once per pytest session; override the target with
`MEMSYNC_TEST_DATABASE_URL` (the database name must end with `_test`).

`backend/tests/test_migration_phase2.py` additionally creates a dedicated
temporary `memsync_migration_test` database, upgrades a populated
`0001_initial_schema` database to head, verifies preserved rows/relationships,
backfilled classification/provenance, full-text search, the `processing_jobs`
schema and the `0004` grouping/extraction schema, then downgrades and
re-upgrades. It also verifies the `0002`↔`0003` and `0003`↔`0004` migration
round-trips. See `docs/phase2/milestone-2-schema-foundation.md`,
`docs/phase2/milestone-5-durable-processing.md` and
`docs/phase2/milestone-6-deterministic-extraction.md`.

`backend/tests/test_lifecycle_service.py` and
`backend/tests/test_lifecycle_api.py` cover lifecycle transitions, version and
transition provenance, redaction, optimistic-lock conflicts, rollback
consistency and concurrent updates/transitions against real PostgreSQL. See
`docs/phase2/milestone-3-lifecycle-versioning.md`.

`backend/tests/test_retention_service.py` and
`backend/tests/test_retention_api.py` cover expiration policy behavior,
category/type/relevance rules, soft-deletion metadata and retrieval exclusion,
retention eligibility, administrative purge guardrails, rollback consistency,
`DELETE → 204` compatibility and distinct expire/supersede/delete/purge audit
records against real PostgreSQL. See
`docs/phase2/milestone-4-expiration-deletion-retention.md`.

`backend/tests/test_processing_job_service.py` covers durable job policy and
backoff, enqueue/claim/renew/complete lifecycle, project-scoped and global
deduplication, transactional enqueue rollback, failure isolation from the
original event transaction, concurrent worker exclusion, retry/failure policy,
error redaction, stale-lease recovery, token fencing, restart persistence and
idempotent retries against real PostgreSQL. See
`docs/phase2/milestone-5-durable-processing.md`.

`backend/tests/test_consolidation_service.py` covers consolidation grouping,
evidence union, preserved originals, refusal of similar but distinct memories,
stale and concurrent merges and rollback. See
`docs/phase2/milestone-9-consolidation.md`.

`backend/tests/test_extraction_service.py` covers deterministic grouping by
project/session/activity/window, working/semantic/episodic classification,
provider-free extraction, idempotent reprocessing and duplicate suppression,
candidate vs explicit-active behavior, evidence-based auto-activation (with
the LLM guard), missing-evidence and project-mismatch rejection, redaction
before persistence, transactional group/job enqueue, event-recording survival
across extraction failures and worker failure handling against real
PostgreSQL. See `docs/phase2/milestone-6-deterministic-extraction.md`.

`backend/tests/test_llm_provider.py` and
`backend/tests/test_llm_extraction.py` cover optional provider defaults/factory
configuration, Ollama and OpenAI-compatible request/envelope contracts,
sanitized transport errors, the deterministic scripted test provider, strict
structured-output schema rejection, evidence/project/relationship validation
(including foreign/cross-group/missing/fabricated quote rejection), validated
LLM candidate provenance and idempotency, activation-policy bypass rejection,
prompt/output/error redaction, durable `llm_extract_events` enqueue/worker
lifecycle, retry/backoff/terminal failure, invalid-output handling and
deterministic fallback when providers are unavailable or disabled. See
`docs/phase2/milestone-7-optional-llm-extraction.md`.

`backend/tests/test_deduplication_service.py` and
`backend/tests/test_conflict_service.py` cover duplicate detection, embedding
space isolation, contradiction rules, evidence-based supersession, disputes,
resolution, optimistic locking (including real concurrent connections) and
validated LLM proposals. See
`docs/phase2/milestone-8-deduplication-conflicts.md`.

`backend/tests/test_retrieval_service.py` covers structured and full-text
retrieval, semantic retrieval with deterministic embeddings, dimension and
provider/model compatibility, graceful degradation, ranking, deduplication,
pagination, candidate bounds and embedding storage.

`backend/tests/test_retrieval_cache.py` commits for real and covers cache
hits, misses, TTL and size bounds, invalidation by every kind of memory write,
rollback safety, changes made by another process and index use.

Acceptance tests for Phase 1 Tests 1–7 live in
`backend/tests/test_acceptance.py`:

```bash
uv run pytest backend/tests/test_acceptance.py -q
```

- **Test 1 (database persistence)** runs `memsync init`, registers a project,
  saves a memory, restarts the Docker Compose container `memsync-postgres`
  (`docker restart`), waits for readiness, and retrieves the memory through the
  MCP server. It is skipped only if the Docker CLI or that container is not
  available.
- **Test 2 (memory sharing)** saves a memory through the FastAPI app, runs
  `memsync connect codex`, reads the generated `config.toml`, launches the MCP
  server exactly as configured there, and retrieves the memory via
  `get_project_context`. It verifies generated configuration and a real MCP
  stdio call; driving an interactive Codex model session requires the user's
  installed agent/credentials and is not automated in pytest.
- **Test 3 (project isolation)** creates two projects with distinct memories
  and events and verifies `get_project_context`, `search_memory`,
  `get_recent_activity` and HTTP context/search never leak across projects.
- **Test 4 (duplicate prevention)** submits the same `event_id` twice through
  the API and MCP tool and verifies only one event row exists and the original
  payload is preserved.
- **Test 5 (MCP functionality)** starts the real stdio MCP server subprocess,
  lists the five tools, calls all five and validates their structured results.
- **Test 6 (CLI functionality)** exercises `init`, `db status`, `project
  init/list`, `connect claude/codex`, `status` and `doctor` against the real
  test database.
- **Test 7 (failure handling)** checks understandable, credential-free,
  traceback-free errors for an unavailable PostgreSQL server across CLI, API,
  MCP and hook entry points, and for invalid Claude/Codex integration config.

## Known Phase 1 limitations

These are intentional scope boundaries or current agent limitations, documented
honestly:

- Memory creation is explicit (`save_memory` / API / services) and deterministic,
  and lifecycle transitions, policy expiration, soft deletion, retention
  inspection and administrative purge are available through the lifecycle
  service and HTTP API. Durable PostgreSQL-backed job/outbox state and worker
  primitives are available through `processing_job_service`; deterministic
  extraction groups events, enqueues durable jobs transactionally and processes
  at most one pending job per recorded event through a failure-isolated inline
  trigger after commit. Optional LLM extraction is disabled by default; when
  configured it enqueues separate durable `llm_extract_events` jobs that the
  inline hook never claims, and `extraction_service.process_pending_llm_jobs`
  must be driven explicitly (provider failures/invalid output fall back to
  deterministic processing). There is still no long-running background worker
  or scheduler, and no HTTP/MCP/CLI inspection surface for groups/runs. Automated tests use a deterministic test provider and mocked transport
  rather than a live Ollama server. Embeddings are generated only with a
  configured provider, only on explicit create/update or through
  `embedding_service.embed_pending_memories`, which nothing schedules yet.
  Keyword matching is English-stemmed. LLM duplicate
  suppression is exact after normalization; near-duplicates are reported, and
  consolidation merges only the narrow cases described in Milestone 9. Contradiction rules are
  English-only, compare whole memory contents and miss paraphrased
  contradictions.
- Expiration and retention sweeps are not run by a background scheduler yet;
  invoke the lifecycle service or admin endpoints when running maintenance.
  Semantic expiration is disabled by default. Purge is explicit and irreversible
  (there is no restore/undelete), and admin endpoints rely on the same
  loopback-only/no-authentication deployment model as the rest of the HTTP API.
- Automatic hook capture is limited to what the agents actually expose. Neither
  integration auto-captures `task_started`, `decision_recorded`,
  `error_resolved` or `git_change`; record those explicitly with
  `record_event` / `POST /events` when useful.
- **Codex error capture is not implemented**: codex-cli 0.163.0 has no
  `PostToolUseFailure` hook and its `PostToolUse` tool-response shape is
  untyped, so `error_encountered` is only captured automatically for Claude
  Bash failures. Codex also only observes file edits through the `apply_patch`
  tool.
- **Codex hooks require explicit trust** in `/hooks` after `memsync connect
  codex`; MemSync verifies the written config and hook command with a
  self-test but does not claim the hooks will run until the developer trusts
  them.
- Automated tests do not launch a live Claude Code or Codex model session. They
  verify generated configuration formats, config preservation/rollback, MCP
  handshakes and stdio tool calls, real hook payload translation/persistence,
  and CLI diagnostics. The installed CLIs' config loaders were used to verify
  the formats during implementation.
- WSL and Windows paths are not translated automatically; run the agents in
  the same environment where `memsync connect` was executed.
- No frontend, dashboard, cloud service or telemetry is included in Phase 1.

## Project layout

```text
MemSync/
├── backend/
│   ├── app/
│   │   ├── main.py                  # optional FastAPI entrypoint
│   │   ├── api/                     # FastAPI app, errors, routes
│   │   ├── agents/                  # adapter interface, Claude/Codex adapters, hook bridge
│   │   ├── core/                    # config, logging, redaction, exceptions
│   │   ├── database/                # async engine, models, Alembic migrations
│   │   ├── integrations/            # Claude/Codex/OpenCode config writers and instruction templates
│   │   ├── mcp_server/              # standalone stdio MCP server
│   │   ├── providers/               # optional provider-independent LLM interfaces (Ollama, OpenAI-compatible, deterministic test)
│   │   ├── schemas/                 # Pydantic request/response models
│   │   └── services/                # project/session/event/memory/extraction business logic
│   ├── tests/                       # unit, integration and acceptance tests
│   ├── alembic.ini
│   └── pyproject.toml
├── cli/
│   ├── memsync_cli/                 # Typer CLI (main.py, database.py, state.py)
│   └── pyproject.toml
├── docker-compose.yml               # PostgreSQL 17 + pgvector, localhost only
├── pyproject.toml                   # uv workspace + pytest config
├── .env.example
└── README.md
```
