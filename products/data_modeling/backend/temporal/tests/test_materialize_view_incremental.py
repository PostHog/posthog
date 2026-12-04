"""Incremental materialization, exercised against real deltalite and real Delta tables.

Mocked out here: only ``hogql_table`` (so a test controls exactly which rows a "run" returns). The write path itself is real, because every load-bearing unknown lives in the
Rust crate — key matching, duplicate rejection, schema handling, column-name case — and a mock
would assert our idea of deltalite rather than deltalite.
"""

import asyncio
import functools
import threading
import contextlib
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import pytest
import unittest.mock

from django.conf import settings
from django.test import override_settings

import pyarrow as pa
import deltalake
import structlog
from structlog.testing import capture_logs

from posthog.sync import database_sync_to_async
from posthog.temporal.common.clickhouse import (
    ClickHouseMemoryLimitExceededError,
    ClickHouseQueryTimeoutError,
    ClickHouseTooManyBytesError,
    ClickHouseTooManyRowsOrBytesError,
)

from products.data_modeling.backend.facade.api import get_incremental_state, set_incremental_state
from products.data_modeling.backend.facade.models import DataModelingJob, DataModelingJobEngine
from products.data_modeling.backend.logic.incremental import save_window_span
from products.data_modeling.backend.temporal.activities import (
    FailMaterializationInputs,
    MaterializeViewInputs,
    fail_materialization_activity,
    incremental_write,
    materialize_view as materialize_view_module,
    materialize_view_activity,
)
from products.data_modeling.backend.temporal.activities.arrow_batch_transforms import InvalidUtf8KeyError
from products.data_modeling.backend.temporal.activities.incremental_write import (
    DuplicateUniqueKeyError,
    IncrementalWriteError,
    TableUnreadableError,
    UniqueKeyCapError,
)
from products.data_modeling.backend.temporal.activities.materialize_view import (
    FAILED_UPDATE_REASON_PREFIX,
    FIRST_BUILD_RESUMED_REASON,
    IncrementalWindow,
    WindowCannotShrinkError,
    _build_model_table_uri,
    get_aws_storage_options,
)
from products.data_modeling.backend.temporal.activities.utils import count_leading_failures, is_externally_aborted
from products.data_modeling.backend.temporal.workflows.materialize_view import NON_RETRYABLE_ERRORS
from products.data_warehouse.backend.facade.api import get_s3_client
from products.warehouse_sources.backend.facade.models import DataWarehouseTable

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]

CONFIG = {"enabled": True, "incremental_key": "day", "unique_key": ["day"]}

DAY1 = datetime(2026, 8, 1, tzinfo=UTC)
DAY2 = datetime(2026, 8, 2, tzinfo=UTC)
DAY3 = datetime(2026, 8, 3, tzinfo=UTC)

EVENT_LOOP_TURN_TIMEOUT_SECONDS = 5


def _batch(days: list[datetime | None], counts: list[int], *, value_column: str = "c") -> pa.RecordBatch:
    arrays = cast(
        Collection[pa.Array],
        [pa.array(days, type=pa.timestamp("us", tz="UTC")), pa.array(counts, type=pa.int64())],
    )
    return pa.RecordBatch.from_arrays(arrays, names=["day", value_column])


def _day_batch(day: datetime, **columns: pa.Array) -> pa.RecordBatch:
    rows = len(next(iter(columns.values())))
    days = pa.array([day] * rows, type=pa.timestamp("us", tz="UTC"))
    arrays = cast(Collection[pa.Array], [days, *columns.values()])
    return pa.RecordBatch.from_arrays(arrays, names=["day", *columns])


def _not_utf8(*values: bytes) -> pa.Array:
    return pa.array(list(values), pa.binary()).view(pa.string())


def _rows(table_uri: str) -> list[tuple[Any, Any]]:
    """Stored rows as (day, value), sorted, so tests assert content rather than counts."""
    table = deltalake.DeltaTable(table_uri, storage_options=get_aws_storage_options()).to_pyarrow_table()
    value_column = next(name for name in table.column_names if name != "day")
    pairs = list(zip(table.column("day").to_pylist(), table.column(value_column).to_pylist()))
    return sorted(pairs, key=lambda pair: (pair[0] is None, pair[0]))


def _mock_hogql_table(
    *batches: pa.RecordBatch,
    value_column: str = "c",
    windows: list[Any] | None = None,
    column_types: list[tuple[str, str]] | None = None,
):
    """Stand in for one run: yields the given batches, ignoring the window.

    The window's effect on the generated SQL is covered by the filter-injection tests; what matters
    here is what the write path does with the rows that come back. ``windows`` collects the window
    each run was given, for tests that assert on the computed lower bound.
    """
    # DateTime64 so the activity's arrow transform passes an already-typed timestamp
    # through, the way it does for a real ClickHouse DateTime64 column.
    types = column_types or [("day", "DateTime64(6, 'UTC')"), (value_column, "Int64")]

    def factory(*args, **kwargs):
        if windows is not None:
            windows.append(kwargs.get("window"))
        del args, kwargs

        async def generator():
            for batch in batches:
                yield batch, types

        return generator()

    return factory


def _settings(bucket_name: str):
    return override_settings(
        BUCKET_URL=f"s3://{bucket_name}",
        DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
        DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
        DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
    )


async def _run(
    activity_environment,
    ateam,
    anode,
    ajob,
    adag,
    *batches: pa.RecordBatch,
    value_column: str = "c",
    windows: list[Any] | None = None,
    column_types: list[tuple[str, str]] | None = None,
):
    with (
        unittest.mock.patch(
            "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table",
            _mock_hogql_table(*batches, value_column=value_column, windows=windows, column_types=column_types),
        ),
    ):
        return await activity_environment.run(
            materialize_view_activity,
            MaterializeViewInputs(team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)),
        )


async def _configure(asaved_query, config: dict | None = None) -> None:
    asaved_query.incremental_config = config if config is not None else CONFIG
    await database_sync_to_async(asaved_query.save)(update_fields=["incremental_config"])


