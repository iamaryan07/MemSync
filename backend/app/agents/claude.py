"""Claude Code adapter for officially supported hook payloads.

Payload fields and tool names were verified against Claude Code 2.1.224 and
the official hooks reference (https://code.claude.com/docs/en/hooks):

- ``SessionStart`` carries ``session_id``, ``cwd`` and ``source``
  (``startup``/``resume``/``clear``/``compact``/``fork``).
- ``PostToolUse`` carries ``tool_name``, ``tool_input``, ``tool_use_id``.
- ``PostToolUseFailure`` carries ``tool_name``, ``error`` and ``is_interrupt``.
- ``Stop`` carries ``last_assistant_message`` and ``stop_hook_active``.
- ``SessionEnd`` carries ``reason``.

Only useful lifecycle events are captured: no raw terminal output or prompts.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from app.agents.base import AgentAdapter, AgentHookResult, EventDraft
from app.agents.statements import extract_statements
from app.core.exceptions import InvalidDataError
from app.core.redaction import redact_text
from app.schemas.event import STOP_HOOK_ORIGIN, EventType

MAX_ERROR_CHARS = 2000
#: Failure text is often command output: keep only its first and last lines.
MAX_ERROR_LINES = 4
MAX_SUMMARY_CHARS = 4000

#: Built-in Claude Code tools that modify files, mapped to their input path field.
#: Tool names verified in Claude Code 2.1.224.
FILE_TOOL_INPUT_FIELDS: dict[str, str] = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …[truncated]"


def _error_excerpt(text: str) -> str:
    """Shorten a tool failure so bulk terminal output is never stored."""
    # Redact first: cutting lines could hide a multi-line secret from redaction.
    lines = [line.rstrip() for line in redact_text(text).splitlines() if line.strip()]
    if len(lines) > MAX_ERROR_LINES:
        lines = [lines[0], "…", *lines[-(MAX_ERROR_LINES - 1) :]]
    return _truncate("\n".join(lines), MAX_ERROR_CHARS)


def _scoped_event_id(*parts: str) -> str:
    """Build a deterministic, length-bounded event id from stable identifiers."""
    raw = ":".join(("claude", *parts))
    if len(raw) <= 190:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"claude:{digest}"


def _generated_event_id() -> str:
    return f"claude:{uuid.uuid4().hex}"


def _statement_events(
    session_id: str, reply: Any, timestamp: datetime
) -> tuple[EventDraft, ...]:
    if not isinstance(reply, str):
        return ()
    return tuple(
        EventDraft(
            event_id=_scoped_event_id(session_id, "statement", digest),
            event_type=event_type,
            payload=payload,
            timestamp=timestamp,
        )
        for event_type, payload, digest in extract_statements(reply)
    )


class ClaudeAdapter(AgentAdapter):
    """Translate Claude Code hook input into MemSync universal event drafts."""

    agent = "claude"

    def translate_hook(
        self,
        payload: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> AgentHookResult | None:
        if not isinstance(payload, Mapping):
            raise InvalidDataError("Claude Code hook input must be a JSON object.")

        hook_name = _optional_str(payload.get("hook_event_name"))
        if hook_name is None:
            raise InvalidDataError(
                "Claude Code hook input is missing a non-empty 'hook_event_name'."
            )

        session_id = _optional_str(payload.get("session_id"))
        if session_id is None:
            raise InvalidDataError(
                "Claude Code hook input is missing a non-empty 'session_id'."
            )
        if len(session_id) > 255:
            raise InvalidDataError(
                "Claude Code hook input has a 'session_id' longer than 255 characters."
            )

        cwd = _optional_str(payload.get("cwd"))
        timestamp = now or datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        if hook_name == "SessionStart":
            return self._session_start(payload, session_id, cwd, timestamp)
        if hook_name == "PostToolUse":
            return self._post_tool_use(payload, session_id, cwd, timestamp)
        if hook_name == "PostToolUseFailure":
            return self._post_tool_use_failure(payload, session_id, cwd, timestamp)
        if hook_name == "Stop":
            return self._stop(payload, session_id, cwd, timestamp)
        if hook_name == "SessionEnd":
            return self._session_end(payload, session_id, cwd, timestamp)
        return None

    def _session_start(
        self,
        payload: Mapping[str, Any],
        session_id: str,
        cwd: str | None,
        timestamp: datetime,
    ) -> AgentHookResult:
        source = _optional_str(payload.get("source")) or "unknown"
        event_payload: dict[str, Any] = {"source": source}
        model = _optional_str(payload.get("model"))
        if model is not None:
            event_payload["model"] = model
        agent_type = _optional_str(payload.get("agent_type"))
        if agent_type is not None:
            event_payload["agent_type"] = agent_type
        event = EventDraft(
            event_id=_scoped_event_id(session_id, "session_started", source),
            event_type=EventType.SESSION_STARTED,
            payload=event_payload,
            timestamp=timestamp,
        )
        return AgentHookResult(
            agent=self.agent,
            hook_name="SessionStart",
            session_external_id=session_id,
            cwd=cwd,
            events=(event,),
            include_context=True,
        )

    def _post_tool_use(
        self,
        payload: Mapping[str, Any],
        session_id: str,
        cwd: str | None,
        timestamp: datetime,
    ) -> AgentHookResult:
        tool_name = _optional_str(payload.get("tool_name"))
        if tool_name is None:
            raise InvalidDataError(
                "Claude Code PostToolUse input is missing a non-empty 'tool_name'."
            )

        events: tuple[EventDraft, ...] = ()
        path_field = FILE_TOOL_INPUT_FIELDS.get(tool_name)
        tool_input = payload.get("tool_input")
        if path_field is not None and isinstance(tool_input, Mapping):
            file_path = _optional_str(tool_input.get(path_field))
            if file_path is not None:
                tool_use_id = _optional_str(payload.get("tool_use_id"))
                event_id = (
                    _scoped_event_id(session_id, "post_tool_use", tool_use_id)
                    if tool_use_id is not None
                    else _generated_event_id()
                )
                events = (
                    EventDraft(
                        event_id=event_id,
                        event_type=EventType.FILE_MODIFIED,
                        payload={"file_path": file_path, "tool": tool_name},
                        timestamp=timestamp,
                    ),
                )

        return AgentHookResult(
            agent=self.agent,
            hook_name="PostToolUse",
            session_external_id=session_id,
            cwd=cwd,
            events=events,
        )

    def _post_tool_use_failure(
        self,
        payload: Mapping[str, Any],
        session_id: str,
        cwd: str | None,
        timestamp: datetime,
    ) -> AgentHookResult:
        tool_name = _optional_str(payload.get("tool_name"))
        if tool_name is None:
            raise InvalidDataError(
                "Claude Code PostToolUseFailure input is missing a non-empty "
                "'tool_name'."
            )

        events: tuple[EventDraft, ...] = ()
        if payload.get("is_interrupt") is True:
            return AgentHookResult(
                agent=self.agent,
                hook_name="PostToolUseFailure",
                session_external_id=session_id,
                cwd=cwd,
            )

        error_text = payload.get("error")
        if not isinstance(error_text, str) or not error_text.strip():
            raise InvalidDataError(
                "Claude Code PostToolUseFailure input is missing a non-empty 'error'."
            )
        tool_use_id = _optional_str(payload.get("tool_use_id"))
        event_id = (
            _scoped_event_id(session_id, "post_tool_use_failure", tool_use_id)
            if tool_use_id is not None
            else _generated_event_id()
        )
        events = (
            EventDraft(
                event_id=event_id,
                event_type=EventType.ERROR_ENCOUNTERED,
                payload={
                    "tool": tool_name,
                    "error": _error_excerpt(error_text),
                },
                timestamp=timestamp,
            ),
        )
        return AgentHookResult(
            agent=self.agent,
            hook_name="PostToolUseFailure",
            session_external_id=session_id,
            cwd=cwd,
            events=events,
        )

    def _stop(
        self,
        payload: Mapping[str, Any],
        session_id: str,
        cwd: str | None,
        timestamp: datetime,
    ) -> AgentHookResult:
        summary_raw = payload.get("last_assistant_message")
        summary = (
            _truncate(summary_raw, MAX_SUMMARY_CHARS)
            if isinstance(summary_raw, str)
            else ""
        )
        event_payload: dict[str, Any] = (
            {"summary": summary, "origin": STOP_HOOK_ORIGIN} if summary else {}
        )
        event = EventDraft(
            event_id=_generated_event_id(),
            event_type=EventType.TASK_COMPLETED,
            payload=event_payload,
            timestamp=timestamp,
        )
        return AgentHookResult(
            agent=self.agent,
            hook_name="Stop",
            session_external_id=session_id,
            cwd=cwd,
            events=(event, *_statement_events(session_id, summary_raw, timestamp)),
        )

    def _session_end(
        self,
        payload: Mapping[str, Any],
        session_id: str,
        cwd: str | None,
        timestamp: datetime,
    ) -> AgentHookResult:
        reason = _optional_str(payload.get("reason")) or "unknown"
        event = EventDraft(
            event_id=_generated_event_id(),
            event_type=EventType.SESSION_ENDED,
            payload={"reason": reason},
            timestamp=timestamp,
        )
        return AgentHookResult(
            agent=self.agent,
            hook_name="SessionEnd",
            session_external_id=session_id,
            cwd=cwd,
            events=(event,),
        )


__all__ = ["ClaudeAdapter", "FILE_TOOL_INPUT_FIELDS"]
