"""MemSync CLI entry point.

Commands are added incrementally in later milestones. This module establishes
the Typer application and the installed ``memsync`` console script.
"""

from __future__ import annotations

import typer

from memsync_cli import __version__

app = typer.Typer(
    name="memsync",
    help="MemSync - One memory. Every AI coding agent.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _root() -> None:
    """MemSync - One memory. Every AI coding agent."""


@app.command()
def version() -> None:
    """Print the installed MemSync CLI version."""
    typer.echo(f"memsync {__version__}")


def main() -> None:
    """Console script entry point."""
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
