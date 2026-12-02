import re
import asyncio
from collections import Counter
from datetime import timedelta

from temporalio import common, workflow
from temporalio.exceptions import ActivityError, ApplicationError

from posthog.temporal.common.base import PostHogWorkflow

with workflow.unsafe.imports_passed_through():
    from ...logic.metric_suggestions import SUGGESTION_LIFETIME, TEAM_RUN_TIMEOUT, DraftsUnavailable, SuggestionRun
    from ...logic.proposed_metrics_capture import ProposedMetricsRunTotals, RunStart
    from ...logic.proposed_metrics_gate import ComputeListUnavailable
    from ...logic.usage_uncovered import HumanShapesTruncated
    from .activities import (
        delete_expired_proposed_metrics,
        list_proposed_metrics_teams,
        report_proposed_metrics_run,
        suggest_for_team,
    )
    from .types import DeleteExpiredInput, ProposedMetricsInput, SuggestTeamInput

PROPOSED_METRICS_WORKFLOW_NAME = "data-catalog-proposed-metrics"
PROPOSED_METRICS_EXPIRY_WORKFLOW_NAME = "data-catalog-proposed-metrics-expiry"
# Alert rules select these counters by name, so a rename makes the alerts silent.
RUN_FINISHED_METRIC = "data_catalog_proposed_metrics_run_finished"
TEAMS_METRIC = "data_catalog_proposed_metrics_teams"
# The weekly run ends long before the next one. A run for one team finishes far inside this limit.
PROPOSED_METRICS_EXECUTION_TIMEOUT = timedelta(days=6)

_EXPIRY_TIMEOUT = timedelta(minutes=10)
_EXPIRY_RETRY_POLICY = common.RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=30))
_LIST_TIMEOUT = timedelta(minutes=5)
# A database error gets another try. A compute list that cannot be read fails the run at once.
_LIST_RETRY_POLICY = common.RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=30))
# A team that fails partway has already spent its draft calls, so it gets one retry, not three.
_TEAM_RETRY_POLICY = common.RetryPolicy(maximum_attempts=2, initial_interval=timedelta(minutes=1))
# The longest gap between heartbeats is the agent query read and the fold, or one model call. The model
# client waits up to 10 minutes for each attempt of a call.
_TEAM_HEARTBEAT = timedelta(minutes=30)
# The bound limits the model calls and the ClickHouse reads that one run makes at the same time. With the run timeout,
# it also sets how many teams one run can take when every team uses its whole timeout and its retry.
_TEAM_CONCURRENCY = 4
_REPORT_TIMEOUT = timedelta(minutes=1)
_REPORT_RETRY_POLICY = common.RetryPolicy(maximum_attempts=3)
# Temporal sets this search attribute on each run that a schedule starts, also when an operator triggers the
# schedule by hand.
_SCHEDULED_BY_ATTRIBUTE = "TemporalScheduledById"


def _started_by() -> RunStart:
    scheduled = any(pair.key.name == _SCHEDULED_BY_ATTRIBUTE for pair in workflow.info().typed_search_attributes)
    return "schedule" if scheduled else "manual"


# ApplicationError.type is free-form text, so the event takes only the types that a team run is known to raise, and
# counts any other type as "other". The warning log of the failure keeps the detail.
_ERROR_LABELS = frozenset(
    {
        DraftsUnavailable.__name__,
        HumanShapesTruncated.__name__,
        ComputeListUnavailable.__name__,
        "ServerException",
        "TimeoutError",
        "CancelledError",
    }
)
_CLICKHOUSE_ERROR = re.compile(r"CHQueryError[A-Za-z]{1,64}")


def error_label(error_type: str) -> str:
    return error_type if error_type in _ERROR_LABELS or _CLICKHOUSE_ERROR.fullmatch(error_type) else "other"


def _error_type(error: ActivityError) -> str:
    """A fixed label for the error. The message can hold the team's SQL, so it stays out of the event."""
    cause = error.cause
    if isinstance(cause, ApplicationError) and cause.type:
        return error_label(cause.type)
    return error_label(type(cause or error).__name__)


def _record_run_metrics(totals: ProposedMetricsRunTotals) -> None:
    """Count the finished run and its teams on the worker's Prometheus endpoint, where the alerts read them.

    The run event is best effort and goes to PostHog's own project, so no alert depends on it. The workflow meter
    records nothing during a replay, so each run counts once.
    """
    meter = workflow.metric_meter()
    meter.create_counter(
        RUN_FINISHED_METRIC, "Proposed metrics runs that finished, by who started them and whether they took a team."
    ).add(1, {"started_by": totals.started_by, "took_teams": totals.teams_eligible > 0})
    _count_teams(
        totals.started_by,
        suggested=totals.teams_suggested,
        skipped=totals.teams_skipped,
        failed=totals.teams_failed,
    )


