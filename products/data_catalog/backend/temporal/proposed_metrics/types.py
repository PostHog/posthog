from datetime import datetime

from posthog.dataclasses import frozen

from ...logic.usage_scan import DEFAULT_LOOKBACK_DAYS


@frozen
class ProposedMetricsInput:
    """Without team ids, the run takes every team that the compute gate allows."""

    team_ids: list[int] | None = None
    lookback_days: int = DEFAULT_LOOKBACK_DAYS


@frozen
class SuggestTeamInput:
    team_id: int
    window_start: datetime
    window_end: datetime


@frozen
class TeamSuggested:
    """Counts only. The suggestion rows stay in Postgres, out of the workflow history."""

    skipped: bool
    drafted: int = 0
    proposals: int = 0
    draft_failures: int = 0
