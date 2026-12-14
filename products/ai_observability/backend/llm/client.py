"""
Unified LLM client for llm_analytics.

Provides a single entry point for all LLMA-internal LLM API calls.
"""

import uuid
from collections.abc import Generator
from typing import TYPE_CHECKING, Any

from products.ai_observability.backend.llm.decisions import DecisionClient
from products.ai_observability.backend.llm.errors import ProviderMismatchError, UnsupportedProviderError
from products.ai_observability.backend.llm.types import (
    AnalyticsContext,
    CompletionRequest,
    CompletionResponse,
    StreamChunk,
)

if TYPE_CHECKING:
    from products.ai_observability.backend.llm.config import ProviderConfig
    from products.ai_observability.backend.llm.providers.base import Provider
    from products.ai_observability.backend.models.provider_keys import LLMProviderKey


class Client:
    """Unified LLM client for llm_analytics."""

    def __init__(
        self,
        provider_key: "LLMProviderKey | None" = None,
        config: "ProviderConfig | None" = None,
        distinct_id: str = "",
        trace_id: str | None = None,
        properties: dict[str, Any] | None = None,
        groups: dict[str, Any] | None = None,
        capture_analytics: bool = True,
        privacy_mode: bool = False,
        max_retries: int | None = None,
    ):
        self.provider_key = provider_key
        self.config = config
        self.max_retries = max_retries
        self.analytics = AnalyticsContext(
            distinct_id=distinct_id,
            trace_id=trace_id or str(uuid.uuid4()),
            properties=properties,
            groups=groups,
            capture=capture_analytics,
            privacy_mode=privacy_mode,
        )

    def _get_api_key(self) -> str | None:
        """Extract API key from provider key if set."""
        if self.provider_key is None:
            return None
        return self.provider_key.encrypted_config.get("api_key")

    def _validate_provider(self, request_provider: str) -> None:
        """Validate that request provider matches provider key's provider."""
        if self.provider_key is not None and self.provider_key.provider != request_provider:
            raise ProviderMismatchError(self.provider_key.provider, request_provider)

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Non-streaming completion."""
        self._validate_provider(request.provider)
        provider = _get_provider(request.provider, self.provider_key, self.max_retries)
        api_key, base_url = self._resolve_credentials()
        return provider.complete(request, api_key, self.analytics, base_url)

    def stream(self, request: CompletionRequest) -> Generator[StreamChunk]:
        """Streaming completion."""
        self._validate_provider(request.provider)
        provider = _get_provider(request.provider, self.provider_key, self.max_retries)
        api_key, base_url = self._resolve_credentials()
        yield from provider.stream(request, api_key, self.analytics, base_url)

    def _resolve_credentials(self) -> tuple[str | None, str | None]:
        """Get api_key and base_url from config or provider_key."""
        if self.config:
            return self.config.api_key, self.config.base_url
        return self._get_api_key(), None

    @classmethod
    def validate_key(cls, provider: str, api_key: str, **kwargs: Any) -> tuple[str, str | None]:
        """Validate an API key for a provider. Returns (state, error_message)."""
        if provider == "system_one":
            return DecisionClient.validate_key(api_key, **kwargs)
        return _get_provider(provider).validate_key(api_key, **kwargs)

    @classmethod
    def list_models(cls, provider: str, api_key: str | None = None, **kwargs: Any) -> list[str]:
        """List available models for a provider."""
        if provider == "system_one":
            return [kwargs["model"]] if kwargs.get("model") else []
        return _get_provider(provider).list_models(api_key, **kwargs)

    @classmethod
    def recommended_models(cls, provider: str) -> set[str]:
        """Return the set of curated/recommended model IDs for a provider."""
        if provider == "system_one":
            return set()
        return _get_provider(provider).recommended_models()


def _get_provider(
    name: str, provider_key: "LLMProviderKey | None" = None, max_retries: int | None = None
) -> "Provider":
    from products.ai_observability.backend.llm.providers.anthropic import AnthropicAdapter
    from products.ai_observability.backend.llm.providers.openai import OpenAIAdapter

    provider = _build_provider(name, provider_key)
    # Gemini's SDK does not retry by default, so only these two need the override.
    if max_retries is not None and isinstance(provider, OpenAIAdapter | AnthropicAdapter):
        provider.max_retries = max_retries
    return provider


def _build_provider(name: str, provider_key: "LLMProviderKey | None" = None) -> "Provider":
    """Get provider by name. Anthropic, Azure and OpenAI-compatible read extra config from provider_key."""
    from typing import cast

    from products.ai_observability.backend.llm.providers.anthropic import AnthropicAdapter
    from products.ai_observability.backend.llm.providers.azure_openai import DEFAULT_API_VERSION, AzureOpenAIAdapter
    from products.ai_observability.backend.llm.providers.deepseek import DeepSeekAdapter
    from products.ai_observability.backend.llm.providers.fireworks import FireworksAdapter
    from products.ai_observability.backend.llm.providers.gemini import GeminiAdapter
    from products.ai_observability.backend.llm.providers.minimax import MiniMaxAdapter
    from products.ai_observability.backend.llm.providers.openai import OpenAIAdapter
    from products.ai_observability.backend.llm.providers.openai_compatible import OpenAICompatibleAdapter
    from products.ai_observability.backend.llm.providers.openrouter import OpenRouterAdapter
    from products.ai_observability.backend.llm.providers.together import TogetherAdapter

    match name:
        case "openai":
            return cast("Provider", OpenAIAdapter())
        case "anthropic":
            config = provider_key.encrypted_config if provider_key else {}
            return cast("Provider", AnthropicAdapter(foundry_endpoint=config.get("azure_endpoint", "")))
        case "gemini":
            return cast("Provider", GeminiAdapter())
        case "together_ai":
            return cast("Provider", TogetherAdapter())
        case "openrouter":
            return cast("Provider", OpenRouterAdapter())
        case "fireworks":
            return cast("Provider", FireworksAdapter())
        case "minimax":
            return cast("Provider", MiniMaxAdapter())
        case "deepseek":
            return cast("Provider", DeepSeekAdapter())
        case "azure_openai":
            config = provider_key.encrypted_config if provider_key else {}
            return cast(
                "Provider",
                AzureOpenAIAdapter(
                    azure_endpoint=config.get("azure_endpoint", ""),
                    api_version=config.get("api_version", DEFAULT_API_VERSION),
                ),
            )
        case "openai_compatible":
            config = provider_key.encrypted_config if provider_key else {}
            return cast("Provider", OpenAICompatibleAdapter(base_url=config.get("base_url", "")))
        case _:
            raise UnsupportedProviderError(name)
