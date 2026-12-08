import sys
import tracemalloc
from copy import deepcopy
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase

import responses
from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.constants import AvailableFeature
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team import Team
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.facade.testing import create_access_control
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.experiments.backend.models.experiment import Experiment
from products.workflows.backend.facade.ab_tests import AB_TESTS_FLAG
from products.workflows.backend.facade.contracts import WorkflowStale
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.presentation.views.hog_flow import set_workflow_enabled
from products.workflows.backend.services.ab_tests import (
    _arm_actions,
    _goal_series,
    ab_test_judging_days,
    ab_test_metrics_hash,
    launch_ab_tests,
)
from products.workflows.backend.services.hog_flow_writes import update_workflow
from products.workflows.backend.tests.api.test_hog_flow import _email_function_template, _valid_email_inputs
from products.workflows.backend.tests.fakes.fake_capture import properties_of, recorded_analytics_events

STEP_ID = "ab_1"
SIGNED_UP = {"id": "signed_up", "name": "signed_up", "type": "events"}
ALL_EVENTS_PAID = {
    "id": None,
    "type": "events",
    "properties": [{"key": "plan", "value": "paid", "operator": "exact", "type": "event"}],
}
PAID_PERSON = {"key": "plan", "value": "paid", "operator": "exact", "type": "person"}


def _flag(enabled: bool):
    return patch(
        "posthoganalytics.feature_enabled",
        side_effect=lambda key, *_args, **_kwargs: enabled and key == AB_TESTS_FLAG,
    )


def _graph(trigger_type: str = "event") -> dict[str, Any]:
    trigger: dict[str, Any] = {"type": trigger_type}
    if trigger_type == "event":
        trigger["filters"] = {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]}
    return {
        "actions": [
            {"id": "trigger_node", "name": "trigger", "type": "trigger", "config": trigger},
            {
                "id": STEP_ID,
                "name": "Subject test",
                "type": "ab_test",
                "config": {
                    "arms": [{"key": "control", "weight": 50}, {"key": "shorter", "weight": 50}],
                    "metric": "clicks",
                },
            },
            {"id": "exit_a", "name": "Exit A", "type": "exit", "config": {}},
            {"id": "exit_b", "name": "Exit B", "type": "exit", "config": {}},
            # A clicks test needs an email to judge.
            {
                "id": "email_a",
                "name": "Email A",
                "type": "function_email",
                "config": {"template_id": "template-email", "inputs": _valid_email_inputs()},
            },
        ],
        "edges": [
            {"from": "trigger_node", "to": STEP_ID, "type": "continue"},
            {"from": STEP_ID, "to": "email_a", "type": "branch", "index": 0},
            {"from": "email_a", "to": "exit_a", "type": "continue"},
            {"from": STEP_ID, "to": "exit_b", "type": "branch", "index": 1},
        ],
    }


def _chained_tests(count: int) -> dict[str, Any]:
    graph = _graph()
    ids = [STEP_ID, *(f"ab_chained_{n}" for n in range(1, count))]
    graph["actions"] += [{**deepcopy(graph["actions"][1]), "id": step_id} for step_id in ids[1:]]
    graph["edges"] = [graph["edges"][0]] + [
        edge
        for step_id, next_id in zip(ids, [*ids[1:], "exit_a"])
        for edge in (
            {"from": step_id, "to": next_id, "type": "branch", "index": 0},
            {"from": step_id, "to": "exit_b", "type": "branch", "index": 1},
        )
    ]
    return graph


def _with(change) -> dict[str, Any]:
    graph = _graph()
    change(graph, graph["actions"][1]["config"])
    return graph


_CLICK_GOAL = {
    "events": [
        {
            "filters": {
                "events": [
                    {
                        "id": "$workflows_email_link_clicked",
                        "name": "$workflows_email_link_clicked",
                        "type": "events",
                        "properties": [{"key": "url", "value": "https://example.com/pricing", "operator": "exact"}],
                    }
                ]
            }
        }
    ],
    "window": "3d",
}
_GOAL = {
    "events": [{"filters": {"events": [{"id": "signed_up", "name": "signed_up", "type": "events"}]}}],
    "window": "3d",
}


