import uuid
import asyncio
import logging
import datetime as dt
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Literal

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import AsyncMock, MagicMock, patch

from django.conf import settings
from django.db import OperationalError
from django.test import override_settings

import pytest_asyncio
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from parameterized import parameterized
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError, WorkflowHistory
from temporalio.common import SearchAttributeKey, SearchAttributePair, TypedSearchAttributes
from temporalio.contrib.opentelemetry import OpenTelemetryPlugin
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    TerminatedError,
    TimeoutError,
    TimeoutType,
)
from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from posthog.models.scoping import team_scope

from products.alerts_platform.backend.delivery.evaluation import DeliveryOutcome
from products.alerts_platform.backend.delivery.thread_store import PENDING_CLAIM_TTL
from products.alerts_platform.backend.delivery.transport import DeliveryError, FailedAtDestinations, RefusedEverywhere
from products.alerts_platform.backend.facade.api import due_checks
from products.alerts_platform.backend.facade.contracts import (
    AlertBatchKey,
    AlertDeliveryRequest,
    AlertDemand,
    DemandDiscoveryInputs,
    OrchestrateInputs,
    OrchestrateResult,
    SourceKind,
)
from products.alerts_platform.backend.facade.enums import PlatformAlertKind
from products.alerts_platform.backend.facade.temporal import (
    DELIVERY_ACTIVITIES,
    DELIVERY_EXECUTION_TIMEOUT,
    DELIVERY_WORKFLOWS,
    EVALUATION_ACTIVITIES,
    EVALUATION_WORKFLOWS,
    SHARED_ORCHESTRATION_ACTIVITIES,
    SHARED_ORCHESTRATION_WORKFLOWS,
    AlertsPlatformTelemetryInterceptor,
)
from products.alerts_platform.backend.logic import demand
from products.alerts_platform.backend.models import PlatformAlert, PlatformAlertConfiguration
from products.alerts_platform.backend.temporal import (
    postgres,
    workflows as alert_workflows,
)
from products.alerts_platform.backend.temporal.workflows import (
    THREAD_BUSY,
    AlertsPlatformEvaluateWorkflow,
    AlertsPlatformInputs,
    AlertsPlatformOrchestrateWorkflow,
    alerts_platform_discover_demand_activity,
)


@workflow.defn(name="test-alerts-platform-close-after-child-start")
class CloseAfterChildStartWorkflow:
    @workflow.run
    async def run(self, close_mode: str) -> None:
        await AlertsPlatformEvaluateWorkflow().run(AlertsPlatformInputs())
        await workflow.execute_activity("test_confirm_child_start", start_to_close_timeout=dt.timedelta(seconds=5))
        if close_mode == "failed":
            raise ApplicationError("Test parent failure", non_retryable=True)
        await workflow.wait_condition(lambda: False)


@pytest.fixture(scope="module")
def sdk_metrics() -> MetricBuffer:
    return MetricBuffer(10000)


@pytest.fixture(scope="module")
def runtime(sdk_metrics: MetricBuffer) -> Runtime:
    return Runtime(telemetry=TelemetryConfig(metrics=sdk_metrics))


# One server per test: once a parent closes with an abandoned child, the time-skipping test server
# stops skipping time, and every later test on that server waits out its timers in real time.
@pytest_asyncio.fixture
async def environment(runtime: Runtime, span_exporter: InMemorySpanExporter) -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping(
        runtime=runtime, plugins=[OpenTelemetryPlugin(add_temporal_spans=True)]
    ) as env:
        yield env


@pytest.fixture(autouse=True)
def postgres_cursor() -> Iterator[MagicMock]:
    with patch.object(postgres, "execute_with_timeout") as execute:
        cursor = execute.return_value.__enter__.return_value
        cursor.fetchone.return_value = (1,)
        yield cursor


