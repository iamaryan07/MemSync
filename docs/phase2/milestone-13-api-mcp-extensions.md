# Milestone 13 — FastAPI and MCP Extensions

Exposes the Phase 2 engine over HTTP and MCP. No migration, no new settings.

## Structure

| Module | Role |
|---|---|
| `services/management_service.py` | Shared project-ownership checks and response assembly |
| `schemas/management.py` | Contracts shared by both interfaces |
| `api/routes/management.py` | HTTP endpoints under `/api/v1/projects/{project_id}` |
| `mcp_server/management_tools.py` | Additive MCP tools |
| `mcp_server/errors.py` | Tool error translation, now shared by all tools |

Ranking, lifecycle, conflict, consolidation and extraction rules remain in
their existing services.

## Capability map

| Capability | HTTP (`/projects/{id}` prefix) | MCP |
|---|---|---|
| Assembled context | `GET /context/assembled` | `get_assembled_context` |
| Hybrid search | `GET /memories/retrieve` | `hybrid_search` |
| Details and provenance | `GET /memories/{memory_id}/details` | `get_memory_details` |
| Update | existing `PATCH /memories/{id}` | `update_memory` |
| Lifecycle | existing `POST /memories/{id}/transitions` | `set_memory_status` |
| Processing inspection | `GET /processing` | `get_processing_status` |
| Run pending jobs | `POST /processing/run` | `process_pending_extraction` |
| Conflicts | `POST /conflicts/detect`, `GET /conflicts`, `GET /conflicts/{cid}`, `POST /conflicts/{cid}/resolve` | `detect_conflicts`, `list_conflicts`, `get_conflict`, `resolve_conflict` |
| Consolidation | `GET /consolidation/candidates`, `POST /consolidation`, `POST /consolidation/run` | `find_consolidation_candidates`, `consolidate_memories` |
| Retention | `GET /retention`, existing `/admin` endpoints | `get_retention_status` |

## Decisions

- **Project scope.** Every new endpoint and tool takes the project; a memory or
  conflict of another project is reported as not found.
- **No destructive agent tools.** Delete, purge and expiration sweeps stay on
  HTTP. Retention status returns identifiers and dates only.
- **Lifecycle over MCP.** `set_memory_status` can activate a candidate. It is an
  explicit, audited call (actor `mcp`); nothing activates on LLM confidence.
- **LLM work is opt-in.** Processing runs deterministic jobs; queued LLM jobs
  run only with `include_llm`.
- **Secrets.** Job payloads and lease tokens are not returned. Errors use the
  existing mapping (404/409/422/503 and readable `ToolError`s).
- **Verification.** `memsync connect` and `doctor` require all of `TOOL_NAMES`
  as a set; order and extra tools are ignored. A server missing any Phase 2
  tool fails verification.

## Compatibility

The five original MCP tools, existing HTTP responses and CLI commands are
unchanged. CLI success messages now say "required MemSync tools" instead of a
count. The unauthenticated, loopback-only HTTP deployment model is unchanged and
now also covers the new write endpoints.

## Tests

`tests/test_management_interfaces.py` runs both interfaces against real
PostgreSQL: parity, lifecycle, processing, conflicts, consolidation, retention,
project isolation, error mapping, secret handling and additive verification.
