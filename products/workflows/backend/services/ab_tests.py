import uuid
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any, Final, Optional

from django.utils import timezone

from rest_framework import serializers

from posthog.models.team.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.workflows.backend.facade.contracts import ABTestSummary
from products.workflows.backend.models.hog_flow_ab_test import HogFlowABTest
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig

AB_TEST_ACTION_TYPE: Final = "ab_test"
AB_TESTS_FLAG: Final = "workflows-ab-tests"
AB_TEST_ARM_COUNT: Final = 2


def ab_tests_enabled(team: Team) -> bool:
    return feature_enabled_or_false(
        AB_TESTS_FLAG,
        str(team.uuid),
        groups={"organization": str(team.organization_id), "project": str(team.id)},
        group_properties={
            "organization": {"id": str(team.organization_id)},
            "project": {"id": str(team.id), "uuid": str(team.uuid)},
        },
        send_feature_flag_events=False,
    )


def ab_test_trigger_has_person(trigger: dict[str, Any]) -> bool:
    """Whether every run of this trigger carries a person, which a sticky assignment is keyed on."""
    trigger_type = trigger.get("type")
    if trigger_type == "batch":
        return (trigger.get("filters") or {}).get("audience_type") in (None, "persons")
    return trigger_type in ("event", "cohort")


def validate_ab_test_step(
    data: dict[str, Any],
    *,
    team: Optional[Team],
    hog_flow_id: Optional[str],
    live_test_id: Optional[str],
    enabled: Callable[[], bool],
) -> None:
    """Check an ab_test step and reduce its config to {test_id}, in place."""
    config = data.get("config")
    if not isinstance(config, dict):
        raise serializers.ValidationError({"config": "Must be an object: {test_id}."})
    # A workflow being created owns no test yet, so a copied step starts unbound.
    test_id = config.get("test_id") if hog_flow_id is not None else None
    data["config"] = {"test_id": None if test_id is None else str(test_id)}
    if test_id is not None and str(test_id) == live_test_id:
        return
    # Outside a request (internal re-saves) nothing new is being authored.
    if team is None:
        return
    if not enabled():
        raise serializers.ValidationError({"type": "A/B test steps aren't available for this project."})
    if test_id is None:
        return
    if not _is_uuid(test_id) or not (
        HogFlowABTest.objects.unscoped()
        .filter(team_id=team.id, hog_flow_id=hog_flow_id, action_id=data.get("id"), id=test_id)
        .exists()
    ):
        raise serializers.ValidationError(
            {"config": {"test_id": "No A/B test with this id was created for this step of this workflow."}}
        )


def validate_ab_test_flow(
    actions: list[dict[str, Any]], edges: list[dict[str, Any]], trigger: dict[str, Any], *, strict: bool
) -> None:
    """Refuse a workflow whose ab_test steps could not split people: a missing arm edge, or runs with no person."""
    if not strict or not any(action.get("type") == AB_TEST_ACTION_TYPE for action in actions):
        return
    if arm_errors := missing_arm_edges(actions, edges):
        raise serializers.ValidationError({"edges": arm_errors})
    if not ab_test_trigger_has_person(trigger):
        raise serializers.ValidationError(
            {
                "actions": (
                    "An A/B test step needs a trigger whose runs always have a person: an event, a cohort, "
                    "or a batch of persons."
                )
            }
        )


def start_ab_tests(team_id: int, actions: list[dict[str, Any]]) -> None:
    """Move the draft tests of a live workflow's ab_test steps to running. The judge counts days from here."""
    test_ids = [
        str(test_id)
        for action in actions
        if isinstance(action, dict)
        and action.get("type") == AB_TEST_ACTION_TYPE
        and _is_uuid(test_id := (action.get("config") or {}).get("test_id"))
    ]
    if test_ids:
        HogFlowABTest.objects.unscoped().filter(
            team_id=team_id, id__in=test_ids, status=HogFlowABTest.Status.DRAFT
        ).update(status=HogFlowABTest.Status.RUNNING, started_at=timezone.now())


