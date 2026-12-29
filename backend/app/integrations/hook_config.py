"""Shared helpers for installing and verifying agent hook commands."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.exceptions import IntegrationError
from app.core.redaction import redact_text

HOOK_SCRIPT_NAME = "memsync-hook"
HOOK_MODULE = "app.agents.claude_hook"


@dataclass(frozen=True)
class HookLaunchSpec:
    """Absolute executable and arguments for invoking ``memsync-hook``."""

    command: str
    args: tuple[str, ...] = ()


@dataclass(frozen=True)
class HookConfigState:
    """Result of inspecting an agent's hook configuration."""

    agent: str
    config_path: Path
    file_exists: bool
    configured: bool
    valid: bool
    launch: HookLaunchSpec | None = None
    problem: str | None = None
    hook_events: tuple[str, ...] = ()

    def matches(self, expected: HookLaunchSpec) -> bool:
        return (
            self.valid
            and self.configured
            and self.launch is not None
            and self.launch.command == expected.command
            and tuple(self.launch.args) == tuple(expected.args)
        )


def resolve_hook_launch(agent: str = "claude") -> HookLaunchSpec:
    """Resolve an absolute hook command for the current MemSync installation.

    Mirrors :func:`app.integrations.mcp_config.resolve_mcp_launch`: prefer the
    installed ``memsync-hook`` console script next to the running Python
    interpreter, falling back to ``python -m app.agents.claude_hook``. If
    ``MEMSYNC_ENV_FILE`` is set, its absolute path is passed explicitly because
    agent hook handlers do not support an ``env`` map.
    """
    executable_name = "memsync-hook.exe" if os.name == "nt" else "memsync-hook"
    agent_args: list[str] = [agent]
    explicit_env_file = os.environ.get("MEMSYNC_ENV_FILE")
    if explicit_env_file:
        agent_args = [
            "--env-file",
            str(Path(explicit_env_file).expanduser().resolve()),
            agent,
        ]

    candidate = Path(sys.executable).parent / executable_name
    if candidate.is_file():
        return HookLaunchSpec(command=str(candidate), args=tuple(agent_args))

    found = shutil.which(executable_name)
    if found:
        return HookLaunchSpec(command=found, args=tuple(agent_args))

    return HookLaunchSpec(
        command=str(Path(sys.executable).absolute()),
        args=("-m", HOOK_MODULE, *agent_args),
    )


def handler_is_memsync(handler: Any) -> bool:
    """Identify MemSync hook handlers (including entries from older installs).

    Handles both exec-form handlers (``command`` plus ``args``) and shell
    command strings (where arguments are embedded in ``command``).
    """
    if not isinstance(handler, dict):
        return False
    args = handler.get("args")
    if isinstance(args, list) and any(arg == HOOK_MODULE for arg in args):
        return True
    command = handler.get("command")
    if not isinstance(command, str) or not command.strip():
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.strip().split()
    for token in tokens:
        if token == HOOK_MODULE:
            return True
        name = Path(token).name.lower()
        if name in {HOOK_SCRIPT_NAME, f"{HOOK_SCRIPT_NAME}.exe"}:
            return True
    return False


def launch_from_handler(handler: Any) -> tuple[HookLaunchSpec | None, str | None]:
    """Validate a command hook handler and return its launch specification."""
    if not isinstance(handler, dict):
        return None, "hook handler must be a JSON object"
    if handler.get("type") != "command":
        return None, "MemSync hooks must use type 'command'"
    command = handler.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, "hook handler is missing a valid 'command'"
    args_value = handler.get("args", [])
    if args_value is None:
        args_value = []
    if not isinstance(args_value, list) or not all(
        isinstance(item, str) for item in args_value
    ):
        return None, "'args' must be a list of strings"
    return HookLaunchSpec(command=command.strip(), args=tuple(args_value)), None


def verify_hook_launch(spec: HookLaunchSpec, *, timeout: float = 15.0) -> None:
    """Verify the hook executable starts and passes its ``--self-test`` path."""
    command = [spec.command, *spec.args, "--self-test"]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise IntegrationError(
            "Could not verify the MemSync hook command: executable not found "
            f"({spec.command})."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise IntegrationError(
            "Could not verify the MemSync hook command: "
            f"timed out after {timeout:g}s."
        ) from exc
    except OSError as exc:
        detail = redact_text(str(exc).strip())[:300] or "no details"
        raise IntegrationError(
            f"Could not verify the MemSync hook command ({detail})."
        ) from exc

    if completed.returncode != 0:
        lines = (completed.stderr or completed.stdout or "").strip().splitlines()
        detail = redact_text(lines[0])[:300] if lines else f"exit code {completed.returncode}"
        raise IntegrationError(
            f"Could not verify the MemSync hook command ({detail})."
        )


__all__ = [
    "HOOK_MODULE",
    "HOOK_SCRIPT_NAME",
    "HookConfigState",
    "HookLaunchSpec",
    "handler_is_memsync",
    "launch_from_handler",
    "resolve_hook_launch",
    "verify_hook_launch",
]
