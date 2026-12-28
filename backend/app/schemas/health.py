"""Health check schema."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    """Liveness and database connectivity snapshot."""

    status: Literal["ok", "unavailable"]
    database: Literal["connected", "disconnected"]
    version: str
