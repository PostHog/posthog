"""The one graph a broadcast may have: a batch trigger for a person audience, one message step and one exit,
joined trigger to message to exit. The broadcast editor can only show and edit that graph."""

from collections.abc import Collection
from typing import Any, Final, Optional

from rest_framework.exceptions import ValidationError

from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services.hog_flow_reads import BROADCAST_TRIGGER_TYPE

BROADCAST_MESSAGE_ACTION_TYPES: Final = frozenset({"function_email", "function_push"})
BROADCAST_SHAPE_FLAG: Final = "workflows-broadcast-shape-required"
BROADCAST_SHAPE_REQUIRED: Final = (
    "A broadcast can only have a trigger, one email or push step, and an exit. "
    "To add other steps, create it as a regular workflow instead of a broadcast."
)


def _dicts(items: Any) -> list[dict]:
    return [item for item in items or [] if isinstance(item, dict)] if isinstance(items, list) else []


def _paths(edges: Any) -> set[tuple[object, object]]:
    return {(edge.get("from"), edge.get("to")) for edge in _dicts(edges)}


def has_broadcast_shape(
    actions: Any, edges: Any, message_types: Collection[str] = BROADCAST_MESSAGE_ACTION_TYPES
) -> bool:
    """canEditInWizard in the frontend, plus the batch trigger the broadcast editor always creates."""
    steps = _dicts(actions)
    triggers = [step for step in steps if step.get("type") == "trigger"]
    messages = [step for step in steps if step.get("type") in message_types]
    exits = [step for step in steps if step.get("type") == "exit"]
    if len(steps) != 3 or len(triggers) != 1 or len(messages) != 1 or len(exits) != 1:
        return False
    config = triggers[0].get("config") or {}
    if config.get("type") != BROADCAST_TRIGGER_TYPE or (config.get("filters") or {}).get("audience_type") == "accounts":
        return False
    trigger_id, message_id, exit_id = triggers[0].get("id"), messages[0].get("id"), exits[0].get("id")
    return _paths(edges) == {(trigger_id, message_id), (message_id, exit_id)}


def _structure(actions: Any, edges: Any) -> tuple[frozenset, frozenset]:
    return (
        frozenset((step.get("id"), step.get("type")) for step in _dicts(actions)),
        frozenset(_paths(edges)),
    )


def _enforced_for(team_id: int) -> bool:
    team = Team.objects.only("uuid", "organization_id").get(id=team_id)
    organization_id = str(team.organization_id)
    return feature_enabled_or_false(
        BROADCAST_SHAPE_FLAG,
        str(team.uuid),
        groups={"organization": organization_id, "project": str(team_id)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": str(team_id)}},
        send_feature_flag_events=False,
    )


def require_broadcast_shape(
    *,
    team_id: int,
    origin_product: Optional[str],
    actions: Any,
    edges: Any,
    previous: Optional[tuple[Any, Any]],
) -> None:
    """Refuse a broadcast graph the broadcast editor cannot show. `previous` is the (actions, edges) the write
    replaces, or None for a new workflow. A broadcast saved before this rule keeps working: a write that keeps
    its steps and joins as they were passes, even when they break the rule, so only adding, removing or
    rejoining steps has to end in the broadcast shape."""
    if origin_product != HogFlow.OriginProduct.BROADCASTS or has_broadcast_shape(actions, edges):
        return
    if previous is not None and _structure(actions, edges) == _structure(*previous):
        return
    if _enforced_for(team_id):
        raise ValidationError({"actions": BROADCAST_SHAPE_REQUIRED})
