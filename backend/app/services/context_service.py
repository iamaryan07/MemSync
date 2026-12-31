"""Layered, budgeted context assembly shared by every agent interface.

Four layers are filled from one project's active memories and recent events.
Layers take turns in priority order, each contributing its most relevant
remaining line, so no single layer can use up the budget. A line is included
only if the whole rendered text still fits the token budget (and the optional
character limit), as measured by the configured token counter.
"""

from __future__ import annotations

import json
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import InvalidDataError
from app.core.redaction import redact_text
from app.core.tokens import TokenCounter, build_token_counter
from app.database.models import Event, Memory, Project
from app.providers import embedding
from app.schemas.context import (
    AssembledContext,
    ContextItem,
    ContextLayer,
    ContextLayerName,
)
from app.schemas.event import EventType
from app.schemas.memory import MemoryCategory, MemoryType
from app.services import event_service, retrieval_service
from app.services.project_service import get_project
from app.services.retrieval_service import RetrievalFilters

MAX_TOKEN_BUDGET = 100_000
DEFAULT_LAYER_LIMIT = 20
DEFAULT_EVENT_LIMIT = 10

LAYER_TITLES = {
    ContextLayerName.OVERVIEW: "Project overview",
    ContextLayerName.KNOWLEDGE: "Long-term knowledge",
    ContextLayerName.WORKING: "Current working context",
    ContextLayerName.HISTORY: "Relevant history",
}
_LAYER_FILTERS = {
    ContextLayerName.OVERVIEW: RetrievalFilters(
        categories=[MemoryCategory.SEMANTIC],
        memory_types=[MemoryType.ARCHITECTURE],
    ),
    ContextLayerName.KNOWLEDGE: RetrievalFilters(
        categories=[MemoryCategory.SEMANTIC],
        memory_types=[t for t in MemoryType if t is not MemoryType.ARCHITECTURE],
    ),
    ContextLayerName.WORKING: RetrievalFilters(categories=[MemoryCategory.WORKING]),
    ContextLayerName.HISTORY: RetrievalFilters(categories=[MemoryCategory.EPISODIC]),
}
#: Session start/end markers carry no knowledge.
_SKIPPED_EVENTS = {EventType.SESSION_STARTED.value, EventType.SESSION_ENDED.value}
_TITLE_CHARS = 120
#: (memory content, event summary, project description): full, then compact.
_FULL = (400, 200, 600)
_COMPACT = (100, 80, 120)
_EMPTY_NOTE = (
    "Project knowledge: none stored yet. Use the MemSync MCP tools "
    "(save_memory, record_event) to keep durable decisions and context."
)


@dataclass(frozen=True)
class _Entry:
    item: ContextItem
    full: str
    compact: str


def _one_line(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit].rstrip() + "…"


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def _overlap(terms: list[str], text: str) -> float:
    if not terms:
        return 0.0
    folded = text.casefold()
    return sum(term in folded for term in terms) / len(terms)


def _event_summary(event: Event) -> str:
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
            return value
    parts = []
    for key in sorted(payload)[:4]:
        value = payload[key]
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
        parts.append(f"{key}={value}")
    return "; ".join(parts)


def _project_entry(project: Project) -> _Entry:
    description = redact_text(project.description or "")
    return _Entry(
        ContextItem(kind="project", id=project.id),
        f"- {_one_line(description, _FULL[2])}",
        f"- {_one_line(description, _COMPACT[2])}",
    )


