import re
import json
import math
import uuid
import hashlib
from collections import Counter
from collections.abc import Callable
from typing import Any, Final

from django.utils import timezone

from rest_framework import serializers

from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.ph_client import feature_enabled_or_false

from products.workflows.backend.facade.contracts import BroadcastPilotEstimate, WorkflowStale
from products.workflows.backend.facade.enums import HogFlowABTestMetric, HogFlowABTestMode
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.services.timing_reschedule import parse_delay_duration_seconds
from products.workflows.backend.services.workflow_classification import SANDBOX_EMAIL_ACTION_TYPE
from products.workflows.backend.utils.durations import duration_minutes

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
    mode = serializers.ChoiceField(
        choices=HogFlowABTestMode.choices,
        required=False,
        help_text="Broadcasts only. split sends each arm to half the audience. pilot sends each to 10% and the winner to the rest.",
    )
    deadline_hours = serializers.IntegerField(
        min_value=1,
        max_value=168,
        required=False,
        help_text="Broadcasts only. Hours from the pilot's end to judging it. Defaults to 4 for clicks and 24 for a goal.",
    )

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


class _TestedArmSerializer(serializers.Serializer):
    weight = serializers.IntegerField(min_value=1, max_value=99, help_text="Share of new people when published.")
    holdout = serializers.BooleanField(required=False, help_text="Only on the challenger: an arm that sends nothing.")


class _PublishedABTestConfigSerializer(serializers.Serializer):
    experiment_id = serializers.IntegerField(min_value=1, help_text="The experiment that holds the published test.")
    holdout = serializers.BooleanField(required=False, help_text="Set by publishing when the challenger sends nothing.")
    arms = _TestedArmSerializer(
        many=True, required=False, help_text="The split as published. A ship changes the experiment, not this."
    )
    metrics_hash = serializers.CharField(
        required=False, help_text="Set by publishing: a hash of the metrics the experiment launched with."
    )


def _is_clicks_metric(metric: dict[str, Any]) -> bool:
    series = (metric.get("series") or [{}])[0]
    # The clicks metric filters its event to the workflow alone, so a click with any other filter is a goal.
    return series.get("event") == _CLICK_EVENT and all(
        prop.get("key") == "$workflow_id" for prop in series.get("properties") or []
    )


def _draft_from_experiment(
    team_id: int | None,
    experiment_id: int,
    tested_arms: list[dict[str, Any]] | None,
    check_access: Callable[[int, int | None], None],
) -> dict[str, Any]:
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415

    definition = (
        experiments_api.get_experiment_definition(team_id=team_id, experiment_id=experiment_id)
        if team_id is not None
        else None
    )
    if definition is None:
        # Access is asked first, so a caller without it can't tell a missing experiment from a hidden one.
        check_access(experiment_id, None)
        raise serializers.ValidationError({"config": {"experiment_id": "This project has no such experiment."}})
    check_access(experiment_id, definition.created_by_id)
    if set(definition.variant_rollouts) != {AB_TEST_CONTROL_KEY, "test"}:
        raise serializers.ValidationError(
            {
                "config": {
                    "experiment_id": "An A/B test step needs an experiment with exactly the variants control and test."
                }
            }
        )
    # A ship moves the flag to 100/0, which no draft takes, so a copy starts from the split as tested.
    tested = tested_arms if tested_arms and len(tested_arms) == 2 else None
    arms = [
        {"key": key, **(tested[index] if tested else {"weight": definition.variant_rollouts[key]})}
        for index, key in enumerate((AB_TEST_CONTROL_KEY, "test"))
    ]
    metric = definition.primary_metric or {}
    series = (metric.get("series") or [{}])[0]
    properties = series.get("properties") or []
    if _is_clicks_metric(metric):
        return {"arms": arms, "metric": HogFlowABTestMetric.CLICKS}
    # The experiment keeps only the judging window, which covers the goal window and the arm waits.
    seconds = (metric.get("conversion_window") or 7) * _WINDOW_UNIT_SECONDS.get(
        metric.get("conversion_window_unit") or "day", 86400
    )
    goal: dict[str, Any] = {"window": f"{min(_MAX_GOAL_DAYS, max(1, math.ceil(seconds / 86400)))}d"}
    if metric.get("metric_type") == "funnel" and series.get("kind") == "ActionsNode" and series.get("id"):
        goal["events"] = [{"filters": {"actions": [{"id": series["id"], "type": "actions", "properties": properties}]}}]
    elif metric.get("metric_type") == "funnel" and series.get("kind") == "EventsNode" and series.get("event"):
        event = {"id": series["event"], "name": series["event"], "type": "events", "properties": properties}
        goal["events"] = [{"filters": {"events": [event]}}]
    elif metric.get("metric_type") == "funnel" and series.get("kind") == "EventsNode" and properties:
        goal["filters"] = properties
    else:
        raise serializers.ValidationError(
            {
                "config": {
                    "experiment_id": "This experiment's primary metric isn't one event, action or set of properties, "
                    "so an A/B test step can't take it."
                }
            }
        )
    return {"arms": arms, "metric": HogFlowABTestMetric.CONVERSION, "goal": goal}


