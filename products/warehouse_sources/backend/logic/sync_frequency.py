"""Change how often a table syncs from outside the schema API, for a product that keeps a cadence for the tables it reads."""

from datetime import timedelta
from uuid import UUID

from django.db import transaction

import structlog

from posthog.exceptions_capture import capture_exception

from products.data_modeling.backend.facade import api as data_modeling_api
from products.data_warehouse.backend.facade import api as data_warehouse_api
from products.warehouse_sources.backend.facade.types import SettableSyncFrequency
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    sync_frequency_interval_to_sync_frequency,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_source_type_paused
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry

logger = structlog.get_logger(__name__)


def set_schema_sync_frequency(
    team_id: int, schema_id: UUID, interval: timedelta, *, expected_interval: timedelta | None
) -> bool:
    """Save a new sync frequency on a syncing table and re-issue its schedule. Returns whether it changed.

    `expected_interval` is the frequency the caller read when it chose the change. A table whose frequency
    is no longer that keeps it, so a newer change, such as a faster one made in the warehouse, wins.
    A CDC or full-refresh table, a table that is not syncing, a table of a paused or PostHog-managed source,
    and a table whose scheduled full refresh would come sooner than the new interval keep their frequency,
    because the schema API owns those rules. The schedule keeps any pause, such as a billing limit.
    A shorter interval starts a sync now, as the schema API does, so the table does not wait out the old interval.

    A failed schedule update puts the previous frequency back and raises, so the saved frequency matches the
    schedule and the same change can be retried.
    """
    if sync_frequency_interval_to_sync_frequency(interval) not in SettableSyncFrequency.values:
        raise ValueError(f"Sync frequency interval {interval} cannot be set")

    schemas = (
        ExternalDataSchema.objects.select_related("source")
        .filter(team_id=team_id, id=schema_id, should_sync=True)
        .exclude(deleted=True)
        .exclude(source__deleted=True)
    )
    schema = schemas.first()
    if schema is None or schema.source.is_system_managed or not schema.source.supports_scheduled_sync:
        return False
    if is_source_type_paused(team_id, schema.source.source_type):
        return False

    with transaction.atomic():
        # The row lock makes the checks and the save one step, so a concurrent edit is never overwritten.
        schema = schemas.select_for_update(of=("self",)).first()
        if schema is None or not _may_change(schema, interval, expected_interval):
            return False
        previous = schema.sync_frequency_interval
        view_cadences_before = data_modeling_api.snapshot_view_cadences_for_table(team_id, schema.table_id)
        schema.sync_frequency_interval = interval
        schema.save(update_fields=["sync_frequency_interval", "updated_at"])

    try:
        has_schedule = data_warehouse_api.external_data_workflow_exists(str(schema.id))
        if has_schedule:
            data_warehouse_api.sync_external_data_job_workflow(schema, create=False, should_sync=True, keep_paused=True)
    except Exception:
        _restore_frequency(schema, interval, previous)
        raise
    if has_schedule and (previous is None or interval < previous):
        _sync_now(schema)
    data_modeling_api.reschedule_views_if_cadence_changed(team_id, [view_cadences_before])
    return True


def _may_change(schema: ExternalDataSchema, interval: timedelta, expected_interval: timedelta | None) -> bool:
    current = schema.sync_frequency_interval
    if current != expected_interval or current == interval:
        return False
    if schema.is_cdc or schema.sync_type in (None, ExternalDataSchema.SyncType.FULL_REFRESH):
        return False
    return schema.full_refresh_interval_days is None or timedelta(days=schema.full_refresh_interval_days) >= interval


def _restore_frequency(schema: ExternalDataSchema, interval: timedelta, previous: timedelta | None) -> None:
    with transaction.atomic():
        current = ExternalDataSchema.objects.select_for_update(of=("self",)).filter(id=schema.id).first()
        # A change made since this one is the newest choice, so it stays.
        if current is None or current.sync_frequency_interval != interval:
            return
        current.sync_frequency_interval = previous
        current.save(update_fields=["sync_frequency_interval", "updated_at"])


def _sync_now(schema: ExternalDataSchema) -> None:
    # The new cadence is already scheduled, so a refused or failed start only waits for the next run.
    try:
        if data_warehouse_api.is_any_external_data_schema_paused(schema.team_id):
            return
        if SourceRegistry.get_source(schema.source.source_type).manual_sync_refusal(schema.source) is not None:
            return
        data_warehouse_api.trigger_external_data_workflow(schema)
    except Exception as error:
        capture_exception(error)
        logger.exception("Could not start a sync after the sync frequency got shorter", schema_id=str(schema.id))
