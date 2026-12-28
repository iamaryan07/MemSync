"""Async SQLAlchemy engine and session management.

Every process (FastAPI server, MCP server, CLI, hook bridge) owns its own
engine created lazily from environment-backed settings. Services receive an
``AsyncSession`` from the caller so transactions can span multiple operations.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_engine_url: str | None = None


def create_database_engine(
    database_url: str,
    *,
    echo: bool = False,
    pool_size: int = 5,
    max_overflow: int = 10,
) -> AsyncEngine:
    """Create a new async engine. Useful for tests and isolated tooling."""
    return create_async_engine(
        database_url,
        echo=echo,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
    )


def get_engine() -> AsyncEngine:
    """Return the process-wide engine, creating it on first use."""
    global _engine, _session_factory, _engine_url

    database_url = get_settings().resolved_database_url
    if _engine is None or _engine_url != database_url:
        _engine = create_database_engine(database_url)
        _session_factory = async_sessionmaker(
            _engine,
            expire_on_commit=False,
            autoflush=False,
        )
        _engine_url = database_url
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the process-wide session factory."""
    get_engine()
    if _session_factory is None:  # pragma: no cover - defensive
        raise RuntimeError("Database session factory was not initialized")
    return _session_factory


async def dispose_engine() -> None:
    """Dispose the process-wide engine and reset module state."""
    global _engine, _session_factory, _engine_url

    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
    _engine_url = None


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Yield a session and always close it; roll back on unhandled errors."""
    session = get_session_factory()()
    try:
        yield session
    except BaseException:
        await session.rollback()
        raise
    finally:
        await session.close()


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency that yields a request-scoped database session."""
    async with session_scope() as session:
        yield session