def validate_ab_test_step(
    data: dict[str, Any],
    *,
    unchanged: bool,
    published: bool,
    enabled: Callable[[], bool],
    team_id: int | None = None,
    check_copy_access: Callable[[int, int | None], None] = lambda _experiment_id, _created_by_id: None,
) -> None:
    """Check an ab_test step's config and reduce it to the validated fields, in place.

    A draft step holds its own split, metric and goal. Publishing moves them to an experiment and leaves its id."""
    if not unchanged and not enabled():
        raise serializers.ValidationError({"type": "A/B test steps aren't available for this project."})
    if isinstance(data.get("config"), dict) and "experiment_id" in data["config"]:
        published_config = _PublishedABTestConfigSerializer(data=data["config"])
        if not published_config.is_valid():
            raise serializers.ValidationError({"config": published_config.errors})
        # Only publishing sets the id. Any other id, as in a copied workflow, becomes a draft of that experiment's test.
        if unchanged:
            data["config"] = dict(published_config.validated_data)
            return
        if not published:
            data["config"] = _draft_from_experiment(
                team_id,
                published_config.validated_data["experiment_id"],
                published_config.validated_data.get("arms"),
                check_copy_access,
            )
    if published:
        raise serializers.ValidationError(
            {"config": "This test is running. Change its split, metric and goal in its experiment."}
        )
    config = ABTestConfigSerializer(data=data.get("config"))
    if not config.is_valid():
        raise serializers.ValidationError({"config": config.errors})
    data["config"] = config.validated_data


def ab_test_trigger_has_person(trigger: dict[str, Any]) -> bool:
    """Whether every run of this trigger has a person, which a sticky arm is keyed on."""
    if trigger.get("type") == "batch":
        return (trigger.get("filters") or {}).get("audience_type") in (None, "persons")
    return trigger.get("type") in ("event", "cohort")


_MAX_AB_TEST_STEPS: Final = 5


def validate_ab_test_flow(
    actions: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    trigger: dict[str, Any],
) -> None:
    """Refuse a workflow whose ab_test steps can't split people: a missing arm edge, or runs with no person."""
    steps = [action for action in actions if action.get("type") == AB_TEST_ACTION_TYPE]
    if not steps:
        return
    # Each step launches an experiment and a live flag in the publish, so a workflow takes only a few.
    if len(steps) > _MAX_AB_TEST_STEPS:
        raise serializers.ValidationError(
            {"actions": f"A workflow can have at most {_MAX_AB_TEST_STEPS} A/B test steps."}
        )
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


AB_TEST_ASSIGNED_EVENT: Final = "$workflows_ab_test_assigned"
_CLICK_EVENT: Final = "$workflows_email_link_clicked"
_CLICK_WINDOW_SECONDS: Final = 86400
_WINDOW_UNIT_SECONDS: Final = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2592000}
_MAX_GOAL_DAYS: Final = 365
# Unsubscribes are no guardrail: no event records them.
_GUARDRAIL_EVENTS: Final = (
    ("$workflows_email_bounced", "Bounces"),
    ("$workflows_email_blocked", "Spam complaints"),
)
# A time window waits at most from its close to its next open day, a week at the outside, plus a clock change.
_TIME_WINDOW_MAX_SECONDS: Final = 7 * 86400 + 3600
_DATE_WAIT_DEFAULT: Final = "30d"
_SENDS: Final = re.compile(r"^function|^email_sandbox$")


