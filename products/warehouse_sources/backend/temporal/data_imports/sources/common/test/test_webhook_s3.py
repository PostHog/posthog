from __future__ import annotations

import uuid
import asyncio
import functools
import itertools
import contextlib
from datetime import timedelta

import pytest
from posthog.test.base import BaseTest
from unittest.mock import AsyncMock, MagicMock, call, patch

from django.conf import settings
from django.db import OperationalError
from django.test import override_settings

import orjson
import pyarrow as pa
import aioboto3
import pyarrow.compute as pc
import pyarrow.parquet as pq
from aiobotocore.config import AioConfig
from asgiref.sync import async_to_sync
from parameterized import parameterized

from posthog.sync import database_sync_to_async

from products.cdp.backend.facade.models import HogFunction
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.db import db_read_with_retry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_event_columns import (
    ARRIVAL_COLUMN,
    EVENT_ID_COLUMN,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_events import (
    WebhookEvent,
    WebhookEvents,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import (
    StagedWebhookFile,
    WebhookFallback,
    WebhookSourceManager,
    WebhookState,
    _slice_by_bytes,
    delete_consumed_webhook_files,
)

_CLOSE_CONNECTIONS_PATH = (
    "products.warehouse_sources.backend.temporal.data_imports.sources.common.db.close_old_connections"
)
_WEBHOOK_S3 = "products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3"
_SLEEP_PATH = "products.warehouse_sources.backend.temporal.data_imports.sources.common.db.time.sleep"


def _table_to_parquet_bytes(table: pa.Table) -> bytes:
    buf = pa.BufferOutputStream()
    pq.write_table(table, buf)
    return buf.getvalue().to_pybytes()


def _make_webhook_parquet_bytes(payloads: list[dict], team_id: int = 1, schema_id: str = "test-schema") -> bytes:
    table = pa.table(
        {
            "team_id": [team_id] * len(payloads),
            "schema_id": [schema_id] * len(payloads),
            "payload_json": [orjson.dumps(p).decode() for p in payloads],
        }
    )
    return _table_to_parquet_bytes(table)


BUCKET_NAME = "test-webhook-s3"
SESSION = aioboto3.Session()
# Fail fast against the local object store: it's either up (ops succeed first try) or absent
# (retry storms only slow the suite down before erroring anyway).
create_test_client = functools.partial(
    SESSION.client,
    endpoint_url=settings.OBJECT_STORAGE_ENDPOINT,
    config=AioConfig(connect_timeout=1, read_timeout=30, retries={"max_attempts": 1, "mode": "standard"}),
)


def _make_inputs(**overrides) -> MagicMock:
    inputs = MagicMock()
    inputs.team_id = overrides.get("team_id", 1)
    inputs.schema_id = overrides.get("schema_id", str(uuid.uuid4()))
    inputs.job_id = overrides.get("job_id", "job-1")
    inputs.activity_attempt = overrides.get("activity_attempt", 1)
    inputs.reset_pipeline = overrides.get("reset_pipeline", False)
    return inputs


def _make_manager(**input_overrides) -> WebhookSourceManager:
    inputs = _make_inputs(**input_overrides)
    logger = AsyncMock()
    return WebhookSourceManager(inputs=inputs, logger=logger)


@contextlib.contextmanager
def _mock_s3_context(mock_s3: AsyncMock):
    """Patch aget_s3_client to yield a mock async context manager wrapping mock_s3."""
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3.aget_s3_client"
    ) as mock_get_s3:
        mock_get_s3.return_value.__aenter__ = AsyncMock(return_value=mock_s3)
        mock_get_s3.return_value.__aexit__ = AsyncMock(return_value=False)
        yield mock_get_s3


@pytest.mark.asyncio
class TestWebhookSourceManager:
    def test_get_webhook_s3_prefix(self):
        manager = _make_manager(team_id=42, schema_id="schema-abc")

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3.settings"
        ) as mock_settings:
            mock_settings.DATAWAREHOUSE_BUCKET = "my-bucket"
            result = manager._get_webhook_s3_prefix()

        assert result == "s3://my-bucket/source_webhook_producer/42/schema-abc"

    @parameterized.expand(
        [
            ("with_protocol", "s3://bucket/key/file.parquet", "bucket/key/file.parquet"),
            ("without_protocol", "bucket/key/file.parquet", "bucket/key/file.parquet"),
            ("empty_string", "", ""),
        ]
    )
    def test_strip_s3_protocol(self, _name, input_path, expected):
        manager = _make_manager()
        assert manager._strip_s3_protocol(input_path) == expected

    def test_transform_webhook_table_parses_json_payloads(self):
        manager = _make_manager()
        payloads = [
            {"id": "1", "name": "alice"},
            {"id": "2", "name": "bob"},
        ]
        source_table = pa.table({"payload_json": [orjson.dumps(p).decode() for p in payloads]})

        result = manager._transform_webhook_table(source_table)

        assert result.num_rows == 2
        assert result.column("id").to_pylist() == ["1", "2"]
        assert result.column("name").to_pylist() == ["alice", "bob"]

    def test_transform_webhook_table_handles_nested_json(self):
        manager = _make_manager()
        payloads = [{"event": "click", "properties": {"url": "https://example.com"}}]
        source_table = pa.table({"payload_json": [orjson.dumps(p).decode() for p in payloads]})

        result = manager._transform_webhook_table(source_table)

        assert result.num_rows == 1
        assert result.column("event").to_pylist() == ["click"]

    @parameterized.expand(
        [
            ("not_webhook", True, False, True, False, False, False),
            ("initial_sync_not_complete", True, True, False, False, False, False),
            ("reset_pipeline_true", True, True, True, True, False, False),
            ("reset_pipeline_webhook_only", True, True, True, True, True, True),
            ("initial_sync_incomplete_webhook_only", True, True, False, False, True, True),
        ]
    )
    async def test_webhook_enabled_conditions(
        self,
        _name,
        has_webhook_function,
        is_webhook,
        initial_sync_complete,
        reset_pipeline,
        webhook_only,
        expected,
    ):
        manager = _make_manager(reset_pipeline=reset_pipeline)

        mock_schema = MagicMock()
        mock_schema.is_webhook = is_webhook
        mock_schema.initial_sync_complete = initial_sync_complete

        call_count = 0

        def mock_db_sync_to_async(fn):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return AsyncMock(return_value=mock_schema)
            return AsyncMock(return_value=has_webhook_function)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3.database_sync_to_async_pool",
            side_effect=mock_db_sync_to_async,
        ):
            assert await manager.webhook_enabled(webhook_only) is expected

    async def test_list_parquet_files_filters_correctly(self):
        manager = _make_manager()

        mock_ls_result = [
            {"Key": "bucket/path/file1.parquet", "type": "file"},
            {"Key": "bucket/path/file2.parquet", "type": "file"},
            {"Key": "bucket/path/subdir", "type": "directory"},
            {"Key": "bucket/path/file3.json", "type": "file"},
        ]

        mock_s3 = AsyncMock()
        mock_s3._ls = AsyncMock(return_value=mock_ls_result)

        with _mock_s3_context(mock_s3):
            result = await manager._list_webhook_parquet_files()

        assert [file.path for file in result] == [
            "s3://bucket/path/file1.parquet",
            "s3://bucket/path/file2.parquet",
        ]

    async def test_list_parquet_files_returns_empty_on_not_found(self):
        manager = _make_manager()

        mock_s3 = AsyncMock()
        mock_s3._ls = AsyncMock(side_effect=FileNotFoundError)

        with _mock_s3_context(mock_s3):
            result = await manager._list_webhook_parquet_files()

        assert result == []

    async def test_list_parquet_files_handles_dict_response(self):
        manager = _make_manager()

        mock_ls_result = {
            "file1": {"Key": "bucket/path/file1.parquet", "type": "file"},
        }

        mock_s3 = AsyncMock()
        mock_s3._ls = AsyncMock(return_value=mock_ls_result)

        with _mock_s3_context(mock_s3):
            result = await manager._list_webhook_parquet_files()

        assert [file.path for file in result] == ["s3://bucket/path/file1.parquet"]

    async def test_validate_webhook_table_keeps_matching_rows(self):
        manager = _make_manager(team_id=1, schema_id="schema-abc")
        table = pa.table(
            {
                "team_id": [1, 1],
                "schema_id": ["schema-abc", "schema-abc"],
                "payload_json": ['{"id": "1"}', '{"id": "2"}'],
            }
        )

        result = await manager._validate_webhook_table(table)

        assert result.num_rows == 2

    @parameterized.expand(
        [
            ("wrong_team_id", 999, "schema-abc"),
            ("wrong_schema_id", 1, "wrong-schema"),
            ("both_wrong", 999, "wrong-schema"),
        ]
    )
    async def test_validate_webhook_table_filters_mismatched_rows(self, _name, row_team_id, row_schema_id):
        manager = _make_manager(team_id=1, schema_id="schema-abc")
        table = pa.table(
            {
                "team_id": [row_team_id],
                "schema_id": [row_schema_id],
                "payload_json": ['{"id": "1"}'],
            }
        )

        result = await manager._validate_webhook_table(table)

        assert result.num_rows == 0

    async def test_validate_webhook_table_partial_match(self):
        manager = _make_manager(team_id=1, schema_id="schema-abc")
        table = pa.table(
            {
                "team_id": [1, 999, 1],
                "schema_id": ["schema-abc", "schema-abc", "wrong"],
                "payload_json": ['{"id": "1"}', '{"id": "2"}', '{"id": "3"}'],
            }
        )

        result = await manager._validate_webhook_table(table)

        assert result.num_rows == 1
        assert result.column("payload_json").to_pylist() == ['{"id": "1"}']

    async def test_get_items_yields_transformed_tables_and_records_files_without_deleting(self):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)

        payloads = [{"id": "1", "value": "a"}]
        parquet_bytes = _make_webhook_parquet_bytes(payloads, team_id=1, schema_id=schema_id)

        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=parquet_bytes)
        mock_s3 = AsyncMock()
        mock_s3.open_async = AsyncMock(return_value=AsyncMock())
        mock_s3.open_async.return_value.__aenter__ = AsyncMock(return_value=mock_file)
        mock_s3.open_async.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_s3._rm = AsyncMock()
        mock_s3._pipe_file = AsyncMock()

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[StagedWebhookFile(path="s3://bucket/file.parquet", arrival_prefix="arrival")],
            ),
            _mock_s3_context(mock_s3),
            patch(f"{_WEBHOOK_S3}.settings") as mock_settings,
        ):
            mock_settings.DATAWAREHOUSE_BUCKET = "bucket"
            tables = [table async for table in manager.get_items()]

        assert len(tables) == 1
        assert tables[0].column("id").to_pylist() == ["1"]
        assert tables[0].column("value").to_pylist() == ["a"]
        # The batch can still fail to load, so the file stays until the job completes.
        mock_s3._rm.assert_not_awaited()
        mock_s3._pipe_file.assert_awaited_once_with(
            f"bucket/source_webhook_producer/1/{schema_id}/_consumed/job-1-a1/000000.json",
            orjson.dumps({"files": ["bucket/file.parquet"]}),
        )

    async def test_get_items_skips_file_when_all_rows_fail_validation(self):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)

        payloads = [{"id": "1"}]
        parquet_bytes = _make_webhook_parquet_bytes(payloads, team_id=999, schema_id="wrong")

        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=parquet_bytes)
        mock_s3 = AsyncMock()
        mock_s3.open_async = AsyncMock(return_value=AsyncMock())
        mock_s3.open_async.return_value.__aenter__ = AsyncMock(return_value=mock_file)
        mock_s3.open_async.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_s3._rm = AsyncMock()

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[StagedWebhookFile(path="s3://bucket/file.parquet", arrival_prefix="arrival")],
            ),
            _mock_s3_context(mock_s3),
        ):
            tables = [table async for table in manager.get_items()]

        assert len(tables) == 0
        mock_s3._rm.assert_awaited_once_with("bucket/file.parquet")

    async def test_get_items_applies_table_transformer(self):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)

        payloads = [{"id": "1", "count": 5}]
        parquet_bytes = _make_webhook_parquet_bytes(payloads, team_id=1, schema_id=schema_id)

        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=parquet_bytes)
        mock_s3 = AsyncMock()
        mock_s3.open_async = AsyncMock(return_value=AsyncMock())
        mock_s3.open_async.return_value.__aenter__ = AsyncMock(return_value=mock_file)
        mock_s3.open_async.return_value.__aexit__ = AsyncMock(return_value=False)
        mock_s3._rm = AsyncMock()

        transformer = MagicMock(side_effect=lambda t: t.select(["id"]))

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[StagedWebhookFile(path="s3://bucket/file.parquet", arrival_prefix="arrival")],
            ),
            _mock_s3_context(mock_s3),
        ):
            tables = [table async for table in manager.get_items(table_transformer=transformer)]

        assert len(tables) == 1
        assert tables[0].column_names == ["id"]
        transformer.assert_called_once()

    async def test_get_items_skips_file_deleted_before_read(self):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)

        payloads = [{"id": "2", "value": "b"}]
        parquet_bytes = _make_webhook_parquet_bytes(payloads, team_id=1, schema_id=schema_id)

        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=parquet_bytes)
        mock_s3 = AsyncMock()
        # First file's read raises as if a concurrent run already consumed and deleted it;
        # the second file still yields normally.
        first_open = AsyncMock()
        first_open.__aenter__ = AsyncMock(side_effect=FileNotFoundError("The specified key does not exist."))
        first_open.__aexit__ = AsyncMock(return_value=False)
        second_open = AsyncMock()
        second_open.__aenter__ = AsyncMock(return_value=mock_file)
        second_open.__aexit__ = AsyncMock(return_value=False)
        mock_s3.open_async = AsyncMock(side_effect=[first_open, second_open])
        mock_s3._rm = AsyncMock()
        mock_s3._pipe_file = AsyncMock()

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[
                    StagedWebhookFile(path="s3://bucket/gone.parquet", arrival_prefix="arrival"),
                    StagedWebhookFile(path="s3://bucket/file.parquet", arrival_prefix="arrival"),
                ],
            ),
            _mock_s3_context(mock_s3),
        ):
            tables = [table async for table in manager.get_items()]

        assert len(tables) == 1
        assert tables[0].column("id").to_pylist() == ["2"]
        mock_s3._rm.assert_not_awaited()
        assert orjson.loads(mock_s3._pipe_file.await_args.args[1]) == {"files": ["bucket/file.parquet"]}

    async def test_get_items_merges_files_with_incompatible_column_types(self):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)

        # Same field infers as int64 in one file and string in the other; concat_tables can't
        # promote across that, so get_items must fall back to a row-level rebuild instead of raising.
        file_a = _make_webhook_parquet_bytes([{"id": "1", "total_sales": 5}], team_id=1, schema_id=schema_id)
        file_b = _make_webhook_parquet_bytes([{"id": "2", "total_sales": "3"}], team_id=1, schema_id=schema_id)

        mock_s3 = AsyncMock()
        opens = []
        for parquet_bytes in (file_a, file_b):
            mock_file = AsyncMock()
            mock_file.read = AsyncMock(return_value=parquet_bytes)
            open_cm = AsyncMock()
            open_cm.__aenter__ = AsyncMock(return_value=mock_file)
            open_cm.__aexit__ = AsyncMock(return_value=False)
            opens.append(open_cm)
        mock_s3.open_async = AsyncMock(side_effect=opens)
        mock_s3._rm = AsyncMock()

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[
                    StagedWebhookFile(path="s3://bucket/a.parquet", arrival_prefix="arrival"),
                    StagedWebhookFile(path="s3://bucket/b.parquet", arrival_prefix="arrival"),
                ],
            ),
            _mock_s3_context(mock_s3),
        ):
            tables = [table async for table in manager.get_items()]

        assert len(tables) == 1
        assert tables[0].num_rows == 2
        assert pa.types.is_string(tables[0].schema.field("total_sales").type)
        assert sorted(id for id in tables[0].column("id").to_pylist() if id is not None) == ["1", "2"]

    async def test_a_redelivery_keeps_its_event_id_when_its_batch_has_other_fields(self):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)
        manager._inputs.webhook_history = True
        delivery = {"id": "1", "status": "completed"}
        files = [
            _make_webhook_parquet_bytes([delivery], team_id=1, schema_id=schema_id),
            _make_webhook_parquet_bytes(
                [{"id": "2", "status": "queued", "runner": "r1"}, delivery], team_id=1, schema_id=schema_id
            ),
        ]
        mock_s3 = AsyncMock()
        opens = []
        for parquet_bytes in files:
            mock_file = AsyncMock()
            mock_file.read = AsyncMock(return_value=parquet_bytes)
            open_cm = AsyncMock()
            open_cm.__aenter__ = AsyncMock(return_value=mock_file)
            open_cm.__aexit__ = AsyncMock(return_value=False)
            opens.append(open_cm)
        mock_s3.open_async = AsyncMock(side_effect=opens)
        events = WebhookEvents(read=lambda staged: WebhookEvent(row=staged, time=None))

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[
                    StagedWebhookFile(path="s3://bucket/a.parquet", arrival_prefix="a"),
                    StagedWebhookFile(path="s3://bucket/b.parquet", arrival_prefix="b"),
                ],
            ),
            _mock_s3_context(mock_s3),
        ):
            tables = [table async for table in manager.get_items(events=events, batch_row_limit=1)]

        ids = [row[EVENT_ID_COLUMN] for table in tables for row in table.to_pylist() if row["id"] == delivery["id"]]
        assert len(tables) == 2
        assert len(ids) == 2 and ids[0] == ids[1]

    @parameterized.expand(
        [
            ("no_transformer", False, None, False, True),
            ("with_history", True, lambda t: t, False, True),
            ("row_wise_transformer", False, lambda t: t, True, True),
            ("dedupe_transformer_keeps_the_file_whole", False, lambda t: t, False, False),
        ]
    )
    async def test_get_items_splits_a_large_file_only_when_safe(
        self, _name, webhook_history, transformer, row_wise, expect_split
    ):
        schema_id = "test-schema"
        manager = _make_manager(team_id=1, schema_id=schema_id)
        manager._inputs.webhook_history = webhook_history
        payloads = [{"id": str(i), "content": "x" * 1000} for i in range(40)]
        mock_file = AsyncMock()
        mock_file.read = AsyncMock(return_value=_make_webhook_parquet_bytes(payloads, team_id=1, schema_id=schema_id))
        mock_s3 = AsyncMock()
        mock_s3.open_async = AsyncMock(return_value=AsyncMock())
        mock_s3.open_async.return_value.__aenter__ = AsyncMock(return_value=mock_file)
        mock_s3.open_async.return_value.__aexit__ = AsyncMock(return_value=False)
        events = WebhookEvents(read=lambda staged: WebhookEvent(row=staged, time=None))

        with (
            patch.object(
                manager,
                "_list_webhook_parquet_files",
                return_value=[StagedWebhookFile(path="s3://bucket/file.parquet", arrival_prefix="arrival")],
            ),
            _mock_s3_context(mock_s3),
            patch(f"{_WEBHOOK_S3}.WEBHOOK_SLICE_BYTE_LIMIT", 5_000),
            patch(f"{_WEBHOOK_S3}.settings") as mock_settings,
        ):
            mock_settings.DATAWAREHOUSE_BUCKET = "bucket"
            tables = [
                table
                async for table in manager.get_items(
                    table_transformer=transformer,
                    events=events,
                    batch_byte_limit=10_000,
                    row_wise_transformer=row_wise,
                )
            ]

        rows = [row for table in tables for row in table.to_pylist()]
        assert (len(tables) > 1) is expect_split
        assert [row["id"] for row in rows] == [p["id"] for p in payloads]
        if webhook_history:
            arrivals = [row[ARRIVAL_COLUMN] for row in rows]
            assert arrivals == sorted(set(arrivals))
        manifests = [orjson.loads(c.args[1])["files"] for c in mock_s3._pipe_file.await_args_list]
        assert [path for files in manifests for path in files] == ["bucket/file.parquet"]

    @parameterized.expand(
        [
            ("uniform_rows", [1_000] * 40),
            ("large_rows_among_small_ones", [100] * 30 + [3_000] * 6 + [100] * 30),
            ("one_row_over_the_limit", [100] * 5 + [20_000] + [100] * 5),
        ]
    )
    def test_slice_by_bytes_keeps_each_slice_under_the_limit(self, _name, sizes):
        limit = 5_000
        table = pa.table({"payload_json": ["x" * size for size in sizes]})

        slices = _slice_by_bytes(table, limit)

        assert [offset for offset, _ in slices] == list(
            itertools.accumulate((part.num_rows for _, part in slices[:-1]), initial=0)
        )
        assert sum(part.num_rows for _, part in slices) == len(sizes)
        for _, part in slices:
            payload_bytes = pc.sum(pc.binary_length(part.column("payload_json"))).as_py()
            assert payload_bytes <= limit or part.num_rows == 1

    async def test_get_items_yields_nothing_when_no_files(self):
        manager = _make_manager()

        mock_s3 = AsyncMock()

        with (
            patch.object(manager, "_list_webhook_parquet_files", return_value=[]),
            _mock_s3_context(mock_s3),
        ):
            tables = [table async for table in manager.get_items()]

        assert tables == []


