from __future__ import annotations

from typer.testing import CliRunner

from memsync_cli.main import app

runner = CliRunner()


def test_version_command() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "memsync 0.1.0"


def test_help_lists_application() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "One memory. Every AI coding agent." in result.stdout
