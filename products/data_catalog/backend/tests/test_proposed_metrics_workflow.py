import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

import pytest_asyncio
from temporalio import activity
from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import AddSearchAttributesRequest
from temporalio.client import Client, ScheduleDescription, ScheduleState, ScheduleUpdate, ScheduleUpdateInput
from temporalio.common import SearchAttributeKey, SearchAttributePair, TypedSearchAttributes
from temporalio.exceptions import ApplicationError
from temporalio.runtime import MetricBuffer, Runtime, TelemetryConfig
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from products.data_catalog.backend.logic.metric_suggestions import SuggestionRun
from products.data_catalog.backend.logic.proposed_metrics_capture import (
    RUN_FINISHED_EVENT,
    TEAM_SUGGESTED_EVENT,
    ProposedMetricsRunTotals,
)
from products.data_catalog.backend.logic.proposed_metrics_gate import ComputeListUnavailable
from products.data_catalog.backend.temporal.proposed_metrics.activities import (
    list_proposed_metrics_teams,
    report_proposed_metrics_run,
    suggest_for_team,
)
from products.data_catalog.backend.temporal.proposed_metrics.types import (
    DeleteExpiredInput,
    ProposedMetricsInput,
    SuggestTeamInput,
)
from products.data_catalog.backend.temporal.proposed_metrics.workflows import (
    _TEAM_CONCURRENCY,
    RUN_FINISHED_METRIC,
    TEAMS_METRIC,
    DataCatalogProposedMetricsExpiryWorkflow,
    DataCatalogProposedMetricsWorkflow,
    error_label,
)
from products.data_catalog.backend.temporal.schedule import (
    PROPOSED_METRICS_SCHEDULE_ID,
    create_data_catalog_proposed_metrics_schedule,
)

QUEUE = "test-data-catalog-proposed-metrics"
_CAPTURE = "products.data_catalog.backend.logic.proposed_metrics_capture"
_SCHEDULED = TypedSearchAttributes(
    [SearchAttributePair(SearchAttributeKey.for_keyword("TemporalScheduledById"), "data-catalog-proposed-metrics")]
)


class _Capture:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.events: list[dict[str, Any]] = []

    def __call__(self, *, event_region: str | None) -> Callable[..., None]:
        def capture(*, distinct_id: str, event: str, properties: dict[str, Any]) -> None:
            self.events.append({"event": event, "region": event_region, **properties})
            if self.error is not None:
                raise self.error

        return capture

    def reported(self) -> list[dict[str, Any]]:
        for event in self.events:
            assert event.pop("duration_seconds") >= 0
        return self.events


def _counted(sdk_metrics: MetricBuffer) -> dict[tuple[str, ...], int]:
    counted: Counter[tuple[str, ...]] = Counter()
    for update in sdk_metrics.retrieve_updates():
        if update.metric.name in (RUN_FINISHED_METRIC, TEAMS_METRIC):
            labels = (update.attributes.get(key) for key in ("started_by", "took_teams", "outcome"))
            counted[(update.metric.name, *(str(label) for label in labels if label is not None))] += int(update.value)
    return dict(counted)


@pytest.fixture(scope="module")
def sdk_metrics() -> MetricBuffer:
    return MetricBuffer(1000)


@pytest.fixture(scope="module")
def runtime(sdk_metrics: MetricBuffer) -> Runtime:
    return Runtime(telemetry=TelemetryConfig(metrics=sdk_metrics))


@pytest_asyncio.fixture
async def environment(runtime: Runtime, sdk_metrics: MetricBuffer) -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping(runtime=runtime) as env:
        sdk_metrics.retrieve_updates()
        yield env


@pytest_asyncio.fixture
async def scheduled_environment(environment: WorkflowEnvironment) -> WorkflowEnvironment:
    # A Temporal server defines the attribute that its schedules set, but the test server does not.
    await environment.client.operator_service.add_search_attributes(
        AddSearchAttributesRequest(
            namespace=environment.client.namespace,
            search_attributes={"TemporalScheduledById": IndexedValueType.INDEXED_VALUE_TYPE_KEYWORD},
        )
    )
    return environment


