"""CLI tests: init, database commands, project commands, connect, status, doctor."""

from __future__ import annotations

import asyncio
import json
import re
import stat
import subprocess
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from app.core.config import get_settings
from app.core.exceptions import IntegrationError
from app.database.connection import create_database_engine
from app.database.models import Project
from app.integrations.claude import connect_claude, inspect_claude
from app.integrations.claude_hooks import (
    CLAUDE_HOOK_EVENTS,
    inspect_claude_hooks,
)
from app.integrations.codex import connect_codex, inspect_codex
from app.integrations.codex_hooks import (
    CODEX_HOOK_EVENTS,
    codex_hooks_path,
    inspect_codex_hooks,
)
from app.integrations.hook_config import handler_is_memsync, resolve_hook_launch
from app.integrations.mcp_config import McpLaunchSpec, resolve_mcp_launch
from memsync_cli.main import app

runner = CliRunner()
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_CONFIG_ENV_VARS = (
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "MEMSYNC_API_URL",
    "MEMSYNC_API_HOST",
    "MEMSYNC_API_PORT",
    "MEMSYNC_LOG_LEVEL",
)


@pytest.fixture
def cli_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    test_database_url: str,
) -> Iterator[dict[str, Path]]:
    """Isolated CLI environment wired to the real test PostgreSQL database."""
    paths = {
        "config_dir": tmp_path / "memsync-config",
        "env_file": tmp_path / "memsync.env",
        "claude_dir": tmp_path / "claude-config",
        "codex_dir": tmp_path / "codex-home",
    }
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", test_database_url)
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(paths["config_dir"]))
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(paths["env_file"]))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(paths["claude_dir"]))
    monkeypatch.setenv("CODEX_HOME", str(paths["codex_dir"]))
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        yield paths
    finally:
        get_settings.cache_clear()


@pytest.fixture
def project_cleanup(test_database_url: str) -> Iterator[list[str]]:
    """Remove projects (and cascaded rows) created by a CLI test."""
    roots: list[str] = []
    yield roots
    if not roots:
        return

    async def _cleanup() -> None:
        engine = create_database_engine(test_database_url, pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as session:
                await session.execute(
                    delete(Project).where(Project.root_path.in_(roots))
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_cleanup())


def _fetch_project(test_database_url: str, project_id: str) -> Project | None:
    async def _fetch() -> Project | None:
        engine = create_database_engine(test_database_url, pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as session:
                return await session.scalar(
                    select(Project).where(Project.id == project_id)
                )
        finally:
            await engine.dispose()

    return asyncio.run(_fetch())


def test_init_creates_config_and_env_and_is_idempotent(
    cli_env: dict[str, Path], test_database_url: str
) -> None:
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    assert "Created environment file" in result.output
    assert "Initialized MemSync config" in result.output
    assert "connected and up to date" in result.output

    env_file = cli_env["env_file"]
    config_file = cli_env["config_dir"] / "config.json"
    assert env_file.is_file()
    assert config_file.is_file()

    env_text = env_file.read_text(encoding="utf-8")
    assert "POSTGRES_USER=memsync" in env_text
    assert "POSTGRES_DB=memsync" in env_text
    password_match = re.search(r"^POSTGRES_PASSWORD=(.+)$", env_text, re.MULTILINE)
    assert password_match is not None
    generated_password = password_match.group(1)
    assert generated_password
    assert generated_password != "change-me-local-dev-password"
    assert len(generated_password) >= 24

    config = json.loads(config_file.read_text(encoding="utf-8"))
    assert config["schema_version"] == 1
    assert config["api_url"] == "http://127.0.0.1:8000"
    assert config["initialized_at"]
    test_db_name = make_url(test_database_url).database
    assert config["database"] == {
        "host": "127.0.0.1",
        "port": make_url(test_database_url).port,
        "database": test_db_name,
    }
    config_text = config_file.read_text(encoding="utf-8")
    assert generated_password not in config_text
    assert make_url(test_database_url).password not in config_text
    # Machine-local files are private to the user.
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(cli_env["config_dir"].stat().st_mode) == 0o700

    second = runner.invoke(app, ["init"])
    assert second.exit_code == 0, second.output
    assert "Using existing environment file" in second.output
    assert "Using existing MemSync config" in second.output
    assert env_file.read_text(encoding="utf-8") == env_text
    assert config_file.read_text(encoding="utf-8") == config_text


def test_init_guides_database_setup_when_postgres_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "env"
    config_dir = tmp_path / "config"
    monkeypatch.setenv(
        "MEMSYNC_DATABASE_URL",
        "postgresql+asyncpg://memsync:supersecret@127.0.0.1:1/memsync",
    )
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(env_file))
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(config_dir))
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["init"])
    finally:
        get_settings.cache_clear()

    assert result.exit_code == 0, result.output
    assert "Database: not reachable yet" in result.output
    assert "docker compose" in result.output
    assert "memsync db setup" in result.output
    assert "supersecret" not in result.output
    assert env_file.is_file()
    config_text = (config_dir / "config.json").read_text(encoding="utf-8")
    assert "supersecret" not in config_text
    assert json.loads(config_text)["database"] == {
        "host": "127.0.0.1",
        "port": 1,
        "database": "memsync",
    }


