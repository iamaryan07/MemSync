# Milestone 14 — CLI Administration and Diagnostics

Adds administration commands to the Typer CLI. No migration, no new settings.

## Structure

| Module | Role |
|---|---|
| `cli/memsync_cli/admin.py` | Option parsing and output for the new command groups |
| `cli/memsync_cli/common.py` | Error handling, settings loading, project resolution |
| `services/management_service.py` | Adds memory listing, statistics, job totals and project-scoped purge |
| `services/diagnostics_service.py` | Offline provider and policy checks |

Domain rules stay in the existing services.

## Commands

| Command | Service |
|---|---|
| `memory stats`, `memory list` | `management_service` |
| `memory show` | `management_service.get_memory_details` |
| `memory delete` | `memory_service.delete_memory` |
| `memory deleted` | `management_service.get_retention_status` |
| `memory expire` | `lifecycle_service.expire_due_memories` |
| `memory purge [ID]` | `purge_project_memory` / `purge_eligible_memories` |
| `jobs status`, `jobs process` | `management_service`, `extraction_service` |
| `conflicts list/show/detect/resolve` | `conflict_service` |
| `consolidate candidates/merge/run` | `consolidation_service` |
| `context show` | `context_service.assemble_context` |

## Decisions

- **Project scope.** `--project ID`, else the registered project of the current
  Git root. A memory or conflict of another project is "not found".
  `jobs process` still covers all projects unless `--project` is given.
- **Listing is not retrieval.** `memory list` includes every status, is ordered
  by update time and is not bounded by the retrieval candidate limit. Deleted
  memories appear only in `memory deleted`, without content.
- **Destructive commands** (`delete`, `purge`) confirm unless `--yes`. Purge
  only affects deletions whose retention window has passed.
- **Audit.** Writes are recorded with actor `cli`.
- **Output safety.** Control characters are removed from stored text.
- **Errors.** Expected failures print one `Error:` line. Invalid environment
  values are reported by variable name, never by value. Unexpected errors log
  the traceback only at debug level.

## Diagnostics

`memsync doctor` additionally reports:

- LLM and embedding provider: disabled, configured, invalid (`FAIL`) or
  pointing to a non-loopback host (`WARN`). Providers are **not contacted**, so
  `OK` does not prove the server is reachable.
- Memory policy settings (grouping, activation, expiration, job retry).
- Processing job totals, with a warning when jobs have failed.

`memsync status` shows the provider lines. `db status` and `doctor` now say so
when the database revision is unknown to this installation.

## Limitations

- No command for extraction groups/runs, embedding backfill or lifecycle
  transitions; transitions remain available over HTTP and MCP.
- `consolidate candidates` scans at most 100 memories.

## Tests

`tests/test_cli_admin.py` runs the commands against real PostgreSQL.
