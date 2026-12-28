"""Allow ``python -m app.mcp_server`` to start the stdio MCP server."""

from __future__ import annotations

from app.mcp_server.server import main

if __name__ == "__main__":
    main()
