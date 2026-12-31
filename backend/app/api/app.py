"""FastAPI application factory."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api.errors import register_exception_handlers
from app.api.routes import (
    admin,
    events,
    health,
    management,
    memories,
    projects,
    sessions,
)
from app.database.connection import dispose_engine

API_PREFIX = "/api/v1"


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Release pooled database connections when the server shuts down."""
    try:
        yield
    finally:
        await dispose_engine()


def create_app() -> FastAPI:
    """Build a configured FastAPI application instance."""
    application = FastAPI(
        title="MemSync API",
        description="Local-first shared memory engine for AI coding agents.",
        version=__version__,
        lifespan=_lifespan,
    )
    register_exception_handlers(application)
    for router in (
        health.router,
        projects.router,
        sessions.router,
        events.router,
        memories.router,
        admin.router,
        management.router,
    ):
        application.include_router(router, prefix=API_PREFIX)
    return application
