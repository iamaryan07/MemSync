# MemSync — Phase 2 Implementation Prompt
## Intelligent Memory Engine | Weeks 5–8

You are working on **MemSync**, a local-first, universal AI coding memory engine that allows different AI coding agents to share persistent project knowledge.

**Tagline:** One memory. Every AI coding agent.

Your task is to implement Phase 2 of MemSync: transform the existing basic memory storage and retrieval system into an intelligent memory engine with automatic extraction, classification, lifecycle management, hybrid retrieval, context assembly, conflict detection, and memory consolidation.

Do not blindly rewrite the existing codebase. First inspect the repository, understand the current implementation, identify completed Phase 1 functionality, and build Phase 2 on top of it.

---

# 1. Product Vision and Core Principles

MemSync acts as a shared memory layer between AI coding agents.

For example:

1. A developer works on a project using Claude Code.
2. MemSync captures important project knowledge.
3. The developer switches to OpenCode or Codex.
4. The new agent retrieves the existing project context.
5. Development continues without manually explaining previous decisions.

MemSync must be:

- **Local-first:** User data remains on the user's machine.
- **Agent-independent:** The memory engine must not depend on a particular coding agent.
- **Project-isolated:** Each project has its own UUID and isolated memory.
- **Persistent:** PostgreSQL is the source of truth.
- **Intelligent:** Memories should be extracted, classified, ranked, updated, and consolidated.
- **Reliable:** Never silently overwrite important existing knowledge.
- **Extensible:** New coding agents should be easy to integrate.

Important distinction:

MCP is the communication protocol, not the memory system itself. The MemSync backend and PostgreSQL database own persistent memory.

An MCP connection exposes tools but does not automatically capture every conversation or inject context. Automatic behavior must be implemented through agent instructions, supported lifecycle hooks, or explicit tool calls.

---

# 2. Existing Phase 1 Architecture — Preserve It

Before implementing anything, inspect the existing architecture and database.

The existing technology stack:

- Python
- FastAPI
- PostgreSQL 17
- pgvector
- SQLAlchemy
- Alembic
- Pydantic
- Official Python MCP SDK
- Typer CLI
- Pytest

Existing database entities:

- projects
- agents
- sessions
- events
- memories
- memory_versions
- memory_relations

Existing universal event structure:

- event_id
- project_id
- session_id
- agent
- event_type
- payload
- timestamp

Existing MCP tools:

1. get_project_context
2. search_memory
3. save_memory
4. record_event
5. get_recent_activity

Existing integration direction:

- Claude Code: Native configuration and supported hooks.
- Codex: Native configuration and supported hooks.
- OpenCode: MCP configuration, project instructions, and supported integration mechanisms.
- Other MCP-compatible agents: Manual MCP stdio configuration.
- Other applications: FastAPI HTTP API.

Preserve the existing project UUID mechanism, project isolation, provenance, idempotency, redaction, and backup considerations.

Do not break existing CLI commands, API endpoints, MCP tool contracts, or database migrations.

Create new Alembic migrations whenever the database schema needs to change. Never modify an already-applied migration to introduce new schema changes.

---

# 3. Phase 2 Core Objective

Implement the following pipeline:

**Events → Grouping → Classification → Extraction → Validation → Deduplication → Consolidation → Persistent Memory**

The system should be capable of converting useful development activity into structured, searchable, persistent knowledge.

For example, an agent might produce several events:

- Created authentication API.
- Added JWT middleware.
- Changed token expiration to 24 hours.
- Fixed an authentication bug.
- Decided to use refresh tokens.

MemSync should identify and extract useful information rather than blindly saving every event as an independent memory.

---

# 4. Memory Classification

Implement three primary memory categories.

### A. Working Memory

Short-lived information related to the current development task.

Examples:
- Currently implementing authentication.
- Debugging a database connection error.
- A particular API endpoint is incomplete.
- Current task requires updating the login component.

Characteristics:
- Frequently updated.
- Task/session oriented.
- Can expire or become irrelevant.
- Should receive high priority when relevant to the current task.

### B. Semantic Memory

Long-term factual knowledge about the project.

Examples:
- The backend uses FastAPI.
- PostgreSQL is the primary database.
- Authentication uses JWT.
- API routes are organized under `/api/v1`.
- The frontend uses React.

Characteristics:
- Relatively stable.
- Reusable across sessions.
- Updated when project architecture changes.
- High importance for future development.

### C. Episodic Memory

Records of important past events and development experiences.

Examples:
- A database migration caused a deployment failure.
- A bug was fixed by changing connection pooling.
- A particular implementation approach was rejected.
- A major feature was completed.

Characteristics:
- Historical and time-oriented.
- Retains event and session provenance.
- Useful when solving similar problems in the future.

Each memory must have a category and appropriate metadata.

---

# 5. Memory Lifecycle Management

Implement these memory statuses:

1. **Candidate:** Newly extracted information awaiting validation or activation.
2. **Active:** Validated information available for retrieval.
3. **Superseded:** Replaced by newer or more accurate information.
4. **Disputed:** Conflicting information exists and cannot yet be resolved.
5. **Expired:** No longer useful or valid.

Implement valid lifecycle transitions through a centralized lifecycle service.

Examples:

- Candidate → Active
- Active → Superseded
- Active → Disputed
- Active → Expired
- Disputed → Active, when evidence resolves the conflict

Important rules:

- Do not automatically activate every extracted memory.
- Explicitly requested `save_memory` operations remain active by default.
- Automatically extracted memories start as candidates by default.
- High-confidence deterministic facts may be auto-activated through configurable, evidence-based policies.
- LLM confidence alone must never authorize automatic activation.
- Do not silently delete or overwrite older information.
- Preserve historical versions and transactionally consistent lifecycle transitions.
- Keep relationships between replaced or related memories.
- Retain provenance for every transition.
- Avoid treating temporary task information as permanent project knowledge.

Implement configurable expiration policies based on memory category, memory type and relevance. Expiration changes lifecycle status and must not physically delete the record.

### Deletion and retention semantics

Expiration, supersession, user deletion and administrative purge are distinct operations:

- **Expiration:** Mark information as no longer current or useful while retaining its historical record.
- **Supersession:** Preserve older knowledge and link it to replacement knowledge.
- **User deletion:** Remove information from active retrieval immediately and follow a documented retention and permanent-deletion policy.
- **Administrative purge:** Permanently remove eligible records and associated retained data according to the retention policy.

