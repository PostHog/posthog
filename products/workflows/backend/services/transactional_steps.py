"""Which email steps send as transactional email. Transactional email skips opt-outs, the frequency cap, the email
quota and the reputation auto-pause, and usage reports price a send by its step id. So the server decides each
email step's send class from the workflow, and a client never gets a step into a transactional class by naming it."""

from collections.abc import Iterable
from enum import StrEnum
from typing import Any, Final
from uuid import UUID

from rest_framework.exceptions import ValidationError

from products.workflows.backend.facade.contracts import TRANSACTIONAL_EMAIL_ACTION_ID, TRANSACTIONAL_PUSH_ACTION_ID
from products.workflows.backend.facade.enums import HogFlowOriginProduct
from products.workflows.backend.models.hog_flow_schedule.hog_flow_schedule import SCHEDULED_TRIGGER_TYPES
from products.workflows.backend.services.workflow_classification import SANDBOX_EMAIL_ACTION_TYPE

EMAIL_TEMPLATE_ID: Final = "template-email"
TRANSACTIONAL_ORIGINS: Final[frozenset[str]] = frozenset(
    {
        HogFlowOriginProduct.TRANSACTIONAL_EMAILS,
        HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS,
        HogFlowOriginProduct.TRANSACTIONAL_PUSH,
    }
)
_API_SEND_ORIGINS: Final[frozenset[str]] = frozenset(
    {HogFlowOriginProduct.TRANSACTIONAL_EMAILS, HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS}
)
# The send APIs make these workflows with an `api` trigger and one message step under this id.
_RESERVED_STEPS: Final[dict[str, tuple[str, frozenset[str]]]] = {
    TRANSACTIONAL_EMAIL_ACTION_ID: ("function_email", _API_SEND_ORIGINS),
    TRANSACTIONAL_PUSH_ACTION_ID: ("function_push", frozenset({HogFlowOriginProduct.TRANSACTIONAL_PUSH})),
}
# Anyone with the project token can capture an analytics event under a support event name, so only the internal
# events stream, which only the server writes, can start a support workflow. The support events are listed in
# products/conversations/backend/events.py.
_SUPPORT_EVENT_PREFIX: Final = "$conversation_"

TRANSACTIONAL_STEP_REFUSED: Final = (
    "Email in workflows and broadcasts is marketing email, so '{step}' can't use a transactional message category. "
    "Choose a marketing category, or send this email with the transactional email API."
)
RESERVED_STEP_REFUSED: Final = "The step id '{step}' is reserved for the transactional send API. Use another id."


class EmailSendClass(StrEnum):
    API = "api"
    SUPPORT = "support"
    LEGACY = "legacy"
    MARKETING = "marketing"


def is_email_step(step: dict[str, Any]) -> bool:
    step_type = step.get("type")
    return step_type in ("function_email", SANDBOX_EMAIL_ACTION_TYPE) or (
        step_type == "function" and _config(step).get("template_id") == EMAIL_TEMPLATE_ID
    )


def email_send_class(*, origin_product: str | None, actions: object, step: dict[str, Any]) -> EmailSendClass:
    """The class of one email step in a workflow with these steps. A legacy step keeps its exemptions only because
    the write rule stops new ones; see `require_transactional_steps_allowed`."""
    # The worker sends a step without the transactional type as marketing, whatever its id or workflow.
    if not _claims_transactional(step):
        return EmailSendClass.MARKETING
    trigger = _trigger_config(_dicts(actions))
    if _is_reserved_step_of(origin_product, trigger, step):
        return EmailSendClass.API
    # The CDP sends only the reserved step of a send-API workflow as API email, so its other steps go out as marketing.
    if (
        origin_product == HogFlowOriginProduct.BROADCASTS
        or trigger.get("type") in SCHEDULED_TRIGGER_TYPES
        or _is_api_send_workflow(origin_product, trigger)
    ):
        return EmailSendClass.MARKETING
    if _is_support_trigger(trigger):
        return EmailSendClass.SUPPORT
    return EmailSendClass.LEGACY


def _is_api_send_workflow(origin_product: str | None, trigger: dict[str, Any]) -> bool:
    """A workflow the transactional email API made. Only the server sets these origins, so a client can't claim one."""
    return origin_product in _API_SEND_ORIGINS and trigger.get("type") == "api"


def holds_transactional_email(actions: object) -> bool:
    return any(_claims_transactional(step) for step in _dicts(actions))


def require_transactional_steps_allowed(
    *,
    origin_product: str | None,
    actions: list[dict[str, Any]] | None,
    stored: Iterable[list[dict[str, Any]] | None],
) -> None:
    """Refuse a client write that would give a step a transactional class it didn't already have. `stored` holds the
    step lists the workflow already has, its live steps and its staged draft's. A legacy step stays only when one of
    them has the same step id as a legacy step, so an older workflow can't add one and a new workflow has none."""
    steps = _dicts(actions)
    trigger = _trigger_config(steps)
    for step in steps:
        if _reserved_step(step) is not None and not _is_reserved_step_of(origin_product, trigger, step):
            raise ValidationError({"actions": RESERVED_STEP_REFUSED.format(step=step["id"])})
    legacy_ids: set[str] | None = None
    for step in steps:
        if not _claims_transactional(step):
            continue
        if legacy_ids is None:
            legacy_ids = grandfathered_step_ids(origin_product, stored)
        if not may_claim_transactional(
            origin_product=origin_product, actions=steps, step=step, grandfathered=legacy_ids
        ):
            raise ValidationError(
                {"actions": TRANSACTIONAL_STEP_REFUSED.format(step=step.get("name") or _step_id(step))}
            )


