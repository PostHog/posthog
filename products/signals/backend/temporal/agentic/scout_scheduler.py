from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast
from uuid import UUID

from django.conf import settings
from django.db import InterfaceError, OperationalError
from django.db.models import Q

import structlog
import temporalio
from asgiref.sync import async_to_sync
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError, is_cancelled_exception

from posthog.clickhouse.query_tagging import private_capture_context
from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.models.scoping.manager import TeamScopeError
from posthog.sync import database_sync_to_async
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.utils import close_db_connections

from products.cdp.backend.workflow_step_resume import WorkflowStepResumeStatus, emit_workflow_step_resume
from products.signals.backend.constants import FIRST_SPACE_SCOUT, SYSTEM_SCOUT_NAMES
from products.signals.backend.daily_limit import capture_signal_report_daily_limit_paused, daily_report_limit_gate
from products.signals.backend.models import SignalScoutConfig
from products.signals.backend.quota import (
    capture_signal_report_quota_paused,
    notify_scout_quota_paused,
    self_driving_quota_gate,
)
from products.signals.backend.report_check_agent import _refuse_dispatch, legacy_check_dispatch_ready
from products.signals.backend.report_check_final_agents import (
    MonitoringScoutCheck,
    bound_monitoring_scout_run,
    build_monitoring_run_note,
    finalize_monitoring_scout_run,
    ready_monitoring_scout_check,
)
from products.signals.backend.report_monitoring_results import InvalidMonitoringResult
from products.signals.backend.scout_harness.limits import (
    TRIAL_ACTIVITY_TIMEOUT_S,
    TRIGGERED_BY_CHECK,
    TRIGGERED_BY_MANUAL,
    TRIGGERED_BY_MONITORING,
    TRIGGERED_BY_ONBOARDING,
    TRIGGERED_BY_SCHEDULE,
    TRIGGERED_BY_WORKFLOW,
    WORKFLOW_HARD_CEILING_S,
)
from products.signals.backend.scout_harness.precheck import PRECHECK_TIMEOUT_S, evaluate_scout_precheck
from products.signals.backend.scout_harness.run_gates import check_scout_spend_limit
from products.signals.backend.scout_harness.skill_loader import SkillNotFoundError
from products.signals.backend.scout_harness.workflow_trigger_queue import (
    ClaimedTriggers,
    claim_pending_triggers,
    requeue_claimed_triggers,
)
from products.signals.backend.spaces.contracts import FirstSpaceRequest
from products.signals.backend.temporal import metrics
from products.skills.backend.models.skills import LLMSkill

if TYPE_CHECKING:
    # Type-only: importing the harness runner at module load would close the cycle
    # runner -> temporal.agentic -> scout_coordinator -> scout_scheduler -> runner.
    from products.signals.backend.scout_harness.runner import RunResult

logger = structlog.get_logger(__name__)


@frozen
class RunSignalsScoutInput:
    team_id: int
    skill_name: str
    skill_version: int | None = None
    repository: str | None = None
    # "schedule" (coordinator dispatch, including breaker probes), "manual" (the `run` endpoint),
    # "workflow" (a workflow step that runs a scout) or "check" (a report check the coordinator
    # dispatched). Only scheduled failures feed the failure-streak breaker; the default keeps
    # in-flight workflow histories decoding to today's behavior. See `scout_harness/limits.py` for
    # the vocabulary.
    triggered_by: str = TRIGGERED_BY_SCHEDULE
    # Set by a workflow step that parks until this run wakes it.
    workflow_origin_key: str | None = None
    workflow_managed_resume: bool = False
    # One-off steering typed alongside a manual trigger, or rendered from the triggering event by a
    # workflow step. Never set on a scheduled dispatch, where standing steering is a scout note instead.
    run_note: str | None = None
    # The workflow whose "Run scout" step started a `workflow` run. Rendered in the run's prompt.
    trigger_workflow_id: str | None = None
    # Queued workflow fires this run takes when it starts (`workflow_trigger_queue.py`). Only the
    # ids travel here; the run claims the rows and renders their notes, so a run that never starts
    # leaves them queued.
    pending_trigger_ids: tuple[str, ...] = ()
    trial_launch_id: str | None = None
    # The report check a `check` dispatch answers. Stamped on the run row so the check can name
    # its run and the run can record the check's verdict.
    check_id: str | None = None
    check_dispatched_at: datetime | None = None
    # The rows the pre-check found, set by the workflow on a scheduled run the pre-check started.
    precheck_rows: str | None = None
    # Which pre-check started the run (`config` or `skill_default`), stamped on the run row.
    precheck_query_source: str | None = None
    # Seconds a coordinator dispatch sleeps before it starts work, to spread the run starts of one
    # tick. 0 for every other trigger, so those runs start at once.
    start_delay_seconds: int = 0
    monitoring_check: MonitoringScoutCheck | None = None
    # Set only by a first-space dispatch. Stamped on the run row, so the setup the run writes is
    # bound to the person who asked.
    first_space_request: FirstSpaceRequest | None = None


