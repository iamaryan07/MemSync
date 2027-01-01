"""Conflict detection, inspection and resolution (Milestone 8).

Detection is deterministic and deliberately conservative: it flags only
statements that are identical apart from a negation, a numeric value or one
mutually exclusive term. Anything subtler can be recorded explicitly with
``record_conflict``.

Evidence decides what happens, never recency alone:

- ``user_confirmed`` (2) > ``corroborated`` (1, two or more distinct evidence
  events, not LLM-inferred) > ``unverified`` (0).
- A newer, already ``active`` memory with strictly stronger verification
  supersedes the older one.
- Otherwise every side that is not strictly stronger than the other is marked
  ``disputed``, so a weak claim cannot hide verified knowledge.

No memory content is ever rewritten. All status changes go through
``lifecycle_service``. Every mutating function commits its own transaction.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.config import Settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_data, redact_text
from app.database.models import (
    Event,
    Memory,
    MemoryConflict,
    MemoryEvidence,
    MemoryRelation,
)
from app.schemas.conflict import (
    ConflictDetail,
    ConflictDetectedBy,
    ConflictDetectionResponse,
    ConflictRead,
    ConflictResolutionAction,
    ConflictResolutionResponse,
    ConflictStatus,
    ConflictType,
    MemoryEvidenceRead,
    ProvenanceSummary,
)
from app.schemas.memory import (
    MemoryCategory,
    MemoryRead,
    MemoryStatus,
    MemoryTransitionRead,
    MemoryVersionRead,
)
from app.services import deduplication_service, lifecycle_service
from app.services.project_service import get_project

logger = get_logger(__name__)

#: Relation recorded from the newer memory to the older one.
CONFLICTS_WITH_RELATION = "conflicts_with"
POLICY_ACTOR = "conflict_policy"
MAX_PROJECT_SCAN = 500
MAX_PAIR_CANDIDATES = 100
MAX_LIST_LIMIT = 500

_OPEN = ConflictStatus.DISPUTED.value
_TERMINAL = {MemoryStatus.SUPERSEDED.value, MemoryStatus.EXPIRED.value}
_VERIFICATION_RANK = {"unverified": 0, "corroborated": 1, "user_confirmed": 2}

_NEGATIONS = frozenset({"not", "never", "no"})
_FILLER = frozenset(
    {"a", "an", "the", "do", "does", "did", "longer", "now", "currently"}
)
_EXCLUSIVE_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"postgresql", "postgres", "mysql", "mariadb", "sqlite", "mongodb"}),
    frozenset({"fastapi", "flask", "django", "express"}),
    frozenset({"react", "vue", "angular", "svelte"}),
    frozenset({"npm", "yarn", "pnpm", "bun"}),
    frozenset({"enabled", "disabled"}),
    frozenset({"true", "false"}),
    frozenset({"required", "optional"}),
    frozenset({"sync", "async"}),
)
_SYNONYMS = {"postgres": "postgresql"}
#: Words that mark a nearby number as a setting rather than an identifier
#: (plurals are already folded by ``_claim_tokens``).
_VALUE_WORDS = frozenset(
    {
        "version", "port", "timeout", "expiry", "expiration", "ttl", "limit",
        "size", "maximum", "minimum", "max", "min", "retention", "interval",
        "threshold", "budget", "capacity", "second", "minute", "hour", "day",
        "week", "month", "year", "ms", "kb", "mb", "gb", "attempt", "retry",
    }
)
_MIGRATION_RE = re.compile(
    r"(?P<subject>.+?) (?:(?:has|have|wa|is|been) )*"
    r"(?:migrated|switched|moved|changed) (?:from \S+ )?to (?P<value>\S+)"
)
_FROM_TO_RE = re.compile(
    r"(?:we |i )?(?:(?:have|has) )?(?:migrated|switched|moved|changed) "
    r"(?P<subject>.+?) from (?P<old>\S+) to (?P<value>\S+)"
)
_USAGE_RE = re.compile(r"(?P<subject>.+?) (?:use|run on) (?P<value>\S+)")


# --- deterministic contradiction rules ------------------------------------


def _claim_tokens(text: str) -> list[str]:
    expanded = (
        text.casefold()
        .replace("\u2019", "'")
        .replace("won't", "will not")
        .replace("can't", "can not")
        .replace("cannot", "can not")
        .replace("n't", " not")
    )
    tokens = deduplication_service.normalize_memory_content(expanded).split()
    result = []
    for token in tokens:
        token = _SYNONYMS.get(token, token)
        if token in _FILLER:
            continue
        # Crude plural/third-person folding ("uses" == "use").
        if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
            if not any(token in group for group in _EXCLUSIVE_GROUPS):
                token = token[:-1]
        result.append(token)
    return result


def _is_number(token: str) -> bool:
    return token.lstrip("-").replace(".", "").isdigit()


def _exclusive(x: str, y: str) -> bool:
    return x != y and any(x in group and y in group for group in _EXCLUSIVE_GROUPS)


def _is_value(tokens: list[str], index: int) -> bool:
    """Return True when the number at ``index`` is a setting or a version."""
    if "." in tokens[index]:
        return True
    nearby = tokens[max(index - 2, 0) : index] + tokens[index + 1 : index + 2]
    return any(token in _VALUE_WORDS for token in nearby)


def _is_replacement(first: list[str], second: list[str]) -> bool:
    """Match "X uses A" against "X has been migrated to B"."""
    for usage_tokens, migration_tokens in ((first, second), (second, first)):
        usage = _USAGE_RE.fullmatch(" ".join(usage_tokens))
        migration = _MIGRATION_RE.fullmatch(" ".join(migration_tokens))
        if (
            usage
            and migration
            and usage["subject"] == migration["subject"]
            and _exclusive(usage["value"], migration["value"])
        ):
            return True
        moved = _FROM_TO_RE.fullmatch(" ".join(migration_tokens))
        if (
            usage
            and moved
            and usage["subject"] == moved["subject"]
            and usage["value"] == moved["old"]
            and _exclusive(moved["old"], moved["value"])
        ):
            return True
    return False


def detect_contradiction(first: str, second: str) -> tuple[str, str] | None:
    """Return ``(rule, reason)`` when two statements contradict, else ``None``."""
    a, b = _claim_tokens(first), _claim_tokens(second)
    plain_a = [token for token in a if token not in _NEGATIONS]
    plain_b = [token for token in b if token not in _NEGATIONS]
    negated_a, negated_b = len(plain_a) != len(a), len(plain_b) != len(b)

    if negated_a != negated_b and plain_a == plain_b and len(plain_a) >= 2:
        return "negation", "One statement negates the other."
    if not negated_a and not negated_b and _is_replacement(a, b):
        return "replacement", "One statement replaces the other's technology."
    if negated_a != negated_b or len(a) != len(b) or len(a) < 3:
        return None

    differing = [(x, y) for x, y in zip(a, b) if x != y]
    if not differing:
        return None
    if all(_is_number(x) and _is_number(y) for x, y in differing):
        indexes = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
        if sum(not _is_number(token) for token in a) >= 2 and all(
            _is_value(a, i) for i in indexes
        ):
            return "numeric_value", "Statements differ only in numeric values."
        return None
    if len(differing) == 1:
        x, y = differing[0]
        if _exclusive(x, y):
            return (
                "exclusive_alternative",
                "Statements name mutually exclusive alternatives.",
            )
    return None


async def _get_memory(
    session: AsyncSession, memory_id: uuid.UUID, *, include_deleted: bool = False
) -> Memory:
    # Not memory_service.get_memory: that import would be circular.
    statement = (
        select(Memory)
        .options(joinedload(Memory.source_agent))
        .where(Memory.id == memory_id)
        .execution_options(populate_existing=True)
    )
    if not include_deleted:
        statement = statement.where(Memory.deleted_at.is_(None))
    memory = await session.scalar(statement)
    if memory is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return memory


# --- provenance ------------------------------------------------------------


async def list_evidence(
    session: AsyncSession, memory_id: uuid.UUID
) -> list[MemoryEvidence]:
    result = await session.execute(
        select(MemoryEvidence)
        .where(MemoryEvidence.memory_id == memory_id)
        .order_by(MemoryEvidence.created_at, MemoryEvidence.id)
    )
    return list(result.scalars().all())


async def build_provenance(
    session: AsyncSession, memory: Memory
) -> ProvenanceSummary:
    """Summarize the evidence behind one memory for comparison."""
    rows = await list_evidence(session, memory.id)
    events = {
        row.event_id or row.event_external_id
        for row in rows
        if row.event_id or row.event_external_id
    }
    event_times = await session.execute(
        select(func.min(Event.timestamp), func.max(Event.timestamp)).where(
            Event.id.in_([row.event_id for row in rows if row.event_id])
        )
    )
    earliest, latest = event_times.one()
    if memory.user_confirmed:
        level = "user_confirmed"
    elif memory.extraction_method != "llm" and len(events) >= 2:
        level = "corroborated"
    else:
        level = "unverified"
    return ProvenanceSummary(
        memory_id=memory.id,
        status=MemoryStatus(memory.status),
        version=memory.version,
        extraction_method=memory.extraction_method,
        user_confirmed=memory.user_confirmed,
        confidence=memory.confidence,
        source_agent_id=memory.source_agent_id,
        source_event_id=memory.source_event_id,
        source_session_id=memory.source_session_id,
        evidence_count=len(rows),
        distinct_evidence_events=len(events),
        distinct_source_agents=len(
            {row.source_agent_id for row in rows if row.source_agent_id}
        ),
        distinct_source_sessions=len(
            {row.source_session_id for row in rows if row.source_session_id}
        ),
        earliest_evidence_at=earliest,
        latest_evidence_at=latest,
        claim_timestamp=latest or memory.created_at,
        verification_level=level,
        verified=level != "unverified",
    )


# --- shared helpers --------------------------------------------------------


async def _lock_project_conflicts(
    session: AsyncSession, project_id: uuid.UUID
) -> None:
    """Serialize conflict writers of one project until the transaction ends.

    An advisory lock is used so ordinary memory writers, which lock a memory
    row and then the project row, can never deadlock against it.
    """
    await session.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"memsync:conflicts:{project_id}", 0)
            )
        )
    )


async def _lock_memories(
    session: AsyncSession, memory_ids: set[uuid.UUID]
) -> dict[uuid.UUID, Memory]:
    """Lock memory rows in a stable order, including soft-deleted rows."""
    return {
        memory_id: await lifecycle_service.lock_memory(
            session, memory_id, include_deleted=True
        )
        for memory_id in sorted(memory_ids)
    }


async def _open_conflicts(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    exclude_id: uuid.UUID | None = None,
) -> list[MemoryConflict]:
    statement = (
        select(MemoryConflict)
        .where(
            MemoryConflict.status == _OPEN,
            or_(
                MemoryConflict.older_memory_id == memory_id,
                MemoryConflict.newer_memory_id == memory_id,
            ),
        )
        .order_by(MemoryConflict.created_at, MemoryConflict.id)
        .execution_options(populate_existing=True)
    )
    if exclude_id is not None:
        statement = statement.where(MemoryConflict.id != exclude_id)
    return list((await session.execute(statement)).scalars().all())


async def _transition(
    session: AsyncSession,
    memory: Memory,
    target: MemoryStatus,
    *,
    conflict: MemoryConflict,
    actor: str,
    reason: str | None,
    replacement_memory_id: uuid.UUID | None = None,
):
    """Move a live, non-terminal memory to ``target``; otherwise do nothing."""
    if (
        memory.deleted_at is not None
        or memory.status in _TERMINAL
        or memory.status == target.value
    ):
        return None
    details = {"conflict_id": str(conflict.id)}
    if target is MemoryStatus.CANDIDATE:
        _, transition = await lifecycle_service.restore_disputed_candidate_record(
            session, memory.id, actor=actor, reason=reason, metadata=details
        )
    else:
        _, transition = await lifecycle_service.apply_transition_record(
            session,
            memory.id,
            target,
            actor=actor,
            reason=reason,
            metadata=details,
            replacement_memory_id=replacement_memory_id,
        )
    # Later row locks reload with populate_existing; persist this change first.
    await session.flush()
    return transition


def _previous_status(conflict: MemoryConflict, memory_id: uuid.UUID) -> str | None:
    return conflict.conflict_metadata.get("previous_status", {}).get(str(memory_id))


def _remember_status(
    conflict: MemoryConflict, memory_id: uuid.UUID, status: str
) -> None:
    previous = dict(conflict.conflict_metadata.get("previous_status", {}))
    previous[str(memory_id)] = status
    conflict.conflict_metadata = {
        **conflict.conflict_metadata,
        "previous_status": previous,
    }


def _close(
    conflict: MemoryConflict,
    status: ConflictStatus,
    action: ConflictResolutionAction,
    *,
    actor: str,
    reason: str | None,
) -> None:
    now = datetime.now(timezone.utc)
    conflict.status = status.value
    conflict.resolution = action.value
    conflict.resolved_by = actor
    conflict.resolution_reason = reason
    conflict.resolved_at = now
    conflict.updated_at = now
    conflict.version += 1


# --- lifecycle follow-up ----------------------------------------------------


async def lock_for_lifecycle_change(
    session: AsyncSession, memory_ids: list[uuid.UUID]
) -> None:
    """Lock everything closing these memories' open conflicts will touch.

    Must run before any memory or project row is changed, so lock order stays
    conflict lock, then memory rows, then project row.
    """
    project_ids = (
        await session.execute(
            select(Memory.project_id).where(Memory.id.in_(memory_ids))
        )
    ).scalars()
    for project_id in sorted(set(project_ids)):
        await _lock_project_conflicts(session, project_id)
    involved = set(memory_ids)
    for memory_id in memory_ids:
        for conflict in await _open_conflicts(session, memory_id):
            involved |= {conflict.older_memory_id, conflict.newer_memory_id}
    found = (
        await session.execute(select(Memory.id).where(Memory.id.in_(involved)))
    ).scalars()
    await _lock_memories(session, set(found))


async def close_conflicts_of(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    actor: str,
    reason: str,
) -> None:
    """Dismiss a memory's open conflicts after it was settled from outside.

    Used when a memory is deleted, expired, superseded or activated directly.
    Each partner returns to its previous status unless another conflict is
    still open. Does not commit; call ``lock_for_lifecycle_change`` first.
    """
    for conflict in await _open_conflicts(session, memory_id):
        partner_id = (
            conflict.older_memory_id
            if conflict.newer_memory_id == memory_id
            else conflict.newer_memory_id
        )
        _close(
            conflict,
            ConflictStatus.DISMISSED,
            ConflictResolutionAction.DISMISS,
            actor=actor,
            reason=reason,
        )
        await session.flush()
        partner = await lifecycle_service.lock_memory(
            session, partner_id, include_deleted=True
        )
        previous = _previous_status(conflict, partner_id)
        if partner.status != MemoryStatus.DISPUTED.value or not previous:
            continue
        others = await _open_conflicts(session, partner_id)
        if others:
            for other in others:
                _remember_status(other, partner_id, previous)
            await session.flush()
            continue
        await _transition(
            session,
            partner,
            MemoryStatus(previous),
            conflict=conflict,
            actor=actor,
            reason=reason,
        )


# --- creation --------------------------------------------------------------


async def _create_conflict(
    session: AsyncSession,
    first: Memory,
    second: Memory,
    *,
    conflict_type: ConflictType,
    detected_by: ConflictDetectedBy,
    rule: str | None,
    reason: str | None,
    confidence: float | None,
    auto_resolve: bool,
) -> tuple[MemoryConflict, bool]:
    """Stage one conflict between two locked memories.

    Returns ``(conflict, created)``. A pair that already has a record, open or
    closed, is returned unchanged so dismissed conflicts are not re-raised.
    """
    existing = await session.scalar(
        select(MemoryConflict)
        .where(
            MemoryConflict.older_memory_id.in_([first.id, second.id]),
            MemoryConflict.newer_memory_id.in_([first.id, second.id]),
            MemoryConflict.conflict_type == conflict_type.value,
        )
        .execution_options(populate_existing=True)
    )
    if existing is not None:
        return existing, False

    summaries = {
        memory.id: await build_provenance(session, memory)
        for memory in (first, second)
    }
    older, newer = sorted(
        (first, second),
        key=lambda item: (summaries[item.id].claim_timestamp, item.created_at, item.id),
    )
    older_rank = _VERIFICATION_RANK[summaries[older.id].verification_level]
    newer_rank = _VERIFICATION_RANK[summaries[newer.id].verification_level]

    previous: dict[str, str] = {}
    for memory in (older, newer):
        status = memory.status
        if status == MemoryStatus.DISPUTED.value:
            for other in await _open_conflicts(session, memory.id):
                status = _previous_status(other, memory.id) or status
                break
        previous[str(memory.id)] = status

    conflict = MemoryConflict(
        project_id=older.project_id,
        older_memory_id=older.id,
        newer_memory_id=newer.id,
        conflict_type=conflict_type.value,
        status=_OPEN,
        detected_by=detected_by.value,
        rule=rule,
        reason=reason,
        confidence=confidence,
        version=1,
        conflict_metadata={
            "previous_status": previous,
            "verification": {
                "older": summaries[older.id].verification_level,
                "newer": summaries[newer.id].verification_level,
            },
        },
    )
    session.add(conflict)
    relation = await session.scalar(
        select(MemoryRelation.id).where(
            MemoryRelation.from_memory_id == newer.id,
            MemoryRelation.to_memory_id == older.id,
            MemoryRelation.relation_type == CONFLICTS_WITH_RELATION,
        )
    )
    if relation is None:
        session.add(
            MemoryRelation(
                from_memory_id=newer.id,
                to_memory_id=older.id,
                relation_type=CONFLICTS_WITH_RELATION,
            )
        )
        # Relations are searchable (``related_to``), even without a transition.
        await lifecycle_service.increment_project_revision(session, older.project_id)
    await session.flush()

    if (
        auto_resolve
        and newer_rank > older_rank
        and newer.status == MemoryStatus.ACTIVE.value
    ):
        await _resolve_locked(
            session,
            conflict,
            ConflictResolutionAction.SUPERSEDE_OLDER,
            {older.id: older, newer.id: newer},
            actor=POLICY_ACTOR,
            reason="Newer memory has strictly stronger verification.",
        )
    else:
        for memory, rank, other_rank in (
            (older, older_rank, newer_rank),
            (newer, newer_rank, older_rank),
        ):
            if rank <= other_rank:
                await _transition(
                    session,
                    memory,
                    MemoryStatus.DISPUTED,
                    conflict=conflict,
                    actor=POLICY_ACTOR,
                    reason=reason,
                )
    await session.flush()
    return conflict, True


async def _alternative_mentions(
    session: AsyncSession, base: Any, source: Memory
) -> list[uuid.UUID]:
    """Return memories naming an alternative to a technology ``source`` names."""
    tokens = set(_claim_tokens(source.content))
    alternatives = {
        alternative
        for group in _EXCLUSIVE_GROUPS[:4]  # technology names only
        if group & tokens
        for alternative in group - tokens
    }
    if not alternatives:
        return []
    statement = (
        base.with_only_columns(Memory.id)
        .where(
            Memory.id != source.id,
            Memory.category == source.category,
            or_(*(Memory.content.ilike(f"%{name}%") for name in sorted(alternatives))),
        )
        .order_by(Memory.created_at.desc(), Memory.id)
        .limit(MAX_PAIR_CANDIDATES)
    )
    return list((await session.execute(statement)).scalars().all())


async def detect_conflicts(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    memory_id: uuid.UUID | None = None,
    auto_resolve: bool = True,
    settings: Settings | None = None,
) -> ConflictDetectionResponse:
    """Detect contradictions for one memory, or for recent project memories.

    Only live ``active``/``candidate``/``disputed`` memories of the same,
    non-episodic category are compared: episodic memories describe different
    points in time and are not contradictions. Idempotent.
    """
    await get_project(session, project_id)
    statuses = deduplication_service.DEFAULT_STATUSES
    base = select(Memory).where(
        Memory.project_id == project_id,
        Memory.deleted_at.is_(None),
        Memory.status.in_(statuses),
        Memory.category != MemoryCategory.EPISODIC.value,
    )
    try:
        await _lock_project_conflicts(session, project_id)
        if memory_id is not None:
            source = await _get_memory(session, memory_id)
            if source.project_id != project_id:
                raise NotFoundError(f"Memory {memory_id} not found.")
        statement = base.order_by(Memory.created_at.desc(), Memory.id)
        if memory_id is not None:
            statement = statement.where(Memory.id == memory_id)
        sources = list(
            (await session.execute(statement.limit(MAX_PROJECT_SCAN))).scalars().all()
        )

        pairs: dict[frozenset[uuid.UUID], tuple[uuid.UUID, uuid.UUID, str, str]] = {}
        for source in sources:
            if not deduplication_service.normalize_memory_content(source.content):
                continue
            matches = await deduplication_service.check_duplicates(
                session,
                project_id,
                memory_id=source.id,
                threshold=0.5,
                include_semantic=True,
                limit=MAX_PAIR_CANDIDATES,
                statuses=statuses,
                settings=settings,
            )
            ids = [match.memory_id for match in matches.matches]
            ids += await _alternative_mentions(session, base, source)
            if not ids:
                continue
            others = (
                await session.execute(
                    base.where(
                        Memory.id.in_(ids), Memory.category == source.category
                    ).order_by(Memory.created_at, Memory.id)
                )
            ).scalars()
            for other in others:
                found = detect_contradiction(source.content, other.content)
                if found is not None:
                    pairs.setdefault(
                        frozenset({source.id, other.id}),
                        (source.id, other.id, *found),
                    )

        locked = await _lock_memories(
            session, {item for pair in pairs for item in pair}
        )
        conflicts: list[MemoryConflict] = []
        created_count = existing_count = 0
        for first_id, second_id, rule, reason in pairs.values():
            first, second = locked[first_id], locked[second_id]
            # Rows may have changed between the scan and the lock.
            if any(
                item.deleted_at is not None or item.status in _TERMINAL
                for item in (first, second)
            ):
                continue
            if detect_contradiction(first.content, second.content) is None:
                continue
            conflict, created = await _create_conflict(
                session,
                first,
                second,
                conflict_type=ConflictType.CONTRADICTION,
                detected_by=ConflictDetectedBy.DETERMINISTIC,
                rule=rule,
                reason=reason,
                confidence=None,
                auto_resolve=auto_resolve,
            )
            conflicts.append(conflict)
            created_count += created
            existing_count += not created
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    reads = [await get_conflict(session, item.id) for item in conflicts]
    if created_count:
        logger.info("Recorded %s conflicts in project %s", created_count, project_id)
    return ConflictDetectionResponse(
        project_id=project_id,
        created_count=created_count,
        existing_count=existing_count,
        resolved_count=sum(item.status == ConflictStatus.RESOLVED for item in reads),
        disputed_count=sum(item.status == ConflictStatus.DISPUTED for item in reads),
        conflicts=reads,
    )


async def record_conflict(
    session: AsyncSession,
    project_id: uuid.UUID,
    first_memory_id: uuid.UUID,
    second_memory_id: uuid.UUID,
    *,
    conflict_type: ConflictType | str = ConflictType.CONTRADICTION,
    detected_by: ConflictDetectedBy | str = ConflictDetectedBy.MANUAL,
    reason: str | None = None,
    confidence: float | None = None,
    auto_resolve: bool = False,
) -> ConflictRead:
    """Record a conflict the deterministic rules cannot see."""
    if first_memory_id == second_memory_id:
        raise InvalidDataError("A conflict requires two distinct memories.")
    try:
        kind = ConflictType(conflict_type)
        source = ConflictDetectedBy(detected_by)
    except ValueError as exc:
        raise InvalidDataError("Unknown conflict_type or detected_by.") from exc
    if confidence is not None and not 0.0 <= confidence <= 1.0:
        raise InvalidDataError("confidence must be between 0 and 1.")
    try:
        await _lock_project_conflicts(session, project_id)
        locked = await _lock_memories(session, {first_memory_id, second_memory_id})
        for memory in locked.values():
            if memory.project_id != project_id or memory.deleted_at is not None:
                raise NotFoundError(f"Memory {memory.id} not found.")
            if memory.status in _TERMINAL:
                raise ConflictError(
                    f"Memory {memory.id} is {memory.status} and cannot be disputed."
                )
        conflict, _ = await _create_conflict(
            session,
            locked[first_memory_id],
            locked[second_memory_id],
            conflict_type=kind,
            detected_by=source,
            rule=None,
            reason=redact_text(reason.strip()) if reason else None,
            confidence=confidence,
            auto_resolve=auto_resolve,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return await get_conflict(session, conflict.id)


# --- inspection ------------------------------------------------------------


async def _load_conflict(
    session: AsyncSession,
    conflict_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> MemoryConflict:
    statement = select(MemoryConflict).where(MemoryConflict.id == conflict_id)
    if project_id is not None:
        statement = statement.where(MemoryConflict.project_id == project_id)
    conflict = await session.scalar(statement.execution_options(populate_existing=True))
    if conflict is None:
        raise NotFoundError(f"Conflict {conflict_id} not found.")
    return conflict


async def get_conflict(
    session: AsyncSession,
    conflict_id: uuid.UUID,
    *,
    project_id: uuid.UUID | None = None,
) -> ConflictRead:
    """Return one conflict record, optionally scoped to a project."""
    return ConflictRead.model_validate(
        await _load_conflict(session, conflict_id, project_id)
    )


async def list_conflicts(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    status: ConflictStatus | str | None = None,
    memory_id: uuid.UUID | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[ConflictRead]:
    """List a project's conflicts, newest first."""
    await get_project(session, project_id)
    if not 1 <= limit <= MAX_LIST_LIMIT or offset < 0:
        raise InvalidDataError(
            f"limit must be between 1 and {MAX_LIST_LIMIT} and offset non-negative."
        )
    statement = (
        select(MemoryConflict)
        .where(MemoryConflict.project_id == project_id)
        .order_by(MemoryConflict.created_at.desc(), MemoryConflict.id)
        .limit(limit)
        .offset(offset)
        .execution_options(populate_existing=True)
    )
    if status is not None:
        try:
            statement = statement.where(
                MemoryConflict.status == ConflictStatus(status).value
            )
        except ValueError as exc:
            raise InvalidDataError("Unknown conflict status.") from exc
    if memory_id is not None:
        statement = statement.where(
            or_(
                MemoryConflict.older_memory_id == memory_id,
                MemoryConflict.newer_memory_id == memory_id,
            )
        )
    rows = (await session.execute(statement)).scalars().all()
    return [ConflictRead.model_validate(row) for row in rows]