class TestABTestSteps(APIBaseTest):
    def setUp(self):
        super().setUp()
        sync_template_to_db(_email_function_template())

    def _create(self, graph: dict[str, Any]):
        return self.client.post(
            f"/api/projects/{self.team.id}/hog_flows",
            {"name": "A/B flow", "status": "draft", **graph},
            format="json",
            # An MCP draft gets the full checks the web builder's half-built drafts skip.
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

    @parameterized.expand(
        [
            ("valid", _graph(), None),
            ("three_arms", _with(lambda g, c: c["arms"].append({"key": "c", "weight": 10})), "exactly two arms"),
            ("weights_off_100", _with(lambda g, c: c["arms"][1].update(weight=40)), "add up to 100"),
            ("challenger_named_control", _with(lambda g, c: c["arms"][1].update(key="control")), "first arm"),
            ("holdout_control", _with(lambda g, c: c["arms"][0].update(holdout=True)), "Only the challenger"),
            ("unknown_metric", _with(lambda g, c: c.update(metric="opens")), "valid choice"),
            ("conversion_without_goal", _with(lambda g, c: c.update(metric="conversion")), "needs a goal"),
            (
                "goal_with_zero_window",
                _with(lambda g, c: c.update(metric="conversion", goal={"filters": [{"key": "plan"}], "window": "0d"})),
                "longer than zero",
            ),
            (
                "goal_not_an_object",
                _with(lambda g, c: c.update(metric="conversion", goal="invalid")),
                "Expected a dictionary",
            ),
            (
                "goal_events_a_number",
                _with(lambda g, c: c.update(metric="conversion", goal={"events": [{"filters": {"events": 1}}]})),
                "needs a list of events",
            ),
            (
                "goal_events_false",
                _with(lambda g, c: c.update(metric="conversion", goal={"events": [{"filters": {"events": False}}]})),
                "needs a list of events",
            ),
            (
                "goal_events_a_null_entry",
                _with(lambda g, c: c.update(metric="conversion", goal={"events": [{"filters": {"events": [None]}}]})),
                "needs a list of events",
            ),
            (
                "legacy_goal_with_top_level_events_not_a_list",
                _with(
                    lambda g, c: c.update(
                        metric="conversion",
                        goal={"filters": {"events": [{"id": "signed_up", "type": "events"}]}, "events": 1},
                    )
                ),
                "Expected a list",
            ),
        ]
    )
    def test_saving_refuses_a_step_that_could_not_split_people(self, _name: str, graph: dict, error: str | None):
        with _flag(True):
            response = self._create(graph)

        if error is None:
            assert response.status_code == 201, response.json()
        else:
            assert response.status_code == 400
            assert error in str(response.json())

    def test_a_clicks_test_drops_a_leftover_goal(self):
        goal = {"events": [{"filters": {"events": 1, "bytecode": ["_H", 1, 32, "client"]}}], "window": "0d"}
        with _flag(True):
            response = self._create(_with(lambda g, c: c.update(goal=goal)))

        assert response.status_code == 201, response.json()
        assert "goal" not in HogFlow.objects.get(id=response.json()["id"]).actions[1]["config"]

    def test_the_web_builder_saves_a_conversion_test_before_its_goal_is_picked(self):
        with _flag(True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                {"name": "A/B flow", "status": "draft", **_with(lambda g, c: c.update(metric="conversion"))},
                format="json",
            )

        assert response.status_code == 201, response.json()

    def test_saving_drops_client_bytecode_and_fills_the_window(self):
        goal = {
            "events": [
                {
                    "filters": {
                        "events": [{"id": "signed_up", "name": "signed_up", "type": "events"}],
                        "bytecode": ["_H", 1, 32, "client"],
                        "bytecode_sig": "v1.client",
                    }
                }
            ]
        }
        with _flag(True):
            response = self._create(_with(lambda g, c: c.update(metric="conversion", goal=goal)))

        assert response.status_code == 201, response.json()
        stored = HogFlow.objects.get(id=response.json()["id"]).actions[1]["config"]["goal"]
        assert "bytecode" not in stored["events"][0]["filters"]
        assert "bytecode_sig" not in stored["events"][0]["filters"]
        assert stored["window"] == "7d"

    @parameterized.expand([("resent_unchanged", True, 200), ("set_by_the_client", False, 400)])
    def test_only_publishing_sets_the_experiment_id(self, _name: str, stored_published: bool, expected: int):
        published = _graph()
        published["actions"][1]["config"] = {"experiment_id": 42}
        flow = HogFlow.objects.create(
            team=self.team, name="A/B flow", status="draft", **(published if stored_published else _graph())
        )

        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"name": "Renamed", **published}, format="json"
            )

        assert response.status_code == expected, response.json()
        if stored_published:
            assert HogFlow.objects.get(id=flow.id).actions[1]["config"] == {"experiment_id": 42}
        else:
            assert "no such experiment" in str(response.json())

    @parameterized.expand(
        [("unchanged", False, "draft", 200), ("changed", True, "draft", 400), ("published", False, "active", 400)]
    )
    def test_with_the_flag_off_only_a_stored_step_saves_unchanged(
        self, _name: str, change: bool, status: str, expected: int
    ):
        flow = HogFlow.objects.create(team=self.team, name="A/B flow", status="draft", **_graph())
        graph = deepcopy(_graph())
        if change:
            graph["actions"][1]["config"]["arms"][0]["weight"] = 60
            graph["actions"][1]["config"]["arms"][1]["weight"] = 40

        with _flag(False):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}",
                {"name": "Renamed", "status": status, **graph},
                format="json",
            )

        assert response.status_code == expected, response.json()
        if expected == 400:
            assert "A/B test steps aren't available" in str(response.json())
        assert not Experiment.objects.filter(team=self.team).exists()

    def _publish(self, graph: dict[str, Any]):
        with _flag(True):
            flow_id = self._create(graph).json()["id"]
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "active"}, format="json"
            )
        return flow_id, response

    def test_publishing_launches_the_experiment_and_leaves_the_step_its_id(self):
        graph = _graph()
        graph["name"] = "w" * 400
        graph["actions"][2] = {"id": "exit_a", "name": "Wait", "type": "delay", "config": {"delay_duration": "3d"}}
        graph["actions"].append({"id": "exit_c", "name": "Exit C", "type": "exit", "config": {}})
        graph["edges"].append({"from": "exit_a", "to": "exit_c", "type": "continue"})

        flow_id, response = self._publish(graph)

        assert response.status_code == 200, response.json()
        config = HogFlow.objects.get(id=flow_id).actions[1]["config"]
        experiment = Experiment.objects.get(id=config["experiment_id"], team=self.team)
        variants = experiment.feature_flag.filters["multivariate"]["variants"]
        assert config == {
            "experiment_id": experiment.id,
            "arms": [{"weight": 50}, {"weight": 50}],
            "metrics_hash": ab_test_metrics_hash(experiment.metrics or [], experiment.metrics_secondary or []),
        }
        assert (
            experiment.feature_flag.key.startswith(f"workflow-ab-{flow_id}-{STEP_ID}-") and len(experiment.name) == 400
        )
        assert experiment.start_date is not None and experiment.feature_flag.active
        assert [(v["key"], v["rollout_percentage"]) for v in variants] == [("control", 50), ("test", 50)]
        assert experiment.feature_flag.ensure_experience_continuity and experiment.only_count_matured_users
        exposure = (experiment.exposure_criteria or {})["exposure_config"]
        assert exposure["event"] == "$workflows_ab_test_assigned"
        assert {(p["key"], p["value"]) for p in exposure["properties"]} == {
            ("$workflow_id", str(flow_id)),
            ("$workflow_action_id", STEP_ID),
        }
        primary = (experiment.metrics or [{}])[0]
        # The longer arm waits 3 days, and a click counts for a day after the email.
        assert (primary["conversion_window"], primary["conversion_window_unit"]) == (4, "day")
        guardrails = [(metric["name"], metric.get("goal")) for metric in experiment.metrics_secondary or []]
        assert guardrails == [("Bounces", "decrease"), ("Spam complaints", "decrease")]

        published = HogFlow.objects.get(id=flow_id)
        published.actions[1]["config"].pop("metrics_hash")
        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
                {"actions": published.actions, "edges": published.edges},
                format="json",
            )
        assert response.status_code == 200, response.json()
        assert HogFlow.objects.get(id=flow_id).actions[1]["config"] == config

    def test_publishing_reports_the_started_test_and_the_flag(self):
        with recorded_analytics_events() as events, self.captureOnCommitCallbacks(execute=True):
            flow_id, response = self._publish(_graph())

        assert response.status_code == 200, response.json()
        experiment_id = HogFlow.objects.get(id=flow_id).actions[1]["config"]["experiment_id"]
        started = [
            {key: event.get(key) for key in ("workflow_id", "experiment_id", "metric", "holdout", "control_weight")}
            for event in properties_of(events, "workflow ab test started")
        ]
        assert started == [
            {
                "workflow_id": str(flow_id),
                "experiment_id": experiment_id,
                "metric": "clicks",
                "holdout": False,
                "control_weight": 50,
            }
        ]
        assert [event.get("ab_tests_enabled") for event in properties_of(events, "hog_flow_activated")] == [True]
        assert all("step_id" not in event for event in properties_of(events, "workflow ab test started"))

    def test_a_failed_started_capture_does_not_fail_the_publish(self):
        def capture(*_args, event: str, **_kwargs) -> None:
            if event == "workflow ab test started":
                raise RuntimeError

        with (
            patch("posthoganalytics.capture", side_effect=capture),
            self.captureOnCommitCallbacks(execute=True),
        ):
            flow_id, response = self._publish(_graph())

        assert response.status_code == 200, response.json()
        assert HogFlow.objects.get(id=flow_id).actions[1]["config"]["experiment_id"]

    @parameterized.expand(
        [
            ("an_event", {"events": [{"filters": {"events": [SIGNED_UP]}}]}, None),
            ("all_events_with_a_property", {"events": [{"filters": {"events": [ALL_EVENTS_PAID]}}]}, None),
            ("a_person_property", {"filters": [PAID_PERSON]}, None),
            ("filters_empty_list", {"events": [{"filters": []}]}, "needs a goal"),
            ("only_an_empty_selector", {"events": [{"filters": {"events": [{}]}}]}, "matches every event"),
            (
                "a_selector_with_no_type",
                {"events": [{"filters": {"events": [{"id": "signed_up"}]}}]},
                "matches every event",
            ),
            (
                "an_event_or_an_empty_selector",
                {"events": [{"filters": {"events": [SIGNED_UP, {}]}}]},
                "matches every event",
            ),
            (
                "all_events_with_an_empty_property",
                {"events": [{"filters": {"events": [{**ALL_EVENTS_PAID, "properties": [{}]}]}}]},
                "matches every event",
            ),
            (
                "person_updates",
                {"events": [{"filters": {"source": "person-updates", "events": [SIGNED_UP]}}]},
                "matches every event",
            ),
            (
                "all_events_behind_the_test_account_filter",
                {"events": [{"filters": {"events": [{"id": None, "type": "events"}], "filter_test_accounts": True}}]},
                "matches every event",
            ),
        ]
    )
    def test_publishing_refuses_a_goal_that_is_malformed_or_matches_every_event(
        self, _name: str, goal: dict, error: str | None
    ):
        self.team.test_account_filters = [
            {"key": "email", "value": "@example.com", "operator": "not_icontains", "type": "person"}
        ]
        self.team.save()
        flow_id, response = self._publish(_with(lambda g, c: c.update(metric="conversion", goal=goal)))

        if error is None:
            assert response.status_code == 200, response.json()
        else:
            assert response.status_code == 400, response.json()
            assert error in str(response.json())
            assert HogFlow.objects.get(id=flow_id).status == "draft"

    @parameterized.expand(
        [
            ("missing_arm_edge", _with(lambda g, c: g["edges"].pop()), "fix index 1"),
            (
                "second_control_edge",
                _with(lambda g, c: g["edges"].append({"from": STEP_ID, "to": "exit_b", "type": "branch", "index": 0})),
                "one 'branch' edge per arm",
            ),
            ("arm_edge_to_missing_step", _with(lambda g, c: g["edges"][3].update(to="gone")), "fix index 1"),
            (
                "arm_edge_to_missing_step_beside_a_valid_one",
                _with(lambda g, c: g["edges"].append({"from": STEP_ID, "to": "gone", "type": "branch", "index": 1})),
                "fix index 1",
            ),
            (
                "a_third_arm_edge",
                _with(lambda g, c: g["edges"].append({"from": STEP_ID, "to": "exit_b", "type": "branch", "index": 2})),
                "fix index 2",
            ),
            ("personless_trigger", _graph("schedule"), "always have a person"),
            ("more_tests_than_the_cap", _chained_tests(6), "at most 5 A/B test steps"),
        ]
    )
    def test_publishing_refuses_a_graph_that_could_not_split_people(self, _name: str, graph: dict, error: str):
        flow_id, response = self._publish(graph)

        assert response.status_code == 400, response.json()
        assert error in str(response.json())
        assert HogFlow.objects.get(id=flow_id).status == "draft"
        assert not Experiment.objects.filter(team=self.team).exists()

    def test_publishing_measures_the_goal_it_checked(self):
        goal = {
            "events": [{"filters": {"source": "person-updates", "events": [SIGNED_UP], "properties": [PAID_PERSON]}}]
        }
        flow_id, response = self._publish(_with(lambda g, c: c.update(metric="conversion", goal=goal)))

        assert response.status_code == 200, response.json()
        experiment = Experiment.objects.get(id=HogFlow.objects.get(id=flow_id).actions[1]["config"]["experiment_id"])
        series = (experiment.metrics or [{}])[0]["series"][0]
        assert series["event"] is None
        assert [prop["key"] for prop in series["properties"]] == ["plan"]

    @parameterized.expand(
        [
            ("a key without experiment:write", "key"),
            ("no edit access to experiments", "access"),
            ("enabling through Canvas, which can't show the key's scopes", "canvas"),
        ]
    )
    def test_publishing_refuses_a_caller_who_cannot_start_experiments(self, _name: str, missing: str):
        headers = {}
        if missing == "key":
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="workflows only", user=self.user, secure_value=hash_key_value(key), scopes=["hog_flow:write"]
            )
            headers = {"authorization": f"Bearer {key}"}
        elif missing == "access":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            create_access_control(team_id=self.team.id, resource="experiment", access_level="none")

        with _flag(True):
            flow_id = self._create(_graph()).json()["id"]
            if missing == "canvas":
                with self.assertRaisesMessage(ValidationError, "from the editor or the API"):
                    set_workflow_enabled(team_id=self.team.id, user_id=self.user.id, workflow_id=flow_id, enabled=True)
            else:
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
                    {"status": "active"},
                    format="json",
                    headers=headers,
                )
                assert response.status_code == 400, response.json()
                assert ("experiment:write" if missing == "key" else "edit access to experiments") in str(
                    response.json()
                )

        assert not Experiment.objects.filter(team=self.team).exists()

    def test_staging_an_ab_test_on_a_live_workflow_needs_no_experiment_access(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        create_access_control(team_id=self.team.id, resource="experiment", access_level="none")
        graph = _graph()
        trigger, ab_test, exit_a, exit_b, email_a = graph["actions"]
        live_edge = {"from": "trigger_node", "to": "exit_a", "type": "continue"}
        flow = HogFlow.objects.create(
            team=self.team, name="A/B flow", status="active", actions=[trigger, exit_a], edges=[live_edge]
        )
        operations = [
            {"op": "add_action", "action": ab_test},
            {"op": "add_action", "action": exit_b},
            {"op": "add_action", "action": email_a},
            {"op": "remove_edge", "edge": live_edge},
            *({"op": "add_edge", "edge": edge} for edge in graph["edges"]),
        ]

        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}/graph",
                {"operations": operations},
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )

        assert response.status_code == 200, response.json()
        draft = HogFlow.objects.get(id=flow.id).draft
        assert draft is not None
        assert "ab_test" in [action["type"] for action in draft["actions"]]

    def test_publishing_a_staged_test_names_the_step_whose_goal_matches_every_event(self):
        graph = _with(lambda g, c: c.update(metric="conversion", goal={"events": [{"filters": {"events": [{}]}}]}))
        trigger, ab_test, exit_a, exit_b, email_a = graph["actions"]
        live_edge = {"from": "trigger_node", "to": "exit_a", "type": "continue"}
        flow = HogFlow.objects.create(
            team=self.team, name="A/B flow", status="active", actions=[trigger, exit_a], edges=[live_edge]
        )
        operations = [
            {"op": "add_action", "action": ab_test},
            {"op": "add_action", "action": exit_b},
            {"op": "add_action", "action": email_a},
            {"op": "remove_edge", "edge": live_edge},
            *({"op": "add_edge", "edge": edge} for edge in graph["edges"]),
        ]
        url = f"/api/projects/{self.team.id}/hog_flows/{flow.id}"

        with _flag(True), responses.RequestsMock(assert_all_requests_are_fired=False) as cdp:
            cdp.get(
                f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/{flow.id}/in_flight_count",
                json={"count": 0},
            )
            staged = self.client.patch(
                f"{url}/graph", {"operations": operations}, format="json", HTTP_X_POSTHOG_CLIENT="mcp"
            )
            preview = self.client.post(f"{url}/publish", {}, format="json")
            response = self.client.post(
                f"{url}/publish", {"confirm": True, "confirm_token": preview.json()["confirm_token"]}, format="json"
            )

        assert staged.status_code == 200, staged.json()
        assert response.status_code == 400, response.json()
        assert "Step 'Subject test': This goal matches every event" in str(response.json())

    def test_a_publish_validated_before_another_launch_is_refused(self):
        def launch_elsewhere(*_args: Any) -> None:
            # Another request launches the test after this one validated, before it takes the row lock.
            flow = HogFlow.objects.get(id=flow_id)
            flow.actions[1]["config"] = {"experiment_id": 42}
            flow.status = "active"
            flow.save(update_fields=["actions", "status"])

        with _flag(True):
            flow_id = self._create(_graph()).json()["id"]
            with patch(
                "products.workflows.backend.presentation.views.hog_flow._refuse_vague_ab_test_goals",
                side_effect=launch_elsewhere,
            ):
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "active"}, format="json"
                )

        assert response.status_code == 409, response.json()
        assert HogFlow.objects.get(id=flow_id).actions[1]["config"] == {"experiment_id": 42}
        assert not Experiment.objects.filter(team=self.team).exists()

    def test_a_status_write_validated_before_another_write_added_a_test_is_refused(self):
        # Validation saw an active workflow, so it ran no experiment checks. Another write has since
        # disabled it and added an A/B step that this status would launch.
        with _flag(True):
            flow_id = self._create(_graph()).json()["id"]
            with self.assertRaises(WorkflowStale):
                update_workflow(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    hog_flow_id=flow_id,
                    validated_data={"status": "active"},
                    route_to_draft=False,
                    base_updated_at=None,
                    base_live_updated_at=None,
                    includes_staged_draft=False,
                    validated_status="active",
                )

        assert HogFlow.objects.get(id=flow_id).status == "draft"
        assert not Experiment.objects.filter(team=self.team).exists()

    def test_a_failed_launch_leaves_the_workflow_a_draft_with_no_experiment(self):
        with patch("products.experiments.backend.facade.api.create_experiment", side_effect=RuntimeError("flag clash")):
            _, response = self._publish(_graph())

        assert response.status_code == 500
        flow = HogFlow.objects.get(team=self.team)
        assert flow.status == "draft" and "arms" in flow.actions[1]["config"]
        assert not Experiment.objects.filter(team=self.team).exists()

    @parameterized.expand(
        [
            ("resending_the_same_edges", None, lambda edges: edges, False, 200),
            ("unwiring_the_challenger", None, lambda edges: edges[:2], False, 400),
            ("staging_a_draft_mid_rewire", None, lambda edges: edges[:2], True, 200),
            (
                "deleting_the_step",
                lambda actions: [action for action in actions if action["id"] != STEP_ID],
                lambda edges: [{"from": "trigger_node", "to": "exit_a", "type": "continue"}],
                False,
                200,
            ),
        ]
    )
    def test_a_running_test_keeps_its_arm_edges(
        self, _name: str, change_actions, change_edges, stage_draft: bool, expected: int
    ):
        flow_id, _ = self._publish(_graph())
        body: dict[str, Any] = {"edges": change_edges(_graph()["edges"]), "stage_draft": stage_draft}
        if change_actions is not None:
            body["actions"] = change_actions(HogFlow.objects.get(id=flow_id).actions)

        with _flag(True):
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_flows/{flow_id}", body, format="json")

        assert response.status_code == expected, response.json()

    def test_publishing_a_restored_test_with_an_unwired_arm_is_refused(self):
        flow_id, _ = self._publish(_graph())
        revision = HogFlowRevision.objects.for_team(self.team.id).get(hog_flow_id=flow_id, version=1)
        launched = HogFlow.objects.get(id=flow_id).actions
        revision.content = {**revision.content, "actions": launched, "edges": _graph()["edges"][:2]}
        revision.save()
        without_step = {
            "actions": [action for action in HogFlow.objects.get(id=flow_id).actions if action["id"] != STEP_ID],
            "edges": [{"from": "trigger_node", "to": "exit_a", "type": "continue"}],
        }
        with _flag(True):
            assert (
                self.client.patch(
                    f"/api/projects/{self.team.id}/hog_flows/{flow_id}", without_step, format="json"
                ).status_code
                == 200
            )
            restore = self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/revisions/1/restore", {})
            assert restore.status_code == 200, restore.json()
            with patch("products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count") as count:
                count.return_value = MagicMock(
                    status_code=200, json=lambda: {"count": 0, "by_action": {}, "position_unknown": 0}
                )
                preview = self.client.post(f"/api/projects/{self.team.id}/hog_flows/{flow_id}/publish", {})
                response = self.client.post(
                    f"/api/projects/{self.team.id}/hog_flows/{flow_id}/publish",
                    {"confirm": True, "confirm_token": preview.json().get("confirm_token")},
                )

        assert response.status_code == 400, response.json()
        assert "needs one 'branch' edge per arm" in str(response.json())

    def test_publishing_two_tests_whose_ids_match_once_cleaned_gives_each_its_own_flag(self):
        graph = _graph()
        second = {**deepcopy(graph["actions"][1]), "id": "ab-1"}
        graph["actions"][1]["id"] = "ab.1"
        graph["actions"].append(second)
        graph["edges"] = [
            {"from": "trigger_node", "to": "ab.1", "type": "continue"},
            {"from": "ab.1", "to": "email_a", "type": "branch", "index": 0},
            {"from": "ab.1", "to": "ab-1", "type": "branch", "index": 1},
            {"from": "ab-1", "to": "email_a", "type": "branch", "index": 0},
            {"from": "ab-1", "to": "exit_b", "type": "branch", "index": 1},
            {"from": "email_a", "to": "exit_a", "type": "continue"},
        ]

        _, response = self._publish(graph)

        assert response.status_code == 200, response.json()
        keys = {experiment.feature_flag.key for experiment in Experiment.objects.filter(team=self.team)}
        assert len(keys) == 2

    def test_a_running_test_keeps_its_experiment(self):
        flow_id, _ = self._publish(_graph())

        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"name": "Renamed", **_graph()}, format="json"
            )

        assert response.status_code == 400
        assert "Change its split, metric and goal in its experiment" in str(response.json())

    @parameterized.expand(
        [
            ("conversion", {"metric": "conversion", "goal": _GOAL}, {"metric": "conversion", "goal": _GOAL}, False),
            ("clicks", {}, {"metric": "clicks"}, False),
            ("clicks after a ship", {}, {"metric": "clicks"}, True),
            (
                "a goal on a filtered link click",
                {"metric": "conversion", "goal": _CLICK_GOAL},
                {"metric": "conversion", "goal": _CLICK_GOAL},
                False,
            ),
        ]
    )
    def test_a_copied_workflow_gets_the_test_definition_without_the_experiment(
        self, _name: str, change: dict, expected: dict, shipped: bool
    ):
        flow_id, _ = self._publish(_with(lambda g, c: c.update(change)))
        published = HogFlow.objects.get(id=flow_id)
        if shipped:
            flag = Experiment.objects.get(id=published.actions[1]["config"]["experiment_id"]).feature_flag
            flag.filters["multivariate"]["variants"] = [
                {"key": "control", "rollout_percentage": 0},
                {"key": "test", "rollout_percentage": 100},
            ]
            flag.save()

        with _flag(True):
            response = self._create({"actions": published.actions, "edges": published.edges})

        assert response.status_code == 201, response.json()
        config = HogFlow.objects.get(id=response.json()["id"]).actions[1]["config"]
        assert config["arms"] == [{"key": "control", "weight": 50}, {"key": "test", "weight": 50}]
        assert config["metric"] == expected["metric"]
        if "goal" in expected:
            event = expected["goal"]["events"][0]["filters"]["events"][0]["id"]
            assert config["goal"]["events"][0]["filters"]["events"][0]["id"] == event
            assert config["goal"]["window"] == "3d"

    @parameterized.expand(
        [
            ("a window in months", {"conversion_window": 2, "conversion_window_unit": "month"}, "60d"),
            ("a window past a year", {"conversion_window": 400}, "365d"),
            ("a mean metric", {"metric_type": "mean"}, None),
        ]
    )
    def test_copying_a_test_whose_metric_changed_in_experiments(self, _name: str, edit: dict, window: str | None):
        flow_id, _ = self._publish(_with(lambda g, c: c.update(metric="conversion", goal=_GOAL)))
        published = HogFlow.objects.get(id=flow_id)
        experiment = Experiment.objects.get(id=published.actions[1]["config"]["experiment_id"])
        experiment.metrics = [{**(experiment.metrics or [{}])[0], **edit}]
        experiment.save()

        with _flag(True):
            response = self._create({"actions": published.actions, "edges": published.edges})

        if window is None:
            assert response.status_code == 400 and "can't take it" in str(response.json())
        else:
            assert response.status_code == 201, response.json()
            assert HogFlow.objects.get(id=response.json()["id"]).actions[1]["config"]["goal"]["window"] == window

    @parameterized.expand(
        [
            ("a key without experiment:read", "key"),
            ("a key without experiment:read, for a missing experiment", "key_missing_experiment"),
            ("no view access to experiments", "access"),
            ("no view access, copied in another environment of the project", "environment"),
        ]
    )
    def test_copying_refuses_a_caller_who_cannot_see_the_experiment(self, _name: str, missing: str):
        flow_id, _ = self._publish(_graph())
        published = HogFlow.objects.get(id=flow_id)
        headers = {}
        team_id = self.team.id
        if missing == "key_missing_experiment":
            published.actions[1]["config"]["experiment_id"] = 999999
        if missing.startswith("key"):
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="workflows only", user=self.user, secure_value=hash_key_value(key), scopes=["hog_flow:write"]
            )
            headers = {"authorization": f"Bearer {key}"}
        else:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            create_access_control(team_id=self.team.id, resource="experiment", access_level="none")
            # A creator always sees their own experiment.
            Experiment.objects.filter(team=self.team).update(created_by=None)
            if missing == "environment":
                team_id = Team.objects.create(
                    organization=self.organization, project=self.team.project, parent_team=self.team, name="Staging"
                ).id

        with _flag(True):
            response = self.client.post(
                f"/api/environments/{team_id}/hog_flows",
                {"name": "Copy", "status": "draft", "actions": published.actions, "edges": published.edges},
                format="json",
                headers=headers,
            )

        assert response.status_code == 400, response.json()
        assert ("experiment:read" if missing.startswith("key") else "This project has no such experiment.") in str(
            response.json()
        )

    def test_a_running_holdout_refuses_a_send_added_to_its_arm(self):
        flow_id, _ = self._publish(_with(lambda g, c: c["arms"][1].update(holdout=True)))
        flow = HogFlow.objects.get(id=flow_id)
        actions = [*flow.actions, {"id": "email", "name": "Email", "type": "function_email", "config": {}}]
        edges = [edge for edge in flow.edges if edge["to"] != "exit_b"] + [
            {"from": STEP_ID, "to": "email", "type": "branch", "index": 1},
            {"from": "email", "to": "exit_b", "type": "continue"},
        ]

        with self.assertRaises(ValidationError) as raised:
            launch_ab_tests(
                team_id=self.team.id,
                user_id=self.user.id,
                workflow_id=str(flow.id),
                workflow_name="Flow",
                actions=actions,
                edges=edges,
            )

        assert "holdout arm" in str(raised.exception.detail)

    def test_a_live_save_refuses_turning_off_click_tracking_in_a_running_clicks_test(self):
        graph = _graph()
        graph["actions"][3] = {"id": "exit_b", "name": "Email", "type": "function_email", "config": {}}
        graph["actions"].append({"id": "exit_c", "name": "Exit C", "type": "exit", "config": {}})
        graph["edges"].append({"from": "exit_b", "to": "exit_c", "type": "continue"})

        def launch():
            with _flag(True):
                return launch_ab_tests(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    workflow_id="01a2390d-d9e6",
                    workflow_name="Flow",
                    **graph,
                )

        graph["actions"] = launch()
        graph["actions"][3]["config"]["click_tracking_enabled"] = False

        with self.assertRaises(ValidationError) as raised:
            launch()

        assert "click tracking off" in str(raised.exception.detail)

    @parameterized.expand(
        [
            ("tracked_email", lambda g, c: None, None),
            ("engagement_events_off", None, "Capture email engagement events"),
            ("holdout_that_sends", lambda g, c: c["arms"][1].update(holdout=True), "holdout arm of 'Subject test'"),
            (
                "email_without_clicks",
                lambda g, c: g["actions"][3]["config"].update(click_tracking_enabled=False),
                "An email in an arm of 'Subject test' has click tracking off",
            ),
            ("sensitive_email", lambda g, c: g["actions"][3]["config"].update(sensitive=True), "click tracking off"),
            ("test_sender_email", lambda g, c: g["actions"][3].update(type="email_sandbox"), "click tracking off"),
            (
                "no_email_in_either_arm",
                lambda g, c: [g["actions"][index].update(type="exit", config={}) for index in (3, 4)],
                "'Subject test' measures link clicks",
            ),
            (
                "untracked_email_in_a_conversion_test",
                lambda g, c: (
                    c.update(metric="conversion", goal=_GOAL),
                    g["actions"][3]["config"].update(click_tracking_enabled=False),
                ),
                None,
            ),
        ]
    )
    def test_going_live_refuses_a_test_it_could_not_judge(self, _name: str, change, error: str | None):
        graph = _graph()
        graph["actions"][3] = {"id": "exit_b", "name": "Email", "type": "function_email", "config": {}}
        graph["actions"].append({"id": "exit_c", "name": "Exit C", "type": "exit", "config": {}})
        graph["edges"].append({"from": "exit_b", "to": "exit_c", "type": "continue"})
        if change is None:
            TeamWorkflowsConfig.objects.filter(team=self.team).update(capture_workflows_engagement_events=False)
        else:
            change(graph, graph["actions"][1]["config"])

        def launch():
            with _flag(True):
                return launch_ab_tests(
                    team_id=self.team.id,
                    user_id=self.user.id,
                    workflow_id="01a2390d-d9e6",
                    workflow_name="Flow",
                    **graph,
                )

        if error is None:
            assert "experiment_id" in launch()[1]["config"]
            return
        with self.assertRaises(ValidationError) as raised:
            launch()
        assert error in str(raised.exception.detail)
        assert not Experiment.objects.filter(team=self.team).exists()


