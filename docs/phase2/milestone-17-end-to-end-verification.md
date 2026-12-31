# Milestone 17 — End-to-End Verification, Migration Matrix and Documentation

No migration, no new settings and no change to application code. This
milestone adds end-to-end tests, records the evidence for each Phase 2
acceptance criterion and brings the README up to date.

## New tests

`backend/tests/test_phase2_end_to_end.py` commits to a dedicated temporary
database (`memsync_e2e_test`) and drives the installed executables:

| Test | What it proves |
|---|---|
| `test_cross_agent_workflow_over_real_processes` | Claude hook → MCP stdio → extraction candidate → CLI → HTTP review (including a `409` stale write) → Codex hook injection and MCP search; secrets never stored |
| `test_killed_worker_is_recovered_and_concurrent_workers_never_duplicate` | A killed worker's lease expires; three concurrent `memsync jobs process` processes finish every job once, with no duplicate memories or runs |
| `test_unavailable_providers_and_tight_limits_keep_core_working` | Unreachable LLM and embedding providers, cache disabled, candidate limit 2, 60-token context |
| `test_every_revision_step_upgrades_and_rolls_back_populated_phase1_data` | Each revision up, down and up with identical Phase 1 rows; current services on migrated data; rollback to `0001` after Phase 2 writes |
| `test_migrated_schema_matches_the_models` | No drift between head and the SQLAlchemy models |

## Manual integration checks (2026-12-31)

**Registered Notes project** (`f141cfb4-39dc-4d0c-9987-d905aa28c777`). Its
database is still at `0001_initial_schema`, so it was copied with `pg_dump` and
only the copy was changed. Upgrade to head, `memory stats` / `list` and
`context show` worked; its one memory was backfilled as active and semantic. A
checksum of the Phase 1 memory columns was identical after upgrade, rollback to
`0001` and after re-upgrade. The original database was not modified. The
project's `opencode.json` was accepted: `opencode mcp list` showed `memsync`
connected (server handshake only).

**Live OpenCode retrieval** (OpenCode 2.7.0, model
`opencode/deepseek-v4.1-flash-free`). In a throwaway project and database,
`memsync connect opencode` was run and a made-up codename saved as a memory with
source agent `claude`. `opencode run`, asked for the codename, called
`memsync.get_assembled_context` and answered with it. This was one run; it does
not show that every model follows `AGENTS.md`.

**Not run:** a live Claude Code or Codex model session, and a live Ollama or
OpenAI-compatible server. Hooks are verified with their payload shapes through
the installed `memsync-hook`; providers with deterministic doubles, mocked
transport and an unreachable endpoint.

## Rollback

`alembic downgrade` to `0001_initial_schema` keeps Phase 1 rows and rows added
since, but drops all Phase 2 columns and tables. Consequences:

- Soft-deleted memories lose their deletion marker and become ordinary rows.
- `candidate`, `disputed`, `superseded` and `expired` memories become
  indistinguishable from active ones.
- Evidence, lifecycle history, conflicts, jobs and extraction records are lost.
- The `opencode` agent row stays if anything references it.

Take a `pg_dump` backup first. Restoring it is the way back with Phase 2 data.

## Acceptance audit

Test files are in `backend/tests/` (`test_` prefix and `.py` omitted below).