@pytest.mark.asyncio
@pytest.mark.parametrize("database_error", [False, True])
async def test_each_tick_starts_independent_delivery(
    environment: WorkflowEnvironment,
    caplog: pytest.LogCaptureFixture,
    sdk_metrics: MetricBuffer,
    span_exporter: InMemorySpanExporter,
    activity_logs,
    postgres_cursor: MagicMock,
    database_error: bool,
) -> None:
    if database_error:
        postgres_cursor.execute.side_effect = OperationalError("sensitive connection details")
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    client = environment.client
    workflow_id = str(uuid.uuid4())
    child_ids: set[str] = set()
    span_exporter.clear()
    sdk_metrics.retrieve_updates()

    @activity.defn(name="alerts_platform_deliver_activity")
    async def retry_delivery() -> None:
        if activity.info().attempt == 1:
            raise ApplicationError("sensitive retry exception")

    async with (
        Worker(
            client,
            task_queue=settings.ALERTS_PLATFORM_SHARED_ORCHESTRATION_TASK_QUEUE,
            workflows=SHARED_ORCHESTRATION_WORKFLOWS,
            activities=SHARED_ORCHESTRATION_ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
        Worker(
            client,
            task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
            workflows=EVALUATION_WORKFLOWS,
            activities=EVALUATION_ACTIVITIES,
            interceptors=[AlertsPlatformTelemetryInterceptor()],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        for _ in range(2):
            parent = await client.start_workflow(
                "alerts-platform-evaluate",
                AlertsPlatformInputs(),
                id=workflow_id,
                task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
                execution_timeout=dt.timedelta(seconds=10),
            )
            assert await parent.result() is None
            history = await parent.fetch_history()
            evaluation_run_id = parent.first_execution_run_id
            scheduled = [
                event.activity_task_scheduled_event_attributes
                for event in history.events
                if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            ]
            assert len(scheduled) == 1
            assert scheduled[0].task_queue.name == settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE
            assert scheduled[0].retry_policy.maximum_attempts == 1
            failure_count = sum(
                event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_FAILED for event in history.events
            )
            assert failure_count == int(database_error)
            assert "sensitive" not in str(history)
            children = [
                event.child_workflow_execution_started_event_attributes
                for event in history.events
                if event.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_STARTED
            ]
            assert len(children) == 1
            child_id = children[0].workflow_execution.workflow_id
            assert evaluation_run_id is not None
            assert evaluation_run_id in child_id
            assert children[0].workflow_type.name == "alerts-platform-deliver"
            child_ids.add(child_id)
            child_description = await client.get_workflow_handle(child_id).describe()
            assert child_description.task_queue == settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE
            assert child_description.status == WorkflowExecutionStatus.RUNNING

    assert len(child_ids) == 2
    assert postgres_cursor.execute.call_count == 2
    assert "sensitive" not in caplog.text
    async with Worker(
        client,
        task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
        workflows=DELIVERY_WORKFLOWS,
        activities=[retry_delivery],
        interceptors=[AlertsPlatformTelemetryInterceptor()],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        for child_id in child_ids:
            child = client.get_workflow_handle(child_id)
            assert await child.result() is None
            history = await child.fetch_history()
            scheduled = [
                event.activity_task_scheduled_event_attributes
                for event in history.events
                if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
            ]
            assert len(scheduled) == 1
            assert scheduled[0].task_queue.name == settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE
            assert scheduled[0].retry_policy.maximum_attempts == 3

    updates = sdk_metrics.retrieve_updates()
    for metric_name in ("temporal_activity_schedule_to_start_latency", "temporal_activity_execution_latency"):
        for task_queue, expected_attempts in (
            (settings.ALERTS_PLATFORM_SHARED_ORCHESTRATION_TASK_QUEUE, 0),
            (settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE, 2),
            (settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE, 4),
        ):
            samples = [
                update
                for update in updates
                if update.metric.name == metric_name and update.attributes.get("task_queue") == task_queue
            ]
            assert len(samples) == expected_attempts
            assert all(sample.value >= 0 for sample in samples)

    spans = span_exporter.get_finished_spans()
    spans_by_id = {span.context.span_id: span for span in spans}
    assert len(spans_by_id) == len(spans)
    workflow_spans = [span for span in spans if span.name.startswith("RunWorkflow:")]
    activity_spans = [span for span in spans if span.name.startswith("RunActivity:")]
    assert len(workflow_spans) == 4
    assert len(activity_spans) == 6
    for delivery in (span for span in workflow_spans if span.name == "RunWorkflow:alerts-platform-deliver"):
        assert delivery.parent is not None
        child_start = spans_by_id[delivery.parent.span_id]
        assert child_start.parent is not None
        evaluation = spans_by_id[child_start.parent.span_id]
        assert child_start.name == "StartChildWorkflow:alerts-platform-deliver"
        assert evaluation.name == "RunWorkflow:alerts-platform-evaluate"
        assert delivery.context.trace_id == child_start.context.trace_id == evaluation.context.trace_id
        assert evaluation.end_time is not None and delivery.start_time is not None
        assert evaluation.end_time <= delivery.start_time
    for attempt_span in activity_spans:
        assert attempt_span.parent is not None
        activity_start = spans_by_id[attempt_span.parent.span_id]
        assert activity_start.parent is not None
        workflow_span = spans_by_id[activity_start.parent.span_id]
        assert activity_start.name == attempt_span.name.replace("RunActivity:", "StartActivity:")
        assert workflow_span in workflow_spans
        assert attempt_span.context.trace_id == activity_start.context.trace_id == workflow_span.context.trace_id
        assert attempt_span.attributes is not None and workflow_span.attributes is not None
        assert attempt_span.attributes["temporalRunID"] == workflow_span.attributes["temporalRunID"]
        entries = [
            entry
            for entry in activity_logs
            if entry.get("span_id") == trace.format_span_id(attempt_span.context.span_id)
        ]
        assert [entry["event"] for entry in entries] == [
            "alerts_platform_activity_started",
            "alerts_platform_activity_finished",
        ]
        assert all(entry["trace_id"] == trace.format_trace_id(attempt_span.context.trace_id) for entry in entries)
        assert entries[0]["attempt"] == entries[1]["attempt"]
        assert entries[1]["outcome"] == (
            "failure"
            if (
                (attempt_span.name == "RunActivity:alerts_platform_deliver_activity" and entries[1]["attempt"] == 1)
                or (attempt_span.name == "RunActivity:alerts_platform_probe_postgres_activity" and database_error)
            )
            else "success"
        )
    assert "sensitive" not in str(activity_logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_mode", ["failed", "terminated"])
async def test_delivery_survives_parent_closure(
    environment: WorkflowEnvironment, caplog: pytest.LogCaptureFixture, close_mode: Literal["failed", "terminated"]
) -> None:
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    client = environment.client
    child_started = asyncio.Event()

    @activity.defn(name="test_confirm_child_start")
    async def confirm_child_start() -> None:
        child_started.set()

    async with Worker(
        client,
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        workflows=[CloseAfterChildStartWorkflow],
        activities=[*EVALUATION_ACTIVITIES, confirm_child_start],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        parent = await client.start_workflow(
            CloseAfterChildStartWorkflow.run,
            close_mode,
            id=str(uuid.uuid4()),
            task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
            execution_timeout=dt.timedelta(seconds=10),
        )
        await asyncio.wait_for(child_started.wait(), timeout=10)
        child_id = f"alerts-platform-deliver-{parent.first_execution_run_id}"

        if close_mode == "terminated":
            await parent.terminate()
        with pytest.raises(WorkflowFailureError) as failure:
            await parent.result()
        assert isinstance(failure.value.cause, ApplicationError if close_mode == "failed" else TerminatedError)

    child = client.get_workflow_handle(child_id)
    assert (await child.describe()).status == WorkflowExecutionStatus.RUNNING
    async with Worker(
        client,
        task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
        workflows=DELIVERY_WORKFLOWS,
        activities=DELIVERY_ACTIVITIES,
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        assert await child.result() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("frees_after", [PENDING_CLAIM_TTL, None])
async def test_delivery_waits_out_a_held_thread_and_fails_when_it_never_frees(
    environment: WorkflowEnvironment, frees_after: dt.timedelta | None
) -> None:
    attempts: list[dt.datetime] = []

    @activity.defn(name="alerts_platform_deliver_preview_activity")
    async def held_thread(request: AlertDeliveryRequest) -> None:
        scheduled = activity.info().current_attempt_scheduled_time
        attempts.append(scheduled)
        if frees_after is None or scheduled - attempts[0] < frees_after:
            raise ApplicationError("thread held", type=THREAD_BUSY, non_retryable=True)

    @activity.defn(name="alerts_platform_deliver_routes_activity")
    async def no_routes(request: AlertDeliveryRequest) -> None:
        pass

    async with Worker(
        environment.client,
        task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
        workflows=DELIVERY_WORKFLOWS,
        activities=[held_thread, no_routes],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        handle = await environment.client.start_workflow(
            "alerts-platform-deliver-preview",
            AlertDeliveryRequest(
                source=SourceKind.LOGS,
                team_id=1,
                configuration_id="cfg-1",
                evaluation_key="eval-1",
                destination_alert_id="legacy-1",
                event_ids_by_kind={},
            ),
            id=str(uuid.uuid4()),
            task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
            execution_timeout=DELIVERY_EXECUTION_TIMEOUT,
        )
        if frees_after is None:
            with pytest.raises(WorkflowFailureError) as failure:
                await handle.result()
            assert isinstance(failure.value.cause, ActivityError)
        else:
            assert await handle.result() is None

    assert attempts[-1] - attempts[0] >= PENDING_CLAIM_TTL


@pytest.mark.asyncio
async def test_a_split_delivery_sends_every_part_then_routes_each_even_after_one_fails(
    environment: WorkflowEnvironment,
) -> None:
    steps: list[str] = []

    @activity.defn(name="alerts_platform_emit_transitions_activity")
    async def emit(request: AlertDeliveryRequest) -> None:
        steps.append(f"emit {request.part}")

    @activity.defn(name="alerts_platform_deliver_preview_activity")
    async def deliver(request: AlertDeliveryRequest) -> None:
        steps.append(f"send {request.part}")
        if request.part == 0:
            raise ApplicationError("channel refused", non_retryable=True)

    @activity.defn(name="alerts_platform_deliver_routes_activity")
    async def route(request: AlertDeliveryRequest) -> None:
        steps.append(f"route {request.part}")

    async with Worker(
        environment.client,
        task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
        workflows=DELIVERY_WORKFLOWS,
        activities=[deliver, emit, route],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        handle = await environment.client.start_workflow(
            "alerts-platform-deliver-preview",
            AlertDeliveryRequest(
                source=SourceKind.LOGS,
                team_id=1,
                configuration_id="cfg-1",
                evaluation_key="eval-1",
                destination_alert_id="legacy-1",
                event_ids_by_kind={},
                parts=3,
            ),
            id=str(uuid.uuid4()),
            task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
            execution_timeout=DELIVERY_EXECUTION_TIMEOUT * 3,
        )
        with pytest.raises(WorkflowFailureError) as failure:
            await handle.result()

    assert isinstance(failure.value.cause, ActivityError)
    assert steps == ["send 0", "send 1", "send 2", "route 0", "route 1", "route 2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow_name, sender, refusal, attempts, fails",
    [
        (
            "alerts-platform-deliver-preview",
            "deliver_evaluation",
            RefusedEverywhere("1 destination(s) failed: Slack refused the message: not_in_channel."),
            1,
            False,
        ),
        (
            "alerts-platform-deliver-preview",
            "deliver_evaluation",
            FailedAtDestinations("2 destination(s) failed: not_in_channel; status 503"),
            3,
            False,
        ),
        (
            "alerts-platform-deliver-preview",
            "deliver_evaluation",
            DeliveryError("2 destination(s) failed: not_in_channel; ConnectTimeout"),
            3,
            True,
        ),
        (
            "alerts-platform-deliver-preview",
            "deliver_routes",
            FailedAtDestinations("1 receiver(s) failed: not_in_channel; status 503"),
            3,
            False,
        ),
        (
            "alerts-platform-hand-over",
            "deliver_handoff",
            FailedAtDestinations("1 incident action(s) failed: not_in_channel; status 429"),
            3,
            False,
        ),
    ],
)
async def test_a_delivery_fails_only_when_a_failed_send_was_the_platforms(
    environment: WorkflowEnvironment,
    workflow_name: str,
    sender: str,
    refusal: DeliveryError,
    attempts: int,
    fails: bool,
) -> None:
    calls: list[str] = []

    def refused(request: AlertDeliveryRequest) -> None:
        calls.append(request.configuration_id)
        raise refusal

    with (
        patch.object(
            alert_workflows,
            "deliver_evaluation",
            return_value=DeliveryOutcome(live=True, sent=1, skipped_without_transport=0),
        ),
        patch.object(alert_workflows, "deliver_routes", return_value=0),
        patch.object(alert_workflows, sender, side_effect=refused),
    ):
        async with Worker(
            environment.client,
            task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
            workflows=DELIVERY_WORKFLOWS,
            activities=DELIVERY_ACTIVITIES,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await environment.client.start_workflow(
                workflow_name,
                AlertDeliveryRequest(
                    source=SourceKind.LOGS,
                    team_id=1,
                    configuration_id="cfg-1",
                    evaluation_key="eval-1",
                    destination_alert_id="legacy-1",
                    event_ids_by_kind={},
                ),
                id=str(uuid.uuid4()),
                task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
                execution_timeout=DELIVERY_EXECUTION_TIMEOUT,
            )
            if fails:
                with pytest.raises(WorkflowFailureError) as failure:
                    await handle.result()
                assert isinstance(failure.value.cause, ActivityError)
                assert "not_in_channel" in str(failure.value.cause.cause)
            else:
                assert await handle.result() is None

    assert len(calls) == attempts


@pytest.mark.asyncio
async def test_a_delivery_that_emitted_transition_events_before_the_removal_still_replays() -> None:
    history = WorkflowHistory.from_json(
        "alerts-deliver-preview-cfg-1:eval-1",
        (Path(__file__).parent / "histories" / "split_delivery_with_transition_events.json").read_text(),
    )
    await Replayer(workflows=DELIVERY_WORKFLOWS, workflow_runner=UnsandboxedWorkflowRunner()).replay_workflow(history)


@pytest.mark.parametrize("timeout_type", [TimeoutType.START_TO_CLOSE, TimeoutType.SCHEDULE_TO_CLOSE])
async def test_probe_timeout_still_starts_independent_delivery(
    environment: WorkflowEnvironment,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    timeout_type: TimeoutType,
) -> None:
    caplog.set_level(logging.WARNING, logger="temporalio.workflow")
    monkeypatch.setattr(alert_workflows, "POSTGRES_PROBE_START_TO_CLOSE_TIMEOUT", dt.timedelta(seconds=5))
    monkeypatch.setattr(alert_workflows, "POSTGRES_PROBE_SCHEDULE_TO_CLOSE_TIMEOUT", dt.timedelta(seconds=15))
    activity_started = asyncio.Event()
    release_activity = asyncio.Event()

    @activity.defn(name="alerts_platform_probe_postgres_activity")
    async def blocked_probe() -> None:
        activity_started.set()
        await release_activity.wait()

    client = environment.client
    async with Worker(
        client,
        task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
        workflows=EVALUATION_WORKFLOWS,
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        parent = await client.start_workflow(
            AlertsPlatformEvaluateWorkflow.run,
            AlertsPlatformInputs(),
            id=str(uuid.uuid4()),
            task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
            execution_timeout=dt.timedelta(seconds=50),
        )
        async with asyncio.timeout(10):
            while not any(
                event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
                for event in (await parent.fetch_history()).events
            ):
                pass
        if timeout_type == TimeoutType.SCHEDULE_TO_CLOSE:
            # Separate the close deadlines instead of racing schedule-to-start at the same deadline.
            await environment.sleep(12)
        async with Worker(
            client,
            task_queue=settings.ALERTS_PLATFORM_EVALUATION_TASK_QUEUE,
            activities=[blocked_probe],
        ):
            try:
                await asyncio.wait_for(activity_started.wait(), timeout=5)
                await parent.result()
            finally:
                release_activity.set()
        history = await parent.fetch_history()
        timeouts = [
            event.activity_task_timed_out_event_attributes
            for event in history.events
            if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_TIMED_OUT
        ]
        assert len(timeouts) == 1
        assert timeouts[0].failure.timeout_failure_info.timeout_type == int(timeout_type)
        child = client.get_workflow_handle(f"alerts-platform-deliver-{parent.first_execution_run_id}")
        assert (await child.describe()).status == WorkflowExecutionStatus.RUNNING

    observation = "Postgres probe timed out; database outcome unknown; delivery is continuing"
    assert caplog.text.count(observation) == 1
    await Replayer(workflows=EVALUATION_WORKFLOWS, workflow_runner=UnsandboxedWorkflowRunner()).replay_workflow(history)
    assert caplog.text.count(observation) == 1
    async with Worker(
        client,
        task_queue=settings.ALERTS_PLATFORM_DELIVERY_TASK_QUEUE,
        workflows=DELIVERY_WORKFLOWS,
        activities=DELIVERY_ACTIVITIES,
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        assert await child.result() is None


@pytest.mark.parametrize(
    "cause",
    [
        ApplicationError("Unrelated failure", type="OtherFailure"),
        CancelledError(),
        TimeoutError("Heartbeat timeout", type=TimeoutType.HEARTBEAT, last_heartbeat_details=[]),
        TimeoutError("Schedule-to-start timeout", type=TimeoutType.SCHEDULE_TO_START, last_heartbeat_details=[]),
    ],
)
async def test_probe_unrelated_activity_failures_do_not_start_delivery(cause: Exception) -> None:
    error = ActivityError(
        "Activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="test-worker",
        activity_type="alerts_platform_probe_postgres_activity",
        activity_id="1",
        retry_state=None,
    )
    error.__cause__ = cause
    with (
        patch.object(workflow, "execute_activity", AsyncMock(side_effect=error)),
        patch.object(workflow, "start_child_workflow", AsyncMock()) as start_delivery,
        pytest.raises(ActivityError) as caught,
    ):
        await AlertsPlatformEvaluateWorkflow().run(AlertsPlatformInputs())
    assert caught.value is error
    start_delivery.assert_not_awaited()


async def test_probe_workflow_cancellation_does_not_start_delivery() -> None:
    with (
        patch.object(workflow, "execute_activity", AsyncMock(side_effect=asyncio.CancelledError)),
        patch.object(workflow, "start_child_workflow", AsyncMock()) as start_delivery,
        pytest.raises(asyncio.CancelledError),
    ):
        await AlertsPlatformEvaluateWorkflow().run(AlertsPlatformInputs())
    start_delivery.assert_not_awaited()


class TestDemandDiscovery(APIBaseTest):
    def _configuration(
        self,
        *,
        minutes_ago: int | None,
        enabled: bool = True,
        name: str = "alert",
        check_status: str = "ok",
        alert_kind: str = "threshold",
        source_kind: SourceKind = SourceKind.LOGS,
    ):
        with team_scope(self.team.id):
            return PlatformAlertConfiguration.objects.create(
                team=self.team,
                name=name,
                enabled=enabled,
                check_status=check_status,
                source_kind=source_kind,
                alert_kind=alert_kind,
                source_config={},
                check_interval_minutes=5,
                next_check_at=None if minutes_ago is None else self.tick - dt.timedelta(minutes=minutes_ago),
            )

    def setUp(self) -> None:
        super().setUp()
        self.tick = dt.datetime(2026, 9, 16, 10, tzinfo=dt.UTC)

    def _key(self, minutes_ago: int) -> AlertBatchKey:
        return AlertBatchKey(team_id=self.team.id, slot=(self.tick - dt.timedelta(minutes=minutes_ago)).isoformat())

    def _alert(self, configuration, *, state: str, snooze_until: dt.datetime | None = None) -> None:
        with team_scope(self.team.id):
            PlatformAlert.objects.create(
                team=self.team,
                configuration=configuration,
                state=state,
                snooze_until=snooze_until,
            )

    def test_only_enabled_due_and_unbroken_configurations_become_keys(self) -> None:
        self._configuration(minutes_ago=1, name="due")
        self._configuration(minutes_ago=-1, name="not yet due")
        self._configuration(minutes_ago=1, enabled=False, name="disabled")
        self._configuration(minutes_ago=2, name="broken", check_status="broken")
        # Excluding a muted alert here would stop its state tracking reality for the whole snooze.
        self._alert(
            self._configuration(minutes_ago=3, name="snoozed"),
            state=PlatformAlert.State.NOT_FIRING,
            snooze_until=self.tick + dt.timedelta(hours=1),
        )
        # An errored check retries, so only BROKEN holds a configuration back.
        self._configuration(minutes_ago=4, name="errored", check_status="errored")

        discovered = demand.discover_demand(self.tick.isoformat())

        assert discovered.batch_keys_by_source == {SourceKind.LOGS: [self._key(4), self._key(3), self._key(1)]}

    def test_configurations_due_in_one_minute_share_one_key(self) -> None:
        self._configuration(minutes_ago=1, name="first")
        self._configuration(minutes_ago=1, name="second")
        self._configuration(minutes_ago=2, name="older")
        self._configuration(minutes_ago=1, name="new patterns", alert_kind="appearance")

        discovered = demand.discover_demand(self.tick.isoformat())

        # Two configurations, one key: a key is a team and a minute, not an alert. An appearance alert
        # in the same minute gets a key of its own, because the platform evaluates it, not the source.
        assert discovered.batch_keys_by_source == {
            SourceKind.LOGS: [
                self._key(2),
                self._key(1),
                replace(self._key(1), alert_kind=PlatformAlertKind.APPEARANCE),
            ]
        }

    @override_settings(ALERTS_PLATFORM_METRICS_CHECKS_PER_KEY=2)
    def test_a_large_metrics_minute_splits_into_keys_that_each_read_only_their_own_checks(self) -> None:
        metrics_ids = {
            str(self._configuration(minutes_ago=1, name=f"metrics {i}", source_kind=SourceKind.METRICS).id)
            for i in range(7)
        }
        for i in range(7):
            self._configuration(minutes_ago=1, name=f"logs {i}")

        discovered = demand.discover_demand(self.tick.isoformat())

        assert discovered.batch_keys_by_source[SourceKind.LOGS] == [self._key(1)]
        metrics_keys = discovered.batch_keys_by_source[SourceKind.METRICS]
        assert metrics_keys == [replace(self._key(1), chunk=chunk, chunks=4) for chunk in range(4)]
        read_by_key = [
            {
                str(check.id)
                for check in due_checks(
                    self.team.id, SourceKind.METRICS.value, key.slot, self.tick, chunk=key.chunk, chunks=key.chunks
                )
            }
            for key in metrics_keys
        ]
        assert sorted(id_ for ids in read_by_key for id_ in ids) == sorted(metrics_ids)

    @parameterized.expand(
        [
            ("oldest_due_wins", 1, 5),
            ("never_checked_wins", 5, None),
        ]
    )
    def test_the_bound_keeps_the_oldest_due_keys_and_counts_the_rest(
        self, _name: str, left_out_minutes_ago: int, kept_minutes_ago: int | None
    ) -> None:
        self._configuration(minutes_ago=left_out_minutes_ago, name="left out")
        self._configuration(minutes_ago=kept_minutes_ago, name="kept")

        bounded = demand.discover_demand(self.tick.isoformat(), limits_by_source={SourceKind.LOGS: 1})

        # A never-checked configuration belongs to this tick, so its key is the tick's own minute.
        assert bounded.batch_keys_by_source == {SourceKind.LOGS: [self._key(kept_minutes_ago or 0)]}
        assert bounded.omitted_by_source == {SourceKind.LOGS: 1}

    @parameterized.expand([("invalid",), ("2026-09-16T10:00:00",)])
    def test_discovery_rejects_invalid_cutoff(self, cutoff: str) -> None:
        with pytest.raises(ValueError):
            demand.discover_demand(cutoff)

    async def test_discovery_runs_off_the_event_loop(self) -> None:
        # The activity is async and discovery reads Postgres, so calling it inline raises
        # SynchronousOnlyOperation and takes the whole tick down. No mock catches that.
        result = await alerts_platform_discover_demand_activity(DemandDiscoveryInputs(cutoff=self.tick.isoformat()))

        assert result.batch_keys_by_source == {}

    def test_discovery_rejects_a_limit_below_one(self) -> None:
        with pytest.raises(ValueError):
            demand.discover_demand(self.tick.isoformat(), limits_by_source={SourceKind.LOGS: 0})


async def test_a_failed_inventory_count_does_not_raise() -> None:
    with (
        patch.object(
            alert_workflows,
            "count_inventory",
            side_effect=OperationalError("canceling statement due to statement timeout"),
        ),
        patch.object(alert_workflows, "push_inventory") as push,
    ):
        await alert_workflows.alerts_platform_record_inventory_activity()

    push.assert_not_called()


@pytest.mark.parametrize("scheduled", [False, True])
async def test_discovery_uses_scheduled_cutoff_or_manual_start(scheduled: bool) -> None:
    tick_time = dt.datetime(2026, 9, 16, 10, tzinfo=dt.UTC)
    actual_start = tick_time + dt.timedelta(seconds=20)
    attributes = TypedSearchAttributes(
        [SearchAttributePair(SearchAttributeKey.for_datetime("TemporalScheduledStartTime"), tick_time)]
        if scheduled
        else []
    )
    info = MagicMock(
        workflow_start_time=actual_start,
        start_time=actual_start,
        typed_search_attributes=attributes,
        workflow_id="tick",
        run_id="run",
        execution_timeout=None,
    )
    with (
        patch.object(workflow, "info", return_value=info),
        patch.object(workflow, "now", return_value=actual_start),
        patch.object(
            workflow, "execute_activity", AsyncMock(return_value=AlertDemand(batch_keys_by_source={}))
        ) as discover,
        patch.object(workflow, "start_child_workflow", AsyncMock()) as dispatch,
        patch.object(workflow, "logger"),
    ):
        result = await AlertsPlatformOrchestrateWorkflow().run(OrchestrateInputs())
    assert discover.await_args is not None
    assert discover.await_args.args[1] == DemandDiscoveryInputs(
        cutoff=(tick_time if scheduled else actual_start).isoformat()
    )
    dispatch.assert_not_awaited()
    assert result == OrchestrateResult(pages=[], remaining=0, deadline_reached=False)


def test_the_dispatcher_is_registered_on_the_fleet_the_tick_starts_it_on() -> None:
    # The registry imports every product's workflows, so it stays off this module's import path.
    from posthog.management.commands.start_temporal_worker import WORKFLOWS_DICT  # noqa: PLC0415

    from products.alerts_platform.backend.temporal.workflows import (  # noqa: PLC0415 — read after the registry
        AlertsPlatformSourceDispatchWorkflow,
    )

    # The tick awaits its dispatchers. One registered on a fleet the tick does not dispatch to
    # leaves every page queued until it times out, and fails the tick with it.
    registered = WORKFLOWS_DICT[settings.ALERTS_PLATFORM_SHARED_ORCHESTRATION_TASK_QUEUE]
    assert AlertsPlatformSourceDispatchWorkflow in registered


def test_every_source_evaluation_binding_names_a_workflow_registered_on_its_queue() -> None:
    import temporalio.workflow  # noqa: PLC0415 — read after the registry

    # The registry imports every product's workflows, so it stays off this module's import path.
    from posthog.management.commands.start_temporal_worker import ACTIVITIES_DICT, WORKFLOWS_DICT  # noqa: PLC0415

    from products.alerts_platform.backend.temporal.outcomes import (  # noqa: PLC0415 — read after the registry
        alerts_platform_record_outcomes_activity,
    )
    from products.alerts_platform.backend.temporal.sources import (  # noqa: PLC0415 — read after the registry
        SOURCE_BINDINGS,
    )

    def registered_on(task_queue: str) -> set[str | None]:
        definitions = (temporalio.workflow._Definition.from_class(w) for w in WORKFLOWS_DICT[task_queue])
        return {definition.name for definition in definitions if definition is not None}

    # A binding naming a workflow its queue's worker does not register leaves every dispatch for
    # that source queued until it times out. The source's workflow records its outcomes on the
    # same queue, so a queue without that activity evaluates every check and records none.
    unregistered = {
        source: binding.task_queue
        for source, binding in SOURCE_BINDINGS.items()
        if binding.workflow not in registered_on(binding.task_queue)
        or alerts_platform_record_outcomes_activity not in ACTIVITIES_DICT[binding.task_queue]
    }
    assert unregistered == {}
