import uuid
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from unittest.mock import patch

import httpx
from anthropic import BadRequestError
from fakeredis import FakeAsyncRedis
from temporalio import activity
from temporalio.api.testservice.v1 import LockTimeSkippingRequest, UnlockTimeSkippingRequest
from temporalio.client import WorkflowContinuedAsNewError
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.exceptions import QuotaLimitExceeded
from posthog.sync import database_sync_to_async

from products.signals.backend.daily_limit import DailyReportLimitGate
from products.signals.backend.spend import begin_signal_spend, finalized_signal_ids
from products.signals.backend.temporal import buffer_backlog
from products.signals.backend.temporal.buffer import (
    BufferSignalsWorkflow,
    CheckSignalsQuotaInput,
    FlushBufferInput,
    FlushBufferOutput,
    SignalWithStartGroupingV2Input,
    _is_batch_expired,
    check_signals_quota_limited_activity,
)
from products.signals.backend.temporal.buffer_backlog import SignalBacklog, StoreBacklogBatch
from products.signals.backend.temporal.grouping import complete_signal_grouping_activity
from products.signals.backend.temporal.safety_filter import (
    SafetyFilterInput,
    SafetyFilterJudgeResponse,
    SafetyFilterOutput,
    safety_filter_activity,
)
from products.signals.backend.temporal.types import (
    BufferSignalsInput,
    EmitSignalInputs,
    ReadSignalsFromS3Input,
    ReadSignalsFromS3Output,
)
from products.signals.backend.trial.policy import TrialRefused

if TYPE_CHECKING:
    from posthog.models import Team

TASK_QUEUE = "test-buffer-queue"
BUFFER_MODULE = "products.signals.backend.temporal.buffer"


def _signal(team_id: int) -> EmitSignalInputs:
    return EmitSignalInputs(
        team_id=team_id,
        source_product="error_tracking",
        source_type="issue",
        source_id=str(uuid.uuid4()),
        description="something happened",
    )


class _Recorder:
    def __init__(self, over_quota: bool, safety_failures: int = 0, mixed_batch: bool = False) -> None:
        self.over_quota = over_quota
        self.safety_failures = safety_failures
        self.mixed_batch = mixed_batch
        self.safety_sources: list[str | None] = []
        self.safety_scheduled_times: list[datetime] = []
        self.quota_checks = 0
        self.safety_checks = 0
        self.flushes = 0
        self.flushed_sources: list[str] = []
        self.flush_scheduled_times: list[datetime] = []
        self.grouping_starts = 0
        self.github_blocked = False
        self.arrival_while_paused: EmitSignalInputs | None = None
        self.recovery_checks = 0


async def _drive(recorder: _Recorder, pending_signals: list[EmitSignalInputs] | None = None) -> int:
    held: dict[str, list[EmitSignalInputs]] = {}

    @activity.defn(name="store_signal_backlog_activity")
    async def store(batch: StoreBacklogBatch) -> None:
        held[batch.object_key] = batch.signals

    @activity.defn(name="read_signals_from_s3_activity")
    async def read(request: ReadSignalsFromS3Input) -> ReadSignalsFromS3Output:
        return ReadSignalsFromS3Output(held[request.object_key])

    @activity.defn(name="delete_signal_backlog_activity")
    async def delete(key: str) -> None:
        held.pop(key, None)

    @activity.defn(name="check_signal_backlog_activity")
    async def github_access(_team_id: int) -> bool:
        recorder.recovery_checks += 1
        return not recorder.github_blocked or recorder.recovery_checks >= 3

    @activity.defn(name="enabled_backlog_signals_activity")
    async def enabled_sources(input: FlushBufferInput) -> list[int]:
        return [i for i, signal in enumerate(input.signals) if signal.source_id != "disabled"]

    @activity.defn(name="can_replay_signal_backlog_activity")
    async def replay_budget(_team_id: int) -> bool:
        return not recorder.over_quota

    @activity.defn(name="check_signals_quota_limited_activity")
    async def fake_quota(_input: CheckSignalsQuotaInput) -> bool:
        recorder.quota_checks += 1
        return recorder.over_quota

    @activity.defn(name="safety_filter_activity")
    async def fake_safety(_input: SafetyFilterInput) -> SafetyFilterOutput:
        recorder.safety_checks += 1
        recorder.safety_sources.append(_input.source_id)
        recorder.safety_scheduled_times.append(activity.info().current_attempt_scheduled_time)
        if _input.source_id and _input.source_id.startswith("refused"):
            return await safety_filter_activity(_input)
        if _input.source_id == "unsafe":
            return SafetyFilterOutput(safe=False, threat_type="test", explanation=None)
        if recorder.safety_failures > 0:
            recorder.safety_failures -= 1
            raise ApplicationError("safety provider unavailable", non_retryable=True)
        return SafetyFilterOutput(safe=True, threat_type="", explanation=None)

    @activity.defn(name="flush_signals_to_s3_activity")
    async def fake_flush(input: FlushBufferInput) -> FlushBufferOutput:
        recorder.flushes += 1
        recorder.flush_scheduled_times.append(activity.info().current_attempt_scheduled_time)
        recorder.flushed_sources.extend(signal.source_id for signal in input.signals)
        return FlushBufferOutput(object_key="signals/batch/test", signal_count=len(input.signals))

    @activity.defn(name="signal_with_start_grouping_v2_activity")
    async def fake_grouping(_input: SignalWithStartGroupingV2Input) -> None:
        recorder.grouping_starts += 1

    return await _run_buffer_workflow(
        recorder,
        [
            github_access,
            replay_budget,
            store,
            read,
            delete,
            enabled_sources,
            fake_quota,
            fake_safety,
            fake_flush,
            fake_grouping,
            complete_signal_grouping_activity,
        ],
        pending_signals,
    )


