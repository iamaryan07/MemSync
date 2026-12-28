"""Map domain and infrastructure exceptions to JSON HTTP responses.

Routes and services never build error responses themselves: services raise
domain exceptions (``NotFoundError``, ``ConflictError``, ``InvalidDataError``)
and this module translates them consistently. Error bodies never include
stack traces, SQL, connection strings or echoed request payloads.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as SATimeoutError

from app.core.exceptions import (
    ConfigurationError,
    ConflictError,
    InvalidDataError,
    MemSyncError,
    NotFoundError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)

#: Infrastructure failures that mean the database cannot be reached or used.
DATABASE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    OperationalError,
    InterfaceError,
    SATimeoutError,
    OSError,
    TimeoutError,
)


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})


def register_exception_handlers(app: FastAPI) -> None:
    """Attach MemSync exception handlers to ``app``."""

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(request: Request, exc: NotFoundError) -> JSONResponse:
        return _error(404, str(exc) or "Resource not found.")

    @app.exception_handler(ConflictError)
    async def _handle_conflict(request: Request, exc: ConflictError) -> JSONResponse:
        return _error(409, str(exc) or "Resource conflict.")

    @app.exception_handler(InvalidDataError)
    async def _handle_invalid_data(
        request: Request, exc: InvalidDataError
    ) -> JSONResponse:
        return _error(422, str(exc) or "Invalid data.")

    @app.exception_handler(ConfigurationError)
    async def _handle_configuration(
        request: Request, exc: ConfigurationError
    ) -> JSONResponse:
        logger.error("Service configuration error while handling %s", request.url.path)
        return _error(
            503, "MemSync is not configured correctly. Check the database configuration."
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Drop ``input``/``ctx`` so secrets submitted in invalid payloads are
        # never echoed back in error responses.
        errors = [
            {
                "loc": list(error.get("loc", ())),
                "msg": str(error.get("msg", "Invalid value.")),
                "type": str(error.get("type", "value_error")),
            }
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": errors})

    async def _handle_database_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "Database unavailable while handling %s %s (%s)",
            request.method,
            request.url.path,
            exc.__class__.__name__,
        )
        return _error(
            503, "Database is unavailable. Check that PostgreSQL is running and migrated."
        )

    for exception_type in DATABASE_EXCEPTIONS:
        app.add_exception_handler(exception_type, _handle_database_error)

    @app.exception_handler(MemSyncError)
    async def _handle_memsync_error(request: Request, exc: MemSyncError) -> JSONResponse:
        logger.exception(
            "Unhandled domain error while handling %s %s", request.method, request.url.path
        )
        return _error(500, "Internal server error.")

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception(
            "Unhandled error while handling %s %s", request.method, request.url.path
        )
        return _error(500, "Internal server error.")
