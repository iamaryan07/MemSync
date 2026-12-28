from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import Settings, normalize_async_database_url
from app.core.exceptions import ConfigurationError

_CONFIG_ENV_VARS = (
    "MEMSYNC_DATABASE_URL",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "MEMSYNC_API_URL",
    "MEMSYNC_API_HOST",
    "MEMSYNC_API_PORT",
    "MEMSYNC_LOG_LEVEL",
    "MEMSYNC_CONFIG_DIR",
    "MEMSYNC_ENV_FILE",
)


def _clear_config_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_assembles_database_url_from_postgres_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_config_env(monkeypatch)
    monkeypatch.setenv("POSTGRES_USER", "memsync")
    monkeypatch.setenv("POSTGRES_PASSWORD", "p@ss word")
    monkeypatch.setenv("POSTGRES_DB", "memsync")
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "5433")

    settings = Settings(_env_file=None)

    assert (
        settings.resolved_database_url
        == "postgresql+asyncpg://memsync:p%40ss%20word@127.0.0.1:5433/memsync"
    )


def test_explicit_database_url_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_config_env(monkeypatch)
    monkeypatch.setenv("POSTGRES_USER", "ignored")
    monkeypatch.setenv("POSTGRES_PASSWORD", "ignored")
    monkeypatch.setenv("POSTGRES_DB", "ignored")
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", "postgresql://user:secret@localhost:5432/custom")

    settings = Settings(_env_file=None)

    assert settings.resolved_database_url == "postgresql+asyncpg://user:secret@localhost:5432/custom"


def test_missing_database_configuration_raises_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_config_env(monkeypatch)
    settings = Settings(_env_file=None)

    with pytest.raises(ConfigurationError) as exc_info:
        _ = settings.resolved_database_url

    message = str(exc_info.value)
    assert "POSTGRES_USER" in message
    assert "POSTGRES_PASSWORD" in message
    assert "POSTGRES_DB" in message


def test_redacted_database_url_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_config_env(monkeypatch)
    monkeypatch.setenv(
        "MEMSYNC_DATABASE_URL", "postgresql://user:super-secret@localhost:5432/memsync"
    )
    settings = Settings(_env_file=None)

    redacted = settings.redacted_database_url
    assert redacted is not None
    assert "super-secret" not in redacted
    assert "***" in redacted


def test_normalize_database_url_rejects_non_postgres() -> None:
    with pytest.raises(ConfigurationError, match="PostgreSQL"):
        normalize_async_database_url("sqlite:///memsync.db")


def test_normalize_database_url_rejects_invalid_url() -> None:
    with pytest.raises(ConfigurationError, match="Invalid database URL"):
        normalize_async_database_url("not a url")


def test_env_file_loading_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_config_env(monkeypatch)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "POSTGRES_USER=fileuser\n"
        "POSTGRES_PASSWORD=filepass\n"
        "POSTGRES_DB=filedb\n"
        "POSTGRES_PORT=5555\n"
        "MEMSYNC_LOG_LEVEL=debug\n",
        encoding="utf-8",
    )

    from_file = Settings(_env_file=env_file)
    assert from_file.postgres_user == "fileuser"
    assert from_file.postgres_port == 5555
    assert from_file.log_level == "DEBUG"

    monkeypatch.setenv("POSTGRES_PASSWORD", "envpass")
    overridden = Settings(_env_file=env_file)
    assert overridden.postgres_password == "envpass"


def test_memsync_env_file_override_is_resolved_per_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_config_env(monkeypatch)
    env_file = tmp_path / "custom.env"
    env_file.write_text(
        "POSTGRES_USER=customuser\n"
        "POSTGRES_PASSWORD=custompass\n"
        "POSTGRES_DB=customdb\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(env_file))

    settings = Settings()

    assert settings.postgres_user == "customuser"
    assert settings.postgres_db == "customdb"


def test_config_dir_can_be_overridden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_config_env(monkeypatch)
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path))

    settings = Settings(_env_file=None)

    assert settings.config_dir == tmp_path
    assert settings.config_file == tmp_path / "config.json"


def test_invalid_log_level_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_config_env(monkeypatch)
    monkeypatch.setenv("MEMSYNC_LOG_LEVEL", "not-a-level")

    with pytest.raises(ValueError, match="Unknown log level"):
        Settings(_env_file=None)
