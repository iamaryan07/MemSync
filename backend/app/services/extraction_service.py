"""Deterministic event grouping, classification and candidate extraction.

Milestone 6 pipeline (works with no LLM/embedding provider configured):

- ``assign_event_to_group`` buckets each newly recorded event into a
  project/session/activity group using a configurable time window
  (``extraction_group_window_minutes``). Group keys are deterministic hashes
  and group rows are locked (``FOR UPDATE``) so concurrent recorders append
  safely.
- ``process_group`` deterministically derives memory candidates from a
  group's events and applies extraction quality checks: usefulness, actual
  source evidence, project identity, duplication, temporality and
  explicit-vs-inferred provenance. Every pass is recorded as an idempotent
  extraction run with per-candidate outcome rows.
- ``process_pending_jobs`` drives durable ``extract_events`` jobs through the
  Milestone 5 claim/complete/fail primitives.
- ``run_inline_extraction`` is the failure-isolated post-commit trigger used
  by ``event_service.record_event``: lightweight deterministic processing that
  never fails event recording.

Extracted memories are candidates by default; explicit ``save_memory`` stays
active. Configurable evidence-based auto-activation
(``auto_activate_deterministic`` / ``auto_activate_min_confidence``) applies
only to deterministic extraction backed by real source evidence — never to
LLM confidence alone.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, InvalidDataError, NotFoundError
from app.core.logging import get_logger
from app.core.redaction import redact_data, redact_text
from app.database.models import (
    Event,
    EventGroup,
    EventGroupMember,
    ExtractionOutcome,
    ExtractionRun,
    Memory,
    MemoryEvidence,
)
from app.schemas.event import EventType
from app.schemas.extraction import EventGroupActivity, ExtractionOutcomeType
from app.schemas.memory import ExtractionMethod, MemoryCategory, MemoryStatus
from app.services import lifecycle_service, processing_job_service

logger = get_logger(__name__)

#: Durable job type used for event-group extraction work.
EXTRACTION_JOB_TYPE = "extract_events"

#: Worker identity used by the post-commit inline trigger.
INLINE_WORKER_ID = "inline-extractor"

EXTRACTION_ACTOR = "deterministic_extractor"
EVIDENCE_TYPE = "source_event"

MAX_GROUP_WINDOW_MINUTES = 44640  # 31 days
MAX_KEY_LENGTH = 100
MAX_TITLE_LENGTH = 500
MAX_QUOTE_LENGTH = 2000
MAX_REASON_LENGTH = 2000
MAX_PENDING_JOB_LIMIT = 100
DEFAULT_PENDING_JOB_LIMIT = 3

#: Deterministic activity bucket for each known event type.
ACTIVITY_BY_EVENT_TYPE: dict[str, str] = {
    EventType.SESSION_STARTED.value: EventGroupActivity.SESSION.value,
    EventType.SESSION_ENDED.value: EventGroupActivity.SESSION.value,
    EventType.TASK_STARTED.value: EventGroupActivity.TASK.value,
    EventType.TASK_COMPLETED.value: EventGroupActivity.TASK.value,
    EventType.FILE_MODIFIED.value: EventGroupActivity.CHANGE.value,
    EventType.GIT_CHANGE.value: EventGroupActivity.CHANGE.value,
    EventType.DECISION_RECORDED.value: EventGroupActivity.DECISION.value,
    EventType.ERROR_ENCOUNTERED.value: EventGroupActivity.BUGFIX.value,
    EventType.ERROR_RESOLVED.value: EventGroupActivity.BUGFIX.value,
}
DEFAULT_ACTIVITY = EventGroupActivity.OTHER.value


@dataclass(frozen=True)
class GroupingPolicy:
    """Validated event-grouping window settings."""

    window_minutes: int = 120

    def __post_init__(self) -> None:
        if (
            isinstance(self.window_minutes, bool)
            or not isinstance(self.window_minutes, int)
            or not 0 <= self.window_minutes <= MAX_GROUP_WINDOW_MINUTES
        ):
            raise InvalidDataError(
                "extraction_group_window_minutes must be an integer between "
                f"0 and {MAX_GROUP_WINDOW_MINUTES}."
            )

    @property
    def window(self) -> timedelta:
        """Maximum timestamp gap between consecutive events in one group."""
        return timedelta(minutes=self.window_minutes)


def build_grouping_policy(settings: Settings | None = None) -> GroupingPolicy:
    """Build and validate the grouping policy from runtime settings."""
    resolved = settings or get_settings()
    return GroupingPolicy(window_minutes=resolved.extraction_group_window_minutes)


@dataclass(frozen=True)
class ActivationPolicy:
    """Validated evidence-based deterministic auto-activation settings."""

    enabled: bool = False
    min_confidence: float = 0.9

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise InvalidDataError("auto_activate_deterministic must be a boolean.")
        if (
            isinstance(self.min_confidence, bool)
            or not isinstance(self.min_confidence, (int, float))
            or not 0.0 <= float(self.min_confidence) <= 1.0
        ):
            raise InvalidDataError(
                "auto_activate_min_confidence must be between 0 and 1."
            )


def build_activation_policy(settings: Settings | None = None) -> ActivationPolicy:
    """Build and validate the activation policy from runtime settings."""
    resolved = settings or get_settings()
    return ActivationPolicy(
        enabled=resolved.auto_activate_deterministic,
        min_confidence=resolved.auto_activate_min_confidence,
    )


def should_auto_activate(
    policy: ActivationPolicy,
    *,
    method: str,
    confidence: float,
    evidence_count: int,
) -> bool:
    """Return True only for evidence-backed deterministic auto-activation.

    LLM confidence alone never authorizes activation, regardless of policy.
    """
    if not policy.enabled:
        return False
    if str(method) != ExtractionMethod.DETERMINISTIC.value:
        return False
    if not isinstance(evidence_count, int) or evidence_count < 1:
        return False
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        return False
    return float(confidence) >= float(policy.min_confidence)


@dataclass(frozen=True)
class GroupExtractionResult:
    """Summary of one (possibly idempotent) extraction pass over a group."""

    run_id: uuid.UUID
    group_id: uuid.UUID
    project_id: uuid.UUID
    idempotent: bool = False
    created_memory_ids: tuple[uuid.UUID, ...] = ()
    created_count: int = 0
    duplicate_count: int = 0
    rejected_count: int = 0
    skipped_count: int = 0

    @property
    def created_count_value(self) -> int:
        return self.created_count


@dataclass(frozen=True)
class PendingJobsResult:
    """Summary of one worker pass over pending extraction jobs."""

    claimed_count: int
    completed_job_ids: tuple[uuid.UUID, ...] = ()
    failed_job_ids: tuple[uuid.UUID, ...] = ()
    created_memory_ids: tuple[uuid.UUID, ...] = ()

    @property
    def completed_count(self) -> int:
        return len(self.completed_job_ids)

    @property
    def failed_count(self) -> int:
        return len(self.failed_job_ids)


@dataclass(frozen=True)
class _Draft:
    """A deterministic candidate extracted from one or more events."""

    title: str
    content: str
    memory_type: str
    category: str
    confidence: float
    importance: float
    evidence_events: tuple[Event, ...]
    quote: str


@dataclass(frozen=True)
class _Reject:
    """An event considered for extraction but rejected by a quality check."""

    event: Event
    reason: str


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if not isinstance(now, datetime):
        raise InvalidDataError("now must be a datetime.")
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def activity_for_event_type(event_type: EventType | str) -> str:
    """Map a known event type to its deterministic activity bucket."""
    raw = event_type.value if isinstance(event_type, EventType) else str(event_type)
    return ACTIVITY_BY_EVENT_TYPE.get(raw, DEFAULT_ACTIVITY)


def build_group_key(
    project_id: uuid.UUID,
    session_id: uuid.UUID | None,
    activity: str,
    anchor_timestamp: datetime,
    anchor_event_id: uuid.UUID,
) -> str:
    """Deterministically derive the group key for a new group's first event."""
    raw = "|".join(
        (
            str(project_id),
            str(session_id) if session_id is not None else "none",
            activity,
            anchor_timestamp.isoformat(),
            str(anchor_event_id),
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def build_run_key(event_ids: Sequence[uuid.UUID], *, method: str) -> str:
    """Deterministically fingerprint a group's event set and method."""
    raw = "|".join(sorted(str(identifier) for identifier in event_ids))
    return hashlib.sha256(f"{raw}|{method}".encode("utf-8")).hexdigest()[:40]


def normalize_content(text: str) -> str:
    """Normalize memory content for duplicate comparison."""
    return " ".join(str(text).lower().split())


def _text_from_payload(payload: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _title_for(prefix: str, text: str) -> str:
    return _truncate(f"{prefix}: {text}", MAX_TITLE_LENGTH)


def _derive_candidates(
    events: Sequence[Event],
) -> tuple[list[_Draft | _Reject], set[uuid.UUID]]:
    """Derive deterministic candidates from a group's project-verified events.

    Rules (no LLM involved):
    - ``decision_recorded`` → durable semantic knowledge (decision).
    - ``error_resolved`` (paired with a preceding ``error_encountered`` when
      available in the group) → episodic bugfix knowledge.
    - ``task_completed`` → temporary working knowledge (task).
    - Everything else (session lifecycle, file changes, unfinished tasks,
      unresolved errors) is not durable project knowledge and is skipped.

    Returns the items considered (drafts and rejections) plus the ids of all
    events that took part in an item; remaining events count as skipped.
    """
    items: list[_Draft | _Reject] = []
    used: set[uuid.UUID] = set()
    open_error: Event | None = None

    for event in events:
        payload = event.payload if isinstance(event.payload, Mapping) else {}
        event_type = event.event_type

        if event_type == EventType.DECISION_RECORDED.value:
            text = _text_from_payload(payload, ("decision", "summary"))
            if not text:
                items.append(_Reject(event, "missing_evidence"))
                used.add(event.id)
                continue
            items.append(
                _Draft(
                    title=_title_for("Decision", text),
                    content=text,
                    memory_type="decision",
                    category=MemoryCategory.SEMANTIC.value,
                    confidence=0.9,
                    importance=0.7,
                    evidence_events=(event,),
                    quote=text,
                )
            )
            used.add(event.id)

        elif event_type == EventType.ERROR_RESOLVED.value:
            error_text = _text_from_payload(payload, ("error", "summary"))
            if not error_text and open_error is not None:
                open_payload = (
                    open_error.payload
                    if isinstance(open_error.payload, Mapping)
                    else {}
                )
                error_text = _text_from_payload(open_payload, ("error", "summary"))
            if not error_text:
                items.append(_Reject(event, "missing_evidence"))
                used.add(event.id)
                if open_error is not None:  # pragma: no cover - defensive pairing
                    used.add(open_error.id)
                    open_error = None
                continue
            resolution = _text_from_payload(payload, ("resolution", "detail"))
            evidence = (open_error, event) if open_error is not None else (event,)
            if open_error is not None:
                used.add(open_error.id)
                open_error = None
            confidence = 0.85 if len(evidence) > 1 else 0.6
            content = f"Fixed: {error_text}"
            if resolution:
                content = f"{content} Resolution: {resolution}"
            items.append(
                _Draft(
                    title=_title_for("Bugfix", error_text),
                    content=content,
                    memory_type="bugfix",
                    category=MemoryCategory.EPISODIC.value,
                    confidence=confidence,
                    importance=0.6,
                    evidence_events=evidence,
                    quote=content,
                )
            )
            used.add(event.id)

        elif event_type == EventType.TASK_COMPLETED.value:
            text = _text_from_payload(payload, ("task", "summary"))
            if not text:
                items.append(_Reject(event, "missing_evidence"))
                used.add(event.id)
                continue
            items.append(
                _Draft(
                    title=_title_for("Completed task", text),
                    content=text,
                    memory_type="task",
                    category=MemoryCategory.WORKING.value,
                    confidence=0.7,
                    importance=0.5,
                    evidence_events=(event,),
                    quote=text,
                )
            )
            used.add(event.id)

        elif event_type == EventType.ERROR_ENCOUNTERED.value:
            # Not knowledge by itself; kept as potential evidence for a
            # matching error_resolved event in the same group.
            open_error = event

    return items, used


async def _is_duplicate_content(
    session: AsyncSession,
    project_id: uuid.UUID,
    normalized: str,
    created_in_run: set[str],
) -> bool:
    """Return True when normalized content already exists in the project."""
    if not normalized:
        return True
    if normalized in created_in_run:
        return True
    existing = await session.scalar(
        select(Memory.id)
        .where(
            Memory.project_id == project_id,
            Memory.deleted_at.is_(None),
            func.lower(
                func.regexp_replace(Memory.content, r"\s+", " ", "g")
            )
            == normalized,
        )
        .limit(1)
    )
    return existing is not None


async def assign_event_to_group(
    session: AsyncSession,
    *,
    event_id: uuid.UUID,
    project_id: uuid.UUID,
    session_id: uuid.UUID | None,
    agent_id: uuid.UUID,
    event_type: EventType | str,
    timestamp: datetime,
    now: datetime | None = None,
    policy: GroupingPolicy | None = None,
) -> tuple[EventGroup, bool]:
    """Assign a newly recorded event to a deterministic activity group.

    Events join the most recent group of the same project/session/activity
    whose timestamp gap stays inside the grouping window; otherwise a new
    group is created with a deterministic key. The group row is locked (or
    created via ``ON CONFLICT DO NOTHING``) so concurrent recorders append
    safely. The caller owns the transaction boundary.

    Returns ``(group, created)`` where ``created`` is True when a new group
    was created for this event.
    """
    if not isinstance(event_id, uuid.UUID):
        raise InvalidDataError("event_id must be a UUID.")
    if not isinstance(project_id, uuid.UUID):
        raise InvalidDataError("project_id must be a UUID.")
    if session_id is not None and not isinstance(session_id, uuid.UUID):
        raise InvalidDataError("session_id must be a UUID or None.")
    if not isinstance(agent_id, uuid.UUID):
        raise InvalidDataError("agent_id must be a UUID.")
    resolved_timestamp = _normalize_now(timestamp)
    resolved_now = _normalize_now(now)
    resolved_policy = policy if policy is not None else build_grouping_policy()
    activity = activity_for_event_type(event_type)
    window = resolved_policy.window

    group = await session.scalar(
        select(EventGroup)
        .where(
            EventGroup.project_id == project_id,
            EventGroup.session_id == session_id,
            EventGroup.activity_type == activity,
            EventGroup.last_event_at >= resolved_timestamp - window,
            EventGroup.first_event_at <= resolved_timestamp + window,
        )
        .order_by(EventGroup.last_event_at.desc(), EventGroup.id)
        .limit(1)
        .with_for_update()
    )
    created = False

    if group is None:
        group_key = build_group_key(
            project_id, session_id, activity, resolved_timestamp, event_id
        )
        inserted_id = await session.scalar(
            pg_insert(EventGroup)
            .values(
                project_id=project_id,
                session_id=session_id,
                agent_id=agent_id,
                group_key=group_key,
                activity_type=activity,
                event_count=0,
                first_event_at=resolved_timestamp,
                last_event_at=resolved_timestamp,
                created_at=resolved_now,
                updated_at=resolved_now,
            )
            .on_conflict_do_nothing(
                index_elements=[EventGroup.project_id, EventGroup.group_key]
            )
            .returning(EventGroup.id)
        )
        if inserted_id is not None:
            created = True
            group = await session.get(EventGroup, inserted_id)
        else:  # pragma: no cover - concurrent creation of the same key
            group = await session.scalar(
                select(EventGroup)
                .where(
                    EventGroup.project_id == project_id,
                    EventGroup.group_key == group_key,
                )
                .with_for_update()
            )
            if group is None:
                raise ConflictError(
                    "Event group conflicted but no existing group was found."
                )
    if group is None:  # pragma: no cover - defensive
        raise ConflictError("Event group could not be loaded for assignment.")

    member_id = await session.scalar(
        pg_insert(EventGroupMember)
        .values(
            group_id=group.id,
            event_id=event_id,
            project_id=project_id,
            created_at=resolved_now,
        )
        .on_conflict_do_nothing(index_elements=[EventGroupMember.event_id])
        .returning(EventGroupMember.id)
    )
    if member_id is not None:
        group.event_count = int(group.event_count) + 1
        group.first_event_at = min(group.first_event_at, resolved_timestamp)
        group.last_event_at = max(group.last_event_at, resolved_timestamp)
        group.updated_at = resolved_now
    await session.flush()
    return group, created


def _group_id_from_payload(payload: Mapping[str, Any]) -> uuid.UUID:
    if not isinstance(payload, Mapping):
        raise InvalidDataError("Extraction job payload must be a JSON object.")
    raw = payload.get("group_id")
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidDataError("Extraction job payload is missing 'group_id'.")
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise InvalidDataError("Extraction job payload has an invalid 'group_id'.") from exc


async def process_group(
    session: AsyncSession,
    group_id: uuid.UUID,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> GroupExtractionResult:
    """Deterministically extract memory candidates from one event group.

    The group row is locked for the whole pass so concurrent workers
    serialize. The run key fingerprints the group's event set, so
    reprocessing an unchanged group is a no-op (idempotent). The caller owns
    the transaction: memory/evidence/run/outcome writes flush here and commit
    atomically with the driving job's completion.

    Quality checks applied before any candidate is created:
    - usefulness (only durable knowledge types are extracted),
    - evidence (payloads must carry actual non-empty text),
    - project identity (membership rows pointing at other projects' events
      are rejected, never extracted),
    - duplication (normalized content must not exist in the project),
    - temporality (category/classification: temporary working info vs durable
      knowledge),
    - provenance (deterministic method, ``user_confirmed=False`` inferred).
    """
    if not isinstance(group_id, uuid.UUID):
        raise InvalidDataError("group_id must be a UUID.")
    resolved_now = _normalize_now(now)

    group = await session.scalar(
        select(EventGroup)
        .where(EventGroup.id == group_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if group is None:
        raise NotFoundError(f"Event group {group_id} not found.")

    events = list(
        (
            await session.execute(
                select(Event)
                .join(EventGroupMember, EventGroupMember.event_id == Event.id)
                .where(EventGroupMember.group_id == group_id)
                .order_by(Event.timestamp, Event.id)
            )
        )
        .scalars()
        .all()
    )

    valid = [event for event in events if event.project_id == group.project_id]
    mismatched = [event for event in events if event.project_id != group.project_id]

    method = ExtractionMethod.DETERMINISTIC.value
    run_key = build_run_key([event.id for event in events], method=method)
    existing_run = await session.scalar(
        select(ExtractionRun).where(
            ExtractionRun.group_id == group_id,
            ExtractionRun.run_key == run_key,
        )
    )
    if existing_run is not None and existing_run.status == "completed":
        # Replaying an unchanged group performs no new work: the original run
        # row keeps the recorded counts, while this pass reports nothing new.
        return GroupExtractionResult(
            run_id=existing_run.id,
            group_id=group_id,
            project_id=group.project_id,
            idempotent=True,
            created_count=0,
            duplicate_count=0,
            rejected_count=0,
            skipped_count=0,
        )

    if existing_run is not None:
        # A previously failed run is retried in place: outcomes are diagnostic
        # rows, so they are re-derived rather than accumulated.
        await session.execute(
            delete(ExtractionOutcome).where(ExtractionOutcome.run_id == existing_run.id)
        )
        run = existing_run
        run.status = "completed"
        run.method = method
        run.covered_event_count = len(events)
        run.started_at = resolved_now
        run.finished_at = resolved_now
        run.error = None
        run.updated_at = resolved_now
        await session.flush()
    else:
        run = ExtractionRun(
            group_id=group_id,
            project_id=group.project_id,
            run_key=run_key,
            method=method,
            status="completed",
            covered_event_count=len(events),
            started_at=resolved_now,
            finished_at=resolved_now,
        )
        session.add(run)
        await session.flush()

    activation = build_activation_policy(settings)
    outcome_rows: list[ExtractionOutcome] = []
    created_memory_ids: list[uuid.UUID] = []
    created_normalized: set[str] = set()
    created_count = duplicate_count = rejected_count = skipped_count = 0

    # Project identity guard: membership rows referencing another project's
    # events are rejected outright, never extracted.
    for event in mismatched:
        rejected_count += 1
        outcome_rows.append(
            ExtractionOutcome(
                run_id=run.id,
                group_id=group_id,
                project_id=group.project_id,
                outcome=ExtractionOutcomeType.REJECTED.value,
                event_id=event.id,
                reason="event belongs to another project",
            )
        )

    items, used = _derive_candidates(valid)
    skipped_count = len(valid) - len(used)

    for item in items:
        if isinstance(item, _Reject):
            rejected_count += 1
            outcome_rows.append(
                ExtractionOutcome(
                    run_id=run.id,
                    group_id=group_id,
                    project_id=group.project_id,
                    outcome=ExtractionOutcomeType.REJECTED.value,
                    event_id=item.event.id,
                    reason=item.reason,
                )
            )
            continue

        # Redact before persistence (defense in depth; events are already
        # redacted at ingestion, and derived text may combine fields).
        safe_title = redact_text(item.title)[:MAX_TITLE_LENGTH]
        safe_content = redact_text(item.content)
        safe_quote = redact_text(item.quote)[:MAX_QUOTE_LENGTH]
        normalized = normalize_content(safe_content)
        if await _is_duplicate_content(
            session, group.project_id, normalized, created_normalized
        ):
            duplicate_count += 1
            outcome_rows.append(
                ExtractionOutcome(
                    run_id=run.id,
                    group_id=group_id,
                    project_id=group.project_id,
                    outcome=ExtractionOutcomeType.DUPLICATE.value,
                    event_id=item.evidence_events[0].id,
                    title=safe_title,
                    category=item.category,
                    memory_type=item.memory_type,
                    confidence=item.confidence,
                    reason="duplicate of an existing project memory",
                )
            )
            continue

        auto_activated = should_auto_activate(
            activation,
            method=method,
            confidence=item.confidence,
            evidence_count=len(item.evidence_events),
        )
        primary = item.evidence_events[0]
        memory = Memory(
            project_id=group.project_id,
            title=safe_title,
            content=safe_content,
            memory_type=item.memory_type,
            category=item.category,
            status=(
                MemoryStatus.ACTIVE.value
                if auto_activated
                else MemoryStatus.CANDIDATE.value
            ),
            confidence=item.confidence,
            importance=item.importance,
            extraction_method=method,
            user_confirmed=False,
            source_agent_id=primary.agent_id,
            source_event_id=primary.id,
            source_session_id=primary.session_id or group.session_id,
            version=1,
        )
        await lifecycle_service.initialize_memory(
            session,
            memory,
            actor=EXTRACTION_ACTOR,
            reason="deterministic extraction from event group",
            metadata={
                "auto_activated": auto_activated,
                "activity_type": group.activity_type,
                "group_id": str(group.id),
                "run_key": run_key,
            },
        )

        evidence_metadata = redact_data(
            {
                "activity_type": group.activity_type,
                "group_id": str(group.id),
                "run_key": run_key,
            }
        )
        for event in item.evidence_events:
            session.add(
                MemoryEvidence(
                    memory_id=memory.id,
                    project_id=group.project_id,
                    event_id=event.id,
                    event_external_id=event.event_id,
                    source_session_id=event.session_id,
                    source_agent_id=event.agent_id,
                    evidence_type=EVIDENCE_TYPE,
                    quote=safe_quote,
                    evidence_metadata=evidence_metadata,
                )
            )

        created_count += 1
        created_memory_ids.append(memory.id)
        created_normalized.add(normalized)
        outcome_rows.append(
            ExtractionOutcome(
                run_id=run.id,
                group_id=group_id,
                project_id=group.project_id,
                outcome=ExtractionOutcomeType.MEMORY_CREATED.value,
                memory_id=memory.id,
                event_id=primary.id,
                title=safe_title,
                category=item.category,
                memory_type=item.memory_type,
                confidence=item.confidence,
                outcome_metadata={"auto_activated": auto_activated},
            )
        )

    run.created_count = created_count
    run.duplicate_count = duplicate_count
    run.rejected_count = rejected_count
    run.skipped_count = skipped_count
    run.finished_at = resolved_now
    run.updated_at = resolved_now
    session.add_all(outcome_rows)
    await session.flush()

    logger.info(
        "Extracted group %s: %s created, %s duplicates, %s rejected, %s skipped",
        group_id,
        created_count,
        duplicate_count,
        rejected_count,
        skipped_count,
    )
    return GroupExtractionResult(
        run_id=run.id,
        group_id=group_id,
        project_id=group.project_id,
        idempotent=False,
        created_memory_ids=tuple(created_memory_ids),
        created_count=created_count,
        duplicate_count=duplicate_count,
        rejected_count=rejected_count,
        skipped_count=skipped_count,
    )


async def process_pending_jobs(
    session: AsyncSession,
    worker_id: str,
    *,
    project_id: uuid.UUID | None = None,
    limit: int = DEFAULT_PENDING_JOB_LIMIT,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> PendingJobsResult:
    """Claim and process pending ``extract_events`` jobs for one worker pass.

    Extraction writes happen inside a savepoint and commit atomically with the
    job's completion, so a memory exists exactly when its job is completed.
    Failures roll back to the savepoint and go through the durable retry
    policy (invalid/unrecoverable payloads fail without retry).
    """
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_PENDING_JOB_LIMIT
    ):
        raise InvalidDataError(f"limit must be between 1 and {MAX_PENDING_JOB_LIMIT}.")

    claimed_count = 0
    completed: list[uuid.UUID] = []
    failed: list[uuid.UUID] = []
    created: list[uuid.UUID] = []

    for _ in range(limit):
        job = await processing_job_service.claim_next_job(
            session,
            worker_id,
            project_id=project_id,
            job_types=[EXTRACTION_JOB_TYPE],
            now=now,
        )
        if job is None:
            break
        claimed_count += 1
        job_id = job.id
        lease_token = job.lease_token
        if lease_token is None:  # pragma: no cover - claim always sets a token
            continue

        try:
            group_id = _group_id_from_payload(job.payload)
        except InvalidDataError as exc:
            stored = await processing_job_service.fail_job(
                session, job_id, lease_token, exc, retryable=False, now=now
            )
            failed.append(stored.id)
            continue

        try:
            async with session.begin_nested():
                result = await process_group(
                    session, group_id, now=now, settings=settings
                )
            await processing_job_service.complete_job(
                session, job_id, lease_token, now=now
            )
            completed.append(job_id)
            created.extend(result.created_memory_ids)
        except NotFoundError as exc:
            # The savepoint rolled back any extraction work; the claim itself
            # was committed by claim_next_job, so the job can be failed now.
            stored = await processing_job_service.fail_job(
                session, job_id, lease_token, exc, retryable=False, now=now
            )
            failed.append(stored.id)
        except Exception as exc:
            # complete_job/fail_job roll back their own failed transactions;
            # if process_group failed, its savepoint was already rolled back.
            try:
                stored = await processing_job_service.fail_job(
                    session, job_id, lease_token, exc, retryable=True, now=now
                )
                failed.append(stored.id)
            except Exception:
                logger.exception(
                    "Could not record failure for extraction job %s", job_id
                )
                break

    return PendingJobsResult(
        claimed_count=claimed_count,
        completed_job_ids=tuple(completed),
        failed_job_ids=tuple(failed),
        created_memory_ids=tuple(created),
    )


async def run_inline_extraction(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> PendingJobsResult | None:
    """Failure-isolated lightweight deterministic processing after commit.

    Runs at most one pending extraction job for the project on the caller's
    session. Any error — including database failures — is logged, rolled
    back and swallowed so event recording never fails because of extraction.
    Durable jobs guarantee the work is retried later.
    """
    try:
        return await process_pending_jobs(
            session,
            INLINE_WORKER_ID,
            project_id=project_id,
            limit=1,
            now=now,
            settings=settings,
        )
    except Exception as exc:
        logger.warning(
            "Inline deterministic extraction failed for project %s: %s",
            project_id,
            redact_text(str(exc))[:300],
        )
        try:
            await session.rollback()
        except Exception:  # pragma: no cover - defensive
            pass
        return None
