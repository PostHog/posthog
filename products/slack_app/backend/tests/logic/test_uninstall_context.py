from datetime import timedelta

from django.apps import apps
from django.test import TestCase
from django.utils import timezone

from posthog.models.integration import Integration
from posthog.models.organization import Organization
from posthog.models.team.team import Team

from products.slack_app.backend.logic.uninstall_context import UninstallContext, uninstall_context
from products.slack_app.backend.models import SlackDailyFocus, SlackSettings, SlackThreadTaskMapping
from products.slack_app.backend.services.workspace_integrations import workspace_integrations

WORKSPACE = "T_GONE"
OTHER_WORKSPACE = "T_STAYS"


class TestUninstallContext(TestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=self.organization, name="Team")
        self.now = timezone.now()
        self.integration = self._integration(WORKSPACE, age=timedelta(days=40, hours=1))
        self.other_integration = self._integration(OTHER_WORKSPACE, age=timedelta(days=400))

    def _integration(self, slack_team_id: str, age: timedelta) -> Integration:
        integration = Integration.objects.create(
            team=self.team, kind="slack", integration_id=slack_team_id, sensitive_config={"access_token": "xoxb-x"}
        )
        Integration.objects.filter(id=integration.id).update(created_at=self.now - age)
        return integration

    def _thread(self, integration: Integration, thread_ts: str, slack_user_id: str, age: timedelta) -> None:
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(team=self.team, title="t")
        mapping = SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=integration,
            slack_workspace_id=integration.integration_id,
            channel="C1",
            thread_ts=thread_ts,
            task=task,
            task_run=TaskRun.objects.create(team=self.team, task=task),
            mentioning_slack_user_id=slack_user_id,
        )
        SlackThreadTaskMapping.objects.filter(id=mapping.id).update(created_at=self.now - age)

    def _daily_focus(self, slack_user_id: str, *, on: bool, sent: bool) -> None:
        SlackDailyFocus.objects.for_team(self.team.id).create(
            team=self.team,
            slack_workspace_id=WORKSPACE,
            slack_user_id=slack_user_id,
            integration_id=self.integration.id,
            next_run_at=self.now + timedelta(hours=1) if on else None,
            sent_at=self.now - timedelta(days=1) if sent else None,
        )

    def _context(self) -> UninstallContext:
        return uninstall_context(WORKSPACE, workspace_integrations(WORKSPACE))

    def test_reads_only_the_uninstalled_workspace(self) -> None:
        self.organization.available_product_features = [{"key": "surveys_styling", "name": "Surveys styling"}]
        self.organization.save()
        self._thread(self.integration, "1.1", "U1", timedelta(days=10))
        self._thread(self.integration, "2.1", "U1", timedelta(days=5))
        self._thread(self.integration, "3.1", "U2", timedelta(days=3, hours=1))
        self._thread(self.other_integration, "4.1", "U9", timedelta(hours=1))

        shown_at = (self.now - timedelta(days=2)).isoformat()
        SlackSettings.objects.create(slack_workspace_id=WORKSPACE, slack_user_id=None, channel_welcome_mode="inviter")
        SlackSettings.objects.create(
            slack_workspace_id=WORKSPACE,
            slack_user_id="U1",
            untagged_question_mode="auto",
            untagged_followup_mode="auto",
            thread_join_mode="ask_per_person",
            onboarding={
                "channel": "D1",
                "root_ts": "1.0",
                "completed_at": shown_at,
                "reminded_at": shown_at,
                "work_focus_at": shown_at,
            },
            feature_tips={"shown": {"fork": {"first_shown_at": shown_at, "times_shown": 2}}},
        )
        SlackSettings.objects.create(
            slack_workspace_id=WORKSPACE,
            slack_user_id="U2",
            untagged_question_mode="never",
            thread_join_mode="retired_mode",
            onboarding={"channel": "D2", "root_ts": "2.0"},
            feature_tips={
                "shown": {"fork": {"first_shown_at": shown_at}},
                "interview_invited_at": shown_at,
            },
        )
        SlackSettings.objects.create(
            slack_workspace_id=WORKSPACE, slack_user_id="U3", thread_join_mode="allow", onboarding={"channel": "D3"}
        )
        SlackSettings.objects.create(
            slack_workspace_id=OTHER_WORKSPACE,
            slack_user_id="U1",
            untagged_question_mode="auto",
            onboarding={"channel": "D9", "root_ts": "9.0", "reminded_at": shown_at},
        )
        self._daily_focus("U1", on=True, sent=True)
        self._daily_focus("U2", on=False, sent=True)
        self._daily_focus("U3", on=False, sent=False)

        assert self._context() == UninstallContext(
            days_since_install=40,
            mention_thread_count=3,
            mentioning_user_count=2,
            days_since_last_mention_thread=3,
            unprompted_answers_auto_user_count=1,
            unprompted_answers_off_user_count=1,
            untagged_followup_auto_user_count=1,
            thread_join_restricted_user_count=2,
            channel_welcome_mode="inviter",
            onboarding_dm_user_count=2,
            onboarding_completed_user_count=1,
            onboarding_reminder_user_count=1,
            work_focus_dm_user_count=1,
            daily_focus_on_user_count=1,
            daily_focus_sent_user_count=2,
            feature_tips_shown_count=3,
            interview_invited_user_count=1,
            plan_tier="paid",
        )

    def test_workspace_that_never_used_the_app_reads_as_defaults(self) -> None:
        assert self._context() == UninstallContext(
            days_since_install=40,
            mention_thread_count=0,
            mentioning_user_count=0,
            days_since_last_mention_thread=None,
            unprompted_answers_auto_user_count=0,
            unprompted_answers_off_user_count=0,
            untagged_followup_auto_user_count=0,
            thread_join_restricted_user_count=0,
            channel_welcome_mode="channel",
            onboarding_dm_user_count=0,
            onboarding_completed_user_count=0,
            onboarding_reminder_user_count=0,
            work_focus_dm_user_count=0,
            daily_focus_on_user_count=0,
            daily_focus_sent_user_count=0,
            feature_tips_shown_count=0,
            interview_invited_user_count=0,
            plan_tier="free",
        )