def test_db_status_and_setup(
    cli_env: dict[str, Path], test_database_url: str
) -> None:
    password = make_url(test_database_url).password or ""
    status_result = runner.invoke(app, ["db", "status"])
    assert status_result.exit_code == 0, status_result.output
    assert "Database: connected" in status_result.output
    assert "Schema: current (0006_phase2_retrieval_indexes)" in status_result.output
    assert "***" in status_result.output
    assert password not in status_result.output

    setup_result = runner.invoke(app, ["db", "setup"])
    assert setup_result.exit_code == 0, setup_result.output
    assert "Database is ready." in setup_result.output
    assert "0006_phase2_retrieval_indexes (latest)" in setup_result.output
    assert password not in setup_result.output

    setup_again = runner.invoke(app, ["db", "setup"])
    assert setup_again.exit_code == 0, setup_again.output


def test_db_status_without_configuration_is_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MEMSYNC_DATABASE_URL", raising=False)
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["db", "status"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1
    assert "Database: not configured" in result.output
    assert "POSTGRES_USER" in result.output
    assert "memsync init" in result.output


def test_db_commands_report_unavailable_database_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "MEMSYNC_DATABASE_URL",
        "postgresql+asyncpg://memsync:supersecret@127.0.0.1:1/memsync",
    )
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path / "config"))
    get_settings.cache_clear()
    try:
        status_result = runner.invoke(app, ["db", "status"])
        setup_result = runner.invoke(app, ["db", "setup"])
    finally:
        get_settings.cache_clear()

    assert status_result.exit_code == 1
    assert "Database: unavailable" in status_result.output
    assert "docker compose up -d" in status_result.output
    assert "supersecret" not in status_result.output
    assert "Traceback" not in status_result.output

    assert setup_result.exit_code == 1
    assert "Could not apply database migrations" in setup_result.output
    assert "supersecret" not in setup_result.output
    assert "Traceback" not in setup_result.output


def test_connect_claude_writes_user_scope_config_and_preserves_other_fields(
    cli_env: dict[str, Path],
) -> None:
    claude_dir = cli_env["claude_dir"]
    claude_dir.mkdir(parents=True)
    config_file = claude_dir / ".claude.json"
    original_data = {
        "userID": "keep-me",
        "mcpServers": {"other": {"type": "stdio", "command": "other-mcp", "args": []}},
        "projects": {"/some/project": {"allowedTools": []}},
    }
    config_file.write_text(json.dumps(original_data), encoding="utf-8")

    settings_file = claude_dir / "settings.json"
    settings_file.write_text(
        json.dumps({"model": "claude-sonnet-5"}) + "\n", encoding="utf-8"
    )

    result = runner.invoke(app, ["connect", "claude"])
    assert result.exit_code == 0, result.output
    assert "Claude Code MCP configuration written and verified." in result.output
    assert "required MemSync tools" in result.output
    assert str(config_file) in result.output
    assert "Claude Code hooks written and verified." in result.output
    assert str(settings_file) in result.output
    assert ", ".join(CLAUDE_HOOK_EVENTS) in result.output

    hook_state = inspect_claude_hooks()
    assert hook_state.valid and hook_state.configured
    assert hook_state.hook_events == CLAUDE_HOOK_EVENTS
    assert hook_state.matches(resolve_hook_launch())
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    assert settings["model"] == "claude-sonnet-5"
    configured_events = {
        event_name
        for event_name, groups in settings["hooks"].items()
        for group in groups
        for handler in group["hooks"]
        if handler_is_memsync(handler)
    }
    assert configured_events == set(CLAUDE_HOOK_EVENTS)
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600

    updated = json.loads(config_file.read_text(encoding="utf-8"))
    assert updated["userID"] == "keep-me"
    assert updated["projects"] == original_data["projects"]
    assert updated["mcpServers"]["other"] == original_data["mcpServers"]["other"]

    spec = resolve_mcp_launch()
    entry = updated["mcpServers"]["memsync"]
    assert entry == {
        "type": "stdio",
        "command": spec.command,
        "args": list(spec.args),
        "env": dict(spec.env),
    }
    assert entry["command"]
    assert entry["env"]["MEMSYNC_ENV_FILE"] == str(cli_env["env_file"].resolve())
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600

    state = inspect_claude()
    assert state.valid and state.configured and state.matches(spec)

    again = runner.invoke(app, ["connect", "claude"])
    assert again.exit_code == 0, again.output
    assert json.loads(config_file.read_text(encoding="utf-8"))["mcpServers"]["memsync"] == entry
    assert settings_file.read_text(encoding="utf-8") == json.dumps(
        settings, indent=2, ensure_ascii=False
    ) + "\n"


