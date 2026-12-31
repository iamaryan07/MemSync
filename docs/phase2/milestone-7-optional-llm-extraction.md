# Phase 2 — Milestone 7 Optional Provider Interfaces and LLM Extraction

- **Date:** 2026-12-31
- **Repository:** `/home/aryan/MemSync`
- **Branch:** `main`
- **Specification:** `prompts/phase2.md`
- **Migration:** none (reuses `0004_phase2_extraction` tables unchanged)
- **Provider package:** `backend/app/providers/`
- **Schemas:** `backend/app/schemas/llm_extraction.py`
- **Service integration:** `backend/app/services/extraction_service.py`,
  `backend/app/services/event_service.py`

## Scope implemented

Milestone 7 adds an optional, provider-independent LLM extraction path while
keeping deterministic grouping/extraction and the rest of MemSync fully
functional with no provider configured. All provider settings default to
disabled, no external service is required in tests or normal operation, and no
new database migration is needed: the existing `extraction_runs.method='llm'`,
`extraction_outcomes`, `memories.extraction_method='llm'`,
`memory_evidence` and `memory_relations` schema from `0002`/`0004` already
supports the new data.

The LLM is only an untrusted proposal source. A proposal is persisted only
after strict Pydantic parsing plus source/project/relationship/evidence/
duplication validation and redaction. LLM-created memories are always
`candidate`, `user_confirmed=false` and `extraction_method=llm`; LLM confidence
can never activate a memory. Expensive provider calls are routed through a
separate durable `llm_extract_events` job type and are never executed by the
synchronous post-commit hook. Provider unavailability or invalid output falls
back to deterministic extraction without failing event recording.

## Provider interface and implementations

`backend/app/providers/llm.py` defines:

| Component | Behavior |
|---|---|
| `LLMProvider` | Provider-independent abstract interface with `provider_name`, `model` and async `generate(LLMRequest) -> LLMResponse`. |
| `LLMRequest` | Immutable request carrying `system_prompt`, `user_prompt`, JSON-Schema `response_schema` and non-negative temperature. |
| `LLMResponse` | Raw provider text plus provider/model identity; never persisted before validation. |
| `OllamaLLMProvider` | First documented local implementation. `POST {base_url}/api/chat` with `stream=false`, `format` set to the strict JSON schema and optional bearer API key. Accepts a bare base URL, `/api` or `/api/chat`. |
| `OpenAICompatibleLLMProvider` | Future/optional OpenAI-compatible endpoint. `POST {base_url}/chat/completions` with `response_format={"type":"json_schema","json_schema":{"strict":true,...}}` and optional bearer API key. |
| `DeterministicLLMProvider` | In-process scripted test provider (also exported as `DeterministicTestLLMProvider`). Consumes JSON strings, mappings/lists, `LLMResponse` objects or exception instances in order, or uses a sync/async handler. Performs no network I/O. |
| `build_llm_provider(settings)` | Returns `None` for `disabled`/`none`/`off`/empty, constructs `ollama` or `openai_compatible`, and raises a credential-free configuration error for unknown providers or invalid settings. |
| `is_llm_configured(settings)` | True only for a non-disabled provider identifier; used to gate optional durable job enqueueing. |

Provider configuration validation rejects empty models, non-http(s) base URLs,
embedded URL credentials and non-positive timeouts. HTTP uses the standard
library in a worker thread (`asyncio.to_thread`) so the backend adds no
external API dependency. Responses are bounded to 2 MiB, malformed envelopes
are rejected, and HTTP/transport errors are sanitized and redacted (response
bodies and request headers are never included). API keys are only sent as
request headers and are never logged, persisted in jobs/runs/memories or
echoed in errors.

Configuration (all optional, defaults disabled):

| Variable | Default | Meaning |
|---|---|---|
| `MEMSYNC_LLM_PROVIDER` | `disabled` | `disabled`, `ollama` or `openai_compatible`. |
| `MEMSYNC_LLM_MODEL` | empty | Required model name when a provider is enabled. |
| `MEMSYNC_LLM_BASE_URL` | `http://127.0.0.1:11434` | Provider base URL (local by default). |
| `MEMSYNC_LLM_API_KEY` | unset | Optional provider bearer credential. |
| `MEMSYNC_LLM_TIMEOUT_SECONDS` | `30` | Per-request timeout. |

## Strict structured-output schemas

`backend/app/schemas/llm_extraction.py` defines the only accepted LLM output
shape. Every model uses `extra="forbid"`, `strict=True` and whitespace
stripping:

- `LLMMemoryExtractionBatch` — requires the exact project UUID and a bounded
  `memories` list (0–50 entries).
- `LLMMemoryExtraction` — requires bounded `title` (1–500), `content`
  (1–20000), `memory_type` (`note`, `decision`, `task`, `architecture`,
  `bugfix`, `convention`, `reference`, `other`), `category` (`working`,
  `semantic`, `episodic`), `confidence` and `importance` in `[0, 1]`, at
  least one evidence reference and optional relationships.
- Category consistency is enforced: `task` maps to `working`, `bugfix` to
  `episodic`, and all other types to `semantic`. Mismatched category/type
  pairs are rejected.