@frozen
class RunSignalsScoutOutput:
    run_id: str | None
    task_run_id: str | None
    status: str | None
    runtime_s: float
    skill_name: str
    skill_version: int
    skip_reason: str | None = None
    last_message: str | None = None


def _to_output(result: RunResult, *, include_summary: bool = True) -> RunSignalsScoutOutput:
    return RunSignalsScoutOutput(
        run_id=result.run_id,
        task_run_id=result.task_run_id,
        status=result.status,
        runtime_s=result.runtime_s,
        skill_name=result.skill_name,
        skill_version=result.skill_version,
        skip_reason=result.skip_reason,
        last_message=result.last_message if include_summary else None,
    )


def _resume_workflow_step(
    input: RunSignalsScoutInput, output: RunSignalsScoutOutput, *, raise_on_error: bool = False
) -> None:
    if not input.workflow_origin_key:
        return
    # A skipped run reads as a failure with the skip reason attached.
    status: WorkflowStepResumeStatus = "failed"
    if output.status in ("completed", "failed", "cancelled"):
        status = cast(WorkflowStepResumeStatus, output.status)
    emit_workflow_step_resume(
        team_id=input.team_id,
        origin_key=input.workflow_origin_key,
        status=status,
        result={"run_id": output.run_id, "summary": output.last_message, "error_message": output.skip_reason},
        raise_on_error=raise_on_error,
    )


@temporalio.activity.defn
@close_db_connections
def resume_signals_scout_workflow_step(input: RunSignalsScoutInput, output: RunSignalsScoutOutput) -> None:
    _resume_workflow_step(input, output, raise_on_error=True)


@frozen
class EvaluateScoutPrecheckOutput:
    should_run: bool
    # The capped rows the run renders into its prompt. None when there are no rows to pass.
    rows_text: str | None = None
    # Where the query came from. None when the scout has no pre-check.
    query_source: str | None = None


@temporalio.activity.defn
@close_db_connections
async def evaluate_signals_scout_precheck_activity(input: RunSignalsScoutInput) -> EvaluateScoutPrecheckOutput:
    """Evaluate the scout's effective pre-check query. A scout without one always runs."""
    try:
        result = await database_sync_to_async(evaluate_scout_precheck, thread_sensitive=False)(
            input.team_id, input.skill_name
        )
    except (TeamScopeError, Team.DoesNotExist):
        # The project was deleted after the coordinator dispatched this run.
        logger.info("signals_scout: team is gone, skipping the run", team_id=input.team_id, skill_name=input.skill_name)
        return EvaluateScoutPrecheckOutput(should_run=False)
    if result is None:
        return EvaluateScoutPrecheckOutput(should_run=True)
    return EvaluateScoutPrecheckOutput(
        should_run=result.should_run, rows_text=result.rows_text, query_source=result.query_source
    )


def _scout_at_spend_limit(team_id: int, skill_name: str) -> bool:
    config = SignalScoutConfig.objects.for_team(team_id).filter(skill_name=skill_name).first()
    return config is not None and check_scout_spend_limit(config) is not None


def _scout_config_runnable(team_id: int, skill_name: str) -> bool:
    """Whether the coordinator would still dispatch this scout: enabled, or paused by the failure
    breaker, which the coordinator probes, and its skill still exists. A deleted project is never runnable."""
    try:
        configs = SignalScoutConfig.objects.for_team(team_id)
    except TeamScopeError:
        return False
    config_runnable = (
        configs.filter(skill_name=skill_name)
        .filter(
            Q(enabled=True)
            | Q(
                status=SignalScoutConfig.Status.PAUSED_BY_SYSTEM,
                pause_reason=SignalScoutConfig.PauseReason.REPEATED_FAILURES,
            )
        )
        .exists()
    )
    return (
        config_runnable
        and LLMSkill.objects.filter(team_id=team_id, name=skill_name, is_latest=True, deleted=False).exists()
    )


@temporalio.activity.defn
@close_db_connections
async def check_signals_scout_config_runnable_activity(input: RunSignalsScoutInput) -> bool:
    """Check the config again after the start delay. A person can disable or delete it while the child sleeps."""
    runnable = await database_sync_to_async(_scout_config_runnable, thread_sensitive=False)(
        input.team_id, input.skill_name
    )
    if not runnable:
        metrics.increment_scout_run("config_disabled")
    return runnable


@temporalio.activity.defn
@close_db_connections
async def run_signals_scout_activity(input: RunSignalsScoutInput) -> RunSignalsScoutOutput:
    """Run one scout, retaining activity-owned delivery for older workflow histories."""
    output = await _run_signals_scout(input)
    if not input.workflow_managed_resume:
        await database_sync_to_async(_resume_workflow_step, thread_sensitive=False)(input, output)
    return output


