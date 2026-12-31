"""Centralized memory lifecycle, version snapshots and revision service.

All memory status transitions, version snapshot creation, transition-history
recording, project revision increments and optimistic-lock checks live here.
Callers (memory CRUD, extraction, conflict resolution, consolidation, deletion
and administrative tooling) must go through this service rather than mutating
``Memory.status``/``Memory.version`` or ``Project.memory_revision`` directly.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes, joinedload
from sqlalchemy.orm.util import identity_key

from app.core.config import Settings, get_settings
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
from app.schemas.memory import MemoryCategory, MemoryStatus
from app.services import retrieval_cache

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

#: Lifecycle states that remain eligible for policy-driven expiration.
EXPIRABLE_STATUSES: frozenset[MemoryStatus] = frozenset(
    {MemoryStatus.CANDIDATE, MemoryStatus.ACTIVE, MemoryStatus.DISPUTED}
)

#: Audit action labels kept distinct across lifecycle, deletion and purge flows.
ACTION_EXPIRE = "expire"
ACTION_DELETE = "delete"
ACTION_PURGE = "purge"


@dataclass(frozen=True)
class ExpirationPolicy:
    """Configurable category/type/relevance policy for automatic expiration.

    ``category_windows`` maps memory category to the maximum age since the
    memory was last updated. ``memory_type_windows`` can override the category
    window for a specific memory type. A ``None`` window disables automatic
    expiration for that category/type. Memories whose importance/relevance is
    at or above ``protect_importance_at_or_above`` are retained regardless of
    age; set it to ``None`` to disable relevance protection.
    """

    category_windows: Mapping[MemoryCategory, timedelta | None]
    memory_type_windows: Mapping[str, timedelta | None] = field(default_factory=dict)
    protect_importance_at_or_above: float | None = 0.8

    def __post_init__(self) -> None:
        normalized_category: dict[MemoryCategory, timedelta | None] = {}
        for category, window in self.category_windows.items():
            key = (
                category
                if isinstance(category, MemoryCategory)
                else MemoryCategory(str(category))
            )
            _validate_window(window, f"category {key.value}")
            normalized_category[key] = window
        object.__setattr__(self, "category_windows", normalized_category)

        normalized_types: dict[str, timedelta | None] = {}
        for memory_type, window in self.memory_type_windows.items():
            if not isinstance(memory_type, str) or not memory_type.strip():
                raise InvalidDataError("memory_type_windows keys must be non-empty strings.")
            _validate_window(window, f"memory type {memory_type}")
            normalized_types[memory_type.strip().lower()] = window
        object.__setattr__(self, "memory_type_windows", normalized_types)

        threshold = self.protect_importance_at_or_above
        if threshold is not None and (
            isinstance(threshold, bool)
            or not isinstance(threshold, (int, float))
            or not 0.0 <= float(threshold) <= 1.0
        ):
            raise InvalidDataError(
                "protect_importance_at_or_above must be between 0 and 1 or None."
            )

    def window_for(self, memory: Memory) -> timedelta | None:
        """Return the effective expiration window for ``memory``."""
        memory_type = str(memory.memory_type).strip().lower()
        if memory_type in self.memory_type_windows:
            return self.memory_type_windows[memory_type]
        try:
            category = MemoryCategory(str(memory.category))
        except ValueError as exc:
            raise InvalidDataError(
                f"Unknown memory category {memory.category!r}."
            ) from exc
        return self.category_windows.get(category)


@dataclass(frozen=True)
class ExpirationDecision:
    """Result of evaluating one memory against an expiration policy."""

    eligible: bool
    due: bool
    window: timedelta | None
    window_seconds: int | None
    age_seconds: int
    due_at: datetime | None
    protected_by_importance: bool
    reason: str


@dataclass(frozen=True)
class ExpirationRunResult:
    """Summary of a policy-driven expiration run."""

    expired_memory_ids: tuple[uuid.UUID, ...]
    evaluated_at: datetime
    dry_run: bool = False

    @property
    def expired_count(self) -> int:
        return len(self.expired_memory_ids)


@dataclass(frozen=True)
class PurgeResult:
    """Summary of an administrative permanent-purge run."""

    purged_memory_ids: tuple[uuid.UUID, ...]
    cutoff: datetime
    project_id: uuid.UUID | None = None

    @property
    def purged_count(self) -> int:
        return len(self.purged_memory_ids)


def _validate_window(window: timedelta | None, label: str) -> None:
    if window is None:
        return
    if not isinstance(window, timedelta):
        raise InvalidDataError(f"Expiration window for {label} must be a timedelta.")
    if window <= timedelta(0):
        raise InvalidDataError(f"Expiration window for {label} must be positive.")


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise InvalidDataError("now must be a datetime.")
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _normalize_retention_days(retention_days: int | None) -> int:
    if retention_days is None:
        retention_days = get_settings().deleted_memory_retention_days
    if (
        isinstance(retention_days, bool)
        or not isinstance(retention_days, int)
        or retention_days < 0
    ):
        raise InvalidDataError(
            "deleted_memory_retention_days must be a non-negative integer."
        )
    return retention_days


def build_expiration_policy(settings: Settings | None = None) -> ExpirationPolicy:
    """Build the default expiration policy from runtime settings."""
    resolved = settings or get_settings()
    working_hours = resolved.working_memory_expiration_hours
    episodic_days = resolved.episodic_memory_expiration_days
    semantic_days = resolved.semantic_memory_expiration_days
    if isinstance(working_hours, bool) or working_hours < 0:
        raise InvalidDataError(
            "working_memory_expiration_hours must be a non-negative integer."
        )
    if isinstance(episodic_days, bool) or episodic_days < 0:
        raise InvalidDataError(
            "episodic_memory_expiration_days must be a non-negative integer."
        )
    if isinstance(semantic_days, bool) or semantic_days < 0:
        raise InvalidDataError(
            "semantic_memory_expiration_days must be a non-negative integer."
        )

    working_window = (
        timedelta(hours=working_hours) if working_hours > 0 else None
    )
    episodic_window = (
        timedelta(days=episodic_days) if episodic_days > 0 else None
    )
    semantic_window = (
        timedelta(days=semantic_days) if semantic_days > 0 else None
    )
    threshold = resolved.memory_expiration_protect_importance
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not 0.0 <= float(threshold) <= 1.0
    ):
        raise InvalidDataError(
            "memory_expiration_protect_importance must be between 0 and 1."
        )
    return ExpirationPolicy(
        category_windows={
            MemoryCategory.WORKING: working_window,
            MemoryCategory.EPISODIC: episodic_window,
            MemoryCategory.SEMANTIC: semantic_window,
        },
        # Explicit memory-type policy: working tasks and episodic bugfixes use
        # their category windows. Other durable memory types inherit category.
        memory_type_windows={
            "task": working_window,
            "bugfix": episodic_window,
        },
        protect_importance_at_or_above=float(threshold),
    )


def evaluate_expiration_policy(
    memory: Memory,
    *,
    now: datetime | None = None,
    policy: ExpirationPolicy | None = None,
) -> ExpirationDecision:
    """Decide whether ``memory`` is due for expiration under ``policy``.

    Age is measured from ``updated_at`` so recently revised/relevant memories
    receive a fresh window. User-deleted, terminal and otherwise ineligible
    memories are never auto-expired. Relevance uses the persisted importance
    score; high-relevance memories can be protected from automatic expiration.
    """
    resolved_now = _normalize_now(now)
    resolved_policy = policy or build_expiration_policy()
    try:
        status = coerce_status(memory.status)
    except InvalidDataError:
        status = None
    eligible = memory.deleted_at is None and status in EXPIRABLE_STATUSES

    reference = memory.updated_at or memory.created_at
    reference_dt = _normalize_now(reference)
    age = resolved_now - reference_dt
    age_seconds = max(0, int(age.total_seconds()))
    window = resolved_policy.window_for(memory) if eligible else None
    threshold = resolved_policy.protect_importance_at_or_above
    importance = float(memory.importance if memory.importance is not None else 0.0)
    protected = (
        eligible
        and window is not None
        and threshold is not None
        and importance >= float(threshold)
    )

    if not eligible:
        if memory.deleted_at is not None:
            reason = "user-deleted memories are excluded from automatic expiration"
        else:
            reason = f"status {memory.status!r} is not eligible for expiration"
        return ExpirationDecision(
            eligible=False,
            due=False,
            window=window,
            window_seconds=int(window.total_seconds()) if window else None,
            age_seconds=age_seconds,
            due_at=None,
            protected_by_importance=False,
            reason=reason,
        )
    if window is None:
        return ExpirationDecision(
            eligible=True,
            due=False,
            window=None,
            window_seconds=None,
            age_seconds=age_seconds,
            due_at=None,
            protected_by_importance=False,
            reason="expiration policy is disabled for this category/type",
        )
    due_at = reference_dt + window
    if protected:
        return ExpirationDecision(
            eligible=True,
            due=False,
            window=window,
            window_seconds=int(window.total_seconds()),
            age_seconds=age_seconds,
            due_at=due_at,
            protected_by_importance=True,
            reason=(
                f"importance {importance:.3f} meets or exceeds protection "
                f"threshold {float(threshold):.3f}"
            ),
        )
    due = resolved_now >= due_at
    return ExpirationDecision(
        eligible=True,
        due=due,
        window=window,
        window_seconds=int(window.total_seconds()),
        age_seconds=age_seconds,
        due_at=due_at,
        protected_by_importance=False,
        reason=(
            "expiration window elapsed"
            if due
            else f"expiration window ends at {due_at.isoformat()}"
        ),
    )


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
    created_at: datetime | None = None,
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
        # Use an application-side timestamp so multiple audit events recorded
        # inside one database transaction retain deterministic chronological
        # order (PostgreSQL ``now()`` is constant for the whole transaction).
        created_at=created_at or datetime.now(timezone.utc),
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
    retrieval_cache.mark_project_changed(session, project_id)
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


async def _load_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    include_deleted: bool = False,
) -> Memory:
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


async def lock_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    include_deleted: bool = False,
) -> Memory:
    """Lock a memory row for update and return it with provenance loaded.

    User-deleted memories are treated as not found for ordinary mutations;
    administrative retention/purge paths explicitly pass ``include_deleted``.
    """
    lock_statement = select(Memory.id).where(Memory.id == memory_id)
    if not include_deleted:
        lock_statement = lock_statement.where(Memory.deleted_at.is_(None))
    locked_id = await session.scalar(lock_statement.with_for_update())
    if locked_id is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    return await _load_memory(session, memory_id, include_deleted=include_deleted)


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
    state = inspect(memory)
    if any(state.attrs[name].history.has_changes() for name in ("title", "content")):
        # The stored vector described the old text.
        memory.embedding = None
        memory.embedding_provider = None
        memory.embedding_model = None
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
    restoring: bool = False,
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
    if not restoring:
        validate_transition(memory.status, target)
    elif (memory.status, target) != (
        MemoryStatus.DISPUTED.value,
        MemoryStatus.CANDIDATE,
    ):
        raise ConflictError("Only a disputed memory can be restored to candidate.")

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


async def apply_transition_record(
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
    """Apply a lifecycle transition without committing, returning the audit row.

    This is the multi-step transactional counterpart of ``apply_transition``:
    callers that must atomically combine a lifecycle transition with their own
    records (for example conflict resolution) can stage both writes in one
    transaction and commit once.
    """
    return await _apply_transition_internal(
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


async def restore_disputed_candidate_record(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    actor: str = "system",
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[Memory, MemoryLifecycleTransition]:
    """Undo a dismissed dispute on a former candidate, without committing.

    ``disputed -> candidate`` is deliberately absent from
    ``VALID_TRANSITIONS``: callers cannot request it, only conflict dismissal
    uses it so that a false positive never activates an unreviewed candidate.
    """
    return await _apply_transition_internal(
        session,
        memory_id,
        MemoryStatus.CANDIDATE,
        actor=actor,
        reason=reason,
        expected_version=None,
        metadata=metadata,
        action="restore",
        replacement_memory_id=None,
        restoring=True,
    )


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
    """Transactionally transition a memory and return it with its audit row.

    A change made here settles the memory's open conflicts, so their other
    side does not stay disputed.
    """
    # conflict_service builds on this module, so it is imported lazily.
    from app.services import conflict_service

    target = coerce_status(to_status)
    try:
        if target is not MemoryStatus.DISPUTED:
            await conflict_service.lock_for_lifecycle_change(session, [memory_id])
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
        if target is not MemoryStatus.DISPUTED:
            await conflict_service.close_conflicts_of(
                session,
                memory_id,
                actor=transition.actor or actor,
                reason=f"Memory {memory_id} was moved to {target.value}.",
            )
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


async def expire_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    actor: str = "expiration_policy",
    reason: str | None = None,
    expected_version: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> Memory:
    """Mark one memory expired without deleting it or its history."""
    resolved_now = _normalize_now(now)
    if metadata is not None and not isinstance(metadata, Mapping):
        raise InvalidDataError("metadata must be a JSON object.")
    transition_metadata: dict[str, Any] = dict(metadata or {})
    transition_metadata.setdefault("operation", "expiration")
    transition_metadata.setdefault("expired_at", resolved_now.isoformat())
    return await transition_memory(
        session,
        memory_id,
        MemoryStatus.EXPIRED,
        actor=actor,
        reason=reason or "Marked expired",
        expected_version=expected_version,
        metadata=transition_metadata,
        action=ACTION_EXPIRE,
    )


async def expire_due_memories(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    now: datetime | None = None,
    policy: ExpirationPolicy | None = None,
    limit: int = 1000,
    actor: str = "expiration_policy",
    reason: str | None = None,
    dry_run: bool = False,
) -> ExpirationRunResult:
    """Apply configurable expiration policy to due, non-deleted memories.

    Expiration is a lifecycle transition only: the memory row, versions,
    evidence and relations are retained and no deletion metadata is written.
    A batch is committed atomically; any failure rolls back all transitions and
    project-revision increments from the run.
    """
    resolved_now = _normalize_now(now)
    resolved_policy = policy or build_expiration_policy()
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise InvalidDataError("limit must be between 1 and 10000.")
    actor_label = _normalized_label(
        actor, default="expiration_policy", max_length=100, field_name="actor"
    )
    reason_text = _normalized_reason(reason)
    if project_id is not None:
        exists = await session.scalar(
            select(Project.id).where(Project.id == project_id)
        )
        if exists is None:
            raise NotFoundError(f"Project {project_id} not found.")

    statement = (
        select(Memory)
        .options(joinedload(Memory.source_agent))
        .where(
            Memory.deleted_at.is_(None),
            Memory.status.in_([status.value for status in EXPIRABLE_STATUSES]),
        )
        .order_by(Memory.updated_at, Memory.id)
        .execution_options(populate_existing=True)
    )
    if project_id is not None:
        statement = statement.where(Memory.project_id == project_id)
    result = await session.execute(statement)

    due: list[tuple[Memory, ExpirationDecision]] = []
    seen: set[uuid.UUID] = set()
    for memory in result.scalars().all():
        if memory.id in seen:
            continue
        decision = evaluate_expiration_policy(
            memory, now=resolved_now, policy=resolved_policy
        )
        if not decision.due:
            continue
        seen.add(memory.id)
        due.append((memory, decision))
        if len(due) >= limit:
            break

    if dry_run or not due:
        return ExpirationRunResult(
            expired_memory_ids=tuple(memory.id for memory, _ in due),
            evaluated_at=resolved_now,
            dry_run=dry_run,
        )

    from app.services import conflict_service

    try:
        due_ids = [memory.id for memory, _ in due]
        await conflict_service.lock_for_lifecycle_change(session, due_ids)
        for memory, decision in due:
            details: dict[str, Any] = {
                "operation": "expiration",
                "policy": "category_type_relevance",
                "category": memory.category,
                "memory_type": memory.memory_type,
                "importance": memory.importance,
                "expired_at": resolved_now.isoformat(),
                "window_seconds": decision.window_seconds,
                "due_at": decision.due_at.isoformat() if decision.due_at else None,
                "age_seconds": decision.age_seconds,
            }
            await _apply_transition_internal(
                session,
                memory.id,
                MemoryStatus.EXPIRED,
                actor=actor_label,
                reason=reason_text
                or "Expired automatically after its policy window elapsed.",
                expected_version=int(memory.version),
                metadata=details,
                action=ACTION_EXPIRE,
                replacement_memory_id=None,
            )
        await session.flush()
        # Close conflicts only after every due memory is expired, so partners
        # that are also due are not restored first.
        for memory_id in due_ids:
            await conflict_service.close_conflicts_of(
                session,
                memory_id,
                actor=actor_label,
                reason=f"Memory {memory_id} expired.",
            )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    logger.info(
        "Expired %s memories under expiration policy", len(due)
    )
    return ExpirationRunResult(
        expired_memory_ids=tuple(memory.id for memory, _ in due),
        evaluated_at=resolved_now,
        dry_run=False,
    )


# Convenient descriptive aliases for callers integrating policy jobs.
expire_memories = expire_due_memories
run_expiration_policy = expire_due_memories


async def soft_delete_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    actor: str = "user",
    reason: str | None = None,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> Memory:
    """User-delete a memory while retaining its record, versions and audit.

    Deletion is intentionally separate from expiration/supersession: the
    lifecycle status and version snapshot history remain untouched, while
    ``deleted_at``/``deleted_by``/``deletion_reason``/``purge_after`` are set.
    The memory immediately disappears from ordinary retrieval and API reads; it
    stays available only for administrative retention inspection until purged.
    """
    deleted_at = _normalize_now(now)
    actor_label = _normalized_label(
        actor, default="user", max_length=100, field_name="actor"
    )
    reason_text = _normalized_reason(reason)
    retention = _normalize_retention_days(retention_days)
    purge_after = deleted_at + timedelta(days=retention)
    metadata = _normalized_metadata(
        {
            "operation": "user_deletion",
            "deleted_at": deleted_at.isoformat(),
            "deleted_by": actor_label,
            "deletion_reason": reason_text,
            "purge_after": purge_after.isoformat(),
            "retention_days": retention,
        }
    )

    from app.services import conflict_service

    try:
        await conflict_service.lock_for_lifecycle_change(session, [memory_id])
        memory = await lock_memory(session, memory_id)
        memory.deleted_at = deleted_at
        memory.deleted_by = actor_label
        memory.deletion_reason = reason_text
        memory.purge_after = purge_after
        session.add(
            _build_transition(
                memory,
                action=ACTION_DELETE,
                from_status=memory.status,
                to_status=memory.status,
                actor=actor_label,
                reason=reason_text,
                version=int(memory.version),
                metadata=metadata,
            )
        )
        await increment_project_revision(session, memory.project_id)
        await session.flush()
        await conflict_service.close_conflicts_of(
            session,
            memory_id,
            actor=actor_label,
            reason=f"Memory {memory_id} was deleted.",
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await _load_memory(session, memory_id, include_deleted=True)
    logger.info("User-deleted memory %s (retained until %s)", memory_id, purge_after)
    return stored


async def delete_user_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    actor: str = "user",
    reason: str | None = None,
    now: datetime | None = None,
    retention_days: int | None = None,
) -> Memory:
    """Alias for :func:`soft_delete_memory` with explicit user semantics."""
    return await soft_delete_memory(
        session,
        memory_id,
        actor=actor,
        reason=reason,
        now=now,
        retention_days=retention_days,
    )


def is_purge_eligible(memory: Memory, *, now: datetime | None = None) -> bool:
    """Return whether a retained user-deleted memory may be permanently purged."""
    if memory.deleted_at is None or memory.purge_after is None:
        return False
    return _normalize_now(memory.purge_after) <= _normalize_now(now)


async def list_deleted_memories(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    eligible_only: bool = False,
    now: datetime | None = None,
    limit: int = 500,
) -> list[Memory]:
    """List retained user-deleted memories for administrative inspection."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
        raise InvalidDataError("limit must be between 1 and 5000.")
    resolved_now = _normalize_now(now)
    if project_id is not None:
        exists = await session.scalar(
            select(Project.id).where(Project.id == project_id)
        )
        if exists is None:
            raise NotFoundError(f"Project {project_id} not found.")
    statement = (
        select(Memory)
        .options(joinedload(Memory.source_agent))
        .where(Memory.deleted_at.is_not(None))
        .order_by(Memory.deleted_at.desc(), Memory.id.desc())
        .limit(limit)
        .execution_options(populate_existing=True)
    )
    if project_id is not None:
        statement = statement.where(Memory.project_id == project_id)
    if eligible_only:
        statement = statement.where(
            Memory.purge_after.is_not(None),
            Memory.purge_after <= resolved_now,
        )
    result = await session.execute(statement)
    return list(result.scalars().all())


