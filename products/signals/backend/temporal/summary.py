"""Temporal workflow that generates and persists signal report summaries."""

import json
import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

import structlog
import temporalio
import posthoganalytics
from structlog.types import FilteringBoundLogger
from temporalio import workflow
from temporalio.client import WorkflowExecutionStatus
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    TimeoutError as TemporalTimeoutError,
)
from temporalio.workflow import ParentClosePolicy

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.dataclasses import frozen
from posthog.event_usage import groups
from posthog.kafka_client.routing import get_producer
from posthog.kafka_client.topics import KAFKA_SIGNALS_REPORT_COMPLETED
from posthog.models import Organization, Team
from posthog.sync import database_sync_to_async, database_sync_to_async_pool
from posthog.temporal.common.client import async_connect
from posthog.temporal.common.scoped import scoped_temporal
from posthog.temporal.common.utils import close_db_connections

from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.artefact_schemas import CheckAuthoringStatus, NoteArtefact
from products.signals.backend.auto_start import (
    RequestedImplementation,
    maybe_autostart_from_report_artefacts,
    start_requested_implementation,
)
from products.signals.backend.github_optional import RepositoryAccessTemporarilyUnavailable
from products.signals.backend.github_readiness import (
    CheckReportGitHubReadinessInput,
    check_report_github_readiness_activity,
)
from products.signals.backend.issue_dependencies import reports_waiting_on_issues_of
from products.signals.backend.models import (
    SIGNALS_AT_RUN_INCREMENT,
    SignalReport,
    SignalReportArtefact,
    SignalSpend,
    SignalTeamConfig,
)
from products.signals.backend.report_generation.research import ActionabilityChoice, ReportLayer
from products.signals.backend.report_generation.select_repo import RepoSelectionResult
from products.signals.backend.report_metric_query_access import query_filter_shape_allows_read
from products.signals.backend.report_metrics import REPORT_METRIC_GOAL_FIELDS
from products.signals.backend.report_tags import coerce_report_tags
from products.signals.backend.spend import (
    begin_report_spend,
    finish_report_spend,
    lock_signal_spend,
    report_triggering_signal,
    submit_signal_metadata_updates,
)
from products.signals.backend.stack_plan import (
    create_layer_reports,
    start_unblocked_layers,
    start_unblocked_layers_of_plan,
)
from products.signals.backend.startup_failure import (
    ResearchStartupFailure,
    notify_research_startup_failure,
    report_startup_failure,
    research_startup_failure,
    startup_failure_message,
)
from products.signals.backend.task_run_artefacts import (
    SIGNALS_PRODUCT,
    TASK_RUN_TYPE_RESEARCH,
    append_task_run_artefact,
)
from products.signals.backend.temporal import metrics
from products.signals.backend.temporal.agentic.report import (
    RESEARCH_SANDBOX_UNAVAILABLE_ERROR_TYPE,
    RunAgenticReportInput,
    RunAgenticReportOutput,
    run_agentic_report_activity,
)
from products.signals.backend.temporal.agentic.select_repository import (
    SelectRepositoryInput,
    github_optional_pilot_activity,
    select_repository_activity,
)
from products.signals.backend.temporal.inbox_notification import (
    InboxNotificationInput,
    SignalReportInboxNotificationWorkflow,
)
from products.signals.backend.temporal.report_safety_judge import SafetyJudgeInput, report_safety_judge_activity
from products.signals.backend.temporal.signal_queries import (
    FetchSignalsForReportInput,
    FetchSignalsForReportOutput,
    fetch_signals_for_report_activity,
)
from products.signals.backend.temporal.types import (
    IMPLEMENTATION_DEBOUNCE_SECONDS,
    NEW_SELF_DRIVING_GRACE,
    SignalData,
    SignalReportSummaryWorkflowInputs,
    next_research_bucket,
)
from products.tasks.backend.facade.api import get_task_run

logger = structlog.get_logger(__name__)

# A freshly promoted report's signals can trail its summary run into ClickHouse by a few seconds
# (the emit -> embed -> insert path is asynchronous), so an empty first fetch is retried before it
# is trusted. Six 10s attempts comfortably covers observed p99 ingestion lag.
EMPTY_FETCH_RETRY_ATTEMPTS = 6
EMPTY_FETCH_RETRY_INTERVAL = timedelta(seconds=10)


async def _capture_report_event(
    event: str,
    team: Team,
    organization: Organization,
    report_id: str,
    signal_count: int,
    run_count: int,
    source_products: list[str],
    result: str | None = None,
    failure_reason: str | None = None,
    error_type: str | None = None,
    pending_reason: str | None = None,
    chart_count: int | None = None,
    charts_enabled: bool | None = None,
) -> None:
    properties: dict = {
        "report_id": report_id,
        "signal_count": signal_count,
        "run_count": run_count,
        "source_products": source_products,
    }
    if temporalio.activity.in_activity():
        info = temporalio.activity.info()
        properties.update(workflow_id=info.workflow_id, workflow_run_id=info.workflow_run_id)
    if result is not None:
        properties["result"] = result
    # Only the two outcomes that write prose carry a chart set, so the property is absent rather
    # than zero on the others — a `failed` run charting nothing is not the same observation as a
    # report that landed without a chart. The count is the report's stored set after the
    # transition, which a run that authored nothing leaves standing from the run before it.
    if chart_count is not None:
        properties["chart_count"] = chart_count
    # Chart rate is only readable within the population that could chart, so the rollout state this
    # run saw rides along with the count. Absent when no research ran to ask.
    if charts_enabled is not None:
        properties["charts_enabled"] = charts_enabled
    if failure_reason is not None:
        properties["failure_reason"] = failure_reason
    if error_type is not None:
        properties["error_type"] = error_type
    if pending_reason is not None:
        properties["pending_reason"] = pending_reason

    if event == "signal_report_completed" and result is not None:
        metrics.increment_report_completed(result, failure_reason=failure_reason, error_type=error_type)

    try:
        if event == "signal_report_completed":
            content = (
                await SignalReportArtefact.objects.filter(
                    team_id=team.pk, report_id=report_id, type=SignalReportArtefact.ArtefactType.REPO_SELECTION
                )
                .order_by("-created_at")
                .values_list("content", flat=True)
                .afirst()
            )
            context = json.loads(content).get("research_context") if content else None
            if context:
                properties.update(
                    github_optional=True, research_mode=context["mode"], repository_status=context["repository_status"]
                )
        posthoganalytics.capture(
            event=event,
            distinct_id=str(team.uuid),
            properties=properties,
            groups=groups(organization, team),
        )
    except Exception as e:
        # Swallow the exception, to avoid breaking the flow over failed analytics event
        posthoganalytics.capture_exception(e)
        logger.exception(
            "Failed to capture signal report event",
            event=event,
            report_id=report_id,
        )


def _activity_error_type(error: BaseException) -> str | None:
    if not isinstance(error, ActivityError):
        return None
    if isinstance(error.cause, TemporalTimeoutError):
        return "activity_timeout"
    # Temporal puts the class name of an unhandled activity exception in the ApplicationError type.
    if isinstance(error.cause, ApplicationError):
        return error.cause.type
    return None


@frozen
class ReportDecision:
    title: str
    summary: str
    choice: ActionabilityChoice
    explanation: str
    # Resolved chart payload to store with the title/summary (see `RunAgenticReportOutput.charts`):
    # a JSON set, `[]` to clear, or `None` to leave the column alone. `None` for the no-repo branch,
    # which does no research.
    charts: list[dict[str, Any]] | None = None
    # Resolved metric payload with the same preserve/replace/clear semantics as charts.
    metrics: list[dict[str, Any]] | None = None
    revise_measurement_plan_metric_ids: list[str] | None = None
    retire_measurement_plan_metric_ids: list[str] | None = None
    previous_measurement_plan_ids: dict[str, str] | None = None
    # Check specs the research run's verification turn authored, and the research task they are
    # attributed to. Empty for the no-repo branch, which does no research.
    checks: list[dict[str, Any]] | None = None
    reconcile_checks: bool = False
    checks_summary: str | None = None
    checks_error: str | None = None
    checks_snapshot: dict[str, str] | None = None
    checks_monitoring_enabled: bool = False
    layers: list[dict[str, Any]] = field(default_factory=list)
    research_task_id: str | None = None
    # The chart rollout state the research run saw (see `RunAgenticReportOutput.charts_enabled`).
    # `None` for the no-repo branch, which does no research and so never asks.
    charts_enabled: bool | None = None
    # Suggested prompts to store with the title/summary (see `RunAgenticReportOutput.suggested_prompts`).
    # `None` for the no-repo branch, which keeps the prose and so keeps the prompts too.
    suggested_prompts: list[str] | None = field(default_factory=list)
    # The report's whole tag set to store with the title/summary, or `None` to keep the stored set.
    # `None` for the no-repo branch, which does no research.
    tags: list[str] | None = None
    # Work-log note to append with the transition. The no-repo branch records its blocker here
    # instead of in the title/summary.
    note: str | None = None
    # Set by the no-repo branch, which does no research. Its `title`/`summary` are placeholders that
    # fill only blank fields (a recurrence of a safety-failed report starts blank), so a report keeps
    # the content it is searched and deduplicated by. They stay non-null because an older activity
    # worker in a rolling deploy rejects `None`.
    keep_existing_content: bool = False
    # Which of the two doors into PENDING_INPUT produced this decision, so telemetry can tell a
    # broken repo-selection integration apart from the agent legitimately asking for human input.
    # Irrelevant (left `None`) unless `choice == ActionabilityChoice.REQUIRES_HUMAN_INPUT`.
    pending_reason: str | None = None


