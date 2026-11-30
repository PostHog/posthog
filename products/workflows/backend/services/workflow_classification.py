from collections.abc import Collection, Mapping
from typing import Any, Final

from django.db.models import Q

from products.workflows.backend.facade.enums import HogFlowOriginProduct, MessageChannel, WorkflowKind

SANDBOX_EMAIL_ACTION_TYPE: Final = "email_sandbox"

STEP_TYPE_CHANNELS: Final[Mapping[str, MessageChannel]] = {
    "function_email": MessageChannel.EMAIL,
    "function_sms": MessageChannel.SMS,
    "function_push": MessageChannel.PUSH,
    SANDBOX_EMAIL_ACTION_TYPE: MessageChannel.EMAIL,
}

MESSAGING_ACTION_TYPES: Final[list[str]] = list(STEP_TYPE_CHANNELS)

# The trigger's own kinds, which live in the workflow's `trigger` field rather than on an action.
# Callers confuse the two (a stored workflow had an action of type "webhook", which is a trigger
# kind), so the rejection message can say which mistake was made. Mirrors HogFlowTriggerSchema in
# nodejs/src/cdp/schema/hogflow.ts.
TRIGGER_TYPES: Final[frozenset[str]] = frozenset(
    {
        "event",
        # A transactional email: one authenticated API call runs the workflow once.
        "api",
        "schedule",
        "manual",
        "batch",
        "tracking_pixel",
        "webhook",
        "data-warehouse-table",
        "data-warehouse-view",
        "internal-event",
        "cohort",
    }
)

OWNED_ORIGIN_KINDS: Final[Mapping[str, WorkflowKind]] = {
    HogFlowOriginProduct.LOOPS: WorkflowKind.LOOP,
    HogFlowOriginProduct.BROADCASTS: WorkflowKind.BROADCAST,
    HogFlowOriginProduct.TRANSACTIONAL_EMAILS: WorkflowKind.TRANSACTIONAL_EMAIL,
    HogFlowOriginProduct.TRANSACTIONAL_EMAIL_KEYS: WorkflowKind.TRANSACTIONAL_EMAIL,
    HogFlowOriginProduct.TRANSACTIONAL_PUSH: WorkflowKind.TRANSACTIONAL_PUSH,
}

EventPropertyValue = str | bool | list[str] | None

BEHAVIOURAL_KINDS: Final = frozenset({WorkflowKind.MESSAGING, WorkflowKind.AUTOMATION})


def step_types_of(actions: object) -> list[str]:
    if not isinstance(actions, list):
        return []
    return sorted({step["type"] for step in actions if isinstance(step, Mapping) and isinstance(step.get("type"), str)})


def channels_of(step_types: Collection[str]) -> frozenset[MessageChannel]:
    return frozenset(STEP_TYPE_CHANNELS[step_type] for step_type in step_types if step_type in STEP_TYPE_CHANNELS)


def kind_of(origin_product: str | None, step_types: Collection[str]) -> WorkflowKind:
    owned = OWNED_ORIGIN_KINDS.get(origin_product or "")
    if owned is not None:
        return owned
    return WorkflowKind.MESSAGING if channels_of(step_types) else WorkflowKind.AUTOMATION


def kind_q(kinds: Collection[WorkflowKind]) -> Q:
    requested = set(kinds)
    owned = Q(origin_product__in=[origin for origin, kind in OWNED_ORIGIN_KINDS.items() if kind in requested])
    behavioural = requested & BEHAVIOURAL_KINDS
    if not behavioural:
        return owned

    unowned = ~Q(origin_product__in=list(OWNED_ORIGIN_KINDS))
    if behavioural == BEHAVIOURAL_KINDS:
        return owned | unowned
    sends_messages = _has_message_step_q()
    return owned | (unowned & (sends_messages if WorkflowKind.MESSAGING in behavioural else ~sends_messages))


def event_properties(origin_product: str | None, step_types: Collection[str]) -> dict[str, EventPropertyValue]:
    channels = channels_of(step_types)
    return {
        "has_messaging_step": bool(channels),
        "channels": sorted(channel.value for channel in channels),
        "kind": kind_of(origin_product, step_types).value,
    }


def lifecycle_event_properties(
    origin_product: str | None,
    actions: list[dict[str, Any]] | dict[str, Any] | None,
    trigger: dict[str, Any] | None,
) -> dict[str, EventPropertyValue]:
    return {
        **event_properties(origin_product, step_types_of(actions)),
        "trigger_type": _trigger_type_of(trigger),
    }


def _trigger_type_of(trigger: object) -> str | None:
    trigger_type = trigger.get("type") if isinstance(trigger, Mapping) else None
    return trigger_type if isinstance(trigger_type, str) and trigger_type in TRIGGER_TYPES else None


def _has_message_step_q() -> Q:
    sends = Q()
    for step_type in MESSAGING_ACTION_TYPES:
        sends |= Q(actions__contains=[{"type": step_type}])
    return sends