def test_connect_claude_preserves_existing_file_on_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    config_file = tmp_path / ".claude.json"
    original = '{"keep": true, "mcpServers": {}}\n'
    config_file.write_text(original, encoding="utf-8")

    bad_spec = McpLaunchSpec(command=str(tmp_path / "does-not-exist"))
    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_claude(bad_spec, verify=True)
    assert config_file.read_text(encoding="utf-8") == original
    assert "memsync" not in json.loads(config_file.read_text(encoding="utf-8"))["mcpServers"]

    config_file.unlink()
    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_claude(bad_spec, verify=True)
    assert not config_file.exists()


def test_connect_cli_reports_invalid_claude_config_without_overwriting(
    cli_env: dict[str, Path],
) -> None:
    claude_dir = cli_env["claude_dir"]
    claude_dir.mkdir(parents=True)
    config_file = claude_dir / ".claude.json"
    config_file.write_text("{ this is not json", encoding="utf-8")

    result = runner.invoke(app, ["connect", "claude"])
    assert result.exit_code == 1
    assert "not valid JSON" in result.output
    assert "Traceback" not in result.output
    assert config_file.read_text(encoding="utf-8") == "{ this is not json"


def test_connect_codex_writes_config_and_preserves_existing_toml(
    cli_env: dict[str, Path],
) -> None:
    codex_dir = cli_env["codex_dir"]
    codex_dir.mkdir(parents=True)
    config_file = codex_dir / "config.toml"
    original = (
        'model = "gpt-5"\n'
        'approval_policy = "on-request"\n'
        "\n"
        "[mcp_servers.other]\n"
        'command = "other-mcp"\n'
        'args = ["--flag"]\n'
        "\n"
        "# Keep this comment\n"
        "[profiles.fast]\n"
        'model = "gpt-5-mini"\n'
    )
    config_file.write_text(original, encoding="utf-8")

    result = runner.invoke(app, ["connect", "codex"])
    assert result.exit_code == 0, result.output
    assert "Codex MCP configuration written and verified." in result.output
    assert "required MemSync tools" in result.output
    assert str(config_file) in result.output

    text = config_file.read_text(encoding="utf-8")
    assert "# Keep this comment" in text
    assert text.count("[mcp_servers.memsync]") == 1
    parsed = tomllib.loads(text)
    assert parsed["model"] == "gpt-5"
    assert parsed["approval_policy"] == "on-request"
    assert parsed["profiles"]["fast"]["model"] == "gpt-5-mini"
    assert parsed["mcp_servers"]["other"] == {
        "command": "other-mcp",
        "args": ["--flag"],
    }
    spec = resolve_mcp_launch()
    assert parsed["mcp_servers"]["memsync"] == {
        "command": spec.command,
        "args": list(spec.args),
        "env": dict(spec.env),
    }
    assert parsed["mcp_servers"]["memsync"]["env"] == {
        "MEMSYNC_ENV_FILE": str(cli_env["env_file"].resolve())
    }
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600

    state = inspect_codex()
    assert state.valid and state.configured and state.matches(spec)

    hooks_result = result.output
    assert "Codex hooks written and verified." in hooks_result
    assert "Hook events: SessionStart, PostToolUse, Stop, SessionEnd" in hooks_result
    assert "Trust required" in hooks_result and "/hooks" in hooks_result
    hooks_path = codex_hooks_path()
    assert hooks_path == codex_dir / "hooks.json"
    assert stat.S_IMODE(hooks_path.stat().st_mode) == 0o600
    hooks_state = inspect_codex_hooks()
    assert hooks_state.valid and hooks_state.configured
    assert hooks_state.matches(resolve_hook_launch("codex"))
    assert hooks_state.hook_events == CODEX_HOOK_EVENTS
    hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert sorted(hooks_data["hooks"]) == sorted(CODEX_HOOK_EVENTS)

    again = runner.invoke(app, ["connect", "codex"])
    assert again.exit_code == 0, again.output
    updated_text = config_file.read_text(encoding="utf-8")
    assert updated_text.count("[mcp_servers.memsync]") == 1
    assert updated_text.count("[mcp_servers.memsync.env]") == 1
    assert tomllib.loads(updated_text)["mcp_servers"]["memsync"] == {
        "command": spec.command,
        "args": list(spec.args),
        "env": dict(spec.env),
    }


