import uuid
import decimal
from datetime import UTC, datetime
from typing import Literal, Optional

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import OperationalError

import pyarrow as pa
import deltalake
from parameterized import parameterized

from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
    HISTORY_NAMING,
    HISTORY_PARTITION_COLUMN,
)
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
    IncrementalFieldMissingFromDataError,
    PostLoadResult,
    _seed_cdc_companion_from_snapshot,
    get_incremental_field_value,
    notify_revenue_analytics_that_sync_has_completed,
    parse_member_path,
    run_post_load_operations,
    update_job_row_count,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import normalize_column_name
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.maintenance import DeltaMaintenance
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.test.helpers import (
    make_local_table_ref,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.post_load_phases import (
    SUMMARY_EVENT,
    record_post_load_phases,
)
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import QueryFolderPointerHistory
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
    CHARGE_RESOURCE_NAME as STRIPE_CHARGE_RESOURCE_NAME,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

_LOAD_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load"
_DB_RETRY_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.db_retry"
_PIPELINE_SYNC_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync"
_REPARTITION_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.repartition_controller"
_HISTORY_TABLE_MODULE = "products.warehouse_sources.backend.temporal.data_imports.cdc.history_table"
_DELTA_TABLE_MODULE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table"


def _make_schema(
    *,
    is_cdc: bool,
    sync_type_config: dict | None = None,
    partition_count: int | None = 7,
    cdc_table_mode: str = "consolidated",
    initial_sync_complete: bool = True,
) -> MagicMock:
    config = sync_type_config if sync_type_config is not None else {}
    schema = MagicMock()
    schema.id = uuid.uuid4()
    schema.team_id = 1
    schema.is_cdc = is_cdc
    schema.sync_type = ExternalDataSchema.SyncType.CDC if is_cdc else ExternalDataSchema.SyncType.INCREMENTAL
    schema.sync_type_config = config
    schema.last_vacuum_version = config.get("last_vacuum_version")
    schema.last_vacuum_version_cdc = config.get("last_vacuum_version_cdc")
    schema.partition_count = partition_count
    schema.cdc_table_mode = cdc_table_mode
    schema.initial_sync_complete = initial_sync_complete
    return schema


def _make_helper(
    *,
    file_uris: list[str] | None = None,
    live_row_count: int | None = None,
    live_size_mib: float | None = None,
    file_sizes: dict[str, int] | None = None,
) -> MagicMock:
    delta_table = MagicMock()
    delta_table._table.get_add_file_sizes.return_value = file_sizes or {}
    return MagicMock(
        get_delta_table=AsyncMock(return_value=delta_table),
        get_file_uris=AsyncMock(return_value=file_uris or []),
        get_live_row_count=AsyncMock(return_value=live_row_count),
        get_live_size_mib=AsyncMock(return_value=live_size_mib),
    )


async def _run_post_load(
    schema: MagicMock,
    helper: MagicMock,
    *,
    cdc_write_mode: str | None = None,
    resource: Optional[MagicMock] = None,
    stored_sync_type_config: dict | None = None,
    validate: AsyncMock | None = None,
    register_companion: AsyncMock | None = None,
    row_count: int = 10,
    results: list[PostLoadResult] | None = None,
) -> tuple[AsyncMock, AsyncMock]:
    job = MagicMock()
    job.id = uuid.uuid4()
    job.team_id = schema.team_id
    logger = MagicMock(adebug=AsyncMock(), ainfo=AsyncMock())

    prepare_s3 = AsyncMock(return_value="orders__query_1")
    run_scheduled = AsyncMock()
    with (
        patch(f"{_LOAD_MODULE}.prepare_s3_files_for_querying", prepare_s3),
        patch(f"{_LOAD_MODULE}.own_linked_table", lambda schema, _pipeline: schema.table),
        patch(f"{_LOAD_MODULE}._stored_sync_type_config", MagicMock(return_value=stored_sync_type_config)),
        patch(f"{_LOAD_MODULE}.notify_revenue_analytics_that_sync_has_completed", AsyncMock()),
        patch(f"{_LOAD_MODULE}.sync_revenue_analytics_views", MagicMock()),
        patch(f"{_LOAD_MODULE}.DataWarehouseTable", MagicMock()),
        patch(f"{_LOAD_MODULE}.set_initial_sync_complete", AsyncMock()),
        patch.object(DeltaMaintenance, "run_scheduled", run_scheduled),
        patch(f"{_PIPELINE_SYNC_MODULE}.update_last_synced_at", AsyncMock()),
        patch(f"{_PIPELINE_SYNC_MODULE}.validate_schema_and_update_table", validate or AsyncMock()),
        patch(f"{_PIPELINE_SYNC_MODULE}.register_cdc_companion_table", register_companion or AsyncMock()),
        patch(f"{_REPARTITION_MODULE}.maybe_flag_for_repartition", AsyncMock()),
    ):
        result = await run_post_load_operations(
            job=job,
            schema=schema,
            source=MagicMock(),
            delta_table_ref=helper,
            row_count=row_count,
            table_schema_dict={},
            resource_name="orders",
            logger=logger,
            resource=resource,
            cdc_write_mode=cdc_write_mode,
        )
    if results is not None:
        results.append(result)
    return run_scheduled, prepare_s3


class TestRunPostLoadDeltaMaintenance:
    """Post-load routes every schema kind through threshold maintenance; the threshold/watermark
    mechanics themselves are covered in core/delta/test/test_maintenance.py."""

    @parameterized.expand([("cdc", True, "incremental", False), ("non_cdc", False, None, True)])
    @pytest.mark.asyncio
    async def test_uses_threshold_maintenance_not_unconditional_compact(
        self, _name: str, is_cdc: bool, cdc_write_mode: str | None, compact_small_files: bool
    ) -> None:
        # CDC finals land every tick, and a non-CDC final batch usually leaves nothing to compact,
        # so an unconditional compact+vacuum here paid a full file listing and rewrite plan per sync.
        # A non-CDC table still needs its small merge files compacted: without that they pile up in
        # the newest partition, reads slow down, and the inflated partition trips a false repartition.
        schema = _make_schema(is_cdc=is_cdc, sync_type_config={"last_vacuum_version": 41})

        run_scheduled, _ = await _run_post_load(schema, _make_helper(), cdc_write_mode=cdc_write_mode)

        run_scheduled.assert_awaited_once_with(schema, is_cdc_companion=False, compact_small_files=compact_small_files)

    @pytest.mark.asyncio
    async def test_cdc_companion_write_runs_companion_maintenance(self):
        # The snapshot and _cdc companion are different delta tables, so a companion (scd2_append)
        # write must run maintenance in companion mode — run_scheduled then uses the companion's own
        # watermark key and layout instead of the snapshot's (see test_maintenance.TestRunScheduled).
        schema = _make_schema(is_cdc=True, sync_type_config={"last_vacuum_version": 41, "last_vacuum_version_cdc": 7})

        run_scheduled, _ = await _run_post_load(schema, _make_helper(), cdc_write_mode="scd2_append")

        run_scheduled.assert_awaited_once_with(schema, is_cdc_companion=True, compact_small_files=False)

    @parameterized.expand([("non_cdc", False), ("cdc", True)])
    @pytest.mark.asyncio
    async def test_prepares_s3_files_with_post_maintenance_file_list(self, _name: str, is_cdc: bool) -> None:
        # Compaction/vacuum maintenance above can rewrite or delete files referenced by the
        # pre-maintenance file_uris snapshot the caller passed in. Regression: prepare_s3_files_for_querying
        # was called with that stale snapshot, raising FileNotFoundError on files maintenance just removed.
        schema = _make_schema(is_cdc=is_cdc)
        post_maintenance_uris = ["s3://bucket/orders/compacted.parquet"]
        helper = _make_helper(file_uris=post_maintenance_uris, file_sizes={"compacted.parquet": 123})

        _, prepare_s3 = await _run_post_load(schema, helper, cdc_write_mode="incremental" if is_cdc else None)

        prepare_s3.assert_awaited_once()
        assert prepare_s3.await_args is not None
        assert prepare_s3.await_args.args[2] == post_maintenance_uris
        assert prepare_s3.await_args.kwargs["file_sizes"] == {"compacted.parquet": 123}

    @pytest.mark.asyncio
    async def test_a_refreshed_file_listing_also_refreshes_the_file_sizes(self) -> None:
        # A retry after a vanished source file copies the files a compaction just wrote. Their sizes
        # must reach the copy step with them, or the old snapshot's sizes select the copy path.
        helper = _make_helper(file_uris=["s3://bucket/orders/p0.parquet"], file_sizes={"p0.parquet": 1})

        _, prepare_s3 = await _run_post_load(_make_schema(is_cdc=False), helper)

        assert prepare_s3.await_args is not None
        helper.get_file_uris.return_value = ["s3://bucket/orders/compacted.parquet"]
        helper.get_delta_table.return_value._table.get_add_file_sizes.return_value = {"compacted.parquet": 2}
        refreshed = await prepare_s3.await_args.kwargs["refresh_file_uris"]()

        assert refreshed == ["s3://bucket/orders/compacted.parquet"]
        assert prepare_s3.await_args.kwargs["file_sizes"] == {"compacted.parquet": 2}


class TestRegisterTableRowCount:
    @parameterized.expand([("log_count", 40_000_000), ("log_without_statistics", None)])
    @pytest.mark.asyncio
    async def test_passes_the_delta_log_count_to_the_registration(self, _name: str, live_row_count: int | None) -> None:
        # Without the log count, registration counts every published file through chdb or the
        # ClickHouse cluster on each sync of an incremental table, and a full refresh that ran over
        # several attempts stores the rows of its last attempt as the table size.
        validate = AsyncMock()

        await _run_post_load(_make_schema(is_cdc=False), _make_helper(live_row_count=live_row_count), validate=validate)

        validate.assert_awaited_once()
        assert validate.await_args is not None
        assert validate.await_args.kwargs["live_row_count"] == live_row_count


class TestPostLoadTableSize:
    @parameterized.expand(
        [
            ("size_from_the_log", False, None, 12.5, True),
            ("empty_table", False, None, 0.0, True),
            # The post-import workflow must still measure a table whose log gave no size.
            ("no_size_from_the_log", False, None, None, False),
            ("cdc_main_table", True, "incremental_merge", 12.5, True),
        ]
    )
    @pytest.mark.asyncio
    async def test_registers_the_log_size_and_reports_whether_it_was_written(
        self, _name: str, is_cdc: bool, cdc_write_mode: str | None, live_size_mib: float | None, expect_written: bool
    ) -> None:
        schema = _make_schema(is_cdc=is_cdc)
        validate = AsyncMock()
        results: list[PostLoadResult] = []

        await _run_post_load(
            schema,
            _make_helper(live_size_mib=live_size_mib),
            cdc_write_mode=cdc_write_mode,
            validate=validate,
            results=results,
        )

        assert validate.await_args is not None
        assert validate.await_args.kwargs["live_size_mib"] == live_size_mib
        assert results == [PostLoadResult(queryable_folder="orders__query_1", table_size_written=expect_written)]

    @pytest.mark.asyncio
    async def test_a_companion_write_sizes_the_companion_and_not_the_main_table(self) -> None:
        # The companion is a different Delta table. Its size on the main table would replace the
        # size of the snapshot data.
        schema = _make_schema(is_cdc=True, cdc_table_mode="both")
        validate = AsyncMock()
        register_companion = AsyncMock()

        await _run_post_load(
            schema,
            _make_helper(live_size_mib=3.0),
            cdc_write_mode="scd2_append",
            validate=validate,
            register_companion=register_companion,
        )

        validate.assert_not_awaited()
        assert register_companion.await_args is not None
        assert register_companion.await_args.kwargs["live_size_mib"] == 3.0


_STEP_PHASES = [
    "notify_revenue_analytics",
    "sync_revenue_analytics_views",
    "sync_engineering_analytics_views",
    "maybe_flag_repartition",
]


class TestPostLoadPhaseSummary:
    @parameterized.expand(
        [
            (
                "non_cdc",
                False,
                None,
                ["delta_maintenance", "publish", "list_live_files", "sync_bookkeeping", "register_table"],
            ),
            (
                "cdc",
                True,
                "incremental",
                [
                    "delta_maintenance",
                    "publish",
                    "list_live_files",
                    "sync_bookkeeping",
                    "register_table",
                    "cdc_post_load",
                ],
            ),
            (
                "cdc_companion",
                True,
                "scd2_append",
                ["delta_maintenance", "publish", "list_live_files", "sync_bookkeeping", "cdc_post_load"],
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_one_summary_line_names_every_post_load_phase(
        self, _name: str, is_cdc: bool, cdc_write_mode: str | None, core_phases: list[str]
    ) -> None:
        logger = MagicMock()
        schema = _make_schema(is_cdc=is_cdc)

        with record_post_load_phases(logger, None, team_id=schema.team_id):
            await _run_post_load(schema, _make_helper(file_uris=["a", "b"]), cdc_write_mode=cdc_write_mode)

        logger.info.assert_called_once()
        assert logger.info.call_args.args == (SUMMARY_EVENT,)
        summary = logger.info.call_args.kwargs
        assert summary["phase_names"] == [*core_phases, *_STEP_PHASES]
        phases = {phase["name"]: phase for phase in summary["phases"]}
        assert phases["list_live_files"]["parent"] == "publish"
        assert phases["list_live_files"]["live_files"] == 2


class TestPublishQueryableFilesDoubleBuffer:
    _STATE = {
        "query_folder_state": {
            "orders__query": {
                "active": "orders__query_a",
                "active_since": "2026-08-19T10:00:00+00:00",
                "active_job_id": "job-1",
                "history_since": "2026-08-19T09:00:00+00:00",
                "inactive_since": {"orders__query_c": "2026-08-19T10:00:00+00:00"},
            }
        }
    }
    _HISTORY = QueryFolderPointerHistory(
        active="orders__query_a",
        active_since=datetime(2026, 8, 19, 10, tzinfo=UTC),
        active_job_id="job-1",
        history_since=datetime(2026, 8, 19, 9, tzinfo=UTC),
        inactive_since={"orders__query_c": datetime(2026, 8, 19, 10, tzinfo=UTC)},
    )

    @parameterized.expand(
        [
            ("with_record", _STATE, _HISTORY),
            ("no_record", None, None),
        ]
    )
    @pytest.mark.asyncio
    async def test_passes_double_buffering_and_the_pointer_history_to_the_publish_step(
        self,
        _name: str,
        stored_config: dict | None,
        expected_history: QueryFolderPointerHistory | None,
    ) -> None:
        schema = _make_schema(is_cdc=False)
        schema.table.queryable_folder = "orders__query_a"

        _, prepare_s3 = await _run_post_load(schema, _make_helper(), stored_sync_type_config=stored_config)

        prepare_s3.assert_awaited_once()
        assert prepare_s3.await_args is not None
        assert prepare_s3.await_args.kwargs["existing_queryable_folder"] == "orders__query_a"
        assert prepare_s3.await_args.kwargs["double_buffer"] is True
        assert prepare_s3.await_args.kwargs["pointer_history"] == expected_history


class TestCdcCompanionSeeding:
    @parameterized.expand(
        [
            # The seed exists for exactly this: the companion starts as the snapshot's rows.
            ("initial_snapshot_seeds", "both", False, None, True),
            # The incident this guards: seeding resets the companion table, so re-running it on a
            # streaming schema throws away every SCD2 version the stream has accumulated. A
            # redelivered final batch reaches post-load with no write mode (the loader's
            # already-processed path), which used to be indistinguishable from an initial load.
            ("streaming_tick_without_write_mode_does_not_reseed", "both", True, None, False),
            ("cdc_only_streaming_tick_does_not_reseed", "cdc_only", True, None, False),
            # A consolidated schema has no companion table to seed.
            ("consolidated_never_seeds", "consolidated", False, None, False),
            # A companion write is the stream appending to the companion, never a reason to reset it.
            ("companion_write_never_seeds", "both", False, "scd2_append", False),
        ]
    )
    @pytest.mark.asyncio
    async def test_seeds_only_on_the_initial_snapshot(
        self,
        _name: str,
        cdc_table_mode: str,
        initial_sync_complete: bool,
        cdc_write_mode: str | None,
        expect_seed: bool,
    ) -> None:
        schema = _make_schema(
            is_cdc=True,
            cdc_table_mode=cdc_table_mode,
            initial_sync_complete=initial_sync_complete,
        )

        with patch(f"{_LOAD_MODULE}._seed_cdc_companion_from_snapshot", AsyncMock()) as seed:
            await _run_post_load(schema, _make_helper(), cdc_write_mode=cdc_write_mode)

        assert seed.await_count == (1 if expect_seed else 0)


class TestZeroRowRunFinalizesBookkeeping:
    @pytest.mark.asyncio
    async def test_no_delta_table_still_sets_initial_sync_complete(self) -> None:
        # A clean run that wrote zero rows creates no delta table. Post-load used to bail before the
        # bookkeeping, so initial_sync_complete never advanced and the schema stayed "completed but
        # not initial-synced" forever. It must be finalized even with no table to register.
        schema = _make_schema(is_cdc=False, initial_sync_complete=False)
        job = MagicMock()
        job.id = uuid.uuid4()
        job.team_id = schema.team_id
        logger = MagicMock(debug=MagicMock(), adebug=AsyncMock())
        helper = MagicMock(get_delta_table=AsyncMock(return_value=None))

        set_complete = AsyncMock()
        with (
            patch(f"{_LOAD_MODULE}.set_initial_sync_complete", set_complete),
            patch(f"{_PIPELINE_SYNC_MODULE}.update_last_synced_at", AsyncMock()) as synced,
        ):
            result = await run_post_load_operations(
                job=job,
                schema=schema,
                source=MagicMock(),
                delta_table_ref=helper,
                row_count=0,
                table_schema_dict={},
                resource_name="subscription_reports",
                logger=logger,
            )

        assert result == PostLoadResult(queryable_folder=None, table_size_written=False)
        set_complete.assert_awaited_once()
        synced.assert_awaited_once()


class TestGetIncrementalFieldValue:
    def _schema(self, incremental_field: str, sync_type: str = ExternalDataSchema.SyncType.INCREMENTAL) -> MagicMock:
        schema = MagicMock()
        schema.sync_type = sync_type
        schema.sync_type_config = {"incremental_field": incremental_field, "incremental_field_type": "integer"}
        schema.incremental_field_type = "integer"
        schema.should_use_incremental_field = sync_type in (
            ExternalDataSchema.SyncType.INCREMENTAL,
            ExternalDataSchema.SyncType.APPEND,
            ExternalDataSchema.SyncType.WEBHOOK,
        )
        return schema

    def test_returns_max_of_configured_column(self):
        table = pa.table({"id": ["a", "b"], "created": [10, 20]})
        assert get_incremental_field_value(self._schema("created"), table) == 20

    @parameterized.expand(
        [
            ("max_string", pa.string(), "integer", "max", ["9.5", "100", None, "76"], decimal.Decimal("100")),
            ("min_string", pa.string(), "integer", "min", ["9.5", "100", None, "76"], decimal.Decimal("9.5")),
            ("max_large_string", pa.large_string(), "numeric", "max", ["9.5", "100", None], decimal.Decimal("100")),
            ("min_large_string", pa.large_string(), "numeric", "min", ["9.5", "100", None], decimal.Decimal("9.5")),
            (
                "max_oversized",
                pa.string(),
                "integer",
                "max",
                ["9" * 77, "1" + "0" * 77],
                decimal.Decimal("1" + "0" * 77),
            ),
            (
                "min_oversized",
                pa.large_string(),
                "numeric",
                "min",
                ["9" * 77, "1" + "0" * 77],
                decimal.Decimal("9" * 77),
            ),
            ("max_placeholder", pa.string(), "integer", "max", ["None", "100", None], decimal.Decimal("100")),
            ("min_placeholder", pa.large_string(), "numeric", "min", ["None", "100", None], decimal.Decimal("100")),
            ("all_null", pa.string(), "integer", "max", [None, "None"], None),
            ("empty", pa.large_string(), "numeric", "min", [], None),
        ]
    )
    def test_numeric_cursor_stored_as_text_aggregates_numerically(
        self,
        _name: str,
        column_type: pa.DataType,
        field_type: str,
        aggregate: Literal["max", "min"],
        values: list[Optional[str]],
        expected: Optional[decimal.Decimal],
    ):
        values = [val + "0" * 38 if val is not None and "." in val else val for val in values]
        table = pa.table({"created": pa.array(values, type=column_type)})
        schema = self._schema("created")
        schema.incremental_field_type = field_type

        value = get_incremental_field_value(schema, table, aggregate=aggregate)

        assert value == expected
        cursor_schema = ExternalDataSchema(sync_type_config={"incremental_field_type": field_type})
        if expected is None or expected == expected.to_integral_value():
            assert cursor_schema.serialize_incremental_value(value) == (int(expected) if expected is not None else None)

    @parameterized.expand(
        [
            ("integer", "max", "1e640", 640),
            ("numeric", "min", "-1e640", 640),
            ("numeric", "max", "1e10000", 0),
        ]
    )
    def test_numeric_text_cursor_rejects_values_beyond_integer_text_limit(
        self, field_type: str, aggregate: Literal["max", "min"], value: str, digit_limit: int
    ):
        schema = self._schema("created")
        schema.incremental_field_type = field_type
        table = pa.table({"created": [value]})

        with (
            patch("sys.get_int_max_str_digits", return_value=digit_limit),
            pytest.raises(ValueError, match="supported integer digit limit"),
        ):
            get_incremental_field_value(schema, table, aggregate=aggregate)

    def test_resolves_rooted_single_segment_path(self):
        # "$.updated_at" parses to a single segment, so the flat-column fallback must normalize that
        # parsed segment; normalizing the raw string misses the real "updated_at" column and raises.
        table = pa.table({"updated_at": [10, 20]})

        assert get_incremental_field_value(self._schema("$.updated_at"), table) == 20

    def test_missing_column_raises_actionable_error_matched_by_non_retryable_map(self):
        # A label like "created_at" persisted instead of the real field must fail with guidance
        # (not a raw pyarrow KeyError), and the message must keep matching the Any_Source_Errors
        # substring so the schema is paused instead of retrying the same failure forever.
        table = pa.table({"id": ["a"], "created": [10]})

        with pytest.raises(IncrementalFieldMissingFromDataError) as exc_info:
            get_incremental_field_value(self._schema("created_at"), table)

        message = str(exc_info.value)
        assert '"created_at"' in message
        assert "created" in message  # available columns are listed for self-service fixing
        matching_keys = [key for key in Any_Source_Errors if key in message]
        assert matching_keys, "exception message must stay matched by an Any_Source_Errors entry"

    @parameterized.expand(
        [
            ("xmin", ExternalDataSchema.SyncType.XMIN),
            ("cdc", ExternalDataSchema.SyncType.CDC),
        ]
    )
    def test_stale_incremental_field_ignored_for_self_tracking_sync_types(self, _name: str, sync_type: str):
        # xmin/cdc track their cursor outside sync_type_config (xmin_ceiling, cdc_last_log_position).
        # A schema switched from incremental to xmin/cdc keeps the old incremental_field key around,
        # which used to raise IncrementalFieldMissingFromDataError even though this sync type never
        # reads that column.
        table = pa.table({"id": ["a"], "created": [10]})
        schema = self._schema("updated_at", sync_type=sync_type)

        assert get_incremental_field_value(schema, table) is None

    _NESTED_TABLE = pa.table({"meta": ['{"updated_at": 10}', '{"updated_at": 20}']})

    @parameterized.expand(
        [
            ("dotted_max", "meta.updated_at", "max", 20),
            ("dotted_min", "meta.updated_at", "min", 10),
            ("jsonpath_root_max", "$.meta.updated_at", "max", 20),
            ("jsonpath_root_min", "$.meta.updated_at", "min", 10),
        ]
    )
    def test_resolves_nested_member(self, _name: str, incremental_field: str, aggregate: str, expected: int):
        assert (
            get_incremental_field_value(self._schema(incremental_field), self._NESTED_TABLE, aggregate=aggregate)
            == expected
        )

    def test_resolves_deeply_nested_member(self):
        table = pa.table({"meta": ['{"dates": {"updated_at": 10}}', '{"dates": {"updated_at": 30}}']})

        assert get_incremental_field_value(self._schema("meta.dates.updated_at"), table) == 30

    def test_missing_nested_member_raises_actionable_error_matched_by_non_retryable_map(self):
        # The member is absent from every record's JSON, so this must fail with guidance rather
        # than silently returning None and freezing the cursor.
        table = pa.table({"id": ["a"], "meta": ['{"created_at": 10}']})

        with pytest.raises(IncrementalFieldMissingFromDataError) as exc_info:
            get_incremental_field_value(self._schema("meta.updated_at"), table)

        message = str(exc_info.value)
        assert "meta.updated_at" in message
        matching_keys = [key for key in Any_Source_Errors if key in message]
        assert matching_keys, "exception message must stay matched by an Any_Source_Errors entry"

    def test_nested_member_wins_over_flattened_column_of_the_same_name(self):
        # "meta.updated_at" normalizes to "meta_updated_at", and a flattened source can legitimately
        # have both. The dotted path names the nested member, so the nested value must win.
        table = pa.table({"meta": ['{"updated_at": 10}', '{"updated_at": 20}'], "meta_updated_at": [999, 999]})

        assert get_incremental_field_value(self._schema("meta.updated_at"), table) == 20

    def test_rejected_path_name_still_resolves_the_flat_column(self):
        # The parser rejects "cursor[utc]", but its normalized name can still identify a real flat
        # column, so resolution must retain the flat-column fallback for rejected paths.
        flat_name = normalize_column_name("cursor[utc]")
        table = pa.table({"id": ["a", "b"], flat_name: [10, 20]})

        assert get_incremental_field_value(self._schema("cursor[utc]"), table) == 20

    def test_nested_member_skips_null_parents_and_null_values(self):
        # A null parent, an explicit JSON null, and a record without the member all contribute
        # nothing; the aggregate still sees the one real value.
        table = pa.table({"meta": [None, '{"updated_at": 20}', '{"updated_at": null}', "{}"]})

        assert get_incremental_field_value(self._schema("meta.updated_at"), table) == 20

    def test_null_parent_does_not_mask_a_missing_nested_member(self):
        # A null parent is not an observation of the member: if no record actually carries it, the
        # configured path is wrong and the sync must fail loudly rather than freeze the watermark.
        table = pa.table({"meta": [None, '{"created_at": 10}']})

        with pytest.raises(IncrementalFieldMissingFromDataError):
            get_incremental_field_value(self._schema("meta.updated_at"), table)

    @parameterized.expand(
        [
            ("all_null_parents", pa.array([None, None], type=pa.string())),
            ("empty_column", pa.array([], type=pa.string())),
        ]
    )
    def test_nested_member_with_no_values_returns_none(self, _name: str, column: pa.Array):
        # Nothing to aggregate is a legitimate empty batch, not a missing field.
        table = pa.table({"meta": column})

        assert get_incremental_field_value(self._schema("meta.updated_at"), table) is None

    @parameterized.expand(
        [
            ("non_object_parent", pa.table({"meta": ["5", "7"]})),
            ("invalid_json", pa.table({"meta": ["not json at all"]})),
        ]
    )
    def test_unusable_nested_values_raise_missing_field_error(self, _name: str, table: pa.Table):
        # A cursor must be a scalar member of an object; a non-object parent or unparseable JSON can
        # never produce one, so fail loudly with guidance instead of freezing the watermark.
        with pytest.raises(IncrementalFieldMissingFromDataError):
            get_incremental_field_value(self._schema("meta.updated_at"), table)

    def test_all_null_nested_root_falls_back_to_the_flat_column(self):
        # An all-null root is not proof the field is absent: the normalized flat column can still
        # carry it.
        table = pa.table({"meta": pa.array([None, None], type=pa.string()), "meta_updated_at": [10, 20]})

        assert get_incremental_field_value(self._schema("meta.updated_at"), table) == 20

    def test_rooted_multi_segment_path_falls_back_to_the_flat_column(self):
        # The "$." prefix is stripped by the parser, so the flat lookup must normalize the parsed
        # path rather than the raw configured string.
        table = pa.table({"meta_updated_at": [10, 20]})

        assert get_incremental_field_value(self._schema("$.meta.updated_at"), table) == 20


class TestUpdateJobRowCount:
    @pytest.mark.asyncio
    async def test_retries_transient_query_wait_timeout_then_succeeds(self):
        # A saturated pgbouncer pool rejects the row-count UPDATE with `query_wait_timeout`; the
        # query never reached Postgres, so retrying it is safe and avoids failing the whole
        # import activity (and redoing the batch pull) over a momentary blip.
        update = MagicMock(side_effect=[OperationalError("query_wait_timeout"), None])
        queryset = MagicMock(update=update)
        logger = MagicMock(adebug=AsyncMock())

        with (
            patch(f"{_LOAD_MODULE}.ExternalDataJob.objects.filter", return_value=queryset),
            patch(f"{_DB_RETRY_MODULE}.close_old_connections") as close,
            patch(f"{_DB_RETRY_MODULE}.time.sleep") as sleep,
        ):
            await update_job_row_count("job-1", 5, logger)

        assert update.call_count == 2
        close.assert_called_once()
        sleep.assert_called_once_with(2)


class TestNotifyRevenueAnalyticsThatSyncHasCompleted:
    @pytest.mark.asyncio
    async def test_retries_transient_operational_error_then_notifies(self):
        # Opening a fresh pooled Postgres connection from the Temporal worker's thread pool can
        # hit a momentary DNS resolution blip; retrying it is safe and avoids silently skipping
        # the "revenue analytics ready" notification over a transient failure.
        attempts = MagicMock(side_effect=[OperationalError("Name or service not known"), True])

        class _RevenueAnalyticsConfig:
            @property
            def enabled(self):
                return attempts()

        source = MagicMock(
            source_type=ExternalDataSourceType.STRIPE, revenue_analytics_config=_RevenueAnalyticsConfig()
        )
        schema = MagicMock()
        schema.name = STRIPE_CHARGE_RESOURCE_NAME
        schema.team.revenue_analytics_config.notified_first_sync = False
        schema.team.all_users_with_access.return_value = []
        logger = MagicMock(aexception=AsyncMock())

        with (
            patch(f"{_DB_RETRY_MODULE}.close_old_connections") as close,
            patch(f"{_DB_RETRY_MODULE}.time.sleep") as sleep,
        ):
            await notify_revenue_analytics_that_sync_has_completed(schema, source, logger)

        assert attempts.call_count == 2
        close.assert_called_once()
        sleep.assert_called_once_with(2)
        assert schema.team.revenue_analytics_config.notified_first_sync is True
        schema.team.revenue_analytics_config.save.assert_called_once()
        logger.aexception.assert_not_called()


class TestSeedHistoryTableFromSnapshot:
    @pytest.mark.asyncio
    async def test_a_new_history_table_is_seeded_partitioned_with_every_row_current(self, tmp_path):
        # Seeded through the plain writer instead, every new history table would start unpartitioned.
        snapshot_path = str(tmp_path / "snapshot")
        deltalake.write_deltalake(snapshot_path, pa.table({"id": [1, 2], "name": ["a", "b"]}))
        history_path = str(tmp_path / "history")
        history_ref = make_local_table_ref(history_path)
        history_ref.reset_table = AsyncMock()  # type: ignore[method-assign]
        schema = MagicMock()
        schema.name = "orders"

        with (
            patch(f"{_HISTORY_TABLE_MODULE}.history_naming", return_value=HISTORY_NAMING),
            patch(f"{_DELTA_TABLE_MODULE}.DeltaTableRef", return_value=history_ref),
            patch(f"{_LOAD_MODULE}.run_post_load_operations", AsyncMock()),
        ):
            await _seed_cdc_companion_from_snapshot(
                schema=schema,
                job=MagicMock(),
                source=MagicMock(),
                snapshot_delta_table_ref=make_local_table_ref(snapshot_path),
                logger=MagicMock(),
            )

        table = deltalake.DeltaTable(history_path)
        assert table.metadata().partition_columns == [HISTORY_PARTITION_COLUMN]
        assert table.to_pyarrow_table().column(HISTORY_PARTITION_COLUMN).to_pylist() == ["current", "current"]


class TestParseMemberPath:
    @parameterized.expand(
        [
            ("plain_member", "updated_at", ["updated_at"]),
            ("dotted", "meta.updated_at", ["meta", "updated_at"]),
            ("deeply_dotted", "meta.dates.updated_at", ["meta", "dates", "updated_at"]),
            ("jsonpath_root", "$.meta.updated_at", ["meta", "updated_at"]),
            ("surrounding_whitespace_stripped", "  meta.updated_at  ", ["meta", "updated_at"]),
            # Real JSON keys are not Python identifiers; a hyphenated member must survive parsing.
            ("hyphenated_member", "meta.updated-at", ["meta", "updated-at"]),
        ]
    )
    def test_accepts_simple_member_paths(self, _name: str, path: str, expected: list[str]) -> None:
        assert parse_member_path(path) == expected

    @parameterized.expand(
        [
            ("empty", ""),
            ("bare_root", "$"),
            ("recursive_descent", "$..updated_at"),
            ("array_index", "$.meta[0].updated_at"),
            ("wildcard", "meta[*].updated_at"),
            ("filter", "meta[?(@.id > 1)].updated_at"),
            ("quoted_member", "meta.'updated_at'"),
            ("empty_segment", "meta..updated_at"),
            ("trailing_dot", "meta."),
            ("leading_dot", ".meta"),
            ("padded_segment", "meta. updated_at"),
            ("question_mark", "meta.updated_at?"),
        ]
    )
    def test_rejects_unsupported_syntax(self, _name: str, path: str) -> None:
        assert parse_member_path(path) is None
