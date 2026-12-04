from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.models import OrganizationMembership, Team, User
from posthog.models.instance_setting import override_instance_config
from posthog.test.fixtures import create_app_metric2

from products.notifications.backend.facade.api import create_notification
from products.notifications.backend.facade.contracts import NotificationData
from products.notifications.backend.facade.testing import stored_notifications_for_team
from products.workflows.backend.facade.api import report_messaging_failure
from products.workflows.backend.facade.contracts import MessagingFailure
from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models import (
    HogFlow,
    MessagingFailureDigestEntry,
    MessagingNotice,
    MessagingNoticeEpisode,
)
from products.workflows.backend.services import messaging_failure_notices
from products.workflows.backend.services.messaging_failure_notices import MESSAGING_FAILURE_NOTICES_FLAG
from products.workflows.backend.services.workflow_failing_sweep import (
    FlowRuns,
    SweepReportsFailed,
    failure_signature,
    is_failing,
    is_still_failing,
    sweep_failing_workflows,
)


class TestFailingRule(SimpleTestCase):
    @parameterized.expand(
        [
            ("ten failed runs, half of all runs", 10, 20, True),
            ("nine failed runs", 9, 9, False),
            ("ten failed runs, under half of all runs", 10, 21, False),
        ]
    )
    def test_a_workflow_fails_at_ten_failed_runs_and_half_of_all_runs(
        self, _name: str, failed: int, total: int, expected: bool
    ) -> None:
        assert is_failing(FlowRuns(team_id=1, flow_id="flow", failed=failed, total=total)) is expected

    @parameterized.expand(
        [
            ("just under the bar", 9, 19, True),
            ("five failed runs, a quarter of all runs", 5, 20, True),
            ("four failed runs", 4, 4, False),
            ("five failed runs, under a quarter of all runs", 5, 21, False),
        ]
    )
    def test_an_open_failure_recovers_only_well_below_the_bar(
        self, _name: str, failed: int, total: int, expected: bool
    ) -> None:
        assert is_still_failing(FlowRuns(team_id=1, flow_id="flow", failed=failed, total=total)) is expected

    def test_the_signature_lists_the_failing_steps_in_order_without_stray_failures(self) -> None:
        assert failure_signature({"step_b": 6, "step_a": 12, "stray": 1}, failed_runs=20) == "step_a,step_b"


