"""DeepSeek provider for unified LLM client.

DeepSeek exposes an OpenAI-compatible API and is BYOKEY-only.
"""

from products.ai_observability.backend.llm.providers.openai_compatible_byok import OpenAICompatibleByokAdapter

DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"


class DeepSeekAdapter(OpenAICompatibleByokAdapter):
    """DeepSeek provider that reuses OpenAI's completion/streaming logic."""

    name = "deepseek"
    BASE_URL = DEEPSEEK_BASE_URL
    PROVIDER_DISPLAY_NAME = "DeepSeek"
