import json
import uuid
import asyncio
import datetime as dt
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Literal

import pytest
from unittest import mock

from django.test import override_settings

import temporalio.service
from asgiref.sync import async_to_sync
from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.exceptions import CancelledError

from posthog.hogql.property_access_types import RestrictedProperty

from posthog.api.test.test_organization import create_organization
from posthog.api.test.test_team import create_team
from posthog.integrations import IntegrationNotFound
from posthog.models import Integration, Organization, Team, User
from posthog.paging import CursorPageRequest
from posthog.temporal.common.client import sync_connect

from products.batch_exports.backend.custom_events_schema import build_events_query_schema
from products.batch_exports.backend.facade import api, contracts, testing
from products.batch_exports.backend.models.batch_export import (
    BatchExport,
    BatchExportBackfill,
    BatchExportDestination,
    BatchExportRun,
)
from products.event_definitions.backend.models import PropertyDefinition

pytestmark = [pytest.mark.django_db]

# The billing window the aggregate tests query. Nothing under test reads the wall clock, so
# fixed instants stay meaningful however long this test lives.
WINDOW_BEGIN = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
WINDOW_END = WINDOW_BEGIN + dt.timedelta(days=1)
IN_WINDOW = WINDOW_BEGIN + dt.timedelta(hours=1)

AWS_S3 = BatchExportDestination.Destination.AWS_S3
HTTP = BatchExportDestination.Destination.HTTP
NOOP = BatchExportDestination.Destination.NOOP
WORKFLOWS = BatchExportDestination.Destination.WORKFLOWS
FILE_DOWNLOAD = BatchExportDestination.Destination.FILE_DOWNLOAD
REDSHIFT = BatchExportDestination.Destination.REDSHIFT


@pytest.fixture
def organization():
    return create_organization("BatchExportsFacadeTestOrg")


@pytest.fixture
def team(organization):
    return create_team(organization=organization)


def _create_export(team, *, name="export", destination_type=AWS_S3, config=None, **fields):
    return testing.create_batch_export(
        team.pk,
        name=name,
        destination_type=destination_type,
        destination_config=config or {},
        **fields,
    )


def _create_run(
    *,
    finished_at,
    records_completed=0,
    bytes_exported=None,
    status=BatchExportRun.Status.COMPLETED,
    created_at=None,
    **parent,
):
    run_id = testing.create_batch_export_run(
        status=status,
        data_interval_start=finished_at - dt.timedelta(hours=1),
        data_interval_end=finished_at,
        records_completed=records_completed,
        bytes_exported=bytes_exported,
        finished_at=finished_at,
        **parent,
    )
    if created_at is not None:
        # created_at is auto_now_add, so the ordering a test needs can only be set afterwards.
        BatchExportRun.objects.filter(id=run_id).update(created_at=created_at)
    return run_id


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("destination", True),
        ("bucket_int", True),
        ("bucket_string", True),
        ("authorization_int", True),
        ("authorization_string", True),
        ("both", True),
        ("destination_and_both", True),
        ("json_string", True),
        ("unrelated", False),
        ("other_team", False),
        ("deleted", False),
        ("non_redshift", False),
        ("iam_role", False),
        ("missing", False),
        ("none", False),
        ("invalid_json", False),
    ],
)
def test_list_batch_exports_using_integration(
    team: Team, organization: Organization, scenario: str, expected: bool
) -> None:
    integration = Integration.objects.create(team=team, kind=Integration.IntegrationKind.AWS_S3)
    copy_inputs: dict[str, object] = {
        "s3_bucket": "example-bucket",
        "region_name": "us-east-1",
        "bucket_credentials": {"aws_access_key_id": "fake-key", "aws_secret_access_key": "fake-secret"},
        "authorization": "default",
    }
    if scenario in {"bucket_int", "both", "destination_and_both", "other_team", "deleted", "non_redshift"}:
        copy_inputs["bucket_credentials"] = integration.pk
    elif scenario in {"bucket_string", "json_string"}:
        copy_inputs["bucket_credentials"] = str(integration.pk)
    elif scenario == "unrelated":
        copy_inputs["bucket_credentials"] = integration.pk + 1

    if scenario in {"authorization_int", "both", "destination_and_both"}:
        copy_inputs["authorization"] = integration.pk
    elif scenario == "authorization_string":
        copy_inputs["authorization"] = str(integration.pk)
    elif scenario == "iam_role":
        copy_inputs["authorization"] = "arn:aws:iam::123456789012:role/example-role"

    config: dict[str, object] = {"copy_inputs": copy_inputs}
    if scenario == "json_string":
        config["copy_inputs"] = json.dumps(copy_inputs)
    elif scenario == "missing":
        config = {}
    elif scenario == "none":
        config["copy_inputs"] = None
    elif scenario == "invalid_json":
        config["copy_inputs"] = "{invalid"

    export_team = create_team(organization=organization) if scenario == "other_team" else team
    destination_type = AWS_S3 if scenario == "destination" else HTTP if scenario == "non_redshift" else REDSHIFT
    export_id = _create_export(
        export_team,
        name="integration export",
        destination_type=destination_type,
        config=config,
        integration_id=integration.pk if scenario in {"destination", "destination_and_both"} else None,
    )
    if scenario == "deleted":
        testing.update_batch_export(export_id, team_id=team.pk, deleted=True)

    exports = api.list_batch_exports_using_integration(team.pk, integration.pk)

    assert [export.id for export in exports] == ([export_id] if expected else [])
    if expected:
        assert exports[0].name == "integration export"


