"""Syncs per-scanner schedules with the ReplayScanner table on every tick, and reaps orphaned observations."""

import asyncio
import datetime as dt
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception

from posthog.scheduling.jitter import deterministic_offset
from posthog.temporal.common.base import PostHogWorkflow

from products.replay_vision.backend.temporal.constants import (
    COMPLETE_OBSERVATION_REQUESTS_TIMEOUT,
    PLAN_SCANNER_SCHEDULE_OPS_SCHEDULE_TO_CLOSE,
    PLAN_SCANNER_SCHEDULE_OPS_TIMEOUT,
    REAP_BACKFILL_SCHEDULES_HEARTBEAT_TIMEOUT,
    REAP_BACKFILL_SCHEDULES_SCHEDULE_TO_CLOSE,
    REAP_BACKFILL_SCHEDULES_TIMEOUT,
    REAP_ORPHANED_OBSERVATIONS_HEARTBEAT_TIMEOUT,
    REAPER_MAX_ATTEMPTS,
    REAPER_OP_SCHEDULE_TO_CLOSE,
    REAPER_OP_TIMEOUT,
    RECONCILE_SCHEDULE_OP_SCHEDULE_TO_CLOSE,
    RECONCILE_SCHEDULE_OP_TIMEOUT,
    RECONCILER_ACTIVITY_PRIORITY,
    RECONCILER_EXECUTION_TIMEOUT,
    RECONCILER_INTERVAL,
    RECONCILER_SCHEDULE_ID,
    RECONCILER_WORKFLOW_ID,
    RECONCILER_WORKFLOW_NAME,
)
from products.replay_vision.backend.temporal.reconciler_types import (
    DeleteScannerScheduleActivityInputs,
    ReconcileScannerSchedulesInputs,
    ReconcileScannerSchedulesResult,
    UpsertScannerScheduleActivityInputs,
)

if TYPE_CHECKING:
    from temporalio.client import Client

# `activities` pulls in Django, which the workflow sandbox can't safely re-import.
with workflow.unsafe.imports_passed_through():
    from products.replay_vision.backend.temporal.activities.backfill import reap_backfill_schedules_activity
    from products.replay_vision.backend.temporal.activities.complete_observation_requests import (
        complete_observation_requests_activity,
    )
    from products.replay_vision.backend.temporal.activities.reap_childless_inline_scanners import (
        reap_childless_inline_scanners_activity,
    )
    from products.replay_vision.backend.temporal.activities.reap_orphaned_observations import (
        reap_orphaned_observations_activity,
    )
    from products.replay_vision.backend.temporal.activities.reconciler_activities import (
        delete_scanner_schedule_activity,
        plan_scanner_schedule_ops_activity,
        upsert_scanner_schedule_activity,
    )
    from products.replay_vision.backend.temporal.activities.start_launched_scanners import (
        start_launched_scanners_activity,
    )


RECONCILE_PLAN_IN_ACTIVITY_PATCH = "replay-vision-reconcile-plan-in-activity-2026-12"
RECONCILE_CONCURRENT_REAPERS_PATCH = "replay-vision-reconcile-concurrent-reapers-2026-12"


