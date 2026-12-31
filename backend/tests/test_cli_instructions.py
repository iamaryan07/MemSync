"""CLI for agent instructions and OpenCode setup on real PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker
from typer.testing import CliRunner

from app.core.config import get_settings
from app.database.connection import create_database_engine
from app.database.models import Project
from app.schemas.project import ProjectCreate
from app.services import project_service
from memsync_cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def cli_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_database_url: str
) -> Iterator[None]:
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", test_database_url)
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "memsync.env"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def project(tmp_path: Path, test_database_url: str) -> Iterator[tuple[Path, uuid.UUID]]:
    root = (tmp_path / "repo").resolve()
    root.mkdir()

    def _run(operation):
        async def _inner():
            engine = create_database_engine(
                test_database_url, pool_size=1, max_overflow=0
            )
            try:
                maker = async_sessionmaker(engine, expire_on_commit=False)
                async with maker() as session:
                    result = await operation(session)
                    await session.commit()
                    return result
            finally:
                await engine.dispose()

        return asyncio.run(_inner())

    created = _run(
        lambda s: project_service.create_project(
            s, ProjectCreate(name="m15", root_path=str(root))
        )
    )
    yield root, created.id
    _run(lambda s: s.execute(delete(Project).where(Project.id == created.id)))


def invoke(*args: str):
    return runner.invoke(app, list(args))


def test_connect_opencode_uses_the_registered_project(project) -> None:
    root, project_id = project
    result = invoke("connect", "opencode", "--path", str(root))
    assert result.exit_code == 0, result.output
    assert "Verified" in result.output and "No OpenCode hooks" in result.output
    assert str(project_id) in (root / "AGENTS.md").read_text()
    config = json.loads((root / "opencode.json").read_text())
    assert "memsync" in config["mcp"]["servers"]

    again = invoke("connect", "opencode", "--path", str(root), "--no-verify")
    assert again.output.count("unchanged:") == 2


def test_install_and_status_for_all_agents(project) -> None:
    root, project_id = project
    for agent in ("claude", "codex", "opencode"):
        result = invoke("instructions", "install", agent, "--path", str(root))
        assert result.exit_code == 0, result.output

    status = invoke("instructions", "status", "--path", str(root))
    assert "CLAUDE.md: installed for claude" in status.output
    assert "AGENTS.md: installed for codex, opencode" in status.output
    assert "no project memsync server" in status.output
    assert str(project_id) in status.output


def test_errors_write_nothing(tmp_path: Path, project) -> None:
    other = tmp_path / "unregistered"
    other.mkdir()
    for args in (
        ("connect", "opencode", "--path", str(other)),
        ("instructions", "install", "claude", "--path", str(other)),
        ("instructions", "install", "cursor", "--path", str(other)),
        ("instructions", "install", "claude", "--path", str(other), "-p", str(uuid.uuid4())),
    ):
        result = invoke(*args)
        assert result.exit_code == 1, result.output
        assert "Error:" in result.output and "Traceback" not in result.output
    assert list(other.iterdir()) == []


def test_show_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = invoke("instructions", "show", "codex")
    assert result.exit_code == 0 and "<project-id>" in result.output
    assert invoke("instructions", "show", "cursor").exit_code == 1
    assert not (tmp_path / "AGENTS.md").exists()
