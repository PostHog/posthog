import time
import asyncio
import decimal
import datetime
import functools
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection
from typing import TYPE_CHECKING, Any, Generic

from django.conf import settings

import pyarrow as pa
import posthoganalytics
from structlog.types import FilteringBoundLogger
from temporalio import activity

from posthog.settings import WAREHOUSE_SOURCES_DATABASE_URL
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.activity_context import current_workflow_id, current_workflow_run_id
from posthog.temporal.common.shutdown import ShutdownMonitor, WorkerShuttingDownError
from posthog.utils import get_machine_id

from products.warehouse_sources.backend.models import DataWarehouseTable
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    attempt_run_uuid,
    process_incremental_value,
    staged_run_last_value,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.external_table_definitions import revenue_analytics_required_columns
from products.warehouse_sources.backend.temporal.data_imports.cdc.load_resolution import SCD2_APPEND_MODE
from products.warehouse_sources.backend.temporal.data_imports.import_attempt import (
    current_import_attempt,
    current_import_attempt_cause,
)
from products.warehouse_sources.backend.temporal.data_imports.metrics import (
    get_import_finished_during_shutdown_metric,
    get_shutdown_handoff_delay_metric,
)
from products.warehouse_sources.backend.temporal.data_imports.naming_convention import fold_column_name
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.extract import (
    cleanup_memory,
    commit_source_cursor,
    finalize_desc_sort_incremental_value,
    handle_corrupted_delta_log,
    handle_reset_or_full_refresh,
    is_young_first_attempt,
    persist_primary_keys,
    reset_rows_synced_if_needed,
    resets_table_before_extraction,
    resolve_primary_keys,
    setup_row_tracking_with_billing_check,
    should_check_shutdown,
    update_incremental_field_values,
    update_row_tracking_after_batch,
    validate_incremental_sync,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.preemption import (
    PreemptionConfig,
    PreemptionDecision,
    ShutdownStopwatch,
    SourcePreemptedError,
    SourcePreemptor,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.ride_out import (
    DurableProgress,
    HandoffGate,
    RideOutConfig,
    activity_execution_age_seconds,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.safe_point import (
    PipelineSafePointHandler,
    framework_cursor_covers_buffered_rows,
    source_items_are_framework_output,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    INTERNAL_COLUMN_NAMES,
    _append_debug_column_to_pyarrows_table,
    _handle_null_columns_with_definitions,
    drop_internal_columns,
    evolve_pyarrow_schema,
    merge_observed_columns_into_schema_metadata,
    normalize_column_name,
    normalize_table_column_names,
    observe_and_project_table,
    reconcile_batch_to_accumulated_schema,
    source_uses_delta_write_column_selection,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.async_iterate import (
    async_iterate,
    run_in_source_executor,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.batcher import Batcher
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.maintenance import DeltaMaintenance
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.masking import (
    mask_table_if_configured,
    raise_if_masked_key_columns,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    append_cursor_partition_keys,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.sinks import (
    PipelineSinks,
    build_pipeline_sinks,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.table_stats import record_source_item_stats
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.typings import PipelineResult
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.handoff_checkpoint import (
    IncrementalBatchRangeReader,
    IncrementalHandoffCheckpoint,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ReplaceScopeRef
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.metrics import (
    get_batches_produced_metric,
    get_pipeline_run_duration_metric,
    get_rows_extracted_metric,
    get_run_attempt_metric,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.postgres_queue.producer import (
    PostgresProducer,
    SyncTypeLiteral,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import (
    BatchWriteResult,
    S3BatchWriter,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3.writer import ParquetCompression
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.table_rebuild import TableRebuildRun
from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import SourceCursorManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import (
    ResumableSourceManager,
    resolve_resume_manager,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.safe_point import activate_safe_point
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import (
    ResumableData,
    SourceResponse,
)
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException

if TYPE_CHECKING:
    from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.import_data_sync import (
        ImportJobModels,
    )

PARQUET_COMPRESSION: ParquetCompression = "zstd"

# How long a preemption waits for a write of the source's resume state that is in progress.
SOURCE_FENCE_TIMEOUT_SECONDS = 5.0


def should_coalesce_tables(
    *, resume_manager: ResumableSourceManager[Any] | None, is_webhook: bool, is_cdc: bool = False
) -> bool:
    """Whether the batcher may merge small Arrow tables before staging a batch.

    Coalescing keeps a driver's fetch size (e.g. a SQL cursor's 10k-row Arrow tables) from becoming
    the queue's batch granularity, but it delays when a yielded table is persisted. So it has to stay
    off for sources that treat a yield as durable: the webhook path records its S3 files as consumed
    right after yielding, and a resume cursor commit assumes the write that preceded it drained every
    table yielded so far.

    Pass the *resolved* manager, never the raw one. A resumable source class whose current run cannot
    resume commits no cursor, so it is free to coalesce — and reading the raw manager here would
    switch coalescing off for every run of every such class, most of which never checkpoint.

    A change stream sizes its own batches by the rows the loader fills from the Delta table
    (`CDCSourceManager.get_items`). DELETE and TOAST-omitted rows are small here, so coalescing by
    rows and bytes would merge many such batches into one that runs the loader out of memory.
    """
    return resume_manager is None and not is_webhook and not is_cdc


# The shortest wait between timed writes. A ride-out set to zero would otherwise write every item as
# its own batch.
MIN_RESUME_FLUSH_INTERVAL_SECONDS = 5 * 60


class StagedSchemeWithoutResetError(Exception):
    """The attempt took the partition scheme of a new table, and then did not delete the old table."""


class PipelineV3(Generic[ResumableData]):
    _resource: SourceResponse
    _resource_name: str
    _job: ExternalDataJob
    _source: ExternalDataSource
    _schema: ExternalDataSchema
    _table: DataWarehouseTable | None
    _logger: FilteringBoundLogger
    _is_incremental: bool
    _reset_pipeline: bool
    _delta_table_ref: DeltaTableRef
    _resumable_source_manager: ResumableSourceManager[ResumableData] | None
    _source_cursor_manager: SourceCursorManager[Any] | None
    _internal_schema: HogQLSchema
    _sinks: PipelineSinks
    _batcher: Batcher
    _load_id: int
    _s3_batch_writer: S3BatchWriter
    _pg_producer: PostgresProducer
    _accumulated_pa_schema: pa.Schema | None
    _batch_results: list[BatchWriteResult]
    # Set only for a run that can continue from its last queued batch after an interruption.
    _handoff_checkpoint: IncrementalHandoffCheckpoint | None = None
    _batch_range_reader: IncrementalBatchRangeReader
    _staged_handoff_resume_value: Any = None
    _staged_handoff_resume_owner: str | None = None
    # True once this attempt has queued a batch of its own, rather than only inheriting the
    # resume value an earlier attempt recorded. Decides who owns the queue rows the value describes.
    _queued_own_batch: bool = False
    # True when this attempt reads the source after a value an earlier attempt of the run recorded.
    _continues_incremental_handoff: bool = False
    # The manager the source holds, also when this run cannot resume from it.
    _source_resume_manager: ResumableSourceManager[ResumableData] | None = None
    # None when the pipeline waits for the source for as long as the source takes.
    _preemption: PreemptionConfig | None = None
    _shutdown_stopwatch: ShutdownStopwatch | None = None
    # None when an import without durable progress hands off at once, as it always did.
    _ride_out: RideOutConfig | None = None
    _progress: DurableProgress | None = None
    _handoff_gate: HandoffGate | None = None
    # The grace of the run's `ShutdownMonitor`. The age checks of a hand-off leave it out.
    _shutdown_grace_seconds: float = 0.0
    _resumed_incremental_run_uuid: str | None = None
    _sent_resumed_run_finalization: bool = False
    _writes_staged_repartition_scheme: bool = False
    # Set only for a run whose batches record the watermark that each loaded prefix covers.
    _prefix_checkpoint: IncrementalHandoffCheckpoint | None = None
    _job_rows_synced_through_batch: int = 0
    _kept_rows_synced: int | None = None
    # Set once the run handed its replace scope to the loader.
    _replace_scope_ref: ReplaceScopeRef | None = None
    _revenue_analytics_protected_columns: tuple[str, ...] = ()
    _clock: Callable[[], float] = staticmethod(time.monotonic)

    def __init__(
        self,
        source_response: SourceResponse,
        logger: FilteringBoundLogger,
        job_id: str,
        reset_pipeline: bool,
        shutdown_monitor: ShutdownMonitor,
        resumable_source_manager: ResumableSourceManager[ResumableData] | None,
        *,
        models: "ImportJobModels",
        source_cursor_manager: SourceCursorManager[Any] | None = None,
        incremental_checkpoints_allowed: bool = False,
        resumed_incremental_run_uuid: str | None = None,
        resumed_incremental_value: Any = None,
        preemption: PreemptionConfig | None = None,
        kept_rows_synced: int | None = None,
        continued_workflow_run_id: str | None = None,
        continued_job_ids: tuple[str, ...] = (),
        ride_out: RideOutConfig | None = None,
        progress: DurableProgress | None = None,
        shutdown_grace_seconds: float = 0.0,
    ) -> None:
        self._resource = source_response
        self._kept_rows_synced = kept_rows_synced
        self._ride_out = ride_out
        self._progress = progress
        self._shutdown_grace_seconds = shutdown_grace_seconds
        self._source_cursor_manager = source_cursor_manager
        self._resource_name = source_response.name

        # Persisted PK (user override or earlier detection) > live-detected > `id` fallback. Keeps
        # the merge key stable across runs when live detection (e.g. Snowflake SHOW PRIMARY KEYS)
        # intermittently returns nothing.
        # A replace scope loads as appends, so a key persisted by an earlier mode must not come back.
        self._resource.primary_keys = (
            None if source_response.replace_scope is not None else resolve_primary_keys(models.schema, self._resource)
        )

        self._job = models.job
        self._reset_pipeline = reset_pipeline
        self._logger = logger
        self._load_id = time.time_ns()

        self._schema = models.schema
        self._source = models.source
        self._table = models.table
        # xmin reads deltas and upserts on the primary key, so it writes incrementally too — never
        # as a full_refresh overwrite, which would wipe earlier data on the second (delta-only) sync.
        # Same for a change stream, which only ever carries the rows that changed.
        self._is_incremental = (
            models.schema.is_incremental
            or models.schema.is_webhook
            or models.schema.is_xmin
            or source_response.cdc_write_mode is not None
        )

        self._delta_table_ref = DeltaTableRef(
            self._resource_name, self._job, self._logger, expect_missing=models.table is None
        )

        attempt = current_import_attempt()
        self._attempt = attempt
        self._run_uuid = attempt_run_uuid(self._job.workflow_run_id, attempt) if self._job.workflow_run_id else None
        self._s3_batch_writer = self._build_s3_writer(self._run_uuid)

        sync_type: SyncTypeLiteral = "full_refresh"
        if source_response.cdc_write_mode is not None:
            sync_type = "cdc"
        elif self._schema.is_incremental or self._schema.is_webhook or self._schema.is_xmin:
            sync_type = "incremental"
        elif self._schema.is_append:
            sync_type = "append"

        # The earlier attempts of this run queued every row up to the value this attempt reads after,
        # and this attempt does not extract those rows again. The queue must therefore treat it as a
        # resume: a fresh run replaces the queue rows of earlier attempts and overwrites on batch 0.
        self._continues_incremental_handoff = resumed_incremental_value is not None

        # No DWH table exists yet, so the loader appends each batch. An attempt that continues reads
        # again the queued rows that hold the newest queued value, and an append keeps both copies.
        # The loader must merge the batches of that attempt on the primary key.
        is_first_ever_sync = self._schema.table is None and not self._continues_incremental_handoff

        # SQL sources project enabled_columns in their SELECT and own schema_metadata via
        # introspection. Every other source gets the write-side drop plus observed-columns capture
        # so the column picker has a catalog.
        self._uses_delta_write_column_selection = source_uses_delta_write_column_selection(models.source.source_type)
        self._revenue_analytics_protected_columns = revenue_analytics_required_columns(
            models.source.source_type,
            models.schema.name,
            revenue_analytics_enabled=bool(getattr(models.source, "is_revenue_analytics_enabled", False)),
        )
        self._observed_columns: dict[str, dict[str, Any]] = {}
        self._column_source_names: dict[str, str] = {}
        self._run_ambiguous_storage_columns: set[str] = set()
        self._known_source_columns: set[str] = set()
        self._preferred_storage_names: dict[str, str] = {}
        self._reserved_storage_names: set[str] = set()
        config = models.schema.sync_type_config if isinstance(models.schema.sync_type_config, dict) else {}
        raw_prior_source_map = config.get("column_source_names")
        prior_source_map = (
            {k: v for k, v in raw_prior_source_map.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw_prior_source_map, dict)
            else None
        )
        raw_prior_ambiguous = config.get("ambiguous_storage_columns")
        prior_ambiguous = (
            {name for name in raw_prior_ambiguous if isinstance(name, str)}
            if isinstance(raw_prior_ambiguous, list)
            else set()
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
            canonical_source_column_names,
        )

        for col_name in canonical_source_column_names(models.schema.schema_metadata, prior_source_map, prior_ambiguous):
            if col_name.strip():
                self._known_source_columns.add(col_name)
        if prior_source_map:
            for source_name in prior_source_map.values():
                if source_name.strip():
                    self._known_source_columns.add(source_name)
        preserves_prior_rows = (
            self._is_incremental or models.schema.is_append or source_response.replace_scope is not None
        ) and not self._reset_pipeline
        if preserves_prior_rows:
            if prior_source_map:
                for storage_name, source_name in prior_source_map.items():
                    self._reserved_storage_names.add(storage_name)
                    if storage_name not in prior_ambiguous:
                        self._preferred_storage_names.setdefault(source_name, storage_name)
            self._reserved_storage_names.update(prior_ambiguous)
            for col_name in canonical_source_column_names(
                models.schema.schema_metadata, prior_source_map, prior_ambiguous
            ):
                if col_name.strip():
                    try:
                        if normalize_column_name(col_name) == col_name:
                            self._reserved_storage_names.add(col_name)
                            self._preferred_storage_names.setdefault(col_name, col_name)
                    except ValueError:
                        continue

        self._source_resume_manager = resumable_source_manager
        self._resumable_source_manager = resolve_resume_manager(resumable_source_manager, self._resource)
        if self._resumable_source_manager is not None and source_response.replace_scope is not None:
            # A resumed attempt skips the rows before its cursor, and stages no scope, so its keyless
            # batches would merge. Each attempt of a scoped run must read from the start.
            raise ValueError("A source that resumes from its own cursor cannot send a replace scope")
        self._preemption = preemption
        self._resumed_incremental_run_uuid = resumed_incremental_run_uuid
        self._sent_resumed_run_finalization = False
        is_resume = self._continues_incremental_handoff or (
            self._resumable_source_manager is not None and self._resumable_source_manager.can_resume()
        )
        if incremental_checkpoints_allowed and self._tracks_handoff_checkpoint(source_response, reset_pipeline):
            self._handoff_checkpoint = IncrementalHandoffCheckpoint(resumed_incremental_value)
            self._batch_range_reader = IncrementalBatchRangeReader(self._schema)
        # A continuing attempt or a source with its own cursor does not read from the watermark, and
        # a first sync appends, so the loaded batches of such a run say nothing about the watermark.
        # A file destination publishes the batches of a run only when the run completes, so a loaded
        # warehouse prefix does not prove that an external destination has the rows.
        if (
            settings.DATA_WAREHOUSE_IMPORT_PREFIX_WATERMARK_ENABLED
            and incremental_checkpoints_allowed
            and self._tracks_handoff_checkpoint(source_response, reset_pipeline)
            and not is_resume
            and source_cursor_manager is None
            and self._resource.primary_keys
            and not is_first_ever_sync
            and not models.external_destination_ids
        ):
            self._prefix_checkpoint = IncrementalHandoffCheckpoint()
            self._batch_range_reader = IncrementalBatchRangeReader(self._schema)

        # A queued repartition target is the scheme of the table when this attempt deletes the table
        # and loads it again. The reset then stages that target (see `handle_reset_or_full_refresh`),
        # so no rewrite of the old table is necessary.
        replaces_table = attempt <= 1 and resets_table_before_extraction(
            reset_pipeline, is_resume, self._schema, self._resource.webhook_only, self._keeps_table_on_reset()
        )
        staged_scheme = self._schema.pending_scheme_for_table_replacement if replaces_table else None
        self._writes_staged_repartition_scheme = staged_scheme is not None
        if staged_scheme is not None:
            partition_count = staged_scheme.get("partition_count") or self._resource.partition_count
            partition_size = staged_scheme.get("partition_size") or self._resource.partition_size
            partition_keys = staged_scheme["partition_keys"]
            partition_format = (
                staged_scheme.get("partition_format")
                or self._schema.partition_format
                or self._resource.partition_format
            )
            partition_mode = staged_scheme.get("partition_mode") or self._resource.partition_mode
        else:
            # Operator-pinned overrides (admin repartition action) win over the auto-detected
            # persisted value and the source-computed value. See setup_partitioning in the v2
            # pipeline for the same precedence and rationale.
            partition_count = (
                self._schema.partition_count_override or self._schema.partition_count or self._resource.partition_count
            )
            partition_size = (
                self._schema.partition_size_override or self._schema.partition_size or self._resource.partition_size
            )
            partition_keys = (
                self._schema.partitioning_keys_override
                or self._schema.partitioning_keys
                or self._resource.partition_keys
                or self._resource.primary_keys
            )
            partition_format = self._schema.partition_format or self._resource.partition_format
            partition_mode = (
                self._schema.partition_mode_override or self._schema.partition_mode or self._resource.partition_mode
            )
            # The reset clears the saved layout only after this point, so a table that this attempt
            # replaces must not inherit the mode of the table it deletes.
            saved_mode = None if replaces_table else self._schema.partition_mode
            if not (self._schema.partition_mode_override or saved_mode or self._resource.partition_mode):
                cursor_keys = append_cursor_partition_keys(self._schema, table_is_replaced=replaces_table)
                if cursor_keys:
                    partition_keys, partition_mode = cursor_keys, "datetime"

        # Resolved in `_get_models`, not here: the pipeline is built inside an async activity,
        # so the query that tells the warehouse from an external destination cannot run here.
        self._external_destination_ids: list[str] = list(models.external_destination_ids)
        raw_mask_gen = (
            models.schema.sync_type_config.get("mask_rebuild_generation")
            if isinstance(models.schema.sync_type_config, dict)
            else None
        )
        self._mask_rebuild_generation: int | None = (
            raw_mask_gen if isinstance(raw_mask_gen, int) and not isinstance(raw_mask_gen, bool) else None
        )
        raw_selection_gen = (
            models.schema.sync_type_config.get("column_selection_generation")
            if isinstance(models.schema.sync_type_config, dict)
            else None
        )
        self._column_selection_generation: int | None = (
            raw_selection_gen
            if isinstance(raw_selection_gen, int) and not isinstance(raw_selection_gen, bool)
            else None
        )

        self._producer_kwargs: dict[str, Any] = {
            "sync_type": sync_type,
            "is_resume": is_resume,
            "partition_count": partition_count,
            "partition_size": partition_size,
            "partition_keys": partition_keys,
            "partition_format": partition_format,
            "partition_mode": partition_mode,
            "is_first_ever_sync": is_first_ever_sync,
            "continued_job_ids": list(continued_job_ids),
            "mask_rebuild_generation": self._mask_rebuild_generation,
            "column_selection_generation": self._column_selection_generation,
        }
        self._pg_producer = self._build_producer(
            self._s3_batch_writer, resource_name=self._resource_name, cdc_write_mode=self._resource.cdc_write_mode
        )

        # A source can shrink the batcher chunk (e.g. document sources with large rows) so the
        # source->Arrow conversion doesn't materialise an oversized table; None falls back to defaults.
        self._batcher = Batcher(
            self._logger,
            chunk_size=source_response.chunk_size,
            chunk_size_bytes=source_response.chunk_size_bytes,
            source_type=self._source.source_type if self._source else None,
            team_id=self._job.team_id,
            schema_name=self._schema.name,
            coalesce_tables=should_coalesce_tables(
                resume_manager=self._resumable_source_manager,
                is_webhook=self._schema.is_webhook,
                is_cdc=sync_type == "cdc",
            ),
            primary_keys=self._resource.primary_keys,
            masked_columns=self._schema.masked_columns,
        )
        self._internal_schema = HogQLSchema()
        self._sinks = build_pipeline_sinks(
            team_id=self._job.team_id,
            schema_id=self._schema.id,
            job_id=job_id,
            logger=self._logger,
            is_incremental=self._is_incremental,
        )
        self._accumulated_pa_schema = None
        self._batch_results = []
        self._shutdown_monitor = shutdown_monitor
        self._shutdown_stopwatch = ShutdownStopwatch(shutdown_monitor)
        self._last_incremental_field_value: Any = None
        if is_resume and source_response.sort_mode != "asc":
            # A resumed attempt of a descending or unordered source can skip the rows that held the newest
            # value of the earlier attempts of this run. Without their newest value, the run promotes the
            # largest value of its own rows as the watermark, and the next run reads every newer row again.
            # `models.schema` is loaded when this attempt starts, so it holds what the earlier attempts staged.
            staged_config = models.schema.sync_type_config or {}
            self._last_incremental_field_value = staged_run_last_value(staged_config, self._job.workflow_run_id)
            if self._last_incremental_field_value is None and continued_workflow_run_id is not None:
                # The first attempt of a job that continues the cursor of an interrupted job has the same
                # gap: the interrupted run read the newest rows. A later attempt of this run staged that
                # value again, so the lookup above finds it.
                self._last_incremental_field_value = staged_run_last_value(staged_config, continued_workflow_run_id)
            if self._last_incremental_field_value is None and self._schema.should_use_incremental_field:
                self._logger.warning(
                    "V3 Pipeline: Resumed non-ascending extract found no staged last value of this run",
                    workflow_run_id=self._job.workflow_run_id,
                )
        self._earliest_incremental_field_value: Any = process_incremental_value(
            models.schema.incremental_field_earliest_value, models.schema.incremental_field_type
        )

    def _tracks_handoff_checkpoint(self, source_response: SourceResponse, reset_pipeline: bool) -> bool:
        """Whether a later attempt of this run can continue from the batches this attempt queues.

        The source must promise ascending order, and nothing else may own the restart point: a
        source that resumes from its own cursor reads that cursor, and a reset reloads the table.
        A run that writes several tables keeps one queue per table, which one value cannot cover.
        A replace scope makes each attempt delete every file it reads again, so it must read from the start.
        """
        return (
            self._schema.is_incremental
            and bool(self._schema.incremental_field)
            and source_response.sort_mode == "asc"
            and not reset_pipeline
            and self._resumable_source_manager is None
            and not source_response.lanes
            and source_response.cdc_write_mode is None
            and source_response.replace_scope is None
            and self._run_uuid is not None
        )

    # The seams below are where a run that writes several tables from one read plugs in (see
    # `lanes.py`). Each default is exactly what a single-table run has always done.

    def _build_s3_writer(self, run_uuid: str | None) -> S3BatchWriter:
        return S3BatchWriter(self._logger, self._job, str(self._schema.id), run_uuid, compression=PARQUET_COMPRESSION)

    def _producer_args(
        self, s3_batch_writer: S3BatchWriter, *, resource_name: str, cdc_write_mode: str | None
    ) -> dict[str, Any]:
        return {
            "database_url": WAREHOUSE_SOURCES_DATABASE_URL,
            "team_id": self._job.team_id,
            "job_id": str(self._job.id),
            "schema_id": str(self._schema.id),
            "source_id": str(self._schema.source_id),
            "resource_name": resource_name,
            "source_type": self._source.source_type if self._source else None,
            "run_uuid": s3_batch_writer.get_run_uuid(),
            "logger": self._logger,
            "primary_keys": self._resource.primary_keys,
            "cdc_write_mode": cdc_write_mode,
            "workflow_id": current_workflow_id(),
            "workflow_run_id": current_workflow_run_id(),
            # Snapshotted on the job when the run started. Empty for every run before
            # destinations, and every run of a team the flag is off for.
            "destination_ids": list(self._job.destination_ids or []),
            "external_destination_ids": list(self._external_destination_ids),
            **self._producer_kwargs,
        }

    def _build_producer(
        self, s3_batch_writer: S3BatchWriter, *, resource_name: str, cdc_write_mode: str | None
    ) -> PostgresProducer:
        return PostgresProducer(
            **self._producer_args(s3_batch_writer, resource_name=resource_name, cdc_write_mode=cdc_write_mode)
        )

    async def _stage_batch(self, pa_table: pa.Table, batch_index: int, row_count: int) -> int:
        """Write the batch and tell the queue. Returns the rows to count towards usage."""
        batch_result = await asyncio.to_thread(self._s3_batch_writer.write_batch, pa_table, batch_index)
        self._batch_results.append(batch_result)

        # `hold_batch` only inserts the batch this attempt is already holding, not the one it is
        # about to hold. A row from this attempt exists in the queue only once this call flushes one.
        flushes_a_held_batch = self._pg_producer.has_held_batch
        loaded_prefix_cursor = self._loaded_prefix_cursor(pa_table)
        try:
            self._pg_producer.hold_batch(
                batch_result, cumulative_row_count=row_count, loaded_prefix_cursor=loaded_prefix_cursor
            )
        except Exception:
            # The insert that failed belongs to the batch before this one. The checkpoint already
            # counts that batch, so no later value of it is safe. The value staged earlier stays valid.
            self._handoff_checkpoint = None
            raise
        if flushes_a_held_batch:
            # This attempt now owns an inserted queue row, so any resume value it stages from here
            # describes rows it holds, not rows an earlier attempt queued.
            self._queued_own_batch = True
        return pa_table.num_rows

    def _loaded_prefix_cursor(self, pa_table: pa.Table) -> dict[str, Any] | None:
        """The watermark that this batch and every earlier batch of the run cover once loaded.

        The value is below the newest value seen so far, because rows that hold the newest value can
        still be in the next batch. A batch out of ascending order voids it for the rest of the run.
        """
        self._job_rows_synced_through_batch += pa_table.num_rows
        checkpoint = self._prefix_checkpoint
        if checkpoint is None or not self._schema.incremental_field:
            return None
        if pa_table.num_rows > 0:
            checkpoint.observe(self._batch_range_reader.read(pa_table))
        value = checkpoint.resume_value
        if value is None:
            return None
        serialized = self._schema.serialize_incremental_value(value)
        if isinstance(value, decimal.Decimal) and isinstance(serialized, int | float) and serialized > value:
            # Numeric values are stored as integers, so a negative decimal rounds up, past rows the
            # run has not read. Record nothing rather than a value above the loaded rows.
            return None
        return {
            "field": self._schema.incremental_field,
            "value": serialized,
            "job_rows_synced": self._job_rows_synced_through_batch,
        }

    async def _drop_prefix_checkpoint_for_active_sinks(self) -> None:
        """Stop recording prefix values for a table that has an active chunk sink.

        A retry after a prefix promotion skips rows that this job already staged for a sink, and
        clearing the sinks at the start of an attempt deletes those staged files. The skipped rows
        would never reach the sink, so such a table keeps its watermark until the run completes.
        """
        if self._prefix_checkpoint is not None and any([await sink.should_run() for sink in self._sinks.all]):
            self._prefix_checkpoint = None

    def _total_batches(self) -> int:
        return len(self._batch_results)

    def _consumer_finalizes_this_run(self) -> bool:
        """Whether the load consumer will finalize THIS job, so the workflow must not."""
        return self._total_batches() > 0 or self._sent_resumed_run_finalization

    async def _send_final_batches(self, total_batches: int, row_count: int) -> str | None:
        schema_path = await asyncio.to_thread(self._s3_batch_writer.write_schema)

        self._pg_producer.send_final_batch(
            self._batch_results[-1],
            total_batches=total_batches,
            total_rows=row_count,
            data_folder=self._s3_batch_writer.get_data_folder(),
            schema_path=schema_path,
        )
        return schema_path

    def _release_held_batches(self) -> None:
        """Put every held queue row into the queue now, as a non-final row."""
        if self._pg_producer.release_held_batch():
            # The row this attempt was holding is inserted now, so it owns a queue row of its own.
            self._queued_own_batch = True

    def _mark_first_ever_sync(self) -> None:
        self._pg_producer.is_first_ever_sync = True
        self._prefix_checkpoint = None

    async def _stage_replace_scope(self, sync_type: SyncTypeLiteral) -> None:
        """Hand the source's replace scope to the loader, before the first batch is queued.

        Not called for a first sync or a reset: the table starts empty, so no row needs to go.
        """
        scope = self._resource.replace_scope
        if scope is None:
            return
        if sync_type != "incremental" or self._resource.lanes:
            await self._logger.awarning("V3 Pipeline: Ignoring a replace scope on a run that does not merge one table")
            return
        manifest_path = await asyncio.to_thread(self._s3_batch_writer.write_replace_scope, scope)
        self._replace_scope_ref = ReplaceScopeRef(column=scope.column, manifest_path=manifest_path)
        self._pg_producer.replace_scope = self._replace_scope_ref

    async def _stage_empty_replace_scope_batch(self, scope: ReplaceScopeRef) -> None:
        """Queue one batch with no rows, so a scope that only removes rows still reaches the loader."""
        await self._stage_batch(pa.table({scope.column: pa.array([], pa.string())}), batch_index=0, row_count=0)

    async def _record_table_rebuild(self, run_uuid: str) -> None:
        """Record that this attempt loads the table from empty (see `TableRebuildRun`).

        A failure only costs speed: a later attempt of the run then merges each batch.
        """
        try:
            await database_sync_to_async_pool(TableRebuildRun.record)(self._schema, run_uuid)
        except Exception:
            await self._logger.aexception("V3 Pipeline: Failed to record the table rebuild")

    def _keeps_table_on_reset(self) -> bool:
        return False

    async def _clear_history_staging(self) -> None:
        """Drop the rows a history lane staged before a reset. Only a laned run has history lanes."""
        return None

    def _maintains_companion_table(self) -> bool:
        """Whether this run's own table is a `_cdc` history table, keyed under its own watermark.

        Read off the resource rather than the lanes: a `cdc_only` run that stands down for
        in-flight batches declares no lanes and runs this base class, and its table is the
        history table all the same.
        """
        return self._resource.cdc_write_mode == SCD2_APPEND_MODE

    async def _first_batch_restores_table(self, should_resume: bool) -> bool:
        """Whether the loader restores the table to undo an unfinished append run before this attempt loads.

        The restore undoes a pre-write compaction too, so the compaction is wasted work that also makes the
        restore commit larger. A pre-write vacuum can delete files that the restore needs, once they were
        removed longer ago than `VACUUM_RETENTION`, and a failed restore leaves the unfinished run's rows in
        the table. The post-load pass of a run that completes maintains the table instead.
        """
        if should_resume or self._run_uuid is None or self._pg_producer.sync_type != "append":
            return False
        # Deferred: the `load` package imports the load processor, which imports the facade that imports this module.
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.append_rollback import (  # noqa: PLC0415
            UnfinishedAppendRuns,
        )

        append_runs = UnfinishedAppendRuns(self._schema, self._delta_table_ref)
        try:
            return await database_sync_to_async_pool(append_runs.restores_before_first_batch)(self._run_uuid)
        except Exception:
            # Pre-write maintenance never fails an attempt, so a failed read must not either.
            await self._logger.awarning("V3 Pipeline: Could not check for a pending append restore", exc_info=True)
            return False

    def _close_producers(self) -> None:
        self._pg_producer.close()

    def _activate_safe_point(self, items: Any) -> contextlib.ExitStack:
        scope = contextlib.ExitStack()
        if self._resumable_source_manager is not None:
            handler = PipelineSafePointHandler(
                raise_if_should_hand_off=self._open_handoff_gate().raise_if_should_hand_off,
                resumable_source_manager=self._resumable_source_manager,
                has_unwritten_rows=lambda: (
                    self._batcher.should_yield(include_incomplete_chunk=True) or self._pg_producer.has_held_batch
                ),
            )
            # The gate, not the raw signal: a source wait that ended early during a ride-out would
            # skip every backoff and Retry-After for as long as the gate keeps the run here.
            scope.enter_context(
                activate_safe_point(
                    handler,
                    covers_framework_checkpoints=source_items_are_framework_output(items),
                    is_shutting_down=self._open_handoff_gate().should_hand_off_now,
                )
            )
        return scope

    def _preemption_decision(self) -> PreemptionDecision:
        """Whether another worker can continue this run from now without losing or duplicating rows."""
        if self._schema.is_webhook:
            # The webhook files stay in S3 until the job completes, so a continuing worker would list
            # them again and queue every row that this worker already queued.
            return PreemptionDecision(eligible=False, reason="webhook")
        if self._resource.lanes:
            return PreemptionDecision(eligible=False, reason="multiple_tables")
        if self._resumable_source_manager is not None:
            return PreemptionDecision(eligible=True, reason="resumable")
        checkpoint = self._handoff_checkpoint
        carry_over_enabled = self._preemption is not None and self._preemption.watermark_carry_over_enabled
        if checkpoint is not None and not checkpoint.is_void and carry_over_enabled:
            return PreemptionDecision(eligible=True, reason="watermark_carry_over")
        if is_young_first_attempt(self._shutdown_grace_seconds):
            return PreemptionDecision(eligible=True, reason="young_first_attempt")
        if checkpoint is not None and not checkpoint.is_void:
            return PreemptionDecision(
                eligible=False, reason="watermark_carry_over_disabled", restarts_from_scratch=True
            )
        if self._schema.should_use_incremental_field:
            return PreemptionDecision(eligible=False, reason="no_watermark_carry_over", restarts_from_scratch=True)
        return PreemptionDecision(eligible=False, reason="non_resumable_full_refresh", restarts_from_scratch=True)

    async def _fence_abandoned_source(self) -> bool:
        if self._source_resume_manager is None:
            return True
        return await asyncio.to_thread(self._source_resume_manager.revoke_writes, SOURCE_FENCE_TIMEOUT_SECONDS)

    def _open_handoff_gate(self) -> HandoffGate:
        """Build the gate once per run, from the monitor and stopwatch the run has at that point."""
        if self._handoff_gate is not None:
            return self._handoff_gate
        if self._progress is None:
            self._progress = DurableProgress()
        if self._shutdown_stopwatch is None:
            self._shutdown_stopwatch = ShutdownStopwatch(self._shutdown_monitor)
        progress = self._progress
        if self._resumable_source_manager is not None:
            self._resumable_source_manager.on_commit(lambda: progress.mark("resume_commit"))
        self._handoff_gate = HandoffGate(
            shutdown_monitor=self._shutdown_monitor,
            stopwatch=self._shutdown_stopwatch,
            progress=progress,
            # A hand-off retires a laned run's companion jobs, so that run keeps the legacy rule.
            config=None if self._resource.lanes else self._ride_out,
            legacy_wants_handoff=lambda: should_check_shutdown(
                self._schema,
                self._resource,
                self._reset_pipeline,
                self._resumable_source_manager is not None,
                shutdown_grace_seconds=self._shutdown_grace_seconds,
            ),
            restarts_from_scratch=self._restarts_from_scratch,
            logger=self._logger,
            execution_age_seconds=functools.partial(
                activity_execution_age_seconds, shutdown_grace_seconds=self._shutdown_grace_seconds
            ),
        )
        return self._handoff_gate

    def _restarts_from_scratch(self) -> bool:
        return self._preemption_decision().restarts_from_scratch

    def _source_items(self, items: Any, source_type: str) -> AsyncIterator[Any]:
        if self._preemption is None or self._shutdown_stopwatch is None:
            return async_iterate(items)
        return SourcePreemptor(
            config=self._preemption,
            shutdown_monitor=self._shutdown_monitor,
            stopwatch=self._shutdown_stopwatch,
            decide=self._preemption_decision,
            fence_source=self._fence_abandoned_source,
            source_type=source_type,
            logger=self._logger,
            gate=self._open_handoff_gate(),
        ).iterate(items)

    def _record_handoff_delay(self, error: WorkerShuttingDownError, source_type: str) -> None:
        if self._shutdown_stopwatch is None or not activity.in_activity():
            return
        delay = self._shutdown_stopwatch.elapsed_seconds()
        if delay is not None:
            mode = "preempted" if isinstance(error, SourcePreemptedError) else "cooperative"
            reason = (self._progress.handoff_reason if self._progress is not None else None) or "unknown"
            get_shutdown_handoff_delay_metric(source_type, mode, reason).record(delay)

    async def _commit_resume_state(self) -> None:
        if self._resumable_source_manager is None:
            return
        if self._resumable_source_manager.has_staged_state():
            # The cursor about to commit says every row yielded before it is loadable. A batch whose
            # queue row is still held is not, so a crash between the commit and the next insert
            # would resume past rows the loader never hears about.
            self._release_held_batches()
        await asyncio.to_thread(self._resumable_source_manager.commit)

    def _resume_flush_interval_seconds(self) -> float:
        """How long a run that sets `SourceResponse.flushes_held_rows_on_a_timer` holds rows before it writes them.

        Half the ride-out deadline of this run, so a run that rides out a worker shutdown writes, and so
        commits its cursor, before that deadline.
        """
        if self._ride_out is not None:
            deadline = self._ride_out.deadline_seconds_after_shutdown(restarts_from_scratch=False)
        else:
            deadline = settings.DATA_WAREHOUSE_IMPORT_RIDE_OUT_MAX_SECONDS
        return max(deadline / 2, MIN_RESUME_FLUSH_INTERVAL_SECONDS)

    def _resume_flush_due(self, last_write_at: float, items: Any) -> bool:
        """Whether the run should write the rows it holds so that the confirmed cursor can commit.

        Only when that cursor covers every held row. A cursor behind them would make the next attempt
        read the written rows again, and a full refresh appends them a second time.
        """
        manager = self._resumable_source_manager
        return (
            self._resource.flushes_held_rows_on_a_timer
            and manager is not None
            and manager.has_staged_state()
            and framework_cursor_covers_buffered_rows(items)
            and self._clock() - last_write_at >= self._resume_flush_interval_seconds()
        )

    def _confirm_resume_state(self) -> None:
        """Make the cursors the source saved so far ready to commit.

        Call it only while the source cannot hold a row that those cursors skip: it is suspended at
        the `yield` of an item, or it has ended.
        """
        if self._resumable_source_manager is not None:
            self._resumable_source_manager.confirm()

    async def _stage_handoff_resume_value(self, *, force: bool = False) -> None:
        """Persist the checkpoint's value. Call it only when every observed batch has its queue row.

        Until this attempt queues a batch of its own, the value is still inherited from an earlier
        attempt and describes rows that attempt's queue holds. The owner recorded alongside it
        stays that earlier attempt's run until this one actually queues a row, so a later zero-batch
        continuation finalizes whichever run truly holds the queued rows.
        """
        if self._handoff_checkpoint is None:
            return
        resume_value = self._handoff_checkpoint.resume_value
        # None (the common case) means "whichever run stages this", resolved against `run_uuid` on
        # the model side. Only the inheritance window - before this attempt has queued a batch of
        # its own - needs an explicit owner, so a zero-batch continuation still finalizes the run
        # that holds the rows instead of this one, which holds none yet.
        owner_run_uuid = None if self._queued_own_batch else self._resumed_incremental_run_uuid
        if (
            not force
            and resume_value == self._staged_handoff_resume_value
            and owner_run_uuid == self._staged_handoff_resume_owner
        ):
            return
        await database_sync_to_async_pool(self._schema.stage_handoff_resume_value)(
            self._s3_batch_writer.get_run_uuid(), resume_value, owner_run_uuid
        )
        self._staged_handoff_resume_value = resume_value
        self._staged_handoff_resume_owner = owner_run_uuid
        # A value inherited from an earlier attempt, or a void one, is not progress of this execution.
        if resume_value is not None and self._queued_own_batch and self._progress is not None:
            self._progress.mark("carry_over_staged")

    async def _advance_handoff_checkpoint(self, pa_table: pa.Table) -> None:
        if self._handoff_checkpoint is None:
            return
        # Staging this batch inserted the queue row of the batch before it, so the value from before
        # this batch is safe now. The row of this batch is still held back.
        await self._stage_handoff_resume_value()
        if pa_table.num_rows > 0:
            self._handoff_checkpoint.observe(self._batch_range_reader.read(pa_table))
        if self._handoff_checkpoint.resume_value is None:
            # The checkpoint became void. The next attempt must not use the value staged earlier.
            await self._stage_handoff_resume_value()

    async def run(self) -> PipelineResult:
        pa_memory_pool = pa.default_memory_pool()

        resumes_source_cursor = (
            self._resumable_source_manager is not None and self._resumable_source_manager.can_resume()
        )
        should_resume = resumes_source_cursor or self._continues_incremental_handoff
        source_is_resumable = self._resumable_source_manager is not None
        handoff_gate = self._open_handoff_gate()

        if resumes_source_cursor:
            await self._logger.ainfo("V3 Pipeline: Resumable source detected - attempting to resume previous import")
        elif self._continues_incremental_handoff:
            await self._logger.ainfo("V3 Pipeline: Continuing the incremental import after its last queued batch")

        team_id_str = str(self._job.team_id)
        schema_id_str = str(self._schema.id)
        source_type = self._source.source_type if self._source else "unknown"
        sync_type = self._pg_producer.sync_type

        # Recorded where extraction begins, so one observation is one attempt that actually did
        # work. A rising distribution means runs are restarting and re-extracting what earlier
        # attempts already staged.
        if activity.in_activity():
            get_run_attempt_metric(source_type, current_import_attempt_cause()).record(self._attempt)

        start_time = time.perf_counter()
        status = "success"

        await self._logger.ainfo(
            "V3 Pipeline: Extraction starting",
            run_uuid=self._s3_batch_writer.get_run_uuid(),
            sync_type=sync_type,
            is_incremental=self._is_incremental,
            is_resume=should_resume,
            is_first_ever_sync=self._delta_table_ref.is_first_sync,
            reset_pipeline=self._reset_pipeline,
        )

        try:
            await self._sinks.clear()

            await self._drop_prefix_checkpoint_for_active_sinks()

            # v3 stages the incremental cursor until job completion, so a retried attempt
            # re-extracts from batch 0 and the previous attempt's count must not be kept. Only the
            # rows below a watermark that a loaded prefix of this job moved stay counted.
            await reset_rows_synced_if_needed(self._job, should_resume, kept_rows_synced=self._kept_rows_synced)
            self._job_rows_synced_through_batch = self._job.rows_synced or 0

            validate_incremental_sync(
                self._is_incremental,
                self._resource,
                is_first_sync=self._table is None or self._reset_pipeline,
            )
            # Before the reset below deletes the table: a full-refresh table stores no key, so the API
            # can accept a mask on the key that only this run resolves.
            if self._resource.cdc_write_mode is None:
                raise_if_masked_key_columns(
                    self._schema,
                    self._resource,
                    extra_protected_columns=self._revenue_analytics_protected_columns,
                )
            self._raise_if_excluded_revenue_analytics_columns()

            await persist_primary_keys(self._schema, self._resource, self._is_incremental, self._logger)

            await setup_row_tracking_with_billing_check(
                self._job.team_id,
                self._schema,
                self._resource,
                self._source,
                self._logger,
                billable=self._job.billable,
            )

            py_table = None
            row_count = 0
            chunk_index = 0

            # On retry (attempt > 1) skip reset_table() - the consumer-side batch-0
            # overwrite handles it. Wiping the delta table mid-retry while the consumer
            # is loading the previous attempt's batches causes data loss.
            table_will_be_reset = self._attempt <= 1 and resets_table_before_extraction(
                self._reset_pipeline,
                should_resume,
                self._schema,
                self._resource.webhook_only,
                self._keeps_table_on_reset(),
            )
            if self._writes_staged_repartition_scheme and not table_will_be_reset:
                # The batches of this attempt carry a scheme that is only correct for a new table.
                # The next attempt reads the scheme of the table that stays.
                raise StagedSchemeWithoutResetError(
                    "The run was built to replace the table, but the table stays. Retrying."
                )

            if self._attempt <= 1:
                # Revive a corrupt-`_delta_log` table before extraction so it self-heals in this run
                # instead of looping forever (an interrupted repartition swap or OOM-crashed merge).
                await handle_corrupted_delta_log(
                    self._schema,
                    self._job,
                    self._delta_table_ref,
                    self._logger,
                    table_will_be_reset=table_will_be_reset,
                    keeps_table=self._keeps_table_on_reset(),
                )

                # Before the reset consumes its flag, so a failed clear leaves the reset for the next run.
                if self._reset_pipeline and not should_resume and not self._resource.webhook_only:
                    await self._clear_history_staging()
                await handle_reset_or_full_refresh(
                    self._reset_pipeline,
                    should_resume,
                    self._schema,
                    self._delta_table_ref,
                    self._logger,
                    webhook_only=self._resource.webhook_only,
                    keeps_table=self._keeps_table_on_reset(),
                )
                # A reset drops the earliest value of the table it deletes. No reloaded row is older than
                # that value, so a run that kept it would never stage an earliest value of its own.
                self._earliest_incremental_field_value = process_incremental_value(
                    self._schema.incremental_field_earliest_value, self._schema.incremental_field_type
                )

            is_fresh_sync = self._delta_table_ref.is_first_sync or self._schema.table is None
            if not is_fresh_sync and self._attempt > 1 and not should_resume:
                # Only the first attempt deletes the table for a reset, and only that attempt holds
                # the flag the delete sets. This attempt reads the source from the start again, so
                # it must load the way the first attempt did: its first batch overwrites the table
                # and the later batches append. Without this, every batch is a merge into a table
                # that holds no key of the batch, and that merge reads each file of the table.
                is_fresh_sync = TableRebuildRun(self._schema.sync_type_config).started_in(self._job.workflow_run_id)
            if is_fresh_sync:
                if not self._continues_incremental_handoff:
                    self._mark_first_ever_sync()
                # No pre-write maintenance runs, so nothing here reads the handle that the corruption
                # check opened. Release it before extraction.
                self._delta_table_ref.pop_cached_table()

            # Defensive pre-write compaction so a sync that arrived at a fragmented Delta
            # target cleans up before adding more small files; see DeltaMaintenance.run_scheduled.
            if not is_fresh_sync and not await self._first_batch_restores_table(should_resume):
                await DeltaMaintenance(self._delta_table_ref).run_scheduled(
                    self._schema,
                    is_cdc_companion=self._maintains_companion_table(),
                )

            if not is_fresh_sync and not should_resume:
                await self._stage_replace_scope(sync_type)

            async def stage_remaining_rows() -> None:
                nonlocal chunk_index, row_count
                while self._batcher.should_yield(include_incomplete_chunk=True):
                    py_table = self._batcher.get_table()
                    row_count += py_table.num_rows
                    await self._process_batch(
                        pa_table=py_table,
                        batch_index=chunk_index,
                        row_count=row_count,
                    )

                    if activity.in_activity():
                        get_rows_extracted_metric(team_id_str, schema_id_str, source_type).add(py_table.num_rows)
                        get_batches_produced_metric(team_id_str, schema_id_str).add(1)

                    chunk_index += 1
                # Every yielded row is staged now, so the cursor confirmed last is safe.
                await self._commit_resume_state()

            if self._attempt > 1:
                # Written before this attempt can replace the queue rows of an earlier attempt, so the
                # attempt after this one never reads a value that describes rows which are gone.
                await self._stage_handoff_resume_value(force=True)

            # Not for a webhook schema: a concurrent job can complete and delete files that an earlier
            # attempt queued, so this attempt does not always read them again, and the batches of the
            # earlier attempt must still load.
            if (
                is_fresh_sync
                and not should_resume
                and sync_type == "incremental"
                and not self._schema.is_webhook
                and self._run_uuid is not None
            ):
                await self._record_table_rebuild(self._run_uuid)

            # A source can do blocking work when it builds its items, such as the DNS lookup of a
            # host check. The source thread pool keeps that work off the event loop, as iteration
            # already is, without tying up the default executor.
            items = await run_in_source_executor(self._resource.items)
            safe_point_scope = self._activate_safe_point(items)
            source_items = self._source_items(items, source_type)
            awaiting_source = True
            last_write_at = self._clock()
            try:
                async for item in source_items:
                    awaiting_source = False
                    py_table = None

                    record_source_item_stats(
                        item,
                        source_type=source_type,
                        logger=self._logger,
                        team_id=self._job.team_id,
                        schema_name=self._schema.name,
                    )

                    self._confirm_resume_state()
                    self._batcher.batch(item)

                    # A single batched table may be split into several when a string/binary/list
                    # column would otherwise overflow a 32-bit offset, so drain every ready chunk.
                    wrote_chunk = False
                    while self._batcher.should_yield():
                        py_table = self._batcher.get_table()
                        row_count += py_table.num_rows

                        await self._process_batch(
                            pa_table=py_table,
                            batch_index=chunk_index,
                            row_count=row_count,
                        )
                        wrote_chunk = True

                        if activity.in_activity():
                            get_rows_extracted_metric(team_id_str, schema_id_str, source_type).add(py_table.num_rows)
                            get_batches_produced_metric(team_id_str, schema_id_str).add(1)

                        chunk_index += 1

                        cleanup_memory(pa_memory_pool, py_table)
                        py_table = None

                    # A staged batch is what makes the cursor safe to persist: after a buffered-only item
                    # it would skip rows that never landed, and after the shutdown check it would never land.
                    if wrote_chunk:
                        await self._commit_resume_state()
                        last_write_at = self._clock()
                    elif self._resume_flush_due(last_write_at, items):
                        await self._logger.ainfo(
                            "Writing the held rows so that the resume cursor can commit",
                            held_seconds=round(self._clock() - last_write_at, 1),
                        )
                        await stage_remaining_rows()
                        last_write_at = self._clock()

                    if handoff_gate.may_hand_off():
                        if self._shutdown_monitor.is_worker_shutdown() and (
                            self._handoff_checkpoint is not None
                            or (source_is_resumable and framework_cursor_covers_buffered_rows(items))
                        ):
                            # Only when the confirmed cursor already covers the buffered rows; otherwise
                            # the resume would load them twice. The cursor is not committed when the
                            # staging fails, so the next attempt reads the rows again; a chunk staged
                            # before the failure still loads. The hand-off happens either way.
                            try:
                                await stage_remaining_rows()
                            except Exception:
                                await self._logger.aexception("Failed to stage the rows buffered before the hand-off")
                        self._shutdown_monitor.raise_if_is_worker_shutdown()
                    awaiting_source = True
            except SourcePreemptedError:
                # The source is still inside a call, so the cursor it staged can cover rows it did
                # not yield yet. That cursor must not commit, and the buffered rows of a source with
                # its own cursor stay unwritten: the committed cursor is behind them, so the next
                # attempt reads them again. A run that continues after its last staged batch has no
                # such cursor, so its buffered rows are staged.
                if self._handoff_checkpoint is not None:
                    await stage_remaining_rows()
                raise
            except Exception:
                # The source raised, so a cursor it saved after its last yield is not confirmed: it can
                # skip rows that the source fetched and did not hand on. The cursor confirmed at that
                # yield covers rows the batcher still holds. Staging them lets that cursor commit, so
                # the next attempt continues from it instead of restarting the sweep. A source that
                # ends its own attempt (a page or time budget) reaches a safe point first to keep its
                # last cursor.
                if awaiting_source and source_is_resumable:
                    try:
                        await stage_remaining_rows()
                    except Exception:
                        await self._logger.aexception("Failed to stage the rows buffered before the source error")
                raise
            finally:
                safe_point_scope.close()
                if isinstance(source_items, AsyncGenerator) and self._preemption is not None:
                    # Stops the thread of the source now. A loop that ended early left it waiting.
                    await source_items.aclose()

            # The source ended, so it holds no rows and its last cursor is safe.
            self._confirm_resume_state()
            await stage_remaining_rows()
            if chunk_index == 0 and self._replace_scope_ref is not None:
                await self._stage_empty_replace_scope_batch(self._replace_scope_ref)
                chunk_index += 1
            await self._finalize(row_count=row_count)

            # The signal, not the monitor: an import that finished inside the shutdown grace counts too.
            if activity.in_activity() and activity.is_worker_shutdown():
                get_import_finished_during_shutdown_metric(
                    source_type,
                    handoff_gate.rode_out,
                    within_grace=not self._shutdown_monitor.is_worker_shutdown(),
                ).add(1)

            # With zero batches, `_finalize` sent no final-batch notification, so the load
            # consumer will never hear about this run and cannot finalize it — the workflow must.
            # See the PipelineResult docstring for the full ownership contract.
            consumer_will_hear_about_this_run = self._consumer_finalizes_this_run()

            result = PipelineResult(
                should_trigger_cdp_producer=await self._sinks.cdp_producer.should_run(),
                consumer_manages_job_status=consumer_will_hear_about_this_run,
                mask_rebuild_generation=self._mask_rebuild_generation,
                column_selection_generation=self._column_selection_generation,
            )
            if self._resource.on_complete is not None:
                try:
                    await asyncio.to_thread(self._resource.on_complete)
                except Exception:
                    await self._logger.aexception("Failed to clean up completed source state")
            return result
        except Exception as error:
            status = "error"
            self._logger.exception("V3 Pipeline: Extraction failed")
            # Same queue state a failed run has always left: every staged batch has a row, so an
            # incremental run's loadable tail can still drain (see `_drainable_after_failure`).
            try:
                self._release_held_batches()
            except Exception:
                self._logger.exception("V3 Pipeline: Failed to enqueue the held batch after the extraction error")
            else:
                # Every staged batch has its queue row now, so the next attempt can continue after them.
                try:
                    await self._stage_handoff_resume_value()
                except Exception:
                    self._logger.exception("V3 Pipeline: Failed to record where the next attempt can continue")
            if isinstance(error, WorkerShuttingDownError):
                self._record_handoff_delay(error, source_type)
            raise
        finally:
            duration = time.perf_counter() - start_time
            if activity.in_activity():
                get_pipeline_run_duration_metric(team_id_str, source_type, sync_type, status).record(duration)

            posthoganalytics.capture(
                distinct_id=get_machine_id(),
                event="warehouse_v3_extraction_completed",
                properties={
                    "team_id": self._job.team_id,
                    "schema_id": str(self._schema.id),
                    "source_type": source_type,
                    "sync_type": sync_type,
                    "status": status,
                    "duration_seconds": duration,
                    "total_batches": self._total_batches(),
                    "total_rows": row_count if "row_count" in locals() else 0,
                },
            )

            self._logger.debug("V3 Pipeline: Cleaning up resources")
            del self._resource
            del self._s3_batch_writer
            self._close_producers()
            del self._pg_producer

            cleanup_memory(pa_memory_pool, py_table if "py_table" in locals() else None)

    def _resolved_enabled_columns(self):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
            metadata_uses_storage_aliases,
            resolve_column_selection_to_source_names,
        )

        raw_enabled = self._schema.enabled_columns
        if raw_enabled is None:
            return None
        enabled = [col for col in raw_enabled if isinstance(col, str)]
        config = self._schema.sync_type_config if isinstance(self._schema.sync_type_config, dict) else {}
        is_source_space = config.get("enabled_columns_are_source_names") is True
        raw_legacy_map = config.get("legacy_enabled_columns_mapping")
        raw_legacy_ambig = config.get("legacy_enabled_columns_ambiguous")
        if not is_source_space and isinstance(raw_legacy_map, dict):
            selection_mapping: dict[str, str] | None = {
                k: v for k, v in raw_legacy_map.items() if isinstance(k, str) and isinstance(v, str)
            }
            selection_ambiguous: list[str] | None = (
                [c for c in raw_legacy_ambig if isinstance(c, str)] if isinstance(raw_legacy_ambig, list) else None
            )
            uses_aliases = True
        else:
            raw_map = config.get("column_source_names")
            selection_mapping = (
                {k: v for k, v in raw_map.items() if isinstance(k, str) and isinstance(v, str)}
                if isinstance(raw_map, dict)
                else None
            )
            raw_ambig = config.get("ambiguous_storage_columns")
            selection_ambiguous = [c for c in raw_ambig if isinstance(c, str)] if isinstance(raw_ambig, list) else None
            raw_metadata = self._schema.schema_metadata
            uses_aliases = (not is_source_space) and metadata_uses_storage_aliases(
                raw_metadata if isinstance(raw_metadata, dict) else None, selection_mapping
            )
        return resolve_column_selection_to_source_names(
            enabled,
            column_source_names=selection_mapping,
            known_source_columns=self._known_source_columns,
            ambiguous_storage_columns=selection_ambiguous,
            selection_uses_storage_aliases=uses_aliases,
        )

    def _raise_if_excluded_revenue_analytics_columns(self, batch_source_columns: Collection[str] | None = None) -> None:
        """Fail closed when Revenue Analytics requires a column excluded from `enabled_columns`.

        Rather than silently widening the saved allowlist (which would export excluded columns
        to external destinations), reject the conflicting configuration cleanly.
        """
        if not self._revenue_analytics_protected_columns or self._schema.enabled_columns is None:
            return
        resolved = self._resolved_enabled_columns()
        if resolved is None:
            return
        known = set(self._known_source_columns)
        if batch_source_columns is not None:
            known.update(batch_source_columns)
        known_folded = {fold_column_name(col) for col in known}
        applicable = [
            col
            for col in self._revenue_analytics_protected_columns
            if not known_folded or fold_column_name(col) in known_folded
        ]
        enabled_folded = {fold_column_name(col) for col in resolved.columns}
        missing = sorted(col for col in applicable if fold_column_name(col) not in enabled_folded)
        if missing:
            raise NonRetryableException(
                f"Columns required by Revenue Analytics are excluded from enabled_columns: {', '.join(missing)}. "
                "Re-enable those columns or disable Revenue Analytics on this source."
            )

    async def _process_batch(self, pa_table: pa.Table, batch_index: int, row_count: int) -> None:
        pa_table = _append_debug_column_to_pyarrows_table(drop_internal_columns(pa_table), self._load_id)
        source_column_names = pa_table.column_names
        if not self._resource.preserve_column_names:
            pa_table = normalize_table_column_names(
                pa_table,
                preferred_storage_names=self._preferred_storage_names or None,
                reserved_storage_names=self._reserved_storage_names or None,
            )
        batch_column_source_names = {
            storage_name: source_name
            for source_name, storage_name in zip(source_column_names, pa_table.column_names)
            if storage_name not in INTERNAL_COLUMN_NAMES
        }
        self._known_source_columns.update(batch_column_source_names.values())

        # Backfill hinted columns before observing and projecting so hints appear in the column
        # picker and deselected hinted columns are dropped rather than re-added as nulls.
        pa_table = _handle_null_columns_with_definitions(pa_table, self._resource)

        if self._uses_delta_write_column_selection:
            self._raise_if_excluded_revenue_analytics_columns(batch_column_source_names.values())
            # The loader deletes rows by the replace scope's column, so a column selection must keep it.
            replace_scope = self._resource.replace_scope
            resolved_selection = self._resolved_enabled_columns()
            pa_table = await observe_and_project_table(
                pa_table,
                resolved_selection.columns if resolved_selection is not None else None,
                [*(self._resource.primary_keys or []), *([replace_scope.column] if replace_scope else [])],
                self._schema.incremental_field,
                [
                    *(self._schema.partitioning_keys_override or []),
                    *(self._schema.partitioning_keys or []),
                    *(self._resource.partition_keys or []),
                    # The loader deletes by this column, so a row without it could never be replaced.
                    *([self._resource.replace_scope.column] if self._resource.replace_scope else []),
                ],
                self._observed_columns,
                self._logger,
                "V3 Pipeline: Dropped non-enabled columns before write",
                column_source_names=batch_column_source_names,
                known_source_columns=self._known_source_columns,
            )

        # Reserve storage names across all batches of this run (including full refreshes) so distinct
        # source fields arriving in different batches never merge into the same storage column.
        for storage_name in pa_table.column_names:
            if storage_name not in batch_column_source_names:
                continue
            source_name = batch_column_source_names[storage_name]
            self._reserved_storage_names.add(storage_name)
            self._preferred_storage_names.setdefault(source_name, storage_name)
            previous_source = self._column_source_names.get(storage_name)
            if storage_name in self._run_ambiguous_storage_columns or (
                previous_source is not None and previous_source != source_name
            ):
                self._run_ambiguous_storage_columns.add(storage_name)
                self._column_source_names.pop(storage_name, None)
            else:
                self._column_source_names[storage_name] = source_name

        pa_table = evolve_pyarrow_schema(pa_table, None)
        # Capture masks a change before it writes the change buffer, so a buffered batch is masked already.
        if self._resource.cdc_write_mode is None:
            pa_table = await mask_table_if_configured(
                pa_table,
                self._schema,
                self._resource,
                source_column_names,
                extra_protected_columns=self._revenue_analytics_protected_columns,
                column_source_names=batch_column_source_names,
            )

        # Converge this batch onto the column types earlier batches in this run already used,
        # and backfill columns they had that this one doesn't. The cursor column is named both
        # raw and normalized because `normalize_table_column_names` above may have renamed it.
        cursor_columns = (
            {self._schema.incremental_field, normalize_column_name(self._schema.incremental_field)}
            if self._schema.incremental_field
            else set()
        )
        pa_table, self._accumulated_pa_schema = reconcile_batch_to_accumulated_schema(
            pa_table, self._accumulated_pa_schema, self._logger, protected_columns=cursor_columns
        )

        tracked_rows = await self._stage_batch(pa_table, batch_index, row_count)

        self._internal_schema.add_pyarrow_table(pa_table)

        await self._sinks.stage_chunk(batch_index, pa_table)

        incremental_values = await update_incremental_field_values(
            self._schema,
            pa_table,
            self._resource,
            self._last_incremental_field_value,
            self._earliest_incremental_field_value,
            self._logger,
            log_prefix="V3 Pipeline: ",
            staging_run_uuid=self._s3_batch_writer.get_run_uuid(),
        )
        self._last_incremental_field_value = incremental_values.last_value
        self._earliest_incremental_field_value = incremental_values.earliest_value
        await self._advance_handoff_checkpoint(pa_table)

        await update_row_tracking_after_batch(
            str(self._job.id), self._job.team_id, self._schema.id, tracked_rows, self._logger
        )

    async def _stamp_full_run(self) -> None:
        """Record that this run took the full extraction path, for the fast-return valve.

        Writes `last_full_run_at` and `last_checked_at`.
        `last_synced_at` is deliberately left alone: it is the signals watermark
        (`partition_field > last_synced_at`), so moving it on a run that loaded nothing would
        narrow the next run's signal window.

        Best-effort: a bookkeeping failure must not fail an otherwise successful sync, which is
        how the observed-columns write above treats the same risk.
        """
        try:
            await database_sync_to_async_pool(update_sync_type_config_keys)(
                self._schema.id,
                self._job.team_id,
                updates={"last_full_run_at": datetime.datetime.now(datetime.UTC).isoformat()},
                extra_model_fields={"last_checked_at": self._job.created_at},
            )
        except Exception:
            await self._logger.aexception("V3 Pipeline: Failed to stamp last_full_run_at")

    async def _finalize(self, row_count: int) -> None:
        # Column-picker bookkeeping — a failure here must not fail an otherwise successful sync.
        if self._observed_columns:
            observed = list(self._observed_columns.values())
            has_saved_enabled_columns = self._schema.enabled_columns is not None
            try:
                await database_sync_to_async_pool(update_sync_type_config_keys)(
                    self._schema.id,
                    self._job.team_id,
                    mutate=lambda config: merge_observed_columns_into_schema_metadata(
                        config, observed, has_saved_enabled_columns=has_saved_enabled_columns
                    ),
                )
            except Exception:
                await self._logger.aexception("V3 Pipeline: Failed to persist observed columns into schema_metadata")

        if self._column_source_names or self._run_ambiguous_storage_columns:
            from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
                _MAX_PENDING_COLUMN_MAPPINGS,
                PENDING_COLUMN_SOURCE_NAMES_KEY,
            )

            batch_mapping = dict(self._column_source_names)
            run_ambiguous = sorted(self._run_ambiguous_storage_columns)
            is_full_replace = self._reset_pipeline or (
                not self._is_incremental and not self._schema.is_append and self._resource.replace_scope is None
            )
            run_id_key = str(self._job.id)

            def _stage_pending_column_source_names(config: dict[str, Any]) -> None:
                has_renamed = any(source_name != storage_name for storage_name, source_name in batch_mapping.items())
                if (
                    not has_renamed
                    and not run_ambiguous
                    and "column_source_names" not in config
                    and "ambiguous_storage_columns" not in config
                    and PENDING_COLUMN_SOURCE_NAMES_KEY not in config
                ):
                    return
                # Stage under this run's ID rather than overwriting live `column_source_names` early:
                # the load step promotes it atomically with `DataWarehouseTable.queryable_folder` so
                # readers always resolve masks against the mapping for the snapshot they query.
                existing_pending = config.get(PENDING_COLUMN_SOURCE_NAMES_KEY)
                pending_by_run = dict(existing_pending) if isinstance(existing_pending, dict) else {}
                pending_by_run.pop(run_id_key, None)
                pending_by_run[run_id_key] = {
                    "mapping": batch_mapping,
                    "ambiguous": run_ambiguous,
                    "is_full_replace": is_full_replace,
                }
                while len(pending_by_run) > _MAX_PENDING_COLUMN_MAPPINGS:
                    pending_by_run.pop(next(iter(pending_by_run)))
                config[PENDING_COLUMN_SOURCE_NAMES_KEY] = pending_by_run

            try:
                await database_sync_to_async_pool(update_sync_type_config_keys)(
                    self._schema.id,
                    self._job.team_id,
                    mutate=_stage_pending_column_source_names,
                )
            except Exception:
                await self._logger.aexception("V3 Pipeline: Failed to stage pending column_source_names")

        total_batches = self._total_batches()

        if total_batches == 0:
            if self._continues_incremental_handoff:
                if self._resumed_incremental_run_uuid is None:
                    raise RuntimeError("A resumed incremental import has no queue run to finalize")
                await asyncio.to_thread(
                    self._pg_producer.send_final_batch_for_resumed_run, self._resumed_incremental_run_uuid
                )
                self._sent_resumed_run_finalization = True
                return

            # A zero-batch run still ran the full extraction, which is what the fast-return
            # valve counts. Post-load stamps this on every other path but never runs here: with
            # no batches the load consumer is never notified. Without this a v3 schema whose
            # source stays quiet could never satisfy `_fast_return_eligible`.
            await self._stamp_full_run()
            if (
                self._resource.cdc_write_mode != "scd2_append"
                and not self._resource.webhook_only
                and isinstance(self._schema.sync_type_config, dict)
                and self._schema.sync_type_config.get("mask_rebuild_pending") is True
            ):
                from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import (
                    retire_table_for_empty_mask_rebuild,
                )

                await database_sync_to_async_pool(retire_table_for_empty_mask_rebuild)(
                    self._schema,
                    self._resource_name,
                    expected_mask_generation=self._mask_rebuild_generation,
                )
            # No batch reaches the loader, so nothing would promote a staged cursor. With no rows
            # outstanding the cursor is already safe to store.
            await commit_source_cursor(
                self._source_cursor_manager,
                self._schema,
                self._logger,
                staging_run_uuid=None,
                log_prefix="V3 Pipeline: ",
            )
            self._logger.debug("V3 Pipeline: No batches extracted, skipping finalization")
            return

        self._logger.info(
            f"V3 Pipeline: Finalizing extraction",
            total_batches=total_batches,
            total_rows=row_count,
        )

        # Stage the watermark before the final-batch notification. The load consumer promotes the
        # staged slot when that batch completes, and a slot staged after that is never promoted.
        await finalize_desc_sort_incremental_value(
            self._resource,
            self._schema,
            self._last_incremental_field_value,
            self._logger,
            log_prefix="V3 Pipeline: ",
            staging_run_uuid=self._s3_batch_writer.get_run_uuid(),
        )
        await commit_source_cursor(
            self._source_cursor_manager,
            self._schema,
            self._logger,
            staging_run_uuid=self._s3_batch_writer.get_run_uuid(),
            log_prefix="V3 Pipeline: ",
        )

        schema_path = await self._send_final_batches(total_batches, row_count)

        # initial_sync_complete is set by the loader's post-load after data lands in Delta.

        await self._logger.ainfo(
            f"V3 Pipeline: Extraction complete",
            total_batches=total_batches,
            total_rows=row_count,
            base_folder=self._s3_batch_writer.get_base_folder(),
            schema_path=schema_path,
        )