@temporalio.activity.defn
@close_db_connections
def cancel_failed_scout_trial_activity(input: RunSignalsScoutInput) -> None:
    # Deferred because the trial harness and Tasks cancellation import the workflow registry.
    from products.signals.backend.scout_harness.trial_evaluation import _bound_run  # noqa: PLC0415
    from products.signals.backend.scout_harness.trial_launch import read_trial_launch  # noqa: PLC0415
    from products.tasks.backend.facade.cancellation import cancel_task_run  # noqa: PLC0415

    if input.trial_launch_id is None:
        return
    with private_capture_context():
        launch = read_trial_launch(input.team_id, input.trial_launch_id)
        if launch.skill_name != input.skill_name or (
            input.skill_version is not None and launch.skill_version != input.skill_version
        ):
            raise ApplicationError("The trial launch does not match this scout workflow.", non_retryable=True)
        run = _bound_run(launch)
        if run is None:
            return
        outcome, _ = cancel_task_run(
            run.task_run_id,
            run.task_run.task_id,
            input.team_id,
            reason="The scout trial worker stopped before the run finished.",
            source="scout_trial_worker_failure",
        )
        if outcome not in {"accepted", "already_terminal", "not_found"}:
            raise ApplicationError(
                "The failed scout trial's task could not be stopped.",
                non_retryable=outcome != "unavailable",
            )


async def _requeue_unrun_triggers(input: RunSignalsScoutInput, claimed: ClaimedTriggers) -> None:
    # Best effort: this runs in a `finally`, and a failure here must not mask the run's own outcome.
    try:
        await database_sync_to_async(requeue_claimed_triggers, thread_sensitive=False)(
            team_id=input.team_id, skill_name=input.skill_name, claimed=claimed, reason="run_not_started"
        )
    except Exception:
        logger.exception(
            "signals_scout: failed to requeue claimed workflow triggers",
            team_id=input.team_id,
            skill_name=input.skill_name,
            claimed_count=claimed.count,
        )


