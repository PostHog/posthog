import time
import asyncio
from datetime import datetime, timedelta
from uuid import UUID

from django.conf import settings
from django.utils import timezone

import structlog
from asgiref.sync import async_to_sync
from prometheus_client import Counter
from temporalio.client import WorkflowExecutionStatus
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from posthog.models import Team
from posthog.temporal.common.client import async_connect

from products.signals.backend.models import SignalReport
from products.signals.backend.monitor_pr import (
    attempt_key_from_timestamp,
    fail_stale_pr_monitoring,
    is_pr_monitoring_attempt,
    monitor_pr_workflow_id,
)
from products.signals.backend.pacing import daily_pacing_gate
from products.signals.backend.temporal.summary import (
    SignalReportSummaryWorkflow,
    revert_report_to_candidate,
    summary_execution_timeout,
)
from products.signals.backend.temporal.types import RESEARCH_DEBOUNCE_SECONDS, SignalReportSummaryWorkflowInputs

logger = structlog.get_logger(__name__)

# A report that is still IN_PROGRESS this long after its run started has outlived the run's
# `execution_timeout`. The margin covers the delay before Temporal enforces the timeout.
STUCK_RESEARCH_CUTOFF = summary_execution_timeout(RESEARCH_DEBOUNCE_SECONDS) + timedelta(minutes=15)
STUCK_RESEARCH_BATCH_SIZE = 100
STUCK_RESEARCH_LOOKUP_CONCURRENCY = 10
STUCK_RESEARCH_LOOKUP_TIMEOUT = 80
STUCK_RESEARCH_SWEEP_TIMEOUT = 110

DEFERRED_RESEARCH_TEAM_BATCH_SIZE = 200
# Low, because every research run started in one pass passes the pacing gate before any of them has
# spent, so each pass can overshoot the day's allowance by up to this many runs per team.
DEFERRED_RESEARCH_STARTS_PER_TEAM = 5

DEFERRED_RESEARCH_REPORTS_STARTED = Counter(
    "signals_deferred_research_reports_started_total",
    "CANDIDATE reports whose research daily spend pacing deferred, started again by the sweep.",
)

STUCK_RESEARCH_REPORTS_RECOVERED = Counter(
    "signals_stuck_research_reports_recovered_total",
    "IN_PROGRESS reports with no running research workflow that the sweep recovered.",
)


def _workflow_id_for_stale_report(
    team_id: int, report_id: UUID, pr_monitoring_attempt: bool, last_run_at: datetime | None
) -> str:
    if pr_monitoring_attempt:
        return monitor_pr_workflow_id(team_id, str(report_id), attempt_key_from_timestamp(last_run_at))
    return SignalReportSummaryWorkflow.workflow_id_for(team_id, str(report_id))


def _recover_stale_report(
    team_id: int, report_id: UUID, pr_monitoring_attempt: bool, *, started_before: datetime
) -> bool:
    if pr_monitoring_attempt:
        return fail_stale_pr_monitoring(team_id, str(report_id), started_before=started_before)
    return revert_report_to_candidate(team_id, str(report_id), started_before=started_before)


def recover_stuck_research_reports() -> int:
    """Recover IN_PROGRESS reports that no research workflow still runs. Returns how many moved.

    A run that reaches its `execution_timeout`, or that someone terminates, never runs the workflow's
    error handling, and no promotion rule picks up an IN_PROGRESS report. Signal-driven reports return
    to CANDIDATE so they re-promote on the next matching signal; PR monitoring reports move to FAILED
    so the initiator can retry them.
    """
    sweep_started = time.monotonic()
    started_before = timezone.now() - STUCK_RESEARCH_CUTOFF
    rows = list(
        SignalReport.objects.filter(status=SignalReport.Status.IN_PROGRESS, last_run_at__lt=started_before)
        .order_by("last_run_at")
        .values_list("team_id", "id", "scout_idempotency_key", "self_driving_funding", "run_count", "last_run_at")[
            :STUCK_RESEARCH_BATCH_SIZE
        ]
    )
    if not rows:
        return 0
    stale = [
        (
            team_id,
            report_id,
            is_pr_monitoring_attempt(idempotency_key, self_driving_funding, last_run_at, run_count=run_count),
            last_run_at,
        )
        for team_id, report_id, idempotency_key, self_driving_funding, run_count, last_run_at in rows
    ]
    lookup_timeout = max(0, STUCK_RESEARCH_LOOKUP_TIMEOUT - (time.monotonic() - sweep_started))
    workflow_statuses = async_to_sync(_research_workflow_statuses)(stale, lookup_timeout)
    recovered = 0
    for team_id, report_id, pr_monitoring_attempt, _last_run_at in stale:
        if time.monotonic() - sweep_started >= STUCK_RESEARCH_SWEEP_TIMEOUT:
            break
        if report_id not in workflow_statuses:
            continue
        workflow_status = workflow_statuses[report_id]
        if workflow_status == WorkflowExecutionStatus.RUNNING:
            continue
        if _recover_stale_report(team_id, report_id, pr_monitoring_attempt, started_before=started_before):
            recovered += 1
            STUCK_RESEARCH_REPORTS_RECOVERED.inc()
            logger.warning(
                "signals.research.stuck_report_recovered",
                team_id=team_id,
                report_id=str(report_id),
                workflow_status=workflow_status.name if workflow_status else "NOT_FOUND",
            )
    return recovered


