"""Unit tests for optional provider interfaces and strict LLM schemas (Milestone 7)."""

from __future__ import annotations

import json
import urllib.error
import uuid

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.providers import llm as provider_module
from app.providers.llm import (
    DeterministicLLMProvider,
    LLMProviderConfigurationError,
    LLMProviderResponseError,
    LLMProviderUnavailableError,
    LLMRequest,
    LLMResponse,
    OllamaLLMProvider,
    OpenAICompatibleLLMProvider,
    build_llm_provider,
    is_llm_configured,
)
from app.schemas.llm_extraction import LLMMemoryExtractionBatch


def _schema() -> dict:
    return LLMMemoryExtractionBatch.model_json_schema()


def _request(**overrides: object) -> LLMRequest:
    values = {
        "system_prompt": "extract carefully",
        "user_prompt": "events: []",
        "response_schema": _schema(),
    }
    values.update(overrides)
    return LLMRequest(**values)


def _valid_batch(project_id: uuid.UUID) -> dict:
    return {
        "project_id": str(project_id),
        "memories": [
            {
                "title": "Use PostgreSQL for persistence",
                "content": "PostgreSQL is the source of truth.",
                "memory_type": "decision",
                "category": "semantic",
                "confidence": 0.92,
                "importance": 0.8,
                "evidence": [
                    {
                        "event_id": str(uuid.uuid4()),
                        "quote": "Use PostgreSQL",
                    }
                ],
                "relationships": [
                    {
                        "target_memory_id": str(uuid.uuid4()),
                        "relation_type": "supports",
                    }
                ],
            }
        ],
    }


# --- Strict structured-output schemas ---------------------------------------


def test_strict_schema_accepts_valid_structured_output() -> None:
    project_id = uuid.uuid4()
    batch = LLMMemoryExtractionBatch.model_validate_json(
        json.dumps(_valid_batch(project_id))
    )
    assert batch.project_id == project_id
    assert len(batch.memories) == 1
    memory = batch.memories[0]
    assert memory.memory_type.value == "decision"
    assert memory.category.value == "semantic"
    assert memory.confidence == pytest.approx(0.92)
    assert memory.evidence[0].quote == "Use PostgreSQL"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.update({"extra": "field"}),
        lambda data: data["memories"][0].update({"status": "active"}),
        lambda data: data["memories"][0].update({"confidence": 1.5}),
        lambda data: data["memories"][0].update({"confidence": -0.1}),
        lambda data: data["memories"][0].update({"confidence": True}),
        lambda data: data["memories"][0].update({"importance": "0.5"}),
        lambda data: data["memories"][0].update({"category": "working"}),
        lambda data: data["memories"][0].update({"memory_type": "unknown"}),
        lambda data: data["memories"][0].update({"evidence": []}),
        lambda data: data["memories"][0]["evidence"][0].update({"quote": "   "}),
        lambda data: data["memories"][0]["evidence"][0].update({"extra": 1}),
        lambda data: data["memories"][0]["relationships"][0].update(
            {"relation_type": "supersedes"}
        ),
        lambda data: data["memories"][0].update({"title": ""}),
        lambda data: data.update({"project_id": "not-a-uuid"}),
        lambda data: data.pop("project_id"),
    ],
)
def test_strict_schema_rejects_invalid_output(mutate) -> None:
    data = _valid_batch(uuid.uuid4())
    mutate(data)
    with pytest.raises(ValidationError):
        LLMMemoryExtractionBatch.model_validate_json(json.dumps(data))


def test_malformed_json_is_rejected() -> None:
    with pytest.raises(ValidationError):
        LLMMemoryExtractionBatch.model_validate_json("{not json")
    with pytest.raises(ValidationError):
        LLMMemoryExtractionBatch.model_validate_json("```json\n{}\n```")


# --- Provider factory / configuration ---------------------------------------


def test_providers_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEMSYNC_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("MEMSYNC_LLM_MODEL", raising=False)
    settings = Settings(_env_file=None)
    assert settings.llm_provider == "disabled"
    assert is_llm_configured(settings) is False
    assert build_llm_provider(settings) is None


