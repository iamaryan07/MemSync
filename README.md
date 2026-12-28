# MemSync

**One memory. Every AI coding agent.**

MemSync is a local-first, agent-independent memory layer for AI coding
assistants such as Claude Code and OpenAI Codex. Project knowledge is stored in
a local PostgreSQL database (with pgvector for future semantic search) and
shared through a FastAPI service, an MCP server and a CLI.

> Phase 1 is under active implementation. Full setup and usage instructions
> will be completed as part of the final milestone.

## Stack

- Python 3.11+, FastAPI, SQLAlchemy 2 (async), Alembic, Pydantic
- PostgreSQL 17 with pgvector (Docker Compose)
- Official Python MCP SDK (stdio transport)
- Typer CLI
- Pytest
