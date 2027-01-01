"""Deterministic capture of durable statements from an agent's final reply.

Hooks see no "decision" or "bug fixed" lifecycle event, so the only reliable
source is the reply that ends a turn. Two forms are recognised:

- marker lines the instruction templates ask for: ``Decision: ...``,
  ``Fixed: ...``;
- a few unambiguous first-person phrasings ("I decided to ...",
  "Fixed the ... bug ...").

Only the matched statement is kept, never the reply. Extraction turns these
into candidates that are never auto-activated.
"""

from __future__ import annotations

import hashlib
import re

from app.core.redaction import redact_text
from app.schemas.event import STOP_HOOK_ORIGIN, EventType

MAX_STATEMENTS = 5
MAX_STATEMENT_CHARS = 500
MIN_STATEMENT_CHARS = 12
MAX_SCAN_CHARS = 50_000

_CODE_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_LIST_PREFIX = re.compile(r"^\s*(?:[-*+]|\d+[.)]|#{1,6}|>)\s+")
_MARKER = re.compile(
    r"^(?P<label>decision|fixed|bug ?fix|root cause)\s*:\s*(?P<text>.+)$",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_DECISION_CUE = re.compile(
    r"^(?:(?:i|we)(?:'ve| have)? )?(?:decided|chose|opted) (?:to|on|that|against)\b",
    re.IGNORECASE,
)
_FIX_CUE = re.compile(
    r"^(?:(?:i|we)(?:'ve| have)? )?(?:also )?fixed (?:a|an|the) "
    r".*\b(?:bug|error|crash|issue|failure|leak|regression)\b",
    re.IGNORECASE,
)


def _classify(line: str) -> list[tuple[EventType, str]]:
    marker = _MARKER.match(line)
    if marker:
        kind = (
            EventType.DECISION_RECORDED
            if marker["label"].lower() == "decision"
            else EventType.ERROR_RESOLVED
        )
        return [(kind, marker["text"].strip())]
    found = []
    for sentence in _SENTENCE_END.split(line):
        if _DECISION_CUE.match(sentence):
            found.append((EventType.DECISION_RECORDED, sentence))
        elif _FIX_CUE.match(sentence):
            found.append((EventType.ERROR_RESOLVED, sentence))
    return found


def extract_statements(reply: str) -> list[tuple[EventType, dict[str, str], str]]:
    """Return ``(event type, payload, content digest)`` for each statement."""
    # Redact before splitting, so a multi-line secret cannot slip through.
    text = _CODE_BLOCK.sub("", redact_text(reply[:MAX_SCAN_CHARS]))
    results: list[tuple[EventType, dict[str, str], str]] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = _LIST_PREFIX.sub("", raw).replace("**", "").strip()
        for event_type, statement in _classify(line):
            statement = statement[:MAX_STATEMENT_CHARS].strip()
            key = statement.casefold()
            if (
                len(statement) < MIN_STATEMENT_CHARS
                or statement.endswith("?")
                or key in seen
            ):
                continue
            seen.add(key)
            field = (
                "decision" if event_type is EventType.DECISION_RECORDED else "error"
            )
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
            results.append(
                (event_type, {field: statement, "origin": STOP_HOOK_ORIGIN}, digest)
            )
            if len(results) >= MAX_STATEMENTS:
                return results
    return results