def _memory_entry(memory: Memory) -> _Entry:
    agent = memory.source_agent.name if memory.source_agent else None
    # Redact before truncating, so a cut can never expose part of a secret.
    title = _one_line(redact_text(memory.title), _TITLE_CHARS)
    content = redact_text(memory.content)
    ref = f"(mem {str(memory.id)[:8]}{f', {agent}' if agent else ''})"
    full, compact = (
        f"- [{memory.memory_type}] {title}: {_one_line(content, size[0])} {ref}"
        for size in (_FULL, _COMPACT)
    )
    return _Entry(
        ContextItem(
            kind="memory",
            id=memory.id,
            source_agent=agent,
            source_event_id=memory.source_event_id,
            source_session_id=memory.source_session_id,
            memory_type=memory.memory_type,
            extraction_method=memory.extraction_method,
            confidence=memory.confidence,
            version=memory.version,
        ),
        full,
        compact,
    )


def _event_entry(event: Event, summary: str) -> _Entry:
    agent = event.agent.name
    head = f"- {event.timestamp:%Y-%m-%d %H:%M} {event.event_type} ({agent}): "
    full, compact = (
        head + _one_line(summary, size[1]) for size in (_FULL, _COMPACT)
    )
    return _Entry(
        ContextItem(
            kind="event",
            id=event.id,
            source_agent=agent,
            source_session_id=event.session_id,
        ),
        full,
        compact,
    )


async def _layer_memories(
    session: AsyncSession,
    project_id: uuid.UUID,
    filters: RetrievalFilters,
    query: str | None,
    terms: list[str],
    limit: int,
    settings: Settings,
    provider: embedding.EmbeddingProvider | None,
) -> list[Memory]:
    """Return a layer's memories, most relevant first.

    Hybrid search hits lead. The rest of the ranked pool follows, ordered by
    how many query words it mentions, because search requires every word.
    """

    async def retrieve(text: str | None) -> list[Memory]:
        result = await retrieval_service.retrieve_memories(
            session,
            project_id,
            text,
            filters=filters,
            limit=limit,
            settings=settings,
            provider=provider,
        )
        return [item.memory for item in result.items]

    pool = await retrieve(None)
    if query is None:
        return pool
    hits = await retrieve(query)
    found = {memory.id for memory in hits}
    rest = [memory for memory in pool if memory.id not in found]
    rest.sort(  # stable: ties keep the retrieval ranking
        key=lambda m: _overlap(terms, f"{m.title} {m.content}"), reverse=True
    )
    return (hits + rest)[:limit]


