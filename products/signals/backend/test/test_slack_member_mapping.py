import logging
from datetime import timedelta

import pytest
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

from temporalio import activity, workflow
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.models.integration import Integration

from products.signals.backend.facade.api import request_slack_member_sync
from products.signals.backend.models import SignalTeamConfig
from products.signals.backend.slack_member_tasks import launch_slack_member_sync_task
from products.signals.backend.temporal.slack_member_sync import (
    SignalsSlackMemberSyncInputs,
    SignalsSlackMemberSyncWorkflow,
    SweepSlackMemberLinksBatchInputs,
    SweepSlackMemberLinksBatchResult,
    SweepSlackMemberLinksInputs,
    SweepSlackMemberLinksTarget,
    SweepSlackMemberLinksWorkflow,
    _find_stale_sync_targets_batch,
    a_start_signals_slack_member_sync,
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
        SignalTeamConfig.objects.create(
            team=self.team,
            default_slack_notification_channel="C123|#posthog-inbox",
            default_slack_notification_integration_id=self.integration.id,
        )
        with patch("products.signals.backend.slack_member_tasks.launch_slack_member_sync_task.delay") as delay:
            assert request_slack_member_sync(self.team.id) is False
            delay.assert_not_called()

        with (
            patch(
                "products.signals.backend.temporal.slack_member_sync.automatic_direct_messages_enabled_for_sync",
                return_value=True,
            ),
            patch("products.signals.backend.slack_member_tasks.launch_slack_member_sync_task.delay") as delay,
        ):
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
async def test_signals_sync_workflow_delegates_to_slack_app_workflow(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    _RECORDED_WEAK_SYNC_CALLS.clear()

    with override_settings(TASKS_TASK_QUEUE="test-tasks-queue"):
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with (
                Worker(
                    env.client,
                    task_queue="test-self-driving-queue",
                    workflows=[SignalsSlackMemberSyncWorkflow],
                    activities=[],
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
                    SignalsSlackMemberSyncWorkflow.run,
                    SignalsSlackMemberSyncInputs(team_id=7, integration_id=11, trigger="connect"),
                    id=SignalsSlackMemberSyncWorkflow.workflow_id_for(7, 11),
                    task_queue="test-self-driving-queue",
                    execution_timeout=timedelta(minutes=5),
                )

    assert _RECORDED_WEAK_SYNC_CALLS == [
        SyncWeakSlackMemberLinksInputs(team_id=7, integration_id=11, trigger="connect")
    ]
    assert result == SyncWeakSlackMemberLinksResult(
        status="completed",
        candidates=4,
        matched=3,
        processed=4,
        is_first_sync=True,
    )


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
