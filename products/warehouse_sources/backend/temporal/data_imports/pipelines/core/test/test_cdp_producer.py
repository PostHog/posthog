import os
import json
import uuid
import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from io import BytesIO

import pytest
from unittest import mock
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.db.utils import OperationalError as DjangoOperationalError

import pyarrow as pa
import pyarrow.parquet as pq
from asgiref.sync import sync_to_async
from parameterized import parameterized
from redis.crc import key_slot

from posthog.redis import get_async_client

from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_emitted_rows import (
    EmittedRowStore,
    emitted_rows_key,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer import (
    CDPProducer,
    CDPProducerDeliveryError,
    ProduceCheckpoint,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.staging_object_store import (
    ObjectStoreConfigurationError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource
from products.warehouse_sources.backend.temporal.data_imports.util import PostHogInternalDatabaseError
from products.warehouse_sources.backend.types import ExternalDataSourceType
from products.workflows.backend.facade.testing import acreate_workflow_for_test


def _patch_async_producer_scope(mock_producer):
    """Stub async_producer_scope so the context manager yields a mock producer."""

    @asynccontextmanager
    async def _scope(**_kwargs):
        yield mock_producer

    return patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.async_producer_scope",
        _scope,
    )


def _successful_produce_mock() -> mock.AsyncMock:
    def delivery(**_kwargs: object) -> asyncio.Future[None]:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future

    return mock.AsyncMock(side_effect=delivery)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_run_no_hog_function(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("schema_name", "linked_table_name", "hogql_table_name"),
    [
        ("public.widgets", "postgres_widgets", "postgres.widgets"),
        ("public.widgets", None, "postgres.public__widgets"),
    ],
)
async def test_should_run_with_matching_hog_function(team, schema_name, linked_table_name, hogql_table_name):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = (
        await sync_to_async(DataWarehouseTable.objects.create)(
            team=team, name=linked_table_name, external_data_source=source
        )
        if linked_table_name
        else None
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name=schema_name, source=source, table=table
    )
    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": hogql_table_name}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.get_dot_notated_table_name() == hogql_table_name
    assert await producer.should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_not_produce_table_with_disabled_matching_hog_function(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=False,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "postgres.table_1"}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_not_produce_table_with_deleted_matching_hog_function(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        deleted=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "postgres.table_1"}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_run_with_new_style_table_name(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "postgres.table_1"}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_run_with_source_prefix(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES, prefix="eu"
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="eupostgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "postgres.eu.table_1"}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_run_with_leading_underscore_source_prefix(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES, prefix="_eu"
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="_eupostgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "postgres.eu.table_1"}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_run_with_matching_hog_flow(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await acreate_workflow_for_test(
        team_id=team.id,
        status="active",
        trigger={"type": "data-warehouse-table", "table_name": "postgres.table_1"},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_not_produce_table_with_draft_hog_flow(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await acreate_workflow_for_test(
        team_id=team.id,
        status="draft",
        trigger={"type": "data-warehouse-table", "table_name": "postgres.table_1"},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_not_produce_table_with_non_matching_hog_flow_table(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await acreate_workflow_for_test(
        team_id=team.id,
        status="active",
        trigger={"type": "data-warehouse-table", "table_name": "postgres.some_other_table"},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_should_run_with_both_hog_function_and_flow(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "postgres.table_1"}]},
    )
    await acreate_workflow_for_test(
        team_id=team.id,
        status="active",
        trigger={"type": "data-warehouse-table", "table_name": "postgres.table_1"},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_cls,message",
    [
        (DjangoOperationalError, "[Errno -2] Name or service not known"),
        # Fd exhaustion opening the connection's selector surfaces as a bare OSError, unwrapped by
        # Django, rather than a DjangoOperationalError — same transient condition, different
        # exception type depending on which connect step runs out of file descriptors first.
        (OSError, "[Errno 24] Too many open files"),
    ],
)
async def test_should_run_posthog_database_connection_failure_stays_retryable(
    error_cls: type[Exception], message: str, team
):
    # `should_run` queries PostHog's own database (HogFunction/HogFlow), not the
    # source being synced. A transient connection failure there (e.g. a DNS blip resolving our
    # host) surfaces the same "Name or service not known" wording a customer's misconfigured
    # source host would, so it must be re-raised as PostHogInternalDatabaseError to avoid being
    # misclassified as non-retryable by the source's `get_non_retryable_errors`.
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.has_enabled_hog_function_for_warehouse_table",
        side_effect=error_cls(message),
    ):
        with pytest.raises(PostHogInternalDatabaseError) as exc_info:
            await producer.should_run()

    non_retryable = PostgresSource().get_non_retryable_errors()
    error_msg = str(exc_info.value)
    is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
    assert not is_non_retryable, f"A PostHog-side DB connection failure must stay retryable: {error_msg}"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_produce_to_kafka_from_s3_includes_table_name(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    test_data = pa.table({"id": [1], "name": ["Alice"]})
    parquet_buffer = BytesIO()
    pq.write_table(test_data, parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_fs = MagicMock()
    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file = MagicMock()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
    ):
        await producer.produce_to_kafka_from_s3()

    first_call_kwargs = mock_kafka_producer.produce.call_args_list[0][1]
    assert first_call_kwargs["data"]["team_id"] == team.id
    assert first_call_kwargs["data"]["table_name"] == "postgres.table_1"
    assert "id" in first_call_kwargs["data"]["properties"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_produce_to_kafka_from_s3_success(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [
        {"Key": "path/chunk_0.parquet", "type": "file"},
        {"Key": "path/chunk_1.parquet", "type": "file"},
    ]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    test_data = pa.table({"id": [1, 2, 3], "name": ["Alice", "Bob", "Charlie"]})
    parquet_buffer = BytesIO()
    pq.write_table(test_data, parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_fs = MagicMock()
    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file = MagicMock()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
    ):
        await producer.produce_to_kafka_from_s3()

    assert mock_kafka_producer.produce.call_count == 6
    assert mock_kafka_producer.flush.call_count == 2
    assert mock_fs.delete_file.call_count == 2

    first_call_kwargs = mock_kafka_producer.produce.call_args_list[0][1]
    assert first_call_kwargs["data"]["team_id"] == team.id
    assert "properties" in first_call_kwargs["data"]
    assert "id" in first_call_kwargs["data"]["properties"]

    # Each row carries a deterministic event id (valid UUID, stable per distinct row).
    # Both chunks contain the same 3 rows, so we expect 3 unique ids repeated across the 6 messages.
    event_ids = [call[1]["data"]["event_id"] for call in mock_kafka_producer.produce.call_args_list]
    assert all(uuid.UUID(event_id) for event_id in event_ids)
    assert len(set(event_ids)) == 3
    assert event_ids[:3] == event_ids[3:]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_produce_to_kafka_from_s3_with_no_files(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.side_effect = FileNotFoundError()
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    mock_fs = MagicMock()
    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
    ):
        await producer.produce_to_kafka_from_s3()

    mock_kafka_producer.produce.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.capture_exception")
@pytest.mark.parametrize("failure", ["produce", "delivery", "flush", "cancelled"])
async def test_produce_to_kafka_from_s3_kafka_failure(mock_capture_exception, mock_get_s3_client, team, failure):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    delivery: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    if failure == "delivery":
        delivery.set_exception(RuntimeError("Kafka delivery failed"))
    else:
        delivery.set_result(None)
    mock_kafka_producer.produce = mock.AsyncMock(return_value=delivery)
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()
    expected_error: type[BaseException] = CDPProducerDeliveryError
    if failure == "produce":
        mock_kafka_producer.produce.side_effect = RuntimeError("Kafka connection failed")
        expected_error = RuntimeError
    elif failure == "flush":
        mock_kafka_producer.flush.side_effect = RuntimeError("Kafka flush failed")
    elif failure == "cancelled":
        mock_kafka_producer.flush.side_effect = asyncio.CancelledError()
        expected_error = asyncio.CancelledError
    on_checkpoint = mock.Mock()

    test_data = pa.table({"id": [1], "name": ["Alice"]})
    parquet_buffer = BytesIO()
    pq.write_table(test_data, parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_fs = MagicMock()
    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file = MagicMock()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
        pytest.raises(expected_error) as exc,
    ):
        await producer.produce_to_kafka_from_s3(on_checkpoint=on_checkpoint)

    if failure == "cancelled":
        mock_capture_exception.assert_not_called()
    else:
        mock_capture_exception.assert_called_once_with(exc.value)
    if failure in ("delivery", "flush"):
        assert "path/chunk_0.parquet" in str(exc.value)
        assert isinstance(exc.value.__cause__, RuntimeError)
    mock_fs.delete_file.assert_not_called()
    on_checkpoint.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.capture_exception")
async def test_produce_to_kafka_from_s3_s3_read_failure(mock_capture_exception, mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    mock_fs = MagicMock()
    mock_fs.open_input_file.side_effect = Exception("S3 read failed")
    mock_fs.delete_file = MagicMock()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
        pytest.raises(Exception, match="S3 read failed"),
    ):
        await producer.produce_to_kafka_from_s3()

    mock_capture_exception.assert_called_once()
    mock_kafka_producer.produce.assert_not_called()
    mock_fs.delete_file.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.capture_exception")
async def test_produce_to_kafka_from_s3_retries_a_transient_s3_read_failure(
    mock_capture_exception, mock_get_s3_client, team
):
    # A HeadObject 503 that pyarrow surfaces as "AWS Error UNKNOWN" is a known-transient S3 blip
    # (see is_transient_object_store_error), not a bug in our code: the open must be retried in
    # place instead of failing the whole activity.
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    test_data = pa.table({"id": [1], "name": ["Alice"]})
    parquet_buffer = BytesIO()
    pq.write_table(test_data, parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)

    transient_error = OSError(
        "When reading information for key 'chunk_0.parquet' in bucket 'example-bucket': "
        "AWS Error UNKNOWN (HTTP status 503) during HeadObject operation: No response body."
    )
    mock_fs = MagicMock()
    mock_fs.open_input_file.side_effect = [transient_error, mock_file]
    mock_fs.delete_file = MagicMock()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.staging_object_store.asyncio.sleep",
            new=mock.AsyncMock(),
        ),
    ):
        await producer.produce_to_kafka_from_s3()

    assert mock_fs.open_input_file.call_count == 2
    mock_kafka_producer.produce.assert_called_once()
    mock_fs.delete_file.assert_called_once()
    mock_capture_exception.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.capture_exception")
async def test_produce_to_kafka_from_s3_retries_a_transient_s3_delete_failure(
    mock_capture_exception, mock_get_s3_client, team
):
    # S3's SlowDown throttling response on DeleteObject is a known-transient blip (see
    # is_transient_object_store_error), not a bug in our code: unlike the read and write paths,
    # the post-produce cleanup delete used to call fs.delete_file directly with no retry, so a
    # single SlowDown response escaped produce_to_kafka_from_s3 uncaught and was reported as a
    # fresh error-tracking issue instead of being retried.
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    test_data = pa.table({"id": [1], "name": ["Alice"]})
    parquet_buffer = BytesIO()
    pq.write_table(test_data, parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)

    transient_error = OSError(
        "When delete key 'chunk_0.parquet' in bucket 'example-bucket': "
        "AWS Error SLOW_DOWN during DeleteObject operation: Please reduce your request rate."
    )
    mock_fs = MagicMock()
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file.side_effect = [transient_error, None]

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.staging_object_store.asyncio.sleep",
            new=mock.AsyncMock(),
        ),
    ):
        await producer.produce_to_kafka_from_s3()

    assert mock_fs.delete_file.call_count == 2
    mock_kafka_producer.produce.assert_called_once()
    mock_capture_exception.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
@pytest.mark.parametrize("rows_done", [0, 10_002])
async def test_produce_to_kafka_from_s3_with_large_batch(mock_get_s3_client, team, rows_done):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    test_data = pa.table({"id": list(range(15000)), "value": [f"val_{i}" for i in range(15000)]})
    parquet_buffer = BytesIO()
    pq.write_table(test_data, parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_fs = MagicMock()
    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file = MagicMock()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )
    on_checkpoint = mock.Mock()

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.time",
            MagicMock(monotonic=mock.Mock(return_value=0.0)),
        ),
    ):
        await producer.produce_to_kafka_from_s3(
            resume_from=ProduceCheckpoint(file_path="path/chunk_0.parquet", rows_done=rows_done),
            on_checkpoint=on_checkpoint,
        )

    assert [call.kwargs["data"]["properties"]["id"] for call in mock_kafka_producer.produce.call_args_list] == list(
        range(rows_done, 15_000)
    )
    expected_offsets = [10_000, 15_000] if rows_done == 0 else [15_000]
    assert mock_kafka_producer.flush.call_count == len(expected_offsets)
    assert on_checkpoint.call_args_list == [
        mock.call(ProduceCheckpoint(file_path="path/chunk_0.parquet", rows_done=offset)) for offset in expected_offsets
    ]
    mock_fs.delete_file.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_file", ["path/chunk_0.parquet", "path/missing.parquet"])
