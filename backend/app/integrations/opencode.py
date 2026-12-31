"""OpenCode project configuration (``opencode.json``) and instructions.

Verified against OpenCode 2.7.0 (``opencode mcp add``, ``debug config`` and
``mcp list``) and the official documentation: project servers live under
``mcp.servers.<name>`` as ``{"type": "local", "command": [...],
"environment": {...}}``. Project files are ``opencode.json``/``.jsonc``,
optionally under ``.opencode/``, which takes precedence.

No lifecycle hooks or plugins are installed. OpenCode has a plugin API but
MemSync does not rely on it.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.exceptions import IntegrationError
from app.integrations.instructions import plan_instructions, shadowing_warnings
from app.integrations.mcp_config import (
    MEMSYNC_SERVER_NAME,
    McpLaunchSpec,
    resolve_mcp_launch,
    verify_launch,
)
from app.integrations.project_files import (
    PlannedChange,
    apply_changes,
    decode,
    read_bytes,
    resolve_target,
)

# Lowest to highest precedence.
CONFIG_CANDIDATES: tuple[str, ...] = (
    "opencode.json",
    "opencode.jsonc",
    ".opencode/opencode.json",
    ".opencode/opencode.jsonc",
)
SCHEMA_URL = "https://opencode.ai/config.json"

_JSONC_TOKEN = re.compile(
    r'("(?:\\.|[^"\\\n])*")|//[^\n]*|/\*.*?\*/|,(?=(?:\s|//[^\n]*\n|/\*.*?\*/)*[}\]])',
    re.DOTALL,
)


@dataclass(frozen=True)
class OpenCodeConfig:
    """One parsed project configuration file."""

    path: Path
    data: dict[str, Any]
    strict: bool
    previous: bytes

    @property
    def entry(self) -> Any:
        return self.data.get("mcp", {}).get("servers", {}).get(MEMSYNC_SERVER_NAME)


@dataclass(frozen=True)
class OpenCodeInstallResult:
    changes: tuple[PlannedChange, ...]
    spec: McpLaunchSpec
    warnings: tuple[str, ...]
    verified: bool


def _load(path: Path, previous: bytes) -> OpenCodeConfig:
    text = decode(path, previous).removeprefix("\ufeff")
    strict = True
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        strict = False
        try:
            data = json.loads(_JSONC_TOKEN.sub(lambda m: m.group(1) or " ", text))
        except json.JSONDecodeError as exc:
            raise IntegrationError(
                f"OpenCode config {path} is not valid JSON or JSONC "
                f"(line {exc.lineno}, column {exc.colno})."
            ) from exc
    if not isinstance(data, dict):
        raise IntegrationError(f"OpenCode config {path} must contain a JSON object.")
    mcp = data.get("mcp", {})
    if not isinstance(mcp, dict) or not isinstance(mcp.get("servers", {}), dict):
        raise IntegrationError(f"OpenCode config {path} has an invalid 'mcp' value.")
    if set(mcp) - {"servers", "timeout"}:
        raise IntegrationError(
            f"OpenCode config {path} lists servers directly under 'mcp' (the old "
            "layout). Move them under 'mcp.servers' and retry."
        )
    return OpenCodeConfig(path, data, strict, previous)


def project_configs(root: Path) -> list[OpenCodeConfig]:
    """Parse the project's OpenCode config files, lowest precedence first."""
    configs = []
    for name in CONFIG_CANDIDATES:
        path = resolve_target(root, name)
        previous = read_bytes(path)
        if previous is not None and all(path != item.path for item in configs):
            configs.append(_load(path, previous))
    return configs


def _target(configs: list[OpenCodeConfig]) -> OpenCodeConfig | None:
    """Pick the file to edit: the one whose ``memsync`` entry takes effect."""
    defining = [config for config in configs if config.entry is not None]
    if len(defining) > 1 and defining[-1].path.parent == defining[-2].path.parent:
        raise IntegrationError(
            f"Both {defining[-2].path} and {defining[-1].path} define the "
            f"'{MEMSYNC_SERVER_NAME}' server; keep one and retry."
        )
    if defining:
        return defining[-1]
    return configs[0] if configs else None


