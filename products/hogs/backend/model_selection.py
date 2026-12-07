from rest_framework.exceptions import ValidationError

from posthog.models import Team

from products.hogs.backend.models import Topic
from products.tasks.backend.facade.ai_run_defaults import ACP, resolve_ai_run_defaults
from products.tasks.backend.facade.desktop_gateway import posthog_code_plan
from products.tasks.backend.facade.model_catalogue import (
    FREE_TIER_PIN_KEY,
    TASK_RUN_GATEWAY_PRODUCT,
    ModelChoice,
    find_model_choice,
    model_allowed_by_product_pin,
    plan_model_choices,
    runnable_model_choices,
)
from products.tasks.backend.facade.run_config import get_default_model_for_runtime_adapter


def _plan_pin(team: Team) -> str:
    return FREE_TIER_PIN_KEY if posthog_code_plan(team) == "free" else TASK_RUN_GATEWAY_PRODUCT


def available_chat_models(team: Team) -> tuple[ModelChoice, ...]:
    plan = _plan_pin(team)
    return tuple(choice for choice in plan_model_choices(TASK_RUN_GATEWAY_PRODUCT, plan) if choice.allowed)


def resolve_run_model(
    topic: Topic,
    model: str | None = None,
    effort: str | None = None,
    *,
    choices: tuple[ModelChoice, ...] | None = None,
    use_topic_model: bool = True,
) -> tuple[str, str, str | None]:
    if use_topic_model:
        model = model or topic.chat_model or None
        if model == (topic.chat_model or None):
            effort = effort or topic.chat_effort or None
    if model:
        choice = find_model_choice(model, runnable_model_choices(TASK_RUN_GATEWAY_PRODUCT))
        if choice is None or not model_allowed_by_product_pin(_plan_pin(topic.team), choice.model):
            raise ValidationError("Select a model available on this plan.")
    else:
        choices = available_chat_models(topic.team) if choices is None else choices
        choice, preferred_effort = _default_choice(topic, choices)
        effort = effort or preferred_effort
    allowed = choice.supported_efforts
    if effort not in allowed:
        effort = "high" if "high" in allowed else allowed[-1] if allowed else None
    return choice.model, choice.runtime_adapter, effort


def _default_choice(topic: Topic, choices: tuple[ModelChoice, ...]) -> tuple[ModelChoice, str | None]:
    if not choices:
        raise ValidationError("No models are available to start this run.")
    defaults = resolve_ai_run_defaults(topic.team_id, topic.owner_id)
    preferred = defaults.model if defaults.runtime == ACP else None
    product_default = get_default_model_for_runtime_adapter("claude")
    models = {choice.model: choice for choice in choices}
    choice = models.get(preferred or "") or models.get(product_default or "") or choices[0]
    effort = defaults.reasoning_effort if preferred == choice.model else None
    return choice, effort
