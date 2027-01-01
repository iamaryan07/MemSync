"""CLI administration and diagnostics (Milestone 14) on real PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from app.core.config import get_settings
from app.database.connection import create_database_engine
from app.database.models import Memory, Project
from app.schemas.event import EventCreate, EventType
from app.schemas.memory import MemoryCreate, MemoryStatus, MemoryType
from app.schemas.processing_job import ProcessingJobCreate
from app.schemas.project import ProjectCreate
from app.services import (
    conflict_service,
    diagnostics_service,
    event_service,
    extraction_service,
    memory_service,
    processing_job_service,
    project_service,
)
from memsync_cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def cli_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, test_database_url: str
) -> Iterator[None]:
    monkeypatch.setenv("MEMSYNC_DATABASE_URL", test_database_url)
    monkeypatch.setenv("MEMSYNC_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("MEMSYNC_ENV_FILE", str(tmp_path / "memsync.env"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def db(test_database_url: str) -> Callable[[Callable[[AsyncSession], Awaitable]], Any]:
    """Run a coroutine against the committed test database."""

    def _run(operation: Callable[[AsyncSession], Awaitable]) -> Any:
        async def _inner() -> Any:
            engine = create_database_engine(
                test_database_url, pool_size=1, max_overflow=0
            )
            factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
            try:
                async with factory() as session:
                    return await operation(session)
            finally:
                await engine.dispose()

        return asyncio.run(_inner())

    return _run


@pytest.fixture
def make_project(db, tmp_path: Path) -> Iterator[Callable[..., uuid.UUID]]:
    created: list[uuid.UUID] = []

    def _make(root: Path | None = None) -> uuid.UUID:
        async def _create(session: AsyncSession) -> uuid.UUID:
            project = await project_service.create_project(
                session,
                ProjectCreate(
                    name="cli-admin",
                    root_path=str(root or tmp_path / uuid.uuid4().hex),
                ),
            )
            return project.id

        created.append(db(_create))
        return created[-1]

    yield _make

    async def _cleanup(session: AsyncSession) -> None:
        await session.execute(delete(Project).where(Project.id.in_(created)))
        await session.commit()

    db(_cleanup)


def _save(db, project: uuid.UUID, content: str, kind=MemoryType.NOTE) -> uuid.UUID:
    async def _create(session: AsyncSession) -> uuid.UUID:
        memory = await memory_service.create_memory(
            session,
            MemoryCreate(
                project_id=project, title=content[:60], content=content, memory_type=kind
            ),
        )
        return memory.id

    return db(_create)


def _ok(*args: object, **kwargs: Any) -> str:
    result = runner.invoke(app, [str(arg) for arg in args], **kwargs)
    assert result.exit_code == 0, result.output
    return result.output


def _error(*args: object, **kwargs: Any) -> str:
    result = runner.invoke(app, [str(arg) for arg in args], **kwargs)
    assert result.exit_code != 0, result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    return result.output


def test_stats_list_and_show(db, make_project) -> None:
    project = make_project()
    note = _save(db, project, "The API uses FastAPI")
    task = _save(db, project, "Finish the CLI", MemoryType.TASK)

    stats = _ok("memory", "stats", "-p", project)
    assert "Memories: 2" in stats
    assert "active=2" in stats
    assert "semantic=1, working=1" in stats or "working=1" in stats
    assert "Open conflicts: 0" in stats

    listed = _ok("memory", "list", "-p", project, "--category", "working")
    assert str(task) in listed and str(note) not in listed
    listed = _ok("memory", "list", "-p", project, "--type", "note")
    assert str(note) in listed and str(task) not in listed
    assert "No matching memories" in _ok(
        "memory", "list", "-p", project, "--status", "disputed"
    )
    paged = _ok("memory", "list", "-p", project, "--limit", 1, "--offset", 1)
    assert "Showing 2-2 of 2" in paged

    shown = _ok("memory", "show", note, "-p", project)
    assert "The API uses FastAPI" in shown and "Versions (1)" in shown


def test_project_defaults_to_current_directory(
    db, make_project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    assert "not a registered project" in _error("memory", "stats")
    make_project(root.resolve())
    assert "Memories: 0" in _ok("memory", "stats")


def test_project_isolation_and_errors(db, make_project) -> None:
    project, other = make_project(), make_project()
    memory = _save(db, project, "Private to one project")

    for command in (("memory", "show"), ("memory", "delete"), ("memory", "purge")):
        output = _error(*command, memory, "-p", other, *(["-y"] if command[1] != "show" else []))
        assert "not found" in output
    assert "not found" in _error("memory", "stats", "-p", uuid.uuid4())
    _error("memory", "list", "-p", "not-a-uuid")
    _error("memory", "list", "-p", project, "--status", "bogus")
    assert "Memories: 1" in _ok("memory", "stats", "-p", project)


def test_control_characters_are_not_printed(db, make_project) -> None:
    project = make_project()
    memory = _save(db, project, "evil \x1b]0;owned\x07 title")
    assert "\x1b" not in _ok("memory", "show", memory, "-p", project, color=True)
    assert "\x07" not in _ok("memory", "list", "-p", project, color=True)


def test_delete_retention_and_purge(db, make_project) -> None:
    project = make_project()
    memory = _save(db, project, "Soon removed")

    _error("memory", "delete", memory, "-p", project, input="n\n")
    assert "Memories: 1" in _ok("memory", "stats", "-p", project)
    _ok("memory", "delete", memory, "-p", project, input="y\n")

    retained = _ok("memory", "deleted", "-p", project)
    assert str(memory) in retained and "eligible=no" in retained
    assert "Soon removed" not in retained
    assert "Purged 0" in _ok("memory", "purge", "-p", project, "-y")
    assert "Error" in _error("memory", "purge", memory, "-p", project, "-y")

    async def _elapse(session: AsyncSession) -> None:
        await session.execute(
            update(Memory)
            .where(Memory.id == memory)
            .values(purge_after=text("now() - interval '1 day'"))
        )
        await session.commit()

    db(_elapse)
    assert "1 eligible for purge" in _ok("memory", "stats", "-p", project)
    _error("memory", "purge", "-p", project, input="n\n")
    assert "Purged 1" in _ok("memory", "purge", "-p", project, input="y\n")
    assert "No deleted memories" in _ok("memory", "deleted", "-p", project)


def test_expire(db, make_project) -> None:
    project = make_project()
    memory = _save(db, project, "Temporary work item", MemoryType.TASK)

    async def _age(session: AsyncSession) -> None:
        await session.execute(
            update(Memory)
            .where(Memory.id == memory)
            .values(updated_at=text("now() - interval '30 days'"), importance=0.1)
        )
        await session.commit()

    db(_age)
    assert "1 memories would expire" in _ok(
        "memory", "expire", "-p", project, "--dry-run"
    )
    assert "active=1" in _ok("memory", "stats", "-p", project)
    assert "1 memories expired" in _ok("memory", "expire", "-p", project)
    assert "expired=1" in _ok("memory", "stats", "-p", project)


def test_jobs_status_and_scoped_processing(
    db, make_project, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_inline(*args: object, **kwargs: object) -> None:
        return None

    # Keep the jobs queued so the CLI is what processes them.
    monkeypatch.setattr(extraction_service, "run_inline_extraction", _no_inline)
    project, other = make_project(), make_project()

    def _enqueue(target: uuid.UUID) -> None:
        async def _record(session: AsyncSession) -> None:
            await event_service.record_event(
                session,
                EventCreate(
                    event_id=uuid.uuid4().hex,
                    project_id=target,
                    agent="codex",
                    event_type=EventType.DECISION_RECORDED,
                    payload={"decision": f"Use PostgreSQL for storage {target}"},
                    timestamp=datetime.now(timezone.utc),
                ),
            )

        db(_record)

    _enqueue(project)
    _enqueue(other)
    assert "pending=1" in _ok("jobs", "status", "-p", project)
    output = _ok("jobs", "process", "-p", project)
    assert "Extraction: 1 completed, 0 failed, 1 memories created." in output
    assert "LLM extraction: no provider configured." in output
    assert "completed=1" in _ok("jobs", "status", "-p", project)
    assert "pending=1" in _ok("jobs", "status", "-p", other)
    assert "not found" in _error("jobs", "process", "-p", uuid.uuid4())


def _conflict(db, project: uuid.UUID) -> uuid.UUID:
    _save(db, project, "The project uses PostgreSQL for storage", MemoryType.DECISION)
    _save(db, project, "The project uses MongoDB for storage", MemoryType.DECISION)

    async def _list(session: AsyncSession) -> uuid.UUID:
        conflicts = await conflict_service.list_conflicts(session, project)
        assert len(conflicts) == 1
        return conflicts[0].id

    return db(_list)


def test_conflict_workflow(db, make_project) -> None:
    project = make_project()
    conflict = _conflict(db, project)

    assert str(conflict) in _ok("conflicts", "list", "-p", project, "--status", "disputed")
    assert "Conflicts: 0 new" in _ok("conflicts", "detect", "-p", project)
    assert "disputed=2" in _ok("memory", "stats", "-p", project)
    shown = _ok("conflicts", "show", conflict, "-p", project)
    assert "PostgreSQL" in shown and "MongoDB" in shown

    stale = _error(
        "conflicts", "resolve", conflict, "supersede_older", "-p", project,
        "--expected-version", 99,
    )
    assert "version" in stale
    assert "not found" in _error(
        "conflicts", "resolve", conflict, "dismiss", "-p", make_project()
    )
    resolved = _ok("conflicts", "resolve", conflict, "supersede_older", "-p", project)
    assert "resolved" in resolved and "superseded" in resolved
    assert "No matching conflicts" in _ok(
        "conflicts", "list", "-p", project, "--status", "disputed"
    )


def test_consolidation_workflow(db, make_project) -> None:
    project = make_project()
    first = _save(db, project, "Run tests with uv run pytest", MemoryType.CONVENTION)
    second = _save(db, project, "Run tests with uv run pytest.", MemoryType.CONVENTION)

    candidates = _ok("consolidate", "candidates", "-p", project)
    assert str(first) in candidates and str(second) in candidates
    assert "ID=VERSION" in _error(
        "consolidate", "merge", first, second, "-p", project,
        "--expected-version", "nonsense",
    )
    _error(
        "consolidate", "merge", first, second, "-p", project,
        "--expected-version", f"{first}=9",
    )
    merged = _ok(
        "consolidate", "merge", first, second, "-p", project,
        "--expected-version", f"{first}=1",
    )
    assert "2 originals superseded" in merged
    assert "Consolidated 0 groups" in _ok("consolidate", "run", "-p", project)
    assert "No consolidation candidates" in _ok(
        "consolidate", "candidates", "-p", project
    )


def test_context_show(db, make_project) -> None:
    project = make_project()
    memory = _save(db, project, "Always use async SQLAlchemy", MemoryType.CONVENTION)
    output = _ok(
        "context", "show", "-p", project, "-q", "SQLAlchemy",
        "--token-budget", 500, "--sources",
    )
    assert "Always use async SQLAlchemy" in output
    assert "/500 tokens" in output and str(memory) in output
    _error("context", "show", "-p", project, "--token-budget", 0)


def test_unreachable_database_is_reported_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "MEMSYNC_DATABASE_URL",
        "postgresql+asyncpg://memsync:supersecret@127.0.0.1:1/memsync",
    )
    get_settings.cache_clear()
    for args in (("memory", "stats"), ("jobs", "process")):
        output = _error(*args)
        assert "docker compose" in output and "supersecret" not in output


@pytest.mark.parametrize(
    "args", [("memory", "stats"), ("jobs", "process"), ("status",), ("doctor",)]
)
def test_invalid_configuration_names_the_variable(
    monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...]
) -> None:
    monkeypatch.setenv("POSTGRES_PORT", "password=hunter2secret")
    get_settings.cache_clear()
    output = _error(*args)
    assert "POSTGRES_PORT" in output and "hunter2secret" not in output


def test_provider_and_policy_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    disabled = diagnostics_service.check_providers(settings)
    assert [c.level for c in disabled] == ["OK", "OK"]

    local = settings.model_copy(
        update={"llm_provider": "ollama", "llm_model": "llama3"}
    )
    assert diagnostics_service.check_providers(local)[0].level == "OK"
    remote = local.model_copy(update={"llm_base_url": "https://llm.example.com"})
    assert diagnostics_service.check_providers(remote)[0].level == "WARN"
    broken = local.model_copy(
        update={"llm_base_url": "http://user:hunter2@host", "embedding_provider": "x"}
    )
    checks = diagnostics_service.check_providers(broken)
    assert [c.level for c in checks] == ["FAIL", "FAIL"]
    assert all("hunter2" not in c.detail for c in checks)

    assert diagnostics_service.check_policies(settings).level == "OK"
    invalid = settings.model_copy(update={"working_memory_expiration_hours": -1})
    assert diagnostics_service.check_policies(invalid).level == "FAIL"


def test_doctor_and_status_report_providers_and_failed_jobs(
    db, make_project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = make_project()

    async def _fail_job(session: AsyncSession) -> None:
        await processing_job_service.enqueue_job(
            session,
            ProcessingJobCreate(project_id=project, job_type="extract_events"),
        )
        job = await processing_job_service.claim_next_job(
            session, "test", project_id=project
        )
        await processing_job_service.fail_job(
            session, job.id, job.lease_token, "boom", retryable=False
        )

    db(_fail_job)
    monkeypatch.setenv("MEMSYNC_EMBEDDING_PROVIDER", "unknown")
    get_settings.cache_clear()

    doctor = runner.invoke(app, ["doctor"])
    assert doctor.exit_code == 1, doctor.output
    assert "[OK] LLM provider: disabled" in doctor.output
    assert "[FAIL] Embedding provider" in doctor.output
    assert "[OK] Memory policies" in doctor.output
    assert "[WARN] Processing jobs" in doctor.output
    status = runner.invoke(app, ["status"])
    assert "LLM provider: disabled" in status.output
    assert "Embedding provider: [FAIL]" in status.output
    assert "boom" in _ok("jobs", "status", "-p", project, "--status", "failed")


def test_schema_from_another_version_is_explained(db) -> None:
    async def _set(session: AsyncSession, revision: str) -> str:
        previous = await session.scalar(text("SELECT version_num FROM alembic_version"))
        await session.execute(
            text("UPDATE alembic_version SET version_num = :v"), {"v": revision}
        )
        await session.commit()
        return previous

    head = db(lambda session: _set(session, "9999_future"))
    try:
        result = runner.invoke(app, ["db", "status"])
    finally:
        db(lambda session: _set(session, head))
    assert result.exit_code == 1
    assert "different MemSync version" in result.output


def test_approve_reject_and_worker(db, make_project) -> None:
    project = make_project()

    async def _record(session: AsyncSession) -> None:
        for text_ in ("Queue jobs in PostgreSQL", "Serve the API on loopback"):
            await event_service.record_event(
                session,
                EventCreate(
                    event_id=f"cli-{uuid.uuid4().hex}",
                    project_id=project,
                    agent="claude",
                    event_type=EventType.DECISION_RECORDED,
                    payload={"decision": text_},
                    timestamp=datetime.now(timezone.utc),
                ),
                process_inline=False,
            )

    db(_record)
    assert "extracted=2" in _ok("worker", "--once", "--project", project)

    async def _ids(session: AsyncSession) -> list[uuid.UUID]:
        rows = await session.execute(
            select(Memory.id).where(Memory.project_id == project)
        )
        return list(rows.scalars())

    first, second = db(_ids)
    # One unknown ID changes nothing.
    _error("memory", "approve", first, uuid.uuid4(), "--project", project)
    assert "candidate" in _ok("memory", "show", first, "--project", project)
    assert "active" in _ok("memory", "approve", first, "--project", project)
    assert "expired" in _ok("memory", "reject", second, "--project", project)
    assert "No embedding provider" in _error("memory", "embed", "--project", project)
