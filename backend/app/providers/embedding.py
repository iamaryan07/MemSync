"""Provider-independent optional embedding interface and implementations.

Embeddings are optional and disabled by default:

- ``EmbeddingProvider`` is the provider-independent async interface.
- ``OllamaEmbeddingProvider`` is the first documented local implementation
  (``POST {base_url}/api/embed``).
- ``DeterministicEmbeddingProvider`` is an in-process test provider; it never
  performs network I/O.

Every vector is validated before it can be stored or compared: MemSync keeps
``vector(1536)``, so a model producing another dimension is rejected rather
than padded or truncated locally.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar

from app.core.config import Settings, get_settings
from app.core.exceptions import MemSyncError
from app.database.models import EMBEDDING_DIMENSION
from app.providers import llm

_DISABLED = frozenset({"", "disabled", "none", "off"})


class EmbeddingProviderError(MemSyncError):
    """Base class for optional embedding provider failures."""


class EmbeddingProviderConfigurationError(EmbeddingProviderError):
    """Raised when an enabled provider is misconfigured."""


class EmbeddingProviderUnavailableError(EmbeddingProviderError):
    """Raised when a provider cannot be reached or returns an HTTP error."""


class EmbeddingProviderResponseError(EmbeddingProviderError):
    """Raised when a provider returns malformed or incompatible vectors."""


def validate_vector(vector: Any) -> list[float]:
    """Return ``vector`` as floats, or raise if it cannot be stored/compared."""
    if not isinstance(vector, Sequence) or isinstance(vector, (str, bytes)):
        raise EmbeddingProviderResponseError("Embedding must be a list of numbers.")
    if len(vector) != EMBEDDING_DIMENSION:
        raise EmbeddingProviderResponseError(
            f"Embedding has {len(vector)} dimensions; MemSync requires exactly "
            f"{EMBEDDING_DIMENSION}."
        )
    values: list[float] = []
    for raw in vector:
        if (
            isinstance(raw, bool)
            or not isinstance(raw, (int, float))
            or not math.isfinite(float(raw))
        ):
            raise EmbeddingProviderResponseError("Embedding values must be finite numbers.")
        values.append(float(raw))
    if not any(values):
        # Cosine distance is undefined for the zero vector.
        raise EmbeddingProviderResponseError("Embedding must not be all zeros.")
    return values


class EmbeddingProvider(ABC):
    """Provider-independent async embedding interface.

    ``(provider_name, model)`` identifies the embedding space. Vectors are only
    ever compared inside one space.
    """

    provider_name: ClassVar[str] = "abstract"

    def __init__(self, *, model: str) -> None:
        normalized = str(model).strip() if isinstance(model, str) else ""
        if not normalized:
            raise EmbeddingProviderConfigurationError(
                f"Embedding provider {self.provider_name!r} requires a non-empty model."
            )
        self.model = normalized

    @property
    def identity(self) -> tuple[str, str]:
        """Normalized ``(provider, model)`` stored alongside each vector."""
        return self.provider_name.strip().lower(), self.model

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Return one validated vector per input text."""
        inputs = list(texts)
        if not inputs:
            return []
        vectors = await self._embed(inputs)
        if not isinstance(vectors, Sequence) or len(vectors) != len(inputs):
            raise EmbeddingProviderResponseError(
                "Embedding provider did not return one vector per input."
            )
        return [validate_vector(vector) for vector in vectors]

    @abstractmethod
    async def _embed(self, texts: list[str]) -> Sequence[Any]:
        """Return raw vectors for ``texts``; ``embed`` validates them."""


class OllamaEmbeddingProvider(EmbeddingProvider):
    """Local Ollama embedding API implementation (first documented provider)."""

    provider_name: ClassVar[str] = "ollama"

    def __init__(
        self,
        *,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 30.0,
    ) -> None:
        super().__init__(model=model)
        try:
            self.base_url = llm._validate_base_url(base_url, self.provider_name)
            self.timeout_seconds = llm._validate_timeout(
                timeout_seconds, self.provider_name
            )
        except llm.LLMProviderError as exc:
            raise EmbeddingProviderConfigurationError(
                str(exc).replace("LLM provider", "Embedding provider")
            ) from exc

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/api/embed"):
            return self.base_url
        if self.base_url.endswith("/api"):
            return f"{self.base_url}/embed"
        return f"{self.base_url}/api/embed"

    async def _embed(self, texts: list[str]) -> Sequence[Any]:
        # ``dimensions`` asks models that support it for 1536 values; the
        # response is validated either way.
        payload = {
            "model": self.model,
            "input": texts,
            "dimensions": EMBEDDING_DIMENSION,
        }
        try:
            data = await asyncio.to_thread(
                llm._post_json, self.endpoint, payload, {}, self.timeout_seconds
            )
        except llm.LLMProviderError as exc:
            error = (
                EmbeddingProviderResponseError
                if isinstance(exc, llm.LLMProviderResponseError)
                else EmbeddingProviderUnavailableError
            )
            raise error(str(exc).replace("LLM provider", "Embedding provider")) from exc
        if not isinstance(data, Mapping) or not isinstance(data.get("embeddings"), list):
            raise EmbeddingProviderResponseError(
                "Ollama response is missing the embeddings list."
            )
        return data["embeddings"]


class DeterministicEmbeddingProvider(EmbeddingProvider):
    """In-process test provider (no network I/O).

    By default each word is hashed into one of the 1536 dimensions, so texts
    sharing words are close. ``handler(text) -> vector`` scripts exact vectors
    (or raises, to simulate failures).
    """

    provider_name: ClassVar[str] = "deterministic_test"

    def __init__(
        self,
        *,
        model: str = "deterministic-test-embedding",
        handler: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(model=model)
        self._handler = handler
        self.requests: list[list[str]] = []

    async def _embed(self, texts: list[str]) -> Sequence[Any]:
        self.requests.append(texts)
        handler = self._handler or self._hashed
        return [handler(text) for text in texts]

    @staticmethod
    def _hashed(text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMENSION
        for word in re.findall(r"\w+", text.casefold()) or [""]:
            digest = hashlib.sha256(word.encode("utf-8")).digest()
            vector[int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSION] += 1.0
        return vector


def build_embedding_provider(
    settings: Settings | None = None,
) -> EmbeddingProvider | None:
    """Build the configured optional embedding provider, or None when disabled."""
    resolved = settings or get_settings()
    raw = str(resolved.embedding_provider or "").strip().lower()
    if raw in _DISABLED:
        return None
    if raw == "ollama":
        return OllamaEmbeddingProvider(
            model=resolved.embedding_model,
            base_url=resolved.embedding_base_url,
            timeout_seconds=resolved.embedding_timeout_seconds,
        )
    raise EmbeddingProviderConfigurationError(
        f"Unknown embedding provider {raw!r}. Supported providers: disabled, ollama."
    )
