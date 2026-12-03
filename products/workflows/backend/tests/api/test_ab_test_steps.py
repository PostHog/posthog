from copy import deepcopy
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.experiments.backend.models.experiment import Experiment
from products.workflows.backend.facade.ab_tests import AB_TESTS_FLAG
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow

STEP_ID = "ab_1"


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
        ],
        "edges": [
            {"from": "trigger_node", "to": STEP_ID, "type": "continue"},
            {"from": STEP_ID, "to": "exit_a", "type": "branch", "index": 0},
            {"from": STEP_ID, "to": "exit_b", "type": "branch", "index": 1},
        ],
    }


def _with(change) -> dict[str, Any]:
    graph = _graph()
    change(graph, graph["actions"][1]["config"])
    return graph


class TestABTestSteps(APIBaseTest):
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
                    }
                }
            ]
        }
        with _flag(True):
            response = self._create(_with(lambda g, c: c.update(metric="conversion", goal=goal)))

        assert response.status_code == 201, response.json()
        stored = HogFlow.objects.get(id=response.json()["id"]).actions[1]["config"]["goal"]
        assert "bytecode" not in stored["events"][0]["filters"]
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
            assert "set when the workflow is published" in str(response.json())

    @parameterized.expand([("unchanged", False, 200), ("changed", True, 400)])
    def test_with_the_flag_off_only_a_stored_step_saves_unchanged(self, _name: str, change: bool, expected: int):
        flow = HogFlow.objects.create(team=self.team, name="A/B flow", status="draft", **_graph())
        graph = deepcopy(_graph())
        if change:
            graph["actions"][1]["config"]["arms"][0]["weight"] = 60
            graph["actions"][1]["config"]["arms"][1]["weight"] = 40

        with _flag(False):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow.id}", {"name": "Renamed", **graph}, format="json"
            )

        assert response.status_code == expected, response.json()
        if change:
            assert "A/B test steps aren't available" in str(response.json())

    def _publish(self, graph: dict[str, Any]):
        with _flag(True):
            flow_id = self._create(graph).json()["id"]
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "active"}, format="json"
            )
        return flow_id, response

    def test_publishing_launches_the_experiment_and_leaves_the_step_its_id(self):
        graph = _graph()
        graph["actions"][2] = {"id": "exit_a", "name": "Wait", "type": "delay", "config": {"delay_duration": "3d"}}
        graph["actions"].append({"id": "exit_c", "name": "Exit C", "type": "exit", "config": {}})
        graph["edges"].append({"from": "exit_a", "to": "exit_c", "type": "continue"})

        flow_id, response = self._publish(graph)

        assert response.status_code == 200, response.json()
        config = HogFlow.objects.get(id=flow_id).actions[1]["config"]
        experiment = Experiment.objects.get(id=config["experiment_id"], team=self.team)
        variants = experiment.feature_flag.filters["multivariate"]["variants"]
        assert config == {"experiment_id": experiment.id}
        assert experiment.start_date is not None and experiment.feature_flag.active
        assert [(v["key"], v["rollout_percentage"]) for v in variants] == [("control", 50), ("test", 50)]
        assert experiment.feature_flag.ensure_experience_continuity and experiment.only_count_matured_users
        assert (experiment.exposure_criteria or {})["exposure_config"]["event"] == "$workflows_ab_test_assigned"
        primary = (experiment.metrics or [{}])[0]
        # The longer arm waits 3 days, and a click counts for a day after the email.
        assert (primary["conversion_window"], primary["conversion_window_unit"]) == (4, "day")
        assert len(experiment.metrics_secondary or []) == 3

    def test_a_failed_launch_leaves_the_workflow_a_draft_with_no_experiment(self):
        with patch("products.experiments.backend.facade.api.create_experiment", side_effect=RuntimeError("flag clash")):
            _, response = self._publish(_graph())

        assert response.status_code == 500
        flow = HogFlow.objects.get(team=self.team)
        assert flow.status == "draft" and "arms" in flow.actions[1]["config"]
        assert not Experiment.objects.filter(team=self.team).exists()

    def test_a_running_test_keeps_its_experiment(self):
        flow_id, _ = self._publish(_graph())

        with _flag(True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"name": "Renamed", **_graph()}, format="json"
            )

        assert response.status_code == 400
        assert "Change its split, metric and goal in its experiment" in str(response.json())
