"""Application configuration loaded from environment variables and .env files.

Precedence (highest first):
1. Process environment variables.
2. `.env` in the current working directory.
3. `.env` at the repository root.
4. Field defaults (only for non-secret settings such as host, port and log level).

Database credentials are never hardcoded. They must come from
``MEMSYNC_DATABASE_URL`` or from ``POSTGRES_USER`` / ``POSTGRES_PASSWORD`` /
``POSTGRES_DB`` (and optional host/port) environment variables or a `.env` file.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.core.exceptions import ConfigurationError

#: Repository root when running from a source checkout (backend/app/core/config.py).
REPO_ROOT = Path(__file__).resolve().parents[3]


def _resolve_env_files() -> tuple[Path, ...]:
    """Return candidate .env files in increasing order of precedence."""
    explicit = os.environ.get("MEMSYNC_ENV_FILE")
    if explicit:
        return (Path(explicit).expanduser(),)

    root_env = REPO_ROOT / ".env"
    cwd_env = Path.cwd() / ".env"
    try:
        if cwd_env.resolve() == root_env.resolve():
            return (root_env,)
    except OSError:
        pass
    # cwd .env is listed last so it overrides the repository-root .env.
    return (root_env, cwd_env)


def get_env_file_path() -> Path:
    """Return the .env file that ``memsync init`` should create/update.

    An explicit ``MEMSYNC_ENV_FILE`` always wins; otherwise the repository-root
    ``.env`` is used (the same file Docker Compose reads).
    """
    explicit = os.environ.get("MEMSYNC_ENV_FILE")
    if explicit:
        return Path(explicit).expanduser()
    return REPO_ROOT / ".env"


def normalize_async_database_url(url: str) -> str:
    """Validate a PostgreSQL URL and ensure the asyncpg driver is selected."""
    try:
        parsed = make_url(url)
    except ArgumentError as exc:
        raise ConfigurationError(f"Invalid database URL: {exc}") from exc

    if parsed.get_backend_name() != "postgresql":
        raise ConfigurationError(
            "MemSync requires PostgreSQL; the database URL must use a postgresql scheme."
        )
    parsed = parsed.set(drivername="postgresql+asyncpg")
    return parsed.render_as_string(hide_password=False)


_UNSET: Any = object()


class Settings(BaseSettings):
    """Runtime settings for the MemSync backend and CLI."""

    model_config = SettingsConfigDict(
        env_file=None,
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
        case_sensitive=False,
    )

    def __init__(self, _env_file: Any = _UNSET, **values: Any) -> None:
        # Resolve `.env` candidates on every instantiation (not at import time)
        # so MEMSYNC_ENV_FILE / cwd changes and test isolation work correctly.
        if _env_file is _UNSET:
            _env_file = _resolve_env_files()
        super().__init__(_env_file=_env_file, **values)

    database_url: str | None = Field(default=None, validation_alias="MEMSYNC_DATABASE_URL")
    postgres_user: str | None = Field(default=None, validation_alias="POSTGRES_USER")
    postgres_password: str | None = Field(default=None, validation_alias="POSTGRES_PASSWORD")
    postgres_db: str | None = Field(default=None, validation_alias="POSTGRES_DB")
    postgres_host: str = Field(default="127.0.0.1", validation_alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, validation_alias="POSTGRES_PORT")

    api_url: str = Field(default="http://127.0.0.1:8000", validation_alias="MEMSYNC_API_URL")
    api_host: str = Field(default="127.0.0.1", validation_alias="MEMSYNC_API_HOST")
    api_port: int = Field(default=8000, validation_alias="MEMSYNC_API_PORT")

    log_level: str = Field(default="INFO", validation_alias="MEMSYNC_LOG_LEVEL")
    config_dir: Path = Field(
        default_factory=lambda: Path.home() / ".memsync",
        validation_alias="MEMSYNC_CONFIG_DIR",
    )

    # --- Phase 2: memory engine policy ------------------------------------
    auto_activate_deterministic: bool = Field(
        default=False, validation_alias="MEMSYNC_AUTO_ACTIVATE_DETERMINISTIC"
    )
    auto_activate_min_confidence: float = Field(
        default=0.9, validation_alias="MEMSYNC_AUTO_ACTIVATE_MIN_CONFIDENCE"
    )
    working_memory_expiration_hours: int = Field(
        default=168, validation_alias="MEMSYNC_WORKING_MEMORY_EXPIRATION_HOURS"
    )
    episodic_memory_expiration_days: int = Field(
        default=180, validation_alias="MEMSYNC_EPISODIC_MEMORY_EXPIRATION_DAYS"
    )
    semantic_memory_expiration_days: int = Field(
        default=0, validation_alias="MEMSYNC_SEMANTIC_MEMORY_EXPIRATION_DAYS"
    )
    memory_expiration_protect_importance: float = Field(
        default=0.8,
        validation_alias="MEMSYNC_MEMORY_EXPIRATION_PROTECT_IMPORTANCE",
    )
    deleted_memory_retention_days: int = Field(
        default=30, validation_alias="MEMSYNC_DELETED_MEMORY_RETENTION_DAYS"
    )

    # --- Phase 2: durable processing --------------------------------------
    processing_job_max_attempts: int = Field(
        default=3, validation_alias="MEMSYNC_PROCESSING_JOB_MAX_ATTEMPTS"
    )
    processing_job_lease_seconds: int = Field(
        default=60, validation_alias="MEMSYNC_PROCESSING_JOB_LEASE_SECONDS"
    )
    processing_job_retry_base_seconds: int = Field(
        default=30, validation_alias="MEMSYNC_PROCESSING_JOB_RETRY_BASE_SECONDS"
    )
    processing_job_retry_max_seconds: int = Field(
        default=3600, validation_alias="MEMSYNC_PROCESSING_JOB_RETRY_MAX_SECONDS"
    )
    extraction_group_window_minutes: int = Field(
        default=120, validation_alias="MEMSYNC_EXTRACTION_GROUP_WINDOW_MINUTES"
    )

    # --- Phase 2: optional providers (disabled by default) ----------------
    llm_provider: str = Field(default="disabled", validation_alias="MEMSYNC_LLM_PROVIDER")
    llm_model: str = Field(default="", validation_alias="MEMSYNC_LLM_MODEL")
    llm_base_url: str = Field(
        default="http://127.0.0.1:11434", validation_alias="MEMSYNC_LLM_BASE_URL"
    )
    llm_api_key: str | None = Field(default=None, validation_alias="MEMSYNC_LLM_API_KEY")
    llm_context_window: int = Field(
        default=16384,
        ge=1024,
        validation_alias="MEMSYNC_LLM_CONTEXT_WINDOW",
    )
    llm_timeout_seconds: float = Field(
        default=30.0, validation_alias="MEMSYNC_LLM_TIMEOUT_SECONDS"
    )
    embedding_provider: str = Field(
        default="disabled", validation_alias="MEMSYNC_EMBEDDING_PROVIDER"
    )
    embedding_model: str = Field(default="", validation_alias="MEMSYNC_EMBEDDING_MODEL")
    embedding_base_url: str = Field(
        default="http://127.0.0.1:11434", validation_alias="MEMSYNC_EMBEDDING_BASE_URL"
    )
    embedding_timeout_seconds: float = Field(
        default=30.0, validation_alias="MEMSYNC_EMBEDDING_TIMEOUT_SECONDS"
    )

    # --- Phase 2: retrieval and context -----------------------------------
    retrieval_candidate_limit: int = Field(
        default=100,
        ge=1,
        le=1000,
        validation_alias="MEMSYNC_RETRIEVAL_CANDIDATE_LIMIT",
    )
    retrieval_cache_ttl_seconds: float = Field(
        default=60.0,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_CACHE_TTL_SECONDS",
    )
    retrieval_cache_max_entries: int = Field(
        default=512, ge=0, validation_alias="MEMSYNC_RETRIEVAL_CACHE_MAX_ENTRIES"
    )
    retrieval_weight_keyword: float = Field(
        default=0.40,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_KEYWORD",
    )
    retrieval_weight_semantic: float = Field(
        default=0.30,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_SEMANTIC",
    )
    retrieval_weight_importance: float = Field(
        default=0.15,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_IMPORTANCE",
    )
    retrieval_weight_confidence: float = Field(
        default=0.10,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_CONFIDENCE",
    )
    retrieval_weight_recency: float = Field(
        default=0.05,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_RECENCY",
    )
    retrieval_weight_status: float = Field(
        default=0.10,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_STATUS",
    )
    retrieval_weight_category: float = Field(
        default=0.05,
        ge=0,
        allow_inf_nan=False,
        validation_alias="MEMSYNC_RETRIEVAL_WEIGHT_CATEGORY",
    )
    semantic_max_distance: float = Field(
        default=0.45,
        ge=0,
        le=2,
        validation_alias="MEMSYNC_SEMANTIC_MAX_DISTANCE",
    )
    context_token_budget: int = Field(
        default=2000,
        ge=1,
        le=100_000,
        validation_alias="MEMSYNC_CONTEXT_TOKEN_BUDGET",
    )
    hook_context_token_budget: int = Field(
        default=1200,
        ge=1,
        le=100_000,
        validation_alias="MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET",
    )
    context_tokenizer: str = Field(
        default="auto", validation_alias="MEMSYNC_CONTEXT_TOKENIZER"
    )
    context_fallback_chars_per_token: int = Field(
        default=4,
        ge=1,
        validation_alias="MEMSYNC_CONTEXT_FALLBACK_CHARS_PER_TOKEN",
    )

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in logging.getLevelNamesMapping():
            raise ValueError(f"Unknown log level: {value!r}")
        return normalized

    @property
    def resolved_database_url(self) -> str:
        """Return the async SQLAlchemy database URL or raise ConfigurationError."""
        if self.database_url:
            return normalize_async_database_url(self.database_url)

        missing = [
            name
            for name, value in (
                ("POSTGRES_USER", self.postgres_user),
                ("POSTGRES_PASSWORD", self.postgres_password),
                ("POSTGRES_DB", self.postgres_db),
            )
            if not value
        ]
        if missing:
            raise ConfigurationError(
                "Database configuration is missing ("
                + ", ".join(missing)
                + "). Set MEMSYNC_DATABASE_URL or the POSTGRES_* variables "
                "in your environment or .env file, or run `memsync init`."
            )

        host = self.postgres_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        user = quote(self.postgres_user or "", safe="")
        password = quote(self.postgres_password or "", safe="")
        database = quote(self.postgres_db or "", safe="")
        return f"postgresql+asyncpg://{user}:{password}@{host}:{self.postgres_port}/{database}"

    @property
    def redacted_database_url(self) -> str | None:
        """Database URL with the password masked, safe for logs and diagnostics."""
        try:
            parsed = make_url(self.resolved_database_url)
        except ConfigurationError:
            return None
        return parsed.render_as_string(hide_password=True)

    @property
    def config_file(self) -> Path:
        """Path to the machine-local MemSync configuration file."""
        return self.config_dir / "config.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide cached settings instance."""
    return Settings()
