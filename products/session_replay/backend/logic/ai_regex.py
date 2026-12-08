"""Suggests a regex for a recordings filter from a description, through the AI gateway."""

import json
from json import JSONDecodeError

from openai.types.chat import (
    ChatCompletionMessageParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionUserMessageParam,
)
from pydantic import JsonValue

from posthog.llm.gateway_client import build_openai_client, openai_gateway_configured
from posthog.settings.session_replay import SESSION_REPLAY_AI_REGEX_MODEL

from products.session_replay.backend.ai_data.ai_regex_prompts import AI_REGEX_PROMPTS
from products.session_replay.backend.ai_data.ai_regex_schema import AiRegexSchema
from products.session_replay.backend.facade.contracts import RegexSuggestionError
from products.session_replay.backend.utils import clean_prompt_whitespace


def create_openai_messages(system_content: str, user_content: str) -> list[ChatCompletionMessageParam]:
    """Helper function to create properly typed OpenAI messages."""
    return [
        ChatCompletionSystemMessageParam(role="system", content=system_content),
        ChatCompletionUserMessageParam(role="user", content=user_content),
    ]


def suggest_regex(*, team_id: int, distinct_id: str, description: str) -> JsonValue:
    messages = create_openai_messages(
        system_content=clean_prompt_whitespace(AI_REGEX_PROMPTS),
        user_content=clean_prompt_whitespace(description),
    )

    if not openai_gateway_configured():
        raise RegexSuggestionError("AI features are only available in PostHog Cloud")

    client = build_openai_client(
        ai_product="session_replay",
        distinct_id=distinct_id,
        properties={"ai_feature": "ai_regex", "team_id": str(team_id)},
    )

    completion = client.beta.chat.completions.parse(
        model=SESSION_REPLAY_AI_REGEX_MODEL,
        messages=messages,
        response_format=AiRegexSchema,
        user=distinct_id,
    )

    if not completion.choices or not completion.choices[0].message.content:
        raise RegexSuggestionError("Invalid response from OpenAI")

    try:
        return json.loads(completion.choices[0].message.content)
    except JSONDecodeError:
        raise RegexSuggestionError("Invalid JSON response from OpenAI")
