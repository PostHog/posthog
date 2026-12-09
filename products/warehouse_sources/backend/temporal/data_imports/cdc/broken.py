"""Mark a CDC source as broken.

When change data capture can no longer make progress on its own — the safety net dropped
the slot after critical lag, or an extraction hit a missing slot/publication — the source
must move to an explicit, user-visible "broken" state instead of silently retrying forever.

This persists the broken state across three surfaces that the UI and health check already read:

- ``source.status = ERROR`` — the source-level "something is wrong" signal.
- per-CDC-schema ``sync_type_config["cdc_broken"]`` plus ``status=FAILED`` / friendly ``latest_error``.
- the Temporal extraction schedule and each marked table's schedule are paused so they stop firing
  against a resource that is gone.

Clearing ``cdc_broken`` and unpausing the schedules (done by ``repair_cdc``) restores operation — see
the recovery contract in that API action.
"""

from __future__ import annotations

import typing
import datetime as dt

from django.db import transaction

import structlog
import posthoganalytics

from posthog.utils import get_machine_id

from products.data_warehouse.backend.facade import api as data_warehouse_api
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    ExternalDataSchema,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import CDCErrorCategory, cdc_error_info
from products.warehouse_sources.backend.temporal.data_imports.cdc.repair import repair_lock
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import management_connection_for_source
from products.warehouse_sources.backend.temporal.data_imports.workflow_activities.create_job_model import (
    _build_schema_snapshot,
)

if typing.TYPE_CHECKING:
    from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import CDCSourceAdapter

logger = structlog.get_logger(__name__)

SELF_MANAGED_LAG_REASON = "critical_lag_self_managed"
AUTO_DROPPED_LAG_REASON = "auto_dropped_critical_lag"
_SCHEDULE_LOOKUP_TIMEOUT = dt.timedelta(seconds=10)
# A run stamps its tables when it ends, and a run may take up to the capture activity's two-hour
# timeout. Below that age a long run that is still going looks the same as a missing schedule.
_STALE_CAPTURE_FLOOR = dt.timedelta(hours=2)
_STALE_CAPTURE_INTERVALS = 3

# Markers that report a lost slot or publication. A recreated slot resolves them. Billing and a
# customer-owned slot's lag have causes of their own, so their markers stay.
_SLOT_LOSS_REASONS = (
    AUTO_DROPPED_LAG_REASON,
    CDCErrorCategory.SLOT_MISSING.value,
    CDCErrorCategory.PUBLICATION_MISSING.value,
)


def mark_cdc_broken(
    source: ExternalDataSource,
    reason: str,
    message: str,
    *,
    pause: bool = True,
    create_visibility_jobs: bool = True,
    notify: bool = True,
    **extra: typing.Any,
) -> None:
    """Move a CDC source into the broken state.

    ``reason`` is a stable machine code (e.g. ``"auto_dropped_critical_lag"``); ``message`` is the
    friendly, credential-safe copy shown to the user. ``pause`` controls whether the extraction
    schedule is paused — left on for PostHog-managed breakage (the slot is gone, retrying is futile)
    and turned off for self-managed critical lag, whose customer-owned slot may still recover.
    ``create_visibility_jobs`` is turned off by callers inside a run (the extraction activity),
    which already record their own FAILED job rows. ``notify`` turned off sends no failure digest and
    no in-app notification, for a team that is not meant to hear about it. ``extra`` keys (e.g. ``lag_mb``) are merged
    into the persisted ``cdc_broken`` marker.
    """
    log = logger.bind(source_id=str(source.id), team_id=source.team_id, reason=reason)

    broken_marker = {"reason": reason, "at": dt.datetime.now(tz=dt.UTC).isoformat(), **extra}
    # The source row lock serializes this with clear_broken_markers, which must not
    # see the source status and the markers half-written.
    with transaction.atomic():
        ExternalDataSource.objects.select_for_update(of=("self",)).get(id=source.id, team_id=source.team_id)
        source.status = ExternalDataSource.Status.ERROR
        source.save(update_fields=["status", "updated_at"])

        cdc_schemas = list(
            ExternalDataSchema.objects.filter(
                source=source,
                sync_type=ExternalDataSchema.SyncType.CDC,
                should_sync=True,
            ).exclude(deleted=True)
        )
        # The sweeper re-marks an unrepaired source on every sweep while the condition persists.
        # Report once: only schemas newly entering this broken state produce failure-digest
        # evidence, otherwise an ongoing condition would re-email the team daily and pile a
        # synthetic FAILED run per sweep onto the Syncs tab.
        newly_broken = [
            schema
            for schema in cdc_schemas
            if ((schema.sync_type_config or {}).get("cdc_broken") or {}).get("reason") != reason
        ]
        for schema in cdc_schemas:
            # Locked merge so a concurrent API PATCH of sync_type_config can't clobber the marker.
            update_sync_type_config_keys(
                schema.id,
                source.team_id,
                updates={"cdc_broken": broken_marker},
                extra_model_fields={
                    "status": ExternalDataSchema.Status.FAILED,
                    "latest_error": message,
                },
            )

    if pause:
        _pause_schedules(source, cdc_schemas, log)

    # Breakage often originates outside a run (the lag sweeper), so no FAILED job row exists.
    # The failure digest email needs one: its schema query requires a failed job newer than the
    # last notification, and the daily catch-up selects teams by recent failed jobs.
    if newly_broken and notify:
        if create_visibility_jobs:
            _create_failure_visibility_jobs(source, newly_broken, message, log)
        _schedule_failure_digest(source, log)

    if notify:
        _notify(source, message, log)
    _capture(source, reason, paused=pause, log=log)

    log.warning("cdc_marked_broken", schemas=len(cdc_schemas), newly_broken=len(newly_broken), paused=pause)