async def _run_buffer_workflow(
    recorder: _Recorder,
    activities: list[Callable[..., Awaitable[object]]],
    pending_signals: list[EmitSignalInputs] | None = None,
) -> int:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[BufferSignalsWorkflow],
            activities=activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            signals = list(pending_signals or [])
            if pending_signals is None and recorder.mixed_batch:
                unsafe = _signal(1)
                unsafe.source_id = "unsafe"
                signals = [unsafe, _signal(1)]
            handle = await env.client.start_workflow(
                BufferSignalsWorkflow.run,
                BufferSignalsInput(
                    team_id=pending_signals[0].team_id if pending_signals else 1,
                    pending_signals=signals,
                ),
                id=f"buffer-{uuid.uuid4()}",
                task_queue=TASK_QUEUE,
                run_timeout=timedelta(hours=1),
            )
            if pending_signals is None and not recorder.mixed_batch:
                await handle.signal(BufferSignalsWorkflow.submit_signal, _signal(1))
            try:
                run_id = handle.first_execution_run_id
                async with asyncio.timeout(30):
                    while True:
                        completed = env.client.get_workflow_handle(handle.id, run_id=run_id)
                        # Handles retrieved by run ID do not enable automatic time skipping.
                        await env.client.test_service.unlock_time_skipping(UnlockTimeSkippingRequest())
                        try:
                            with pytest.raises(WorkflowContinuedAsNewError):
                                await completed.result(follow_runs=False)
                        finally:
                            await env.client.test_service.lock_time_skipping(LockTimeSkippingRequest())
                        history = await completed.fetch_history()
                        continued = history.events[-1].workflow_execution_continued_as_new_event_attributes
                        [next_input] = await env.client.data_converter.decode(
                            continued.input.payloads, [BufferSignalsInput]
                        )
                        if next_input.backlog is not None and recorder.arrival_while_paused is not None:
                            await handle.signal(BufferSignalsWorkflow.submit_signal, recorder.arrival_while_paused)
                            recorder.arrival_while_paused = None
                        if not next_input.pending_signals and next_input.backlog is None:
                            return 0
                        run_id = continued.new_execution_run_id
            finally:
                with suppress(RPCError):
                    await env.client.get_workflow_handle(handle.id).terminate()


@pytest.mark.asyncio
async def test_disconnected_batch_releases_only_enabled_observations_still_under_48_hours() -> None:
    now = datetime.now(UTC)
    batch = []
    for source, age in [
        ("already_expired", 48 * 60),
        ("expires_while_paused", 48 * 60 - 5),
        ("fresh", 60),
        ("disabled", 60),
    ]:
        signal = _signal(1)
        signal.source_id = source
        signal.observed_at = (now - timedelta(minutes=age)).isoformat()
        batch.append(signal)
    recorder = _Recorder(over_quota=False)
    recorder.github_blocked = True
    later = _signal(1)
    later.source_id = "arrived_while_paused"
    recorder.arrival_while_paused = later
    await _drive(recorder, batch)
    assert recorder.recovery_checks >= 2
    assert recorder.safety_sources == ["fresh", "arrived_while_paused"]
    assert recorder.flushed_sources == ["fresh", "arrived_while_paused"]
    assert recorder.grouping_starts == 2


