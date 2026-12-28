# Project: MemSync — Phase 1 Implementation

You are acting as a senior Python backend engineer and software architect. We are building **MemSync**, a local-first, universal AI coding memory engine.

Your task is to help me implement **Phase 1: Foundation and Basic Shared Memory**.

Do not just provide explanations or a theoretical plan. Work directly with the existing codebase, create and modify files, implement functionality, and run tests.

---

## 1. Product Overview

### Problem

When developers switch between AI coding assistants such as Claude Code and OpenAI Codex, the new assistant does not automatically know what was discussed, implemented, decided, or debugged in the previous assistant.

Developers repeatedly have to explain their project and its context.

### Solution

MemSync provides a shared, persistent memory layer independent of any particular AI coding assistant.

For example:

1. A developer works on a project using Claude Code.
2. MemSync captures useful project events and knowledge.
3. The information is stored in a local PostgreSQL database.
4. The developer switches to Codex.
5. Codex can retrieve relevant project context through MemSync.
6. The developer continues working without explaining everything again.

### Product principles

- Local-first: project data remains on the developer's machine.
- Agent-independent: memory must not depend on one AI coding assistant.
- Model-independent: do not tie the memory engine to one LLM.
- Developer-controlled: users own and manage their memory.
- API optional: basic functionality must work without paid model APIs.
- Efficient: retrieve relevant information rather than injecting entire conversation histories.

**Tagline:** One memory. Every AI coding agent.

---

## 2. Technology Stack

Use the following stack:

| Component | Technology |
|---|---|
| Backend | Python + FastAPI |
| Database | PostgreSQL 17 |
| Vector search | pgvector |
| ORM | SQLAlchemy |
| Migrations | Alembic |
| Validation | Pydantic |
| MCP server | Official Python MCP SDK |
| CLI | Typer |
| Git integration | GitPython or Git CLI |
| Testing | Pytest |
| Database deployment | Docker Compose |
| Frontend | Not required in Phase 1 |

Use clean, modular, maintainable code.

Do not introduce unnecessary frameworks or dependencies.

Do not use SQLite. PostgreSQL is the primary persistent database.

Do not introduce LangGraph in Phase 1. We may consider it in a later phase if complex workflows require it.

---

## 3. Phase 1 Scope

**Objective:** Build a working local memory infrastructure and establish basic Claude Code and Codex integration.

Phase 1 should prioritize reliable data capture, storage, and retrieval over intelligent memory extraction.

Implement the following components.

### A. Project initialization and repository structure

First inspect the existing repository.

If it is empty, establish a clean structure similar to:

```text
MemSync/
│
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   │
│   │   ├── api/
│   │   │   ├── projects.py
│   │   │   ├── sessions.py
│   │   │   ├── events.py
│   │   │   └── memories.py
│   │   │
│   │   ├── core/
│   │   │   ├── config.py
│   │   │   └── logging.py
│   │   │
│   │   ├── database/
│   │   │   ├── connection.py
│   │   │   ├── models.py
│   │   │   └── migrations/
│   │   │
│   │   ├── services/
│   │   │   ├── event_service.py
│   │   │   ├── memory_service.py
│   │   │   ├── project_service.py
│   │   │   └── session_service.py
│   │   │
│   │   ├── agents/
│   │   │   ├── base.py
│   │   │   ├── claude.py
│   │   │   └── codex.py
│   │   │
│   │   └── mcp/
│   │       └── server.py
│   │
│   ├── tests/
│   ├── pyproject.toml
│   └── .env.example
│
├── cli/
│
├── docker-compose.yml
├── README.md
└── .gitignore
```

You may improve this structure when there is a clear architectural reason. Avoid unnecessary abstractions.

### B. PostgreSQL database

Configure PostgreSQL 17 with pgvector using Docker Compose.

Use a persistent Docker volume.

Expose PostgreSQL only on localhost.

Create the initial database schema with these tables:

1. `projects`
2. `agents`
3. `sessions`
4. `events`
5. `memories`
6. `memory_versions`
7. `memory_relations`

Requirements:

- UUID primary keys where appropriate.
- Foreign key relationships.
- Created and updated timestamps.
- Appropriate indexes.
- Unique event identifiers for duplicate prevention.
- JSONB for flexible event payloads.
- Vector column support for future semantic retrieval, but do not make embeddings mandatory in Phase 1.
- Proper transaction handling.
- Alembic migrations.

