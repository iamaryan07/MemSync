"""Optional external provider integrations.

Providers are disabled by default. Core MemSync behavior never requires a
provider; callers construct one explicitly or through ``build_llm_provider``
when the corresponding configuration is enabled.
"""

from app.providers.embedding import (
    DeterministicEmbeddingProvider,
    EmbeddingProvider,
    EmbeddingProviderConfigurationError,
    EmbeddingProviderError,
    EmbeddingProviderResponseError,
    EmbeddingProviderUnavailableError,
    OllamaEmbeddingProvider,
    build_embedding_provider,
)
from app.providers.llm import (
    DeterministicLLMProvider,
    DeterministicTestLLMProvider,
    LLMProvider,
    LLMProviderConfigurationError,
    LLMProviderError,
    LLMProviderResponseError,
    LLMProviderUnavailableError,
    LLMRequest,
    LLMResponse,
    OllamaLLMProvider,
    OpenAICompatibleLLMProvider,
    build_llm_provider,
    is_llm_configured,
)

__all__ = [
    "DeterministicEmbeddingProvider",
    "EmbeddingProvider",
    "EmbeddingProviderConfigurationError",
    "EmbeddingProviderError",
    "EmbeddingProviderResponseError",
    "EmbeddingProviderUnavailableError",
    "OllamaEmbeddingProvider",
    "build_embedding_provider",
    "DeterministicLLMProvider",
    "DeterministicTestLLMProvider",
    "LLMProvider",
    "LLMProviderConfigurationError",
    "LLMProviderError",
    "LLMProviderResponseError",
    "LLMProviderUnavailableError",
    "LLMRequest",
    "LLMResponse",
    "OllamaLLMProvider",
    "OpenAICompatibleLLMProvider",
    "build_llm_provider",
    "is_llm_configured",
]
