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

GENERIC_STEP_TYPE: Final = "function"

# The literal template_id each fixed-template node type requires. A saved library template
# (from workflows-list-email-templates) is referenced via config.template_uuid, never here -
# putting its UUID in template_id is the dominant authoring mistake on these nodes.
STEP_TYPE_TEMPLATE_IDS: Final[Mapping[str, str]] = {
    "function_email": "template-email",
    "function_sms": "template-twilio",
    "function_push": "template-native-push",
}

# The worker executes a step by its template, so a generic step that runs a messaging template sends like the
# dedicated step type does.
TEMPLATE_CHANNELS: Final[Mapping[str, MessageChannel]] = {
    template_id: STEP_TYPE_CHANNELS[step_type] for step_type, template_id in STEP_TYPE_TEMPLATE_IDS.items()
}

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


def channels_of(actions: list[dict[str, Any]] | dict[str, Any] | None) -> frozenset[MessageChannel]:
    if not isinstance(actions, list):
        return frozenset()
    return frozenset(channel for step in actions if (channel := _step_channel(step)) is not None)


def kind_of(origin_product: str | None, channels: Collection[MessageChannel]) -> WorkflowKind:
    owned = OWNED_ORIGIN_KINDS.get(origin_product or "")
    if owned is not None:
        return owned
    return WorkflowKind.MESSAGING if channels else WorkflowKind.AUTOMATION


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


def lifecycle_event_properties(
    origin_product: str | None,
    actions: list[dict[str, Any]] | dict[str, Any] | None,
    trigger: dict[str, Any] | None,
) -> dict[str, EventPropertyValue]:
    channels = channels_of(actions)
    return {
        "has_messaging_step": bool(channels),
        "channels": sorted(channel.value for channel in channels),
        "kind": kind_of(origin_product, channels).value,
        "trigger_type": _trigger_type_of(trigger),
    }


def _step_channel(step: object) -> MessageChannel | None:
    if not isinstance(step, Mapping):
        return None
    step_type = step.get("type")
    if step_type == GENERIC_STEP_TYPE:
        config = step.get("config")
        template_id = config.get("template_id") if isinstance(config, Mapping) else None
        return TEMPLATE_CHANNELS.get(template_id) if isinstance(template_id, str) else None
    return STEP_TYPE_CHANNELS.get(step_type) if isinstance(step_type, str) else None


def _trigger_type_of(trigger: object) -> str | None:
    trigger_type = trigger.get("type") if isinstance(trigger, Mapping) else None
    return trigger_type if isinstance(trigger_type, str) and trigger_type in TRIGGER_TYPES else None


def channel_q(channel: MessageChannel) -> Q:
    """Workflows with at least one step that sends on `channel`, matched the way `channels_of` reads a step."""
    sends = Q()
    for step_type, step_channel in STEP_TYPE_CHANNELS.items():
        if step_channel == channel:
            sends |= Q(actions__contains=[{"type": step_type}])
    for template_id, template_channel in TEMPLATE_CHANNELS.items():
        if template_channel == channel:
            sends |= Q(actions__contains=[{"type": GENERIC_STEP_TYPE, "config": {"template_id": template_id}}])
    return sends


def _has_message_step_q() -> Q:
    sends = Q()
    for channel in MessageChannel:
        sends |= channel_q(channel)
    return sends
