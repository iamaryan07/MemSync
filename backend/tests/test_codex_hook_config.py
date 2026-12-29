"""Codex hook configuration tests (hooks.json read/write/verify/rollback)."""

from __future__ import annotations

import json
import shlex
import stat
from pathlib import Path

import pytest

from app.core.exceptions import IntegrationError
from app.integrations.codex_hooks import (
    CODEX_HOOK_EVENTS,
    CODEX_HOOK_SPECS,
    codex_hooks_path,
    connect_codex_hooks,
    inspect_codex_hooks,
)
from app.integrations.hook_config import (
    HookLaunchSpec,
    handler_is_memsync,
    resolve_hook_launch,
    verify_hook_launch,
)


@pytest.fixture
def hook_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    codex_dir = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "memsync.env"))
    return codex_dir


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


def test_resolve_hook_launch_targets_codex_agent(
    hook_env: Path, tmp_path: Path
) -> None:
    spec = resolve_hook_launch("codex")
    assert Path(spec.command).is_absolute()
    assert spec.args == (
        "--env-file",
        str((tmp_path / "memsync.env").resolve()),
        "codex",
    )
    assert spec != resolve_hook_launch("claude")


def test_connect_writes_hooks_preserves_other_data_and_is_idempotent(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_ENV_FILE", raising=False)
    hooks_path = codex_hooks_path()
    assert hooks_path == hook_env / "hooks.json"
    user_stop = {"type": "command", "command": "echo keep-stop", "timeout": 5}
    original = {
        "description": "Workspace lifecycle hooks.",
        "hooks": {
            "Stop": [{"hooks": [user_stop]}],
            "UserPromptSubmit": [{"hooks": [user_stop]}],
        },
    }
    _write(hooks_path, original)

    state = connect_codex_hooks()
    expected_launch = resolve_hook_launch("codex")
    assert state.valid and state.configured
    assert state.launch == expected_launch
    assert state.hook_events == CODEX_HOOK_EVENTS
    assert state.matches(expected_launch)
    assert state.hook_events == ("SessionStart", "PostToolUse", "Stop", "SessionEnd")

    updated = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert updated["description"] == original["description"]
    assert updated["hooks"]["UserPromptSubmit"] == original["hooks"]["UserPromptSubmit"]
    # The user's own Stop hook is preserved alongside the MemSync Stop handler.
    stop_handlers = [
        handler
        for group in updated["hooks"]["Stop"]
        for handler in group["hooks"]
    ]
    assert user_stop in stop_handlers

    memsync = _memsync_handlers(updated)
    assert sorted(event for event, _ in memsync) == sorted(CODEX_HOOK_EVENTS)
    for (event_name, handler), (expected_event, expected_matcher, timeout) in zip(
        sorted(memsync), sorted(CODEX_HOOK_SPECS)
    ):
        assert event_name == expected_event
        assert handler["type"] == "command"
        assert handler["timeout"] == timeout
        assert shlex.split(handler["command"]) == [
            expected_launch.command,
            *expected_launch.args,
        ]
        assert "args" not in handler
        group = next(
            group
            for group in updated["hooks"][event_name]
            if handler in group["hooks"]
        )
        assert group.get("matcher") == expected_matcher
    # Codex caps SessionEnd hook timeouts at 3 seconds.
    session_end = next(
        handler
        for event_name, handler in memsync
        if event_name == "SessionEnd"
    )
    assert session_end["timeout"] == 3
    assert stat.S_IMODE(hooks_path.stat().st_mode) == 0o600

    first_bytes = hooks_path.read_bytes()
    second_state = connect_codex_hooks()
    assert second_state.valid and second_state.matches(expected_launch)
    assert len(
        _memsync_handlers(json.loads(hooks_path.read_text(encoding="utf-8")))
    ) == len(CODEX_HOOK_EVENTS)
    assert hooks_path.read_bytes() == first_bytes


def test_connect_replaces_stale_and_misplaced_memsync_entries(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_ENV_FILE", raising=False)
    hooks_path = hook_env / "hooks.json"
    stale = {
        "type": "command",
        "command": "/old/venv/bin/memsync-hook codex",
        "timeout": 5,
    }
    fallback_style = {
        "type": "command",
        "command": "/usr/bin/python3 -m app.agents.claude_hook codex",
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
    _write(hooks_path, original)

    state = connect_codex_hooks()

    assert state.valid and state.configured
    updated = json.loads(hooks_path.read_text(encoding="utf-8"))
    memsync = _memsync_handlers(updated)
    assert len(memsync) == len(CODEX_HOOK_EVENTS)
    assert all(
        shlex.split(handler["command"])
        == [state.launch.command, *state.launch.args]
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
    assert "PreToolUse" not in updated["hooks"]


def test_connect_refuses_invalid_hooks_without_overwriting(hook_env: Path) -> None:
    hooks_path = hook_env / "hooks.json"

    _write(hooks_path, "{ this is not json")
    original = hooks_path.read_bytes()
    with pytest.raises(IntegrationError, match="not valid JSON"):
        connect_codex_hooks()
    assert hooks_path.read_bytes() == original
    state = inspect_codex_hooks()
    assert not state.valid and not state.configured
    assert state.problem and "not valid JSON" in state.problem

    invalid_structures = [
        "[]",
        json.dumps({"hooks": []}),
        json.dumps({"hooks": {"Stop": {"hooks": []}}}),
        json.dumps({"hooks": {"Stop": [{"hooks": "nope"}]}}),
        json.dumps({"hooks": {"Stop": [{"matcher": 1, "hooks": []}]}}),
        json.dumps({"description": 1, "hooks": {}}),
        json.dumps({"unknown": True, "hooks": {}}),
    ]
    for text in invalid_structures:
        _write(hooks_path, text)
        with pytest.raises(IntegrationError):
            connect_codex_hooks()
        assert hooks_path.read_text(encoding="utf-8") == text
        assert inspect_codex_hooks().valid is False


def test_connect_restores_previous_file_on_verification_failure(
    hook_env: Path, tmp_path: Path
) -> None:
    hooks_path = hook_env / "hooks.json"
    original = '{"description": "keep", "hooks": {}}\n'
    _write(hooks_path, original)
    bad_launch = HookLaunchSpec(
        command=str(tmp_path / "missing-hook"), args=("codex",)
    )

    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_codex_hooks(bad_launch)
    assert hooks_path.read_text(encoding="utf-8") == original

    hooks_path.unlink()
    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_codex_hooks(bad_launch)
    assert not hooks_path.exists()


def test_inspect_detects_missing_partial_duplicate_and_bad_command(
    hook_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_ENV_FILE", raising=False)
    hooks_path = codex_hooks_path()

    state = inspect_codex_hooks()
    assert state.file_exists is False
    assert state.configured is False and state.valid is True

    _write(
        hooks_path,
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}},
    )
    state = inspect_codex_hooks()
    assert state.configured is False and state.valid is True

    connect_codex_hooks()
    state = inspect_codex_hooks()
    assert state.valid and state.configured
    assert state.hook_events == CODEX_HOOK_EVENTS

    # Removing one event makes the configuration incomplete.
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    data["hooks"].pop("PostToolUse")
    _write(hooks_path, data)
    state = inspect_codex_hooks()
    assert not state.valid and state.configured
    assert state.problem and "PostToolUse" in state.problem

    # Duplicate MemSync handlers are detected.
    connect_codex_hooks()
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    data["hooks"]["Stop"].append(
        {"hooks": [{"type": "command", "command": "/x/memsync-hook codex"}]}
    )
    _write(hooks_path, data)
    state = inspect_codex_hooks()
    assert not state.valid and state.configured
    assert state.problem and "Stop" in state.problem

    # A tampered command is caught when the configured command is verified.
    connect_codex_hooks()
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    for groups in data["hooks"].values():
        for group in groups:
            for handler in group["hooks"]:
                if handler_is_memsync(handler):
                    handler["command"] = handler["command"] + " --bogus"
    _write(hooks_path, data)
    state = inspect_codex_hooks()
    assert state.valid and state.launch is not None
    with pytest.raises(IntegrationError, match="Could not verify"):
        verify_hook_launch(state.launch)


def test_verify_hook_launch_reports_missing_executable(tmp_path: Path) -> None:
    spec = HookLaunchSpec(command=str(tmp_path / "nope"), args=("codex",))
    with pytest.raises(IntegrationError, match="executable not found"):
        verify_hook_launch(spec)
