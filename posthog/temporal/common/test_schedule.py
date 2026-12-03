import pytest
from unittest.mock import MagicMock

from temporalio.service import RPCError, RPCStatusCode

from posthog.temporal.common.schedule import SchedulePauseNotAppliedError, a_set_schedule_paused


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
    "paused,reported_paused,expected_patches",
    [
        pytest.param(True, [True], ["pause"], id="pause_applied"),
        pytest.param(False, [False], ["unpause"], id="unpause_applied"),
        pytest.param(True, [False, True], ["pause", "pause"], id="pause_replaced_once"),
        pytest.param(False, [True, False], ["unpause", "unpause"], id="unpause_replaced_once"),
    ],
)
@pytest.mark.asyncio
async def test_set_schedule_paused_resends_until_the_schedule_reports_it(paused, reported_paused, expected_patches):
    handle = _FakeScheduleHandle(reported_paused)

    await a_set_schedule_paused(_client(handle), "some-schedule-id", paused)

    assert handle.patches == expected_patches


@pytest.mark.parametrize("paused", [True, False], ids=["pause", "unpause"])
@pytest.mark.asyncio
async def test_set_schedule_paused_raises_when_the_state_never_applies(paused):
    handle = _FakeScheduleHandle([not paused] * 3)

    with pytest.raises(SchedulePauseNotAppliedError):
        await a_set_schedule_paused(_client(handle), "some-schedule-id", paused)

    assert len(handle.patches) == 3


@pytest.mark.parametrize("paused", [True, False], ids=["pause", "unpause"])
@pytest.mark.asyncio
async def test_set_schedule_paused_keeps_an_accepted_patch_when_the_describe_fails(paused):
    # Temporal already accepted the patch, so a caller that aborted here would leave the schedule paused with
    # nothing recorded to resume it.
    handle = _FakeScheduleHandle([], describe_error=RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b""))

    await a_set_schedule_paused(_client(handle), "some-schedule-id", paused)

    assert handle.patches == ["pause" if paused else "unpause"]