@pytest.mark.parametrize(
    "run_field,get_totals",
    [
        ("records_completed", api.get_teams_with_billable_rows_exported),
        ("bytes_exported", api.get_teams_with_billable_bytes_exported),
    ],
    ids=["rows", "bytes"],
)
def test_billable_usage_sums_scheduled_and_on_demand_runs_per_team(team, organization, run_field, get_totals):
    scheduled = _create_export(team, name="scheduled")
    on_demand = testing.create_batch_export_on_demand(team.pk, destination_type=FILE_DOWNLOAD, destination_config={})

    _create_run(batch_export_id=scheduled, finished_at=IN_WINDOW, **{run_field: 10})
    _create_run(batch_export_id=scheduled, finished_at=IN_WINDOW, **{run_field: 5})
    _create_run(on_demand_id=on_demand, finished_at=IN_WINDOW, **{run_field: 7})
    _create_run(batch_export_id=scheduled, finished_at=WINDOW_END + dt.timedelta(hours=1), **{run_field: 100})
    _create_run(
        batch_export_id=scheduled, finished_at=IN_WINDOW, status=BatchExportRun.Status.FAILED, **{run_field: 100}
    )

    uncounted_team = create_team(organization=organization)
    uncounted = _create_export(uncounted_team, name="uncounted")
    _create_run(batch_export_id=uncounted, finished_at=IN_WINDOW, **{run_field: None})

    assert set(get_totals(WINDOW_BEGIN, WINDOW_END)) == {
        contracts.TeamTotal(team_id=team.pk, total=22),
        contracts.TeamTotal(team_id=uncounted_team.pk, total=0),
    }


@pytest.mark.parametrize(
    "destination_type,export_fields,deleted",
    [
        (HTTP, {}, False),
        (WORKFLOWS, {}, False),
        (AWS_S3, {"model": BatchExport.Model.HOGQL}, False),
        (AWS_S3, {}, True),
    ],
    ids=["http destination", "workflows destination", "hogql model", "deleted export"],
)
def test_billable_rows_exported_drops_non_billable_runs(team, destination_type, export_fields, deleted):
    export_id = _create_export(team, destination_type=destination_type, **export_fields)
    _create_run(batch_export_id=export_id, finished_at=IN_WINDOW, records_completed=10)
    if deleted:
        testing.update_batch_export(export_id, team_id=team.pk, deleted=True)

    assert api.get_teams_with_billable_rows_exported(WINDOW_BEGIN, WINDOW_END) == []