def _step_wait_seconds(action: dict[str, Any]) -> float:
    config = action.get("config") or {}
    if action.get("type") == "delay":
        if config.get("delay_until"):
            return parse_delay_duration_seconds(config.get("max_delay_duration"), "max_delay_duration") or (
                parse_delay_duration_seconds(_DATE_WAIT_DEFAULT) or 0
            )
        return parse_delay_duration_seconds(config.get("delay_duration")) or 0
    if action.get("type") == "wait_until_condition":
        return parse_delay_duration_seconds(config.get("max_wait_duration"), "max_wait_duration") or 0
    if action.get("type") == "wait_until_time_window":
        return _TIME_WINDOW_MAX_SECONDS
    return 0


def ab_test_judging_days(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any]) -> int:
    """Days after entry that each person is judged: the longer arm's waits plus the goal window, as the editor shows."""
    by_id = {action.get("id"): action for action in actions}
    next_ids: dict[Any, list] = {}
    for edge in edges:
        next_ids.setdefault(edge.get("from"), []).append(edge.get("to"))
    longest: dict[Any, float] = {}

    on_stack = {step.get("id")}

    def wait_from(start: Any) -> float:
        # A loop rather than recursion, so an arm of any length can't hit the recursion limit. Each step is
        # walked once, and a step still on the stack counts as no wait, which breaks a loop.
        stack = [start]
        while stack:
            action_id = stack[-1]
            if action_id in longest or action_id not in by_id:
                stack.pop()
                continue
            if action_id not in on_stack:
                on_stack.add(action_id)
                stack.extend(to for to in next_ids.get(action_id, []) if to not in longest and to not in on_stack)
                continue
            stack.pop()
            on_stack.discard(action_id)
            waits = [longest.get(to, 0) for to in next_ids.get(action_id, [])]
            longest[action_id] = _step_wait_seconds(by_id[action_id]) + max(waits, default=0)
        return longest.get(start, 0)

    arms = [
        wait_from(edge.get("to"))
        for edge in edges
        if edge.get("from") == step.get("id") and edge.get("type") == "branch"
    ]
    config = step.get("config") or {}
    goal_window = (
        _CLICK_WINDOW_SECONDS
        if config.get("metric") == "clicks"
        else (duration_minutes((config.get("goal") or {}).get("window") or AB_TEST_DEFAULT_GOAL_WINDOW) or 0) * 60
    )
    return max(1, math.ceil((max(arms, default=0) + goal_window) / 86400))


def _workflow_events(event: str, workflow_id: str) -> dict[str, Any]:
    return {
        "kind": "EventsNode",
        "event": event,
        "properties": [{"key": "$workflow_id", "value": workflow_id, "operator": "exact", "type": "event"}],
    }


def _goal_series(goal: dict[str, Any]) -> dict[str, Any]:
    targets = [
        (kind, target, (event_config.get("filters") or {}).get("properties") or [])
        for event_config in goal.get("events") or []
        for kind in ("events", "actions")
        for target in ((event_config.get("filters") or {}).get(kind) or [])
    ]
    # A compiled person-updates entry keeps only its properties, which match any event by such a person.
    targets += [
        ("events", {"id": None}, filters["properties"])
        for filters in ((event_config.get("filters") or {}) for event_config in goal.get("events") or [])
        if filters.get("properties") and not (filters.get("events") or filters.get("actions"))
    ]
    if len(targets) > 1:
        raise serializers.ValidationError(
            {"actions": "An A/B test goal can have one event or action to go live. Keep one in the test's goal."}
        )
    properties = list(goal.get("filters") or [])
    if not targets:
        return {"kind": "EventsNode", "event": None, "properties": properties}
    # A workflow converts on the properties or the event, but an experiment series needs both to match.
    if properties:
        raise serializers.ValidationError(
            {"actions": "An A/B test goal can go live with an event or person properties, not both. Keep one."}
        )
    kind, target, entry_properties = targets[0]
    properties = [*entry_properties, *(target.get("properties") or [])]
    if kind == "actions":
        return {"kind": "ActionsNode", "id": target.get("id"), "properties": properties}
    return {"kind": "EventsNode", "event": target.get("id"), "properties": properties}


