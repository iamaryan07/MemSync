"""Administration commands: memories, jobs, conflicts, consolidation, context.

Every command calls the same services as the HTTP API and MCP server; this
module only parses options and formats results.
"""

from __future__ import annotations

import time
import uuid
from typing import Optional

import typer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import InvalidDataError
from app.schemas.conflict import ConflictResolutionAction, ConflictStatus
from app.schemas.memory import MemoryCategory, MemoryRead, MemoryStatus, MemoryType
from app.schemas.processing_job import ProcessingJobStatus
from app.providers import embedding
from app.services import (
    conflict_llm_service,
    conflict_service,
    consolidation_service,
    context_service,
    embedding_service,
    extraction_service,
    lifecycle_service,
    management_service,
    memory_service,
    project_service,
    worker_service,
)
from memsync_cli.common import clean, load_settings, one_line, run, run_in_project

_ACTOR = "cli"


def _group(name: str, help_text: str) -> typer.Typer:
    return typer.Typer(name=name, help=help_text, no_args_is_help=True)


memory_app = _group("memory", "Inspect and administer project memories.")
jobs_app = _group("jobs", "Inspect and run queued background processing.")
conflicts_app = _group("conflicts", "Detect, inspect and resolve memory conflicts.")
consolidate_app = _group("consolidate", "Merge memories that state the same knowledge.")
context_app = _group("context", "Inspect the context assembled for agents.")


def register_admin_commands(app: typer.Typer) -> None:
    for group in (memory_app, jobs_app, conflicts_app, consolidate_app, context_app):
        app.add_typer(group)
    app.command("worker")(worker_command)


def _project_option() -> Optional[uuid.UUID]:
    return typer.Option(
        None,
        "--project",
        "-p",
        help="Project ID (defaults to the current directory's project).",
    )


def _counts(values: dict) -> str:
    return (
        ", ".join(f"{getattr(k, 'value', k)}={v}" for k, v in values.items()) or "none"
    )


def _memory_line(memory: MemoryRead) -> str:
    return (
        f"{memory.id}  {memory.status.value:<10}  {memory.category.value:<8}  "
        f"v{memory.version:<3} {one_line(memory.title, 60)}"
    )


# --- memory ---------------------------------------------------------------


@memory_app.command("stats")
def memory_stats(project: Optional[uuid.UUID] = _project_option()) -> None:
    """Show memory, conflict, retention and job totals for a project."""
    stats = run_in_project(project, management_service.get_memory_stats)
    typer.echo(f"Project: {stats.project_id} (revision {stats.memory_revision})")
    typer.echo(f"Memories: {stats.total}")
    typer.echo(f"  By status:   {_counts(stats.by_status)}")
    typer.echo(f"  By category: {_counts(stats.by_category)}")
    typer.echo(f"  By type:     {_counts(stats.by_type)}")
    typer.echo(f"  Embeddings:  {_counts(stats.embedded)}")
    typer.echo(f"Open conflicts: {stats.open_conflicts}")
    typer.echo(
        f"Deleted and retained: {stats.deleted_retained} "
        f"({stats.purge_eligible} eligible for purge)"
    )
    typer.echo(f"Processing jobs: {_counts(stats.jobs)}")


@memory_app.command("list")
def memory_list(
    project: Optional[uuid.UUID] = _project_option(),
    status: Optional[list[MemoryStatus]] = typer.Option(
        None, "--status", help="Filter by status; repeatable."
    ),
    category: Optional[list[MemoryCategory]] = typer.Option(
        None, "--category", help="Filter by category; repeatable."
    ),
    memory_type: Optional[list[MemoryType]] = typer.Option(
        None, "--type", help="Filter by memory type; repeatable."
    ),
    limit: int = typer.Option(20, "--limit", min=1, max=100),
    offset: int = typer.Option(0, "--offset", min=0),
) -> None:
    """List memories of every status, most recently updated first."""

    async def _list(session: AsyncSession, project_id: uuid.UUID):
        return await management_service.list_project_memories(
            session,
            project_id,
            statuses=status or None,
            categories=category or None,
            memory_types=memory_type or None,
            limit=limit,
            offset=offset,
        )

    page = run_in_project(project, _list)
    if not page.items:
        typer.echo(f"No matching memories ({page.total} total).")
        return
    for memory in page.items:
        typer.echo(_memory_line(memory))
    typer.echo(
        f"Showing {page.offset + 1}-{page.offset + len(page.items)} of {page.total}."
    )