def test_billable_rows_exported_leaves_out_a_run_finishing_at_the_end(team):
    export_id = _create_export(team)
    _create_run(batch_export_id=export_id, finished_at=IN_WINDOW, records_completed=5)
    _create_run(batch_export_id=export_id, finished_at=WINDOW_END, records_completed=10)

    assert api.get_teams_with_billable_rows_exported(WINDOW_BEGIN, WINDOW_END) == [
        contracts.TeamTotal(team_id=team.pk, total=5)
    ]


def test_count_billable_rows_exported_sums_the_teams_runs_since(team, organization):
    scheduled = _create_export(team, name="scheduled")
    on_demand = testing.create_batch_export_on_demand(team.pk, destination_type=FILE_DOWNLOAD, destination_config={})
    _create_run(batch_export_id=scheduled, finished_at=IN_WINDOW, records_completed=10)
    _create_run(on_demand_id=on_demand, finished_at=IN_WINDOW, records_completed=7)
    _create_run(batch_export_id=scheduled, finished_at=WINDOW_BEGIN - dt.timedelta(hours=1), records_completed=100)

    other_team = create_team(organization=organization)
    _create_run(batch_export_id=_create_export(other_team, name="other"), finished_at=IN_WINDOW, records_completed=100)

    assert api.count_billable_rows_exported([team.pk], WINDOW_BEGIN) == 17


def test_active_batch_exports_excludes_paused_and_deleted_exports(team):
    _create_export(team, name="running")
    _create_export(team, name="paused", paused=True)
    # Deletion leaves paused False, so a deleted export only drops out on the deleted filter.
    deleted = _create_export(team, name="deleted")
    testing.update_batch_export(deleted, team_id=team.pk, deleted=True)

    # The query spans every team, so read this team's row rather than the whole list.
    totals = {row.team_id: row.total for row in api.get_teams_with_active_batch_exports()}
    assert totals[team.pk] == 1


def test_latest_failed_runs_reports_only_exports_whose_most_recent_run_failed(team):
    recovered = _create_export(team, name="recovered")
    _create_run(
        batch_export_id=recovered,
        finished_at=IN_WINDOW,
        status=BatchExportRun.Status.FAILED,
        created_at=IN_WINDOW,
    )
    _create_run(batch_export_id=recovered, finished_at=IN_WINDOW, created_at=IN_WINDOW + dt.timedelta(hours=1))

    failing = _create_export(team, name="failing")
    _create_run(batch_export_id=failing, finished_at=IN_WINDOW, created_at=IN_WINDOW)
    _create_run(
        batch_export_id=failing,
        finished_at=IN_WINDOW + dt.timedelta(hours=1),
        status=BatchExportRun.Status.TIMEDOUT,
        created_at=IN_WINDOW + dt.timedelta(hours=1),
    )

    assert api.list_latest_failed_runs(team.pk) == [
        contracts.FailedBatchExportRun(
            export_id=failing,
            export_name="failing",
            error=None,
            failed_at=IN_WINDOW + dt.timedelta(hours=1),
        )
    ]


@pytest.mark.parametrize("field", ["paused", "deleted"])
def test_latest_failed_runs_ignores_paused_and_deleted_exports(team, field):
    export_id = _create_export(team)
    _create_run(batch_export_id=export_id, finished_at=IN_WINDOW, status=BatchExportRun.Status.FAILED)
    testing.update_batch_export(export_id, team_id=team.pk, **{field: True})

    assert api.list_latest_failed_runs(team.pk) == []


def test_run_failure_describes_a_scheduled_export(team):
    export_id = _create_export(team, name="nightly")
    run_id = _create_run(batch_export_id=export_id, finished_at=IN_WINDOW, status=BatchExportRun.Status.FAILED)

    failure = api.get_run_failure(run_id, team.pk)

    assert failure is not None
    assert (failure.run_id, failure.team_id, failure.export_id, failure.export_name) == (
        run_id,
        team.pk,
        export_id,
        "nightly",
    )


def test_run_failure_is_none_for_an_on_demand_export(team):
    on_demand = testing.create_batch_export_on_demand(team.pk, destination_type=FILE_DOWNLOAD, destination_config={})
    run_id = _create_run(on_demand_id=on_demand, finished_at=IN_WINDOW, status=BatchExportRun.Status.FAILED)

    assert api.get_run_failure(run_id, team.pk) is None