@pytest.mark.usefixtures("minio_client")
class TestIncrementalMaterialization:
    async def test_first_run_rebuilds_and_records_a_watermark(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """With no watermark there is nothing to build on, so the first run is a full refresh —
        which is also the only path that creates the Delta table deltalite later opens."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            result = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))

        assert result.row_count == 2
        assert _rows(result.table_uri) == [(DAY1, 10), (DAY2, 20)]

        await database_sync_to_async(asaved_query.refresh_from_db)()
        state = get_incremental_state(asaved_query)
        assert state.last_run_mode == "full_refresh"
        assert state.watermark is not None
        assert state.has_incremental_history is True

        # The runs UI reads the mode off the job to explain what its row count means.
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "full_refresh"
        assert ajob.full_refresh_reason == "first run"

    async def test_second_run_updates_touched_rows_and_leaves_the_rest(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """The point of the feature: a run rewrites only the keys it returned."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))
            second = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2, DAY3], [99, 30]))

        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 99), (DAY3, 30)]

        # The returned file list is what the publish copies to S3 for querying. deltalite commits
        # through its own handle, so a handle opened before the upserts would still name the
        # pre-run files here and the published table would silently lose the run's writes.
        live = deltalake.DeltaTable(first.table_uri, storage_options=get_aws_storage_options())
        assert sorted(second.file_uris) == sorted(live.file_uris())

        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).last_run_mode == "incremental"

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "incremental"
        assert ajob.full_refresh_reason is None

    async def test_opening_the_delta_table_leaves_the_event_loop_free(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        event_loop = asyncio.get_running_loop()
        event_loop_ran_during_open: list[bool] = []

        class TableOpenedWhileTheEventLoopRuns(deltalake.DeltaTable):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                event_loop_turned = threading.Event()
                event_loop.call_soon_threadsafe(event_loop_turned.set)
                event_loop_ran_during_open.append(event_loop_turned.wait(timeout=EVENT_LOOP_TURN_TIMEOUT_SECONDS))
                super().__init__(*args, **kwargs)

        with (
            _settings(bucket_name),
            unittest.mock.patch.object(deltalake, "DeltaTable", TableOpenedWhileTheEventLoopRuns),
        ):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))
            opens_in_full_refresh = len(event_loop_ran_during_open)
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2, DAY3], [99, 30]))

        assert opens_in_full_refresh > 0
        assert len(event_loop_ran_during_open) > opens_in_full_refresh
        assert all(event_loop_ran_during_open)

    async def test_replaying_a_run_does_not_duplicate_rows(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """Activities retry. If the key match were wrong, a retry would append instead of replace
        and the table would grow a duplicate per run, with nothing failing."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2], [20]))
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2], [20]))

        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 20)]

    async def test_a_recomputed_group_is_replaced_not_added_to(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """An aggregate must be overwritten, never combined. This is what makes non-associative
        aggregates safe: a bucket is recomputed whole, never merged."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [7]))

        assert _rows(first.table_uri) == [(DAY1, 7)]

    async def test_camelcase_columns_survive_an_upsert(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """delta-rs's MERGE routes through DataFusion, which lowercases identifiers and then fails
        to resolve them. deltalite has no DataFusion and matches column names exactly. Data
        modeling is this codebase's main producer of camelCase columns, and the crate's own suite
        has no mixed-case test, so this is the one pinning it."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _batch([DAY1], [10], value_column="personId"),
                value_column="personId",
            )
            await _run(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _batch([DAY2], [20], value_column="personId"),
                value_column="personId",
            )

        table = deltalake.DeltaTable(first.table_uri, storage_options=get_aws_storage_options())
        assert "personId" in table.to_pyarrow_table().column_names
        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 20)]

    async def test_a_null_unique_key_fails_the_run_instead_of_duplicating(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """deltalite's keys are NULL-unsafe by design: a null never matches, so the row would be
        inserted every run forever. Failing loudly is the only honest option."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

            with pytest.raises(IncrementalWriteError, match="is null"):
                await _run(activity_environment, ateam, anode, ajob, adag, _batch([None], [20]))

        assert _rows(first.table_uri) == [(DAY1, 10)], "the failed run must not have written anything"

    async def test_duplicate_unique_keys_fail_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """A duplicate means the declared key does not identify a row. Silently keeping one would
        hide a misconfiguration and drop real data."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))
            await database_sync_to_async(asaved_query.refresh_from_db)()
            before = get_incremental_state(asaved_query).watermark

            with pytest.raises(DuplicateUniqueKeyError, match="does not identify a single row") as error:
                await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2, DAY2], [20, 21]))

        # A rebuild reads the same repeated key, so the run fails at once instead of retrying as a
        # full refresh that scans the whole query and fails the same way.
        assert type(error.value).__name__ in NON_RETRYABLE_ERRORS
        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).watermark == before
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.full_refresh_reason is None

    async def test_schema_drift_clears_the_watermark_so_the_next_run_rebuilds(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """deltalite null-pads a column the batch is missing, overwriting stored values. The query
        text is unchanged here, so the fingerprint cannot catch it — this guard has to."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

            with pytest.raises(IncrementalWriteError):
                await _run(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _batch([DAY2], [20], value_column="renamed"),
                    value_column="renamed",
                )

        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).watermark is None

    async def test_a_log_that_vanishes_mid_run_clears_the_watermark_so_the_retry_rebuilds(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """The table opens at the start of the run, then its log is gone when deltalite opens it to
        upsert. Without the watermark cleared, every retry repeats the same failed upsert."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

            def remove_log_then_yield(*args, **kwargs):
                async def generator():
                    await asyncio.to_thread(get_s3_client().delete, f"{first.table_uri}/_delta_log", recursive=True)
                    yield _batch([DAY2], [20]), [("day", "DateTime64(6, 'UTC')"), ("c", "Int64")]

                return generator()

            with (
                unittest.mock.patch(
                    "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table",
                    remove_log_then_yield,
                ),
                pytest.raises(TableUnreadableError),
            ):
                await activity_environment.run(
                    materialize_view_activity,
                    MaterializeViewInputs(
                        team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
                    ),
                )

            await database_sync_to_async(asaved_query.refresh_from_db)()
            assert get_incremental_state(asaved_query).watermark is None

            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "full_refresh"
        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 20)]

    @pytest.mark.parametrize(
        "column_types,first,second,expected",
        [
            pytest.param(
                [("c", "UInt64"), ("flag", "UInt8")],
                _day_batch(DAY1, c=pa.array([10], pa.uint64()), flag=pa.array([1], pa.uint8())),
                _day_batch(DAY2, c=pa.array([20], pa.uint64()), flag=pa.array([200], pa.uint8())),
                [(DAY1, 10, 1), (DAY2, 20, 200)],
                id="unsigned_integers",
            ),
            pytest.param(
                [("c", "Array(Decimal(76, 10))")],
                _day_batch(DAY1, c=pa.array([[Decimal("12.5")]], pa.list_(pa.decimal256(76, 10)))),
                _day_batch(DAY2, c=pa.array([[Decimal("7.25")]], pa.list_(pa.decimal256(76, 10)))),
                [(DAY1, [Decimal("12.5")]), (DAY2, [Decimal("7.25")])],
                id="decimal256_in_an_array",
            ),
            pytest.param(
                [("c", "String")],
                _day_batch(DAY1, c=_not_utf8(b"caf\xc3")),
                _day_batch(DAY2, c=_not_utf8(b"\xffok")),
                [(DAY1, "caf\ufffd"), (DAY2, "\ufffdok")],
                id="string_that_is_not_valid_utf8",
            ),
        ],
    )
    async def test_a_column_delta_cannot_store_as_sent_stays_incremental_across_runs(
        self,
        activity_environment,
        ateam,
        anode,
        asaved_query,
        ajob,
        bucket_name,
        adag,
        column_types: list[tuple[str, str]],
        first: pa.RecordBatch,
        second: pa.RecordBatch,
        expected: list[tuple[Any, ...]],
    ):
        await _configure(asaved_query)
        column_types = [("day", "DateTime64(6, 'UTC')"), *column_types]

        with _settings(bucket_name):
            result = await _run(activity_environment, ateam, anode, ajob, adag, first, column_types=column_types)
            await _run(activity_environment, ateam, anode, ajob, adag, second, column_types=column_types)

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "incremental"
        assert ajob.full_refresh_reason is None

        table = deltalake.DeltaTable(result.table_uri, storage_options=get_aws_storage_options()).to_pyarrow_table()
        assert sorted(tuple(row.values()) for row in table.to_pylist()) == expected

    @pytest.mark.parametrize("seeded", [pytest.param(False, id="full_refresh"), pytest.param(True, id="incremental")])
    async def test_a_unique_key_that_is_not_valid_utf8_fails_before_writing(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, seeded: bool
    ):
        await _configure(asaved_query, {**CONFIG, "unique_key": ["c"]})
        column_types = [("day", "DateTime64(6, 'UTC')"), ("c", "String")]

        with _settings(bucket_name):
            table_uri = _build_model_table_uri(ateam.pk, asaved_query.id.hex, asaved_query.storage_name)
            if seeded:
                await _run(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _day_batch(DAY1, c=pa.array(["k"])),
                    column_types=column_types,
                )
                seeded_version = deltalake.DeltaTable(table_uri, storage_options=get_aws_storage_options()).version()

            with pytest.raises(InvalidUtf8KeyError, match='Key column "c"'):
                await _run(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _day_batch(DAY2, c=_not_utf8(b"k\xff", b"k\xfe")),
                    column_types=column_types,
                )

            if seeded:
                table = deltalake.DeltaTable(table_uri, storage_options=get_aws_storage_options())
                assert table.version() == seeded_version
            else:
                assert not deltalake.DeltaTable.is_deltatable(table_uri, storage_options=get_aws_storage_options())

    async def test_a_rebuild_after_a_failed_update_is_not_labelled_a_first_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

            with pytest.raises(IncrementalWriteError):
                await _run(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _batch([DAY2], [20], value_column="renamed"),
                    value_column="renamed",
                )

            await _run(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _batch([DAY2], [20], value_column="renamed"),
                value_column="renamed",
            )

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "full_refresh"
        assert ajob.full_refresh_reason is not None
        assert ajob.full_refresh_reason.startswith(FAILED_UPDATE_REASON_PREFIX)

    async def test_a_definition_change_forces_a_rebuild(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """Rows built under the old query must not survive alongside rows built under the new one."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

            asaved_query.query = {"query": "SELECT 2", "kind": "HogQLQuery"}
            await database_sync_to_async(asaved_query.save)(update_fields=["query"])

            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2], [20]))

        assert _rows(first.table_uri) == [(DAY2, 20)], "the rebuild must drop rows from the old definition"

        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).last_run_mode == "full_refresh"

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.full_refresh_reason == "definition changed"

    @pytest.mark.parametrize(
        "recorded_location",
        [None, "s3://elsewhere/modeling/renamed_view"],
        ids=["progress-saved-without-a-location", "progress-saved-for-another-location"],
    )
    async def test_a_watermark_from_another_table_location_is_not_reused(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, recorded_location
    ):
        # A renamed view could write past its backing table's location and save a watermark for
        # that write. An update of the backing table from that watermark would skip those rows.
        await _configure(asaved_query)
        latest_output = _batch([DAY1, DAY2, DAY3], [10, 99, 30])

        def honouring_the_window(*args, **kwargs):
            window = kwargs.get("window")

            async def generator():
                batch = latest_output
                if window is not None:
                    keep = [day >= window.since for day in batch.column("day").to_pylist()]
                    batch = batch.filter(pa.array(keep))
                yield batch, [("day", "DateTime64(6, 'UTC')"), ("c", "Int64")]

            return generator()

        def write_progress_elsewhere() -> None:
            asaved_query.refresh_from_db()
            asaved_query.table = DataWarehouseTable.objects.create(
                team=ateam,
                name=asaved_query.name,
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                url_pattern=asaved_query.url_pattern,
                created_via=DataWarehouseTable.CreatedVia.MATERIALIZED_VIEW,
            )
            asaved_query.name = "renamed_view"
            asaved_query.save(update_fields=["table", "name"])
            fingerprint = get_incremental_state(asaved_query).definition_fingerprint
            set_incremental_state(asaved_query, watermark=DAY3, fingerprint=fingerprint, mode="full_refresh")
            state = dict(asaved_query.incremental_state)
            state.pop("table_uri", None)
            if recorded_location is not None:
                state["table_uri"] = recorded_location
            asaved_query.incremental_state = state
            asaved_query.save(update_fields=["incremental_state"])

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))
            await database_sync_to_async(write_progress_elsewhere)()
            with unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", honouring_the_window
            ):
                result = await activity_environment.run(
                    materialize_view_activity,
                    MaterializeViewInputs(
                        team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
                    ),
                )

        assert result.table_uri == first.table_uri
        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 99), (DAY3, 30)]

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.full_refresh_reason == "table location changed"

    async def test_a_failed_rebuild_is_not_followed_by_an_incremental_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # A rebuild rewrites the table in place, so a failure after its first batch leaves a
        # truncated table. The next run must rebuild it, not upsert its window onto what is left.
        await _configure(asaved_query)
        original_query = asaved_query.query
        full_output = _batch([DAY1, DAY2, DAY3], [10, 20, 30])

        def honouring_the_window(*args, **kwargs):
            window = kwargs.get("window")

            async def generator():
                batch = full_output
                if window is not None:
                    keep = [day >= window.since for day in batch.column("day").to_pylist()]
                    batch = batch.filter(pa.array(keep))
                yield batch, [("day", "DateTime64(6, 'UTC')"), ("c", "Int64")]

            return generator()

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, full_output)

            asaved_query.query = {"query": "SELECT 2", "kind": "HogQLQuery"}
            await database_sync_to_async(asaved_query.save)(update_fields=["query"])
            with pytest.raises(IncrementalWriteError, match="does not identify a single row"):
                await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]), _batch([DAY1], [11]))

            asaved_query.query = original_query
            await database_sync_to_async(asaved_query.save)(update_fields=["query"])
            with unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.hogql_table", honouring_the_window
            ):
                result = await activity_environment.run(
                    materialize_view_activity,
                    MaterializeViewInputs(
                        team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)
                    ),
                )

        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 20), (DAY3, 30)]
        assert result.incremental is False

        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.full_refresh_reason == "definition changed"

    async def test_a_zero_row_window_leaves_the_table_and_watermark_alone(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """A quiet window is normal, not an error, and must not truncate the table."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))
            await database_sync_to_async(asaved_query.refresh_from_db)()
            before = get_incremental_state(asaved_query).watermark

            result = await _run(activity_environment, ateam, anode, ajob, adag, _batch([], []))

        assert result.row_count == 0
        assert _rows(first.table_uri) == [(DAY1, 10)]

        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).watermark == before

    async def test_a_vacuum_commit_conflict_does_not_fail_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        # A test cannot make a concurrent writer win the vacuum's commit on purpose, so the vacuum
        # raises the error delta-rs gives when that race is lost. The first run takes the
        # full-refresh path and the second run takes the incremental path.
        conflict = deltalake.exceptions.CommitFailedError("a concurrent transaction deleted data this operation read")

        with (
            _settings(bucket_name),
            unittest.mock.patch.object(deltalake.DeltaTable, "vacuum", side_effect=conflict) as vacuum,
        ):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))
            second = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2, DAY3], [99, 30]))

        assert vacuum.call_count == 2
        assert _rows(first.table_uri) == [(DAY1, 10), (DAY2, 99), (DAY3, 30)]
        live = deltalake.DeltaTable(first.table_uri, storage_options=get_aws_storage_options())
        assert sorted(second.file_uris) == sorted(live.file_uris())

        await database_sync_to_async(asaved_query.refresh_from_db)()
        state = get_incremental_state(asaved_query)
        assert state.last_run_mode == "incremental"
        assert state.watermark is not None

    async def test_a_vacuum_error_that_is_not_a_conflict_fails_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        error = deltalake.exceptions.DeltaError("Generic error: the object store refused the delete")

        with (
            _settings(bucket_name),
            unittest.mock.patch.object(deltalake.DeltaTable, "vacuum", side_effect=error),
            pytest.raises(deltalake.exceptions.DeltaError, match="object store refused the delete"),
        ):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

    async def test_no_config_rebuilds_every_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY2], [20]))

        assert _rows(first.table_uri) == [(DAY2, 20)]

    async def test_multiple_batches_in_one_run_all_land(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """A run streams ~100MB batches, each its own upsert. Every batch's rows must land."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [1]))
            result = await _run(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _batch([DAY2], [20]),
                _batch([DAY3], [30]),
            )

        assert result.row_count == 2
        assert _rows(first.table_uri) == [(DAY1, 1), (DAY2, 20), (DAY3, 30)]

    async def test_a_duplicate_key_across_batches_fails_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """A key repeated across batches within one run is the same misconfiguration as within one
        batch, but per-batch upserts would silently turn it into last-write-wins. The offending
        batch must never be written, and the watermark stays so the batches already written are
        upserted again by the next run."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            first = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [1]))
            await database_sync_to_async(asaved_query.refresh_from_db)()
            before = get_incremental_state(asaved_query).watermark

            with pytest.raises(DuplicateUniqueKeyError, match="does not identify a single row"):
                await _run(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _batch([DAY2], [20]),
                    _batch([DAY3], [30]),
                    _batch([DAY2], [21]),
                )

        assert _rows(first.table_uri) == [(DAY1, 1), (DAY2, 20), (DAY3, 30)], (
            "the duplicate batch must not have replaced the earlier one"
        )

        await database_sync_to_async(asaved_query.refresh_from_db)()
        assert get_incremental_state(asaved_query).watermark == before

    @pytest.mark.parametrize(
        "batches,match",
        [
            pytest.param((_batch([DAY1, None], [10, 20]),), "is null", id="null_key"),
            pytest.param(
                (_batch([DAY1, DAY1], [10, 11]),),
                "does not identify a single row",
                id="duplicate_within_a_batch",
            ),
            pytest.param(
                (_batch([DAY1], [10]), _batch([DAY1], [11])),
                "does not identify a single row",
                id="duplicate_across_batches",
            ),
        ],
    )
    async def test_the_first_run_enforces_the_unique_key(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, batches, match
    ):
        """The seeding full refresh must fail on a null or duplicate key too — a table born in
        violation of the contract would poison every later upsert."""
        await _configure(asaved_query)

        with _settings(bucket_name):
            with pytest.raises(IncrementalWriteError, match=match):
                await _run(activity_environment, ateam, anode, ajob, adag, *batches)

        await database_sync_to_async(asaved_query.refresh_from_db)()
        state = get_incremental_state(asaved_query)
        assert state.watermark is None
        assert state.has_incremental_history is True

    async def test_lookback_shifts_the_second_runs_window(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        """The watermark is persisted as an ISO string; the lookback has to apply to the
        deserialized datetime, or every run silently ignores it and misses late-arriving rows."""
        await _configure(asaved_query, {**CONFIG, "lookback_seconds": 3600})
        windows: list[Any] = []

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]), windows=windows)
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY3], [30]), windows=windows)

        assert windows[0] is None, "the first run is a full refresh with no window"
        assert windows[1] is not None
        assert windows[1].since == DAY2 - timedelta(seconds=3600)


class _RecordingProducer:
    """Stands in for CDPProducer, recording what a run handed it."""

    def __init__(
        self, *, gate: bool = True, fail_on_chunk: int | None = None, cancel_on_chunk: int | None = None
    ) -> None:
        self._gate = gate
        self._fail_on_chunk = fail_on_chunk
        self._cancel_on_chunk = cancel_on_chunk
        self.staged: list[tuple[Any, Any]] = []
        self.clears = 0

    async def should_run(self) -> bool:
        return self._gate

    async def clear(self) -> None:
        self.clears += 1
        self.staged.clear()

    async def stage_chunk(self, chunk: int, batch: Any) -> None:
        if chunk == self._fail_on_chunk:
            raise RuntimeError("s3 is having a day")
        if chunk == self._cancel_on_chunk:
            # What a Temporal activity cancellation looks like from inside: the SDK cancels the
            # asyncio task, which raises this at the next await point, here.
            raise asyncio.CancelledError()
        self.staged.append((chunk, batch))

    def staged_rows(self) -> list[tuple[Any, Any]]:
        pairs: list[tuple[Any, Any]] = []
        for _, batch in self.staged:
            value_column = next(name for name in batch.schema.names if name != "day")
            pairs.extend(zip(batch.column("day").to_pylist(), batch.column(value_column).to_pylist()))
        return sorted(pairs, key=lambda pair: (pair[0] is None, pair[0]))


def _patch_producer(producer: _RecordingProducer):
    return unittest.mock.patch(
        "products.data_modeling.backend.temporal.activities.materialize_view.CDPProducer.for_view",
        return_value=producer,
    )


@pytest.mark.usefixtures("minio_client")
class TestCDPRowStaging:
    """What a run hands to the CDP producer, which is what its subscribed destinations and
    workflows end up running on."""

    async def test_nothing_is_staged_when_nothing_subscribes(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # The gate is the only thing standing between an unsubscribed view and an S3 write per
        # batch, on every run, forever.
        producer = _RecordingProducer(gate=False)
        await _configure(asaved_query)

        with _settings(bucket_name), _patch_producer(producer):
            result = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))

        assert producer.staged == []
        assert producer.clears == 0
        assert result.should_trigger_cdp_producer is False

    async def test_a_full_refresh_stages_the_whole_table(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        producer = _RecordingProducer()
        await _configure(asaved_query)

        with _settings(bucket_name), _patch_producer(producer):
            result = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))

        assert producer.staged_rows() == [(DAY1, 10), (DAY2, 20)]
        assert result.should_trigger_cdp_producer is True

    async def test_an_incremental_run_stages_only_its_window(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # The point of the whole feature: a destination hears about the rows that changed, not
        # every row the view holds.
        await _configure(asaved_query)

        with _settings(bucket_name):
            seed = _RecordingProducer()
            with _patch_producer(seed):
                await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY2], [10, 20]))

            incremental = _RecordingProducer()
            with _patch_producer(incremental):
                result = await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY3], [30]))

        assert result.incremental is True
        assert incremental.staged_rows() == [(DAY3, 30)]

    async def test_a_staging_failure_discards_the_run_and_leaves_the_view_materialized(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # Half a run's rows reaching a destination is worse than none, and the materialization is
        # the product either way.
        producer = _RecordingProducer(fail_on_chunk=1)
        await _configure(asaved_query)

        with _settings(bucket_name), _patch_producer(producer):
            result = await _run(
                activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]), _batch([DAY2], [20])
            )

        assert result.row_count == 2
        assert _rows(result.table_uri) == [(DAY1, 10), (DAY2, 20)]
        assert result.should_trigger_cdp_producer is False
        assert producer.staged == []
        assert producer.clears >= 2, "the prefix is cleared at the start of the run and again on failure"

    async def test_a_cancellation_mid_stage_discards_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # A Temporal activity cancellation raises asyncio.CancelledError, a BaseException rather than
        # an Exception - the same discard-on-first-failure rule must still run, or a cancelled run
        # after staging began leaks its chunks under a prefix no later run's own clear reaches.
        producer = _RecordingProducer(cancel_on_chunk=1)
        await _configure(asaved_query)

        with _settings(bucket_name), _patch_producer(producer):
            with pytest.raises(asyncio.CancelledError):
                await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]), _batch([DAY2], [20]))

        assert producer.staged == []
        assert producer.clears >= 2, "the prefix is cleared at the start of the run and again on cancellation"

    async def test_a_cancellation_after_the_write_loop_discards_the_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # A cancellation doesn't only land mid-write. The logging, heartbeat teardown, and
        # quality-audit lookup between the last write and the MaterializeViewResult being built are
        # await points too, and the run hasn't handed back a result for the workflow to key its own
        # cleanup off until it actually returns one. This simulates the audit lookup being the point
        # that gets cancelled, after every row has already been staged successfully.
        producer = _RecordingProducer()
        await _configure(asaved_query)

        with _settings(bucket_name), _patch_producer(producer):
            with unittest.mock.patch(
                "products.data_modeling.backend.temporal.activities.materialize_view.data_quality_facade.quality_audit_mode",
                side_effect=asyncio.CancelledError(),
            ):
                with pytest.raises(asyncio.CancelledError):
                    await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1], [10]))

        assert producer.staged == []
        assert producer.clears >= 2, "the prefix is cleared at the start of the run and again on cancellation"

    async def test_a_failed_run_stages_nothing(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        # A run that never lands its rows must not announce them either.
        producer = _RecordingProducer()
        await _configure(asaved_query)

        with _settings(bucket_name), _patch_producer(producer):
            with pytest.raises(IncrementalWriteError):
                await _run(activity_environment, ateam, anode, ajob, adag, _batch([DAY1, DAY1], [10, 11]))

        assert producer.staged == []


MATERIALIZE_VIEW = "products.data_modeling.backend.temporal.activities.materialize_view"
TODAY = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
RECENT_0, RECENT_1, RECENT_2 = (TODAY - timedelta(days=days) for days in (6, 4, 2))
TIMESTAMP_TYPES = [("day", "DateTime64(6, 'UTC')"), ("c", "Int64")]
INTEGER_TYPES = [("day", "Int64"), ("c", "Int64")]

HANG = RuntimeError("this window never returns")
WindowFailure = Callable[[IncrementalWindow], BaseException | None]


def _windowing_enabled():
    return unittest.mock.patch(f"{MATERIALIZE_VIEW}.windowed_materialization_enabled", return_value=True)


def _width(window: IncrementalWindow) -> timedelta:
    assert isinstance(window.since, datetime) and isinstance(window.until, datetime)
    return window.until - window.since


def _key_width(window: IncrementalWindow) -> int:
    assert isinstance(window.since, int) and isinstance(window.until, int)
    return window.until - window.since


def _in_window(key: Any, window: IncrementalWindow | None) -> bool:
    if window is None:
        return True
    if key is None:
        return window.include_null_keys
    return key >= window.since and (window.until is None or key < window.until)


class _WindowedSource:
    """Stands in for ClickHouse: returns only the rows inside each window it is asked for."""

    def __init__(
        self,
        rows: list[tuple[Any, int]],
        *,
        windows: list[Any],
        integer_keys: bool = False,
        fail: WindowFailure | None = None,
        partial_on_failure: bool = False,
        first_slot_wait: float = 0,
    ) -> None:
        self.rows = rows
        self._windows = windows
        self._fail = fail
        self._partial_on_failure = partial_on_failure
        self._first_slot_wait = first_slot_wait
        self._key_type = pa.int64() if integer_keys else pa.timestamp("us", tz="UTC")
        self._types = INTEGER_TYPES if integer_keys else TIMESTAMP_TYPES

    def _batch(self, selected: list[tuple[Any, int]]) -> pa.RecordBatch:
        arrays = cast(
            Collection[pa.Array],
            [
                pa.array([key for key, _ in selected], type=self._key_type),
                pa.array([value for _, value in selected], type=pa.int64()),
            ],
        )
        return pa.RecordBatch.from_arrays(arrays, names=["day", "c"])

    def __call__(self, *args, window: IncrementalWindow | None = None, on_query_start=None, **kwargs):
        self._windows.append(window)
        slot_wait = self._first_slot_wait if len(self._windows) == 1 else 0

        async def generator():
            # Stands in for a wait on the worker's ClickHouse slots, which happens before the query starts.
            await asyncio.sleep(slot_wait)  # nosemgrep: no-fixed-sleeps-in-tests
            if on_query_start is not None:
                on_query_start()
            selected = [row for row in self.rows if _in_window(row[0], window)]
            error = self._fail(window) if self._fail is not None and window is not None else None
            if error is HANG:
                await asyncio.Event().wait()
            if error is not None:
                if self._partial_on_failure and selected:
                    yield self._batch([max(selected, key=lambda row: row[0])]), self._types
                raise error
            yield self._batch(selected), self._types

        return generator()

    async def has_rows(self, *args, since: Any = None, until: Any = None, **kwargs) -> bool:
        return any(
            key is not None and (since is None or key >= since) and (until is None or key < until)
            for key, _ in self.rows
        )

    async def sample_key(self, *args, **kwargs) -> Any:
        return next((key for key, _ in self.rows if key is not None), None)


def _short_window_deadline(margin: timedelta = timedelta(seconds=2)):
    return unittest.mock.patch.multiple(
        MATERIALIZE_VIEW, HOGQL_INCREASED_MAX_EXECUTION_TIME=0, WINDOW_DEADLINE_MARGIN=margin
    )


def _fails_when_window_holds(key: Any, error: BaseException, *, wider_than: Any = None, times: int | None = None):
    failures: list[IncrementalWindow] = []

    def fail(window: IncrementalWindow) -> BaseException | None:
        if not _in_window(key, window) or (times is not None and len(failures) >= times):
            return None
        if wider_than is not None and (
            window.until is None
            or (_key_width(window) if isinstance(window.since, int) else _width(window)) <= wider_than
        ):
            return None
        failures.append(window)
        return error

    return fail


async def _run_windowed(
    activity_environment, ateam, anode, ajob, adag, source: _WindowedSource, key_range: tuple[Any, Any]
):
    with (
        _windowing_enabled(),
        unittest.mock.patch(f"{MATERIALIZE_VIEW}.hogql_table", source),
        unittest.mock.patch(
            f"{MATERIALIZE_VIEW}._probe_key_range",
            return_value=materialize_view_module._KeyRange(minimum=key_range[0], maximum=key_range[1]),
        ),
        unittest.mock.patch(f"{MATERIALIZE_VIEW}._has_rows", source.has_rows),
        unittest.mock.patch(f"{MATERIALIZE_VIEW}._sample_key", source.sample_key),
    ):
        return await activity_environment.run(
            materialize_view_activity,
            MaterializeViewInputs(team_id=ateam.pk, dag_id=str(adag.id), node_id=str(anode.id), job_id=str(ajob.id)),
        )


@contextlib.contextmanager
def _unique_key_disk_budget_of_nothing(memory_bytes: int = 0):
    # A disk budget of zero makes any check past ``memory_bytes`` of keys refuse them.
    with (
        unittest.mock.patch(
            f"{MATERIALIZE_VIEW}.UniqueKeyTracker",
            functools.partial(incremental_write.UniqueKeyTracker, max_bytes=memory_bytes),
        ),
        unittest.mock.patch.object(incremental_write, "MAX_UNIQUE_KEY_SPILL_BYTES", 0),
    ):
        yield


def _captured_run_log():
    # The module logger may be cached against a configuration capture_logs cannot see.
    return unittest.mock.patch(f"{MATERIALIZE_VIEW}.LOGGER", structlog.get_logger(MATERIALIZE_VIEW))


async def _state(asaved_query):
    await database_sync_to_async(asaved_query.refresh_from_db)()
    return get_incremental_state(asaved_query)


@pytest.mark.usefixtures("minio_client")
class TestWindowedMaterialization:
    async def test_a_first_build_in_windows_lands_every_row_once(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query, {**CONFIG, "unique_key": ["c"]})
        windows: list[Any] = []
        source = _WindowedSource([(RECENT_0, 1), (None, 5), (RECENT_2, 2)], windows=windows)

        with _settings(bucket_name), _captured_run_log(), capture_logs() as logs:
            result = await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

        assert _rows(result.table_uri) == [(RECENT_0, 1), (RECENT_2, 2), (None, 5)]
        assert len(windows) > 1
        assert windows[0].since <= RECENT_0 and windows[0].include_null_keys
        assert not any(window.include_null_keys for window in windows[1:])
        assert windows[-1].until is None
        state = await _state(asaved_query)
        assert state.watermark == RECENT_2.isoformat()
        assert state.first_build_in_progress is False
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "full_refresh"
        assert result.incremental is False
        finished = [entry["event"] for entry in logs if entry["event"].startswith("Finished window")]
        assert len(finished) == len(windows)

    async def test_a_unique_key_repeated_in_a_later_window_fails_the_first_build(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query, {**CONFIG, "unique_key": ["c"]})
        windows: list[Any] = []
        source = _WindowedSource([(RECENT_0, 1), (RECENT_2, 1)], windows=windows)

        with _settings(bucket_name), pytest.raises(DuplicateUniqueKeyError, match="does not identify a single row"):
            await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

        assert not any(_in_window(RECENT_0, window) and _in_window(RECENT_2, window) for window in windows)

    async def test_a_unique_key_repeated_against_an_earlier_attempt_fails_after_resume(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query, {**CONFIG, "unique_key": ["c"]})
        # Integer keys keep the window bounds independent of the clock.
        rows = [(0, 1), (20, 2), (40, 1)]
        failing = _WindowedSource(
            rows,
            windows=[],
            integer_keys=True,
            fail=_fails_when_window_holds(40, RuntimeError("worker restarted")),
        )

        with _settings(bucket_name):
            with pytest.raises(RuntimeError, match="worker restarted"):
                await _run_windowed(activity_environment, ateam, anode, ajob, adag, failing, (0, 63))
            interrupted = await _state(asaved_query)

            with pytest.raises(DuplicateUniqueKeyError, match="does not identify a single row"):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=[], integer_keys=True),
                    (0, 63),
                )

        assert interrupted.watermark == 20, "the repeated key must be below the resume start"

    @pytest.mark.parametrize(
        "unique_key,rows,fail,error_type,expected_error",
        [
            pytest.param(
                ["c"],
                [(0, 1), (20, 2), (40, 1)],
                None,
                DuplicateUniqueKeyError,
                "Built through 20 so far. The unique key (c) does not identify a single row: one key appears 2 "
                "times in this run's result. Add the columns that tell those rows apart.",
                id="duplicate_unique_key",
            ),
            pytest.param(
                ["day"],
                [(0, 1), (20, 2)],
                _fails_when_window_holds(20, ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded")),
                WindowCannotShrinkError,
                "Built through 0 so far. The window from 20 did not finish even at its smallest size (1), so "
                "the next run will stop here too. Add a filter on day or simplify the query.",
                id="window_cannot_shrink",
            ),
        ],
    )
    async def test_a_non_retryable_failure_after_progress_says_how_far_and_counts_as_a_strike(
        self,
        activity_environment,
        ateam,
        anode,
        asaved_query,
        ajob,
        bucket_name,
        adag,
        unique_key,
        rows,
        fail,
        error_type,
        expected_error,
    ):
        await _configure(asaved_query, {**CONFIG, "unique_key": unique_key})
        # Integer keys keep the window bounds independent of the clock, so the first window is written
        # cleanly before the window that fails.
        source = _WindowedSource(rows, windows=[], integer_keys=True, fail=fail)

        with _settings(bucket_name):
            with pytest.raises(error_type) as raised:
                await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (0, 63))
            with (
                unittest.mock.patch(
                    "products.data_modeling.backend.temporal.activities.notify_materialization_failure.create_notification"
                ),
                unittest.mock.patch(
                    "products.data_modeling.backend.temporal.activities.notify_materialization_failure.send_matview_failure_immediate_email"
                ),
            ):
                await activity_environment.run(
                    fail_materialization_activity,
                    FailMaterializationInputs(
                        team_id=ateam.pk,
                        node_id=str(anode.id),
                        dag_id=str(adag.id),
                        job_id=str(ajob.id),
                        error=str(raised.value),
                    ),
                )

        assert str(raised.value) == expected_error
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.error == expected_error
        failures = await database_sync_to_async(count_leading_failures)(
            asaved_query.id, DataModelingJobEngine.CLICKHOUSE
        )
        assert failures == 1

    async def test_a_first_build_over_the_unique_key_disk_budget_fails_without_halving(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query, {**CONFIG, "unique_key": ["c"]})
        windows: list[Any] = []
        source = _WindowedSource([(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)], windows=windows)

        with (
            _settings(bucket_name),
            _unique_key_disk_budget_of_nothing(),
            pytest.raises(UniqueKeyCapError, match="too many unique keys to verify"),
        ):
            await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

        assert len({window.since for window in windows}) == len(windows)

    async def test_a_key_repeated_inside_one_window_fails_when_the_incremental_key_is_unique(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        source = _WindowedSource([(RECENT_0, 10), (RECENT_0, 11), (RECENT_2, 30)], windows=[])

        with _settings(bucket_name), pytest.raises(DuplicateUniqueKeyError, match="does not identify a single row"):
            await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

    async def test_a_first_build_keyed_on_its_incremental_key_holds_no_keys_across_windows(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        # Two int64 keys per window fit a 24-byte budget, and the six keys of the build do not.
        rows = [(0, 1), (1, 2), (20, 3), (21, 4), (40, 5), (41, 6)]
        windows: list[Any] = []

        with _settings(bucket_name), _unique_key_disk_budget_of_nothing(memory_bytes=24):
            result = await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource(rows, windows=windows, integer_keys=True),
                (0, 63),
            )

        assert _rows(result.table_uri) == rows
        assert all(sum(_in_window(key, window) for key, _ in rows) <= 2 for window in windows)

    @pytest.mark.parametrize(
        "rows,key_range,failing_key,integer_keys",
        [
            pytest.param(
                [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)],
                (RECENT_0, RECENT_2),
                RECENT_1,
                False,
                id="datetime_key",
            ),
            pytest.param([(0, 10), (20, 20), (40, 30)], (0, 40), 20, True, id="integer_key"),
        ],
    )
    async def test_a_retry_after_a_failed_window_resumes_from_the_saved_window(
        self,
        activity_environment,
        ateam,
        anode,
        asaved_query,
        ajob,
        bucket_name,
        adag,
        rows,
        key_range,
        failing_key,
        integer_keys,
    ):
        await _configure(asaved_query)
        retry: list[Any] = []
        failing = _WindowedSource(
            rows,
            windows=[],
            integer_keys=integer_keys,
            fail=_fails_when_window_holds(failing_key, RuntimeError("worker restarted")),
        )

        with _settings(bucket_name):
            with pytest.raises(RuntimeError, match="worker restarted"):
                await _run_windowed(activity_environment, ateam, anode, ajob, adag, failing, key_range)
            interrupted = await _state(asaved_query)

            with unittest.mock.patch(
                f"{MATERIALIZE_VIEW}._seed_unique_keys", wraps=materialize_view_module._seed_unique_keys
            ) as reload_written_keys:
                result = await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=retry, integer_keys=integer_keys),
                    key_range,
                )

        assert interrupted.first_build_in_progress is True
        assert interrupted.progress_job_id == str(ajob.id)
        assert interrupted.watermark == (rows[0][0] if integer_keys else rows[0][0].isoformat())
        assert retry[0].since == rows[0][0]
        assert _rows(result.table_uri) == rows
        assert reload_written_keys.call_count == 0, "a key in a later window can never repeat an earlier one"
        finished = await _state(asaved_query)
        assert finished.first_build_in_progress is False
        assert finished.backfill_until is None
        await database_sync_to_async(ajob.refresh_from_db)()
        assert ajob.run_mode == "full_refresh"
        assert ajob.full_refresh_reason == FIRST_BUILD_RESUMED_REASON

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded"), id="timeout"),
            pytest.param(ClickHouseMemoryLimitExceededError("Code: 241. Memory limit exceeded"), id="memory_limit"),
            pytest.param(ClickHouseTooManyBytesError("Code: 307. Too many bytes"), id="too_many_bytes"),
            pytest.param(ClickHouseTooManyRowsOrBytesError("Code: 396. Too many result rows"), id="too_many_rows"),
            pytest.param(HANG, id="stream_never_returns"),
        ],
    )
    async def test_an_oversized_window_is_halved_and_the_build_finishes(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, error
    ):
        await _configure(asaved_query)
        windows: list[Any] = []
        rows = [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)]
        source = _WindowedSource(
            rows,
            windows=windows,
            fail=_fails_when_window_holds(RECENT_1, error, wider_than=timedelta(days=1)),
            partial_on_failure=True,
        )

        with _settings(bucket_name), _short_window_deadline():
            result = await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

        assert _rows(result.table_uri) == rows
        assert result.row_count == len(rows)
        holding = [window for window in windows if window.until is not None and _in_window(RECENT_1, window)]
        assert _width(holding[-1]) <= timedelta(days=1)

    async def test_a_catch_up_window_over_the_unique_key_cap_is_halved(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        seeded = (RECENT_0 - timedelta(days=2), 1)
        rows = [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)]
        windows: list[Any] = []
        source = _WindowedSource(
            rows,
            windows=windows,
            fail=_fails_when_window_holds(
                RECENT_1, UniqueKeyCapError("too many unique keys"), wider_than=timedelta(days=1)
            ),
            partial_on_failure=True,
        )

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([seeded[0]], [seeded[1]]))
            result = await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

        assert result.incremental is True
        assert _rows(result.table_uri) == [seeded, *rows]
        holding = [window for window in windows if window.until is not None and _in_window(RECENT_1, window)]
        assert _width(holding[-1]) <= timedelta(days=1)

    async def test_a_build_grows_its_windows_again_after_one_times_out(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        # Integer keys keep the window bounds independent of the clock. A row every 4 keys means no
        # window is empty, so every window after the halve is sized by the grow rule alone.
        rows = [(key, key) for key in range(0, 256, 4)]
        windows: list[Any] = []
        source = _WindowedSource(
            rows,
            windows=windows,
            integer_keys=True,
            fail=_fails_when_window_holds(
                20, ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded"), wider_than=16, times=1
            ),
        )

        with _settings(bucket_name):
            result = await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (0, 255))

        assert _rows(result.table_uri) == rows
        widths = [_key_width(window) for window in windows if window.until is not None]
        timed_out = next(
            index for index, window in enumerate(windows) if _in_window(20, window) and _key_width(window) > 16
        )
        retried, after_retry = widths[timed_out + 1], widths[timed_out + 2]
        assert retried == widths[timed_out] // 2
        assert after_retry == retried, "a span that just timed out does not grow straight back"
        assert max(widths[timed_out + 3 :]) > retried

    async def test_a_window_retried_smaller_saves_only_the_rows_it_wrote(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        rows = [(RECENT_0 + timedelta(hours=6 * step), step) for step in range(17)]
        windows: list[Any] = []
        timed_out: list[int] = []

        def fail(window: IncrementalWindow) -> BaseException | None:
            position = len(windows) - 1
            if window.until is None:
                return None
            if not timed_out and _width(window) > timedelta(days=1):
                timed_out.append(position)
                return ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded")
            if timed_out and position >= timed_out[0] + 2:
                return RuntimeError("worker restarted")
            return None

        with _settings(bucket_name):
            with pytest.raises(RuntimeError, match="worker restarted"):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=windows, fail=fail, partial_on_failure=True),
                    (RECENT_0, RECENT_2),
                )
            interrupted = await _state(asaved_query)
            result = await _run_windowed(
                activity_environment, ateam, anode, ajob, adag, _WindowedSource(rows, windows=[]), (RECENT_0, RECENT_2)
            )

        retried = windows[timed_out[0] + 1]
        assert datetime.fromisoformat(interrupted.watermark) < retried.until
        assert _rows(result.table_uri) == rows

    async def test_a_stray_ancient_key_does_not_make_the_build_crawl_through_the_gap(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        rows = [(datetime(2001, 1, 1, tzinfo=UTC), 1), (RECENT_0, 10), (RECENT_2, 30)]
        windows: list[Any] = []

        with _settings(bucket_name):
            result = await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource(rows, windows=windows),
                (rows[0][0], RECENT_2),
            )

        assert _rows(result.table_uri) == rows
        assert len(windows) < 40

    async def test_a_key_before_1970_builds_in_one_query(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        rows = [(datetime(1950, 1, 1, tzinfo=UTC), 1), (RECENT_2, 30)]
        windows: list[Any] = []

        with _settings(bucket_name):
            result = await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource(rows, windows=windows),
                (rows[0][0], RECENT_2),
            )

        assert windows == [None]
        assert _rows(result.table_uri) == rows

    async def test_an_existence_check_closes_its_stream_as_soon_as_it_returns(self, ateam):
        closed: list[bool] = []

        def stream(*args, **kwargs):
            async def generator():
                try:
                    yield _batch([RECENT_0], [1]), TIMESTAMP_TYPES
                    yield _batch([RECENT_1], [2]), TIMESTAMP_TYPES
                finally:
                    closed.append(True)

            return generator()

        with unittest.mock.patch(f"{MATERIALIZE_VIEW}.hogql_table", stream):
            found = await materialize_view_module._has_rows(
                "SELECT toStartOfDay(timestamp) AS day FROM events",
                ateam,
                structlog.get_logger(__name__),
                "day",
                until=TODAY,
            )

        assert found is True
        assert closed == [True]

    async def test_a_window_at_the_minimum_span_fails_without_losing_progress(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        source = _WindowedSource(
            [(RECENT_0, 10), (RECENT_1, 20)],
            windows=[],
            fail=_fails_when_window_holds(RECENT_1, ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded")),
        )

        with _settings(bucket_name), _captured_run_log(), capture_logs() as logs:
            with pytest.raises(WindowCannotShrinkError) as raised:
                await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_1))

        state = await _state(asaved_query)
        assert state.watermark == RECENT_0.isoformat()
        assert "WindowCannotShrinkError" in NON_RETRYABLE_ERRORS
        assert not is_externally_aborted(str(raised.value)), "the failure must count toward suspension"
        [failed] = [entry["event"] for entry in logs if entry["event"].startswith("Attempt 1 failed")]
        assert "in the window from" in failed

    async def test_waiting_for_a_query_slot_does_not_shrink_the_window(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        windows: list[Any] = []
        rows = [(RECENT_0, 10), (RECENT_1, 20)]
        source = _WindowedSource(rows, windows=windows, first_slot_wait=1.0)

        with _settings(bucket_name), _short_window_deadline(timedelta(milliseconds=500)):
            result = await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_1))

        assert _rows(result.table_uri) == rows
        assert len({window.since for window in windows}) == len(windows)

    async def test_adjacent_integer_keys_build_in_separate_windows(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        windows: list[Any] = []
        rows = [(15, 10), (16, 20)]

        with _settings(bucket_name):
            result = await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource(rows, windows=windows, integer_keys=True),
                (15, 16),
            )

        assert _rows(result.table_uri) == rows
        assert windows[0].until == 16

    async def test_a_sampled_datetime_key_reads_as_a_datetime(self, ateam):
        def stream(*args, **kwargs):
            async def generator():
                seconds = pa.array([int(RECENT_0.timestamp())], type=pa.uint32())
                yield pa.RecordBatch.from_arrays([seconds], names=["key_sample"]), [("key_sample", "DateTime('UTC')")]

            return generator()

        with unittest.mock.patch(f"{MATERIALIZE_VIEW}.hogql_table", stream):
            sample = await materialize_view_module._sample_key(
                "SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day",
                ateam,
                structlog.get_logger(__name__),
                "day",
            )

        assert sample == RECENT_0

    async def test_a_key_the_filter_cannot_push_down_builds_in_one_query(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        asaved_query.query = {
            "kind": "HogQLQuery",
            "query": "WITH daily AS (SELECT toStartOfDay(timestamp) AS day, count() AS c FROM events GROUP BY day) "
            "SELECT day, c FROM daily",
        }
        await database_sync_to_async(asaved_query.save)(update_fields=["query"])
        await _configure(asaved_query)
        windows: list[Any] = []

        with _settings(bucket_name):
            await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource([(RECENT_0, 10), (RECENT_2, 30)], windows=windows),
                (RECENT_0, RECENT_2),
            )

        assert windows == [None]

    async def test_a_run_that_fits_one_window_issues_one_unbounded_query(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        recent = datetime.now(UTC) - timedelta(hours=6)
        windows: list[Any] = []

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([recent], [10]))
            await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource([(recent, 10)], windows=windows),
                (recent, recent),
            )

        assert len(windows) == 1
        assert windows[0].until is None

    @pytest.mark.parametrize("sink", ["cdp", "person_property"])
    async def test_a_view_that_stages_rows_for_subscribers_builds_in_windows_and_stages_each_row_once(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, sink
    ):
        await _configure(asaved_query)
        windows: list[Any] = []
        rows = [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)]
        source = _WindowedSource(
            rows,
            windows=windows,
            fail=_fails_when_window_holds(
                RECENT_1, ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded"), wider_than=timedelta(days=1)
            ),
            partial_on_failure=True,
        )
        producer = _RecordingProducer()
        person_property_chunks: list[Any] = []

        async def stage_person_property_chunk(chunk: int, table: pa.Table) -> None:
            person_property_chunks.append((chunk, table.to_batches()[0]))

        sink_patches: Any = (
            _patch_producer(producer)
            if sink == "cdp"
            else unittest.mock.patch.multiple(
                f"{MATERIALIZE_VIEW}.PersonPropertyRowSink",
                should_run=unittest.mock.AsyncMock(return_value=True),
                clear=unittest.mock.AsyncMock(),
                stage_chunk=unittest.mock.AsyncMock(side_effect=stage_person_property_chunk),
            )
        )

        with (
            _settings(bucket_name),
            _short_window_deadline(),
            sink_patches,
            unittest.mock.patch(f"{MATERIALIZE_VIEW}.SINK_STAGING_BATCH_ROWS", 1),
        ):
            result = await _run_windowed(activity_environment, ateam, anode, ajob, adag, source, (RECENT_0, RECENT_2))

        assert len(windows) > 1
        assert _rows(result.table_uri) == rows
        if sink == "cdp":
            assert len(producer.staged) == len(rows)
            assert producer.staged_rows() == rows
            assert result.should_trigger_cdp_producer is True
        else:
            producer.staged = person_property_chunks
            assert producer.staged_rows() == rows
            assert result.person_property_complete_table_read is True

    @pytest.mark.parametrize("resumed_by", ["retry", "new_job"])
    async def test_a_view_that_stages_rows_for_subscribers_resumes_and_delivers_each_row_once(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, resumed_by
    ):
        await _configure(asaved_query)
        rows = [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)]
        resuming_job = ajob
        if resumed_by == "new_job":
            resuming_job = await database_sync_to_async(DataModelingJob.objects.create)(
                team=ateam, saved_query=asaved_query, status=DataModelingJob.Status.RUNNING, workflow_id="next-run"
            )

        with _settings(bucket_name):
            with (
                _patch_producer(_RecordingProducer()),
                pytest.raises(RuntimeError, match="worker restarted"),
            ):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(
                        rows,
                        windows=[],
                        fail=_fails_when_window_holds(RECENT_2, RuntimeError("worker restarted")),
                        partial_on_failure=True,
                    ),
                    (RECENT_0, RECENT_2),
                )
            interrupted = await _state(asaved_query)

            producer = _RecordingProducer()
            with _patch_producer(producer):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    resuming_job,
                    adag,
                    _WindowedSource(rows, windows=[]),
                    (RECENT_0, RECENT_2),
                )

        assert interrupted.first_build_in_progress is True
        assert producer.staged_rows() == rows

    async def test_a_view_that_stages_rows_for_subscribers_is_retried_after_a_crash_while_staging(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        rows = [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)]

        with _settings(bucket_name):
            with _patch_producer(_RecordingProducer(cancel_on_chunk=0)), pytest.raises(asyncio.CancelledError):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=[]),
                    (RECENT_0, RECENT_2),
                )
            crashed = await _state(asaved_query)

            producer = _RecordingProducer()
            with _patch_producer(producer):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=[]),
                    (RECENT_0, RECENT_2),
                )

        assert crashed.first_build_in_progress is True
        assert producer.staged_rows() == rows
        assert (await _state(asaved_query)).first_build_in_progress is False

    async def test_a_view_that_stages_rows_for_subscribers_catches_up_in_windows(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        windows: list[Any] = []
        rows = [(RECENT_0, 10), (RECENT_1, 20), (RECENT_2, 30)]
        oversized = _fails_when_window_holds(
            RECENT_1, ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded"), wider_than=timedelta(days=1)
        )

        with _settings(bucket_name), _short_window_deadline():
            await _run(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _batch([RECENT_0 - timedelta(days=1), RECENT_0], [5, 10]),
            )
            producer = _RecordingProducer()
            with _patch_producer(producer):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=windows, fail=oversized),
                    (RECENT_0, RECENT_2),
                )

        assert len(windows) > 1
        assert producer.staged_rows() == rows
        assert (await _state(asaved_query)).sink_pending_since is None

    @pytest.mark.parametrize("crashed_while", ["reading a window", "staging"])
    async def test_an_interrupted_catch_up_stages_the_rows_of_its_earlier_windows_on_the_next_run(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag, crashed_while
    ):
        await _configure(asaved_query)
        rows = [(RECENT_0, 10), (RECENT_1, 20), (TODAY, 30)]
        oversized = _fails_when_window_holds(
            RECENT_1, ClickHouseQueryTimeoutError("Code: 159. Timeout exceeded"), wider_than=timedelta(days=1)
        )
        if crashed_while == "reading a window":
            crash = _fails_when_window_holds(TODAY, RuntimeError("worker restarted"))
            interrupted_producer = _RecordingProducer()
            expected_error: type[BaseException] = RuntimeError
        else:
            crash = _fails_when_window_holds(TODAY, RuntimeError("worker restarted"), times=0)
            interrupted_producer = _RecordingProducer(cancel_on_chunk=0)
            expected_error = asyncio.CancelledError

        with _settings(bucket_name), _short_window_deadline():
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([RECENT_0], [10]))
            with _patch_producer(interrupted_producer), pytest.raises(expected_error):
                await _run_windowed(
                    activity_environment,
                    ateam,
                    anode,
                    ajob,
                    adag,
                    _WindowedSource(rows, windows=[], fail=lambda window: oversized(window) or crash(window)),
                    (RECENT_0, TODAY),
                )
            interrupted = await _state(asaved_query)

            producer = _RecordingProducer()
            with _patch_producer(producer):
                await _run_windowed(
                    activity_environment, ateam, anode, ajob, adag, _WindowedSource(rows, windows=[]), (RECENT_0, TODAY)
                )

        assert interrupted.sink_pending_since == RECENT_0
        assert interrupted.watermark != RECENT_0.isoformat()
        assert producer.staged_rows() == rows
        assert (await _state(asaved_query)).sink_pending_since is None

    async def test_data_that_starts_after_1970_builds_in_windows_from_the_epoch(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        # The doubling search steps past the epoch before it finds a bound with no row below it.
        rows = [(datetime(1975, 1, 1, tzinfo=UTC), 1), (RECENT_0, 10), (RECENT_2, 30)]
        windows: list[Any] = []

        with _settings(bucket_name):
            result = await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource(rows, windows=windows),
                (rows[0][0], RECENT_2),
            )

        assert windows[0] is not None
        assert windows[0].since == datetime(1970, 1, 1, tzinfo=UTC)
        assert _rows(result.table_uri) == rows

    async def test_a_run_that_fits_one_window_forgets_a_span_an_earlier_run_halved_to(
        self, activity_environment, ateam, anode, asaved_query, ajob, bucket_name, adag
    ):
        await _configure(asaved_query)
        recent = datetime.now(UTC) - timedelta(hours=6)

        with _settings(bucket_name):
            await _run(activity_environment, ateam, anode, ajob, adag, _batch([recent], [10]))
            await database_sync_to_async(save_window_span)(asaved_query, 3600)
            await _run_windowed(
                activity_environment,
                ateam,
                anode,
                ajob,
                adag,
                _WindowedSource([(recent, 10)], windows=[]),
                (recent, recent),
            )

        assert (await _state(asaved_query)).window_span is None
