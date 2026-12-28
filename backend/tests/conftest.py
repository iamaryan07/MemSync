"""Shared pytest fixtures.

Database tests run against a real PostgreSQL database named ``memsync_test``
(created freshly at the start of each test session and migrated with Alembic).
No SQLite fallback is used. Start PostgreSQL with ``docker compose up -d``
before running the suite.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.api.app import create_app
from app.core.config import REPO_ROOT, get_settings, normalize_async_database_url
from app.core.exceptions import ConfigurationError
from app.database.connection import create_database_engine, get_db_session

TEST_DATABASE_NAME = "memsync_test"
_DB_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _resolve_test_database_url() -> str:
    explicit = os.environ.get("MEMSYNC_TEST_DATABASE_URL")
    if explicit:
        url = normalize_async_database_url(explicit)
    else:
        base_url = get_settings().resolved_database_url
        parsed = make_url(base_url)
        url = parsed.set(database=TEST_DATABASE_NAME).render_as_string(hide_password=False)

    parsed = make_url(url)
    database = parsed.database or ""
    if not database.endswith("_test") or not _DB_NAME_PATTERN.match(database):
        raise ValueError(
            "Refusing to use a test database whose name does not end with '_test' "
            f"(got {database!r})."
        )
    return url


async def _recreate_test_database(url: str) -> None:
    parsed = make_url(url)
    database = parsed.database
    assert database is not None
    admin = await asyncpg.connect(
        user=parsed.username,
        password=parsed.password,
        host=parsed.host or "127.0.0.1",
        port=parsed.port or 5432,
        database="postgres",
    )
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{database}"')
    finally:
        await admin.close()


def _run_migrations(url: str) -> None:
    config = Config(str(REPO_ROOT / "backend" / "alembic.ini"))
    config.attributes["database_url"] = url
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """Return the URL of a freshly created, migrated test database."""
    try:
        url = _resolve_test_database_url()
    except (ConfigurationError, ValueError) as exc:
        pytest.fail(
            "PostgreSQL test configuration is unavailable: "
            f"{exc}\nStart the database with `docker compose up -d` and configure .env.",
            pytrace=False,
        )

    try:
        asyncio.run(_recreate_test_database(url))
    except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
        pytest.fail(
            f"Cannot prepare PostgreSQL test database ({exc}). "
            "Is the database running? Try `docker compose up -d`.",
            pytrace=False,
        )

    try:
        _run_migrations(url)
    except Exception as exc:
        pytest.fail(f"Failed to apply Alembic migrations to the test database: {exc}")
    return url


@pytest.fixture
async def db_engine(test_database_url: str) -> AsyncIterator[AsyncEngine]:
    """Function-scoped engine bound to the test database."""
    engine = create_database_engine(test_database_url, pool_size=2, max_overflow=0)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Session wrapped in an outer transaction that is rolled back after each test.

    Service-level ``commit()`` calls release savepoints inside this outer
    transaction, so each test stays isolated while still exercising real commit
    behavior.
    """
    async with db_engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            autoflush=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            if transaction.is_active:
                await transaction.rollback()


@pytest.fixture
def api_app(db_session: AsyncSession) -> FastAPI:
    """FastAPI app whose DB dependency resolves to the test-scoped session."""
    application = create_app()

    async def _override_get_db_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    application.dependency_overrides[get_db_session] = _override_get_db_session
    return application


@pytest.fixture
async def api_client(api_app: FastAPI) -> AsyncIterator[AsyncClient]:
    """In-process HTTP client bound to the FastAPI app (no network socket)."""
    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