def test_batch_export_by_name_carries_the_event_filters_and_no_destination_secrets(team):
    export_id = _create_export(
        team,
        name="migration",
        destination_type=HTTP,
        config={
            "url": "https://example.com/batch",
            "token": "totally-made-up-token",
            "exclude_events": ["$pageview"],
        },
    )

    detail = api.get_batch_export_by_name(team.pk, "migration", HTTP)

    assert detail is not None
    assert detail.id == export_id
    assert detail.team_id == team.pk
    assert detail.interval == "hour"
    assert detail.destination_type == HTTP
    assert detail.exclude_events == ("$pageview",)
    assert detail.include_events == ()
    assert "totally-made-up-token" not in str(detail)


@override_settings(BATCH_EXPORTS_NEW_EVENTS_TABLE_ROLLOUT_PERCENTAGE=0)
def test_batch_export_configuration_leaves_out_the_restrictions_its_schema_was_saved_with(team):
    with mock.patch(
        "products.access_control.backend.facade.api.get_restricted_properties_with_group_type_index_for_team",
        return_value={RestrictedProperty(name="secret", property_type=PropertyDefinition.Type.EVENT)},
    ):
        schema = build_events_query_schema(team.pk, None, "SELECT properties AS props, event FROM events")
    export_id = _create_export(team, name="custom", destination_type=HTTP)
    testing.update_batch_export(export_id, team_id=team.pk, schema=schema)

    configuration = api.get_batch_export(team.pk, export_id, include_latest_runs=False)

    assert configuration.schema is not None
    assert "secret" not in json.dumps(configuration.schema)
    assert configuration.schema["hogql_query"] == schema["hogql_query"]
    assert configuration.schema["fields"] == schema["fields"]


def test_batch_export_by_name_is_none_when_nothing_matches(team):
    _create_export(team, name="migration", destination_type=HTTP)

    assert api.get_batch_export_by_name(team.pk, "migration", AWS_S3) is None


def test_batch_export_by_name_rejects_an_ambiguous_match(team):
    _create_export(team, name="migration", destination_type=HTTP)
    _create_export(team, name="migration", destination_type=HTTP)

    with pytest.raises(api.MultipleBatchExportsError):
        api.get_batch_export_by_name(team.pk, "migration", HTTP)


def test_latest_run_is_by_creation_and_latest_completed_run_is_by_finish(team):
    export_id = _create_export(team)
    finished_last = _create_run(
        batch_export_id=export_id,
        finished_at=IN_WINDOW + dt.timedelta(hours=2),
        created_at=IN_WINDOW,
    )
    _create_run(
        batch_export_id=export_id,
        finished_at=IN_WINDOW + dt.timedelta(hours=1),
        created_at=IN_WINDOW + dt.timedelta(hours=1),
    )
    created_last = _create_run(
        batch_export_id=export_id,
        finished_at=IN_WINDOW + dt.timedelta(hours=3),
        status=BatchExportRun.Status.FAILED,
        created_at=IN_WINDOW + dt.timedelta(hours=2),
    )

    latest = api.get_latest_run(export_id, team.pk)
    latest_completed = api.get_latest_completed_run(export_id, team.pk)

    assert latest is not None and latest.id == created_last
    assert latest_completed is not None and latest_completed.id == finished_last


def test_backfills_for_export_lists_every_backfill_newest_first_within_the_team(team, organization):
    export_id = _create_export(team)
    backfill_ids = []
    for offset in (2, 0, 1):
        backfill_id = testing.create_backfill(
            export_id,
            team_id=team.pk,
            status=BatchExportBackfill.Status.COMPLETED,
            start_at=IN_WINDOW - dt.timedelta(days=offset),
        )
        BatchExportBackfill.objects.filter(id=backfill_id).update(created_at=IN_WINDOW + dt.timedelta(hours=offset))
        backfill_ids.append(backfill_id)
    other_team = create_team(organization=organization)

    assert [backfill.id for backfill in api.list_backfills_for_export(export_id, team.pk)] == [
        backfill_ids[0],
        backfill_ids[2],
        backfill_ids[1],
    ]
    assert api.list_backfills_for_export(export_id, other_team.pk) == []