- `confidence`/`importance` reject booleans, non-finite values, strings,
  out-of-range numbers and missing values.
- `LLMEvidenceReference` — `event_id` UUID plus non-empty `quote` (≤2000
  characters); 1–20 references per memory.
- `LLMRelationship` — `target_memory_id` UUID plus a safe relation enum
  (`related_to`, `supports`, `depends_on`, `refines`); at most 20 per memory.
- Lifecycle/activation/deletion/ownership fields (`status`, `user_confirmed`,
  `deleted_at`, etc.) are not part of the schema; unexpected fields are
  rejected. Prompt instructions also tell the model to treat event content as
  untrusted data, cite exact quotes and never invent IDs or secrets.

Malformed JSON, Markdown-fenced JSON, missing required fields, wrong types,
extra fields and out-of-range values are all invalid structured output.

## Validation pipeline and persistence safety

`extraction_service.process_group_with_llm` performs the following before
accepting any LLM proposal:

1. **Lock and scope** — locks the event group row and loads only its member
   events. Events belonging to another project are excluded from the prompt
   and rejected as `"event belongs to another project"`.
2. **Build redacted prompt** — includes the project/group identifiers, scoped
   redacted event payloads (using internal event UUIDs, external IDs, event
   type, timestamp, session/agent scope), up to 100 redacted existing project
   memory titles/classifications and the JSON schema. The serialized prompt is
   redacted again before being sent.
3. **Provider call isolation** — `provider.generate` failures (unavailable,
   timeout, malformed envelope, configuration error, HTTP error) are caught,
   redacted and bounded. They never escape as request/event failures.
4. **Strict schema validation** — parse raw text with
   `LLMMemoryExtractionBatch.model_validate_json`. Validation diagnostics
   summarize locations/messages without echoing untrusted input values and are
   bounded/redacted.
5. **Project identity** — the batch `project_id` must equal the group's
   project; mismatch rejects the entire batch.
6. **Evidence validation** — every referenced event must be a member of this
   group and belong to the group's project. If an event exists in another
   project (or in the same project but outside the group), the proposal is
   rejected with a specific reason without reading or sending its payload.
   Each quote is redacted, normalized (lowercase/whitespace-collapsed) and
   must occur in the source event's redacted searchable payload; otherwise
   the proposal is rejected as `"evidence quote does not match source event"`.
   A valid reference list with one invalid/incomplete entry rejects the whole
   proposal; no partial evidence is accepted. Every accepted memory has at
   least one real `source_event` evidence row with the validated quote.
7. **Relationship validation** — all target memory UUIDs are resolved in one
   project-scoped query restricted to non-deleted memories. Unknown targets
   or targets in another project reject the proposal; duplicate
   `(target, relation_type)` pairs are collapsed.
8. **Content validation and deduplication** — normalized content is compared
   with non-deleted project memories and memories created earlier in the same
   run. Duplicates become `duplicate` outcomes; no memory is written.
9. **Redaction and provenance** — title/content/quotes/metadata are redacted
   before persistence. Accepted memories are created through
   `lifecycle_service.initialize_memory` with `extraction_method=llm`,
   `status=candidate`, `user_confirmed=false`, `version=1`, source
   event/agent/session provenance and redacted transition metadata including
   provider, model and `llm_validated=true`. Evidence and relation rows are
   inserted transactionally with the memory.
10. **Audit outcomes** — each LLM pass writes an `extraction_runs` row with
    `method='llm'`, status/counters/error and per-candidate
    `extraction_outcomes` (`memory_created`, `duplicate`, `rejected`) with
    provider/model/validation metadata.

Activation policy is defense-in-depth: `should_auto_activate` only accepts
`method=deterministic`, and the LLM schema cannot express a lifecycle status.
Even with `MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC=true` and confidence `1.0`,
LLM memories remain `candidate` with `user_confirmed=false`.

Run idempotency uses the existing `(group_id, run_key)` uniqueness with a key
that fingerprints the group event set plus `llm:{provider}:{model}`.
Reprocessing an unchanged group with the same provider/model returns the
completed run as `idempotent=true` without calling the provider or writing
rows. A previously failed run is retried in place after clearing its
diagnostic outcomes.

## Durable jobs, worker and fallback

Event recording (`event_service.record_event`) still groups events and
enqueues the deterministic `extract_events` job transactionally in a
savepoint. When a non-disabled LLM provider is configured, it additionally
enqueues a separate durable `llm_extract_events` job with payload
`{group_id, event_id, activity_type}` and deduplication key
`llm-group:{group_id}:{event_count}`. That optional enqueue runs in its own
nested savepoint and error-isolation path, so an LLM enqueue failure cannot
roll back deterministic grouping/job bookkeeping or the event insert.

The post-commit inline trigger calls `process_pending_jobs`, which claims only
`extract_events` jobs. It never claims or executes `llm_extract_events`, so no
LLM call happens synchronously inside agent hooks or event recording.

`extraction_service.process_pending_llm_jobs(session, worker_id, provider=None,
project_id=None, limit=3, now=None, settings=None)` is the explicit durable
worker path:

