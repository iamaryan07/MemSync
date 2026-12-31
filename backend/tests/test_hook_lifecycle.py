"""Milestone 16: assembled context, deadlines and hook-triggered extraction."""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents import hooks
from app.agents.claude import ClaudeAdapter
from app.agents.claude_hook import main as hook_main
from app.agents.codex import CodexAdapter
from app.agents.hooks import hook_time_budget, process_hook, run_hook
from app.core.config import get_settings
from app.core.redaction import REDACTED
from app.database.connection import create_database_engine
from app.database.models import Event, Memory, ProcessingJob, Project
from app.schemas.event import EventCreate
from app.schemas.memory import MemoryCreate
from app.services import (
    context_service,
    event_service,
    extraction_service,
    memory_service,
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
ADAPTERS = [ClaudeAdapter, CodexAdapter]


def _payload(hook_name: str, cwd: Path, **extra):
    return {
        "hook_event_name": hook_name,
        "session_id": f"m16-{uuid.uuid5(uuid.NAMESPACE_URL, str(cwd)).hex[:16]}",
        "cwd": str(cwd),
        **extra,
    }


async def _start(session: AsyncSession, repo: Path, adapter=ClaudeAdapter):
    repo.mkdir(exist_ok=True)
    return await process_hook(
        adapter(), _payload("SessionStart", repo, source="startup"), session, now=NOW
    )


async def _backlog(session: AsyncSession, project_id: uuid.UUID, count: int) -> None:
    """Record decisions whose extraction jobs stay pending."""
    for index in range(count):
        await event_service.record_event(
            session,
            EventCreate(
                event_id=f"m16-{project_id}-{index}",
                project_id=project_id,
                agent="claude",
                event_type="decision_recorded",
                payload={"decision": f"Adopt convention number {index}"},
                timestamp=NOW,
            ),
            process_inline=False,
        )


async def _jobs(session: AsyncSession, project_id: uuid.UUID, status: str) -> int:
    rows = await session.scalars(
        select(ProcessingJob.id).where(
            ProcessingJob.project_id == project_id, ProcessingJob.status == status
        )
    )
    return len(rows.all())


async def _memories(session: AsyncSession, project_id: uuid.UUID) -> list[Memory]:
    rows = await session.scalars(
        select(Memory).where(Memory.project_id == project_id)
    )
    return list(rows.all())


@pytest.mark.parametrize("adapter", ADAPTERS)
async def test_session_start_injects_assembled_context_within_budget(
    db_session: AsyncSession, tmp_path: Path, adapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "ctx"
    start = await _start(db_session, repo, adapter)
    await memory_service.create_memory(
        db_session,
        MemoryCreate(
            project_id=start.project_id,
            title="Route layout",
            content="Mount routes under /api/v1",
            memory_type="architecture",
        ),
    )
    seen: dict[str, object] = {}
    real = context_service.assemble_context

    async def _spy(*args, **kwargs):
        seen.update(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(context_service, "assemble_context", _spy)
    monkeypatch.setenv("MEMSYNC_HOOK_CONTEXT_TOKEN_BUDGET", "90000")
    get_settings.cache_clear()
    try:
        outcome = await _start(db_session, repo, adapter)
    finally:
        get_settings.cache_clear()

    text = outcome.output["hookSpecificOutput"]["additionalContext"]
    assert "Project overview:" in text and "Route layout" in text
    assert len(text) <= hooks.HOOK_CONTEXT_MAX_CHARS
    assert seen["token_budget"] == hooks.HOOK_CONTEXT_TOKEN_CEILING


@pytest.mark.parametrize(
    ("agent", "hook_name", "expected"),
    [
        ("claude", "SessionStart", 8.0),
        ("claude", "SessionEnd", 8.0),
        ("codex", "Stop", 8.0),
        ("codex", "SessionEnd", 1.6),
        ("codex", "Unknown", 8.0),
    ],
)
def test_time_budget_stays_inside_the_installed_timeout(
    agent: str, hook_name: str, expected: float
) -> None:
    assert hook_time_budget(agent, hook_name) == pytest.approx(expected)


@pytest.mark.parametrize("adapter", ADAPTERS)
@pytest.mark.parametrize("hook_name", ["Stop", "SessionEnd"])
async def test_lifecycle_hooks_drain_the_extraction_backlog(
    db_session: AsyncSession, tmp_path: Path, adapter, hook_name: str
) -> None:
    repo = tmp_path / "drain"
    start = await _start(db_session, repo, adapter)
    await _backlog(db_session, start.project_id, 12)
    assert await _jobs(db_session, start.project_id, "pending") == 12

    await process_hook(
        adapter(),
        _payload(hook_name, repo),
        db_session,
        now=NOW,
        deadline=asyncio.get_running_loop().time() + 60,
    )

    assert await _jobs(db_session, start.project_id, "pending") == 0
    memories = await _memories(db_session, start.project_id)
    assert len(memories) == 12
    assert {memory.status for memory in memories} == {"candidate"}


async def test_other_hooks_process_only_a_small_batch(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "batch"
    start = await _start(db_session, repo)
    await _backlog(db_session, start.project_id, 12)

    await process_hook(
        ClaudeAdapter(),
        _payload(
            "PostToolUse",
            repo,
            tool_name="Write",
            tool_input={"file_path": "a.py"},
            tool_use_id="t1",
        ),
        db_session,
        now=NOW,
    )

    assert await _jobs(db_session, start.project_id, "pending") == (
        13 - extraction_service.DEFAULT_PENDING_JOB_LIMIT
    )


async def test_hook_never_runs_llm_jobs(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        extraction_service, "should_enqueue_llm_extraction", lambda: True
    )

    async def _forbidden(*args, **kwargs):
        raise AssertionError("LLM processing must not run inside a hook")

    monkeypatch.setattr(extraction_service, "process_pending_llm_jobs", _forbidden)
    repo = tmp_path / "llm"
    start = await _start(db_session, repo)
    await process_hook(ClaudeAdapter(), _payload("Stop", repo), db_session, now=NOW)

    pending = await db_session.scalars(
        select(ProcessingJob.job_type).where(
            ProcessingJob.project_id == start.project_id,
            ProcessingJob.status == "pending",
        )
    )
    assert set(pending.all()) == {extraction_service.LLM_EXTRACTION_JOB_TYPE}


async def test_expired_deadline_records_events_and_leaves_jobs_queued(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "late"
    start = await _start(db_session, repo)
    loop = asyncio.get_running_loop()

    outcome = await process_hook(
        ClaudeAdapter(),
        _payload("Stop", repo),
        db_session,
        now=NOW,
        deadline=loop.time(),
    )

    assert len(outcome.created_event_ids) == 1
    assert await _jobs(db_session, start.project_id, "pending") == 1


async def test_extraction_stops_claiming_when_its_time_is_used(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    start = await _start(db_session, tmp_path / "budget")
    await _backlog(db_session, start.project_id, 3)

    result = await extraction_service.process_pending_jobs(
        db_session,
        "m16-worker",
        project_id=start.project_id,
        time_budget_seconds=0,
    )

    assert result.claimed_count == 0
    assert await _jobs(db_session, start.project_id, "pending") == 3


async def test_failures_do_not_stop_context_or_capture(
    db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    async def _boom(*args, **kwargs):
        raise RuntimeError("postgresql://memsync:supersecret@db/memsync")

    monkeypatch.setattr(context_service, "assemble_context", _boom)
    monkeypatch.setattr(extraction_service, "run_inline_extraction", _boom)

    outcome = await _start(db_session, tmp_path / "broken")

    assert outcome.output is None
    assert len(outcome.created_event_ids) == 1
    assert await _jobs(db_session, outcome.project_id, "pending") == 1
    assert "Hook context unavailable" in caplog.text
    assert "Hook extraction deferred (RuntimeError)" in caplog.text
    assert "supersecret" not in caplog.text


async def test_tool_failures_keep_a_short_redacted_excerpt(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "errors"
    start = await _start(db_session, repo)
    output = "\n".join(
        [
            "Exit code 1",
            *(f"collected line {index}" for index in range(200)),
            "-----BEGIN RSA PRIVATE KEY-----",
            "MIIEowIBAAKCAQEA0privatekeybody",
            "-----END RSA PRIVATE KEY-----",
            "AssertionError: boom",
        ]
    )

    await process_hook(
        ClaudeAdapter(),
        _payload(
            "PostToolUseFailure",
            repo,
            tool_name="Bash",
            tool_use_id="t-fail",
            error=output,
        ),
        db_session,
        now=NOW,
    )

    event = await db_session.scalar(
        select(Event).where(
            Event.project_id == start.project_id,
            Event.event_type == "error_encountered",
        )
    )
    error = event.payload["error"]
    assert error.startswith("Exit code 1")
    assert error.endswith("AssertionError: boom")
    assert len(error.splitlines()) <= 5
    assert REDACTED in error
    assert "collected line 5\n" not in error
    assert "privatekeybody" not in error


@pytest.fixture
def committed_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_database_url: str
) -> Iterator[Path]:
    """Real engine and commits, as in a hook process; projects are removed after."""
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", test_database_url)
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "missing.env"))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()
    _query(
        test_database_url,
        delete(Project).where(Project.root_path.startswith(str(tmp_path))),
    )


def _query(url: str, statement) -> list:
    async def _run() -> list:
        engine = create_database_engine(url, pool_size=1, max_overflow=0)
        try:
            async with async_sessionmaker(engine)() as session:
                result = await session.execute(statement)
                rows = list(result.all()) if statement.is_select else []
                await session.commit()
                return rows
        finally:
            await engine.dispose()

    return asyncio.run(_run())


def test_slow_extraction_is_cancelled_without_failing_the_hook(
    committed_env: Path, test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = committed_env / "slow"
    repo.mkdir()

    async def _slow(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(extraction_service, "process_group", _slow)
    started = datetime.now(timezone.utc)

    outcome = run_hook(CodexAdapter(), _payload("Stop", repo), timeout=1.5)

    assert (datetime.now(timezone.utc) - started).total_seconds() < 5
    assert len(outcome.created_event_ids) == 1
    jobs = _query(
        test_database_url,
        select(ProcessingJob.status).where(
            ProcessingJob.project_id == outcome.project_id
        ),
    )
    # Claimed but unfinished: the expired lease makes it claimable again.
    assert [row.status for row in jobs] == ["processing"]


def test_hook_command_extracts_on_stop_with_quiet_output(
    committed_env: Path, test_database_url: str
) -> None:
    repo = committed_env / "cli"
    repo.mkdir()
    adapter_payload = _payload("SessionStart", repo, source="startup")
    project_id = run_hook(ClaudeAdapter(), adapter_payload).project_id

    async def _seed() -> None:
        engine = create_database_engine(test_database_url, pool_size=1, max_overflow=0)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                await _backlog(session, project_id, 3)
        finally:
            await engine.dispose()

    asyncio.run(_seed())
    stdout, stderr = io.StringIO(), io.StringIO()

    code = hook_main(
        ["claude"],
        stdin=io.StringIO(json.dumps(_payload("Stop", repo))),
        stdout=stdout,
        stderr=stderr,
    )

    assert (code, stdout.getvalue(), stderr.getvalue()) == (0, "", "")
    created = _query(
        test_database_url,
        select(Memory.id).where(Memory.project_id == project_id),
    )
    assert len(created) == 3
