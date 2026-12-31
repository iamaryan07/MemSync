"""Provider-independent optional LLM interface and implementations.

Milestone 7 keeps LLM usage optional and disabled by default:

- ``LLMProvider`` is the provider-independent async interface. Providers
  receive a prompt plus a JSON schema and return raw text to be validated by
  MemSync before any persistence happens.
- ``OllamaLLMProvider`` is the first documented local implementation
  (``POST {base_url}/api/chat``).
- ``OpenAICompatibleLLMProvider`` allows future/optional OpenAI-compatible
  local or remote endpoints (``POST {base_url}/chat/completions``).
- ``DeterministicLLMProvider`` is a scripted in-process test provider; it
  never performs network I/O.

Provider errors are sanitized so API keys and credentials are never included
in persisted job errors, extraction run errors or logs.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import urlparse

from app.core.config import Settings, get_settings
from app.core.exceptions import MemSyncError
from app.core.redaction import redact_text

MAX_PROVIDER_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_LENGTH = 2000


class LLMProviderError(MemSyncError):
    """Base class for optional LLM provider failures."""


class LLMProviderConfigurationError(LLMProviderError):
    """Raised when an enabled provider is misconfigured."""


class LLMProviderUnavailableError(LLMProviderError):
    """Raised when a provider cannot be reached or returns an HTTP error."""


class LLMProviderResponseError(LLMProviderError):
    """Raised when a provider returns a malformed envelope/response."""


@dataclass(frozen=True)
class LLMRequest:
    """Provider-independent structured-output request."""

    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    temperature: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.system_prompt, str) or not self.system_prompt.strip():
            raise ValueError("system_prompt must be a non-empty string.")
        if not isinstance(self.user_prompt, str) or not self.user_prompt.strip():
            raise ValueError("user_prompt must be a non-empty string.")
        if not isinstance(self.response_schema, dict):
            raise ValueError("response_schema must be a JSON-schema object.")
        if (
            isinstance(self.temperature, bool)
            or not isinstance(self.temperature, (int, float))
            or not math.isfinite(float(self.temperature))
            or float(self.temperature) < 0
        ):
            raise ValueError("temperature must be a finite non-negative number.")
        object.__setattr__(self, "temperature", float(self.temperature))


@dataclass(frozen=True)
class LLMResponse:
    """Raw text returned by a provider; never persisted before validation."""

    text: str
    provider: str
    model: str

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise ValueError("LLM response text must be a string.")
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise ValueError("LLM response provider must be a non-empty string.")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("LLM response model must be a non-empty string.")


class LLMProvider(ABC):
    """Provider-independent async LLM interface."""

    provider_name: ClassVar[str] = "abstract"

    def __init__(self, *, model: str) -> None:
        normalized = str(model).strip() if isinstance(model, str) else ""
        if not normalized:
            raise LLMProviderConfigurationError(
                f"LLM provider {self.provider_name!r} requires a non-empty model."
            )
        self.model = normalized

    @property
    def name(self) -> str:
        """Alias for the provider identifier."""
        return self.provider_name

    @abstractmethod
    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Generate a raw structured-output response for ``request``."""


