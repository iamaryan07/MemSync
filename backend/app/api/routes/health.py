"""Health endpoint used by the CLI and operational checks."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.api.errors import DATABASE_EXCEPTIONS
from app.core.logging import get_logger
from app.database.connection import get_db_session
from app.schemas.health import HealthResponse

logger = get_logger(__name__)

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health_check(
    response: Response,
    db: AsyncSession = Depends(get_db_session),
) -> HealthResponse:
    """Report API liveness and database connectivity (503 when DB is down)."""
    try:
        await db.execute(text("SELECT 1"))
    except DATABASE_EXCEPTIONS as exc:
        logger.warning("Health check failed: database unavailable (%s)", exc.__class__.__name__)
        response.status_code = 503
        return HealthResponse(status="unavailable", database="disconnected", version=__version__)
    return HealthResponse(status="ok", database="connected", version=__version__)
