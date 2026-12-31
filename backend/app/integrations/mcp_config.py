"""Shared helpers for registering and verifying the MemSync MCP server."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from app.core.exceptions import IntegrationError
from app.core.redaction import redact_text
from app.mcp_server.server import TOOL_NAMES

MEMSYNC_SERVER_NAME = "memsync"
EXPECTED_TOOL_NAMES: tuple[str, ...] = TOOL_NAMES


@dataclass(frozen=True)
class McpLaunchSpec:
    """Command line and extra environment for launching MemSync's MCP server."""

    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)

    def config_entry(self) -> dict[str, Any]:
        """Return the stdio entry shape shared by Claude Code and Codex."""
        return {
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env),
        }


@dataclass(frozen=True)
class AgentConfigState:
    """Result of inspecting (or writing) an agent's MCP configuration."""

    agent: str
    config_path: Path
    file_exists: bool
    configured: bool
    valid: bool
    spec: McpLaunchSpec | None = None
    problem: str | None = None

    def matches(self, expected: McpLaunchSpec) -> bool:
        return (
            self.valid
            and self.configured
            and self.spec is not None
            and self.spec.command == expected.command
            and tuple(self.spec.args) == tuple(expected.args)
            and dict(self.spec.env) == dict(expected.env)
        )


def resolve_mcp_launch() -> McpLaunchSpec:
    """Resolve an absolute launch command for the current MemSync installation.

    Prefers the installed ``memsync-mcp`` console script next to the running
    Python interpreter, falling back to ``python -m app.mcp_server``. Absolute
    paths are used so MCP clients can start the server from any project
    directory without relying on PATH.
    """
    executable_name = "memsync-mcp.exe" if os.name == "nt" else "memsync-mcp"
    candidate = Path(sys.executable).parent / executable_name
    env: dict[str, str] = {}

    explicit_env_file = os.environ.get("MEMSYNC_ENV_FILE")
    if explicit_env_file:
        env["MEMSYNC_ENV_FILE"] = str(Path(explicit_env_file).expanduser().resolve())

    if candidate.is_file():
        return McpLaunchSpec(command=str(candidate), args=(), env=env)

    found = shutil.which(executable_name)
    if found:
        return McpLaunchSpec(command=found, args=(), env=env)

    return McpLaunchSpec(
        command=str(Path(sys.executable).absolute()),
        args=("-m", "app.mcp_server"),
        env=env,
    )


def spec_from_entry(entry: Any) -> tuple[McpLaunchSpec | None, str | None]:
    """Validate a command/args/env stdio mapping and return a launch spec."""
    if not isinstance(entry, dict):
        return None, "server entry must be a table/object"

    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, "server entry is missing a valid 'command'"

    args_value = entry.get("args", [])
    if args_value is None:
        args_value = []
    if not isinstance(args_value, list) or not all(
        isinstance(item, str) for item in args_value
    ):
        return None, "'args' must be a list of strings"

    env_value = entry.get("env", {})
    if env_value is None:
        env_value = {}
    if not isinstance(env_value, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in env_value.items()
    ):
        return None, "'env' must be a mapping of string keys to string values"

    return (
        McpLaunchSpec(command=command, args=tuple(args_value), env=dict(env_value)),
        None,
    )


async def _list_tools(spec: McpLaunchSpec, timeout: float) -> list[str]:
    params = StdioServerParameters(
        command=spec.command,
        args=list(spec.args),
        env=dict(spec.env) or None,
    )
    async with Client(params, read_timeout_seconds=timeout) as client:
        result = await client.list_tools()
        return [tool.name for tool in result.tools]


def verify_launch(spec: McpLaunchSpec, *, timeout: float = 20.0) -> tuple[str, ...]:
    """Start the configured MCP server over stdio and verify its tools.

    Raises IntegrationError with a readable, secret-free message when the
    command cannot start, fails the MCP handshake or exposes the wrong tools.
    """
    try:
        names = asyncio.run(asyncio.wait_for(_list_tools(spec, timeout), timeout=timeout + 2))
    except IntegrationError:
        raise
    except Exception as exc:  # noqa: BLE001 - converted to a user-facing error
        raw = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
        detail = redact_text(raw)[:300] if raw else "no details"
        raise IntegrationError(
            "Could not verify the MemSync MCP server "
            f"({exc.__class__.__name__}: {detail})."
        ) from exc

    # Additive check: every required tool must exist; extra tools are allowed.
    missing = [name for name in EXPECTED_TOOL_NAMES if name not in names]
    if missing:
        raise IntegrationError(
            "The configured MCP server did not expose the required MemSync "
            f"tools (missing: {', '.join(missing)})."
        )
    return tuple(names)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Atomically replace ``path`` with ``data`` in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600

    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def ensure_private_dir(path: Path) -> None:
    """Create a directory with 0700 permissions if it does not exist yet."""
    if path.exists():
        return
    path.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        path.chmod(0o700)