async def assemble_context(
    session: AsyncSession,
    project_id: uuid.UUID,
    query: str | None = None,
    *,
    token_budget: int | None = None,
    max_chars: int | None = None,
    layer_limit: int = DEFAULT_LAYER_LIMIT,
    event_limit: int = DEFAULT_EVENT_LIMIT,
    counter: TokenCounter | None = None,
    provider: embedding.EmbeddingProvider | None = None,
    settings: Settings | None = None,
) -> AssembledContext:
    """Assemble one project's layered context within a hard budget.

    ``query`` describes the current task and only affects ordering. A budget too
    small for the header yields an empty ``text``.
    """
    settings = settings or get_settings()
    budget = settings.context_token_budget if token_budget is None else token_budget
    if not 1 <= budget <= MAX_TOKEN_BUDGET:
        raise InvalidDataError(
            f"token_budget must be between 1 and {MAX_TOKEN_BUDGET}."
        )
    if max_chars is not None and max_chars < 1:
        raise InvalidDataError("max_chars must be positive.")
    if not 1 <= layer_limit <= retrieval_service.MAX_PAGE_SIZE:
        raise InvalidDataError(
            f"layer_limit must be between 1 and {retrieval_service.MAX_PAGE_SIZE}."
        )
    if not 0 <= event_limit <= event_service.MAX_LIST_LIMIT:
        raise InvalidDataError(
            f"event_limit must be between 0 and {event_service.MAX_LIST_LIMIT}."
        )
    query = (query or "").strip() or None
    terms = query.casefold().split() if query else []
    counter = counter or build_token_counter(settings)
    project = await get_project(session, project_id)

    layers: dict[ContextLayerName, list[_Entry]] = {name: [] for name in LAYER_TITLES}
    if project.description and project.description.strip():
        layers[ContextLayerName.OVERVIEW].append(_project_entry(project))

    seen: set[tuple[str, str]] = set()
    seen_texts: set[str] = set()
    for name, filters in _LAYER_FILTERS.items():
        for memory in await _layer_memories(
            session,
            project_id,
            filters,
            query,
            terms,
            layer_limit,
            settings,
            provider,
        ):
            key = (_normalized(memory.title), _normalized(memory.content))
            if key in seen:
                continue
            seen.add(key)
            seen_texts.update(key)
            layers[name].append(_memory_entry(memory))

    if event_limit:
        # Over-fetch so markers and repeats do not crowd out real activity.
        events = await event_service.list_events(
            session,
            project_id,
            limit=min(event_limit * 3, event_service.MAX_LIST_LIMIT),
        )
        activity: list[tuple[Event, str]] = []
        for event in events:
            if event.event_type in _SKIPPED_EVENTS:
                continue
            summary = redact_text(_event_summary(event))
            key = _normalized(summary)
            if not key or key in seen_texts:
                continue
            seen_texts.add(key)
            activity.append((event, summary))
        activity.sort(key=lambda pair: _overlap(terms, pair[1]), reverse=True)
        layers[ContextLayerName.WORKING].extend(
            _event_entry(event, summary)
            for event, summary in activity[:event_limit]
        )

    header = redact_text(
        f"MemSync shared memory for project '{_one_line(project.name, 200)}' "
        f"(project_id: {project.id})."
    )
    lines: dict[ContextLayerName, list[str]] = {name: [] for name in LAYER_TITLES}
    items: dict[ContextLayerName, list[ContextItem]] = {
        name: [] for name in LAYER_TITLES
    }

    def render(*notes: str) -> str:
        parts = [header]
        for name, title in LAYER_TITLES.items():
            if lines[name]:
                parts += ["", f"{title}:", *lines[name]]
        for note in notes:
            parts += ["", note]
        return "\n".join(parts)

    def fits(text: str) -> bool:
        if max_chars is not None and len(text) > max_chars:
            return False
        return counter.count(text) <= budget

    total = sum(len(entries) for entries in layers.values())

    def fill(*reserved: str) -> int:
        """Add entries while they fit beside ``reserved``; return how many."""
        for name in LAYER_TITLES:
            lines[name].clear()
            items[name].clear()
        queues = {name: deque(entries) for name, entries in layers.items()}
        added = 0
        while any(queues.values()):
            for name, queue in queues.items():
                if not queue:
                    continue
                entry = queue.popleft()
                for line in (entry.full, entry.compact):
                    lines[name].append(line)
                    if fits(render(*reserved)):
                        items[name].append(
                            entry.item.model_copy(
                                update={"compacted": line != entry.full}
                            )
                        )
                        added += 1
                        break
                    lines[name].pop()
        return added

    def omission(count: int) -> str:
        return f"({count} more item(s) omitted; use search_memory.)"

    omitted = total
    text = ""
    if fits(render()):
        omitted = total - fill()
        # Say that something is missing, unless that would leave no content.
        if omitted:
            added = fill(omission(total))
            omitted = total - (added or fill())
        text = render()
        note = omission(omitted) if omitted else None
        if not total:
            note = _EMPTY_NOTE
        if note and fits(render(note)):
            text = render(note)

    return AssembledContext(
        project_id=project.id,
        project_name=project.name,
        query=query,
        text=text,
        token_count=counter.count(text) if text else 0,
        token_budget=budget,
        tokenizer=counter.name,
        layers=[
            ContextLayer(name=name, title=title, items=items[name])
            for name, title in LAYER_TITLES.items()
        ],
        omitted=omitted,
    )


__all__ = [
    "DEFAULT_EVENT_LIMIT",
    "DEFAULT_LAYER_LIMIT",
    "LAYER_TITLES",
    "MAX_TOKEN_BUDGET",
    "assemble_context",
]