Create SQLAlchemy models and Pydantic schemas.

Keep database credentials in environment variables. Never hardcode secrets.

### C. Universal event system

Different AI coding agents expose different information.

Create a common event format that all adapters can convert their available information into.

Example:

```json
{
  "event_id": "evt_001",
  "project_id": "project_uuid",
  "session_id": "session_uuid",
  "agent": "claude",
  "event_type": "task_completed",
  "payload": {
    "task": "Implemented JWT authentication",
    "files_changed": [
      "src/auth.js",
      "src/middleware.js"
    ]
  },
  "timestamp": "2026-12-28T10:30:00Z"
}
```

Support useful event types such as:

- session_started
- session_ended
- task_started
- task_completed
- file_modified
- decision_recorded
- error_encountered
- error_resolved
- git_change

Do not capture every terminal output or intermediate interaction.

Capture useful events only, based on information actually available from the agent integration.

Implement:

- Event validation.
- Event normalization.
- Event persistence.
- Duplicate event prevention.
- Project and session association.
- Basic event retrieval.

### D. Basic memory management

Implement basic deterministic memory operations.

Required operations:

- `create_memory`
- `get_memory`
- `update_memory`
- `delete_memory`
- `search_memory`
- `get_project_context`

A memory should contain fields such as:

- ID
- Project ID
- Title
- Content
- Memory type
- Source agent
- Source event
- Created timestamp
- Updated timestamp

For Phase 1, use deterministic/rule-based extraction and explicit memory creation.

Do not build a complex LLM-powered memory extraction pipeline yet.

Memory must be independent of the AI agent that created it.

### E. Agent adapter architecture

Build a common adapter interface.

Each adapter should translate agent-specific information into MemSync's universal event format.

Initially support:

1. Claude Code
2. OpenAI Codex

Important:

- Investigate the currently supported integration mechanisms for each agent.
- Prefer officially supported hooks and MCP integration.
- Do not assume Claude Code and Codex expose identical lifecycle events.
- Do not invent hook names, configuration formats, or payload fields.
- Verify integration details against the available installed versions and official documentation when necessary.
- Keep agent-specific code isolated inside its adapter.
- If an integration cannot be completed reliably in the current environment, implement the adapter interface and clearly document what remains incomplete.
- Never intercept, extract, or reuse provider authentication tokens.

The goal is to allow more agents to be added later without changing the core memory engine.

### F. MCP server

Implement a local MCP server using the official Python MCP SDK.

Initially expose these tools:

1. `get_project_context`
2. `search_memory`
3. `save_memory`
4. `record_event`
5. `get_recent_activity`

Each tool should call the appropriate service layer.

Keep the MCP server separate from the FastAPI HTTP server. MCP stdio communication must not be mixed with HTTP output.

Provide configuration examples for connecting Claude Code and Codex to the local MCP server.

Verify the actual configuration formats instead of assuming they are identical.

### G. FastAPI endpoints

Create basic REST endpoints for:

- Project creation and retrieval.
- Session creation and retrieval.
- Event creation and retrieval.
- Memory creation, retrieval, update and deletion.
- Memory search.
- Project context retrieval.

Use proper HTTP methods, status codes, validation, and error handling.

Keep business logic inside the service layer, not directly inside route handlers.

### H. CLI

Build a basic CLI using Typer.

Implement these commands:

```bash
memsync init

memsync db setup
memsync db status

memsync connect claude
memsync connect codex

memsync project init
memsync project list

memsync status
memsync doctor
```

Commands should provide useful feedback and handle errors gracefully.

`memsync init` should initialize the local configuration and help the user set up the database.

Do not claim an integration is connected unless its configuration has actually been verified.

---

## 4. Important Architectural Requirements

Follow these principles throughout implementation.

### Separation of concerns

Keep the following independent:

- Database layer
- API layer
- Memory service
- Event service
- Agent adapters
- MCP server
- CLI

### Project isolation

Memories and events belonging to one project must never leak into another project's context.

Use a reliable project identity, preferably based on a registered project UUID associated with its Git repository.

### Reliability

- Prevent duplicate event insertion.
- Use transactions for related database operations.
- Handle database connection failures.
- Validate incoming event data.
- Preserve memory provenance.
- Handle concurrent writes safely.

### Privacy and security

