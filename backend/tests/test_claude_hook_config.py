"""Claude Code hook configuration tests (settings.json read/write/verify/rollback)."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from app.core.exceptions import IntegrationError
from app.integrations.claude_hooks import (
    CLAUDE_HOOK_EVENTS,
    CLAUDE_HOOK_SPECS,
    claude_settings_path,
    connect_claude_hooks,
    inspect_claude_hooks,
)
from app.integrations.hook_config import (
    HookLaunchSpec,
    handler_is_memsync,
    resolve_hook_launch,
    verify_hook_launch,
)


@pytest.fixture
def hook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    claude_dir = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "memsync.env"))
    return claude_dir


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _memsync_handlers(data: dict) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []
    for event_name, groups in data.get("hooks", {}).items():
        for group in groups:
            for handler in group.get("hooks", []):
                if handler_is_memsync(handler):
                    found.append((event_name, handler))
    return found


def test_resolve_hook_launch_uses_absolute_command_and_env_file(
    hook_env: Path, tmp_path: Path
) -> None:
    spec = resolve_hook_launch()
    assert Path(spec.command).is_absolute()
    assert spec.args == ("--env-file", str((tmp_path / "memsync.env").resolve()), "claude")


def test_connect_writes_settings_preserves_other_data_and_is_idempotent(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_ENV_FILE", raising=False)
    settings_path = claude_settings_path()
    assert settings_path == hook_env / "settings.json"
    user_stop = {"type": "command", "command": "/usr/bin/true", "timeout": 5}
    original = {
        "$schema": "https://json.schemastore.org/claude-code-settings.json",
        "model": "claude-sonnet-5",
        "permissions": {"allow": ["Bash(git *)"]},
        "hooks": {
            "Stop": [{"hooks": [user_stop]}],
            "Notification": [{"hooks": [user_stop]}],
        },
    }
    _write(settings_path, original)

    state = connect_claude_hooks()
    expected_launch = resolve_hook_launch()
    assert state.valid and state.configured
    assert state.launch == expected_launch
    assert state.hook_events == CLAUDE_HOOK_EVENTS
    assert state.matches(expected_launch)

    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    assert updated["$schema"] == original["$schema"]
    assert updated["model"] == "claude-sonnet-5"
    assert updated["permissions"] == original["permissions"]
    assert updated["hooks"]["Notification"] == original["hooks"]["Notification"]
    # The user's own Stop hook is preserved alongside the MemSync Stop handler.
    stop_handlers = [
        handler
        for group in updated["hooks"]["Stop"]
        for handler in group["hooks"]
    ]
    assert user_stop in stop_handlers

    memsync = _memsync_handlers(updated)
    assert sorted(event for event, _ in memsync) == sorted(CLAUDE_HOOK_EVENTS)
    for (event_name, handler), (expected_event, expected_matcher, timeout) in zip(
        sorted(memsync), sorted(CLAUDE_HOOK_SPECS)
    ):
        assert event_name == expected_event
        assert handler == {
            "type": "command",
            "command": expected_launch.command,
            "args": list(expected_launch.args),
            "timeout": timeout,
        }
        group = next(
            group
            for group in updated["hooks"][event_name]
            if handler in group["hooks"]
        )
        assert group.get("matcher") == expected_matcher
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o600

    first_bytes = settings_path.read_bytes()
    second_state = connect_claude_hooks()
    assert second_state.valid and second_state.matches(expected_launch)
    assert len(_memsync_handlers(json.loads(settings_path.read_text(encoding="utf-8")))) == len(
        CLAUDE_HOOK_EVENTS
    )
    assert settings_path.read_bytes() == first_bytes


def test_connect_replaces_stale_and_misplaced_memsync_entries(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_ENV_FILE", raising=False)
    settings_path = hook_env / "settings.json"
    stale = {
        "type": "command",
        "command": "/old/venv/bin/memsync-hook",
        "args": ["claude"],
        "timeout": 5,
    }
    fallback_style = {
        "type": "command",
        "command": "/usr/bin/python3",
        "args": ["-m", "app.agents.claude_hook", "claude"],
    }
    user_handler = {"type": "command", "command": "echo keep-me"}
    original = {
        "hooks": {
            "SessionStart": [
                {"matcher": "startup", "hooks": [stale, user_handler]}
            ],
            "Stop": [{"hooks": [fallback_style, stale]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [stale]}],
        }
    }
    _write(settings_path, original)

    state = connect_claude_hooks()

    assert state.valid and state.configured
    updated = json.loads(settings_path.read_text(encoding="utf-8"))
    memsync = _memsync_handlers(updated)
    assert len(memsync) == len(CLAUDE_HOOK_EVENTS)
    assert all(
        handler["command"] == state.launch.command and handler["args"] == list(state.launch.args)
        for _, handler in memsync
    )
    # Unrelated user handlers/groups remain, and non-MemSync events are untouched.
    session_handlers = [
        handler
        for group in updated["hooks"]["SessionStart"]
        for handler in group["hooks"]
    ]
    assert user_handler in session_handlers
    stop_events = updated["hooks"]["Stop"]
    assert all(
        handler != fallback_style and handler != stale
        for group in stop_events
        for handler in group["hooks"]
    )
    # The MemSync handler was removed from PreToolUse; the user's event group shape
    # was removed because it became empty.
    assert "PreToolUse" not in updated["hooks"]


def test_connect_refuses_invalid_settings_without_overwriting(hook_env: Path) -> None:
    settings_path = hook_env / "settings.json"

    _write(settings_path, "{ this is not json")
    original = settings_path.read_bytes()
    with pytest.raises(IntegrationError, match="not valid JSON"):
        connect_claude_hooks()
    assert settings_path.read_bytes() == original
    state = inspect_claude_hooks()
    assert not state.valid and not state.configured
    assert state.problem and "not valid JSON" in state.problem

    invalid_structures = [
        "[]",
        json.dumps({"hooks": []}),
        json.dumps({"hooks": {"Stop": {"hooks": []}}}),
        json.dumps({"hooks": {"Stop": [{"hooks": "nope"}]}}),
        json.dumps({"hooks": {"Stop": [{"matcher": 1, "hooks": []}]}}),
    ]
    for text in invalid_structures:
        _write(settings_path, text)
        with pytest.raises(IntegrationError):
            connect_claude_hooks()
        assert settings_path.read_text(encoding="utf-8") == text
        assert inspect_claude_hooks().valid is False


def test_connect_restores_previous_file_on_verification_failure(
    hook_env: Path, tmp_path: Path
) -> None:
    settings_path = hook_env / "settings.json"
    original = '{"model": "keep", "permissions": {"allow": []}}\n'
    _write(settings_path, original)
    bad_launch = HookLaunchSpec(command=str(tmp_path / "missing-hook"), args=("claude",))

    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_claude_hooks(bad_launch)
    assert settings_path.read_text(encoding="utf-8") == original

    settings_path.unlink()
    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_claude_hooks(bad_launch)
    assert not settings_path.exists()


def test_inspect_detects_missing_partial_duplicate_and_bad_args(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_ENV_FILE", raising=False)
    settings_path = claude_settings_path()

    state = inspect_claude_hooks()
    assert state.file_exists is False
    assert state.configured is False and state.valid is True

    # Unrelated user hooks are not treated as a MemSync installation.
    _write(settings_path, {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}})
    state = inspect_claude_hooks()
    assert state.configured is False and state.valid is True

    connect_claude_hooks()
    state = inspect_claude_hooks()
    assert state.valid and state.configured
    assert state.hook_events == CLAUDE_HOOK_EVENTS

    # Removing one event makes the configuration incomplete.
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    data["hooks"].pop("PostToolUse")
    _write(settings_path, data)
    state = inspect_claude_hooks()
    assert not state.valid and state.configured
    assert state.problem and "PostToolUse" in state.problem

    # Duplicate MemSync handlers are detected.
    connect_claude_hooks()
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    data["hooks"]["Stop"].append(
        {"hooks": [{"type": "command", "command": state.launch.command, "args": ["claude"]}]}
    )
    _write(settings_path, data)
    state = inspect_claude_hooks()
    assert not state.valid and state.configured
    assert state.problem and "Stop" in state.problem

    # A tampered argument list is caught when the configured command is verified.
    connect_claude_hooks()
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    for groups in data["hooks"].values():
        for group in groups:
            for handler in group["hooks"]:
                if handler_is_memsync(handler):
                    handler["args"] = ["claude", "--bogus"]
    _write(settings_path, data)
    state = inspect_claude_hooks()
    assert state.valid and state.launch is not None
    with pytest.raises(IntegrationError, match="Could not verify"):
        verify_hook_launch(state.launch)


def test_verify_hook_launch_reports_missing_executable(tmp_path: Path) -> None:
    spec = HookLaunchSpec(command=str(tmp_path / "nope"), args=("claude",))
    with pytest.raises(IntegrationError, match="executable not found"):
        verify_hook_launch(spec)
