"""Helpers shared by the CLI command modules."""

from __future__ import annotations

import re
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import NoReturn, TypeVar

import typer
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError, MemSyncError, NotFoundError
from app.core.redaction import redact_text
from app.services import project_service
from memsync_cli.database import run_with_db
from memsync_cli.state import LocalConfigError

T = TypeVar("T")
# Terminal control characters (including escape sequences) in stored text.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def fail(message: str, code: int = 1) -> NoReturn:
    typer.secho(f"Error: {redact_text(message)}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=code)


def clean(text: object) -> str:
    """Make stored text safe to print, keeping its line breaks."""
    return _CONTROL.sub("", str(text))


def one_line(text: object, limit: int = 80) -> str:
    """Collapse stored text to a single bounded, printable line."""
    line = " ".join(clean(text).split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def validation_details(exc: ValidationError) -> str:
    """Field names and messages only: submitted values are never echoed."""
    return "; ".join(
        f"{'.'.join(str(part) for part in error.get('loc', ())) or 'input'}: "
        f"{error.get('msg', 'Invalid value')}"
        for error in exc.errors()
    )


def load_settings() -> Settings:
    """Return settings, naming invalid variables without a traceback."""
    try:
        return get_settings()
    except ValidationError as exc:
        raise ConfigurationError(
            redact_text(f"Invalid configuration: {validation_details(exc)}")
        ) from None


def resolve_project_root(path: Path) -> Path:
    """Resolve a project directory to its Git repository root when possible."""
    try:
        resolved = path.expanduser().resolve()
    except OSError as exc:
        raise LocalConfigError(f"Could not resolve path {path}: {exc}") from exc
    if not resolved.exists():
        raise LocalConfigError(f"Path does not exist: {resolved}")
    if not resolved.is_dir():
        raise LocalConfigError(f"Path is not a directory: {resolved}")
    try:
        result = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return resolved
    if result.returncode == 0 and result.stdout.strip():
        try:
            return Path(result.stdout.strip()).resolve()
        except OSError:  # pragma: no cover - defensive
            return resolved
    return resolved


def run(operation: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run a service call, turning expected failures into CLI errors."""
    try:
        return run_with_db(operation, load_settings())
    except ValidationError as exc:
        fail(f"Invalid input: {validation_details(exc)}")
    except (MemSyncError, OSError) as exc:
        fail(str(exc))


def run_in_project(
    project_id: uuid.UUID | None,
    operation: Callable[[AsyncSession, uuid.UUID], Awaitable[T]],
) -> T:
    """Run ``operation`` for ``--project``, else the current directory's project."""

    async def _resolve_and_run(session: AsyncSession) -> T:
        if project_id is not None:
            await project_service.get_project(session, project_id)
            return await operation(session, project_id)
        root = str(resolve_project_root(Path.cwd()))
        project = await project_service.get_project_by_root_path(session, root)
        if project is None:
            raise NotFoundError(
                "The current directory is not a registered project. Pass "
                "--project ID (see `memsync project list`) or run "
                "`memsync project init`."
            )
        return await operation(session, project.id)

    return run(_resolve_and_run)