@pytest.mark.parametrize("scope", ["other_team", "other_export"])
def test_runs_and_backfills_are_scoped_to_the_team_and_export(team, organization, scope):
    export_id = _create_export(team)
    run_id = _create_run(batch_export_id=export_id, finished_at=IN_WINDOW, status=BatchExportRun.Status.RUNNING)
    backfill_id = testing.create_backfill(export_id, team_id=team.pk, status=BatchExportBackfill.Status.RUNNING)
    if scope == "other_team":
        team_id, scoped_export_id = create_team(organization=organization).pk, export_id
    else:
        team_id, scoped_export_id = team.pk, _create_export(team, name="other")
    every_run = contracts.BatchExportRunFilters(
        created=contracts.DatetimeRange(
            start=dt.datetime(2000, 1, 1, tzinfo=dt.UTC), end=dt.datetime.now(dt.UTC) + dt.timedelta(days=1)
        )
    )
    page = CursorPageRequest(ordering=("-created_at",), after=(), offset=0, limit=10)

    own_runs = api.list_batch_export_runs(team.pk, export_id, filters=every_run, page=page)
    assert [run.id for run in own_runs.results] == [run_id]
    assert api.list_batch_export_runs(team_id, scoped_export_id, filters=every_run, page=page).results == []
    assert api.list_batch_export_backfills(team_id, scoped_export_id, page=page).results == []
    # A leaked run or backfill would get past the lookup and reach Temporal instead of raising.
    for read_run in (api.get_batch_export_run, api.retry_batch_export_run, api.cancel_batch_export_run):
        with pytest.raises(contracts.BatchExportRunNotFoundError):
            read_run(team_id, scoped_export_id, run_id)
    for read_backfill in (api.get_batch_export_backfill, api.cancel_batch_export_backfill):
        with pytest.raises(contracts.BatchExportBackfillNotFoundError):
            read_backfill(team_id, scoped_export_id, backfill_id)
    if scope == "other_team":
        with pytest.raises(contracts.BatchExportNotFoundError):
            api.create_batch_export_backfill(team_id, export_id, start_at=None, end_at=None)


@pytest.mark.parametrize("scope", ["other_team", "deleted"])
def test_pause_unpause_and_delete_refuse_another_teams_or_a_deleted_export(team, organization, scope):
    export_id = _create_export(team, paused=True)
    if scope == "other_team":
        team_id = create_team(organization=organization).pk
    else:
        team_id = team.pk
        testing.update_batch_export(export_id, team_id=team.pk, deleted=True)

    # A leaked lookup would pause silently, reach Temporal to unpause, or run the delete.
    with pytest.raises(contracts.BatchExportNotFoundError):
        api.pause_batch_export(team_id, export_id, note="pause")
    with pytest.raises(contracts.BatchExportNotFoundError):
        api.unpause_batch_export(team_id, export_id, note="unpause", backfill=False)
    with pytest.raises(contracts.BatchExportNotFoundError):
        api.delete_batch_export(export_id, team_id)

    export = BatchExport.objects.get(id=export_id)
    assert (export.paused, export.deleted) == (True, scope == "deleted")


