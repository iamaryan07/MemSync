"""Centralized memory lifecycle, version snapshots and revision service.

All memory status transitions, version snapshot creation, transition-history
recording, project revision increments and optimistic-lock checks live here.
Callers (memory CRUD, extraction, conflict resolution, consolidation, deletion
and administrative tooling) must go through this service rather than mutating
``Memory.status``/``Memory.version`` or ``Project.memory_revision`` directly.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes, joinedload
from sqlalchemy.orm.util import identity_key

from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_data, redact_text
from app.database.models import (
    Memory,
    MemoryLifecycleTransition,
    MemoryRelation,
    MemoryVersion,
    Project,
)
from app.schemas.memory import MemoryStatus

logger = get_logger(__name__)

#: Relation type linking a superseded memory to its replacement.
SUPERSEDED_BY_RELATION = "superseded_by"

#: Valid lifecycle transitions. ``superseded`` and ``expired`` are terminal
#: historical states; a memory in either state is never silently reactivated.
VALID_TRANSITIONS: dict[MemoryStatus, frozenset[MemoryStatus]] = {
    MemoryStatus.CANDIDATE: frozenset(
        {
            MemoryStatus.ACTIVE,
            MemoryStatus.SUPERSEDED,
            MemoryStatus.DISPUTED,
            MemoryStatus.EXPIRED,
        }
    ),
    MemoryStatus.ACTIVE: frozenset(
        {
            MemoryStatus.SUPERSEDED,
            MemoryStatus.DISPUTED,
            MemoryStatus.EXPIRED,
        }
    ),
    MemoryStatus.DISPUTED: frozenset(
        {
            MemoryStatus.ACTIVE,
            MemoryStatus.SUPERSEDED,
            MemoryStatus.EXPIRED,
        }
    ),
    MemoryStatus.SUPERSEDED: frozenset(),
    MemoryStatus.EXPIRED: frozenset(),
}

_ACTION_BY_TARGET: dict[MemoryStatus, str] = {
    MemoryStatus.CANDIDATE: "candidate",
    MemoryStatus.ACTIVE: "activate",
    MemoryStatus.SUPERSEDED: "supersede",
    MemoryStatus.DISPUTED: "dispute",
    MemoryStatus.EXPIRED: "expire",
}


def coerce_status(status: MemoryStatus | str) -> MemoryStatus:
    """Return a validated ``MemoryStatus`` or raise ``InvalidDataError``."""
    if isinstance(status, MemoryStatus):
        return status
    raw = str(status)
    try:
        return MemoryStatus(raw)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in MemoryStatus)
        raise InvalidDataError(
            f"Unknown memory status {raw!r}. Allowed: {allowed}."
        ) from exc


def allowed_transitions(status: MemoryStatus | str) -> tuple[MemoryStatus, ...]:
    """Return valid target statuses for ``status`` in deterministic order."""
    current = coerce_status(status)
    return tuple(sorted(VALID_TRANSITIONS[current], key=lambda item: item.value))


def validate_transition(
    from_status: MemoryStatus | str, to_status: MemoryStatus | str
) -> None:
    """Validate a lifecycle transition or raise ``ConflictError``."""
    current = coerce_status(from_status)
    target = coerce_status(to_status)
    if target not in VALID_TRANSITIONS[current]:
        allowed = ", ".join(item.value for item in allowed_transitions(current))
        allowed_text = allowed or "none (terminal state)"
        raise ConflictError(
            f"Invalid memory lifecycle transition {current.value!r} -> "
            f"{target.value!r}. Allowed from {current.value!r}: {allowed_text}."
        )


def normalize_expected_version(expected_version: int | None) -> int | None:
    """Validate an optional optimistic-lock expected version."""
    if expected_version is None:
        return None
    if (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 1
    ):
        raise InvalidDataError("expected_version must be a positive integer.")
    return expected_version


def _normalized_label(
    value: str | None,
    *,
    default: str,
    max_length: int,
    field_name: str,
) -> str:
    raw = default if value is None else value
    if not isinstance(raw, str):
        raise InvalidDataError(f"{field_name} must be a string.")
    normalized = redact_text(raw.strip()) or default
    if len(normalized) > max_length:
        raise InvalidDataError(
            f"{field_name} must be at most {max_length} characters."
        )
    return normalized


def _normalized_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise InvalidDataError("reason must be a string.")
    normalized = redact_text(reason.strip())
    return normalized or None


def _normalized_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise InvalidDataError("metadata must be a JSON object.")
    redacted = redact_data(dict(metadata))
    return dict(redacted)


def create_version_snapshot(
    memory: Memory,
    *,
    version: int | None = None,
    memory_id: uuid.UUID | None = None,
) -> MemoryVersion:
    """Build an immutable version snapshot from the current memory state."""
    snapshot_version = int(memory.version if version is None else version)
    resolved_memory_id = memory.id if memory_id is None else memory_id
    return MemoryVersion(
        memory_id=resolved_memory_id,
        version=snapshot_version,
        title=memory.title,
        content=memory.content,
        memory_type=memory.memory_type,
        category=memory.category,
        status=memory.status,
        confidence=memory.confidence,
        importance=memory.importance,
        extraction_method=memory.extraction_method,
        user_confirmed=memory.user_confirmed,
        source_agent_id=memory.source_agent_id,
        source_event_id=memory.source_event_id,
        source_session_id=memory.source_session_id,
    )


def _build_transition(
    memory: Memory,
    *,
    action: str,
    from_status: str | None,
    to_status: str | None,
    actor: str,
    reason: str | None,
    version: int | None,
    metadata: dict[str, Any],
) -> MemoryLifecycleTransition:
    return MemoryLifecycleTransition(
        memory_id=memory.id,
        project_id=memory.project_id,
        action=action,
        from_status=from_status,
        to_status=to_status,
        actor=actor,
        reason=reason,
        memory_version=version,
        memory_title=redact_text(memory.title)[:500],
        transition_metadata=metadata,
    )


async def increment_project_revision(
    session: AsyncSession, project_id: uuid.UUID
) -> int:
    """Atomically increment and return a project's memory revision.

    A single SQL ``UPDATE ... RETURNING`` locks the project row for the rest of
    the transaction, serializing concurrent writes and keeping the revision in
    the same transaction as the memory change. If the transaction rolls back,
    the revision rolls back too. Any Project instance already loaded in the
    session is synchronized without expiring unrelated attributes.
    """
    result = await session.execute(
        update(Project)
        .where(Project.id == project_id)
        .values(memory_revision=Project.memory_revision + 1)
        .returning(Project.memory_revision, Project.updated_at)
        .execution_options(synchronize_session=False)
    )
    row = result.one_or_none()
    if row is None:
        raise NotFoundError(f"Project {project_id} not found.")

    revision = int(row.memory_revision)
    loaded_project = session.identity_map.get(identity_key(Project, project_id))
    if loaded_project is not None:
        attributes.set_committed_value(loaded_project, "memory_revision", revision)
        attributes.set_committed_value(
            loaded_project, "updated_at", row.updated_at
        )
    return revision


async def initialize_memory(
    session: AsyncSession,
    memory: Memory,
    *,
    actor: str = "explicit",
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> MemoryVersion:
    """Persist initial lifecycle state, version 1 snapshot and revision bump.

    The caller owns the transaction boundary and commits/rolls back around this
    call (``memory_service.create_memory`` does so). Autoflush is not assumed.
    """
    if memory.status is None:
        memory.status = MemoryStatus.ACTIVE.value
    memory.status = coerce_status(memory.status).value
    memory.version = 1
    memory.title = redact_text(memory.title)
    memory.content = redact_text(memory.content)

    actor_label = _normalized_label(
        actor, default="explicit", max_length=100, field_name="actor"
    )
    reason_text = _normalized_reason(reason)
    transition_metadata = _normalized_metadata(metadata)

    session.add(memory)
    await session.flush()

    snapshot = create_version_snapshot(
        memory, version=int(memory.version), memory_id=memory.id
    )
    session.add(snapshot)
    session.add(
        _build_transition(
            memory,
            action="create",
            from_status=None,
            to_status=memory.status,
            actor=actor_label,
            reason=reason_text,
            version=int(memory.version),
            metadata=transition_metadata,
        )
    )
    await increment_project_revision(session, memory.project_id)
    return snapshot


async def _load_memory(session: AsyncSession, memory_id: uuid.UUID) -> Memory:
    memory = await session.scalar(
        select(Memory)
        .options(joinedload(Memory.source_agent))
        .where(Memory.id == memory_id)
        .execution_options(populate_existing=True)
    )
    if memory is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return memory


async def lock_memory(
    session: AsyncSession, memory_id: uuid.UUID
) -> Memory:
    """Lock a memory row for update and return it with provenance loaded."""
    locked_id = await session.scalar(
        select(Memory.id).where(Memory.id == memory_id).with_for_update()
    )
    if locked_id is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return await _load_memory(session, memory_id)


async def record_memory_update(
    session: AsyncSession, memory: Memory
) -> MemoryVersion:
    """Increment version, append an immutable snapshot and bump revision.

    The caller must already have applied the field changes to ``memory`` and
    owns commit/rollback. Redaction is reapplied before persistence.
    """
    if memory.id is None:
        raise InvalidDataError("Memory must be persisted before recording an update.")
    memory.title = redact_text(memory.title)
    memory.content = redact_text(memory.content)
    next_version = int(memory.version) + 1
    memory.version = next_version
    snapshot = create_version_snapshot(
        memory, version=next_version, memory_id=memory.id
    )
    session.add(snapshot)
    await increment_project_revision(session, memory.project_id)
    return snapshot


async def _apply_transition_internal(
    session: AsyncSession,
    memory_id: uuid.UUID,
    to_status: MemoryStatus | str,
    *,
    actor: str,
    reason: str | None,
    expected_version: int | None,
    metadata: Mapping[str, Any] | None,
    action: str | None,
    replacement_memory_id: uuid.UUID | None,
) -> tuple[Memory, MemoryLifecycleTransition]:
    target = coerce_status(to_status)
    expected = normalize_expected_version(expected_version)
    actor_label = _normalized_label(
        actor, default="system", max_length=100, field_name="actor"
    )
    reason_text = _normalized_reason(reason)
    transition_metadata = _normalized_metadata(metadata)
    action_label = _normalized_label(
        action if action is not None else _ACTION_BY_TARGET[target],
        default=_ACTION_BY_TARGET[target],
        max_length=50,
        field_name="action",
    )

    memory = await lock_memory(session, memory_id)
    if expected is not None and int(memory.version) != expected:
        raise ConflictError(
            f"Memory {memory_id} version conflict: expected version {expected}, "
            f"current version {memory.version}."
        )
    validate_transition(memory.status, target)

    replacement: Memory | None = None
    if replacement_memory_id is not None:
        if target is not MemoryStatus.SUPERSEDED:
            raise InvalidDataError(
                "replacement_memory_id is only valid when transitioning to "
                "'superseded'."
            )
        if replacement_memory_id == memory_id:
            raise InvalidDataError("A memory cannot be superseded by itself.")
        replacement = await session.get(Memory, replacement_memory_id)
        if replacement is None:
            raise NotFoundError(f"Memory {replacement_memory_id} not found.")
        if replacement.project_id != memory.project_id:
            raise InvalidDataError(
                "Replacement memory belongs to another project."
            )
        transition_metadata["replacement_memory_id"] = str(replacement.id)

    previous_status = coerce_status(memory.status)
    new_version = int(memory.version) + 1
    memory.status = target.value
    memory.version = new_version
    session.add(
        create_version_snapshot(
            memory, version=new_version, memory_id=memory.id
        )
    )

    if replacement is not None:
        existing_relation = await session.scalar(
            select(MemoryRelation.id).where(
                MemoryRelation.from_memory_id == memory.id,
                MemoryRelation.to_memory_id == replacement.id,
                MemoryRelation.relation_type == SUPERSEDED_BY_RELATION,
            )
        )
        if existing_relation is None:
            session.add(
                MemoryRelation(
                    from_memory_id=memory.id,
                    to_memory_id=replacement.id,
                    relation_type=SUPERSEDED_BY_RELATION,
                )
            )

    transition = _build_transition(
        memory,
        action=action_label,
        from_status=previous_status.value,
        to_status=target.value,
        actor=actor_label,
        reason=reason_text,
        version=new_version,
        metadata=transition_metadata,
    )
    session.add(transition)
    await increment_project_revision(session, memory.project_id)
    return memory, transition


async def apply_transition(
    session: AsyncSession,
    memory_id: uuid.UUID,
    to_status: MemoryStatus | str,
    *,
    actor: str = "system",
    reason: str | None = None,
    expected_version: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    action: str | None = None,
    replacement_memory_id: uuid.UUID | None = None,
) -> Memory:
    """Apply a lifecycle transition without committing the transaction.

    The memory row is locked and the expected version (when supplied) is
    checked before mutating. A new memory version snapshot, lifecycle
    transition history row, optional ``superseded_by`` relation and project
    revision increment are staged in the same transaction. On any failure the
    caller must roll back the transaction.
    """
    memory, _ = await _apply_transition_internal(
        session,
        memory_id,
        to_status,
        actor=actor,
        reason=reason,
        expected_version=expected_version,
        metadata=metadata,
        action=action,
        replacement_memory_id=replacement_memory_id,
    )
    return memory


async def transition_memory_record(
    session: AsyncSession,
    memory_id: uuid.UUID,
    to_status: MemoryStatus | str,
    *,
    actor: str = "system",
    reason: str | None = None,
    expected_version: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    action: str | None = None,
    replacement_memory_id: uuid.UUID | None = None,
) -> tuple[Memory, MemoryLifecycleTransition]:
    """Transactionally transition a memory and return it with its audit row."""
    try:
        _, transition = await _apply_transition_internal(
            session,
            memory_id,
            to_status,
            actor=actor,
            reason=reason,
            expected_version=expected_version,
            metadata=metadata,
            action=action,
            replacement_memory_id=replacement_memory_id,
        )
        await session.flush()
        transition_id = transition.id
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await _load_memory(session, memory_id)
    stored_transition = await session.scalar(
        select(MemoryLifecycleTransition)
        .where(MemoryLifecycleTransition.id == transition_id)
        .execution_options(populate_existing=True)
    )
    if stored_transition is None:  # pragma: no cover - defensive
        raise NotFoundError(
            f"Lifecycle transition {transition_id} for memory {memory_id} not found."
        )
    logger.info(
        "Transitioned memory %s to %s (version %s)",
        memory_id,
        stored.status,
        stored.version,
    )
    return stored, stored_transition


async def transition_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    to_status: MemoryStatus | str,
    *,
    actor: str = "system",
    reason: str | None = None,
    expected_version: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    action: str | None = None,
    replacement_memory_id: uuid.UUID | None = None,
) -> Memory:
    """Transactionally transition a memory's lifecycle status and commit."""
    stored, _ = await transition_memory_record(
        session,
        memory_id,
        to_status,
        actor=actor,
        reason=reason,
        expected_version=expected_version,
        metadata=metadata,
        action=action,
        replacement_memory_id=replacement_memory_id,
    )
    return stored


