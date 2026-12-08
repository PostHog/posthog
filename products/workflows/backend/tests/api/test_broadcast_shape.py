from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

import requests
from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.facade.testing import create_access_control
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.experiments.backend.facade.experiments import get_experiment
from products.experiments.backend.models.experiment import Experiment
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.workflows.backend.models import HogFlow, HogFlowBatchJob
from products.workflows.backend.models.hog_flow_revision import HogFlowRevision
from products.workflows.backend.models.team_workflows_config import TeamWorkflowsConfig
from products.workflows.backend.services.ab_tests import AB_TESTS_FLAG
from products.workflows.backend.services.broadcast_ab_test_judge import ABTestRead
from products.workflows.backend.services.broadcast_shape import BROADCAST_SHAPE_REQUIRED
from products.workflows.backend.tests.api.test_hog_flow import (
    _email_function_template,
    _push_function_template,
    _valid_email_inputs,
)

TRIGGER = {
    "id": "trigger_node",
    "name": "Audience",
    "type": "trigger",
    "config": {"type": "batch", "filters": {"properties": []}},
}
EMAIL: dict[str, Any] = {
    "id": "email_node",
    "name": "Email",
    "type": "function_email",
    "config": {"template_id": "template-email", "inputs": _valid_email_inputs()},
}
PUSH = {
    "id": "push_node",
    "name": "Push",
    "type": "function_push",
    "config": {"template_id": "template-native-push", "inputs": {"title": {"value": "Hi"}}},
}
SECOND_EMAIL = {**EMAIL, "id": "email_2", "name": "Reminder"}
EXIT = {"id": "exit_node", "name": "Exit", "type": "exit", "config": {}}
EDGES = [
    {"from": "trigger_node", "to": "email_node", "type": "continue"},
    {"from": "email_node", "to": "exit_node", "type": "continue"},
]
AB_TEST: dict[str, Any] = {
    "id": "ab_test_node",
    "name": "A/B test",
    "type": "ab_test",
    "config": {
        "arms": [{"key": "control", "weight": 50}, {"key": "test", "weight": 50}],
        "metric": "clicks",
        "mode": "split",
    },
}
AB_TEST_EDGES: list[dict] = [
    {"from": "trigger_node", "to": "ab_test_node", "type": "continue"},
    {"from": "ab_test_node", "to": "email_node", "type": "branch", "index": 0},
    {"from": "ab_test_node", "to": "email_2", "type": "branch", "index": 1},
    {"from": "email_node", "to": "exit_node", "type": "continue"},
    {"from": "email_2", "to": "exit_node", "type": "continue"},
]
TWO_EMAIL_EDGES = [
    {"from": "trigger_node", "to": "email_node", "type": "continue"},
    {"from": "email_node", "to": "email_2", "type": "continue"},
    {"from": "email_2", "to": "exit_node", "type": "continue"},
]