class TestWebhookStateAndFallbackStamp(BaseTest):
    def _setup(
        self, *, sync_type: str, initial_sync_complete: bool, webhook: str | None
    ) -> tuple[ExternalDataSource, ExternalDataSchema, ExternalDataJob]:
        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        other_source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=sync_type,
            initial_sync_complete=initial_sync_complete,
        )
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.RUNNING,
            pipeline_version=ExternalDataJob.PipelineVersion.V3,
            schema_snapshot={"name": "Customer", "sync_type": sync_type, "scheduled_full_refresh": True},
        )
        if webhook is not None:
            inputs: dict = {"source_id": {"value": str(other_source.pk if webhook == "other_source" else source.pk)}}
            if webhook != "without_secret":
                inputs["signing_secret"] = {"value": "whsec_test"}
            HogFunction.objects.create(
                team=self.team,
                type="warehouse_source_webhook",
                hog="return event",
                enabled=webhook != "disabled",
                deleted=webhook == "deleted",
                inputs_schema=[
                    {"key": "source_id", "type": "string"},
                    {"key": "signing_secret", "type": "string", "secret": True},
                ],
                inputs=inputs,
            )
        return source, schema, job

    def _webhook_state(self, source: ExternalDataSource, schema: ExternalDataSchema, job: ExternalDataJob, **kwargs):
        inputs = _make_inputs(team_id=self.team.pk, schema_id=str(schema.id), **kwargs)
        inputs.source_id = str(source.id)
        inputs.job_id = str(job.id)
        manager = WebhookSourceManager(inputs=inputs, logger=AsyncMock())
        # The pool helper runs on another thread, whose connection can't see this test's transaction, and
        # the read retry closes connections, which would close the test's own.
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3.database_sync_to_async_pool",
                database_sync_to_async,
            ),
            patch(_CLOSE_CONNECTIONS_PATH),
        ):
            state = async_to_sync(manager.webhook_state)()
            async_to_sync(manager.record_webhook_fallback)(WebhookFallback.INCREMENTAL)
        return manager, state

    @parameterized.expand(
        [
            ("no_webhook", "webhook", True, False, None, WebhookState.NO_WEBHOOK),
            ("disabled_webhook", "webhook", True, False, "disabled", WebhookState.NO_WEBHOOK),
            ("deleted_webhook", "webhook", True, False, "deleted", WebhookState.NO_WEBHOOK),
            ("webhook_for_other_source", "webhook", True, False, "other_source", WebhookState.NO_WEBHOOK),
            ("enabled_webhook", "webhook", True, False, "enabled", WebhookState.ACTIVE),
            (
                "enabled_webhook_without_signing_secret",
                "webhook",
                True,
                False,
                "without_secret",
                WebhookState.NO_WEBHOOK,
            ),
            ("initial_sync_pending", "webhook", False, False, None, WebhookState.POLL),
            ("reset_pipeline", "webhook", True, True, None, WebhookState.POLL),
            ("not_webhook_sync", "incremental", True, False, None, WebhookState.POLL),
        ]
    )
    def test_fallback_is_stamped_only_when_the_webhook_is_missing(
        self,
        _name: str,
        sync_type: str,
        initial_sync_complete: bool,
        reset_pipeline: bool,
        webhook: str | None,
        expected_state: WebhookState,
    ) -> None:
        source, schema, job = self._setup(
            sync_type=sync_type, initial_sync_complete=initial_sync_complete, webhook=webhook
        )
        manager, state = self._webhook_state(source, schema, job, reset_pipeline=reset_pipeline)

        job.refresh_from_db()
        assert state is expected_state
        assert manager.webhook_missing is (expected_state is WebhookState.NO_WEBHOOK)
        expected_snapshot = {"name": "Customer", "sync_type": sync_type, "scheduled_full_refresh": True}
        if expected_state is WebhookState.NO_WEBHOOK:
            expected_snapshot["webhook_fallback"] = "incremental"
        assert job.schema_snapshot == expected_snapshot

    @parameterized.expand(
        [
            (
                "after_a_fallback_poll",
                ExternalDataJob.Status.COMPLETED,
                {"webhook_fallback": "incremental"},
                WebhookState.CATCH_UP,
            ),
            (
                "after_a_catch_up_poll",
                ExternalDataJob.Status.COMPLETED,
                {"webhook_catch_up": True},
                WebhookState.ACTIVE,
            ),
            (
                "after_a_catch_up_poll_that_stopped_early",
                ExternalDataJob.Status.COMPLETED,
                {"webhook_catch_up": True, "webhook_catch_up_incomplete": True},
                WebhookState.CATCH_UP,
            ),
            ("after_a_webhook_read", ExternalDataJob.Status.COMPLETED, {}, WebhookState.ACTIVE),
            ("after_an_append_poll", ExternalDataJob.Status.COMPLETED, {"sync_type": "append"}, WebhookState.CATCH_UP),
            (
                "after_an_incremental_poll",
                ExternalDataJob.Status.COMPLETED,
                {"sync_type": "incremental"},
                WebhookState.CATCH_UP,
            ),
            (
                "after_a_full_refresh",
                ExternalDataJob.Status.COMPLETED,
                {"sync_type": "full_refresh"},
                WebhookState.CATCH_UP,
            ),
            (
                "after_a_job_without_a_recorded_sync_type",
                ExternalDataJob.Status.COMPLETED,
                {"sync_type": None},
                WebhookState.ACTIVE,
            ),
            ("after_a_failed_append_poll", ExternalDataJob.Status.FAILED, {"sync_type": "append"}, WebhookState.ACTIVE),
            (
                "after_a_failed_fallback_poll",
                ExternalDataJob.Status.FAILED,
                {"webhook_fallback": "incremental"},
                WebhookState.ACTIVE,
            ),
            ("first_run", None, None, WebhookState.ACTIVE),
        ]
    )
    def test_polls_once_more_when_the_webhook_starts_to_deliver(
        self, _name: str, previous_status: str | None, previous_marks: dict | None, expected_state: WebhookState
    ) -> None:
        source, schema, job = self._setup(sync_type="webhook", initial_sync_complete=True, webhook="enabled")
        if previous_status is not None:
            previous = ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=previous_status,
                pipeline_version=ExternalDataJob.PipelineVersion.V3,
                schema_snapshot={"name": "Customer", "sync_type": "webhook", **(previous_marks or {})},
            )
            ExternalDataJob.objects.filter(id=previous.id).update(created_at=job.created_at - timedelta(hours=1))

        manager, state = self._webhook_state(source, schema, job)
        # The source reports a poll that stopped at its time budget. Only a catch-up run keeps the mark.
        manager.record_catch_up_incomplete()

        job.refresh_from_db()
        assert state is expected_state
        assert not manager.webhook_missing
        expected_snapshot = {"name": "Customer", "sync_type": "webhook", "scheduled_full_refresh": True}
        if expected_state is WebhookState.CATCH_UP:
            expected_snapshot["webhook_catch_up"] = True
            expected_snapshot["webhook_catch_up_incomplete"] = True
        assert job.schema_snapshot == expected_snapshot