@pytest.mark.asyncio
async def test_backlog_keeps_newest_500_and_paces_only_recovered_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    pages: dict[str, list[EmitSignalInputs]] = {}
    completed: list[str] = []
    ready = False
    budget = False

    async def execute(fn, arg, **kwargs):
        if fn is buffer_backlog.store_signal_backlog_activity:
            pages[arg.object_key] = arg.signals
        elif fn is buffer_backlog.read_signals_from_s3_activity:
            return ReadSignalsFromS3Output(pages[arg.object_key])
        elif fn is buffer_backlog.delete_signal_backlog_activity:
            del pages[arg]
        elif fn is buffer_backlog.check_signal_backlog_activity:
            return ready
        elif fn is buffer_backlog.can_replay_signal_backlog_activity:
            return budget
        elif fn is buffer_backlog.enabled_backlog_signals_activity:
            return list(range(len(arg.signals)))
        else:
            raise AssertionError(fn)

    async def complete(signals: list[EmitSignalInputs], _reports: dict[str, str]) -> None:
        completed.extend(s.source_id for s in signals)

    monkeypatch.setattr(buffer_backlog.workflow, "execute_activity", execute)
    monkeypatch.setattr(buffer_backlog.workflow, "now", lambda: now)
    monkeypatch.setattr(buffer_backlog.workflow, "info", lambda: SimpleNamespace(run_id="run"))
    monkeypatch.setattr(buffer_backlog, "_complete_signal_batch", complete)
    backlog = SignalBacklog(None)
    signals = [_signal(1) for _ in range(510)]
    for i, signal in enumerate(signals):
        signal.source_id = str(i)
        signal.buffered_at = now.isoformat()
    for page in (signals[:4], signals[4:30], signals[30:]):
        assert await backlog.admit(1, page) == []
        backlog = SignalBacklog(backlog.state)
    assert completed == [str(i) for i in range(10)]
    assert backlog.state is not None and backlog.state.retained == 500
    ready = True
    now += timedelta(minutes=15)
    live = _signal(1)
    assert await backlog.admit(1, [live]) == [live]
    budget = True
    now += timedelta(minutes=1)
    assert await backlog.admit(1, []) == signals[10:30]
    assert await backlog.admit(1, [live]) == [live]
    now += timedelta(minutes=1)
    assert await backlog.admit(1, []) == signals[30:50]
    now += timedelta(hours=48)
    while backlog.state:
        assert await backlog.admit(1, []) == []
    assert pages == {}
    assert completed == [s.source_id for s in [*signals[:10], *signals[50:]]]


@pytest.mark.asyncio
async def test_recorded_limit_rejection_drops_batch():
    recorder = _Recorder(over_quota=True)
    await _drive(recorder)
    assert recorder.quota_checks >= 1
    # The batch is dropped at the gate, so nothing downstream runs.
    assert recorder.safety_checks == 0
    assert recorder.flushes == 0
    assert recorder.grouping_starts == 0


@pytest.mark.asyncio
async def test_under_quota_batch_flows_through():
    recorder = _Recorder(over_quota=False)
    await _drive(recorder)
    assert recorder.quota_checks >= 1
    assert recorder.safety_checks == 1
    assert recorder.flushes == 1
    assert recorder.grouping_starts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed_batch", [False, True])
async def test_safety_failure_requeues_only_failed_signals(mixed_batch: bool):
    recorder = _Recorder(over_quota=False, safety_failures=1, mixed_batch=mixed_batch)
    await _drive(recorder)
    assert recorder.safety_checks == 2 + int(mixed_batch)
    assert recorder.safety_sources.count("unsafe") == int(mixed_batch)
    assert recorder.flushes == 1
    assert recorder.grouping_starts == 1


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("batch_size,include_healthy,expires", [(1, False, False), (20, True, False), (20, True, True)])
async def test_provider_usage_limit_preserves_signals_until_recovery_or_expiry(
    batch_size: int, include_healthy: bool, expires: bool
) -> None:
    signals = [_signal(1) for _ in range(batch_size)]
    for index, signal in enumerate(signals):
        signal.source_id = f"refused-{index}"
        if expires:
            signal.buffered_at = (datetime.now(UTC) - timedelta(days=6, hours=23, minutes=50)).isoformat()
    healthy = _signal(1)
    pending_signals = [*signals, healthy] if include_healthy else signals
    failure_rounds = 5
    message = "Request refused: specified API usage limits."
    error = BadRequestError(
        message,
        response=httpx.Response(400, request=httpx.Request("POST", "https://example.com/messages")),
        body={"error": {"type": "internal_error", "message": message}},
    )
    recorder = _Recorder(over_quota=False)

    with (
        patch(
            "products.signals.backend.temporal.safety_filter.call_llm",
            side_effect=[error] * (batch_size * failure_rounds) + [SafetyFilterJudgeResponse(safe=True)] * batch_size,
        ),
        patch("posthoganalytics.get_feature_flag", return_value=None),
        patch("products.signals.backend.temporal.safety_filter.get_async_client", return_value=FakeAsyncRedis()),
    ):
        remaining = await _drive(recorder, pending_signals=pending_signals)

    assert remaining == 0
    assert recorder.flushed_sources == ([healthy.source_id] if include_healthy else []) + (
        [] if expires else [s.source_id for s in signals]
    )
    for signal in signals:
        scheduled_times = [
            scheduled
            for source, scheduled in zip(recorder.safety_sources, recorder.safety_scheduled_times)
            if source == signal.source_id
        ]
        assert len(scheduled_times) == (1 if expires else failure_rounds + 1)
        assert all(
            following - previous >= timedelta(minutes=15)
            for previous, following in zip(scheduled_times, scheduled_times[1:])
        )
    if include_healthy:
        assert recorder.flush_scheduled_times[0] - recorder.safety_scheduled_times[0] < timedelta(minutes=15)


