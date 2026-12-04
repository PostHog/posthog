import logging
from datetime import timedelta

import pytest
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.apps import apps
from django.test import override_settings
from django.utils import timezone

from temporalio import activity, workflow
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models.integration import Integration

from products.signals.backend.facade.api import request_slack_member_sync
from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutRun, SignalTeamConfig
from products.signals.backend.slack_member_tasks import launch_slack_member_sync_task
from products.signals.backend.temporal.inbox_notification import SignalReportInboxNotificationWorkflow
from products.signals.backend.temporal.slack_member_sync import (
    ResendReportsAfterConnectInputs,
    ResendReportsAfterConnectResult,
    SignalsSlackMemberSyncInputs,
    SignalsSlackMemberSyncWorkflow,
    SweepSlackMemberLinksBatchInputs,
    SweepSlackMemberLinksBatchResult,
    SweepSlackMemberLinksInputs,
    SweepSlackMemberLinksTarget,
    SweepSlackMemberLinksWorkflow,
    _find_stale_sync_targets_batch,
    a_start_signals_slack_member_sync,
    resend_unnotified_reports_after_slack_connect,
)
from products.slack_app.backend.facade.temporal import (
    SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME,
    SyncWeakSlackMemberLinksInputs,
    SyncWeakSlackMemberLinksResult,
    weak_slack_member_sync_workflow_id,
)


class TestSignalsSlackMemberSync(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_WORKSPACE",
            config={"team": {"id": "T_WORKSPACE"}},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=self.user,
        )

    def test_request_slack_member_sync_gates_on_automatic_dms_and_finds_stale_targets(self) -> None:
        config = SignalTeamConfig.objects.create(
            team=self.team,
            default_slack_notification_channel="C123|#posthog-inbox",
            default_slack_notification_integration_id=self.integration.id,
        )
        with patch("products.signals.backend.slack_member_tasks.launch_slack_member_sync_task.delay") as delay:
            assert request_slack_member_sync(self.team.id) is False
            delay.assert_not_called()

        config.onboarding = {"slack_dm_variant": "test"}
        config.save(update_fields=["onboarding"])

        with patch("products.signals.backend.slack_member_tasks.launch_slack_member_sync_task.delay") as delay:
            assert request_slack_member_sync(self.team.id) is True
            delay.assert_called_once_with(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="connect",
            )
            page = _find_stale_sync_targets_batch()
            assert page.targets == [
                SweepSlackMemberLinksTarget(team_id=self.team.id, integration_id=self.integration.id)
            ]

    def test_launch_task_starts_signals_workflow(self) -> None:
        with patch("products.signals.backend.temporal.slack_member_sync.start_signals_slack_member_sync") as start_fn:
            launch_slack_member_sync_task(
                team_id=self.team.id,
                integration_id=self.integration.id,
                trigger="connect",
            )
        start_fn.assert_called_once_with(
            team_id=self.team.id,
            integration_id=self.integration.id,
            trigger="connect",
        )

    def test_first_sync_resends_up_to_five_recent_unnotified_ready_reports(self) -> None:
        now = timezone.now()
        hidden_reports = []
        for index in range(5):
            report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
            SignalReport.objects.filter(pk=report.pk).update(created_at=now - timedelta(minutes=index + 1))
            hidden_reports.append(report)
        hidden_scout = SignalScoutConfig.objects.for_team(self.team.id).create(
            team=self.team, skill_name="signals-scout-hidden", output_destinations={"inbox": False}
        )
        task = apps.get_model("tasks", "Task").objects.create(team=self.team, title="scout", description="d")
        SignalScoutRun.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=apps.get_model("tasks", "TaskRun").objects.create(team=self.team, task=task),
            scout_config=hidden_scout,
            skill_name=hidden_scout.skill_name,
            skill_version=1,
            emitted_report_ids=[str(report.id) for report in hidden_reports],
        )

        eligible_reports = []
        for index in range(6):
            report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
            SignalReport.objects.filter(pk=report.pk).update(created_at=now - timedelta(hours=index + 1))
            eligible_reports.append(report)
        old_report = SignalReport.objects.create(team=self.team, status=SignalReport.Status.READY)
        SignalReport.objects.filter(pk=old_report.pk).update(created_at=now - timedelta(days=8))
        SignalReport.objects.create(
            team=self.team,
            status=SignalReport.Status.READY,
            inbox_notified_at=now,
        )
        SignalReport.objects.create(team=self.team, status=SignalReport.Status.POTENTIAL)

        already_running_id = SignalReportInboxNotificationWorkflow.workflow_id_for(
            self.team.id, str(eligible_reports[1].id)
        )
        started_ids: list[str] = []

        async def fake_start_workflow(*_args: object, **kwargs: object) -> None:
            workflow_id = str(kwargs["id"])
            if workflow_id == already_running_id:
                raise WorkflowAlreadyStartedError(workflow_id, "signal-report-inbox-notification")
            started_ids.append(workflow_id)

        fake_client = MagicMock()
        fake_client.start_workflow = AsyncMock(side_effect=fake_start_workflow)

        with patch("products.signals.backend.temporal.slack_member_sync.sync_connect", return_value=fake_client):
            started = resend_unnotified_reports_after_slack_connect(self.team.id)

        assert started == 4
        expected_ids = [
            SignalReportInboxNotificationWorkflow.workflow_id_for(self.team.id, str(report.id))
            for report in [
                eligible_reports[0],
                eligible_reports[2],
                eligible_reports[3],
                eligible_reports[4],
            ]
        ]
        assert started_ids == expected_ids

        with patch(
            "products.signals.backend.temporal.slack_member_sync.sync_connect",
            side_effect=RuntimeError("temporal unavailable"),
        ):
            with pytest.raises(RuntimeError, match="temporal unavailable"):
                resend_unnotified_reports_after_slack_connect(self.team.id)


