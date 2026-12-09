"""Move the schema's incremental watermark: the staged cursor at completion, the loaded prefix before it."""

from typing import Any

from django.conf import settings

import structlog

from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.cdc.companion_jobs import (
    COMPANION_RUN_SUFFIX,
    run_completed_on_every_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    LOADED_PREFIX_PROMOTION_TOTAL,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.projections import (
    extra_projections,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import merge_cursor_payloads
from products.warehouse_sources_queue.backend.core.jobs_db import BatchQueue

logger = structlog.get_logger(__name__)


def promote_staged_cursor(export_signal: ExportSignalMessage) -> None:
    # Runs inside the completion transaction; failures roll it back so the batch retries.
    # A descending source stages the newest value of its run from the first batch, so a resumed
    # attempt can start from it. That staged `last_value` sits above rows that are not loaded yet,
    # so it must be promoted only here, when the final batch completes the job. A run that completes
    # outside the loader (a run with zero batches) must not promote it.
    schema = ExternalDataSchema.objects.get(id=export_signal.schema_id, team_id=export_signal.team_id)
    # The tables of a `both` run share one read, and each completes its own job. The last one to complete
    # promotes the cursor, so a table that failed reads the run's rows again on the next sync. Each
    # completion holds the schema row's lock, so the second one reads the first as committed.
    run_uuid = export_signal.run_uuid
    if export_signal.sync_type == "incremental":
        if not run_completed_on_every_table(export_signal.job_id, export_signal.team_id):
            logger.info(
                "staged_cursor_waits_for_companion_table",
                run_uuid=export_signal.run_uuid,
                team_id=export_signal.team_id,
                external_data_job_id=export_signal.job_id,
                external_data_schema_id=export_signal.schema_id,
            )
            return
        run_uuid = run_uuid.removesuffix(COMPANION_RUN_SUFFIX)

    def merge_source_cursors(current: Any, candidate: Any) -> dict[str, Any]:
        source = SourceRegistry.get_source(schema.source.source_type)
        return merge_cursor_payloads(source, current, candidate, logger)

    promoted = schema.promote_staged_incremental_values(run_uuid, merge_source_cursors=merge_source_cursors)
    if promoted:
        logger.info(
            "staged_cursor_promoted",
            run_uuid=export_signal.run_uuid,
            team_id=export_signal.team_id,
            external_data_job_id=export_signal.job_id,
            external_data_schema_id=export_signal.schema_id,
        )
    elif schema.should_use_incremental_field:
        # The watermark stays where it was, so the next run re-reads this run's window. A source with
        # no watermark at all re-reads its full history.
        logger.warning(
            "staged_cursor_missing",
            run_uuid=export_signal.run_uuid,
            team_id=export_signal.team_id,
            external_data_job_id=export_signal.job_id,
            external_data_schema_id=export_signal.schema_id,
        )


def promote_loaded_prefixes(
    signals: list[ExportSignalMessage], finals: list[ExportSignalMessage], schema: ExternalDataSchema
) -> None:
    """Move the watermark over the loaded prefix of each run in this write that does not complete here.

    A run that completes here promotes its full staged cursor in its completion instead. A failed
    promotion only leaves the watermark lower, so it never fails the batch, which already landed.
    """
    if not settings.DATA_WAREHOUSE_IMPORT_PREFIX_WATERMARK_ENABLED:
        return
    if (schema.keeps_history and schema.cdc_table_mode == "both") or any(
        extra_projections(signal) for signal in signals
    ):
        # History, from a lane or a projection, publishes apart from these batches, so only the run's
        # completion moves the cursor.
        return
    completed = {signal.run_uuid for signal in finals}
    signals_by_run: dict[str, list[ExportSignalMessage]] = {}
    for signal in signals:
        if signal.sync_type == "incremental" and signal.cdc_write_mode is None and not signal.is_first_ever_sync:
            signals_by_run.setdefault(signal.run_uuid, []).append(signal)
    for run_uuid, run_signals in signals_by_run.items():
        if run_uuid in completed:
            continue
        try:
            outcome = _promote_loaded_prefix(run_signals, schema)
        except Exception as e:
            outcome = "error"
            capture_exception(e)
            logger.warning(
                "loaded_prefix_promotion_failed",
                team_id=run_signals[0].team_id,
                external_data_schema_id=run_signals[0].schema_id,
                run_uuid=run_uuid,
                exc_info=True,
            )
        if outcome is not None:
            LOADED_PREFIX_PROMOTION_TOTAL.labels(outcome=outcome).inc()


def _promote_loaded_prefix(run_signals: list[ExportSignalMessage], schema: ExternalDataSchema) -> str | None:
    """Promote the watermark that the last batch of this write recorded, when every earlier batch is loaded.

    Returns the metric outcome, or None for a batch that recorded no watermark.
    """
    head = run_signals[0]
    prefix = BatchQueue.get_loaded_prefix_sync(
        settings.WAREHOUSE_SOURCES_DATABASE_URL,
        team_id=head.team_id,
        schema_id=head.schema_id,
        run_uuid=head.run_uuid,
        first_batch_index=min(signal.batch_index for signal in run_signals),
        last_batch_index=max(signal.batch_index for signal in run_signals),
    )
    cursor = prefix.cursor
    if not isinstance(cursor, dict):
        return None
    field, value, job_rows_synced = cursor.get("field"), cursor.get("value"), cursor.get("job_rows_synced")
    if not isinstance(field, str) or value is None or not isinstance(job_rows_synced, int):
        return None
    if not prefix.is_complete:
        return "incomplete"
    moved = schema.promote_loaded_prefix_value(
        run_uuid=head.run_uuid, job_id=head.job_id, field=field, value=value, job_rows_synced=job_rows_synced
    )
    if not moved:
        return "kept"
    logger.info(
        "loaded_prefix_cursor_promoted",
        team_id=head.team_id,
        external_data_schema_id=head.schema_id,
        external_data_job_id=head.job_id,
        run_uuid=head.run_uuid,
        last_batch_index=max(signal.batch_index for signal in run_signals),
    )
    return "promoted"