Record user deletion with separate metadata (deleted timestamp, actor/reason and purge eligibility) rather than confusing it with expiration or supersession. Preserve the existing `DELETE` API contract where possible, including its HTTP `204` response, but define deletion semantics explicitly. User-deleted memories must be excluded from active and ordinary specialized retrieval while retained records remain available only for policy-governed administration until purged.

Centralize status transitions, version snapshots, transition history, revision increments and provenance preservation in the lifecycle service. Protect updates with optimistic locking or an equivalent concurrency mechanism and return an appropriate conflict response for stale updates.

---

# 6. Automatic Memory Extraction

Implement an extraction pipeline that processes project events and identifies useful knowledge.

The pipeline should:

1. Collect new events.
2. Group related events into meaningful development activities.
3. Identify potentially useful information.
4. Classify information as working, semantic, or episodic.
5. Extract structured memory candidates.
6. Validate the extracted information.
7. Detect duplicates and existing related memories.
8. Identify potential conflicts.
9. Save validated results with provenance.

### Activation and extraction quality controls

- Explicitly requested `save_memory` operations remain active by default.
- Automatically extracted memories start as candidates by default.
- Configurable auto-activation is allowed only for high-confidence deterministic facts supported by reliable source evidence.
- Never activate a memory solely because an LLM reports a high confidence score.

Before activating or proposing a memory candidate, evaluate:

1. Is the information useful for future development?
2. Is it supported by actual source evidence?
3. Is it specific to the correct project?
4. Is it already represented by an existing memory?
5. Is it temporary working information or durable knowledge?
6. Is it an explicit user-confirmed fact or an AI-generated inference?

Preserve whether information is user-confirmed or inferred in memory metadata.

### Durable processing

Event extraction must use persistent processing state and retryable jobs rather than unreliable fire-and-forget tasks. Event recording must remain independent from extraction completion: an extraction failure must never fail the original event-recording operation. See the durable processing requirements in Section 12.

### Extraction strategies

Use two approaches:

**A. Deterministic extraction**

Use explicit tool calls, structured events, known event types, and rule-based processing.

This must work without an LLM.

**B. LLM-assisted extraction**

Optionally use a local or configurable LLM to identify meaningful information from unstructured event payloads.

The LLM must return structured output validated through Pydantic schemas.

Never trust raw LLM output directly.

Validate:
- Memory content
- Category
- Confidence
- Importance
- Project identity
- Source event references
- Existing memory relationships

LLM extraction should be optional and disabled by default. MemSync must continue working when no LLM provider is configured or when the LLM is unavailable, falling back gracefully to deterministic processing.

Implement a provider-independent LLM interface. Support Ollama as the first documented local provider, while allowing future OpenAI-compatible providers. Keep expensive LLM processing explicit or background-based rather than executing it synchronously inside agent hooks.

Avoid unnecessary external API dependencies. Prefer local inference where supported. Never make external APIs or Ollama mandatory for core MemSync operation.

Make processing idempotent using extraction groups, processing runs and outcomes. Reprocessing the same event group must not create duplicate memories or duplicate provenance.

---

# 7. Provenance and Confidence

Every extracted memory must retain its origin.

Store or associate:

- Project UUID
- Source event IDs
- Source session ID
- Source agent
- Creation timestamp
- Extraction method
- Confidence score
- Importance score
- Memory category
- Lifecycle status
- Version information
- Whether the information is explicit/user-confirmed, deterministically extracted or LLM-inferred

Support multiple source events per memory through a provenance/evidence relationship while preserving existing single-source fields for Phase 1 compatibility.

Confidence and importance must be separate concepts.

For example:

- Confidence: How reliable is the information?
- Importance: How useful is the information for future development?

Do not assign high confidence merely because an LLM generated a statement.

Support traceability from a retrieved memory back to its original evidence.

---

# 8. Hybrid Memory Retrieval

Replace basic retrieval with a hybrid search system combining:

1. PostgreSQL structured queries.
2. PostgreSQL Full-Text Search.
3. pgvector semantic similarity.

### A. Structured retrieval

Use metadata filters such as:

- project UUID
- memory category
- lifecycle status
- source agent
- timestamps
- importance
- memory relationships

### B. Full-Text Search

Use PostgreSQL full-text search to find exact terms and relevant keyword matches.

### C. Semantic Search and Embedding Compatibility

Use pgvector embeddings to retrieve memories with similar meanings even when the wording differs.

Embedding generation must be configurable through a provider-independent interface.

- Preserve the existing PostgreSQL `vector(1536)` column for Phase 2.
- Do not introduce dynamic dimension handling or multiple vector-storage architectures unnecessarily in Phase 2.
- Store embedding provider and model identity alongside embedding metadata.
- Validate embedding dimensions before database insertion.
- Compare vectors only when they belong to the same compatible embedding provider/model space.
- Never compare vectors from different embedding models merely because they have the same dimensions.
- Keep semantic retrieval disabled until a compatible embedding provider is configured.
- Support deterministic test providers.
- Design the embedding storage abstraction so future dimension changes can be introduced through explicit migrations and re-embedding.
- Support Ollama as the first documented local embedding provider, with a provider interface that allows future OpenAI-compatible implementations.
- Do not require a paid external embedding API; keep embedding providers disabled by default and never mandatory.

### D. Hybrid Ranking

Combine retrieval signals into a configurable ranking mechanism.

Consider:

- Keyword relevance
- Semantic similarity
- Memory importance
- Confidence
- Recency
- Memory category
- Lifecycle status
- Project relevance

Use active memories by default.

Candidate, disputed, superseded, and expired memories should not be treated as ordinary active knowledge. Allow specialized retrieval when explicitly requested.

Deduplicate overlapping search results. Use bounded candidate retrieval and pagination where required.

Do not let recency alone override stronger evidence or more important stable project facts.

### E. Retrieval Caching

Implement project-revision-keyed retrieval caching with a configurable TTL.

- Cache keys must include the project revision, query/filter set and relevant retrieval configuration.
- Increment the project revision inside the same database transaction as every memory-affecting write, lifecycle transition, consolidation, deletion, conflict resolution or embedding update.
- Invalidate relevant caches after commit and ensure other processes detect revision changes through PostgreSQL.
- Ensure invalidation remains reliable when database transactions fail or roll back; a rolled-back write must not leave a stale revision or cache entry.
- Never return stale memories after updates.

---

# 9. Context Assembly

