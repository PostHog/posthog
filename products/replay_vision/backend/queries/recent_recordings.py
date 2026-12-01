import datetime as dt

from django.core.cache import cache

import structlog

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tag_queries
from posthog.clickhouse.workload import Workload
from posthog.models import Team

logger = structlog.get_logger(__name__)

RECENT_RECORDINGS_DAYS = 30

# A team with recent recordings loses them only as the window slides, so a yes can be kept for long.
_HAS_RECORDINGS_TTL_S = 6 * 3600
# Short, so a team that just turned on replay sees its scanners start within minutes.
_NO_RECORDINGS_TTL_S = 5 * 60
# Every scanner read waits on this check on a cache miss, so a slow ClickHouse must fail it fast instead.
_MAX_EXECUTION_SECONDS = 3
# A failed check is not repeated for this long, so a struggling ClickHouse is not asked again on every scanner read.
_FAILED_CHECK_TTL_S = 60
_CHECK_FAILED = "failed"


def _cache_key(team_id: int) -> str:
    return f"replay_vision:has_recent_recordings:{team_id}"


def has_recent_recordings(team: Team) -> bool | None:
    """Whether the team has any recording from the last `RECENT_RECORDINGS_DAYS` days, or None when the check failed."""
    cached = cache.get(_cache_key(team.id))
    if isinstance(cached, bool):
        return cached
    if cached == _CHECK_FAILED:
        return None
    tag_queries(team_id=team.id, product=Product.REPLAY_VISION, feature=Feature.QUERY)
    query = parse_select(
        "SELECT 1 FROM raw_session_replay_events WHERE min_first_timestamp >= {since} LIMIT 1",
        placeholders={"since": ast.Constant(value=dt.datetime.now(dt.UTC) - dt.timedelta(days=RECENT_RECORDINGS_DAYS))},
    )
    try:
        response = execute_hogql_query(
            query=query,
            team=team,
            query_type="ReplayVisionHasRecentRecordingsQuery",
            # A person waits on the scanner list and page that read this.
            workload=Workload.ONLINE,
            settings=HogQLGlobalSettings(max_execution_time=_MAX_EXECUTION_SECONDS, timeout_overflow_mode="throw"),
        )
    except Exception:
        logger.warning("replay_vision.has_recent_recordings_failed", team_id=team.id, exc_info=True)
        cache.set(_cache_key(team.id), _CHECK_FAILED, timeout=_FAILED_CHECK_TTL_S)
        return None
    found = bool(response.results)
    cache.set(_cache_key(team.id), found, timeout=_HAS_RECORDINGS_TTL_S if found else _NO_RECORDINGS_TTL_S)
    return found