def test_connect_codex_rolls_back_and_reports_invalid_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli_env: dict[str, Path]
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    config_file = tmp_path / "codex-home" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text("model = [unterminated\n", encoding="utf-8")

    result = runner.invoke(app, ["connect", "codex"])
    assert result.exit_code == 1
    assert "not valid TOML" in result.output
    assert "Traceback" not in result.output
    assert config_file.read_text(encoding="utf-8") == "model = [unterminated\n"

    # Valid config but an unrunnable command: the previous contents are restored.
    original = 'model = "gpt-5"\n'
    config_file.write_text(original, encoding="utf-8")
    bad_spec = McpLaunchSpec(command=str(tmp_path / "does-not-exist"))
    with pytest.raises(IntegrationError, match="Could not verify"):
        connect_codex(bad_spec, verify=True)
    assert config_file.read_text(encoding="utf-8") == original
    assert "memsync" not in tomllib.loads(config_file.read_text(encoding="utf-8"))


def test_project_init_list_status_and_git_root(
    cli_env: dict[str, Path],
    project_cleanup: list[str],
    test_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_result = runner.invoke(app, ["init"])
    assert init_result.exit_code == 0, init_result.output

    repo = tmp_path / "my-app"
    repo.mkdir()

    created = runner.invoke(app, ["project", "init", "--path", str(repo)])
    assert created.exit_code == 0, created.output
    assert "Registered project 'my-app'." in created.output
    match = _UUID_RE.search(created.output)
    assert match is not None
    project_id = match.group(0)
    project_cleanup.append(str(repo.resolve()))

    row = _fetch_project(test_database_url, project_id)
    assert row is not None
    assert row.name == "my-app"
    assert row.root_path == str(repo.resolve())

    repeated = runner.invoke(app, ["project", "init", "--path", str(repo)])
    assert repeated.exit_code == 0, repeated.output
    assert "already registered" in repeated.output
    assert repeated.output.count(project_id) >= 1

    listed = runner.invoke(app, ["project", "list"])
    assert listed.exit_code == 0, listed.output
    assert project_id in listed.output
    assert "my-app" in listed.output
    assert str(repo.resolve()) in listed.output

    # `project init` resolves to the Git repository root when inside one.
    git_repo = tmp_path / "git-workspace"
    subdir = git_repo / "packages" / "api"
    subdir.mkdir(parents=True)
    git_init = subprocess.run(
        ["git", "init", "-q", str(git_repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    if git_init.returncode == 0:
        git_result = runner.invoke(
            app,
            ["project", "init", "--path", str(subdir), "--name", "git-project"],
        )
        assert git_result.exit_code == 0, git_result.output
        git_match = _UUID_RE.search(git_result.output)
        assert git_match is not None
        project_cleanup.append(str(git_repo.resolve()))
        git_row = _fetch_project(test_database_url, git_match.group(0))
        assert git_row is not None
        assert git_row.name == "git-project"
        assert git_row.root_path == str(git_repo.resolve())

    monkeypatch.chdir(repo)
    status = runner.invoke(app, ["status"])
    assert status.exit_code == 0, status.output
    assert "Config: initialized" in status.output
    assert "Database: connected" in status.output
    assert "Schema: current (0006_phase2_retrieval_indexes)" in status.output
    assert f"Current project: my-app ({project_id})" in status.output
    assert "Claude Code: not configured" in status.output
    assert "Claude Code hooks: not configured" in status.output
    assert "Codex: not configured" in status.output
    assert "Codex hooks: not configured" in status.output


def test_status_with_missing_local_config_warns_but_succeeds(
    cli_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workdir = tmp_path / "plain"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    assert "Config: not initialized" in result.output
    assert "memsync init" in result.output
    assert "Database: connected" in result.output
    assert "Current directory: not registered" in result.output


def test_doctor_warns_until_agents_are_connected_then_passes(
    cli_env: dict[str, Path],
) -> None:
    assert runner.invoke(app, ["init"]).exit_code == 0

    before = runner.invoke(app, ["doctor"])
    assert before.exit_code == 0, before.output
    assert "[OK] Local config" in before.output
    assert "[OK] Environment file" in before.output
    assert "[OK] Database connection" in before.output
    assert "[OK] Database schema" in before.output
    assert "[OK] MCP server" in before.output
    assert "[WARN] Claude Code integration: not configured" in before.output
    assert "[WARN] Claude Code hooks: not configured" in before.output
    assert "[WARN] Codex integration: not configured" in before.output
    assert "[WARN] Codex hooks: not configured" in before.output
    assert "No failures; 4 warning(s)." in before.output

    assert runner.invoke(app, ["connect", "claude"]).exit_code == 0
    assert runner.invoke(app, ["connect", "codex"]).exit_code == 0

    after = runner.invoke(app, ["doctor"])
    assert after.exit_code == 0, after.output
    assert "[OK] Claude Code integration" in after.output
    assert "[OK] Claude Code hooks" in after.output
    assert "[OK] Codex integration" in after.output
    assert "[OK] Codex hooks" in after.output
    assert "5 events" in after.output
    assert "4 events" in after.output
    assert "command verified" in after.output
    assert "review and trust hooks in Codex `/hooks`" in after.output
    assert "MCP handshake + required tools verified" in after.output
    assert "All checks passed." in after.output


def test_doctor_fails_on_invalid_integration_config(
    cli_env: dict[str, Path],
) -> None:
    cli_env["claude_dir"].mkdir(parents=True)
    (cli_env["claude_dir"] / ".claude.json").write_text("{broken", encoding="utf-8")
    (cli_env["claude_dir"] / "settings.json").write_text("{broken", encoding="utf-8")
    cli_env["codex_dir"].mkdir(parents=True)
    (cli_env["codex_dir"] / "config.toml").write_text(
        "model = [broken\n", encoding="utf-8"
    )
    (cli_env["codex_dir"] / "hooks.json").write_text("{broken", encoding="utf-8")

    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "[FAIL] Claude Code integration" in result.output
    assert "[FAIL] Claude Code hooks" in result.output
    assert "not valid JSON" in result.output
    assert "[FAIL] Codex integration" in result.output
    assert "[FAIL] Codex hooks" in result.output
    assert "Codex hooks file" in result.output and "not valid JSON" in result.output
    assert "not valid TOML" in result.output
    assert "check(s) failed" in result.output


def test_doctor_and_status_fail_clearly_when_database_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "MEMSYNC_DATABASE_URL",
        "postgresql+asyncpg://memsync:topsecret@127.0.0.1:1/memsync",
    )
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    get_settings.cache_clear()
    try:
        doctor_result = runner.invoke(app, ["doctor"])
        status_result = runner.invoke(app, ["status"])
    finally:
        get_settings.cache_clear()

    assert doctor_result.exit_code == 1, doctor_result.output
    assert "[FAIL] Database connection" in doctor_result.output
    assert "topsecret" not in doctor_result.output
    assert "Traceback" not in doctor_result.output

    assert status_result.exit_code == 1, status_result.output
    assert "Database: unavailable" in status_result.output
    assert "topsecret" not in status_result.output
    assert "Traceback" not in status_result.output
