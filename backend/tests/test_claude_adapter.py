"""Unit tests for the Claude Code hook adapter (pure translation, no database)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.agents.claude import (
    FILE_TOOL_INPUT_FIELDS,
    MAX_ERROR_CHARS,
    MAX_SUMMARY_CHARS,
    ClaudeAdapter,
)
from app.core.exceptions import InvalidDataError
from app.schemas.event import EventType

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
SESSION_ID = "claude-session-123"


def _base(hook_event_name: str, **extra):
    return {
        "hook_event_name": hook_event_name,
        "session_id": SESSION_ID,
        "cwd": "/tmp/example-project",
        "transcript_path": "/home/user/.claude/projects/x/transcript.jsonl",
        **extra,
    }


def test_session_start_translates_to_session_started_with_context() -> None:
    payload = _base(
        "SessionStart",
        source="startup",
        model="claude-opus-5",
        agent_type="Explore",
    )

    result = ClaudeAdapter().translate_hook(payload, now=NOW)

    assert result is not None
    assert result.agent == "claude"
    assert result.hook_name == "SessionStart"
    assert result.session_external_id == SESSION_ID
    assert result.cwd == "/tmp/example-project"
    assert result.include_context is True
    assert len(result.events) == 1
    event = result.events[0]
    assert event.event_id == f"claude:{SESSION_ID}:session_started:startup"
    assert event.event_type is EventType.SESSION_STARTED
    assert event.payload == {
        "source": "startup",
        "model": "claude-opus-5",
        "agent_type": "Explore",
    }
    assert event.timestamp == NOW
    assert "transcript_path" not in event.payload

    repeated = ClaudeAdapter().translate_hook(payload, now=NOW)
    assert repeated is not None
    assert repeated.events[0].event_id == event.event_id


def test_session_start_defaults_source_and_normalizes_naive_timestamp() -> None:
    payload = _base("SessionStart")
    naive = datetime(2026, 12, 29, 12, 0)

    result = ClaudeAdapter().translate_hook(payload, now=naive)

    assert result is not None
    assert result.events[0].payload == {"source": "unknown"}
    assert result.events[0].timestamp == datetime(
        2026, 12, 29, 12, 0, tzinfo=timezone.utc
    )
    assert result.events[0].event_id == (
        f"claude:{SESSION_ID}:session_started:unknown"
    )


def test_different_session_start_sources_produce_distinct_event_ids() -> None:
    adapter = ClaudeAdapter()
    startup = adapter.translate_hook(_base("SessionStart", source="startup"), now=NOW)
    compact = adapter.translate_hook(_base("SessionStart", source="compact"), now=NOW)

    assert startup is not None and compact is not None
    assert startup.events[0].event_id != compact.events[0].event_id
    assert compact.include_context is True


@pytest.mark.parametrize(
    ("tool_name", "path_field"),
    sorted(FILE_TOOL_INPUT_FIELDS.items()),
)
def test_post_tool_use_file_tools_map_to_file_modified(
    tool_name: str, path_field: str
) -> None:
    payload = _base(
        "PostToolUse",
        tool_name=tool_name,
        tool_input={path_field: " src/auth.py ", "content": "secret content"},
        tool_response={"ok": True},
        tool_use_id="toolu_abc",
        duration_ms=12,
    )

    result = ClaudeAdapter().translate_hook(payload, now=NOW)

    assert result is not None
    assert result.hook_name == "PostToolUse"
    assert result.include_context is False
    assert len(result.events) == 1
    event = result.events[0]
    assert event.event_id == f"claude:{SESSION_ID}:post_tool_use:toolu_abc"
    assert event.event_type is EventType.FILE_MODIFIED
    assert event.payload == {"file_path": "src/auth.py", "tool": tool_name}
    assert "secret content" not in str(event.payload)
    assert event.timestamp == NOW


def test_post_tool_use_ignores_non_file_tools_and_missing_paths() -> None:
    adapter = ClaudeAdapter()

    bash = adapter.translate_hook(
        _base(
            "PostToolUse",
            tool_name="Bash",
            tool_input={"command": "pytest -q"},
            tool_use_id="toolu_bash",
        ),
        now=NOW,
    )
    assert bash is not None
    assert bash.events == ()

    read = adapter.translate_hook(
        _base(
            "PostToolUse",
            tool_name="Read",
            tool_input={"file_path": "README.md"},
            tool_use_id="toolu_read",
        ),
        now=NOW,
    )
    assert read is not None
    assert read.events == ()

    missing_path = adapter.translate_hook(
        _base("PostToolUse", tool_name="Write", tool_input={}, tool_use_id="toolu_x"),
        now=NOW,
    )
    assert missing_path is not None
    assert missing_path.events == ()

    bad_input = adapter.translate_hook(
        _base("PostToolUse", tool_name="Edit", tool_input="not-an-object"),
        now=NOW,
    )
    assert bad_input is not None
    assert bad_input.events == ()


def test_post_tool_use_without_tool_use_id_generates_unique_event_ids() -> None:
    adapter = ClaudeAdapter()
    payload = _base("PostToolUse", tool_name="Write", tool_input={"file_path": "a.py"})

    first = adapter.translate_hook(payload, now=NOW)
    second = adapter.translate_hook(payload, now=NOW)

    assert first is not None and second is not None
    assert first.events[0].event_id != second.events[0].event_id
    assert first.events[0].event_id.startswith("claude:")


def test_post_tool_use_failure_records_bounded_error_and_skips_interrupts() -> None:
    long_error = "Exit code 1\n" + "x" * (MAX_ERROR_CHARS + 500)
    payload = _base(
        "PostToolUseFailure",
        tool_name="Bash",
        tool_input={"command": "pytest -q"},
        tool_use_id="toolu_fail",
        error=long_error,
        is_interrupt=False,
    )

    result = ClaudeAdapter().translate_hook(payload, now=NOW)

    assert result is not None
    assert result.include_context is False
    assert len(result.events) == 1
    event = result.events[0]
    assert event.event_id == f"claude:{SESSION_ID}:post_tool_use_failure:toolu_fail"
    assert event.event_type is EventType.ERROR_ENCOUNTERED
    assert event.payload["tool"] == "Bash"
    assert event.payload["error"].endswith("…[truncated]")
    assert len(event.payload["error"]) <= MAX_ERROR_CHARS + 20
    assert "command" not in event.payload

    interrupted = ClaudeAdapter().translate_hook(
        {**payload, "is_interrupt": True}, now=NOW
    )
    assert interrupted is not None
    assert interrupted.events == ()


def test_stop_records_bounded_summary_with_unique_ids() -> None:
    adapter = ClaudeAdapter()
    long_summary = "Implemented auth.\n" + "y" * (MAX_SUMMARY_CHARS + 100)
    payload = _base(
        "Stop",
        stop_hook_active=False,
        last_assistant_message=long_summary,
    )

    first = adapter.translate_hook(payload, now=NOW)
    second = adapter.translate_hook(payload, now=NOW)

    assert first is not None and second is not None
    event = first.events[0]
    assert event.event_type is EventType.TASK_COMPLETED
    assert event.payload["summary"].startswith("Implemented auth.")
    assert event.payload["summary"].endswith("…[truncated]")
    assert len(event.payload["summary"]) <= MAX_SUMMARY_CHARS + 20
    assert first.events[0].event_id.startswith("claude:")
    assert first.events[0].event_id != second.events[0].event_id
    assert first.include_context is False

    empty = adapter.translate_hook(_base("Stop"), now=NOW)
    assert empty is not None
    assert empty.events[0].payload == {}
    assert empty.events[0].event_type is EventType.TASK_COMPLETED


def test_session_end_records_reason() -> None:
    adapter = ClaudeAdapter()
    result = adapter.translate_hook(_base("SessionEnd", reason="clear"), now=NOW)

    assert result is not None
    assert result.include_context is False
    event = result.events[0]
    assert event.event_type is EventType.SESSION_ENDED
    assert event.payload == {"reason": "clear"}
    assert event.event_id.startswith("claude:")

    default = adapter.translate_hook(_base("SessionEnd"), now=NOW)
    assert default is not None
    assert default.events[0].payload == {"reason": "unknown"}


def test_unknown_hook_events_are_ignored() -> None:
    adapter = ClaudeAdapter()
    assert adapter.translate_hook(_base("Notification", message="hi"), now=NOW) is None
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
        ClaudeAdapter().translate_hook(payload, now=NOW)


def test_hook_specific_fields_are_validated() -> None:
    adapter = ClaudeAdapter()
    with pytest.raises(InvalidDataError, match="tool_name"):
        adapter.translate_hook(_base("PostToolUse", tool_input={}), now=NOW)
    with pytest.raises(InvalidDataError, match="tool_name"):
        adapter.translate_hook(
            _base("PostToolUseFailure", error="boom"), now=NOW
        )
    with pytest.raises(InvalidDataError, match="error"):
        adapter.translate_hook(
            _base("PostToolUseFailure", tool_name="Bash", error="  "),
            now=NOW,
        )
