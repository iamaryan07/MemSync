"""Safe edits of files inside a user's project directory."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from app.core.exceptions import IntegrationError
from app.integrations.mcp_config import atomic_write_bytes


@dataclass(frozen=True)
class PlannedChange:
    """New content for one file; ``content`` is None when nothing changes."""

    path: Path
    content: bytes | None
    previous: bytes | None

    @property
    def action(self) -> str:
        if self.content is None:
            return "unchanged"
        return "created" if self.previous is None else "updated"


def resolve_target(root: Path, relative: str) -> Path:
    """Resolve a project file, following symlinks only within the project."""
    root = root.resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise IntegrationError(
            f"{root / relative} links outside the project ({path}); "
            "it was not modified."
        )
    if path.exists() and not path.is_file():
        raise IntegrationError(f"{path} is not a regular file.")
    return path


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes() if path.exists() else None
    except OSError as exc:
        raise IntegrationError(f"Could not read {path}: {exc}") from exc


def decode(path: Path, data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise IntegrationError(f"{path} is not UTF-8 text; it was not modified.") from exc


def _restore(change: PlannedChange) -> None:
    with suppress(OSError):
        if change.previous is None:
            change.path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(change.path, change.previous)


def apply_changes(
    changes: Sequence[PlannedChange], verify: Callable[[], object] | None = None
) -> None:
    """Write all planned changes, restoring every file if any step fails."""
    written: list[PlannedChange] = []
    try:
        for change in changes:
            if change.content is None:
                continue
            # New project files are ordinary files; existing modes are kept.
            mode = 0o644 if change.previous is None else None
            atomic_write_bytes(change.path, change.content, mode=mode)
            written.append(change)
        if verify is not None:
            verify()
    except BaseException:
        for change in reversed(written):
            _restore(change)
        raise