@temporalio.activity.defn
async def check_report_task_settlement_activity(input: SignalReportSummaryWorkflowInputs) -> None:
    @database_sync_to_async
    def task_run_ids() -> list[str]:
        return [
            str(run_id)
            for run_id in SignalSpend.objects.for_team(input.team_id)
            .filter(signal_id=input.signal_id, task_run_id__isnull=False)
            .values_list("task_run_id", flat=True)
        ]

    run_ids = await task_run_ids()
    if not run_ids:
        return
    client = await async_connect()
    for run_id in run_ids:
        run = await database_sync_to_async(get_task_run)(run_id, team_id=input.team_id)
        if run is None:
            raise ApplicationError("Spend task run no longer exists", non_retryable=True)
        execution = await client.get_workflow_handle(run.workflow_id).describe(rpc_timeout=timedelta(seconds=5))
        if execution.status == WorkflowExecutionStatus.RUNNING:
            # Retry backoff frees the shared activity slot while the task settles.
            raise ApplicationError("Task spend is still settling", type="TaskSpendPending")
        if execution.status != WorkflowExecutionStatus.COMPLETED:
            raise ApplicationError("Task workflow did not complete settlement", non_retryable=True)


RESEARCH_SANDBOX_RETRY_DELAYS = (timedelta(minutes=10), timedelta(minutes=20), timedelta(minutes=40))
RESEARCH_SANDBOX_RETRY_BUDGET = sum(RESEARCH_SANDBOX_RETRY_DELAYS, timedelta())


def summary_execution_timeout(debounce_seconds: int = 0) -> timedelta:
    """The `execution_timeout` of a summary workflow that waits `debounce_seconds` before it researches.

    The hour covers the research work. The other terms cover the workflow's own sleeps, which the hour
    was never sized for: the research debounce at entry, the implementation buffer at settle, and the
    waits between sandbox retries. A run that loops through several buffers can still outlive this.
    It is a backstop, and the report stays READY and re-promotes.
    """
    return (
        timedelta(hours=1, seconds=debounce_seconds + IMPLEMENTATION_DEBOUNCE_SECONDS) + RESEARCH_SANDBOX_RETRY_BUDGET
    )


def _is_research_sandbox_unavailable(error: BaseException) -> bool:
    cause = error.cause if isinstance(error, temporalio.exceptions.ActivityError) else error
    return (
        isinstance(cause, temporalio.exceptions.ApplicationError)
        and cause.type == RESEARCH_SANDBOX_UNAVAILABLE_ERROR_TYPE
    )