async def inspect_conflict(
    session: AsyncSession,
    conflict_id: uuid.UUID,
    *,
    project_id: uuid.UUID | None = None,
) -> ConflictDetail:
    """Return a conflict with both memories, evidence, versions and audit.

    A user-deleted side raises ``NotFoundError`` so deleted content is never
    exposed; the conflict can still be listed and dismissed.
    """
    conflict = await _load_conflict(session, conflict_id, project_id)
    sides: dict[str, Any] = {}
    for label, memory_id in (
        ("older", conflict.older_memory_id),
        ("newer", conflict.newer_memory_id),
    ):
        memory = await _get_memory(session, memory_id)
        sides[f"{label}_memory"] = MemoryRead.model_validate(memory)
        sides[f"{label}_provenance"] = await build_provenance(session, memory)
        sides[f"{label}_evidence"] = [
            MemoryEvidenceRead.model_validate(row)
            for row in await list_evidence(session, memory_id)
        ]
        sides[f"{label}_versions"] = [
            MemoryVersionRead.model_validate(row)
            for row in await lifecycle_service.list_versions(session, memory_id)
        ]
        sides[f"{label}_transitions"] = [
            MemoryTransitionRead.model_validate(row)
            for row in await lifecycle_service.list_transitions(session, memory_id)
        ]
    return ConflictDetail(conflict=ConflictRead.model_validate(conflict), **sides)