def _funnel(name: str, series: dict[str, Any], days: int, **extra: Any) -> dict[str, Any]:
    return {
        **extra,
        "kind": "ExperimentMetric",
        "metric_type": "funnel",
        "uuid": str(uuid.uuid4()),
        "name": name,
        "series": [series],
        "conversion_window": days,
        "conversion_window_unit": "day",
    }


def _judged(value: Any) -> Any:
    # Experiments generates the ids and keys, and refreshes the names each time it reads the metrics.
    if isinstance(value, dict):
        return {key: _judged(item) for key, item in value.items() if key not in ("uuid", "fingerprint", "name")}
    if isinstance(value, list):
        return [_judged(item) for item in value]
    return value


def ab_test_metrics_hash(metrics: list[dict[str, Any]], metrics_secondary: list[dict[str, Any]]) -> str:
    """A hash of the metrics an A/B test is judged on, without the ids, keys and names Experiments sets."""
    return hashlib.sha256(
        json.dumps(_judged([metrics, metrics_secondary]), sort_keys=True, default=str).encode()
    ).hexdigest()


def published_ab_test_configs(actions: list) -> dict[str, dict]:
    return {
        action["id"]: action["config"]
        for action in actions or []
        if action.get("type") == AB_TEST_ACTION_TYPE and "experiment_id" in (action.get("config") or {})
    }


def _arm_actions(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any], index: int) -> list:
    by_id = {action.get("id"): action for action in actions}
    edges_from: dict[Any, list[dict[str, Any]]] = {}
    for edge in edges:
        edges_from.setdefault(edge.get("from"), []).append(edge)
    queue = [
        edge.get("to")
        for edge in edges_from.get(step.get("id"), [])
        if edge.get("type") == "branch" and edge.get("index") == index
    ]
    seen = {step.get("id")}
    while queue:
        action_id = queue.pop()
        if action_id in seen or action_id not in by_id:
            continue
        seen.add(action_id)
        queue += [edge.get("to") for edge in edges_from.get(action_id, [])]
    return [by_id[action_id] for action_id in seen if action_id != step.get("id") and action_id in by_id]


_ENGAGEMENT_EVENTS_OFF: Final = (
    "An A/B test is judged on engagement events. "
    "Turn on 'Capture email engagement events' in the workflow settings to start it."
)


def _tracks_clicks(email: dict[str, Any]) -> bool:
    # Keep in sync with isClickTrackingEnabled in nodejs/src/cdp/services/hogflows/hogflow-sensitivity.ts.
    config = email.get("config") or {}
    if config.get("tracking_enabled") is False:
        return False
    if isinstance(config.get("click_tracking_enabled"), bool):
        return config["click_tracking_enabled"]
    return config.get("sensitive") is not True


def _refuse_holdout_sends(arm_actions: list[dict[str, Any]], step: dict[str, Any]) -> None:
    if any(_SENDS.match(action.get("type") or "") for action in arm_actions):
        raise serializers.ValidationError(
            {
                "actions": f"The holdout arm of '{step.get('name') or step['id']}' sends messages. A holdout sends nothing, so remove them."
            }
        )


def _refuse_untracked_clicks(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any]) -> None:
    emails = [
        action
        for index in (0, 1)
        for action in _arm_actions(actions, edges, step, index)
        if action.get("type") in ("function_email", SANDBOX_EMAIL_ACTION_TYPE)
    ]
    if not emails:
        raise serializers.ValidationError(
            {"actions": f"'{step.get('name') or step['id']}' measures link clicks, so one of its arms needs an email."}
        )
    # The PostHog test sender adds no click tracking.
    if any(action.get("type") == SANDBOX_EMAIL_ACTION_TYPE or not _tracks_clicks(action) for action in emails):
        raise serializers.ValidationError(
            {
                "actions": f"An email in an arm of '{step.get('name') or step['id']}' has click tracking off. Turn it on to start the test."
            }
        )


def _refuse_go_live(actions: list[dict[str, Any]], edges: list[dict[str, Any]], step: dict[str, Any]) -> None:
    config = step["config"]
    for index, arm in enumerate(config["arms"]):
        if arm.get("holdout"):
            _refuse_holdout_sends(_arm_actions(actions, edges, step, index), step)
    if config["metric"] == "clicks":
        _refuse_untracked_clicks(actions, edges, step)


def broadcast_deadline_hours(config: dict[str, Any]) -> int:
    return config.get("deadline_hours") or (4 if config.get("metric") == HogFlowABTestMetric.CLICKS else 24)