@patch("products.workflows.backend.services.broadcast_shape.feature_enabled_or_false", return_value=True)
class TestBroadcastShapeAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        sync_template_to_db(_email_function_template())
        sync_template_to_db(_push_function_template())

    def _url(self, flow_id: Any = None, suffix: str = "") -> str:
        base = f"/api/projects/{self.team.id}/hog_flows"
        return f"{base}/{flow_id}{suffix}" if flow_id else base

    def _create(self, actions: list[dict], edges: list[dict], **extra: Any) -> Any:
        return self.client.post(
            self._url(),
            {"name": "Launch", "origin_product": "broadcasts", "actions": actions, "edges": edges, **extra},
            format="json",
        )

    def _stored_broadcast(self, actions: list[dict], edges: list[dict], **fields: Any) -> HogFlow:
        return HogFlow.objects.create(
            team=self.team,
            name="Launch",
            origin_product="broadcasts",
            exit_condition="exit_only_at_end",
            trigger=TRIGGER["config"],
            actions=actions,
            edges=edges,
            **fields,
        )

    def _assert_refused(self, response: Any) -> None:
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == BROADCAST_SHAPE_REQUIRED

    @parameterized.expand(
        [
            ("email", [TRIGGER, EMAIL, EXIT], EDGES, status.HTTP_201_CREATED),
            (
                "push",
                [TRIGGER, PUSH, EXIT],
                [
                    {"from": "trigger_node", "to": "push_node", "type": "continue"},
                    {"from": "push_node", "to": "exit_node", "type": "continue"},
                ],
                status.HTTP_201_CREATED,
            ),
            ("two emails", [TRIGGER, EMAIL, SECOND_EMAIL, EXIT], TWO_EMAIL_EDGES, status.HTTP_400_BAD_REQUEST),
            (
                "edge that skips the email",
                [TRIGGER, EMAIL, EXIT],
                [*EDGES, {"from": "trigger_node", "to": "exit_node", "type": "continue"}],
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                "event trigger",
                [{**TRIGGER, "config": {"type": "event", "filters": {}}}, EMAIL, EXIT],
                EDGES,
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_create_needs_the_broadcast_shape(
        self, _flag: MagicMock, _name: str, actions: list[dict], edges: list[dict], expected: int
    ) -> None:
        response = self._create(actions, edges)

        assert response.status_code == expected, response.json()
        if expected == status.HTTP_400_BAD_REQUEST:
            assert response.json()["detail"] == BROADCAST_SHAPE_REQUIRED
            assert not HogFlow.objects.filter(team=self.team).exists()

    @parameterized.expand([("on", status.HTTP_201_CREATED), ("off", status.HTTP_400_BAD_REQUEST)])
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_an_ab_test_broadcast_needs_the_ab_tests_flag(
        self, _name: str, expected: int, _ab_steps: MagicMock, flag: MagicMock
    ) -> None:
        flag.side_effect = lambda key, *args, **kwargs: (
            expected == status.HTTP_201_CREATED or key != "workflows-ab-tests"
        )

        response = self._create([TRIGGER, AB_TEST, EMAIL, SECOND_EMAIL, EXIT], AB_TEST_EDGES)

        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            (
                "both_arms_reach_one_email",
                [
                    AB_TEST_EDGES[0],
                    {**AB_TEST_EDGES[1], "to": "email_node"},
                    {**AB_TEST_EDGES[2], "to": "email_node"},
                    {"from": "ab_test_node", "to": "email_2", "type": "continue"},
                    *AB_TEST_EDGES[3:],
                ],
            ),
            ("trigger_joins_as_a_branch", [{**AB_TEST_EDGES[0], "type": "branch", "index": 0}, *AB_TEST_EDGES[1:]]),
        ]
    )
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_an_ab_test_broadcast_branches_each_arm_to_its_own_email(
        self, _name: str, edges: list[dict], _ab_steps: MagicMock, _flag: MagicMock
    ) -> None:
        self._assert_refused(self._create([TRIGGER, AB_TEST, EMAIL, SECOND_EMAIL, EXIT], edges))
        created = self._create([TRIGGER, AB_TEST, EMAIL, SECOND_EMAIL, EXIT], AB_TEST_EDGES)
        self._assert_refused(self.client.patch(self._url(created.json()["id"]), {"edges": edges}, format="json"))
        # With A/B tests switched off, the saved broadcast can still be renamed or stopped as it is.
        _flag.side_effect = lambda flag, *args, **kwargs: flag != AB_TESTS_FLAG
        renamed = self.client.patch(self._url(created.json()["id"]), {"name": "Renamed"}, format="json")
        assert renamed.status_code == status.HTTP_200_OK, renamed.json()

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_each_ab_test_broadcast_send_starts_its_own_experiment(
        self, _ab_steps: MagicMock, dispatch: MagicMock, _flag: MagicMock
    ) -> None:
        created = self._create([TRIGGER, AB_TEST, EMAIL, SECOND_EMAIL, EXIT], AB_TEST_EDGES, status="active")
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        sent = self.client.post(self._url(created.json()["id"], "/batch_jobs"), {}, format="json")

        assert sent.status_code == status.HTTP_200_OK, sent.json()
        job = HogFlowBatchJob.objects.get(hog_flow_id=created.json()["id"])
        assert job.ab_test is not None
        assert job.ab_test["flag_key"] == f"broadcast-ab-{job.id}"
        assert job.ab_test["mode"] == "split" and job.ab_test["deadline_hours"] == 4
        assert dispatch.call_args.kwargs["ab_test"] == {"mode": "split", "flag_key": f"broadcast-ab-{job.id}"}
        experiment = get_experiment(team=self.team, experiment_id=job.ab_test["experiment_id"])
        assert experiment is not None and not experiment.only_count_matured_users
        assert {"key": "$workflow_batch_run_id", "value": str(job.id), "operator": "exact", "type": "event"} in (
            experiment.exposure_criteria or {}
        )["exposure_config"]["properties"]
        assert (
            FeatureFlag.objects.get(team=self.team, key=job.ab_test["flag_key"]).filters["groups"][0][
                "rollout_percentage"
            ]
            == 0
        )
        assert "experiment_id" not in HogFlow.objects.get(pk=created.json()["id"]).actions[1]["config"]

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_an_ab_test_broadcast_send_that_never_connects_ends_its_experiment(
        self, _ab_steps: MagicMock, dispatch: MagicMock, _flag: MagicMock
    ) -> None:
        dispatch.side_effect = requests.ConnectTimeout()
        created = self._create([TRIGGER, AB_TEST, EMAIL, SECOND_EMAIL, EXIT], AB_TEST_EDGES, status="active")

        sent = self.client.post(self._url(created.json()["id"], "/batch_jobs"), {}, format="json")

        assert sent.status_code != status.HTTP_200_OK
        assert not HogFlowBatchJob.objects.filter(hog_flow_id=created.json()["id"]).exists()
        assert Experiment.objects.get(team=self.team).end_date is not None

    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_an_ab_test_broadcast_keeps_its_goal_window_apart_from_the_deadline(
        self, _ab_steps: MagicMock, _dispatch: MagicMock, _flag: MagicMock
    ) -> None:
        goal = {"events": [{"filters": {"events": [{"id": "signed_up", "name": "signed_up", "type": "events"}]}}]}
        ab_test = {**AB_TEST, "config": {**AB_TEST["config"], "metric": "conversion", "goal": goal}}
        created = self._create([TRIGGER, ab_test, EMAIL, SECOND_EMAIL, EXIT], AB_TEST_EDGES, status="active")
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        sent = self.client.post(self._url(created.json()["id"], "/batch_jobs"), {}, format="json")

        assert sent.status_code == status.HTTP_200_OK, sent.json()
        job = HogFlowBatchJob.objects.get(hog_flow_id=created.json()["id"])
        assert job.ab_test is not None and job.ab_test["deadline_hours"] == 24
        experiment = get_experiment(team=self.team, experiment_id=job.ab_test["experiment_id"])
        assert experiment is not None and (experiment.metrics or [{}])[0]["conversion_window"] == 7

    @parameterized.expand(
        [
            ("engagement capture off", "Capture email engagement events"),
            ("click tracking off", "click tracking off"),
            ("a holdout arm", "holdout arm"),
            ("uneven weights", "weight of 50"),
            ("a key without experiment:write", "experiment:write"),
        ]
    )
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_an_ab_test_broadcast_send_refuses_what_a_test_cannot_run_with(
        self, _name: str, error: str, _ab_steps: MagicMock, dispatch: MagicMock, _flag: MagicMock
    ) -> None:
        ab_test: dict[str, Any] = AB_TEST
        email: dict[str, Any] = SECOND_EMAIL
        headers: dict[str, str] = {}
        if error == "click tracking off":
            email = {**SECOND_EMAIL, "config": {**SECOND_EMAIL["config"], "click_tracking_enabled": False}}
        elif error in ("holdout arm", "weight of 50"):
            challenger = {"holdout": True} if error == "holdout arm" else {"weight": 20}
            arms = [
                {"key": "control", "weight": 100 - challenger.get("weight", 50)},
                {"key": "test", "weight": 50, **challenger},
            ]
            ab_test = {**AB_TEST, "config": {**AB_TEST["config"], "arms": arms}}
        created = self._create([TRIGGER, ab_test, EMAIL, email, EXIT], AB_TEST_EDGES, status="active")
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        if error == "Capture email engagement events":
            TeamWorkflowsConfig.objects.filter(team=self.team).update(capture_workflows_engagement_events=False)
        elif error == "experiment:write":
            key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="workflows only",
                user=self.user,
                secure_value=hash_key_value(key),
                scopes=["hog_flow:write", "person:read"],
            )
            headers = {"authorization": f"Bearer {key}"}

        sent = self.client.post(self._url(created.json()["id"], "/batch_jobs"), {}, format="json", headers=headers)

        assert sent.status_code == status.HTTP_400_BAD_REQUEST, sent.json()
        assert error in str(sent.json())
        assert not HogFlowBatchJob.objects.filter(hog_flow_id=created.json()["id"]).exists()
        assert not Experiment.objects.filter(team=self.team).exists()
        dispatch.assert_not_called()

    @parameterized.expand([("too_few", 99, status.HTTP_400_BAD_REQUEST), ("enough", 100, status.HTTP_200_OK)])
    @patch(
        "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
    )
    @patch("products.workflows.backend.services.ab_test_pilot_gate.pilot_expected_outcomes")
    @patch("products.workflows.backend.services.ab_tests.feature_enabled_or_false", return_value=True)
    def test_a_pilot_send_needs_enough_expected_outcomes_per_arm(
        self,
        _name: str,
        outcomes: int,
        expected: int,
        _ab_steps: MagicMock,
        estimate: MagicMock,
        _dispatch: MagicMock,
        _flag: MagicMock,
    ) -> None:
        estimate.return_value = outcomes
        pilot = {**AB_TEST, "config": {**AB_TEST["config"], "mode": "pilot"}}
        created = self._create([TRIGGER, pilot, EMAIL, SECOND_EMAIL, EXIT], AB_TEST_EDGES, status="active")

        sent = self.client.post(self._url(created.json()["id"], "/batch_jobs"), {}, format="json")

        assert sent.status_code == expected, sent.json()
        assert HogFlowBatchJob.objects.filter(hog_flow_id=created.json()["id"]).exists() == (expected == 200)
        # A new broadcast has no clicks yet, so the estimate reads every broadcast's clicks.
        assert not estimate.call_args.kwargs["series"].get("properties")

    def test_create_with_extra_steps_passes_while_the_flag_is_off(self, flag: MagicMock) -> None:
        flag.return_value = False

        response = self._create([TRIGGER, EMAIL, SECOND_EMAIL, EXIT], TWO_EMAIL_EDGES)

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_a_regular_workflow_can_take_any_shape(self, _flag: MagicMock) -> None:
        response = self._create([TRIGGER, EMAIL, SECOND_EMAIL, EXIT], TWO_EMAIL_EDGES, origin_product=None)

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_a_broadcast_keeps_its_shape_through_update_and_graph_edits(self, _flag: MagicMock) -> None:
        flow = self._stored_broadcast([TRIGGER, EMAIL, EXIT], EDGES)

        self._assert_refused(
            self.client.patch(
                self._url(flow.id),
                {"actions": [TRIGGER, EMAIL, SECOND_EMAIL, EXIT], "edges": TWO_EMAIL_EDGES},
                format="json",
            )
        )
        self._assert_refused(
            self.client.patch(
                self._url(flow.id, "/graph"),
                {"operations": [{"op": "add_action", "action": SECOND_EMAIL, "after": "email_node"}]},
                format="json",
            )
        )
        for trigger_config in (
            {"type": "event", "filters": {"events": [{"id": "$pageview", "type": "events"}]}},
            {"type": "batch", "filters": {"properties": [], "audience_type": "accounts"}},
        ):
            self._assert_refused(
                self.client.patch(
                    self._url(flow.id),
                    {"actions": [{**TRIGGER, "config": trigger_config}, EMAIL, EXIT], "edges": EDGES},
                    format="json",
                )
            )
        renamed = self.client.patch(
            self._url(flow.id),
            {
                "name": "Spring launch",
                "actions": [
                    TRIGGER,
                    {**EMAIL, "name": "Hello"},
                    EXIT,
                ],
                "edges": EDGES,
            },
            format="json",
        )

        assert renamed.status_code == status.HTTP_200_OK, renamed.json()
        flow.refresh_from_db()
        assert flow.name == "Spring launch"
        assert [action["id"] for action in flow.actions] == ["trigger_node", "email_node", "exit_node"]

    def test_a_broadcast_saved_before_the_rule_takes_edits_that_keep_its_steps(self, _flag: MagicMock) -> None:
        flow = self._stored_broadcast([TRIGGER, EMAIL, SECOND_EMAIL, EXIT], TWO_EMAIL_EDGES)
        edited_email = {**SECOND_EMAIL, "name": "Last call"}

        content = self.client.patch(
            self._url(flow.id),
            {"name": "Renamed", "actions": [TRIGGER, EMAIL, edited_email, EXIT], "edges": TWO_EMAIL_EDGES},
            format="json",
        )
        archived = self.client.patch(self._url(flow.id), {"status": "archived"}, format="json")

        assert content.status_code == status.HTTP_200_OK, content.json()
        assert archived.status_code == status.HTTP_200_OK, archived.json()
        flow.refresh_from_db()
        assert (flow.name, flow.status, flow.actions[2]["name"]) == ("Renamed", "archived", "Last call")

    @parameterized.expand([("list", [{"key": "email"}]), ("string", "all")])
    def test_a_broadcast_with_odd_trigger_filters_still_saves(self, _name: str, filters: Any, _flag: MagicMock) -> None:
        trigger = {**TRIGGER, "config": {"type": "batch", "filters": filters}}
        flow = self._stored_broadcast([trigger, EMAIL, EXIT], EDGES)

        response = self.client.patch(self._url(flow.id), {"name": "Renamed"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_a_broadcast_saved_before_the_rule_only_changes_steps_into_the_broadcast_shape(
        self, _flag: MagicMock
    ) -> None:
        flow = self._stored_broadcast([TRIGGER, EMAIL, SECOND_EMAIL, EXIT], TWO_EMAIL_EDGES)
        third = {**EMAIL, "id": "email_3"}

        self._assert_refused(
            self.client.patch(
                self._url(flow.id),
                {
                    "actions": [TRIGGER, EMAIL, SECOND_EMAIL, third, EXIT],
                    "edges": [
                        *TWO_EMAIL_EDGES[:2],
                        {"from": "email_2", "to": "email_3"},
                        {"from": "email_3", "to": "exit_node"},
                    ],
                },
                format="json",
            )
        )
        fixed = self.client.patch(
            self._url(flow.id), {"actions": [TRIGGER, EMAIL, EXIT], "edges": EDGES}, format="json"
        )

        assert fixed.status_code == status.HTTP_200_OK, fixed.json()

    def test_a_staged_draft_cannot_add_steps_to_a_live_broadcast(self, _flag: MagicMock) -> None:
        flow = self._stored_broadcast([TRIGGER, EMAIL, EXIT], EDGES, status="active")

        self._assert_refused(
            self.client.patch(
                self._url(flow.id),
                {"actions": [TRIGGER, EMAIL, SECOND_EMAIL, EXIT], "edges": TWO_EMAIL_EDGES, "stage_draft": True},
                format="json",
            )
        )
        flow.refresh_from_db()
        assert flow.draft is None

    def test_publishing_a_draft_that_adds_steps_is_refused(self, _flag: MagicMock) -> None:
        flow = self._stored_broadcast(
            [TRIGGER, EMAIL, EXIT],
            EDGES,
            status="active",
            draft={"actions": [TRIGGER, EMAIL, SECOND_EMAIL, EXIT], "edges": TWO_EMAIL_EDGES},
        )
        with patch("products.workflows.backend.presentation.views.hog_flow.get_hog_flow_in_flight_count") as count:
            count.return_value = MagicMock(
                status_code=200, json=lambda: {"count": 0, "by_action": {}, "position_unknown": 0}
            )
            preview = self.client.post(self._url(flow.id, "/publish"), {}, format="json")
        assert preview.status_code == status.HTTP_200_OK, preview.json()

        self._assert_refused(
            self.client.post(
                self._url(flow.id, "/publish"),
                {"confirm": True, "confirm_token": preview.json()["confirm_token"]},
                format="json",
            )
        )
        flow.refresh_from_db()
        assert len(flow.actions) == 3

    def test_restoring_a_revision_with_extra_steps_into_the_draft_is_refused(self, _flag: MagicMock) -> None:
        flow = self._stored_broadcast([TRIGGER, EMAIL, EXIT], EDGES)
        HogFlowRevision.objects.unscoped().create(
            team=self.team,
            hog_flow=flow,
            version=1,
            content={"actions": [TRIGGER, EMAIL, SECOND_EMAIL, EXIT], "edges": TWO_EMAIL_EDGES},
        )

        self._assert_refused(self.client.post(self._url(flow.id, "/revisions/1/restore"), {}, format="json"))
        flow.refresh_from_db()
        assert flow.draft is None


JUDGE = "products.workflows.backend.services.broadcast_ab_test_judge"
BATCH_DISPATCH = (
    "products.workflows.backend.models.hog_flow_batch_job.hog_flow_batch_job.create_batch_hog_flow_job_invocation"
)


@patch(BATCH_DISPATCH)
class TestBroadcastABTestReadsAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.broadcast = HogFlow.objects.create(
            team=self.team,
            name="Launch",
            origin_product="broadcasts",
            trigger=TRIGGER["config"],
            actions=[TRIGGER, AB_TEST, EMAIL, SECOND_EMAIL, EXIT],
            edges=AB_TEST_EDGES,
        )

    def _results(
        self, ab_test: dict | None, decision: dict | None = None, job_status: str = "active", headers: Any = None
    ) -> Any:
        job = HogFlowBatchJob.objects.create(
            team=self.team,
            hog_flow=self.broadcast,
            filters={},
            ab_test=ab_test,
            ab_test_decision=decision,
            status=job_status,
        )
        return self.client.get(
            f"/api/projects/{self.team.id}/hog_flows/{self.broadcast.id}/batch_jobs/{job.id}/ab_test/", headers=headers
        )

    @parameterized.expand(
        [
            (
                "split_read_now",
                "split",
                None,
                0.95,
                "active",
                "Variant B is ahead, with a 95% chance to beat variant A.",
            ),
            (
                "split_too_close",
                "split",
                None,
                0.6,
                "active",
                "No clear winner yet: variant B has a 60% chance to beat variant A.",
            ),
            (
                "split_read_failed",
                "split",
                None,
                None,
                "active",
                "The results couldn't be read just now. Try again in a few minutes.",
            ),
            (
                "pilot_judged",
                "pilot",
                {"arm": "control", "reason": "judged", "test_chance_to_win": 0.7},
                0.95,
                "active",
                "Variant B didn't clearly win, so the rest of the audience gets variant A.",
            ),
            (
                "pilot_guardrail_veto",
                "pilot",
                {"arm": "control", "reason": "judged", "test_chance_to_win": 0.97, "test_worse_on_a_guardrail": True},
                0.95,
                "active",
                "Variant B had more bounces or complaints, so the rest of the audience gets variant A.",
            ),
            (
                "pilot_release_lost",
                "pilot",
                {"arm": "test", "reason": "judged", "test_chance_to_win": 0.97},
                0.95,
                "failed",
                "The rest of the audience couldn't be sent an email, so the send failed.",
            ),
        ]
    )
    def test_reads_each_variant_and_a_plain_verdict(
        self, _dispatch, _name, mode, decision, chance, job_status, verdict
    ):
        live = ABTestRead(
            control_samples=1000,
            control_rate=0.04,
            test_samples=1000,
            test_rate=0.05,
            test_chance_to_win=chance,
            test_worse_on_a_guardrail=False,
        )
        frozen = {"samples": {"control": 2000, "test": 2000}, "rates": {"control": 0.02, "test": 0.03}}
        flag = FeatureFlag.objects.create(team=self.team, key="f", created_by=self.user)
        experiment = Experiment.objects.create(team=self.team, name="Launch", feature_flag=flag)
        with patch(f"{JUDGE}.read_ab_test", side_effect=[live if chance else ValueError("no metrics")]):
            response = self._results(
                {
                    "mode": mode,
                    "metric": "clicks",
                    "deadline_hours": 4,
                    "experiment_id": experiment.id,
                    "flag_key": "f",
                },
                {**decision, **frozen} if decision else None,
                job_status,
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        # A judged pilot's counts are frozen, so the report never reads the experiment again.
        expected = (
            {"control": {"samples": 2000, "rate": 0.02}, "test": {"samples": 2000, "rate": 0.03}}
            if decision
            else {"control": {"samples": 1000, "rate": 0.04}, "test": {"samples": 1000, "rate": 0.05}}
            if chance
            else {"control": None, "test": None}
        )
        assert {"control": body["control"], "test": body["test"]} == expected
        assert body["verdict"] == verdict
        assert body["decided_arm"] == (decision or {}).get("arm")

    def test_a_send_without_a_test_has_no_results(self, _dispatch):
        assert self._results(None).status_code == status.HTTP_404_NOT_FOUND

    @parameterized.expand(
        [
            ("results_need_experiment_read", "results", ["hog_flow:read"]),
            ("estimate_needs_person_read", "estimate", ["hog_flow:read", "query:read"]),
            ("estimate_needs_query_read", "estimate", ["hog_flow:read", "person:read"]),
        ]
    )
    def test_a_workflow_only_key_cannot_read_the_test(self, _dispatch, _name, endpoint, scopes):
        key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="workflows only", user=self.user, secure_value=hash_key_value(key), scopes=scopes
        )
        headers = {"authorization": f"Bearer {key}"}
        ab_test = {"mode": "split", "metric": "clicks", "deadline_hours": 4, "experiment_id": 7, "flag_key": "f"}

        response = (
            self._results(ab_test, headers=headers)
            if endpoint == "results"
            else self.client.get(
                f"/api/projects/{self.team.id}/hog_flows/{self.broadcast.id}/ab_test_estimate/", headers=headers
            )
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    @parameterized.expand(
        [
            ("staged_draft", status.HTTP_200_OK, 24),
            ("empty_goal", status.HTTP_400_BAD_REQUEST, None),
            ("goal_without_a_target", status.HTTP_400_BAD_REQUEST, None),
            ("a_broadcast_is_hidden", status.HTTP_403_FORBIDDEN, None),
            ("not_a_broadcast", status.HTTP_404_NOT_FOUND, None),
            ("clicks", status.HTTP_200_OK, 4),
        ]
    )
    def test_estimates_a_pilot_of_the_saved_test(self, _dispatch, name, expected_status, deadline):
        if name == "not_a_broadcast":
            HogFlow.objects.filter(id=self.broadcast.id).update(origin_product=None)
        elif name == "staged_draft":
            # The draft judges on a goal over 24 hours while the published test still judges on clicks.
            goal = {"events": [{"filters": {"events": [{"id": "purchase", "type": "events"}]}}]}
            staged = {**AB_TEST, "config": {**AB_TEST["config"], "metric": "conversion", "goal": goal}}
            HogFlow.objects.filter(id=self.broadcast.id).update(
                draft={"actions": [TRIGGER, staged, EMAIL, SECOND_EMAIL, EXIT]}
            )
        elif name in ("empty_goal", "goal_without_a_target"):
            goal = {"events": []} if name == "empty_goal" else {"events": [{"filters": {}}]}
            empty = {**AB_TEST, "config": {**AB_TEST["config"], "metric": "conversion", "goal": goal}}
            HogFlow.objects.filter(id=self.broadcast.id).update(actions=[TRIGGER, empty, EMAIL, SECOND_EMAIL, EXIT])
        elif name == "a_broadcast_is_hidden":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            hidden = HogFlow.objects.create(team=self.team, name="Hidden", origin_product="broadcasts")
            create_access_control(
                team_id=self.team.id, resource="hog_flow", resource_id=str(hidden.id), access_level="none"
            )
        with patch("products.workflows.backend.services.ab_test_pilot_gate.pilot_expected_outcomes", return_value=80):
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/{self.broadcast.id}/ab_test_estimate/")

        assert response.status_code == expected_status, response.json()
        if deadline:
            assert response.json() == {
                "expected_outcomes_per_arm": 80,
                "required_outcomes_per_arm": 100,
                "deadline_hours": deadline,
            }
