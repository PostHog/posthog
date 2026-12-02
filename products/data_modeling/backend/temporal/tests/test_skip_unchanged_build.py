import datetime as dt
import dataclasses

import pytest
from unittest.mock import AsyncMock, patch

import pytest_asyncio
from temporalio.testing import ActivityEnvironment

from posthog.sync import database_sync_to_async

from products.data_modeling.backend.facade.models import (
    DAG,
    DataModelingJob,
    DataModelingJobStatus,
    DataWarehouseSavedQuery,
    Node,
    NodeType,
)
from products.data_modeling.backend.temporal.activities import (
    SkipUnchangedBuildInputs,
    SkipUnchangedBuildResult,
    SucceedMaterializationInputs,
    skip_unchanged_build_activity,
    succeed_materialization_activity,
)
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.pipelines import CDPProducer
from products.warehouse_sources.backend.facade.temporal import AccountPropertyRowSink, PersonPropertyRowSink
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]

WORKFLOW_ID = "materialize-view-dag-node-2026-08-07T11:17:00Z"
SYNCED_AT = dt.datetime(2026, 8, 1, 12, tzinfo=dt.UTC)
# The activity compares its start time with the real clock to see whether its workflow still waits.
STARTS_IN_TIME = dt.datetime(2999, 1, 1, tzinfo=dt.UTC)
STARTED_LONG_AGO = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)
COLUMNS = {"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64", "schema_valid": True}}


def _model_over_an_import(team) -> tuple[Node, ExternalDataSchema]:
    credential = DataWarehouseCredential.objects.create(team=team, access_key="fake", access_secret="fake")
    source = ExternalDataSource.objects.create(
        team=team,
        source_id="source_id",
        connection_id="connection_id",
        status=ExternalDataSource.Status.COMPLETED,
        source_type=ExternalDataSourceType.STRIPE,
        prefix="",
    )

    def table(name: str, **fields: object) -> DataWarehouseTable:
        return DataWarehouseTable.objects.create(
            team=team,
            name=name,
            format="Parquet",
            credential=credential,
            url_pattern=f"https://example.com/{name}/*.parquet",
            columns=COLUMNS,
            **fields,
        )

    orders = table("orders_raw", external_data_source=source)
    schema = ExternalDataSchema.objects.create(
        name="orders_raw",
        team=team,
        source=source,
        table=orders,
        last_synced_at=SYNCED_AT,
        initial_sync_complete=True,
    )
    saved_query = DataWarehouseSavedQuery.objects.create(
        team=team,
        name="orders_report",
        query={"kind": "HogQLQuery", "query": "SELECT id FROM orders_raw"},
        columns={"id": "Int64"},
        table=table("orders_report"),
        is_materialized=True,
    )
    dag = DAG.objects.create(team=team, name="skip-unchanged-dag")
    node = Node.objects.create(team=team, saved_query=saved_query, dag=dag, type=NodeType.MAT_VIEW)
    return node, schema


@pytest_asyncio.fixture
async def model_over_an_import(ateam):
    node, schema = await database_sync_to_async(_model_over_an_import)(ateam)
    yield node, schema
    # The node protects its saved query, which would block the team's teardown.
    await database_sync_to_async(DAG.objects.filter(id=node.dag_id).delete)()


async def _scheduled_run(
    node: Node, run_id: str, *, started_time: dt.datetime = STARTS_IN_TIME
) -> SkipUnchangedBuildResult:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info,
        workflow_id=WORKFLOW_ID,
        workflow_run_id=run_id,
        started_time=started_time,
        start_to_close_timeout=dt.timedelta(minutes=2),
    )
    return await env.run(
        skip_unchanged_build_activity,
        SkipUnchangedBuildInputs(team_id=node.team_id, node_id=str(node.id), dag_id=str(node.dag_id)),
    )


