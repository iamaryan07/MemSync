"""Claude Code hook configuration (``~/.claude/settings.json``, user scope).

Format verified against Claude Code 2.1.224 and the official hooks/settings
documentation: hooks live under top-level ``hooks.<EventName>`` as matcher
groups containing command handlers. Claude Code 2.1.224 supports exec-form
command handlers (``command`` + ``args``) and per-handler ``timeout``.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.agents.hook_timeouts import CLAUDE_HOOK_TIMEOUTS
from app.core.exceptions import IntegrationError
from app.integrations.hook_config import (
    HookConfigState,
    HookLaunchSpec,
    handler_is_memsync,
    launch_from_handler,
    resolve_hook_launch,
    verify_hook_launch,
)
from app.integrations.mcp_config import (
    atomic_write_bytes,
    atomic_write_text,
    ensure_private_dir,
)

#: (event name, matcher or ``None`` for all occurrences, timeout seconds)
CLAUDE_HOOK_SPECS: tuple[tuple[str, str | None, int], ...] = (
    ("SessionStart", "startup|resume|clear|compact|fork", CLAUDE_HOOK_TIMEOUTS["SessionStart"]),
    ("PostToolUse", "Write|Edit|MultiEdit|NotebookEdit", CLAUDE_HOOK_TIMEOUTS["PostToolUse"]),
    ("PostToolUseFailure", "Bash", CLAUDE_HOOK_TIMEOUTS["PostToolUseFailure"]),
    ("Stop", None, CLAUDE_HOOK_TIMEOUTS["Stop"]),
    ("SessionEnd", None, CLAUDE_HOOK_TIMEOUTS["SessionEnd"]),
)
CLAUDE_HOOK_EVENTS: tuple[str, ...] = tuple(name for name, _matcher, _timeout in CLAUDE_HOOK_SPECS)


def claude_settings_path() -> Path:
    """Return the user-scoped Claude Code settings file path."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(override).expanduser() if override else Path.home() / ".claude"
    return base / "settings.json"


def _validate_hooks(path: Path, hooks: Any) -> None:
    if not isinstance(hooks, dict):
        raise IntegrationError(
            f"Claude Code settings {path} has an invalid 'hooks' value "
            "(expected a JSON object)."
        )
    for event_name, groups in hooks.items():
        if not isinstance(event_name, str) or not isinstance(groups, list):
            raise IntegrationError(
                f"Claude Code settings {path} has an invalid hook event entry "
                f"{event_name!r} (expected a list of matcher groups)."
            )
        for group in groups:
            if not isinstance(group, dict):
                raise IntegrationError(
                    f"Claude Code settings {path} has an invalid matcher group "
                    f"for {event_name!r} (expected a JSON object)."
                )
            if "matcher" in group and not isinstance(group["matcher"], str):
                raise IntegrationError(
                    f"Claude Code settings {path} has an invalid matcher in "
                    f"{event_name!r} (expected a string)."
                )
            handlers = group.get("hooks")
            if not isinstance(handlers, list) or not all(
                isinstance(handler, dict) for handler in handlers
            ):
                raise IntegrationError(
                    f"Claude Code settings {path} has an invalid hook group for "
                    f"{event_name!r} (expected a 'hooks' list of objects)."
                )


