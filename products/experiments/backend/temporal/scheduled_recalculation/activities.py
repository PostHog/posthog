"""Activities for the scheduled experiment recalculation workflow.

Each one wraps `scheduled_recalculation.selection` and reports its outcome to product analytics.
A failure skips one experiment and never stops the batch, because the recalculation workflow
it starts owns its own retries and error reporting.
"""

import time
import asyncio
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from django.db import close_old_connections
from django.utils import timezone

import structlog
import posthoganalytics
import temporalio.activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.models.scoping import team_scope
from posthog.sync import database_sync_to_async_pool
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.heartbeat import Heartbeater

from products.experiments.backend.models.experiment import Experiment, ExperimentMetricsRecalculation
from products.experiments.backend.recalculation.admission import (
    MetricsRecalculationStartOutcome,
    RecalculationPaused,
    RecalculationWorkflowNotStarted,
    start_metrics_recalculation,
)
from products.experiments.backend.recalculation.kill_switch import recalculation_enabled, team_recalculation_paused
from products.experiments.backend.recalculation.runs import get_active_recalculation
from products.experiments.backend.temporal.recalculation import run_state
from products.experiments.backend.temporal.recalculation.dispatch import metrics_recalculation_workflow_id
from products.experiments.backend.temporal.scheduled_recalculation.selection import (
    MIN_TOTAL_EXPOSURES,
    SKIP_ACTIVE_RUN,
    SKIP_DISPATCH_UNCERTAIN,
    SKIP_EXPOSURE_QUERY_FAILED,
    SKIP_INSUFFICIENT_EXPOSURES,
    SKIP_RECALCULATION_PAUSED,
    SKIP_START_FAILED,
    SKIP_START_WINDOW_ELAPSED,
    ScheduledRecalculationDiscovery,
    count_total_exposures,
    find_scheduled_recalculation_candidates,
    recent_recalculation_skip,
    record_exposure_check,
)
from products.experiments.backend.temporal.scheduled_recalculation.types import (
    ScheduledRecalculationRunInputs,
    ScheduledRecalculationStartResult,
)

logger = structlog.get_logger(__name__)

STARTED_EVENT = "experiment scheduled recalculation started"
SKIPPED_EVENT = "experiment scheduled recalculation skipped"

# Past this budget, the wait checks the run's row between polls, so a run that Temporal still reports open
# holds its slot only while get_active_recalculation returns it, which ends at the queued run ceiling.
RUN_WAIT_BUDGET = timedelta(minutes=30)
RUN_POLL_INTERVAL = timedelta(minutes=1)
RUN_OBSERVE_BACKOFF = timedelta(seconds=10)

SCHEDULED_RUN_NOT_STARTED_ERROR_TYPE = "scheduled_recalculation_not_started"


def _capture(experiment: Experiment, event: str, properties: dict[str, Any]) -> None:
    """Global client, not ph_scoped_capture: the worker is long lived, so its background flush
    runs, while a scoped client's synchronous shutdown stalls the activity for about twice the
    flush interval. Telemetry must never fail an activity, so every error is swallowed."""
    try:
        team = experiment.team
        distinct_id = (
            experiment.created_by.distinct_id
            if experiment.created_by and experiment.created_by.distinct_id
            else f"team_{team.id}"
        )
        posthoganalytics.capture(
            distinct_id=distinct_id,
            event=event,
            properties={
                "experiment_id": experiment.id,
                "team_id": team.id,
                **properties,
                "$update_person_last_seen_at": False,
            },
            groups=groups(organization=team.organization, team=team),
        )
    except Exception:
        logger.warning("scheduled_recalculation_capture_failed", event=event, experiment_id=experiment.id)


def capture_skip(experiment: Experiment, hour: int, reason: str, detail: dict[str, Any]) -> None:
    _capture(experiment, SKIPPED_EVENT, {"hour": hour, "reason": reason, **detail})


def capture_started(experiment: Experiment, hour: int, recalculation_id: str) -> None:
    _capture(experiment, STARTED_EVENT, {"hour": hour, "recalculation_id": recalculation_id})


@database_sync_to_async_pool
def _discover_scheduled_recalculation_candidates_sync() -> ScheduledRecalculationDiscovery:
    close_old_connections()
    if not recalculation_enabled():
        logger.info("scheduled_recalculation_paused")
        return ScheduledRecalculationDiscovery(hour=timezone.now().hour, candidates=[])
    selection = find_scheduled_recalculation_candidates()
    hour = selection.discovery.hour
    for skip in selection.skips:
        capture_skip(skip.experiment, hour, reason=skip.decision.reason, detail=dict(skip.decision.detail))
    return selection.discovery


