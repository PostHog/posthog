import json

from unittest.mock import MagicMock, patch

from django.apps import apps
from django.test import SimpleTestCase, TestCase

from parameterized import parameterized
from rest_framework.test import APIClient

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.logic.stop_task import (
    ALREADY_FINISHED,
    NO_ACCESS,
    STOP_FAILED,
    stop_agent_in_thread,
    stopped_note,
)
from products.slack_app.backend.models import SlackThreadTaskMapping
from products.slack_app.backend.services.agent_sessions import set_agent_session_status
from products.slack_app.backend.tests.helpers import sign_slack_request


class TestStopAgentInThread(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="TestOrg")
        self.team = Team.objects.create(organization=self.org, name="TestTeam")
        self.user = User.objects.create(email="alice@test.com", distinct_id="alice-distinct-id")
        OrganizationMembership.objects.create(organization=self.org, user=self.user)
        self.integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T_SLACK", config={})
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        self.task = Task.objects.create(
            team=self.team,
            title="Fix the export",
            description="desc",
            origin_product=Task.OriginProduct.SLACK,
            created_by=self.user,
        )
        self.run = TaskRun.objects.create(task=self.task, team=self.team, status=TaskRun.Status.IN_PROGRESS)
        SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=self.integration,
            slack_workspace_id="T_SLACK",
            channel="C_THREAD",
            thread_ts="111.1",
            task=self.task,
            task_run=self.run,
            mentioning_slack_user_id="U_ALICE",
        )

    def _run(self, *, clicker: User | None = None, agent_answer=True):
        slack = MagicMock()
        cancel = MagicMock(return_value=MagicMock(success=agent_answer))
        if isinstance(agent_answer, Exception):
            cancel.side_effect = agent_answer
        clicker = clicker or self.user
        with (
            patch("posthog.models.integration.SlackIntegration", return_value=slack),
            patch("products.slack_app.backend.services.agent_sessions.SlackIntegration", return_value=slack),
            patch("products.slack_app.backend.analytics.capture_slack_event") as capture,
            patch("products.slack_app.backend.api._post_slack_user_ephemeral") as ephemeral,
            patch("products.slack_app.backend.api.resolve_posthog_user_from_event", return_value=clicker),
            patch("products.slack_app.backend.api.get_slack_email_for_user", return_value=clicker.email),
            patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token") as mint,
            patch("products.tasks.backend.facade.api.send_cancel", cancel),
        ):
            stop_agent_in_thread(
                slack_team_id="T_SLACK", channel="C_THREAD", thread_ts="111.1", slack_user_id="U_ALICE"
            )
        self.captured = [c.kwargs["outcome"] for c in capture.call_args_list]
        self.ephemerals = [c.args[4] for c in ephemeral.call_args_list]
        self.session_statuses = [c.kwargs["status"] for c in slack.client.agents_sessions_setStatus.call_args_list]
        self.mint = mint
        return slack, cancel

    def test_a_stop_interrupts_the_threads_run_as_the_clicker_and_tells_the_thread(self):
        slack, cancel = self._run()

        self.mint.assert_called_once_with(self.run.id, self.user.id, "alice-distinct-id")
        cancel.assert_called_once_with(self.run.id, auth_token="token")
        slack.client.chat_postMessage.assert_called_once_with(
            channel="C_THREAD", thread_ts="111.1", text=stopped_note("U_ALICE")
        )
        # Slack leaves the session `processing` after a click, so the spinner would stay without this.
        assert self.session_statuses == ["active"]
        assert self.ephemerals == []
        assert self.captured == ["stopped"]

    @parameterized.expand(
        [
            ("agent_refused", False),
            ("sandbox_unreachable", RuntimeError("connection refused")),
        ]
    )
    def test_a_stop_the_agent_does_not_take_keeps_the_session_working(self, _name, agent_answer):
        slack, _cancel = self._run(agent_answer=agent_answer)

        slack.client.chat_postMessage.assert_not_called()
        assert self.session_statuses == []
        assert self.ephemerals == [STOP_FAILED]
        assert self.captured == ["failed"]

    def test_a_finished_run_is_not_sent_a_cancel(self):
        TaskRun = apps.get_model("tasks", "TaskRun")
        TaskRun.objects.filter(id=self.run.id).update(status=TaskRun.Status.COMPLETED)

        slack, cancel = self._run()

        cancel.assert_not_called()
        slack.client.chat_postMessage.assert_not_called()
        assert self.session_statuses == ["active"]
        assert self.ephemerals == [ALREADY_FINISHED]

    def test_a_reader_from_another_project_on_the_same_workspace_cannot_stop_the_agent(self):
        other_org = Organization.objects.create(name="Other")
        other_team = Team.objects.create(organization=other_org, name="OtherTeam")
        Integration.objects.create(team=other_team, kind="slack", integration_id="T_SLACK", config={})
        outsider = User.objects.create(email="mallory@test.com")
        OrganizationMembership.objects.create(organization=other_org, user=outsider)

        slack, cancel = self._run(clicker=outsider)

        cancel.assert_not_called()
        slack.client.chat_postMessage.assert_not_called()
        assert self.session_statuses == []
        assert self.ephemerals == [NO_ACCESS]
        assert self.captured == ["no_access"]


