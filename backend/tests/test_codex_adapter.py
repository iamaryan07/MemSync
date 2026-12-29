"""Unit tests for the Codex hook adapter (pure translation, no database)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.agents.codex import (
    MAX_PATCH_FILES,
    MAX_SUMMARY_CHARS,
    CodexAdapter,
    extract_patch_files,
)
from app.core.exceptions import InvalidDataError
from app.schemas.event import EventType

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
SESSION_ID = "thr_codex-session-123"


def _base(hook_event_name: str, **extra):
    return {
        "hook_event_name": hook_event_name,
        "session_id": SESSION_ID,
        "cwd": "/tmp/example-project",
        "transcript_path": "/home/user/.codex/rollout.jsonl",
        **extra,
    }


def _patch(*lines: str) -> str:
    return "*** Begin Patch\n" + "\n".join(lines) + "\n*** End Patch"


def test_session_start_translates_to_session_started_with_context() -> None:
    payload = _base(
        "SessionStart",
        source="startup",
        model="gpt-5.2-codex",
        permission_mode="default",
    )

    result = CodexAdapter().translate_hook(payload, now=NOW)

    assert result is not None
    assert result.agent == "codex"
    assert result.hook_name == "SessionStart"
    assert result.session_external_id == SESSION_ID
    assert result.cwd == "/tmp/example-project"
    assert result.include_context is True
    assert len(result.events) == 1
    event = result.events[0]
    assert event.event_id == f"codex:{SESSION_ID}:session_started:startup"
    assert event.event_type is EventType.SESSION_STARTED
    assert event.payload == {"source": "startup", "model": "gpt-5.2-codex"}
    assert event.timestamp == NOW
    assert "transcript_path" not in event.payload

    repeated = CodexAdapter().translate_hook(payload, now=NOW)
    assert repeated is not None
    assert repeated.events[0].event_id == event.event_id


def test_session_start_defaults_source_and_normalizes_naive_timestamp() -> None:
    payload = _base("SessionStart")
    naive = datetime(2026, 12, 29, 12, 0)

    result = CodexAdapter().translate_hook(payload, now=naive)

    assert result is not None
    assert result.events[0].payload == {"source": "unknown"}
    assert result.events[0].timestamp == datetime(
        2026, 12, 29, 12, 0, tzinfo=timezone.utc
    )
    assert result.events[0].event_id == (
        f"codex:{SESSION_ID}:session_started:unknown"
    )


def test_different_session_start_sources_produce_distinct_event_ids() -> None:
    adapter = CodexAdapter()
    startup = adapter.translate_hook(_base("SessionStart", source="startup"), now=NOW)
    compact = adapter.translate_hook(_base("SessionStart", source="compact"), now=NOW)

    assert startup is not None and compact is not None
    assert startup.events[0].event_id != compact.events[0].event_id
    assert compact.include_context is True


def test_long_session_ids_produce_bounded_deterministic_event_ids() -> None:
    adapter = CodexAdapter()
    long_session = "thr_" + "a" * 251
    payload = _base("SessionStart", source="startup")
    payload["session_id"] = long_session

    first = adapter.translate_hook(payload, now=NOW)
    second = adapter.translate_hook(payload, now=NOW)

    assert first is not None and second is not None
    event_id = first.events[0].event_id
    assert event_id == second.events[0].event_id
    assert event_id.startswith("codex:")
    assert len(event_id) <= 190


def test_extract_patch_files_handles_all_headers_and_deduplicates() -> None:
    patch = _patch(
        "*** Update File: src/auth.py",
        "@@",
        "-old",
        "+new",
        "*** Add File: backend/app/new.py",
        "+hello",
        "*** Update File: old.py",
        "*** Move to: renamed.py",
        "*** Update File: src/auth.py",
        "*** Delete File: obsolete.txt",
    )

    assert extract_patch_files(patch) == [
        "src/auth.py",
        "backend/app/new.py",
        "old.py",
        "renamed.py",
        "obsolete.txt",
    ]


def test_extract_patch_files_is_bounded() -> None:
    lines = [f"*** Add File: file-{index}.py" for index in range(MAX_PATCH_FILES + 5)]
    assert len(extract_patch_files(_patch(*lines))) == MAX_PATCH_FILES

    long_path = "d" * 2000
    files = extract_patch_files(_patch(f"*** Update File: {long_path}"))
    assert len(files) == 1
    assert len(files[0]) <= 1024


def test_post_tool_use_apply_patch_maps_to_file_modified() -> None:
    payload = _base(
        "PostToolUse",
        tool_name="apply_patch",
        tool_input={"command": _patch("*** Update File: src/auth.py")},
        tool_response={"ok": True},
        tool_use_id="call_patch_1",
        turn_id="turn_1",
        permission_mode="default",
        model="gpt-5.2-codex",
    )

    result = CodexAdapter().translate_hook(payload, now=NOW)

    assert result is not None
    assert result.hook_name == "PostToolUse"
    assert result.include_context is False
    assert len(result.events) == 1
    event = result.events[0]
    assert event.event_id == f"codex:{SESSION_ID}:post_tool_use:call_patch_1"
    assert event.event_type is EventType.FILE_MODIFIED
    assert event.payload == {
        "files_changed": ["src/auth.py"],
        "tool": "apply_patch",
    }
    assert event.timestamp == NOW
    # Patch contents are never copied into persisted event payloads.
    assert "***" not in str(event.payload)


def test_post_tool_use_ignores_other_tools_and_malformed_patch_inputs() -> None:
    adapter = CodexAdapter()

    bash = adapter.translate_hook(
        _base(
            "PostToolUse",
            tool_name="Bash",
            tool_input={"command": "pytest -q"},
            tool_response={"output": "x"},
            tool_use_id="call_bash",
        ),
        now=NOW,
    )
    assert bash is not None and bash.events == ()

    empty_patch = adapter.translate_hook(
        _base(
            "PostToolUse",
            tool_name="apply_patch",
            tool_input={"command": "*** Begin Patch\n*** End Patch"},
            tool_use_id="call_empty",
        ),
        now=NOW,
    )
    assert empty_patch is not None and empty_patch.events == ()

    bad_input = adapter.translate_hook(
        _base(
            "PostToolUse",
            tool_name="apply_patch",
            tool_input={"command": 42},
            tool_use_id="call_bad",
        ),
        now=NOW,
    )
    assert bad_input is not None and bad_input.events == ()

    other_input = adapter.translate_hook(
        _base(
            "PostToolUse",
            tool_name="apply_patch",
            tool_input="not-an-object",
            tool_use_id="call_other",
        ),
        now=NOW,
    )
    assert other_input is not None and other_input.events == ()


def test_post_tool_use_without_tool_use_id_generates_unique_event_ids() -> None:
    adapter = CodexAdapter()
    payload = _base(
        "PostToolUse",
        tool_name="apply_patch",
        tool_input={"command": _patch("*** Update File: a.py")},
    )

    first = adapter.translate_hook(payload, now=NOW)
    second = adapter.translate_hook(payload, now=NOW)

    assert first is not None and second is not None
    assert first.events[0].event_id != second.events[0].event_id
    assert first.events[0].event_id.startswith("codex:")


def test_stop_records_bounded_summary_and_uses_turn_id_when_present() -> None:
    adapter = CodexAdapter()
    long_summary = "Implemented auth.\n" + "y" * (MAX_SUMMARY_CHARS + 100)
    payload = _base(
        "Stop",
        stop_hook_active=False,
        last_assistant_message=long_summary,
        turn_id="turn_42",
    )

    first = adapter.translate_hook(payload, now=NOW)
    second = adapter.translate_hook(payload, now=NOW)

    assert first is not None and second is not None
    event = first.events[0]
    assert event.event_id == f"codex:{SESSION_ID}:stop:turn_42"
    assert event.event_type is EventType.TASK_COMPLETED
    assert event.payload["summary"].startswith("Implemented auth.")
    assert event.payload["summary"].endswith("…[truncated]")
    assert len(event.payload["summary"]) <= MAX_SUMMARY_CHARS + 20
    assert first.events[0].event_id == second.events[0].event_id
    assert first.include_context is False

    no_turn = _base("Stop", last_assistant_message=None)
    generated = adapter.translate_hook(no_turn, now=NOW)
    assert generated is not None
    assert generated.events[0].payload == {}
    assert generated.events[0].event_type is EventType.TASK_COMPLETED
    assert generated.events[0].event_id.startswith("codex:")


def test_session_end_records_reason() -> None:
    adapter = CodexAdapter()
    result = adapter.translate_hook(_base("SessionEnd", reason="other"), now=NOW)

    assert result is not None
    assert result.include_context is False
    event = result.events[0]
    assert event.event_type is EventType.SESSION_ENDED
    assert event.payload == {"reason": "other"}
    assert event.event_id.startswith("codex:")

    default = adapter.translate_hook(_base("SessionEnd"), now=NOW)
    assert default is not None
    assert default.events[0].payload == {"reason": "unknown"}


def test_unknown_hook_events_are_ignored() -> None:
    adapter = CodexAdapter()
    assert adapter.translate_hook(_base("UserPromptSubmit", prompt="hi"), now=NOW) is None
    assert adapter.translate_hook(_base("PreToolUse", tool_name="Bash"), now=NOW) is None


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "not-an-object",
        {},
        {"session_id": SESSION_ID},
        {"hook_event_name": "  ", "session_id": SESSION_ID},
        {"hook_event_name": 123, "session_id": SESSION_ID},
        {"hook_event_name": "SessionStart"},
        {"hook_event_name": "SessionStart", "session_id": " "},
        {"hook_event_name": "SessionStart", "session_id": "s" * 256},
    ],
)
def test_malformed_payloads_raise_invalid_data_error(payload) -> None:
    with pytest.raises(InvalidDataError):
        CodexAdapter().translate_hook(payload, now=NOW)


def test_post_tool_use_requires_tool_name() -> None:
    with pytest.raises(InvalidDataError, match="tool_name"):
        CodexAdapter().translate_hook(_base("PostToolUse", tool_input={}), now=NOW)