async def _build(node: Node, input_snapshot: str | None) -> DataModelingJob:
    job = await database_sync_to_async(DataModelingJob.objects.create)(
        team_id=node.team_id, saved_query_id=node.saved_query_id, status=DataModelingJobStatus.RUNNING
    )
    await ActivityEnvironment().run(
        succeed_materialization_activity,
        SucceedMaterializationInputs(
            team_id=node.team_id,
            node_id=str(node.id),
            dag_id=str(node.dag_id),
            job_id=str(job.id),
            row_count=5,
            duration_seconds=1.0,
            input_snapshot=input_snapshot,
        ),
    )
    return job


@database_sync_to_async
def _runs(node: Node) -> list[tuple[object, ...]]:
    return list(
        DataModelingJob.objects.filter(saved_query_id=node.saved_query_id)
        .order_by("created_at")
        .values_list("status", "run_mode", "rows_materialized", "query_count")
    )


async def test_a_scheduled_run_over_unchanged_inputs_is_recorded_as_completed_without_a_build(model_over_an_import):
    node, schema = model_over_an_import

    first = await _scheduled_run(node, "run-1")
    assert (first.unchanged_job_id, first.build_reason) == (None, "no_previous_run")
    await _build(node, first.input_snapshot)

    second = await _scheduled_run(node, "run-2")
    retried = await _scheduled_run(node, "run-2")
    assert second.unchanged_job_id is not None
    assert retried.unchanged_job_id == second.unchanged_job_id
    assert await _runs(node) == [("Completed", None, 5, None), ("Completed", "unchanged", 0, 0)]
    await database_sync_to_async(node.refresh_from_db)()
    assert node.properties["system"]["last_run_job_id"] == second.unchanged_job_id
    assert node.properties["system"]["last_run_rows"] == 5

    schema.last_synced_at = SYNCED_AT + dt.timedelta(hours=1)
    await database_sync_to_async(schema.save)()

    third = await _scheduled_run(node, "run-3")
    assert (third.unchanged_job_id, third.build_reason) == (None, "source_changed")


@pytest.mark.parametrize("consumer", [CDPProducer, PersonPropertyRowSink, AccountPropertyRowSink])
async def test_a_model_that_feeds_a_row_consumer_builds_on_every_scheduled_run(model_over_an_import, consumer):
    node, _ = model_over_an_import
    first = await _scheduled_run(node, "run-1")
    await _build(node, first.input_snapshot)

    with patch.object(consumer, "should_run", AsyncMock(return_value=True)):
        second = await _scheduled_run(node, "run-2")

    assert (second.unchanged_job_id, second.build_reason) == (None, "feeds_a_row_consumer")
    assert second.input_snapshot is not None


async def test_a_check_that_outlived_its_time_limit_records_nothing(model_over_an_import):
    node, _ = model_over_an_import
    first = await _scheduled_run(node, "run-1")
    await _build(node, first.input_snapshot)

    overran = await _scheduled_run(node, "run-2", started_time=STARTED_LONG_AGO)

    assert (overran.unchanged_job_id, overran.build_reason) == (None, "check_overran")
    assert [run_mode for _, run_mode, *_ in await _runs(node)] == [None]


async def test_a_run_that_started_during_the_check_is_not_hidden_by_an_unchanged_record(model_over_an_import):
    node, _ = model_over_an_import
    first = await _scheduled_run(node, "run-1")
    await _build(node, first.input_snapshot)

    async def another_run_starts() -> bool:
        await database_sync_to_async(DataModelingJob.objects.create)(
            team_id=node.team_id, saved_query_id=node.saved_query_id, status=DataModelingJobStatus.RUNNING
        )
        return False

    with patch.object(CDPProducer, "should_run", AsyncMock(side_effect=another_run_starts)):
        second = await _scheduled_run(node, "run-2")

    assert (second.unchanged_job_id, second.build_reason) == (None, "another_run_started")
    assert [status for status, *_ in await _runs(node)] == ["Completed", "Running"]