_PURCHASE = {"id": "purchase", "name": "purchase", "type": "events"}
_PRO_PLAN = {"key": "plan", "value": "pro", "operator": "exact", "type": "event"}


class TestABTestExperimentShape(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "keeps the entry's property filters",
                {"events": [{"filters": {"events": [_PURCHASE], "properties": [_PRO_PLAN]}}]},
                {"kind": "EventsNode", "event": "purchase", "properties": [_PRO_PLAN]},
            ),
            (
                "refuses person properties beside an event",
                {"events": [{"filters": {"events": [_PURCHASE]}}], "filters": [_PRO_PLAN]},
                None,
            ),
        ]
    )
    def test_goal_series(self, _name: str, goal: dict, expected: dict | None):
        if expected is None:
            with self.assertRaisesMessage(Exception, "not both"):
                _goal_series(goal)
        else:
            assert _goal_series(goal) == expected

    def test_judging_days_take_a_goal_window_in_hours_uncapped(self):
        step = {"id": STEP_ID, "config": {"metric": "conversion", "goal": {"window": "48h"}}}

        assert ab_test_judging_days([step], [], step) == 2

    def test_judging_days_walk_a_long_arm_in_linear_memory(self):
        step = {"id": STEP_ID, "config": {"metric": "clicks"}}
        delays = [
            {"id": f"wait_{i}", "type": "delay", "config": {"delay_duration": "1m"}}
            for i in range(max(3000, sys.getrecursionlimit() + 100))
        ]
        edges = [{"from": STEP_ID, "to": "wait_0", "type": "branch", "index": 0}] + [
            {"from": f"wait_{i}", "to": f"wait_{i + 1}", "type": "continue"} for i in range(len(delays) - 1)
        ]

        tracemalloc.start()
        try:
            days = ab_test_judging_days([step, *delays], edges, step)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert days == 4
        assert peak < 5 * 1024 * 1024

    def test_arm_walk_reads_each_edge_a_bounded_number_of_times(self):
        reads = 0

        class CountedEdge(dict):
            def get(self, *args):
                nonlocal reads
                reads += 1
                return super().get(*args)

        step = {"id": STEP_ID, "config": {}}
        delays = [{"id": f"wait_{i}", "type": "delay", "config": {}} for i in range(2000)]
        edges: list[dict[str, Any]] = [CountedEdge({"from": STEP_ID, "to": "wait_0", "type": "branch", "index": 0})]
        edges += [
            CountedEdge({"from": f"wait_{i}", "to": f"wait_{i + 1}", "type": "continue"})
            for i in range(len(delays) - 1)
        ]

        assert len(_arm_actions([step, *delays], edges, step, 0)) == len(delays)
        assert reads < 10 * len(edges)

    def test_metrics_hash_ignores_what_experiments_regenerates(self):
        action = {"kind": "ActionsNode", "id": 7, "name": "Signed up"}
        metric = {"uuid": "a", "fingerprint": "f", "name": "Goal", "series": [action]}
        relabelled = {**metric, "uuid": "b", "fingerprint": "g", "series": [{**action, "name": "Renamed action"}]}
        edited = {**metric, "series": [{**action, "id": 8}]}

        assert ab_test_metrics_hash([metric], []) == ab_test_metrics_hash([relabelled], [])
        assert ab_test_metrics_hash([metric], []) != ab_test_metrics_hash([edited], [])
