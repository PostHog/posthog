"""Compaction during a long rebuild run, between its batches."""

from django.conf import settings

from asgiref.sync import async_to_sync

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.maintenance import DeltaMaintenance
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.pk_index import upsert_primary_keys
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.batch_steps import BatchContext
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    DELTA_COMPACT_DURING_REBUILD_TOTAL,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_schema_flag_enabled

from . import partial_loading

# The check lists the add-file sizes of the open snapshot, O(files in table), so it skips most batches.
REBUILD_COMPACT_CHECK_EVERY = 10

REBUILD_COMPACTION_FLAG = "warehouse-rebuild-run-compaction"


def rebuild_compaction_due(
    export_signal: ExportSignalMessage,
    schema: ExternalDataSchema,
    job: ExternalDataJob,
    members: list[tuple[str, int]],
) -> bool:
    """Whether this write of a rebuild run checks the table for compaction (see `compact_during_rebuild`).

    A rebuild run (first sync, reset, full refresh) loads the table from empty, so a compaction
    rewrites only files of the same run. A run that adds to an existing table would compact files
    from before it, which the rollback of an unfinished append run restores.
    Not for CDC: each CDC run is short and ends with its own post-load pass.
    Not for partial data loading: it publishes the files of each batch, and a compaction replaces them.
    """
    return (
        (export_signal.is_first_ever_sync or export_signal.sync_type == "full_refresh")
        and export_signal.cdc_write_mode is None
        and not partial_loading.partial_data_loading_applies(export_signal, schema, job)
        and all(run_uuid == export_signal.run_uuid for run_uuid, _ in members)
        and any(index > 0 and index % REBUILD_COMPACT_CHECK_EVERY == 0 for _, index in members)
        and is_schema_flag_enabled(schema, REBUILD_COMPACTION_FLAG)
    )


def compact_during_rebuild_run(batch: BatchContext) -> None:
    with batch.step("compact_during_rebuild", phase="compact_during_rebuild", lasting=True):
        primary_keys = upsert_primary_keys(batch.signal.sync_type, batch.signal.primary_keys)
        maintenance = DeltaMaintenance(batch.table_ref, primary_keys=primary_keys)
        outcome = async_to_sync(maintenance.compact_during_rebuild)(
            settings.DATA_WAREHOUSE_REBUILD_COMPACT_MIN_REMOVABLE_FILES,
            settings.DATA_WAREHOUSE_REBUILD_COMPACT_MAX_PARTITIONS,
        )
    DELTA_COMPACT_DURING_REBUILD_TOTAL.labels(outcome=outcome).inc()