@memory_app.command("show")
def memory_show(
    memory_id: uuid.UUID,
    project: Optional[uuid.UUID] = _project_option(),
) -> None:
    """Show one memory with its provenance, history and conflicts."""

    async def _show(session: AsyncSession, project_id: uuid.UUID):
        return await management_service.get_memory_details(
            session, project_id, memory_id
        )

    detail = run_in_project(project, _show)
    memory = detail.memory
    typer.echo(f"ID:         {memory.id}")
    typer.echo(f"Title:      {one_line(memory.title, 500)}")
    typer.echo(f"Status:     {memory.status.value} (version {memory.version})")
    typer.echo(f"Category:   {memory.category.value} / {memory.memory_type.value}")
    typer.echo(
        f"Origin:     {memory.extraction_method.value}, "
        f"confidence {memory.confidence:.2f}, importance {memory.importance:.2f}, "
        f"agent {memory.source_agent or '-'}"
    )
    typer.echo(f"Content:\n{clean(memory.content)}")
    typer.echo(f"Evidence ({len(detail.evidence)}):")
    for row in detail.evidence:
        typer.echo(
            f"  {row.evidence_type}  event={row.event_id or '-'}  "
            f"{one_line(row.quote or '')}"
        )
    typer.echo(f"Versions ({len(detail.versions)}):")
    for version in detail.versions:
        typer.echo(f"  v{version.version}  {one_line(version.title)}")
    typer.echo(f"Transitions ({len(detail.transitions)}):")
    for item in detail.transitions:
        typer.echo(
            f"  {item.action}: {item.from_status.value if item.from_status else '-'}"
            f" -> {item.to_status.value if item.to_status else '-'}"
        )
    typer.echo(f"Conflicts ({len(detail.conflicts)}):")
    for conflict in detail.conflicts:
        typer.echo(f"  {conflict.id}  {conflict.status.value}")


def _transition(
    memory_ids: list[uuid.UUID], project: Optional[uuid.UUID], to: MemoryStatus
) -> None:
    async def _apply(session: AsyncSession, project_id: uuid.UUID):
        # Check every ID first, so a typo changes nothing.
        for memory_id in memory_ids:
            memory = await management_service.require_project_memory(
                session, project_id, memory_id
            )
            lifecycle_service.validate_transition(memory.status, to)
        return [
            await management_service.transition_project_memory(
                session, project_id, memory_id, to, actor=_ACTOR
            )
            for memory_id in memory_ids
        ]

    for result in run_in_project(project, _apply):
        typer.echo(_memory_line(result.memory))


@memory_app.command("approve")
def memory_approve(
    memory_ids: list[uuid.UUID],
    project: Optional[uuid.UUID] = _project_option(),
) -> None:
    """Activate reviewed candidates (list them with `list --status candidate`)."""
    _transition(memory_ids, project, MemoryStatus.ACTIVE)


@memory_app.command("reject")
def memory_reject(
    memory_ids: list[uuid.UUID],
    project: Optional[uuid.UUID] = _project_option(),
) -> None:
    """Expire unwanted candidates; they are retained, not retrieved."""
    _transition(memory_ids, project, MemoryStatus.EXPIRED)


@memory_app.command("embed")
def memory_embed(
    project: Optional[uuid.UUID] = _project_option(),
    limit: int = typer.Option(
        100, "--limit", min=1, max=embedding_service.MAX_BACKFILL_LIMIT
    ),
) -> None:
    """Embed memories that lack a vector for the configured provider."""

    async def _embed(session: AsyncSession, project_id: uuid.UUID):
        if embedding.build_embedding_provider(load_settings()) is None:
            raise InvalidDataError(
                "No embedding provider is configured "
                "(MEMSYNC_EMBEDDING_PROVIDER)."
            )
        return await embedding_service.embed_pending_memories(
            session, project_id, limit=limit
        )

    result = run_in_project(project, _embed)
    typer.echo(
        f"Embedded {result.embedded}, skipped {result.skipped}, "
        f"failed {result.failed}."
    )
    if result.error:
        typer.echo(f"Error: {one_line(result.error, 300)}", err=True)
        raise typer.Exit(code=1)