async def _stage_purge(
    session: AsyncSession,
    memory: Memory,
    *,
    purged_at: datetime,
    actor: str,
    reason: str | None,
) -> MemoryLifecycleTransition:
    metadata = _normalized_metadata(
        {
            "operation": "administrative_purge",
            "purged_at": purged_at.isoformat(),
            "deleted_at": memory.deleted_at.isoformat()
            if memory.deleted_at is not None
            else None,
            "deleted_by": memory.deleted_by,
            "deletion_reason": memory.deletion_reason,
            "purge_after": memory.purge_after.isoformat()
            if memory.purge_after is not None
            else None,
        }
    )
    audit = MemoryLifecycleTransition(
        memory_id=None,
        project_id=memory.project_id,
        action=ACTION_PURGE,
        from_status=memory.status,
        to_status=None,
        actor=actor,
        reason=reason,
        memory_version=int(memory.version),
        memory_title=redact_text(memory.title)[:500],
        transition_metadata=metadata,
    )
    session.add(audit)
    await increment_project_revision(session, memory.project_id)
    await session.delete(memory)
    return audit


async def purge_memory(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    now: datetime | None = None,
    actor: str = "admin",
    reason: str | None = None,
) -> MemoryLifecycleTransition:
    """Permanently remove one eligible user-deleted memory and retained data.

    Non-deleted or not-yet-eligible records are rejected with ``ConflictError``
    so expiration or a fresh user deletion can never accidentally become a
    permanent purge. The purge audit row is retained with ``memory_id = NULL``.
    """
    purged_at = _normalize_now(now)
    actor_label = _normalized_label(
        actor, default="admin", max_length=100, field_name="actor"
    )
    reason_text = _normalized_reason(reason)
    try:
        memory = await lock_memory(session, memory_id, include_deleted=True)
        if memory.deleted_at is None:
            raise ConflictError(
                f"Memory {memory_id} is not user-deleted and cannot be purged."
            )
        if not is_purge_eligible(memory, now=purged_at):
            eligible_at = (
                memory.purge_after.isoformat()
                if memory.purge_after is not None
                else "never"
            )
            raise ConflictError(
                f"Memory {memory_id} is not purge-eligible yet "
                f"(purge_after={eligible_at})."
            )
        audit = await _stage_purge(
            session,
            memory,
            purged_at=purged_at,
            actor=actor_label,
            reason=reason_text or "Retention period elapsed.",
        )
        await session.flush()
        audit_id = audit.id
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    stored = await session.scalar(
        select(MemoryLifecycleTransition)
        .where(MemoryLifecycleTransition.id == audit_id)
        .execution_options(populate_existing=True)
    )
    if stored is None:  # pragma: no cover - defensive
        raise NotFoundError(f"Purge audit record {audit_id} not found.")
    logger.info("Permanently purged memory %s", memory_id)
    return stored