| # | Criterion (short) | Evidence |
|---|---|---|
| 1 | Durable, retryable, idempotent processing | `processing_job_service`: `test_multiple_workers_cannot_claim_same_job_concurrently`, `test_stale_lease_recovery_fencing_and_exhaustion`; `extraction_service`: `test_event_recording_survives_extraction_failures`; end-to-end worker test |
| 2 | Working / semantic / episodic | `extraction_service`: `test_extraction_classifies_working_semantic_and_episodic`; `migration_phase2` backfill |
| 3 | Lifecycle states and transitions | `lifecycle_service`: `test_allowed_transition_matrix_and_validation`, `test_valid_lifecycle_transitions_versions_and_terminal_states` |
| 4 | Multi-source provenance and origin | `consolidation_service`: `test_explicit_provenance_and_shared_events_are_not_lost`; `llm_extraction`: `test_llm_extraction_creates_candidate_with_provenance_and_idempotency` |
| 5 | Deterministic extraction without LLM | `extraction_service`: `test_event_grouping_by_project_session_activity_and_window`, `test_idempotent_reprocessing_of_the_same_event_group` |
| 6 | Optional, validated LLM extraction | `llm_provider`: `test_providers_disabled_by_default`; `llm_extraction`: `test_llm_invalid_structured_output_falls_back_without_memory`, `test_llm_worker_falls_back_when_provider_disabled` |
| 7 | Hybrid retrieval | `retrieval_service`: `test_structured_filters`, `test_full_text_stemming_and_literal_terms`, `test_semantic_matches_different_wording` |
| 8 | Embedding identity and dimensions | `retrieval_service`: `test_incompatible_spaces_are_never_compared`, `test_set_embedding_validates_and_bumps_revision` |
| 9 | Ranking, dedup, bounds, status filtering | `retrieval_service`: `test_ranking_signals_and_weights`, `test_deduplication_across_sources_and_copies`, `test_pagination_and_candidate_bounds` |
| 10 | Layered context, hard budget | `context_service`: `test_budget_is_a_hard_ceiling_at_every_size`, `test_character_fallback_is_deterministic_and_conservative` |
| 11 | Conflicts preserve both sides | `conflict_service`: `test_unresolved_conflict_disputes_both_and_preserves_history`, `test_weak_claim_cannot_hide_verified_knowledge` |
| 12 | Non-destructive consolidation | `consolidation_service`: `test_rephrasings_are_grouped_and_consolidated`, `test_similar_but_distinct_memories_are_refused` |
| 13 | Concurrency protection | `lifecycle_service`: `test_concurrent_expected_version_updates_one_winner_no_lost_update`; `conflict_service`: `test_concurrent_resolutions_cannot_overwrite_each_other`; `consolidation_service`: `test_concurrent_consolidation_merges_once` |
| 14 | Distinct expire / supersede / delete / purge | `retention_api`: `test_delete_compatibility_soft_deletion_retention_and_purge_endpoints`, `test_expiration_status_retrieval_and_distinct_operation_audit` |
| 15 | Revision-keyed, transaction-safe cache | `retrieval_cache`: `test_rollback_keeps_committed_cache_state`, `test_change_from_another_process_is_visible`, `test_ttl_expiry_and_disabling` |
| 16 | Phase 1 keeps working | `acceptance` (Tests 1–7, including the PostgreSQL restart), `api`, `cli`, `mcp_server` |
| 17 | Shared services, additive tools | `management_interfaces`: `test_tool_set_is_additive_and_described`, `test_interfaces_delegate_to_shared_services` |
| 18 | Agent context and capture within limits | `hook_lifecycle`: `test_session_start_injects_assembled_context_within_budget`, `test_time_budget_stays_inside_the_installed_timeout`; end-to-end workflow test. Limits below |
| 19 | OpenCode retrieval | `agent_instructions`: `test_merge_keeps_user_configuration`, `test_installed_opencode_reads_the_project_config`; live run above |
| 20 | No mandatory external services | End-to-end provider test; the suite runs with no LLM, embedding or Ollama service |
| 21 | Tests and migrations pass | Full suite; `migration_phase2`; end-to-end migration tests |
| 22 | Documentation | `README.md` and `docs/phase2/` |

Criterion 18 is limited by what agents expose: Codex hooks must be trusted in
`/hooks`, Codex errors are not captured, and OpenCode has no hooks, so it relies
on instructions.

## Running

```bash
docker compose up -d
uv run pytest -o addopts="" -q
```

`acceptance` Test 1 is skipped when the Docker CLI cannot see the
`memsync-postgres` container that serves the database.
