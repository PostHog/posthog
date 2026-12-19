import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from unittest.mock import ANY, patch

from django.test import TestCase, override_settings

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.models import Organization, Team

from products.tasks.backend.logic.services.connection_token import (
    create_sandbox_event_ingest_token,
    reset_sandbox_jwt_key_cache,
)
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.tests.test_api import TEST_RSA_PRIVATE_KEY

from ee.hogai.sandbox import PI_RUNTIME_ERROR_MESSAGE

PROCESS_KILLED = {
    "comm": "bash",
    "signal": "SIGTERM",
    "tree_rss_bytes": 12 * 1024**3,
    "memory_current_bytes": 14 * 1024**3,
    "memory_limit_bytes": 16 * 1024**3,
}


@override_settings(SANDBOX_JWT_PRIVATE_KEY=TEST_RSA_PRIVATE_KEY)
class TestAgentProxyCallback(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_sandbox_jwt_key_cache()
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.task = Task.objects.create(
            team=self.team,
            title="Test Task",
            description="Test Description",
            origin_product=Task.OriginProduct.USER_CREATED,
        )
        self.task_run: TaskRun = self.task.create_run()

    def tearDown(self) -> None:
        reset_sandbox_jwt_key_cache()
        super().tearDown()

    def _url(self, run_id: str | None = None) -> str:
        return f"/internal/tasks/runs/{run_id or self.task_run.id}/agent-proxy-callback/"

    def _token(self, run: TaskRun | None = None) -> str:
        token_run = run or self.task_run
        token_run.state = {**(token_run.state or {}), "sandbox_id": f"sandbox-{token_run.id}"}
        token_run.save(update_fields=["state", "updated_at"])
        return create_sandbox_event_ingest_token(token_run)

    def _body(self, **overrides: Any) -> dict[str, Any]:
        body: dict[str, Any] = {
            "kind": "heartbeat",
            "agent_active": True,
            "task_id": str(self.task.id),
            "team_id": self.team.id,
        }
        body.update(overrides)
        return body

    def _post(self, body: dict[str, Any], token: str | None, run_id: str | None = None, secret: str | None = None):
        kwargs: dict[str, Any] = {"content_type": "application/json"}
        if token is not None:
            kwargs["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        if secret is not None:
            kwargs["HTTP_X_AGENT_PROXY_SECRET"] = secret
        return self.client.post(self._url(run_id), data=json.dumps(body), **kwargs)

    def test_get_method_returns_405(self) -> None:
        response = self.client.get(self._url(), HTTP_AUTHORIZATION=f"Bearer {self._token()}")
        self.assertEqual(response.status_code, 405)

    @override_settings(AGENT_PROXY_CALLBACK_SECRET="proxy-only-secret")
    def test_callback_secret_required_when_configured(self) -> None:
        # A valid ingest JWT without the shared secret is rejected: the JWT is also held by the
        # sandbox, so the secret is what proves the call came from the agent-proxy.
        self.assertEqual(self._post(self._body(), token=self._token()).status_code, 403)
        self.assertEqual(self._post(self._body(), token=self._token(), secret="wrong").status_code, 403)
        # Correct secret passes the gate and reaches body handling (empty body is a 400, not a 403).
        self.assertEqual(self._post({}, token=self._token(), secret="proxy-only-secret").status_code, 400)

    @parameterized.expand(
        [
            ("primary", "new,secret", 400),
            ("primary_fragment", "new", 403),
            ("fallback_after_non_ascii_fallback", "old-secret", 400),
            ("empty_fallback_without_header", None, 403),
            ("non_ascii_secret", "sécret", 403),
        ]
    )
    @override_settings(
        AGENT_PROXY_CALLBACK_SECRET="new,secret",
        AGENT_PROXY_CALLBACK_SECRET_FALLBACKS=["öld-secret", "old-secret", ""],
    )
    def test_callback_secret_with_fallbacks(self, _name: str, sent: str | None, expected_status: int) -> None:
        response = self._post({}, token=self._token(), secret=sent)
        self.assertEqual(response.status_code, expected_status)

    @override_settings(AGENT_PROXY_CALLBACK_SECRET=None, DEBUG=False, TEST=False)
    def test_callback_fails_closed_when_secret_unset_outside_dev(self) -> None:
        # Production with no secret provisioned: the endpoint refuses even a valid ingest JWT
        # rather than letting sandboxes drive side effects directly.
        response = self._post(self._body(), token=self._token())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "Agent-proxy callback secret is not configured")

    @override_settings(AGENT_PROXY_CALLBACK_SECRET=None)
    def test_callback_allows_unset_secret_in_test_mode(self) -> None:
        # Local dev/test has no proxy deployment to share a secret with; the gate stays open so
        # the callback remains exercisable (empty body reaches handling: 400, not 403).
        self.assertEqual(self._post({}, token=self._token()).status_code, 400)

    def test_missing_authorization_returns_401(self) -> None:
        response = self.client.post(self._url(), data=json.dumps(self._body()), content_type="application/json")
        self.assertEqual(response.status_code, 401)

    @parameterized.expand(
        [
            ("no_bearer_prefix", "Token abc"),
            ("empty_bearer", "Bearer "),
            ("garbage_token", "Bearer not-a-jwt"),
        ]
    )
    def test_invalid_authorization_returns_401(self, _name: str, header: str) -> None:
        response = self.client.post(
            self._url(),
            data=json.dumps(self._body()),
            content_type="application/json",
            HTTP_AUTHORIZATION=header,
        )
        self.assertEqual(response.status_code, 401)

    def test_token_run_mismatch_returns_403(self) -> None:
        TaskRun.objects.filter(id=self.task_run.id).update(status=TaskRun.Status.COMPLETED)
        other_run = self.task.create_run()
        response = self._post(self._body(), token=self._token(other_run))
        self.assertEqual(response.status_code, 403)

    def test_body_task_id_mismatch_returns_403(self) -> None:
        response = self._post(self._body(task_id="00000000-0000-0000-0000-000000000000"), token=self._token())
        self.assertEqual(response.status_code, 403)

    def test_body_team_id_mismatch_returns_403(self) -> None:
        response = self._post(self._body(team_id=self.team.id + 999), token=self._token())
        self.assertEqual(response.status_code, 403)

    def test_invalid_body_returns_400(self) -> None:
        response = self._post({"kind": "heartbeat"}, token=self._token())
        self.assertEqual(response.status_code, 400)

    def test_budget_steer_capture_uses_token_identity_and_stable_event_id(self) -> None:
        body = self._body(
            kind="budget_steer",
            agent_active=False,
            sequence=7,
            timestamp="2026-01-01T00:00:06.000Z",
            stage="critical",
            mode="publish",
            delivered=True,
            spent_usd=7,
            cap_usd=10,
            threshold_spent_usd=6.5,
            threshold_at="2026-01-01T00:00:00.000Z",
            delivered_at="2026-01-01T00:00:05.000Z",
            run_id="spoofed-run",
        )
        token = self._token()
        with patch("products.tasks.backend.logic.stream.budget_steer.current_app.send_task") as capture:
            responses = [self._post(body, token=token), self._post(body, token=token)]

        self.assertTrue(all(response.status_code == 200 and response.json()["dispatched"] for response in responses))
        expected = {
            "team_id": self.team.id,
            "event_uuid": str(uuid5(NAMESPACE_URL, f"posthog-task-budget-steer:{self.task_run.id}:7")),
            "timestamp": "2026-01-01T00:00:06+00:00",
            "properties": {
                "team_id": self.team.id,
                "task_id": str(self.task.id),
                "run_id": str(self.task_run.id),
                "stage": "critical",
                "mode": "publish",
                "delivered": True,
                "spent_usd": 7.0,
                "cap_usd": 10.0,
                "threshold_spent_usd": 6.5,
                "threshold_at": "2026-01-01T00:00:00.000Z",
                "delivered_at": "2026-01-01T00:00:05.000Z",
            },
        }
        self.assertEqual([call.kwargs["kwargs"] for call in capture.call_args_list], [expected, expected])

    @parameterized.expand(
        [
            ("missing_sequence", {"sequence": None}),
            ("invalid_stage", {"stage": "other"}),
            ("negative_spend", {"spent_usd": -1}),
        ]
    )
    def test_invalid_budget_steer_is_rejected(self, _name: str, overrides: dict[str, Any]) -> None:
        body = self._body(
            kind="budget_steer",
            agent_active=False,
            sequence=7,
            stage="warn",
            mode="wrap_up",
            delivered=True,
            spent_usd=5,
            cap_usd=10,
        )
        body.update(overrides)
        with patch("products.tasks.backend.logic.stream.budget_steer.current_app.send_task") as capture:
            response = self._post(body, token=self._token())
        self.assertEqual(response.status_code, 400)
        capture.assert_not_called()

    def test_budget_steer_dispatch_failure_can_retry(self) -> None:
        body = self._body(
            kind="budget_steer",
            agent_active=False,
            sequence=7,
            stage="warn",
            mode="wrap_up",
            delivered=True,
            spent_usd=5,
            cap_usd=10,
        )
        with patch(
            "products.tasks.backend.logic.stream.budget_steer.current_app.send_task",
            side_effect=[RuntimeError("down"), None],
        ) as dispatch:
            response = self._post(body, token=self._token())
            retried = self._post(body, token=self._token())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(retried.status_code, 200)
        self.assertTrue(retried.json()["dispatched"])
        self.assertEqual(dispatch.call_args_list[0], dispatch.call_args_list[1])

    @parameterized.expand(
        [
            ("captured", {}, True, 200, 1),
            ("capture_failed", {}, False, 503, 0),
            ("missing_kill", {"process_killed": None}, True, 400, 0),
            ("negative_size", {"process_killed": {"tree_rss_bytes": -1}}, True, 400, 0),
        ]
    )
    def test_process_killed_capture(
        self,
        _name: str,
        overrides: dict[str, Any],
        capture_ok: bool,
        expected_status: int,
        expected_count: int,
    ) -> None:
        killed = dict(PROCESS_KILLED)
        if isinstance(overrides.get("process_killed"), dict):
            killed.update(overrides["process_killed"])
        body = self._body(kind="process_killed", agent_active=False, sequence=5, process_killed=killed)
        if "process_killed" in overrides and overrides["process_killed"] is None:
            del body["process_killed"]
        counter_before = REGISTRY.get_sample_value("posthog_tasks_sandbox_process_killed_notifications_total") or 0.0

        with patch.object(TaskRun, "capture_event", return_value=capture_ok) as capture:
            response = self._post(body, token=self._token())

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(
            REGISTRY.get_sample_value("posthog_tasks_sandbox_process_killed_notifications_total"),
            counter_before + expected_count,
        )
        if expected_status == 400:
            capture.assert_not_called()
            return
        capture.assert_called_once_with(
            "sandbox_process_killed",
            {
                "process_comm": "bash",
                "process_signal": "SIGTERM",
                "process_tree_rss_bytes": 12 * 1024**3,
                "memory_current_bytes": 14 * 1024**3,
                "memory_limit_bytes": 16 * 1024**3,
            },
            event_uuid=str(uuid5(NAMESPACE_URL, f"posthog-task-process-killed:{self.task_run.id}:5")),
        )

    @parameterized.expand([None, False, True])
    def test_heartbeat_dispatches_when_active(self, activity_started: bool | None) -> None:
        body = self._body(kind="heartbeat", agent_active=True)
        if activity_started is not None:
            body["activity_started"] = activity_started
        with patch.object(TaskRun, "heartbeat_workflow") as heartbeat:
            response = self._post(body, token=self._token())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["dispatched"])
        heartbeat.assert_called_once_with(agent_active=True, force=bool(activity_started))

    @parameterized.expand(
        [
            ("live_run", TaskRun.Status.IN_PROGRESS, 0),
            ("completed_run", TaskRun.Status.COMPLETED, 1),
            ("failed_run", TaskRun.Status.FAILED, 1),
            ("cancelled_run", TaskRun.Status.CANCELLED, 1),
        ]
    )
    def test_callback_for_an_ended_run_is_counted_and_still_served(
        self, _name: str, run_status: str, expected_count: int
    ) -> None:
        TaskRun.objects.filter(id=self.task_run.id).update(status=run_status)
        labels = {"surface": "agent_proxy_callback"}
        metric = "posthog_tasks_ended_run_credential_used_total"
        counted_before = REGISTRY.get_sample_value(metric, labels) or 0

        with patch.object(TaskRun, "heartbeat_workflow"):
            response = self._post(self._body(kind="heartbeat", agent_active=True), token=self._token())

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["dispatched"])
        self.assertEqual((REGISTRY.get_sample_value(metric, labels) or 0) - counted_before, expected_count)

    def test_heartbeat_not_dispatched_when_inactive(self) -> None:
        with patch.object(TaskRun, "heartbeat_workflow") as heartbeat:
            response = self._post(self._body(kind="heartbeat", agent_active=False), token=self._token())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["dispatched"])
        heartbeat.assert_not_called()

    @parameterized.expand(
        [
            ("command_dispatched", False, "agent_command_dispatched"),
            ("agent_activity", True, "agent_activity_observed"),
        ]
    )
    def test_boot_milestone_dispatches(self, kind: str, agent_active: bool, milestone: str) -> None:
        with patch.object(TaskRun, "signal_agent_boot_milestone", return_value=True) as signal_milestone:
            response = self._post(
                self._body(kind=kind, agent_active=agent_active),
                token=self._token(),
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["dispatched"])
        signal_milestone.assert_called_once_with(milestone)

    @parameterized.expand([("omitted", None), ("completed", True), ("idle_resume", False)])
    def test_awaiting_input_dispatches_for_interactive_run(self, _name: str, turn_completed: bool | None) -> None:
        TaskRun.objects.filter(id=self.task_run.id).update(status=TaskRun.Status.COMPLETED)
        run = self.task.create_run(mode="interactive")
        body = self._body(kind="awaiting_input", agent_active=False)
        if turn_completed is not None:
            body["turn_completed"] = turn_completed
        metric = "posthog_tasks_turn_completed_suppressed_total"
        labels = {"reason": "idle_resume"}
        suppressed_before = REGISTRY.get_sample_value(metric, labels) or 0
        with (
            patch("products.tasks.backend.push_dispatcher.notify_task_run_turn_completed") as notify,
            patch.object(TaskRun, "signal_agent_turn_completed") as signal_turn_completed,
        ):
            response = self._post(
                body,
                token=self._token(run),
                run_id=str(run.id),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["dispatched"], turn_completed is not False)
        signal_turn_completed.assert_called_once()
        if turn_completed is False:
            notify.assert_not_called()
        else:
            notify.assert_called_once()
        self.assertEqual(
            (REGISTRY.get_sample_value(metric, labels) or 0) - suppressed_before,
            int(turn_completed is False),
        )

    @parameterized.expand([("omitted", None, False), ("succeeded", True, True), ("not_succeeded", False, False)])
    def test_awaiting_input_signals_turn_end_but_skips_push_for_background_run(
        self, _name: str, turn_succeeded: bool | None, expected_succeeded: bool
    ) -> None:
        body = self._body(kind="awaiting_input", agent_active=False)
        if turn_succeeded is not None:
            body["turn_succeeded"] = turn_succeeded
        with (
            patch("products.tasks.backend.push_dispatcher.notify_task_run_turn_completed") as notify,
            patch.object(TaskRun, "signal_agent_turn_completed") as signal_turn_completed,
        ):
            response = self._post(body, token=self._token())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["dispatched"])
        notify.assert_not_called()
        signal_turn_completed.assert_called_once_with(succeeded=expected_succeeded)

    @parameterized.expand([("interactive", True), ("background", False)])
    def test_permission_requested_pushes_only_for_interactive_run(self, mode: str, expect_push: bool) -> None:
        TaskRun.objects.filter(id=self.task_run.id).update(status=TaskRun.Status.COMPLETED)
        run = self.task.create_run(mode=mode)
        body = self._body(kind="permission_requested", agent_active=False, sequence=3, request_id="request-1")
        with patch(
            "products.tasks.backend.push_dispatcher.notify_task_run_awaiting_input", return_value=True
        ) as notify:
            response = self._post(body, token=self._token(run), run_id=str(run.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["dispatched"], expect_push)
        self.assertEqual(notify.call_count, int(expect_push))
        if expect_push:
            notify.assert_called_once_with(run, on_enqueued=ANY)

    def test_turn_failed_signals_workflow_completion_as_failed(self) -> None:
        with patch(
            "products.tasks.backend.agent_proxy_callback.signal_workflow_completion"
        ) as signal_workflow_completion:
            response = self._post(self._body(kind="turn_failed", agent_active=False), token=self._token())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["dispatched"])
        signal_workflow_completion.assert_called_once_with(
            str(self.task_run.id), "failed", PI_RUNTIME_ERROR_MESSAGE, "pi_runtime_error"
        )

    @parameterized.expand(
        [
            ("heartbeat", {"agent_active": True}),
            ("command_dispatched", {"agent_active": False}),
            ("agent_activity", {"agent_active": True}),
            ("awaiting_input", {"agent_active": False}),
            ("permission_requested", {"agent_active": False}),
            ("turn_failed", {"agent_active": False}),
            ("process_killed", {"agent_active": False, "sequence": 5, "process_killed": PROCESS_KILLED}),
        ]
    )
    def test_unknown_run_returns_200_not_dispatched(self, kind: str, overrides: dict[str, Any]) -> None:
        TaskRun.objects.filter(id=self.task_run.id).update(status=TaskRun.Status.COMPLETED)
        run = self.task.create_run()
        run_id = str(run.id)
        token = self._token(run)
        TaskRun.objects.filter(id=run_id).delete()
        with patch(
            "products.tasks.backend.agent_proxy_callback.signal_workflow_completion"
        ) as signal_workflow_completion:
            response = self._post(self._body(kind=kind, **overrides), token=token, run_id=run_id)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["dispatched"])
        signal_workflow_completion.assert_not_called()

    @parameterized.expand(
        [
            ("heartbeat", {"agent_active": True}, "heartbeat_workflow", 200),
            (
                "process_killed",
                {"agent_active": False, "sequence": 5, "process_killed": PROCESS_KILLED},
                "capture_event",
                503,
            ),
        ]
    )
    def test_handler_exception_is_logged_not_raised(
        self, kind: str, overrides: dict[str, Any], method: str, expected_status: int
    ) -> None:
        with patch.object(TaskRun, method, side_effect=RuntimeError("down")):
            response = self._post(self._body(kind=kind, **overrides), token=self._token())
        self.assertEqual(response.status_code, expected_status)
        self.assertFalse(response.json()["dispatched"])
