from typing import Any

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import serializers

from products.workflows.backend.facade.ab_tests import AB_TESTS_FLAG, refuse_ab_test_start
from products.workflows.backend.models import HogFlowABTest, TeamWorkflowsConfig
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.presentation.views.hog_flow_ab_tests import HogFlowABTestCreateSerializer

STEP_ID = "ab_1"
_ARMS = [{"key": "control", "weight": 50}, {"key": "shorter", "weight": 50}]


def _flag(enabled: bool):
    return patch(
        "posthoganalytics.feature_enabled",
        side_effect=lambda key, *_args, **_kwargs: enabled and key == AB_TESTS_FLAG,
    )


def _trigger(trigger_type: str = "event") -> dict[str, Any]:
    config: dict[str, Any] = {"type": trigger_type}
    if trigger_type == "event":
        config["filters"] = {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]}
    return {"id": "trigger_node", "name": "trigger", "type": "trigger", "config": config}


def _graph(test_id: Any = None, trigger_type: str = "event", challenger: str = "exit_b") -> dict[str, Any]:
    return {
        "actions": [
            _trigger(trigger_type),
            {
                "id": STEP_ID,
                "name": "Subject test",
                "type": "ab_test",
                "config": {"test_id": None if test_id is None else str(test_id)},
            },
            {"id": "exit_a", "name": "Exit A", "type": "exit", "config": {}},
            {"id": "exit_b", "name": "Exit B", "type": "exit", "config": {}},
        ],
        "edges": [
            {"from": "trigger_node", "to": STEP_ID, "type": "continue"},
            {"from": STEP_ID, "to": "exit_a", "type": "branch", "index": 0},
            {"from": STEP_ID, "to": challenger, "type": "branch", "index": 1},
        ],
    }


