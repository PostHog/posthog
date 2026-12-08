"""Change how often a table syncs from outside the schema API, for a product that keeps a cadence for the tables it reads."""

from datetime import timedelta
from uuid import UUID

import structlog

from posthog.exceptions_capture import capture_exception

from products.data_modeling.backend.facade import api as data_modeling_api
from products.data_warehouse.backend.facade import api as data_warehouse_api
from products.warehouse_sources.backend.facade.types import SettableSyncFrequency
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    sync_frequency_interval_to_sync_frequency,
)
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry

logger = structlog.get_logger(__name__)


def set_schema_sync_frequency(team_id: int, schema_id: UUID, interval: timedelta) -> bool:
    """Save a new sync frequency on a syncing table and re-issue its schedule. Returns whether it changed.

    A CDC table, a table that is not syncing, and a table whose scheduled full refresh would come
    sooner than the new interval keep their frequency, because the schema API owns those rules.
    The schedule keeps any pause, such as a billing limit. A shorter interval starts a sync now,
    as the schema API does, so the table does not wait out the old interval.
    """
    if sync_frequency_interval_to_sync_frequency(interval) not in SettableSyncFrequency.values:
        raise ValueError(f"Sync frequency interval {interval} cannot be set")

    schema = (
        ExternalDataSchema.objects.select_related("source")
        .filter(team_id=team_id, id=schema_id, should_sync=True)
        .exclude(deleted=True)
        .exclude(source__deleted=True)
        .first()
    )
    if schema is None or schema.is_cdc or not schema.source.supports_scheduled_sync:
        return False
    previous = schema.sync_frequency_interval
    if previous == interval:
        return False
    if schema.full_refresh_interval_days is not None and timedelta(days=schema.full_refresh_interval_days) < interval:
        return False

    view_cadences_before = data_modeling_api.snapshot_view_cadences_for_table(team_id, schema.table_id)
    schema.sync_frequency_interval = interval
    schema.save(update_fields=["sync_frequency_interval", "updated_at"])

    if data_warehouse_api.external_data_workflow_exists(str(schema.id)):
        data_warehouse_api.sync_external_data_job_workflow(schema, create=False, should_sync=True, keep_paused=True)
        if previous is None or interval < previous:
            _sync_now(schema)
    data_modeling_api.reschedule_views_if_cadence_changed(team_id, [view_cadences_before])
    return True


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
