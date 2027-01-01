"""OpenAI Codex adapter for officially supported hook payloads.

Payload fields were verified against codex-cli 0.163.0 and the generated hook
schemas for tag ``rust-v0.163.0``
(https://github.com/openai/codex/tree/rust-v0.163.0/codex-rs/hooks/schema/generated):

- ``SessionStart`` carries ``session_id``, ``cwd``, ``source`` and ``model``.
- ``PostToolUse`` carries ``tool_name``, ``tool_input``, ``tool_use_id`` and
  ``tool_response``. File edits use the canonical tool name ``apply_patch``
  with the patch text in ``tool_input.command``.
- ``Stop`` carries ``last_assistant_message``, ``stop_hook_active`` and
  ``turn_id``.
- ``SessionEnd`` carries ``reason`` (currently ``other``).

Only useful lifecycle events are captured: no raw terminal output or prompts.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from app.agents.base import AgentAdapter, AgentHookResult, EventDraft
from app.agents.statements import extract_statements
from app.core.exceptions import InvalidDataError
from app.schemas.event import STOP_HOOK_ORIGIN, EventType

MAX_SUMMARY_CHARS = 4000
MAX_PATCH_FILES = 100
MAX_PATH_CHARS = 1024

#: Codex reports file edits through ``apply_patch``. The patch text uses the
#: standard ``*** Update File:`` / ``*** Add File:`` / ``*** Delete File:``
#: headers with optional ``*** Move to:`` destinations.
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$")
_PATCH_MOVE_RE = re.compile(r"^\*\*\* Move to:\s*(.+?)\s*$")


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


def _scoped_event_id(*parts: str) -> str:
    """Build a deterministic, length-bounded event id from stable identifiers."""
    raw = ":".join(("codex", *parts))
    if len(raw) <= 190:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"codex:{digest}"


def _generated_event_id() -> str:
    return f"codex:{uuid.uuid4().hex}"


def extract_patch_files(patch: str) -> list[str]:
    """Extract modified file paths from a Codex ``apply_patch`` payload.

    Paths are returned in patch order without duplicates and bounded in count
    and length. Patch contents are never returned or persisted.
    """
    paths: list[str] = []
    seen: set[str] = set()
    for raw_line in patch.splitlines():
        line = raw_line.strip()
        match = _PATCH_FILE_RE.match(line) or _PATCH_MOVE_RE.match(line)
        if match is None:
            continue
        candidate = match.group(1).strip()
        if not candidate:
            continue
        if len(candidate) > MAX_PATH_CHARS:
            candidate = candidate[:MAX_PATH_CHARS]
        if candidate in seen:
            continue
        seen.add(candidate)
        paths.append(candidate)
        if len(paths) >= MAX_PATCH_FILES:
            break
    return paths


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


class CodexAdapter(AgentAdapter):
    """Translate Codex hook input into MemSync universal event drafts."""

    agent = "codex"

    def translate_hook(
        self,
        payload: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> AgentHookResult | None:
        if not isinstance(payload, Mapping):
            raise InvalidDataError("Codex hook input must be a JSON object.")

        hook_name = _optional_str(payload.get("hook_event_name"))
        if hook_name is None:
            raise InvalidDataError(
                "Codex hook input is missing a non-empty 'hook_event_name'."
            )

        session_id = _optional_str(payload.get("session_id"))
        if session_id is None:
            raise InvalidDataError(
                "Codex hook input is missing a non-empty 'session_id'."
            )
        if len(session_id) > 255:
            raise InvalidDataError(
                "Codex hook input has a 'session_id' longer than 255 characters."
            )

        cwd = _optional_str(payload.get("cwd"))
        timestamp = now or datetime.now(timezone.utc)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        if hook_name == "SessionStart":
            return self._session_start(payload, session_id, cwd, timestamp)
        if hook_name == "PostToolUse":
            return self._post_tool_use(payload, session_id, cwd, timestamp)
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
                "Codex PostToolUse input is missing a non-empty 'tool_name'."
            )

        events: tuple[EventDraft, ...] = ()
        tool_input = payload.get("tool_input")
        if tool_name == "apply_patch" and isinstance(tool_input, Mapping):
            patch = tool_input.get("command")
            if isinstance(patch, str):
                files = extract_patch_files(patch)
                if files:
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
                            payload={
                                "files_changed": files,
                                "tool": tool_name,
                            },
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
        turn_id = _optional_str(payload.get("turn_id"))
        event_id = (
            _scoped_event_id(session_id, "stop", turn_id)
            if turn_id is not None
            else _generated_event_id()
        )
        event = EventDraft(
            event_id=event_id,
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


__all__ = [
    "CodexAdapter",
    "MAX_PATCH_FILES",
    "MAX_SUMMARY_CHARS",
    "extract_patch_files",
]