def broken_for_another_reason(source: ExternalDataSource, reason: str) -> bool:
    """Whether a table that `mark_cdc_broken` would mark already holds a marker with a different reason.

    A table whose sync is off keeps the marker it had, so it must not count.
    """
    return (
        ExternalDataSchema.objects.filter(
            team_id=source.team_id,
            source=source,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config__has_key="cdc_broken",
        )
        .exclude(deleted=True)
        .exclude(sync_type_config__cdc_broken__reason=reason)
        .exists()
    )


def _capture_paused(syncing_tables: typing.Sequence[ExternalDataSchema]) -> bool:
    # A capture pause holds the schedule paused on purpose, and a paused schedule is never missing.
    return any((table.sync_type_config or {}).get("cdc_extraction_paused") for table in syncing_tables)


def _capture_is_stale(syncing_tables: typing.Sequence[ExternalDataSchema], now: dt.datetime) -> bool:
    """Whether no capture run has completed for these tables for longer than their schedule explains.

    Every completed run stamps `cdc_last_run_at` on each syncing table. A source that writes little
    WAL can lose its schedule and never lag enough to show it, so the run stamps are the signal.
    """
    last_runs = []
    for table in syncing_tables:
        try:
            last_run = dt.datetime.fromisoformat((table.sync_type_config or {})["cdc_last_run_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if last_run.tzinfo is not None:
            last_runs.append(last_run)
    if not last_runs:
        return True
    interval = data_warehouse_api.cdc_min_interval(t.sync_frequency_interval for t in syncing_tables)
    return now - max(last_runs) > max(_STALE_CAPTURE_INTERVALS * interval, _STALE_CAPTURE_FLOOR)


def tables_wait_for_repair(source: ExternalDataSource) -> bool:
    """Whether a broken marker holds this source's CDC table schedules paused, for Repair CDC to unpause.

    A marker set with `pause=False` leaves the schedules running, so it does not count: self-managed
    critical lag, and a billing stop that kept the slot. A lost slot found after capture stopped is
    marked without a pause too, but still counts, because a restored schedule would recreate the slot and
    resnapshot without a person. A table with sync off counts, because every path that lifts a marker
    lifts it from those tables too.
    """
    return (
        ExternalDataSchema.objects.filter(
            team_id=source.team_id,
            source=source,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config__has_key="cdc_broken",
        )
        .exclude(deleted=True)
        .exclude(sync_type_config__cdc_broken__reason=SELF_MANAGED_LAG_REASON)
        .exclude(sync_type_config__cdc_broken__has_key="slot_kept")
        .exists()
    )


def _syncing_cdc_tables(source: ExternalDataSource) -> list[ExternalDataSchema]:
    return list(
        ExternalDataSchema.objects.filter(
            team_id=source.team_id, source=source, sync_type=ExternalDataSchema.SyncType.CDC, should_sync=True
        )
        .exclude(deleted=True)
        .only("sync_type_config", "sync_frequency_interval")
    )


def mark_lost_slot_broken(source: ExternalDataSource, adapter: CDCSourceAdapter[typing.Any]) -> bool:
    """Mark a source broken whose slot is gone while its capture no longer runs. Returns whether it was marked.

    A capture run that finds the slot gone recreates it and resnapshots on its own, so a source whose
    capture still runs needs nothing. One whose capture stopped would sit behind tables that read
    Completed until someone noticed, so it gets the marker that offers Repair CDC.
    """
    syncing_tables = _syncing_cdc_tables(source)
    if (
        not syncing_tables
        or tables_wait_for_repair(source)
        or not _capture_is_stale(syncing_tables, dt.datetime.now(tz=dt.UTC))
    ):
        return False
    # A repair keeps the stale run stamps and recreates the slot, so the slot is checked again under the
    # repair lock, where no repair can be running or start before the marker lands.
    with repair_lock(source) as acquired:
        if not acquired or tables_wait_for_repair(source):
            return False
        with management_connection_for_source(adapter, source, connect_timeout=10) as (conn, target):
            if adapter.stream_exists(conn, target):
                return False
        category = CDCErrorCategory.SLOT_MISSING
        # Capture has already stopped, so pausing gains nothing, and a capture run that recovers the slot later
        # lifts the marker with no paused schedule left behind.
        mark_cdc_broken(source, category.value, cdc_error_info(category).friendly_message, pause=False)
    return True


def restore_missing_extraction_schedule(source: ExternalDataSource, *, lagging: bool = True) -> bool:
    """Recreate the extraction schedule of a source that has syncing CDC tables but no schedule.

    Without the schedule nothing reads the slot, while the tables' own load jobs keep succeeding,
    so nothing else notices. A source that is not `lagging` pays for the Temporal lookup only once
    its capture stops recording runs. Returns whether the schedule was recreated.
    """
    syncing_tables = _syncing_cdc_tables(source)
    # A marker that waits for repair keeps the schedule paused on purpose. Capture would only fail
    # against the lost slot, so Repair CDC recreates the schedule instead.
    if not syncing_tables or tables_wait_for_repair(source):
        return False
    if not lagging and (
        _capture_paused(syncing_tables) or not _capture_is_stale(syncing_tables, dt.datetime.now(tz=dt.UTC))
    ):
        return False
    if data_warehouse_api.cdc_extraction_schedule_exists(str(source.id), timeout=_SCHEDULE_LOOKUP_TIMEOUT):
        return False
    data_warehouse_api.sync_cdc_extraction_schedule(source)
    return True


def clear_recovered_self_managed_lag(source: ExternalDataSource) -> int:
    """Lift the ``critical_lag_self_managed`` marker once the slot's lag is back under the warning threshold.

    PostHog never drops a self-managed slot, so this marker reports a condition, not lost state.
    Left in place it keeps absorbing every status update and makes resume refuse the source,
    long after the customer has recovered. Returns how many schemas were cleared.
    """
    return clear_broken_markers(source, reason=SELF_MANAGED_LAG_REASON)


def marks_slot_loss(schema: ExternalDataSchema) -> bool:
    """Whether this table carries a marker that a recreated slot resolves."""
    return ((schema.sync_type_config or {}).get("cdc_broken") or {}).get("reason") in _SLOT_LOSS_REASONS


def clear_slot_loss_markers(source: ExternalDataSource) -> int:
    """Lift the markers of a lost slot once capture has recreated it. Returns how many schemas were cleared.

    Left in place, a marker keeps each table's status on the old error, and every check that reads
    ``cdc_halted`` treats the table as halted although it streams again.
    """
    return sum(clear_broken_markers(source, reason=reason) for reason in _SLOT_LOSS_REASONS)


def clear_broken_markers(source: ExternalDataSource, **marker_fields: typing.Any) -> int:
    """Remove each ``cdc_broken`` marker whose fields match ``marker_fields``, and set the source back to
    Running once no schema is still marked. Returns how many schemas were cleared.
    """
    lookup = {f"sync_type_config__cdc_broken__{key}": value for key, value in marker_fields.items()}

    def _clear(config: dict[str, typing.Any]) -> None:
        marker = config.get("cdc_broken") or {}
        if marker and all(marker.get(key) == value for key, value in marker_fields.items()):
            config.pop("cdc_broken")

    marked = ExternalDataSchema.objects.filter(team_id=source.team_id, source=source, **lookup)
    if not marked.exists():
        return 0
    # Source lock first, the order mark_cdc_broken takes, so a concurrent re-mark cannot interleave.
    with transaction.atomic():
        locked = ExternalDataSource.objects.select_for_update(of=("self",)).get(id=source.id, team_id=source.team_id)
        schema_ids = list(
            ExternalDataSchema.objects.filter(team_id=source.team_id, source=source, **lookup).values_list(
                "id", flat=True
            )
        )
        for schema_id in schema_ids:
            update_sync_type_config_keys(schema_id, source.team_id, mutate=_clear)
        still_broken = ExternalDataSchema.objects.filter(
            team_id=source.team_id, source=source, sync_type_config__has_key="cdc_broken"
        ).exists()
        if schema_ids and not still_broken:
            locked.status = ExternalDataSource.Status.RUNNING
            locked.save(update_fields=["status", "updated_at"])
    return len(schema_ids)


def _create_failure_visibility_jobs(
    source: ExternalDataSource,
    cdc_schemas: list[ExternalDataSchema],
    message: str,
    log: typing.Any,
) -> None:
    now = dt.datetime.now(tz=dt.UTC)
    for schema in cdc_schemas:
        try:
            ExternalDataJob.objects.create(
                team_id=source.team_id,
                pipeline_id=source.id,
                schema=schema,
                status=ExternalDataJob.Status.FAILED,
                rows_synced=0,
                latest_error=message,
                pipeline_version=ExternalDataJob.PipelineVersion.V3,
                finished_at=now,
                schema_snapshot=_build_schema_snapshot(schema),
            )
        except Exception:
            log.warning("cdc_broken_visibility_job_failed", schema_id=str(schema.id), exc_info=True)


def _schedule_failure_digest(source: ExternalDataSource, log: typing.Any) -> None:
    try:
        # Deferred: the tasks module pulls Celery wiring onto the import path.
        from products.data_warehouse.backend.facade.tasks import schedule_external_data_failure_digest

        schedule_external_data_failure_digest(source.team_id, trigger="cdc")
    except Exception:
        # Best-effort: the daily catch-up still delivers via the visibility job rows.
        log.warning("cdc_broken_digest_schedule_failed", exc_info=True)


def _pause_schedules(source: ExternalDataSource, cdc_schemas: list[ExternalDataSchema], log: typing.Any) -> None:
    # Deferred: data_load.service participates in the CDC schedule<->workflow import cycle.
    from products.data_warehouse.backend.facade.api import pause_cdc_extraction_schedule, pause_external_data_schedule

    # Best-effort: a failed pause must not block persisting the broken state.
    try:
        pause_cdc_extraction_schedule(str(source.id))
    except Exception:
        log.warning("cdc_broken_pause_schedule_failed", exc_info=True)
    # A table's schedule would otherwise keep firing against a source with no slot, and every tick
    # would record a failed or billing-blocked job until someone repairs the source.
    for schema in cdc_schemas:
        try:
            pause_external_data_schedule(str(schema.id))
        except Exception:
            log.warning("cdc_broken_pause_table_schedule_failed", schema_id=str(schema.id), exc_info=True)


def _notify(source: ExternalDataSource, message: str, log: typing.Any) -> None:
    try:
        from products.notifications.backend.facade.api import (
            NotificationData,
            NotificationType,
            Priority,
            TargetType,
            create_notification,
        )

        create_notification(
            NotificationData(
                team_id=source.team_id,
                notification_type=NotificationType.PIPELINE_FAILURE,
                priority=Priority.NORMAL,
                title="Change data capture needs attention",
                body=message,
                target_type=TargetType.TEAM,
                target_id=str(source.team_id),
            )
        )
    except Exception:
        log.warning("cdc_broken_notification_failed", exc_info=True)


def _capture(source: ExternalDataSource, reason: str, *, paused: bool, log: typing.Any) -> None:
    try:
        posthoganalytics.capture(
            distinct_id=get_machine_id(),
            event="cdc marked broken",
            properties={
                "team_id": source.team_id,
                "source_id": str(source.id),
                "reason": reason,
                "paused": paused,
            },
        )
    except Exception:
        log.warning("cdc_broken_capture_failed", exc_info=True)