def _count_teams(started_by: str, *, suggested: int = 0, skipped: int = 0, failed: int = 0) -> None:
    """Add to the team counter for each outcome, also when the count is zero.

    A run calls this with zeros before its first team. VictoriaMetrics reads a first sample of 10 or more as an old
    counter and not as an increase, so without the zeros the failure ratio would lose the outcomes of a large run.
    """
    teams = workflow.metric_meter().create_counter(TEAMS_METRIC, "Teams of finished proposed metrics runs, by outcome.")
    for outcome, count in (("suggested", suggested), ("skipped", skipped), ("failed", failed)):
        teams.add(count, {"started_by": started_by, "outcome": outcome})


@workflow.defn(name=PROPOSED_METRICS_WORKFLOW_NAME)
class DataCatalogProposedMetricsWorkflow(PostHogWorkflow):
    """Up to ``_TEAM_CONCURRENCY`` teams at a time. A team that fails does not stop the others. A compute list that
    cannot be read fails the run.

    Each run reads the compute list once and runs only the eligible teams, also when the input names the teams.
    A finished run sends one event with its totals, also when it took no team.
    """

    inputs_cls = ProposedMetricsInput
    inputs_optional = True

    @workflow.run
    async def run(self, input: ProposedMetricsInput | None = None) -> dict[str, int]:
        started_at = workflow.now()
        input = input or ProposedMetricsInput()
        eligible = await workflow.execute_activity(
            list_proposed_metrics_teams, start_to_close_timeout=_LIST_TIMEOUT, retry_policy=_LIST_RETRY_POLICY
        )
        requested = eligible if input.team_ids is None else list(dict.fromkeys(input.team_ids))
        # The eligible list holds only project teams, so a requested child environment drops out here as well.
        allowed = set(eligible)
        team_ids = [team_id for team_id in requested if team_id in allowed]
        for team_id in requested:
            if team_id not in allowed:
                workflow.logger.info("data_catalog_proposed_metrics_team_not_eligible", extra={"team_id": team_id})
        window_end = workflow.now()
        window_start = window_end - timedelta(days=input.lookback_days)

        _count_teams(_started_by())
        semaphore = asyncio.Semaphore(_TEAM_CONCURRENCY)

        async def suggest(team_id: int) -> SuggestionRun | ActivityError:
            async with semaphore:
                try:
                    return await workflow.execute_activity(
                        suggest_for_team,
                        SuggestTeamInput(
                            team_id=team_id,
                            window_start=window_start,
                            window_end=window_end,
                            manual=input.team_ids is not None,
                        ),
                        start_to_close_timeout=TEAM_RUN_TIMEOUT,
                        heartbeat_timeout=_TEAM_HEARTBEAT,
                        retry_policy=_TEAM_RETRY_POLICY,
                    )
                except ActivityError as error:
                    workflow.logger.warning(
                        "data_catalog_proposed_metrics_team_failed",
                        extra={"team_id": team_id, "error": str(error.cause or error)},
                    )
                    return error

        suggested = skipped = failed = draft_failures = 0
        failed_error_types: Counter[str] = Counter()
        for result in await asyncio.gather(*(suggest(team_id) for team_id in team_ids)):
            if isinstance(result, ActivityError):
                failed += 1
                failed_error_types[_error_type(result)] += 1
                continue
            draft_failures += result.draft_failures
            if result.skipped:
                skipped += 1
            else:
                suggested += 1
        totals = ProposedMetricsRunTotals(
            started_by=_started_by(),
            teams_requested=len(requested),
            teams_eligible=len(team_ids),
            teams_suggested=suggested,
            teams_skipped=skipped,
            teams_failed=failed,
            draft_failures=draft_failures,
            failed_error_types=dict(failed_error_types),
            duration_seconds=(workflow.now() - started_at).total_seconds(),
        )
        _record_run_metrics(totals)
        try:
            await workflow.execute_activity(
                report_proposed_metrics_run,
                totals,
                start_to_close_timeout=_REPORT_TIMEOUT,
                retry_policy=_REPORT_RETRY_POLICY,
            )
        except ActivityError as error:
            # The event is best effort. Every team already ran, so a lost event does not fail the run.
            workflow.logger.warning(
                "data_catalog_proposed_metrics_report_failed", extra={"error": str(error.cause or error)}
            )
        return {
            "teams": len(requested),
            "not_eligible": len(requested) - len(team_ids),
            "suggested": suggested,
            "skipped": skipped,
            "failed": failed,
            "draft_failures": draft_failures,
        }


@workflow.defn(name=PROPOSED_METRICS_EXPIRY_WORKFLOW_NAME)
class DataCatalogProposedMetricsExpiryWorkflow(PostHogWorkflow):
    """Delete the suggestion rows of every team that no run renewed within the lifetime.

    It has its own schedule, because an operator pauses the weekly run to stop the model calls, and the expiry must go on.
    """

    @workflow.run
    async def run(self) -> int:
        return await workflow.execute_activity(
            delete_expired_proposed_metrics,
            DeleteExpiredInput(renewed_before=workflow.now() - SUGGESTION_LIFETIME),
            start_to_close_timeout=_EXPIRY_TIMEOUT,
            retry_policy=_EXPIRY_RETRY_POLICY,
        )