async def purge_eligible_memories(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    now: datetime | None = None,
    limit: int = 1000,
    actor: str = "admin",
    reason: str | None = None,
) -> PurgeResult:
    """Permanently purge user-deleted memories whose retention window elapsed."""
    cutoff = _normalize_now(now)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
        raise InvalidDataError("limit must be between 1 and 10000.")
    actor_label = _normalized_label(
        actor, default="admin", max_length=100, field_name="actor"
    )
    reason_text = _normalized_reason(reason)
    if project_id is not None:
        exists = await session.scalar(
            select(Project.id).where(Project.id == project_id)
        )
        if exists is None:
            raise NotFoundError(f"Project {project_id} not found.")

    statement = (
        select(Memory)
        .where(
            Memory.deleted_at.is_not(None),
            Memory.purge_after.is_not(None),
            Memory.purge_after <= cutoff,
        )
        .order_by(Memory.purge_after, Memory.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if project_id is not None:
        statement = statement.where(Memory.project_id == project_id)
    try:
        result = await session.execute(statement)
        memories = list(result.scalars().all())
        purged_ids: list[uuid.UUID] = []
        for memory in memories:
            purged_ids.append(memory.id)
            await _stage_purge(
                session,
                memory,
                purged_at=cutoff,
                actor=actor_label,
                reason=reason_text or "Retention period elapsed.",
            )
        if purged_ids:
            await session.commit()
    except Exception:
        await session.rollback()
        raise
    logger.info("Permanently purged %s eligible memories", len(purged_ids))
    return PurgeResult(
        purged_memory_ids=tuple(purged_ids),
        cutoff=cutoff,
        project_id=project_id,
    )


async def list_transitions(
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    include_deleted: bool = True,
) -> list[MemoryLifecycleTransition]:
    """Return transition history for an existing memory in chronological order.

    Service-level audit reads include soft-deleted memories by default; the
    public HTTP endpoint passes ``include_deleted=False`` so retained records
    remain administrative-only until purged.
    """
    exists_statement = select(Memory.id).where(Memory.id == memory_id)
    if not include_deleted:
        exists_statement = exists_statement.where(Memory.deleted_at.is_(None))
    exists = await session.scalar(exists_statement)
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
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def list_project_transitions(
    session: AsyncSession,
    project_id: uuid.UUID,
    *,
    actions: Sequence[str] | None = None,
    limit: int = 200,
) -> list[MemoryLifecycleTransition]:
    """Return project-scoped audit history, including purge records."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise InvalidDataError("limit must be between 1 and 1000.")
    exists = await session.scalar(
        select(Project.id).where(Project.id == project_id)
    )
    if exists is None:
        raise NotFoundError(f"Project {project_id} not found.")
    statement = (
        select(MemoryLifecycleTransition)
        .where(MemoryLifecycleTransition.project_id == project_id)
        .order_by(
            MemoryLifecycleTransition.created_at,
            MemoryLifecycleTransition.memory_version,
            MemoryLifecycleTransition.id,
        )
        .limit(limit)
        .execution_options(populate_existing=True)
    )
    if actions is not None:
        normalized_actions = [
            _normalized_label(
                action,
                default="",
                max_length=50,
                field_name="action",
            )
            for action in actions
        ]
        normalized_actions = [action for action in normalized_actions if action]
        if not normalized_actions:
            raise InvalidDataError("actions must contain at least one action label.")
        statement = statement.where(
            MemoryLifecycleTransition.action.in_(normalized_actions)
        )
    result = await session.execute(statement)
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
    session: AsyncSession,
    memory_id: uuid.UUID,
    *,
    include_deleted: bool = True,
) -> list[MemoryVersion]:
    """Return immutable version snapshots for an existing memory, oldest first.

    Version history is preserved across user deletion and only removed by an
    administrative purge (which also removes the memory row). The public HTTP
    endpoint excludes soft-deleted records by passing ``include_deleted=False``.
    """
    exists_statement = select(Memory.id).where(Memory.id == memory_id)
    if not include_deleted:
        exists_statement = exists_statement.where(Memory.deleted_at.is_(None))
    exists = await session.scalar(exists_statement)
    if exists is None:
        raise NotFoundError(f"Memory {memory_id} not found.")
    result = await session.execute(
        select(MemoryVersion)
        .where(MemoryVersion.memory_id == memory_id)
        .order_by(MemoryVersion.version, MemoryVersion.created_at, MemoryVersion.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())