@pytest.mark.parametrize(
    ("schedule_missing", "failure"), [(False, None), (True, None), (False, "timeout"), (False, "rpc")]
)
def test_deleting_team_batch_exports_waits_for_active_workflows(
    team: Team, schedule_missing: bool, failure: Literal["timeout", "rpc"] | None
) -> None:
    export_id = _create_export(team)
    export = BatchExport.objects.get(id=export_id)
    backfill = BatchExportBackfill.objects.create(
        team=team, batch_export=export, status=BatchExportBackfill.Status.RUNNING
    )
    run = BatchExportRun.objects.create(
        batch_export=export, status=BatchExportRun.Status.STARTING, data_interval_end=IN_WINDOW
    )
    scheduled_workflow_id = f"{export_id}-{WINDOW_END:%Y-%m-%dT%H:%M:%S}Z"
    late_workflow_id = f"{export_id}-{WINDOW_END + dt.timedelta(hours=1):%Y-%m-%dT%H:%M:%S}Z"
    initial_workflow_ids = {backfill.workflow_id, run.workflow_id, scheduled_workflow_id}
    active = initial_workflow_ids.copy()
    cancellation_requests: set[str] = set()
    schedule_exists = not schedule_missing
    failure_triggered = False
    deadline: asyncio.Timeout | None = None
    timeout_seconds = 12.5

    def cancellation_timeout(seconds: float) -> asyncio.Timeout:
        nonlocal deadline
        assert seconds == timeout_seconds
        deadline = asyncio.timeout(None)
        return deadline

    async def delete_schedule() -> None:
        nonlocal schedule_exists
        if not schedule_exists:
            raise temporalio.service.RPCError("schedule not found", temporalio.service.RPCStatusCode.NOT_FOUND, b"")
        schedule_exists = False

    async def list_workflows(*, query: str) -> AsyncIterator[SimpleNamespace]:
        if f'TemporalScheduledById = "{export_id}"' in query:
            for workflow_id in (scheduled_workflow_id, late_workflow_id):
                if workflow_id in active:
                    yield SimpleNamespace(id=workflow_id)

    def get_workflow_handle(workflow_id: str, *, run_id: str | None = None) -> SimpleNamespace:
        execution_id = f"{workflow_id}-execution"

        async def describe() -> SimpleNamespace:
            status = WorkflowExecutionStatus.RUNNING if workflow_id in active else WorkflowExecutionStatus.CANCELED
            return SimpleNamespace(status=status, run_id=execution_id)

        async def cancel() -> None:
            assert not schedule_exists
            assert workflow_id in active
            assert run_id == execution_id
            assert workflow_id not in cancellation_requests
            cancellation_requests.add(workflow_id)

        async def result() -> None:
            nonlocal failure_triggered
            assert initial_workflow_ids <= cancellation_requests
            assert await BatchExportRun.objects.filter(id=run.id).aexists()
            assert await BatchExportBackfill.objects.filter(id=backfill.id).aexists()
            if workflow_id == scheduled_workflow_id and failure is not None:
                failure_triggered = True
                if failure == "rpc":
                    raise temporalio.service.RPCError("unavailable", temporalio.service.RPCStatusCode.UNAVAILABLE, b"")
                if failure == "timeout":
                    assert deadline is not None
                    deadline.reschedule(asyncio.get_running_loop().time())
                    await asyncio.Event().wait()
            active.remove(workflow_id)
            if workflow_id == backfill.workflow_id:
                active.add(late_workflow_id)
            raise WorkflowFailureError(cause=CancelledError())

        return SimpleNamespace(id=workflow_id, run_id=run_id, describe=describe, cancel=cancel, result=result)

    temporal = SimpleNamespace(
        get_schedule_handle=lambda _: SimpleNamespace(delete=delete_schedule),
        list_workflows=list_workflows,
        get_workflow_handle=get_workflow_handle,
    )
    with (
        mock.patch("products.batch_exports.backend.facade.api._get_temporal_client", return_value=temporal),
        mock.patch("products.batch_exports.backend.facade.api.monotonic", return_value=0),
        mock.patch(
            "products.batch_exports.backend.logic.team_deletion.timeout",
            side_effect=cancellation_timeout,
        ),
    ):
        api.delete_batch_exports_for_teams([team.pk], cancellation_timeout_seconds=timeout_seconds)

    assert not schedule_exists
    assert failure_triggered is (failure is not None)
    assert initial_workflow_ids <= cancellation_requests
    assert not BatchExport.objects.filter(id=export_id).exists()
    assert not BatchExportDestination.objects.filter(id=export.destination_id).exists()
    assert not BatchExportRun.objects.filter(id=run.id).exists()
    assert not BatchExportBackfill.objects.filter(id=backfill.id).exists()
    if failure is None:
        assert not active
        assert late_workflow_id in cancellation_requests


