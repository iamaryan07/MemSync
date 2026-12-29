"""Console entry point for agent hook commands (``memsync-hook``).

Claude Code invokes ``memsync-hook claude`` and Codex invokes
``memsync-hook codex`` for their configured hook events, passing the hook JSON
payload on stdin. Only a single JSON output object is printed to stdout for
events that inject context; diagnostics go to stderr. Failures exit non-zero
(never 2, which would block the agent action).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import TextIO

from app.agents.claude import ClaudeAdapter
from app.agents.codex import CodexAdapter
from app.agents.hooks import format_hook_error, run_hook
from app.core.config import get_settings
from app.core.exceptions import InvalidDataError
from app.core.logging import setup_logging

_AGENTS = {"claude": ClaudeAdapter, "codex": CodexAdapter}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memsync-hook",
        description="Translate coding-agent hook input into MemSync events.",
    )
    parser.add_argument(
        "agent",
        nargs="?",
        default="claude",
        choices=sorted(_AGENTS),
        help="Agent whose hook protocol is being handled (default: claude).",
    )
    parser.add_argument(
        "--env-file",
        dest="env_file",
        default=None,
        help="Optional MemSync .env file path.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Verify the hook command starts, then exit without reading stdin.",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Read one hook payload from stdin and emit optional hook JSON on stdout."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits with 2 on usage errors; Claude Code treats exit 2 as a
        # blocking hook error, so normalize usage failures to non-blocking 1.
        code = exc.code if isinstance(exc.code, int) else 1
        return 0 if code == 0 else 1
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr

    # Claude Code exchanges UTF-8 JSON over stdio; force UTF-8 on Windows pipes
    # where the locale encoding may be a legacy code page.
    if stdin is sys.stdin or stdout is sys.stdout:
        for stream in (stdin, stdout):
            if stream in (sys.stdin, sys.stdout):
                with suppress(Exception):
                    stream.reconfigure(encoding="utf-8")

    if args.self_test:
        return 0

    try:
        if args.env_file:
            os.environ["MEMSYNC_ENV_FILE"] = str(Path(args.env_file).expanduser())
            get_settings.cache_clear()

        setup_logging()
        adapter = _AGENTS[args.agent]()
        raw = stdin.read()
        if not raw.strip():
            raise InvalidDataError(
                "Hook input is empty; expected a JSON object on stdin."
            )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise InvalidDataError(
                f"Hook input is not valid JSON (line {exc.lineno}, column {exc.colno})."
            ) from exc
        if not isinstance(payload, dict):
            raise InvalidDataError("Hook input must be a JSON object.")
        outcome = run_hook(adapter, payload)
    except Exception as exc:  # noqa: BLE001 - hook errors must stay non-blocking
        try:
            stderr.write(f"memsync-hook: {format_hook_error(exc)}\n")
            stderr.flush()
        except Exception:  # pragma: no cover - defensive stderr fallback
            pass
        return 1

    if outcome.output is not None:
        stdout.write(json.dumps(outcome.output, ensure_ascii=False) + "\n")
        stdout.flush()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