@temporalio.activity.defn
async def discover_scheduled_recalculation_candidates() -> ScheduledRecalculationDiscovery:
    """Experiments eligible for a scheduled recalculation now, before the exposure gate.

    Returns the hour it selected for alongside the candidates, so the workflow and the events
    report the window without the workflow reading a clock of its own. Sends the skipped event
    for each experiment that discovery rejects, so a skip costs the workflow no activity.
    """
    return await _discover_scheduled_recalculation_candidates_sync()


@database_sync_to_async_pool
def _check_experiment_exposures_sync(experiment_id: int, hour: int) -> bool:
    close_old_connections()
    if not recalculation_enabled():
        return False
    experiment = Experiment.objects.not_deleted().filter(id=experiment_id).first()
    if experiment is None or team_recalculation_paused(experiment.team_id):
        return False
    try:
        total = count_total_exposures(experiment)
    except Exception as error:
        capture_skip(experiment, hour, reason=SKIP_EXPOSURE_QUERY_FAILED, detail={"error_message": str(error)[:500]})
        logger.warning("scheduled_recalculation_exposure_query_failed", experiment_id=experiment_id)
        return False
    record_exposure_check(experiment.id, total)
    if total < MIN_TOTAL_EXPOSURES:
        capture_skip(experiment, hour, reason=SKIP_INSUFFICIENT_EXPOSURES, detail={"total_exposures": total})
        return False
    return True


@temporalio.activity.defn
async def check_experiment_exposures(experiment_id: int, hour: int) -> bool:
    """Whether one experiment has enough exposures to be worth recalculating.

    A query failure counts as a skip: an experiment whose exposure query fails would fail its
    metric queries too, so starting a run would only burn the cluster.
    """
    return await _check_experiment_exposures_sync(experiment_id, hour)


def _start_run(experiment: Experiment, hour: int) -> ScheduledRecalculationStartResult:
    try:
        started = start_metrics_recalculation(experiment, None, ExperimentMetricsRecalculation.Trigger.SCHEDULED)
    except RecalculationPaused:
        # A team pause, or an instance pause that started after the caller's check. As start_failed, it would make
        # run_scheduled_recalculation raise, and Temporal would retry a run that the pause stops.
        return ScheduledRecalculationStartResult(
            experiment_id=experiment.id, started=False, skip_reason=SKIP_RECALCULATION_PAUSED
        )
    except RecalculationWorkflowNotStarted as error:
        # The dispatch rolls the row back to FAILED itself, so an orphaned PENDING row cannot look
        # active to every later scheduled run.
        logger.warning(
            "scheduled_recalculation_dispatch_failed",
            experiment_id=experiment.id,
            recalculation_id=error.recalculation_id,
            exc_info=error.cause,
        )
        return ScheduledRecalculationStartResult(
            experiment_id=experiment.id,
            started=False,
            recalculation_id=error.recalculation_id,
            skip_reason=SKIP_DISPATCH_UNCERTAIN,
        )
    except Exception:
        logger.warning("scheduled_recalculation_request_failed", experiment_id=experiment.id, exc_info=True)
        return ScheduledRecalculationStartResult(
            experiment_id=experiment.id, started=False, skip_reason=SKIP_START_FAILED
        )

    match started.outcome:
        case MetricsRecalculationStartOutcome.REUSED:
            # The caller's pre-check and this create are separate, unsynchronized reads: a run can start
            # between them. The start's own reuse check closes that window instead of relying on the two
            # staying in step.
            return ScheduledRecalculationStartResult(
                experiment_id=experiment.id, started=False, skip_reason=SKIP_ACTIVE_RUN
            )
        case MetricsRecalculationStartOutcome.REJECTED:
            # Discovery selects only experiments younger than the age limit, so a rejected run is not expected here.
            return ScheduledRecalculationStartResult(experiment_id=experiment.id, started=False)
        case MetricsRecalculationStartOutcome.STARTED:
            capture_started(experiment, hour, started.recalculation_id)
            return ScheduledRecalculationStartResult(
                experiment_id=experiment.id, started=True, recalculation_id=started.recalculation_id
            )