@pytest.mark.parametrize("visibility_returns_partial_results", [False, True])
def test_deleting_team_batch_exports_cancels_known_workflows_when_visibility_fails(
    team: Team, visibility_returns_partial_results: bool
) -> None:
    export = BatchExport.objects.get(id=_create_export(team))
    run = BatchExportRun.objects.create(
        batch_export=export, status=BatchExportRun.Status.STARTING, data_interval_end=IN_WINDOW
    )
    backfill = BatchExportBackfill.objects.create(
        team=team, batch_export=export, status=BatchExportBackfill.Status.RUNNING
    )
    visible_workflow_id = f"{export.id}-{WINDOW_END:%Y-%m-%dT%H:%M:%S}Z"
    expected = {run.workflow_id, backfill.workflow_id}
    if visibility_returns_partial_results:
        expected.add(visible_workflow_id)
    cancellations: set[str] = set()

    async def list_workflows(*, query: str) -> AsyncIterator[SimpleNamespace]:
        if visibility_returns_partial_results and "TemporalScheduledById" in query:
            yield SimpleNamespace(id=visible_workflow_id)
        raise temporalio.service.RPCError("visibility unavailable", temporalio.service.RPCStatusCode.UNAVAILABLE, b"")

    def get_workflow_handle(workflow_id: str, *, run_id: str | None = None) -> SimpleNamespace:
        async def describe() -> SimpleNamespace:
            status = (
                WorkflowExecutionStatus.CANCELED if workflow_id in cancellations else WorkflowExecutionStatus.RUNNING
            )
            return SimpleNamespace(status=status, run_id="run")

        async def cancel() -> None:
            cancellations.add(workflow_id)

        return SimpleNamespace(id=workflow_id, run_id=run_id, describe=describe, cancel=cancel, result=mock.AsyncMock())

    temporal = SimpleNamespace(
        get_schedule_handle=lambda _: SimpleNamespace(delete=mock.AsyncMock()),
        list_workflows=list_workflows,
        get_workflow_handle=get_workflow_handle,
    )
    with mock.patch("products.batch_exports.backend.facade.api._get_temporal_client", return_value=temporal):
        api.delete_batch_exports_for_teams([team.pk])

    assert cancellations == expected
    assert not BatchExport.objects.filter(id=export.id).exists()


def test_deleting_team_batch_exports_requests_all_cancellations_before_waiting(team: Team) -> None:
    export_ids = {_create_export(team, name=f"export {i}") for i in range(3)}
    schedules = {str(export_id) for export_id in export_ids}
    active = {f"{export_id}-{WINDOW_END:%Y-%m-%dT%H:%M:%S}Z" for export_id in export_ids}
    expected_requests = active.copy()
    cancellation_requests: set[str] = set()
    clock = 0.0
    timeouts: list[float] = []

    async def delete_schedule(schedule_id: str) -> None:
        nonlocal clock
        schedules.remove(schedule_id)
        clock += 10

    async def list_workflows(*, query: str) -> AsyncIterator[SimpleNamespace]:
        for export_id in export_ids:
            if f'TemporalScheduledById = "{export_id}"' in query:
                yield SimpleNamespace(id=f"{export_id}-{WINDOW_END:%Y-%m-%dT%H:%M:%S}Z")

    def get_workflow_handle(workflow_id: str, *, run_id: str | None = None) -> SimpleNamespace:
        async def cancel() -> None:
            assert not schedules
            cancellation_requests.add(workflow_id)

        async def result() -> None:
            assert cancellation_requests == expected_requests
            active.remove(workflow_id)
            raise WorkflowFailureError(cause=CancelledError())

        return SimpleNamespace(
            describe=mock.AsyncMock(return_value=SimpleNamespace(status=WorkflowExecutionStatus.RUNNING, run_id="run")),
            cancel=cancel,
            result=result,
        )

    def cancellation_timeout(seconds: float) -> asyncio.Timeout:
        timeouts.append(seconds)
        return asyncio.timeout(None)

    temporal = SimpleNamespace(
        get_schedule_handle=lambda schedule_id: SimpleNamespace(delete=lambda: delete_schedule(schedule_id)),
        list_workflows=list_workflows,
        get_workflow_handle=get_workflow_handle,
    )
    with (
        mock.patch("products.batch_exports.backend.facade.api._get_temporal_client", return_value=temporal),
        mock.patch("products.batch_exports.backend.facade.api.monotonic", side_effect=lambda: clock),
        mock.patch("products.batch_exports.backend.logic.team_deletion.timeout", side_effect=cancellation_timeout),
    ):
        api.delete_batch_exports_for_teams([team.pk], cancellation_timeout_seconds=60)

    assert timeouts == [30]
    assert not active
    assert not schedules
    assert not BatchExport.objects.filter(id__in=export_ids).exists()