def broadcast_pilot_estimate(team: Team, user: User, config: dict[str, Any], audience_filters: dict) -> int:
    """The outcomes one 10% pilot arm can expect by its deadline, from the project's recent broadcasts."""
    from products.workflows.backend.services.ab_test_pilot_gate import pilot_expected_outcomes  # noqa: PLC0415

    clicks = config.get("metric") == HogFlowABTestMetric.CLICKS
    return pilot_expected_outcomes(
        team,
        audience_filters=audience_filters,
        # Any broadcast's clicks count, since a new broadcast has no click history of its own.
        series={"kind": "EventsNode", "event": _CLICK_EVENT} if clicks else _goal_series(config.get("goal") or {}),
        per_send=clicks,
        deadline_hours=broadcast_deadline_hours(config),
        user=user,
    )


def estimate_broadcast_pilot(
    *, team_id: int, user_id: int, actions: list[dict[str, Any]], audience_filters: dict[str, Any]
) -> BroadcastPilotEstimate | None:
    """The pilot gate's estimate for a broadcast's saved test, or None for a broadcast without one."""
    step = next((action for action in actions or [] if action.get("type") == AB_TEST_ACTION_TYPE), None)
    if step is None:
        return None
    from products.workflows.backend.services.ab_test_pilot_gate import PILOT_MIN_OUTCOMES_PER_ARM  # noqa: PLC0415

    config = step.get("config") or {}
    goal = config.get("goal") or {}
    if config.get("metric") != HogFlowABTestMetric.CLICKS:
        series = _goal_series(goal)
        # A goal without a target would count every event after the send as a conversion.
        if series["kind"] == "EventsNode" and series["event"] is None and not series["properties"]:
            raise serializers.ValidationError({"actions": "Add a goal to the A/B test, or judge it on link clicks."})
    team = Team.objects.get(id=team_id)
    return BroadcastPilotEstimate(
        expected_outcomes_per_arm=broadcast_pilot_estimate(
            team, User.objects.get(id=user_id), config, audience_filters
        ),
        required_outcomes_per_arm=PILOT_MIN_OUTCOMES_PER_ARM,
        deadline_hours=broadcast_deadline_hours(config),
    )


