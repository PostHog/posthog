import asyncio
import datetime as dt
import dataclasses

import pytest
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.test import override_settings

import pyarrow as pa
import deltalake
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
from products.data_modeling.backend.temporal.activities.materialize_view import get_aws_storage_options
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
PUBLISHED_FOLDER = "orders_report__query_1"
DELTA_TABLE_FOLDER = "orders_report"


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
        table=table("orders_report", queryable_folder=PUBLISHED_FOLDER),
        is_materialized=True,
    )
    dag = DAG.objects.create(team=team, name="skip-unchanged-dag")
    node = Node.objects.create(team=team, saved_query=saved_query, dag=dag, type=NodeType.MAT_VIEW)
    return node, schema


def _model_folder(node: Node) -> str:
    assert node.saved_query_id is not None
    return f"team_{node.team_id}_model_{node.saved_query_id.hex}/modeling"


async def _delete_folder(minio_client, bucket_name: str, prefix: str) -> None:
    listed = await minio_client.list_objects_v2(Bucket=bucket_name, Prefix=prefix)
    await minio_client.delete_objects(
        Bucket=bucket_name, Delete={"Objects": [{"Key": item["Key"]} for item in listed["Contents"]]}
    )


@pytest_asyncio.fixture
async def model_over_an_import(ateam, minio_client, bucket_name):
    storage = override_settings(
        BUCKET_URL=f"s3://{bucket_name}",
        DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
        DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
        DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
    )
    with storage:
        node, schema = await database_sync_to_async(_model_over_an_import)(ateam)
        model_folder = _model_folder(node)
        await minio_client.put_object(
            Bucket=bucket_name, Key=f"{model_folder}/{PUBLISHED_FOLDER}/part-0.parquet", Body=b"published"
        )
        await asyncio.to_thread(
            deltalake.write_deltalake,
            f"s3://{bucket_name}/{model_folder}/{DELTA_TABLE_FOLDER}",
            pa.table({"id": [1]}),
            storage_options=get_aws_storage_options(),
        )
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


@pytest.mark.parametrize("lost_folder", [PUBLISHED_FOLDER, DELTA_TABLE_FOLDER])
async def test_a_model_whose_files_are_gone_from_storage_builds(
    model_over_an_import, minio_client, bucket_name, lost_folder: str
):
    node, _ = model_over_an_import
    first = await _scheduled_run(node, "run-1")
    await _build(node, first.input_snapshot)
    await _delete_folder(minio_client, bucket_name, f"{_model_folder(node)}/{lost_folder}/")

    second = await _scheduled_run(node, "run-2")

    assert (second.unchanged_job_id, second.build_reason) == (None, "output_missing")
    assert second.input_snapshot is not None