@temporalio.workflow.defn(name="signal-report-summary")
class SignalReportSummaryWorkflow:
    def __init__(self) -> None:
        self._quota_admitted = False

    @staticmethod
    def parse_inputs(inputs: list[str]) -> SignalReportSummaryWorkflowInputs:
        loaded = json.loads(inputs[0])
        return SignalReportSummaryWorkflowInputs(**loaded)

    @staticmethod
    def workflow_id_for(team_id: int, report_id: str) -> str:
        return f"signals-report:{team_id}:{report_id}"

    async def _wait_for_task_settlement(self, inputs: SignalReportSummaryWorkflowInputs) -> None:
        if inputs.signal_id and workflow.patched("signals-wait-for-task-settlement"):
            try:
                await workflow.execute_activity(
                    check_report_task_settlement_activity,
                    inputs,
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=timedelta(minutes=20),
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=5), maximum_interval=timedelta(seconds=30)
                    ),
                )
            except ActivityError:
                # Billing failure must not rerun paid research or discard its result.
                workflow.logger.exception("signals.spend.accounting_failed", extra={"signal_id": inputs.signal_id})

    async def _publish_spend(self, inputs: SignalReportSummaryWorkflowInputs) -> None:
        try:
            await workflow.execute_activity(
                publish_report_spend_activity,
                inputs,
                start_to_close_timeout=timedelta(minutes=20),
                schedule_to_close_timeout=timedelta(minutes=20),
                retry_policy=RetryPolicy(initial_interval=timedelta(seconds=5), maximum_interval=timedelta(seconds=30)),
            )
        except Exception:
            workflow.logger.exception("Failed to publish completed signal spend")

    @temporalio.workflow.run
    async def run(self, inputs: SignalReportSummaryWorkflowInputs) -> None:
        with posthoganalytics.new_context(capture_exceptions=False):
            posthoganalytics.tag("team_id", inputs.team_id)
            posthoganalytics.tag("report_id", inputs.report_id)
            posthoganalytics.tag("product", "signals")
            try:
                await self._run_impl(inputs)
            finally:
                if workflow.patched("signals-publish-spend-on-completion") and not workflow.patched(
                    "signals-spend-explicit-owner"
                ):
                    await self._publish_spend(inputs)

    async def _run_impl(self, inputs: SignalReportSummaryWorkflowInputs) -> None:
        # Bind team_id + report_id so all logs flow to the log_entries sink (the Temporal
        # structlog renderer skips producing when team_id isn't in the event dict).
        log = logger.bind(team_id=inputs.team_id, report_id=inputs.report_id)
        # Wait before researching so a burst of signals lands in one run. This workflow already holds
        # the report's workflow ID, so every signal arriving while it waits is swallowed by the
        # WorkflowAlreadyStartedError handler in grouping rather than spawning its own run, and the
        # fetch below then picks up the whole burst. patched(): in-flight histories predate the timer.
        if inputs.debounce_seconds and workflow.patched("signals-research-debounce"):
            log.info("Debouncing research", debounce_seconds=inputs.debounce_seconds)
            await workflow.sleep(timedelta(seconds=inputs.debounce_seconds))
        # If new signals arrived after the report was generated - loop back to process them also
        max_iterations = 10  # Basic safety guard
        for _ in range(max_iterations):
            # Loop internally rather than spawning new workflows because summary workflows are
            # fire-and-forget (ParentClosePolicy.ABANDON), so there's no external caller to wait/restart them.
            if workflow.patched("signals-spend-explicit-owner"):
                signal_id = inputs.signal_id or await workflow.execute_activity(
                    report_spend_owner_activity,
                    inputs,
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                if signal_id is None:
                    log.info("Report has no open spend owner, waiting for a new triggering signal")
                    return
                try:
                    should_loop = await self._run_once(replace(inputs, signal_id=signal_id), log)
                finally:
                    if signal_id:
                        await self._publish_spend(replace(inputs, signal_id=signal_id))
                inputs = replace(inputs, signal_id=None)
            else:
                should_loop = await self._run_once(inputs, log)
            if not should_loop:
                return
        log.warning(
            "Report hit max loop iterations, exiting",
            max_iterations=max_iterations,
        )

    async def _quota_gate_pauses(self, inputs: SignalReportSummaryWorkflowInputs, stage: str) -> bool:
        return await workflow.execute_activity(
            check_report_quota_gate_activity,
            CheckReportQuotaGateInput(
                team_id=inputs.team_id,
                report_id=inputs.report_id,
                stage=stage,
                admitted=self._quota_admitted,
                signal_id=inputs.signal_id,
                operator_rerun=inputs.operator_rerun,
            ),
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _run_research(
        self, log: FilteringBoundLogger, research_input: RunAgenticReportInput
    ) -> RunAgenticReportOutput:
        retries = 0
        while True:
            try:
                return await workflow.execute_activity(
                    run_agentic_report_activity,
                    research_input,
                    start_to_close_timeout=timedelta(hours=4),
                    heartbeat_timeout=timedelta(minutes=5),
                    # Retry once: the sandbox agent turn can time out (poll_for_turn) or hit a transient LLM 429.
                    retry_policy=RetryPolicy(maximum_attempts=2),
                )
            except temporalio.exceptions.ActivityError as error:
                if (
                    not workflow.patched("signals-research-sandbox-retry")
                    or not _is_research_sandbox_unavailable(error)
                    or retries >= len(RESEARCH_SANDBOX_RETRY_DELAYS)
                ):
                    raise
            delay = RESEARCH_SANDBOX_RETRY_DELAYS[retries]
            retries += 1
            log.warning(
                "Research sandbox unavailable, retrying after delay",
                attempt=retries,
                delay_seconds=int(delay.total_seconds()),
            )
            await workflow.sleep(delay)

    async def _revert_report_to_candidate(self, inputs: SignalReportSummaryWorkflowInputs) -> None:
        await workflow.execute_activity(
            revert_report_to_candidate_activity,
            RevertReportToCandidateInput(team_id=inputs.team_id, report_id=inputs.report_id),
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )

    async def _fetch_signals(
        self, inputs: SignalReportSummaryWorkflowInputs, log: FilteringBoundLogger
    ) -> FetchSignalsForReportOutput:
        required_signal_id = inputs.signal_id if workflow.patched("signals-required-refresh-snapshot") else None
        fetch_input = FetchSignalsForReportInput(
            team_id=inputs.team_id,
            report_id=inputs.report_id,
            required_signal_id=required_signal_id,
            enabled_sources_only=inputs.github_recovery,
            for_research=True,
            operator_rerun=inputs.operator_rerun,
        )
        fetch_result: FetchSignalsForReportOutput = await workflow.execute_activity(
            fetch_signals_for_report_activity,
            fetch_input,
            start_to_close_timeout=timedelta(minutes=5),
            schedule_to_close_timeout=timedelta(minutes=10) if required_signal_id else None,
            retry_policy=(
                RetryPolicy(initial_interval=timedelta(seconds=10), maximum_interval=timedelta(seconds=30))
                if required_signal_id
                else RetryPolicy(maximum_attempts=3)
            ),
        )
        # patched(): histories recorded before the retry loop have no timers to replay.
        if (
            fetch_result.signals
            or fetch_result.fetched_signal_count
            or not workflow.patched("signals-empty-fetch-retry")
        ):
            return fetch_result
        for attempt in range(1, EMPTY_FETCH_RETRY_ATTEMPTS + 1):
            log.info("No signals visible in ClickHouse yet, retrying fetch", attempt=attempt)
            await workflow.sleep(EMPTY_FETCH_RETRY_INTERVAL)
            fetch_result = await workflow.execute_activity(
                fetch_signals_for_report_activity,
                fetch_input,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if fetch_result.signals:
                metrics.increment_report_fetch_recovered(attempt)
                return fetch_result
        return fetch_result

    async def _replay_removed_report_canvas(self, inputs: SignalReportSummaryWorkflowInputs) -> None:
        # Executions that were in flight when the report-canvas pipeline was removed have those
        # commands in their history and have to reissue them to replay. `patched()` is False only
        # while replaying a history without the marker, so a live run never gets past the guard and
        # no canvas is ever generated. Activity and workflow are named by string because the code
        # behind them is gone; replay only matches the names. Delete once no execution predating the
        # removal is still open.
        if workflow.patched("signals-report-canvases-removed"):
            return
        if not workflow.patched("signals-report-canvases"):
            return
        try:
            if workflow.patched("signals-report-canvases-parent-gate"):
                enabled = await workflow.execute_activity(
                    "report_canvases_enabled_activity",
                    inputs.team_id,
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                if not enabled:
                    return
            await workflow.start_child_workflow(
                "signal-report-canvas",
                {"team_id": inputs.team_id, "report_id": inputs.report_id},
                id=f"signals-report-canvas:{inputs.team_id}:{inputs.report_id}",
                task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                parent_close_policy=ParentClosePolicy.ABANDON,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                execution_timeout=timedelta(hours=5),
            )
        except temporalio.exceptions.WorkflowAlreadyStartedError:
            pass
        except Exception:
            workflow.logger.exception(f"Failed to replay report canvas commands for {inputs.report_id}")

    async def _run_once(self, inputs: SignalReportSummaryWorkflowInputs, log: FilteringBoundLogger) -> bool:
        """Run a single report generation cycle. Returns True if new signals arrived and another cycle is needed."""
        # Keep the recorded gate command; report-pass admission owns the limits.
        if workflow.patched("self-driving-quota-gates") and await self._quota_gate_pauses(
            inputs, stage="summary_entry"
        ):
            log.info("Report run paused: daily report limit reached", stage="summary_entry")
            return False
        if workflow.patched("signals-project-research-access") and not await workflow.execute_activity(
            check_report_github_readiness_activity,
            CheckReportGitHubReadinessInput(
                team_id=inputs.team_id, report_id=inputs.report_id, recovery=inputs.github_recovery
            ),
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RetryPolicy(maximum_attempts=3),
        ):
            return False
        # Pending signals and the implementation buffer may cause more research passes in
        # this same pipeline. Admission covers all of them through the final implementation.
        self._quota_admitted = True
        claim_before_fetch = workflow.patched("signals-spend-explicit-owner")
        signal_count = 0
        source_products: list[str] = []
        try:
            if claim_before_fetch:
                # Grouping must reserve arrivals for the next pass before we take the ClickHouse snapshot.
                await workflow.execute_activity(
                    mark_report_in_progress_activity,
                    MarkReportInProgressInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        signal_id=inputs.signal_id,
                        preserve_pending_refresh=workflow.patched("signals-required-refresh-snapshot"),
                        trial_policy_version=1 if workflow.patched("self-driving-trial-v2") else 0,
                        operator_rerun=inputs.operator_rerun,
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            fetch_result = await self._fetch_signals(inputs, log)
            if not fetch_result.signals:
                if fetch_result.fetched_signal_count or inputs.github_recovery:
                    if claim_before_fetch:
                        await self._revert_report_to_candidate(inputs)
                    return False
                # patched(): same marker as the retry loop, so pre-patch histories replay straight to failure.
                if workflow.patched("signals-empty-fetch-retry") and await workflow.execute_activity(
                    report_has_assigned_signals_activity,
                    ReportHasAssignedSignalsInput(team_id=inputs.team_id, report_id=inputs.report_id),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                ):
                    # Allow grouping to retry when assigned signals reach ClickHouse.
                    log.warning("Report has assigned signals that are not yet visible in ClickHouse, deferring run")
                    metrics.increment_report_run_deferred("signals_not_visible")
                    if claim_before_fetch:
                        await self._revert_report_to_candidate(inputs)
                    return False
                log.error("No signals found for report, marking as failed")
                await workflow.execute_activity(
                    mark_report_failed_activity,
                    MarkReportFailedInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        error="No signals found",
                        failure_reason="no_signals_found",
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                return False
            signal_count = len(fetch_result.signals)
            source_products = sorted({s.source_product for s in fetch_result.signals})
            if not claim_before_fetch:
                await workflow.execute_activity(
                    mark_report_in_progress_activity,
                    MarkReportInProgressInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        signal_id=inputs.signal_id,
                        signal_count=signal_count,
                        source_products=source_products,
                        trial_policy_version=1 if workflow.patched("self-driving-trial-v2") else 0,
                        operator_rerun=inputs.operator_rerun,
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            # 3. Run safety judge first to avoid passing unsafe report into the agentic research
            safety_result = await workflow.execute_activity(
                report_safety_judge_activity,
                SafetyJudgeInput(
                    team_id=inputs.team_id,
                    report_id=inputs.report_id,
                    signal_id=inputs.signal_id,
                    signals=fetch_result.signals,
                ),
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if not safety_result.safe:
                log.warning(
                    "Report failed safety review",
                    explanation=safety_result.explanation,
                )
                await workflow.execute_activity(
                    mark_report_failed_activity,
                    MarkReportFailedInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        error=f"Failed safety review: {safety_result.explanation}",
                        failure_reason="safety_judge_rejected",
                        signal_count=signal_count,
                        source_products=source_products,
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                # No loop, as report is unsafe
                return False
            # Quota re-check before each sandbox-heavy step: the team can cross its limit while
            # this workflow is between activities (e.g. a parallel report's PR landed). The report
            # is in_progress here, so a pause must revert it to candidate rather than just exit,
            # or no promotion rule would ever pick it up again.
            if workflow.patched("self-driving-quota-gates") and await self._quota_gate_pauses(
                inputs, stage="pre_repo_selection"
            ):
                log.info("Report run paused: daily report limit reached", stage="pre_repo_selection")
                await self._revert_report_to_candidate(inputs)
                return False
            # 4. Select repository for the agentic research
            # Captured before the selection is resolved, so the research activity can tell whether
            # a reviewer rewrote the report's repo selection while this run was in flight.
            repo_selection_as_of = workflow.now()
            github_optional = False
            if workflow.patched("self-driving-github-optional"):
                github_optional = await workflow.execute_activity(
                    github_optional_pilot_activity,
                    inputs.team_id,
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            repo_result: RepoSelectionResult = await workflow.execute_activity(
                select_repository_activity,
                SelectRepositoryInput(
                    team_id=inputs.team_id,
                    report_id=inputs.report_id,
                    signal_id=inputs.signal_id,
                    signals=fetch_result.signals,
                    github_optional=github_optional,
                ),
                # Budget = heavy-cache warmup (cold, ≤1000 repos, rate-limit backoffs) +
                # follower lock wait (≤20m) + agent poll window (≤30m). 45m fits all three.
                start_to_close_timeout=timedelta(minutes=45),
                heartbeat_timeout=timedelta(minutes=5),
                # Retry once: the sandbox agent turn can time out (poll_for_turn) or hit a transient LLM 429.
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
            await self._wait_for_task_settlement(inputs)
            if (
                repo_result.blocked_reason
                and not github_optional
                and workflow.patched("signals-project-research-access")
            ):
                await workflow.execute_activity(
                    check_report_github_readiness_activity,
                    CheckReportGitHubReadinessInput(
                        team_id=inputs.team_id, report_id=inputs.report_id, reason=repo_result.blocked_reason
                    ),
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                return False
            discover_repository = (
                repo_result.repository is None
                and (
                    repo_result.research_context is None
                    or repo_result.research_context.repository_status == "selection_unresolved"
                )
                and workflow.patched("signals-research-led-repository-selection")
            )
            if repo_result.repository and workflow.patched("signals-provisional-research-repository"):
                discover_repository = True
            if repo_result.repository is None and not github_optional and not discover_repository:
                log.warning(
                    "Report has no repository selected",
                    reason=repo_result.reason,
                )
                blocker = f"Could not automatically select a repository: {repo_result.reason}"
                decision = ReportDecision(
                    title="Repository selection required",
                    summary=blocker,
                    choice=ActionabilityChoice.REQUIRES_HUMAN_INPUT,
                    explanation=repo_result.reason,
                    suggested_prompts=None,
                    note=blocker,
                    keep_existing_content=True,
                    pending_reason="repo_selection_required",
                )
            else:
                if workflow.patched("self-driving-quota-gates") and await self._quota_gate_pauses(
                    inputs, stage="pre_research"
                ):
                    log.info("Report run paused: daily report limit reached", stage="pre_research")
                    await self._revert_report_to_candidate(inputs)
                    return False
                # 5. Run the agentic report research flow with the selected repository to use code/MCP data to assess signals
                agentic_result = await self._run_research(
                    log,
                    RunAgenticReportInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        signal_id=inputs.signal_id,
                        signals=fetch_result.signals,
                        repo_selection=repo_result,
                        repo_selection_as_of=repo_selection_as_of,
                        discover_repository=discover_repository,
                        github_optional=github_optional,
                    ),
                )
                await self._wait_for_task_settlement(inputs)
                # The pre-research judge saw only the input signals, so research-written text that
                # fails its own judge must not surface or feed autostart.
                if (
                    workflow.patched("signals-research-prose-safety")
                    and agentic_result.unsafe_prose_explanation is not None
                ):
                    log.warning(
                        "Report research output failed safety review",
                        explanation=agentic_result.unsafe_prose_explanation,
                    )
                    await workflow.execute_activity(
                        mark_report_failed_activity,
                        MarkReportFailedInput(
                            team_id=inputs.team_id,
                            report_id=inputs.report_id,
                            error=f"Research output failed safety review: {agentic_result.unsafe_prose_explanation}",
                            failure_reason="research_safety_judge_rejected",
                            signal_count=signal_count,
                            source_products=source_products,
                        ),
                        start_to_close_timeout=timedelta(minutes=1),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                    return False
                decision = ReportDecision(
                    title=agentic_result.title,
                    summary=agentic_result.summary,
                    choice=agentic_result.choice,
                    explanation=agentic_result.explanation,
                    charts=agentic_result.charts,
                    metrics=agentic_result.metrics,
                    checks=agentic_result.checks,
                    reconcile_checks=agentic_result.reconcile_checks,
                    checks_summary=agentic_result.checks_summary,
                    checks_error=agentic_result.checks_error,
                    checks_snapshot=agentic_result.checks_snapshot,
                    checks_monitoring_enabled=agentic_result.checks_monitoring_enabled,
                    layers=agentic_result.layers or [],
                    research_task_id=agentic_result.research_task_id,
                    charts_enabled=agentic_result.charts_enabled,
                    tags=agentic_result.tags,
                    suggested_prompts=agentic_result.suggested_prompts,
                    pending_reason="agent_requested",
                )
            if decision.choice == ActionabilityChoice.NOT_ACTIONABLE:
                log.info(
                    "Report deemed not actionable",
                    explanation=decision.explanation,
                )
                await workflow.execute_activity(
                    reset_report_to_potential_activity,
                    ResetReportToPotentialInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        reason=f"Not actionable: {decision.explanation}",
                        signal_count=signal_count,
                        source_products=source_products,
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                # No loop, as report is not actionable
                return False
            if decision.choice == ActionabilityChoice.REQUIRES_HUMAN_INPUT:
                log.info(
                    "Report requires human input",
                    explanation=decision.explanation,
                )
                await workflow.execute_activity(
                    mark_report_pending_input_activity,
                    MarkReportPendingInput(
                        team_id=inputs.team_id,
                        report_id=inputs.report_id,
                        title=decision.title,
                        summary=decision.summary,
                        reason=f"Requires human input: {decision.explanation}",
                        signal_count=signal_count,
                        source_products=source_products,
                        charts=decision.charts,
                        metrics=decision.metrics,
                        checks=decision.checks,
                        checks_snapshot=decision.checks_snapshot,
                        checks_monitoring_enabled=decision.checks_monitoring_enabled,
                        reconcile_checks=decision.reconcile_checks,
                        checks_summary=decision.checks_summary,
                        checks_error=decision.checks_error,
                        checks_task_id=decision.research_task_id,
                        suggested_prompts=decision.suggested_prompts,
                        charts_enabled=decision.charts_enabled,
                        tags=decision.tags,
                        pending_reason=decision.pending_reason,
                        note=decision.note,
                        keep_existing_content=decision.keep_existing_content,
                    ),
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
                await self._replay_removed_report_canvas(inputs)
                # No loop, human input is required
                return False
            # 6. Mark ready and check if new signals arrived during the run
            has_new_signals: bool | None = await workflow.execute_activity(
                mark_report_ready_activity,
                MarkReportReadyInput(
                    team_id=inputs.team_id,
                    report_id=inputs.report_id,
                    title=decision.title,
                    summary=decision.summary,
                    processed_signal_count=signal_count,
                    researched_signal_count=fetch_result.fetched_signal_count,
                    processed_pending_signal_id=fetch_result.processed_pending_signal_id,
                    source_products=source_products,
                    charts=decision.charts,
                    metrics=decision.metrics,
                    checks=decision.checks,
                    checks_snapshot=decision.checks_snapshot,
                    checks_monitoring_enabled=decision.checks_monitoring_enabled,
                    reconcile_checks=decision.reconcile_checks,
                    checks_summary=decision.checks_summary,
                    checks_error=decision.checks_error,
                    checks_task_id=decision.research_task_id,
                    layers=decision.layers,
                    suggested_prompts=decision.suggested_prompts,
                    charts_enabled=decision.charts_enabled,
                    tags=decision.tags,
                ),
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if has_new_signals is None:
                return False
            # 7. If new signals arrived during the run - loop back to the start
            if has_new_signals:
                log.info("Report has new signals since run started, looping")
            else:  # Only emit the notification if we're not going to immediately re-run
                await self._replay_removed_report_canvas(inputs)
                # Publish is best-effort: a Kafka/notification failure shouldn't flip a
                # successfully-generated READY report to FAILED.
                try:
                    await workflow.execute_activity(
                        publish_report_completed_activity,
                        PublishReportCompletedInput(
                            team_id=inputs.team_id,
                            report_id=inputs.report_id,
                            signals=fetch_result.signals,
                        ),
                        start_to_close_timeout=timedelta(minutes=1),
                        retry_policy=RetryPolicy(maximum_attempts=3),
                    )
                except Exception:
                    workflow.logger.exception(
                        f"Failed to publish report_completed notification for {inputs.report_id}",
                    )
                # Start implementation once the report has settled, after an optional buffer. A signal
                # landing just after the report went READY would otherwise ship a PR for a summary the
                # re-research is about to rewrite; waiting lets that signal fold into a re-research run.
                # Runs before the notification below on purpose: the notification decides whether to
                # wait for the implementation PR from the task existing on its first check, so it has
                # to find the task already created, and a buffer that ends in a re-research must not
                # announce the summary that re-research is about to replace.
                # The whole block is best-effort — the report is already READY, so a failure here must
                # not flip it to FAILED via the outer handler. patched(): in-flight histories predate it
                # and already auto-started from the research activity, so they skip this.
                if workflow.patched("signals-autostart-on-settle"):
                    try:
                        buffer_seconds = await workflow.execute_activity(
                            implementation_buffer_seconds_activity,
                            ImplementationBufferInput(team_id=inputs.team_id),
                            start_to_close_timeout=timedelta(minutes=1),
                            retry_policy=RetryPolicy(maximum_attempts=3),
                        )
                        if buffer_seconds > 0:
                            await workflow.sleep(timedelta(seconds=buffer_seconds))
                            # A signal arriving during the wait collapsed into this run and re-promoted
                            # the report; loop to re-research it rather than implement a stale summary.
                            became_candidate = await workflow.execute_activity(
                                report_is_candidate_activity,
                                ReportIsCandidateInput(team_id=inputs.team_id, report_id=inputs.report_id),
                                start_to_close_timeout=timedelta(minutes=1),
                                retry_policy=RetryPolicy(maximum_attempts=3),
                            )
                            if became_candidate:
                                log.info("New signal arrived during implementation buffer, looping to re-research")
                                return True
                        await workflow.execute_activity(
                            maybe_autostart_implementation_activity,
                            MaybeAutostartImplementationInput(
                                team_id=inputs.team_id,
                                report_id=inputs.report_id,
                                requested_user_id=inputs.requested_implementation_user_id,
                                requested_task_id=inputs.requested_implementation_task_id,
                                requested_after_run_count=inputs.requested_after_run_count,
                                can_run_repository_selector=discover_repository,
                            ),
                            start_to_close_timeout=timedelta(minutes=45 if discover_repository else 5),
                            retry_policy=RetryPolicy(maximum_attempts=3),
                        )
                    except Exception:
                        workflow.logger.exception(
                            f"Implementation buffer/auto-start failed for {inputs.report_id}",
                        )
                # Slack notification is detached (ABANDON) so it can wait out the implementation PR.
                # patched(): summary workflows already in flight at deploy replay the prior inline path.
                try:
                    if workflow.patched("signals-deferred-inbox-notification"):
                        await workflow.start_child_workflow(
                            SignalReportInboxNotificationWorkflow.run,
                            InboxNotificationInput(team_id=inputs.team_id, report_id=inputs.report_id),
                            id=SignalReportInboxNotificationWorkflow.workflow_id_for(inputs.team_id, inputs.report_id),
                            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                            parent_close_policy=ParentClosePolicy.ABANDON,
                            id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                            # The PR wait, plus both attempts of the send activity and the GitHub write-back.
                            execution_timeout=timedelta(
                                seconds=settings.SIGNALS_INBOX_PR_NOTIFICATION_TIMEOUT_SECONDS + 1800
                            ),
                        )
                    else:
                        await workflow.execute_activity(
                            dispatch_inbox_slack_notifications_activity,
                            DispatchInboxSlackNotificationsInput(
                                team_id=inputs.team_id,
                                report_id=inputs.report_id,
                                source_products=source_products,
                            ),
                            start_to_close_timeout=timedelta(minutes=2),
                            retry_policy=RetryPolicy(maximum_attempts=2),
                        )
                except temporalio.exceptions.WorkflowAlreadyStartedError:
                    pass
                except Exception:
                    workflow.logger.exception(
                        f"Failed to dispatch inbox notification for {inputs.report_id}",
                    )
            return has_new_signals
        except Exception as e:
            if _activity_error_type(e) == "ResearchSuspendedForGitHub":
                return False
            startup_failure = research_startup_failure(e)
            await workflow.execute_activity(
                mark_report_failed_activity,
                MarkReportFailedInput(
                    team_id=inputs.team_id,
                    report_id=inputs.report_id,
                    error=str(e),
                    failure_reason=(
                        "research_sandbox_unavailable"
                        if _is_research_sandbox_unavailable(e)
                        else "agentic_activity_error"
                    ),
                    error_type=_activity_error_type(e),
                    startup_failure=startup_failure,
                    signal_count=signal_count,
                    source_products=source_products,
                ),
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            if startup_failure:
                try:
                    await workflow.execute_activity(
                        notify_research_startup_failure_activity,
                        NotifyResearchStartupFailureInput(
                            team_id=inputs.team_id, report_id=inputs.report_id, failure=startup_failure
                        ),
                        start_to_close_timeout=timedelta(minutes=1),
                        schedule_to_close_timeout=timedelta(minutes=10),
                        retry_policy=RetryPolicy(
                            initial_interval=timedelta(seconds=5), maximum_interval=timedelta(minutes=1)
                        ),
                    )
                except ActivityError:
                    workflow.logger.exception("Failed to deliver research startup notification")
            raise


@frozen
class CheckReportQuotaGateInput:
    team_id: int
    report_id: str
    stage: str
    admitted: bool = False
    signal_id: str | None = None
    operator_rerun: bool = False


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def check_report_quota_gate_activity(input: CheckReportQuotaGateInput) -> bool:
    """Recorded histories still call this activity; report-pass admission owns the limits."""
    return False


@frozen
class ReportHasAssignedSignalsInput:
    team_id: int
    report_id: str


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def report_has_assigned_signals_activity(input: ReportHasAssignedSignalsInput) -> bool:
    """Whether grouping has assigned any signal to the report. Postgres `signal_count` is written at
    assignment time, before the signal reaches ClickHouse, so it tells an ingestion-lag empty fetch
    apart from a report that genuinely has nothing to research.
    """
    return await SignalReport.objects.filter(id=input.report_id, team_id=input.team_id, signal_count__gt=0).aexists()


def revert_report_to_candidate(team_id: int, report_id: str, *, started_before: datetime | None = None) -> bool:
    """Move an IN_PROGRESS report back to CANDIDATE under a row lock. Returns whether the report moved.

    With `started_before`, the report moves only if its current run started before that time. A caller
    that decided from an earlier read therefore leaves alone a run that started after that read.
    """
    with transaction.atomic():
        report = SignalReport.objects.select_for_update().get(id=report_id, team_id=team_id)
        if report.status != SignalReport.Status.IN_PROGRESS:
            return False
        if started_before is not None and (report.last_run_at is None or report.last_run_at >= started_before):
            return False
        report.save(update_fields=report.transition_to(SignalReport.Status.CANDIDATE))
    return True


@dataclass
class RevertReportToCandidateInput:
    team_id: int
    report_id: str


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def revert_report_to_candidate_activity(input: RevertReportToCandidateInput) -> None:
    """Return a report paused mid-run by the quota gate from in_progress to candidate, so the next
    matching signal re-promotes it (no promotion rule ever picks up an in_progress report).
    """
    await database_sync_to_async(revert_report_to_candidate, thread_sensitive=False)(input.team_id, input.report_id)
    logger.info(
        "Reverted quota-paused report to candidate",
        report_id=input.report_id,
        team_id=input.team_id,
    )


@frozen
class MarkReportInProgressInput:
    team_id: int
    report_id: str
    signal_count: int | None = None
    source_products: list[str] = field(default_factory=list)
    signal_id: str | None = None
    preserve_pending_refresh: bool = False
    trial_policy_version: int = 0
    operator_rerun: bool = False


@frozen
class _ReportStartTransition:
    run_count: int
    signal_count: int
    was_duplicate: bool


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def mark_report_in_progress_activity(input: MarkReportInProgressInput) -> None:
    """Mark a report as in_progress and advance signals_at_run by 3.

    Advancing signals_at_run ensures that if the report is reset to potential after this run,
    it won't immediately re-promote — it must accumulate 3 new signals beyond the current count
    before the promotion gate passes again.
    """
    team = None
    operation_key = ""
    admission = None
    if input.trial_policy_version or input.operator_rerun:
        from products.signals.backend.trial.reports import (
            prepare_report_pass,  # noqa: PLC0415 -- avoids eager workflow imports
            report_pass_admission,
        )

        team = await Team.objects.select_related("organization").aget(id=input.team_id)
        info = temporalio.activity.info()
        # Internal refreshes share admission; an explicitly restarted workflow gets a new run ID.
        operation_key = f"report-pass:{info.workflow_run_id}"
        admission = await database_sync_to_async_pool(report_pass_admission)(
            team=team,
            report_id=input.report_id,
            operation_key=operation_key,
            signal_id=input.signal_id,
            operator_rerun=input.operator_rerun,
        )
    try:

        @transaction.atomic
        def do_update() -> _ReportStartTransition:
            report = SignalReport.objects.select_for_update().get(id=input.report_id, team_id=input.team_id)
            if report.status == SignalReport.Status.IN_PROGRESS:
                return _ReportStartTransition(
                    run_count=report.run_count, signal_count=report.signal_count, was_duplicate=True
                )
            signal_id = input.signal_id or (str(report.triggering_signal_id) if report.triggering_signal_id else None)
            if signal_id:
                lock_signal_spend(team_id=input.team_id, signal_id=signal_id)
            if team is not None:
                prepare_report_pass(
                    team=team,
                    report_id=input.report_id,
                    operation_key=operation_key,
                    admission=admission,
                    signal_id=input.signal_id,
                    operator_rerun=input.operator_rerun,
                )
            if signal_id and not input.operator_rerun:
                begin_report_spend(team_id=input.team_id, report_id=input.report_id, signal_id=signal_id)
            updated_fields = report.transition_to(
                SignalReport.Status.IN_PROGRESS, signals_at_run_increment=SIGNALS_AT_RUN_INCREMENT
            )
            if not input.preserve_pending_refresh:
                report.pending_triggering_signal_id = None
            report.researching_signal_count = (
                input.signal_count if input.signal_count is not None else report.signal_count
            )
            report.save(update_fields=[*updated_fields, "pending_triggering_signal_id", "researching_signal_count"])
            return _ReportStartTransition(
                run_count=report.run_count, signal_count=report.researching_signal_count, was_duplicate=False
            )

        transition = await database_sync_to_async(do_update, thread_sensitive=False)()
    except Exception as e:
        logger.exception(
            f"Failed to mark report {input.report_id} as in_progress: {e}",
            report_id=input.report_id,
        )
        raise

    if transition.was_duplicate:
        logger.info(
            f"Report {input.report_id} already in in_progress status, skipping duplicate transition",
            report_id=input.report_id,
        )
        return

    team = await Team.objects.select_related("organization").aget(pk=input.team_id)
    await _capture_report_event(
        event="signal_report_started",
        team=team,
        organization=team.organization,
        report_id=input.report_id,
        signal_count=transition.signal_count,
        run_count=transition.run_count,
        source_products=input.source_products,
    )
    logger.debug(
        f"Marked report {input.report_id} as in_progress",
        report_id=input.report_id,
        signal_count=transition.signal_count,
    )


@frozen
class _ReportTransition:
    """What a status-transition activity learned inside its transaction, for its telemetry to read.

    `has_new_signals` only means anything on the ready transition, so it defaults to False for the
    others. On a duplicate transition the activity returns before reading the counts.
    """

    run_count: int
    chart_count: int
    was_duplicate: bool
    has_new_signals: bool = False


@frozen
class MarkReportReadyInput:
    team_id: int
    report_id: str
    title: str
    summary: str
    processed_signal_count: int
    researched_signal_count: int | None = None
    processed_pending_signal_id: str | None = None
    source_products: list[str] = field(default_factory=list)
    # Chart payload to write alongside title/summary, in the same transaction: the JSON set to store,
    # `[]` to clear, or `None` to leave the column untouched. Defaults to `None` so an older workflow
    # history that predates this field replays cleanly.
    charts: list[dict[str, Any]] | None = None
    # Typed impact metrics written atomically with the prose and chart set.
    metrics: list[dict[str, Any]] | None = None
    plans_task_id: str | None = None
    revise_measurement_plan_metric_ids: list[str] | None = None
    retire_measurement_plan_metric_ids: list[str] | None = None
    previous_measurement_plan_ids: dict[str, str] | None = None
    # Check specs the research run's verification turn authored, written as rows in the same
    # transaction as the metrics they reference. Old workflow histories can carry an empty list
    # that meant "write none", so only a new result marked for reconciliation can clear rows.
    checks: list[dict[str, Any]] | None = None
    checks_snapshot: dict[str, str] | None = None
    checks_monitoring_enabled: bool = False

    reconcile_checks: bool = False
    checks_summary: str | None = None
    checks_error: str | None = None
    # Task the check rows are attributed to: the research sandbox that authored the specs.
    checks_task_id: str | None = None
    # The research plan of dependent pull requests, as `ReportLayer` dicts. Each becomes a child
    # report in the same transaction. Empty or `None` creates none, which is also what an older
    # workflow history replays as.
    layers: list[dict[str, Any]] | None = None
    # Suggested prompts to write alongside title/summary, same three states and same replay-safe
    # default. The research pipeline passes a judged list, which may be `[]`.
    suggested_prompts: list[str] | None = None
    # The chart rollout state the research run saw, for the completion event. Not persisted.
    charts_enabled: bool | None = None
    # The report's whole tag set, written alongside title/summary. `None` keeps the stored set, which
    # is also what an older workflow history replays as.
    tags: list[str] | None = None


def _observation_metrics(report: SignalReport, metrics: list[dict]) -> list[dict]:
    observations = []
    for metric in metrics:
        query = metric.get("query")
        if not isinstance(query, Mapping) or not query_filter_shape_allows_read(query):
            logger.warning(
                "ignoring report metric with unreadable query shape",
                report_id=str(report.id),
                metric_id=metric.get("metric_id"),
            )
            continue
        observations.append({key: value for key, value in metric.items() if key not in REPORT_METRIC_GOAL_FIELDS})
    return observations


def _write_check_authoring_status(
    report: SignalReport, input: "MarkReportReadyInput | MarkReportPendingInput", error: str | None
) -> None:
    attribution = (
        ArtefactAttribution.from_task(input.checks_task_id) if input.checks_task_id else ArtefactAttribution.system()
    )
    SignalReportArtefact.append_status(
        team_id=report.team_id,
        report_id=str(report.id),
        content=CheckAuthoringStatus(status="failed" if error else "succeeded", reason=error or "checks_saved"),
        attribution=attribution,
    )
    if error:
        SignalReportArtefact.add_log(
            team_id=report.team_id,
            report_id=str(report.id),
            content=NoteArtefact(
                note="Could not configure follow-up checks. Existing checks and completed research were preserved. "
                "Research the report again to configure verification, or verify and resolve it manually. "
                "Automatic resolution without checks is blocked while Monitoring is enabled."
            ),
            attribution=attribution,
        )


def _write_research_checks(report: SignalReport, input: "MarkReportReadyInput | MarkReportPendingInput") -> None:
    if input.checks_error is not None:
        _write_check_authoring_status(report, input, input.checks_error)
        return
    if input.checks is None or (not input.reconcile_checks and not input.checks):
        return
    # Function-local: the authoring module reaches the alerts facade through the check executor,
    # which has no business on this module's import path.
    from products.signals.backend.report_check_authoring import create_checks_from_specs  # noqa: PLC0415
    from products.signals.backend.report_checks import CheckSpec  # noqa: PLC0415

    specs: list[CheckSpec] = []
    for raw in input.checks:
        try:
            specs.append(CheckSpec.model_validate(raw))
        except Exception:
            logger.warning("signals report check spec did not validate", report_id=str(report.id))
            _write_check_authoring_status(report, input, "invalid_check_spec")
            return
    result = create_checks_from_specs(
        report=report,
        reconcile=input.reconcile_checks,
        specs=specs,
        checks_snapshot=input.checks_snapshot,
        monitoring_definitions_visible=input.checks_monitoring_enabled,
        attribution=(
            ArtefactAttribution.from_task(input.checks_task_id)
            if input.checks_task_id
            else ArtefactAttribution.system()
        ),
    )
    _write_check_authoring_status(report, input, None if result.applied else "check_reconciliation_failed")
    if input.reconcile_checks and result.applied and input.checks_summary is not None:
        report.summary = input.checks_summary
        report.save(update_fields=["summary"])


def _write_stack_layers(report: SignalReport, input: MarkReportReadyInput) -> None:
    """Create one child report per layer of the research plan, inside the ready transaction.

    Unlike the checks, a layer the pipeline cannot store fails the transition: a plan with a missing
    layer would start the layers above it on a base that does not exist.
    """
    if not input.layers:
        return
    create_layer_reports(
        parent=report,
        layers=[ReportLayer.model_validate(raw) for raw in input.layers],
        attribution=(
            ArtefactAttribution.from_task(input.checks_task_id)
            if input.checks_task_id
            else ArtefactAttribution.system()
        ),
    )


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def mark_report_ready_activity(input: MarkReportReadyInput) -> bool | None:
    """Mark a report as ready. Returns True if new signals arrived during the run."""
    try:

        @transaction.atomic
        def do_update() -> _ReportTransition | None:
            report = SignalReport.objects.select_for_update().get(id=input.report_id, team_id=input.team_id)
            if report.status == SignalReport.Status.READY:
                return _ReportTransition(run_count=report.run_count, chart_count=0, was_duplicate=True)
            if report.status == SignalReport.Status.CANDIDATE:
                # Previous attempt took the re-promotion branch; preserve has_new_signals=True.
                return _ReportTransition(
                    run_count=report.run_count, chart_count=0, was_duplicate=True, has_new_signals=True
                )
            if report.status != SignalReport.Status.IN_PROGRESS:
                logger.info(
                    "Report is no longer in progress, skipping ready transition",
                    report_id=input.report_id,
                    status=report.status,
                )
                return None
            updated_fields = report.transition_to(SignalReport.Status.READY, title=input.title, summary=input.summary)
            # The pass is only now known to have covered anything, so this is where the count the
            # bucket schedule reads is written. A run that failed or paused earlier leaves the
            # previous value standing and so leaves the report's next bucket where it was.
            report.signals_researched = (
                input.processed_signal_count if input.researched_signal_count is None else input.researched_signal_count
            )
            updated_fields = [*updated_fields, "signals_researched"]
            if input.charts is not None:
                report.charts = input.charts
                updated_fields = [*updated_fields, "charts"]
            if input.metrics is not None:
                report.metrics = _observation_metrics(report, input.metrics)
                updated_fields = [*updated_fields, "metrics"]
            if input.suggested_prompts is not None:
                report.suggested_prompts = input.suggested_prompts
                updated_fields = [*updated_fields, "suggested_prompts"]
            if input.tags is not None:
                report.tags = coerce_report_tags(input.tags)
                updated_fields = [*updated_fields, "tags"]
            report.save(update_fields=updated_fields)
            # Loop to re-research only if the signals that arrived during the run carried the report
            # to its next bucket. Same predicate as the grouping promotion gate, so a signal landing
            # mid-run is researched on the schedule it would have had if it had landed after. The
            # bucket is strictly above what this run processed, so reaching it also means new
            # signals arrived. A pending source refresh needs research even between buckets.
            bucket = next_research_bucket(report.researched_signal_count)
            has_pending_refresh = (
                report.pending_triggering_signal_id is not None
                and str(report.pending_triggering_signal_id) != input.processed_pending_signal_id
            )
            has_new_signals = has_pending_refresh or (bucket is not None and report.signal_count >= bucket)
            if has_new_signals:
                # If more signals arrived while the report was being processed, we want to
                # re-promote it back to candidate and loop to also process new signals
                candidate_fields = report.transition_to(SignalReport.Status.CANDIDATE)
                if report.pending_triggering_signal_id is not None:
                    report.triggering_signal_id = report.pending_triggering_signal_id
                report.save(update_fields=[*candidate_fields, "triggering_signal_id"])
            else:
                # Only a pass that settles writes its checks. A pass about to be re-researched is
                # an intermediate one, and its checks would describe prose the next pass replaces.
                # After the metrics write and inside the same transaction, because a
                # `metric_threshold` check resolves the query off the metric set this transition
                # just stored: written earlier it would name a metric the report does not have yet,
                # and written later it could survive a rollback that took the metric with it.
                _write_research_checks(report, input)
                _write_stack_layers(report, input)
            return _ReportTransition(
                run_count=report.run_count,
                chart_count=len(report.charts or []),
                was_duplicate=False,
                has_new_signals=has_new_signals,
            )

        transition = await database_sync_to_async(do_update, thread_sensitive=False)()
    except Exception as e:
        logger.exception(
            f"Failed to mark report {input.report_id} as ready: {e}",
            report_id=input.report_id,
        )
        raise

    if transition is None:
        return None

    if transition.was_duplicate:
        logger.info(
            f"Report {input.report_id} already past ready transition, skipping duplicate",
            report_id=input.report_id,
            has_new_signals=transition.has_new_signals,
        )
        return transition.has_new_signals

    team = await Team.objects.select_related("organization").aget(pk=input.team_id)
    await _capture_report_event(
        event="signal_report_completed",
        team=team,
        organization=team.organization,
        report_id=input.report_id,
        signal_count=input.processed_signal_count,
        run_count=transition.run_count,
        source_products=input.source_products,
        result="ready",
        chart_count=transition.chart_count,
        charts_enabled=input.charts_enabled,
    )
    logger.debug(
        f"Marked report {input.report_id} as ready",
        report_id=input.report_id,
        title=input.title,
        has_new_signals=transition.has_new_signals,
    )
    return transition.has_new_signals


@frozen
class ImplementationBufferInput:
    team_id: int


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def implementation_buffer_seconds_activity(input: ImplementationBufferInput) -> int:
    """Effective wait, in seconds, before a settled report starts its implementation task.

    0 (no wait) when the buffer is disabled globally, or when the team is new to self-driving — a
    team whose signals config was created within NEW_SELF_DRIVING_GRACE implements without the extra
    delay while it's still evaluating the product. Otherwise IMPLEMENTATION_DEBOUNCE_SECONDS.
    """
    if IMPLEMENTATION_DEBOUNCE_SECONDS <= 0:
        return 0
    created_at = (
        await SignalTeamConfig.objects.filter(team_id=input.team_id).values_list("created_at", flat=True).afirst()
    )
    if created_at is not None and (timezone.now() - created_at) < NEW_SELF_DRIVING_GRACE:
        return 0
    return IMPLEMENTATION_DEBOUNCE_SECONDS


@frozen
class ReportIsCandidateInput:
    team_id: int
    report_id: str


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def report_is_candidate_activity(input: ReportIsCandidateInput) -> bool:
    """Whether the report is back in CANDIDATE.

    A signal landing during the implementation buffer collapses into this workflow's id and
    re-promotes the report, so a CANDIDATE status is the signal to re-research instead of
    implementing the now-stale summary.
    """
    status = (
        await SignalReport.objects.filter(id=input.report_id, team_id=input.team_id)
        .values_list("status", flat=True)
        .afirst()
    )
    return status == SignalReport.Status.CANDIDATE


@frozen
class MaybeAutostartImplementationInput:
    team_id: int
    report_id: str
    requested_user_id: int | None = None
    requested_task_id: str | None = None
    requested_after_run_count: int | None = None
    can_run_repository_selector: bool = False


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def maybe_autostart_implementation_activity(input: MaybeAutostartImplementationInput) -> None:
    """Evaluate self-driving auto-start from the report's current artefacts, once it has settled.

    Runs at the workflow's settle point (report READY, no pending signals) rather than per research
    run, so the implementation task is scoped to the report's final summary — not whichever research
    pass finished first. Normal auto-start skips an existing implementation task. An explicit
    requested rerun can start another run on that task after the new research pass.
    """
    if input.requested_user_id is not None:
        if input.requested_after_run_count is None:
            raise ValueError("A requested implementation needs the report's prior run count")
        await database_sync_to_async(start_requested_implementation, thread_sensitive=False)(
            RequestedImplementation(
                team_id=input.team_id,
                report_id=input.report_id,
                user_id=input.requested_user_id,
                task_id=input.requested_task_id,
                after_run_count=input.requested_after_run_count,
            ),
            ch_user=ClickHouseUser.SIGNALS,
        )
    else:
        try:
            await maybe_autostart_from_report_artefacts(
                team_id=input.team_id,
                report_id=input.report_id,
                can_run_repository_selector=input.can_run_repository_selector,
                ch_user=ClickHouseUser.SIGNALS,
            )
            # A plan never starts its own run, so its first layers start here, at the same settle point.
            await database_sync_to_async(start_unblocked_layers_of_plan, thread_sensitive=False)(
                team_id=input.team_id, parent_report_id=input.report_id, ch_user=ClickHouseUser.SIGNALS
            )
            # Reports held because no report held a GitHub issue they depend on can link to this one now.
            waiting_ids = await database_sync_to_async(reports_waiting_on_issues_of, thread_sensitive=False)(
                team_id=input.team_id, report_id=input.report_id, ch_user=ClickHouseUser.SIGNALS
            )
            await database_sync_to_async(start_unblocked_layers, thread_sensitive=False)(
                team_id=input.team_id, report_ids=waiting_ids, ch_user=ClickHouseUser.SIGNALS
            )
        except RepositoryAccessTemporarilyUnavailable as error:
            raise ApplicationError(
                str(error),
                next_retry_delay=timedelta(seconds=error.wait) if error.wait else None,
            ) from error


@dataclass(frozen=True)
class MarkReportFailedInput:
    team_id: int
    report_id: str
    error: str
    failure_reason: str | None = None
    error_type: str | None = None
    signal_count: int = 0
    source_products: list[str] = field(default_factory=list)
    startup_failure: ResearchStartupFailure | None = None


@frozen
class NotifyResearchStartupFailureInput:
    team_id: int
    report_id: str
    failure: ResearchStartupFailure


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def notify_research_startup_failure_activity(input: NotifyResearchStartupFailureInput) -> None:
    await database_sync_to_async(notify_research_startup_failure, thread_sensitive=False)(
        input.team_id, input.report_id, input.failure
    )


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def mark_report_failed_activity(input: MarkReportFailedInput) -> None:
    """Mark a report as failed and store the error message."""
    try:

        @transaction.atomic
        def do_update() -> tuple[int, bool] | None:
            report = SignalReport.objects.select_for_update().get(id=input.report_id, team_id=input.team_id)
            if report.status == SignalReport.Status.FAILED:
                return report.run_count, True
            if report.status not in (SignalReport.Status.IN_PROGRESS, SignalReport.Status.CANDIDATE):
                logger.info(
                    "Report is no longer in progress, skipping failed transition",
                    report_id=input.report_id,
                    status=report.status,
                )
                return None
            updated_fields = report.transition_to(
                SignalReport.Status.FAILED,
                error=startup_failure_message(input.startup_failure.failure) if input.startup_failure else input.error,
            )
            report.startup_failure = report_startup_failure(input.startup_failure) if input.startup_failure else None
            updated_fields.append("startup_failure")
            report.save(update_fields=updated_fields)
            if input.startup_failure:
                append_task_run_artefact(
                    team_id=input.team_id,
                    report_id=input.report_id,
                    product=SIGNALS_PRODUCT,
                    type=TASK_RUN_TYPE_RESEARCH,
                    task_id=str(input.startup_failure.task_id),
                    run_id=str(input.startup_failure.run_id),
                )
            return report.run_count, False

        transition = await database_sync_to_async(do_update, thread_sensitive=False)()
    except Exception as e:
        logger.exception(
            f"Failed to mark report {input.report_id} as failed: {e}",
            report_id=input.report_id,
        )
        raise

    if transition is None:
        return

    run_count, was_already_failed = transition
    if was_already_failed:
        logger.info(
            f"Report {input.report_id} already in failed status, skipping duplicate transition",
            report_id=input.report_id,
        )
        return

    team = await Team.objects.select_related("organization").aget(pk=input.team_id)
    await _capture_report_event(
        event="signal_report_completed",
        team=team,
        organization=team.organization,
        report_id=input.report_id,
        signal_count=input.signal_count,
        run_count=run_count,
        source_products=input.source_products,
        result="failed",
        failure_reason=input.failure_reason,
        error_type=input.error_type,
    )
    logger.debug(
        f"Marked report {input.report_id} as failed",
        report_id=input.report_id,
        error=input.error,
    )


@frozen
class MarkReportPendingInput:
    team_id: int
    report_id: str
    # `None` keeps the report's current title/summary.
    title: str | None
    summary: str | None
    reason: str
    signal_count: int = 0
    source_products: list[str] = field(default_factory=list)
    # See MarkReportReadyInput.charts — written in the same transaction as the draft title/summary.
    charts: list[dict[str, Any]] | None = None
    # See MarkReportReadyInput.metrics — same transaction and replay-safe default.
    metrics: list[dict[str, Any]] | None = None
    plans_task_id: str | None = None
    revise_measurement_plan_metric_ids: list[str] | None = None
    retire_measurement_plan_metric_ids: list[str] | None = None
    previous_measurement_plan_ids: dict[str, str] | None = None
    # See MarkReportReadyInput.checks: same transaction, same replay-safe defaults.
    checks: list[dict[str, Any]] | None = None
    checks_snapshot: dict[str, str] | None = None
    checks_monitoring_enabled: bool = False
    reconcile_checks: bool = False
    checks_summary: str | None = None
    checks_error: str | None = None
    checks_task_id: str | None = None
    # See MarkReportReadyInput.suggested_prompts — same transaction, same three states.
    suggested_prompts: list[str] | None = None
    # See MarkReportReadyInput.charts_enabled — reported, never stored.
    charts_enabled: bool | None = None
    # See MarkReportReadyInput.tags — same transaction, same replay-safe default.
    tags: list[str] | None = None
    # Coarse cause of the transition ("repo_selection_required" / "agent_requested"), see
    # ReportDecision.pending_reason.
    pending_reason: str | None = None
    # See ReportDecision.note. Appended to the work log in the same transaction.
    note: str | None = None
    # See ReportDecision.keep_existing_content.
    keep_existing_content: bool = False


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def mark_report_pending_input_activity(input: MarkReportPendingInput) -> None:
    """Mark a report as pending human input, storing the draft title/summary for human review."""
    try:

        @transaction.atomic
        def do_update() -> _ReportTransition | None:
            report = SignalReport.objects.select_for_update().get(id=input.report_id, team_id=input.team_id)
            if report.status == SignalReport.Status.PENDING_INPUT:
                return _ReportTransition(run_count=report.run_count, chart_count=0, was_duplicate=True)
            if report.status != SignalReport.Status.IN_PROGRESS:
                logger.info(
                    "Report is no longer in progress, skipping pending_input transition",
                    report_id=input.report_id,
                    status=report.status,
                )
                return None
            title = report.title if input.keep_existing_content and report.title else input.title
            summary = report.summary if input.keep_existing_content and report.summary else input.summary
            updated_fields = report.transition_to(
                SignalReport.Status.PENDING_INPUT, title=title, summary=summary, error=input.reason
            )
            if input.charts is not None:
                report.charts = input.charts
                updated_fields = [*updated_fields, "charts"]
            if input.metrics is not None:
                report.metrics = _observation_metrics(report, input.metrics)
                updated_fields = [*updated_fields, "metrics"]
            if input.suggested_prompts is not None:
                report.suggested_prompts = input.suggested_prompts
                updated_fields = [*updated_fields, "suggested_prompts"]
            if input.tags is not None:
                report.tags = coerce_report_tags(input.tags)
                updated_fields = [*updated_fields, "tags"]
            # Read by capture_status_change_analytics's post_save receiver (same instance, same
            # transaction) — not a model field, so it never persists past this save.
            report._pending_reason = input.pending_reason  # type: ignore[attr-defined]
            report.save(update_fields=updated_fields)
            _write_research_checks(report, input)
            if input.note is not None:
                SignalReportArtefact.add_log(
                    team_id=input.team_id,
                    report_id=input.report_id,
                    content=NoteArtefact(note=input.note),
                    attribution=ArtefactAttribution.system(),
                )
            return _ReportTransition(
                run_count=report.run_count, chart_count=len(report.charts or []), was_duplicate=False
            )

        transition = await database_sync_to_async(do_update, thread_sensitive=False)()
    except Exception as e:
        logger.exception(
            f"Failed to mark report {input.report_id} as pending_input: {e}",
            report_id=input.report_id,
        )
        raise

    if transition is None:
        return

    if transition.was_duplicate:
        logger.info(
            f"Report {input.report_id} already in pending_input status, skipping duplicate transition",
            report_id=input.report_id,
        )
        return

    team = await Team.objects.select_related("organization").aget(pk=input.team_id)
    await _capture_report_event(
        event="signal_report_completed",
        team=team,
        organization=team.organization,
        report_id=input.report_id,
        signal_count=input.signal_count,
        run_count=transition.run_count,
        source_products=input.source_products,
        result="pending_input",
        pending_reason=input.pending_reason,
        chart_count=transition.chart_count,
        charts_enabled=input.charts_enabled,
    )
    logger.debug(
        f"Marked report {input.report_id} as pending_input",
        report_id=input.report_id,
        reason=input.reason,
    )


@dataclass
class ResetReportToPotentialInput:
    team_id: int
    report_id: str
    reason: str
    signal_count: int = 0
    source_products: list[str] = field(default_factory=list)


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def reset_report_to_potential_activity(input: ResetReportToPotentialInput) -> None:
    """Reset a report's weight to 0 and status to potential (e.g. when deemed not actionable)."""
    try:

        @transaction.atomic
        def do_update() -> tuple[int, bool] | None:
            report = SignalReport.objects.select_for_update().get(id=input.report_id, team_id=input.team_id)
            if report.status == SignalReport.Status.POTENTIAL:
                return report.run_count, True
            if report.status != SignalReport.Status.IN_PROGRESS:
                logger.info(
                    "Report is no longer in progress, skipping potential transition",
                    report_id=input.report_id,
                    status=report.status,
                )
                return None
            updated_fields = report.transition_to(SignalReport.Status.POTENTIAL, reset_weight=True, error=input.reason)
            report.save(update_fields=updated_fields)
            return report.run_count, False

        transition = await database_sync_to_async(do_update, thread_sensitive=False)()
    except Exception as e:
        logger.exception(
            f"Failed to reset report {input.report_id} to potential: {e}",
            report_id=input.report_id,
        )
        raise

    if transition is None:
        return

    run_count, was_already_potential = transition
    if was_already_potential:
        logger.info(
            f"Report {input.report_id} already in potential status, skipping duplicate transition",
            report_id=input.report_id,
        )
        return

    team = await Team.objects.select_related("organization").aget(pk=input.team_id)
    await _capture_report_event(
        event="signal_report_completed",
        team=team,
        organization=team.organization,
        report_id=input.report_id,
        signal_count=input.signal_count,
        run_count=run_count,
        source_products=input.source_products,
        result="not_actionable",
    )
    logger.debug(
        f"Reset report {input.report_id} to potential",
        report_id=input.report_id,
        reason=input.reason,
    )


@dataclass
class DispatchInboxSlackNotificationsInput:
    team_id: int
    report_id: str
    source_products: list[str] = field(default_factory=list)


# Deprecated: replaced by SignalReportInboxNotificationWorkflow (see the "signals-deferred-inbox-notification"
# patch above). Retained one release so summary workflows in flight at deploy can replay the old path.
@temporalio.activity.defn
@scoped_temporal()
async def dispatch_inbox_slack_notifications_activity(input: DispatchInboxSlackNotificationsInput) -> int:
    from products.signals.backend.slack_inbox_notifications import dispatch_inbox_item_notifications

    # No charts: rendering them can outlast this activity's timeout, and a retry would post twice.
    return await database_sync_to_async(dispatch_inbox_item_notifications, thread_sensitive=False)(
        report_id=input.report_id,
        team_id=input.team_id,
        include_charts=False,
    )


@dataclass
class PublishReportCompletedInput:
    team_id: int
    report_id: str
    signals: list[SignalData]


@temporalio.activity.defn
@scoped_temporal()
async def publish_report_completed_activity(input: PublishReportCompletedInput) -> None:
    """Publish a message to Kafka when a report is generated or re-generated."""
    try:
        message = {
            "team_id": input.team_id,
            "report_id": input.report_id,
            "signals": [
                {
                    "document_id": signal.signal_id,
                    "timestamp": signal.timestamp.isoformat(),
                    "source_product": signal.source_product,
                    "source_type": signal.source_type,
                    "source_id": signal.source_id,
                    "extra": signal.extra,
                }
                for signal in input.signals
            ],
        }
        producer = get_producer(topic=KAFKA_SIGNALS_REPORT_COMPLETED)
        producer.produce(
            topic=KAFKA_SIGNALS_REPORT_COMPLETED,
            data=message,
            key=input.report_id,
        )
        await asyncio.to_thread(producer.flush)
        logger.debug(
            f"Published report_completed for report {input.report_id}",
            report_id=input.report_id,
            team_id=input.team_id,
            signal_count=len(input.signals),
        )
    except Exception as e:
        logger.exception(
            f"Failed to publish report_completed for report {input.report_id}: {e}",
            report_id=input.report_id,
            team_id=input.team_id,
        )
        raise


@temporalio.activity.defn
@scoped_temporal()
async def publish_report_spend_activity(input: SignalReportSummaryWorkflowInputs) -> None:
    # Older histories did not snapshot their owner. New passes always supply it explicitly.
    signal_id = input.signal_id or await database_sync_to_async(report_triggering_signal)(
        team_id=input.team_id, report_id=input.report_id
    )
    if signal_id:
        await database_sync_to_async(finish_report_spend)(
            team_id=input.team_id, report_id=input.report_id, signal_id=signal_id
        )
        await submit_signal_metadata_updates(team_id=input.team_id, signal_ids=[signal_id])


@temporalio.activity.defn
@scoped_temporal()
@close_db_connections
async def report_spend_owner_activity(input: SignalReportSummaryWorkflowInputs) -> str | None:
    return input.signal_id or await database_sync_to_async(report_triggering_signal)(
        team_id=input.team_id, report_id=input.report_id
    )