def _validate_base_url(value: str, provider_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LLMProviderConfigurationError(
            f"LLM provider {provider_name!r} requires a non-empty base URL."
        )
    normalized = value.strip().rstrip("/")
    parsed = urlparse(normalized)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LLMProviderConfigurationError(
            f"LLM provider {provider_name!r} base URL must be an http(s) URL."
        )
    if parsed.username or parsed.password:
        raise LLMProviderConfigurationError(
            f"LLM provider {provider_name!r} base URL must not contain embedded credentials."
        )
    return normalized


def _validate_timeout(value: float, provider_name: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
    ):
        raise LLMProviderConfigurationError(
            f"LLM provider {provider_name!r} timeout_seconds must be a positive number."
        )
    return float(value)


def _sanitize_error_message(message: str) -> str:
    cleaned = redact_text(str(message).strip()) or "LLM provider request failed."
    if len(cleaned) > MAX_ERROR_LENGTH:
        cleaned = cleaned[: MAX_ERROR_LENGTH - 3].rstrip() + "..."
    return cleaned


def _post_json(
    url: str,
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout_seconds: float,
) -> Any:
    """Perform one bounded synchronous JSON POST (run via ``asyncio.to_thread``)."""
    try:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise LLMProviderConfigurationError(
            f"LLM request payload is not JSON serializable: {type(exc).__name__}"
        ) from exc
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310 - validated http(s) URL
            raw = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        # Never include response bodies or request headers: either may contain
        # provider echoes or credentials.
        raise LLMProviderUnavailableError(
            f"LLM provider request failed with HTTP status {exc.code}."
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise LLMProviderUnavailableError(
            _sanitize_error_message(f"LLM provider is unavailable: {reason}")
        ) from exc
    if len(raw) > MAX_PROVIDER_RESPONSE_BYTES:
        raise LLMProviderResponseError(
            "LLM provider response exceeded the maximum allowed size."
        )
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LLMProviderResponseError("LLM provider response was not valid UTF-8.") from exc
    try:
        return json.loads(decoded)
    except ValueError as exc:
        raise LLMProviderResponseError("LLM provider response was not valid JSON.") from exc


#: Ollama's own default is small enough to silently truncate extraction prompts.
DEFAULT_CONTEXT_WINDOW = 16384


class OllamaLLMProvider(LLMProvider):
    """Local Ollama chat API implementation (first documented provider)."""

    provider_name: ClassVar[str] = "ollama"

    def __init__(
        self,
        *,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 30.0,
        api_key: str | None = None,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
    ) -> None:
        super().__init__(model=model)
        self.context_window = context_window
        self.base_url = _validate_base_url(base_url, self.provider_name)
        self.timeout_seconds = _validate_timeout(timeout_seconds, self.provider_name)
        self._api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None

    @property
    def endpoint(self) -> str:
        """Return the Ollama chat endpoint for the configured base URL."""
        if self.base_url.endswith("/api/chat"):
            return self.base_url
        if self.base_url.endswith("/api"):
            return f"{self.base_url}/chat"
        return f"{self.base_url}/api/chat"

    def _build_payload(self, request: LLMRequest) -> dict[str, Any]:
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.user_prompt},
            ],
            "stream": False,
            "format": request.response_schema,
            "options": {
                "temperature": request.temperature,
                "num_ctx": self.context_window,
            },
        }

    def _headers(self) -> dict[str, str]:
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    async def generate(self, request: LLMRequest) -> LLMResponse:
        data = await asyncio.to_thread(
            _post_json,
            self.endpoint,
            self._build_payload(request),
            self._headers(),
            self.timeout_seconds,
        )
        if not isinstance(data, Mapping):
            raise LLMProviderResponseError(
                "Ollama response was not a JSON object."
            )
        message = data.get("message")
        if not isinstance(message, Mapping):
            raise LLMProviderResponseError(
                "Ollama response is missing the message object."
            )
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMProviderResponseError(
                "Ollama response is missing message.content."
            )
        return LLMResponse(
            text=content,
            provider=self.provider_name,
            model=self.model,
        )


def _strict_schema(node: Any) -> Any:
    """Adapt a Pydantic JSON schema to OpenAI strict structured outputs.

    Strict mode requires every property to be listed as required and does not
    accept ``default``.
    """
    if isinstance(node, list):
        return [_strict_schema(item) for item in node]
    if not isinstance(node, Mapping):
        return node
    result: dict[str, Any] = {}
    for key, value in node.items():
        if key == "default":
            continue
        if key in ("properties", "$defs") and isinstance(value, Mapping):
            # Keys here are names, not schema keywords.
            result[key] = {
                name: _strict_schema(item) for name, item in value.items()
            }
        else:
            result[key] = _strict_schema(value)
    if isinstance(result.get("properties"), dict):
        result["required"] = list(result["properties"])
    return result


