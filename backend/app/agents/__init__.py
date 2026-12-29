"""Agent adapters: translate agent-specific lifecycle events into universal MemSync events."""

from app.agents.base import AgentAdapter, AgentHookResult, EventDraft
from app.agents.claude import ClaudeAdapter

__all__ = ["AgentAdapter", "AgentHookResult", "ClaudeAdapter", "EventDraft"]