@pytest.mark.parametrize("seconds_per_row", [0.0, 31.0])
async def test_produce_to_kafka_from_s3_resumes(resume_file: str, seconds_per_row: float) -> None:
    producer = CDPProducer.for_source(team_id=1, schema_id="schema", job_id="job", logger=mock.AsyncMock())
    producer._table_name_cache = "postgres.table"
    files = ["path/chunk_0.parquet", "path/chunk_1.parquet"]
    buffers = []
    for ids in ([1, 2, 3], [4, 5, 6]):
        buffer = BytesIO()
        pq.write_table(pa.table({"id": ids}), buffer)
        buffer.seek(0)
        buffers.append(buffer)

    fs = MagicMock()
    fs.open_input_file.side_effect = buffers
    s3_client = MagicMock()
    s3_client._ls = mock.AsyncMock(return_value=[{"Key": path, "type": "file"} for path in reversed(files)])
    kafka = MagicMock(produce=_successful_produce_mock(), flush=mock.AsyncMock())
    clock = MagicMock(monotonic=mock.Mock(return_value=0.0))

    async def acquire_row() -> None:
        clock.monotonic.return_value += seconds_per_row

    throttle = MagicMock(acquire_row=mock.AsyncMock(side_effect=acquire_row))
    on_checkpoint = mock.Mock()
    with (
        patch.object(producer, "_get_fs", return_value=fs),
        patch.object(producer, "_is_source_schema_stale", new=mock.AsyncMock(return_value=False)),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client"
        ) as get_s3_client,
        patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.time", clock),
        _patch_async_producer_scope(kafka),
    ):
        get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=s3_client)
        await producer.produce_to_kafka_from_s3(
            resume_from=ProduceCheckpoint(file_path=resume_file, rows_done=2),
            on_checkpoint=on_checkpoint,
            throttle=throttle,
        )

    skipped_rows = 2 if resume_file == files[0] else 0
    assert [call.kwargs["data"]["properties"]["id"] for call in kafka.produce.call_args_list] == list(
        range(skipped_rows + 1, 7)
    )
    assert throttle.acquire_row.await_count == 6 - skipped_rows
    expected_checkpoints: list[object] = []
    for file_index, file_path in enumerate(files):
        if seconds_per_row:
            first_offset = skipped_rows + 1 if file_index == 0 else 1
            expected_checkpoints.extend(
                mock.call(ProduceCheckpoint(file_path=file_path, rows_done=offset)) for offset in range(first_offset, 4)
            )
        expected_checkpoints.append(mock.call(ProduceCheckpoint(file_path=file_path, rows_done=3)))
    assert on_checkpoint.call_args_list == expected_checkpoints
    assert fs.delete_file.call_args_list == [mock.call(path) for path in files]


