from collections import Counter
from collections.abc import Callable
from typing import Any, Final

from rest_framework import serializers

from posthog.models.team.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.workflows.backend.facade.enums import HogFlowABTestMetric

AB_TEST_ACTION_TYPE: Final = "ab_test"
AB_TESTS_FLAG: Final = "workflows-ab-tests"
AB_TEST_ARM_COUNT: Final = 2
AB_TEST_CONTROL_KEY: Final = "control"
# A test judged on the workflow's 90 day default would take months, so its goal window is shorter.
AB_TEST_DEFAULT_GOAL_WINDOW: Final = "7d"


def ab_tests_enabled(team: Team) -> bool:
    organization_id = str(team.organization_id)
    return feature_enabled_or_false(
        AB_TESTS_FLAG,
        str(team.uuid),
        groups={"organization": organization_id, "project": str(team.id)},
        group_properties={"organization": {"id": organization_id}, "project": {"id": str(team.id)}},
        send_feature_flag_events=False,
    )


def refuse_empty_conversion_goal(config: dict[str, Any]) -> None:
    goal = config.get("goal") or {}
    if config.get("metric") == "conversion" and not (goal.get("events") or goal.get("filters")):
        raise serializers.ValidationError({"goal": "A conversion metric needs a goal with an event or a property."})


class _ArmSerializer(serializers.Serializer):
    key = serializers.RegexField(r"^[a-z0-9_-]{1,64}$", help_text="Lowercase letters, digits, - and _.")
    weight = serializers.IntegerField(min_value=1, max_value=99, help_text="Share of new people, in percent.")
    holdout = serializers.BooleanField(required=False, help_text="Only on the challenger: an arm that sends nothing.")


class ABTestConfigSerializer(serializers.Serializer):
    arms = _ArmSerializer(many=True)
    metric = serializers.ChoiceField(choices=HogFlowABTestMetric.choices)
    goal = serializers.DictField(required=False, allow_null=True)

    def validate_arms(self, arms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(arms) != AB_TEST_ARM_COUNT:
            raise serializers.ValidationError("An A/B test has exactly two arms: control and one challenger.")
        if arms[0]["key"] != AB_TEST_CONTROL_KEY or arms[1]["key"] == AB_TEST_CONTROL_KEY:
            raise serializers.ValidationError("The first arm is 'control', and the second needs another key.")
        if sum(arm["weight"] for arm in arms) != 100:
            raise serializers.ValidationError("Arm weights must add up to 100.")
        if arms[0].get("holdout"):
            raise serializers.ValidationError("Only the challenger can be a holdout.")
        return arms


class _PublishedABTestConfigSerializer(serializers.Serializer):
    experiment_id = serializers.IntegerField(min_value=1, help_text="The experiment that holds the published test.")


def validate_ab_test_step(data: dict[str, Any], *, unchanged: bool, enabled: Callable[[], bool]) -> None:
    """Check an ab_test step's config and reduce it to the validated fields, in place.

    A draft step holds its own split, metric and goal. Publishing moves them to an experiment and leaves its id."""
    if not unchanged and not enabled():
        raise serializers.ValidationError({"type": "A/B test steps aren't available for this project."})
    if isinstance(data.get("config"), dict) and "experiment_id" in data["config"]:
        published = _PublishedABTestConfigSerializer(data=data["config"])
        if not published.is_valid():
            raise serializers.ValidationError({"config": published.errors})
        # Only publishing sets the id, so a client can resend it but never point a step at an experiment.
        if not unchanged:
            raise serializers.ValidationError(
                {"config": {"experiment_id": "The experiment is set when the workflow is published."}}
            )
        data["config"] = {"experiment_id": published.validated_data["experiment_id"]}
        return
    config = ABTestConfigSerializer(data=data.get("config"))
    if not config.is_valid():
        raise serializers.ValidationError({"config": config.errors})
    data["config"] = config.validated_data


def ab_test_trigger_has_person(trigger: dict[str, Any]) -> bool:
    """Whether every run of this trigger has a person, which a sticky arm is keyed on."""
    if trigger.get("type") == "batch":
        return (trigger.get("filters") or {}).get("audience_type") in (None, "persons")
    return trigger.get("type") in ("event", "cohort")


def validate_ab_test_flow(actions: list[dict[str, Any]], edges: list[dict[str, Any]], trigger: dict[str, Any]) -> None:
    """Refuse a workflow whose ab_test steps can't split people: a missing arm edge, or runs with no person."""
    steps = [action for action in actions if action.get("type") == AB_TEST_ACTION_TYPE]
    if not steps:
        return
    step_ids = {action.get("id") for action in actions}
    branches = [edge for edge in edges if edge.get("type") == "branch"]
    wired = Counter((edge.get("from"), edge.get("index")) for edge in branches)
    dangling = {(edge.get("from"), edge.get("index")) for edge in branches if edge.get("to") not in step_ids}
    for step in steps:
        arms = [(step.get("id"), index) for index in range(AB_TEST_ARM_COUNT)]
        missing = [str(arm[1]) for arm in arms if wired[arm] != 1 or arm in dangling]
        # The handler routes only arms 0 and 1, so a third branch edge would never run.
        missing += [
            str(index) for step_id, index in wired if step_id == step.get("id") and (step_id, index) not in arms
        ]
        if missing:
            raise serializers.ValidationError(
                {
                    "edges": f"A/B test '{step.get('id')}' needs one 'branch' edge per arm, to a step: fix index {', '.join(missing)}."
                }
            )
    if not ab_test_trigger_has_person(trigger):
        raise serializers.ValidationError(
            {
                "actions": "An A/B test step needs a trigger whose runs always have a person: "
                "an event, a cohort, or a batch of persons."
            }
        )


def refuse_ab_test_go_live(actions: list[dict[str, Any]]) -> None:
    # Remove once the worker runs ab_test steps: an older worker fails every run that reaches one.
    if any(action.get("type") == AB_TEST_ACTION_TYPE for action in actions):
        raise serializers.ValidationError({"actions": "Workflows with an A/B test step can't go live yet."})