def start_broadcast_ab_test(
    *,
    team_id: int,
    user_id: int,
    workflow_id: str,
    workflow_name: str,
    actions: list,
    edges: list,
    batch_job_id: str,
    audience_filters: dict,
    experiment_refusal: str | None = None,
) -> dict[str, Any] | None:
    """Create the experiment of one A/B broadcast send, and return what its run carries, or None without a test."""
    step = next((action for action in actions or [] if action.get("type") == AB_TEST_ACTION_TYPE), None)
    if step is None:
        return None
    if experiment_refusal:
        raise serializers.ValidationError({"actions": experiment_refusal})
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415
    from products.experiments.backend.facade.contracts import CreateExperimentInput  # noqa: PLC0415

    team = Team.objects.get(id=team_id)
    if not ab_tests_enabled(team):
        raise serializers.ValidationError({"actions": "A/B test steps aren't available for this project."})
    if not TeamWorkflowsConfig.objects.filter(team_id=team_id, capture_workflows_engagement_events=True).exists():
        raise serializers.ValidationError({"actions": _ENGAGEMENT_EVENTS_OFF})
    _refuse_go_live(actions, edges, step)
    config = step.get("config") or {}
    if [arm.get("weight") for arm in config["arms"]] != [50, 50]:
        raise serializers.ValidationError(
            {
                "actions": "A broadcast A/B test sends each arm to the same share of people, so give both arms a weight of 50."
            }
        )
    clicks = config.get("metric") == HogFlowABTestMetric.CLICKS
    deadline_hours = broadcast_deadline_hours(config)
    # The goal window counts conversions, and stays whole even when the deadline judges the test sooner.
    days = ab_test_judging_days(actions, edges, step)
    user = User.objects.get(id=user_id)
    series = _workflow_events(_CLICK_EVENT, workflow_id) if clicks else _goal_series(config.get("goal") or {})
    if config.get("mode") == "pilot":
        # The gate queries HogQL, which Django startup must not import.
        from products.workflows.backend.services.ab_test_pilot_gate import PILOT_MIN_OUTCOMES_PER_ARM  # noqa: PLC0415

        expected = broadcast_pilot_estimate(team, user, config, audience_filters)
        if expected < PILOT_MIN_OUTCOMES_PER_ARM:
            outcomes = "link clicks" if clicks else "conversions"
            raise serializers.ValidationError(
                {
                    "mode": f"A pilot needs about {PILOT_MIN_OUTCOMES_PER_ARM} {outcomes} per 10% arm by its deadline, "
                    f"and this send can expect about {expected}. Send it as a split test, or give it a later deadline."
                }
            )
    send_events = [
        {"key": "$workflow_id", "value": workflow_id, "operator": "exact", "type": "event"},
        {"key": "$workflow_batch_run_id", "value": batch_job_id, "operator": "exact", "type": "event"},
    ]
    experiment = experiments_api.create_experiment(
        team=team,
        user=user,
        input_dto=CreateExperimentInput(
            name=f"{workflow_name}: send {batch_job_id}"[:400],
            feature_flag_key=f"broadcast-ab-{batch_job_id}",
            # The judge reads a chance to win, which only Bayesian results carry.
            stats_config={"method": "bayesian"},
            # The send stores each person's arm, so the flag only names the variants and serves nobody.
            feature_flag_config={
                "filters": {
                    "groups": [{"properties": [], "rollout_percentage": 0}],
                    "multivariate": {
                        "variants": [
                            {"key": "control", "rollout_percentage": 50},
                            {"key": "test", "rollout_percentage": 50},
                        ]
                    },
                }
            },
            metrics=[_funnel("Link clicks" if clicks else "Goal", series, days)],
            metrics_secondary=[
                _funnel(name, _workflow_events(event, workflow_id), days, goal="decrease")
                for event, name in _GUARDRAIL_EVENTS
            ],
            exposure_criteria={
                "exposure_config": {
                    "kind": "ExperimentEventExposureConfig",
                    "event": AB_TEST_ASSIGNED_EVENT,
                    "properties": send_events,
                }
            },
            only_count_matured_users=False,
            allow_unknown_events=True,
            start_date=timezone.now(),
        ),
    )
    return {
        "mode": config.get("mode") or "split",
        "flag_key": f"broadcast-ab-{batch_job_id}",
        "experiment_id": experiment.id,
        "metric": config.get("metric"),
        "deadline_hours": deadline_hours,
    }


def end_unsent_broadcast_ab_test(*, team_id: int, user_id: int, experiment_id: int) -> None:
    """End the experiment of a send that never reached the queue, so a retry leaves no running test behind."""
    from products.experiments.backend.facade.lifecycle import end_experiment  # noqa: PLC0415

    end_experiment(
        team=Team.objects.get(id=team_id),
        user=User.objects.get(id=user_id),
        experiment_id=experiment_id,
        conclusion=None,
        conclusion_comment="The broadcast's send never reached the queue.",
        open_cleanup_pr=False,
        repository=None,
        set_repository_as_team_default=False,
        request_context={"request": None},
    )


