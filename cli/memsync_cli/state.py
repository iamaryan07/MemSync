"""Machine-local MemSync CLI configuration (``~/.memsync/config.json``).

The local config file stores only non-secret settings (schema version, API URL
and a credential-free database summary). Database credentials live exclusively
in environment variables or the ``.env`` file.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.engine import make_url

from app.core.config import REPO_ROOT, Settings, get_env_file_path
from app.core.exceptions import ConfigurationError, MemSyncError
from app.integrations.mcp_config import atomic_write_text, ensure_private_dir

SCHEMA_VERSION = 1
_PASSWORD_LINE = re.compile(r"^POSTGRES_PASSWORD=.*$", re.MULTILINE)


class LocalConfigError(MemSyncError):
    """Raised when the machine-local MemSync config cannot be read or written."""


class DatabaseSummary(BaseModel):
    """Credential-free description of the configured database target."""

    host: str
    port: int
    database: str


class LocalConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = SCHEMA_VERSION
    initialized_at: datetime
    api_url: str
    database: DatabaseSummary | None = None


def _database_summary(settings: Settings) -> DatabaseSummary | None:
    try:
        parsed = make_url(settings.resolved_database_url)
    except ConfigurationError:
        return None
    return DatabaseSummary(
        host=parsed.host or "127.0.0.1",
        port=parsed.port or 5432,
        database=parsed.database or "",
    )


def read_local_config(settings: Settings) -> tuple[LocalConfig | None, str | None]:
    """Return ``(config, problem)`` for the local config file.

    ``(None, None)`` means the file has not been initialized yet.
    """
    path = settings.config_file
    if not path.exists():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"Could not read {path}: {exc}"
    except json.JSONDecodeError as exc:
        return None, f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno})."
    try:
        config = LocalConfig.model_validate(raw)
    except ValidationError as exc:
        return None, f"{path} is missing required fields or has invalid values."
    if config.schema_version != SCHEMA_VERSION:
        return None, (
            f"{path} uses unsupported config schema_version "
            f"{config.schema_version} (expected {SCHEMA_VERSION})."
        )
    return config, None


def initialize_local_config(settings: Settings) -> tuple[Path, bool, LocalConfig]:
    """Create the local config file if needed; preserve an existing valid file."""
    path = settings.config_file
    existing, problem = read_local_config(settings)
    if problem is not None:
        raise LocalConfigError(problem)
    if existing is not None:
        return path, False, existing

    config = LocalConfig(
        schema_version=SCHEMA_VERSION,
        initialized_at=datetime.now(timezone.utc),
        api_url=settings.api_url,
        database=_database_summary(settings),
    )
    data = config.model_dump(mode="json")
    try:
        ensure_private_dir(settings.config_dir)
        atomic_write_text(
            path,
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )
    except OSError as exc:
        raise LocalConfigError(f"Could not write {path}: {exc}") from exc
    return path, True, config


def _default_env_content() -> str:
    template_path = REPO_ROOT / ".env.example"
    if template_path.is_file():
        try:
            template = template_path.read_text(encoding="utf-8")
        except OSError:
            template = ""
    else:
        template = ""

    password = secrets.token_urlsafe(24)
    if template:
        if _PASSWORD_LINE.search(template):
            return _PASSWORD_LINE.sub(
                lambda _match: f"POSTGRES_PASSWORD={password}", template, count=1
            )
        return template.rstrip("\n") + f"\nPOSTGRES_PASSWORD={password}\n"

    return (
        "# MemSync local configuration. Created by `memsync init`.\n"
        "# This file is local and must not be committed to version control.\n"
        "POSTGRES_USER=memsync\n"
        f"POSTGRES_PASSWORD={password}\n"
        "POSTGRES_DB=memsync\n"
        "POSTGRES_HOST=127.0.0.1\n"
        "POSTGRES_PORT=5432\n"
        "\n"
        "MEMSYNC_API_HOST=127.0.0.1\n"
        "MEMSYNC_API_PORT=8000\n"
        "MEMSYNC_API_URL=http://127.0.0.1:8000\n"
        "MEMSYNC_LOG_LEVEL=INFO\n"
    )


def initialize_env_file() -> tuple[Path, bool]:
    """Create the local ``.env`` with a generated password if it is missing.

    Never overwrites an existing file so previously initialized Docker volumes
    and user settings remain valid.
    """
    path = get_env_file_path()
    if path.exists():
        return path, False
    content = _default_env_content()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError:
        return path, False
    except OSError as exc:
        raise LocalConfigError(f"Could not write environment file {path}: {exc}") from exc
    return path, True


__all__ = [
    "DatabaseSummary",
    "LocalConfig",
    "LocalConfigError",
    "SCHEMA_VERSION",
    "initialize_env_file",
    "initialize_local_config",
    "read_local_config",
]
