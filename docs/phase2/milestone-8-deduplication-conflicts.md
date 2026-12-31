# Phase 2 — Milestone 8 Deduplication, Conflict Detection and Resolution

- **Date:** 2026-12-31
- **Specification:** `prompts/phase2.md`
- **Migration:** `0005_phase2_conflicts` (adds `memory_conflicts`)
- **Services:** `deduplication_service.py`, `conflict_service.py`,
  `conflict_llm_service.py`
- **Schemas:** `conflict.py`, `llm_conflict.py`

## Duplicate detection

`deduplication_service.check_duplicates` is read-only and project-scoped. It
accepts a stored memory or candidate text and ignores soft-deleted memories.

| Method | Rule |
|---|---|
| `exact` | Equal after NFKC, case folding and punctuation/whitespace removal. `C++`, `C#`, comparison operators, decimals and negative numbers are kept. |
| `lexical` | Similarity of at least the threshold (default 0.72). |
| `fts` | At least 75% overlap of stemmed PostgreSQL `english` lexemes. |
| `semantic` | Cosine distance within `semantic_max_distance`, only for identical embedding provider and model. |

No embedding is generated here; semantic matching applies only to stored or
supplied vectors. A near-duplicate is a report, never a reason to merge or
delete. Extraction skips only exact duplicates.

## Contradiction rules

Two memories are compared when both are live `active`, `candidate` or
`disputed`, share a category and are not episodic. They contradict when their
contents are identical apart from:

- `negation`: one side adds "not", "never" or "no" (contractions included);
- `numeric_value`: only numbers differ;
- `exclusive_alternative`: one term differs and both belong to the same
  exclusive group (databases, backend and frontend frameworks, package
  managers, enabled/disabled, true/false, required/optional, sync/async).

`record_conflict` records anything the rules cannot see (for example
"uses Flask" and "migrated to FastAPI").

## Evidence and outcomes

| Level | Meaning |
|---|---|
| `user_confirmed` | Explicit save. |
| `corroborated` | Two or more distinct evidence events, not LLM-inferred. |
| `unverified` | Everything else. LLM confidence has no effect. |

"Newer" is decided by the latest evidence event time, or the memory creation
time when there is no evidence.

- A newer, already `active` memory with a strictly higher level supersedes the
  older one (`resolved_by = conflict_policy`). Candidates are never activated
  automatically.
- Otherwise the conflict stays `disputed`, and each side that is not strictly
  stronger becomes `disputed`. Equal evidence disputes both; an unverified
  claim against an explicit save disputes only the claim.

Each conflict also adds a `conflicts_with` relation and records both
pre-dispute statuses. A pair is recorded once per conflict type, so a dismissed
pair is not raised again.

## Resolution

`resolve_conflict` accepts optional `expected_version`,
`expected_older_version` and `expected_newer_version`. Stale values or a closed
conflict raise `ConflictError` and change nothing.

| Action | Effect |
|---|---|
| `supersede_older` / `supersede_newer` | Loser becomes `superseded` with a `superseded_by` relation; winner becomes `active`. The loser's other open conflicts are dismissed. |
| `keep_both` | Both become `active`. |
| `dismiss` | Both return to their pre-dispute status. A former candidate returns to `candidate` through a private path; `disputed -> candidate` is still rejected publicly. |

A memory with another open conflict stays `disputed`. Content is never
rewritten; every status change creates a version snapshot and audit row.

## Concurrency

Conflict writers of one project are serialized by a transaction-scoped
PostgreSQL advisory lock, then lock the affected memory rows in ID order. Tests
use separate connections to show that only one of two concurrent resolutions
succeeds and that concurrent detection records a pair once.

## Extraction integration

After an extraction job commits, new candidates are checked for conflicts. A
detection failure is logged and leaves the memories in place; rerun
`detect_conflicts` to catch up. Explicit saves are not checked automatically,
so `save_memory` behaves as before.

## Optional LLM analysis

`analyze_conflict_with_llm` uses the configured provider (disabled by default).
Output must match a strict schema, name the same project and memory pair and
quote text present in the cited memory. It never changes anything; applying a
recommendation requires an explicit `resolve_conflict` call.

## Limitations

- Rules are English-only, compare whole contents and miss paraphrases. Numbered
  items with otherwise identical text can be flagged; `dismiss` clears them.
- Project-wide detection scans the 500 most recently created eligible memories.
- Editing a memory does not reopen a closed conflict for the same pair.
- A deleted side blocks inspection; the conflict can still be dismissed.
- No HTTP, MCP or CLI endpoints yet (Milestones 13 and 14).

## Tests

`test_deduplication_service.py`, `test_conflict_service.py` and a migration
test that compares `memory_conflicts` with the models and runs downgrade and
upgrade. All use real PostgreSQL and no external provider.
