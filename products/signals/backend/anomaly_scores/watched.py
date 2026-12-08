"""The stored watched set of each team: the active insights that scoring checks, with the interval of each.

The due list refresh stores the set that it computes anyway. The search reads the stored copy, so a search runs none of
the project-wide Postgres lookups of `active_insights` for a team that the refresh visited. The tick and the due list
call `active_insights` directly, because they need the newest set.
"""

import datetime
from collections.abc import Collection

from django.core.cache import cache

import structlog

from posthog.schema import IntervalType

from posthog.models import Team

from products.signals.backend.anomaly_scores.config import AnomalyScoringConfig
from products.signals.backend.anomaly_scores.metrics import record_watched_set_read
from products.signals.backend.anomaly_scores.queue import ActiveInsight, active_insights

logger = structlog.get_logger(__name__)

# The stored copy lives this many refresh windows, so a team that the refresh visits late still has one.
_TTL_REFRESH_WINDOWS = 2


def _key(team_id: int) -> str:
    return f"signals:anomaly_scores:watched_set:v1:{team_id}"


def store_watched_set(team_id: int, config: AnomalyScoringConfig, insights: Collection[ActiveInsight]) -> None:
    """Store the active insights of the team, computed over the intervals and the window of ``config``.

    A cache that fails only logs, because a search that finds no stored copy computes the set again.
    """
    insight_ids: dict[str, list[int]] = {interval.value: [] for interval in config.intervals}
    for insight in insights:
        insight_ids.setdefault(insight.interval.value, []).append(insight.insight_id)
    timeout = datetime.timedelta(hours=config.due_list_refresh_hours) * _TTL_REFRESH_WINDOWS
    try:
        cache.set(
            _key(team_id),
            {"window_days": config.active_window_days, "insight_ids": insight_ids},
            timeout=int(timeout.total_seconds()),
        )
    except Exception:
        logger.warning("anomaly_scoring_watched_set_write_failed", team_id=team_id, exc_info=True)


def _stored_insight_ids(team_id: int, config: AnomalyScoringConfig) -> dict[str, list[int]] | None:
    """The stored ids by interval, or None when there is no copy that ``config`` would compute."""
    try:
        stored = cache.get(_key(team_id))
    except Exception:
        logger.warning("anomaly_scoring_watched_set_read_failed", team_id=team_id, exc_info=True)
        return None
    if not isinstance(stored, dict) or stored.get("window_days") != config.active_window_days:
        return None
    insight_ids = stored.get("insight_ids")
    if not isinstance(insight_ids, dict) or any(interval.value not in insight_ids for interval in config.intervals):
        return None
    return insight_ids


def watched_insight_ids(
    team: Team, config: AnomalyScoringConfig, intervals: Collection[IntervalType], now: datetime.datetime
) -> set[int]:
    """The ids of the watched insights of the team that have one of ``intervals``.

    The stored copy can be ``_TTL_REFRESH_WINDOWS`` refresh windows old. Without a stored copy, or with a cache that
    fails, the set is computed and stored, so the caller still gets an answer. The ids do not depend on the user,
    because the search checks access to each insight after this.
    """
    stored = _stored_insight_ids(team.id, config)
    record_watched_set_read(hit=stored is not None)
    if stored is not None:
        return {insight_id for interval in intervals for insight_id in stored.get(interval.value, ())}
    insights = active_insights([team.id], config.intervals, now, config.active_window_days)
    store_watched_set(team.id, config, insights)
    return {insight.insight_id for insight in insights if insight.interval in intervals}
