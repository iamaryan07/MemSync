"""Translation of domain and infrastructure failures into MCP tool errors."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from app.core.exceptions import (
    DATABASE_EXCEPTIONS,
    ConfigurationError,
    ConflictError,
    InvalidDataError,
    NotFoundError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)


@asynccontextmanager
async def translated_tool_errors() -> AsyncIterator[None]:
    """Convert domain/infrastructure failures into clear MCP ``ToolError``s.

    Anticipated failures reach the client as ``isError: true`` with a readable
    message. Unexpected bugs are left to the SDK, which returns a generic error
    to the client and logs the details locally.
    """
    try:
        yield
    except ToolError:
        raise
    except (NotFoundError, ConflictError, InvalidDataError) as exc:
        raise ToolError(str(exc) or "Request failed.") from exc
    except ValidationError as exc:
        # Field locations and messages only: never echo submitted values.
        details = "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', ())) or 'input'}: "
            f"{error.get('msg', 'Invalid value')}"
            for error in exc.errors()
        )
        raise ToolError(f"Invalid input: {details}") from exc
    except ConfigurationError as exc:
        logger.error("MemSync configuration error during MCP tool call")
        raise ToolError(
            "MemSync is not configured correctly. Check the database configuration."
        ) from exc
    except DATABASE_EXCEPTIONS as exc:
        logger.error(
            "Database unavailable during MCP tool call (%s)", exc.__class__.__name__
        )
        raise ToolError(
            "Database is unavailable. Check that PostgreSQL is running and migrated."
        ) from exc
