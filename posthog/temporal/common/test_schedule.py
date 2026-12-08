import pytest
from unittest.mock import MagicMock

from temporalio.service import RPCError, RPCStatusCode

from posthog.temporal.common.schedule import a_set_schedule_paused


class _FakeScheduleHandle:
    def __init__(self, reported_paused: list[bool], describe_error: Exception | None = None) -> None:
        self.reported_paused = reported_paused
        self.describe_error = describe_error
        self.patches: list[str] = []

    async def pause(self, note=None) -> None:
        self.patches.append("pause")

    async def unpause(self, note=None) -> None:
        self.patches.append("unpause")

    async def describe(self) -> MagicMock:
        if self.describe_error is not None:
            raise self.describe_error
        description = MagicMock()
        description.schedule.state.paused = self.reported_paused.pop(0)
        return description


def _client(handle: _FakeScheduleHandle) -> MagicMock:
    client = MagicMock()
    client.get_schedule_handle.return_value = handle
    return client


@pytest.mark.parametrize(
    "paused,reported_paused",
    [
        pytest.param(True, True, id="pause_applied"),
        pytest.param(False, False, id="unpause_applied"),
        pytest.param(True, False, id="pause_shows_old_state"),
        pytest.param(False, True, id="unpause_shows_old_state"),
    ],
)
@pytest.mark.asyncio
async def test_set_schedule_paused_sends_one_patch_whatever_the_describe_shows(paused, reported_paused):
    # A describe that shows the old state can mean another client's opposite patch landed after this one.
    # Sending this patch again would override that newer intent.
    handle = _FakeScheduleHandle([reported_paused])

    await a_set_schedule_paused(_client(handle), "some-schedule-id", paused)

    assert handle.patches == ["pause" if paused else "unpause"]


@pytest.mark.parametrize("paused", [True, False], ids=["pause", "unpause"])
@pytest.mark.asyncio
async def test_set_schedule_paused_keeps_an_accepted_patch_when_the_describe_fails(paused):
    # Temporal already accepted the patch, so a caller that aborted here would leave the schedule paused with
    # nothing recorded to resume it.
    handle = _FakeScheduleHandle([], describe_error=RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""))

    await a_set_schedule_paused(_client(handle), "some-schedule-id", paused)

    assert handle.patches == ["pause" if paused else "unpause"]