_BROKEN_GET_OBJECT_STREAM = OSError(
    "AWS Error INTERNAL_FAILURE during GetObject operation: Failed to flush response stream (eof: 0, bad: 1)"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read_failures,rows_done,expected_ids,expected_error,file_deleted,last_checkpoint",
    [
        pytest.param([_BROKEN_GET_OBJECT_STREAM, None], 0, [1, 2, 3, 4, 5, 6], None, True, 6, id="transient_resumes"),
        pytest.param(
            [_BROKEN_GET_OBJECT_STREAM, None], 4, [5, 6], None, True, 6, id="transient_while_skipping_resumed_rows"
        ),
        pytest.param([RuntimeError("corrupt page")], 0, [1, 2], RuntimeError, False, None, id="non_transient_raises"),
        pytest.param([_BROKEN_GET_OBJECT_STREAM] * 3, 0, [1, 2], OSError, False, 2, id="transient_every_attempt"),
    ],
)
async def test_produce_to_kafka_from_s3_resumes_a_read_that_breaks_mid_file(
    read_failures: list[BaseException | None],
    rows_done: int,
    expected_ids: list[int],
    expected_error: type[BaseException] | None,
    file_deleted: bool,
    last_checkpoint: int | None,
) -> None:
    producer = CDPProducer.for_source(team_id=1, schema_id="schema", job_id="job", logger=mock.AsyncMock())
    producer._table_name_cache = "postgres.table"
    staged = pa.table({"id": [1, 2, 3, 4, 5, 6]})
    reads = iter(read_failures)

    class _ParquetFileFailingAfterFirstBatch:
        def __init__(self, _source: object) -> None:
            self._failure = next(reads)

        def iter_batches(self, batch_size: int):
            for index, batch in enumerate(staged.to_batches(max_chunksize=2)):
                if self._failure is not None and index == 1:
                    raise self._failure
                yield batch

    fs = MagicMock()
    fs.open_input_file.side_effect = lambda _path: BytesIO()
    s3_client = MagicMock()
    s3_client._ls = mock.AsyncMock(return_value=[{"Key": "path/chunk_0.parquet", "type": "file"}])
    kafka = MagicMock(produce=_successful_produce_mock(), flush=mock.AsyncMock())
    on_checkpoint = mock.Mock()
    with (
        patch.object(producer, "_get_fs", return_value=fs),
        patch.object(producer, "_is_source_schema_stale", new=mock.AsyncMock(return_value=False)),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client"
        ) as get_s3_client,
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.pq.ParquetFile",
            _ParquetFileFailingAfterFirstBatch,
        ),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.asyncio.sleep",
            new=mock.AsyncMock(),
        ),
        patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.capture_exception"),
        _patch_async_producer_scope(kafka),
    ):
        get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=s3_client)
        produce = producer.produce_to_kafka_from_s3(
            resume_from=ProduceCheckpoint(file_path="path/chunk_0.parquet", rows_done=rows_done),
            on_checkpoint=on_checkpoint,
        )
        if expected_error is None:
            await produce
        else:
            with pytest.raises(expected_error):
                await produce

    assert [call.kwargs["data"]["properties"]["id"] for call in kafka.produce.call_args_list] == expected_ids
    assert fs.delete_file.called is file_deleted
    if last_checkpoint is None:
        on_checkpoint.assert_not_called()
    else:
        assert on_checkpoint.call_args_list[-1] == mock.call(
            ProduceCheckpoint(file_path="path/chunk_0.parquet", rows_done=last_checkpoint)
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_stage_chunk(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_fs = MagicMock()
    test_data = pa.table({"id": [1, 2, 3], "name": ["Alice", "Bob", "Charlie"]})

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.write_table"
    ) as mock_write_table:
        with patch.object(producer, "_get_fs", return_value=mock_fs):
            await producer.stage_chunk(chunk=5, table=test_data)

    mock_write_table.assert_called_once()
    call_args = mock_write_table.call_args
    assert call_args[0][0] == test_data
    assert "chunk_5.parquet" in call_args[0][1]
    assert call_args[1]["filesystem"] == mock_fs
    assert call_args[1]["compression"] == "zstd"
    assert call_args[1]["use_dictionary"] is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_stage_chunk_with_empty_table(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_fs = MagicMock()
    test_data = pa.table({"id": [], "name": []})

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.write_table"
    ) as mock_write_table:
        with patch.object(producer, "_get_fs", return_value=mock_fs):
            await producer.stage_chunk(chunk=0, table=test_data)

    mock_write_table.assert_called_once()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_clear_with_files(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [
        {"Key": "path/chunk_0.parquet", "type": "file"},
        {"Key": "path/chunk_1.parquet", "type": "file"},
    ]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    await producer.clear()

    mock_s3_client._rm.assert_called_once()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_clear_with_no_files(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.side_effect = FileNotFoundError()
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    await producer.clear()

    mock_s3_client._rm.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_clear_handles_permission_error_on_list(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.side_effect = PermissionError("Access Denied")
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    await producer.clear()

    mock_s3_client._rm.assert_not_called()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_clear_handles_file_not_found_on_delete(mock_get_s3_client, team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    mock_s3_client = mock.AsyncMock()
    mock_s3_client._ls.return_value = [{"Key": "path/chunk_0.parquet", "type": "file"}]
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=False)

    mock_fs = MagicMock()
    mock_fs.delete_dir.side_effect = FileNotFoundError()

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    with patch.object(producer, "_get_fs", return_value=mock_fs):
        await producer.clear()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_serialize_json_with_orjson_success(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    record = {"id": 1, "name": "Alice", "score": 95.5}
    result = producer._serialize_json(record)

    assert isinstance(result, bytes)
    assert json.loads(result) == record


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_serialize_json_fallback_to_standard_json(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    class CustomObject:
        def __str__(self):
            return "custom_value"

    record = {"id": 1, "custom": CustomObject()}

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.orjson.dumps"
    ) as mock_orjson:
        mock_orjson.side_effect = TypeError("Cannot serialize")
        result = producer._serialize_json(record)

    assert isinstance(result, bytes)
    deserialized = json.loads(result)
    assert deserialized["id"] == "1"
    assert deserialized["custom"] == "custom_value"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_serialize_json_fallback_with_stringify(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    class UnserializableKey:
        def __str__(self):
            return "key_1"

    class UnserializableValue:
        def __str__(self):
            return "value_1"

    record = {UnserializableKey(): UnserializableValue()}

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.orjson.dumps"
    ) as mock_orjson:
        mock_orjson.side_effect = TypeError("Cannot serialize")
        result = producer._serialize_json(record)

    assert isinstance(result, bytes)
    deserialized = json.loads(result)
    assert deserialized["key_1"] == "value_1"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_serialize_json_raises_on_non_dict_unsupported(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )

    producer = CDPProducer.for_source(
        team_id=team.id, schema_id=str(schema.id), job_id="test_job", logger=mock.AsyncMock()
    )

    class CompletelyUnserializable:
        pass

    record = CompletelyUnserializable()

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.orjson.dumps"
    ) as mock_orjson:
        mock_orjson.side_effect = TypeError("Cannot serialize")
        with pytest.raises(ValueError, match="Could not serialize record to JSON"):
            producer._serialize_json(record)


def _make_producer(job_id: str) -> CDPProducer:
    return CDPProducer.for_source(team_id=1, schema_id="schema_1", job_id=job_id, logger=mock.AsyncMock())


def _make_view_producer(job_id: str) -> CDPProducer:
    return CDPProducer.for_view(team_id=1, saved_query_id="view_1", job_id=job_id, logger=mock.AsyncMock())


def _aws_write_error(code: str, detail: str) -> OSError:
    return OSError(
        "When initiating multiple part upload for key 'chunk_0.parquet' in bucket 'example-bucket': "
        f"AWS Error {code} during CreateMultipartUpload operation: {detail}"
    )


@parameterized.expand(
    [
        (
            "transient_internal_error",
            _aws_write_error("INTERNAL_FAILURE", "We encountered an internal error. Please try again."),
            2,
            None,
        ),
        ("refused_access_denied", _aws_write_error("ACCESS_DENIED", "Access Denied"), 1, ObjectStoreConfigurationError),
    ]
)
@pytest.mark.asyncio
async def test_stage_chunk_retries_only_a_transient_object_store_failure(_name, error, expected_attempts, raises):
    # Creating the multipart upload is a single network call, so a blip on it drops the whole chunk
    # unless it is retried. A refused write is the deployment's configuration, which no retry
    # changes, so it fails once as a typed error instead of stalling the sync and paging someone.
    producer = _make_producer("job_1")
    test_data = pa.table({"id": [1], "name": ["Alice"]})

    with (
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.write_table",
            side_effect=[error, None],
        ) as mock_write_table,
        patch.object(producer, "_get_fs", return_value=MagicMock()),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.staging_object_store.asyncio.sleep",
            new=mock.AsyncMock(),
        ),
    ):
        if raises is not None:
            with pytest.raises(raises):
                await producer.stage_chunk(chunk=0, table=test_data)
        else:
            await producer.stage_chunk(chunk=0, table=test_data)

    assert mock_write_table.call_count == expected_attempts


@parameterized.expand([("local_setup", True), ("non_local_setup", False)])
def test_get_fs_reuses_the_same_filesystem_across_calls(_name, use_local_setup):
    # stage_chunk() calls _get_fs() once per chunk over a whole sync (potentially thousands of
    # chunks); constructing a fresh S3FileSystem per call leaks its underlying connections/file
    # descriptors until the process runs out of them. Both branches build their own S3FileSystem,
    # so both must cache it.
    producer = _make_producer("job_1")

    with (
        patch.object(settings, "USE_LOCAL_SETUP", use_local_setup),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.pa_fs.S3FileSystem"
        ) as mock_s3_filesystem,
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.ensure_bucket_exists"
        ),
    ):
        first = producer._get_fs()
        second = producer._get_fs()

    mock_s3_filesystem.assert_called_once()
    assert first is second