@memory_app.command("delete")
def memory_delete(
    memory_id: uuid.UUID,
    project: Optional[uuid.UUID] = _project_option(),
    reason: Optional[str] = typer.Option(None, "--reason"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """Delete a memory: hidden at once, retained until it is purged."""
    if not yes:
        typer.confirm(f"Delete memory {memory_id}?", abort=True)

    async def _delete(session: AsyncSession, project_id: uuid.UUID):
        await management_service.require_project_memory(session, project_id, memory_id)
        await memory_service.delete_memory(
            session, memory_id, actor=_ACTOR, reason=reason
        )

    run_in_project(project, _delete)
    typer.echo(f"Deleted memory {memory_id} (see `memsync memory deleted`).")


@memory_app.command("deleted")
def memory_deleted(
    project: Optional[uuid.UUID] = _project_option(),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
) -> None:
    """Show deleted memories awaiting purge (never their content)."""

    async def _status(session: AsyncSession, project_id: uuid.UUID):
        return await management_service.get_retention_status(
            session, project_id, limit=limit
        )

    retention = run_in_project(project, _status)
    if not retention.deleted:
        typer.echo("No deleted memories are retained.")
        return
    for record in retention.deleted:
        purge_after = record.purge_after.isoformat() if record.purge_after else "-"
        typer.echo(
            f"{record.memory_id}  deleted={record.deleted_at.isoformat()}  "
            f"purge_after={purge_after}  "
            f"eligible={'yes' if record.purge_eligible else 'no'}"
        )


@memory_app.command("expire")
def memory_expire(
    project: Optional[uuid.UUID] = _project_option(),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report without changing."),
    limit: int = typer.Option(1000, "--limit", min=1, max=10000),
) -> None:
    """Apply the expiration policy to due memories (they are retained)."""

    async def _expire(session: AsyncSession, project_id: uuid.UUID):
        return await lifecycle_service.expire_due_memories(
            session,
            project_id=project_id,
            limit=limit,
            actor=_ACTOR,
            dry_run=dry_run,
        )

    result = run_in_project(project, _expire)
    verb = "would expire" if result.dry_run else "expired"
    typer.echo(f"{result.expired_count} memories {verb}.")
    for memory_id in result.expired_memory_ids:
        typer.echo(f"  {memory_id}")


@memory_app.command("purge")
def memory_purge(
    memory_id: Optional[uuid.UUID] = typer.Argument(
        None, help="One deleted memory (default: every eligible one)."
    ),
    project: Optional[uuid.UUID] = _project_option(),
    reason: Optional[str] = typer.Option(None, "--reason"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """Permanently remove deleted memories whose retention window has passed."""

    async def _project_id(session: AsyncSession, project_id: uuid.UUID):
        return project_id

    # Resolve once so the confirmed project is the purged project.
    project_id = run_in_project(project, _project_id)
    if not yes:
        target = f"memory {memory_id}" if memory_id else "all eligible deleted memories"
        typer.confirm(
            f"Permanently purge {target} of project {project_id}? "
            "This cannot be undone.",
            abort=True,
        )

    async def _purge(session: AsyncSession) -> list[uuid.UUID]:
        if memory_id is not None:
            await management_service.purge_project_memory(
                session, project_id, memory_id, actor=_ACTOR, reason=reason
            )
            return [memory_id]
        result = await lifecycle_service.purge_eligible_memories(
            session, project_id=project_id, actor=_ACTOR, reason=reason
        )
        return list(result.purged_memory_ids)

    purged = run(_purge)
    typer.echo(f"Purged {len(purged)} memories.")
    for item in purged:
        typer.echo(f"  {item}")


# --- jobs -----------------------------------------------------------------


@jobs_app.command("status")
def jobs_status(
    project: Optional[uuid.UUID] = _project_option(),
    status: Optional[ProcessingJobStatus] = typer.Option(None, "--status"),
    limit: int = typer.Option(20, "--limit", min=1, max=100),
) -> None:
    """Show processing job totals and recent jobs of a project."""

    async def _status(session: AsyncSession, project_id: uuid.UUID):
        return await management_service.get_processing_status(
            session, project_id, status=status, limit=limit
        )

    processing = run_in_project(project, _status)
    typer.echo(f"Jobs: {_counts(processing.counts)}")
    for job in processing.jobs:
        typer.echo(
            f"{job.id}  {job.status.value:<10}  {job.job_type:<20}  "
            f"attempts {job.attempts}/{job.max_attempts}"
        )
        if job.last_error:
            typer.echo(f"  last error: {one_line(job.last_error, 200)}")


@jobs_app.command("process")
def jobs_process(
    limit: int = typer.Option(
        20,
        "--limit",
        min=1,
        max=extraction_service.MAX_PENDING_JOB_LIMIT,
        help="Maximum jobs of each kind to process.",
    ),
    project: Optional[uuid.UUID] = typer.Option(
        None, "--project", "-p", help="Only this project (default: all projects)."
    ),
) -> None:
    """Process queued extraction jobs, including optional LLM extraction."""

    async def _process(session: AsyncSession):
        settings = load_settings()
        if project is not None:
            await project_service.get_project(session, project)
        deterministic = await extraction_service.process_pending_jobs(
            session, "cli-worker", project_id=project, limit=limit, settings=settings
        )
        llm = None
        # Without a provider, queued LLM jobs are left pending.
        if extraction_service.should_enqueue_llm_extraction(settings):
            llm = await extraction_service.process_pending_llm_jobs(
                session, "cli-worker", project_id=project, limit=limit, settings=settings
            )
        created = list(deterministic.created_memory_ids)
        if llm is not None:
            created += llm.created_memory_ids
        await embedding_service.embed_memories_best_effort(session, created)
        return deterministic, llm

    deterministic, llm = run(_process)
    for label, result in (("Extraction", deterministic), ("LLM extraction", llm)):
        if result is None:
            typer.echo(f"{label}: no provider configured.")
            continue
        typer.echo(
            f"{label}: {result.completed_count} completed, "
            f"{result.failed_count} failed, {result.created_count} memories created."
        )


# --- conflicts ------------------------------------------------------------


@conflicts_app.command("list")
def conflicts_list(
    project: Optional[uuid.UUID] = _project_option(),
    status: Optional[ConflictStatus] = typer.Option(
        None, "--status", help="`disputed` lists the open conflicts."
    ),
    memory: Optional[uuid.UUID] = typer.Option(None, "--memory"),
    limit: int = typer.Option(20, "--limit", min=1, max=conflict_service.MAX_LIST_LIMIT),
    offset: int = typer.Option(0, "--offset", min=0),
) -> None:
    """List conflicts, newest first."""

    async def _list(session: AsyncSession, project_id: uuid.UUID):
        return await management_service.list_project_conflicts(
            session,
            project_id,
            status=status,
            memory_id=memory,
            limit=limit,
            offset=offset,
        )

    listing = run_in_project(project, _list)
    if not listing.conflicts:
        typer.echo("No matching conflicts.")
        return
    for conflict in listing.conflicts:
        typer.echo(
            f"{conflict.id}  {conflict.status.value:<9}  "
            f"{conflict.conflict_type.value:<13}  {one_line(conflict.reason or '')}"
        )


@conflicts_app.command("show")
def conflicts_show(
    conflict_id: uuid.UUID,
    project: Optional[uuid.UUID] = _project_option(),
) -> None:
    """Show both sides of a conflict and their provenance."""

    async def _show(session: AsyncSession, project_id: uuid.UUID):
        return await conflict_service.inspect_conflict(
            session, conflict_id, project_id=project_id
        )

    detail = run_in_project(project, _show)
    conflict = detail.conflict
    typer.echo(
        f"Conflict {conflict.id}: {conflict.status.value} "
        f"{conflict.conflict_type.value} (version {conflict.version})"
    )
    if conflict.reason:
        typer.echo(f"Reason: {one_line(conflict.reason, 500)}")
    if conflict.resolution:
        typer.echo(f"Resolution: {conflict.resolution.value}")
    for label, memory, provenance in (
        ("Older", detail.older_memory, detail.older_provenance),
        ("Newer", detail.newer_memory, detail.newer_provenance),
    ):
        typer.echo(f"\n{label}: {_memory_line(memory)}")
        typer.echo(
            f"  evidence={provenance.evidence_count}  "
            f"verification={provenance.verification_level}"
        )
        typer.echo(clean(memory.content))


@conflicts_app.command("detect")
def conflicts_detect(
    project: Optional[uuid.UUID] = _project_option(),
    memory: Optional[uuid.UUID] = typer.Option(None, "--memory"),
    auto_resolve: bool = typer.Option(
        True, "--auto-resolve/--no-auto-resolve", help="Resolve verified changes."
    ),
    llm: bool = typer.Option(
        False, "--llm", help="Also ask the LLM about reworded contradictions."
    ),
) -> None:
    """Detect contradicting memories."""

    async def _detect(session: AsyncSession, project_id: uuid.UUID):
        return await conflict_service.detect_conflicts(
            session, project_id, memory_id=memory, auto_resolve=auto_resolve
        )

    result = run_in_project(project, _detect)
    typer.echo(
        f"Conflicts: {result.created_count} new, {result.existing_count} known, "
        f"{result.resolved_count} resolved, {result.disputed_count} disputed."
    )
    for conflict in result.conflicts:
        typer.echo(f"  {conflict.id}  {conflict.status.value}")
    if not llm:
        return

    async def _detect_llm(session: AsyncSession, project_id: uuid.UUID):
        return await conflict_llm_service.detect_conflicts_with_llm(
            session, project_id
        )

    found = run_in_project(project, _detect_llm)
    typer.echo(
        f"LLM: {found.checked_pairs} pairs checked, "
        f"{len(found.conflicts)} conflicts recorded, {len(found.errors)} errors."
    )
    for conflict in found.conflicts:
        typer.echo(f"  {conflict.id}  {one_line(conflict.reason or '')}")


@conflicts_app.command("analyze")
def conflicts_analyze(
    conflict_id: uuid.UUID,
    project: Optional[uuid.UUID] = _project_option(),
) -> None:
    """Get the LLM's advisory opinion on a conflict (changes nothing)."""

    async def _analyze(session: AsyncSession, project_id: uuid.UUID):
        return await conflict_llm_service.analyze_conflict_with_llm(
            session, conflict_id, project_id=project_id
        )

    result = run_in_project(project, _analyze)
    if result.proposal is None:
        typer.echo(f"No usable analysis: {one_line(result.validation_error, 300)}")
        raise typer.Exit(code=1)
    proposal = result.proposal
    typer.echo(f"Recommendation: {proposal.recommendation.value}")
    typer.echo(f"Confidence: {proposal.confidence:.2f} (advisory)")
    typer.echo(f"Reason: {one_line(proposal.reason, 500)}")


@conflicts_app.command("resolve")
def conflicts_resolve(
    conflict_id: uuid.UUID,
    action: ConflictResolutionAction = typer.Argument(...),
    project: Optional[uuid.UUID] = _project_option(),
    expected_version: Optional[int] = typer.Option(
        None, "--expected-version", min=1, help="Conflict version you reviewed."
    ),
    expected_older_version: Optional[int] = typer.Option(
        None, "--expected-older-version", min=1
    ),
    expected_newer_version: Optional[int] = typer.Option(
        None, "--expected-newer-version", min=1
    ),
    reason: Optional[str] = typer.Option(None, "--reason"),
) -> None:
    """Resolve an open conflict; both memories are preserved."""

    async def _resolve(session: AsyncSession, project_id: uuid.UUID):
        return await conflict_service.resolve_conflict(
            session,
            conflict_id,
            action,
            project_id=project_id,
            expected_version=expected_version,
            expected_older_version=expected_older_version,
            expected_newer_version=expected_newer_version,
            actor=_ACTOR,
            reason=reason,
        )

    result = run_in_project(project, _resolve)
    typer.echo(f"Conflict {result.conflict.id}: {result.conflict.status.value}")
    typer.echo(f"  Older: {_memory_line(result.older_memory)}")
    typer.echo(f"  Newer: {_memory_line(result.newer_memory)}")


# --- worker ---------------------------------------------------------------


def worker_command(
    project: Optional[uuid.UUID] = typer.Option(
        None, "--project", "-p", help="Only this project (default: all projects)."
    ),
    interval: int = typer.Option(
        60, "--interval", min=1, help="Seconds between cycles."
    ),
    once: bool = typer.Option(False, "--once", help="Run one cycle and exit."),
) -> None:
    """Run extraction (including LLM), embedding and expiration repeatedly."""

    async def _cycle(session: AsyncSession):
        if project is not None:
            await project_service.get_project(session, project)
        return await worker_service.run_cycle(
            session,
            project_id=project,
            worker_id=f"worker-{uuid.uuid4().hex[:12]}",
            settings=load_settings(),
        )

    try:
        while True:
            try:
                cycle = run(_cycle)
            except typer.Exit:
                # `run` already reported it; a long-running worker retries.
                if once:
                    raise
            else:
                typer.echo(
                    f"extracted={cycle.extracted} llm={cycle.llm_extracted} "
                    f"embedded={cycle.embedded} expired={cycle.expired} "
                    f"errors={len(cycle.errors)}"
                )
                for error in cycle.errors:
                    typer.echo(f"  {one_line(error, 300)}", err=True)
                if once:
                    if cycle.errors:
                        raise typer.Exit(code=1)
                    return
            time.sleep(interval)
    except KeyboardInterrupt:
        typer.echo("Worker stopped.")


# --- consolidation --------------------------------------------------------


@consolidate_app.command("candidates")
def consolidate_candidates(
    project: Optional[uuid.UUID] = _project_option(),
) -> None:
    """List groups that could be merged (read-only)."""

    async def _find(session: AsyncSession, project_id: uuid.UUID):
        return await management_service.get_consolidation_candidates(
            session, project_id
        )

    candidates = run_in_project(project, _find)
    if not candidates.groups:
        typer.echo("No consolidation candidates.")
        return
    for number, group in enumerate(candidates.groups, start=1):
        typer.echo(f"Group {number}: {group.category} / {group.memory_type}")
        for index, memory_id in enumerate(group.memory_ids):
            preview = group.previews[index] if index < len(group.previews) else ""
            typer.echo(
                f"  {memory_id}  v{group.versions[memory_id]}  {one_line(preview, 60)}"
            )


def _parse_expected(values: list[str]) -> dict[uuid.UUID, int]:
    expected: dict[uuid.UUID, int] = {}
    for value in values:
        memory_id, _, version = value.partition("=")
        try:
            expected[uuid.UUID(memory_id)] = int(version)
        except ValueError:
            raise InvalidDataError("--expected-version must be ID=VERSION.") from None
    return expected


@consolidate_app.command("merge")
def consolidate_merge(
    memory_ids: list[uuid.UUID] = typer.Argument(..., help="Memories to merge."),
    project: Optional[uuid.UUID] = _project_option(),
    expected_version: Optional[list[str]] = typer.Option(
        None, "--expected-version", help="ID=VERSION you reviewed; repeatable."
    ),
    reason: Optional[str] = typer.Option(None, "--reason"),
) -> None:
    """Merge the given compatible memories into one; originals are preserved."""

    async def _merge(session: AsyncSession, project_id: uuid.UUID):
        return await consolidation_service.consolidate_memories(
            session,
            project_id,
            memory_ids,
            expected_versions=_parse_expected(expected_version or []) or None,
            actor=_ACTOR,
            reason=reason,
        )

    result = run_in_project(project, _merge)
    typer.echo(f"Consolidated into {_memory_line(result.memory)}")
    typer.echo(
        f"  {len(result.original_memory_ids)} originals superseded, "
        f"{result.evidence_count} evidence records."
    )


@consolidate_app.command("run")
def consolidate_run(project: Optional[uuid.UUID] = _project_option()) -> None:
    """Merge every compatible group of a project."""

    async def _run(session: AsyncSession, project_id: uuid.UUID):
        return await consolidation_service.consolidate_project(
            session, project_id, actor=_ACTOR
        )

    result = run_in_project(project, _run)
    typer.echo(
        f"Consolidated {len(result.consolidated)} groups, "
        f"skipped {len(result.skipped)} that changed meanwhile."
    )
    for item in result.consolidated:
        typer.echo(f"  {_memory_line(item.memory)}")


# --- context --------------------------------------------------------------


@context_app.command("show")
def context_show(
    project: Optional[uuid.UUID] = _project_option(),
    query: Optional[str] = typer.Option(None, "--query", "-q", help="Current task."),
    token_budget: Optional[int] = typer.Option(
        None, "--token-budget", min=1, max=context_service.MAX_TOKEN_BUDGET
    ),
    max_chars: Optional[int] = typer.Option(None, "--max-chars", min=1),
    sources: bool = typer.Option(False, "--sources", help="List included records."),
) -> None:
    """Print the assembled, token-budgeted context of a project."""

    async def _assemble(session: AsyncSession, project_id: uuid.UUID):
        return await context_service.assemble_context(
            session,
            project_id,
            query,
            token_budget=token_budget,
            max_chars=max_chars,
        )

    context = run_in_project(project, _assemble)
    typer.echo(clean(context.text))
    typer.echo(
        f"\n-- {context.token_count}/{context.token_budget} tokens "
        f"({context.tokenizer}), {context.omitted} omitted"
    )
    if sources:
        for layer in context.layers:
            for item in layer.items:
                typer.echo(
                    f"  {layer.name.value}  {item.kind}  {item.id}"
                    f"  agent={item.source_agent or '-'}"
                )
