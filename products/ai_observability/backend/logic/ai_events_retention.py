from collections.abc import Sequence

from django.conf import settings

from ..models.evaluation_configs import EVALUATION_TEST_LOOKBACK_DAYS


def ai_events_retention_days(team_id: int) -> int:
    """How long a row the team writes to `ai_events` today is kept.

    Rows written before the team's retention was extended keep the retention they were written with, so a read
    this far back can find nothing where older rows already expired.
    """
    return settings.AI_EVENTS_RETENTION_DAYS_BY_TEAM.get(team_id, settings.AI_EVENTS_DEFAULT_RETENTION_DAYS)


def preview_lookback_days(team_id: int, sample_ids: Sequence[str] | None) -> int:
    """How far back an editor test reads. Units the caller names reach back over the whole `ai_events` retention,
    so a failure found weeks ago can still be tested. Sampling keeps the short lookback, so a test on every edit
    stays cheap."""
    if sample_ids:
        return max(EVALUATION_TEST_LOOKBACK_DAYS, ai_events_retention_days(team_id))
    return EVALUATION_TEST_LOOKBACK_DAYS
