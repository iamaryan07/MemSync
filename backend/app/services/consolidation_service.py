"""Non-destructive, provenance-preserving memory consolidation (Milestone 9).

Consolidation creates a new memory from the best-verified original, unions the
originals' evidence onto it, links it with ``consolidated_from`` relations and
marks the originals ``superseded``. Original rows, versions, evidence and audit
history are never rewritten or removed.

Memories are merged only when their statements are provably the same, never
because they merely look alike. See :func:`incompatibility`.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.models import (
    Memory,
    MemoryConflict,
    MemoryEvidence,
    MemoryRelation,
    Project,
)
from app.schemas.consolidation import (
    ConsolidationGroup,
    ConsolidationResult,
    ProjectConsolidationResponse,
)
from app.schemas.memory import MemoryCategory, MemoryRead, MemoryStatus
from app.services import conflict_service, lifecycle_service
from app.services.project_service import get_project

logger = get_logger(__name__)

#: Relation recorded from the consolidated memory to each original.
CONSOLIDATED_FROM_RELATION = "consolidated_from"
CONSOLIDATION_ACTOR = "consolidation"
MAX_GROUP_SIZE = 50
MAX_PROJECT_SCAN = 500

_MERGEABLE_STATUSES = (MemoryStatus.ACTIVE.value, MemoryStatus.CANDIDATE.value)

# Only these technology names take part in rephrasing equivalence.
_TECHNOLOGIES = frozenset().union(*conflict_service._EXCLUSIVE_GROUPS[:4])
_SUBJECT_SYNONYMS = {"server": "backend"}
_REPHRASINGS = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?:the )?(?P<subject>[a-z ]+?) (?:uses|is built with) (?P<value>\w+)",
        r"(?P<value>\w+) is used for (?:the )?(?P<subject>[a-z ]+?)(?: development)?",
    )
)
_TITLE_PREFIX_RE = re.compile(r"^(?:decision|bugfix|completed task): ")
_RELATIVE_TIME_RE = re.compile(
    r"\b(?:today|tonight|yesterday|tomorrow|currently|now|temporary|temporarily|"
    r"this (?:week|month|sprint))\b"
)


def _clean(text: str) -> str:
    """Case, width, whitespace and final punctuation are not meaningful.

    Deliberately stricter than duplicate detection: inner punctuation and
    symbols stay, so ``--force`` never equals ``force``.
    """
    value = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return value.rstrip(".!; ")


def claim_key(content: str) -> tuple[str, ...]:
    """Return the identity of the statement made by ``content``."""
    text = _clean(content)
    for pattern in _REPHRASINGS:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        value = "postgresql" if match["value"] == "postgres" else match["value"]
        if value in _TECHNOLOGIES:
            subject = _SUBJECT_SYNONYMS.get(match["subject"], match["subject"])
            return ("uses", subject, value)
    return ("text", text)


def _title_adds_nothing(memory: Memory) -> bool:
    title = _TITLE_PREFIX_RE.sub("", _clean(memory.title))
    truncated = title.endswith(("...", "\u2026"))
    title = title.rstrip(".\u2026 ")
    pattern = rf"(?<!\w){re.escape(title)}" + ("" if truncated else r"(?!\w)")
    return bool(title) and re.search(pattern, _clean(memory.content)) is not None


def incompatibility(
    first: Memory,
    second: Memory,
    *,
    first_time: datetime,
    second_time: datetime,
    settings: Settings | None = None,
) -> str | None:
    """Return why two memories must not be merged, or ``None`` if they may be.

    ``*_time`` is when each claim was made (latest evidence, else creation).
    """
    if first.project_id != second.project_id:
        return "different projects"
    if (first.category, first.memory_type) != (second.category, second.memory_type):
        return "different category or memory type"
    if first.category == MemoryCategory.EPISODIC.value:
        return "episodic memories record distinct points in time"
    if claim_key(first.content) != claim_key(second.content):
        return "different statement, subject or context"
    if _clean(first.title) != _clean(second.title) and not (
        _title_adds_nothing(first) and _title_adds_nothing(second)
    ):
        return "titles indicate different contexts"
    if (
        _RELATIVE_TIME_RE.search(_clean(first.content))
        and first_time.date() != second_time.date()
    ):
        return "time-relative statements from different days"
    hours = (settings or get_settings()).working_memory_expiration_hours
    if first.category == MemoryCategory.WORKING.value and abs(
        first_time - second_time
    ) > timedelta(hours=hours or 24):
        return "working memories from different time periods"
    return None


async def _claim_time(session: AsyncSession, memory: Memory) -> datetime:
    return (await conflict_service.build_provenance(session, memory)).claim_timestamp


def _involving(memory_ids: Sequence[uuid.UUID]):
    return or_(
        MemoryConflict.older_memory_id.in_(memory_ids),
        MemoryConflict.newer_memory_id.in_(memory_ids),
    )


async def find_consolidation_groups(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    limit: int = 100,
    settings: Settings | None = None,
) -> list[ConsolidationGroup]:
    """Group the newest live memories that may be consolidated (read-only)."""
    await get_project(session, project_id)
    if not 1 <= limit <= MAX_PROJECT_SCAN:
        raise InvalidDataError(f"limit must be between 1 and {MAX_PROJECT_SCAN}.")
    memories = list(
        (
            await session.execute(
                select(Memory)
                .where(
                    Memory.project_id == project_id,
                    Memory.deleted_at.is_(None),
                    Memory.status.in_(_MERGEABLE_STATUSES),
                    Memory.category != MemoryCategory.EPISODIC.value,
                )
                .order_by(Memory.created_at.desc(), Memory.id)
                .limit(MAX_PROJECT_SCAN)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    conflicts = (
        await session.execute(
            select(MemoryConflict).where(MemoryConflict.project_id == project_id)
        )
    ).scalars()
    disputed_ids: set[uuid.UUID] = set()
    recorded_pairs: set[frozenset[uuid.UUID]] = set()
    for conflict in conflicts:
        pair = frozenset({conflict.older_memory_id, conflict.newer_memory_id})
        recorded_pairs.add(pair)
        if conflict.status == "disputed":
            disputed_ids |= pair

    buckets: dict[tuple, list[Memory]] = {}
    for memory in reversed(memories):
        if memory.id not in disputed_ids:
            key = (memory.category, memory.memory_type, claim_key(memory.content))
            buckets.setdefault(key, []).append(memory)

    groups: list[ConsolidationGroup] = []
    for (category, memory_type, _), members in buckets.items():
        if len(members) < 2:
            continue
        times = {item.id: await _claim_time(session, item) for item in members}
        clusters: list[list[Memory]] = []
        for memory in members:
            for cluster in clusters:
                if len(cluster) < MAX_GROUP_SIZE and all(
                    frozenset({memory.id, other.id}) not in recorded_pairs
                    and incompatibility(
                        other,
                        memory,
                        first_time=times[other.id],
                        second_time=times[memory.id],
                        settings=settings,
                    )
                    is None
                    for other in cluster
                ):
                    cluster.append(memory)
                    break
            else:
                clusters.append([memory])
        groups += [
            ConsolidationGroup(
                category=category,
                memory_type=memory_type,
                memory_ids=[item.id for item in cluster],
                versions={item.id: item.version for item in cluster},
                previews=[item.content[:200] for item in cluster],
            )
            for cluster in clusters
            if len(cluster) > 1
        ]
    return groups[:limit]


async def _union_evidence(
    session: AsyncSession, target: Memory, originals: list[Memory]
) -> int:
    """Copy every original's evidence onto ``target``.

    A memory holds one row per (event, evidence type), so further rows for the
    same key are kept inside that row's ``merged_evidence`` metadata.
    """
    rows: dict[tuple, MemoryEvidence] = {}
    for original in originals:
        evidence = list(await conflict_service.list_evidence(session, original.id))
        if original.source_event_id is not None and not any(
            row.event_id == original.source_event_id for row in evidence
        ):
            # Explicit memories carry provenance only on the memory row.
            evidence.append(
                MemoryEvidence(
                    event_id=original.source_event_id,
                    source_session_id=original.source_session_id,
                    source_agent_id=original.source_agent_id,
                    evidence_type="source_event",
                    evidence_metadata={},
                )
            )
        for row in evidence:
            key = (row.event_id, row.evidence_type)
            kept = rows.get(key)
            if kept is None:
                rows[key] = MemoryEvidence(
                    memory_id=target.id,
                    project_id=target.project_id,
                    event_id=row.event_id,
                    event_external_id=row.event_external_id,
                    source_session_id=row.source_session_id,
                    source_agent_id=row.source_agent_id,
                    evidence_type=row.evidence_type,
                    quote=row.quote,
                    evidence_metadata={
                        **(row.evidence_metadata or {}),
                        "consolidated_from": str(original.id),
                    },
                )
                continue
            extra = {
                "memory_id": str(original.id),
                "event_external_id": row.event_external_id,
                "source_session_id": (
                    str(row.source_session_id) if row.source_session_id else None
                ),
                "source_agent_id": (
                    str(row.source_agent_id) if row.source_agent_id else None
                ),
                "quote": row.quote,
                "metadata": row.evidence_metadata or {},
            }
            kept.evidence_metadata = {
                **kept.evidence_metadata,
                "merged_evidence": [
                    *kept.evidence_metadata.get("merged_evidence", []),
                    extra,
                ],
            }
    session.add_all(rows.values())
    return len(rows)


async def _carry_settled_conflicts(
    session: AsyncSession, target: Memory, original_ids: list[uuid.UUID]
) -> None:
    """Keep earlier keep-both/dismiss decisions so they are not raised again."""
    conflicts = (
        await session.execute(
            select(MemoryConflict)
            .where(_involving(original_ids))
            .order_by(MemoryConflict.resolved_at.desc(), MemoryConflict.id)
        )
    ).scalars()
    carried: set[tuple[uuid.UUID, str]] = set()
    for conflict in conflicts:
        older_is_original = conflict.older_memory_id in original_ids
        partner_id = (
            conflict.newer_memory_id if older_is_original else conflict.older_memory_id
        )
        partner = await session.get(Memory, partner_id, populate_existing=True)
        key = (partner_id, conflict.conflict_type)
        if (
            key in carried
            or partner.deleted_at is not None
            or partner.status not in (*_MERGEABLE_STATUSES, "disputed")
        ):
            continue
        carried.add(key)
        session.add(
            MemoryConflict(
                project_id=conflict.project_id,
                older_memory_id=target.id if older_is_original else partner_id,
                newer_memory_id=partner_id if older_is_original else target.id,
                conflict_type=conflict.conflict_type,
                status=conflict.status,
                resolution=conflict.resolution,
                detected_by=conflict.detected_by,
                rule=conflict.rule,
                reason=conflict.reason,
                confidence=conflict.confidence,
                resolved_by=conflict.resolved_by,
                resolution_reason=conflict.resolution_reason,
                resolved_at=conflict.resolved_at,
                conflict_metadata={"carried_from": str(conflict.id)},
            )
        )


async def consolidate_memories(
    session: AsyncSession,
    project_id: uuid.UUID,
    memory_ids: Sequence[uuid.UUID],
    *,
    expected_versions: Mapping[uuid.UUID, int] | None = None,
    actor: str = CONSOLIDATION_ACTOR,
    reason: str | None = None,
    settings: Settings | None = None,
) -> ConsolidationResult:
    """Atomically consolidate compatible memories and commit.

    Raises ``ConflictError``, changing nothing, when a version is stale, a
    memory is no longer live, has an open conflict or is incompatible.
    """
    ids = list(dict.fromkeys(memory_ids))
    if not 2 <= len(ids) <= MAX_GROUP_SIZE:
        raise InvalidDataError(
            f"Consolidation needs between 2 and {MAX_GROUP_SIZE} distinct memories."
        )
    expected = {
        memory_id: lifecycle_service.normalize_expected_version(version)
        for memory_id, version in (expected_versions or {}).items()
    }
    if not set(expected) <= set(ids):
        raise InvalidDataError("expected_versions names a memory not being merged.")
    actor_label = redact_text(actor.strip()) or CONSOLIDATION_ACTOR
    if len(actor_label) > 100:
        raise InvalidDataError("actor must be at most 100 characters.")
    reason_text = (
        redact_text(reason.strip()) if reason else None
    ) or "Consolidated compatible knowledge."

    try:
        # Lock order: project conflicts, memory rows, project row.
        await conflict_service._lock_project_conflicts(session, project_id)
        locked = await conflict_service._lock_memories(session, set(ids))
        originals = [locked[memory_id] for memory_id in ids]
        for memory in originals:
            if memory.project_id != project_id or memory.deleted_at is not None:
                raise NotFoundError(f"Memory {memory.id} not found.")
            version = expected.get(memory.id)
            if version is not None and memory.version != version:
                raise ConflictError(
                    f"Memory {memory.id} version conflict: expected version "
                    f"{version}, current version {memory.version}."
                )
            if memory.status not in _MERGEABLE_STATUSES:
                raise ConflictError(
                    f"Memory {memory.id} is {memory.status} and cannot be consolidated."
                )
        for conflict in (
            await session.execute(
                select(MemoryConflict)
                .where(_involving(ids))
                .execution_options(populate_existing=True)
            )
        ).scalars():
            if conflict.status == "disputed" or (
                conflict.older_memory_id in locked
                and conflict.newer_memory_id in locked
            ):
                raise ConflictError(
                    f"Conflict {conflict.id} prevents consolidating these memories."
                )

        times = {item.id: await _claim_time(session, item) for item in originals}
        for index, first in enumerate(originals):
            for second in originals[index + 1 :]:
                problem = incompatibility(
                    first,
                    second,
                    first_time=times[first.id],
                    second_time=times[second.id],
                    settings=settings,
                )
                if problem is not None:
                    raise ConflictError(
                        f"Memories {first.id} and {second.id} cannot be "
                        f"consolidated: {problem}."
                    )

        primary = min(
            originals,
            key=lambda item: (
                not item.user_confirmed,
                item.status != MemoryStatus.ACTIVE.value,
                item.extraction_method == "llm",
                item.created_at,
                item.id,
            ),
        )
        merged = Memory(
            project_id=project_id,
            title=primary.title,
            content=primary.content,
            memory_type=primary.memory_type,
            category=primary.category,
            # Active only if an original already was: merging never activates.
            # (The primary ranks active first among equally confirmed originals.)
            status=(
                MemoryStatus.ACTIVE.value
                if any(item.status == MemoryStatus.ACTIVE.value for item in originals)
                else MemoryStatus.CANDIDATE.value
            ),
            confidence=max(item.confidence for item in originals),
            importance=max(item.importance for item in originals),
            extraction_method=primary.extraction_method,
            user_confirmed=primary.user_confirmed,
            source_agent_id=primary.source_agent_id,
            source_event_id=primary.source_event_id,
            source_session_id=primary.source_session_id,
            # Same title and content as the primary, so its vector still applies.
            embedding=primary.embedding,
            embedding_provider=primary.embedding_provider,
            embedding_model=primary.embedding_model,
        )
        await lifecycle_service.initialize_memory(
            session,
            merged,
            actor=actor_label,
            reason=reason_text,
            metadata={
                "operation": "consolidation",
                "original_memory_ids": [str(memory_id) for memory_id in ids],
            },
        )
        evidence_count = await _union_evidence(session, merged, originals)
        await _carry_settled_conflicts(session, merged, ids)
        for memory in originals:
            session.add(
                MemoryRelation(
                    from_memory_id=merged.id,
                    to_memory_id=memory.id,
                    relation_type=CONSOLIDATED_FROM_RELATION,
                )
            )
            await lifecycle_service.apply_transition_record(
                session,
                memory.id,
                MemoryStatus.SUPERSEDED,
                actor=actor_label,
                reason=reason_text,
                metadata={"operation": "consolidation"},
                replacement_memory_id=merged.id,
            )
            await session.flush()
        revision = await session.scalar(
            select(Project.memory_revision).where(Project.id == project_id)
        )
        merged_id = merged.id
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await session.scalar(
        select(Memory)
        .options(joinedload(Memory.source_agent))
        .where(Memory.id == merged_id)
        .execution_options(populate_existing=True)
    )
    logger.info("Consolidated %s memories into %s", len(ids), merged_id)
    return ConsolidationResult(
        project_id=project_id,
        memory=MemoryRead.model_validate(stored),
        original_memory_ids=ids,
        evidence_count=evidence_count,
        memory_revision=int(revision),
    )


async def consolidate_project(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    limit: int = 100,
    actor: str = CONSOLIDATION_ACTOR,
    settings: Settings | None = None,
) -> ProjectConsolidationResponse:
    """Consolidate each compatible group in its own transaction."""
    response = ProjectConsolidationResponse(project_id=project_id)
    for group in await find_consolidation_groups(
        session, project_id, limit=limit, settings=settings
    ):
        try:
            response.consolidated.append(
                await consolidate_memories(
                    session,
                    project_id,
                    group.memory_ids,
                    expected_versions=group.versions,
                    actor=actor,
                    settings=settings,
                )
            )
        except (ConflictError, NotFoundError):
            response.skipped.append(group)
    return response
