from __future__ import annotations

import io
import logging
import sys

from app.core.logging import get_logger, setup_logging
from app.core.redaction import REDACTED


def test_logs_go_to_stderr_and_redact_secrets(monkeypatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    setup_logging("INFO")
    try:
        logger = get_logger("tests.logging")
        logger.info("request with api_key=sk-1234567890abcdefghijklmnop")
        try:
            raise RuntimeError("password=supersecret")
        except RuntimeError:
            logger.exception(
                "failed with token=ghp_abcdefghijklmnopqrstuvwxyz0123456789"
            )
    finally:
        memsync_logger = logging.getLogger("memsync")
        for handler in list(memsync_logger.handlers):
            memsync_logger.removeHandler(handler)

    output = stream.getvalue()
    assert "sk-1234567890abcdefghijklmnop" not in output
    assert "supersecret" not in output
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in output
    assert REDACTED in output
    assert "memsync.tests.logging" in output


def test_get_logger_stays_in_memsync_namespace() -> None:
    assert get_logger().name == "memsync"
    assert get_logger("memsync").name == "memsync"
    assert get_logger("app.services").name == "memsync.app.services"
    assert get_logger("memsync.api").name == "memsync.api"