def test_get_fs_takes_the_bucket_region_from_settings():
    producer = _make_producer("job_1")

    with (
        patch.object(settings, "USE_LOCAL_SETUP", False),
        patch.object(settings, "DATA_WAREHOUSE_S3_REGION", "eu-central-1"),
        patch.dict(os.environ, {"AWS_REGION": "us-west-2"}),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.pa_fs.S3FileSystem"
        ) as mock_s3_filesystem,
    ):
        producer._get_fs()

    assert mock_s3_filesystem.call_args.kwargs.get("region") == "eu-central-1"


def test_build_event_id_is_a_valid_uuid():
    event_id = _make_producer("job_1")._build_event_id({"id": 1, "name": "Alice"})
    assert str(uuid.UUID(event_id)) == event_id


def test_build_event_id_is_stable_for_same_row_and_job():
    producer = _make_producer("job_1")
    row = {"id": 1, "name": "Alice"}
    assert producer._build_event_id(row) == producer._build_event_id(dict(row))


def test_build_event_id_is_independent_of_key_order():
    producer = _make_producer("job_1")
    assert producer._build_event_id({"id": 1, "name": "Alice"}) == producer._build_event_id({"name": "Alice", "id": 1})


@pytest.mark.parametrize(
    "row_a,row_b",
    [
        ({"id": 1, "name": "Alice"}, {"id": 1, "name": "Bob"}),
        ({"id": 1, "name": "Alice"}, {"id": 2, "name": "Alice"}),
        ({"id": 1}, {"id": 1, "name": "Alice"}),
        ({"value": 1}, {"value": "1"}),
    ],
)
def test_build_event_id_changes_when_row_data_changes(row_a, row_b):
    producer = _make_producer("job_1")
    assert producer._build_event_id(row_a) != producer._build_event_id(row_b)


