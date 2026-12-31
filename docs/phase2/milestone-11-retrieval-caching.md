# Milestone 11 — Retrieval caching and performance

`retrieval_service.retrieve_memories` (and therefore `search_memory` in the
API, MCP server and CLI) caches its ranking. Public contracts are unchanged.

## What is cached

`retrieval_cache` is an in-process LRU with a TTL. An entry holds the ranked
`(memory id, score, signals)` list of one query, never memory text or ORM
objects. A hit costs two indexed reads: the project's revision, then the
requested page of rows by primary key. It skips full-text search, vector
search, ranking and the embedding provider call. All pages of a query share one
entry.

The key is:

| Part | Why |
|---|---|
| Database URL (password masked) and project id | No sharing across databases or projects. |
| `projects.memory_revision` | Any committed memory write makes older entries unreachable. |
| SHA-256 of the query, filters, `MEMSYNC_RETRIEVAL_*` and `MEMSYNC_SEMANTIC_*` settings and embedding provider/model | A different question or configuration is a different entry. |

## Freshness and invalidation

- Every memory-affecting write increments the revision in its own transaction
  through `lifecycle_service.increment_project_revision`: create, update,
  lifecycle transitions and expiration, deletion and purge, consolidation,
  conflict detection and resolution, and embedding writes.
- This milestone adds one missing bump: a conflict recorded between two already
  disputed memories adds only a relation, which the `related_to` filter reads.
- The revision is read from PostgreSQL on every search, so writes by another
  process (CLI, hook, MCP server) are seen immediately. Nothing relies on
  messages between processes.
- After a commit, the writing process also evicts that project's entries to
  free memory. Releasing a savepoint does not count as a commit; a rollback
  evicts nothing and leaves the revision unchanged.
- A transaction that has already written (PostgreSQL has assigned it a
  transaction id) bypasses the cache entirely. Uncommitted data is therefore
  never stored under a revision number that a rollback would free for reuse.
- Cacheable reads refresh rows the session had already loaded.
- If a cached page's rows no longer all match the filters, the entry is dropped
  and the query is ranked again.

Degraded results (embedding provider failed or misconfigured) are not cached,
so semantic search resumes as soon as the provider does.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_RETRIEVAL_CACHE_TTL_SECONDS` | `60` | Entry lifetime; `0` disables caching. |
| `MEMSYNC_RETRIEVAL_CACHE_MAX_ENTRIES` | `512` | Entries per process; `0` disables caching. |

Negative values are now rejected.

## Indexes

Migration `0006_phase2_retrieval_indexes` adds partial indexes on non-deleted
memories:

| Index | Columns | Serves |
|---|---|---|
| `ix_memories_retrieval_rank` | project, status, importance, confidence, updated_at, id | Candidate selection without a query. |
| `ix_memories_retrieval_recent` | project, status, updated_at, created_at, id | Most recent memories (`get_project_context`). |

Candidate sets stay bounded by `MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT`. Substring
matching still scans the matching project's rows.

## Limits

- The cache is per process: short-lived CLI and hook processes rarely hit it.
- The recency signal of a cached ranking is up to one TTL old.
- Writes that bypass the services (manual SQL) do not bump the revision. Rows
  removed that way are caught on read; other edits persist in the ranking until
  the TTL expires.
- `get_project_context` is not cached, because events and their counts do not
  change the memory revision.

## Tests

`backend/tests/test_retrieval_cache.py` uses committed transactions on real
PostgreSQL, including a write from a separate Python process.
`test_migration_phase2.py` covers the `0006`↔`0005` downgrade and upgrade.