- Local-only by default.
- PostgreSQL should listen on localhost.
- Redact obvious secrets before persisting event content.
- Never log passwords, API keys, or authentication tokens.
- Do not send project data to external APIs.
- Do not introduce mandatory telemetry.

### Future compatibility

Design the system so that Phase 2 can add:

- Intelligent memory extraction.
- Semantic search.
- Hybrid retrieval.
- Memory classification.
- Memory consolidation.
- Conflict detection.
- Memory lifecycle management.

However, **do not implement these Phase 2 features now** unless a minimal interface is necessary for the Phase 1 architecture.

---

## 5. Phase 1 Acceptance Criteria

Phase 1 is complete only when these workflows work.

### Test 1: Database persistence

1. Start PostgreSQL.
2. Initialize MemSync.
3. Create a project and memory.
4. Restart the database container.
5. Retrieve the same memory.

The data must persist.

### Test 2: Memory sharing

1. Create a memory from the Claude adapter or through the MemSync API.
2. Connect Codex to MemSync.
3. Ask Codex to retrieve project context.
4. Codex must be able to access the saved memory.

### Test 3: Project isolation

Create two projects with different memories.

Retrieving context for Project A must not return Project B's memories.

### Test 4: Duplicate prevention

Submit the same event twice.

Only one event should be stored.

### Test 5: MCP functionality

Verify that all five MCP tools work and return correctly structured results.

### Test 6: CLI functionality

Verify the initialization, database status, project, connection and diagnostic commands.

### Test 7: Failure handling

Verify that the application provides understandable errors when PostgreSQL is unavailable or integration configuration is invalid.

---

## 6. Development Workflow — Follow Strictly

I want you to implement this project incrementally.

Do not generate the entire project in one enormous response.

Follow these steps:

**Step 1 — Inspect**

- Inspect the current repository and existing files.
- Identify the environment and available dependencies.
- Determine whether the project is empty or already contains code.
- Do not overwrite existing work without a reason.

**Step 2 — Architecture**

- Propose the final Phase 1 folder structure.
- Explain the core components and how they communicate.
- Identify any technical risks or assumptions.
- Keep the architecture focused on Phase 1.

**Step 3 — Implementation roadmap**

Divide implementation into small milestones:

1. Project setup and configuration.
2. PostgreSQL and pgvector setup.
3. Database models and migrations.
4. Project and session management.
5. Universal event system.
6. Basic memory service.
7. FastAPI endpoints.
8. MCP server.
9. CLI.
10. Claude Code integration.
11. Codex integration.
12. Integration tests and documentation.

**Step 4 — Implement**

Complete one milestone at a time.

For each milestone:

- Explain briefly what you are implementing.
- Create or modify the required files.
- Write functional code, not pseudocode.
- Run relevant tests.
- Fix errors before proceeding.
- Report the files changed and commands needed to verify them.

**Step 5 — Verify**

At the end, run the complete test suite and verify the acceptance criteria.

Document any incomplete integration honestly.

---

## 7. Coding Rules

- Use Python type hints.
- Use Pydantic for input validation.
- Use SQLAlchemy for database access.
- Use Alembic for migrations.
- Use async database operations where appropriate, consistently.
- Follow clean code and modular architecture.
- Avoid unnecessary design patterns.
- Avoid overengineering.
- Do not create placeholder implementations and describe them as complete.
- Do not silently ignore exceptions.
- Do not hardcode machine-specific paths.
- Keep configuration in environment variables.
- Add useful docstrings and comments where needed.
- Write tests for important functionality.
- Keep dependencies minimal.
- Make commands compatible with Windows/WSL where practical.

Because this project is local-first, ensure the installation and runtime approach is practical for individual developers.

---

## 8. How I Want You to Work

I am the developer and will review the implementation.

Do not make major architectural decisions without explaining the trade-offs.

If something is unclear, ask a focused question rather than making a risky assumption.

Do not move to the next milestone if the current one has failing tests or unresolved critical issues.

Prefer working code over long explanations.

Do not implement Phase 2 or Phase 3 features.

Do not build a frontend or dashboard in Phase 1.

Do not add unnecessary cloud services.

**Start now with Step 1: inspect the repository and environment. Then present the Phase 1 architecture and milestone plan before making substantial code changes.**

The ultimate goal is a reliable, working local MVP where knowledge saved through one coding assistant can be retrieved by another through MemSync.