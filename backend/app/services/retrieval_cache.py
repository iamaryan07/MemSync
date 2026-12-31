"""Process-local, project-revision-keyed cache of ranked retrieval results.

Only memory ids and ranking scores are cached; rows are always re-read from
PostgreSQL. Entries are keyed by the project's ``memory_revision``, which every
memory-affecting write increments in its own transaction, so a commit made by
any process makes older entries unreachable and a rollback changes nothing.
Evicting a project's entries after a local commit only frees memory early.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

_PENDING_KEY = "memsync_changed_projects"


class CacheKey(NamedTuple):
    database: str
    project_id: uuid.UUID
    revision: int
    fingerprint: str


@dataclass(frozen=True)
class CachedRanking:
    """A ranked candidate list: ``(memory_id, score, signal items)``."""

    items: tuple[tuple[uuid.UUID, float, tuple[tuple[str, float], ...]], ...]
    semantic_used: bool


class RetrievalCache:
    """Small LRU with a time-to-live per entry."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.hits = 0
        self.misses = 0
        self._entries: OrderedDict[CacheKey, tuple[float, CachedRanking]] = (
            OrderedDict()
        )
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: CacheKey) -> CachedRanking | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry[0] > self.clock():
                self._entries.move_to_end(key)
                self.hits += 1
                return entry[1]
            self._entries.pop(key, None)
            self.misses += 1
            return None

    def put(
        self, key: CacheKey, value: CachedRanking, *, ttl: float, max_entries: int
    ) -> None:
        if ttl <= 0 or max_entries <= 0:
            return
        with self._lock:
            self._entries[key] = (self.clock() + ttl, value)
            self._entries.move_to_end(key)
            while len(self._entries) > max_entries:
                self._entries.popitem(last=False)

    def discard(self, key: CacheKey) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def invalidate_project(self, project_id: uuid.UUID) -> None:
        with self._lock:
            for key in [k for k in self._entries if k.project_id == project_id]:
                del self._entries[key]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = self.misses = 0


cache = RetrievalCache()


def mark_project_changed(session: AsyncSession, project_id: uuid.UUID) -> None:
    """Evict this project's entries if the session's transaction commits."""
    session.info.setdefault(_PENDING_KEY, set()).add(project_id)


@event.listens_for(Session, "after_commit")
def _invalidate_after_commit(session: Session) -> None:
    if session.in_nested_transaction():  # a savepoint is not a commit
        return
    for project_id in session.info.pop(_PENDING_KEY, ()):
        cache.invalidate_project(project_id)


@event.listens_for(Session, "after_transaction_end")
def _forget_after_rollback(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)
