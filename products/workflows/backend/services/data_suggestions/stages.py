"""Ask Jev, the decision model, which customer lifecycle stage each candidate event marks."""

from collections.abc import Sequence
from typing import cast, get_args

import structlog

from posthog.exceptions_capture import capture_exception
from posthog.llm.gateway_client import team_distinct_id
from posthog.llm.managed_decision_model import ManagedDecisionModel
from posthog.llm.system_one import ChoiceAnswer, ChoiceQuestion, SystemOneNotConfigured, SystemOneRequestFailed
from posthog.llm.system_one_client import GATEWAY_MAX_QUESTIONS, build_system_one_client

from products.workflows.backend.facade.contracts import LifecycleStage
from products.workflows.backend.services.data_suggestions.ranking import guess_stage

logger = structlog.get_logger(__name__)

STAGE_MODEL = ManagedDecisionModel("workflows-data-suggestion-stages")
MIN_CONFIDENCE = 0.5
MIN_CONFIDENCE_BY_STAGE: dict[str, float] = {"signup": 0.7, "onboarding": 0.7}
MAX_CLASSIFIED_EVENTS = GATEWAY_MAX_QUESTIONS * 3
_TIMEOUT_SECONDS = 15.0
GATEWAY_BUSY_STATUS_CODES = frozenset({429, 529})

STAGE_CRITERIA: dict[str, str] = {
    "signup": "A new account or user is created, or someone registers.",
    "onboarding": "A first step after sign-up: setup, activation, a first key action, or inviting teammates.",
    "trial": "A trial starts, is used, or is about to end.",
    "purchase": "Someone pays, upgrades, subscribes, orders or checks out.",
    "churn_risk": "Someone cancels, downgrades, unsubscribes, deletes their account or goes inactive.",
    "failure": "Something went wrong for the user, such as an error, a failed payment or a failed action.",
    "support": "A support ticket, a survey answer or other feedback.",
    "other": "Routine product usage or a technical event that marks none of the moments above.",
}


class StageClassificationFailed(Exception):
    """Jev is not configured or did not answer, so the stages for this run are unknown."""


def classify_event_stages(*, team_id: int, event_names: Sequence[str]) -> dict[str, LifecycleStage]:
    """The stage Jev picks for each event it answers with enough confidence. Raises StageClassificationFailed
    when Jev is not configured or fails."""
    names = list(event_names)[:MAX_CLASSIFIED_EVENTS]
    if not names:
        return {}
    try:
        client = build_system_one_client(
            model=STAGE_MODEL.current(),
            ai_product="workflows",
            distinct_id=team_distinct_id(team_id),
            properties={"ai_feature": "data_suggestion_stages"},
            timeout=_TIMEOUT_SECONDS,
        )
    except SystemOneNotConfigured as error:
        raise StageClassificationFailed() from error

    stages: dict[str, LifecycleStage] = {}
    valid_stages = set(get_args(LifecycleStage))
    for start in range(0, len(names), GATEWAY_MAX_QUESTIONS):
        chunk = names[start : start + GATEWAY_MAX_QUESTIONS]
        questions = {
            f"e{index}": ChoiceQuestion(
                instructions=(
                    f"Which customer lifecycle stage does the product analytics event at index {index} of "
                    "`event_names` in the state mark? Judge only from the name."
                ),
                criteria=STAGE_CRITERIA,
            )
            for index in range(len(chunk))
        }
        try:
            result = client.decide(state={"event_names": chunk}, questions=questions)
        except SystemOneRequestFailed as error:
            logger.warning(
                "workflows.data_suggestions.stage_classification_failed",
                team_id=team_id,
                status_code=error.status_code,
            )
            if error.status_code not in GATEWAY_BUSY_STATUS_CODES:
                capture_exception(error, {"team_id": team_id, "chunk_size": len(chunk)})
            raise StageClassificationFailed() from error
        for index, name in enumerate(chunk):
            answer = result.answers.get(f"e{index}")
            if isinstance(answer, ChoiceAnswer) and answer.choice in valid_stages:
                required = MIN_CONFIDENCE_BY_STAGE.get(answer.choice, MIN_CONFIDENCE)
                confident = answer.confidence >= required
                looks_like = guess_stage(name) == answer.choice
                agrees = answer.choice not in MIN_CONFIDENCE_BY_STAGE or looks_like
                stages[name] = cast(LifecycleStage, answer.choice) if looks_like or (confident and agrees) else "other"
    return stages
