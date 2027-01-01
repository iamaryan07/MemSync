"""One cycle of background maintenance, run by ``memsync worker``.

Everything here also exists as an explicit command; the worker only repeats
it. Purge and consolidation are deliberately excluded: they remove or merge
knowledge and stay explicit.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.redaction import redact_text
from app.database.models import Project
from app.providers import embedding
from app.services import embedding_service, extraction_service, lifecycle_service

logger = get_logger(__name__)


@dataclass
class WorkerCycle:
    extracted: int = 0
    llm_extracted: int = 0
    embedded: int = 0
    expired: int = 0
    errors: list[str] = field(default_factory=list)


async def run_cycle(
    session: AsyncSession,
    *,
    project_id: uuid.UUID | None = None,
    worker_id: str = "worker",
    limit: int = 20,
    settings: Settings | None = None,
) -> WorkerCycle:
    """Extract, embed and expire for one or all projects.

    Each step is isolated: a failure is reported and the others still run.
    """
    settings = settings or get_settings()
    cycle = WorkerCycle()
    if project_id is not None:
        project_ids = [project_id]
    else:
        project_ids = list(
            (await session.execute(select(Project.id).order_by(Project.id))).scalars()
        )
        await session.commit()

    async def step(label: str, action: Callable[[], Awaitable[None]]) -> None:
        try:
            await action()
        except Exception as exc:
            await session.rollback()
            message = f"{label}: {redact_text(str(exc))[:200]}"
            logger.warning("Worker step failed (%s)", message)
            cycle.errors.append(message)

    for current in project_ids:

        async def extract() -> None:
            result = await extraction_service.process_pending_jobs(
                session,
                worker_id,
                project_id=current,
                limit=limit,
                settings=settings,
            )
            cycle.extracted += result.created_count

        async def extract_llm() -> None:
            if not extraction_service.should_enqueue_llm_extraction(settings):
                return
            result = await extraction_service.process_pending_llm_jobs(
                session,
                worker_id,
                project_id=current,
                limit=limit,
                settings=settings,
            )
            cycle.llm_extracted += result.created_count

        async def expire() -> None:
            result = await lifecycle_service.expire_due_memories(
                session, project_id=current, actor="worker"
            )
            cycle.expired += result.expired_count

        async def embed() -> None:
            if embedding.build_embedding_provider(settings) is None:
                return
            result = await embedding_service.embed_pending_memories(session, current)
            cycle.embedded += result.embedded
            if result.error:
                cycle.errors.append(f"embedding: {result.error}")

        # Embedding last, so this cycle's new candidates are covered.
        for label, action in (
            ("extraction", extract),
            ("llm extraction", extract_llm),
            ("expiration", expire),
            ("embedding", embed),
        ):
            await step(label, action)
    return cycle
