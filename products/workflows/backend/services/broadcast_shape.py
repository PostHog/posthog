"""The one graph a broadcast may have: a batch trigger for a person audience, one message step and one exit,
joined trigger to message to exit. The broadcast editor can only show and edit that graph."""

from collections.abc import Collection
from typing import Final, Optional

from rest_framework.exceptions import ValidationError

from posthog.dataclasses import frozen
from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services.ab_tests import AB_TESTS_FLAG
from products.workflows.backend.services.hog_flow_reads import BROADCAST_TRIGGER_TYPE

BROADCAST_MESSAGE_ACTION_TYPES: Final = frozenset({"function_email", "function_push"})
BROADCAST_SHAPE_FLAG: Final = "workflows-broadcast-shape-required"
BROADCAST_SHAPE_REQUIRED: Final = (
    "A broadcast can only have a trigger, one email or push step, and an exit. "
    "To add other steps, create it as a regular workflow instead of a broadcast."
)


def _dicts(items: object) -> list[dict]:
    return [item for item in items or [] if isinstance(item, dict)] if isinstance(items, list) else []


@frozen
class _Path:
    source: object
    target: object


@frozen
class _Structure:
    steps: frozenset
    paths: frozenset[_Path]


def _paths(edges: object) -> frozenset[_Path]:
    return frozenset(_Path(source=edge.get("from"), target=edge.get("to")) for edge in _dicts(edges))


def has_broadcast_shape(
    actions: object, edges: object, message_types: Collection[str] = BROADCAST_MESSAGE_ACTION_TYPES
) -> bool:
    """canEditInWizard in the frontend, plus the batch trigger the broadcast editor always creates."""
    steps = _dicts(actions)
    triggers = [step for step in steps if step.get("type") == "trigger"]
    messages = [step for step in steps if step.get("type") in message_types]
    exits = [step for step in steps if step.get("type") == "exit"]
    if len(steps) != 3 or len(triggers) != 1 or len(messages) != 1 or len(exits) != 1:
        return False
    if not _is_batch_trigger(triggers[0]):
        return False
    return joins_in_order(edges, triggers[0].get("id"), messages[0].get("id"), exits[0].get("id"))


def _is_batch_trigger(trigger: dict) -> bool:
    config = trigger.get("config")
    config = config if isinstance(config, dict) else {}
    filters = config.get("filters")
    filters = filters if isinstance(filters, dict) else {}
    return config.get("type") == BROADCAST_TRIGGER_TYPE and filters.get("audience_type") != "accounts"


def has_ab_test_broadcast_shape(actions: object, edges: object) -> bool:
    """A broadcast A/B test: the batch trigger, an ab_test step, one email per arm, and one exit both emails join."""
    steps = _dicts(actions)
    kinds = ("trigger", "ab_test", "function_email", "exit")
    by_type = {kind: [step for step in steps if step.get("type") == kind] for kind in kinds}
    if len(steps) != 5 or [len(by_type[kind]) for kind in kinds] != [1, 1, 2, 1]:
        return False
    (trigger,), (ab_test,), emails, (exit_step,) = (by_type[kind] for kind in kinds)
    # Arm 0 and arm 1 each branch to their own email, and every other join is a plain continue.
    arms = {edge.get("index"): edge.get("to") for edge in _dicts(edges) if edge.get("type") == "branch"}
    email_ids = {email.get("id") for email in emails}
    return (
        _is_batch_trigger(trigger)
        and set(arms) == {0, 1}
        and set(arms.values()) == email_ids
        and {
            (
                edge.get("from"),
                edge.get("to"),
                edge.get("type"),
                edge.get("index") if edge.get("type") == "branch" else None,
            )
            for edge in _dicts(edges)
        }
        == {
            (trigger.get("id"), ab_test.get("id"), "continue", None),
            *((ab_test.get("id"), arms[index], "branch", index) for index in (0, 1)),
            *((email_id, exit_step.get("id"), "continue", None) for email_id in email_ids),
        }
    )


def joins_in_order(edges: object, trigger_id: object, message_id: object, exit_id: object) -> bool:
    """Whether the only edges run trigger to message and message to exit."""
    return _paths(edges) == {_Path(source=trigger_id, target=message_id), _Path(source=message_id, target=exit_id)}


def _structure(actions: object, edges: object) -> _Structure:
    return _Structure(
        steps=frozenset((step.get("id"), step.get("type")) for step in _dicts(actions)),
        paths=_paths(edges),
    )


def _flag_on(flag: str, team_id: int) -> bool:
    team = Team.objects.only("uuid", "organization_id").get(id=team_id)
    organization_id = str(team.organization_id)
    return feature_enabled_or_false(
        flag,
        str(team.uuid),
        groups={"organization": organization_id, "project": str(team_id)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": str(team_id)}},
        # Callers hold the workflow's row lock, so a remote flag fetch must never run here.
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


def require_broadcast_shape(
    *,
    team_id: int,
    origin_product: Optional[str],
    actions: object,
    edges: object,
    previous: Optional[tuple[object, object]],
) -> None:
    """Refuse a broadcast graph the broadcast editor cannot show. `previous` is the (actions, edges) the write
    replaces, or None for a new workflow. A broadcast saved off-shape before this rule keeps working: a write
    that keeps its steps and joins as they were passes, so only adding, removing or rejoining its steps has to
    end in the broadcast shape."""
    if origin_product != HogFlow.OriginProduct.BROADCASTS or has_broadcast_shape(actions, edges):
        return
    if has_ab_test_broadcast_shape(actions, edges) and _flag_on(AB_TESTS_FLAG, team_id):
        return
    if (
        previous is not None
        and not has_broadcast_shape(*previous)
        and _structure(actions, edges) == _structure(*previous)
        # A saved A/B broadcast must keep its exact joins, so an edit can't break its arms under the exemption.
        and (edges == previous[1] or not has_ab_test_broadcast_shape(*previous))
    ):
        return
    if _flag_on(BROADCAST_SHAPE_FLAG, team_id):
        raise ValidationError({"actions": BROADCAST_SHAPE_REQUIRED})
