"""MemSync CLI entry point (Typer).

Commands:
    memsync init
    memsync db setup | status
    memsync connect claude | codex
    memsync project init | list
    memsync jobs process
    memsync status
    memsync doctor
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import NoReturn, Optional

import click
import typer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import REPO_ROOT, get_env_file_path, get_settings
from app.core.exceptions import MemSyncError
from app.core.logging import get_logger, setup_logging
from app.integrations.claude import connect_claude, inspect_claude
from app.integrations.claude_hooks import connect_claude_hooks, inspect_claude_hooks
from app.integrations.codex import connect_codex, inspect_codex
from app.integrations.codex_hooks import connect_codex_hooks, inspect_codex_hooks
from app.integrations.hook_config import HookConfigState, verify_hook_launch
from app.integrations.mcp_config import (
    AgentConfigState,
    resolve_mcp_launch,
    verify_launch,
)
from app.schemas.project import ProjectCreate
from app.services import extraction_service, project_service
from memsync_cli import __version__
from memsync_cli.database import (
    DatabaseStatus,
    check_database_status,
    get_overview,
    get_projects,
    run_db_setup,
    run_with_db,
)
from memsync_cli.state import (
    LocalConfigError,
    initialize_env_file,
    initialize_local_config,
    read_local_config,
)

logger = get_logger(__name__)

app = typer.Typer(
    name="memsync",
    help="MemSync - One memory. Every AI coding agent.",
    no_args_is_help=True,
    add_completion=False,
)
db_app = typer.Typer(
    name="db",
    help="Set up and inspect the local PostgreSQL database.",
    no_args_is_help=True,
)
connect_app = typer.Typer(
    name="connect",
    help="Configure and verify agent connections to the MemSync MCP server.",
    no_args_is_help=True,
)
project_app = typer.Typer(
    name="project",
    help="Register and list local projects.",
    no_args_is_help=True,
)
app.add_typer(db_app, name="db")
app.add_typer(connect_app, name="connect")
jobs_app = typer.Typer(
    name="jobs",
    help="Run queued background processing.",
    no_args_is_help=True,
)
app.add_typer(project_app, name="project")
app.add_typer(jobs_app, name="jobs")


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=code)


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


def _echo_database_status(status: DatabaseStatus) -> None:
    if not status.configured:
        typer.echo("Database: not configured")
        if status.error:
            typer.echo(f"  {status.error}")
        if status.guidance:
            typer.echo(f"  {status.guidance}")
        return

    if not status.connected:
        typer.echo(f"Database: unavailable ({status.url})")
        if status.error:
            typer.echo(f"  {status.error}")
        if status.guidance:
            typer.echo(f"  {status.guidance}")
        return

    typer.echo(f"Database: connected ({status.url})")
    if status.schema_current:
        typer.echo(f"Schema: current ({status.current_revision})")
    elif status.current_revision is None:
        typer.echo(f"Schema: not initialized (latest revision {status.head_revision})")
        if status.guidance:
            typer.echo(f"  {status.guidance}")
    else:
        typer.echo(
            "Schema: outdated "
            f"(current {status.current_revision}, latest {status.head_revision})"
        )
        if status.guidance:
            typer.echo(f"  {status.guidance}")


def _warn_if_database_not_ready() -> None:
    status = check_database_status(get_settings())
    if status.ready:
        return
    typer.secho(
        "Note: the database is not ready yet. Run `memsync db status` for details.",
        fg=typer.colors.YELLOW,
    )


def _integration_summary(state: AgentConfigState) -> str:
    if not state.valid:
        return f"invalid configuration in {state.config_path} (run `memsync doctor`)"
    if state.configured:
        return f"configured in {state.config_path} (run `memsync doctor` to verify)"
    return f"not configured (run `memsync connect {state.agent}`)"


def _hook_summary(state: HookConfigState) -> str:
    if not state.valid:
        return f"invalid configuration in {state.config_path} (run `memsync doctor`)"
    if state.configured:
        return (
            f"configured in {state.config_path} "
            f"({len(state.hook_events)} hook events; run `memsync doctor` to verify)"
        )
    return f"not configured (run `memsync connect {state.agent}`)"


def _is_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8").lower()
    except OSError:
        return False


@app.command()
def version() -> None:
    """Print the installed MemSync CLI version."""
    typer.echo(f"memsync {__version__}")


@app.command()
def init() -> None:
    """Initialize local config, create .env if needed and help set up PostgreSQL."""
    try:
        settings = get_settings()
        env_path, env_created = initialize_env_file()
        if env_created:
            # Reload settings so the new .env values are visible in this process.
            get_settings.cache_clear()
            settings = get_settings()
        config_path, config_created, _config = initialize_local_config(settings)
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    typer.echo(
        f"{'Created' if env_created else 'Using existing'} environment file: {env_path}"
    )
    typer.echo(
        f"{'Initialized' if config_created else 'Using existing'} MemSync config: "
        f"{config_path}"
    )
    if env_created:
        typer.echo(
            "A random local database password was written to the environment file; "
            "it is not stored in the MemSync config."
        )

    status = check_database_status(settings)
    if status.ready:
        typer.secho(
            f"Database: connected and up to date ({status.current_revision}).",
            fg=typer.colors.GREEN,
        )
        typer.echo(
            "Next: run `memsync project init` in a repository, then "
            "`memsync connect claude` and/or `memsync connect codex`."
        )
        return

    if status.connected:
        typer.echo(f"Database: connected ({status.url}), migrations pending.")
        typer.echo("Next: run `memsync db setup`.")
        return

    typer.echo("Database: not reachable yet.")
    if status.configured and status.url:
        typer.echo(f"  Target: {status.url}")
    if status.error:
        typer.echo(f"  Reason: {status.error}")
    typer.echo("Next steps:")
    compose_file = REPO_ROOT / "docker-compose.yml"
    typer.echo(f"  1. Start PostgreSQL: docker compose -f {compose_file} up -d")
    typer.echo("  2. Apply migrations: memsync db setup")
    typer.echo("  3. Register a project: memsync project init")
    typer.echo("  4. Connect an agent: memsync connect claude | memsync connect codex")


@db_app.command("setup")
def db_setup() -> None:
    """Apply pending database migrations (Alembic upgrade head)."""
    try:
        status = run_db_setup(get_settings())
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    typer.secho("Database is ready.", fg=typer.colors.GREEN)
    typer.echo(f"  Target: {status.url}")
    typer.echo(f"  Schema: {status.current_revision} (latest)")
    typer.echo("Next: run `memsync project init` in a repository.")


@db_app.command("status")
def db_status() -> None:
    """Show database connectivity and migration status."""
    try:
        status = check_database_status(get_settings())
    except MemSyncError as exc:
        _fail(str(exc))
    _echo_database_status(status)
    raise typer.Exit(0 if status.ready else 1)


@connect_app.command("claude")
def connect_claude_command() -> None:
    """Configure and verify the MemSync MCP server and hooks for Claude Code."""
    try:
        state = connect_claude()
        hook_state = connect_claude_hooks()
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    typer.secho("Claude Code MCP configuration written and verified.", fg=typer.colors.GREEN)
    typer.echo(f"  Config: {state.config_path}")
    if state.spec is not None:
        command = " ".join([state.spec.command, *state.spec.args])
        typer.echo(f"  Command: {command}")
    typer.echo("  Verified: MCP handshake succeeded and all required MemSync tools are exposed.")
    typer.secho("Claude Code hooks written and verified.", fg=typer.colors.GREEN)
    typer.echo(f"  Hooks file: {hook_state.config_path}")
    typer.echo(
        "  Hook events: " + ", ".join(hook_state.hook_events) + " (command verified)"
    )
    typer.echo("  Restart Claude Code, then check with `claude mcp get memsync` or `/mcp`.")
    if _is_wsl():
        typer.secho(
            "Note: MemSync is running in WSL. Start Claude Code inside this WSL "
            "environment so it can launch the configured MCP server and hooks.",
            fg=typer.colors.YELLOW,
        )
    _warn_if_database_not_ready()


@connect_app.command("codex")
def connect_codex_command() -> None:
    """Configure and verify the MemSync MCP server and hooks for Codex."""
    try:
        state = connect_codex()
        hook_state = connect_codex_hooks()
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    typer.secho("Codex MCP configuration written and verified.", fg=typer.colors.GREEN)
    typer.echo(f"  Config: {state.config_path}")
    if state.spec is not None:
        command = " ".join([state.spec.command, *state.spec.args])
        typer.echo(f"  Command: {command}")
    typer.echo("  Verified: MCP handshake succeeded and all required MemSync tools are exposed.")
    typer.secho("Codex hooks written and verified.", fg=typer.colors.GREEN)
    typer.echo(f"  Hooks file: {hook_state.config_path}")
    typer.echo(
        "  Hook events: " + ", ".join(hook_state.hook_events) + " (command verified)"
    )
    typer.echo(
        "  Trust required: open `/hooks` in Codex, review and trust the MemSync "
        "hooks before they can run."
    )
    typer.echo("  Restart Codex, then check with `codex mcp list` or `/mcp`.")
    if _is_wsl():
        typer.secho(
            "Note: MemSync is running in WSL. Start Codex inside this WSL "
            "environment so it can launch the configured MCP server and hooks.",
            fg=typer.colors.YELLOW,
        )
    _warn_if_database_not_ready()


@project_app.command("init")
def project_init(
    path: Optional[Path] = typer.Option(
        None, "--path", "-p", help="Project directory (defaults to the current directory)."
    ),
    name: Optional[str] = typer.Option(
        None, "--name", "-n", help="Project name (defaults to the repository/directory name)."
    ),
    description: Optional[str] = typer.Option(
        None, "--description", "-d", help="Optional project description."
    ),
) -> None:
    """Register the current repository (or --path) as a MemSync project."""
    try:
        root = resolve_project_root(path if path is not None else Path.cwd())
        project_name = (name or "").strip() or root.name or str(root)
        root_path = str(root)

        async def _init(session: AsyncSession) -> tuple[str, str, str | None, bool]:
            existing = await project_service.get_project_by_root_path(session, root_path)
            if existing is not None:
                return str(existing.id), existing.name, existing.root_path, False
            project = await project_service.create_project(
                session,
                ProjectCreate(
                    name=project_name,
                    root_path=root_path,
                    description=description,
                ),
            )
            return str(project.id), project.name, project.root_path, True

        project_id, stored_name, stored_root, created = run_with_db(_init, get_settings())
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    if created:
        typer.secho(f"Registered project '{stored_name}'.", fg=typer.colors.GREEN)
    else:
        typer.echo(f"Project '{stored_name}' is already registered.")
    typer.echo(f"  ID:   {project_id}")
    typer.echo(f"  Root: {stored_root}")
    typer.echo(
        "Use this project ID with MemSync tools (`get_project_context`, "
        "`save_memory`, `search_memory`, `record_event`, `get_recent_activity`)."
    )


@project_app.command("list")
def project_list() -> None:
    """List all registered projects."""
    try:
        projects = run_with_db(get_projects, get_settings())
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    if not projects:
        typer.echo("No projects registered. Run `memsync project init` in a repository.")
        return
    typer.echo(f"{'ID':<36}  {'NAME':<28}  ROOT")
    for project in projects:
        typer.echo(
            f"{project.id:<36}  {project.name:<28}  {project.root_path or '-'}"
        )


@jobs_app.command("process")
def jobs_process(
    limit: int = typer.Option(
        20,
        "--limit",
        min=1,
        max=extraction_service.MAX_PENDING_JOB_LIMIT,
        help="Maximum jobs of each kind to process.",
    ),
) -> None:
    """Process queued extraction jobs, including optional LLM extraction."""
    settings = get_settings()

    async def _process(session: AsyncSession):
        deterministic = await extraction_service.process_pending_jobs(
            session, "cli-worker", limit=limit, settings=settings
        )
        llm = None
        # Without a provider, queued LLM jobs are left pending.
        if extraction_service.should_enqueue_llm_extraction(settings):
            llm = await extraction_service.process_pending_llm_jobs(
                session, "cli-worker", limit=limit, settings=settings
            )
        return deterministic, llm

    try:
        deterministic, llm = run_with_db(_process, settings)
    except (MemSyncError, OSError) as exc:
        _fail(str(exc))

    for label, result in (("Extraction", deterministic), ("LLM extraction", llm)):
        if result is None:
            typer.echo(f"{label}: no provider configured.")
            continue
        typer.echo(
            f"{label}: {result.completed_count} completed, "
            f"{result.failed_count} failed, {result.created_count} memories created."
        )


@app.command()
def status() -> None:
    """Show MemSync configuration, database, project and integration status."""
    try:
        settings = get_settings()
    except MemSyncError as exc:
        _fail(str(exc))

    typer.echo("MemSync status")
    config, problem = read_local_config(settings)
    if problem is not None:
        typer.echo(f"Config: invalid - {problem}")
    elif config is None:
        typer.echo(
            f"Config: not initialized ({settings.config_file}); run `memsync init`"
        )
    else:
        typer.echo(f"Config: initialized ({settings.config_file})")

    db_status = check_database_status(settings)
    _echo_database_status(db_status)

    if db_status.ready:
        root_path: str | None = None
        try:
            root_path = str(resolve_project_root(Path.cwd()))
        except LocalConfigError:
            root_path = None
        try:
            overview = run_with_db(
                lambda session: get_overview(session, root_path), settings
            )
        except MemSyncError as exc:
            typer.echo(f"Projects: unavailable ({exc})")
        else:
            typer.echo(
                f"Projects: {overview.project_count} registered, "
                f"{overview.memory_count} memories, {overview.event_count} events"
            )
            if overview.current_project is not None:
                current = overview.current_project
                typer.echo(f"Current project: {current.name} ({current.id})")
            else:
                typer.echo(
                    "Current directory: not registered (run `memsync project init`)"
                )

    typer.echo(f"Claude Code: {_integration_summary(inspect_claude())}")
    typer.echo(f"Claude Code hooks: {_hook_summary(inspect_claude_hooks())}")
    typer.echo(f"Codex: {_integration_summary(inspect_codex())}")
    typer.echo(f"Codex hooks: {_hook_summary(inspect_codex_hooks())}")

    if problem is not None or not db_status.ready:
        raise typer.Exit(1)


@app.command()
def doctor() -> None:
    """Run diagnostics for config, database, MCP server and agent integrations."""
    failures = 0
    warnings = 0

    def report(level: str, label: str, detail: str) -> None:
        nonlocal failures, warnings
        if level == "FAIL":
            failures += 1
        elif level == "WARN":
            warnings += 1
        color = {
            "OK": typer.colors.GREEN,
            "WARN": typer.colors.YELLOW,
            "FAIL": typer.colors.RED,
        }[level]
        typer.secho(f"[{level}] {label}: {detail}", fg=color)

    try:
        settings = get_settings()
    except MemSyncError as exc:
        report("FAIL", "Configuration", str(exc))
        raise typer.Exit(1)

    # Local configuration -------------------------------------------------
    config, problem = read_local_config(settings)
    if problem is not None:
        report("FAIL", "Local config", problem)
    elif config is None:
        report(
            "WARN",
            "Local config",
            f"not initialized ({settings.config_file}); run `memsync init`",
        )
    else:
        report("OK", "Local config", str(settings.config_file))

    env_path = get_env_file_path()
    if env_path.exists():
        report("OK", "Environment file", str(env_path))
    else:
        report(
            "WARN",
            "Environment file",
            f"not found at {env_path} (fine if database variables are exported in your shell)",
        )

    # Database ------------------------------------------------------------
    db_status = check_database_status(settings)
    if not db_status.configured:
        report(
            "FAIL",
            "Database configuration",
            f"{db_status.error or 'not configured'} {db_status.guidance or ''}".strip(),
        )
    else:
        report("OK", "Database configuration", db_status.url or "configured")
        if db_status.connected:
            report("OK", "Database connection", "connected")
            if db_status.schema_current:
                report("OK", "Database schema", f"current ({db_status.current_revision})")
            else:
                detail = (
                    f"not at latest revision (current={db_status.current_revision}, "
                    f"latest={db_status.head_revision})"
                )
                if db_status.guidance:
                    detail += f"; {db_status.guidance}"
                report("FAIL", "Database schema", detail)
        else:
            detail = db_status.error or "connection failed"
            if db_status.guidance:
                detail += f"; {db_status.guidance}"
            report("FAIL", "Database connection", detail)

    # MCP server entry point ---------------------------------------------
    launch = resolve_mcp_launch()
    launch_command = " ".join([launch.command, *launch.args])
    try:
        verify_launch(launch)
    except MemSyncError as exc:
        report("FAIL", "MCP server", str(exc))
    else:
        report("OK", "MCP server", f"{launch_command} (handshake + required tools verified)")

    # Agent integrations --------------------------------------------------
    for label, state, connect_command in (
        ("Claude Code integration", inspect_claude(), "memsync connect claude"),
        ("Codex integration", inspect_codex(), "memsync connect codex"),
    ):
        if not state.valid:
            report(
                "FAIL",
                label,
                state.problem or f"invalid configuration in {state.config_path}",
            )
        elif not state.configured:
            report(
                "WARN",
                label,
                f"not configured ({state.config_path}); run `{connect_command}`",
            )
        else:
            assert state.spec is not None
            try:
                verify_launch(state.spec)
            except MemSyncError as exc:
                report("FAIL", label, f"{state.config_path}: {exc}")
            else:
                report(
                    "OK",
                    label,
                    f"{state.config_path} (MCP handshake + required tools verified)",
                )

    # Agent hooks ---------------------------------------------------------
    for label, hooks_state, connect_command, suffix in (
        (
            "Claude Code hooks",
            inspect_claude_hooks(),
            "memsync connect claude",
            "",
        ),
        (
            "Codex hooks",
            inspect_codex_hooks(),
            "memsync connect codex",
            "; review and trust hooks in Codex `/hooks`",
        ),
    ):
        if not hooks_state.valid:
            report(
                "FAIL",
                label,
                hooks_state.problem
                or f"invalid hook configuration in {hooks_state.config_path}",
            )
        elif not hooks_state.configured:
            report(
                "WARN",
                label,
                f"not configured ({hooks_state.config_path}); "
                f"run `{connect_command}`",
            )
        else:
            assert hooks_state.launch is not None
            try:
                verify_hook_launch(hooks_state.launch)
            except MemSyncError as exc:
                report("FAIL", label, f"{hooks_state.config_path}: {exc}")
            else:
                events = ", ".join(hooks_state.hook_events)
                report(
                    "OK",
                    label,
                    f"{hooks_state.config_path} "
                    f"({len(hooks_state.hook_events)} events: {events}; "
                    f"command verified{suffix})",
                )

    if failures:
        typer.echo(
            f"\n{failures} check(s) failed"
            + (f", {warnings} warning(s)" if warnings else "")
            + "."
        )
        raise typer.Exit(1)
    if warnings:
        typer.echo(f"\nNo failures; {warnings} warning(s).")
    else:
        typer.echo("\nAll checks passed.")


def main() -> None:
    """Console script entry point."""
    setup_logging()
    try:
        app()
    except (click.exceptions.Exit, click.exceptions.Abort, click.ClickException):
        raise
    except MemSyncError as exc:
        typer.secho(f"Error: {exc}", fg=typer.colors.RED, err=True)
        raise SystemExit(1) from exc
    except Exception as exc:  # noqa: BLE001 - graceful CLI failure
        logger.error(
            "Unexpected CLI error (%s)", exc.__class__.__name__, exc_info=True
        )
        typer.secho(
            "Error: unexpected failure "
            f"({exc.__class__.__name__}). Run `memsync doctor` for diagnostics.",
            fg=typer.colors.RED,
            err=True,
        )
        raise SystemExit(1) from exc


if __name__ == "__main__":  # pragma: no cover
    main()