Implement a context assembly engine.

Its responsibility is to retrieve the most useful memories and organize them into a compact context package for an AI coding agent.

The assembled context should have layers:

**Layer 1 — Project Overview**
- Project description
- Technology stack
- Architecture
- Important project constraints

**Layer 2 — Relevant Long-Term Knowledge**
- Semantic memories
- Architectural decisions
- Coding conventions
- Important implementation details

**Layer 3 — Current Working Context**
- Current task
- In-progress work
- Outstanding issues
- Relevant recent activity

**Layer 4 — Historical Context**
- Relevant past fixes
- Important development decisions
- Related episodic memories

Requirements:

- Configurable hard token budget enforced by the assembler, not merely estimated.
- Configurable token counting with a documented deterministic fallback when a tokenizer is unavailable.
- Relevance-based selection.
- Deduplication.
- Priority-based ordering.
- Compact summaries.
- Source references and provenance.
- Project isolation.
- Bounded output.

Do not return the entire memory database to the agent.

The output should be a compact, structured context package.

Preserve the existing `get_project_context` response contract while using the new retrieval engine internally. Introduce a separate assembled-context response contract for the layered package. Use the assembled context for supported agent context-injection hooks, while enforcing the configured hard budget and any hook output limits.

The same context assembly logic should be reusable through MCP and the HTTP API.

---

# 10. Conflict Detection and Resolution

Implement conflict detection between newly extracted information and existing memories.

Example:

Existing memory:
"Backend uses Flask."

New information:
"Backend has been migrated to FastAPI."

MemSync should:

1. Detect the conflict.
2. Identify both memories.
3. Compare their provenance and timestamps.
4. Preserve both versions.
5. Determine whether there is sufficient evidence to update the active memory.
6. Mark the older memory as superseded if the change is verified.
7. Otherwise, mark the conflicting information as disputed.

Never silently overwrite important memories.

Use evidence-based resolution rather than simply trusting the newest statement.

Implement optimistic locking or equivalent concurrency protection to prevent concurrent updates and conflict resolutions from overwriting each other. Provide optional expected-version parameters in update operations and return appropriate conflict responses for stale writes.

---

# 11. Memory Deduplication and Consolidation

Implement memory deduplication and consolidation.

Examples:

- "Backend uses FastAPI."
- "The server is built with FastAPI."
- "FastAPI is used for backend development."

These may represent the same knowledge.

MemSync should identify duplicate or highly overlapping memories.

Consolidation should:

1. Identify related memories.
2. Compare semantic and textual similarity.
3. Preserve source evidence.
4. Generate a consolidated representation when appropriate.
5. Maintain relationships to original memories.
6. Preserve version history.
7. Avoid losing meaningful distinctions.

Do not merge memories solely because they have similar wording or semantic similarity. Consolidation must combine only compatible knowledge, union source evidence, create appropriate memory relationships, preserve original memory records and versions, and maintain provenance. Preserve distinctions between different decisions, contexts and time periods.

Protect concurrent consolidation, updates and conflict resolutions through optimistic locking or equivalent concurrency controls.

---

# 12. Memory Management and Performance

Implement:

- Efficient database queries.
- Appropriate indexes.
- Pagination where required.
- Project-revision-keyed retrieval caching.
- Transaction-safe cache invalidation after every memory-affecting write, lifecycle transition, consolidation, deletion or embedding update.
- Idempotent event processing.
- Durable background processing for extraction.
- Optimistic locking for concurrent memory updates and conflict resolutions.
- Configurable expiration, retention, cleanup and administrative purge policies.

Avoid unnecessary database scans and loading the complete memory collection into application memory.

The system should remain practical on a low-resource local development machine.

PostgreSQL remains the persistent source of truth.

### Durable processing mechanism

Implement extraction processing as a lightweight, persistent, retryable PostgreSQL-backed job or outbox mechanism. Do not introduce Redis, Kafka, or another distributed queue unless a demonstrated requirement justifies it.

Persist and track at least:

- Pending status.
- Processing status.
- Completed status.
- Failed status.
- Retry count.
- Last error (redacted and bounded).
- Next retry time.
- Processing timestamps.
- Worker ownership/lease information.

Requirements:

- Persist processing state so unfinished work survives application restarts.
- Enqueue extraction work transactionally with the related event, while keeping event-recording success independent from extraction completion.
- Claim jobs using concurrency-safe PostgreSQL locking (for example `FOR UPDATE SKIP LOCKED`) and leases so multiple workers cannot process the same job concurrently.
- Recover jobs stuck in processing after a worker crashes or a lease expires.
- Make retries safe, bounded and idempotent using extraction groups, runs and outcomes.
- Apply an explicit failure policy after retry exhaustion.
- Run lightweight deterministic processing after event commit through a failure-isolated mechanism; expensive LLM processing must remain explicit or background-based and must not run synchronously inside agent hooks.
- Never allow extraction or job-processing failures to fail the original event-recording operation.

### Cache invalidation safety

- Increment the project memory revision inside the same transaction as memory-affecting writes.
- Roll back the revision together with a failed transaction so caches are never invalidated for writes that did not commit.
- Invalidate local caches after commit and ensure other processes compare the database revision rather than relying only on process-local invalidation.

---

# 13. Agent Integration and Automatic Usage

Our current integration testing has successfully connected OpenCode to MemSync through MCP.

The test project is:

- Project name: `notes`
- Project UUID: `f141cfb4-39dc-4d0c-9987-d905aa28c777`
- Root: `/home/aryan/notes`

A memory has already been saved and retrieved successfully through OpenCode.

Important product requirement:

Users should not need to manually mention MemSync in every prompt.

Implement an integration strategy with three levels:

### Level 1 — MCP Availability

Expose the existing MemSync tools to connected agents.

### Level 2 — Agent Instructions

Provide project-level instructions that encourage agents to:

- Retrieve relevant context at the beginning of a task.
- Use retrieved context while implementing changes.
- Save important architectural decisions.
- Record significant implementation changes.
- Save important bug fixes and solutions.
- Update outdated memories when decisions change.
- Avoid saving temporary or irrelevant information.

Provide reusable instruction templates for supported agents.

For OpenCode, document and support its project-level `opencode.json` MCP configuration and `AGENTS.md` instructions. Implement safe, non-destructive installation and configuration merging so user-defined configuration is not overwritten. Verify actual OpenCode capabilities and supported lifecycle mechanisms before implementing any hooks; do not assume MCP connectivity automatically causes tool calls.

