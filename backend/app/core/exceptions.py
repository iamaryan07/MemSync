"""Domain-level exceptions shared by services, API, MCP server and CLI."""

from __future__ import annotations


class MemSyncError(Exception):
    """Base class for all MemSync domain errors."""


class ConfigurationError(MemSyncError):
    """Raised when required configuration is missing or invalid."""


class NotFoundError(MemSyncError):
    """Raised when a requested record does not exist."""


class ConflictError(MemSyncError):
    """Raised when an operation conflicts with existing data."""


class InvalidDataError(MemSyncError):
    """Raised when input is syntactically valid but inconsistent with stored data."""