class OpenAICompatibleLLMProvider(LLMProvider):
    """Optional OpenAI-compatible chat-completions implementation."""

    provider_name: ClassVar[str] = "openai_compatible"

    def __init__(
        self,
        *,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 30.0,
        api_key: str | None = None,
    ) -> None:
        super().__init__(model=model)
        self.base_url = _validate_base_url(base_url, self.provider_name)
        self.timeout_seconds = _validate_timeout(timeout_seconds, self.provider_name)
        self._api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None

    @property
    def endpoint(self) -> str:
        """Return the chat-completions endpoint for the configured base URL."""
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _build_payload(self, request: LLMRequest) -> dict[str, Any]:
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": request.user_prompt},
            ],
            "temperature": request.temperature,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "memsync_llm_extraction",
                    "strict": True,
                    "schema": _strict_schema(request.response_schema),
                },
            },
        }

    def _headers(self) -> dict[str, str]:
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    async def generate(self, request: LLMRequest) -> LLMResponse:
        data = await asyncio.to_thread(
            _post_json,
            self.endpoint,
            self._build_payload(request),
            self._headers(),
            self.timeout_seconds,
        )
        if not isinstance(data, Mapping):
            raise LLMProviderResponseError(
                "OpenAI-compatible response was not a JSON object."
            )
        choices = data.get("choices")
        if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices:
            raise LLMProviderResponseError(
                "OpenAI-compatible response is missing choices."
            )
        first = choices[0]
        if not isinstance(first, Mapping):
            raise LLMProviderResponseError(
                "OpenAI-compatible response choice was malformed."
            )
        message = first.get("message")
        if not isinstance(message, Mapping):
            raise LLMProviderResponseError(
                "OpenAI-compatible response is missing choice.message."
            )
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMProviderResponseError(
                "OpenAI-compatible response is missing choice.message.content."
            )
        return LLMResponse(
            text=content,
            provider=self.provider_name,
            model=self.model,
        )


class DeterministicLLMProvider(LLMProvider):
    """In-process scripted provider for deterministic tests (no network I/O).

    ``responses`` is consumed in order. Each entry may be a JSON string, a
    mapping/list that will be JSON-encoded, an ``LLMResponse`` or an exception
    instance that will be raised to simulate provider failures. A ``handler``
    callable may be supplied instead for dynamic per-request responses.
    """

    provider_name: ClassVar[str] = "deterministic_test"

    def __init__(
        self,
        responses: Sequence[Any] | None = None,
        *,
        model: str = "deterministic-test-model",
        provider_name: str | None = None,
        handler: Callable[[LLMRequest], Any] | None = None,
    ) -> None:
        super().__init__(model=model)
        if provider_name is not None:
            if not isinstance(provider_name, str) or not provider_name.strip():
                raise ValueError("provider_name must be a non-empty string.")
            self.provider_name = provider_name.strip()  # type: ignore[misc]
        if responses is not None and handler is not None:
            raise ValueError("Provide either responses or handler, not both.")
        self._responses = list(responses or [])
        self._handler = handler
        self.requests: list[LLMRequest] = []
        self.call_count = 0

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        self.call_count += 1
        if self._handler is not None:
            result = self._handler(request)
            if inspect.isawaitable(result):
                result = await result
        elif self._responses:
            result = self._responses.pop(0)
        else:
            raise LLMProviderUnavailableError(
                "Deterministic test provider has no scripted responses left."
            )

        if isinstance(result, BaseException):
            raise result
        if isinstance(result, LLMResponse):
            return result
        if isinstance(result, (Mapping, list, tuple)):
            text = json.dumps(result, ensure_ascii=False)
        elif isinstance(result, str):
            text = result
        else:
            raise LLMProviderResponseError(
                "Deterministic test provider returned an unsupported response type."
            )
        return LLMResponse(
            text=text,
            provider=self.provider_name,
            model=self.model,
        )


#: Explicit alias for callers/tests that use the longer descriptive name.
DeterministicTestLLMProvider = DeterministicLLMProvider


def is_llm_configured(settings: Settings | None = None) -> bool:
    """Return True when a non-disabled LLM provider is configured."""
    resolved = settings or get_settings()
    raw = str(resolved.llm_provider or "").strip().lower()
    return raw not in {"", "disabled", "none", "off"}


def build_llm_provider(settings: Settings | None = None) -> LLMProvider | None:
    """Build the configured optional LLM provider, or None when disabled."""
    resolved = settings or get_settings()
    raw = str(resolved.llm_provider or "").strip().lower()
    if raw in {"", "disabled", "none", "off"}:
        return None
    if raw == "ollama":
        return OllamaLLMProvider(
            model=resolved.llm_model,
            base_url=resolved.llm_base_url,
            timeout_seconds=resolved.llm_timeout_seconds,
            api_key=resolved.llm_api_key,
            context_window=resolved.llm_context_window,
        )
    if raw in {"openai", "openai_compatible", "openai-compatible"}:
        return OpenAICompatibleLLMProvider(
            model=resolved.llm_model,
            base_url=resolved.llm_base_url,
            timeout_seconds=resolved.llm_timeout_seconds,
            api_key=resolved.llm_api_key,
        )
    raise LLMProviderConfigurationError(
        f"Unknown LLM provider {raw!r}. Supported providers: disabled, ollama, "
        "openai_compatible."
    )