class TestDbReadWithRetry:
    def test_rides_out_pool_wait_timeout_then_succeeds(self):
        sentinel = object()
        fn = MagicMock(
            side_effect=[
                OperationalError("query_wait_timeout"),
                OperationalError("query_wait_timeout"),
                sentinel,
            ]
        )

        with patch(_CLOSE_CONNECTIONS_PATH) as close, patch(_SLEEP_PATH) as sleep:
            result = db_read_with_retry(fn)

        assert result is sentinel
        assert fn.call_count == 3
        # Connections evicted before every attempt, including the two that failed.
        assert close.call_count == 3
        # Backoff grows per `min(2 * attempt, 30)`: 2s after the 1st failure, 4s after the 2nd.
        assert sleep.call_args_list == [call(2), call(4)]

    def test_reraises_after_exhausting_attempts(self):
        fn = MagicMock(side_effect=OperationalError("query_wait_timeout"))

        with patch(_CLOSE_CONNECTIONS_PATH), patch(_SLEEP_PATH):
            with pytest.raises(OperationalError):
                db_read_with_retry(fn)

        assert fn.call_count == 4

    def test_non_operational_error_propagates_without_retry(self):
        fn = MagicMock(side_effect=ValueError("not a connection problem"))

        with patch(_CLOSE_CONNECTIONS_PATH), patch(_SLEEP_PATH) as sleep:
            with pytest.raises(ValueError):
                db_read_with_retry(fn)

        assert fn.call_count == 1
        sleep.assert_not_called()


