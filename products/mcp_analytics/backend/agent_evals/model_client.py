import anthropic

from posthog.llm.gateway_client import (
    GatewayNotConfiguredError,
    ai_gateway_headers,
    build_async_anthropic_client,
    resolve_ai_gateway_config,
    resolve_https_ai_gateway_config,
)


class ModelUnavailable(Exception):
    """No model call can be made from this machine."""


def eval_model_client(stage: str) -> anthropic.AsyncAnthropic:
    """The AI gateway client for one stage of an eval.

    An eval runs from a developer shell on any network, so the gateway must be https unless it is on
    this machine. Prompts carry what the MCP server returned, so every request asks the gateway to
    keep them off the generation it records. A developer-mode token cannot ask for that.
    """
    try:
        if resolve_ai_gateway_config() is not None and resolve_https_ai_gateway_config() is None:
            raise ModelUnavailable("AI_GATEWAY_URL must be https unless the gateway runs on this machine")
        client = build_async_anthropic_client(ai_product="mcp_analytics", ai_stage=stage)
    except GatewayNotConfiguredError as unset:
        raise ModelUnavailable(str(unset)) from None
    except ValueError:
        # The parser's message can quote the URL, which may hold a credential.
        raise ModelUnavailable("AI_GATEWAY_URL is not a valid URL") from None
    return client.with_options(default_headers=ai_gateway_headers(privacy_mode=True))
