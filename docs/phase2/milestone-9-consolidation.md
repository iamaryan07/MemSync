# Milestone 9 — Memory consolidation

`backend/app/services/consolidation_service.py` merges memories that state the
same knowledge. No schema change and no provider is needed.

## What gets merged

Two memories may be merged only when **all** of these hold:

- Same project, category and memory type. Episodic memories are never merged.
- Both `active` or `candidate`, not deleted, with no open conflict, and no
  conflict record between the two (a dismissed pair stays separate).
- Same statement. Either the text is equal ignoring case, width, whitespace and
  trailing `.!;` (inner punctuation counts), or both are one of these forms
  about a known technology and the same subject: `X uses T`,
  `X is built with T`, `T is used for X [development]`. `server` and `backend`
  are one subject.
- Titles are equal, or neither title says more than its own content, so
  "Staging" and "Production" notes stay apart.
- Time periods agree: statements with words such as "currently" or "today" must
  come from the same UTC day, and working memories must be within
  `MEMSYNC_WORKING_MEMORY_EXPIRATION_HOURS` of each other (24 h if that is 0).

Lexical, full-text and vector similarity (Milestone 8) never justify a merge.

## What a merge does

In one transaction:

1. Creates a new memory from the best original (user-confirmed, then active,
   then non-LLM, then oldest). It is `active` only if an original was active.
   Confidence and importance are the maximum of the originals.
2. Copies every original's evidence onto it, including the provenance explicit
   memories keep on the memory row. Rows sharing an event and evidence type are
   kept in `metadata.merged_evidence`.
3. Links it to each original with `consolidated_from`.
4. Marks each original `superseded` (adding `superseded_by`), so default search
   and context return only the new memory. Original content, versions, evidence
   and audit history are untouched.
5. Carries over earlier `keep_both`/`dismiss` decisions against other live
   memories, so they are not raised again.

## Concurrency and caching

Merges take the per-project conflict advisory lock, then lock memory rows in ID
order. `expected_versions` rejects stale plans with `ConflictError`; of two
concurrent merges of the same memories only one succeeds. The project
`memory_revision` is incremented in the same transaction, which is what the
Milestone 11 retrieval cache keys on. A failure rolls everything back.

## Service API

- `find_consolidation_groups(session, project_id)` — read-only preview.
- `consolidate_memories(session, project_id, memory_ids, expected_versions=...)`
- `consolidate_project(session, project_id)` — merges every group; groups that
  changed in the meantime are reported as `skipped`.

Consolidation runs only when called. HTTP, MCP and CLI access arrive in
Milestones 13 and 14.

## Limitations

- Paraphrases outside the three forms are reported by duplicate detection but
  not merged. The forms are English-only.
- Each group scan covers the 500 most recently created eligible memories.
- There is no un-merge: `superseded` is terminal. The originals remain
  inspectable.
- Deleting the consolidated memory does not revive the originals, and deleting
  an original does not remove its evidence copy from the consolidated memory
  (purging the event clears the event link).

## Tests

`backend/tests/test_consolidation_service.py`, on real PostgreSQL: grouping,
evidence union, preservation, refusals, stale and concurrent merges, rollback.