def test_build_event_id_changes_with_job_id():
    row = {"id": 1, "name": "Alice"}
    assert _make_producer("job_1")._build_event_id(row) != _make_producer("job_2")._build_event_id(row)


def test_build_event_id_for_a_view_is_the_same_across_runs():
    # A view's incremental filter is inclusive of the watermark, so the boundary rows come back
    # unchanged on every run. Keying those on content alone is what lets a destination tell a
    # repeat from a genuine change.
    row = {"id": 1, "name": "Alice"}
    assert _make_view_producer("job_1")._build_event_id(row) == _make_view_producer("job_2")._build_event_id(row)


def test_build_event_id_for_a_view_still_changes_with_the_row():
    producer = _make_view_producer("job_1")
    assert producer._build_event_id({"id": 1}) != producer._build_event_id({"id": 2})


def test_serialize_json_keeps_other_fields_when_a_value_is_a_decimal():
    # Materialized view aggregates produce Decimals, which orjson refuses natively. The fallback
    # path stringifies every value in the row, so only the Decimal itself may degrade.
    serialized = _make_view_producer("job_1")._serialize_json({"id": 1, "amount": Decimal("10.50")})
    assert json.loads(serialized) == {"id": 1, "amount": "10.50"}


async def _create_view(team, **overrides) -> DataWarehouseSavedQuery:
    fields = {
        "team": team,
        "name": "daily_revenue",
        "query": {"kind": "HogQLQuery", "query": "select 1"},
        "is_materialized": True,
        "origin": DataWarehouseSavedQuery.Origin.DATA_WAREHOUSE,
        **overrides,
    }
    return await sync_to_async(DataWarehouseSavedQuery.objects.create)(**fields)


