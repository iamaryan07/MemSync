"""Reusable agent instructions, installed as one managed block per file.

Claude Code reads ``CLAUDE.md``; Codex and OpenCode both read ``AGENTS.md``, so
they share a block that lists the agents it was installed for. Text outside the
markers is never changed.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from app.core.exceptions import IntegrationError
from app.integrations.project_files import (
    PlannedChange,
    decode,
    read_bytes,
    resolve_target,
)

INSTRUCTION_AGENTS: tuple[str, ...] = ("claude", "codex", "opencode")
INSTRUCTION_FILES: dict[str, str] = {
    "claude": "CLAUDE.md",
    "codex": "AGENTS.md",
    "opencode": "AGENTS.md",
}
PROJECT_ID_PLACEHOLDER = "<project-id>"
TEMPLATE_DIR = Path(__file__).parent / "templates"

_BEGIN_PREFIX = "<!-- memsync:begin"
_END_MARKER = "<!-- memsync:end -->"
_BEGIN = re.compile(
    r"<!-- memsync:begin agents=(?P<agents>[a-z,]+) "
    r"project=(?P<project>[0-9a-f-]{36}) sha256=(?P<digest>[0-9a-f]{16}) -->"
)


@dataclass(frozen=True)
class InstructionBlock:
    """The managed block found in an instruction file."""

    agents: tuple[str, ...]
    project_id: uuid.UUID
    edited: bool
    start: int
    end: int


def _check_agent(agent: str) -> None:
    if agent not in INSTRUCTION_AGENTS:
        raise IntegrationError(
            f"Unknown agent {agent!r}; choose one of: {', '.join(INSTRUCTION_AGENTS)}."
        )


def render_instructions(
    agents: Iterable[str], project_id: uuid.UUID | None = None
) -> str:
    """Return the Markdown instructions for one or more agents."""
    selected = set(agents)
    for agent in selected:
        _check_agent(agent)
    names = ["common", *(a for a in INSTRUCTION_AGENTS if a in selected)]
    text = "\n".join(
        (TEMPLATE_DIR / f"{name}.md").read_text(encoding="utf-8") for name in names
    )
    return text.replace(
        "{project_id}", str(project_id) if project_id else PROJECT_ID_PLACEHOLDER
    )


def _digest(body: str) -> str:
    normalized = body.replace("\r\n", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def find_block(path: Path, text: str) -> InstructionBlock | None:
    """Locate the managed block; refuse damaged or duplicated markers."""
    begins: list[tuple[int, int, str]] = []
    ends: list[tuple[int, int]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip("\ufeff").strip()
        if stripped.startswith(_BEGIN_PREFIX):
            begins.append((offset, offset + len(line), stripped))
        elif stripped == _END_MARKER:
            ends.append((offset, offset + len(line)))
        offset += len(line)

    if not begins and not ends:
        return None
    header = None
    if len(begins) == 1 and len(ends) == 1 and begins[0][0] < ends[0][0]:
        header = _BEGIN.fullmatch(begins[0][2])
    if header is None:
        raise IntegrationError(
            f"{path} has damaged or duplicated MemSync markers; remove the block "
            "between 'memsync:begin' and 'memsync:end' and retry."
        )
    start, body_start, _ = begins[0]
    body_end, end = ends[0]
    try:
        project_id = uuid.UUID(header["project"])
    except ValueError as exc:
        raise IntegrationError(f"{path} has an invalid MemSync project ID.") from exc
    return InstructionBlock(
        agents=tuple(header["agents"].split(",")),
        project_id=project_id,
        edited=_digest(text[body_start:body_end]) != header["digest"],
        start=start,
        end=end,
    )


def plan_instructions(
    root: Path, agent: str, project_id: uuid.UUID, *, replace: bool = False
) -> PlannedChange:
    """Plan adding or refreshing the MemSync block for ``agent``."""
    _check_agent(agent)
    path = resolve_target(root, INSTRUCTION_FILES[agent])
    previous = read_bytes(path)
    text = decode(path, previous) if previous is not None else ""
    found = find_block(path, text)
    if found and found.edited and not replace:
        raise IntegrationError(
            f"The MemSync block in {path} was edited by hand. Move your changes "
            "outside the markers, or use --replace to overwrite the block."
        )

    installed = {agent, *(found.agents if found else ())}
    agents = [name for name in INSTRUCTION_AGENTS if name in installed]
    body = render_instructions(agents, project_id)
    block = (
        f"{_BEGIN_PREFIX} agents={','.join(agents)} project={project_id} "
        f"sha256={_digest(body)} -->\n{body}{_END_MARKER}\n"
    )
    if "\r\n" in text:
        block = block.replace("\n", "\r\n")

    if found:
        bom = "\ufeff" if text.startswith("\ufeff") and found.start == 0 else ""
        new_text = text[: found.start] + bom + block + text[found.end :]
    elif text.strip("\ufeff"):
        newline = "\r\n" if "\r\n" in text else "\n"
        separator = newline if text.endswith("\n") else newline * 2
        new_text = text + separator + block
    else:
        new_text = text + block

    content = new_text.encode("utf-8")
    return PlannedChange(path, None if content == previous else content, previous)


def shadowing_warnings(root: Path, agent: str) -> list[str]:
    """Files that change which instructions an agent actually reads."""
    warnings: list[str] = []
    if agent == "codex" and (root / "AGENTS.override.md").exists():
        warnings.append(
            "AGENTS.override.md exists, so Codex reads it instead of AGENTS.md."
        )
    if (
        agent == "opencode"
        and (root / "CLAUDE.md").exists()
        and not (root / "AGENTS.md").exists()
    ):
        warnings.append(
            "OpenCode reads CLAUDE.md only while a directory has no AGENTS.md. "
            'To keep loading it, add "instructions": ["CLAUDE.md"] to opencode.json.'
        )
    return warnings


__all__ = [
    "INSTRUCTION_AGENTS",
    "INSTRUCTION_FILES",
    "InstructionBlock",
    "find_block",
    "plan_instructions",
    "render_instructions",
    "shadowing_warnings",
]
