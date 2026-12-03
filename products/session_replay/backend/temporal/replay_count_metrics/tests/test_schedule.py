from datetime import timedelta

import pytest
from unittest import mock

from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode

from products.session_replay.backend.temporal.schedules import create_replay_count_metrics_schedule


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule_exists", [False, True])
async def test_replay_count_metrics_schedule_adds_jitter(schedule_exists: bool) -> None:
    client = mock.MagicMock(spec=Client)
    handle = client.get_schedule_handle.return_value
    handle.describe = mock.AsyncMock(
        side_effect=None if schedule_exists else RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
    )
    handle.update = mock.AsyncMock()

    await create_replay_count_metrics_schedule(client)

    if schedule_exists:
        schedule = (await handle.update.call_args.kwargs["updater"](mock.MagicMock())).schedule
    else:
        schedule = client.create_schedule.call_args.kwargs["schedule"]

    assert schedule.spec.intervals[0].every == timedelta(hours=1)
    assert schedule.spec.jitter == timedelta(minutes=5)