# -- Integration tests using MinIO --


async def _upload_parquet_to_minio(
    minio_client, key: str, payloads: list[dict], team_id: int = 99, schema_id: str = "test-schema"
) -> None:
    parquet_bytes = _make_webhook_parquet_bytes(payloads, team_id=team_id, schema_id=schema_id)
    await minio_client.put_object(Bucket=BUCKET_NAME, Key=key, Body=parquet_bytes)


async def _minio_key_exists(minio_client, key: str) -> bool:
    try:
        await minio_client.head_object(Bucket=BUCKET_NAME, Key=key)
        return True
    except minio_client.exceptions.ClientError:
        return False


@pytest.fixture(scope="session")
def _object_store_unreachable() -> str | None:
    """Probe the object store once per session; the error string when it's unreachable.

    Each MinIO-backed test otherwise pays the full connection timeout independently just to
    error with the same message when the store isn't running.
    """

    async def _probe() -> None:
        async with create_test_client(
            "s3",
            aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
            aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
        ) as client:
            await client.list_buckets()

    try:
        asyncio.run(_probe())
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


@pytest.fixture
async def minio_client(_object_store_unreachable):
    if _object_store_unreachable is not None:
        raise ConnectionError(
            f"object store at {settings.OBJECT_STORAGE_ENDPOINT} is unreachable: {_object_store_unreachable}"
        )
    async with create_test_client(
        "s3",
        aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
        aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
    ) as client:
        try:
            await client.head_bucket(Bucket=BUCKET_NAME)
        except Exception:
            await client.create_bucket(Bucket=BUCKET_NAME)

        yield client

        # Clean up all objects in the bucket after each test
        response = await client.list_objects_v2(Bucket=BUCKET_NAME)
        for obj in response.get("Contents", []):
            await client.delete_object(Bucket=BUCKET_NAME, Key=obj["Key"])