Provide reusable instruction templates for OpenCode, Claude Code and Codex. They should instruct agents to:

- Retrieve relevant project context at the beginning of a task.
- Use existing knowledge while planning and implementing changes.
- Save important architectural decisions.
- Capture significant implementation changes.
- Record important bug fixes and solutions.
- Avoid saving temporary or irrelevant information.
- Update outdated knowledge when decisions change.

Do not assume that connecting an MCP server automatically makes the agent call its tools.

### Level 3 — Lifecycle Hooks

Where supported, implement automatic operations through agent lifecycle hooks.

Examples:

- Session start → retrieve assembled project context.
- Task completion → capture important changes.
- Session end → trigger extraction and persistence of relevant knowledge.

Hooks must use the existing universal event architecture.

For Claude Code and Codex, extend existing supported hooks to use assembled context and trigger extraction at supported lifecycle points while respecting actual hook execution limits and timeouts. Keep expensive LLM processing out of synchronous hooks. Hooks must fail gracefully without interrupting normal agent operation.

Do not invent unsupported lifecycle events. Respect each agent's actual integration capabilities.

For agents without suitable hooks, provide MCP and instruction-based integration.

The core memory engine must remain independent of agent-specific integrations.

---

# 14. Optional LangGraph Integration

LangGraph may be used selectively for complex workflows such as:

- Multi-stage extraction.
- Complex conflict analysis.
- Memory consolidation.
- Multi-step context preparation.

However:

- LangGraph is optional.
- Do not make it a mandatory dependency for basic memory operations.
- Do not use LangGraph as the database or persistence layer.
- PostgreSQL remains the source of truth.
- Deterministic workflows must remain available without LangGraph.

Prefer simple Python services and functions when they are sufficient.

---

# 15. API, MCP, and CLI Requirements

Preserve all existing Phase 1 contracts.

Extend the existing API and MCP interfaces where needed.

Preserve the original five MCP tools and their existing input/output contracts. Add new MCP tools rather than replacing existing ones, and update MCP tool verification to verify required tools as an additive set. Preserve existing API response compatibility.

The following capabilities should be accessible through appropriate interfaces:

- Retrieve assembled project context.
- Search memories using hybrid retrieval.
- Save or update memories.
- Retrieve memory details and provenance.
- Record project events.
- Process pending extraction jobs and inspect processing state.
- Inspect memory lifecycle status.
- Detect, inspect and resolve conflicts.
- Consolidate related memories.
- Inspect deletion/retention state and perform administrative purge where authorized.
- Inspect recent project activity.

Avoid creating duplicate implementations for MCP and HTTP.

Both interfaces should call the same underlying service layer.

The CLI should support useful administrative operations, following existing CLI conventions:

- Inspecting memory statistics.
- Listing and filtering memories by category or status.
- Triggering extraction and processing pending jobs.
- Inspecting disputed memories.
- Resolving conflicts.
- Running consolidation.
- Inspecting project context and deletion/purge status.

---

# 16. Privacy and Reliability

MemSync must remain local-first.

Requirements:

- PostgreSQL is the source of truth.
- Do not transmit project data to external services by default.
- LLM and embedding providers must be optional, disabled by default, and configurable. Implement provider-independent interfaces with Ollama as the first documented local implementation; future OpenAI-compatible providers are allowed but never mandatory.
- Never expose secrets, passwords, API keys, or sensitive environment variables in extracted memories.
- Apply redaction before every extraction, memory creation, update and persistence path.
- Maintain project-level isolation.
- Preserve provenance, historical versions and transactionally consistent lifecycle transitions.
- Distinguish expiration, supersession, user deletion and administrative purge, and follow the documented retention and permanent-deletion policy.
- Ensure embedding provider/model identity is retained and incompatible vector spaces are never compared.
- Ensure retrieval cache invalidation is transaction-safe and does not leak stale memories after failed writes.
- Handle database failures and unavailable LLM/embedding providers gracefully.
- Ensure event processing is durable, persistent, retryable and idempotent.

Do not add cloud synchronization, hosted memory storage, or multi-user team features.

---

# 17. Testing Requirements

Write comprehensive tests for all new functionality and run them against real PostgreSQL.

### Extraction and processing tests
- Event grouping by project, session, activity and known event types.
- Deterministic extraction.
- LLM structured-output validation with deterministic test providers.
- Invalid extraction output.
- Missing or incomplete evidence and incorrect project identity.
- Duplicate extraction and idempotent reprocessing of an event group.
- Extraction without an LLM provider and graceful fallback when a provider is unavailable.
- Explicit activation policy: explicit saves active, extracted memories candidates, evidence-based deterministic auto-activation, and no LLM-confidence-only activation.
- Durable job enqueueing, claiming, retries, bounded failure policy, lease recovery, restart persistence and prevention of concurrent duplicate processing.
- Event recording succeeds independently of extraction/job failure.

### Classification tests
- Working memory.
- Semantic memory.
- Episodic memory.
- Backfill classification of existing Phase 1 memories.

### Lifecycle and deletion tests
- Candidate activation.
- Active memory supersession.
- Disputed memories.
- Expiration.
- Version preservation and transition provenance.
- Optimistic locking and stale-update conflict responses.
- Transactional consistency of failures.
- Distinct expiration, supersession, user deletion and administrative purge semantics.
- Deleted memories excluded from active/ordinary retrieval; retention policy and permanent purge behavior.

### Retrieval tests
- Structured retrieval.
- Full-text retrieval.
- Semantic retrieval with compatible embeddings.
- Embedding dimension validation and provider/model compatibility checks.
- Hybrid ranking.
- Active-by-default retrieval and explicit specialized retrieval of other statuses.
- Project isolation.
- Deduplication.
- Pagination and bounded candidate retrieval.
- Token-budget enforcement for context assembly.
- Retrieval cache behavior and transaction-safe invalidation after writes, rollbacks and embedding updates.

### Conflict tests
- Identical information.
- Contradictory information.
- Verified updates.
- Unresolved/disputed conflicts.
- Conflict resolution and concurrency protection.
- LLM-assisted conflict proposals validated before use.

### Consolidation tests
- Duplicate detection.
- Related-memory grouping.
- Evidence union and preservation.
- Version and original-memory preservation.
- Preservation of distinct decisions, contexts and time periods.
- Refusal to merge solely on lexical or semantic similarity.