@pytest.mark.parametrize(
    "age,expired",
    [
        (None, False),
        (timedelta(days=6, hours=23, minutes=59), False),
        (timedelta(days=7), False),
        (timedelta(days=7, microseconds=1), True),
    ],
)
def test_batch_expiry_uses_oldest_signal(age: timedelta | None, expired: bool) -> None:
    now = datetime.now(UTC)
    fresh = _signal(1)
    fresh.buffered_at = now.isoformat()
    oldest = _signal(1)
    if age is not None:
        oldest.buffered_at = (now - age).isoformat()

    assert _is_batch_expired([fresh, oldest], now) is expired


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_expired_signal_drops_entire_batch_before_safety_filter(ateam: "Team") -> None:
    fresh = _signal(ateam.id)
    oldest = _signal(ateam.id)
    oldest.buffered_at = (datetime.now(UTC) - timedelta(days=7, minutes=1)).isoformat()
    signal_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    for signal, signal_id in zip([fresh, oldest], signal_ids):
        signal.signal_id = signal_id
        await database_sync_to_async(begin_signal_spend)(team_id=ateam.id, signal_id=signal_id)
    recorder = _Recorder(over_quota=False)

    remaining = await _drive(recorder, pending_signals=[fresh, oldest])

    assert remaining == 0
    assert recorder.safety_checks == 0
    assert recorder.flushed_sources == []
    assert recorder.grouping_starts == 0
    assert await database_sync_to_async(finalized_signal_ids)(team_id=ateam.id, signal_ids=signal_ids) == set(
        signal_ids
    )


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("refusal", [QuotaLimitExceeded(), TrialRefused("trial_expired")])
async def test_safety_admission_refusal_drops_signal_without_requeueing(ateam: "Team", refusal: Exception) -> None:
    refused = _signal(ateam.id)
    refused.source_id = "refused"
    refused.signal_id = str(uuid.uuid4())
    healthy = _signal(ateam.id)
    await database_sync_to_async(begin_signal_spend)(team_id=ateam.id, signal_id=refused.signal_id)
    recorder = _Recorder(over_quota=False)

    with (
        patch("products.signals.backend.temporal.safety_filter.call_llm", side_effect=refusal),
        patch("posthoganalytics.get_feature_flag", return_value=None),
        patch("posthoganalytics.capture_exception") as capture_exception,
        patch("posthoganalytics.capture") as capture,
    ):
        remaining = await _drive(recorder, pending_signals=[refused, healthy])

    assert await database_sync_to_async(finalized_signal_ids)(team_id=ateam.id, signal_ids=[refused.signal_id]) == {
        refused.signal_id
    }
    assert remaining == 0
    assert recorder.safety_checks == 2
    assert recorder.flushed_sources == [healthy.source_id]
    assert recorder.grouping_starts == 1
    capture_exception.assert_not_called()
    assert "signal_blocked_by_safety_filter" not in [call.kwargs.get("event") for call in capture.call_args_list]


# ---------------------------------------------------------------------------
# check_signals_quota_limited_activity: compatibility for recorded workflow commands
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("billing_limited,daily_limited", [(True, False), (False, True), (True, True), (False, False)])
async def test_buffer_does_not_recheck_limits(billing_limited, daily_limited):
    with (
        patch("products.signals.backend.quota.is_team_signals_quota_limited", return_value=billing_limited) as billing,
        patch(
            "products.signals.backend.daily_limit.daily_report_limit_gate",
            return_value=DailyReportLimitGate(limited=daily_limited, limit=2, reports_today=2),
        ) as daily,
        patch(f"{BUFFER_MODULE}.metrics.increment_dropped") as dropped,
    ):
        result = await ActivityEnvironment().run(
            check_signals_quota_limited_activity,
            CheckSignalsQuotaInput(team_id=1, signal_count=1, signals=[_signal(1)]),
        )
    assert result is False
    billing.assert_not_called()
    daily.assert_not_called()
    dropped.assert_not_called()
