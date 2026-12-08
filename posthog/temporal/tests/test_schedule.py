from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from unittest import mock

from django.conf import settings
from django.test import override_settings

from temporalio.client import Client, Schedule, ScheduleActionStartWorkflow
from temporalio.service import RPCError, RPCStatusCode

from posthog.temporal.ai_observability.trace_clustering import constants as trace_clustering_constants
from posthog.temporal.ai_observability.trace_summarization import constants as trace_summarization_constants
from posthog.temporal.common.registration import TemporalRegistration
from posthog.temporal.schedule import (
    a_init_general_queue_schedules,
    cleanup_non_cloud_ai_observability_schedules,
    cleanup_replay_count_metrics_schedule,
    cleanup_retired_evaluation_clustering_schedules,
    cleanup_retired_ingestion_acceptance_test_turbo_schedule,
    create_batch_trace_summarization_schedule,
    create_run_quota_limiting_schedule,
    create_wa_digest_notification_schedule,
    create_wa_weekly_digest_schedule,
    schedules,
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
@pytest.mark.parametrize("schedule_exists", [False, True])
@pytest.mark.parametrize(
    "cleanup,retired_ids",
    [
        (
            cleanup_retired_evaluation_clustering_schedules,
            {"llma-evaluation-sampler-schedule", "llma-evaluation-clustering-coordinator-schedule"},
        ),
        (cleanup_retired_ingestion_acceptance_test_turbo_schedule, {"ingestion-acceptance-test-turbo-schedule"}),
    ],
)
async def test_retired_schedules_are_removed(
    cleanup: Callable[[Client], Awaitable[None]], retired_ids: set[str], schedule_exists: bool
) -> None:
    client = mock.MagicMock(spec=Client)
    handle = client.get_schedule_handle.return_value
    handle.describe = mock.AsyncMock(
        side_effect=None if schedule_exists else RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    handle.delete = mock.AsyncMock()

    assert cleanup in schedules
    await cleanup(client)

    assert {call.args[0] for call in client.get_schedule_handle.call_args_list} == retired_ids
    assert handle.delete.await_count == len(retired_ids) * int(schedule_exists)
    client.create_schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_retired_workflow_cleanup_skips_runs_that_already_closed() -> None:
    client = mock.MagicMock(spec=Client)
    terminated: list[str] = []

    async def list_workflows(query: str):
        for workflow_id in ["closed-run", "open-run"]:
            yield mock.MagicMock(id=workflow_id, run_id="run")

    def get_workflow_handle(workflow_id: str, run_id: str):
        async def terminate(reason: str) -> None:
            if workflow_id == "closed-run":
                raise RPCError("workflow execution already completed", RPCStatusCode.NOT_FOUND, b"")
            terminated.append(workflow_id)

        return mock.MagicMock(terminate=terminate)

    client.list_workflows.side_effect = list_workflows
    client.get_workflow_handle.side_effect = get_workflow_handle

    with mock.patch("posthog.temporal.schedule.a_schedule_exists", new=mock.AsyncMock(return_value=False)):
        await cleanup_replay_count_metrics_schedule(client)

    assert terminated == ["open-run"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "create_schedule,lookback",
    [
        (
            create_batch_trace_summarization_schedule,
            timedelta(minutes=trace_summarization_constants.DEFAULT_WINDOW_MINUTES),
        ),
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
