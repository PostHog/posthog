import uuid
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

import temporalio.worker
from temporalio import activity
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from posthog.temporal.session_replay.replay_count_metrics.types import ReplayCountMetricsInput
from posthog.temporal.session_replay.replay_count_metrics.workflow import ReplayCountMetricsWorkflow


@pytest.mark.asyncio
async def test_workflow_calls_activity():
    activity_called = False

    @activity.defn(name="collect-replay-count-metrics")
    async def mock_collect(input: ReplayCountMetricsInput) -> None:
        nonlocal activity_called
        activity_called = True

    task_queue = str(uuid.uuid4())
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=task_queue,
            workflows=[ReplayCountMetricsWorkflow],
            activities=[mock_collect],
            workflow_runner=temporalio.worker.UnsandboxedWorkflowRunner(),
        ):
            await env.client.execute_workflow(
                ReplayCountMetricsWorkflow.run,
                ReplayCountMetricsInput(),
                id=str(uuid.uuid4()),
                task_queue=task_queue,
            )

    assert activity_called


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled_run", [False, True])
async def test_workflow_uses_start_time(scheduled_run: bool) -> None:
    scheduled_time = datetime.fromisoformat("2026-01-02T10:02:00+00:00")
    info = MagicMock(
        search_attributes={"TemporalScheduledStartTime": [scheduled_time]} if scheduled_run else {},
        workflow_start_time=scheduled_time,
    )

    with (
        patch("posthog.temporal.session_replay.replay_count_metrics.workflow.workflow.info", return_value=info),
        patch(
            "posthog.temporal.session_replay.replay_count_metrics.workflow.get_scheduled_start_time",
            return_value=scheduled_time,
        ),
        patch(
            "posthog.temporal.session_replay.replay_count_metrics.workflow.workflow.execute_activity",
            new_callable=AsyncMock,
        ) as execute_activity,
        patch(
            "posthog.temporal.session_replay.replay_count_metrics.workflow.workflow.now",
            return_value=datetime.fromisoformat("2026-01-02T11:01:00+00:00"),
        ),
    ):
        await ReplayCountMetricsWorkflow().run(ReplayCountMetricsInput())

    assert execute_activity.call_args.args[1].scheduled_hour == datetime.fromisoformat("2026-01-02T10:00:00+00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scheduled_at,workflow_hour,window_start,window_end",
    [
        ("2026-01-02T10:00:00+00:00", None, "2026-01-02T08:55:00+00:00", "2026-01-02T09:55:00+00:00"),
        ("2026-01-02T10:04:59+00:00", None, "2026-01-02T08:55:00+00:00", "2026-01-02T09:55:00+00:00"),
        ("2026-01-02T11:00:00+00:00", None, "2026-01-02T09:55:00+00:00", "2026-01-02T10:55:00+00:00"),
        ("2026-01-02T00:02:00+00:00", None, "2026-01-01T22:55:00+00:00", "2026-01-01T23:55:00+00:00"),
        (
            "2026-01-02T11:01:00+00:00",
            "2026-01-02T10:00:00+00:00",
            "2026-01-02T08:55:00+00:00",
            "2026-01-02T09:55:00+00:00",
        ),
    ],
)
@pytest.mark.parametrize("attempt", [1, 2])
async def test_activity_pushes_metrics(
    scheduled_at: str, workflow_hour: str | None, window_start: str, window_end: str, attempt: int
) -> None:
    mock_row = {
        "all_recordings": 1000,
        "mobile_recordings": 200,
        "web_recordings": 750,
        "invalid_web_recordings": 50,
    }

    mock_client = AsyncMock()
    mock_client.read_query_as_jsonl = AsyncMock(return_value=[mock_row])
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    environment = ActivityEnvironment()
    scheduled_time = datetime.fromisoformat(scheduled_at)
    environment.info = replace(
        environment.info,
        scheduled_time=scheduled_time,
        current_attempt_scheduled_time=scheduled_time + timedelta(hours=attempt - 1),
        attempt=attempt,
    )

    with patch(
        "posthog.temporal.session_replay.replay_count_metrics.activities.get_client",
        return_value=mock_client,
    ):
        from posthog.temporal.session_replay.replay_count_metrics.activities import collect_replay_count_metrics

        await environment.run(
            collect_replay_count_metrics,
            ReplayCountMetricsInput(scheduled_hour=datetime.fromisoformat(workflow_hour) if workflow_hour else None),
        )

    query = mock_client.read_query_as_jsonl.call_args.args[0]
    assert "now()" not in query
    assert mock_client.read_query_as_jsonl.call_args.kwargs["query_parameters"] == {
        "window_start": datetime.fromisoformat(window_start),
        "window_end": datetime.fromisoformat(window_end),
    }


@pytest.mark.asyncio
async def test_activity_raises_on_empty_result() -> None:
    mock_client = AsyncMock()
    mock_client.read_query_as_jsonl = AsyncMock(return_value=[])
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with (
        patch(
            "posthog.temporal.session_replay.replay_count_metrics.activities.get_client",
            return_value=mock_client,
        ),
        pytest.raises(RuntimeError, match="ClickHouse returned empty result"),
    ):
        from posthog.temporal.session_replay.replay_count_metrics.activities import collect_replay_count_metrics

        await ActivityEnvironment().run(collect_replay_count_metrics, ReplayCountMetricsInput())
