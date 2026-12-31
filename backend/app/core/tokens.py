"""Token counting for hard context budgets.

``MEMSYNC_CONTEXT_TOKENIZER`` selects the counter:

- ``auto`` (default): ``tiktoken`` when it is installed and
  ``TIKTOKEN_CACHE_DIR`` points at a provisioned cache, else the fallback, so
  the default never downloads anything;
- ``chars``: the deterministic character fallback;
- ``tiktoken`` or ``tiktoken:<encoding>``: an optional, separately installed
  ``tiktoken``; the fallback is used if it cannot be loaded.

The fallback counts ``ceil(ASCII characters / chars_per_token)`` plus one token
per UTF-8 byte of every non-ASCII character.
"""

from __future__ import annotations

import importlib
import math
import os
from typing import Protocol

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

DEFAULT_TIKTOKEN_ENCODING = "cl100k_base"


class TokenCounter(Protocol):
    """Counts the tokens of a text. ``name`` identifies the method used."""

    name: str

    def count(self, text: str) -> int: ...


class CharTokenCounter:
    """Dependency-free deterministic fallback."""

    def __init__(self, chars_per_token: int = 4) -> None:
        if chars_per_token < 1:
            raise ValueError("chars_per_token must be positive")
        self.chars_per_token = chars_per_token
        self.name = f"chars/{chars_per_token}"

    def count(self, text: str) -> int:
        ascii_chars = 0
        other_bytes = 0
        for char in text:
            if char.isascii():
                ascii_chars += 1
            else:
                other_bytes += len(char.encode("utf-8", "replace"))
        return math.ceil(ascii_chars / self.chars_per_token) + other_bytes


class TiktokenCounter:
    """Exact counts for one ``tiktoken`` encoding."""

    def __init__(self, encoding: str = DEFAULT_TIKTOKEN_ENCODING) -> None:
        self._encoding = importlib.import_module("tiktoken").get_encoding(encoding)
        self.name = f"tiktoken:{encoding}"

    def count(self, text: str) -> int:
        return len(self._encoding.encode(text, disallowed_special=()))


def build_token_counter(settings: Settings) -> TokenCounter:
    """Return the configured counter; never fails because of a tokenizer."""
    fallback = CharTokenCounter(settings.context_fallback_chars_per_token)
    choice = settings.context_tokenizer.strip()
    kind, _, encoding = choice.partition(":")
    kind = kind.lower()
    if kind == "chars":
        return fallback
    if kind == "auto":
        if not os.environ.get("TIKTOKEN_CACHE_DIR"):
            return fallback
    elif kind != "tiktoken":
        logger.warning("Unknown context tokenizer; using %s", fallback.name)
        return fallback
    try:
        return TiktokenCounter(encoding or DEFAULT_TIKTOKEN_ENCODING)
    except Exception as exc:  # missing package, unknown encoding, offline
        log = logger.debug if kind == "auto" else logger.warning
        log(
            "Tokenizer unavailable (%s); using %s",
            exc.__class__.__name__,
            fallback.name,
        )
        return fallback


__all__ = [
    "CharTokenCounter",
    "TiktokenCounter",
    "TokenCounter",
    "build_token_counter",
]