def _merge_entry(
    path: Path, current: Any, launch: McpLaunchSpec, replace: bool
) -> dict[str, Any]:
    """Return the new server entry, keeping settings MemSync does not own."""
    command = [launch.command, *launch.args]
    if current is None:
        entry: dict[str, Any] = {"type": "local", "command": command}
        if launch.env:
            entry["environment"] = dict(launch.env)
        return entry

    conflict = IntegrationError(
        f"OpenCode config {path} already has a different "
        f"'{MEMSYNC_SERVER_NAME}' server; use --replace to overwrite it."
    )
    if not isinstance(current, dict):
        if not replace:
            raise conflict
        current = {}
    environment = current.get("environment", {})
    if not isinstance(environment, dict):
        if not replace:
            raise conflict
        environment = {}
    differs = (
        current.get("type") != "local"
        or current.get("command") != command
        or any(environment.get(k, v) != v for k, v in launch.env.items())
    )
    if differs and not replace:
        raise conflict
    remote_only = {"url", "headers", "oauth"}
    entry = {k: v for k, v in current.items() if k not in remote_only}
    entry["type"] = "local"
    entry["command"] = command
    if environment or launch.env:
        entry["environment"] = {**environment, **launch.env}
    return entry


def effective_spec(entry: dict[str, Any]) -> McpLaunchSpec:
    command = entry.get("command")
    environment = entry.get("environment", {})
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) for item in command)
        or not isinstance(environment, dict)
        or not all(isinstance(item, str) for item in environment.values())
    ):
        raise IntegrationError(
            f"The OpenCode '{MEMSYNC_SERVER_NAME}' server entry is invalid."
        )
    return McpLaunchSpec(command[0], tuple(command[1:]), dict(environment))


def plan_config(
    root: Path, launch: McpLaunchSpec, *, replace: bool = False
) -> tuple[PlannedChange, dict[str, Any]]:
    """Plan the minimal merge of the MemSync server into the project config."""
    target = _target(project_configs(root))
    path = target.path if target else resolve_target(root, CONFIG_CANDIDATES[0])
    current = target.entry if target else None
    entry = _merge_entry(path, current, launch, replace)
    previous = target.previous if target else None
    if target and entry == current:
        return PlannedChange(path, None, previous), entry

    data = dict(target.data) if target else {"$schema": SCHEMA_URL}
    mcp = dict(data.get("mcp", {}))
    mcp["servers"] = {**mcp.get("servers", {}), MEMSYNC_SERVER_NAME: entry}
    data["mcp"] = mcp
    if target and not target.strict:
        snippet = json.dumps({MEMSYNC_SERVER_NAME: entry}, indent=2)
        raise IntegrationError(
            f"OpenCode config {path} uses comments or trailing commas, which "
            "rewriting would remove. Add this under 'mcp.servers' yourself:\n"
            f"{snippet}"
        )
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return PlannedChange(path, text.encode("utf-8"), previous), entry


def connect_opencode(
    root: Path,
    project_id: uuid.UUID,
    *,
    spec: McpLaunchSpec | None = None,
    replace: bool = False,
    verify: bool = True,
    verifier: Callable[[McpLaunchSpec], object] = verify_launch,
) -> OpenCodeInstallResult:
    """Install the MCP server entry and ``AGENTS.md`` instructions together.

    Both changes are planned before anything is written; if writing or
    verification fails, both files are restored.
    """
    launch = spec or resolve_mcp_launch()
    warnings = shadowing_warnings(root, "opencode")
    config_change, entry = plan_config(root, launch, replace=replace)
    instruction_change = plan_instructions(
        root, "opencode", project_id, replace=replace
    )
    effective = effective_spec(entry)
    if entry.get("disabled"):
        warnings.append("The memsync server is disabled in the OpenCode config.")
    changes = (config_change, instruction_change)
    apply_changes(changes, (lambda: verifier(effective)) if verify else None)
    return OpenCodeInstallResult(changes, effective, tuple(warnings), verify)


__all__ = [
    "CONFIG_CANDIDATES",
    "OpenCodeConfig",
    "OpenCodeInstallResult",
    "connect_opencode",
    "effective_spec",
    "plan_config",
    "project_configs",
]