@workflow.defn(name=RECONCILER_WORKFLOW_NAME)
class ReconcileScannerSchedulesWorkflow(PostHogWorkflow):
    inputs_cls = ReconcileScannerSchedulesInputs
    inputs_optional = True

    @workflow.run
    async def run(self, inputs: ReconcileScannerSchedulesInputs) -> ReconcileScannerSchedulesResult:
        if workflow.patched(RECONCILE_CONCURRENT_REAPERS_PATCH):
            # Run back to back, the phases outgrew the execution timeout and cut off whichever reaper ran last.
            (result, systemic_failure), _ = await asyncio.gather(
                self._sync_schedules(), self._run_reapers(concurrently=True)
            )
        else:
            result, systemic_failure = await self._sync_schedules()
            await self._run_reapers(concurrently=False)
        if systemic_failure is not None:
            raise systemic_failure
        return result

    async def _run_reapers(self, *, concurrently: bool) -> None:
        # Each reaper is best-effort and isolated: one failure must not stop the others, and none of
        # them may stop schedule sync.
        reapers: list[tuple[str, Callable[[], Awaitable[None]]]] = [
            (
                "replay_vision.reap_orphaned_observations_failed",
                lambda: self._run_reaper(
                    reap_orphaned_observations_activity,
                    heartbeat_timeout=REAP_ORPHANED_OBSERVATIONS_HEARTBEAT_TIMEOUT,
                ),
            ),
            (
                "replay_vision.reap_childless_inline_scanners_failed",
                lambda: self._run_reaper(reap_childless_inline_scanners_activity),
            ),
            (
                "replay_vision.reap_backfill_schedules_failed",
                # A full schedule listing outlives the short reaper attempt, so this one keeps a long
                # attempt and leans on heartbeats to detect a dead worker.
                lambda: self._run_reaper(
                    reap_backfill_schedules_activity,
                    heartbeat_timeout=REAP_BACKFILL_SCHEDULES_HEARTBEAT_TIMEOUT,
                    start_to_close_timeout=REAP_BACKFILL_SCHEDULES_TIMEOUT,
                    schedule_to_close_timeout=REAP_BACKFILL_SCHEDULES_SCHEDULE_TO_CLOSE,
                ),
            ),
            (
                "replay_vision.start_launched_scanners_failed",
                lambda: self._run_reaper(start_launched_scanners_activity),
            ),
            (
                "replay_vision.complete_observation_requests_failed",
                lambda: self._run_reaper(
                    complete_observation_requests_activity,
                    start_to_close_timeout=COMPLETE_OBSERVATION_REQUESTS_TIMEOUT,
                ),
            ),
        ]

        async def isolated(failure_event: str, run_reaper: Callable[[], Awaitable[None]]) -> None:
            try:
                await run_reaper()
            except Exception:
                workflow.logger.exception(failure_event)

        if concurrently:
            await asyncio.gather(*(isolated(event, run_reaper) for event, run_reaper in reapers))
        else:
            for event, run_reaper in reapers:
                await isolated(event, run_reaper)

    async def _sync_schedules(self) -> tuple[ReconcileScannerSchedulesResult, ApplicationError | None]:
        """Converge per-scanner schedules with the table. Returns the result plus a systemic failure to
        raise once the rest of the tick is done."""
        workflow.deprecate_patch(RECONCILE_PLAN_IN_ACTIVITY_PATCH)
        try:
            plan = await workflow.execute_activity(
                plan_scanner_schedule_ops_activity,
                start_to_close_timeout=PLAN_SCANNER_SCHEDULE_OPS_TIMEOUT,
                schedule_to_close_timeout=PLAN_SCANNER_SCHEDULE_OPS_SCHEDULE_TO_CLOSE,
                retry_policy=RetryPolicy(maximum_attempts=3),
                priority=RECONCILER_ACTIVITY_PRIORITY,
            )
        except ActivityError as err:
            if is_cancelled_exception(err):
                raise
            # Returned rather than raised, so the reapers still run on a tick that cannot plan.
            return ReconcileScannerSchedulesResult(), ApplicationError(
                f"reconciler: planning failed: {err.cause or err}"
            )
        upsert_team_ids = {op.scanner_id: op.team_id for op in plan.upserts}
        to_upsert = list(upsert_team_ids)
        to_delete = plan.deletes

        upsert_results, delete_results = await asyncio.gather(
            self._fan_out(
                to_upsert,
                lambda sid: workflow.execute_activity(
                    upsert_scanner_schedule_activity,
                    UpsertScannerScheduleActivityInputs(scanner_id=sid, team_id=upsert_team_ids[sid]),
                    start_to_close_timeout=RECONCILE_SCHEDULE_OP_TIMEOUT,
                    schedule_to_close_timeout=RECONCILE_SCHEDULE_OP_SCHEDULE_TO_CLOSE,
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    priority=RECONCILER_ACTIVITY_PRIORITY,
                ),
            ),
            self._fan_out(
                to_delete,
                lambda sid: workflow.execute_activity(
                    delete_scanner_schedule_activity,
                    DeleteScannerScheduleActivityInputs(scanner_id=sid),
                    start_to_close_timeout=RECONCILE_SCHEDULE_OP_TIMEOUT,
                    schedule_to_close_timeout=RECONCILE_SCHEDULE_OP_SCHEDULE_TO_CLOSE,
                    retry_policy=RetryPolicy(maximum_attempts=3),
                    priority=RECONCILER_ACTIVITY_PRIORITY,
                ),
            ),
        )
        result = ReconcileScannerSchedulesResult(
            upserted=[sid for sid, ok in zip(to_upsert, upsert_results) if ok],
            deleted=[sid for sid, ok in zip(to_delete, delete_results) if ok],
            failed_upsert=[sid for sid, ok in zip(to_upsert, upsert_results) if not ok],
            failed_delete=[sid for sid, ok in zip(to_delete, delete_results) if not ok],
        )
        if result.failed_upsert or result.failed_delete:
            workflow.logger.warning(
                "replay_vision.reconcile_partial_failure",
                extra={
                    "failed_upsert": [str(s) for s in result.failed_upsert],
                    "failed_delete": [str(s) for s in result.failed_delete],
                },
            )
        # Total failure across both fan-outs is likely systemic — surface it so Temporal retries.
        attempted = len(to_upsert) + len(to_delete)
        succeeded = len(result.upserted) + len(result.deleted)
        if attempted > 0 and succeeded == 0:
            return result, ApplicationError(f"reconciler: all {attempted} fan-out activities failed")
        return result, None

    async def _run_reaper(
        self,
        reaper_activity: Callable[[], Any],
        *,
        heartbeat_timeout: dt.timedelta | None = None,
        start_to_close_timeout: dt.timedelta = REAPER_OP_TIMEOUT,
        schedule_to_close_timeout: dt.timedelta = REAPER_OP_SCHEDULE_TO_CLOSE,
    ) -> None:
        await workflow.execute_activity(
            reaper_activity,
            start_to_close_timeout=start_to_close_timeout,
            schedule_to_close_timeout=schedule_to_close_timeout,
            heartbeat_timeout=heartbeat_timeout,
            retry_policy=RetryPolicy(maximum_attempts=REAPER_MAX_ATTEMPTS),
            priority=RECONCILER_ACTIVITY_PRIORITY,
        )

    async def _fan_out(self, scanner_ids: list[UUID], make_coro: Callable[[UUID], Awaitable[None]]) -> list[bool]:
        if not scanner_ids:
            return []
        # return_exceptions so one scanner's failure doesn't block the others.
        results = await asyncio.gather(*(make_coro(sid) for sid in scanner_ids), return_exceptions=True)
        return [not isinstance(r, BaseException) for r in results]


async def create_replay_vision_reconciler_schedule(client: "Client") -> None:
    """Upsert the global reconciler schedule. Called from worker startup."""
    # Function-local: this module contains `@workflow.defn`, and the Temporal sandbox can't
    # re-import the schedule helper's Django/temporalio.client dependencies when validating the workflow.
    from products.replay_vision.backend.temporal.schedule import upsert_interval_schedule  # noqa: PLC0415

    await upsert_interval_schedule(
        client,
        schedule_id=RECONCILER_SCHEDULE_ID,
        workflow_name=RECONCILER_WORKFLOW_NAME,
        workflow_id=RECONCILER_WORKFLOW_ID,
        inputs=ReconcileScannerSchedulesInputs(),
        interval=RECONCILER_INTERVAL,
        offset=deterministic_offset(RECONCILER_SCHEDULE_ID, RECONCILER_INTERVAL),
        execution_timeout=RECONCILER_EXECUTION_TIMEOUT,
    )
