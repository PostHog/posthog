import asyncio
from datetime import timedelta

import temporalio.workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from posthog.temporal.common.base import PostHogWorkflow

with temporalio.workflow.unsafe.imports_passed_through():
    from django.conf import settings

    from products.experiments.backend.temporal.models import (
        SCHEDULED_RECALCULATION_WORKFLOW_NAME,
        ScheduledRecalculationRunInputs,
        ScheduledRecalculationStartResult,
    )
    from products.experiments.backend.temporal.scheduled_recalculation_activities import (
        check_experiment_exposures,
        discover_scheduled_recalculation_candidates,
        run_scheduled_recalculation,
        start_scheduled_recalculation,
        wait_for_scheduled_recalculation,
    )
    from products.experiments.backend.temporal.scheduled_recalculation_logic import (
        SKIP_DISPATCH_UNCERTAIN,
        SKIP_START_WINDOW_ELAPSED,
        ScheduledRecalculationDiscovery,
    )

MAX_CONCURRENT_EXPERIMENTS = 10

SCHEDULE_INTERVAL = timedelta(hours=1)
START_ACTIVITY_TIMEOUT = timedelta(minutes=2)
START_ACTIVITY_MAX_ATTEMPTS = 2
RUN_WAIT_TIMEOUT = timedelta(minutes=30)
RUN_START_WINDOW = timedelta(minutes=20)

WAIT_FOR_RUNS_PATCH = "scheduled-recalc-wait-for-runs-2026-10"
ROUTE_TO_WORKER_QUEUE_PATCH = "scheduled-recalc-route-to-worker-queue-2026-12"

MAX_CONCURRENT_EXPOSURE_CHECKS = 10
EXPOSURE_CHECK_TIMEOUT = timedelta(minutes=10)
# The activity holds its slot until the run closes. A PENDING row counts as active for up to one hour
# from its creation, and an IN_PROGRESS row for up to one hour from its start, so a run can hold the
# slot for about two hours. The extra time covers the start and the last poll.
RUN_ACTIVITY_TIMEOUT = timedelta(hours=2, minutes=30)
RUN_ACTIVITY_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
RUN_ACTIVITY_MAX_ATTEMPTS = 2
# Each candidate draws its retry delay from this range, so that the retries after one outage do not
# reach the worker queue at the same moment.
RUN_ACTIVITY_RETRY_DELAY_RANGE = (timedelta(minutes=1), timedelta(minutes=5))


