"""Codex hook runner tests: persistence, idempotency, redaction and entry point."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.claude_hook import main as hook_main
from app.agents.codex import CodexAdapter
from app.agents.hooks import process_hook
from app.core.config import get_settings
from app.core.redaction import REDACTED
from app.database.connection import create_database_engine
from app.database.models import Event, Project, Session
from app.schemas.event import EventType
from app.schemas.memory import MemoryCreate
from app.services import event_service, memory_service, project_service

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def _patch(*lines: str) -> str:
    return "*** Begin Patch\n" + "\n".join(lines) + "\n*** End Patch"


def _payload(
    hook_name: str, cwd: Path, session_id: str | None = None, **extra
):
    if session_id is None:
        session_id = (
            f"thr_codex-{uuid.uuid5(uuid.NAMESPACE_URL, str(cwd.resolve())).hex[:16]}"
        )
    return {
        "hook_event_name": hook_name,
        "session_id": session_id,
        "cwd": str(cwd),
        "transcript_path": str(cwd / "rollout.jsonl"),
        **extra,
    }


async def test_session_start_creates_project_session_records_event_and_injects_context(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "demo-app"
    repo.mkdir()
    adapter = CodexAdapter()
    payload = _payload(
        "SessionStart",
        repo,
        session_id="thr_sess_1",
        source="startup",
        model="gpt-5.2-codex",
        permission_mode="default",
    )

    outcome = await process_hook(adapter, payload, db_session, now=NOW)

    assert outcome.ignored is False
    assert outcome.hook_name == "SessionStart"
    assert outcome.project_id is not None
    assert outcome.project_name == "demo-app"
    assert outcome.session_id is not None
    assert outcome.created_event_ids == ("codex:thr_sess_1:session_started:startup",)
    assert outcome.output is not None
    hook_output = outcome.output["hookSpecificOutput"]
    assert hook_output["hookEventName"] == "SessionStart"
    assert "demo-app" in hook_output["additionalContext"]
    assert "none stored yet" in hook_output["additionalContext"]

    project = await project_service.get_project_by_root_path(db_session, str(repo.resolve()))
    assert project is not None and project.id == outcome.project_id
    agent_row = await db_session.scalar(
        select(Session).where(Session.external_session_id == "thr_sess_1")
    )
    assert agent_row is not None
    assert agent_row.project_id == outcome.project_id
    assert agent_row.id == outcome.session_id
    assert agent_row.agent_id is not None
    assert agent_row.started_at == NOW

    memory = await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=outcome.project_id,
            title="API uses versioned routes",
            content="Mount new routes under /api/v1 password=hunter2",
            memory_type="decision",
            source_agent="codex",
        ),
    )
    assert "hunter2" not in memory.content

    repeated = await process_hook(adapter, payload, db_session, now=NOW)
    assert repeated.created_event_ids == ()
    assert repeated.event_ids == outcome.event_ids
    assert repeated.session_id == outcome.session_id
    context = repeated.output["hookSpecificOutput"]["additionalContext"]
    assert "API uses versioned routes" in context
    assert REDACTED in context
    assert "hunter2" not in context

    count = await db_session.scalar(
        select(func.count()).select_from(Event).where(Event.project_id == outcome.project_id)
    )
    assert count == 1

    compact = await process_hook(
        adapter,
        _payload("SessionStart", repo, session_id="thr_sess_1", source="compact"),
        db_session,
        now=NOW,
    )
    assert compact.session_id == outcome.session_id
    assert compact.created_event_ids == (
        "codex:thr_sess_1:session_started:compact",
    )


async def test_hook_events_are_useful_redacted_and_idempotent(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "events-app"
    repo.mkdir()
    adapter = CodexAdapter()
    start = await process_hook(
        adapter, _payload("SessionStart", repo, source="startup"), db_session, now=NOW
    )
    assert start.project_id is not None

    patch_payload = _payload(
        "PostToolUse",
        repo,
        tool_name="apply_patch",
        tool_input={
            "command": _patch(
                "*** Update File: src/auth.py",
                "*** Add File: backend/app/new.py",
            )
        },
        tool_response={"ok": True},
        tool_use_id="call_patch_1",
    )
    patched = await process_hook(adapter, patch_payload, db_session, now=NOW)
    assert patched.created_event_ids == (
        f"codex:{patch_payload['session_id']}:post_tool_use:call_patch_1",
    )
    duplicate = await process_hook(adapter, patch_payload, db_session, now=NOW)
    assert duplicate.created_event_ids == ()
    # Retrying with the same tool call increments no duplicate rows.
    assert duplicate.event_ids == patched.event_ids

    bash = await process_hook(
        adapter,
        _payload(
            "PostToolUse",
            repo,
            tool_name="Bash",
            tool_input={"command": "pytest -q"},
            tool_response={"output": "ok"},
            tool_use_id="call_bash_1",
        ),
        db_session,
        now=NOW,
    )
    assert bash.event_ids == ()
    assert bash.session_id == start.session_id

    stop = await process_hook(
        adapter,
        _payload(
            "Stop",
            repo,
            stop_hook_active=False,
            last_assistant_message="Done. token=ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            turn_id="turn_1",
        ),
        db_session,
        now=NOW,
    )
    assert len(stop.created_event_ids) == 1
    end = await process_hook(
        adapter, _payload("SessionEnd", repo, reason="other"), db_session, now=NOW
    )
    assert len(end.created_event_ids) == 1

    events = await event_service.list_events(db_session, start.project_id)
    by_type: dict[EventType, list[Event]] = {}
    for event in events:
        by_type.setdefault(event.event_type, []).append(event)

    assert len(by_type[EventType.SESSION_STARTED]) == 1
    assert len(by_type[EventType.FILE_MODIFIED]) == 1
    file_payload = by_type[EventType.FILE_MODIFIED][0].payload
    assert file_payload == {
        "files_changed": ["src/auth.py", "backend/app/new.py"],
        "tool": "apply_patch",
    }
    assert "***" not in json.dumps(file_payload)

    completed_payload = by_type[EventType.TASK_COMPLETED][0].payload
    assert REDACTED in completed_payload["summary"]
    assert "ghp_" not in completed_payload["summary"]

    ended_payload = by_type[EventType.SESSION_ENDED][0].payload
    assert ended_payload == {"reason": "other"}
    assert all(event.session_id == start.session_id for event in events)
    assert all(event.agent_name == "codex" for event in events)


async def test_projects_are_isolated_for_codex_hooks(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo_a = tmp_path / "project-a"
    repo_b = tmp_path / "project-b"
    repo_a.mkdir()
    repo_b.mkdir()
    adapter = CodexAdapter()

    start_a = await process_hook(
        adapter, _payload("SessionStart", repo_a, session_id="thr_a"), db_session, now=NOW
    )
    start_b = await process_hook(
        adapter, _payload("SessionStart", repo_b, session_id="thr_b"), db_session, now=NOW
    )
    assert start_a.project_id != start_b.project_id
    await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=start_b.project_id,
            title="Project B secret plan",
            content="Only for project B",
            source_agent="codex",
        ),
    )
    rerun_a = await process_hook(
        adapter,
        _payload("SessionStart", repo_a, session_id="thr_a", source="startup"),
        db_session,
        now=NOW,
    )
    assert "Project B secret plan" not in rerun_a.output["hookSpecificOutput"][
        "additionalContext"
    ]


async def test_unknown_codex_hook_is_ignored(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    ignored = await process_hook(
        CodexAdapter(),
        _payload("UserPromptSubmit", tmp_path, prompt="ignored"),
        db_session,
        now=NOW,
    )
    assert ignored.ignored is True
    assert ignored.project_id is None
    assert ignored.output is None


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


def _run_main(argv: list[str], stdin_text: str) -> tuple[int, str, str]:
    stdin = io.StringIO(stdin_text)
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = hook_main(argv, stdin=stdin, stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def test_codex_hook_entrypoint_outputs_valid_session_start_context(
    hook_main_env: Path,
) -> None:
    repo = hook_main_env / "codex-cli-repo"
    repo.mkdir()
    payload = _payload("SessionStart", repo, source="startup")

    code, stdout, stderr = _run_main(["codex"], json.dumps(payload))
    assert code == 0
    assert stderr == ""
    lines = stdout.splitlines()
    assert len(lines) == 1
    parsed = json.loads(stdout)
    assert set(parsed) == {"hookSpecificOutput"}
    assert parsed["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "codex-cli-repo" in parsed["hookSpecificOutput"]["additionalContext"]

    # PostToolUse and Stop emit no stdout (valid empty success for Codex).
    for event_payload in (
        _payload(
            "PostToolUse",
            repo,
            tool_name="apply_patch",
            tool_input={"command": _patch("*** Add File: a.py")},
            tool_use_id="call_1",
        ),
        _payload("Stop", repo, last_assistant_message="All done.", turn_id="turn_1"),
    ):
        code, stdout, stderr = _run_main(["codex"], json.dumps(event_payload))
        assert code == 0
        assert stdout == ""
        assert stderr == ""

    # Codex self-test works for the codex agent argument.
    code, stdout, stderr = _run_main(["codex", "--self-test"], "")
    assert code == 0 and stdout == "" and stderr == ""

    # Malformed input exits 1 (non-blocking) with stderr only.
    for bad_input in ("", "{not json", "[]", json.dumps({"hook_event_name": "Stop"})):
        code, stdout, stderr = _run_main(["codex"], bad_input)
        assert code == 1
        assert stdout == ""
        assert "Traceback" not in stderr
        assert "memsync-hook:" in stderr
