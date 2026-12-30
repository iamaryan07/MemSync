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
    "MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC",
    "MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE",
    "MEMSYNC_WORKING_MEMORY_EXPIRATION_HOURS",
    "MEMSYNC_EPISODIC_MEMORY_EXPIRATION_DAYS",
    "MEMSYNC_SEMANTIC_MEMORY_EXPIRATION_DAYS",
    "MEMSYNC_MEMORY_EXPIRATION_PROTECT_IMPORTANCE",
    "MEMSYNC_DELETED_MEMORY_RETENTION_DAYS",
    "MEMSYNC_PROCESSING_JOB_MAX_ATTEMPTS",
    "MEMSYNC_PROCESSING_JOB_LEASE_SECONDS",
    "MEMSYNC_PROCESSING_JOB_RETRY_BASE_SECONDS",
    "MEMSYNC_PROCESSING_JOB_RETRY_MAX_SECONDS",
    "MEMSYNC_EXTRACTION_GROUP_WINDOW_MINUTES",
    "MEMSYNC_LLM_PROVIDER",
    "MEMSYNC_LLM_MODEL",
    "MEMSYNC_LLM_BASE_URL",
    "MEMSYNC_LLM_API_KEY",
    "MEMSYNC_LLM_TIMEOUT_SECONDS",
    "MEMSYNC_EMBEDDING_PROVIDER",
    "MEMSYNC_EMBEDDING_MODEL",
    "MEMSYNC_EMBEDDING_BASE_URL",
    "MEMSYNC_EMBEDDING_TIMEOUT_SECONDS",
    "MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT",
    "MEMSYNC_RETRIEVAL_CACHE_TTL_SECONDS",
    "MEMSYNC_RETRIEVAL_CACHE_MAX_ENTRIES",
    "MEMSYNC_RETRIEVAL_WEIGHT_KEYWORD",
    "MEMSYNC_RETRIEVAL_WEIGHT_SEMANTIC",
    "MEMSYNC_RETRIEVAL_WEIGHT_IMPORTANCE",
    "MEMSYNC_RETRIEVAL_WEIGHT_CONFIDENCE",
    "MEMSYNC_RETRIEVAL_WEIGHT_RECENCY",
    "MEMSYNC_SEMANTIC_MAX_DISTANCE",
    "MEMSYNC_CONTEXT_TOKEN_BUDGET",
    "MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET",
    "MEMSYNC_CONTEXT_TOKENIZER",
    "MEMSYNC_CONTEXT_FALLBACK_CHARS_PER_TOKEN",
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


def test_phase2_defaults_are_safe_and_overridable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_config_env(monkeypatch)

    defaults = Settings(_env_file=None)
    assert defaults.auto_activate_deterministic is False
    assert defaults.auto_activate_min_confidence == 0.9
    assert defaults.working_memory_expiration_hours == 168
    assert defaults.episodic_memory_expiration_days == 180
    assert defaults.semantic_memory_expiration_days == 0
    assert defaults.memory_expiration_protect_importance == pytest.approx(0.8)
    assert defaults.deleted_memory_retention_days == 30
    assert defaults.processing_job_max_attempts == 3
    assert defaults.processing_job_lease_seconds == 60
    assert defaults.processing_job_retry_base_seconds == 30
    assert defaults.processing_job_retry_max_seconds == 3600
    assert defaults.llm_provider == "disabled"
    assert defaults.embedding_provider == "disabled"
    assert defaults.retrieval_candidate_limit == 100
    assert defaults.retrieval_weight_keyword == pytest.approx(0.40)
    assert defaults.retrieval_weight_semantic == pytest.approx(0.30)
    assert defaults.retrieval_weight_importance == pytest.approx(0.15)
    assert defaults.retrieval_weight_confidence == pytest.approx(0.10)
    assert defaults.retrieval_weight_recency == pytest.approx(0.05)
    assert defaults.context_token_budget == 2000
    assert defaults.hook_context_token_budget == 1200

    monkeypatch.setenv("MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC", "true")
    monkeypatch.setenv("MEMSYNC_LLM_PROVIDER", "ollama")
    monkeypatch.setenv("MEMSYNC_LLM_MODEL", "qwen2.5-coder")
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "ollama")
    monkeypatch.setenv("MEMSYNC_EMBEDDING_MODEL", "nomic-embed-text")
    monkeypatch.setenv("MEMSYNC_SEMANTIC_MEMORY_EXPIRATION_DAYS", "45")
    monkeypatch.setenv("MEMSYNC_MEMORY_EXPIRATION_PROTECT_IMPORTANCE", "0.65")
    monkeypatch.setenv("MEMSYNC_CONTEXT_TOKEN_BUDGET", "1500")
    monkeypatch.setenv("MEMSYNC_PROCESSING_JOB_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("MEMSYNC_PROCESSING_JOB_LEASE_SECONDS", "90")
    monkeypatch.setenv("MEMSYNC_PROCESSING_JOB_RETRY_BASE_SECONDS", "15")
    monkeypatch.setenv("MEMSYNC_PROCESSING_JOB_RETRY_MAX_SECONDS", "600")

    overridden = Settings(_env_file=None)
    assert overridden.auto_activate_deterministic is True
    assert overridden.llm_provider == "ollama"
    assert overridden.llm_model == "qwen2.5-coder"
    assert overridden.embedding_provider == "ollama"
    assert overridden.embedding_model == "nomic-embed-text"
    assert overridden.semantic_memory_expiration_days == 45
    assert overridden.memory_expiration_protect_importance == pytest.approx(0.65)
    assert overridden.context_token_budget == 1500
    assert overridden.processing_job_max_attempts == 5
    assert overridden.processing_job_lease_seconds == 90
    assert overridden.processing_job_retry_base_seconds == 15
    assert overridden.processing_job_retry_max_seconds == 600