class TestAgentSessionStoppedEvent(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.signing_secret = "posthog-code-test-secret"
        org = Organization.objects.create(name="TestOrg")
        team = Team.objects.create(organization=org, name="TestTeam")
        user = User.objects.create(email="alice@test.com")
        integration = Integration.objects.create(team=team, kind="slack", integration_id="T_SLACK", config={})
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(
            team=team, title="t", description="d", origin_product=Task.OriginProduct.SLACK, created_by=user
        )
        SlackThreadTaskMapping.objects.create(
            team=team,
            integration=integration,
            slack_workspace_id="T_SLACK",
            channel="C_THREAD",
            thread_ts="111.1",
            task=task,
            task_run=TaskRun.objects.create(task=task, team=team, status=TaskRun.Status.IN_PROGRESS),
            mentioning_slack_user_id="U_ALICE",
        )

    def _post(self, thread_ts: str):
        body = json.dumps(
            {
                "type": "event_callback",
                "team_id": "T_SLACK",
                "event_id": f"Ev_{thread_ts}",
                "event": {
                    "type": "agent_session_stopped",
                    "channel": "C_THREAD",
                    "thread_ts": thread_ts,
                    "user": "U_ALICE",
                    "streaming_message_ts": [],
                    "event_ts": "222.2",
                },
            }
        ).encode()
        signed = sign_slack_request(body, self.signing_secret)
        return self.client.post(
            "/slack/event-callback/",
            data=body,
            content_type="application/json",
            HTTP_X_SLACK_SIGNATURE=signed.signature,
            HTTP_X_SLACK_REQUEST_TIMESTAMP=signed.timestamp,
        )

    @parameterized.expand([("thread_with_a_local_task", "111.1", True), ("thread_without_one", "999.9", False)])
    @patch("products.slack_app.backend.api.SlackIntegration.slack_config")
    @patch("products.slack_app.backend.tasks.stop_slack_agent_session.delay")
    def test_a_click_is_queued_only_where_the_threads_task_lives(
        self, _name, thread_ts, queued, mock_delay, mock_config
    ):
        mock_config.return_value = {"SLACK_APP_SIGNING_SECRET": self.signing_secret}

        response = self._post(thread_ts)

        assert response.status_code == 202
        if queued:
            mock_delay.assert_called_once_with(
                slack_team_id="T_SLACK", channel="C_THREAD", thread_ts="111.1", slack_user_id="U_ALICE"
            )
        else:
            mock_delay.assert_not_called()


class TestAgentSessionGate(SimpleTestCase):
    @parameterized.expand(
        [
            ("in_the_rollout", True, True, ["processing"]),
            ("outside_the_rollout", False, True, []),
            ("a_stop_outside_the_rollout", False, False, ["processing"]),
        ]
    )
    def test_sessions_reach_only_the_rollout_unless_a_stop_proves_one_exists(
        self, _name, enabled, only_if_enabled, statuses
    ):
        slack = MagicMock()
        with (
            patch("products.slack_app.backend.services.agent_sessions.SlackIntegration", return_value=slack),
            patch(
                "products.slack_app.backend.services.agent_sessions.is_slack_app_stop_button_enabled",
                return_value=enabled,
            ),
        ):
            set_agent_session_status(MagicMock(), "C1", "1.1", "processing", only_if_enabled=only_if_enabled)

        assert [c.kwargs["status"] for c in slack.client.agents_sessions_setStatus.call_args_list] == statuses