### Interface and integration tests
- FastAPI, including preservation of existing contracts.
- MCP tools, including preservation of the original five tools and additive new tools.
- CLI operations.
- Agent instruction templates and safe configuration merging.
- Supported Claude Code and Codex lifecycle hooks with assembled context and extraction triggering.
- OpenCode configuration/instruction support and verification of supported lifecycle capabilities.
- Redaction across extraction, memory writes and persistence paths.
- Database migrations from a populated Phase 1 schema to head, backfill correctness, preserved relationships and supported rollback behavior.
- Existing Phase 1 functionality and acceptance workflows.

Use a test database and deterministic/local provider stubs so ordinary automated tests do not rely on external LLM or embedding services. Test integration with the registered Notes project when available.

---

# 18. Implementation Strategy — Milestones

Implement Phase 2 incrementally through the milestones below. Do not start by generating all code at once. Each milestone must be independently reviewable and leave the test suite green. For every milestone:

- Explain what is being changed.
- Preserve existing working functionality and public contracts.
- Add or update tests.
- Run relevant tests and fix regressions.
- Update documentation where behavior or configuration changes.
- Do not start the next milestone until the current milestone's exit criteria pass.

## Milestone 1 — Baseline Audit and Test Gate

**Scope**
- Inspect the complete repository: services, schemas, models, migrations, API, MCP, CLI, hooks and integrations.
- Run the existing Phase 1 test suite against real PostgreSQL and record the baseline.
- Identify incomplete Phase 1 functionality and any existing contract constraints.
- Confirm the implementation sequence and required database changes.

**Deliverables**
- Baseline test result.
- Short audit and gap report.
- No feature code or schema changes.

**Exit criteria**
- Existing Phase 1 tests pass (or any pre-existing failure is documented before changes).
- Architectural constraints and existing MCP/API/CLI contracts are understood.

## Milestone 2 — Phase 2 Schema Foundation and Backfill

**Scope**
- Add new Alembic revisions without modifying `0001_initial_schema`.
- Add memory categories, lifecycle statuses, confidence, importance, extraction method, user-confirmed/inferred metadata, source session, embedding provider/model identity and optimistic lock version.
- Add memory evidence, lifecycle transition history, deletion/retention/purge metadata, project memory revision and full-text search vector/index.
- Add OpenCode agent seed where required.
- Backfill existing memories and versions sensibly:
  - `task` → working
  - `bugfix` → episodic
  - durable architectural/technical knowledge → semantic
  - explicitly saved memories → active
- Preserve existing columns, relationships, versions and provenance; record backfill provenance conservatively.

**Tests**
- Upgrade from a populated Phase 1 schema to head.
- Verify existing rows and relationships remain intact.
- Verify backfilled classification/status and backfill provenance.
- Verify supported rollback behavior.
- Confirm existing Phase 1 services and API contracts still work with migrated schema.

**Exit criteria**
- Migrations apply cleanly to an existing populated Phase 1 database.
- Existing and new schema/model tests pass.
- No Phase 1 data or contract is broken.

## Milestone 3 — Lifecycle Service, Versioning and Optimistic Locking

**Scope**
- Implement a centralized lifecycle service owning valid transitions, version snapshots, transition history, revision increments and provenance preservation.
- Implement `candidate`, `active`, `superseded`, `disputed`, `expired` transitions.
- Add optional expected-version parameters to updates and stale-write conflict handling.
- Ensure lifecycle operations are transactionally consistent and apply redaction before persistence.

**Tests**
- Valid and invalid transitions.
- Version history and transition provenance.
- Concurrent updates and stale-version conflict responses.
- Transaction rollback consistency.
- Existing memory CRUD compatibility.

**Exit criteria**
- All lifecycle operations go through the service.
- Concurrent update tests demonstrate no lost updates.
- Existing memory behavior remains compatible.

## Milestone 4 — Expiration, Deletion, Retention and Purge

**Scope**
- Implement configurable expiration policies that change status without physical deletion.
- Implement user deletion with separate deletion metadata and immediate exclusion from active/ordinary retrieval.
- Preserve existing `DELETE` API compatibility where possible, including HTTP `204`.
- Implement documented configurable retention and administrative permanent purge.
- Distinguish expiration, supersession, user deletion and purge in audit records.

**Tests**
- Expiration policy behavior.
- User-deleted memories absent from active and specialized retrieval.
- Retention eligibility and administrative purge.
- Deletion audit/version preservation.
- Existing API response compatibility.

**Exit criteria**
- All four operations are behaviorally and auditably distinct.
- Deletion/retention policy is documented and tested.
- No accidental permanent deletion occurs during expiration or user deletion.

## Milestone 5 — Durable Processing Job/Outbox Foundation

**Scope**
- Add the PostgreSQL-backed processing job/outbox schema and migration.
- Implement job states: pending, processing, completed, failed.
- Track attempts, retry count, last redacted error, next retry time, processing timestamps and worker lease/ownership.
- Implement concurrency-safe claiming using PostgreSQL locking/leases, stale-lease recovery and bounded retries.
- Ensure job enqueueing can be transactional with domain writes while processing runs in separate transactions.
- Ensure job processing survives application restarts.

**Tests**
- Enqueue and claim lifecycle.
- Multiple workers cannot process the same job concurrently.
- Retry/backoff and failure policy.
- Lease expiry recovery after simulated crash.
- Restart persistence and idempotent retries.
- Failure isolation from the original domain transaction.

**Exit criteria**
- Processing state is durable across restarts.
- Concurrent workers and failed attempts behave safely and predictably.
- No Redis/Kafka or external queue is required.

## Milestone 6 — Deterministic Event Grouping and Extraction

**Scope**
- Add event groups, group membership, extraction runs and outcomes schema.
- Implement grouping by project, session, activity and known event types.
- Implement deterministic classification and candidate extraction without an LLM.
- Enqueue extraction work transactionally with event recording.
- Trigger lightweight deterministic processing after commit through a failure-isolated path.
- Create extracted candidates by default; keep explicit `save_memory` active.
- Implement configurable evidence-based deterministic auto-activation; never activate solely from LLM confidence.
- Apply extraction quality checks: usefulness, evidence, project identity, duplication, temporality and explicit-vs-inferred provenance.

**Tests**
- Event grouping.
- Working, semantic and episodic classification.
- Deterministic extraction.
- Idempotent reprocessing of the same event group.
- Candidate vs explicit-active behavior and auto-activation policy.
- Missing/incomplete evidence and project mismatch rejection.
- Redaction before persistence.
- Event recording success despite extraction/job failure.