@temporalio.workflow.defn(name=SCHEDULED_RECALCULATION_WORKFLOW_NAME)
class ScheduledExperimentRecalculationWorkflow(PostHogWorkflow):
    """Start a real metrics recalculation for every experiment eligible this hour.

    One hourly schedule drives it. Discovery resolves the hour from the clock and selects the
    teams configured for it, so the workflow carries no input and no clock of its own.

    Each started run is an ordinary `ExperimentMetricsRecalculationWorkflow`, dispatched the same
    way the API dispatches one. Each candidate that passes the exposure check goes to
    `run_scheduled_recalculation` on the scheduled worker queue. That activity holds a worker slot
    until its run closes, so the worker's slot count caps the scheduled runs in flight across all
    firings, and no candidate is deferred. Histories from before that queue replay through
    `_run_with_admission_cap`.
    The counts it returns are for an operator reading the run, not a source of truth: each run's
    real outcome lands on its own `ExperimentMetricsRecalculation` row.
    """

    @staticmethod
    def parse_inputs(inputs: list[str]) -> None:
        return None

    @temporalio.workflow.run
    async def run(self) -> dict[str, int]:
        if temporalio.workflow.patched(ROUTE_TO_WORKER_QUEUE_PATCH):
            return await self._route_to_worker_queue()
        return await self._run_with_admission_cap()

    async def _route_to_worker_queue(self) -> dict[str, int]:
        """Hand every candidate to the scheduled worker queue, whose slot count caps the runs in flight.

        Nothing is deferred: a candidate waits in the queue until a slot is free.
        """
        discovery: ScheduledRecalculationDiscovery = await temporalio.workflow.execute_activity(
            discover_scheduled_recalculation_candidates,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        hour, candidates = discovery.hour, discovery.candidates
        # The exposure check queries ClickHouse on the general queue, so it keeps its own cap. The
        # scheduled worker has no ClickHouse access and never runs it.
        exposure_checks = asyncio.Semaphore(MAX_CONCURRENT_EXPOSURE_CHECKS)

        async def _process(experiment_id: int) -> bool:
            async with exposure_checks:
                has_exposures = await temporalio.workflow.execute_activity(
                    check_experiment_exposures,
                    args=[experiment_id, hour],
                    start_to_close_timeout=EXPOSURE_CHECK_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            if not has_exposures:
                return False
            result: ScheduledRecalculationStartResult = await temporalio.workflow.execute_activity(
                run_scheduled_recalculation,
                ScheduledRecalculationRunInputs(experiment_id=experiment_id, hour=hour),
                task_queue=settings.EXPERIMENTS_SCHEDULED_RECALCULATION_TASK_QUEUE,
                start_to_close_timeout=RUN_ACTIVITY_TIMEOUT,
                heartbeat_timeout=RUN_ACTIVITY_HEARTBEAT_TIMEOUT,
                retry_policy=_run_activity_retry_policy(),
            )
            return result.started

        outcomes = await asyncio.gather(
            *[_process(candidate.experiment_id) for candidate in candidates], return_exceptions=True
        )
        started = sum(1 for outcome in outcomes if outcome is True)
        failed = sum(1 for outcome in outcomes if isinstance(outcome, BaseException))
        temporalio.workflow.logger.info(
            f"scheduled recalculation hour {hour}: {started} of {len(candidates)} started on the worker queue, "
            f"{failed} failed"
        )
        return {
            "hour": hour,
            "candidates": len(candidates),
            "started": started,
            "skipped": len(candidates) - started,
            "deferred": 0,
        }

    async def _run_with_admission_cap(self) -> dict[str, int]:
        """The path before the scheduled worker queue, kept so that its histories replay."""
        started_at = temporalio.workflow.now()
        start_before = started_at + RUN_START_WINDOW
        wait_for_runs = temporalio.workflow.patched(WAIT_FOR_RUNS_PATCH)
        discovery: ScheduledRecalculationDiscovery = await temporalio.workflow.execute_activity(
            discover_scheduled_recalculation_candidates,
            start_to_close_timeout=timedelta(minutes=5),
            schedule_to_close_timeout=RUN_START_WINDOW if wait_for_runs else None,
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        hour, candidates = discovery.hour, discovery.candidates

        if not candidates:
            return {"hour": hour, "candidates": 0, "started": 0, "skipped": 0, "deferred": 0}

        semaphore = asyncio.Semaphore(MAX_CONCURRENT_EXPERIMENTS)
        deferred = 0
        stop_starting = False

        def _should_defer() -> bool:
            nonlocal deferred
            if wait_for_runs and (stop_starting or temporalio.workflow.now() >= start_before):
                deferred += 1
                return True
            return False

        async def _process(experiment_id: int) -> bool:
            nonlocal deferred, stop_starting
            async with semaphore:
                if _should_defer():
                    return False
                has_exposures = await temporalio.workflow.execute_activity(
                    check_experiment_exposures,
                    args=[experiment_id, hour],
                    start_to_close_timeout=timedelta(minutes=10),
                    schedule_to_close_timeout=(start_before - temporalio.workflow.now()) if wait_for_runs else None,
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
                if not has_exposures or _should_defer():
                    return False
                try:
                    result = await temporalio.workflow.execute_activity(
                        start_scheduled_recalculation,
                        args=[experiment_id, hour, start_before] if wait_for_runs else [experiment_id, hour],
                        start_to_close_timeout=START_ACTIVITY_TIMEOUT,
                        schedule_to_close_timeout=(
                            min(
                                START_ACTIVITY_TIMEOUT * START_ACTIVITY_MAX_ATTEMPTS,
                                start_before - temporalio.workflow.now(),
                            )
                            if wait_for_runs
                            else None
                        ),
                        retry_policy=RetryPolicy(maximum_attempts=START_ACTIVITY_MAX_ATTEMPTS),
                    )
                except ActivityError:
                    stop_starting = True
                    raise
                if not result.started:
                    if result.skip_reason == SKIP_START_WINDOW_ELAPSED:
                        deferred += 1
                    elif result.skip_reason == SKIP_DISPATCH_UNCERTAIN:
                        stop_starting = True
                    return False
                if wait_for_runs and result.recalculation_id is not None:
                    try:
                        await temporalio.workflow.execute_activity(
                            wait_for_scheduled_recalculation,
                            result.recalculation_id,
                            schedule_to_close_timeout=RUN_WAIT_TIMEOUT,
                            heartbeat_timeout=timedelta(minutes=1),
                        )
                    except ActivityError:
                        stop_starting = True
                        temporalio.workflow.logger.warning(
                            f"scheduled recalculation {result.recalculation_id} wait ended before the run finished"
                        )
                return True

        outcomes = await asyncio.gather(
            *[_process(candidate.experiment_id) for candidate in candidates], return_exceptions=True
        )
        started = sum(1 for outcome in outcomes if outcome is True)

        temporalio.workflow.logger.info(
            f"scheduled recalculation hour {hour}: {started} of {len(candidates)} started, {deferred} deferred"
        )
        return {
            "hour": hour,
            "candidates": len(candidates),
            "started": started,
            "skipped": len(candidates) - started,
            "deferred": deferred,
        }


def _run_activity_retry_policy() -> RetryPolicy:
    shortest, longest = RUN_ACTIVITY_RETRY_DELAY_RANGE
    delay = temporalio.workflow.random().uniform(shortest.total_seconds(), longest.total_seconds())
    return RetryPolicy(
        initial_interval=timedelta(seconds=delay),
        maximum_attempts=RUN_ACTIVITY_MAX_ATTEMPTS,
    )