def _view_producer_for(view: DataWarehouseSavedQuery) -> CDPProducer:
    return CDPProducer.for_view(
        team_id=view.team_id, saved_query_id=str(view.id), job_id="test_job", logger=mock.AsyncMock()
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_view_should_run_with_matching_hog_function(team):
    view = await _create_view(team)
    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-view", "data_warehouse": [{"table_name": "daily_revenue"}]},
    )

    assert await _view_producer_for(view).should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_view_should_run_with_matching_hog_flow(team):
    view = await _create_view(team)
    await acreate_workflow_for_test(
        team_id=team.id,
        name="test workflow",
        status="active",
        trigger={"type": "data-warehouse-view", "table_name": "daily_revenue"},
        edges=[],
        actions=[],
    )

    assert await _view_producer_for(view).should_run() is True


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_view_does_not_match_a_source_table_subscriber_of_the_same_name(team):
    # A view's name and a source table's dot-notated name share one namespace, so the trigger type
    # is the only thing keeping the two apart.
    view = await _create_view(team)
    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-table", "data_warehouse": [{"table_name": "daily_revenue"}]},
    )

    assert await _view_producer_for(view).should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_source_table_does_not_match_a_view_subscriber_of_the_same_name(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.POSTGRES
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="postgres_table_1", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team, name="table_1", source=source, table=table
    )
    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-view", "data_warehouse": [{"table_name": "postgres.table_1"}]},
    )

    producer = CDPProducer.for_source(team_id=team.id, schema_id=str(schema.id), job_id="", logger=mock.AsyncMock())
    assert await producer.should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"is_materialized": False},
        {"origin": DataWarehouseSavedQuery.Origin.ENDPOINT},
        {"origin": DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET},
        {"is_test": True},
        {"deleted": True},
    ],
)
async def test_ineligible_views_never_produce(team, overrides):
    view = await _create_view(team, **overrides)
    await sync_to_async(HogFunction.objects.create)(
        team=team,
        enabled=True,
        filters={"source": "data-warehouse-view", "data_warehouse": [{"table_name": "daily_revenue"}]},
    )

    assert await _view_producer_for(view).should_run() is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_view_table_name_is_the_saved_query_name(team):
    view = await _create_view(team, name="my_view")
    assert await _view_producer_for(view).get_dot_notated_table_name() == "my_view"


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@patch("products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client")
async def test_produce_to_kafka_from_s3_marks_view_rows(mock_get_s3_client, team):
    view = await _create_view(team, name="my_view")

    mock_s3_client = MagicMock()
    mock_s3_client._ls = mock.AsyncMock(return_value=[{"Key": "chunk_0.parquet", "type": "file"}])
    mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
    mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=None)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = _successful_produce_mock()
    mock_kafka_producer.flush = mock.AsyncMock()
    mock_kafka_producer.close = mock.AsyncMock()

    parquet_buffer = BytesIO()
    pq.write_table(pa.table({"id": [1]}), parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_fs = MagicMock()
    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file = MagicMock()

    producer = _view_producer_for(view)

    with (
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
    ):
        await producer.produce_to_kafka_from_s3()

    data = mock_kafka_producer.produce.call_args_list[0][1]["data"]
    assert data["table_name"] == "my_view"
    assert data["table_type"] == "view"


def test_staging_paths_never_collide_between_a_schema_and_a_view_of_the_same_id():
    shared_id = "11111111-1111-1111-1111-111111111111"
    source = CDPProducer.for_source(team_id=1, schema_id=shared_id, job_id="job", logger=mock.AsyncMock())
    view = CDPProducer.for_view(team_id=1, saved_query_id=shared_id, job_id="job", logger=mock.AsyncMock())

    assert source._get_path_prefix() != view._get_path_prefix()


def _producer_with_known_table_name(producer: CDPProducer) -> CDPProducer:
    """Prime the table-name cache so a produce cycle needs no database."""
    producer._table_name_cache = "my_view"
    producer._is_source_schema_stale = mock.AsyncMock(return_value=False)  # type: ignore[method-assign]
    return producer


async def _produce_staged_rows(
    producer: CDPProducer,
    rows: list[dict],
    *,
    produce_raises: bool = False,
    delivery_fails: bool = False,
    delivery_settles_on_flush: bool = False,
    delete_raises: bool = False,
    resume_from: ProduceCheckpoint | None = None,
    on_checkpoint: Callable[[ProduceCheckpoint], None] | None = None,
) -> list[dict]:
    """Stage `rows` as one chunk, run a whole produce cycle, and return the rows it produced.

    With `produce_raises`, the Kafka produce raises on every call. With `delivery_fails`, the produce
    returns a delivery that Kafka later reports as failed, the way a real produce does. With
    `delivery_settles_on_flush`, Kafka confirms a delivery only when the producer flushes, the way it
    does for the rows still in flight at the end of a file.
    """
    parquet_buffer = BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), parquet_buffer, compression="zstd")
    parquet_buffer.seek(0)

    mock_s3_client = MagicMock()
    mock_s3_client._ls = mock.AsyncMock(return_value=[{"Key": "chunk_0.parquet", "type": "file"}])

    in_flight: list[asyncio.Future[None]] = []

    def _delivery(**_kwargs: object) -> asyncio.Future[None]:
        delivery: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if delivery_fails:
            delivery.set_exception(Exception("Message timed out"))
        elif delivery_settles_on_flush:
            in_flight.append(delivery)
        else:
            delivery.set_result(None)
        return delivery

    async def _flush() -> None:
        for delivery in in_flight:
            delivery.set_result(None)

    mock_kafka_producer = MagicMock()
    mock_kafka_producer.produce = mock.AsyncMock(
        side_effect=Exception("Kafka connection failed") if produce_raises else _delivery
    )
    mock_kafka_producer.flush = mock.AsyncMock(side_effect=_flush)
    mock_kafka_producer.close = mock.AsyncMock()

    mock_fs = MagicMock()
    mock_file = MagicMock()
    mock_file.__enter__ = MagicMock(return_value=parquet_buffer)
    mock_file.__exit__ = MagicMock(return_value=False)
    mock_fs.open_input_file.return_value = mock_file
    mock_fs.delete_file = MagicMock(side_effect=RuntimeError("delete failed") if delete_raises else None)

    throttle = MagicMock(acquire_row=mock.AsyncMock())
    with (
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client"
        ) as mock_get_s3_client,
        patch.object(producer, "_get_fs", return_value=mock_fs),
        _patch_async_producer_scope(mock_kafka_producer),
    ):
        mock_get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=mock_s3_client)
        mock_get_s3_client.return_value.__aexit__ = mock.AsyncMock(return_value=None)
        await producer.produce_to_kafka_from_s3(throttle=throttle, resume_from=resume_from, on_checkpoint=on_checkpoint)

    assert throttle.acquire_row.await_count == mock_kafka_producer.produce.call_count
    return [call[1]["data"]["properties"] for call in mock_kafka_producer.produce.call_args_list]