**Exit criteria**
- Recorded events reliably become candidates or validated outcomes without duplicate extraction.
- Deterministic extraction works with no provider configured.
- Event recording is unaffected by extraction failures.

## Milestone 7 — Optional Provider Interfaces and LLM Extraction

**Scope**
- Implement provider-independent LLM interface.
- Add Ollama as the first documented local implementation; allow future OpenAI-compatible providers.
- Keep providers optional and disabled by default.
- Define strict Pydantic structured-output schemas.
- Validate memory content, category, confidence, importance, project identity, evidence references and relationships.
- Verify referenced projects/events exist and belong to the correct project before acceptance.
- Route expensive LLM extraction through durable jobs, never synchronously inside hooks.
- Fall back gracefully to deterministic processing when the LLM is unavailable.

**Tests**
- Structured output validation and invalid output rejection.
- Missing/incomplete evidence and mismatched source/project references.
- Deterministic test provider for LLM extraction.
- Unavailable provider fallback.
- LLM output cannot bypass activation/evidence policies.
- Retry and failure behavior through the durable job worker.

**Exit criteria**
- Core functionality works without Ollama or any LLM provider.
- LLM-generated data is untrusted until fully validated.
- Provider failures do not block deterministic processing or event recording.

## Milestone 8 — Deduplication, Conflict Detection and Resolution

**Scope**
- Normalize memory content for comparison.
- Implement exact/near-duplicate detection using lexical, PostgreSQL FTS and compatible semantic similarity where available.
- Add conflict records and relationships.
- Implement deterministic contradiction rules and optional validated LLM assistance.
- Preserve both sides of conflicts, mark unresolved conflicts disputed, and supersede older memories only on sufficient verified evidence.
- Implement conflict inspection/resolution services with optimistic concurrency protection.
- Never overwrite historical information silently.

**Tests**
- Identical and near-duplicate information.
- Contradictory statements.
- Verified updates and unresolved/disputed conflicts.
- Evidence/provenance comparison and timestamps.
- Concurrent conflict resolution.
- LLM-assisted conflict proposals accepted only after validation.
- Preservation of both memories and historical versions.

**Exit criteria**
- Duplicates and conflicts are detected without destructive overwrites.
- Unresolved conflicts remain inspectable and protected.
- Concurrent resolutions cannot overwrite each other.

## Milestone 9 — Memory Consolidation

**Scope**
- Implement consolidation of compatible knowledge with evidence union.
- Create relationships between consolidated and original memories.
- Preserve original memory records, versions and provenance.
- Require compatible subject/category/context; never merge solely on wording or semantic similarity.
- Preserve distinctions between different decisions, time periods and contexts.
- Protect consolidation with optimistic locking/concurrency controls and revision increments.
- Integrate consolidation outcomes with caching invalidation.

**Tests**
- Duplicate detection and related-memory grouping.
- Evidence union and preservation.
- Original record/version preservation.
- Refusal to merge similar wording with different context/decision/time.
- Concurrent consolidation protection.

**Exit criteria**
- Consolidation is non-destructive and provenance-preserving.
- No unsafe similarity-only mergers occur.
- Retrieval/cache state remains consistent after consolidation.

## Milestone 10 — Hybrid Retrieval and Embedding Compatibility

**Scope**
- Implement structured SQL filters, PostgreSQL FTS and pgvector candidate retrieval.
- Implement configurable ranking using keyword relevance, semantic similarity, importance, confidence, recency, category, status and project relevance.
- Return active memories by default; permit explicit specialized retrieval of other statuses.
- Add deduplication, bounded candidate retrieval and pagination.
- Implement provider-independent embedding interface with Ollama as first documented local provider and deterministic test providers.
- Preserve `vector(1536)`, validate dimension before insert, store provider/model identity and compare only compatible spaces.
- Keep semantic retrieval disabled until a compatible provider is configured.
- Replace literal-only search internally while preserving existing search/context API and MCP contracts.

**Tests**
- Structured retrieval and filters.
- FTS retrieval.
- Semantic retrieval with compatible test embeddings.
- Dimension validation and provider/model incompatibility exclusion.
- Hybrid ranking, status filtering, project isolation, deduplication and pagination.
- Existing search/memory contracts remain compatible.
- Bounded candidate behavior.

**Exit criteria**
- Hybrid retrieval works end-to-end with real PostgreSQL.
- Semantic retrieval degrades gracefully when unconfigured/unavailable.
- No incompatible embedding spaces are compared.
- Existing public search contracts remain intact.

## Milestone 11 — Retrieval Caching and Performance

**Scope**
- Implement project-revision-keyed retrieval caching with configurable TTL.
- Include query/filter/config fingerprint in cache keys.
- Increment project revision in the same transaction as memory-affecting writes, lifecycle transitions, consolidation, deletion, conflict resolution and embedding updates.
- Invalidate local cache after commit and detect revision changes from PostgreSQL in other processes.
- Ensure rollbacks do not invalidate/modify committed cache state incorrectly.
- Add appropriate indexes and avoid full-table scans/full-memory loads.

**Tests**
- Cache hit/miss and TTL behavior.
- Invalidation after updates, transitions, consolidation, deletion and embedding changes.
- Rollback safety.
- Cross-process/revision visibility behavior.
- Query boundedness and no stale retrieval after writes.

**Exit criteria**
- No stale memories are returned after committed changes.
- Failed transactions leave cache/revision state consistent.
- Retrieval remains practical on a low-resource local machine.

## Milestone 12 — Layered Context Assembly and Hard Token Budgets

**Scope**
- Implement reusable four-layer context assembly:
  1. Project overview
  2. Relevant semantic knowledge
  3. Current working context
  4. Relevant episodic history
- Implement configurable hard token budgets and configurable token counting with documented deterministic fallback.
- Enforce budgets as a hard ceiling, not an estimate.
- Add relevance selection, priority ordering, deduplication, compact summaries, source references and provenance.
- Enforce project isolation and bounded output.
- Preserve existing `get_project_context` response contract while using the new retrieval engine internally.
- Add a separate assembled-context contract and shared service.
- Update supported hook context formatting to use the assembled context.

**Tests**
- Four-layer composition.
- Hard token-budget enforcement, including tiny budgets and missing tokenizer fallback.
- Priority ordering, deduplication and provenance references.
- Project isolation.
- Existing `get_project_context` compatibility.
- Hook formatting budget limits.