def test_factory_builds_ollama_and_openai_compatible_providers() -> None:
    ollama = build_llm_provider(
        Settings(
            _env_file=None,
            llm_provider="ollama",
            llm_model="qwen2.5-coder",
            llm_base_url="http://127.0.0.1:11434",
            llm_timeout_seconds=5,
        )
    )
    assert isinstance(ollama, OllamaLLMProvider)
    assert ollama.provider_name == "ollama"
    assert ollama.model == "qwen2.5-coder"
    assert ollama.endpoint == "http://127.0.0.1:11434/api/chat"
    assert ollama.timeout_seconds == 5.0

    compatible = build_llm_provider(
        Settings(
            _env_file=None,
            llm_provider="openai_compatible",
            llm_model="local-model",
            llm_base_url="http://127.0.0.1:8000/v1",
        )
    )
    assert isinstance(compatible, OpenAICompatibleLLMProvider)
    assert compatible.endpoint == "http://127.0.0.1:8000/v1/chat/completions"
    assert is_llm_configured(
        Settings(_env_file=None, llm_provider="ollama", llm_model="m")
    )


def test_provider_configuration_validation_is_credential_free() -> None:
    with pytest.raises(LLMProviderConfigurationError, match="model"):
        build_llm_provider(
            Settings(_env_file=None, llm_provider="ollama", llm_model="")
        )
    with pytest.raises(LLMProviderConfigurationError, match="base URL"):
        build_llm_provider(
            Settings(
                _env_file=None,
                llm_provider="ollama",
                llm_model="m",
                llm_base_url="ftp://localhost",
            )
        )
    with pytest.raises(LLMProviderConfigurationError, match="credentials"):
        build_llm_provider(
            Settings(
                _env_file=None,
                llm_provider="ollama",
                llm_model="m",
                llm_base_url="http://user:secret@localhost:11434",
            )
        )
    with pytest.raises(LLMProviderConfigurationError, match="timeout") as exc_info:
        OllamaLLMProvider(
            model="m", base_url="http://localhost:11434", timeout_seconds=0
        )
    assert "secret" not in str(exc_info.value)
    with pytest.raises(LLMProviderConfigurationError, match="Unknown LLM provider") as exc_info:
        build_llm_provider(
            Settings(
                _env_file=None,
                llm_provider="mystery",
                llm_model="m",
                llm_api_key="sk-1234567890abcdefghijklmnop",
            )
        )
    assert "sk-1234567890abcdefghijklmnop" not in str(exc_info.value)


def test_llm_request_rejects_invalid_prompts_schema_and_temperature() -> None:
    with pytest.raises(ValueError, match="system_prompt"):
        _request(system_prompt="   ")
    with pytest.raises(ValueError, match="user_prompt"):
        _request(user_prompt="")
    with pytest.raises(ValueError, match="response_schema"):
        _request(response_schema=[])
    with pytest.raises(ValueError, match="temperature"):
        _request(temperature=-0.1)
    with pytest.raises(ValueError, match="temperature"):
        _request(temperature=True)
    with pytest.raises(ValueError, match="temperature"):
        _request(temperature=float("nan"))
    assert _request(temperature=0).temperature == 0.0


# --- Ollama provider --------------------------------------------------------


async def test_ollama_provider_posts_schema_and_parses_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []

    def fake_post_json(url, payload, headers, timeout):
        calls.append((url, payload, headers, timeout))
        return {"message": {"role": "assistant", "content": '{"ok": true}'}}

    monkeypatch.setattr(provider_module, "_post_json", fake_post_json)
    provider = OllamaLLMProvider(
        model="qwen2.5-coder",
        base_url="http://localhost:11434/",
        timeout_seconds=7,
        api_key="local-secret-key",
    )
    response = await provider.generate(_request())
    assert isinstance(response, LLMResponse)
    assert response.text == '{"ok": true}'
    assert response.provider == "ollama"
    assert response.model == "qwen2.5-coder"

    url, payload, headers, timeout = calls[0]
    assert url == "http://localhost:11434/api/chat"
    assert timeout == 7.0
    assert headers == {"Authorization": "Bearer local-secret-key"}
    assert payload["model"] == "qwen2.5-coder"
    assert payload["stream"] is False
    assert payload["format"] == _schema()
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["content"] == "events: []"


async def test_ollama_provider_rejects_malformed_envelopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OllamaLLMProvider(model="m", base_url="http://localhost:11434")
    for response in (
        [],
        {},
        {"message": {}},
        {"message": {"content": "   "}},
    ):
        monkeypatch.setattr(
            provider_module, "_post_json", lambda *a, _r=response, **k: _r
        )
        with pytest.raises(LLMProviderResponseError):
            await provider.generate(_request())


# --- OpenAI-compatible provider ---------------------------------------------


