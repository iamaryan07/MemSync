"""Claude Code hook runner tests: persistence, isolation, redaction, CLI entry point."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.claude import ClaudeAdapter
from app.agents.claude_hook import main as hook_main
from app.agents.hooks import format_hook_error, process_hook, resolve_project_root
from app.core.config import get_settings
from app.core.exceptions import InvalidDataError
from app.core.redaction import REDACTED
from app.database.connection import create_database_engine
from app.database.models import Event, Project, Session
from app.schemas.event import EventType
from app.schemas.memory import MemoryCreate
from app.services import (
    context_service,
    event_service,
    memory_service,
    project_service,
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def _payload(
    hook_name: str, cwd: Path, session_id: str | None = None, **extra
):
    if session_id is None:
        # Stable per directory, unique across tests/projects like Claude's UUIDs.
        session_id = f"claude-sess-{uuid.uuid5(uuid.NAMESPACE_URL, str(cwd.resolve())).hex[:16]}"
    return {
        "hook_event_name": hook_name,
        "session_id": session_id,
        "cwd": str(cwd),
        "transcript_path": str(cwd / "transcript.jsonl"),
        **extra,
    }


async def test_session_start_creates_project_session_records_event_and_injects_context(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "demo-app"
    repo.mkdir()
    adapter = ClaudeAdapter()
    payload = _payload(
        "SessionStart",
        repo,
        session_id="claude-sess-1",
        source="startup",
        model="claude-opus-5",
    )

    outcome = await process_hook(adapter, payload, db_session, now=NOW)

    assert outcome.ignored is False
    assert outcome.hook_name == "SessionStart"
    assert outcome.project_id is not None
    assert outcome.project_name == "demo-app"
    assert outcome.session_id is not None
    assert outcome.created_event_ids == ("claude:claude-sess-1:session_started:startup",)
    assert outcome.output is not None
    hook_output = outcome.output["hookSpecificOutput"]
    assert hook_output["hookEventName"] == "SessionStart"
    assert "demo-app" in hook_output["additionalContext"]
    assert "none stored yet" in hook_output["additionalContext"]
    assert "transcript" not in hook_output["additionalContext"]

    project = await project_service.get_project_by_root_path(db_session, str(repo.resolve()))
    assert project is not None and project.id == outcome.project_id
    agent_row = await db_session.scalar(
        select(Session).where(Session.external_session_id == "claude-sess-1")
    )
    assert agent_row is not None
    assert agent_row.project_id == outcome.project_id
    assert agent_row.id == outcome.session_id
    assert agent_row.agent_id is not None
    assert agent_row.started_at == NOW

    # Add project knowledge, then repeat the same SessionStart (idempotent event).
    memory = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=outcome.project_id,
            title="Auth uses JWT",
            content="Access tokens live in httpOnly cookies; password=hunter2",
            memory_type="decision",
            source_agent="claude",
        ),
    )
    assert "hunter2" not in memory.content

    repeated = await process_hook(adapter, payload, db_session, now=NOW)
    assert repeated.created_event_ids == ()
    assert repeated.event_ids == outcome.event_ids
    assert repeated.session_id == outcome.session_id
    context = repeated.output["hookSpecificOutput"]["additionalContext"]
    assert "Auth uses JWT" in context
    assert REDACTED in context
    assert "hunter2" not in context

    count = await db_session.scalar(
        select(func.count()).select_from(Event).where(Event.project_id == outcome.project_id)
    )
    assert count == 1

    # A compact SessionStart for the same session records a distinct event.
    compact = await process_hook(
        adapter,
        _payload(
            "SessionStart", repo, session_id="claude-sess-1", source="compact"
        ),
        db_session,
        now=NOW,
    )
    assert compact.session_id == outcome.session_id
    assert compact.created_event_ids == (
        "claude:claude-sess-1:session_started:compact",
    )

    # A different Claude session in the same project gets its own session row.
    other_session = await process_hook(
        adapter,
        _payload("SessionStart", repo, session_id="claude-sess-2", source="startup"),
        db_session,
        now=NOW,
    )
    assert other_session.project_id == outcome.project_id
    assert other_session.session_id != outcome.session_id

    session_count = await db_session.scalar(
        select(func.count())
        .select_from(Session)
        .where(Session.project_id == outcome.project_id)
    )
    assert session_count == 2


async def test_hook_events_are_useful_redacted_and_idempotent(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "events-app"
    repo.mkdir()
    adapter = ClaudeAdapter()
    start = await process_hook(
        adapter, _payload("SessionStart", repo, source="startup"), db_session, now=NOW
    )
    assert start.project_id is not None

    write_payload = _payload(
        "PostToolUse",
        repo,
        tool_name="Write",
        tool_input={"file_path": " src/auth.py ", "content": "sk-secretcontent1234567890"},
        tool_response={"ok": True},
        tool_use_id="toolu_write_1",
        duration_ms=5,
    )
    written = await process_hook(adapter, write_payload, db_session, now=NOW)
    assert written.created_event_ids == (
        f"claude:{write_payload['session_id']}:post_tool_use:toolu_write_1",
    )
    duplicate = await process_hook(adapter, write_payload, db_session, now=NOW)
    assert duplicate.created_event_ids == ()

    bash = await process_hook(
        adapter,
        _payload(
            "PostToolUse",
            repo,
            tool_name="Bash",
            tool_input={"command": "pytest -q"},
            tool_use_id="toolu_bash_1",
        ),
        db_session,
        now=NOW,
    )
    assert bash.event_ids == ()
    assert bash.session_id == start.session_id

    failure = await process_hook(
        adapter,
        _payload(
            "PostToolUseFailure",
            repo,
            tool_name="Bash",
            tool_input={"command": "curl -H 'Authorization: Bearer abcdefgh12345678'"},
            tool_use_id="toolu_fail_1",
            error="Run failed: password=hunter2 api_key=sk-1234567890abcdefghijklmnop",
            is_interrupt=False,
        ),
        db_session,
        now=NOW,
    )
    assert len(failure.created_event_ids) == 1

    interrupt = await process_hook(
        adapter,
        _payload(
            "PostToolUseFailure",
            repo,
            tool_name="Bash",
            tool_use_id="toolu_fail_2",
            error="Interrupted",
            is_interrupt=True,
        ),
        db_session,
        now=NOW,
    )
    assert interrupt.event_ids == ()

    stop = await process_hook(
        adapter,
        _payload(
            "Stop",
            repo,
            stop_hook_active=False,
            last_assistant_message="Done. token=ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ),
        db_session,
        now=NOW,
    )
    assert len(stop.created_event_ids) == 1
    end = await process_hook(
        adapter, _payload("SessionEnd", repo, reason="clear"), db_session, now=NOW
    )
    assert len(end.created_event_ids) == 1

    events = await event_service.list_events(db_session, start.project_id)
    by_type = {}
    for event in events:
        by_type.setdefault(event.event_type, []).append(event)

    assert len(by_type[EventType.SESSION_STARTED]) == 1
    assert len(by_type[EventType.FILE_MODIFIED]) == 1
    file_payload = by_type[EventType.FILE_MODIFIED][0].payload
    assert file_payload == {"file_path": "src/auth.py", "tool": "Write"}
    assert "secretcontent" not in json.dumps(file_payload)

    error_payload = by_type[EventType.ERROR_ENCOUNTERED][0].payload
    assert error_payload["tool"] == "Bash"
    assert REDACTED in error_payload["error"]
    assert "hunter2" not in error_payload["error"]
    assert "sk-1234567890abcdefghijklmnop" not in json.dumps(error_payload)
    assert "curl" not in json.dumps(error_payload)

    completed_payload = by_type[EventType.TASK_COMPLETED][0].payload
    assert REDACTED in completed_payload["summary"]
    assert "ghp_" not in completed_payload["summary"]

    ended_payload = by_type[EventType.SESSION_ENDED][0].payload
    assert ended_payload == {"reason": "clear"}
    assert all(event.session_id == start.session_id for event in events)


async def test_projects_are_isolated_in_sessions_events_and_context(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo_a = tmp_path / "project-a"
    repo_b = tmp_path / "project-b"
    repo_a.mkdir()
    repo_b.mkdir()
    adapter = ClaudeAdapter()

    start_a = await process_hook(
        adapter, _payload("SessionStart", repo_a, session_id="sess-a"), db_session, now=NOW
    )
    start_b = await process_hook(
        adapter, _payload("SessionStart", repo_b, session_id="sess-b"), db_session, now=NOW
    )
    assert start_a.project_id != start_b.project_id
    assert start_a.session_id != start_b.session_id
    events_a = await event_service.list_events(db_session, start_a.project_id)
    events_b = await event_service.list_events(db_session, start_b.project_id)
    assert len(events_a) == 1 and len(events_b) == 1
    assert {event.project_id for event in events_a} == {start_a.project_id}
    assert {event.project_id for event in events_b} == {start_b.project_id}
    await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=start_b.project_id,
            title="Project B secret plan",
            content="Only for project B",
            source_agent="claude",
        ),
    )
    context_a = await memory_service.get_project_context(
        db_session, start_a.project_id, memory_limit=20, event_limit=5
    )
    rendered_a = (
        await context_service.assemble_context(db_session, context_a.project.id)
    ).text
    assert "Project B secret plan" not in rendered_a

    # Re-run SessionStart in A: project B memory is still not injected.
    rerun_a = await process_hook(
        adapter,
        _payload("SessionStart", repo_a, session_id="sess-a", source="startup"),
        db_session,
        now=NOW,
    )
    assert "Project B secret plan" not in rerun_a.output["hookSpecificOutput"][
        "additionalContext"
    ]


async def test_nested_directory_resolves_to_git_repository_root(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "git-project"
    nested = repo / "packages" / "api"
    nested.mkdir(parents=True)
    git_init = subprocess.run(
        ["git", "init", "-q", str(repo)], capture_output=True, text=True, check=False
    )
    if git_init.returncode != 0:
        pytest.skip("git is not available in this environment")

    outcome = await process_hook(
        ClaudeAdapter(),
        _payload("SessionStart", nested, source="startup"),
        db_session,
        now=NOW,
    )
    project = await project_service.get_project_by_root_path(
        db_session, str(repo.resolve())
    )
    assert project is not None
    assert outcome.project_id == project.id
    assert outcome.project_name == "git-project"


async def test_unknown_hook_is_ignored_and_malformed_inputs_raise(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    adapter = ClaudeAdapter()
    ignored = await process_hook(
        adapter,
        _payload("Notification", tmp_path, message="ignored"),
        db_session,
        now=NOW,
    )
    assert ignored.ignored is True
    assert ignored.project_id is None
    assert ignored.output is None
    assert await project_service.list_projects(db_session) == []

    with pytest.raises(InvalidDataError):
        await process_hook(adapter, {"hook_event_name": "SessionStart"}, db_session)

    missing_dir = tmp_path / "does-not-exist"
    with pytest.raises(InvalidDataError, match="does not exist"):
        await process_hook(
            adapter,
            _payload("SessionStart", missing_dir, source="startup"),
            db_session,
            now=NOW,
        )


async def test_context_formatting_is_bounded(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "bounded"
    repo.mkdir()
    start = await process_hook(
        ClaudeAdapter(),
        _payload("SessionStart", repo, source="startup"),
        db_session,
        now=NOW,
    )
    assert start.project_id is not None
    for index in range(5):
        await memory_service.create_memory(
            db_session,
            MemoryCreate(
                project_id=start.project_id,
                title=f"Memory {index}",
                content="x" * 1000,
            ),
        )
    context = await memory_service.get_project_context(
        db_session, start.project_id, memory_limit=20, event_limit=5
    )
    bounded = await context_service.assemble_context(
        db_session, context.project.id, max_chars=300
    )
    assert len(bounded.text) <= 300
    assert bounded.omitted > 0
    full = await context_service.assemble_context(db_session, context.project.id)
    assert len(full.text) > len(bounded.text)
    with pytest.raises(InvalidDataError):
        await context_service.assemble_context(
            db_session, context.project.id, max_chars=0
        )


def test_format_hook_error_redacts_credentials_and_walks_causes() -> None:
    inner = RuntimeError(
        "connection failed for postgresql+asyncpg://memsync:supersecret@127.0.0.1:1/memsync"
    )
    outer = RuntimeError("wrapper")
    outer.__cause__ = inner
    text = format_hook_error(outer)
    assert "supersecret" not in text
    assert "RuntimeError" in text
    assert "***@" in text

    domain = InvalidDataError("password=hunter2")
    assert format_hook_error(domain) == "password=[REDACTED]"


@pytest.fixture
def hook_main_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    test_database_url: str,
) -> Iterator[Path]:
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", test_database_url)
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path / "config"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()

    # These sync tests run the hook entry point in its own process/transaction,
    # so remove any projects committed beneath this test's temporary directory.
    async def _cleanup() -> None:
        engine = create_database_engine(test_database_url, pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        try:
            async with factory() as session:
                projects = (await session.scalars(select(Project))).all()
                root_paths = [
                    project.root_path
                    for project in projects
                    if project.root_path is not None
                    and Path(project.root_path).is_relative_to(tmp_path)
                ]
                if root_paths:
                    await session.execute(
                        delete(Project).where(Project.root_path.in_(root_paths))
                    )
                    await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_cleanup())


def _run_main(
    argv: list[str], stdin_text: str
) -> tuple[int, str, str]:
    stdin = io.StringIO(stdin_text)
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = hook_main(argv, stdin=stdin, stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def test_hook_entrypoint_outputs_single_json_object_and_is_nonblocking(
    hook_main_env: Path,
) -> None:
    repo = hook_main_env / "cli-repo"
    repo.mkdir()
    payload = _payload("SessionStart", repo, source="startup")

    code, stdout, stderr = _run_main(["claude"], json.dumps(payload))
    assert code == 0
    assert stderr == ""
    lines = stdout.splitlines()
    assert len(lines) == 1
    parsed = json.loads(stdout)
    assert set(parsed) == {"hookSpecificOutput"}
    assert parsed["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "cli-repo" in parsed["hookSpecificOutput"]["additionalContext"]

    # Non-context events print nothing on stdout.
    code, stdout, stderr = _run_main(
        ["claude"],
        json.dumps(_payload("PostToolUse", repo, tool_name="Bash", tool_input={})),
    )
    assert code == 0
    assert stdout == ""
    assert stderr == ""

    # Unknown hook types are ignored cleanly.
    code, stdout, stderr = _run_main(
        ["claude"], json.dumps(_payload("Notification", repo))
    )
    assert code == 0 and stdout == "" and stderr == ""

    # Self-test succeeds without reading stdin.
    code, stdout, stderr = _run_main(["--self-test"], "")
    assert code == 0 and stdout == "" and stderr == ""

    # Malformed input exits 1 (never 2, which would block the agent) with stderr only.
    for bad_input in ("", "{not json", "[]", json.dumps({"hook_event_name": "SessionStart"})):
        code, stdout, stderr = _run_main(["claude"], bad_input)
        assert code == 1
        assert stdout == ""
        assert "Traceback" not in stderr
        assert "memsync-hook:" in stderr

    # Usage errors are also normalized to non-blocking exit code 1.
    code, stdout, _ = _run_main(["claude", "--bogus"], "")
    assert code == 1
    assert stdout == ""


def test_hook_entrypoint_reports_database_failure_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "db-fail-repo"
    repo.mkdir()
    monkeypatch.setenv(
        "MEMSYNC_DATABASE_URL",
        "postgresql+asyncpg://memsync:topsecret@127.0.0.1:1/memsync",
    )
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    get_settings.cache_clear()
    try:
        code, stdout, stderr = _run_main(
            ["claude"],
            json.dumps(_payload("SessionStart", repo, source="startup")),
        )
    finally:
        get_settings.cache_clear()

    assert code == 1
    assert stdout == ""
    assert "database is unavailable" in stderr.lower()
    assert "topsecret" not in stderr
    assert "Traceback" not in stderr


def test_hook_entrypoint_resolves_env_file_argument(
    hook_main_env: Path, tmp_path: Path, test_database_url: str
) -> None:
    repo = hook_main_env / "env-file-repo"
    repo.mkdir()
    env_file = tmp_path / "custom.env"
    env_file.write_text(
        f"MEMSYNC_DATABASE_URL={test_database_url}\n", encoding="utf-8"
    )

    # With --env-file, the database URL comes from that file rather than the
    # process environment.
    previous = os.environ.pop("MEMSYNC_DATABASE_URL")
    try:
        code, stdout, stderr = _run_main(
            ["--env-file", str(env_file), "claude"],
            json.dumps(_payload("SessionStart", repo, source="startup")),
        )
    finally:
        os.environ["MEMSYNC_DATABASE_URL"] = previous
    assert code == 0, stderr
    assert json.loads(stdout)["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_hook_console_script_processes_real_stdin(
    hook_main_env: Path, test_database_url: str
) -> None:
    executable = Path(sys.executable).parent / "memsync-hook"
    if not executable.is_file():
        pytest.skip("memsync-hook console script is not installed")

    repo = hook_main_env / "subprocess-repo"
    repo.mkdir()
    payload = _payload("SessionStart", repo, source="startup")
    env = {
        **os.environ,
        "MEMSYNC_DATABASE_URL": test_database_url,
        "MEMSYNC_ENV_FILE": str(hook_main_env / "missing.env"),
    }
    completed = subprocess.run(
        [str(executable), "claude"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=repo,
        env=env,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    parsed = json.loads(completed.stdout)
    assert parsed["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "subprocess-repo" in parsed["hookSpecificOutput"]["additionalContext"]


def test_resolve_project_root_rejects_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(InvalidDataError):
        resolve_project_root(str(tmp_path / "missing"))
