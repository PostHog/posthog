import time

import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.sync import database_sync_to_async

from ...logic.metric_suggestions import RunHolder, SuggestionRun, delete_expired_suggestions, suggest_metrics_for_team
from ...logic.proposed_metrics_capture import ProposedMetricsRunTotals, capture_run_finished, capture_team_suggested
from ...logic.proposed_metrics_gate import ComputeListUnavailable, teams_due_for_proposed_metrics
from ...logic.usage_snapshots import UsageWindow
from .types import DeleteExpiredInput, SuggestTeamInput

logger = structlog.get_logger(__name__)


@activity.defn(name="data-catalog-proposed-metrics-delete-expired")
async def delete_expired_proposed_metrics(input: DeleteExpiredInput) -> int:
    deleted = await database_sync_to_async(delete_expired_suggestions, thread_sensitive=False)(input.renewed_before)
    logger.info("data_catalog_proposed_metrics_expired_deleted", deleted=deleted)
    return deleted


@activity.defn(name="data-catalog-proposed-metrics-list-teams")
async def list_proposed_metrics_teams() -> list[int]:
    try:
        return await database_sync_to_async(teams_due_for_proposed_metrics, thread_sensitive=False)()
    except ComputeListUnavailable as error:
        # The run fails instead of taking no team in silence, so the failed run shows that the list is broken.
        logger.exception("data_catalog_proposed_metrics_compute_list_unavailable")
        raise ApplicationError(str(error), non_retryable=True) from error


@activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
async def suggest_for_team(input: SuggestTeamInput) -> SuggestionRun:
    info = activity.info()
    started = time.monotonic()
    result = await suggest_metrics_for_team(
        team_id=input.team_id,
        window=UsageWindow(start=input.window_start, end=input.window_end),
        heartbeat=activity.heartbeat,
        # Each retry of this activity keeps these ids and gets a higher attempt number.
        holder=RunHolder(step=f"{info.workflow_id}/{info.workflow_run_id}/{info.activity_id}", attempt=info.attempt),
        manual=input.manual,
    )
    if not result.skipped:
        capture_team_suggested(input.team_id, result, duration_seconds=time.monotonic() - started)
    return result


@activity.defn(name="data-catalog-proposed-metrics-report-run")
async def report_proposed_metrics_run(totals: ProposedMetricsRunTotals) -> None:
    capture_run_finished(totals)