async def _run_signals_scout(input: RunSignalsScoutInput) -> RunSignalsScoutOutput:
    """One scheduled scout run for a (team, skill) pair.

    The activity itself never raises — failures are persisted on the run row and the
    workflow sees a `status='failed'` outcome. This matches the spec's "fail safe and
    silent" rule: a bad run does not retry blindly.

    The long-lived worker pools its DB connections through pgbouncer, so a pool recycle,
    failover, or deploy can leave a stale pooled connection that raises `OperationalError`
    the next time it's used. `@close_db_connections` evicts stale connections around the
    activity, and the `(OperationalError, InterfaceError)` guard below catches a blip that
    lands mid-run — including the runner's early guards and its own except-handler reads,
    which run outside the run-row try/except — so a transient drop is reported as a failed
    run rather than escaping the activity and breaching the "never raises" contract.
    """
    # A queued workflow must still own a live check before starting paid scout work.
    if (input.check_id is not None or input.triggered_by == TRIGGERED_BY_CHECK) and not await database_sync_to_async(
        legacy_check_dispatch_ready, thread_sensitive=False
    )(
        team_id=input.team_id,
        skill_name=input.skill_name,
        check_id=input.check_id,
        dispatched_at=input.check_dispatched_at,
    ):
        return RunSignalsScoutOutput(
            run_id=None,
            task_run_id=None,
            status=None,
            runtime_s=0.0,
            skill_name=input.skill_name,
            skill_version=input.skill_version or 0,
            skip_reason="report_check_execution_disabled",
        )

    if input.monitoring_check is not None:
        try:
            check = await database_sync_to_async(ready_monitoring_scout_check, thread_sensitive=False)(
                input.monitoring_check
            )
            if (
                input.run_note is None
                or input.triggered_by != TRIGGERED_BY_MONITORING
                or (check.report.team.parent_team_id or check.team_id) != input.team_id
                or input.run_note != build_monitoring_run_note(input.monitoring_check, check)
            ):
                raise InvalidMonitoringResult("The scout dispatch does not match the Monitoring check.")
            prior = await database_sync_to_async(bound_monitoring_scout_run, thread_sensitive=False)(
                input.team_id, input.run_note
            )
            if prior is not None:
                return RunSignalsScoutOutput(
                    run_id=str(prior.id),
                    task_run_id=str(prior.task_run_id),
                    status=prior.task_run.status,
                    runtime_s=0,
                    skill_name=prior.skill_name,
                    skill_version=prior.skill_version,
                )
            refusal = await database_sync_to_async(_refuse_dispatch, thread_sensitive=False)(
                input.skill_name, input.team_id
            )
            if refusal is not None:
                raise InvalidMonitoringResult(refusal.reason)
        except InvalidMonitoringResult:
            return RunSignalsScoutOutput(
                run_id=None,
                task_run_id=None,
                status=None,
                runtime_s=0,
                skill_name=input.skill_name,
                skill_version=input.skill_version or 0,
                skip_reason="monitoring_check_unavailable",
            )
    elif input.triggered_by == TRIGGERED_BY_MONITORING:
        raise InvalidMonitoringResult("A Monitoring run needs an authored check binding.")

    # Skip the run when the team is over its self-driving credits quota or its daily report limit,
    # before any LLM work: a scout run exists to feed signals into the pipeline, and ingestion
    # drops them while either limit binds. The quota side reads `self_driving_quota_gate` rather
    # than the raw limiter so this stage honors the enforcement kill switch and appears in the
    # `signal_report_quota_paused` stream alongside every other paused stage.
    team = await Team.objects.select_related("organization").aget(pk=input.team_id)
    quota_gate = await database_sync_to_async(self_driving_quota_gate, thread_sensitive=False)(team)
    daily_gate = await database_sync_to_async(daily_report_limit_gate, thread_sensitive=False)(team)
    # Each gate captures whenever it binds — even when the other wins the single-status run
    # counter — so neither event stream has holes on a co-bound day.
    if quota_gate.limited and input.trial_launch_id is None:
        capture_signal_report_quota_paused(team, report_id=None, stage="scout_run", enforced=quota_gate.enforced)
    if daily_gate.limited and input.trial_launch_id is None:
        capture_signal_report_daily_limit_paused(team, report_id=None, stage="scout_run", gate=daily_gate)
    if quota_gate.enforced:
        logger.info(
            "signals_scout: skipping run, team over signals_credits quota",
            team_id=input.team_id,
            skill_name=input.skill_name,
        )
        metrics.increment_scout_run("quota_limited")
        # No run row exists for a skipped run, so this notification is the only user-visible
        # trace that scheduled scouts stopped; idempotent per limiting episode.
        if input.trial_launch_id is None:
            await database_sync_to_async(notify_scout_quota_paused, thread_sensitive=False)(team)
        return RunSignalsScoutOutput(
            run_id=None,
            task_run_id=None,
            status=None,
            runtime_s=0.0,
            skill_name=input.skill_name,
            skill_version=input.skill_version or 0,
            skip_reason="quota_limited",
        )
    if daily_gate.limited:
        logger.info(
            "signals_scout: skipping run, team over daily report limit",
            team_id=input.team_id,
            skill_name=input.skill_name,
        )
        metrics.increment_scout_run("daily_report_limit")
        return RunSignalsScoutOutput(
            run_id=None,
            task_run_id=None,
            status=None,
            runtime_s=0.0,
            skill_name=input.skill_name,
            skill_version=input.skill_version or 0,
            skip_reason="daily_report_limit",
        )
    # The coordinator and the off-schedule gates read the scout's spend limit when they plan the
    # run. The run can start later, after a start delay or a queue, so the limit is read again here.
    if await database_sync_to_async(_scout_at_spend_limit, thread_sensitive=False)(input.team_id, input.skill_name):
        logger.info(
            "signals_scout: skipping run, scout at its spend limit",
            team_id=input.team_id,
            skill_name=input.skill_name,
        )
        metrics.increment_scout_run("scout_spend_limit_reached")
        return RunSignalsScoutOutput(
            run_id=None,
            task_run_id=None,
            status=None,
            runtime_s=0.0,
            skill_name=input.skill_name,
            skill_version=input.skill_version or 0,
            skip_reason="scout_spend_limit_reached",
        )

    # Deferred to break the runner <-> temporal import cycle (see the TYPE_CHECKING note
    # above): importing the runner at module load leaves RunResult undefined when runner
    # is the import entry point. Imported here at call time, after both modules are loaded.
    from products.signals.backend.scout_harness.runner import arun_signals_scout  # noqa: PLC0415

    claimed = ClaimedTriggers(count=0)
    run_started = False
    try:
        # Claimed after the gates above, so a skipped run leaves the fires queued for a later one.
        # The runner has skip checks of its own, so the `finally` below puts the fires back when
        # the run never got a row.
        claimed = await database_sync_to_async(claim_pending_triggers, thread_sensitive=False)(
            team_id=input.team_id,
            skill_name=input.skill_name,
            trigger_ids=input.pending_trigger_ids,
            triggered_by=input.triggered_by,
        )
        run_note = claimed.run_note if claimed.count else input.run_note
        trigger_workflow_id = input.trigger_workflow_id or claimed.trigger_workflow_id
        workflow_run_id = temporalio.activity.info().workflow_run_id
        async with Heartbeater():
            result = await arun_signals_scout(
                team_id=input.team_id,
                skill_name=input.skill_name,
                skill_version=input.skill_version,
                repository=input.repository,
                triggered_by=input.triggered_by,
                run_note=run_note,
                trigger_workflow_id=trigger_workflow_id,
                queued_trigger_count=claimed.count,
                trial_launch_id=input.trial_launch_id,
                check_id=input.check_id,
                precheck_rows=input.precheck_rows,
                precheck_query_source=input.precheck_query_source,
                first_report_run_id=(
                    UUID(workflow_run_id) if input.skill_name in SYSTEM_SCOUT_NAMES and workflow_run_id else None
                ),
                first_space_request=input.first_space_request,
            )
        run_started = result.run_id is not None
    except SkillNotFoundError:
        # A person deleted or renamed the skill after the run was dispatched. Nothing is left to run.
        metrics.increment_scout_run("skill_missing")
        logger.info(
            "signals_scout: skill is gone, skipping the run",
            team_id=input.team_id,
            skill_name=input.skill_name,
        )
        return RunSignalsScoutOutput(
            run_id=None,
            task_run_id=None,
            status=None,
            runtime_s=0.0,
            skill_name=input.skill_name,
            skill_version=input.skill_version or 0,
            skip_reason="skill_missing",
        )
    except (OperationalError, InterfaceError):
        # Transient DB connection drop (pgbouncer pool recycle / failover / deploy). Stay
        # fail-safe and silent: report a failed run for this tick rather than raising. The
        # decorator already evicted the dead connection; the next scheduled tick retries on
        # a fresh one. `"failed"` mirrors `TaskRun.Status.FAILED.value`.
        metrics.increment_scout_run("failed")
        logger.warning(
            "signals_scout activity: transient DB connection failure, reporting failed run",
            team_id=input.team_id,
            skill_name=input.skill_name,
            exc_info=True,
        )
        return RunSignalsScoutOutput(
            run_id=None,
            task_run_id=None,
            status="failed",
            runtime_s=0.0,
            skill_name=input.skill_name,
            skill_version=input.skill_version or 0,
        )
    finally:
        if claimed.count and not run_started:
            await _requeue_unrun_triggers(input, claimed)
    if claimed.count and result.status == "cancelled":
        # Dropped on purpose, not requeued: a person stopped the work these fires asked for, and a
        # requeue would start it again on the next tick, after every stop.
        logger.info(
            "signals_scout: dropped the workflow triggers a stopped run claimed",
            team_id=input.team_id,
            skill_name=input.skill_name,
            run_id=result.run_id,
            dropped_count=claimed.count,
        )
    metrics.increment_scout_run(result.status or "unknown")
    logger.info(
        "signals_scout activity finished",
        team_id=input.team_id,
        skill_name=input.skill_name,
        run_id=result.run_id,
        status=result.status,
        runtime_s=result.runtime_s,
        skip_reason=result.skip_reason,
    )
    return _to_output(result, include_summary=input.trial_launch_id is None and input.monitoring_check is None)