@pytest.fixture
def minio_settings():
    with override_settings(
        DATAWAREHOUSE_BUCKET=BUCKET_NAME,
        DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
        DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
        DATAWAREHOUSE_BUCKET_DOMAIN="objectstorage:19000",
        USE_LOCAL_SETUP=True,
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.usefixtures("minio_settings")
class TestWebhookSourceManagerWithMinIO:
    async def test_list_parquet_files_from_s3(self, minio_client):
        team_id = 99
        schema_id = "test-schema-list"
        prefix = f"source_webhook_producer/{team_id}/{schema_id}"

        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch1.parquet", [{"id": "1"}], team_id=team_id, schema_id=schema_id
        )
        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch2.parquet", [{"id": "2"}], team_id=team_id, schema_id=schema_id
        )

        manager = _make_manager(team_id=team_id, schema_id=schema_id)
        files = await manager._list_webhook_parquet_files()

        assert len(files) == 2
        assert all(file.path.endswith(".parquet") for file in files)

    async def test_list_parquet_files_returns_empty_when_prefix_missing(self, minio_client):
        manager = _make_manager(team_id=12345, schema_id="nonexistent")
        files = await manager._list_webhook_parquet_files()

        assert files == []

    async def test_a_failed_job_leaves_its_files_for_the_next_job(self, minio_client):
        team_id = 99
        schema_id = "test-schema-items"
        key = f"source_webhook_producer/{team_id}/{schema_id}/batch.parquet"

        payloads = [
            {"id": "1", "name": "alice"},
            {"id": "2", "name": "bob"},
        ]
        await _upload_parquet_to_minio(minio_client, key, payloads, team_id=team_id, schema_id=schema_id)

        # job-1 queues the batch and then fails to load it, so nothing deletes its files.
        first = [
            table async for table in _make_manager(team_id=team_id, schema_id=schema_id, job_id="job-1").get_items()
        ]
        second = [
            table async for table in _make_manager(team_id=team_id, schema_id=schema_id, job_id="job-2").get_items()
        ]

        for tables in (first, second):
            assert len(tables) == 1
            assert tables[0].column("id").to_pylist() == ["1", "2"]
            assert tables[0].column("name").to_pylist() == ["alice", "bob"]
        assert await _minio_key_exists(minio_client, key)

    async def test_a_completed_attempt_deletes_only_the_files_it_read(self, minio_client):
        team_id = 99
        schema_id = "test-schema-complete"
        prefix = f"source_webhook_producer/{team_id}/{schema_id}"

        for name in ("a", "b"):
            await _upload_parquet_to_minio(
                minio_client, f"{prefix}/{name}.parquet", [{"id": name}], team_id=team_id, schema_id=schema_id
            )
        # The manifest of an earlier job that failed.
        await minio_client.put_object(
            Bucket=BUCKET_NAME,
            Key=f"{prefix}/_consumed/job-0-a1/000000.json",
            Body=orjson.dumps({"files": [f"{BUCKET_NAME}/{prefix}/a.parquet"]}),
        )

        first_attempt = _make_manager(team_id=team_id, schema_id=schema_id, job_id="job-1", activity_attempt=1)
        assert len([table async for table in first_attempt.get_items(batch_row_limit=1)]) == 2

        # An event arrives, and a second attempt of the same job lists it while the first attempt loads.
        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/c.parquet", [{"id": "c"}], team_id=team_id, schema_id=schema_id
        )
        second_attempt = _make_manager(team_id=team_id, schema_id=schema_id, job_id="job-1", activity_attempt=2)
        assert len([table async for table in second_attempt.get_items()]) == 1

        assert await delete_consumed_webhook_files(team_id, schema_id, "job-1", attempt=3) == 0
        assert await delete_consumed_webhook_files(team_id, schema_id, "job-1", attempt=1) == 2

        response = await minio_client.list_objects_v2(Bucket=BUCKET_NAME, Prefix=prefix)
        assert [obj["Key"] for obj in response.get("Contents", [])] == [f"{prefix}/c.parquet"]

    async def test_get_items_applies_transformer(self, minio_client):
        team_id = 99
        schema_id = "test-schema-transform"
        prefix = f"source_webhook_producer/{team_id}/{schema_id}"

        await _upload_parquet_to_minio(
            minio_client,
            f"{prefix}/batch.parquet",
            [{"id": "1", "extra": "drop_me"}],
            team_id=team_id,
            schema_id=schema_id,
        )

        manager = _make_manager(team_id=team_id, schema_id=schema_id)
        tables = [table async for table in manager.get_items(table_transformer=lambda t: t.select(["id"]))]

        assert len(tables) == 1
        assert tables[0].column_names == ["id"]

    async def test_get_items_batches_multiple_small_files(self, minio_client):
        team_id = 99
        schema_id = "test-schema-multi"
        prefix = f"source_webhook_producer/{team_id}/{schema_id}"

        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch_a.parquet", [{"id": "a"}], team_id=team_id, schema_id=schema_id
        )
        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch_b.parquet", [{"id": "b"}], team_id=team_id, schema_id=schema_id
        )

        manager = _make_manager(team_id=team_id, schema_id=schema_id)
        tables = [table async for table in manager.get_items()]

        # Small files are batched into a single table
        assert len(tables) == 1
        ids = sorted(id for id in tables[0].column("id").to_pylist() if id is not None)
        assert ids == ["a", "b"]

    async def test_get_items_yields_multiple_batches_when_row_limit_exceeded(self, minio_client):
        team_id = 99
        schema_id = "test-schema-batch-limit"
        prefix = f"source_webhook_producer/{team_id}/{schema_id}"

        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch_a.parquet", [{"id": "a"}], team_id=team_id, schema_id=schema_id
        )
        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch_b.parquet", [{"id": "b"}], team_id=team_id, schema_id=schema_id
        )
        await _upload_parquet_to_minio(
            minio_client, f"{prefix}/batch_c.parquet", [{"id": "c"}], team_id=team_id, schema_id=schema_id
        )

        manager = _make_manager(team_id=team_id, schema_id=schema_id)
        # Set row limit to 2 so that 3 files (1 row each) produce 2 batches
        tables = [table async for table in manager.get_items(batch_row_limit=2)]

        assert len(tables) == 2
        all_ids = sorted([row for t in tables for row in t.column("id").to_pylist() if row is not None])
        assert all_ids == ["a", "b", "c"]

    async def test_get_items_skips_file_with_wrong_team_id(self, minio_client):
        team_id = 99
        schema_id = "test-schema-validate"
        prefix = f"source_webhook_producer/{team_id}/{schema_id}"
        key = f"{prefix}/batch.parquet"

        await _upload_parquet_to_minio(minio_client, key, [{"id": "1"}], team_id=999, schema_id=schema_id)

        manager = _make_manager(team_id=team_id, schema_id=schema_id)
        tables = [table async for table in manager.get_items()]

        assert len(tables) == 0
        assert not await _minio_key_exists(minio_client, key)
