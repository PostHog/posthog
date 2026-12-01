from datetime import timedelta

from temporalio import common, workflow
from temporalio.exceptions import ActivityError

from posthog.temporal.common.base import PostHogWorkflow

with workflow.unsafe.imports_passed_through():
    from .activities import list_proposed_metrics_teams, suggest_for_team
    from .types import ProposedMetricsInput, SuggestTeamInput

PROPOSED_METRICS_WORKFLOW_NAME = "data-catalog-proposed-metrics"
# The weekly run ends long before the next one. A run for one team finishes far inside this limit.
PROPOSED_METRICS_EXECUTION_TIMEOUT = timedelta(days=6)

_LIST_TIMEOUT = timedelta(minutes=5)
# A database error gets another try. A compute list that cannot be read fails the run at once.
_LIST_RETRY_POLICY = common.RetryPolicy(maximum_attempts=3, initial_interval=timedelta(seconds=30))
# A team that fails partway has already spent its draft calls, so it gets one retry, not three.
_TEAM_RETRY_POLICY = common.RetryPolicy(maximum_attempts=2, initial_interval=timedelta(minutes=1))
# Sized to the page cap of human query shapes, which the step parses one by one, plus the drafts.
_TEAM_TIMEOUT = timedelta(hours=2)
# The longest gap between heartbeats is the agent query read and the fold, or one model call. The model
# client waits up to 10 minutes for each attempt of a call.
_TEAM_HEARTBEAT = timedelta(minutes=30)


@workflow.defn(name=PROPOSED_METRICS_WORKFLOW_NAME)
class DataCatalogProposedMetricsWorkflow(PostHogWorkflow):
    """One team at a time. A team that fails does not stop the others. A compute list that cannot be read fails the run.

    Each run reads the compute list once and runs only the eligible teams, also when the input names the teams.
    """

    inputs_cls = ProposedMetricsInput
    inputs_optional = True

    @workflow.run
    async def run(self, input: ProposedMetricsInput | None = None) -> dict[str, int]:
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

        suggested = skipped = failed = draft_failures = 0
        for team_id in team_ids:
            try:
                result = await workflow.execute_activity(
                    suggest_for_team,
                    SuggestTeamInput(team_id=team_id, window_start=window_start, window_end=window_end),
                    start_to_close_timeout=_TEAM_TIMEOUT,
                    heartbeat_timeout=_TEAM_HEARTBEAT,
                    retry_policy=_TEAM_RETRY_POLICY,
                )
            except ActivityError as error:
                failed += 1
                workflow.logger.warning(
                    "data_catalog_proposed_metrics_team_failed",
                    extra={"team_id": team_id, "error": str(error.cause or error)},
                )
                continue
            draft_failures += result.draft_failures
            if result.skipped:
                skipped += 1
            else:
                suggested += 1
        return {
            "teams": len(requested),
            "not_eligible": len(requested) - len(team_ids),
            "suggested": suggested,
            "skipped": skipped,
            "failed": failed,
            "draft_failures": draft_failures,
        }