@database_sync_to_async_pool
def _start_scheduled_recalculation_sync(
    experiment_id: int, hour: int, start_before: datetime | None = None
) -> ScheduledRecalculationStartResult:
    if start_before is not None and timezone.now() >= start_before:
        return ScheduledRecalculationStartResult(
            experiment_id=experiment_id, started=False, skip_reason=SKIP_START_WINDOW_ELAPSED
        )

    close_old_connections()
    if not recalculation_enabled():
        return ScheduledRecalculationStartResult(
            experiment_id=experiment_id, started=False, skip_reason=SKIP_RECALCULATION_PAUSED
        )
    # Re-check RUNNING, not just deleted: discovery ran before the exposure query, and an
    # experiment stopped in between should not get a scheduled run.
    experiment = (
        Experiment.objects.not_deleted()
        .filter(id=experiment_id, status=Experiment.Status.RUNNING)
        .select_related("team")
        .first()
    )
    if experiment is None:
        return ScheduledRecalculationStartResult(experiment_id=experiment_id, started=False)

    skip = recent_recalculation_skip(experiment, experiment.team_id)
    if skip is not None:
        capture_skip(experiment, hour, reason=skip.reason, detail=dict(skip.detail))
        return ScheduledRecalculationStartResult(experiment_id=experiment_id, started=False, skip_reason=skip.reason)

    if start_before is not None and timezone.now() >= start_before:
        return ScheduledRecalculationStartResult(
            experiment_id=experiment_id, started=False, skip_reason=SKIP_START_WINDOW_ELAPSED
        )

    return _start_run(experiment, hour)


@temporalio.activity.defn
async def start_scheduled_recalculation(
    experiment_id: int, hour: int, start_before: datetime | None = None
) -> ScheduledRecalculationStartResult:
    """Create the recalculation row and dispatch its workflow, unless a recent or active run exists."""
    return await _start_scheduled_recalculation_sync(experiment_id, hour, start_before)


@temporalio.activity.defn
async def wait_for_scheduled_recalculation(recalculation_id: str) -> None:
    """Return once a started run's workflow has finished, whatever its outcome.

    The run records its own outcome on its row, so a failed or cancelled run is not an error here.
    """
    client = await async_connect()
    handle = client.get_workflow_handle(metrics_recalculation_workflow_id(recalculation_id))
    async with Heartbeater(factor=4):
        try:
            await handle.result()
        except WorkflowFailureError:
            pass


class _RunWaitEnd(StrEnum):
    CLOSED = "closed"
    NOT_FOUND = "not_found"
    INACTIVE = "inactive"


@frozen
class _ActiveRun:
    recalculation_id: str
    trigger: str
    created_at: datetime


@database_sync_to_async_pool
def _active_run_sync(experiment_id: int) -> _ActiveRun | None:
    close_old_connections()
    # A deleted experiment's run can still be live, so the wait keeps looking it up.
    experiment = Experiment.objects.filter(id=experiment_id).select_related("team").first()
    if experiment is None:
        return None
    active = get_active_recalculation(experiment)
    if active is None:
        return None
    return _ActiveRun(recalculation_id=str(active.id), trigger=active.trigger, created_at=active.created_at)


@database_sync_to_async_pool
def _own_run_sync(experiment_id: int, since: datetime) -> str | None:
    """The latest scheduled run of the experiment created since this activity was first scheduled.

    Finished runs count too. A retry that starts after its own run finished, and after the run left the
    recent-run window, must still find that run and not start a second one.
    """
    close_old_connections()
    experiment = Experiment.objects.filter(id=experiment_id).first()
    if experiment is None:
        return None
    with team_scope(experiment.team_id, canonical=True):
        own_run = (
            ExperimentMetricsRecalculation.objects.filter(
                team_id=experiment.team_id,
                experiment=experiment,
                trigger=ExperimentMetricsRecalculation.Trigger.SCHEDULED,
                created_at__gte=since,
            )
            .order_by("-created_at")
            .first()
        )
    return str(own_run.id) if own_run is not None else None


@database_sync_to_async_pool
def _fail_never_dispatched_run_sync(recalculation_id: str) -> None:
    close_old_connections()
    run_state._fail_pending_run(recalculation_id)


def _lost_by_an_earlier_attempt(active: _ActiveRun) -> bool:
    """Only a scheduled row from before this attempt can belong to an earlier attempt.

    A manual row, or one created during this attempt, can have a dispatch still in flight, so
    failing it would cancel a run that someone else started.
    """
    return (
        active.trigger == ExperimentMetricsRecalculation.Trigger.SCHEDULED
        and active.created_at < temporalio.activity.info().current_attempt_scheduled_time
    )