async def test_openai_compatible_provider_posts_strict_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []

    def fake_post_json(url, payload, headers, timeout):
        calls.append((url, payload, headers, timeout))
        return {"choices": [{"message": {"content": '{"ok": true}'}}]}

    monkeypatch.setattr(provider_module, "_post_json", fake_post_json)
    provider = OpenAICompatibleLLMProvider(
        model="local-model",
        base_url="http://localhost:8000/v1/",
        api_key="sk-local-secret",
    )
    response = await provider.generate(_request())
    assert response.text == '{"ok": true}'
    assert response.provider == "openai_compatible"
    url, payload, headers, _ = calls[0]
    assert url == "http://localhost:8000/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-local-secret"
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["strict"] is True
    sent = payload["response_format"]["json_schema"]["schema"]
    assert "relationships" in sent["$defs"]["LLMMemoryExtraction"]["required"]


async def test_openai_compatible_provider_rejects_malformed_envelopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = OpenAICompatibleLLMProvider(
        model="m", base_url="http://localhost:8000/v1"
    )
    for response in (
        {},
        {"choices": []},
        {"choices": [{}]},
        {"choices": [{"message": {"content": ""}}]},
    ):
        monkeypatch.setattr(
            provider_module, "_post_json", lambda *a, _r=response, **k: _r
        )
        with pytest.raises(LLMProviderResponseError):
            await provider.generate(_request())


def test_post_json_sends_json_and_decodes_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit=-1):
            return b'{"message": {"content": "ok"}}'

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["content_type"] = request.get_header("Content-type")
        captured["accept"] = request.get_header("Accept")
        captured["authorization"] = request.get_header("Authorization")
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(provider_module.urllib.request, "urlopen", fake_urlopen)
    result = provider_module._post_json(
        "http://localhost:11434/api/chat",
        {"model": "m", "stream": False},
        {"Authorization": "Bearer secret-token"},
        3.5,
    )
    assert result == {"message": {"content": "ok"}}
    assert captured == {
        "url": "http://localhost:11434/api/chat",
        "method": "POST",
        "content_type": "application/json",
        "accept": "application/json",
        "authorization": "Bearer secret-token",
        "body": {"model": "m", "stream": False},
        "timeout": 3.5,
    }


def test_transport_errors_are_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request, timeout):
        raise urllib.error.URLError(
            "failed api_key=sk-1234567890abcdefghijklmnop password=hunter2"
        )

    monkeypatch.setattr(provider_module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LLMProviderUnavailableError) as exc_info:
        provider_module._post_json(
            "http://localhost:11434/api/chat",
            {"model": "m"},
            {},
            1.0,
        )
    message = str(exc_info.value)
    assert "unavailable" in message
    assert "sk-1234567890abcdefghijklmnop" not in message
    assert "hunter2" not in message

    def fake_http_error(request, timeout):
        raise urllib.error.HTTPError(
            "http://localhost:11434/api/chat",
            503,
            "Service Unavailable",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(provider_module.urllib.request, "urlopen", fake_http_error)
    with pytest.raises(LLMProviderUnavailableError, match="503"):
        provider_module._post_json(
            "http://localhost:11434/api/chat", {"model": "m"}, {}, 1.0
        )

    def fake_invalid_json(request, timeout):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, limit=-1):
                return b"not-json"

        return Response()

    monkeypatch.setattr(provider_module.urllib.request, "urlopen", fake_invalid_json)
    with pytest.raises(LLMProviderResponseError, match="valid JSON"):
        provider_module._post_json(
            "http://localhost:11434/api/chat", {"model": "m"}, {}, 1.0
        )


# --- Deterministic test provider -------------------------------------------


async def test_deterministic_provider_scripts_responses_and_errors() -> None:
    first = {
        "project_id": str(uuid.uuid4()),
        "memories": [],
    }
    provider = DeterministicLLMProvider(
        [first, "raw text", LLMProviderUnavailableError("offline"), LLMResponse("x", "p", "m")]
    )
    request = _request()
    response = await provider.generate(request)
    assert response.provider == "deterministic_test"
    assert response.model == "deterministic-test-model"
    assert json.loads(response.text) == first

    raw = await provider.generate(request)
    assert raw.text == "raw text"

    with pytest.raises(LLMProviderUnavailableError, match="offline"):
        await provider.generate(request)

    direct = await provider.generate(request)
    assert direct == LLMResponse("x", "p", "m")
    assert provider.call_count == 4
    assert provider.requests == [request, request, request, request]

    with pytest.raises(LLMProviderUnavailableError, match="no scripted"):
        await provider.generate(request)


async def test_deterministic_provider_supports_handler() -> None:
    async def handler(request: LLMRequest) -> str:
        assert request.user_prompt == "events: []"
        return '{"memories": []}'

    provider = DeterministicLLMProvider(handler=handler, model="handler-model")
    response = await provider.generate(_request())
    assert response.text == '{"memories": []}'
    assert response.model == "handler-model"