def missing_arm_edges(actions: list[dict[str, Any]], edges: list[dict[str, Any]]) -> list[str]:
    """One message per ab_test step that lacks a branch edge for one of its arms."""
    wired = {(edge.get("from"), edge.get("index")) for edge in edges if edge.get("type") == "branch"}
    messages = []
    for action in actions:
        if action.get("type") != AB_TEST_ACTION_TYPE:
            continue
        missing = [index for index in range(AB_TEST_ARM_COUNT) if (action.get("id"), index) not in wired]
        if missing:
            messages.append(
                f"ab_test '{action.get('id')}' needs one 'branch' edge per arm: add index {', '.join(map(str, missing))}."
            )
    return messages


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _arm_entries(edges: list[dict[str, Any]], step: dict[str, Any]) -> dict[int, Optional[str]]:
    return {
        edge["index"]: edge.get("to")
        for edge in edges
        if edge.get("from") == step.get("id") and edge.get("type") == "branch" and isinstance(edge.get("index"), int)
    }


def _reachable(start: Optional[str], edges: list[dict]) -> set[str]:
    seen: set[str] = set()
    queue: deque = deque([start])
    while queue:
        node = queue.popleft()
        if node is None or node in seen:
            continue
        seen.add(node)
        queue.extend(edge.get("to") for edge in edges if edge.get("from") == node)
    return seen


def _click_tracking_off(action: dict) -> bool:
    config = action.get("config") or {}
    if config.get("tracking_enabled") is False or config.get("click_tracking_enabled") is False:
        return True
    return config.get("sensitive") is True and config.get("click_tracking_enabled") is not True


def refuse_ab_test_start(
    actions: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    conversion: Optional[Mapping[str, Any]],
    team: Team,
) -> None:
    """Refuse to put a workflow live with an A/B test that couldn't be judged."""
    steps = [action for action in actions if action.get("type") == AB_TEST_ACTION_TYPE]
    if not steps:
        return
    actions_by_id = {action.get("id"): action for action in actions}
    config = TeamWorkflowsConfig.objects.filter(team_id=team.id).first()
    if config is None or not config.capture_workflows_engagement_events:
        raise serializers.ValidationError(
            {"actions": "A/B tests are judged on engagement events. Turn on engagement events in sending rules first."}
        )
    for step in steps:
        name = step.get("name") or "A/B test"
        test_id = (step.get("config") or {}).get("test_id")
        test = (
            HogFlowABTest.objects.unscoped().filter(team_id=team.id, id=str(test_id)).first()
            if _is_uuid(test_id)
            else None
        )
        if test is None:
            raise serializers.ValidationError({"actions": f'The "{name}" step has no A/B test. Create one first.'})
        if (
            test.metric == HogFlowABTest.Metric.CONVERSION
            and not (conversion or {}).get("filters")
            and not (conversion or {}).get("events")
        ):
            raise serializers.ValidationError(
                {"actions": f'The "{name}" test is judged on conversions. Set a conversion goal first.'}
            )
        entries = _arm_entries(edges, step)
        for index, arm in enumerate(test.arms):
            entry = actions_by_id.get(entries.get(index))
            if arm.get("holdout") and (entry or {}).get("type") != "exit":
                raise serializers.ValidationError(
                    {"actions": f'The holdout arm of "{name}" must go straight to an exit step.'}
                )
            for action_id in _reachable(entries.get(index), edges):
                action = actions_by_id.get(action_id) or {}
                if action.get("type") == "function_email" and _click_tracking_off(action):
                    raise serializers.ValidationError(
                        {
                            "actions": f'The "{action.get("name") or "Email"}" step in an arm of "{name}" has '
                            "click tracking off, so the test couldn't count its clicks. Turn click tracking on."
                        }
                    )


def create_ab_test(
    *, team: Team, user_id: Optional[int], hog_flow_id: str, action_id: str, arms: list[dict[str, Any]], metric: str
) -> ABTestSummary:
    test = HogFlowABTest.objects.unscoped().create(
        team_id=team.id,
        hog_flow_id=hog_flow_id,
        action_id=action_id,
        arms=arms,
        metric=metric,
        created_by_id=user_id,
    )
    return ABTestSummary(
        id=test.id,
        hog_flow_id=test.hog_flow_id,
        action_id=test.action_id,
        status=test.status,
        arms=test.arms,
        metric=test.metric,
        winner=test.winner,
    )
