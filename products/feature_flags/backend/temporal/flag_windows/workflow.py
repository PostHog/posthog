"""The scheduled tick of the flag observation windows. It goes over the teams one by one: the life cycle opens and
closes the windows of the team, then the score reads their counts. A team that fails waits for the next tick, so it
never stops the others."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from products.feature_flags.backend.temporal.flag_windows.activities import (
    list_flag_window_teams_activity,
    score_team_flag_windows_activity,
    tick_team_flag_windows_activity,
)
from products.feature_flags.backend.temporal.flag_windows.types import (
    TICK_FLAG_WINDOWS_WORKFLOW,
    TickFlagWindowsInputs,
    TickTeamFlagWindowsInputs,
)

_TIMEOUT = timedelta(minutes=5)
_RETRY = RetryPolicy(maximum_attempts=2)
# The score runs several ClickHouse queries of up to 5 minutes each. A failed score runs again on the next tick, so a
# retry would only repeat the queries.
_SCORE_TIMEOUT = timedelta(minutes=30)
_SCORE_RETRY = RetryPolicy(maximum_attempts=1)


@workflow.defn(name=TICK_FLAG_WINDOWS_WORKFLOW)
class TickFlagWindowsWorkflow:
    @workflow.run
    async def run(self, inputs: TickFlagWindowsInputs) -> int:
        team_ids: list[int] = await workflow.execute_activity(
            list_flag_window_teams_activity, start_to_close_timeout=_TIMEOUT, retry_policy=_RETRY
        )
        changed = 0
        for team_id in team_ids:
            try:
                changed += await workflow.execute_activity(
                    tick_team_flag_windows_activity,
                    TickTeamFlagWindowsInputs(team_id=team_id),
                    start_to_close_timeout=_TIMEOUT,
                    retry_policy=_RETRY,
                )
            except ActivityError:
                workflow.logger.warning("The flag windows tick failed for team %s", team_id)
                continue
            try:
                await workflow.execute_activity(
                    score_team_flag_windows_activity,
                    TickTeamFlagWindowsInputs(team_id=team_id),
                    start_to_close_timeout=_SCORE_TIMEOUT,
                    retry_policy=_SCORE_RETRY,
                )
            except ActivityError:
                workflow.logger.warning("The flag windows score failed for team %s", team_id)
        return changed
