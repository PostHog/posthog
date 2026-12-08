"""The scheduled workflows of the flag observation windows. Each goes over the teams one by one, and a team that fails
waits for the next run, so it never stops the others.

The life cycle and the score run in separate workflows on separate schedules. The score can run for many minutes per
team, so in one workflow it would delay the closes of the life cycle for every later team, and the skipped runs of the
schedule would delay them more."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from products.feature_flags.backend.flag_windows.scoring import SCORE_BUDGET, SCORE_LIMITS
from products.feature_flags.backend.flag_windows.window_data import QUERIES_PER_READ
from products.feature_flags.backend.temporal.flag_windows.activities import (
    list_flag_window_teams_activity,
    score_team_flag_windows_activity,
    tick_team_flag_windows_activity,
)
from products.feature_flags.backend.temporal.flag_windows.types import (
    SCORE_FLAG_WINDOWS_WORKFLOW,
    TICK_FLAG_WINDOWS_WORKFLOW,
    TickFlagWindowsInputs,
    TickTeamFlagWindowsInputs,
)

_TIMEOUT = timedelta(minutes=5)
_RETRY = RetryPolicy(maximum_attempts=2)
# The score starts no read after its budget, and a read runs its queries one after the other, so the score ends at
# most the timeouts of one read after the budget. A failed score runs again on the next run, so a retry would only
# repeat the queries.
_SCORE_TIMEOUT = (
    SCORE_BUDGET + QUERIES_PER_READ * timedelta(seconds=SCORE_LIMITS.timeout_seconds) + timedelta(minutes=5)
)
_SCORE_RETRY = RetryPolicy(maximum_attempts=1)
# A worker that stops mid-score fails the activity after this, instead of after the whole timeout, so the later teams
# don't wait for it.
_SCORE_HEARTBEAT = timedelta(minutes=2)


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
        return changed


@workflow.defn(name=SCORE_FLAG_WINDOWS_WORKFLOW)
class ScoreFlagWindowsWorkflow:
    @workflow.run
    async def run(self, inputs: TickFlagWindowsInputs) -> int:
        team_ids: list[int] = await workflow.execute_activity(
            list_flag_window_teams_activity, start_to_close_timeout=_TIMEOUT, retry_policy=_RETRY
        )
        scored = 0
        for team_id in team_ids:
            try:
                scored += await workflow.execute_activity(
                    score_team_flag_windows_activity,
                    TickTeamFlagWindowsInputs(team_id=team_id),
                    start_to_close_timeout=_SCORE_TIMEOUT,
                    heartbeat_timeout=_SCORE_HEARTBEAT,
                    retry_policy=_SCORE_RETRY,
                )
            except ActivityError:
                workflow.logger.warning("The flag windows score failed for team %s", team_id)
        return scored
