"""Jev, PostHog's decision model, picks among options the setup steps extract; it writes no text.

The `aeo-decision-model` flag turns it on per team. `shadow` keeps today's competitor suggestions and records what
the models would have picked. `live` shows Jev's picks for competitors, keywords and imported questions' topics,
falls back to today's path, and still records the other competitor models.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from typing import Literal

import structlog

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.ph_client import get_feature_flag_or_none

from products.ml_inference.backend.facade import api as ml_inference
from products.ml_inference.backend.facade.contracts import (
    ChoiceAnswer,
    DecisionAnswer,
    DecisionQuestion,
    DecisionRequest,
    JsonValue,
    NoulAnswer,
)
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)

FLAG = "aeo-decision-model"
AI_PRODUCT = "aeo"
# The model reads every question against the whole state, so a request stays small: few questions, short texts.
QUESTIONS_PER_REQUEST = 16
STATE_TEXT_CHARS = 300
COMPETITOR_FEATURE = "competitor_confirmation"
# The model says yes at 0.5 to most brands named after a common word; 0.7 trades a little recall for precision.
COMPETITOR_PROBABILITY = 0.7
_COMPETITOR_QUESTION = DecisionQuestion(
    type=DecisionQuestionType.NOUL,
    instructions="Is the company `{key}` a competitor of `site`: does it sell a product or service that a buyer of "
    "what `site` sells would consider instead of `site`?",
    criteria={
        "true": "Sells a product or service in the same category, to the same kind of buyer, for the same need.",
        "false": "A publisher, blog, community, marketplace, review or comparison site, a cloud, infrastructure or "
        "tooling vendor the site builds on, a partner or integration, a customer, or an unrelated company.",
    },
)


@frozen
class BrandInput:
    name: str
    domain: str


def mode(team_id: int) -> Literal["shadow", "live"] | None:
    value = get_feature_flag_or_none(
        FLAG,
        str(team_id),
        groups={"project": str(team_id)},
        group_properties={"project": {"id": str(team_id)}},
        send_feature_flag_events=False,
    )
    if value not in ("live", "shadow"):
        return None
    # The models read the team's brands and questions, so an organization must have approved AI data processing.
    if not Team.objects.filter(id=team_id, organization__is_ai_data_processing_approved=True).exists():
        return None
    return "live" if value == "live" else "shadow"


def ask(
    team_id: int,
    question: DecisionQuestion,
    *,
    feature: str,
    context: Mapping[str, JsonValue],
    items: Sequence[str],
    item_key: str,
    trace_id: str | None = None,
    role: str = "live",
    deadline: float | None = None,
) -> list[DecisionAnswer]:
    """One answer per item, in the items' order. `question` names the item as `{key}`, which resolves to
    `{item_key}.iN` in the state. Raises the ml_inference errors when the model gives no answer, and TimeoutError
    when the `time.monotonic()` deadline passes first."""
    answers: list[DecisionAnswer] = []
    for start in range(0, len(items), QUESTIONS_PER_REQUEST):
        chunk = items[start : start + QUESTIONS_PER_REQUEST]
        keys = [f"i{index}" for index in range(len(chunk))]
        texts: dict[str, JsonValue] = {key: " ".join(item.split())[:STATE_TEXT_CHARS] for key, item in zip(keys, chunk)}
        timeout = None if deadline is None else deadline - time.monotonic()
        if timeout is not None and timeout <= 0:
            raise TimeoutError("The decision deadline passed")
        result = ml_inference.decide_when_available(
            DecisionRequest(
                team_id=team_id,
                state={**context, item_key: texts},
                questions={
                    key: DecisionQuestion(
                        type=question.type,
                        instructions=question.instructions.format(key=f"{item_key}.{key}"),
                        criteria=question.criteria,
                    )
                    for key in keys
                },
                ai_product=AI_PRODUCT,
                trace_id=trace_id,
                properties={"aeo_feature": feature, "aeo_role": role},
                # The state holds the team's questions and brands; the shadow events carry what analysis needs.
                privacy_mode=True,
            ),
            timeout_seconds=timeout,
        )
        answers.extend(result.answers[key] for key in keys)
    return answers


def probability(answer: DecisionAnswer) -> float:
    # A refusal counts as a no: the item is dropped rather than kept on a guess.
    return answer.probability if isinstance(answer, NoulAnswer) else 0.0


def choice(answer: DecisionAnswer, *, min_confidence: float) -> str:
    return answer.choice if isinstance(answer, ChoiceAnswer) and answer.confidence >= min_confidence else ""


def with_fallback[T](run: Callable[[], T], fallback: Callable[[], T], *, team_id: int, feature: str) -> T:
    """`run()`, or `fallback()` when the decision model gives no answer (a 429, an outage, a bad reply), so the
    setup step degrades to the path it had before instead of failing."""
    try:
        return run()
    except Exception as error:
        logger.warning("aeo_decision_fallback", team_id=team_id, feature=feature, error=type(error).__name__)
        return fallback()


def competitor_probabilities(
    team_id: int,
    site: Mapping[str, str],
    brands: Sequence[BrandInput],
    *,
    role: str,
    trace_id: str | None = None,
    deadline: float | None = None,
) -> list[float]:
    answers = ask(
        team_id,
        _COMPETITOR_QUESTION,
        feature=COMPETITOR_FEATURE,
        context=dict(site),
        items=[f"{brand.name} ({brand.domain})" for brand in brands],
        item_key="brands",
        trace_id=trace_id,
        role=role,
        deadline=deadline,
    )
    return [probability(answer) for answer in answers]