@pytest.mark.parametrize(
    "team_ids,cleanup_fails,ran,expected,reported,counted",
    [
        (
            None,
            False,
            [1, 2, 3],
            {
                "teams": 3,
                "not_eligible": 0,
                "suggested": 1,
                "skipped": 1,
                "failed": 1,
                "draft_failures": 3,
                "expired": 5,
            },
            {
                "started_by": "schedule",
                "teams_requested": 3,
                "teams_eligible": 3,
                "teams_suggested": 1,
                "teams_skipped": 1,
                "teams_failed": 1,
                "draft_failures": 3,
                "failed_error_types": {"ServerException": 1},
            },
            {
                (RUN_FINISHED_METRIC, "schedule", "True"): 1,
                (TEAMS_METRIC, "schedule", "suggested"): 1,
                (TEAMS_METRIC, "schedule", "skipped"): 1,
                (TEAMS_METRIC, "schedule", "failed"): 1,
            },
        ),
        (
            None,
            True,
            [1, 2, 3],
            {
                "teams": 3,
                "not_eligible": 0,
                "suggested": 1,
                "skipped": 1,
                "failed": 1,
                "draft_failures": 3,
                "expired": 0,
            },
            {
                "started_by": "schedule",
                "teams_requested": 3,
                "teams_eligible": 3,
                "teams_suggested": 1,
                "teams_skipped": 1,
                "teams_failed": 1,
                "draft_failures": 3,
                "failed_error_types": {"ServerException": 1},
            },
            {
                (RUN_FINISHED_METRIC, "schedule", "True"): 1,
                (TEAMS_METRIC, "schedule", "suggested"): 1,
                (TEAMS_METRIC, "schedule", "skipped"): 1,
                (TEAMS_METRIC, "schedule", "failed"): 1,
            },
        ),
        # Team 7 is not on the compute list, so a start that names it does not run it. Team 2 is named twice and runs
        # once. A manual run does not clean up.
        (
            [2, 7, 2],
            False,
            [2],
            {
                "teams": 2,
                "not_eligible": 1,
                "suggested": 1,
                "skipped": 0,
                "failed": 0,
                "draft_failures": 3,
                "expired": 0,
            },
            {
                "started_by": "manual",
                "teams_requested": 2,
                "teams_eligible": 1,
                "teams_suggested": 1,
                "teams_skipped": 0,
                "teams_failed": 0,
                "draft_failures": 3,
                "failed_error_types": {},
            },
            {
                (RUN_FINISHED_METRIC, "manual", "True"): 1,
                (TEAMS_METRIC, "manual", "suggested"): 1,
                (TEAMS_METRIC, "manual", "skipped"): 0,
                (TEAMS_METRIC, "manual", "failed"): 0,
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_team_does_not_stop_the_proposed_metrics_run_and_only_eligible_teams_run(
    scheduled_environment: WorkflowEnvironment,
    team_ids: list[int] | None,
    cleanup_fails: bool,
    ran: list[int],
    expected: dict[str, int],
    reported: dict[str, Any],
    counted: dict[tuple[str, ...], int],
    sdk_metrics: MetricBuffer,
) -> None:
    windows: set[tuple[datetime, datetime]] = set()
    teams_run: list[int] = []
    counted_before_teams: dict[tuple[str, ...], int] = {}
    cutoffs: list[datetime] = []
    capture = _Capture()

    @activity.defn(name="data-catalog-proposed-metrics-delete-expired")
    async def delete_expired(input: DeleteExpiredInput) -> int:
        cutoffs.append(input.renewed_before)
        if cleanup_fails:
            raise ApplicationError("Postgres refused the delete.", non_retryable=True)
        return 5

    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return [1, 2, 3]

    @activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
    async def suggest(input: SuggestTeamInput) -> SuggestionRun:
        windows.add((input.window_start, input.window_end))
        if not teams_run:
            counted_before_teams.update(_counted(sdk_metrics))
        teams_run.append(input.team_id)
        if input.team_id == 1:
            raise ApplicationError("ClickHouse refused the query.", type="ServerException", non_retryable=True)
        if input.team_id == 3:
            return SuggestionRun(skipped=True)
        return SuggestionRun(skipped=False, drafted=4, proposals=2, draft_failures=3)

    with patch(f"{_CAPTURE}.ph_background_capture", capture), override_settings(CLOUD_DEPLOYMENT="EU"):
        async with Worker(
            scheduled_environment.client,
            task_queue=QUEUE,
            workflows=[DataCatalogProposedMetricsWorkflow],
            activities=[delete_expired, list_teams, suggest, report_proposed_metrics_run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await scheduled_environment.client.execute_workflow(
                DataCatalogProposedMetricsWorkflow.run,
                ProposedMetricsInput(team_ids=team_ids),
                id=f"test-{uuid.uuid4()}",
                task_queue=QUEUE,
                execution_timeout=timedelta(days=1),
                # The schedule starts its runs without team ids.
                search_attributes=_SCHEDULED if team_ids is None else TypedSearchAttributes.empty,
            )

    assert (result, sorted(teams_run)) == (expected, ran)
    # Every team of one run reads the same window.
    [(start, end)] = windows
    assert end - start == timedelta(days=ProposedMetricsInput().lookback_days)
    assert len(cutoffs) == (1 if team_ids is None else 0)
    assert all(timedelta(days=30) <= end - cutoff < timedelta(days=30, minutes=1) for cutoff in cutoffs)
    # The error message can hold the team's SQL, so only the error type reaches the event.
    assert capture.reported() == [
        {"event": RUN_FINISHED_EVENT, "region": "EU", "$process_person_profile": False, **reported}
    ]
    assert _counted(sdk_metrics) == counted
    # The run counter gets no zero, because the alert for a missing run fires when that series does not exist.
    started_by = reported["started_by"]
    assert counted_before_teams == {
        (TEAMS_METRIC, started_by, outcome): 0 for outcome in ("suggested", "skipped", "failed")
    }


@pytest.mark.parametrize(
    "error_type,label",
    [
        ("DraftsUnavailable", "DraftsUnavailable"),
        ("CHQueryErrorTimeoutExceeded", "CHQueryErrorTimeoutExceeded"),
        ("select email from persons", "other"),
        ("CHQueryError select email", "other"),
    ],
)
def test_the_run_event_takes_only_known_error_labels(error_type: str, label: str) -> None:
    assert error_label(error_type) == label


@pytest.mark.asyncio
async def test_the_expiry_run_deletes_the_rows_that_no_run_renewed_within_the_lifetime(
    environment: WorkflowEnvironment,
) -> None:
    cutoffs: list[datetime] = []

    @activity.defn(name="data-catalog-proposed-metrics-delete-expired")
    async def delete_expired(input: DeleteExpiredInput) -> int:
        cutoffs.append(input.renewed_before)
        return 5

    async with Worker(
        environment.client,
        task_queue=QUEUE,
        workflows=[DataCatalogProposedMetricsExpiryWorkflow],
        activities=[delete_expired],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        started = await environment.get_current_time()
        deleted = await environment.client.execute_workflow(
            DataCatalogProposedMetricsExpiryWorkflow.run,
            id=f"test-{uuid.uuid4()}",
            task_queue=QUEUE,
            execution_timeout=timedelta(hours=1),
        )

    [cutoff] = cutoffs
    assert deleted == 5
    assert abs(cutoff - (started - timedelta(days=30))) < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_a_proposed_metrics_run_with_no_eligible_team_reports_even_when_the_capture_fails(
    scheduled_environment: WorkflowEnvironment, sdk_metrics: MetricBuffer
) -> None:
    capture = _Capture(error=RuntimeError("The capture queue is full."))

    @activity.defn(name="data-catalog-proposed-metrics-delete-expired")
    async def delete_expired(input: DeleteExpiredInput) -> int:
        return 0

    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return []

    with patch(f"{_CAPTURE}.ph_background_capture", capture), override_settings(CLOUD_DEPLOYMENT="US"):
        async with Worker(
            scheduled_environment.client,
            task_queue=QUEUE,
            workflows=[DataCatalogProposedMetricsWorkflow],
            activities=[delete_expired, list_teams, report_proposed_metrics_run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            result = await scheduled_environment.client.execute_workflow(
                DataCatalogProposedMetricsWorkflow.run,
                ProposedMetricsInput(),
                id=f"test-{uuid.uuid4()}",
                task_queue=QUEUE,
                execution_timeout=timedelta(days=1),
                search_attributes=_SCHEDULED,
            )

    assert result == {
        "teams": 0,
        "not_eligible": 0,
        "suggested": 0,
        "skipped": 0,
        "failed": 0,
        "draft_failures": 0,
        "expired": 0,
    }
    assert capture.reported() == [
        {
            "event": RUN_FINISHED_EVENT,
            "region": "US",
            "$process_person_profile": False,
            "started_by": "schedule",
            "teams_requested": 0,
            "teams_eligible": 0,
            "teams_suggested": 0,
            "teams_skipped": 0,
            "teams_failed": 0,
            "draft_failures": 0,
            "failed_error_types": {},
        }
    ]
    # A scheduled run that took no team alerts through this counter, also when the event is lost.
    assert _counted(sdk_metrics) == {
        (RUN_FINISHED_METRIC, "schedule", "False"): 1,
        (TEAMS_METRIC, "schedule", "suggested"): 0,
        (TEAMS_METRIC, "schedule", "skipped"): 0,
        (TEAMS_METRIC, "schedule", "failed"): 0,
    }


@pytest.mark.asyncio
async def test_a_proposed_metrics_run_returns_its_totals_when_the_report_step_itself_fails(
    environment: WorkflowEnvironment,
) -> None:
    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return [2]

    @activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
    async def suggest(input: SuggestTeamInput) -> SuggestionRun:
        return SuggestionRun(skipped=False, drafted=1, proposals=1)

    @activity.defn(name="data-catalog-proposed-metrics-report-run")
    async def report(totals: ProposedMetricsRunTotals) -> None:
        raise ApplicationError("The worker lost the capture client.", non_retryable=True)

    async with Worker(
        environment.client,
        task_queue=QUEUE,
        workflows=[DataCatalogProposedMetricsWorkflow],
        activities=[list_teams, suggest, report],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        result = await environment.client.execute_workflow(
            DataCatalogProposedMetricsWorkflow.run,
            ProposedMetricsInput(team_ids=[2]),
            id=f"test-{uuid.uuid4()}",
            task_queue=QUEUE,
            execution_timeout=timedelta(days=1),
        )

    assert (result["suggested"], result["failed"]) == (1, 0)


@pytest.mark.parametrize(
    "run,reported",
    [
        (
            SuggestionRun(
                skipped=False,
                drafted=4,
                proposals=2,
                draft_failures=1,
                definition_failures=2,
                definitions_slow=1,
                definitions_unchecked=3,
            ),
            [
                {
                    "event": TEAM_SUGGESTED_EVENT,
                    "region": "EU",
                    "$process_person_profile": False,
                    "team_id": 5,
                    "drafted": 4,
                    "proposals": 2,
                    "draft_failures": 1,
                    "definition_failures": 2,
                    "definitions_slow": 1,
                    "definitions_unchecked": 3,
                }
            ],
        ),
        # The run event counts a skipped team, which did no work.
        (SuggestionRun(skipped=True), []),
    ],
)
@pytest.mark.asyncio
async def test_a_team_that_stored_its_suggestions_reports_its_counts(
    run: SuggestionRun, reported: list[dict[str, Any]]
) -> None:
    capture = _Capture()

    async def suggest(**_: Any) -> SuggestionRun:
        return run

    end = datetime(2026, 10, 20, tzinfo=UTC)
    with (
        patch("products.data_catalog.backend.temporal.proposed_metrics.activities.suggest_metrics_for_team", suggest),
        patch(f"{_CAPTURE}.ph_background_capture", capture),
        override_settings(CLOUD_DEPLOYMENT="EU"),
    ):
        result = await ActivityEnvironment().run(
            suggest_for_team, SuggestTeamInput(team_id=5, window_start=end - timedelta(days=28), window_end=end)
        )

    assert result == run
    assert capture.reported() == reported


@pytest.mark.asyncio
async def test_an_unreadable_compute_list_fails_the_run_instead_of_taking_no_team() -> None:
    with patch(
        "products.data_catalog.backend.temporal.proposed_metrics.activities.teams_due_for_proposed_metrics",
        side_effect=ComputeListUnavailable("The payload is not an object with an organization_ids list."),
    ):
        with pytest.raises(ApplicationError) as raised:
            await ActivityEnvironment().run(list_proposed_metrics_teams)

    assert raised.value.non_retryable


@pytest.mark.parametrize("teams,peak", [(_TEAM_CONCURRENCY + 2, _TEAM_CONCURRENCY), (2, 2)])
@pytest.mark.asyncio
async def test_a_proposed_metrics_run_holds_at_most_the_bound_of_teams_at_once(
    environment: WorkflowEnvironment, teams: int, peak: int
) -> None:
    @activity.defn(name="data-catalog-proposed-metrics-delete-expired")
    async def delete_expired(input: DeleteExpiredInput) -> int:
        return 0

    @activity.defn(name="data-catalog-proposed-metrics-list-teams")
    async def list_teams() -> list[int]:
        return list(range(1, teams + 1))

    @activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
    async def suggest(input: SuggestTeamInput) -> SuggestionRun:
        return SuggestionRun(skipped=False)

    with patch(f"{_CAPTURE}.ph_background_capture", _Capture()):
        async with Worker(
            environment.client,
            task_queue=QUEUE,
            workflows=[DataCatalogProposedMetricsWorkflow],
            activities=[delete_expired, list_teams, suggest, report_proposed_metrics_run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await environment.client.start_workflow(
                DataCatalogProposedMetricsWorkflow.run,
                ProposedMetricsInput(),
                id=f"test-{uuid.uuid4()}",
                task_queue=QUEUE,
                execution_timeout=timedelta(days=1),
            )
            result = await handle.result()
            history = await handle.fetch_history()

    # The history shows which team steps the run held open at once.
    open_steps: set[int] = set()
    peaks = [0]
    for event in history.events:
        if (
            event.HasField("activity_task_scheduled_event_attributes")
            and event.activity_task_scheduled_event_attributes.activity_type.name
            == "data-catalog-proposed-metrics-suggest-for-team"
        ):
            open_steps.add(event.event_id)
            peaks.append(len(open_steps))
        elif event.HasField("activity_task_completed_event_attributes"):
            open_steps.discard(event.activity_task_completed_event_attributes.scheduled_event_id)

    assert (result["suggested"], max(peaks)) == (teams, peak)


def _schedule_client(description: MagicMock) -> MagicMock:
    async def update(*, updater: Callable[[ScheduleUpdateInput], Awaitable[ScheduleUpdate | None]]) -> None:
        result = await updater(ScheduleUpdateInput(description=description))
        assert result is not None
        description.schedule = result.schedule

    client = MagicMock(spec=Client)
    handle = client.get_schedule_handle.return_value
    handle.describe = AsyncMock(return_value=description)
    handle.update = AsyncMock(side_effect=update)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("paused,note", [(True, "Stop the model calls"), (False, None)])
@override_settings(DEBUG=True)
async def test_a_deploy_keeps_an_operator_pause_of_the_proposed_metrics_schedule(
    paused: bool, note: str | None
) -> None:
    description = MagicMock(spec=ScheduleDescription, schedule=MagicMock(state=ScheduleState(paused=paused, note=note)))

    await create_data_catalog_proposed_metrics_schedule(_schedule_client(description))

    assert (description.schedule.state.paused, description.schedule.state.note) == (paused, note)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "debug,cloud_deployment,registered",
    [(False, None, []), (False, "US", [PROPOSED_METRICS_SCHEDULE_ID]), (True, None, [PROPOSED_METRICS_SCHEDULE_ID])],
)
async def test_the_proposed_metrics_schedule_registers_only_on_cloud_and_on_a_debug_install(
    debug: bool, cloud_deployment: str | None, registered: list[str]
) -> None:
    created: list[str] = []

    async def create_schedule(id: str, **_: object) -> None:
        created.append(id)

    client = MagicMock(spec=Client)
    client.get_schedule_handle.return_value.describe = AsyncMock(
        side_effect=RPCError("The schedule does not exist.", RPCStatusCode.NOT_FOUND, b"")
    )
    client.create_schedule = AsyncMock(side_effect=create_schedule)

    with override_settings(DEBUG=debug, CLOUD_DEPLOYMENT=cloud_deployment):
        await create_data_catalog_proposed_metrics_schedule(client)

    assert created == registered