async def _wait_until_closed(recalculation_id: str, experiment_id: int) -> _RunWaitEnd:
    """Return once the run's workflow is closed or was never started.

    A Temporal error other than NOT_FOUND does not end the wait, because the run may still be live
    and the caller holds a worker slot for it. Past RUN_WAIT_BUDGET, the wait also ends when the
    run's row is no longer the experiment's active run, at which point a new run could start anyway.
    """
    client = await async_connect()
    handle = client.get_workflow_handle(metrics_recalculation_workflow_id(recalculation_id))
    budget_ends_at = time.monotonic() + RUN_WAIT_BUDGET.total_seconds()
    while True:
        try:
            await asyncio.wait_for(handle.result(), timeout=RUN_POLL_INTERVAL.total_seconds())
            return _RunWaitEnd.CLOSED
        except WorkflowFailureError:
            return _RunWaitEnd.CLOSED
        except RPCError as error:
            if error.status == RPCStatusCode.NOT_FOUND:
                return _RunWaitEnd.NOT_FOUND
            logger.warning(
                "scheduled_recalculation_wait_observe_failed", recalculation_id=recalculation_id, status=error.status
            )
            await asyncio.sleep(RUN_OBSERVE_BACKOFF.total_seconds())
        except TimeoutError:
            pass
        if time.monotonic() >= budget_ends_at:
            active = await _active_run_sync(experiment_id)
            if active is None or active.recalculation_id != recalculation_id:
                return _RunWaitEnd.INACTIVE


async def _wait_for_an_earlier_attempts_run(experiment_id: int) -> str | None:
    """Hold the slot until the run that an earlier attempt started closes, and return its id.

    Return None when no earlier attempt started a run, so that this attempt starts one. A run whose
    workflow Temporal does not know never started, so it does not count.
    """
    active = await _active_run_sync(experiment_id)
    if active is not None:
        waited = await _wait_until_closed(active.recalculation_id, experiment_id)
        if waited != _RunWaitEnd.NOT_FOUND or not _lost_by_an_earlier_attempt(active):
            return active.recalculation_id
        await _fail_never_dispatched_run_sync(active.recalculation_id)
        return None
    own_run_id = await _own_run_sync(experiment_id, temporalio.activity.info().scheduled_time)
    if own_run_id is None or await _wait_until_closed(own_run_id, experiment_id) == _RunWaitEnd.NOT_FOUND:
        return None
    return own_run_id


def _run_not_started_error(experiment_id: int, result: ScheduledRecalculationStartResult) -> ApplicationError:
    return ApplicationError(
        f"scheduled recalculation for experiment {experiment_id} did not start ({result.skip_reason})",
        type=SCHEDULED_RUN_NOT_STARTED_ERROR_TYPE,
    )


@temporalio.activity.defn
async def run_scheduled_recalculation(inputs: ScheduledRecalculationRunInputs) -> ScheduledRecalculationStartResult:
    """Start one scheduled run and hold this worker slot until that run closes.

    The worker's slot count caps how many scheduled runs are in flight. A retry cannot know
    whether an earlier attempt started a run, so it waits on the experiment's active run, or on
    its own finished run, instead of starting one. A start that fails raises, so that Temporal
    retries it and every experiment gets its run.
    """
    experiment_id = inputs.experiment_id
    async with Heartbeater(factor=4):
        if temporalio.activity.info().attempt > 1:
            earlier_run_id = await _wait_for_an_earlier_attempts_run(experiment_id)
            if earlier_run_id is not None:
                return ScheduledRecalculationStartResult(
                    experiment_id=experiment_id,
                    started=False,
                    recalculation_id=earlier_run_id,
                    skip_reason=SKIP_ACTIVE_RUN,
                )

        result = await _start_scheduled_recalculation_sync(experiment_id, inputs.hour)
        if result.skip_reason == SKIP_START_FAILED:
            raise _run_not_started_error(experiment_id, result)
        if result.recalculation_id is not None and (result.started or result.skip_reason == SKIP_DISPATCH_UNCERTAIN):
            waited = await _wait_until_closed(result.recalculation_id, experiment_id)
            if waited == _RunWaitEnd.NOT_FOUND and not result.started:
                raise _run_not_started_error(experiment_id, result)
        return result