@pytest.mark.asyncio
async def test_a_start_signals_slack_member_sync_ignores_already_running() -> None:
    client = MagicMock()
    client.start_workflow = AsyncMock(
        side_effect=WorkflowAlreadyStartedError("signals-slack-member-sync:1:2", "signals-slack-member-sync")
    )
    started = await a_start_signals_slack_member_sync(client, team_id=1, integration_id=2, trigger="connect")
    assert started is False


_RECORDED_WEAK_SYNC_CALLS: list[SyncWeakSlackMemberLinksInputs] = []


@workflow.defn(name=SYNC_WEAK_MEMBER_LINKS_WORKFLOW_NAME)
class _RecordingWeakSyncWorkflow:
    @workflow.run
    async def run(self, inputs: SyncWeakSlackMemberLinksInputs) -> SyncWeakSlackMemberLinksResult:
        _RECORDED_WEAK_SYNC_CALLS.append(inputs)
        return SyncWeakSlackMemberLinksResult(
            status="completed",
            candidates=4,
            matched=3,
            processed=4,
            is_first_sync=inputs.trigger == "connect",
        )


@pytest.mark.asyncio
async def test_signals_sync_workflow_delegates_and_resends_after_first_sync(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    _RECORDED_WEAK_SYNC_CALLS.clear()
    resend_calls: list[ResendReportsAfterConnectInputs] = []

    @activity.defn(name="resend_unnotified_reports_after_slack_connect_activity")
    async def fake_resend(inputs: ResendReportsAfterConnectInputs) -> ResendReportsAfterConnectResult:
        resend_calls.append(inputs)
        if len(resend_calls) == 1:
            return ResendReportsAfterConnectResult(started=0, channel_ready=False)
        return ResendReportsAfterConnectResult(started=2, channel_ready=True)

    with override_settings(TASKS_TASK_QUEUE="test-tasks-queue"):
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="test-self-driving-queue",
                    workflows=[SignalsSlackMemberSyncWorkflow],
                    activities=[fake_resend],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue="test-tasks-queue",
                    workflows=[_RecordingWeakSyncWorkflow],
                    activities=[],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
            ):
                first_result = await env.client.execute_workflow(
                    SignalsSlackMemberSyncWorkflow.run,
                    SignalsSlackMemberSyncInputs(team_id=7, integration_id=11, trigger="connect"),
                    id=SignalsSlackMemberSyncWorkflow.workflow_id_for(7, 11),
                    task_queue="test-self-driving-queue",
                    execution_timeout=timedelta(minutes=5),
                )
                weekly_result = await env.client.execute_workflow(
                    SignalsSlackMemberSyncWorkflow.run,
                    SignalsSlackMemberSyncInputs(team_id=7, integration_id=11, trigger="weekly"),
                    id=f"{SignalsSlackMemberSyncWorkflow.workflow_id_for(7, 11)}:weekly",
                    task_queue="test-self-driving-queue",
                    execution_timeout=timedelta(minutes=5),
                )

    assert _RECORDED_WEAK_SYNC_CALLS == [
        SyncWeakSlackMemberLinksInputs(team_id=7, integration_id=11, trigger="connect"),
        SyncWeakSlackMemberLinksInputs(team_id=7, integration_id=11, trigger="weekly"),
    ]
    assert first_result.is_first_sync is True
    assert weekly_result.is_first_sync is False
    assert resend_calls == [ResendReportsAfterConnectInputs(team_id=7), ResendReportsAfterConnectInputs(team_id=7)]


@pytest.mark.asyncio
async def test_sweep_workflow_starts_slack_app_child_workflows_for_changed_targets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    _RECORDED_WEAK_SYNC_CALLS.clear()

    @activity.defn(name="find_stale_slack_member_sync_targets_activity")
    async def fake_find(inputs: SweepSlackMemberLinksBatchInputs) -> SweepSlackMemberLinksBatchResult:
        if inputs.after_team_id is None:
            return SweepSlackMemberLinksBatchResult(
                targets=[SweepSlackMemberLinksTarget(team_id=1, integration_id=10)],
                next_after_team_id=1,
            )
        return SweepSlackMemberLinksBatchResult(
            targets=[SweepSlackMemberLinksTarget(team_id=2, integration_id=20)],
            next_after_team_id=None,
        )

    with override_settings(TASKS_TASK_QUEUE="test-tasks-queue"):
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="test-self-driving-queue",
                    workflows=[SweepSlackMemberLinksWorkflow],
                    activities=[fake_find],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
                Worker(
                    env.client,
                    task_queue="test-tasks-queue",
                    workflows=[_RecordingWeakSyncWorkflow],
                    activities=[],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                ),
            ):
                result = await env.client.execute_workflow(
                    SweepSlackMemberLinksWorkflow.run,
                    SweepSlackMemberLinksInputs(),
                    id="test-sweep-run",
                    task_queue="test-self-driving-queue",
                    execution_timeout=timedelta(minutes=5),
                )
                await env.client.get_workflow_handle(weak_slack_member_sync_workflow_id(1, 10)).result()
                await env.client.get_workflow_handle(weak_slack_member_sync_workflow_id(2, 20)).result()

    assert result.started_workflows == 2
    assert sorted((call.team_id, call.integration_id, call.trigger) for call in _RECORDED_WEAK_SYNC_CALLS) == [
        (1, 10, "weekly"),
        (2, 20, "weekly"),
    ]
