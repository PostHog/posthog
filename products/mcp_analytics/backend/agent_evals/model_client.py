from argparse import ArgumentParser
from collections.abc import Mapping
from typing import cast

import httpx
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


def add_allow_recorded_prompts(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--allow-recorded-prompts",
        action="store_true",
        help="Accept a gateway credential that cannot keep prompts off the gateway's record. "
        "The prompts, tool results included, are then stored in the project that owns the credential.",
    )


def eval_model_client(stage: str, *, allow_recorded_prompts: bool = False) -> anthropic.AsyncAnthropic:
    """The AI gateway client for one stage of an eval.

    An eval runs from a developer shell on any network, so the gateway must be https unless it is on
    this machine. Prompts carry what the MCP server returned, so every request asks the gateway to
    keep them off the generation it records. The gateway grants that to a ``phs_`` key only, so any
    other credential is refused unless the caller accepts the record.
    """
    try:
        config = resolve_ai_gateway_config()
        if config is not None:
            if resolve_https_ai_gateway_config() is None:
                raise ModelUnavailable("AI_GATEWAY_URL must be https unless the gateway runs on this machine")
            if not (config.api_key.startswith("phs_") or allow_recorded_prompts):
                raise ModelUnavailable(
                    "AI_GATEWAY_API_KEY cannot keep prompts off the gateway's record. "
                    "Pass --allow-recorded-prompts to store them in the project that owns it."
                )
        client = build_async_anthropic_client(ai_product="mcp_analytics", ai_stage=stage)
    except GatewayNotConfiguredError as unset:
        raise ModelUnavailable(str(unset)) from None
    except (ValueError, httpx.InvalidURL):
        # The parser's message can quote the URL, which may hold a credential.
        raise ModelUnavailable("AI_GATEWAY_URL is not a valid URL") from None
    # The SDK also sends ANTHROPIC_AUTH_TOKEN from the environment as a bearer, which a developer shell
    # often holds for another endpoint. It drops a header whose default is Omit, though its type says str.
    headers = {**(ai_gateway_headers(privacy_mode=True) or {}), "Authorization": anthropic.Omit()}
    return client.with_options(default_headers=cast(Mapping[str, str], headers))
