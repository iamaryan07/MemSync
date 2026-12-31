"""Offline configuration diagnostics: providers and engine policies.

No provider is contacted. Messages never contain credentials.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from app.core.config import Settings
from app.core.exceptions import MemSyncError
from app.core.redaction import redact_text
from app.core.tokens import build_token_counter
from app.providers import embedding, llm
from app.services import extraction_service, lifecycle_service, processing_job_service


@dataclass(frozen=True)
class Check:
    level: str  # "OK", "WARN" or "FAIL"
    label: str
    detail: str


def _is_loopback(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"localhost", "::1"} or host.startswith("127.")


def _provider_check(
    label: str, settings: Settings, build: Callable[[Settings], Any]
) -> Check:
    try:
        provider = build(settings)
    except MemSyncError as exc:
        return Check("FAIL", label, redact_text(str(exc)))
    if provider is None:
        return Check("OK", label, "disabled (optional)")
    detail = f"{provider.provider_name}, model {provider.model}, {provider.base_url}"
    if not _is_loopback(provider.base_url):
        return Check(
            "WARN", label, f"{detail}; project data is sent to a non-local host"
        )
    return Check("OK", label, f"{detail} (configured; not contacted)")


def check_providers(settings: Settings) -> list[Check]:
    return [
        _provider_check("LLM provider", settings, llm.build_llm_provider),
        _provider_check(
            "Embedding provider", settings, embedding.build_embedding_provider
        ),
    ]


def check_policies(settings: Settings) -> Check:
    """Validate the settings that are otherwise only rejected when first used."""
    problems: list[str] = []
    for build in (
        extraction_service.build_grouping_policy,
        extraction_service.build_activation_policy,
        lifecycle_service.build_expiration_policy,
        processing_job_service.build_processing_job_policy,
    ):
        try:
            build(settings)
        except MemSyncError as exc:
            problems.append(redact_text(str(exc)))
    if settings.deleted_memory_retention_days < 0:
        problems.append("deleted_memory_retention_days must not be negative.")
    if problems:
        return Check("FAIL", "Memory policies", " ".join(problems))
    return Check(
        "OK",
        "Memory policies",
        f"valid (context tokenizer {build_token_counter(settings).name})",
    )
