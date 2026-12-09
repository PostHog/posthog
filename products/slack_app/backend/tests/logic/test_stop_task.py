from unittest.mock import MagicMock, patch

from django.apps import apps
from django.test import TestCase

from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.logic.stop_task import (
    ALREADY_FINISHED,
    NO_ACCESS,
    NOTHING_TO_STOP,
    STOP_FAILED,
    stop_thread_task,
    stopped_note,
)
from products.slack_app.backend.models import SlackThreadTaskMapping


class TestStopThreadTask(TestCase):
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

    def _payload(self, thread_ts: str = "111.1") -> dict:
        return {
            "type": "block_actions",
            "user": {"id": "U_ALICE"},
            "team": {"id": "T_SLACK"},
            "channel": {"id": "C_THREAD"},
            "message": {"ts": "222.1", "thread_ts": thread_ts},
            "actions": [
                {
                    "action_id": "slack_app_fork_thread",
                    "selected_option": {"value": f'{{"integration_id": {self.integration.id}, "target": "stop"}}'},
                }
            ],
        }

    def _run(self, payload: dict, *, clicker: User | None = None, flag: bool = True, agent_answer=True):
        slack = MagicMock()
        cancel = MagicMock(return_value=MagicMock(success=agent_answer))
        if isinstance(agent_answer, Exception):
            cancel.side_effect = agent_answer
        clicker = clicker or self.user
        with (
            patch("posthog.models.integration.SlackIntegration", return_value=slack),
            patch("products.slack_app.backend.feature_flags.is_slack_app_stop_button_enabled", return_value=flag),
            patch("products.slack_app.backend.analytics.capture_slack_event") as capture,
            patch("products.slack_app.backend.api._post_slack_user_ephemeral") as ephemeral,
            patch("products.slack_app.backend.api.resolve_posthog_user_from_event", return_value=clicker),
            patch("products.slack_app.backend.api.get_slack_email_for_user", return_value=clicker.email),
            patch("products.tasks.backend.facade.api.create_sandbox_connection_token", return_value="token") as mint,
            patch("products.tasks.backend.facade.api.send_cancel", cancel),
        ):
            stop_thread_task(payload)
        self.captured = [c.kwargs["outcome"] for c in capture.call_args_list]
        self.ephemerals = [c.args[4] for c in ephemeral.call_args_list]
        self.mint = mint
        return slack, cancel

    def test_a_stop_interrupts_the_threads_run_as_the_clicker_and_tells_the_thread(self):
        slack, cancel = self._run(self._payload())

        self.mint.assert_called_once_with(self.run.id, self.user.id, "alice-distinct-id")
        cancel.assert_called_once_with(self.run.id, auth_token="token")
        slack.client.chat_postMessage.assert_called_once_with(
            channel="C_THREAD", thread_ts="111.1", text=stopped_note("U_ALICE")
        )
        assert self.ephemerals == []
        assert self.captured == ["stopped"]

    @parameterized.expand(
        [
            ("agent_refused", False),
            ("sandbox_unreachable", RuntimeError("connection refused")),
        ]
    )
    def test_a_stop_the_agent_does_not_take_tells_only_the_clicker(self, _name, agent_answer):
        slack, _cancel = self._run(self._payload(), agent_answer=agent_answer)

        slack.client.chat_postMessage.assert_not_called()
        assert self.ephemerals == [STOP_FAILED]
        assert self.captured == ["failed"]

    def test_a_finished_run_is_not_sent_a_cancel(self):
        TaskRun = apps.get_model("tasks", "TaskRun")
        TaskRun.objects.filter(id=self.run.id).update(status=TaskRun.Status.COMPLETED)

        slack, cancel = self._run(self._payload())

        cancel.assert_not_called()
        slack.client.chat_postMessage.assert_not_called()
        assert self.ephemerals == [ALREADY_FINISHED]

    def test_a_reader_from_another_project_on_the_same_workspace_cannot_stop_the_task(self):
        other_org = Organization.objects.create(name="Other")
        other_team = Team.objects.create(organization=other_org, name="OtherTeam")
        Integration.objects.create(team=other_team, kind="slack", integration_id="T_SLACK", config={})
        outsider = User.objects.create(email="mallory@test.com")
        OrganizationMembership.objects.create(organization=other_org, user=outsider)

        slack, cancel = self._run(self._payload(), clicker=outsider)

        cancel.assert_not_called()
        slack.client.chat_postMessage.assert_not_called()
        assert self.ephemerals == [NO_ACCESS]
        assert self.captured == ["no_access"]

    def test_a_thread_with_no_task_has_nothing_to_stop(self):
        _slack, cancel = self._run(self._payload(thread_ts="999.9"))

        cancel.assert_not_called()
        assert self.ephemerals == [NOTHING_TO_STOP]

    def test_flag_off_stays_silent(self):
        slack, cancel = self._run(self._payload(), flag=False)

        cancel.assert_not_called()
        slack.client.chat_postMessage.assert_not_called()
        assert self.ephemerals == []
