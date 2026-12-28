"""ASGI entrypoint for the MemSync HTTP API.

Run with ``uvicorn app.main:app`` or ``python -m app.main``.
"""

from __future__ import annotations

import uvicorn

from app.api.app import create_app
from app.core.config import get_settings
from app.core.logging import setup_logging

app = create_app()


def main() -> None:
    """Start the API server on the configured local host/port."""
    setup_logging()
    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.api_host,
        port=settings.api_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
