"""Secret redaction for event payloads, memory content and log messages.

This is a best-effort, deterministic safeguard for obvious secrets. It does not
replace careful handling of credentials: tokens should still never be logged or
persisted in the first place.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_URL_CREDENTIALS_RE = re.compile(
    r"(?P<prefix>[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)(?P<secret>[^@\s/]+)(?=@)"
)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(?P<scheme>bearer|basic)\s+(?P<secret>[A-Za-z0-9._~+/=-]{8,})"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(?P<key>password|passwd|pwd|secret|client_secret|api[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|token|authorization)\b"
    r"(?P<sep>\s*[:=]\s*)(?P<quote>[\"']?)(?P<value>[^\s\"',;]+)(?P=quote)"
)
_TOKEN_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
)

_SECRET_KEY_NAMES = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "authorization",
        "auth",
        "cookie",
        "set_cookie",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "client_secret",
        "private_key",
        "secret_key",
        "api_secret",
        "access_key",
        "secret_access_key",
        "credentials",
        "credential",
    }
)
_SECRET_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_secret",
    "_token",
    "_api_key",
    "_private_key",
    "_credential",
    "_credentials",
)


def is_secret_key(key: str) -> bool:
    """Return True when a mapping key looks like it holds a secret value."""
    normalized = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
    if not normalized:
        return False
    if normalized in _SECRET_KEY_NAMES:
        return True
    return normalized.endswith(_SECRET_KEY_SUFFIXES)


def _redact_kv(match: re.Match[str]) -> str:
    return (
        f"{match.group('key')}{match.group('sep')}"
        f"{match.group('quote')}{REDACTED}{match.group('quote')}"
    )


def redact_text(text: str) -> str:
    """Redact obvious secrets from a string."""
    if not text:
        return text
    result = _PRIVATE_KEY_RE.sub(REDACTED, text)
    result = _URL_CREDENTIALS_RE.sub(lambda m: f"{m.group('prefix')}{REDACTED}", result)
    result = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group('scheme')} {REDACTED}", result)
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub(REDACTED, result)
    result = _KV_SECRET_RE.sub(_redact_kv, result)
    return result


def redact_data(value: Any) -> Any:
    """Recursively redact secrets in JSON-like data (dicts, lists, strings)."""
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_secret_key(key) and item not in (None, ""):
                redacted[key] = REDACTED
            else:
                redacted[key] = redact_data(item)
        return redacted
    if isinstance(value, list):
        return [redact_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_data(item) for item in value)
    if isinstance(value, str):
        return redact_text(value)
    return value
