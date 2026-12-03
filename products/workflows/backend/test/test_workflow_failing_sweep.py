from datetime import timedelta

from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

import posthoganalytics
from parameterized import parameterized

from posthog.models import OrganizationMembership, Team, User
from posthog.test.fixtures import create_app_metric2

from products.notifications.backend.facade.testing import stored_notifications_for_team
from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models import HogFlow, MessagingNotice, MessagingNoticeEpisode
from products.workflows.backend.services.messaging_failure_notices import MESSAGING_FAILURE_NOTICES_FLAG
from products.workflows.backend.services.workflow_failing_sweep import (
    FlowRuns,
    failure_signature,
    is_failing,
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

    def flow(self, name: str, status: str = HogFlow.State.ACTIVE, team: Team | None = None) -> HogFlow:
        return HogFlow.objects.create(
            team=team or self.team, name=name, actions=[], status=status, created_by=self.user
        )

    def metric(self, flow: HogFlow, metric_name: str, count: int, step: str = "") -> None:
        create_app_metric2(
            team_id=flow.team_id,
            app_source="hog_flow",
            app_source_id=str(flow.id),
            instance_id=step,
            metric_kind="failure" if metric_name == "failed" else "success",
            metric_name=metric_name,
            count=count,
            timestamp=timezone.now() - timedelta(hours=1),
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
        self.metric(recovered, "failed", 9)
        MessagingNoticeEpisode.objects.for_team(self.team.id).create(
            team_id=self.team.id, kind=MessagingFailureKind.WORKFLOW_FAILING, resource_id=str(recovered.id)
        )

        first = sweep_failing_workflows(timezone.now())
        second = sweep_failing_workflows(timezone.now())

        assert (first.failing, first.recovered, second.failing, second.recovered) == (1, 1, 1, 0)
        assert self.open_episodes() == {str(failing.id): "send_email"}
        assert MessagingNotice.objects.for_team(self.team.id).filter(resource_id=str(failing.id)).count() == 1
        bells = [n for n in stored_notifications_for_team(self.team.id) if n.resource_id == str(failing.id)]
        assert [bell.title for bell in bells] == ["Workflow 'Welcome' is failing"]
        assert bells[0].source_url == f"/project/{self.team.id}/workflows/{failing.id}/invocations"

    def test_a_workflow_in_a_child_environment_stays_open_while_it_keeps_failing(self) -> None:
        environment = Team.objects.create(organization=self.organization, project=self.project, parent_team=self.team)
        failing = self.flow("Welcome", team=environment)
        self.metric(failing, "failed", 12)

        first = sweep_failing_workflows(timezone.now())
        second = sweep_failing_workflows(timezone.now())

        assert (first.recovered, second.recovered) == (0, 0)
        assert MessagingNotice.objects.for_team(self.team.id).filter(resource_id=str(failing.id)).count() == 1
