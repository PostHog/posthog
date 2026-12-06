"""Start a single external-data-job run outside the schema's Temporal schedule.

The schedule's stored input is always billable, so a run that must not be charged, or that must
stage a reset first, cannot go through it. Operators reach this from "Trigger sync" in PostHog Admin; a bulk cleanup
reaches it from the `resync_schemas_non_billable` management command. Those two share the sequence
here so they cannot drift.

The partition-tuning actions still hold their own copy in `logic/partitioning.py`. They stage
arbitrary partition keys and skip the CDC re-snapshot, so folding them in would change their
behavior rather than just their shape.
"""

import time
import uuid
from typing import Any

from django.conf import settings

from asgiref.sync import async_to_sync
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy

from posthog.dataclasses import frozen
from posthog.temporal.utils import ExternalDataWorkflowInputs

from products.data_warehouse.backend.facade.api import (
    a_unpause_external_data_schedule,
    pause_external_data_schedule,
    unpause_external_data_schedule,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import (
    CDC_SNAPSHOT_LANE_KEY,
    ExternalDataSchema,
    update_sync_type_config_keys,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.snapshot_lane import (
    BUFFER_LANE,
    cancel_sync_that_could_hand_over,
)


@frozen
class AdHocSyncTrigger:
    workflow_id: str
    # True only when this call paused the schedule, so the caller can say whether it will auto-unpause.
    schedule_paused_now: bool


class SchedulePauseError(Exception):
    """Pausing the schedule failed, so no run was started and nothing was staged."""


class WorkflowStartError(Exception):
    """The workflow failed to start. Any pause taken by this call has been rolled back."""


class SyncStillRunningError(Exception):
    """A CDC table's running sync could still hand over, so nothing was staged. Its cancel was requested."""


@async_to_sync
async def start_external_data_workflow(client: Client, workflow_id: str, inputs: ExternalDataWorkflowInputs) -> None:
    await client.start_workflow(
        "external-data-job",
        inputs,
        id=workflow_id,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
        task_queue=settings.DATA_WAREHOUSE_TASK_QUEUE,
    )


@async_to_sync
async def is_schedule_paused(client: Client, schedule_id: str) -> bool:
    """Best-effort check whether the per-schema Temporal schedule is currently paused.

    Returns False if the schedule does not exist or describe fails — the caller
    treats that as 'no schedule to pause' and proceeds without pausing.
    """
    handle = client.get_schedule_handle(schedule_id)
    try:
        desc = await handle.describe()
    except Exception:
        return False
    return bool(desc.schedule.state.paused)


def trigger_ad_hoc_sync(
    client: Client,
    schema: ExternalDataSchema,
    *,
    billable: bool,
    reset_pipeline: bool,
    workflow_id_prefix: str,
) -> AdHocSyncTrigger:
    """Pause the schedule, stage the reset when asked, and start one run.

    Pausing comes first because Temporal's "OnlyOne" overlap policy is per-schedule, not across a
    schedule plus an ad-hoc workflow, so without it the scheduled run can race this one. A schedule
    the caller already paused by hand is left alone, so this does not undo their action.
    """
    # A sync that hands over after a CDC reset leaves the reset pending on a streaming table, whose next
    # run wipes it. This call starts its own run, so it cannot leave the reset to capture.
    if reset_pipeline and schema.is_cdc and cancel_sync_that_could_hand_over(schema):
        raise SyncStillRunningError("A sync of this table is still stopping. Retry in a minute.")

    was_paused = is_schedule_paused(client, str(schema.id))
    paused_now = False
    if not was_paused:
        try:
            pause_external_data_schedule(str(schema.id))
            paused_now = True
        except Exception as e:
            raise SchedulePauseError(str(e)) from e

    # Single write: the reset, the CDC re-snapshot, and the auto-unpause marker in one round-trip.
    # reset_pipeline goes on sync_type_config rather than the workflow input because the pipeline
    # pops it after the first reset; on the input every activity retry would re-read True and wipe
    # Delta plus the cursor, restarting from row 0.
    config_before = dict(schema.sync_type_config or {})
    initial_sync_complete_before = schema.initial_sync_complete

    updates: dict[str, Any] = {}
    removes: list[str] = []
    extra_model_fields: dict[str, Any] = {}
    if reset_pipeline:
        updates["reset_pipeline"] = True
        # A streaming CDC schema's run consumes the change buffer, which a reset cannot restart. Flip it
        # back to snapshot so this run does a full re-snapshot. The job is created non-billable when
        # the caller asks for that, and on completion set_initial_sync_complete transitions it back to
        # streaming, so ongoing CDC stays billable. The save must precede the workflow start so the
        # source reloads cdc_mode="snapshot" instead of racing on stale "streaming".
        if schema.is_cdc and schema.cdc_mode == "streaming":
            # Without the marker, the next capture run would empty the buffer under the new snapshot,
            # deleting changes an in-flight run wrote.
            updates[CDC_SNAPSHOT_LANE_KEY] = BUFFER_LANE
            updates["cdc_mode"] = "snapshot"
            removes.append("cdc_last_log_position")
            extra_model_fields["initial_sync_complete"] = False
    workflow_id = f"{schema.id}-{workflow_id_prefix}-{int(time.time())}"
    # A schedule that an earlier ad-hoc run paused carries its marker, so this run takes it over.
    # Otherwise only the earlier run could resume the schedule, and that run already ended.
    if paused_now or config_before.get("admin_unpause_schedule_after_run"):
        updates["admin_unpause_schedule_after_run"] = workflow_id
    staged = bool(updates or removes or extra_model_fields)
    if staged:
        # Merged under the row lock: capture writes this config concurrently, and saving the copy
        # loaded above would revert whatever it wrote since.
        schema.sync_type_config = update_sync_type_config_keys(
            schema.id,
            schema.team_id,
            updates=updates,
            removes=removes,
            extra_model_fields=extra_model_fields or None,
        )
        schema.initial_sync_complete = extra_model_fields.get("initial_sync_complete", schema.initial_sync_complete)

    inputs = ExternalDataWorkflowInputs(
        team_id=schema.team_id,
        external_data_source_id=schema.source.id,
        external_data_schema_id=schema.id,
        billable=billable,
        reset_pipeline=None,
    )
    try:
        start_external_data_workflow(client, workflow_id, inputs)
    except Exception as e:
        # Two things have to come undone here, or a run that never started still changes behavior.
        # The unpause marker is only read by a workflow that never began, so the schedule would stay
        # paused forever. And the staged reset would be consumed by the next *scheduled* run, which
        # would wipe the Delta table, or re-snapshot a CDC schema whose log position staging already
        # deleted. Every staged key goes back to its prior value, the deleted ones included, and
        # keys other writers set in the meantime survive.
        if paused_now:
            try:
                unpause_external_data_schedule(str(schema.id))
            except Exception:
                pass
        if staged:
            staged_keys = [*updates, *removes]
            try:
                schema.sync_type_config = update_sync_type_config_keys(
                    schema.id,
                    schema.team_id,
                    updates={key: config_before[key] for key in staged_keys if key in config_before},
                    removes=[key for key in staged_keys if key not in config_before],
                    extra_model_fields={"initial_sync_complete": initial_sync_complete_before},
                )
                schema.initial_sync_complete = initial_sync_complete_before
            except Exception:
                pass
        raise WorkflowStartError(str(e)) from e

    return AdHocSyncTrigger(workflow_id=workflow_id, schedule_paused_now=paused_now)


def resume_schedule_after_ad_hoc_run(schema_id: str | uuid.UUID, team_id: int, job_id: str | uuid.UUID) -> bool:
    """Unpause the schedule that an ad-hoc run paused, and return whether it did.

    Call this only after the job commits its Completed status. Any other outcome keeps the schedule
    paused, so a person looks at the schema before syncs resume. It is safe to repeat: unpausing a
    running schedule does nothing, and the marker goes only after the unpause succeeds.
    """
    schema = ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id).only("sync_type_config").first()
    marker = (schema.sync_type_config or {}).get("admin_unpause_schedule_after_run") if schema else None
    if not marker:
        return False
    # The marker holds the ad-hoc workflow id, so a run that was already loading when the pause landed
    # cannot resume the schedule and hand the staged reset to the next billable scheduled run. A
    # legacy `True` marker has no id and matches any run.
    if isinstance(marker, str):
        job_workflow_id = (
            ExternalDataJob.objects.filter(id=job_id, team_id=team_id).values_list("workflow_id", flat=True).first()
        )
        if job_workflow_id != marker:
            return False
    _unpause_schedule(schema_id)
    update_sync_type_config_keys(schema_id, team_id, removes=["admin_unpause_schedule_after_run"])
    return True


def resume_schedule_after_skipped_ad_hoc_run(schema_id: str | uuid.UUID, team_id: int, workflow_id: str) -> bool:
    """Unpause the schedule that an ad-hoc run paused when that run stood down before it made a job.

    A run that stands down (a deferred failure streak, a CDC table with nothing to load, or a lock that
    another run holds) never completes a job, so `resume_schedule_after_ad_hoc_run` never runs for it and
    the schedule stays paused. Anything the run staged, such as a repartition target, stays for the next
    scheduled run. Returns whether it unpaused. The marker goes only after the unpause succeeds.
    """
    schema = ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id).only("sync_type_config").first()
    config = (schema.sync_type_config or {}) if schema else {}
    marker = config.get("admin_unpause_schedule_after_run")
    # Only the run that the marker names. A legacy `True` marker cannot say which run paused the schedule.
    if not workflow_id or not isinstance(marker, str) or marker != workflow_id:
        return False
    # Scheduled runs are billable, so the next one must not take over a reset that a non-billable run staged.
    if config.get("reset_pipeline"):
        return False
    _unpause_schedule(schema_id)

    def drop_marker(locked_config: dict[str, Any]) -> None:
        # A later ad-hoc run can take over the marker while this one unpaused, and its marker must stay.
        if locked_config.get("admin_unpause_schedule_after_run") == workflow_id:
            locked_config.pop("admin_unpause_schedule_after_run")

    update_sync_type_config_keys(schema_id, team_id, mutate=drop_marker)
    return True


def _unpause_schedule(schema_id: str | uuid.UUID) -> None:
    # The async variant connects and unpauses in one coroutine, so the Temporal client stays on the
    # event loop that created it. The sync variant runs those two steps on separate loops.
    async_to_sync(a_unpause_external_data_schedule)(str(schema_id))
