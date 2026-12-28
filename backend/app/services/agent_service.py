"""Lookup helpers for registered coding agents."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError
from app.database.models import Agent


def normalize_agent_name(name: str) -> str:
    """Normalize an agent slug to its stored lowercase form."""
    return name.strip().lower()


async def get_agent_by_name(session: AsyncSession, name: str) -> Agent:
    """Return the agent with the given slug or raise NotFoundError."""
    normalized = normalize_agent_name(name)
    agent = await session.scalar(select(Agent).where(Agent.name == normalized))
    if agent is None:
        known = (await session.execute(select(Agent.name).order_by(Agent.name))).scalars().all()
        known_list = ", ".join(known) if known else "none"
        raise NotFoundError(
            f"Unknown agent {name!r}. Available agents: {known_list}."
        )
    return agent


async def list_agents(session: AsyncSession) -> list[Agent]:
    """Return all registered agents ordered by name."""
    result = await session.execute(select(Agent).order_by(Agent.name))
    return list(result.scalars().all())