def launch_ab_tests(
    *,
    team_id: int,
    user_id: int | None,
    workflow_id: str,
    workflow_name: str,
    actions: list,
    edges: list,
    published: dict[str, dict] | None = None,
) -> list:
    """Create and launch an experiment for each draft ab_test step, and leave the step only its id.

    Runs inside the publish save, so a failure rolls back both the experiments and the publish.
    `published` holds the steps the stored workflow already launched. A request that still carries
    one of them as a draft was validated before that launch, so it is refused rather than launched twice."""
    for action in actions:
        if (
            action.get("type") == AB_TEST_ACTION_TYPE
            and action.get("id") in (published or {})
            and "experiment_id" not in (action.get("config") or {})
        ):
            raise WorkflowStale()
    # The worker routes a holdout like any challenger, so a step added to its arm after publishing would send.
    for step in actions:
        if step.get("type") == AB_TEST_ACTION_TYPE and (step.get("config") or {}).get("holdout"):
            _refuse_holdout_sends(_arm_actions(actions, edges, step, 1), step)
    # Imported here because the experiments facade reaches back into workflows while it loads.
    from products.experiments.backend.facade import api as experiments_api  # noqa: PLC0415

    # A running clicks test is judged on clicks too, so its emails keep their tracking on every save.
    for step in actions:
        experiment_id = (
            (step.get("config") or {}).get("experiment_id") if step.get("type") == AB_TEST_ACTION_TYPE else None
        )
        definition = (
            experiments_api.get_experiment_definition(team_id=team_id, experiment_id=experiment_id)
            if experiment_id is not None
            else None
        )
        if definition is not None and _is_clicks_metric(definition.primary_metric or {}):
            _refuse_untracked_clicks(actions, edges, step)
    drafts = [
        action
        for action in actions
        if action.get("type") == AB_TEST_ACTION_TYPE and "experiment_id" not in (action.get("config") or {})
    ]
    if not drafts:
        return actions
    trigger = next(((action.get("config") or {}) for action in actions if action.get("type") == "trigger"), {})
    validate_ab_test_flow(actions, edges, trigger)
    if user_id is None:
        raise serializers.ValidationError({"actions": "Publish this workflow as a user to start its A/B test."})
    if not TeamWorkflowsConfig.objects.filter(team_id=team_id, capture_workflows_engagement_events=True).exists():
        raise serializers.ValidationError({"actions": _ENGAGEMENT_EVENTS_OFF})
    for step in drafts:
        _refuse_go_live(actions, edges, step)
    from products.experiments.backend.facade.contracts import CreateExperimentInput  # noqa: PLC0415
    from products.experiments.backend.facade.experiments import get_experiment  # noqa: PLC0415

    team = Team.objects.get(id=team_id)
    # A step saved while the flag was on still launches nothing once it's off.
    if not ab_tests_enabled(team):
        raise serializers.ValidationError({"actions": "A/B test steps aren't available for this project."})
    user = User.objects.get(id=user_id)
    for step in drafts:
        config = step["config"]
        days = ab_test_judging_days(actions, edges, step)
        primary = (
            _funnel("Link clicks", _workflow_events(_CLICK_EVENT, workflow_id), days)
            if config["metric"] == "clicks"
            else _funnel("Goal", _goal_series(config.get("goal") or {}), days)
        )
        control, challenger = config["arms"]
        experiment = experiments_api.create_experiment(
            team=team,
            user=user,
            input_dto=CreateExperimentInput(
                name=f"{workflow_name}: {step.get('name') or step['id']}"[:400],
                # The whole id, since ids made within a minute share their first characters, and a hash of the
                # step id, since cleaning can turn two step ids into one.
                feature_flag_key=re.sub(r"[^a-zA-Z0-9_-]", "-", f"workflow-ab-{workflow_id}-{step['id']}")[:390]
                + f"-{hashlib.sha256(str(step['id']).encode()).hexdigest()[:8]}",
                feature_flag_config={
                    "filters": {
                        "multivariate": {
                            "variants": [
                                {"key": "control", "rollout_percentage": control["weight"]},
                                {"key": "test", "rollout_percentage": challenger["weight"]},
                            ]
                        }
                    },
                    "ensure_experience_continuity": True,
                },
                metrics=[primary],
                metrics_secondary=[
                    _funnel(name, _workflow_events(event, workflow_id), days, goal="decrease")
                    for event, name in _GUARDRAIL_EVENTS
                ],
                exposure_criteria={
                    "exposure_config": {
                        "kind": "ExperimentEventExposureConfig",
                        "event": AB_TEST_ASSIGNED_EVENT,
                        "properties": [
                            {"key": "$workflow_id", "value": workflow_id, "operator": "exact", "type": "event"},
                            {"key": "$workflow_action_id", "value": step["id"], "operator": "exact", "type": "event"},
                        ],
                    }
                },
                only_count_matured_users=True,
                # The worker captures these events once runs reach the step, so a new project has none yet.
                allow_unknown_events=True,
                start_date=timezone.now(),
            ),
        )
        # The auto-ship refuses a test whose metrics someone edited, so it keeps what Experiments stored.
        stored = get_experiment(team=team, experiment_id=experiment.id)
        assert stored is not None
        step["config"] = {
            "experiment_id": experiment.id,
            **({"holdout": True} if challenger.get("holdout") else {}),
            "arms": [{name: value for name, value in arm.items() if name != "key"} for arm in config["arms"]],
            "metrics_hash": ab_test_metrics_hash(stored.metrics or [], stored.metrics_secondary or []),
        }
    return actions
