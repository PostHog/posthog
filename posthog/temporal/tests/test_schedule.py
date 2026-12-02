from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from unittest import mock

from django.conf import settings
from django.test import override_settings

from temporalio.client import Client, Schedule, ScheduleActionStartWorkflow
from temporalio.service import RPCError, RPCStatusCode

from posthog.temporal.ai_observability.evaluation_clustering.constants import SAMPLER_WINDOW_MINUTES
from posthog.temporal.ai_observability.trace_clustering import constants as trace_clustering_constants
from posthog.temporal.ai_observability.trace_summarization import constants as trace_summarization_constants
from posthog.temporal.common.registration import TemporalRegistration
from posthog.temporal.schedule import (
    a_init_general_queue_schedules,
    cleanup_non_cloud_ai_observability_schedules,
    cleanup_replay_count_metrics_schedule,
    create_batch_trace_summarization_schedule,
    create_evaluation_sampler_schedule,
    create_run_quota_limiting_schedule,
    create_wa_digest_notification_schedule,
    create_wa_weekly_digest_schedule,
)

from products.ai_observability.backend.facade.temporal import EVAL_SUGGESTIONS_SCHEDULE_ID


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud_deployment,debug", [(None, False), (None, True), ("LOCAL", True), ("E2E", False)])
@pytest.mark.parametrize("schedule_exists", [False, True])
async def test_quota_limiting_schedule_is_removed_outside_cloud(cloud_deployment, debug, schedule_exists) -> None:
    client = mock.MagicMock(spec=Client)
    handle = client.get_schedule_handle.return_value
    handle.describe = mock.AsyncMock(
        side_effect=None if schedule_exists else RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    handle.delete = mock.AsyncMock()
    handle.update = mock.AsyncMock()

    with override_settings(CLOUD_DEPLOYMENT=cloud_deployment, DEBUG=debug):
        await create_run_quota_limiting_schedule(client)

    client.get_schedule_handle.assert_called_with("run-quota-limiting-schedule")
    assert handle.delete.await_count == int(schedule_exists)
    handle.update.assert_not_awaited()
    client.create_schedule.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud_deployment", ["US", "EU", "DEV"])
@pytest.mark.parametrize("schedule_exists", [False, True])
@override_settings(BILLING_TASK_QUEUE="billing-task-queue-under-test")
async def test_quota_limiting_schedule_is_registered_in_cloud(cloud_deployment, schedule_exists) -> None:
    client = mock.MagicMock(spec=Client)
    handle = client.get_schedule_handle.return_value
    handle.describe = mock.AsyncMock(
        side_effect=None if schedule_exists else RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    handle.delete = mock.AsyncMock()
    handle.update = mock.AsyncMock()

    with override_settings(CLOUD_DEPLOYMENT=cloud_deployment):
        await create_run_quota_limiting_schedule(client)

    handle.delete.assert_not_awaited()
    if schedule_exists:
        handle.update.assert_awaited_once()
        client.create_schedule.assert_not_awaited()
        schedule = (await handle.update.call_args.kwargs["updater"](mock.MagicMock())).schedule
    else:
        client.create_schedule.assert_awaited_once()
        handle.update.assert_not_awaited()
        assert client.create_schedule.call_args.kwargs["id"] == "run-quota-limiting-schedule"
        assert client.create_schedule.call_args.kwargs["trigger_immediately"] is False
        schedule = client.create_schedule.call_args.kwargs["schedule"]

    assert isinstance(schedule.action, ScheduleActionStartWorkflow)
    assert schedule.action.workflow == "run-quota-limiting"
    assert schedule.action.task_queue == settings.BILLING_TASK_QUEUE
    assert schedule.spec.cron_expressions == ["10,25,40,55 * * * *"]


# Both WA digest schedules pin their task queue, and the worker registers those workflows on
# WEEKLY_DIGEST_TASK_QUEUE. If a later edit repoints or hardcodes only the schedule side, the
# schedules fire into a queue nobody polls, which stays invisible for a week because both digests are
# weekly. The setting is overridden to a distinct value because every task queue setting collapses to
# one shared dev queue under DEBUG, so asserting against the un-overridden symbol would also pass if
# the schedules pointed at some other queue's setting.
@pytest.mark.asyncio
@override_settings(WEEKLY_DIGEST_TASK_QUEUE="weekly-digest-task-queue-under-test")
async def test_wa_digest_schedules_target_the_weekly_digest_queue() -> None:
    captured: list[Schedule] = []

    with (
        mock.patch("posthog.temporal.schedule.a_schedule_exists", new=mock.AsyncMock(return_value=False)),
        mock.patch(
            "posthog.temporal.schedule.a_create_schedule",
            new=mock.AsyncMock(side_effect=lambda client, schedule_id, schedule, **kwargs: captured.append(schedule)),
        ),
    ):
        await create_wa_weekly_digest_schedule(mock.MagicMock())
        await create_wa_digest_notification_schedule(mock.MagicMock())

    task_queues: list[str] = []
    for schedule in captured:
        assert isinstance(schedule.action, ScheduleActionStartWorkflow)
        task_queues.append(schedule.action.task_queue)

    assert task_queues == [settings.WEEKLY_DIGEST_TASK_QUEUE] * 2


# The reaper converges self-hosted instances that still hold clustering/summarization schedule rows a
# prior release created. It must delete all of them there, and nothing where the coordinators still
# register, which is cloud and a local DEBUG install.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cloud_deployment,debug,expected_deleted",
    [
        (
            None,
            False,
            [
                trace_summarization_constants.COORDINATOR_SCHEDULE_ID,
                trace_summarization_constants.GENERATION_COORDINATOR_SCHEDULE_ID,
                trace_clustering_constants.COORDINATOR_SCHEDULE_ID,
                trace_clustering_constants.GENERATION_COORDINATOR_SCHEDULE_ID,
                EVAL_SUGGESTIONS_SCHEDULE_ID,
            ],
        ),
        ("US", False, []),
        (None, True, []),
    ],
)
async def test_cleanup_non_cloud_ai_observability_schedules(cloud_deployment, debug, expected_deleted) -> None:
    deleted: list[str] = []

    with (
        override_settings(CLOUD_DEPLOYMENT=cloud_deployment, DEBUG=debug),
        mock.patch("posthog.temporal.schedule.a_schedule_exists", new=mock.AsyncMock(return_value=True)),
        mock.patch(
            "posthog.temporal.schedule.a_delete_schedule",
            new=mock.AsyncMock(side_effect=lambda client, schedule_id: deleted.append(schedule_id)),
        ),
    ):
        await cleanup_non_cloud_ai_observability_schedules(mock.MagicMock())

    assert deleted == expected_deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "create_schedule,lookback",
    [
        (
            create_batch_trace_summarization_schedule,
            timedelta(minutes=trace_summarization_constants.DEFAULT_WINDOW_MINUTES),
        ),
        (create_evaluation_sampler_schedule, timedelta(minutes=SAMPLER_WINDOW_MINUTES)),
    ],
)
async def test_fixed_window_schedules_preserve_coverage(
    create_schedule: Callable[[Client], Awaitable[None]], lookback: timedelta
) -> None:
    client = mock.MagicMock(spec=Client)
    client.get_schedule_handle.return_value.describe = mock.AsyncMock(
        side_effect=RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    await create_schedule(client)

    schedule = client.create_schedule.call_args.kwargs["schedule"]
    interval = schedule.spec.intervals[0]
    assert interval.every + (schedule.spec.jitter or timedelta(0)) <= lookback
    assert (interval.offset or timedelta(0)) == timedelta(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_exists", [False, True])
@pytest.mark.parametrize("running_workflows", [False, True])
async def test_replay_count_metrics_schedule_is_removed(schedule_exists: bool, running_workflows: bool) -> None:
    client = mock.MagicMock(spec=Client)
    handle = client.get_schedule_handle.return_value
    handle.describe = mock.AsyncMock(
        side_effect=None if schedule_exists else RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    handle.delete = mock.AsyncMock()
    handle.update = mock.AsyncMock()
    execution = mock.MagicMock(id="replay-count-metrics-schedule-run", run_id="run-id")
    client.list_workflows.return_value.__aiter__.return_value = [execution] if running_workflows else []
    workflow_handle = client.get_workflow_handle.return_value
    workflow_handle.terminate = mock.AsyncMock()

    await cleanup_replay_count_metrics_schedule(client)

    client.get_schedule_handle.assert_called_with("replay-count-metrics-schedule")
    assert handle.delete.await_count == int(schedule_exists)
    handle.update.assert_not_awaited()
    client.create_schedule.assert_not_awaited()
    client.list_workflows.assert_called_once_with(
        query='WorkflowType = "replay-count-metrics" AND ExecutionStatus = "Running"'
    )
    if running_workflows:
        client.get_workflow_handle.assert_called_once_with(execution.id, run_id=execution.run_id)
        workflow_handle.terminate.assert_awaited_once()
    else:
        client.get_workflow_handle.assert_not_called()


@pytest.mark.asyncio
async def test_declared_schedule_reconcilers_run_with_the_core_ones() -> None:
    reconciled: list[str] = []

    async def core_reconciler(client: Client) -> None:
        reconciled.append("core")

    async def declared_reconciler(client: Client) -> None:
        reconciled.append("declared")

    declared = TemporalRegistration(schedules=(declared_reconciler,))
    with (
        mock.patch("posthog.temporal.schedule.async_connect", mock.AsyncMock()),
        mock.patch("posthog.temporal.schedule.schedules", [core_reconciler]),
        mock.patch("posthog.temporal.schedule.combined_registration", return_value=declared),
    ):
        await a_init_general_queue_schedules()

    assert sorted(reconciled) == ["core", "declared"]
