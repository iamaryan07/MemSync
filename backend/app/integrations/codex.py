"""Codex MCP configuration (``~/.codex/config.toml`` or ``$CODEX_HOME``).

Format verified against codex-cli 0.163.0 and the official documentation:
servers are TOML tables ``[mcp_servers.<name>]`` with ``command``, ``args``
and optional ``env`` / ``env_vars`` keys.
"""

from __future__ import annotations

import json
import os
import tomllib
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
    ensure_private_dir,
    resolve_mcp_launch,
    spec_from_entry,
    verify_launch,
)


def codex_config_dir() -> Path:
    override = os.environ.get("CODEX_HOME")
    return Path(override).expanduser() if override else Path.home() / ".codex"


def codex_config_path() -> Path:
    """Return the Codex ``config.toml`` path."""
    return codex_config_dir() / "config.toml"


def _parse_toml(path: Path, text: str) -> dict[str, Any]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise IntegrationError(f"Codex config {path} is not valid TOML: {exc}.") from exc
    if not isinstance(data, dict):  # pragma: no cover - tomllib always returns dict
        raise IntegrationError(f"Codex config {path} must contain a TOML table.")
    return data


def _read_text(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrationError(f"Could not read Codex config {path}: {exc}") from exc


def _header_is_memsync(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("["):
        return False
    inner = stripped.lstrip("[").split("]", 1)[0].strip()
    parts = [part.strip().strip("\"'") for part in inner.split(".")]
    return (
        len(parts) >= 2
        and parts[0] == "mcp_servers"
        and parts[1] == MEMSYNC_SERVER_NAME
    )


def _strip_memsync_tables(text: str) -> str:
    """Remove ``[mcp_servers.memsync]`` and its sub-tables from TOML text."""
    kept: list[str] = []
    in_memsync = False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            if _header_is_memsync(line):
                in_memsync = True
                continue
            in_memsync = False
        if not in_memsync:
            kept.append(line)
    return "".join(kept)


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _render_block(spec: McpLaunchSpec) -> str:
    lines = [
        f"[mcp_servers.{MEMSYNC_SERVER_NAME}]",
        f"command = {_toml_string(spec.command)}",
        "args = [" + ", ".join(_toml_string(arg) for arg in spec.args) + "]",
    ]
    if spec.env:
        lines.append("")
        lines.append(f"[mcp_servers.{MEMSYNC_SERVER_NAME}.env]")
        for key, value in spec.env.items():
            lines.append(f"{_toml_string(key)} = {_toml_string(value)}")
    return "\n".join(lines) + "\n"


def inspect_codex() -> AgentConfigState:
    """Inspect ``config.toml`` for the MemSync MCP server table."""
    path = codex_config_path()
    if not path.exists():
        return AgentConfigState(
            agent="codex",
            config_path=path,
            file_exists=False,
            configured=False,
            valid=True,
            problem=None,
        )
    try:
        text = _read_text(path) or ""
        data = _parse_toml(path, text)
    except IntegrationError as exc:
        return AgentConfigState(
            agent="codex",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=False,
            problem=str(exc),
        )

    servers = data.get("mcp_servers", {})
    if not isinstance(servers, dict):
        return AgentConfigState(
            agent="codex",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=False,
            problem=f"Codex config {path} has an invalid 'mcp_servers' table.",
        )
    entry = servers.get(MEMSYNC_SERVER_NAME)
    if entry is None:
        return AgentConfigState(
            agent="codex",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=True,
            problem=None,
        )
    spec, problem = spec_from_entry(entry)
    return AgentConfigState(
        agent="codex",
        config_path=path,
        file_exists=True,
        configured=True,
        valid=problem is None,
        spec=spec,
        problem=(
            f"mcp_servers.{MEMSYNC_SERVER_NAME}: {problem}" if problem else None
        ),
    )


def _restore(path: Path, previous: bytes | None) -> None:
    with suppress(OSError):
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, previous)


def connect_codex(
    spec: McpLaunchSpec | None = None, *, verify: bool = True
) -> AgentConfigState:
    """Write the ``[mcp_servers.memsync]`` table and verify it.

    Unrelated TOML content is preserved. If verification fails, the previous
    config file contents are restored and IntegrationError is raised.
    """
    launch = spec or resolve_mcp_launch()
    path = codex_config_path()
    original_text = _read_text(path)
    if original_text and original_text.strip():
        existing = _parse_toml(path, original_text)
        servers = existing.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise IntegrationError(
                f"Codex config {path} has an invalid 'mcp_servers' table."
            )

    stripped = _strip_memsync_tables(original_text or "")
    if stripped.strip():
        parsed_stripped = _parse_toml(path, stripped)
        if MEMSYNC_SERVER_NAME in (parsed_stripped.get("mcp_servers") or {}):
            raise IntegrationError(
                f"Codex config {path} defines MemSync outside a standard "
                f"[mcp_servers.{MEMSYNC_SERVER_NAME}] table; edit it manually or "
                "remove the existing entry and retry."
            )
        new_text = stripped.rstrip() + "\n\n" + _render_block(launch)
    else:
        new_text = _render_block(launch)

    parsed_new = _parse_toml(path, new_text)
    spec, problem = spec_from_entry(
        (parsed_new.get("mcp_servers") or {}).get(MEMSYNC_SERVER_NAME)
    )
    if problem is not None or spec is None or spec.command != launch.command:
        raise IntegrationError(
            f"Could not safely update Codex config {path}: {problem or 'mismatch'}."
        )

    previous = path.read_bytes() if path.exists() else None
    try:
        ensure_private_dir(path.parent)
        atomic_write_text(path, new_text, mode=0o600)
        state = inspect_codex()
        if not state.matches(launch):
            raise IntegrationError(
                f"Codex config {path} was written but could not be verified."
            )
        if verify:
            verify_launch(launch)
    except BaseException:
        _restore(path, previous)
        raise
    return state


__all__ = ["codex_config_dir", "codex_config_path", "connect_codex", "inspect_codex"]