# --- resolution ------------------------------------------------------------


async def _resolve_locked(
    session: AsyncSession,
    conflict: MemoryConflict,
    action: ConflictResolutionAction,
    locked: dict[uuid.UUID, Memory],
    *,
    actor: str,
    reason: str | None,
) -> list[Any]:
    """Apply a resolution; all involved memory rows must already be locked."""
    older = locked[conflict.older_memory_id]
    newer = locked[conflict.newer_memory_id]
    transitions: list[Any] = []

    async def move(memory: Memory, target: MemoryStatus, **kwargs: Any) -> None:
        row = await _transition(
            session,
            memory,
            target,
            conflict=conflict,
            actor=actor,
            reason=reason,
            **kwargs,
        )
        if row is not None:
            transitions.append(row)

    async def release(memory: Memory, target: MemoryStatus) -> None:
        """Leave ``disputed`` only when no other conflict is still open."""
        others = await _open_conflicts(session, memory.id, exclude_id=conflict.id)
        if others:
            for other in others:
                _remember_status(other, memory.id, target.value)
            await session.flush()
            return
        await move(memory, target)

    loser: Memory | None = None
    if action is ConflictResolutionAction.SUPERSEDE_OLDER:
        loser, winner = older, newer
    elif action is ConflictResolutionAction.SUPERSEDE_NEWER:
        loser, winner = newer, older

    if loser is not None:
        if winner.deleted_at is not None or winner.status in _TERMINAL:
            raise ConflictError(
                f"Memory {winner.id} is no longer current and cannot replace another."
            )
        await move(
            loser, MemoryStatus.SUPERSEDED, replacement_memory_id=winner.id
        )
        _close(conflict, ConflictStatus.RESOLVED, action, actor=actor, reason=reason)
        await session.flush()
        await release(winner, MemoryStatus.ACTIVE)
        # The loser's other open conflicts are moot now.
        for other in await _open_conflicts(session, loser.id):
            _close(
                other,
                ConflictStatus.DISMISSED,
                ConflictResolutionAction.DISMISS,
                actor=actor,
                reason=f"Memory {loser.id} was superseded by conflict {conflict.id}.",
            )
            await session.flush()
            partner_id = (
                other.older_memory_id
                if other.newer_memory_id == loser.id
                else other.newer_memory_id
            )
            partner = locked.get(partner_id) or await lifecycle_service.lock_memory(
                session, partner_id, include_deleted=True
            )
            previous = _previous_status(other, partner_id)
            if partner.status == MemoryStatus.DISPUTED.value and previous:
                await release(partner, MemoryStatus(previous))
    else:
        dismiss = action is ConflictResolutionAction.DISMISS
        _close(
            conflict,
            ConflictStatus.DISMISSED if dismiss else ConflictStatus.RESOLVED,
            action,
            actor=actor,
            reason=reason,
        )
        await session.flush()
        for memory in (older, newer):
            if not dismiss:
                await release(memory, MemoryStatus.ACTIVE)
            elif memory.status == MemoryStatus.DISPUTED.value:
                previous = _previous_status(conflict, memory.id)
                await release(memory, MemoryStatus(previous or "active"))

    await lifecycle_service.increment_project_revision(session, conflict.project_id)
    return transitions