async def list_transitions(
    session: AsyncSession, memory_id: uuid.UUID
) -> list[MemoryLifecycleTransition]:
    """Return transition history for an existing memory in chronological order."""
    exists = await session.scalar(
        select(Memory.id).where(Memory.id == memory_id)
    )
    if exists is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    result = await session.execute(
        select(MemoryLifecycleTransition)
        .where(MemoryLifecycleTransition.memory_id == memory_id)
        .order_by(
            MemoryLifecycleTransition.created_at,
            MemoryLifecycleTransition.memory_version,
            MemoryLifecycleTransition.id,
        )
    )
    return list(result.scalars().all())


async def get_transition_for_version(
    session: AsyncSession, memory_id: uuid.UUID, version: int
) -> MemoryLifecycleTransition:
    """Return the lifecycle audit row recorded for ``memory_id`` at ``version``."""
    transition = await session.scalar(
        select(MemoryLifecycleTransition)
        .where(
            MemoryLifecycleTransition.memory_id == memory_id,
            MemoryLifecycleTransition.memory_version == version,
        )
        .order_by(
            MemoryLifecycleTransition.created_at.desc(),
            MemoryLifecycleTransition.id.desc(),
        )
        .limit(1)
    )
    if transition is None:
        raise NotFoundError(
            f"No lifecycle transition recorded for memory {memory_id} version {version}."
        )
    return transition


async def list_versions(
    session: AsyncSession, memory_id: uuid.UUID
) -> list[MemoryVersion]:
    """Return immutable version snapshots for an existing memory, oldest first."""
    exists = await session.scalar(
        select(Memory.id).where(Memory.id == memory_id)
    )
    if exists is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    result = await session.execute(
        select(MemoryVersion)
        .where(MemoryVersion.memory_id == memory_id)
        .order_by(MemoryVersion.version, MemoryVersion.created_at, MemoryVersion.id)
    )
    return list(result.scalars().all())