class TestWorkflowFailingSweep(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        evaluate = posthoganalytics.feature_enabled
        self.enterContext(
            patch(
                "posthoganalytics.feature_enabled",
                side_effect=lambda key, *args, **kwargs: (
                    True
                    if key in (MESSAGING_FAILURE_NOTICES_FLAG, "real-time-notifications")
                    else evaluate(key, *args, **kwargs)
                ),
            )
        )
        User.objects.create_and_join(
            self.organization, "admin@example.com", "password", level=OrganizationMembership.Level.ADMIN
        )
        self.enterContext(override_instance_config("MESSAGING_FAILURE_SWEEP_ENABLED", True))

    def flow(
        self,
        name: str,
        status: str = HogFlow.State.ACTIVE,
        team: Team | None = None,
        actions: list | None = None,
        edges: list | None = None,
    ) -> HogFlow:
        return HogFlow.objects.create(
            team=team or self.team,
            name=name,
            actions=actions or [],
            edges=edges or [],
            status=status,
            created_by=self.user,
        )

    def metric(self, flow: HogFlow, metric_name: str, count: int, step: str = "", hours_ago: float = 1) -> None:
        create_app_metric2(
            team_id=flow.team_id,
            app_source="hog_flow",
            app_source_id=str(flow.id),
            instance_id=step,
            metric_kind="failure" if metric_name == "failed" else "success",
            metric_name=metric_name,
            count=count,
            timestamp=timezone.now() - timedelta(hours=hours_ago),
        )

    def open_episodes(self) -> dict[str, str]:
        return dict(
            MessagingNoticeEpisode.objects.for_team(self.team.id)
            .filter(closed_at__isnull=True)
            .values_list("resource_id", "signature")
        )

    def test_reports_failing_workflows_once_and_closes_recovered_ones(self) -> None:
        failing = self.flow("Welcome")
        self.metric(failing, "failed", 12)
        self.metric(failing, "succeeded", 8)
        self.metric(failing, "failed", 12, step="send_email")
        self.metric(failing, "failed", 1, step="delay")
        draft = self.flow("Draft", status=HogFlow.State.DRAFT)
        self.metric(draft, "failed", 20)
        steps_only = self.flow("Continues on error")
        self.metric(steps_only, "succeeded", 20)
        self.metric(steps_only, "failed", 20, step="webhook")
        recovered = self.flow("Recovered")
        self.metric(recovered, "failed", 4)
        hovering = self.flow("Hovering")
        self.metric(hovering, "failed", 9)
        for flow in (recovered, hovering):
            MessagingNoticeEpisode.objects.for_team(self.team.id).create(
                team_id=self.team.id, kind=MessagingFailureKind.WORKFLOW_FAILING, resource_id=str(flow.id)
            )

        first = sweep_failing_workflows(timezone.now())
        second = sweep_failing_workflows(timezone.now())

        assert (first.failing, first.recovered, second.failing, second.recovered) == (1, 1, 1, 0)
        assert self.open_episodes() == {str(failing.id): "send_email", str(hovering.id): ""}
        assert MessagingNotice.objects.for_team(self.team.id).filter(resource_id=str(failing.id)).count() == 1
        bells = [n for n in stored_notifications_for_team(self.team.id) if n.resource_id == str(failing.id)]
        assert [bell.title for bell in bells] == ["Workflow 'Welcome' is failing"]
        assert bells[0].source_url == f"/project/{self.team.id}/workflows/{failing.id}/invocations"

    def test_with_the_instance_setting_off_the_sweep_queries_nothing(self) -> None:
        self.metric(self.flow("Welcome"), "failed", 12)

        with (
            override_instance_config("MESSAGING_FAILURE_SWEEP_ENABLED", False),
            patch("products.workflows.backend.services.workflow_failing_sweep.sync_execute") as clickhouse,
        ):
            result = sweep_failing_workflows(timezone.now())

        assert (result.failing, result.recovered) == (0, 0)
        clickhouse.assert_not_called()
        assert self.open_episodes() == {}

    @parameterized.expand(
        [
            ("a webhook the run continues past", "function", 0, 1),
            ("a wait whose cohort lookup ends the run", "wait_until_condition", 8, 2),
        ]
    )
    def test_a_step_error_changes_the_notice_only_when_it_can_end_the_run(
        self, _name: str, step_type: str, failed_runs: int, notices: int
    ) -> None:
        flow = self.flow(
            "Welcome",
            actions=[
                {"id": "send_email", "type": "function_email", "on_error": "abort"},
                {"id": "second_step", "type": step_type},
                {"id": "exit", "type": "exit"},
            ],
            edges=[
                {"from": "send_email", "to": "second_step", "type": "continue"},
                {"from": "second_step", "to": "exit", "type": "continue"},
            ],
        )
        self.metric(flow, "failed", 12)
        self.metric(flow, "succeeded", 8)
        self.metric(flow, "failed", 12, step="send_email")
        sweep_failing_workflows(timezone.now())

        self.metric(flow, "failed", 8, step="second_step")
        if failed_runs:
            self.metric(flow, "failed", failed_runs)
        sweep_failing_workflows(timezone.now())

        assert MessagingNotice.objects.for_team(self.team.id).filter(resource_id=str(flow.id)).count() == notices
        assert len(stored_notifications_for_team(self.team.id)) == notices

    def test_a_workflow_in_a_child_environment_stays_open_while_it_keeps_failing(self) -> None:
        environment = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        failing = self.flow("Welcome", team=environment)
        self.metric(failing, "failed", 12)

        first = sweep_failing_workflows(timezone.now())
        second = sweep_failing_workflows(timezone.now())

        assert (first.recovered, second.recovered) == (0, 0)
        assert MessagingNotice.objects.for_team(self.team.id).filter(resource_id=str(failing.id)).count() == 1
        links = {
            urlsplit(entry.fix_url).path
            for entry in MessagingFailureDigestEntry.objects.unscoped().filter(episode__resource_id=str(failing.id))
        }
        assert links == {f"/project/{environment.id}/workflows/{failing.id}/invocations"}

    def test_a_recovery_from_an_older_sweep_does_not_hide_a_newer_failure(self) -> None:
        flow = self.flow("Relapsed")
        with time_machine.travel("2026-12-03T08:00:00Z", tick=False):
            MessagingNoticeEpisode.objects.for_team(self.team.id).create(
                team_id=self.team.id, kind=MessagingFailureKind.WORKFLOW_FAILING, resource_id=str(flow.id)
            )
        with time_machine.travel("2026-12-03T10:30:00Z", tick=False):
            older = sweep_failing_workflows(datetime(2026, 12, 3, 9, 0, tzinfo=UTC))
            newer_report = report_messaging_failure(
                MessagingFailure(
                    team_id=self.team.id,
                    kind=MessagingFailureKind.WORKFLOW_FAILING,
                    resource_id=str(flow.id),
                    resource_name="Relapsed",
                    signature="send_email",
                    failed=12,
                    total=20,
                    window_hours=24,
                    fix_url=f"https://app.example.com/project/{self.team.id}/workflows/{flow.id}/invocations",
                    creator_user_id=self.user.id,
                    observed_at=datetime(2026, 12, 3, 10, 0, tzinfo=UTC),
                )
            )

        assert older.recovered == 1
        assert newer_report.notified

    def test_counts_only_the_last_24_complete_hours(self) -> None:
        with time_machine.travel("2026-12-03T10:45:00Z", tick=False):
            this_hour = self.flow("This hour")
            self.metric(this_hour, "failed", 12, hours_ago=0.25)
            too_old = self.flow("Too old")
            self.metric(too_old, "failed", 12, hours_ago=25.25)
            oldest_hour = self.flow("Oldest hour")
            self.metric(oldest_hour, "failed", 12, hours_ago=24.25)
            self.metric(oldest_hour, "failed", 12, step="send_email", hours_ago=24.25)
            self.metric(oldest_hour, "failed", 12, step="this_hours_step", hours_ago=0.25)

            result = sweep_failing_workflows(timezone.now())

        assert result.failing == 1
        assert self.open_episodes() == {str(oldest_hour.id): "send_email"}

    @parameterized.expand([("opened", timedelta(0)), ("notified", timedelta(hours=-2))])
    def test_an_episode_a_newer_sweep_touched_stays_open(self, _touched: str, opened_before: timedelta) -> None:
        started = timezone.now()
        newer = self.flow("Touched by a newer sweep")
        with time_machine.travel(started + opened_before, tick=False):
            MessagingNoticeEpisode.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                kind=MessagingFailureKind.WORKFLOW_FAILING,
                resource_id=str(newer.id),
                last_notified_at=started if opened_before else None,
            )

        assert sweep_failing_workflows(started).recovered == 0
        assert list(self.open_episodes()) == [str(newer.id)]

    def skipped(self, kind: str) -> float:
        return REGISTRY.get_sample_value("workflows_messaging_failure_sweep_skipped_total", {"kind": kind}) or 0

    def test_a_metric_row_with_a_malformed_workflow_id_does_not_stop_the_sweep(self) -> None:
        skipped_before = self.skipped("malformed_flow_id")
        failing = self.flow("Welcome")
        self.metric(failing, "failed", 12)
        create_app_metric2(
            team_id=self.team.id,
            app_source="hog_flow",
            app_source_id="not-a-workflow-id",
            instance_id="",
            metric_kind="failure",
            metric_name="failed",
            count=6,
            timestamp=timezone.now() - timedelta(hours=1),
        )

        sweep_failing_workflows(timezone.now())

        assert list(self.open_episodes()) == [str(failing.id)]
        assert self.skipped("malformed_flow_id") > skipped_before

    def test_a_report_that_raises_does_not_stop_the_others_and_fails_the_sweep(self) -> None:
        skipped_before = self.skipped("report_failed")
        broken = self.flow("Broken")
        self.metric(broken, "failed", 12)
        working = self.flow("Working")
        self.metric(working, "failed", 12)
        recovered = self.flow("Recovered")
        MessagingNoticeEpisode.objects.for_team(self.team.id).create(
            team_id=self.team.id, kind=MessagingFailureKind.WORKFLOW_FAILING, resource_id=str(recovered.id)
        )

        def fail_for_broken(data: NotificationData) -> object:
            if data.resource_id == str(broken.id):
                raise RuntimeError("notification store unavailable")
            return create_notification(data)

        with (
            patch.object(messaging_failure_notices, "create_notification", side_effect=fail_for_broken),
            self.assertRaises(SweepReportsFailed),
        ):
            sweep_failing_workflows(timezone.now())

        assert list(self.open_episodes()) == [str(working.id)]
        assert [n.resource_id for n in stored_notifications_for_team(self.team.id)] == [str(working.id)]
        assert self.skipped("report_failed") > skipped_before