async def resolve_conflict(
    session: AsyncSession,
    conflict_id: uuid.UUID,
    action: ConflictResolutionAction | str,
    *,
    project_id: uuid.UUID | None = None,
    expected_version: int | None = None,
    expected_older_version: int | None = None,
    expected_newer_version: int | None = None,
    actor: str = "user",
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> ConflictResolutionResponse:
    """Resolve an open conflict under optimistic-lock checks.

    ``supersede_older``/``supersede_newer`` keep the other side as the active
    replacement. ``keep_both`` activates both. ``dismiss`` (false positive)
    restores each side's pre-dispute status. A side that still has another open
    conflict stays ``disputed``. Stale versions and already closed conflicts
    raise ``ConflictError`` without changing anything.
    """
    try:
        resolution = ConflictResolutionAction(action)
    except ValueError as exc:
        raise InvalidDataError("Unknown conflict resolution action.") from exc
    expected = lifecycle_service.normalize_expected_version(expected_version)
    expected_sides = (
        lifecycle_service.normalize_expected_version(expected_older_version),
        lifecycle_service.normalize_expected_version(expected_newer_version),
    )
    actor_label = redact_text(actor.strip()) or "user"
    if len(actor_label) > 100:
        raise InvalidDataError("actor must be at most 100 characters.")
    reason_text = redact_text(reason.strip()) if reason else None

    try:
        found = await _load_conflict(session, conflict_id, project_id)
        await _lock_project_conflicts(session, found.project_id)
        conflict = await _load_conflict(session, conflict_id, project_id)
        if conflict.status != _OPEN:
            raise ConflictError(f"Conflict {conflict_id} is already {conflict.status}.")
        if expected is not None and conflict.version != expected:
            raise ConflictError(
                f"Conflict {conflict_id} version conflict: expected version "
                f"{expected}, current version {conflict.version}."
            )

        # Lock every row this resolution may touch before changing any of them.
        sides = (conflict.older_memory_id, conflict.newer_memory_id)
        involved = set(sides)
        for memory_id in sides:
            for other in await _open_conflicts(session, memory_id):
                involved |= {other.older_memory_id, other.newer_memory_id}
        locked = await _lock_memories(session, involved)
        for memory_id, version in zip(sides, expected_sides):
            if version is not None and locked[memory_id].version != version:
                raise ConflictError(
                    f"Memory {memory_id} version conflict: expected version "
                    f"{version}, current version {locked[memory_id].version}."
                )

        if metadata:
            conflict.conflict_metadata = {
                **conflict.conflict_metadata,
                "resolution_metadata": redact_data(dict(metadata)),
            }
            await session.flush()
        transitions = await _resolve_locked(
            session,
            conflict,
            resolution,
            locked,
            actor=actor_label,
            reason=reason_text,
        )
        await session.flush()
        transition_reads = [
            MemoryTransitionRead.model_validate(row) for row in transitions
        ]
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await _load_conflict(session, conflict_id)
    memories = []
    for memory_id in (stored.older_memory_id, stored.newer_memory_id):
        memory = await _get_memory(
            session, memory_id, include_deleted=True
        )
        memories.append(MemoryRead.model_validate(memory))
    logger.info("Resolved conflict %s with %s", conflict_id, resolution.value)
    return ConflictResolutionResponse(
        conflict=ConflictRead.model_validate(stored),
        older_memory=memories[0],
        newer_memory=memories[1],
        transitions=transition_reads,
    )