**Exit criteria**
- Every context response stays within the configured hard budget.
- Existing context contract remains compatible.
- Context is reusable through shared services without interface-specific logic.

## Milestone 13 — FastAPI and MCP Extensions

**Scope**
- Extend FastAPI and MCP through the shared service layer for:
  - assembled context
  - hybrid search
  - memory details/provenance
  - pending extraction/processing inspection
  - lifecycle status
  - conflict inspection/resolution
  - consolidation
  - deletion/retention and administrative purge where appropriate
- Preserve the original five MCP tools and their input/output contracts.
- Add new MCP tools additively.
- Update MCP verification to validate required tools as an additive set.
- Preserve existing API response compatibility and error mapping.
- Keep tool errors structured, readable and secret-free.

**Tests**
- API endpoint integration and compatibility.
- MCP tool contracts for original five plus new tools.
- Additive tool verification.
- Project isolation and failure mapping.
- Shared service usage (no duplicated business logic).

**Exit criteria**
- API and MCP expose Phase 2 capabilities through shared services.
- Original MCP/API contracts continue working.
- No secret leakage in validation or database errors.

## Milestone 14 — CLI Administration and Diagnostics

**Scope**
- Extend CLI following existing Typer conventions for:
  - memory statistics
  - listing/filtering by category/status
  - extraction processing and pending job status
  - disputed memory inspection
  - conflict resolution
  - consolidation
  - assembled context inspection
  - deletion/retention/purge administration where appropriate
- Add useful diagnostics for migration/provider/configuration states.
- Preserve existing CLI commands and behavior.

**Tests**
- CLI commands against real PostgreSQL.
- Filtering, extraction trigger, conflict/consolidation workflows and context inspection.
- Error handling without secrets/tracebacks.
- Existing CLI regression coverage.

**Exit criteria**
- All administrative operations call shared services.
- Existing CLI commands remain compatible.
- Failures produce actionable, credential-free messages.

## Milestone 15 — Instruction Templates and OpenCode Integration

**Scope**
- Add reusable instruction templates for OpenCode, Claude Code and Codex covering context retrieval, usage, saving decisions, capturing changes/fixes, avoiding noise and updating outdated knowledge.
- Support OpenCode project-level `opencode.json` MCP configuration and `AGENTS.md` instructions.
- Implement safe, non-destructive installation/merging without overwriting user configuration.
- Verify actual OpenCode capabilities and supported lifecycle mechanisms before adding hooks.
- Document setup and limitations; do not assume MCP connectivity causes automatic tool calls.

**Tests**
- Template presence/content and safe merging/idempotency.
- Existing user config preservation and rollback on failure.
- OpenCode project configuration/instruction behavior.
- No unsupported hook assumptions.

**Exit criteria**
- Users can install/use reusable instructions safely for all three agents.
- OpenCode can connect via project configuration and documented instructions.
- No user-defined configuration is overwritten.

## Milestone 16 — Claude Code and Codex Hook Enhancements

**Scope**
- Extend existing supported hooks to inject assembled context at session start.
- Trigger lightweight deterministic extraction through durable jobs at supported lifecycle points.
- Respect actual hook execution limits/timeouts and keep expensive LLM processing out of synchronous hooks.
- Keep hook failures non-blocking and diagnostic output secret-free.
- Preserve universal event architecture and existing hook contracts.

**Tests**
- Hook context injection uses assembled context and respects budget.
- Hook-triggered extraction is enqueued/processed within timeout constraints.
- Failure handling is graceful and non-blocking.
- Existing adapter/hook config tests remain green.
- No raw transcripts/terminal output are captured.

**Exit criteria**
- Supported hooks improve automatic context/extraction without blocking agents.
- Hooks remain agent-specific adapters over universal services.
- Existing Claude/Codex integration behavior is preserved.

## Milestone 17 — End-to-End Verification, Migration Matrix and Documentation

**Scope**
- Run the complete existing and new test suite against real PostgreSQL.
- Verify migrations from a populated Phase 1 database to head, including backfill, preserved relationships and supported rollback.
- Verify all Phase 1 acceptance workflows still pass.
- Test durable processing retries/restarts/leases/concurrent workers.
- Test integration with the registered Notes project when available:
  - Project UUID: `f141cfb4-39dc-4d0c-9987-d905aa28c777`
  - Project root: `/home/aryan/notes`
- Update README documentation covering architecture, configuration, providers, workflows, lifecycle/deletion behavior, integrations and limitations.
- Audit every Phase 2 acceptance criterion and record verification evidence.

**Tests**
- Full regression suite.
- End-to-end API, MCP, CLI, hook and worker workflows.
- Migration upgrade/rollback with real Phase 1 data.
- Provider-unavailable and low-resource behavior.
- Cross-agent memory sharing and OpenCode retrieval when possible.

**Exit criteria**
- All Phase 2 acceptance criteria are verified through tests or documented integration evidence.
- No Phase 1 regression remains.
- Documentation matches implemented behavior and limitations.
- Only then mark Phase 2 complete.

---

# 19. Acceptance Criteria

Phase 2 is considered complete when:

1. MemSync automatically processes recorded development events into memory candidates through durable, persistent, retryable and idempotent PostgreSQL-backed processing. Processing survives restarts, prevents duplicate concurrent work and never causes event recording to fail.
2. Memories are correctly classified as working, semantic, or episodic.
3. The lifecycle supports candidate, active, superseded, disputed, and expired states with valid, provenance-preserving transitions.
4. Every extracted memory has traceable multi-source provenance and records whether information is explicit/user-confirmed, deterministic or LLM-inferred.
5. Deterministic extraction works without an LLM, including event grouping and idempotent reprocessing.
6. Optional LLM extraction uses a provider-independent interface, validates structured output, is disabled by default, supports Ollama as the first documented local provider and falls back gracefully when unavailable.
7. Hybrid retrieval combines SQL filters, PostgreSQL FTS, and pgvector semantic retrieval where a compatible embedding provider is configured.
8. Embeddings retain provider/model identity, validate dimensions, never compare incompatible embedding spaces and preserve the existing `vector(1536)` schema.
9. Retrieval ranks, deduplicates, supports pagination/bounded candidates, filters lifecycle statuses appropriately and enforces retrieval/context token budgets.
10. Context assembly produces compact layered project context with a hard enforced token budget, configurable token counting and documented fallback.
11. Conflicts are detected without silently overwriting existing knowledge, preserve both sides and can be resolved only on sufficient evidence.
12. Consolidation preserves original evidence, memory records and version history and does not merge solely because of wording or semantic similarity.
13. Concurrent updates, conflict resolutions and consolidation are protected by optimistic locking or equivalent controls.
14. Expiration, supersession, user deletion and administrative purge are distinct, documented operations with appropriate retention behavior and existing API compatibility where possible.
15. Retrieval caching is project-revision-keyed, TTL-configurable and invalidated transaction-safely after writes without leaking stale memories.
16. Existing MCP tools, API contracts, CLI commands and Phase 1 functionality continue working.
17. New API, MCP and CLI functionality is available through shared services, with the original five MCP tools preserved and new tools added additively.
18. Agent integrations can retrieve context and capture supported events with minimal user intervention, using assembled context and respecting hook limits.
19. OpenCode can retrieve the same persistent project memory successfully using safe `opencode.json` and `AGENTS.md` integration.
20. The system works without mandatory external LLM, embedding or Ollama services; all providers remain optional and disabled by default.
21. All tests pass and database migrations work from a populated Phase 1 schema to head, with backfill and rollback behavior verified where supported.
22. Documentation covers architecture, configuration, providers, lifecycle/deletion behavior, workflows, integrations and limitations.

---

# 20. Confirmed Phase 2 Architectural Decisions

These decisions are part of the Phase 2 design. Do not repeatedly ask for confirmation or replace them with simpler alternatives during implementation unless an actual technical incompatibility is discovered.

### Decision 1 — Embedding Dimension

**Keep 1536 for Phase 2.**

- Preserve the existing `vector(1536)` schema.
- Implement provider-independent embedding interfaces.
- Store provider and model identity.
- Validate dimensions and embedding compatibility.
- Keep semantic retrieval disabled until a compatible provider is configured.
- Support future explicit migrations and re-embedding if dimensions change.
- Do not introduce dynamic dimension handling or multiple vector-storage architectures unnecessarily in Phase 2.

Reason: This preserves compatibility while allowing future embedding-provider evolution.

### Decision 2 — Memory Activation

**Candidate by default for automatically extracted memories.**

- Explicitly requested `save_memory` operations remain active by default.
- Automatically extracted memories start as candidates.
- High-confidence deterministic facts may be auto-activated through configurable evidence-based policies.
- LLM confidence alone must not authorize automatic activation.

Reason: Protect memory quality and prevent inferred or speculative information from becoming trusted project knowledge.

### Decision 3 — Expiration and Deletion

**Treat expiration, supersession, user deletion, and administrative purge as distinct operations.**

- Expiration: Mark information as no longer current or useful while retaining its historical record.
- Supersession: Preserve older knowledge and link it to replacement knowledge.
- User deletion: Remove information from active retrieval and follow an explicit deletion and retention policy.
- Administrative purge: Permanently remove eligible records and associated retained data.

Maintain existing API compatibility where possible.

Reason: Historical preservation and user-controlled deletion are different requirements and must not be confused.

### Decision 4 — Local LLM and Embedding Providers

**Implement generic provider interfaces and Ollama as the first documented local provider.**

- Keep provider integrations optional and disabled by default.
- Implement a provider-independent LLM interface.
- Implement a provider-independent embedding interface.
- Support Ollama as the first local implementation.
- Keep deterministic extraction fully functional without Ollama.
- Allow future OpenAI-compatible providers.
- Never make external APIs or Ollama mandatory for core MemSync operation.

Reason: This aligns with the local-first privacy objective while providing a practical local inference option.

---

# 21. Additional Engineering Requirements

The following are mandatory reliability requirements:

1. **Durable processing:** Event extraction must use persistent processing state and retryable jobs, not unreliable fire-and-forget tasks.
2. **Embedding compatibility:** Every embedding must retain provider/model identity, and incompatible embedding spaces must never be compared.
3. **Extraction quality:** Validate usefulness, evidence, project identity, duplication, temporality, and whether information is user-confirmed or inferred before activation.

---

# 22. Explicit Non-Goals

Do not implement these in Phase 2:

- Frontend dashboard.
- Public marketing website.
- Cloud-hosted memory backend.
- Multi-user team synchronization.
- Codebase indexing or repository-wide code intelligence.
- Autonomous coding-agent orchestration.
- Agent-to-agent communication.
- Mandatory LangGraph.
- Mandatory external LLM APIs.
- Mandatory external embedding APIs.
- Mandatory Ollama installation.
- Distributed infrastructure without a demonstrated need.

These belong outside the Phase 2 scope.

---

# 23. Implementation Rules

1. Audit the existing repository before changing code.
2. Present the current Phase 1 status and identify any incomplete functionality.
3. Present the Phase 2 implementation sequence and required database changes.
4. Implement incrementally.
5. Preserve all existing working functionality and public contracts.
6. Use new Alembic migrations for schema changes; never modify an applied migration to add new schema changes.
7. Keep LLM and embedding providers optional.
8. Keep PostgreSQL as the source of truth.
9. Keep agent integrations separate from core memory services.
10. Add tests alongside each implementation step.
11. Run tests and fix regressions before proceeding.
12. Do not introduce unnecessary infrastructure or dependencies.
13. Do not mark functionality complete without verifying it.

---

# 24. Completion Objective

MemSync should become an intelligent, reliable, local-first, agent-independent memory engine that can capture, classify, validate, retrieve, update, and maintain project knowledge across different AI coding agents without requiring users to manually manage their memory every time.

---

# Final Instructions

Work directly within the existing MemSync repository.

Do not start by generating all the code at once.

First audit the repository and present:

1. Current Phase 1 implementation status.
2. Existing architecture and important module locations.
3. Missing functionality required for Phase 2.
4. Database changes required.
5. A step-by-step implementation plan.

After that, implement Phase 2 incrementally.

For every implementation step:

- Explain what is being changed.
- Preserve existing working functionality.
- Write or update tests.
- Run relevant tests.
- Fix regressions before proceeding.
- Update documentation.

Do not mark features complete merely because code has been written. Verify them through tests and actual integration.

**The ultimate goal:** MemSync should evolve from a basic persistent memory store into an intelligent, agent-independent memory engine that automatically captures, organizes, retrieves, and maintains useful project knowledge across AI coding sessions and different coding agents.