"""Codex hook configuration (``$CODEX_HOME/hooks.json``, user scope).

Format verified against codex-cli 0.163.0 and the official hooks docs
(https://developers.openai.com/codex/hooks):

- User hooks live in ``$CODEX_HOME/hooks.json`` (default ``~/.codex/hooks.json``).
- ``hooks`` maps event names to matcher groups containing command handlers.
- Command handlers use a shell command string in ``command`` (Codex executes it
  through the login shell), plus optional ``timeout`` in seconds.
- ``SessionStart`` supports ``hookSpecificOutput.additionalContext``.
- ``PostToolUse`` observes file edits via the canonical ``apply_patch`` tool.
- ``SessionEnd`` defaults to a 1 second timeout and supports at most 3 seconds.

Codex requires non-managed hooks to be reviewed and trusted in ``/hooks``
before they run. MemSync writes and verifies the configuration and command, but
does not forge Codex's internal hook trust state.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.agents.hook_timeouts import CODEX_HOOK_TIMEOUTS
from app.core.exceptions import IntegrationError
from app.integrations.codex import codex_config_dir
from app.integrations.hook_config import (
    HookConfigState,
    HookLaunchSpec,
    handler_is_memsync,
    resolve_hook_launch,
    verify_hook_launch,
)
from app.integrations.mcp_config import (
    atomic_write_bytes,
    atomic_write_text,
    ensure_private_dir,
)

#: (event name, matcher or ``None`` for all occurrences, timeout seconds)
CODEX_HOOK_SPECS: tuple[tuple[str, str | None, int], ...] = (
    ("SessionStart", "startup|resume|clear|compact|fork", CODEX_HOOK_TIMEOUTS["SessionStart"]),
    ("PostToolUse", "apply_patch", CODEX_HOOK_TIMEOUTS["PostToolUse"]),
    ("Stop", None, CODEX_HOOK_TIMEOUTS["Stop"]),
    ("SessionEnd", None, CODEX_HOOK_TIMEOUTS["SessionEnd"]),
)
CODEX_HOOK_EVENTS: tuple[str, ...] = tuple(
    name for name, _matcher, _timeout in CODEX_HOOK_SPECS
)


def codex_hooks_path() -> Path:
    """Return the user-scoped Codex ``hooks.json`` path."""
    return codex_config_dir() / "hooks.json"


def _format_command(spec: HookLaunchSpec) -> str:
    argv = [spec.command, *spec.args]
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _parse_command(command: str) -> list[str] | None:
    if os.name == "nt":
        try:
            tokens = shlex.split(command, posix=False)
        except ValueError:
            return None
        parsed: list[str] = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] == '"':
                token = token[1:-1]
            parsed.append(token)
        return parsed or None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    return tokens or None


def _launch_from_handler(handler: Any) -> tuple[HookLaunchSpec | None, str | None]:
    if not isinstance(handler, dict):
        return None, "hook handler must be a JSON object"
    if handler.get("type") != "command":
        return None, "MemSync hooks must use type 'command'"
    command = handler.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, "hook handler is missing a valid 'command'"
    tokens = _parse_command(command)
    if not tokens:
        return None, "hook handler has an invalid 'command'"
    return HookLaunchSpec(command=tokens[0], args=tuple(tokens[1:])), None


def _validate_hooks_file(path: Path, root: Any) -> dict[str, Any]:
    if not isinstance(root, dict):
        raise IntegrationError(
            f"Codex hooks file {path} must contain a JSON object."
        )
    unknown = set(root) - {"description", "hooks"}
    if unknown:
        raise IntegrationError(
            f"Codex hooks file {path} has unsupported top-level key(s): "
            + ", ".join(sorted(unknown))
        )
    if "description" in root and not isinstance(root["description"], str):
        raise IntegrationError(
            f"Codex hooks file {path} has an invalid 'description' "
            "(expected a string)."
        )
    hooks = root.get("hooks", {})
    if not isinstance(hooks, dict):
        raise IntegrationError(
            f"Codex hooks file {path} has an invalid 'hooks' value "
            "(expected a JSON object)."
        )
    for event_name, groups in hooks.items():
        if not isinstance(event_name, str) or not isinstance(groups, list):
            raise IntegrationError(
                f"Codex hooks file {path} has an invalid hook event entry "
                f"{event_name!r} (expected a list of matcher groups)."
            )
        for group in groups:
            if not isinstance(group, dict):
                raise IntegrationError(
                    f"Codex hooks file {path} has an invalid matcher group "
                    f"for {event_name!r} (expected a JSON object)."
                )
            if "matcher" in group and not isinstance(group["matcher"], str):
                raise IntegrationError(
                    f"Codex hooks file {path} has an invalid matcher in "
                    f"{event_name!r} (expected a string)."
                )
            handlers = group.get("hooks", [])
            if not isinstance(handlers, list) or not all(
                isinstance(handler, dict) for handler in handlers
            ):
                raise IntegrationError(
                    f"Codex hooks file {path} has an invalid hook group for "
                    f"{event_name!r} (expected a 'hooks' list of objects)."
                )
    return root


def _load_hooks_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrationError(
            f"Could not read Codex hooks file {path}: {exc}"
        ) from exc
    try:
        root = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IntegrationError(
            f"Codex hooks file {path} is not valid JSON "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc
    return _validate_hooks_file(path, root)


def _restore(path: Path, previous: bytes | None) -> None:
    with suppress(OSError):
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, previous)


def _strip_memsync_hooks(hooks: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for event_name, groups in hooks.items():
        kept_groups: list[dict[str, Any]] = []
        for group in groups:
            handlers = group.get("hooks", [])
            remaining = [
                handler for handler in handlers if not handler_is_memsync(handler)
            ]
            if len(remaining) == len(handlers):
                kept_groups.append(group)
            elif remaining:
                updated = dict(group)
                updated["hooks"] = remaining
                kept_groups.append(updated)
        if kept_groups:
            cleaned[event_name] = kept_groups
    return cleaned


def _build_group(
    launch: HookLaunchSpec, matcher: str | None, timeout: int
) -> dict[str, Any]:
    handler = {
        "type": "command",
        "command": _format_command(launch),
        "timeout": timeout,
    }
    group: dict[str, Any] = {}
    if matcher is not None:
        group["matcher"] = matcher
    group["hooks"] = [handler]
    return group


def inspect_codex_hooks() -> HookConfigState:
    """Inspect ``hooks.json`` for the expected MemSync hook configuration."""
    path = codex_hooks_path()
    if not path.exists():
        return HookConfigState(
            agent="codex",
            config_path=path,
            file_exists=False,
            configured=False,
            valid=True,
        )
    try:
        root = _load_hooks_file(path)
    except IntegrationError as exc:
        return HookConfigState(
            agent="codex",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=False,
            problem=str(exc),
        )

    hooks: dict[str, Any] = root.get("hooks", {})
    configured_events: set[str] = set()
    for event_name, groups in hooks.items():
        for group in groups:
            for handler in group.get("hooks", []):
                if handler_is_memsync(handler):
                    configured_events.add(event_name)

    if not configured_events:
        return HookConfigState(
            agent="codex",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=True,
        )

    ordered_events = tuple(
        name for name, _matcher, _timeout in CODEX_HOOK_SPECS if name in configured_events
    )
    problem: str | None = None
    launches: list[HookLaunchSpec] = []

    for event_name, expected_matcher, _timeout in CODEX_HOOK_SPECS:
        matching_groups: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for group in hooks.get(event_name, []):
            group_handlers = [
                handler
                for handler in group.get("hooks", [])
                if handler_is_memsync(handler)
            ]
            if group_handlers:
                matching_groups.append((group, group_handlers))
        if len(matching_groups) != 1:
            problem = problem or (
                f"expected exactly one MemSync hook group for {event_name} "
                f"(found {len(matching_groups)}); run `memsync connect codex` to repair."
            )
            continue
        group, group_handlers = matching_groups[0]
        if len(group_handlers) != 1:
            problem = problem or (
                f"expected exactly one MemSync hook handler for {event_name} "
                f"(found {len(group_handlers)}); run `memsync connect codex` to repair."
            )
            continue
        actual_matcher = group.get("matcher")
        if expected_matcher is None:
            matcher_ok = actual_matcher in (None, "", "*")
        else:
            matcher_ok = actual_matcher == expected_matcher
        if not matcher_ok:
            problem = problem or (
                f"MemSync hook group for {event_name} has unexpected matcher "
                f"{actual_matcher!r}; run `memsync connect codex` to repair."
            )
        launch, issue = _launch_from_handler(group_handlers[0])
        if issue is not None:
            problem = problem or f"{event_name}: {issue}"
            continue
        assert launch is not None
        launches.append(launch)

    extra_events = configured_events - set(CODEX_HOOK_EVENTS)
    if extra_events:
        problem = problem or (
            "unexpected MemSync hook event(s): "
            + ", ".join(sorted(extra_events))
            + "; run `memsync connect codex` to repair."
        )

    launch_spec: HookLaunchSpec | None = launches[0] if launches else None
    if problem is None and launch_spec is not None:
        if any(item != launch_spec for item in launches[1:]):
            problem = (
                "MemSync hooks use inconsistent commands; "
                "run `memsync connect codex` to repair."
            )

    return HookConfigState(
        agent="codex",
        config_path=path,
        file_exists=True,
        configured=True,
        valid=problem is None,
        launch=launch_spec,
        problem=problem,
        hook_events=ordered_events,
    )


def connect_codex_hooks(
    launch: HookLaunchSpec | None = None, *, verify: bool = True
) -> HookConfigState:
    """Write the user-scoped MemSync hook entries and verify them.

    Existing unrelated hooks and metadata are preserved. MemSync entries from
    previous runs are replaced idempotently. If verification fails, the
    previous ``hooks.json`` contents are restored and IntegrationError is
    raised. Codex still requires reviewing and trusting the hooks in ``/hooks``
    before they run.
    """
    spec = launch or resolve_hook_launch("codex")
    path = codex_hooks_path()
    root = _load_hooks_file(path)
    hooks = root.get("hooks", {})
    cleaned = _strip_memsync_hooks(hooks)
    for event_name, matcher, timeout in CODEX_HOOK_SPECS:
        cleaned.setdefault(event_name, []).append(
            _build_group(spec, matcher, timeout)
        )
    root["hooks"] = cleaned

    previous = path.read_bytes() if path.exists() else None
    text = json.dumps(root, indent=2, ensure_ascii=False) + "\n"
    try:
        ensure_private_dir(path.parent)
        atomic_write_text(path, text, mode=0o600)
        state = inspect_codex_hooks()
        if not state.matches(spec):
            raise IntegrationError(
                f"Could not verify Codex hook configuration written to {path}."
            )
        if verify:
            verify_hook_launch(state.launch or spec)
    except BaseException:
        _restore(path, previous)
        raise
    return state


__all__ = [
    "CODEX_HOOK_EVENTS",
    "CODEX_HOOK_SPECS",
    "codex_hooks_path",
    "connect_codex_hooks",
    "inspect_codex_hooks",
]