async def _research_workflow_statuses(
    reports: list[tuple[int, UUID, bool, datetime | None]],
    timeout: float,
) -> dict[UUID, WorkflowExecutionStatus | None]:
    """Map each report to the status of its research workflow, or None when Temporal has no such workflow.

    A report that Temporal could not describe has no entry, so the sweep leaves it for the next run.
    """
    statuses: dict[UUID, WorkflowExecutionStatus | None] = {}

    async def describe_report(
        team_id: int,
        report_id: UUID,
        pr_monitoring_attempt: bool,
        last_run_at: datetime | None,
        semaphore: asyncio.Semaphore,
    ) -> None:
        async with semaphore:
            workflow_id = _workflow_id_for_stale_report(team_id, report_id, pr_monitoring_attempt, last_run_at)
            try:
                description = await client.get_workflow_handle(workflow_id).describe(rpc_timeout=timedelta(seconds=5))
            except RPCError as error:
                if error.status == RPCStatusCode.NOT_FOUND:
                    statuses[report_id] = None
                else:
                    logger.warning(
                        "signals.research.stuck_report_describe_failed",
                        team_id=team_id,
                        report_id=str(report_id),
                        error=str(error),
                    )
                return
            statuses[report_id] = description.status

    try:
        async with asyncio.timeout(timeout):
            client = await async_connect()
            semaphore = asyncio.Semaphore(STUCK_RESEARCH_LOOKUP_CONCURRENCY)
            async with asyncio.TaskGroup() as tasks:
                for team_id, report_id, pr_monitoring_attempt, last_run_at in reports:
                    tasks.create_task(
                        describe_report(team_id, report_id, pr_monitoring_attempt, last_run_at, semaphore)
                    )
    except TimeoutError:
        logger.warning("signals.research.stuck_report_lookup_timed_out")
    return statuses


def start_deferred_research_reports() -> int:
    """Start research that daily spend pacing deferred, for teams whose allowance has room again.

    Returns how many runs started. A team that turned pacing off, or lost the flag, is no longer
    limited, so its deferred research starts too. The marker is cleared before the start and restored
    if the start fails, so a run that defers again sets a fresh marker rather than losing it.
    """
    deferred = SignalReport.objects.filter(status=SignalReport.Status.CANDIDATE, research_deferred_at__isnull=False)
    team_ids = list(
        deferred.order_by("team_id").values_list("team_id", flat=True).distinct()[:DEFERRED_RESEARCH_TEAM_BATCH_SIZE]
    )
    to_start: list[SignalReportSummaryWorkflowInputs] = []
    for team in Team.objects.select_related("organization").filter(id__in=team_ids):
        if daily_pacing_gate(team).limited:
            continue
        rows = (
            deferred.filter(team_id=team.id)
            .order_by("research_deferred_at")
            .values_list("id", "triggering_signal_id")[:DEFERRED_RESEARCH_STARTS_PER_TEAM]
        )
        to_start.extend(
            SignalReportSummaryWorkflowInputs(
                team_id=team.id,
                report_id=str(report_id),
                signal_id=str(signal_id) if signal_id else None,
            )
            for report_id, signal_id in rows
        )
    if not to_start:
        return 0
    deferred_at = dict(
        SignalReport.objects.filter(id__in=[inputs.report_id for inputs in to_start]).values_list(
            "id", "research_deferred_at"
        )
    )
    SignalReport.objects.filter(id__in=deferred_at.keys()).update(research_deferred_at=None)
    failed = async_to_sync(_start_research_workflows)(to_start)
    for inputs in failed:
        SignalReport.objects.filter(
            id=inputs.report_id, status=SignalReport.Status.CANDIDATE, research_deferred_at__isnull=True
        ).update(research_deferred_at=deferred_at[UUID(inputs.report_id)])
    started = len(to_start) - len(failed)
    DEFERRED_RESEARCH_REPORTS_STARTED.inc(started)
    return started


async def _start_research_workflows(
    to_start: list[SignalReportSummaryWorkflowInputs],
) -> list[SignalReportSummaryWorkflowInputs]:
    """Start a research run per report and return the ones that could not start.

    A report whose research workflow already runs counts as started: that run reads the report as it is.
    """
    failed: list[SignalReportSummaryWorkflowInputs] = []
    try:
        client = await async_connect()
    except Exception:
        logger.warning("signals.research.deferred_start_connect_failed", exc_info=True)
        return to_start
    for inputs in to_start:
        try:
            await client.start_workflow(
                SignalReportSummaryWorkflow.run,
                inputs,
                id=SignalReportSummaryWorkflow.workflow_id_for(inputs.team_id, inputs.report_id),
                task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                execution_timeout=summary_execution_timeout(),
            )
        except WorkflowAlreadyStartedError:
            pass
        except Exception:
            logger.warning(
                "signals.research.deferred_start_failed",
                team_id=inputs.team_id,
                report_id=inputs.report_id,
                exc_info=True,
            )
            failed.append(inputs)
    return failed
