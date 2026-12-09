import json
import asyncio
import inspect
import itertools
import threading
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.test import override_settings

import pyarrow as pa
import deltalake
from asgiref.sync import async_to_sync
from temporalio.testing import ActivityEnvironment

from posthog.temporal.common.shutdown import ShutdownMonitor, WorkerShuttingDownError

from products.warehouse_sources.backend.models import external_data_schema as schema_models
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager import CONSOLIDATED_WRITE_MODE
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract import (
    finalize_desc_sort_incremental_value,
    handle_reset_or_full_refresh,
    update_incremental_field_values,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.preemption import (
    PreemptionConfig,
    ShutdownStopwatch,
    SourcePreemptedError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.ride_out import (
    DurableProgress,
    RideOutConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.abandonable_iterate import (
    SourceAbandonedError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    observe_and_project_table as _real_observe_and_project_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.batcher import Batcher
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import PARTITION_KEY
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.masking import mask_value
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    append_partition_key_to_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.handoff_checkpoint import (
    IncrementalBatchRangeReader,
    IncrementalHandoffCheckpoint,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.lanes import (
    LanedPipelineV3,
    _LaneWriter,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ReplaceScopeRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline import (
    PipelineV3,
    StagedSchemeWithoutResetError,
    should_coalesce_tables,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer import (
    PostgresProducer,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import BatchWriteResult
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source import rest_api_resource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.tests.test_resume_checkpoints import (
    paged_config,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.safe_point import shutdown_signal
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import (
    OutputLane,
    ReplaceScope,
    SortMode,
    SourceInputs,
    SourceResponse,
)
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.import_data_sync import (
    ImportJobModels,
)
from products.warehouse_sources.backend.types import IncrementalFieldType

_PIPELINE = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline"
_PREEMPTION = "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.preemption"
_TABLE_REBUILD = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.table_rebuild"
_SAFE_POINT = "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.safe_point"
_LANES = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.lanes"
_CONSUMER = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.consumer"
_PRODUCER = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer"


def _make_logger() -> MagicMock:
    logger = MagicMock()
    logger.adebug = AsyncMock()
    logger.ainfo = AsyncMock()
    logger.awarning = AsyncMock()
    logger.aerror = AsyncMock()
    logger.aexception = AsyncMock()
    logger.exception = MagicMock()
    return logger


def _make_pipeline() -> PipelineV3:
    """Build a PipelineV3 with just enough wiring to exercise run()."""
    with patch.object(PipelineV3, "__init__", return_value=None):
        pipeline = PipelineV3.__new__(PipelineV3)

    pipeline._resource = MagicMock(name="test_table", primary_keys=["id"], lanes=None, replace_scope=None)
    pipeline._resource_name = "test_table"
    pipeline._job = MagicMock(team_id=1, workflow_run_id="run-abc", billable=False)
    pipeline._source = MagicMock(source_type="Postgres")
    pipeline._schema = MagicMock(
        id="schema-1",
        source_id="source-1",
        is_incremental=False,
        is_webhook=False,
        is_append=False,
        table=None,
        masked_columns=None,
    )
    pipeline._table = None
    pipeline._logger = _make_logger()
    pipeline._is_incremental = False
    pipeline._reset_pipeline = False
    pipeline._delta_table_ref = MagicMock(is_first_sync=True)
    pipeline._resumable_source_manager = None
    pipeline._source_cursor_manager = None
    pipeline._internal_schema = MagicMock()
    pipeline._sinks = MagicMock(
        clear=AsyncMock(),
        stage_chunk=AsyncMock(),
        cdp_producer=MagicMock(should_run=AsyncMock(return_value=False)),
    )
    pipeline._batcher = MagicMock()
    pipeline._load_id = 1
    pipeline._s3_batch_writer = MagicMock()
    pipeline._pg_producer = MagicMock(sync_type="full_refresh")
    pipeline._batch_results = []
    pipeline._accumulated_pa_schema = None
    pipeline._shutdown_monitor = MagicMock()
    pipeline._attempt = 1
    pipeline._uses_delta_write_column_selection = False
    pipeline._observed_columns = {}
    pipeline._continues_incremental_handoff = False
    pipeline._resumed_incremental_run_uuid = None
    pipeline._sent_resumed_run_finalization = False

    return pipeline


class TestAttemptScopedRunUuid:
    def test_run_uuid_includes_attempt_number(self) -> None:
        mock_job = MagicMock(
            team_id=1,
            workflow_run_id="wfrun-abc",
            billable=False,
            id="job-1",
        )
        mock_schema = MagicMock(
            id="schema-1",
            source_id="source-1",
            is_incremental=False,
            is_webhook=False,
            is_xmin=False,
            is_append=False,
            table=None,
            primary_key_columns=None,
            partition_count=None,
            partition_size=None,
            partitioning_keys=None,
            partition_format=None,
            partition_mode=None,
            incremental_field_earliest_value=None,
            incremental_field_type=None,
        )
        mock_source = MagicMock()
        mock_resource = MagicMock(
            name="test",
            primary_keys=["id"],
            partition_count=None,
            partition_size=None,
            partition_keys=None,
            partition_format=None,
            partition_mode=None,
            cdc_write_mode=None,
            lanes=None,
            replace_scope=None,
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.current_import_attempt",
                return_value=3,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.current_workflow_id",
                return_value="wf-1",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.current_workflow_run_id",
                return_value="wfrun-abc",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.S3BatchWriter",
            ) as mock_s3_writer_cls,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.PostgresProducer",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.DeltaTableRef"
            ),
        ):
            mock_s3_writer_cls.return_value = MagicMock(get_run_uuid=MagicMock(return_value="wfrun-abc-a3"))
            pipeline: PipelineV3 = PipelineV3(
                source_response=mock_resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=False,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=None,
                models=ImportJobModels(job=mock_job, schema=mock_schema, source=mock_source, table=None),
            )

        assert pipeline._attempt == 3
        mock_s3_writer_cls.assert_called_once()
        assert mock_s3_writer_cls.call_args[0][3] == "wfrun-abc-a3"

    @pytest.mark.asyncio
    async def test_skips_reset_table_on_retry(self) -> None:
        pipeline = _make_pipeline()
        pipeline._attempt = 2
        pipeline._reset_pipeline = True

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.reset_rows_synced_if_needed",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.validate_incremental_sync",
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.setup_row_tracking_with_billing_check",
                new_callable=AsyncMock,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.handle_reset_or_full_refresh",
                new_callable=AsyncMock,
            ) as mock_reset,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.activity",
            ) as mock_activity,
        ):
            mock_activity.in_activity.return_value = False
            pipeline._resource.items = MagicMock(return_value=iter([]))
            pipeline._batcher.should_yield.return_value = False  # type: ignore[attr-defined]

            await pipeline.run()

        mock_reset.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_mask_on_a_key_resolved_at_sync_time_fails_before_the_reset(self) -> None:
        pipeline = _make_pipeline()
        pipeline._reset_pipeline = True
        cast(MagicMock, pipeline._schema).configure_mock(
            masked_columns=["order_uuid"],
            incremental_field=None,
            partitioning_keys=None,
            partitioning_keys_override=None,
        )
        pipeline._resource = MagicMock(
            primary_keys=["order_uuid"], partition_keys=None, replace_scope=None, cdc_write_mode=None
        )

        with (
            patch(f"{_PIPELINE}.reset_rows_synced_if_needed", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.validate_incremental_sync"),
            patch(f"{_PIPELINE}.handle_reset_or_full_refresh", new_callable=AsyncMock) as mock_reset,
            patch(f"{_PIPELINE}.activity") as mock_activity,
        ):
            mock_activity.in_activity.return_value = False
            with pytest.raises(NonRetryableException, match="order_uuid"):
                await pipeline.run()

        mock_reset.assert_not_called()


class TestTableRebuildAcrossAttempts:
    @pytest.mark.parametrize(
        "attempt, table_was_deleted, recorded, continues, is_webhook, expected_first_sync, expected_record",
        [
            pytest.param(1, True, None, False, False, True, "run-abc-a1", id="the_attempt_that_deletes_the_table"),
            pytest.param(
                2, False, "run-abc-a1", False, False, True, "run-abc-a2", id="a_retry_that_reads_from_the_start"
            ),
            pytest.param(2, False, "run-abc-a1", True, False, False, "run-abc-a1", id="a_retry_that_continues"),
            pytest.param(
                2, False, "run-old-a1", False, False, False, "run-old-a1", id="a_retry_of_a_run_without_a_rebuild"
            ),
            pytest.param(2, False, None, False, False, False, None, id="a_retry_with_no_record"),
            pytest.param(
                1, False, "run-abc-a1", False, False, False, "run-abc-a1", id="a_first_attempt_that_keeps_the_table"
            ),
            pytest.param(1, True, None, False, True, True, None, id="a_webhook_schema_keeps_no_record"),
        ],
    )
    @pytest.mark.asyncio
    async def test_each_attempt_of_a_rebuild_tells_the_loader_to_load_from_empty(
        self,
        attempt: int,
        table_was_deleted: bool,
        recorded: str | None,
        continues: bool,
        is_webhook: bool,
        expected_first_sync: bool,
        expected_record: str | None,
    ) -> None:
        pipeline = _make_pipeline()
        pipeline._attempt = attempt
        pipeline._run_uuid = f"run-abc-a{attempt}"
        pipeline._reset_pipeline = True
        pipeline._is_incremental = True
        pipeline._schema.table = MagicMock()
        cast(Any, pipeline._schema).is_webhook = is_webhook
        pipeline._schema.sync_type_config = {"table_rebuild_run_uuid": recorded} if recorded else {}
        pipeline._delta_table_ref = MagicMock(is_first_sync=table_was_deleted)
        producer = MagicMock(sync_type="incremental", is_first_ever_sync=False)
        pipeline._pg_producer = producer
        schema = pipeline._schema
        pipeline._continues_incremental_handoff = continues
        pipeline._resumed_incremental_run_uuid = "run-abc-a1" if continues else None

        with ExitStack() as stack:
            for name in (
                "reset_rows_synced_if_needed",
                "setup_row_tracking_with_billing_check",
                "persist_primary_keys",
                "handle_reset_or_full_refresh",
                "handle_corrupted_delta_log",
            ):
                stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
            stack.enter_context(patch(f"{_PIPELINE}.validate_incremental_sync"))
            stack.enter_context(patch(f"{_PIPELINE}.DeltaMaintenance")).return_value.run_scheduled = AsyncMock()
            stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
            stack.enter_context(patch(f"{_TABLE_REBUILD}.update_sync_type_config_keys"))
            pipeline._resource.items = MagicMock(return_value=iter([]))
            pipeline._batcher.should_yield.return_value = False  # type: ignore[attr-defined]

            await pipeline.run()

        assert producer.is_first_ever_sync is expected_first_sync
        assert schema.sync_type_config.get("table_rebuild_run_uuid") == expected_record


class TestReplaceScopeHandOff:
    @pytest.mark.parametrize(
        "table_is_new, expect_scope",
        [
            pytest.param(False, True, id="a_run_on_an_existing_table_hands_the_scope_on"),
            pytest.param(True, False, id="a_first_sync_or_a_reset_has_no_rows_to_replace"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_run_that_reads_no_rows_still_reaches_the_loader_with_its_scope(
        self, table_is_new: bool, expect_scope: bool
    ) -> None:
        pipeline = _make_pipeline()
        pipeline._run_uuid = "run-abc-a1"
        pipeline._is_incremental = True
        pipeline._schema.table = None if table_is_new else MagicMock()
        pipeline._table = pipeline._schema.table
        pipeline._schema.sync_type_config = {}
        pipeline._delta_table_ref = MagicMock(is_first_sync=table_is_new)
        pipeline._resource.primary_keys = None
        pipeline._resource.has_duplicate_primary_keys = False
        pipeline._last_incremental_field_value = None
        scope = ReplaceScope(column="_file_name", replaced=frozenset(), retained=frozenset({"kept.csv"}))
        pipeline._resource.replace_scope = scope
        s3_writer = cast(MagicMock, pipeline._s3_batch_writer)
        s3_writer.write_replace_scope.return_value = "s3://bucket/run-abc-a1/replace_scope.parquet"
        producer = MagicMock(sync_type="incremental", is_first_ever_sync=False, has_held_batch=False)
        pipeline._pg_producer = producer

        with ExitStack() as stack:
            for name in (
                "reset_rows_synced_if_needed",
                "setup_row_tracking_with_billing_check",
                "persist_primary_keys",
                "handle_reset_or_full_refresh",
                "handle_corrupted_delta_log",
                "finalize_desc_sort_incremental_value",
                "commit_source_cursor",
            ):
                stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
            stack.enter_context(patch(f"{_PIPELINE}.DeltaMaintenance")).return_value.run_scheduled = AsyncMock()
            stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
            stack.enter_context(patch(f"{_TABLE_REBUILD}.update_sync_type_config_keys"))
            stack.enter_context(patch(f"{_PIPELINE}.update_sync_type_config_keys"))
            pipeline._resource.items = MagicMock(return_value=iter([]))
            pipeline._batcher.should_yield.return_value = False  # type: ignore[attr-defined]

            await pipeline.run()

        if not expect_scope:
            s3_writer.write_replace_scope.assert_not_called()
            s3_writer.write_batch.assert_not_called()
            return
        s3_writer.write_replace_scope.assert_called_once_with(scope)
        assert producer.replace_scope == ReplaceScopeRef(
            column="_file_name", manifest_path="s3://bucket/run-abc-a1/replace_scope.parquet"
        )
        [(empty_batch, batch_index), _] = s3_writer.write_batch.call_args
        assert (empty_batch.num_rows, empty_batch.column_names, batch_index) == (0, ["_file_name"], 0)
        producer.send_final_batch.assert_called_once()

    def test_a_resumable_source_cannot_send_a_scope(self) -> None:
        resource = MagicMock(
            name="users",
            primary_keys=None,
            lanes=None,
            cdc_write_mode=None,
            replace_scope=ReplaceScope(column="_file_name", replaced=frozenset(), retained=frozenset()),
        )
        manager = MagicMock(can_resume=MagicMock(return_value=False))
        with (
            patch(f"{_PIPELINE}.current_import_attempt", return_value=1),
            patch(f"{_PIPELINE}.current_workflow_id", return_value="wf-1"),
            patch(f"{_PIPELINE}.current_workflow_run_id", return_value="wfrun-abc"),
            patch(f"{_PIPELINE}.S3BatchWriter"),
            patch(f"{_PIPELINE}.PostgresProducer"),
            patch(f"{_PIPELINE}.DeltaTableRef"),
            patch(f"{_PIPELINE}.resolve_resume_manager", return_value=manager),
            pytest.raises(ValueError, match="cannot send a replace scope"),
        ):
            PipelineV3(
                source_response=resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=False,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=manager,
                models=ImportJobModels(
                    job=MagicMock(team_id=1, workflow_run_id="wfrun-abc", billable=False, id="job-1"),
                    schema=ExternalDataSchema(name="users", team_id=1, sync_type="incremental"),
                    source=MagicMock(source_type="Postgres"),
                    table=None,
                ),
            )

    @pytest.mark.parametrize("has_scope", [False, True])
    def test_a_scoped_run_never_continues_from_a_handoff_checkpoint(self, has_scope: bool) -> None:
        pipeline = _make_pipeline()
        pipeline._run_uuid = "run-abc-a1"
        schema = cast(Any, pipeline._schema)
        schema.is_incremental = True
        schema.incremental_field = "_modified_at"
        scope = ReplaceScope(column="_file_name", replaced=frozenset(), retained=frozenset())
        source_response = MagicMock(
            sort_mode="asc", lanes=None, cdc_write_mode=None, replace_scope=scope if has_scope else None
        )

        assert pipeline._tracks_handoff_checkpoint(source_response, reset_pipeline=False) is not has_scope

    @pytest.mark.asyncio
    async def test_column_selection_keeps_the_replace_scope_column(self) -> None:
        pipeline = _make_pipeline()
        pipeline._uses_delta_write_column_selection = True
        schema = cast(Any, pipeline._schema)
        schema.enabled_columns = ["value"]
        schema.incremental_field = None
        schema.partitioning_keys_override = None
        schema.partitioning_keys = None
        pipeline._resource.primary_keys = None
        pipeline._resource.partition_keys = None
        pipeline._resource.replace_scope = ReplaceScope(column="_file_name", replaced=frozenset(), retained=frozenset())
        table = pa.table({"value": [1], "other": [2], "_file_name": ["a.csv"]})

        class _Stop(Exception):
            pass

        projected: list[pa.Table] = []

        async def project(*args: Any) -> pa.Table:
            projected.append(await _real_observe_and_project_table(*args))
            raise _Stop

        with patch(f"{_PIPELINE}.observe_and_project_table", side_effect=project), pytest.raises(_Stop):
            await pipeline._process_batch(pa_table=table, batch_index=0, row_count=1)

        [result] = projected
        assert "_file_name" in result.column_names
        assert "other" not in result.column_names


class TestPreWriteMaintenanceBeforeAnAppendRestore:
    @pytest.mark.parametrize(
        "loader_restores, expected_maintained",
        [(True, False), (False, True)],
        ids=["restore_pending", "no_restore"],
    )
    @pytest.mark.asyncio
    async def test_the_pre_write_pass_is_skipped_when_the_first_batch_restores_the_table(
        self, loader_restores: bool, expected_maintained: bool
    ) -> None:
        pipeline = _make_pipeline()
        pipeline._attempt = 2
        pipeline._run_uuid = "run-abc-a2"
        pipeline._schema.table = MagicMock()
        pipeline._schema.sync_type_config = {}
        pipeline._delta_table_ref = MagicMock(is_first_sync=False)
        pipeline._pg_producer = MagicMock(sync_type="append", is_first_ever_sync=False)
        pipeline._resource.items = MagicMock(return_value=iter([]))
        pipeline._batcher.should_yield.return_value = False  # type: ignore[attr-defined]

        with ExitStack() as stack:
            for name in (
                "reset_rows_synced_if_needed",
                "setup_row_tracking_with_billing_check",
                "persist_primary_keys",
                "handle_reset_or_full_refresh",
                "handle_corrupted_delta_log",
            ):
                stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
            stack.enter_context(patch(f"{_PIPELINE}.validate_incremental_sync"))
            maintenance = stack.enter_context(patch(f"{_PIPELINE}.DeltaMaintenance"))
            maintenance.return_value.run_scheduled = AsyncMock()
            append_runs = stack.enter_context(
                patch(
                    "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.append_rollback.UnfinishedAppendRuns"
                )
            )
            append_runs.return_value.restores_before_first_batch.return_value = loader_restores
            stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False

            await pipeline.run()

        append_runs.return_value.restores_before_first_batch.assert_called_once_with("run-abc-a2")
        assert maintenance.return_value.run_scheduled.called is expected_maintained


class TestExtractionFailureDoesNotCleanupS3:
    @pytest.mark.asyncio
    async def test_s3_files_preserved_when_extraction_fails(self) -> None:
        pipeline = _make_pipeline()
        s3_writer = cast(MagicMock, pipeline._s3_batch_writer)
        pipeline._sinks = MagicMock(clear=AsyncMock(side_effect=RuntimeError("simulated extraction failure")))

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.activity"
            ) as mock_activity,
        ):
            mock_activity.in_activity.return_value = False

            with pytest.raises(RuntimeError, match="simulated extraction failure"):
                await pipeline.run()

        s3_writer.cleanup.assert_not_called()


_DEFAULT_SOURCE = object()


# Both properties below are silent when wrong: a `full_refresh` overwrites the customer's table
# with one micro-batch of changes, and a missing `cdc_write_mode` turns off enrichment and position
# resolution while every other test still passes.
class TestCDCSourceWiring:
    def _build(self, cdc_write_mode: str | None, source: Any = _DEFAULT_SOURCE) -> tuple[PipelineV3, MagicMock]:
        mock_job = MagicMock(team_id=1, workflow_run_id="wfrun-abc", billable=False, id="job-1")
        mock_schema = MagicMock(
            id="schema-1",
            source_id="source-1",
            is_incremental=False,
            is_webhook=False,
            is_xmin=False,
            is_append=False,
            table=None,
            primary_key_columns=["id"],
            partition_count=None,
            partition_size=None,
            partitioning_keys=None,
            partition_format=None,
            partition_mode=None,
            partition_count_override=None,
            partition_size_override=None,
            partitioning_keys_override=None,
            partition_mode_override=None,
        )
        mock_resource = MagicMock(
            name="users",
            primary_keys=["id"],
            partition_count=None,
            partition_size=None,
            partition_keys=None,
            partition_format=None,
            partition_mode=None,
            cdc_write_mode=cdc_write_mode,
            lanes=None,
            replace_scope=None,
        )

        base = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline"
        with (
            patch(f"{base}.current_import_attempt", return_value=1),
            patch(f"{base}.current_workflow_id", return_value="wf-1"),
            patch(f"{base}.current_workflow_run_id", return_value="wfrun-abc"),
            patch(f"{base}.S3BatchWriter"),
            patch(f"{base}.PostgresProducer") as mock_producer_cls,
            patch(f"{base}.DeltaTableRef"),
        ):
            pipeline: PipelineV3 = PipelineV3(
                source_response=mock_resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=False,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=None,
                models=ImportJobModels(
                    job=mock_job,
                    schema=mock_schema,
                    source=MagicMock(source_type="Postgres") if source is _DEFAULT_SOURCE else source,
                    table=None,
                ),
            )
        return pipeline, mock_producer_cls

    def test_a_cdc_run_writes_incrementally_and_carries_its_write_mode(self) -> None:
        pipeline, mock_producer_cls = self._build("incremental_merge")

        assert pipeline._is_incremental is True
        assert mock_producer_cls.call_args.kwargs["sync_type"] == "cdc"
        assert mock_producer_cls.call_args.kwargs["cdc_write_mode"] == "incremental_merge"

    def test_a_non_cdc_run_is_unaffected(self) -> None:
        pipeline, mock_producer_cls = self._build(None)

        assert pipeline._is_incremental is False
        assert mock_producer_cls.call_args.kwargs["sync_type"] == "full_refresh"
        assert mock_producer_cls.call_args.kwargs["cdc_write_mode"] is None

    @pytest.mark.parametrize(
        "source, expected",
        [
            (MagicMock(source_type="Stripe"), "Stripe"),
            (MagicMock(source_type=None), None),
        ],
    )
    def test_batches_carry_the_source_type(self, source: Any, expected: str | None) -> None:
        _, mock_producer_cls = self._build(None, source=source)

        assert mock_producer_cls.call_args.kwargs["source_type"] == expected


_PENDING_SCHEME = {
    "partition_keys": ["id"],
    "partition_mode": "md5",
    "partition_count": 7,
    "partition_size": None,
    "partition_format": None,
    "trigger_reason": "proactive_threshold",
    "attempts": 1,
}
# What the table has on disk before the reset, and what the source proposes for a new table.
_OLD_COUNT = 3
_SOURCE_COUNT = 5


def _in_memory_config_update(schema: ExternalDataSchema):
    def _update(schema_id, team_id, *, updates=None, removes=None, mutate=None, **_kwargs):
        config = dict(schema.sync_type_config)
        config.update(updates or {})
        for key in removes or []:
            config.pop(key, None)
        if mutate is not None:
            mutate(config)
        return config

    return _update


class TestResetLoadWritesTheQueuedScheme:
    def _schema(self, sync_type: str = "incremental", **config: Any) -> ExternalDataSchema:
        return ExternalDataSchema(
            name="users",
            team_id=1,
            sync_type=sync_type,
            sync_type_config={
                "partitioning_enabled": True,
                "partition_mode": "md5",
                "partition_count": _OLD_COUNT,
                "partitioning_keys": ["id"],
                **config,
            },
        )

    def _producer_kwargs(
        self,
        schema: ExternalDataSchema,
        *,
        reset_pipeline: bool,
        attempt: int = 1,
        can_resume: bool = False,
        webhook_only: bool = False,
        source_mode: str | None = "md5",
    ) -> dict[str, Any]:
        resource = MagicMock(
            name="users",
            primary_keys=["id"],
            partition_count=_SOURCE_COUNT,
            partition_size=None,
            partition_keys=["id"],
            partition_format=None,
            partition_mode=source_mode,
            cdc_write_mode=None,
            lanes=None,
            replace_scope=None,
            webhook_only=webhook_only,
        )
        manager = MagicMock(can_resume=MagicMock(return_value=True)) if can_resume else None
        with (
            patch(f"{_PIPELINE}.current_import_attempt", return_value=attempt),
            patch(f"{_PIPELINE}.current_workflow_id", return_value="wf-1"),
            patch(f"{_PIPELINE}.current_workflow_run_id", return_value="wfrun-abc"),
            patch(f"{_PIPELINE}.S3BatchWriter"),
            patch(f"{_PIPELINE}.PostgresProducer") as mock_producer_cls,
            patch(f"{_PIPELINE}.DeltaTableRef"),
            patch(f"{_PIPELINE}.resolve_resume_manager", return_value=manager),
        ):
            PipelineV3(
                source_response=resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=reset_pipeline,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=manager,
                models=ImportJobModels(
                    job=MagicMock(team_id=1, workflow_run_id="wfrun-abc", billable=False, id="job-1"),
                    schema=schema,
                    source=MagicMock(source_type="Postgres"),
                    table=None,
                ),
            )
        return dict(mock_producer_cls.call_args.kwargs)

    @pytest.mark.parametrize(
        "sync_type, config, run, expected_count",
        [
            ("incremental", {"repartition_pending": _PENDING_SCHEME}, {"reset_pipeline": True}, 7),
            ("full_refresh", {"repartition_pending": _PENDING_SCHEME}, {"reset_pipeline": False}, 7),
            ("incremental", {"repartition_pending": _PENDING_SCHEME}, {"reset_pipeline": False}, _OLD_COUNT),
            (
                "incremental",
                {"repartition_pending": _PENDING_SCHEME},
                {"reset_pipeline": True, "attempt": 2},
                _OLD_COUNT,
            ),
            (
                "incremental",
                {"repartition_pending": _PENDING_SCHEME},
                {"reset_pipeline": True, "can_resume": True},
                _OLD_COUNT,
            ),
            (
                "incremental",
                {"repartition_pending": _PENDING_SCHEME},
                {"reset_pipeline": True, "webhook_only": True},
                _OLD_COUNT,
            ),
            (
                "incremental",
                {"repartition_pending": _PENDING_SCHEME, "repartition_swap": {"state": "ready"}},
                {"reset_pipeline": True},
                _OLD_COUNT,
            ),
            (
                "incremental",
                {"repartition_pending": _PENDING_SCHEME, "partition_count_override": 11},
                {"reset_pipeline": True},
                11,
            ),
            ("incremental", {"repartition_pending": {"attempts": 2}}, {"reset_pipeline": True}, _OLD_COUNT),
        ],
        ids=[
            "reset_takes_the_queued_scheme",
            "full_refresh_takes_the_queued_scheme",
            "no_reset_keeps_the_scheme_on_disk",
            "retry_does_not_reset_so_keeps_the_scheme_on_disk",
            "resumed_run_keeps_the_scheme_on_disk",
            "webhook_only_reset_keeps_the_scheme_on_disk",
            "staged_swap_owns_the_scheme",
            "operator_pin_wins",
            "bookkeeping_only_marker_has_no_scheme",
        ],
    )
    def test_batches_carry_the_queued_scheme_only_when_the_table_is_replaced(
        self, sync_type: str, config: dict[str, Any], run: dict[str, Any], expected_count: int
    ) -> None:
        kwargs = self._producer_kwargs(self._schema(sync_type, **config), **run)

        assert kwargs["partition_count"] == expected_count
        assert kwargs["partition_mode"] == "md5"
        assert kwargs["partition_keys"] == ["id"]

    @pytest.mark.parametrize(
        "saved_layout, reset_pipeline, expected_mode, expected_keys",
        [
            ({}, False, "datetime", ["ts"]),
            (
                {"partition_mode": "md5", "partition_count": _OLD_COUNT, "partitioning_keys": ["id"]},
                True,
                "datetime",
                ["ts"],
            ),
            (
                {"partition_mode": "md5", "partition_count": _OLD_COUNT, "partitioning_keys": ["id"]},
                False,
                "md5",
                ["id"],
            ),
        ],
        ids=["new_table", "reset_replaces_a_hash_bucket_table", "existing_table_keeps_its_layout"],
    )
    def test_an_append_table_is_partitioned_by_its_date_cursor_only_when_it_is_created(
        self, saved_layout: dict[str, Any], reset_pipeline: bool, expected_mode: str, expected_keys: list[str]
    ) -> None:
        schema = ExternalDataSchema(
            name="events",
            team_id=1,
            sync_type="append",
            sync_type_config={"incremental_field": "ts", "incremental_field_type": "timestamp", **saved_layout},
        )

        kwargs = self._producer_kwargs(schema, reset_pipeline=reset_pipeline, source_mode=None)

        assert kwargs["partition_mode"] == expected_mode
        assert kwargs["partition_keys"] == expected_keys

    @pytest.mark.asyncio
    async def test_the_reset_load_writes_the_queued_scheme_and_later_attempts_agree(self, tmp_path) -> None:
        schema = self._schema(reset_pipeline=True, repartition_pending=_PENDING_SCHEME, repartition_rewrite={"a": 1})
        first_attempt = self._producer_kwargs(schema, reset_pipeline=True)

        with (
            patch.object(schema_models, "update_sync_type_config_keys", _in_memory_config_update(schema)),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract.database_sync_to_async_pool",
                _passthrough_pool,
            ),
        ):
            await handle_reset_or_full_refresh(True, False, schema, MagicMock(reset_table=AsyncMock()), _make_logger())

        # The reset consumed the request and the queued target, so no rewrite of the new table follows.
        assert "reset_pipeline" not in schema.sync_type_config
        assert schema.repartition_pending is None
        assert schema.repartition_rewrite is None
        assert schema.last_repartition_at is not None

        # An attempt after the reset does not delete the table again. It must use the same scheme.
        later_attempt = self._producer_kwargs(schema, reset_pipeline=False, attempt=2)
        for key in ("partition_count", "partition_mode", "partition_keys", "partition_format", "partition_size"):
            assert later_attempt[key] == first_attempt[key], key

        rows = pa.table({"id": pa.array(range(500), type=pa.int64())})
        partitioned = append_partition_key_to_table(
            table=rows,
            partition_count=first_attempt["partition_count"],
            partition_size=first_attempt["partition_size"],
            partition_keys=first_attempt["partition_keys"],
            partition_mode=first_attempt["partition_mode"],
            partition_format=first_attempt["partition_format"],
            logger=_make_logger(),
        )
        assert partitioned is not None
        deltalake.write_deltalake(str(tmp_path / "users"), partitioned.table, partition_by=PARTITION_KEY)

        written = deltalake.DeltaTable(str(tmp_path / "users")).to_pyarrow_table()
        assert set(written.column(PARTITION_KEY).to_pylist()) == {str(bucket) for bucket in range(7)}

    @pytest.mark.parametrize(
        "config, expected",
        [
            (
                {"repartition_pending": _PENDING_SCHEME, "repartition_rewrite": {"temp_uri": "x"}},
                {"partition_count_override": 7, "partition_mode_override": "md5", "partitioning_keys_override": ["id"]},
            ),
            (
                {"repartition_pending": _PENDING_SCHEME, "partition_count_override": 11},
                {"partition_count_override": 11},
            ),
            ({"repartition_pending": {"attempts": 2}, "repartition_rewrite": {"temp_uri": "x"}}, {}),
            ({"repartition_pending": {**_PENDING_SCHEME, "dropping": True}}, {}),
            ({}, {}),
        ],
        ids=[
            "queued_target_becomes_the_scheme",
            "operator_pin_stays",
            "bookkeeping_only_marker_goes",
            "target_being_dropped_goes",
            "nothing_queued",
        ],
    )
    def test_a_reset_retires_the_queued_target(self, config: dict[str, Any], expected: dict[str, Any]) -> None:
        schema_models.promote_pending_repartition_for_replaced_table(config)

        overrides = {key: config[key] for key in schema_models.PARTITION_SCHEME_OVERRIDE_KEYS if key in config}
        assert overrides == expected
        assert "repartition_pending" not in config
        assert "repartition_rewrite" not in config

    def test_a_reset_leaves_a_staged_swap_and_its_markers(self) -> None:
        config = {"repartition_pending": _PENDING_SCHEME, "repartition_swap": {"state": "ready", "temp_uri": "x"}}
        before = json.loads(json.dumps(config))

        schema_models.promote_pending_repartition_for_replaced_table(config)

        assert config == before

    @pytest.mark.asyncio
    async def test_an_attempt_built_for_a_new_table_stops_when_the_table_stays(self) -> None:
        pipeline = _make_pipeline()
        pipeline._writes_staged_repartition_scheme = True
        pipeline._reset_pipeline = False
        pipeline._schema.sync_type = "incremental"
        pipeline._resource.webhook_only = False

        with (
            patch(f"{_PIPELINE}.reset_rows_synced_if_needed", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.validate_incremental_sync"),
            patch(f"{_PIPELINE}.persist_primary_keys", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.setup_row_tracking_with_billing_check", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.handle_reset_or_full_refresh", new_callable=AsyncMock) as mock_reset,
            patch(f"{_PIPELINE}.activity") as mock_activity,
        ):
            mock_activity.in_activity.return_value = False
            with pytest.raises(StagedSchemeWithoutResetError):
                await pipeline.run()

        mock_reset.assert_not_called()


class TestCDCSeqProvenanceSurvivesStaging:
    def test_the_stamp_survives_every_extract_side_hop(self) -> None:
        # The loader gates all position resolution on the provenance stamp. If any hop between the
        # buffer read and the loader's parquet read strips field metadata, resolution silently turns
        # itself off: the floor never advances, files re-merge every run, and every other test still
        # passes. Chain mirrors PipelineV3.run: normalize → evolve against a Delta-derived schema
        # (which carries no arrow metadata) → batcher concat → staged-parquet round trip.
        import io

        import pyarrow as pa
        import deltalake
        import pyarrow.parquet as pq

        from products.warehouse_sources.backend.temporal.data_imports.cdc.batcher import (
            CDC_SEQ_COLUMN,
            CDC_SEQ_PROVENANCE,
        )
        from products.warehouse_sources.backend.temporal.data_imports.cdc.load_resolution import has_engine_seq
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
            evolve_pyarrow_schema,
            normalize_table_column_names,
        )

        table = pa.table({"id": pa.array([1, 2], pa.int64())}).append_column(
            pa.field(CDC_SEQ_COLUMN, pa.int64(), metadata=CDC_SEQ_PROVENANCE), pa.array([10, 20], pa.int64())
        )
        # The target as Delta reports it: same columns plus one this batch lacks, and no arrow
        # field metadata (Delta stores none), which is what could strip the stamp on evolve.
        target_fields: list[pa.Field] = [
            pa.field("id", pa.int64()),
            pa.field(CDC_SEQ_COLUMN, pa.int64()),
            pa.field("extra", pa.string()),
        ]
        delta_schema = deltalake.Schema.from_arrow(pa.schema(target_fields))

        staged = pa.concat_tables(
            [evolve_pyarrow_schema(normalize_table_column_names(table), delta_schema)] * 2,
            promote_options="permissive",
        )
        buf = io.BytesIO()
        pq.write_table(staged, buf)
        buf.seek(0)

        assert has_engine_seq(pq.read_table(buf))


def _build_laned(lanes) -> LanedPipelineV3:
    """A `LanedPipelineV3` over mocked collaborators, built the way the activity builds it."""
    mock_job = MagicMock(
        team_id=1, workflow_run_id="wfrun-abc", workflow_id="wf-1", billable=True, id="job-1", destination_ids=[]
    )
    mock_schema = MagicMock(
        id="schema-1",
        source_id="source-1",
        is_incremental=False,
        is_webhook=False,
        is_xmin=False,
        is_append=False,
        table=None,
        primary_key_columns=None,
        partition_count=None,
        partition_size=None,
        partitioning_keys=None,
        partition_format=None,
        partition_mode=None,
        incremental_field_earliest_value=None,
        incremental_field_type=None,
    )
    mock_resource = MagicMock(
        name="test",
        primary_keys=["id"],
        partition_count=None,
        partition_size=None,
        partition_keys=None,
        partition_format=None,
        partition_mode=None,
        cdc_write_mode=lanes[0].cdc_write_mode,
        lanes=lanes,
    )
    with (
        patch(f"{_PIPELINE}.current_import_attempt", return_value=3),
        patch(f"{_PIPELINE}.current_workflow_id", return_value="wf-1"),
        patch(f"{_PIPELINE}.current_workflow_run_id", return_value="wfrun-abc"),
        patch(f"{_PIPELINE}.S3BatchWriter"),
        patch(f"{_PIPELINE}.PostgresProducer"),
        patch(f"{_PIPELINE}.DeltaTableRef"),
    ):
        return LanedPipelineV3(
            source_response=mock_resource,
            logger=_make_logger(),
            job_id="job-1",
            reset_pipeline=False,
            shutdown_monitor=MagicMock(),
            resumable_source_manager=None,
            models=ImportJobModels(job=mock_job, schema=mock_schema, source=mock_source_stub(), table=None),
        )


def mock_source_stub() -> MagicMock:
    return MagicMock()


def _lane_writer(name: str, *, billable: bool = True, transform=None) -> _LaneWriter:
    s3_batch_writer = MagicMock(
        write_batch=MagicMock(side_effect=lambda t, i: MagicMock(batch_index=i)),
        write_schema=MagicMock(return_value=f"s3://schema/{name}"),
        get_data_folder=MagicMock(return_value=f"s3://data/{name}"),
    )
    return _LaneWriter(
        lane=OutputLane(name=name, billable=billable, transform=transform),
        s3_batch_writer=s3_batch_writer,
        pg_producer=MagicMock(sync_type="cdc"),
    )


@pytest.mark.asyncio
class TestLaneFanOut:
    @staticmethod
    def _pipeline(writers: list[_LaneWriter]) -> LanedPipelineV3:
        """A laned pipeline whose companion lanes are already open.

        Companions open lazily in production, on the first batch a lane has rows for. These tests
        are about the fan-out itself, so they hand the writers over ready-made; `TestCompanionJob`
        is what covers the opening.
        """
        base = _make_pipeline()
        pipeline = LanedPipelineV3.__new__(LanedPipelineV3)
        pipeline.__dict__.update(base.__dict__)
        pipeline._output_lanes = [writer.lane for writer in writers]
        pipeline._lane_writers = writers
        pipeline._writers_by_lane = dict(enumerate(writers))
        pipeline._s3_batch_writer = writers[0].s3_batch_writer
        pipeline._pg_producer = writers[0].pg_producer
        pipeline._batch_results = writers[0].batch_results
        cast(MagicMock, pipeline._schema).configure_mock(incremental_field=None, enabled_columns=None)
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None
        return pipeline

    async def _process(self, pipeline: PipelineV3, table) -> MagicMock:
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.update_incremental_field_values",
                AsyncMock(return_value=MagicMock(last_value=None, earliest_value=None)),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.update_row_tracking_after_batch",
                AsyncMock(),
            ) as tracked,
        ):
            await pipeline._process_batch(pa_table=table, batch_index=0, row_count=table.num_rows)
        return tracked

    async def test_every_lane_writes_the_batch(self) -> None:
        writers = [_lane_writer("users"), _lane_writer("users_cdc", billable=False)]
        pipeline = self._pipeline(writers)

        await self._process(pipeline, pa.table({"id": pa.array([1, 2], pa.int64())}))

        assert [len(writer.batch_results) for writer in writers] == [1, 1]
        for writer in writers:
            cast(MagicMock, writer.pg_producer.hold_batch).assert_called_once()

    async def test_a_column_selection_keeps_the_replace_scope_column(self) -> None:
        writer = _lane_writer("orders")
        pipeline = self._pipeline([writer])
        pipeline._uses_delta_write_column_selection = True
        cast(MagicMock, pipeline._schema).configure_mock(enabled_columns=["name"])
        pipeline._resource.primary_keys = None
        pipeline._resource.replace_scope = ReplaceScope(
            column="_file_name", replaced=frozenset({"a.csv"}), retained=frozenset({"a.csv"})
        )

        await self._process(pipeline, pa.table({"id": [1], "name": ["x"], "_file_name": ["a.csv"]}))

        [written] = [call.args[0] for call in cast(MagicMock, writer.s3_batch_writer.write_batch).call_args_list]
        assert {"name", "_file_name"} <= set(written.column_names)
        assert "id" not in written.column_names

    async def test_only_the_billable_lane_counts_towards_usage(self) -> None:
        # One read of a change stream is one sync however many tables it keeps.
        writers = [_lane_writer("users"), _lane_writer("users_cdc", billable=False)]
        pipeline = self._pipeline(writers)

        tracked = await self._process(pipeline, pa.table({"id": pa.array([1, 2, 3], pa.int64())}))

        assert tracked.call_args[0][3] == 3

    async def test_a_lane_that_already_holds_the_rows_stages_nothing_for_that_index(self) -> None:
        writers = [_lane_writer("users"), _lane_writer("users_cdc", transform=lambda t: t.slice(0, 0))]
        pipeline = self._pipeline(writers)

        await self._process(pipeline, pa.table({"id": pa.array([1, 2], pa.int64())}))

        assert [len(writer.batch_results) for writer in writers] == [1, 0]
        cast(MagicMock, writers[1].pg_producer.hold_batch).assert_not_called()

    async def test_the_primary_lane_keeps_batch_zero_even_when_it_filters_it_away(self) -> None:
        # The producer supersedes a previous attempt's staged batches only on index 0. If the
        # merge lane could skip it, a retried run would never retire what the attempt before it
        # left staged, and those batches would load alongside this one.
        writers = [
            _lane_writer("users", transform=lambda t: t.slice(0, 0)),
            _lane_writer("users_cdc", billable=False),
        ]
        pipeline = self._pipeline(writers)

        await self._process(pipeline, pa.table({"id": pa.array([1, 2], pa.int64())}))

        assert [len(w.batch_results) for w in writers] == [1, 1]
        assert writers[0].row_count == 0

    async def test_a_batch_that_arrives_empty_is_staged_by_the_primary_lane_only(self) -> None:
        # Every non-CDC source is one lane with no transform, and reaches here with an empty table
        # whenever its source yields one. Skipping it would move job completion from the load
        # consumer to the workflow for those syncs. A companion has no job until it holds rows,
        # so staging the empty batch there would open one for nothing.
        writers = [_lane_writer("users"), _lane_writer("users_cdc", billable=False)]
        pipeline = self._pipeline(writers)

        await self._process(pipeline, pa.table({"id": pa.array([], pa.int64())}))

        assert [len(writer.batch_results) for writer in writers] == [1, 0]

    async def test_each_lane_ends_with_its_own_final_batch(self) -> None:
        writers = [_lane_writer("users"), _lane_writer("users_cdc", billable=False)]
        pipeline = self._pipeline(writers)
        await self._process(pipeline, pa.table({"id": pa.array([1], pa.int64())}))

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.finalize_desc_sort_incremental_value",
                AsyncMock(),
            ),
        ):
            await pipeline._finalize(row_count=1)

        for writer in writers:
            cast(MagicMock, writer.pg_producer.send_final_batch).assert_called_once()

    async def test_a_lane_with_nothing_to_write_sends_no_final_batch(self) -> None:
        writers = [_lane_writer("users"), _lane_writer("users_cdc", transform=lambda t: t.slice(0, 0))]
        pipeline = self._pipeline(writers)
        await self._process(pipeline, pa.table({"id": pa.array([1], pa.int64())}))

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.finalize_desc_sort_incremental_value",
                AsyncMock(),
            ),
        ):
            await pipeline._finalize(row_count=1)

        cast(MagicMock, writers[1].pg_producer.send_final_batch).assert_not_called()


