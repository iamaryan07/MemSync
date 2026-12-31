"""``memsync connect opencode`` and ``memsync instructions`` commands."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Optional

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import MemSyncError, NotFoundError
from app.integrations.instructions import (
    INSTRUCTION_FILES,
    find_block,
    plan_instructions,
    render_instructions,
    shadowing_warnings,
)
from app.integrations.opencode import connect_opencode, project_configs
from app.integrations.project_files import (
    apply_changes,
    decode,
    read_bytes,
    resolve_target,
)
from app.services import project_service
from memsync_cli.common import clean, fail, resolve_project_root, run

instructions_app = typer.Typer(
    name="instructions",
    help="Install reusable MemSync instructions for coding agents.",
    no_args_is_help=True,
)

_PATH = typer.Option(
    None, "--path", help="Project directory (defaults to the current directory)."
)
_PROJECT = typer.Option(
    None, "--project", "-p", help="Project ID (defaults to the directory's project)."
)
_REPLACE = typer.Option(
    False, "--replace", help="Overwrite a differing MemSync entry or edited block."
)


def _root(path: Optional[Path]) -> Path:
    try:
        return resolve_project_root(path if path is not None else Path.cwd())
    except (MemSyncError, OSError) as exc:
        fail(str(exc))


def _project_id(root: Path, project: Optional[uuid.UUID]) -> uuid.UUID:
    async def _lookup(session: AsyncSession) -> uuid.UUID:
        if project is not None:
            return (await project_service.get_project(session, project)).id
        found = await project_service.get_project_by_root_path(session, str(root))
        if found is None:
            raise NotFoundError(
                f"No MemSync project is registered for {root}. "
                "Run `memsync project init` there first."
            )
        return found.id

    return run(_lookup)


def _warn(warnings) -> None:
    for warning in warnings:
        typer.secho(f"Warning: {warning}", fg=typer.colors.YELLOW)


def connect_opencode_command(
    path: Optional[Path] = _PATH,
    project: Optional[uuid.UUID] = _PROJECT,
    replace: bool = _REPLACE,
    verify: bool = typer.Option(
        True, "--verify/--no-verify", help="Start the MCP server to check it."
    ),
) -> None:
    """Add MemSync to a project's opencode.json and AGENTS.md."""
    root = _root(path)
    project_id = _project_id(root, project)
    try:
        result = connect_opencode(root, project_id, replace=replace, verify=verify)
    except (MemSyncError, OSError) as exc:
        fail(str(exc))
    typer.secho("OpenCode project integration installed.", fg=typer.colors.GREEN)
    for change in result.changes:
        typer.echo(f"  {change.action}: {change.path}")
    if result.verified:
        typer.echo("  Verified: MCP handshake succeeded and required tools are exposed.")
    typer.echo("  No OpenCode hooks: the agent follows AGENTS.md to call the tools.")
    typer.echo("  Check with `opencode mcp list` from the project directory.")
    _warn(result.warnings)


@instructions_app.command("install")
def install(
    agent: str = typer.Argument(..., help="claude, codex or opencode."),
    path: Optional[Path] = _PATH,
    project: Optional[uuid.UUID] = _PROJECT,
    replace: bool = _REPLACE,
) -> None:
    """Add the MemSync block to the agent's project instruction file."""
    if agent not in INSTRUCTION_FILES:
        fail(f"Unknown agent; choose one of: {', '.join(INSTRUCTION_FILES)}.")
    root = _root(path)
    project_id = _project_id(root, project)
    try:
        warnings = shadowing_warnings(root, agent)
        change = plan_instructions(root, agent, project_id, replace=replace)
        apply_changes([change])
    except (MemSyncError, OSError) as exc:
        fail(str(exc))
    typer.echo(f"{change.action}: {change.path}")
    _warn(warnings)


@instructions_app.command("show")
def show(
    agent: str = typer.Argument(..., help="claude, codex or opencode."),
    project: Optional[uuid.UUID] = _PROJECT,
) -> None:
    """Print an agent's instruction template without writing anything."""
    try:
        typer.echo(render_instructions([agent], project), nl=False)
    except (MemSyncError, OSError) as exc:
        fail(str(exc))


@instructions_app.command("status")
def status(path: Optional[Path] = _PATH) -> None:
    """Show which instructions and OpenCode config a project has."""
    root = _root(path)
    for name in dict.fromkeys(INSTRUCTION_FILES.values()):
        try:
            target = resolve_target(root, name)
            data = read_bytes(target)
            block = find_block(target, decode(target, data)) if data else None
        except (MemSyncError, OSError) as exc:
            typer.echo(f"{name}: {clean(exc)}")
            continue
        if block is None:
            typer.echo(f"{name}: no MemSync instructions")
            continue
        edited = ", edited by hand" if block.edited else ""
        typer.echo(
            f"{name}: installed for {', '.join(block.agents)} "
            f"(project {block.project_id}{edited})"
        )
    try:
        defining = [c for c in project_configs(root) if c.entry is not None]
    except (MemSyncError, OSError) as exc:
        typer.echo(f"OpenCode config: {clean(exc)}")
        return
    if defining:
        typer.echo(f"OpenCode config: memsync server in {defining[-1].path}")
    else:
        typer.echo("OpenCode config: no project memsync server")