def _view_producer_for_id(saved_query_id: str, job_id: str = "job_1") -> CDPProducer:
    return _producer_with_known_table_name(
        CDPProducer.for_view(team_id=1, saved_query_id=saved_query_id, job_id=job_id, logger=mock.AsyncMock())
    )


@pytest.mark.parametrize(
    "runs,produced_by_the_last_run",
    [
        # A view's incremental window is inclusive of the watermark, so the boundary rows come back
        # unchanged every run. Producing them again runs every subscribed workflow again, which for
        # an outbound message means sending it again every sync period.
        ([[{"id": 1, "total": 5}, {"id": 2, "total": 7}]] * 2, []),
        # A row whose content changed is a real change, so it still goes out.
        (
            [[{"id": 1, "total": 5}, {"id": 2, "total": 7}], [{"id": 1, "total": 9}, {"id": 2, "total": 7}]],
            [{"id": 1, "total": 9}],
        ),
        # The record holds a run's suppressed rows as well as its produced ones. Without that, a row
        # that sits on the boundary for many runs comes back on every other run.
        ([[{"id": 1, "total": 5}]] * 3, []),
    ],
    ids=["unchanged rows", "one changed row", "a row that keeps coming back"],
)
@pytest.mark.asyncio
async def test_what_a_later_view_run_produces(runs, produced_by_the_last_run):
    view_id = str(uuid.uuid4())

    produced: list[dict] = []
    for run, rows in enumerate(runs):
        produced = await _produce_staged_rows(_view_producer_for_id(view_id, f"job_{run}"), rows)

    assert produced == produced_by_the_last_run


@pytest.mark.parametrize(
    "failure",
    [
        {"produce_raises": True},
        # A produce only queues the row. Kafka reports a failed delivery later, on the future it returns.
        {"delivery_fails": True},
    ],
    ids=["produce raises", "delivery fails"],
)
@pytest.mark.asyncio
async def test_a_view_row_whose_produce_failed_is_produced_on_the_next_run(failure):
    # The row never reached a subscriber. Recording it as produced would suppress it next run,
    # silently losing the trigger for good.
    view_id = str(uuid.uuid4())
    rows = [{"id": 1, "total": 5}]

    with pytest.raises(Exception, match="Kafka"):
        await _produce_staged_rows(_view_producer_for_id(view_id), rows, **failure)

    assert await _produce_staged_rows(_view_producer_for_id(view_id, "job_2"), rows) == rows


@pytest.mark.asyncio
async def test_a_view_row_confirmed_only_at_flush_is_suppressed_on_the_next_run():
    # Settled deliveries are recorded between batches to bound memory. A delivery still in flight at
    # that point must stay held until the flush confirms it, or the row triggers again next run.
    view_id = str(uuid.uuid4())
    rows = [{"id": 1, "total": 5}]

    await _produce_staged_rows(_view_producer_for_id(view_id), rows, delivery_settles_on_flush=True)

    assert await _produce_staged_rows(_view_producer_for_id(view_id, "job_2"), rows) == []


@pytest.mark.asyncio
async def test_a_view_row_delivered_before_a_retried_checkpoint_is_suppressed_on_the_next_run():
    # A retry resumes after its checkpoint and never sees the rows before it. Its commit must still
    # record them, or the next run triggers them again.
    view_id = str(uuid.uuid4())
    rows = [{"id": 1, "total": 5}, {"id": 2, "total": 7}]
    checkpoints: list[ProduceCheckpoint] = []

    with pytest.raises(RuntimeError, match="delete failed"):
        await _produce_staged_rows(
            _view_producer_for_id(view_id), rows, delete_raises=True, on_checkpoint=checkpoints.append
        )

    assert checkpoints[-1].rows_done == len(rows)
    assert await _produce_staged_rows(_view_producer_for_id(view_id), rows, resume_from=checkpoints[-1]) == []
    assert await _produce_staged_rows(_view_producer_for_id(view_id, "job_2"), rows) == []


@pytest.mark.asyncio
async def test_a_source_row_is_produced_on_every_sync():
    # A source's event id already mixes in the job id, so the same row in a later sync is a new
    # delivery rather than a repeat. Suppression must not reach this path.
    schema_id = str(uuid.uuid4())
    rows = [{"id": 1, "name": "Alice"}]

    def _producer(job_id: str) -> CDPProducer:
        return _producer_with_known_table_name(
            CDPProducer.for_source(team_id=1, schema_id=schema_id, job_id=job_id, logger=mock.AsyncMock())
        )

    assert await _produce_staged_rows(_producer("job_1"), rows) == rows
    assert await _produce_staged_rows(_producer("job_2"), rows) == rows


@pytest.mark.asyncio
async def test_view_rows_are_produced_when_the_record_is_unreadable():
    # Suppression is best effort. A Redis problem costs a repeated trigger; failing closed would
    # drop a real one.
    view_id = str(uuid.uuid4())
    rows = [{"id": 1, "total": 5}]

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_emitted_rows.get_async_client",
        side_effect=RuntimeError("redis down"),
    ):
        assert await _produce_staged_rows(_view_producer_for_id(view_id), rows) == rows
        assert await _produce_staged_rows(_view_producer_for_id(view_id, "job_2"), rows) == rows


@pytest.mark.asyncio
async def test_the_record_never_holds_more_than_the_tracked_row_limit():
    # One key per view, so a view big enough to pass the limit must not be able to grow it without
    # bound. The rows past the limit repeat on every run instead, which is the cheaper failure.
    key = f"test_emitted_rows:{uuid.uuid4()}"
    store = EmittedRowStore(key, mock.AsyncMock())

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_emitted_rows.MAX_TRACKED_ROWS", 2
    ):
        await store.load()
        for event_id in ["a", "b", "c", "d"]:
            store.record_produced(event_id)
        await store.commit()

    assert await get_async_client().scard(key) == 2