def _load_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrationError(
            f"Could not read Claude Code settings {path}: {exc}"
        ) from exc
    try:
        root = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IntegrationError(
            f"Claude Code settings {path} is not valid JSON "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc
    if not isinstance(root, dict):
        raise IntegrationError(
            f"Claude Code settings {path} must contain a JSON object."
        )
    hooks = root.get("hooks", {})
    _validate_hooks(path, hooks)
    return root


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
    handler: dict[str, Any] = {
        "type": "command",
        "command": launch.command,
        "args": list(launch.args),
        "timeout": timeout,
    }
    group: dict[str, Any] = {}
    if matcher is not None:
        group["matcher"] = matcher
    group["hooks"] = [handler]
    return group


def inspect_claude_hooks() -> HookConfigState:
    """Inspect ``settings.json`` for the expected MemSync hook configuration."""
    path = claude_settings_path()
    if not path.exists():
        return HookConfigState(
            agent="claude",
            config_path=path,
            file_exists=False,
            configured=False,
            valid=True,
        )
    try:
        root = _load_settings(path)
    except IntegrationError as exc:
        return HookConfigState(
            agent="claude",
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
            agent="claude",
            config_path=path,
            file_exists=True,
            configured=False,
            valid=True,
        )

    ordered_events = tuple(
        name for name, _matcher, _timeout in CLAUDE_HOOK_SPECS if name in configured_events
    )
    problem: str | None = None
    launches: list[HookLaunchSpec] = []

    for event_name, expected_matcher, _timeout in CLAUDE_HOOK_SPECS:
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
                f"(found {len(matching_groups)}); run `memsync connect claude` to repair."
            )
            continue
        group, group_handlers = matching_groups[0]
        if len(group_handlers) != 1:
            problem = problem or (
                f"expected exactly one MemSync hook handler for {event_name} "
                f"(found {len(group_handlers)}); run `memsync connect claude` to repair."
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
                f"{actual_matcher!r}; run `memsync connect claude` to repair."
            )
        launch, issue = launch_from_handler(group_handlers[0])
        if issue is not None:
            problem = problem or f"{event_name}: {issue}"
            continue
        assert launch is not None
        launches.append(launch)

    extra_events = configured_events - set(CLAUDE_HOOK_EVENTS)
    if extra_events:
        problem = problem or (
            "unexpected MemSync hook event(s): "
            + ", ".join(sorted(extra_events))
            + "; run `memsync connect claude` to repair."
        )

    launch_spec: HookLaunchSpec | None = launches[0] if launches else None
    if problem is None and launch_spec is not None:
        if any(item != launch_spec for item in launches[1:]):
            problem = (
                "MemSync hooks use inconsistent commands; "
                "run `memsync connect claude` to repair."
            )

    return HookConfigState(
        agent="claude",
        config_path=path,
        file_exists=True,
        configured=True,
        valid=problem is None,
        launch=launch_spec,
        problem=problem,
        hook_events=ordered_events,
    )


def connect_claude_hooks(
    launch: HookLaunchSpec | None = None, *, verify: bool = True
) -> HookConfigState:
    """Write the user-scoped MemSync hook entries and verify them.

    Existing unrelated settings and hooks are preserved. MemSync entries from
    previous runs are replaced idempotently. If verification fails, the
    previous settings file contents are restored and IntegrationError is raised.
    """
    spec = launch or resolve_hook_launch()
    path = claude_settings_path()
    root = _load_settings(path)
    hooks = root.get("hooks", {})
    cleaned = _strip_memsync_hooks(hooks)
    for event_name, matcher, timeout in CLAUDE_HOOK_SPECS:
        cleaned.setdefault(event_name, []).append(
            _build_group(spec, matcher, timeout)
        )
    root["hooks"] = cleaned

    previous = path.read_bytes() if path.exists() else None
    text = json.dumps(root, indent=2, ensure_ascii=False) + "\n"
    try:
        ensure_private_dir(path.parent)
        atomic_write_text(path, text, mode=0o600)
        state = inspect_claude_hooks()
        if not state.matches(spec):
            raise IntegrationError(
                f"Could not verify Claude Code hook settings written to {path}."
            )
        if verify:
            verify_hook_launch(state.launch or spec)
    except BaseException:
        _restore(path, previous)
        raise
    return state


__all__ = [
    "CLAUDE_HOOK_EVENTS",
    "CLAUDE_HOOK_SPECS",
    "claude_settings_path",
    "connect_claude_hooks",
    "inspect_claude_hooks",
]
