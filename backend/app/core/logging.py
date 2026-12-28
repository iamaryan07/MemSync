"""Logging configuration.

All MemSync logging goes to stderr so that the MCP stdio server can never mix
log output with protocol messages. A redacting filter strips obvious secrets
from messages and tracebacks before they are written.
"""

from __future__ import annotations

import logging
import sys
import traceback

from app.core.config import get_settings
from app.core.redaction import redact_text

_HANDLER_MARKER = "_memsync_handler"


class RedactingFilter(logging.Filter):
    """Redact secrets from the final message and exception text of a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive formatting fallback
            message = str(record.msg)
        record.msg = redact_text(message)
        record.args = None

        if record.exc_info:
            formatted = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = redact_text(formatted)
            record.exc_info = None

        if record.stack_info:
            record.stack_info = redact_text(record.stack_info)
        return True


def setup_logging(level: str | None = None) -> None:
    """Configure the ``memsync`` logger hierarchy to write redacted logs to stderr."""
    settings = get_settings()
    resolved_level = (level or settings.log_level).upper()

    logger = logging.getLogger("memsync")
    logger.setLevel(resolved_level)
    logger.propagate = False

    for handler in list(logger.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            logger.removeHandler(handler)

    handler = logging.StreamHandler(sys.stderr)
    setattr(handler, _HANDLER_MARKER, True)
    handler.setLevel(resolved_level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a logger inside the ``memsync`` hierarchy."""
    if not name:
        return logging.getLogger("memsync")
    if name == "memsync" or name.startswith("memsync."):
        return logging.getLogger(name)
    return logging.getLogger(f"memsync.{name}")