@pytest.mark.asyncio
async def test_a_fresh_attempt_of_the_same_job_keeps_rows_an_earlier_attempt_checkpointed():
    # Once the activity's retries run out, the workflow retries the job with no heartbeat to resume
    # from. The files the earlier attempt finished are gone, so their rows must come from Redis.
    key = emitted_rows_key(1, str(uuid.uuid4()))
    earlier = EmittedRowStore(key, mock.AsyncMock(), job_id="job_1")
    await earlier.load()
    earlier.record_produced("a")
    await earlier.persist_progress()

    overlapping = EmittedRowStore(key, mock.AsyncMock(), job_id="job_2")
    await overlapping.load()

    retry = EmittedRowStore(key, mock.AsyncMock(), job_id="job_1")
    await retry.load()
    retry.record_produced("b")
    await retry.commit()

    assert {
        member.decode() if isinstance(member, bytes) else member for member in await get_async_client().smembers(key)
    } == {"a", "b"}
    assert not await get_async_client().exists(f"{key}:attempt:job_1")


def test_the_emitted_rows_key_and_its_scratch_key_share_a_cluster_slot():
    key = emitted_rows_key(1, "01a0d0f3-b1c8-0000-1589-739b4a75582c")

    assert key_slot(key.encode()) == key_slot(f"{key}:writing".encode())


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_produce_to_kafka_from_s3_skips_and_clears_when_mask_generation_is_stale(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.STRIPE
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="stripe_customer", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team,
        name="Customer",
        source=source,
        table=table,
        sync_type_config={"mask_rebuild_generation": 2},
    )

    buffer = BytesIO()
    pq.write_table(pa.table({"id": ["cus_1"], "email": ["alice@example.com"]}), buffer)

    for stale_gen in (None, 1):
        producer = CDPProducer.for_source(
            team_id=team.id,
            schema_id=str(schema.id),
            job_id="job-stale",
            logger=mock.AsyncMock(),
            mask_rebuild_generation=stale_gen,
        )
        kafka = MagicMock(produce=_successful_produce_mock(), flush=mock.AsyncMock())
        with (
            patch.object(producer, "clear", new=mock.AsyncMock()) as mock_clear,
            _patch_async_producer_scope(kafka),
        ):
            await producer.produce_to_kafka_from_s3()
        assert kafka.produce.call_count == 0
        mock_clear.assert_awaited_once()

    fresh_producer = CDPProducer.for_source(
        team_id=team.id,
        schema_id=str(schema.id),
        job_id="job-fresh",
        logger=mock.AsyncMock(),
        mask_rebuild_generation=2,
    )
    buffer.seek(0)
    fs = MagicMock()
    fs.open_input_file.return_value = buffer
    s3_client = MagicMock()
    s3_client._ls = mock.AsyncMock(return_value=[{"Key": "path/chunk_0.parquet", "type": "file"}])
    kafka = MagicMock(produce=_successful_produce_mock(), flush=mock.AsyncMock())
    with (
        patch.object(fresh_producer, "_get_fs", return_value=fs),
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client"
        ) as get_s3_client,
        _patch_async_producer_scope(kafka),
    ):
        get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=s3_client)
        await fresh_producer.produce_to_kafka_from_s3()
    assert kafka.produce.call_count == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_produce_to_kafka_from_s3_stops_mid_run_when_mask_saved_between_files(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.STRIPE
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="stripe_customer", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team,
        name="Customer",
        source=source,
        table=table,
        sync_type_config={"mask_rebuild_generation": 1},
    )

    buffers = []
    for row_id in ("cus_1", "cus_2"):
        buf = BytesIO()
        pq.write_table(pa.table({"id": [row_id], "email": [f"{row_id}@example.com"]}), buf)
        buf.seek(0)
        buffers.append(buf)

    producer = CDPProducer.for_source(
        team_id=team.id,
        schema_id=str(schema.id),
        job_id="job-mid",
        logger=mock.AsyncMock(),
        mask_rebuild_generation=1,
    )
    fs = MagicMock()
    fs.open_input_file.side_effect = buffers

    def bump_mask_on_delete(_path: str) -> None:
        schema.sync_type_config = {"mask_rebuild_generation": 2}
        schema.save(update_fields=["sync_type_config"])

    fs.delete_file.side_effect = bump_mask_on_delete
    s3_client = MagicMock()
    s3_client._ls = mock.AsyncMock(
        return_value=[
            {"Key": "path/chunk_0.parquet", "type": "file"},
            {"Key": "path/chunk_1.parquet", "type": "file"},
        ]
    )
    kafka = MagicMock(produce=_successful_produce_mock(), flush=mock.AsyncMock())
    with (
        patch.object(producer, "_get_fs", return_value=fs),
        patch.object(producer, "clear", new=mock.AsyncMock()) as mock_clear,
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.cdp_producer.aget_s3_client"
        ) as get_s3_client,
        _patch_async_producer_scope(kafka),
    ):
        get_s3_client.return_value.__aenter__ = mock.AsyncMock(return_value=s3_client)
        await producer.produce_to_kafka_from_s3()

    assert [call.kwargs["data"]["properties"]["id"] for call in kafka.produce.call_args_list] == ["cus_1"]
    mock_clear.assert_awaited_once()


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_produce_to_kafka_from_s3_skips_when_column_selection_generation_is_stale(team):
    source = await sync_to_async(ExternalDataSource.objects.create)(
        team=team, source_type=ExternalDataSourceType.STRIPE
    )
    table = await sync_to_async(DataWarehouseTable.objects.create)(
        team=team, name="stripe_customer", external_data_source=source
    )
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        team=team,
        name="Customer",
        source=source,
        table=table,
        enabled_columns=["id", "created"],
        sync_type_config={"column_selection_generation": 2},
    )

    producer = CDPProducer.for_source(
        team_id=team.id,
        schema_id=str(schema.id),
        job_id="job-stale-sel",
        logger=mock.AsyncMock(),
        column_selection_generation=1,
    )
    kafka = MagicMock(produce=_successful_produce_mock(), flush=mock.AsyncMock())
    with (
        patch.object(producer, "clear", new=mock.AsyncMock()) as mock_clear,
        _patch_async_producer_scope(kafka),
    ):
        await producer.produce_to_kafka_from_s3()
    assert kafka.produce.call_count == 0
    mock_clear.assert_awaited_once()
