"""Claude Code MCP configuration (``~/.claude.json``, user scope).

Format verified against Claude Code 2.1.224 and the official documentation:
user-scoped servers live under the top-level ``mcpServers`` object in
``~/.claude.json`` (or ``$CLAUDE_CONFIG_DIR/.claude.json``) as
``{"type": "stdio", "command": ..., "args": [...], "env": {...}}``.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.core.exceptions import IntegrationError
from app.integrations.mcp_config import (
    MEMSYNC_SERVER_NAME,
    AgentConfigState,
    McpLaunchSpec,
    atomic_write_bytes,
    atomic_write_text,
    resolve_mcp_launch,
    spec_from_entry,
    verify_launch,
)


def claude_config_path() -> Path:
    """Return the user-scoped Claude Code config file path."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override).expanduser() if override else Path.home()
    return base / ".claude.json"


def _load_root(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        root = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrationError(f"Could not read Claude Code config {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise IntegrationError(
            f"Claude Code config {path} is not valid JSON "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc
    if not isinstance(root, dict):
        raise IntegrationError(f"Claude Code config {path} must contain a JSON object.")
    servers = root.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise IntegrationError(
            f"Claude Code config {path} has an invalid 'mcpServers' value "
            "(expected a JSON object)."
        )
    return root


def inspect_claude() -> AgentConfigState:
    """Inspect the user-scoped Claude Code config for the MemSync server."""
    path = claude_config_path()
    if not path.exists():
        return AgentConfigState(
            agent="claude",
            config_path=path,
            file_exists=False,
            configured=False,
            valid=True,
            problem=None,
        )
    try:
        root = _load_root(path)
    except IntegrationError as exc:
        return AgentConfigState(
            agent="claude",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=False,
            problem=str(exc),
        )

    servers = root.get("mcpServers", {})
    entry = servers.get(MEMSYNC_SERVER_NAME)
    if entry is None:
        return AgentConfigState(
            agent="claude",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=True,
            problem=None,
        )
    if not isinstance(entry, dict):
        return AgentConfigState(
            agent="claude",
            config_path=path,
            file_exists=True,
            configured=True,
            valid=False,
            problem=f"mcpServers.{MEMSYNC_SERVER_NAME} must be a JSON object.",
        )
    entry_type = entry.get("type")
    if entry_type is not None and entry_type != "stdio":
        return AgentConfigState(
            agent="claude",
            config_path=path,
            file_exists=True,
            configured=True,
            valid=False,
            problem=(
                f"mcpServers.{MEMSYNC_SERVER_NAME}.type is {entry_type!r}; "
                "MemSync requires 'stdio'."
            ),
        )
    spec, problem = spec_from_entry(entry)
    return AgentConfigState(
        agent="claude",
        config_path=path,
        file_exists=True,
        configured=True,
        valid=problem is None,
        spec=spec,
        problem=(
            f"mcpServers.{MEMSYNC_SERVER_NAME}: {problem}" if problem else None
        ),
    )


def _restore(path: Path, previous: bytes | None) -> None:
    with suppress(OSError):
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, previous)


def connect_claude(
    spec: McpLaunchSpec | None = None, *, verify: bool = True
) -> AgentConfigState:
    """Write the user-scoped MemSync MCP server entry and verify it.

    Existing unrelated configuration is preserved. If verification fails, the
    previous config file contents are restored and IntegrationError is raised.
    """
    launch = spec or resolve_mcp_launch()
    path = claude_config_path()
    root = _load_root(path)
    servers = root.setdefault("mcpServers", {})
    if not isinstance(servers, dict):  # pragma: no cover - checked by _load_root
        raise IntegrationError(f"Claude Code config {path} has invalid 'mcpServers'.")
    servers[MEMSYNC_SERVER_NAME] = {
        "type": "stdio",
        "command": launch.command,
        "args": list(launch.args),
        "env": dict(launch.env),
    }

    previous = path.read_bytes() if path.exists() else None
    text = json.dumps(root, indent=2, ensure_ascii=False) + "\n"
    try:
        atomic_write_text(path, text, mode=0o600)
        state = inspect_claude()
        if not state.matches(launch):
            raise IntegrationError(
                f"Claude Code config {path} was written but could not be verified."
            )
        if verify:
            verify_launch(launch)
    except BaseException:
        _restore(path, previous)
        raise
    return state


__all__ = ["claude_config_path", "connect_claude", "inspect_claude"]
