import structlog
from temporalio import activity
from temporalio.exceptions import ApplicationError

from posthog.sync import database_sync_to_async

from ...logic.metric_suggestions import suggest_metrics_for_team
from ...logic.proposed_metrics_gate import ComputeListUnavailable, teams_due_for_proposed_metrics
from ...logic.usage_snapshots import UsageWindow
from .types import SuggestTeamInput, TeamSuggested

logger = structlog.get_logger(__name__)


@activity.defn(name="data-catalog-proposed-metrics-list-teams")
async def list_proposed_metrics_teams() -> list[int]:
    try:
        return await database_sync_to_async(teams_due_for_proposed_metrics, thread_sensitive=False)()
    except ComputeListUnavailable as error:
        # The run fails instead of taking no team in silence, so the failed run shows that the list is broken.
        logger.exception("data_catalog_proposed_metrics_compute_list_unavailable")
        raise ApplicationError(str(error), non_retryable=True) from error


@activity.defn(name="data-catalog-proposed-metrics-suggest-for-team")
async def suggest_for_team(input: SuggestTeamInput) -> TeamSuggested:
    result = await suggest_metrics_for_team(
        team_id=input.team_id,
        window=UsageWindow(start=input.window_start, end=input.window_end),
        heartbeat=activity.heartbeat,
    )
    return TeamSuggested(
        skipped=result.skipped,
        drafted=result.drafted,
        proposals=result.proposals,
        draft_failures=result.draft_failures,
    )