class TestCompanionJob:
    """A table beyond the first gets its own job, opened only when it has rows to write."""

    @staticmethod
    def _laned(lanes: list[OutputLane]) -> LanedPipelineV3:
        return _build_laned(lanes)

    @staticmethod
    def _open(
        pipeline: LanedPipelineV3, lane: OutputLane, created: MagicMock, recorded: MagicMock | None = None
    ) -> MagicMock:
        producer = MagicMock()
        with (
            patch(f"{_LANES}.PostgresProducer", producer),
            patch(f"{_LANES}.record_companion_job", recorded or MagicMock()),
            patch(
                f"{_LANES}.database_sync_to_async_pool",
                lambda fn: AsyncMock(side_effect=lambda *a, **k: fn(*a, **k)),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.workflow_activities."
                "create_job_model._build_schema_snapshot",
                return_value={"name": "users"},
            ),
            patch("products.warehouse_sources.backend.models.external_data_job.ExternalDataJob.objects", created),
        ):
            async_to_sync(pipeline._writer_for)(pipeline._output_lanes.index(lane))
        return producer

    @staticmethod
    def _both() -> list[OutputLane]:
        return [
            OutputLane(name="users", cdc_write_mode="incremental_merge"),
            OutputLane(name="users_cdc", cdc_write_mode="scd2_append"),
        ]

    def test_no_job_is_created_until_a_lane_has_rows(self) -> None:
        # A job created before there is anything to write is a row nothing owns: the loader
        # finishes a job on its final batch, and the stranded sweep finds runs by their batches.
        pipeline = self._laned(self._both())

        assert len(pipeline._lane_writers) == 1
        assert pipeline._lane_writers[0].job is None

    def test_the_companion_table_gets_its_own_job(self) -> None:
        pipeline = self._laned(self._both())
        created = MagicMock()

        self._open(pipeline, pipeline._output_lanes[1], created)

        fields = created.create.call_args.kwargs
        # No workflow run id: the schema's own job owns the pipeline lock, and a second holder
        # releasing it would free it while this run is still writing.
        assert fields["workflow_run_id"] is None
        # One read of a change stream is one sync however many tables it keeps.
        assert fields["billable"] is False
        assert fields["schema_snapshot"]["cdc_write_mode"] == "scd2_append"
        assert fields["schema_snapshot"]["companion_of"] == "job-1"

    def test_the_parent_job_records_its_companion(self) -> None:
        # The listing proof checks companions by the ids on the parent's own row — a primary-key
        # lookup, where a search by `companion_of` would walk the schema's whole job history.
        pipeline = self._laned(self._both())
        created = MagicMock()
        created.create.return_value = MagicMock(id="companion-job")
        recorded = MagicMock()

        self._open(pipeline, pipeline._output_lanes[1], created, recorded)

        recorded.assert_called_once_with("job-1", pipeline._job.team_id, "companion-job", first_of_attempt=True)

    def test_the_companion_writes_under_its_own_job_and_run(self) -> None:
        pipeline = self._laned(self._both())
        created = MagicMock()
        created.create.return_value = MagicMock(id="companion-job")

        producer = self._open(pipeline, pipeline._output_lanes[1], created)

        assert producer.call_args.kwargs["job_id"] == "companion-job"
        assert producer.call_args.kwargs["workflow_run_id"] is None
        companion = pipeline._lane_writers[1].job
        assert companion is not None and companion.id == "companion-job"

    def test_a_lane_opens_once_however_many_batches_it_writes(self) -> None:
        pipeline = self._laned(self._both())
        created = MagicMock()
        created.create.return_value = MagicMock(id="companion-job")
        lane = pipeline._output_lanes[1]

        self._open(pipeline, lane, created)
        self._open(pipeline, lane, created)

        assert created.create.call_count == 1
        assert len(pipeline._lane_writers) == 2

    def test_the_schema_job_is_finalized_on_its_own_lane_alone(self) -> None:
        # Counting the companion's batches here would hand the schema's job to a consumer that
        # never hears about it, leaving the job Running and its pipeline lock held.
        pipeline = self._laned(self._both())
        companion = _lane_writer("users_cdc", billable=False)
        companion.batch_results.append(MagicMock(batch_index=0))
        pipeline._lane_writers.append(companion)

        assert pipeline._total_batches() == 1
        assert pipeline._consumer_finalizes_this_run() is False

    def test_a_failed_run_retires_its_companion_job_rows_and_nothing_else(self) -> None:
        # Keyed on the job id the run recorded, not on a writer: the row is created before the S3
        # client and the queue connect, and a failure between them must still retire it. Its
        # batches are left alone: failing one the loader is mid-write on does not stop the write,
        # but it does drop the run out of the in-flight guard, and the retry then reads a position
        # the straggler is about to move past and stages the same rows again.
        pipeline = self._laned(self._both())
        pipeline._companion_job_ids.append("companion-job")
        retired = MagicMock()

        with (
            patch(f"{_LANES}.retire_companion_job", retired),
            patch(
                f"{_LANES}.database_sync_to_async_pool",
                lambda fn: AsyncMock(side_effect=lambda *a, **k: fn(*a, **k)),
            ),
            patch(
                "products.warehouse_sources_queue.backend.core.jobs_db.BatchQueue.fail_batches_for_job_sync"
            ) as swept,
        ):
            async_to_sync(pipeline._fail_companion_jobs)()

        retired.assert_called_once_with("companion-job")
        swept.assert_not_called()

    def test_a_companion_whose_final_batch_is_queued_is_not_retired(self) -> None:
        # The loader owns it from there. Retiring it would have the loader discard a tail that
        # lands on its own, and show the customer a Failed history row for a run that succeeded.
        pipeline = self._laned(self._both())
        pipeline._companion_job_ids.extend(["done", "open"])
        pipeline._final_sent_job_ids.add("done")
        retired = MagicMock()

        with (
            patch(f"{_LANES}.retire_companion_job", retired),
            patch(
                f"{_LANES}.database_sync_to_async_pool", lambda fn: AsyncMock(side_effect=lambda *a, **k: fn(*a, **k))
            ),
        ):
            async_to_sync(pipeline._fail_companion_jobs)()

        retired.assert_called_once_with("open")

    @pytest.mark.asyncio
    async def test_a_history_only_schema_maintains_its_table_under_the_companion_watermark(self) -> None:
        # For `cdc_only` the schema's own table is the history table. The loader's post-load pass
        # vacuums it under `last_vacuum_version_cdc`; the pre-write pass here must use the same
        # one, or the two run on separate cadences against one table.
        pipeline = self._laned([OutputLane(name="users_cdc", cdc_write_mode="scd2_append")])
        pipeline._delta_table_ref = MagicMock(is_first_sync=False)
        pipeline._schema.table = MagicMock()
        pipeline._resource.items = MagicMock(return_value=iter([]))
        pipeline._sinks = MagicMock(clear=AsyncMock(), cdp_producer=MagicMock(should_run=AsyncMock(return_value=False)))
        maintenance = MagicMock()
        maintenance.return_value.run_scheduled = AsyncMock()

        with (
            patch(f"{_PIPELINE}.reset_rows_synced_if_needed", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.validate_incremental_sync"),
            patch(f"{_PIPELINE}.setup_row_tracking_with_billing_check", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.handle_reset_or_full_refresh", new_callable=AsyncMock),
            patch(f"{_PIPELINE}.DeltaMaintenance", maintenance),
            patch(f"{_PIPELINE}.activity") as mock_activity,
        ):
            mock_activity.in_activity.return_value = False
            await pipeline.run()

        assert maintenance.return_value.run_scheduled.call_args.kwargs["is_cdc_companion"] is True
        assert self._laned(self._both())._maintains_companion_table() is False

    def test_a_history_only_run_that_stands_down_still_maintains_under_the_companion_watermark(self) -> None:
        # The in-flight no-op declares no lanes and runs the base class over the same history
        # table. The answer has to come from the resource, not from the lanes.
        pipeline = _make_pipeline()
        pipeline._resource.cdc_write_mode = "scd2_append"

        assert pipeline._maintains_companion_table() is True

    def test_an_incremental_history_only_run_loads_its_batches_as_history(self) -> None:
        pipeline = self._laned([OutputLane(name="users_history", cdc_write_mode="scd2_append")])
        pipeline._resource.cdc_write_mode = None

        with patch(f"{_PIPELINE}.PostgresProducer") as producer:
            pipeline._build_producer(MagicMock(), resource_name="users_history", cdc_write_mode=None)

        assert producer.call_args.kwargs["cdc_write_mode"] == "scd2_append"
        assert pipeline._maintains_companion_table() is True
        assert pipeline._keeps_table_on_reset() is True
        cdc_history_only = self._laned([OutputLane(name="users_history", cdc_write_mode="scd2_append")])
        assert cdc_history_only._keeps_table_on_reset() is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("resource_cdc_write_mode", "cleared"),
        [
            # An incremental history lane clears what it staged before the reset.
            (None, ["users_history_ph_staging"]),
            # CDC history closes per batch and stages nothing.
            ("scd2_append", []),
        ],
    )
    async def test_a_reset_clears_what_the_history_lane_staged(
        self, resource_cdc_write_mode: str | None, cleared: list[str]
    ) -> None:
        pipeline = self._laned(
            [
                OutputLane(name="users", cdc_write_mode="incremental_merge"),
                OutputLane(name="users_history", cdc_write_mode="scd2_append"),
            ]
        )
        pipeline._resource.cdc_write_mode = resource_cdc_write_mode

        with patch(f"{_LANES}.DeltaTableRef") as ref:
            ref.return_value.reset_table = AsyncMock()
            await pipeline._clear_history_staging()

        assert [call.kwargs["resource_name"] for call in ref.call_args_list] == cleared
        assert ref.return_value.reset_table.await_count == len(cleared)

    def test_the_companion_delivers_to_no_destination(self) -> None:
        # Delivery names the destination table from the schema, so history rows merged by key
        # there would clobber the consolidated table's rows.
        pipeline = self._laned(self._both())
        pipeline._job.destination_ids = ["dest-1"]
        created = MagicMock()
        created.create.return_value = MagicMock(id="companion-job")

        producer = self._open(pipeline, pipeline._output_lanes[1], created)

        assert created.create.call_args.kwargs["destination_ids"] == []
        assert producer.call_args.kwargs["destination_ids"] == []


class TestSingleTableRunIsUntouched:
    """The base class is every non-lane source. Its staging path must not depend on lanes at all."""

    async def test_an_empty_batch_is_still_staged_and_counted(self) -> None:
        # A source that yields an empty table still stages it, which is what makes the load
        # consumer — not the workflow — complete the job.
        pipeline = _make_pipeline()
        pipeline._s3_batch_writer = MagicMock(write_batch=MagicMock(return_value=MagicMock(batch_index=0)))
        pipeline._pg_producer = MagicMock()
        pipeline._batch_results = []

        staged = await pipeline._stage_batch(pa.table({"id": pa.array([], pa.int64())}), 0, 0)

        assert staged == 0
        pipeline._s3_batch_writer.write_batch.assert_called_once()
        pipeline._pg_producer.hold_batch.assert_called_once()

    @pytest.mark.parametrize(
        "cdc_write_mode,expected",
        [
            pytest.param(None, [mask_value(1, "a@example.com")], id="source_rows"),
            # Capture masked the change before it wrote the buffer, and a second hash would differ from the snapshot's.
            pytest.param(CONSOLIDATED_WRITE_MODE, ["already-masked"], id="buffered_change_rows"),
        ],
    )
    async def test_masked_columns_are_hashed_once_before_anything_is_staged(
        self, cdc_write_mode: str | None, expected: list[str]
    ) -> None:
        pipeline = _make_pipeline()
        cast(MagicMock, pipeline._schema).configure_mock(
            incremental_field=None,
            enabled_columns=None,
            masked_columns=["email"],
            team_id=1,
            partitioning_keys=None,
            partitioning_keys_override=None,
        )
        pipeline._resource = MagicMock(
            primary_keys=["id"],
            column_hints=None,
            cdc_write_mode=cdc_write_mode,
            partition_keys=None,
            replace_scope=None,
            preserve_column_names=False,
        )
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None
        module = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline"
        with (
            patch.object(pipeline, "_stage_batch", AsyncMock(return_value=1)) as stage_batch,
            patch.object(pipeline, "_advance_handoff_checkpoint", AsyncMock()),
            patch(
                f"{module}.update_incremental_field_values",
                AsyncMock(return_value=MagicMock(last_value=None, earliest_value=None)),
            ),
            patch(f"{module}.update_row_tracking_after_batch", AsyncMock()),
        ):
            email = "a@example.com" if cdc_write_mode is None else "already-masked"
            await pipeline._process_batch(pa.table({"id": [1], "email": [email]}), 0, 1)

        assert stage_batch.call_args.args[0].column("email").to_pylist() == expected
        sink_table = cast(MagicMock, pipeline._sinks.stage_chunk).call_args.args[1]
        assert sink_table.column("email").to_pylist() == expected

    def test_the_activity_runs_the_base_class_for_a_source_without_lanes(self) -> None:
        # What keeps every other source off the subclass. `lanes=None` is what a source that
        # never heard of lanes carries, and `[]` what a lane build that found nothing returns.
        from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.import_data_sync import (
            v3_pipeline_class,
        )

        assert v3_pipeline_class(MagicMock(lanes=None)) is PipelineV3
        assert v3_pipeline_class(MagicMock(lanes=[])) is PipelineV3
        assert v3_pipeline_class(MagicMock(lanes=[OutputLane(name="users_cdc")])) is LanedPipelineV3

    def test_the_laned_pipeline_takes_every_argument_the_base_takes(self) -> None:
        # The activity builds both classes with one call, so an argument added to the base
        # alone fails every run of a source with lanes.
        base = inspect.signature(PipelineV3.__init__).parameters
        laned = inspect.signature(LanedPipelineV3.__init__).parameters

        assert set(base) - set(laned) == set()


class TestColumnNamesReachTheWrite:
    @pytest.mark.parametrize(
        "preserve, internal_columns, expected",
        [
            (False, {}, ["order_id", "total_amount", "_ph_debug"]),
            (True, {}, ["Order ID", "totalAmount", "_ph_debug"]),
            # A Delta table PostHog wrote, read back from a bucket, already holds the columns the pipeline adds.
            (
                False,
                {"_ph_debug": '{"load_id": 1}', "_ph_partition_key": "2024-05"},
                ["order_id", "total_amount", "_ph_debug"],
            ),
        ],
    )
    async def test_preserving_names_skips_the_snake_case_rename(
        self, preserve: bool, internal_columns: dict[str, str], expected: list[str]
    ) -> None:
        # A self-managed table moved into a source keeps the column names its queries use.
        pipeline = _make_pipeline()
        pipeline._resource = SourceResponse(
            name="orders", items=lambda: [], primary_keys=None, preserve_column_names=preserve
        )
        cast(MagicMock, pipeline._schema).configure_mock(incremental_field=None, enabled_columns=None)
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None
        table = pa.table(
            {
                "Order ID": pa.array([1], pa.int64()),
                "totalAmount": pa.array([2.5], pa.float64()),
                **{name: pa.array([value], pa.string()) for name, value in internal_columns.items()},
            }
        )

        with (
            patch.object(PipelineV3, "_stage_batch", AsyncMock(return_value=1)),
            patch.object(PipelineV3, "_advance_handoff_checkpoint", AsyncMock()),
            patch(f"{_PIPELINE}.update_incremental_field_values", AsyncMock(return_value=MagicMock())),
            patch(f"{_PIPELINE}.update_row_tracking_after_batch", AsyncMock()),
        ):
            await pipeline._process_batch(pa_table=table, batch_index=0, row_count=1)

        staged = cast(AsyncMock, pipeline._sinks.stage_chunk).call_args.args[1]
        assert staged.column_names == expected


class TestFinalizeStagesTheWatermarkFirst:
    @pytest.mark.asyncio
    async def test_desc_watermark_is_staged_before_the_final_batch_notification(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = [MagicMock()]
        pipeline._last_incremental_field_value = None
        order: list[str] = []
        pipeline._send_final_batches = AsyncMock(side_effect=lambda *_a, **_k: order.append("send"))  # type: ignore[method-assign]

        with (
            patch(
                f"{_PIPELINE}.finalize_desc_sort_incremental_value",
                AsyncMock(side_effect=lambda *_a, **_k: order.append("stage")),
            ),
        ):
            await pipeline._finalize(row_count=1)

        assert order == ["stage", "send"]

    @pytest.mark.asyncio
    async def test_the_source_cursor_is_staged_for_the_loader_before_the_final_batch_notification(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = [MagicMock()]
        pipeline._last_incremental_field_value = None
        pipeline._s3_batch_writer = MagicMock(get_run_uuid=MagicMock(return_value="run-1"))
        payload = {"kind": "postgres_xmin", "data": {}}
        pipeline._source_cursor_manager = MagicMock(staged_payload=MagicMock(return_value=payload))
        order: list[str] = []
        schema = MagicMock()
        schema.stage_source_cursor.side_effect = lambda *_a: order.append("stage")
        pipeline._schema = schema
        pipeline._send_final_batches = AsyncMock(side_effect=lambda *_a, **_k: order.append("send"))  # type: ignore[method-assign]

        with patch(f"{_PIPELINE}.finalize_desc_sort_incremental_value", AsyncMock()):
            await pipeline._finalize(row_count=1)

        assert order == ["stage", "send"]
        schema.stage_source_cursor.assert_called_once_with("run-1", payload)
        schema.update_source_cursor.assert_not_called()


class TestDescWatermarkAcrossResumedAttempts:
    _NEWEST = datetime(2026, 1, 31, tzinfo=UTC)

    def _schema(self) -> ExternalDataSchema:
        return ExternalDataSchema(
            name="events",
            team_id=1,
            sync_type="incremental",
            sync_type_config={
                "incremental_field": "created_at",
                "incremental_field_type": IncrementalFieldType.DateTime,
            },
        )

    def _attempt(
        self,
        schema: ExternalDataSchema,
        attempt: int,
        sort_mode: str | None = "desc",
        *,
        workflow_run_id: str = "wfrun-abc",
        continued_workflow_run_id: str | None = None,
    ) -> PipelineV3:
        resource = MagicMock(
            name="events",
            primary_keys=["id"],
            partition_count=None,
            partition_size=None,
            partition_keys=["id"],
            partition_format=None,
            partition_mode="md5",
            cdc_write_mode=None,
            lanes=None,
            replace_scope=None,
            webhook_only=False,
            sort_mode=sort_mode,
        )
        manager = MagicMock(can_resume=MagicMock(return_value=attempt > 1 or continued_workflow_run_id is not None))
        with (
            patch(f"{_PIPELINE}.current_import_attempt", return_value=attempt),
            patch(f"{_PIPELINE}.current_workflow_id", return_value="wf-1"),
            patch(f"{_PIPELINE}.current_workflow_run_id", return_value=workflow_run_id),
            patch(f"{_PIPELINE}.S3BatchWriter"),
            patch(f"{_PIPELINE}.PostgresProducer"),
            patch(f"{_PIPELINE}.DeltaTableRef"),
            patch(f"{_PIPELINE}.resolve_resume_manager", return_value=manager),
        ):
            return PipelineV3(
                source_response=resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=False,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=manager,
                models=ImportJobModels(
                    job=MagicMock(team_id=1, workflow_run_id=workflow_run_id, billable=False, id="job-1"),
                    schema=schema,
                    source=MagicMock(source_type="Langfuse"),
                    table=MagicMock(),
                ),
                continued_workflow_run_id=continued_workflow_run_id,
            )

    async def _extract(
        self,
        schema: ExternalDataSchema,
        attempt: int,
        *,
        final: bool,
        sort_mode: str | None = "desc",
        page: int | None = None,
        workflow_run_id: str = "wfrun-abc",
        continued_workflow_run_id: str | None = None,
    ) -> str:
        pipeline = self._attempt(
            schema,
            attempt,
            sort_mode,
            workflow_run_id=workflow_run_id,
            continued_workflow_run_id=continued_workflow_run_id,
        )
        run_uuid = cast(str, pipeline._run_uuid)
        # Each attempt resumes on an older page than the attempt before it read.
        newest_row = self._NEWEST - timedelta(hours=10 * ((page or attempt) - 1))
        table = pa.table(
            {"created_at": pa.array([newest_row, newest_row - timedelta(hours=5)], pa.timestamp("us", tz="UTC"))}
        )
        values = await update_incremental_field_values(
            schema,
            table,
            pipeline._resource,
            pipeline._last_incremental_field_value,
            pipeline._earliest_incremental_field_value,
            _make_logger(),
            staging_run_uuid=run_uuid,
        )
        if final:
            await finalize_desc_sort_incremental_value(
                pipeline._resource, schema, values.last_value, _make_logger(), staging_run_uuid=run_uuid
            )
        return run_uuid

    @pytest.mark.parametrize(
        "attempts",
        [
            pytest.param(2, id="one_resume"),
            pytest.param(schema_models.STAGED_CURSOR_PENDING_LIMIT + 5, id="the_first_attempt_left_the_parked_list"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_completed_run_promotes_the_newest_value_of_every_attempt(self, attempts: int) -> None:
        schema = self._schema()

        with (
            patch.object(schema_models, "update_sync_type_config_keys", side_effect=_in_memory_config_update(schema)),
            patch.object(ExternalDataSchema, "refresh_from_db"),
        ):
            for attempt in range(1, attempts + 1):
                run_uuid = await self._extract(schema, attempt, final=attempt == attempts)
            assert schema.sync_type_config.get("incremental_field_last_value") is None
            assert schema.promote_staged_incremental_values(run_uuid)

        parked_run_uuids = {
            entry["run_uuid"] for entry in schema.sync_type_config.get("incremental_staged_pending", [])
        }
        first_attempt_is_parked = schema_models.attempt_run_uuid("wfrun-abc", 1) in parked_run_uuids
        assert first_attempt_is_parked == (attempts <= schema_models.STAGED_CURSOR_PENDING_LIMIT)
        oldest_row = self._NEWEST - timedelta(hours=10 * (attempts - 1) + 5)
        assert schema.sync_type_config["incremental_field_last_value"] == self._NEWEST.isoformat()
        assert schema.sync_type_config["incremental_field_earliest_value"] == oldest_row.isoformat()

    @pytest.mark.asyncio
    async def test_an_unordered_resumed_attempt_keeps_the_largest_value_of_the_run(self) -> None:
        # Attempt 2 resumes past the part of the source that held the largest value. It must start from the
        # value attempt 1 staged, or the run promotes the smaller maximum and the next run reads old rows again.
        schema = self._schema()

        with (
            patch.object(schema_models, "update_sync_type_config_keys", side_effect=_in_memory_config_update(schema)),
            patch.object(ExternalDataSchema, "refresh_from_db"),
        ):
            await self._extract(schema, 1, final=False, sort_mode=None)
            run_uuid = await self._extract(schema, 2, final=True, sort_mode=None)
            assert schema.promote_staged_incremental_values(run_uuid)

        assert schema.sync_type_config["incremental_field_last_value"] == self._NEWEST.isoformat()

    @pytest.mark.asyncio
    async def test_a_job_that_continues_an_interrupted_job_keeps_its_largest_value(self) -> None:
        schema = self._schema()

        with (
            patch.object(schema_models, "update_sync_type_config_keys", side_effect=_in_memory_config_update(schema)),
            patch.object(ExternalDataSchema, "refresh_from_db"),
        ):
            await self._extract(schema, 1, final=False, workflow_run_id="wfrun-interrupted")
            run_uuid = await self._extract(
                schema,
                1,
                final=True,
                page=2,
                workflow_run_id="wfrun-next",
                continued_workflow_run_id="wfrun-interrupted",
            )
            assert schema.promote_staged_incremental_values(run_uuid)

        assert schema.sync_type_config["incremental_field_last_value"] == self._NEWEST.isoformat()

    @pytest.mark.asyncio
    async def test_a_reset_run_promotes_the_oldest_row_it_loaded_as_the_earliest_value(self) -> None:
        # The deleted table held the same rows, so no row of the reload is older than its stored earliest value.
        oldest_row = self._NEWEST - timedelta(hours=5)
        schema = self._schema()
        schema.sync_type_config.update(
            incremental_field_last_value=self._NEWEST.isoformat(),
            incremental_field_earliest_value=oldest_row.isoformat(),
        )
        pipeline = self._attempt(schema, 1)
        pipeline._reset_pipeline = True
        pipeline._resumable_source_manager = None
        pipeline._delta_table_ref = MagicMock(is_first_sync=True, reset_table=AsyncMock())
        resource = pipeline._resource
        resource.items = MagicMock(return_value=iter([]))
        pipeline._sinks = MagicMock(clear=AsyncMock(), cdp_producer=MagicMock(should_run=AsyncMock(return_value=False)))
        table = pa.table({"created_at": pa.array([self._NEWEST, oldest_row], pa.timestamp("us", tz="UTC"))})

        with ExitStack() as stack:
            for name in (
                "reset_rows_synced_if_needed",
                "setup_row_tracking_with_billing_check",
                "persist_primary_keys",
                "handle_corrupted_delta_log",
            ):
                stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
            stack.enter_context(patch(f"{_PIPELINE}.validate_incremental_sync"))
            stack.enter_context(patch(f"{_PIPELINE}.update_sync_type_config_keys"))
            stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
            stack.enter_context(
                patch.object(
                    schema_models, "update_sync_type_config_keys", side_effect=_in_memory_config_update(schema)
                )
            )
            await pipeline.run()
            run_uuid = cast(str, pipeline._run_uuid)
            await update_incremental_field_values(
                schema,
                table,
                resource,
                pipeline._last_incremental_field_value,
                pipeline._earliest_incremental_field_value,
                _make_logger(),
                staging_run_uuid=run_uuid,
            )
            assert schema.promote_staged_incremental_values(run_uuid)

        assert schema.sync_type_config["incremental_field_last_value"] == self._NEWEST.isoformat()
        assert schema.sync_type_config["incremental_field_earliest_value"] == oldest_row.isoformat()


class TestZeroBatchRunStampsTheFullRunMarker:
    @pytest.mark.asyncio
    async def test_a_run_that_extracted_nothing_still_counts_as_a_full_run(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = []

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.update_sync_type_config_keys",
            new=MagicMock(),
        ) as update:
            await pipeline._finalize(row_count=0)

        update.assert_called_once()
        assert "last_full_run_at" in update.call_args.kwargs["updates"]
        # `last_synced_at` is the signals watermark, so only the check stamp moves.
        assert update.call_args.kwargs["extra_model_fields"] == {"last_checked_at": pipeline._job.created_at}

    @pytest.mark.asyncio
    async def test_a_run_that_extracted_nothing_stores_its_source_cursor_directly(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = []
        payload = {"kind": "postgres_xmin", "data": {}}
        pipeline._source_cursor_manager = MagicMock(staged_payload=MagicMock(return_value=payload))
        schema = MagicMock()
        pipeline._schema = schema

        with patch(f"{_PIPELINE}.update_sync_type_config_keys", new=MagicMock()):
            await pipeline._finalize(row_count=0)

        schema.update_source_cursor.assert_called_once_with(payload)
        schema.stage_source_cursor.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_bookkeeping_failure_does_not_fail_the_sync(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = []

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.update_sync_type_config_keys",
            new=MagicMock(side_effect=RuntimeError("pooler is down")),
        ):
            await pipeline._finalize(row_count=0)


@dataclass(frozen=True)
class _Cursor:
    id: str


@dataclass(frozen=True)
class _PageCursor:
    page: int


def _manager() -> ResumableSourceManager[_Cursor]:
    inputs = cast(SourceInputs, SimpleNamespace(team_id=1, job_id="job-1", logger=MagicMock()))
    return ResumableSourceManager[_Cursor](inputs, _Cursor)


def _table_source(manager: ResumableSourceManager[_Cursor], ids: list[str], stage_before_yield: bool):
    def items():
        previous = None
        for row_id in ids:
            if stage_before_yield:
                manager.save_state(_Cursor(row_id))
            elif previous is not None:
                manager.save_state(_Cursor(previous))
            yield pa.table({"id": [row_id]})
            previous = row_id

    return items


def _runnable_pipeline(manager: ResumableSourceManager[_Cursor], items) -> PipelineV3:
    pipeline = _make_pipeline()
    pipeline._resumable_source_manager = manager
    pipeline._resource = SourceResponse(name="test_table", items=items, primary_keys=["id"])
    pipeline._batcher = Batcher(MagicMock(), primary_keys=["id"])
    pipeline._schema = MagicMock(
        id="schema-1",
        source_id="source-1",
        is_incremental=False,
        is_webhook=False,
        is_append=False,
        should_use_incremental_field=False,
        table=None,
        masked_columns=None,
    )
    pipeline._process_batch = AsyncMock()  # type: ignore[method-assign]
    return pipeline


def _raise_on_second_call(exc: Exception):
    calls = {"n": 0}

    def side_effect():
        calls["n"] += 1
        if calls["n"] == 2:
            raise exc

    return side_effect


async def _run_expecting(pipeline: PipelineV3, redis: MagicMock, exc: type[BaseException]) -> None:
    with ExitStack() as stack:
        stack.enter_context(patch.object(ResumableSourceManager, "_get_redis", lambda self: nullcontext(redis)))
        for name in (
            "reset_rows_synced_if_needed",
            "setup_row_tracking_with_billing_check",
            "handle_reset_or_full_refresh",
            "handle_corrupted_delta_log",
        ):
            stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
        for name in ("validate_incremental_sync", "record_source_item_stats"):
            stack.enter_context(patch(f"{_PIPELINE}.{name}"))
        stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
        with pytest.raises(exc):
            await pipeline.run()


class _MemoryRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.on_set: Any = None

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value
        if self.on_set is not None:
            self.on_set(value)

    def get(self, key: str) -> str | None:
        return self.store.get(key)

    def exists(self, key: str) -> int:
        return int(key in self.store)

    def delete(self, key: str) -> None:
        self.store.pop(key, None)


async def _run_attempt(
    redis: Any,
    manager: ResumableSourceManager[Any],
    items: Any,
    *,
    chunk_size: int | None = None,
    shutdown_after_items: int | None = None,
    on_write: Any = None,
    id_column: str = "id",
    configure: Callable[[PipelineV3], None] | None = None,
) -> tuple[list[Any], BaseException | None]:
    pipeline = _runnable_pipeline(manager, items)
    pipeline._batcher = Batcher(MagicMock(), chunk_size=chunk_size, primary_keys=["id"])
    pipeline._finalize = AsyncMock()  # type: ignore[method-assign]
    if configure is not None:
        configure(pipeline)
    written: list[Any] = []

    async def record(pa_table: pa.Table, batch_index: int, row_count: int) -> None:
        ids = pa_table[id_column].to_pylist()
        written.extend(ids)
        if on_write is not None:
            await on_write(ids)

    pipeline._process_batch = AsyncMock(side_effect=record)  # type: ignore[method-assign]
    if shutdown_after_items is not None:
        checks = iter(range(1, shutdown_after_items + 1))

        def raise_at_the_last_check() -> None:
            if next(checks) == shutdown_after_items:
                raise WorkerShuttingDownError("id", "type", "queue", 1, "workflow", "workflow_type")

        cast(MagicMock, pipeline._shutdown_monitor).raise_if_is_worker_shutdown.side_effect = raise_at_the_last_check

    with ExitStack() as stack:
        stack.enter_context(patch.object(ResumableSourceManager, "_get_redis", lambda self: nullcontext(redis)))
        for name in (
            "reset_rows_synced_if_needed",
            "setup_row_tracking_with_billing_check",
            "handle_reset_or_full_refresh",
            "handle_corrupted_delta_log",
        ):
            stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
        for name in ("validate_incremental_sync", "record_source_item_stats"):
            stack.enter_context(patch(f"{_PIPELINE}.{name}"))
        stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
        try:
            await pipeline.run()
        except Exception as error:
            return written, error
    return written, None


async def run_attempts_until_done(
    redis: Any,
    build_items: Any,
    data_class: type,
    *,
    max_attempts: int = 4,
    on_write: Any = None,
    id_column: str = "id",
    **first_attempt: Any,
) -> list[list[Any]]:
    """Run import attempts of one job, each with a new manager, until one ends without an error."""
    attempts: list[list[Any]] = []
    for attempt in range(max_attempts):
        inputs = cast(SourceInputs, SimpleNamespace(team_id=1, job_id="job-1", logger=MagicMock()))
        manager: ResumableSourceManager[Any] = ResumableSourceManager(inputs, data_class)
        written, error = await _run_attempt(
            redis,
            manager,
            build_items(manager),
            on_write=on_write,
            id_column=id_column,
            **(first_attempt if attempt == 0 else {}),
        )
        attempts.append(written)
        if error is None:
            return attempts
    raise AssertionError(f"The import did not end in {max_attempts} attempts")


_ROWS_PER_PAGE = 3
_SOURCE_BUFFER_ROWS = 4


class _PagedServer:
    def __init__(self, pages: int, fail_on_request: int | None = None) -> None:
        self.pages = pages
        self.requests = 0
        self._fail_on_request = fail_on_request

    @property
    def row_ids(self) -> list[int]:
        return list(range(self.pages * _ROWS_PER_PAGE))

    def fetch(self, page: int) -> list[dict[str, int]]:
        self.requests += 1
        if self.requests == self._fail_on_request:
            raise RuntimeError("request failed after its retries")
        return [{"id": page * _ROWS_PER_PAGE + offset} for offset in range(_ROWS_PER_PAGE)]


def _paged_source(manager: ResumableSourceManager[_PageCursor], server: _PagedServer, shape: str):
    """A source that saves "the next page to read", in the shapes that real sources use."""

    def items():
        state = manager.load_state()
        page = state.page if state else 0
        buffer: list[dict[str, int]] = []
        while page < server.pages:
            rows = server.fetch(page)
            following = _PageCursor(page + 1)
            if shape == "save_before_yield":
                manager.save_state(following)
                yield rows
            elif shape == "save_after_yield":
                yield rows
                manager.save_state(following)
            elif shape == "save_at_page_end_with_rows_in_buffer":
                buffer.extend(rows)
                if len(buffer) >= _SOURCE_BUFFER_ROWS:
                    yield buffer
                    buffer = []
                manager.save_state(following)
            elif shape == "yield_in_page_then_save_next_page":
                for row in rows:
                    buffer.append(row)
                    if len(buffer) >= _SOURCE_BUFFER_ROWS:
                        yield buffer
                        buffer = []
                manager.save_state(following)
            elif shape == "safe_point_after_each_page":
                yield rows
                manager.save_state(following)
                manager.safe_point()
            page += 1
        if buffer:
            yield buffer

    return items


_SOURCE_SHAPES = [
    "save_before_yield",
    "save_after_yield",
    "save_at_page_end_with_rows_in_buffer",
    "yield_in_page_then_save_next_page",
    "safe_point_after_each_page",
]


class TestShouldCoalesceTables:
    @pytest.mark.parametrize(
        "resume_manager,is_webhook,is_cdc,expected",
        [
            # The case the resolved manager exists for: a resumable source class whose current run
            # reports supports_resume=False resolves to no manager, commits no cursor, and so is free
            # to coalesce. Reading the raw manager here switched coalescing off for every run of every
            # resumable class instead.
            (None, False, False, True),
            (MagicMock(), False, False, False),
            (None, True, False, False),
            (MagicMock(), True, False, False),
            # A change stream cuts its own batches at the rows the loader fills from Delta; merging
            # its small DELETE batches is what ran the loader out of memory.
            (None, False, True, False),
        ],
        ids=["no_cursor_to_commit", "commits_a_cursor", "webhook", "webhook_and_cursor", "cdc"],
    )
    def test_coalescing_is_off_when_a_yield_is_durable_or_sized_by_the_source(
        self, resume_manager, is_webhook, is_cdc, expected
    ):
        assert should_coalesce_tables(resume_manager=resume_manager, is_webhook=is_webhook, is_cdc=is_cdc) is expected


_LONG_RIDE_OUT = RideOutConfig(grace_seconds=7200.0, max_seconds=3600.0)


class TestResumeCursorCommit:
    @pytest.mark.parametrize(
        "stage_before_yield,expected_committed",
        [(True, ["a", "b"]), (False, ["a"])],
        ids=["staged_before_yield", "staged_after_yield"],
    )
    @pytest.mark.asyncio
    async def test_cursor_persisted_covers_exactly_the_staged_batches(
        self, stage_before_yield: bool, expected_committed: list[str]
    ) -> None:
        redis = MagicMock()
        manager = _manager()
        pipeline = _runnable_pipeline(manager, _table_source(manager, ["a", "b", "c"], stage_before_yield))
        shutdown = WorkerShuttingDownError("id", "type", "queue", 1, "workflow", "workflow_type")
        cast(MagicMock, pipeline._shutdown_monitor).raise_if_is_worker_shutdown.side_effect = _raise_on_second_call(
            shutdown
        )

        await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        assert cast(AsyncMock, pipeline._process_batch).await_count == 2
        assert [json.loads(call.args[1])["id"] for call in redis.set.call_args_list] == expected_committed

    @pytest.mark.parametrize(
        "chunk_size,page_count,wrapped,expected_written,expected_committed",
        [
            pytest.param(1, 3, False, [1], [{"page": 1}], id="rest_resource"),
            pytest.param(1, 3, True, [1], [], id="wrapped_rest_resource"),
            # The first page is still buffered at the hand-off. The framework staged its next-page state
            # before the yield, so the page is written and the cursor commits; a wrapper applies the
            # state only when it asks for the next page, so its rows stay unwritten and are read again.
            pytest.param(100, 3, False, [1], [{"page": 1}], id="rest_resource_with_buffered_rows"),
            pytest.param(100, 3, True, [], [], id="wrapped_rest_resource_with_buffered_rows"),
            # The last page has no next-page state, so the cursor still names it: writing it would make
            # the next attempt load it twice wherever the loader appends.
            pytest.param(100, 1, False, [], [], id="rest_resource_last_page_buffered"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_rest_source_handed_off_after_its_first_batch_resumes_without_losing_rows(
        self,
        chunk_size: int,
        page_count: int,
        wrapped: bool,
        expected_written: list[int],
        expected_committed: list[dict],
    ) -> None:
        redis = MagicMock()
        inputs = cast(SourceInputs, SimpleNamespace(team_id=1, job_id="job-1", logger=MagicMock()))
        manager = ResumableSourceManager[_PageCursor](inputs, _PageCursor)
        pages = {"/items": [[{"id": row_id}] for row_id in range(1, page_count + 1)]}

        def rest_items(state: dict | None):
            resource = rest_api_resource(
                paged_config(pages, ["items"], total_pages=page_count - 1),
                1,
                "job-1",
                None,
                resume_hook=lambda next_page: manager.save_state(_PageCursor(next_page["page"])) if next_page else None,
                initial_paginator_state=state,
            )
            return (lambda: (page for page in resource)) if wrapped else (lambda: resource)

        pipeline = _runnable_pipeline(cast(ResumableSourceManager[_Cursor], manager), rest_items(None))
        pipeline._batcher = Batcher(MagicMock(), chunk_size=chunk_size, primary_keys=["id"])
        cast(MagicMock, pipeline._shutdown_monitor).is_worker_shutdown.return_value = True
        cast(MagicMock, pipeline._shutdown_monitor).raise_if_is_worker_shutdown.side_effect = WorkerShuttingDownError(
            "id", "type", "queue", 1, "workflow", "workflow_type"
        )

        await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        written = [
            row_id
            for call in cast(AsyncMock, pipeline._process_batch).await_args_list
            for row_id in call.kwargs["pa_table"]["id"].to_pylist()
        ]
        committed = [json.loads(call.args[1]) for call in redis.set.call_args_list]
        resumed = [row["id"] for page in rest_items(committed[-1] if committed else None)() for row in page]

        assert (written, committed) == (expected_written, expected_committed)
        # A wrapped resource re-reads its last written page; the merge on the primary key absorbs it.
        assert sorted(set(written + resumed)) == list(range(1, page_count + 1))

    @pytest.mark.parametrize(
        "grace_seconds,expected_written",
        [
            # Today's behaviour: the first item after the signal hands off.
            pytest.param(0.0, ["a", "b"], id="no_grace_hands_off_at_the_signal"),
            # The run keeps writing and committing through the grace, and hands off at its end.
            pytest.param(60.0, ["a", "b", "c", "d"], id="hands_off_after_the_grace"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_handoff_after_the_shutdown_grace_resumes_after_its_last_written_batch(
        self, grace_seconds: float, expected_written: list[str]
    ) -> None:
        redis = MagicMock()
        manager = _manager()
        env = ActivityEnvironment()
        loop = asyncio.get_running_loop()
        grace_started, grace_ended = asyncio.Event(), asyncio.Event()
        monitors: list[ShutdownMonitor] = []
        ids = ["a", "b", "c", "d", "e"]

        async def grace_sleep(seconds: float) -> None:
            grace_started.set()
            await grace_ended.wait()

        async def send_the_signal() -> None:
            env.worker_shutdown()
            await (grace_started.wait() if grace_seconds else monitors[0].wait_for_worker_shutdown())

        async def end_the_grace() -> None:
            grace_ended.set()
            await monitors[0].wait_for_worker_shutdown()

        def on_the_event_loop(step: Any) -> None:
            asyncio.run_coroutine_threadsafe(step(), loop).result(timeout=5)

        def items():
            for row_id in ids:
                if row_id == "b":
                    on_the_event_loop(send_the_signal)
                if row_id == "d" and grace_seconds:
                    on_the_event_loop(end_the_grace)
                manager.save_state(_Cursor(row_id))
                yield pa.table({"id": [row_id]})

        pipeline = _runnable_pipeline(manager, items)

        async def activity_body() -> None:
            async with ShutdownMonitor(grace_seconds=grace_seconds, sleep=grace_sleep) as monitor:
                monitors.append(monitor)
                pipeline._shutdown_monitor = monitor
                await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        await env.run(activity_body)

        committed = [json.loads(call.args[1])["id"] for call in redis.set.call_args_list]
        assert _staged_ids(pipeline) == expected_written
        assert committed[-1] == expected_written[-1]
        # The next attempt reads after the committed cursor, so every row lands exactly once.
        assert expected_written + ids[ids.index(committed[-1]) + 1 :] == ids

    @pytest.mark.asyncio
    async def test_cursor_not_persisted_for_rows_the_batcher_still_holds(self) -> None:
        redis = MagicMock()
        manager = _manager()

        def items():
            yield [{"id": "a"}]
            manager.save_state(_Cursor("a"))
            yield [{"id": "b"}]
            manager.save_state(_Cursor("b"))
            yield [{"id": "c"}]

        pipeline = _runnable_pipeline(manager, items)
        shutdown = WorkerShuttingDownError("id", "type", "queue", 1, "workflow", "workflow_type")
        cast(MagicMock, pipeline._shutdown_monitor).raise_if_is_worker_shutdown.side_effect = _raise_on_second_call(
            shutdown
        )

        await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        cast(AsyncMock, pipeline._process_batch).assert_not_awaited()
        redis.set.assert_not_called()

    @pytest.mark.parametrize(
        "ride_out,seconds_per_clock_read,opted_in,wrapped,expected_batches,expected_committed",
        [
            pytest.param(_LONG_RIDE_OUT, 100.0, True, False, [[1, 2, 3]], [{"page": 2}], id="inside_the_interval"),
            # A source that yields a few rows a second fills no chunk for hours. Past the interval its
            # held rows are written, so a cursor commits while the run still reads the source, not
            # only when the source ends.
            pytest.param(
                _LONG_RIDE_OUT, 1800.0, True, False, [[1], [2], [3]], [{"page": 1}, {"page": 2}], id="past_the_interval"
            ),
            # Other sources keep full chunks, so their batch count does not change.
            pytest.param(_LONG_RIDE_OUT, 1800.0, False, False, [[1, 2, 3]], [{"page": 2}], id="not_opted_in"),
            # A wrapper applies the state only when it asks for the next page, so the cursor is behind
            # the held rows. Writing them would make a resumed attempt load them twice.
            pytest.param(_LONG_RIDE_OUT, 1800.0, True, True, [[1, 2, 3]], [{"page": 2}], id="wrapped_cursor_behind"),
            # A short grace ends the ride-out before its maximum. Half the maximum would write the first
            # page only after that deadline.
            pytest.param(
                RideOutConfig(grace_seconds=2700.0, max_seconds=3600.0),
                1000.0,
                True,
                False,
                [[1], [2], [3]],
                [{"page": 1}, {"page": 2}],
                id="short_grace_deadline",
            ),
            # A ride-out of zero must not write each page as its own batch.
            pytest.param(
                RideOutConfig(grace_seconds=7200.0, max_seconds=0.0),
                100.0,
                True,
                False,
                [[1, 2, 3]],
                [{"page": 2}],
                id="ride_out_off_keeps_the_floor",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_slow_source_writes_its_held_rows_before_the_ride_out_deadline(
        self,
        ride_out: RideOutConfig,
        seconds_per_clock_read: float,
        opted_in: bool,
        wrapped: bool,
        expected_batches: list[list[int]],
        expected_committed: list[dict],
    ) -> None:
        redis = MagicMock()
        inputs = cast(SourceInputs, SimpleNamespace(team_id=1, job_id="job-1", logger=MagicMock()))
        manager = ResumableSourceManager[_PageCursor](inputs, _PageCursor)
        pages = {"/items": [[{"id": row_id}] for row_id in (1, 2, 3)]}
        resource = rest_api_resource(
            paged_config(pages, ["items"], total_pages=2),
            1,
            "job-1",
            None,
            resume_hook=lambda next_page: manager.save_state(_PageCursor(next_page["page"])) if next_page else None,
        )
        items = (lambda: (page for page in resource)) if wrapped else (lambda: resource)
        ticks = itertools.count(step=seconds_per_clock_read)
        batches: list[list[int]] = []

        async def record_batch(ids: list[int]) -> None:
            batches.append(ids)

        def configure(pipeline: PipelineV3) -> None:
            pipeline._resource = SourceResponse(
                name="test_table", items=items, primary_keys=["id"], flushes_held_rows_on_a_timer=opted_in
            )
            pipeline._ride_out = ride_out
            pipeline._clock = lambda: float(next(ticks))
            cast(MagicMock, pipeline._shutdown_monitor).is_worker_shutdown.return_value = False

        _, error = await _run_attempt(redis, manager, items, on_write=record_batch, configure=configure)

        committed = [json.loads(call.args[1]) for call in redis.set.call_args_list]
        assert (error, batches, committed) == (None, expected_batches, expected_committed)

    @pytest.mark.asyncio
    async def test_rows_buffered_when_the_source_raises_are_staged_with_their_cursor(self) -> None:
        redis = MagicMock()
        manager = _manager()

        def items():
            manager.save_state(_Cursor("a"))
            yield [{"id": "a"}]
            raise RuntimeError("page budget")

        pipeline = _runnable_pipeline(manager, items)

        await _run_expecting(pipeline, redis, RuntimeError)

        assert cast(AsyncMock, pipeline._process_batch).await_count == 1
        assert [json.loads(call.args[1])["id"] for call in redis.set.call_args_list] == ["a"]

    @pytest.mark.parametrize("chunk_size", [2, None], ids=["writes_during_the_read", "writes_at_the_error"])
    @pytest.mark.parametrize(
        "interruption",
        [
            *[{"fail_on_request": request} for request in range(1, 6)],
            {"shutdown_after_items": 1},
            {"shutdown_after_items": 2},
            {},
        ],
        ids=lambda interruption: "_".join(f"{key}_{value}" for key, value in interruption.items()) or "none",
    )
    @pytest.mark.parametrize("shape", _SOURCE_SHAPES)
    @pytest.mark.asyncio
    async def test_an_interrupted_import_writes_every_row_and_never_commits_a_cursor_ahead_of_them(
        self, shape: str, interruption: dict[str, int], chunk_size: int | None
    ) -> None:
        server = _PagedServer(pages=5, fail_on_request=interruption.get("fail_on_request"))
        redis = _MemoryRedis()
        written_at_commit: list[tuple[int, set[int]]] = []
        written: list[int] = []

        async def on_write(ids: list[int]) -> None:
            written.extend(ids)

        redis.on_set = lambda value: written_at_commit.append((json.loads(value)["page"], set(written)))

        attempts = await run_attempts_until_done(
            redis,
            lambda manager: _paged_source(manager, server, shape),
            _PageCursor,
            chunk_size=chunk_size,
            shutdown_after_items=interruption.get("shutdown_after_items"),
            on_write=on_write,
        )
        all_written = [row_id for attempt in attempts for row_id in attempt]

        assert sorted(set(all_written)) == server.row_ids
        for page, rows_written in written_at_commit:
            assert set(range(page * _ROWS_PER_PAGE)) <= rows_written
        if not interruption:
            assert all_written == server.row_ids

    @pytest.mark.parametrize(
        "reaches_safe_point,expected_cursor,expected_second_attempt",
        [(True, 2, [6, 7, 8]), (False, 1, [3, 4, 5, 6, 7, 8])],
        ids=["safe_point_before_the_raise", "no_safe_point"],
    )
    @pytest.mark.asyncio
    async def test_a_source_that_ends_its_own_attempt_keeps_its_last_cursor_only_from_a_safe_point(
        self, reaches_safe_point: bool, expected_cursor: int, expected_second_attempt: list[int]
    ) -> None:
        server = _PagedServer(pages=3)
        redis = _MemoryRedis()
        committed: list[int] = []
        redis.on_set = lambda value: committed.append(json.loads(value)["page"])
        budgets = iter([2, 5])

        def build_items(manager: ResumableSourceManager[_PageCursor]):
            page_budget = next(budgets)

            def items():
                state = manager.load_state()
                page = state.page if state else 0
                for pages_read in range(1, page_budget + 1):
                    if page >= server.pages:
                        return
                    yield server.fetch(page)
                    page += 1
                    manager.save_state(_PageCursor(page))
                    if pages_read == page_budget:
                        if reaches_safe_point:
                            manager.safe_point()
                        raise RuntimeError("page budget")

            return items

        first, second = await run_attempts_until_done(redis, build_items, _PageCursor)

        assert first == [0, 1, 2, 3, 4, 5]
        assert committed[0] == expected_cursor
        assert second == expected_second_attempt

    @pytest.mark.asyncio
    async def test_an_empty_page_safe_point_hands_off_at_shutdown_with_its_cursor(self) -> None:
        redis = MagicMock()
        manager = _manager()

        def items():
            manager.save_state(_Cursor("a"))
            yield [{"id": "a"}]
            for page in ("b", "c"):
                manager.save_state(_Cursor(page))
                manager.safe_point()

        pipeline = _runnable_pipeline(manager, items)
        shutdown = WorkerShuttingDownError("id", "type", "queue", 1, "workflow", "workflow_type")
        cast(MagicMock, pipeline._shutdown_monitor).raise_if_is_worker_shutdown.side_effect = _raise_on_second_call(
            shutdown
        )

        await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        assert cast(AsyncMock, pipeline._process_batch).await_count == 1
        assert [json.loads(call.args[1])["id"] for call in redis.set.call_args_list] == ["b"]

    @pytest.mark.asyncio
    async def test_empty_page_safe_points_commit_the_cursor_when_nothing_is_unwritten(self) -> None:
        redis = MagicMock()
        manager = _manager()

        def items():
            for page in ("a", "b"):
                manager.save_state(_Cursor(page))
                manager.safe_point()
            yield from ()
            raise RuntimeError("page budget")

        pipeline = _runnable_pipeline(manager, items)
        pipeline._pg_producer = _recording_producer()

        with patch(f"{_SAFE_POINT}.SAFE_POINT_COMMIT_INTERVAL_SECONDS", 0):
            await _run_expecting(pipeline, redis, RuntimeError)

        cast(AsyncMock, pipeline._process_batch).assert_not_awaited()
        assert [json.loads(call.args[1])["id"] for call in redis.set.call_args_list] == ["a", "b"]


def _recording_producer(events: list[str] | None = None, *, is_resume: bool = False) -> PostgresProducer:
    """A real producer over a mocked queue connection, so the rows it inserts can be read back."""
    with patch(f"{_PRODUCER}.psycopg") as mock_psycopg:
        conn = MagicMock()
        if events is not None:
            conn.execute.side_effect = lambda *_a, **_k: events.append("insert")
        mock_psycopg.Connection.connect.return_value = conn
        producer = PostgresProducer(
            database_url="postgres://unused:unused@localhost/unused",
            team_id=1,
            job_id="job-1",
            schema_id="schema-1",
            source_id="source-1",
            resource_name="test_table",
            sync_type="full_refresh",
            run_uuid="run-1",
            logger=MagicMock(),
            is_resume=is_resume,
        )
    return producer


def _queue_rows(producer: PostgresProducer) -> list[tuple[int, bool]]:
    return [
        (call.args[1]["batch_index"], call.args[1]["is_final_batch"])
        for call in cast(MagicMock, producer._conn.execute).call_args_list
        if "INSERT INTO" in call.args[0]
    ]


class TestFinalMarkerIsTheLastDataRow:
    """The loader processes every queue row. A final marker that repeats the last data batch makes it
    read and open that batch twice, and a marker that goes missing leaves the run running forever."""

    def _staging_pipeline(self, ids: list[str], manager: ResumableSourceManager[_Cursor] | None = None) -> PipelineV3:
        pipeline = _make_pipeline()
        pipeline._pg_producer = _recording_producer()
        pipeline._resumable_source_manager = manager
        pipeline._last_incremental_field_value = None
        pipeline._batcher = Batcher(MagicMock(), primary_keys=["id"])
        pipeline._schema = MagicMock(
            id="schema-1",
            source_id="source-1",
            is_incremental=False,
            is_webhook=False,
            is_append=False,
            should_use_incremental_field=False,
            table=None,
            masked_columns=None,
        )
        pipeline._s3_batch_writer = MagicMock(
            write_batch=MagicMock(
                side_effect=lambda table, index: BatchWriteResult(
                    s3_path=f"s3://data/{index}.parquet",
                    row_count=table.num_rows,
                    byte_size=1,
                    batch_index=index,
                    timestamp_ns=0,
                )
            ),
            write_schema=MagicMock(return_value="s3://data/schema.json"),
            get_data_folder=MagicMock(return_value="s3://data"),
            get_run_uuid=MagicMock(return_value="run-1"),
        )

        def items():
            for row_id in ids:
                if manager is not None:
                    manager.save_state(_Cursor(row_id))
                yield pa.table({"id": [row_id]})

        pipeline._resource = SourceResponse(name="test_table", items=items, primary_keys=["id"])

        # Everything `_process_batch` does besides staging needs the app DB; staging is the part under test.
        async def stage_only(pa_table: pa.Table, batch_index: int, row_count: int) -> None:
            await pipeline._stage_batch(pa_table, batch_index, row_count)

        pipeline._process_batch = AsyncMock(side_effect=stage_only)  # type: ignore[method-assign]
        return pipeline

    async def _run(self, pipeline: PipelineV3, redis: MagicMock | None = None) -> None:
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(ResumableSourceManager, "_get_redis", lambda self: nullcontext(redis or MagicMock()))
            )
            for name in (
                "reset_rows_synced_if_needed",
                "setup_row_tracking_with_billing_check",
                "handle_reset_or_full_refresh",
                "handle_corrupted_delta_log",
                "finalize_desc_sort_incremental_value",
            ):
                stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
            for name in ("validate_incremental_sync", "record_source_item_stats", "update_sync_type_config_keys"):
                stack.enter_context(patch(f"{_PIPELINE}.{name}"))
            stack.enter_context(patch(f"{_PRODUCER}.BatchQueue.supersede_other_runs", return_value=0))
            stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
            await pipeline.run()

    @pytest.mark.asyncio
    async def test_a_zero_batch_continuation_finalizes_the_earlier_queue_run(self) -> None:
        pipeline = _make_pipeline()
        pipeline._continues_incremental_handoff = True
        pipeline._resumed_incremental_run_uuid = "workflow-run-a1"

        await pipeline._finalize(row_count=0)

        cast(MagicMock, pipeline._pg_producer.send_final_batch_for_resumed_run).assert_called_once_with(
            "workflow-run-a1"
        )
        assert pipeline._consumer_finalizes_this_run() is True

    @pytest.mark.parametrize(
        "ids,expected_rows",
        [
            ([], []),
            (["a"], [(0, True)]),
            (["a", "b", "c"], [(0, False), (1, False), (2, True)]),
        ],
        ids=["zero_rows", "single_batch", "three_batches"],
    )
    @pytest.mark.asyncio
    async def test_a_run_enqueues_one_row_per_batch_with_the_last_one_final(
        self, ids: list[str], expected_rows: list[tuple[int, bool]]
    ) -> None:
        pipeline = self._staging_pipeline(ids)
        producer = pipeline._pg_producer

        await self._run(pipeline)

        assert _queue_rows(producer) == expected_rows

    @pytest.mark.asyncio
    async def test_a_resumable_source_enqueues_each_row_before_its_cursor_and_ends_with_a_marker(self) -> None:
        # Every cursor commit promises that the rows before it are loadable, so each held row goes in
        # before the commit that depends on it; the run then ends the old way, with the last batch
        # repeated as the final marker.
        events: list[str] = []
        manager = _manager()
        redis = MagicMock()
        redis.set.side_effect = lambda *_a, **_k: events.append("commit")
        pipeline = self._staging_pipeline(["a", "b"], manager)
        pipeline._pg_producer = _recording_producer(events)
        producer = pipeline._pg_producer

        await self._run(pipeline, redis)

        assert events == ["insert", "commit", "insert", "commit", "insert"]
        assert _queue_rows(producer) == [(0, False), (1, False), (1, True)]

    @pytest.mark.parametrize("staged", [True, False], ids=["cursor_staged", "nothing_staged"])
    @pytest.mark.asyncio
    async def test_a_cursor_commit_releases_the_held_row_first(self, staged: bool) -> None:
        events: list[str] = []
        manager = _manager()
        if staged:
            manager.save_state(_Cursor("a"))
            manager.confirm()
        redis = MagicMock()
        redis.set.side_effect = lambda *_a, **_k: events.append("commit")
        pipeline = _make_pipeline()
        pipeline._pg_producer = _recording_producer(events)
        pipeline._resumable_source_manager = manager
        pipeline._pg_producer.hold_batch(
            BatchWriteResult(s3_path="s3://data/1.parquet", row_count=1, byte_size=1, batch_index=1, timestamp_ns=2),
            cumulative_row_count=2,
        )

        with patch.object(ResumableSourceManager, "_get_redis", lambda self: nullcontext(redis)):
            await pipeline._commit_resume_state()

        assert events == (["insert", "commit"] if staged else [])

    @pytest.mark.asyncio
    async def test_an_extraction_error_still_enqueues_the_held_row(self) -> None:
        # A failed incremental run's staged tail is drained by the loader; a row left out of the queue
        # is a parquet file nothing ever loads.
        pipeline = self._staging_pipeline(["a", "b"])
        producer = pipeline._pg_producer

        def items():
            yield pa.table({"id": ["a"]})
            raise RuntimeError("source went away")

        pipeline._resource = SourceResponse(name="test_table", items=items, primary_keys=["id"])

        with pytest.raises(RuntimeError, match="source went away"):
            await self._run(pipeline)

        assert _queue_rows(producer) == [(0, False)]


def _passthrough_pool(fn):
    async def call(*args, **kwargs):
        return fn(*args, **kwargs)

    return call


class TestLoadedPrefixCursor:
    @staticmethod
    def _pipeline(
        *,
        enabled: bool = True,
        sort_mode: str | None = "asc",
        sync_type: str = "incremental",
        reset_pipeline: bool = False,
        checkpoints_allowed: bool = True,
        can_resume: bool = False,
        own_cursor: bool = False,
        lanes: list[Any] | None = None,
        cdc_write_mode: str | None = None,
        primary_keys: list[str] | None = None,
        table_exists: bool = True,
        resumed_value: Any = None,
        external_destination_ids: list[str] | None = None,
    ) -> PipelineV3:
        schema = ExternalDataSchema(
            name="users",
            team_id=1,
            sync_type=sync_type,
            sync_type_config={"incremental_field": "n", "incremental_field_type": IncrementalFieldType.Integer},
        )
        resource = MagicMock(
            name="users",
            primary_keys=["id"] if primary_keys is None else primary_keys,
            partition_count=None,
            partition_size=None,
            partition_keys=["id"],
            partition_format=None,
            partition_mode=None,
            cdc_write_mode=cdc_write_mode,
            lanes=lanes,
            replace_scope=None,
            sort_mode=sort_mode,
            webhook_only=False,
            chunk_size=None,
            chunk_size_bytes=None,
        )
        manager = MagicMock(can_resume=MagicMock(return_value=True)) if can_resume else None
        with (
            override_settings(DATA_WAREHOUSE_IMPORT_PREFIX_WATERMARK_ENABLED=enabled),
            patch.object(ExternalDataSchema, "table", MagicMock() if table_exists else None),
            patch(f"{_PIPELINE}.current_import_attempt", return_value=1),
            patch(f"{_PIPELINE}.current_workflow_id", return_value="wf-1"),
            patch(f"{_PIPELINE}.current_workflow_run_id", return_value="wfrun-abc"),
            patch(f"{_PIPELINE}.S3BatchWriter"),
            patch(f"{_PIPELINE}.PostgresProducer"),
            patch(f"{_PIPELINE}.DeltaTableRef"),
            patch(f"{_PIPELINE}.resolve_resume_manager", return_value=manager),
            patch(
                f"{_PIPELINE}.resolve_primary_keys", return_value=primary_keys if primary_keys is not None else ["id"]
            ),
        ):
            return PipelineV3(
                source_response=resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=reset_pipeline,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=manager,
                models=ImportJobModels(
                    job=MagicMock(team_id=1, workflow_run_id="wfrun-abc", billable=False, id="job-1"),
                    schema=schema,
                    source=MagicMock(source_type="Postgres"),
                    table=None,
                    external_destination_ids=external_destination_ids or [],
                ),
                source_cursor_manager=MagicMock() if own_cursor else None,
                incremental_checkpoints_allowed=checkpoints_allowed,
                resumed_incremental_value=resumed_value,
            )

    @staticmethod
    async def _held_cursors(pipeline: PipelineV3, batches: list[list[int]]) -> list[Any]:
        row_count = 0
        for index, values in enumerate(batches):
            row_count += len(values)
            await pipeline._stage_batch(pa.table({"id": values, "n": values}), index, row_count)
        return [
            call.kwargs["loaded_prefix_cursor"]
            for call in cast(MagicMock, pipeline._pg_producer.hold_batch).call_args_list
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "batches,expected_values",
        [
            ([[1, 2, 3], [4, 5, 6]], [2, 5]),
            # Rows that hold 3 continue into batch 1, so batch 0 covers only the rows below 3.
            ([[1, 2, 3], [3, 3, 4], [4, 5, 6]], [2, 3, 5]),
            # A batch that holds only the newest value adds nothing new below it.
            ([[1, 2, 3], [3, 3], [3, 4]], [2, 2, 3]),
            ([[7, 7]], [None]),
            # A row below a value already seen proves the read is not in order, so no later batch
            # covers anything.
            ([[1, 2, 3], [2, 9], [10, 11]], [2, None, None]),
            ([[3, 1]], [None]),
        ],
    )
    async def test_each_batch_records_what_the_prefix_through_it_covers(
        self, batches: list[list[int]], expected_values: list[Any]
    ) -> None:
        cursors = await self._held_cursors(self._pipeline(), batches)

        assert [cursor and cursor["value"] for cursor in cursors] == expected_values
        assert [cursor["field"] for cursor in cursors if cursor] == ["n"] * sum(v is not None for v in expected_values)

    @pytest.mark.asyncio
    async def test_the_cursor_carries_the_rows_the_job_synced_through_the_batch(self) -> None:
        pipeline = self._pipeline()
        pipeline._job_rows_synced_through_batch = 100

        cursors = await self._held_cursors(pipeline, [[1, 2, 3], [4, 5]])

        assert [cursor["job_rows_synced"] for cursor in cursors] == [103, 105]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "values,expected",
        [
            # Storing -1.4 as -1 would skip the unread rows between them.
            ([Decimal("-1.5"), Decimal("-1.4")], None),
            ([Decimal("1.5"), Decimal("2.5")], 1),
        ],
    )
    async def test_a_decimal_value_that_rounds_above_the_loaded_rows_records_nothing(
        self, values: list[Decimal], expected: Any
    ) -> None:
        pipeline = self._pipeline()
        pipeline._schema.sync_type_config["incremental_field_type"] = IncrementalFieldType.Numeric

        await pipeline._stage_batch(pa.table({"id": [1, 2], "n": pa.array(values, pa.decimal128(5, 1))}), 0, 2)

        cursor = cast(MagicMock, pipeline._pg_producer.hold_batch).call_args.kwargs["loaded_prefix_cursor"]
        assert (cursor and cursor["value"]) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sink_gates,expected_values", [([False, False], [2, 5]), ([False, True], [None, None])])
    async def test_a_table_with_an_active_chunk_sink_records_nothing(
        self, sink_gates: list[bool], expected_values: list[Any]
    ) -> None:
        # A retry after a promotion skips rows whose staged sink files the next attempt deletes.
        pipeline = self._pipeline()
        pipeline._sinks = MagicMock(all=[MagicMock(should_run=AsyncMock(return_value=gate)) for gate in sink_gates])

        await pipeline._drop_prefix_checkpoint_for_active_sinks()
        cursors = await self._held_cursors(pipeline, [[1, 2, 3], [4, 5, 6]])

        assert [cursor and cursor["value"] for cursor in cursors] == expected_values

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "run",
        [
            {"enabled": False},
            {"sort_mode": "desc"},
            {"sort_mode": None},
            {"sync_type": "append"},
            {"sync_type": "full_refresh"},
            {"cdc_write_mode": "scd2_append"},
            {"reset_pipeline": True},
            {"checkpoints_allowed": False},
            {"can_resume": True},
            {"own_cursor": True},
            {"lanes": [MagicMock()]},
            {"primary_keys": []},
            {"table_exists": False},
            {"resumed_value": 2},
            {"external_destination_ids": ["destination-1"]},
        ],
        ids=[
            "setting_off",
            "descending",
            "unordered",
            "append",
            "full_refresh",
            "cdc",
            "reset",
            "stored_cursors_ignored",
            "resumable_source",
            "source_reads_its_own_cursor",
            "laned_source",
            "no_primary_key",
            "first_ever_sync",
            "continues_an_earlier_attempt",
            "external_destination",
        ],
    )
    async def test_a_run_that_cannot_promote_a_prefix_records_no_cursor(self, run: dict[str, Any]) -> None:
        cursors = await self._held_cursors(self._pipeline(**run), [[1, 2, 3], [4, 5, 6]])

        assert cursors == [None, None]

    @pytest.mark.asyncio
    async def test_a_run_that_rebuilds_the_table_records_no_cursor(self) -> None:
        pipeline = self._pipeline()
        pipeline._mark_first_ever_sync()

        assert await self._held_cursors(pipeline, [[1, 2, 3], [4, 5, 6]]) == [None, None]


class TestIncrementalHandoffCheckpoint:
    def _pipeline(self, items, events: list[Any], *, resumed_from: int | None = None) -> PipelineV3:
        pipeline = _make_pipeline()
        pipeline._pg_producer = _recording_producer(events)
        pipeline._batcher = Batcher(MagicMock(), primary_keys=["id"])
        pipeline._schema = MagicMock(
            id="schema-1",
            source_id="source-1",
            is_incremental=True,
            is_webhook=False,
            is_append=False,
            should_use_incremental_field=True,
            incremental_field="n",
            incremental_field_type=IncrementalFieldType.Integer,
            table=None,
        )
        pipeline._schema.stage_handoff_resume_value.side_effect = lambda run_uuid, value, owner_run_uuid=None: (
            events.append(("resume_value", value))
        )
        pipeline._s3_batch_writer = MagicMock(
            write_batch=MagicMock(
                side_effect=lambda table, index: BatchWriteResult(
                    s3_path=f"s3://data/{index}.parquet",
                    row_count=table.num_rows,
                    byte_size=1,
                    batch_index=index,
                    timestamp_ns=0,
                )
            ),
            get_run_uuid=MagicMock(return_value="run-1"),
        )
        pipeline._resource = SourceResponse(name="test_table", items=items, primary_keys=["id"])
        pipeline._handoff_checkpoint = IncrementalHandoffCheckpoint(resumed_from)
        pipeline._staged_handoff_resume_value = resumed_from
        pipeline._batch_range_reader = IncrementalBatchRangeReader(pipeline._schema)

        async def stage_and_checkpoint(pa_table: pa.Table, batch_index: int, row_count: int) -> None:
            await pipeline._stage_batch(pa_table, batch_index, row_count)
            events.append(("staged_rows", pa_table.column("n").to_pylist()))
            await pipeline._advance_handoff_checkpoint(pa_table)

        pipeline._process_batch = AsyncMock(side_effect=stage_and_checkpoint)  # type: ignore[method-assign]
        return pipeline

    async def _run(self, pipeline: PipelineV3, exc: type[BaseException]) -> None:
        with ExitStack() as stack:
            for name in (
                "reset_rows_synced_if_needed",
                "setup_row_tracking_with_billing_check",
                "handle_reset_or_full_refresh",
                "handle_corrupted_delta_log",
            ):
                stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
            for name in ("validate_incremental_sync", "record_source_item_stats"):
                stack.enter_context(patch(f"{_PIPELINE}.{name}"))
            stack.enter_context(patch(f"{_PIPELINE}.should_check_shutdown", return_value=True))
            stack.enter_context(patch(f"{_PIPELINE}.database_sync_to_async_pool", new=_passthrough_pool))
            stack.enter_context(patch(f"{_PRODUCER}.BatchQueue.supersede_other_runs", return_value=0))
            stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
            with pytest.raises(exc):
                await pipeline.run()

    def _shut_down_at_check(self, pipeline: PipelineV3, check: int) -> None:
        monitor = cast(MagicMock, pipeline._shutdown_monitor)
        calls = {"n": 0}
        shutdown = WorkerShuttingDownError("id", "type", "queue", 1, "workflow", "workflow_type")

        def is_shutdown() -> bool:
            calls["n"] += 1
            return calls["n"] >= check

        def raise_if_shutdown() -> None:
            if calls["n"] >= check:
                raise shutdown

        monitor.is_worker_shutdown.side_effect = is_shutdown
        monitor.raise_if_is_worker_shutdown.side_effect = raise_if_shutdown

    @pytest.mark.asyncio
    async def test_an_inherited_value_keeps_the_earlier_owner_until_this_attempt_queues_a_batch(self) -> None:
        # a2 inherits a1's value before extracting anything. If a2 hands off before queuing a batch
        # of its own, a3 must still finalize a1 - the run whose queue rows the value describes.
        events: list[Any] = []
        pipeline = self._pipeline(lambda: iter(()), events, resumed_from=40)
        pipeline._resumed_incremental_run_uuid = "run-0"

        stage_mock = cast(MagicMock, pipeline._schema.stage_handoff_resume_value)

        await pipeline._stage_handoff_resume_value(force=True)

        assert stage_mock.call_args.args == ("run-1", 40, "run-0")

        # Once a2 queues a batch of its own, it owns the queue rows: the owner is cleared so the
        # model defaults it to this run, even though the resume value itself has not changed yet.
        pipeline._queued_own_batch = True
        await pipeline._stage_handoff_resume_value()

        assert stage_mock.call_args.args == ("run-1", 40, None)

        # A later write from this attempt's own progress keeps the owner cleared.
        cast(IncrementalHandoffCheckpoint, pipeline._handoff_checkpoint)._resume_value = 55
        await pipeline._stage_handoff_resume_value()

        assert stage_mock.call_args.args == ("run-1", 55, None)

    @pytest.mark.asyncio
    async def test_ownership_follows_a_queue_row_only_once_it_is_actually_inserted(self) -> None:
        # The first batch an attempt holds is not inserted yet, so a crash right there must not grant
        # this attempt ownership of a queue row it does not yet have.
        pipeline = self._pipeline(lambda: iter(()), [], resumed_from=40)
        pipeline._resumed_incremental_run_uuid = "run-0"
        pipeline._pg_producer = _recording_producer(is_resume=True)

        await pipeline._stage_batch(pa.table({"id": ["a"], "n": [1]}), 0, 1)
        assert pipeline._queued_own_batch is False

        # Holding a second batch flushes the first one into the queue, so it is now this attempt's.
        await pipeline._stage_batch(pa.table({"id": ["b"], "n": [2]}), 1, 2)
        assert pipeline._queued_own_batch is True

    @pytest.mark.asyncio
    async def test_releasing_a_held_batch_also_grants_ownership(self) -> None:
        pipeline = self._pipeline(lambda: iter(()), [], resumed_from=40)
        pipeline._resumed_incremental_run_uuid = "run-0"
        pipeline._pg_producer = _recording_producer(is_resume=True)

        await pipeline._stage_batch(pa.table({"id": ["a"], "n": [1]}), 0, 1)
        assert pipeline._queued_own_batch is False

        pipeline._release_held_batches()

        assert pipeline._queued_own_batch is True

    @pytest.mark.asyncio
    async def test_a_handoff_stages_the_buffered_rows_and_then_records_where_to_continue(self) -> None:
        events: list[Any] = []

        def items():
            yield [{"id": 1, "n": 10}, {"id": 2, "n": 11}]
            yield [{"id": 3, "n": 12}]
            yield [{"id": 4, "n": 13}]

        pipeline = self._pipeline(items, events)
        self._shut_down_at_check(pipeline, check=2)

        await self._run(pipeline, WorkerShuttingDownError)

        # Neither item fills a chunk, so every row is still in the batcher at the shutdown check.
        # The queue row must exist before the value that tells the next attempt to skip its rows.
        assert events == [("staged_rows", [10, 11, 12]), "insert", ("resume_value", 11)]

    @pytest.mark.parametrize(
        "failure,expected_values",
        [
            # The source fails after three batches. The held row of the last batch is inserted on
            # the way out, so the next attempt can continue after all three.
            pytest.param("source_error", [10, 20, 29], id="every_batch_queued"),
            # The row of the last batch never reaches the queue, so its rows stay ahead of the value.
            pytest.param("held_row_not_inserted", [10, 20], id="held_batch_not_queued"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_recorded_value_never_passes_a_batch_without_a_queue_row(
        self, failure: str, expected_values: list[int]
    ) -> None:
        events: list[Any] = []

        def items():
            yield pa.table({"id": [1, 2], "n": [10, 11]})
            yield pa.table({"id": [3, 4], "n": [20, 21]})
            yield pa.table({"id": [5, 6], "n": [29, 30]})
            raise RuntimeError("source went away")

        pipeline = self._pipeline(items, events)
        cast(MagicMock, pipeline._shutdown_monitor).is_worker_shutdown.return_value = False
        if failure == "held_row_not_inserted":
            pipeline._pg_producer.release_held_batch = MagicMock(side_effect=RuntimeError("queue down"))  # type: ignore[method-assign]

        await self._run(pipeline, RuntimeError)

        assert [event[1] for event in events if event != "insert" and event[0] == "resume_value"] == expected_values

    @pytest.mark.asyncio
    async def test_a_queue_row_that_fails_to_insert_stops_the_value_from_advancing(self) -> None:
        events: list[Any] = []

        def items():
            yield pa.table({"id": [1, 2], "n": [10, 11]})
            yield pa.table({"id": [3, 4], "n": [20, 21]})
            yield pa.table({"id": [5, 6], "n": [29, 30]})

        pipeline = self._pipeline(items, events)
        cast(MagicMock, pipeline._shutdown_monitor).is_worker_shutdown.return_value = False
        inserts = {"n": 0}

        def fail_second_insert(*_args, **_kwargs) -> None:
            inserts["n"] += 1
            if inserts["n"] == 2:
                raise RuntimeError("queue down")

        cast(MagicMock, pipeline._pg_producer._conn.execute).side_effect = fail_second_insert

        await self._run(pipeline, RuntimeError)

        # Batch 1's row is the insert that failed. The value 10 covers batch 0 only, whose row exists.
        assert [event for event in events if event[0] == "resume_value"] == [("resume_value", 10)]

    @pytest.mark.asyncio
    async def test_rows_out_of_order_withdraw_the_recorded_value(self) -> None:
        events: list[Any] = []

        def items():
            yield pa.table({"id": [1, 2], "n": [10, 11]})
            yield pa.table({"id": [3, 4], "n": [20, 21]})
            yield pa.table({"id": [5, 6], "n": [5, 6]})
            raise RuntimeError("source went away")

        pipeline = self._pipeline(items, events)
        cast(MagicMock, pipeline._shutdown_monitor).is_worker_shutdown.return_value = False

        await self._run(pipeline, RuntimeError)

        assert [event[1] for event in events if event != "insert" and event[0] == "resume_value"] == [10, 20, None]

    @pytest.mark.parametrize(
        "resumed_incremental_value,expected_is_resume",
        [pytest.param(None, False, id="fresh_attempt"), pytest.param(40, True, id="continues_after_a_queued_batch")],
    )
    def test_an_attempt_that_continues_keeps_the_queue_rows_of_earlier_attempts(
        self, resumed_incremental_value: int | None, expected_is_resume: bool
    ) -> None:
        pipeline, producer_cls = self._built_pipeline(
            SourceResponse(
                name="orders",
                items=lambda: iter(()),
                primary_keys=["id"],
                sort_mode="asc",
            ),
            resumed_incremental_value,
        )

        # A fresh run replaces the queue rows of earlier attempts and overwrites on batch 0. A run that
        # reads after their rows must not, or the rows it skipped are never loaded.
        assert producer_cls.call_args.kwargs["is_resume"] is expected_is_resume
        assert pipeline._handoff_checkpoint is not None
        assert pipeline._handoff_checkpoint.resume_value == resumed_incremental_value

    @pytest.mark.parametrize("sort_mode", [pytest.param(None, id="unordered"), pytest.param("desc", id="descending")])
    def test_a_source_that_does_not_promise_ascending_order_gets_no_checkpoint(
        self, sort_mode: SortMode | None
    ) -> None:
        pipeline, _ = self._built_pipeline(
            SourceResponse(name="orders", items=lambda: iter(()), primary_keys=["id"], sort_mode=sort_mode), None
        )

        assert pipeline._handoff_checkpoint is None

    @staticmethod
    def _built_pipeline(
        resource: SourceResponse, resumed_incremental_value: int | None
    ) -> tuple[PipelineV3, MagicMock]:
        schema = MagicMock(
            id="schema-1",
            source_id="source-1",
            is_incremental=True,
            is_webhook=False,
            is_xmin=False,
            is_append=False,
            table=None,
            incremental_field="n",
            incremental_field_type=IncrementalFieldType.Integer,
            incremental_field_earliest_value=None,
        )
        with (
            patch(f"{_PIPELINE}.current_import_attempt", return_value=2),
            patch(f"{_PIPELINE}.current_workflow_id", return_value="wf-1"),
            patch(f"{_PIPELINE}.current_workflow_run_id", return_value="wfrun-abc"),
            patch(f"{_PIPELINE}.S3BatchWriter"),
            patch(f"{_PIPELINE}.PostgresProducer") as producer_cls,
            patch(f"{_PIPELINE}.DeltaTableRef"),
            patch(f"{_PIPELINE}.resolve_primary_keys", return_value=["id"]),
        ):
            pipeline: PipelineV3 = PipelineV3(
                source_response=resource,
                logger=_make_logger(),
                job_id="job-1",
                reset_pipeline=False,
                shutdown_monitor=MagicMock(),
                resumable_source_manager=None,
                models=ImportJobModels(
                    job=MagicMock(team_id=1, workflow_run_id="wfrun-abc", id="job-1", destination_ids=[]),
                    schema=schema,
                    source=MagicMock(source_type="Postgres"),
                    table=None,
                ),
                incremental_checkpoints_allowed=True,
                resumed_incremental_value=resumed_incremental_value,
            )
        return pipeline, producer_cls


class _ShutdownSwitch:
    """Stands in for `ShutdownMonitor`. A source thread can start the shutdown at an exact point."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._flag = threading.Event()
        self.seen_by_event_loop = asyncio.Event()
        self._callbacks: list[Any] = []

    def shut_down(self) -> None:
        self._flag.set()
        self._loop.call_soon_threadsafe(self._notify)

    def _notify(self) -> None:
        for callback in self._callbacks:
            callback()
        self.seen_by_event_loop.set()

    def run_on_shutdown(self, callback: Any) -> None:
        self._callbacks.append(callback)

    def is_worker_shutdown(self) -> bool:
        return self._flag.is_set()

    def seconds_since_shutdown(self) -> float | None:
        # The stopwatches of these tests are built before the shutdown, so they start on the callback.
        return None

    async def wait_for_worker_shutdown(self) -> None:
        await self.seen_by_event_loop.wait()

    def raise_if_is_worker_shutdown(self) -> None:
        if self._flag.is_set():
            raise WorkerShuttingDownError("id", "type", "queue", 1, "workflow", "workflow_type")


def _dict_redis() -> MagicMock:
    store: dict[str, str] = {}
    redis = MagicMock()
    redis.set.side_effect = lambda key, value, ex=None: store.__setitem__(key, value)
    redis.get.side_effect = store.get
    redis.exists.side_effect = lambda key: int(key in store)
    return redis


def _with_preemption(
    pipeline: PipelineV3, *, quiet_period_seconds: float = 0.0, carry_over: bool = True
) -> _ShutdownSwitch:
    switch = _ShutdownSwitch()
    pipeline._shutdown_monitor = cast(Any, switch)
    pipeline._shutdown_stopwatch = ShutdownStopwatch(cast(Any, switch))
    pipeline._preemption = PreemptionConfig(
        quiet_period_seconds=quiet_period_seconds, watermark_carry_over_enabled=carry_over
    )
    pipeline._source_resume_manager = pipeline._resumable_source_manager
    return switch


def _with_ride_out(
    pipeline: PipelineV3, clock: Any, *, max_seconds: float = 3600.0, quiet_period_seconds: float = 0.0
) -> _ShutdownSwitch:
    switch = _with_preemption(pipeline, quiet_period_seconds=quiet_period_seconds)
    pipeline._shutdown_stopwatch = ShutdownStopwatch(cast(Any, switch), clock=clock)
    pipeline._ride_out = RideOutConfig(grace_seconds=7200.0, max_seconds=max_seconds)
    pipeline._progress = DurableProgress()
    return switch


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _staged_ids(pipeline: PipelineV3) -> list[str]:
    return [
        row_id
        for call in cast(AsyncMock, pipeline._process_batch).await_args_list
        for row_id in call.kwargs["pa_table"].column("id").to_pylist()
    ]


@pytest.mark.asyncio
async def test_the_source_builds_its_items_off_the_event_loop() -> None:
    loop_thread = threading.get_ident()
    built_in: list[int] = []

    def items():
        built_in.append(threading.get_ident())
        return iter([pa.table({"id": ["a"]})])

    pipeline = _runnable_pipeline(_manager(), items)
    pipeline._finalize = AsyncMock()  # type: ignore[method-assign]
    with ExitStack() as stack:
        for name in (
            "reset_rows_synced_if_needed",
            "setup_row_tracking_with_billing_check",
            "handle_reset_or_full_refresh",
            "handle_corrupted_delta_log",
        ):
            stack.enter_context(patch(f"{_PIPELINE}.{name}", new_callable=AsyncMock))
        for name in ("validate_incremental_sync", "record_source_item_stats"):
            stack.enter_context(patch(f"{_PIPELINE}.{name}"))
        stack.enter_context(patch.object(ResumableSourceManager, "_get_redis", lambda self: nullcontext(MagicMock())))
        stack.enter_context(patch(f"{_PIPELINE}.activity")).in_activity.return_value = False
        await pipeline.run()

    assert len(built_in) == 1
    assert built_in[0] != loop_thread


class TestSourcePreemption:
    @pytest.mark.parametrize("late_write", ["commit", "clear_state"])
    @pytest.mark.asyncio
    async def test_a_source_blocked_in_a_call_is_handed_off_and_cannot_store_state_afterwards(
        self, late_write: str
    ) -> None:
        redis = MagicMock()
        manager = _manager()
        release = threading.Event()
        source_ended = threading.Event()
        seen: dict[str, Any] = {}

        def items():
            try:
                manager.save_state(_Cursor("a"))
                yield pa.table({"id": ["a"]})
                # Saved for a row that the blocked call has not returned yet.
                manager.save_state(_Cursor("b"))
                seen["daemon"] = threading.current_thread().daemon
                switch.shut_down()
                release.wait()
                try:
                    # The late thread confirms the cursor first, as `committing()` and a safe point do.
                    manager.confirm()
                    getattr(manager, late_write)()
                except BaseException as error:
                    seen["late_write_error"] = error
                    raise
            finally:
                source_ended.set()

        pipeline = _runnable_pipeline(manager, items)
        switch = _with_preemption(pipeline)

        try:
            await _run_expecting(pipeline, redis, SourcePreemptedError)
            committed_at_handoff = [json.loads(call.args[1])["id"] for call in redis.set.call_args_list]
        finally:
            release.set()
        with patch.object(ResumableSourceManager, "_get_redis", lambda self: nullcontext(redis)):
            assert await asyncio.to_thread(source_ended.wait, 5)

        assert committed_at_handoff == ["a"]
        assert isinstance(seen["late_write_error"], SourceAbandonedError)
        assert [json.loads(call.args[1])["id"] for call in redis.set.call_args_list] == ["a"]
        redis.delete.assert_not_called()
        # A thread that never returns must not keep the worker process alive.
        assert seen["daemon"] is True

    @pytest.mark.asyncio
    async def test_a_source_that_reaches_a_safe_point_in_the_quiet_period_hands_off_with_its_cursor(self) -> None:
        redis = MagicMock()
        manager = _manager()

        def items():
            manager.save_state(_Cursor("a"))
            yield pa.table({"id": ["a"]})
            manager.save_state(_Cursor("b"))
            switch.shut_down()
            manager.safe_point()

        pipeline = _runnable_pipeline(manager, items)
        switch = _with_preemption(pipeline, quiet_period_seconds=3600.0)

        await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        # A preemption leaves the staged cursor out, so the commit of `b` shows the usual hand-off.
        assert [json.loads(call.args[1])["id"] for call in redis.set.call_args_list] == ["a", "b"]

    @pytest.mark.parametrize(
        "preemption_on,resumable,expected_error",
        [
            # The source is the kind a preemption covers, so only the setting keeps the run waiting.
            pytest.param(False, True, WorkerShuttingDownError, id="setting_off"),
            pytest.param(True, False, RuntimeError, id="full_refresh_that_cannot_resume"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_pipeline_waits_for_the_source_when_it_must_not_preempt(
        self, preemption_on: bool, resumable: bool, expected_error: type[Exception]
    ) -> None:
        redis = MagicMock()
        manager = _manager()
        release = threading.Event()

        def items():
            yield pa.table({"id": ["a"]})
            switch.shut_down()
            release.wait()
            yield pa.table({"id": ["b"]})
            raise RuntimeError("end of the source")

        pipeline = _runnable_pipeline(manager, items)
        if not resumable:
            pipeline._resumable_source_manager = None
        switch = _with_preemption(pipeline)
        if not preemption_on:
            pipeline._preemption = None

        run = asyncio.ensure_future(_run_expecting(pipeline, redis, expected_error))
        try:
            await switch.seen_by_event_loop.wait()
            # A preemption needs no more than a few turns of the event loop from here.
            for _ in range(20):
                await asyncio.sleep(0)
            assert not run.done()
        finally:
            release.set()
        await run

        assert _staged_ids(pipeline) == ["a", "b"]
        if preemption_on:
            not_preempted = [
                call.kwargs["not_preempted_reason"]
                for call in cast(AsyncMock, pipeline._logger.ainfo).await_args_list
                if "not_preempted_reason" in call.kwargs
            ]
            assert not_preempted == ["non_resumable_full_refresh"]

    @pytest.mark.parametrize(
        "is_webhook,lanes,resumable,checkpoint,carry_over,young,expected",
        [
            pytest.param(False, False, True, None, False, False, (True, "resumable"), id="resumable"),
            pytest.param(False, False, False, "live", True, False, (True, "watermark_carry_over"), id="carry_over"),
            pytest.param(
                False, False, False, None, False, True, (True, "young_first_attempt"), id="young_first_attempt"
            ),
            pytest.param(
                False, False, False, "live", False, True, (True, "young_first_attempt"), id="young_without_carry_over"
            ),
            pytest.param(
                False,
                False,
                False,
                "live",
                False,
                False,
                (False, "watermark_carry_over_disabled"),
                id="carry_over_setting_off",
            ),
            # Rows arrived out of order, so the next attempt has no value to continue after.
            pytest.param(
                False, False, False, "void", True, False, (False, "no_watermark_carry_over"), id="void_checkpoint"
            ),
            pytest.param(
                False, False, False, None, True, False, (False, "non_resumable_full_refresh"), id="old_full_refresh"
            ),
            pytest.param(True, False, True, None, True, True, (False, "webhook"), id="webhook"),
            pytest.param(False, True, True, None, True, True, (False, "multiple_tables"), id="multiple_tables"),
        ],
    )
    def test_only_a_run_that_another_worker_can_continue_is_preempted(
        self,
        is_webhook: bool,
        lanes: bool,
        resumable: bool,
        checkpoint: str | None,
        carry_over: bool,
        young: bool,
        expected: tuple[bool, str],
    ) -> None:
        pipeline = _make_pipeline()
        pipeline._schema = MagicMock(is_webhook=is_webhook, should_use_incremental_field=checkpoint is not None)
        pipeline._resource = MagicMock(lanes=[MagicMock()] if lanes else None)
        pipeline._resumable_source_manager = MagicMock() if resumable else None
        pipeline._preemption = PreemptionConfig(quiet_period_seconds=60.0, watermark_carry_over_enabled=carry_over)
        if checkpoint is not None:
            pipeline._handoff_checkpoint = IncrementalHandoffCheckpoint()
            if checkpoint == "void":
                pipeline._handoff_checkpoint.observe(None)

        pipeline._shutdown_grace_seconds = 60.0

        with patch(f"{_PIPELINE}.is_young_first_attempt", return_value=young) as young_check:
            decision = pipeline._preemption_decision()

        assert (decision.eligible, decision.reason) == expected
        # The age leaves out the shutdown grace, so the grace never makes a young run old.
        assert all(call.args == (60.0,) for call in young_check.call_args_list)

    @pytest.mark.parametrize(
        "checkpoints,laned,expected_ids,expected_reason",
        [
            pytest.param(False, False, ["a", "b", "c"], "deadline", id="no_progress_rides_out_to_the_deadline"),
            pytest.param(True, False, ["a", "b"], "progress", id="progress_hands_off_at_once"),
            pytest.param(False, True, ["a", "b"], "legacy", id="laned_run_keeps_the_legacy_rule"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_run_without_durable_progress_rides_out_the_shutdown(
        self, checkpoints: bool, laned: bool, expected_ids: list[str], expected_reason: str
    ) -> None:
        redis = MagicMock()
        manager = _manager()
        clock = _FakeClock()
        wait_ended_early: list[bool] = []

        def items():
            if checkpoints:
                manager.save_state(_Cursor("a"))
            yield pa.table({"id": ["a"]})
            switch.shut_down()
            yield pa.table({"id": ["b"]})
            # A source backoff asks the same signal: during a ride-out it must run its full length.
            is_shutting_down = shutdown_signal()
            assert is_shutting_down is not None
            wait_ended_early.append(is_shutting_down())
            clock.now = 3600.0
            yield pa.table({"id": ["c"]})
            raise RuntimeError("end of the source")

        pipeline = _runnable_pipeline(manager, items)
        if laned:
            pipeline._resource.lanes = [OutputLane(name="users_cdc")]
        # A long quiet period keeps the preemptor out of it: the item loop makes the decision.
        switch = _with_ride_out(pipeline, clock, quiet_period_seconds=7200.0)

        await _run_expecting(pipeline, redis, WorkerShuttingDownError)

        assert _staged_ids(pipeline) == expected_ids
        assert pipeline._progress is not None
        assert pipeline._progress.handoff_reason == expected_reason
        assert pipeline._handoff_gate is not None
        assert pipeline._handoff_gate.rode_out is (expected_reason == "deadline")
        # Leaving at `b` comes before the source asks; a ride-out ran the wait in full.
        assert wait_ended_early == ([False] if expected_reason == "deadline" else [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "resumable,quiet_period_seconds,before_deadline,at_deadline",
        [
            # A resumable source stuck in a call: past the quiet period the gate still holds it to the cap.
            pytest.param(True, 300.0, 600.0, 3600.0, id="resumable_held_past_the_quiet_period"),
            # A run that restarts from scratch either way keeps the whole grace period, then leaves
            # instead of dying when it ends, which used to cost a retry attempt.
            pytest.param(False, 300.0, 3600.0, 6300.0, id="from_scratch_keeps_the_whole_grace"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_source_blocked_in_a_call_is_preempted_at_the_gate_deadline(
        self, resumable: bool, quiet_period_seconds: float, before_deadline: float, at_deadline: float
    ) -> None:
        redis = MagicMock()
        manager = _manager()
        release = threading.Event()
        clock = _FakeClock()

        def items():
            yield pa.table({"id": ["a"]})
            switch.shut_down()
            release.wait()
            yield pa.table({"id": ["b"]})

        pipeline = _runnable_pipeline(manager, items)
        if not resumable:
            pipeline._resumable_source_manager = None
        switch = _with_ride_out(pipeline, clock, quiet_period_seconds=quiet_period_seconds)

        with patch(f"{_PREEMPTION}.RIDE_OUT_WAIT_SLICE_SECONDS", 0.01):
            run = asyncio.ensure_future(_run_expecting(pipeline, redis, SourcePreemptedError))
            try:
                await switch.seen_by_event_loop.wait()
                clock.now = before_deadline
                for _ in range(50):
                    await asyncio.sleep(0.01)
                assert not run.done()
                clock.now = at_deadline
                await asyncio.wait_for(run, timeout=10)
            finally:
                release.set()

        assert _staged_ids(pipeline) == ["a"]
        preempted = [
            call.kwargs["preemption_reason"]
            for call in cast(AsyncMock, pipeline._logger.ainfo).await_args_list
            if call.args[0].startswith("Preempting the import")
        ]
        assert preempted == ["deadline"]
        assert pipeline._progress is not None
        assert pipeline._progress.handoff_reason == "preempted_deadline"

    @pytest.mark.parametrize("rows_reach_a_batch", [True, False], ids=["rows_staged", "rows_still_buffered"])
    @pytest.mark.asyncio
    async def test_a_preempted_resumable_run_and_its_next_attempt_stage_every_row_once(
        self, rows_reach_a_batch: bool
    ) -> None:
        ids = ["a", "b", "c", "d", "e"]
        redis = _dict_redis()
        release = threading.Event()

        def source(manager: ResumableSourceManager[_Cursor], block_before: str | None, shut_down: Any):
            def items():
                state = manager.load_state()
                for row_id in ids[ids.index(state.id) + 1 if state else 0 :]:
                    # The cursor is staged before the read of its row, so it is ahead of the yielded
                    # rows for as long as that read takes.
                    manager.save_state(_Cursor(row_id))
                    if row_id == block_before:
                        shut_down()
                        release.wait()
                    yield pa.table({"id": [row_id]}) if rows_reach_a_batch else [{"id": row_id}]
                raise RuntimeError("end of the source")

            return items

        async def attempt(block_before: str | None, expected_error: type[Exception]) -> list[str]:
            manager = _manager()
            pipeline = _runnable_pipeline(manager, lambda: iter(()))
            switch = _with_preemption(pipeline)
            pipeline._resource = SourceResponse(
                name="test_table", items=source(manager, block_before, switch.shut_down), primary_keys=["id"]
            )
            await _run_expecting(pipeline, redis, expected_error)
            return _staged_ids(pipeline)

        try:
            interrupted = await attempt("c", SourcePreemptedError)
            continued = await attempt(None, RuntimeError)
            uninterrupted = ids
        finally:
            release.set()

        assert interrupted + continued == uninterrupted

    @pytest.mark.asyncio
    async def test_a_preempted_incremental_run_stages_its_buffered_rows_and_loses_none(self) -> None:
        events: list[Any] = []
        release = threading.Event()
        rows = [{"id": 1, "n": 10}, {"id": 2, "n": 11}, {"id": 3, "n": 12}, {"id": 4, "n": 13}]

        def items():
            yield rows[:2]
            yield rows[2:3]
            switch.shut_down()
            release.wait()
            yield rows[3:]

        checkpoint_tests = TestIncrementalHandoffCheckpoint()
        pipeline = checkpoint_tests._pipeline(items, events)
        switch = _with_preemption(pipeline)

        try:
            await checkpoint_tests._run(pipeline, SourcePreemptedError)
        finally:
            release.set()

        # The same order as a hand-off at an item: the queue row exists before the value that tells
        # the next attempt to skip its rows.
        assert events == [("staged_rows", [10, 11, 12]), "insert", ("resume_value", 11)]
        # The next attempt reads the source above the recorded value. Its rows and the staged rows
        # together are the rows of an uninterrupted run, and the loader merges the overlap by key.
        staged, resume_value = events[0][1], events[-1][1]
        next_attempt = [row["n"] for row in rows if row["n"] > resume_value]
        assert sorted(set(staged) | set(next_attempt)) == [row["n"] for row in rows]


class TestPipelineRowFilters:
    @pytest.mark.asyncio
    async def test_filters_before_column_projection_and_masking_and_bills_kept_rows(self) -> None:
        pipeline = _make_pipeline()
        pipeline._uses_delta_write_column_selection = True
        pipeline._observes_schema_columns = True
        pipeline._resource = SourceResponse(name="orders", items=lambda: [], primary_keys=["id"])
        cast(MagicMock, pipeline._schema).configure_mock(
            incremental_field=None,
            should_use_incremental_field=False,
            enabled_columns=["id", "email"],
            masked_columns=["email"],
            team_id=1,
            partitioning_keys_override=None,
            partitioning_keys=None,
        )
        pipeline._pipeline_row_filters = (
            ValidatedRowFilter(column="status", operator="=", value="paid", category=ColumnTypeCategory.STRING),
        )
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None

        table = pa.table(
            {
                "id": [1, 2, 3],
                "status": ["paid", "draft", "paid"],
                "email": ["alice@example.com", "alice@example.com", "bob@example.com"],
            }
        )
        stage_batch = AsyncMock(side_effect=lambda t, _idx, _rc: t.num_rows)
        track_rows = AsyncMock()
        with (
            patch.object(pipeline, "_stage_batch", stage_batch),
            patch.object(pipeline, "_advance_handoff_checkpoint", AsyncMock()),
            patch(
                f"{_PIPELINE}.update_incremental_field_values",
                AsyncMock(return_value=MagicMock(last_value=None, earliest_value=None)),
            ),
            patch(f"{_PIPELINE}.update_row_tracking_after_batch", track_rows),
        ):
            staged_rows = await pipeline._process_batch(pa_table=table, batch_index=0, row_count=3)

        assert staged_rows == 2
        staged_table, batch_index, cumulative_rows = stage_batch.call_args.args
        assert batch_index == 0
        assert cumulative_rows == 2
        assert staged_table["id"].to_pylist() == [1, 3]
        assert "status" not in staged_table.column_names
        assert staged_table["email"].to_pylist() == [
            mask_value(1, "alice@example.com"),
            mask_value(1, "bob@example.com"),
        ]
        assert "status" in pipeline._observed_columns
        assert track_rows.call_args.args[3] == 2

    @pytest.mark.asyncio
    async def test_filtered_to_empty_batch_advances_watermark_and_skips_staging(self) -> None:
        pipeline = _make_pipeline()
        pipeline._observes_schema_columns = True
        pipeline._resource = SourceResponse(name="orders", items=lambda: [], primary_keys=["id"], sort_mode="asc")
        cast(MagicMock, pipeline._schema).configure_mock(
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Integer,
            should_use_incremental_field=True,
            enabled_columns=None,
            masked_columns=None,
            sync_type_config={"incremental_field": "updated_at"},
        )
        pipeline._pipeline_row_filters = (
            ValidatedRowFilter(column="status", operator="=", value="paid", category=ColumnTypeCategory.STRING),
        )
        pipeline._handoff_checkpoint = IncrementalHandoffCheckpoint()
        pipeline._batch_range_reader = IncrementalBatchRangeReader(pipeline._schema)
        pipeline._pg_producer = MagicMock(has_held_batch=False)
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None

        table = pa.table({"id": [1, 2], "updated_at": [100, 200], "status": ["draft", "void"]})
        stage_batch = AsyncMock()
        track_rows = AsyncMock()
        stage_handoff = AsyncMock()

        with (
            patch.object(pipeline, "_stage_batch", stage_batch),
            patch.object(pipeline, "_stage_handoff_resume_value", stage_handoff),
            patch(
                f"{_PIPELINE}.update_incremental_field_values",
                AsyncMock(return_value=MagicMock(last_value=200, earliest_value=None)),
            ) as update_inc,
            patch(f"{_PIPELINE}.update_row_tracking_after_batch", track_rows),
        ):
            staged_rows = await pipeline._process_batch(pa_table=table, batch_index=0, row_count=2)

        assert staged_rows == 0
        stage_batch.assert_not_awaited()
        track_rows.assert_not_awaited()
        cast(AsyncMock, pipeline._sinks.stage_chunk).assert_not_awaited()
        assert update_inc.call_args.args[1]["updated_at"].to_pylist() == [100, 200]
        assert pipeline._last_incremental_field_value == 200
        assert pipeline._incremental_last_value_advanced is True
        assert pipeline._handoff_checkpoint.resume_value == 100
        stage_handoff.assert_awaited_once()
        assert set(pipeline._observed_columns) == {"id", "updated_at", "status"}

    @pytest.mark.asyncio
    async def test_finalize_zero_batches_persists_moved_watermark_directly(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = []
        pipeline._continues_incremental_handoff = False
        pipeline._last_incremental_field_value = 250
        pipeline._earliest_incremental_field_value = 100
        pipeline._incremental_last_value_advanced = True
        pipeline._incremental_earliest_value_advanced = True
        pipeline._observed_columns = {"id": {"name": "id", "data_type": "int64", "is_nullable": False}}
        advance_watermarks = MagicMock(return_value=True)
        cast(MagicMock, pipeline._schema).incremental_field = "id"
        cast(MagicMock, pipeline._schema).advance_incremental_field_values = advance_watermarks

        with (
            patch.object(pipeline, "_stamp_full_run", AsyncMock()) as stamp_full_run,
            patch(f"{_PIPELINE}.commit_source_cursor", AsyncMock()) as commit_cursor,
            patch(f"{_PIPELINE}.update_sync_type_config_keys") as update_config,
        ):
            await pipeline._finalize(row_count=0)

        stamp_full_run.assert_awaited_once()
        commit_cursor.assert_awaited_once()
        assert commit_cursor.call_args.kwargs["staging_run_uuid"] is None
        update_config.assert_called_once()
        advance_watermarks.assert_called_once_with(last_value=250, earliest_value=100, expected_incremental_field="id")

    @pytest.mark.asyncio
    async def test_all_null_later_batch_preserves_previously_observed_column_type(self) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
            merge_observed_columns_into_schema_metadata,
        )

        pipeline = _make_pipeline()
        pipeline._observes_schema_columns = True
        pipeline._uses_delta_write_column_selection = False
        pipeline._resource = SourceResponse(name="orders", items=lambda: [], primary_keys=["id"])
        cast(MagicMock, pipeline._schema).configure_mock(
            incremental_field=None,
            should_use_incremental_field=False,
            enabled_columns=None,
            masked_columns=None,
        )
        pipeline._pipeline_row_filters = (
            ValidatedRowFilter(column="status", operator="=", value="paid", category=ColumnTypeCategory.STRING),
        )
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None

        first_batch = pa.table({"id": [1], "status": pa.array(["draft"], type=pa.string())})
        all_null_batch = pa.table({"id": [2], "status": pa.array([None], type=pa.null())})

        with patch(
            f"{_PIPELINE}.update_incremental_field_values",
            AsyncMock(return_value=MagicMock(last_value=None, earliest_value=None)),
        ):
            await pipeline._process_batch(pa_table=first_batch, batch_index=0, row_count=1)
            await pipeline._process_batch(pa_table=all_null_batch, batch_index=0, row_count=1)

        assert pipeline._observed_columns["status"]["data_type"] == "string"
        assert pipeline._observed_columns["status"]["is_nullable"] is True

        config: dict[str, Any] = {
            "schema_metadata": {"columns": [{"name": "status", "data_type": "string", "is_nullable": False}]}
        }
        merge_observed_columns_into_schema_metadata(
            config, [{"name": "status", "data_type": "null", "is_nullable": True}]
        )
        assert config["schema_metadata"]["columns"] == [{"name": "status", "data_type": "string", "is_nullable": True}]

    @pytest.mark.asyncio
    async def test_finalize_zero_batches_deletes_consumed_webhook_files(self) -> None:
        pipeline = _make_pipeline()
        pipeline._batch_results = []
        pipeline._continues_incremental_handoff = False
        pipeline._attempt = 2
        cast(MagicMock, pipeline._schema).is_webhook = True

        with (
            patch.object(pipeline, "_stamp_full_run", AsyncMock()),
            patch(f"{_PIPELINE}.commit_source_cursor", AsyncMock()),
            patch(f"{_PIPELINE}.delete_consumed_webhook_files", AsyncMock(return_value=3)) as delete_files,
        ):
            await pipeline._finalize(row_count=0)

        delete_files.assert_awaited_once_with(pipeline._job.team_id, str(pipeline._schema.id), str(pipeline._job.id), 2)

    @pytest.mark.asyncio
    async def test_batchless_handoff_records_empty_owner_and_finalizes_without_queue_row(self) -> None:
        pipeline = _make_pipeline()
        pipeline._handoff_checkpoint = IncrementalHandoffCheckpoint()
        cast(IncrementalHandoffCheckpoint, pipeline._handoff_checkpoint)._resume_value = 100
        pipeline._queued_own_batch = False
        pipeline._resumed_incremental_run_uuid = None
        stage_mock = MagicMock()
        cast(MagicMock, pipeline._schema).stage_handoff_resume_value = stage_mock

        await pipeline._stage_handoff_resume_value()

        assert stage_mock.call_args.args == (pipeline._s3_batch_writer.get_run_uuid(), 100, "")

        # A continuation of that batchless attempt receives owner="", value=100; if it also
        # keeps 0 rows, `_finalize` must commit the watermark directly without touching the queue.
        continuation = _make_pipeline()
        continuation._batch_results = []
        continuation._continues_incremental_handoff = True
        continuation._is_batchless_handoff = True
        continuation._resumed_incremental_run_uuid = ""
        continuation._resumed_incremental_value = 100
        continuation._incremental_last_value_advanced = False
        advance_watermarks = MagicMock(return_value=True)
        cast(MagicMock, continuation._schema).incremental_field = "id"
        cast(MagicMock, continuation._schema).advance_incremental_field_values = advance_watermarks

        with (
            patch.object(continuation, "_stamp_full_run", AsyncMock()) as stamp_full_run,
            patch(f"{_PIPELINE}.commit_source_cursor", AsyncMock()),
        ):
            await continuation._finalize(row_count=0)

        cast(MagicMock, continuation._pg_producer.send_final_batch_for_resumed_run).assert_not_called()
        assert continuation._sent_resumed_run_finalization is False
        stamp_full_run.assert_awaited_once()
        advance_watermarks.assert_called_once_with(last_value=100, earliest_value=None, expected_incremental_field="id")

    @pytest.mark.asyncio
    async def test_process_batch_rejects_row_filter_on_colliding_normalized_columns(self) -> None:
        pipeline = _make_pipeline()
        cast(MagicMock, pipeline._schema).should_use_incremental_field = False
        cast(MagicMock, pipeline._resource).preserve_column_names = False
        pipeline._pipeline_row_filters = (
            ValidatedRowFilter(column="is_public", operator="=", value=True, category=ColumnTypeCategory.BOOLEAN),
        )
        colliding_batch = pa.table({"id": [1, 2], "isPublic": [False, False], "is_public": [True, True]})

        with patch.object(pipeline, "_stage_batch", AsyncMock()) as stage_batch:
            with pytest.raises(NonRetryableException, match="is_public"):
                await pipeline._process_batch(pa_table=colliding_batch, batch_index=0, row_count=2)

        stage_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_pipeline_row_filters_omit_excluded_cursor_value_from_sync_logs(self) -> None:
        pipeline = _make_pipeline()
        cast(MagicMock, pipeline._schema).should_use_incremental_field = True
        cast(MagicMock, pipeline._schema).incremental_field = "id"
        cast(MagicMock, pipeline._schema).incremental_field_type = IncrementalFieldType.Integer
        cast(MagicMock, pipeline._schema).sync_type_config = {
            "incremental_field": "id",
            "incremental_field_type": IncrementalFieldType.Integer,
        }
        cast(MagicMock, pipeline._resource).preserve_column_names = False
        cast(MagicMock, pipeline._resource).sort_mode = "asc"
        pipeline._pipeline_row_filters = (
            ValidatedRowFilter(column="status", operator="=", value="public", category=ColumnTypeCategory.STRING),
        )
        pipeline._last_incremental_field_value = None
        pipeline._earliest_incremental_field_value = None

        secret_cursor = 987654321
        excluded_batch = pa.table({"id": [secret_cursor], "status": ["private"]})

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract.database_sync_to_async_pool",
            side_effect=lambda fn: AsyncMock(side_effect=fn),
        ):
            kept = await pipeline._process_batch(pa_table=excluded_batch, batch_index=0, row_count=1)

        assert kept == 0
        assert pipeline._last_incremental_field_value == secret_cursor
        debug_messages = [str(call.args[0]) for call in cast(AsyncMock, pipeline._logger.adebug).call_args_list]
        assert any("Updating incremental_field_last_value" in msg for msg in debug_messages)
        assert all(str(secret_cursor) not in msg for msg in debug_messages)

    @pytest.mark.asyncio
    async def test_process_batch_rejects_row_filter_on_masked_column(self) -> None:
        pipeline = _make_pipeline()
        cast(MagicMock, pipeline._schema).should_use_incremental_field = False
        cast(MagicMock, pipeline._schema).masked_columns = ["Email"]
        cast(MagicMock, pipeline._resource).preserve_column_names = False
        pipeline._pipeline_row_filters = (
            ValidatedRowFilter(
                column="email", operator="=", value="alice@example.com", category=ColumnTypeCategory.STRING
            ),
        )
        batch = pa.table({"id": [1], "email": ["alice@example.com"]})

        with patch.object(pipeline, "_stage_batch", AsyncMock()) as stage_batch:
            with pytest.raises(NonRetryableException, match="Cannot filter on masked columns"):
                await pipeline._process_batch(pa_table=batch, batch_index=0, row_count=1)

        stage_batch.assert_not_awaited()