@temporalio.activity.defn
@close_db_connections
def finalize_monitoring_scout_run_activity(
    input: RunSignalsScoutInput, run_id: str | None, failed: bool = False, execution_finished: bool = True
) -> None:
    if input.monitoring_check is not None and input.run_note is not None:
        finalize_monitoring_scout_run(
            input.monitoring_check,
            canonical_team_id=input.team_id,
            skill_name=input.skill_name,
            run_note=input.run_note,
            run_id=run_id,
            failed=failed,
            execution_finished=execution_finished,
        )


@temporalio.workflow.defn
class RunSignalsScoutWorkflow:
    """Drives one scheduled scout run.

    The activity owns the run-row lifecycle (insert/update). The workflow's job is just
    to spawn the activity with the right timeout and retry posture, and surface the
    outcome to the scheduler.
    """

    @temporalio.workflow.run
    async def run(self, input: RunSignalsScoutInput) -> RunSignalsScoutOutput:
        managed_resume = bool(input.workflow_origin_key) and temporalio.workflow.patched("scout-workflow-step-resume")
        if managed_resume:
            input = replace(input, workflow_managed_resume=True)
        if temporalio.workflow.patched("scout-start-delay") and input.start_delay_seconds > 0:
            if not await self._sleep_start_delay(input):
                return RunSignalsScoutOutput(
                    run_id=None,
                    task_run_id=None,
                    status=None,
                    runtime_s=0.0,
                    skill_name=input.skill_name,
                    skill_version=input.skill_version or 0,
                    skip_reason="config_disabled",
                )
        # A scheduled run that carries queued workflow fires has subjects to handle, so a quiet
        # pre-check must not skip it. The patch sits in front of the ids, so a history recorded
        # without it replays the `scout-precheck` marker and the pre-check activity it holds.
        carries_queued_triggers = (
            input.triggered_by == TRIGGERED_BY_SCHEDULE
            and temporalio.workflow.patched("scout-queued-triggers-skip-precheck-2026-11")
            and bool(input.pending_trigger_ids)
        )
        if (
            input.triggered_by == TRIGGERED_BY_SCHEDULE
            and not carries_queued_triggers
            and temporalio.workflow.patched("scout-precheck")
        ):
            precheck = await self._evaluate_precheck(input)
            if not precheck.should_run:
                # No run row exists for a skipped run. The coordinator already advanced `last_run_at`.
                return RunSignalsScoutOutput(
                    run_id=None,
                    task_run_id=None,
                    status=None,
                    runtime_s=0.0,
                    skill_name=input.skill_name,
                    skill_version=input.skill_version or 0,
                    skip_reason="precheck_skipped",
                )
            if precheck.rows_text:
                input = replace(input, precheck_rows=precheck.rows_text)
            if precheck.query_source:
                input = replace(input, precheck_query_source=precheck.query_source)
        try:
            output = await temporalio.workflow.execute_activity(
                run_signals_scout_activity,
                input,
                start_to_close_timeout=timedelta(
                    seconds=TRIAL_ACTIVITY_TIMEOUT_S if input.trial_launch_id is not None else WORKFLOW_HARD_CEILING_S
                ),
                heartbeat_timeout=timedelta(minutes=2),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except (ActivityError, asyncio.CancelledError) as error:
            if input.monitoring_check is not None:
                await asyncio.shield(self._finalize_monitoring_run(input, None, failed=True))

            if input.trial_launch_id is not None and temporalio.workflow.patched("cancel-failed-scout-trial"):
                try:
                    await asyncio.shield(
                        temporalio.workflow.execute_activity(
                            cancel_failed_scout_trial_activity,
                            input,
                            start_to_close_timeout=timedelta(minutes=1),
                            schedule_to_close_timeout=timedelta(minutes=3),
                            retry_policy=RetryPolicy(maximum_attempts=3),
                        )
                    )
                except (ActivityError, asyncio.CancelledError):
                    temporalio.workflow.logger.exception(
                        "Failed to stop the task after its scout trial worker failed",
                        extra={"team_id": input.team_id, "trial_launch_id": input.trial_launch_id},
                    )
            if managed_resume:
                output = RunSignalsScoutOutput(
                    run_id=None,
                    task_run_id=None,
                    status="cancelled" if is_cancelled_exception(error) else "failed",
                    runtime_s=0,
                    skill_name=input.skill_name,
                    skill_version=input.skill_version or 0,
                    skip_reason="Scout activity did not complete.",
                )
                await asyncio.shield(self._resume_step(input, output))
            raise
        if input.monitoring_check is not None and (
            output.run_id is not None or output.status in {"failed", "cancelled"}
        ):
            await self._finalize_monitoring_run(
                input,
                output.run_id,
                failed=output.status in {"failed", "cancelled"},
                execution_finished=output.status in {"completed", "failed", "cancelled"},
            )
        if managed_resume:
            await self._resume_step(input, output)
        return output

    async def _finalize_monitoring_run(
        self, input: RunSignalsScoutInput, run_id: str | None, *, failed: bool = False, execution_finished: bool = True
    ) -> None:
        await temporalio.workflow.execute_activity(
            finalize_monitoring_scout_run_activity,
            args=[input, run_id, failed, execution_finished],
            start_to_close_timeout=timedelta(seconds=30),
            schedule_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=5),
        )

    async def _sleep_start_delay(self, input: RunSignalsScoutInput) -> bool:
        """Sleep the start delay, then return whether the config can still run.

        The wake time goes on the memo, so a sleeping child does not look stuck in the Temporal UI.
        """
        delay = timedelta(seconds=input.start_delay_seconds)
        temporalio.workflow.upsert_memo({"scout_starts_at": (temporalio.workflow.now() + delay).isoformat()})
        await temporalio.workflow.sleep(delay, summary="Spread the scout run starts of one tick")
        return await temporalio.workflow.execute_activity(
            check_signals_scout_config_runnable_activity,
            input,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _evaluate_precheck(self, input: RunSignalsScoutInput) -> EvaluateScoutPrecheckOutput:
        try:
            return await temporalio.workflow.execute_activity(
                evaluate_signals_scout_precheck_activity,
                input,
                start_to_close_timeout=timedelta(seconds=PRECHECK_TIMEOUT_S + 20),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
        except ActivityError:
            # A pre-check that cannot finish must not turn the scout off.
            temporalio.workflow.logger.warning(
                "signals_scout: pre-check activity failed, running the scout",
                extra={"team_id": input.team_id, "skill_name": input.skill_name},
            )
            return EvaluateScoutPrecheckOutput(should_run=True)

    async def _resume_step(self, input: RunSignalsScoutInput, output: RunSignalsScoutOutput) -> None:
        await temporalio.workflow.execute_activity(
            resume_signals_scout_workflow_step,
            args=[input, output],
            start_to_close_timeout=timedelta(seconds=30),
            schedule_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=5),
        )


def _off_schedule_run_workflow_id(namespace: str, team_id: int, skill_name: str) -> str:
    """Deterministic workflow id for an off-schedule scout run.

    One namespace per trigger source, all distinct from the coordinator's per-tick child ids
    (`signals-scout-run-…`), so each path single-flights independently at the Temporal server.
    Stable per `(team, skill)` so the id-conflict policy has something to single-flight against.

    The readable skill fragment is truncated, but a digest of the *full* skill name is appended so
    two custom scouts sharing the first 60 chars still map to distinct ids — otherwise
    `WorkflowIDConflictPolicy.FAIL` would 409 one scout while its truncation-twin is running.
    """
    safe_skill = skill_name.replace(" ", "_")[:60]
    digest = hashlib.sha256(skill_name.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
    return f"{namespace}-{team_id}-{safe_skill}-{digest}"


def manual_run_workflow_id(team_id: int, skill_name: str) -> str:
    """Deterministic workflow id for an on-demand (`run now`) scout run."""
    return _off_schedule_run_workflow_id("signals-scout-manual-run", team_id, skill_name)


def workflow_triggered_run_workflow_id(team_id: int, skill_name: str) -> str:
    """Deterministic workflow id for a run fired by a workflow step that runs a scout."""
    return _off_schedule_run_workflow_id("signals-scout-workflow-run", team_id, skill_name)


@async_to_sync
async def _start_off_schedule_run(
    client: Client,
    *,
    workflow_id: str,
    team_id: int,
    skill_name: str,
    source: str,
    workflow_origin_key: str | None = None,
    run_note: str | None = None,
    check_id: str | None = None,
    check_dispatched_at: datetime | None = None,
    trigger_workflow_id: str | None = None,
    pending_trigger_ids: tuple[str, ...] = (),
) -> str:
    """Start one `RunSignalsScoutWorkflow` off-schedule under `workflow_id`; return the id.

    Reusing the scheduled path's workflow means an off-schedule run inherits every guard it has —
    the activity's quota check, and the runner's withheld-skill denylist, stale-run self-heal, and
    single-flight — but not the per-scout schedule or `last_run_at`, which it deliberately leaves
    untouched. That is also why its failures don't feed the failure-streak breaker, whose threshold
    is sized on the schedule, while a success still clears the streak and can resume a paused lane.

    `ALLOW_DUPLICATE` lets the stable id be reused once the prior run under it has closed; `FAIL`
    rejects a second start while one is running, raising `WorkflowAlreadyStartedError` for the
    caller to map to a 409.
    """
    await client.start_workflow(
        RunSignalsScoutWorkflow.run,
        RunSignalsScoutInput(
            team_id=team_id,
            skill_name=skill_name,
            triggered_by=source,
            workflow_origin_key=workflow_origin_key,
            run_note=run_note,
            check_id=check_id,
            check_dispatched_at=check_dispatched_at,
            trigger_workflow_id=trigger_workflow_id,
            pending_trigger_ids=tuple(pending_trigger_ids),
        ),
        id=workflow_id,
        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
    )
    return workflow_id


def start_manual_signals_scout_run(
    client: Client, *, team_id: int, skill_name: str, run_note: str | None = None
) -> str:
    """Dispatch one on-demand scout run on the signals task queue; return its workflow id.

    `run_note` is optional steering for this run alone. The workflow id is stable per
    `(team, skill)`, so a note never outlives the run it was typed for: the next dispatch under
    the same id carries whatever that caller passed, or nothing.
    """
    return _start_off_schedule_run(
        client,
        workflow_id=manual_run_workflow_id(team_id, skill_name),
        team_id=team_id,
        skill_name=skill_name,
        source=TRIGGERED_BY_MANUAL,
        run_note=run_note,
    )


@async_to_sync
async def start_onboarding_signals_scout_run(
    client: Client, *, team_id: int, skill_name: str, run_note: str | None = None
) -> str:
    workflow_id = _off_schedule_run_workflow_id("signals-scout-onboarding", team_id, skill_name)
    try:
        await client.start_workflow(
            RunSignalsScoutWorkflow.run,
            RunSignalsScoutInput(
                team_id=team_id, skill_name=skill_name, triggered_by=TRIGGERED_BY_ONBOARDING, run_note=run_note
            ),
            id=workflow_id,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except WorkflowAlreadyStartedError:
        pass
    return workflow_id


@async_to_sync
async def start_first_space_signals_scout_run(
    client: Client, *, team_id: int, run_note: str, request: FirstSpaceRequest
) -> UUID:
    """Dispatch the first-space scout for one request; return the id its run row will take.

    The run row takes the workflow run's id, so the request can name the run before the row exists.
    `FAIL` refuses a second start while a run under the stable id is open, raising
    `WorkflowAlreadyStartedError`. `ALLOW_DUPLICATE` lets each later request reuse the id.
    """
    handle = await client.start_workflow(
        RunSignalsScoutWorkflow.run,
        RunSignalsScoutInput(
            team_id=team_id,
            skill_name=FIRST_SPACE_SCOUT,
            triggered_by=TRIGGERED_BY_ONBOARDING,
            run_note=run_note,
            first_space_request=request,
        ),
        id=_off_schedule_run_workflow_id("signals-scout-first-space", team_id, FIRST_SPACE_SCOUT),
        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
    )
    if handle.result_run_id is None:
        raise RuntimeError("Temporal started the first-space scout without a run id")
    return UUID(handle.result_run_id)


def trial_run_workflow_id(team_id: int, launch_id: str) -> str:
    return f"signals-scout-trial-{team_id}-{launch_id}"


@async_to_sync
async def start_trial_signals_scout_run(client: Client, *, team_id: int, skill_name: str, launch_id: str) -> str:
    workflow_id = trial_run_workflow_id(team_id, launch_id)
    try:
        await client.start_workflow(
            RunSignalsScoutWorkflow.run,
            RunSignalsScoutInput(
                team_id=team_id,
                skill_name=skill_name,
                triggered_by="experiment",
                trial_launch_id=launch_id,
            ),
            id=workflow_id,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
    except WorkflowAlreadyStartedError:
        # A completed trial is still the result of this launch; retries must not buy another run.
        pass
    return workflow_id


def check_run_workflow_id(team_id: int, skill_name: str) -> str:
    """Deterministic workflow id for a run dispatched to answer a report check."""
    return _off_schedule_run_workflow_id("signals-scout-check-run", team_id, skill_name)


def start_check_signals_scout_run(
    client: Client, *, team_id: int, skill_name: str, run_note: str, check_id: str, dispatched_at: datetime
) -> str:
    """Dispatch one scout run to answer a report check; return its workflow id.

    Its own id namespace, like the manual and workflow paths, so a check dispatch and a human's
    "Run now" single-flight separately. Two checks on the same lane still share the id, so the
    second one is refused while the first is running and its coordinator tick defers it.

    `run_note` is required here: the note is the whole brief. A check run with no note has nothing
    to answer, so the caller composes it (`report_check_agent.build_check_run_note`) rather than
    leaving the lane to guess.
    """
    return _start_off_schedule_run(
        client,
        workflow_id=check_run_workflow_id(team_id, skill_name),
        team_id=team_id,
        skill_name=skill_name,
        source=TRIGGERED_BY_CHECK,
        run_note=run_note,
        check_id=check_id,
        check_dispatched_at=dispatched_at,
    )


def start_workflow_signals_scout_run(
    client: Client,
    *,
    team_id: int,
    skill_name: str,
    workflow_origin_key: str | None = None,
    run_note: str | None = None,
    trigger_workflow_id: str | None = None,
    pending_trigger_ids: tuple[str, ...] = (),
) -> str:
    """Dispatch one workflow-triggered scout run on the signals task queue; return its workflow id.

    Its own id namespace, so a workflow fire and a human's "Run now" single-flight separately — a
    human testing a scout shouldn't 409 the automation, or vice versa. The overlap that matters
    (one live run per `(team, skill)`) is still caught by the runner's single-flight and the
    callers' in-flight pre-check, both source-agnostic.

    `run_note` is the note the step rendered from its triggering event, for this run alone.
    `trigger_workflow_id` is the workflow that fired, so the run can name it.
    `pending_trigger_ids` are queued fires the run takes when it starts, and renders in place of `run_note`.
    """
    return _start_off_schedule_run(
        client,
        workflow_id=workflow_triggered_run_workflow_id(team_id, skill_name),
        team_id=team_id,
        skill_name=skill_name,
        source=TRIGGERED_BY_WORKFLOW,
        workflow_origin_key=workflow_origin_key,
        run_note=run_note,
        trigger_workflow_id=trigger_workflow_id,
        pending_trigger_ids=pending_trigger_ids,
    )


@async_to_sync
async def start_monitoring_signals_scout_run(
    client: Client, *, team_id: int, skill_name: str, run_note: str, binding: MonitoringScoutCheck
) -> str:
    workflow_id = _off_schedule_run_workflow_id("signals-scout-monitoring", team_id, skill_name)
    await client.start_workflow(
        RunSignalsScoutWorkflow.run,
        RunSignalsScoutInput(
            team_id=team_id,
            skill_name=skill_name,
            triggered_by=TRIGGERED_BY_MONITORING,
            run_note=run_note,
            monitoring_check=binding,
        ),
        id=workflow_id,
        task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
    )
    return workflow_id
