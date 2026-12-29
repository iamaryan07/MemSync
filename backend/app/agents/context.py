"""Format bounded, project-scoped MemSync context for hook injection."""

from __future__ import annotations

import json
from typing import Any

from app.core.redaction import redact_text
from app.schemas.context import ProjectContext
from app.schemas.event import EventRead
from app.schemas.memory import MemoryRead

DEFAULT_MAX_CONTEXT_CHARS = 6000
_PER_MEMORY_CHARS = 400
_PER_EVENT_CHARS = 200
_TRUNCATION_SUFFIX = "\n… [MemSync context truncated]"


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _one_line(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + "…"


def _event_summary(event: EventRead) -> str:
    payload = event.payload or {}
    for key in (
        "task",
        "summary",
        "decision",
        "file_path",
        "path",
        "reason",
        "error",
    ):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _one_line(value, _PER_EVENT_CHARS)
    if not payload:
        return ""
    parts: list[str] = []
    for key in sorted(payload)[:4]:
        value = payload[key]
        text = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        )
        parts.append(f"{key}={text}")
    return _one_line("; ".join(parts), _PER_EVENT_CHARS)


def _memory_line(memory: MemoryRead) -> str:
    title = _one_line(memory.title, 120)
    content = _one_line(memory.content, _PER_MEMORY_CHARS)
    return f"- [{_enum_value(memory.memory_type)}] {title}: {content}"


def _event_line(event: EventRead) -> str:
    line = (
        f"- {event.timestamp.isoformat()} {_enum_value(event.event_type)} "
        f"({event.agent})"
    )
    summary = _event_summary(event)
    if summary:
        line += f": {summary}"
    return line


def format_project_context(
    context: ProjectContext,
    *,
    max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
) -> str:
    """Render project context as bounded plain text safe for hook injection.

    Only the supplied project's context is rendered. Secret patterns are
    redacted again defensively. Output never exceeds ``max_chars`` characters.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be positive")

    lines: list[str] = [
        f"MemSync shared memory for project '{context.project.name}' "
        f"(project_id: {context.project.id}).",
        f"Totals: {context.counts.total_memories} memories, "
        f"{context.counts.total_events} events, "
        f"{context.counts.total_sessions} sessions.",
        "",
    ]

    if context.memories:
        lines.append("Memories:")
        lines.extend(_memory_line(memory) for memory in context.memories)
    else:
        lines.append("Memories: none stored yet.")

    lines.append("")
    if context.recent_events:
        lines.append("Recent events:")
        lines.extend(_event_line(event) for event in context.recent_events)
    else:
        lines.append("Recent events: none stored yet.")

    if not context.memories and not context.recent_events:
        lines.extend(
            [
                "",
                "No project knowledge has been saved yet. Use the MemSync MCP tools "
                "(save_memory, record_event) to keep durable decisions and context.",
            ]
        )

    text = redact_text("\n".join(lines))
    if len(text) > max_chars:
        if max_chars <= len(_TRUNCATION_SUFFIX):
            return text[:max_chars]
        text = text[: max_chars - len(_TRUNCATION_SUFFIX)].rstrip()
        text += _TRUNCATION_SUFFIX
    return text


__all__ = ["DEFAULT_MAX_CONTEXT_CHARS", "format_project_context"]