class TestABTestSteps(APIBaseTest):
    def _url(self, flow_id: str = "") -> str:
        return f"/api/projects/{self.team.id}/hog_flows" + (f"/{flow_id}" if flow_id else "")

    def _flow(self, status: str = "draft", test_id: Any = None, **graph: Any) -> HogFlow:
        return HogFlow.objects.create(team=self.team, name="A/B flow", status=status, **_graph(test_id, **graph))

    def _test(self, flow: HogFlow, action_id: str = STEP_ID, arms: list | None = None) -> HogFlowABTest:
        return HogFlowABTest.objects.unscoped().create(
            team=self.team, hog_flow=flow, action_id=action_id, arms=arms or _ARMS, metric="link_clicks"
        )

    def _save(self, flow: HogFlow, **body: Any):
        return self.client.patch(self._url(str(flow.id)), body, format="json")

    @parameterized.expand([("flag_on", True, 200), ("flag_off", False, 400)])
    def test_binding_a_step_to_its_test_needs_the_flag(self, _name: str, enabled: bool, expected: int) -> None:
        flow = self._flow()
        test = self._test(flow)

        with _flag(enabled):
            response = self._save(flow, **_graph(test.id))

        assert response.status_code == expected, response.json()
        if enabled:
            assert HogFlow.objects.get(id=flow.id).actions[1]["config"] == {"test_id": str(test.id)}
        else:
            assert "A/B test steps aren't available" in str(response.json())

    @parameterized.expand(
        [
            ("unchanged_binding", "same", 200),
            ("rebound_to_a_new_test", "other", 400),
        ]
    )
    def test_with_the_flag_off_a_live_step_keeps_only_its_binding(self, _name: str, bind: str, expected: int) -> None:
        flow = self._flow(status="active")
        live_test, other_test = self._test(flow), self._test(flow)
        flow.actions = _graph(live_test.id)["actions"]
        flow.save()
        test_id = live_test.id if bind == "same" else other_test.id

        with _flag(False):
            response = self._save(flow, name="Renamed", **_graph(test_id), stage_draft=True)

        assert response.status_code == expected, response.json()

    @parameterized.expand([("another_step", "ab_other", None), ("another_workflow", STEP_ID, "other_flow")])
    def test_a_step_only_binds_a_test_created_for_it(self, _name: str, action_id: str, owner: str | None) -> None:
        flow = self._flow()
        test = self._test(self._flow() if owner else flow, action_id=action_id)

        with _flag(True):
            response = self._save(flow, **_graph(test.id))

        assert response.status_code == 400, response.json()
        assert "No A/B test with this id" in str(response.json())

    def test_a_new_workflow_starts_with_no_test(self) -> None:
        source = self._flow()
        test = self._test(source)

        with _flag(True):
            response = self.client.post(
                self._url(), {"name": "Copy", "status": "draft", **_graph(test.id)}, format="json"
            )

        assert response.status_code == 201, response.json()
        assert HogFlow.objects.get(id=response.json()["id"]).actions[1]["config"] == {"test_id": None}

    @parameterized.expand(
        [
            ("trigger_without_a_person", "schedule", 3, "needs a trigger whose runs always have a person"),
            ("challenger_edge_missing", "event", 2, "needs one 'branch' edge per arm: add index 1"),
        ]
    )
    def test_an_agent_cannot_save_a_step_that_could_not_split(
        self, _name: str, trigger_type: str, edge_count: int, message: str
    ) -> None:
        graph = _graph(trigger_type=trigger_type)
        graph["edges"] = graph["edges"][:edge_count]

        with _flag(True):
            response = self.client.post(
                self._url(), {"name": "A/B", "status": "draft", **graph}, format="json", HTTP_X_POSTHOG_CLIENT="mcp"
            )

        assert response.status_code == 400, response.json()
        assert message in str(response.json())

    @parameterized.expand([("engagement_events_off", False, 400, "draft"), ("ready", True, 200, "running")])
    def test_going_live_starts_a_test_only_when_it_can_be_judged(
        self, _name: str, engagement: bool, expected: int, test_status: str
    ) -> None:
        TeamWorkflowsConfig.objects.update_or_create(
            team=self.team, defaults={"capture_workflows_engagement_events": engagement}
        )
        flow = self._flow()
        test = self._test(flow)
        flow.actions = _graph(test.id)["actions"]
        flow.save()

        with _flag(True):
            response = self._save(flow, status="active")

        assert response.status_code == expected, response.json()
        test.refresh_from_db()
        assert (test.status, test.started_at is not None) == (test_status, test_status == "running")

    def test_a_refused_go_live_leaves_the_test_in_draft(self) -> None:
        TeamWorkflowsConfig.objects.update_or_create(
            team=self.team, defaults={"capture_workflows_engagement_events": True}
        )
        flow = self._flow()
        test = self._test(flow)
        flow.actions = _graph(test.id)["actions"]
        flow.save()
        broken_goal = {"events": [{"filters": {"events": [{"id": "signed_up", "type": "events"}], "properties": "x"}}]}

        with _flag(True):
            response = self._save(flow, status="active", conversion=broken_goal)

        assert response.status_code == 400, response.json()
        test.refresh_from_db()
        assert (test.status, test.started_at) == ("draft", None)

    @parameterized.expand(
        [
            ("holdout_arm_sends", "delay_b", {}, "must go straight to an exit"),
            ("email_without_click_tracking", "exit_b", {"click_tracking_enabled": False}, "click tracking off"),
            ("sensitive_email", "exit_b", {"sensitive": True}, "click tracking off"),
        ]
    )
    def test_start_refuses_a_test_it_could_not_judge(
        self, _name: str, challenger: str, email_config: dict, message: str
    ) -> None:
        TeamWorkflowsConfig.objects.update_or_create(
            team=self.team, defaults={"capture_workflows_engagement_events": True}
        )
        flow = self._flow()
        holdout = challenger == "delay_b"
        test = self._test(flow, arms=[_ARMS[0], {"key": "b", "weight": 50, "holdout": True}] if holdout else None)
        graph = _graph(test.id, challenger=challenger)
        graph["actions"] += [
            {"id": "delay_b", "name": "Wait", "type": "delay", "config": {"delay_duration": "1h"}},
            {"id": "email_a", "name": "Email A", "type": "function_email", "config": email_config},
        ]
        graph["edges"] += [
            {"from": "delay_b", "to": "exit_b", "type": "continue"},
            {"from": "exit_a", "to": "email_a", "type": "continue"},
        ]

        with pytest.raises(serializers.ValidationError) as error:
            refuse_ab_test_start(graph["actions"], graph["edges"], {"filters": [{"key": "plan"}]}, self.team)

        assert message in str(error.value.detail)

    @parameterized.expand([("flag_on", True, 201), ("flag_off", False, 403)])
    def test_creating_a_test_needs_the_flag(self, _name: str, enabled: bool, expected: int) -> None:
        flow = self._flow()

        with _flag(enabled):
            response = self.client.post(
                f"{self._url(str(flow.id))}/ab_tests",
                {"action_id": STEP_ID, "arms": _ARMS, "metric": "link_clicks"},
                format="json",
            )

        assert response.status_code == expected, response.json()
        if enabled:
            test = HogFlowABTest.objects.unscoped().get(id=response.json()["id"])
            assert (test.hog_flow_id, test.action_id, test.status) == (flow.id, STEP_ID, "draft")


class TestABTestCreateSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ("one_arm", [_ARMS[0]], "link_clicks", "exactly two arms"),
            ("control_not_first", list(reversed(_ARMS)), "link_clicks", "first arm's key is 'control'"),
            ("weights_off_100", [_ARMS[0], {"key": "b", "weight": 60}], "link_clicks", "sum to 100"),
            ("holdout_control", [{**_ARMS[0], "holdout": True}, _ARMS[1]], "conversion", "Only the challenger"),
            ("holdout_on_clicks", [_ARMS[0], {**_ARMS[1], "holdout": True}], "link_clicks", "conversion goal"),
        ]
    )
    def test_refuses_an_unjudgeable_test(self, _name: str, arms: list, metric: str, message: str) -> None:
        serializer = HogFlowABTestCreateSerializer(data={"action_id": STEP_ID, "arms": arms, "metric": metric})

        assert not serializer.is_valid()
        assert message in str(serializer.errors)