def may_claim_transactional(
    *, origin_product: str | None, actions: list[dict[str, Any]], step: dict[str, Any], grandfathered: set[str]
) -> bool:
    """Whether this email step, which claims the transactional type, may keep it in a workflow with these steps.
    `grandfathered` holds the ids from `grandfathered_step_ids` of the workflow's stored steps."""
    send_class = email_send_class(origin_product=origin_product, actions=actions, step=step)
    return send_class in (EmailSendClass.API, EmailSendClass.SUPPORT) or (
        send_class is EmailSendClass.LEGACY and _step_id(step) in grandfathered
    )


def keeps_category_without_type(
    *,
    origin_product: str | None,
    actions: list[dict[str, Any]],
    step: dict[str, Any],
    live: list[dict[str, Any]] | None,
) -> bool:
    """Whether an older email step with a transactional category but no type stays marketing on this save. These
    steps send as marketing, and a save that keeps the category of the live step with the same id keeps them that
    way. A new step, a changed category, or a broadcast or batch or schedule workflow gets no such pass."""
    config = _config(step)
    step_id = _step_id(step)
    category_id = config.get("message_category_id")
    if step_id is None or not category_id or config.get("message_category_type") is not None:
        return False
    claimed = {**step, "config": {**config, "message_category_type": "transactional"}}
    if email_send_class(origin_product=origin_product, actions=actions, step=claimed) is not EmailSendClass.LEGACY:
        return False
    return any(
        _step_id(stored) == step_id
        and _config(stored).get("message_category_type") is None
        and same_category_id(_config(stored).get("message_category_id"), category_id)
        for stored in _dicts(live)
    )


def same_category_id(left: str | UUID | None, right: str | UUID | None) -> bool:
    """Django reads a category id with or without hyphens, braces or a URN prefix, so two spellings can name one
    category. A save stores the canonical spelling, while an older stored step can keep another one."""
    return (_canonical_uuid(left) or left) == (_canonical_uuid(right) or right)


def with_canonical_category_ids(actions: Any) -> Any:
    """The actions with each email step's category id in its canonical spelling, so comparing two versions of a
    workflow does not read a respelled id as a changed category. Only email steps: a save stores their id in the
    canonical spelling, while other steps keep the spelling they were sent with and the worker matches it exactly."""
    if not isinstance(actions, list):
        return actions
    return [
        {**action, "config": {**action["config"], "message_category_id": canonical}}
        if isinstance(action, dict)
        and is_email_step(action)
        and isinstance(action.get("config"), dict)
        and (canonical := canonical_category_id(action["config"].get("message_category_id"))) is not None
        else action
        for action in actions
    ]


def canonical_category_id(value: str | UUID | None) -> str | None:
    """The canonical spelling of a category id, or None when the value is not a UUID."""
    return _canonical_uuid(value)


def _canonical_uuid(value: Any) -> str | None:
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value.strip()))
    except ValueError:
        return None


def grandfathered_step_ids(origin_product: str | None, stored: Iterable[list[dict[str, Any]] | None]) -> set[str]:
    """The ids of the legacy transactional email steps a workflow already stores, live or in its staged draft. These
    steps keep their transactional type, with or without a category, as long as the workflow keeps sending them as
    legacy email."""
    return {
        step_id
        for steps in stored
        for step in _dicts(steps)
        if (step_id := _step_id(step)) is not None
        and email_send_class(origin_product=origin_product, actions=steps, step=step) is EmailSendClass.LEGACY
    }


def _claims_transactional(step: dict[str, Any]) -> bool:
    return is_email_step(step) and _config(step).get("message_category_type") == "transactional"


def _step_id(step: dict[str, Any]) -> str | None:
    step_id = step.get("id")
    return step_id if isinstance(step_id, str) else None


def _reserved_step(step: dict[str, Any]) -> tuple[str, frozenset[str]] | None:
    step_id = _step_id(step)
    return _RESERVED_STEPS.get(step_id) if step_id is not None else None


def _is_reserved_step_of(origin_product: str | None, trigger: dict[str, Any], step: dict[str, Any]) -> bool:
    reserved = _reserved_step(step)
    if reserved is None:
        return False
    step_type, origins = reserved
    return origin_product in origins and trigger.get("type") == "api" and step.get("type") == step_type


def _is_support_trigger(trigger: dict[str, Any]) -> bool:
    if trigger.get("type") != "internal-event":
        return False
    filters = trigger.get("filters")
    # A lenient draft can store any JSON value in these fields.
    if not isinstance(filters, dict) or filters.get("actions"):
        return False
    events = filters.get("events")
    return (
        isinstance(events, list)
        and bool(events)
        and all(
            isinstance(event, dict)
            and isinstance(event.get("id"), str)
            and event["id"].startswith(_SUPPORT_EVENT_PREFIX)
            for event in events
        )
    )


def _trigger_config(steps: list[dict[str, Any]]) -> dict[str, Any]:
    trigger = next((step for step in steps if step.get("type") == "trigger"), None)
    return _config(trigger) if trigger is not None else {}


def _config(step: dict[str, Any]) -> dict[str, Any]:
    config = step.get("config")
    return config if isinstance(config, dict) else {}


def _dicts(items: object) -> list[dict[str, Any]]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
