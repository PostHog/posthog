from copy import deepcopy
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.workflows.backend.facade.ab_tests import AB_TESTS_FLAG
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow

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
            ("missing_arm_edge", _with(lambda g, c: g["edges"].pop()), "fix index 1"),
            (
                "second_control_edge",
                _with(lambda g, c: g["edges"].append({"from": STEP_ID, "to": "exit_b", "type": "branch", "index": 0})),
                "one 'branch' edge per arm",
            ),
            ("arm_edge_to_missing_step", _with(lambda g, c: g["edges"][2].update(to="gone")), "fix index 1"),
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

    @parameterized.expand(
        [
            ("an_event", {"events": [{"filters": {"events": [SIGNED_UP]}}]}, None),
            ("all_events_with_a_property", {"events": [{"filters": {"events": [ALL_EVENTS_PAID]}}]}, None),
            ("a_person_property", {"filters": [PAID_PERSON]}, None),
            ("no_events_key", {}, "needs a goal"),
            ("events_not_a_list", {"events": [{"filters": {"events": 1}}]}, "Expected a list"),
            ("a_string_selector", {"events": [{"filters": {"events": ["signed_up"]}}]}, "Expected a dictionary"),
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
        ]
    )
    def test_a_draft_keeps_the_goal_as_authored_and_a_strict_save_refuses_a_vague_one(
        self, _name: str, goal: dict, strict_error: str | None
    ):
        graph = _with(lambda g, c: c.update(metric="conversion", goal=goal))
        with _flag(True):
            draft = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows",
                {"name": "A/B flow", "status": "draft", **graph},
                format="json",
            )
            strict = self._create(graph)

        assert draft.status_code == 201, draft.json()
        stored = HogFlow.objects.get(id=draft.json()["id"]).actions[1]["config"]["goal"]
        assert stored.get("events") == goal.get("events")
        if strict_error is None:
            assert strict.status_code == 201, strict.json()
        else:
            assert strict.status_code == 400, strict.json()
            assert strict_error in str(strict.json())

    def test_a_strict_resend_of_a_saved_goal_saves_again(self):
        goal = {
            "events": [
                {"filters": {"source": "person-updates", "events": [SIGNED_UP], "properties": [PAID_PERSON]}},
                {"filters": {"events": [SIGNED_UP], "bytecode": ["_H", 1, 32, "client"]}},
            ]
        }
        with _flag(True):
            created = self._create(_with(lambda g, c: c.update(metric="conversion", goal=goal)))
            stored = HogFlow.objects.get(id=created.json()["id"])
            resent = self._create({"actions": stored.actions, "edges": stored.edges})

        assert created.status_code == 201, created.json()
        assert resent.status_code == 201, resent.json()
        stored_goal = HogFlow.objects.get(id=resent.json()["id"]).actions[1]["config"]["goal"]
        assert stored_goal["events"] == [goal["events"][0], {"filters": {"events": [SIGNED_UP]}}]

    def test_a_clicks_test_ignores_a_leftover_goal(self):
        graph = _with(lambda g, c: c.update(goal={"events": [{"filters": {"events": [{}]}}]}))
        with _flag(True):
            response = self._create(graph)

        assert response.status_code == 201, response.json()

    def test_a_save_that_leaves_the_graph_alone_keeps_its_stored_arm_edges(self):
        with _flag(True):
            flow_id = self._create(_graph()).json()["id"]
            flow = HogFlow.objects.get(id=flow_id)
            flow.edges = [*flow.edges, {"from": STEP_ID, "to": "exit_b", "type": "branch", "index": 0}]
            flow.save(update_fields=["edges"])

            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}",
                {"name": "Renamed"},
                format="json",
                HTTP_X_POSTHOG_CLIENT="mcp",
            )

        assert response.status_code == 200, response.json()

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

    def test_a_workflow_with_an_ab_test_step_cannot_go_live_yet(self):
        with _flag(True):
            flow_id = self._create(_graph()).json()["id"]
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{flow_id}", {"status": "active"}, format="json"
            )

        assert response.status_code == 400
        assert "can't go live yet" in str(response.json())
        assert HogFlow.objects.get(id=flow_id).status == "draft"