- Claims `llm_extract_events` jobs through the Milestone 5
  `claim_next_job`/`complete_job`/`fail_job` primitives (bounded limits
  `1`–`100`, lease ownership/fencing).
- Uses an injected provider (e.g. `DeterministicLLMProvider` in tests) or
  `build_llm_provider(settings)`.
- On provider unavailability/configuration failure, writes a failed
  `extraction_runs` row with redacted error, runs deterministic
  `process_group` as a failure-isolated fallback and records a retryable job
  failure through bounded exponential backoff. The deterministic fallback
  candidate is persisted even if the provider stays unavailable; retries
  reuse the failed LLM run row in place.
- On invalid structured output or project identity mismatch, writes a failed
  run with redacted validation diagnostics, runs the deterministic fallback
  and fails the job non-retryably (invalid output is not retried
  indefinitely).
- On success, completes the job atomically with the validated run/memories.
- Invalid job payloads, invalid group UUIDs and missing groups fail
  non-retryably; unexpected processing errors roll back the savepoint and
  record retryable failures with sanitized errors.
- Deterministic processing, the inline trigger and event recording remain
  independent of provider failures. Core functionality works with
  `MEMSYNC_LLM_PROVIDER=disabled`, an unknown provider, an unreachable local
  Ollama endpoint, or no provider object.

## Privacy and local-first behavior

- Providers are disabled by default; MemSync never contacts Ollama or an
  external API unless a provider is explicitly configured/constructed and the
  explicit LLM worker is driven.
- The default Ollama endpoint is loopback (`127.0.0.1`); users who configure a
  remote OpenAI-compatible endpoint choose to send redacted scoped prompts
  there.
- Event payloads, existing memory titles and generated outputs pass through
  the shared redaction utilities before prompts/persistence. Credentials,
  response bodies and untrusted input values are excluded from persisted
  errors/outcomes/logs.
- Prompts include only the target group's same-project events and at most 100
  same-project memory summaries; cross-project event/memory content is never
  included.

## Verification

Commands run against real PostgreSQL 17 + pgvector:

```bash
uv run pytest -o addopts="" -q backend/tests/test_llm_provider.py
# 29 passed

uv run pytest -o addopts="" -q backend/tests/test_llm_extraction.py
# 17 passed

uv run pytest -o addopts="" -q
# 281 passed, 1 skipped
```

The skipped test is Phase 1 acceptance Test 1, which requires the Docker CLI
to see the running `memsync-postgres` Compose container; all database-backed
tests (including the new suites) ran against real PostgreSQL 17 + pgvector.

`backend/tests/test_llm_provider.py` covers provider defaults/factory and
configuration validation, Ollama and OpenAI-compatible request payloads and
envelope parsing, sanitized HTTP/transport errors, actual JSON transport
encoding/decoding with mocked `urlopen`, and the deterministic scripted test
provider (responses, errors, handler and request recording).

`backend/tests/test_llm_extraction.py` covers strict schema validation and
rejection (extra fields, lifecycle status injection, invalid ranges/types,
enum and category/type mismatches, missing/empty evidence, malformed JSON and
fenced output); validated candidate creation with provenance, idempotent
replay and duplicate suppression; relationship validation and cross-project
target rejection; missing, foreign-project, cross-group, fabricated-quote and
incomplete multi-evidence rejection; top-level project mismatch; invalid
output fallback; provider-unavailable fallback with secret redaction and
preserved source event; LLM activation bypass attempts; prompt/output
redaction; disabled-by-default job gating; configured-provider enqueueing with
inline trigger never claiming the LLM job; optional enqueue failure isolation;
explicit LLM worker success; retryable provider failure/backoff/retry success;
terminal failure after max attempts; non-retryable invalid output; bad payload
and missing group handling; and worker fallback when the provider is disabled.

The full suite confirms existing Phase 1/2 contracts, migrations, API, MCP,
CLI, hook, lifecycle, retention, processing job and deterministic extraction
behavior remain unchanged.

## Compatibility and limitations

- No migration was added and all applied migrations remain unmodified.
- No HTTP, MCP or CLI surface was added in this milestone; the LLM worker is a
  service-layer entry point (`process_pending_llm_jobs`) alongside the
  existing durable job primitives. There is still no long-running background
  worker daemon/scheduler; configured LLM jobs remain durable `pending` rows
  until an explicit worker/batch caller drives them (later CLI/admin/worker
  milestones expose operational controls).
- Automated tests use the deterministic test provider and mocked transport;
  they do not require or launch a live Ollama server. `OllamaLLMProvider`
  targets the documented local `/api/chat` structured-output contract.
- LLM extraction is additive to deterministic extraction: inline deterministic
  processing still runs when enabled, and validated LLM candidates coexist
  with deterministic candidates. Exact normalized-content duplicate
  suppression prevents identical rows, but near-duplicate/conflict resolution
  and consolidation remain later milestones.
- LLM-proposed relationships are limited to safe link types to existing
  non-deleted memories in the same project; supersession/conflict decisions
  are never inferred from LLM output.
