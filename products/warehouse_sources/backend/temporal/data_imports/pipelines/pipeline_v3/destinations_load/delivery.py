"""Delivering one batch to every destination configured for the run.

The load consumer calls this after it has written the batch to the PostHog warehouse. All
destinations share one lifecycle: the batch is done only when every one of them has taken it,
and a destination that fails fails the batch, which is then retried in full.

Retrying in full does not mean writing everything again. Each destination has its own
idempotency key, so a retry after Redshift was briefly unreachable skips Snowflake and the
warehouse and writes only what is missing.

The PostHog warehouse is not delivered here. It is written by the delta path in the processor
before this runs, and it carries the unsuffixed idempotency key it has always had.
"""

from __future__ import annotations

import time
import datetime as dt
from collections.abc import Iterable

from django.db import transaction

import structlog
from asgiref.sync import async_to_sync

from products.warehouse_sources.backend.destination_health import record_delivery_failure, record_delivery_success
from products.warehouse_sources.backend.models.external_data_destination import ExternalDataDestination
from products.warehouse_sources.backend.models.external_data_destination_delivery import ExternalDataDestinationDelivery
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.destinations.contracts import (
    BatchWriteOutcome,
    DestinationBatchContext,
    DestinationRunContext,
)
from products.warehouse_sources.backend.temporal.data_imports.destinations.enablement import includes_the_warehouse
from products.warehouse_sources.backend.temporal.data_imports.destinations.registry import resolve_destination_writer
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import normalize_column_name
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.builtin_writers import (
    ensure_builtin_destination_writers_registered,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.errors import (
    DestinationConfigurationError,
    DestinationDeliveryError,
    is_configuration_failure_of,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.parquet_source import (
    aiter_record_batches,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.idempotency import (
    is_batch_already_processed,
    mark_batch_as_processed,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage

logger = structlog.get_logger(__name__)


def external_destinations_for(export_signal: ExportSignalMessage) -> list[ExternalDataDestination]:
    """The run's destinations, minus the PostHog warehouse, in a stable order.

    Ordered by id so every batch visits them the same way, which keeps the logs readable
    when a run partially fails and retries.
    """
    if not export_signal.destination_ids:
        return []

    destinations = ExternalDataDestination.objects.for_team(export_signal.team_id, canonical=True).filter(
        id__in=export_signal.destination_ids
    )
    return sorted(
        (d for d in destinations if d.type != ExternalDataDestination.Type.POSTHOG_WAREHOUSE and not d.deleted),
        key=lambda d: str(d.id),
    )


def warehouse_is_a_destination(export_signal: ExportSignalMessage) -> bool:
    """Whether this run writes to the PostHog warehouse at all.

    An empty list means the warehouse only, which is every run that predates destinations.
    A run that lists destinations but not the warehouse never touches delta: the customer
    asked us to move their data somewhere else, not to keep a copy here.
    """
    return includes_the_warehouse(export_signal.team_id, export_signal.destination_ids or [])


def _source_scoped_table_name(source: ExternalDataSource, schema_name: str) -> str:
    """Source type, then the source's prefix, then the schema name, each separated.

    The warehouse builds the same three parts but glues the prefix to the source type
    (`build_table_name` gives `testpostgres_auth_group`), which reads as one word in a customer's
    own database. Here they stay separated, so `postgres_test_auth_group` says which source type,
    which source, and which table.

    The sanitizing matches the warehouse: dots parse as `<table>.<column>` in HogQL, and slashes
    are not identifier characters at all.
    """
    safe_schema_name = schema_name.replace("/", "_").replace(".", "__")
    prefix = (source.prefix or "").strip("_")
    parts = [source.source_type, prefix, safe_schema_name] if prefix else [source.source_type, safe_schema_name]
    return "_".join(parts).lower()


def destination_table_name(export_signal: ExportSignalMessage, config: dict) -> str:
    """What a destination calls the table for this schema.

    Carries the source type and prefix so two sources with a same-named resource do not resolve to
    one table. Falls back to the raw resource name only if the schema has gone, which is a run that
    is failing anyway. `table_prefix` stays supported as an escape hatch for a name a customer needs
    to control; nothing sets it today.
    """
    schema = (
        ExternalDataSchema.objects.filter(id=export_signal.schema_id, team_id=export_signal.team_id)
        .select_related("source")
        .first()
    )
    base = (
        _source_scoped_table_name(schema.source, schema.name)
        if schema and schema.source
        else export_signal.resource_name
    )
    return f"{config.get('table_prefix', '')}{base}"


def _run_started_at(export_signal: ExportSignalMessage) -> dt.datetime | None:
    return (
        ExternalDataJob.objects.filter(id=export_signal.job_id, team_id=export_signal.team_id)
        .values_list("created_at", flat=True)
        .first()
    )


def _run_context(
    export_signal: ExportSignalMessage, destination: ExternalDataDestination, run_started_at: dt.datetime | None
) -> DestinationRunContext:
    config = destination.config or {}
    return DestinationRunContext(
        team_id=export_signal.team_id,
        schema_id=export_signal.schema_id,
        source_id=export_signal.source_id,
        job_id=export_signal.job_id,
        run_uuid=export_signal.run_uuid,
        destination_id=str(destination.id),
        destination_type=destination.type,
        destination_name=destination.name,
        # Derived from the schema, never configured on the destination: a destination is shared
        # by every schema of every source pointed at it, so one configured name would collapse
        # them all into a single table.
        table_name=destination_table_name(export_signal, config),
        sync_type=export_signal.sync_type,
        # The staged batch carries normalized column names, but the keys arrive as the source
        # named them (`AdId`), so a merge on the raw names references a column no table has.
        # The delta writer normalizes its keys the same way.
        primary_keys=tuple(normalize_column_name(key) for key in export_signal.primary_keys or ()),
        config=config,
        integration_id=destination.integration_id,
        run_started_at=run_started_at,
    )


def _fail_for_unresolved_destinations(
    export_signal: ExportSignalMessage, resolved: list[ExternalDataDestination]
) -> None:
    """Raise if a destination from the run's snapshot no longer delivers here.

    The only reason a snapshotted id can be absent from `resolved` is that it is the PostHog
    warehouse (delivered elsewhere, exempt here) or that it was deleted after the run started.
    The warehouse case is fine; the deletion case is not — the run's snapshot promised this
    destination the batch, and `external_destinations_for` silently dropping it would let the
    final batch mark the run completed while that destination never received its data. Fail
    the batch instead, the same as any other destination that could not take it.
    """
    resolved_ids = {str(d.id) for d in resolved}
    missing_ids = [
        destination_id for destination_id in export_signal.destination_ids if destination_id not in resolved_ids
    ]
    if not missing_ids:
        return

    missing = ExternalDataDestination.objects.for_team(export_signal.team_id, canonical=True).filter(id__in=missing_ids)
    unresolved = [d for d in missing if d.type != ExternalDataDestination.Type.POSTHOG_WAREHOUSE]
    if not unresolved:
        return

    names = ", ".join(sorted(d.name for d in unresolved))
    raise DestinationDeliveryError(names, LookupError("destination deleted after the run started"))


def is_mask_generation_stale_for_config(sync_type_config: object, signal_mask_generation: int | None) -> bool:
    """Whether `signal_mask_generation` predates the schema's current `mask_rebuild_generation`."""
    if not isinstance(sync_type_config, dict):
        return False
    current = sync_type_config.get("mask_rebuild_generation")
    current_gen = current if isinstance(current, int) and not isinstance(current, bool) else None
    return current_gen is not None and signal_mask_generation != current_gen


def is_column_selection_generation_stale_for_config(
    sync_type_config: object, signal_selection_generation: int | None
) -> bool:
    """Whether `signal_selection_generation` predates the schema's current `column_selection_generation`."""
    if not isinstance(sync_type_config, dict):
        return False
    current = sync_type_config.get("column_selection_generation")
    current_gen = current if isinstance(current, int) and not isinstance(current, bool) else None
    return current_gen is not None and signal_selection_generation != current_gen


def is_export_signal_stale_for_config(sync_type_config: object, export_signal: ExportSignalMessage) -> bool:
    """Whether a newer mask or column-selection generation has superseded `export_signal`."""
    return is_mask_generation_stale_for_config(
        sync_type_config, export_signal.mask_rebuild_generation
    ) or is_column_selection_generation_stale_for_config(sync_type_config, export_signal.column_selection_generation)


def is_export_signal_stale(export_signal: ExportSignalMessage) -> bool:
    """Whether a newer mask rebuild or column selection generation has superseded this batch's signal.

    Reads the live `sync_type_config` from Postgres so a mask or column deselection saved after
    extraction staged the batch (or mid-write before destination publication) stops stale rows
    from being written or published.
    """
    sync_type_config = (
        ExternalDataSchema.objects.filter(id=export_signal.schema_id, team_id=export_signal.team_id)
        .values_list("sync_type_config", flat=True)
        .first()
    )
    return is_export_signal_stale_for_config(sync_type_config, export_signal)


def deliver_batch_to_destinations(
    export_signal: ExportSignalMessage,
    destinations: Iterable[ExternalDataDestination] | None = None,
) -> int:
    """Write this batch to every external destination that has not already taken it.

    Returns the number of destinations written. Raises `DestinationDeliveryError` on the
    first failure, which fails the batch and leaves it to be retried. That includes a
    destination from the run's snapshot that was deleted mid-run: it is reported as failed
    rather than silently skipped, so the run cannot complete while owing it data.

    Connection hygiene belongs to the caller: `close_old_connections` here would drop the
    connection a caller's transaction is running in, which is what the load consumer already
    does once per message before it gets this far.
    """
    if destinations is not None:
        pending = list(destinations)
    else:
        pending = external_destinations_for(export_signal)
        _fail_for_unresolved_destinations(export_signal, pending)

    if not pending:
        return 0

    if is_export_signal_stale(export_signal):
        logger.info(
            "destination_batch_stale_generation_skipped",
            team_id=export_signal.team_id,
            external_data_schema_id=export_signal.schema_id,
            run_uuid=export_signal.run_uuid,
            batch_index=export_signal.batch_index,
            signal_mask_generation=export_signal.mask_rebuild_generation,
            signal_selection_generation=export_signal.column_selection_generation,
        )
        return 0

    run_started_at = _run_started_at(export_signal)
    written = 0
    for destination in pending:
        if is_export_signal_stale(export_signal):
            logger.info(
                "destination_batch_stale_generation_skipped",
                team_id=export_signal.team_id,
                external_data_schema_id=export_signal.schema_id,
                destination_name=destination.name,
                destination_type=destination.type,
                run_uuid=export_signal.run_uuid,
                batch_index=export_signal.batch_index,
                signal_mask_generation=export_signal.mask_rebuild_generation,
                signal_selection_generation=export_signal.column_selection_generation,
            )
            return written

        destination_id = str(destination.id)

        already_written = is_batch_already_processed(
            export_signal.team_id,
            export_signal.schema_id,
            export_signal.run_uuid,
            export_signal.batch_index,
            destination_id=destination_id,
        )

        # Writing and publishing are separate. The extraction side sends the last batch twice,
        # once while processing and once flagged final, so skipping the whole batch because it
        # was already written would leave a full refresh staged and never swapped in.
        if already_written and not export_signal.is_final_batch:
            logger.info(
                "destination_batch_already_delivered",
                destination_name=destination.name,
                destination_type=destination.type,
                batch_index=export_signal.batch_index,
                msg=(f"Batch {export_signal.batch_index} already delivered to {destination.name}, skipping"),
            )
            continue

        run_ctx = _run_context(export_signal, destination, run_started_at)
        batch_ctx = DestinationBatchContext(
            run=run_ctx,
            batch_index=export_signal.batch_index,
            is_final_batch=export_signal.is_final_batch,
            expected_row_count=export_signal.row_count,
        )

        started_at = time.monotonic()
        logger.info(
            "destination_batch_started",
            destination_name=destination.name,
            destination_type=destination.type,
            table_name=run_ctx.table_name,
            sync_type=run_ctx.sync_type,
            batch_index=export_signal.batch_index,
            expected_rows=export_signal.row_count,
            msg=(
                f"Writing {export_signal.row_count:,} rows to {destination.name} "
                f"({run_ctx.table_name}), batch {export_signal.batch_index}"
            ),
        )

        outcome = None
        try:
            ensure_builtin_destination_writers_registered()
            writer = resolve_destination_writer(run_ctx)
            if not already_written:
                async_to_sync(writer.prepare_run)(run_ctx)
                outcome = async_to_sync(_write)(writer, export_signal, batch_ctx)
                # Marked before publication, not after. `finalize_run` is a no-op the second
                # time, but `write_batch` is not: on a full refresh it rebuilds the staging
                # table out of this one batch, so a replay that ran both again would publish
                # that batch over the complete table the first pass swapped in. Marking first
                # makes a replay skip the write and re-run only the idempotent publish.
                mark_batch_as_processed(
                    export_signal.team_id,
                    export_signal.schema_id,
                    export_signal.run_uuid,
                    export_signal.batch_index,
                    destination_id=destination_id,
                )
                written += 1
                _record_delivery(export_signal, destination, outcome)
            if export_signal.is_final_batch:
                if is_export_signal_stale(export_signal):
                    logger.info(
                        "destination_run_publish_stale_generation_skipped",
                        team_id=export_signal.team_id,
                        external_data_schema_id=export_signal.schema_id,
                        destination_name=destination.name,
                        destination_type=destination.type,
                        table_name=run_ctx.table_name,
                        run_uuid=export_signal.run_uuid,
                        signal_mask_generation=export_signal.mask_rebuild_generation,
                        signal_selection_generation=export_signal.column_selection_generation,
                    )
                    try:
                        async_to_sync(writer.abort_run)(run_ctx)
                    except Exception as abort_error:
                        logger.warning(
                            "destination_abort_failed",
                            destination_type=destination.type,
                            error=str(abort_error),
                        )
                    return written
                async_to_sync(writer.finalize_run)(run_ctx)
                logger.info(
                    "destination_run_published",
                    destination_name=destination.name,
                    destination_type=destination.type,
                    table_name=run_ctx.table_name,
                    total_rows=export_signal.total_rows,
                    msg=(
                        f"Published {run_ctx.table_name} on {destination.name}"
                        f"{f' ({export_signal.total_rows:,} rows)' if export_signal.total_rows else ''}"
                    ),
                )
        except Exception as e:
            logger.warning(
                "destination_batch_failed",
                destination_name=destination.name,
                destination_type=destination.type,
                table_name=run_ctx.table_name,
                batch_index=export_signal.batch_index,
                error=str(e),
                msg=f"Failed writing to {destination.name} ({run_ctx.table_name}): {e}",
            )
            record_delivery_failure(destination, e)
            if isinstance(e, DestinationConfigurationError):
                raise
            raise DestinationDeliveryError(destination.name, e) from e

        rows_written = outcome.rows_written if outcome else 0
        record_delivery_success(destination, wrote_rows=rows_written > 0)
        duration_seconds = round(time.monotonic() - started_at, 3)
        logger.info(
            "destination_batch_delivered",
            destination_name=destination.name,
            destination_type=destination.type,
            table_name=run_ctx.table_name,
            batch_index=export_signal.batch_index,
            rows_written=rows_written,
            bytes_written=outcome.bytes_written if outcome else 0,
            duration_seconds=duration_seconds,
            msg=(f"Wrote {rows_written:,} rows to {destination.name} ({run_ctx.table_name}) in {duration_seconds}s"),
        )

    return written


def _record_delivery(
    export_signal: ExportSignalMessage, destination: ExternalDataDestination, outcome: BatchWriteOutcome | None
) -> None:
    """Record the egress of one delivered batch for billing.

    Runs after the processed marker. The unique constraint makes a re-delivered batch insert
    nothing, so it is billed once. A failed save only under-bills the batch, so it logs and the
    batch, which the destination already has, still succeeds. Failing it instead would write an
    append batch twice, and an append has nothing on the destination side to drop the copy.
    """
    rows_written = outcome.rows_written if outcome else 0
    bytes_exported = outcome.bytes_written if outcome else 0
    try:
        # The savepoint keeps a failed insert from aborting a transaction the caller may have open.
        with transaction.atomic():
            ExternalDataDestinationDelivery.objects.for_team(export_signal.team_id, canonical=True).bulk_create(
                [
                    ExternalDataDestinationDelivery(
                        team_id=export_signal.team_id,
                        job_id=export_signal.job_id,
                        destination_id=destination.id,
                        run_uuid=export_signal.run_uuid,
                        batch_index=export_signal.batch_index,
                        rows_written=rows_written,
                        bytes_exported=bytes_exported,
                    )
                ],
                ignore_conflicts=True,
            )
    except Exception as e:
        logger.warning(
            "destination_delivery_record_failed",
            team_id=export_signal.team_id,
            job_id=export_signal.job_id,
            destination_id=str(destination.id),
            run_uuid=export_signal.run_uuid,
            batch_index=export_signal.batch_index,
            bytes_exported=bytes_exported,
            error=str(e),
        )


async def _write(
    writer, export_signal: ExportSignalMessage, batch_ctx: DestinationBatchContext
) -> BatchWriteOutcome | None:
    """Stream the staged parquet into the writer a row group at a time.

    Re-read per destination rather than held once: a staged batch targets around 200 MiB of
    Arrow, and holding it for the whole loop would multiply that by the destination count.
    """
    return await writer.write_batch(aiter_record_batches(export_signal.s3_path), batch_ctx)


def abort_destinations(export_signal: ExportSignalMessage, failure_reason: str = "") -> None:
    """Let each writer drop what a run that will not finish left staged.

    A destination that failed the run with a configuration error is skipped. The same settings
    refuse the abort's connection too, so a try costs connection attempts and drops nothing.
    """
    for destination in external_destinations_for(export_signal):
        if failure_reason and is_configuration_failure_of(failure_reason, destination.name):
            logger.info(
                "destination_abort_skipped_configuration_error",
                destination_name=destination.name,
                destination_type=destination.type,
            )
            continue
        # Aborting writes nothing, so the run's start time is not needed.
        run_ctx = _run_context(export_signal, destination, run_started_at=None)
        try:
            ensure_builtin_destination_writers_registered()
            writer = resolve_destination_writer(run_ctx)
            async_to_sync(writer.abort_run)(run_ctx)
        except Exception as e:
            # Best effort: the next run stages under its own id, so a leftover staging
            # table costs storage rather than correctness.
            logger.warning("destination_abort_failed", destination_type=destination.type, error=str(e))