def test_workflows_backfill_export_is_a_paused_hourly_events_export_for_the_hog_function(team, organization):
    user = User.objects.create_and_join(organization=organization, email="backfiller@example.com", password=None)
    hog_function_id = uuid.uuid4()
    event_filters: list[dict[str, object]] = [
        {"key": "$browser", "operator": "exact", "type": "event", "value": ["Firefox"]}
    ]

    with mock.patch("products.batch_exports.backend.service.sync_batch_export") as sync_batch_export:
        ref = api.create_workflows_backfill_export(
            team.pk,
            hog_function_id=hog_function_id,
            name="My destination",
            event_filters=event_filters,
            last_modified_by_id=user.pk,
        )

    sync_batch_export.assert_called_once()
    batch_export = BatchExport.objects.select_related("destination").get(id=ref.id, team_id=team.pk)
    assert ref.name == "My destination"
    assert (
        batch_export.paused,
        batch_export.interval,
        batch_export.model,
        batch_export.filters,
        batch_export.last_modified_by_id,
    ) == (True, "hour", BatchExport.Model.EVENTS, event_filters, user.pk)
    assert batch_export.destination.type == WORKFLOWS
    assert batch_export.destination.config == {"hog_function_id": str(hog_function_id)}


def test_workflows_backfill_export_rejects_bad_filters_before_it_schedules_anything(team):
    with (
        mock.patch("products.batch_exports.backend.service.sync_batch_export") as sync_batch_export,
        pytest.raises(contracts.InvalidBatchExportFilters),
    ):
        api.create_workflows_backfill_export(
            team.pk,
            hog_function_id=uuid.uuid4(),
            name="My destination",
            event_filters=[{"id": "$pageview", "type": "events"}],
            last_modified_by_id=1,
        )

    sync_batch_export.assert_not_called()
    assert not BatchExport.objects.filter(team_id=team.pk).exists()


@pytest.fixture
def temporal():
    return sync_connect()


def _describe_schedule(temporal: Client, schedule_id: str):
    return async_to_sync(temporal.get_schedule_handle(schedule_id).describe)()


def test_creating_and_deleting_a_batch_export_manages_its_temporal_schedule(team, temporal):
    detail = api.create_batch_export(
        team.pk,
        name="facade export",
        destination_type=NOOP,
        destination_config={},
        interval="hour",
    )

    try:
        assert _describe_schedule(temporal, str(detail.id)).id == str(detail.id)
    finally:
        api.delete_batch_export(detail.id, team.pk)

    assert BatchExport.objects.get(id=detail.id).deleted is True
    with pytest.raises(temporalio.service.RPCError):
        _describe_schedule(temporal, str(detail.id))


def test_destination_test_step_refuses_an_integration_from_another_team(team, organization):
    other_team = create_team(organization=organization)
    integration = Integration.objects.create(
        team=other_team,
        kind=Integration.IntegrationKind.DATABRICKS,
        integration_id="example-server-hostname",
        config={"server_hostname": "example-server-hostname"},
        sensitive_config={"client_id": "fake-client-id", "client_secret": "fake-client-secret"},
    )

    with (
        mock.patch("products.batch_exports.backend.destination_tests.get_destination_test"),
        pytest.raises(IntegrationNotFound),
    ):
        api.run_destination_test_step(
            team.pk,
            destination_type="Databricks",
            config={"http_path": "fake-http-path", "catalog": "catalog", "schema": "schema", "table_name": "events"},
            integration_id=integration.id,
            step=0,
        )
