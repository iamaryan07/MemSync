"""Common adapter interface for agent integrations.

Each adapter translates agent-specific lifecycle information (for example
Claude Code hook payloads) into MemSync's universal event format. Adapters are
pure: they never touch the database or provider credentials. The shared hook
runner persists the resulting drafts through the service layer.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar

from app.schemas.event import EventType


@dataclass(frozen=True)
class EventDraft:
    """A validated, agent-independent event ready to be persisted."""

    event_id: str
    event_type: EventType
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class AgentHookResult:
    """Translated hook invocation.

    ``events`` may be empty for informational hook calls (for example a
    SessionStart that only injects context). ``include_context`` asks the
    runner to inject bounded project context for the current project.
    """

    agent: str
    hook_name: str
    session_external_id: str
    cwd: str | None = None
    events: tuple[EventDraft, ...] = ()
    include_context: bool = False


class AgentAdapter(ABC):
    """Base class for agent-specific hook adapters."""

    agent: ClassVar[str]

    @abstractmethod
    def translate_hook(
        self,
        payload: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> AgentHookResult | None:
        """Translate one raw hook payload into universal events.

        Returns ``None`` for recognised hook notifications that MemSync
        intentionally ignores (for example future/unknown events). Raises
        :class:`app.core.exceptions.InvalidDataError` for malformed input.
        """
