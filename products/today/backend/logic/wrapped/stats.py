"""The yearly numbers behind a project's Wrapped. Every query counts; none returns a row per person or event."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import field
from datetime import UTC, datetime, timedelta
from typing import Any

from django.utils import timezone

import structlog
from pydantic import TypeAdapter
from pydantic.dataclasses import dataclass

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.parser import parse_expr
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.models import Team
from posthog.schema_enums import ProductKey

from ...facade.enums import WrappedStatus
from ...feature_flags import WRAPPED_YEAR
from ...models import TodayWrapped

logger = structlog.get_logger(__name__)

# No person waits for these queries, so the cap only stops a runaway scan.
MAX_EXECUTION_TIME_SECONDS = 120
WEEK = timedelta(days=7)
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MAX_CHANNELS = 50

FLAG_EVENT = "$feature_flag_called"
EXCEPTION_EVENT = "$exception"
AI_GENERATION_EVENT = "$ai_generation"
COUNTED_EVENTS = (FLAG_EVENT, EXCEPTION_EVENT, AI_GENERATION_EVENT)
EVENT_PRODUCTS = frozenset(
    {ProductKey.PRODUCT_ANALYTICS, ProductKey.FEATURE_FLAGS, ProductKey.ERROR_TRACKING, ProductKey.LLM_ANALYTICS}
)


@dataclass(frozen=True)
class SeriesPoint:
    label: str
    value: int


@dataclass(frozen=True)
class ChannelSessions:
    channel: str
    sessions: int


@dataclass(frozen=True)
class WrappedStats:
    year: int
    # The last month the period covers, 1 to 12.
    last_month: int
    products: list[str]
    pageviews_weekly: list[SeriesPoint] = field(default_factory=list)
    visitors: int = 0
    active_people_monthly: list[SeriesPoint] = field(default_factory=list)
    flag_evaluations: int = 0
    exceptions: int = 0
    ai_generations_monthly: list[SeriesPoint] = field(default_factory=list)
    channels: list[ChannelSessions] = field(default_factory=list)
    new_people_monthly: list[SeriesPoint] = field(default_factory=list)
    recordings_monthly: list[SeriesPoint] = field(default_factory=list)


STATS = TypeAdapter(WrappedStats)


@frozen
class WrappedPeriod:
    year: int
    start: datetime
    # Exclusive.
    end: datetime

    @classmethod
    def for_year(cls, year: int, now: datetime) -> "WrappedPeriod":
        start = datetime(year, 1, 1, tzinfo=UTC)
        return cls(year=year, start=start, end=max(start, min(now, datetime(year + 1, 1, 1, tzinfo=UTC))))

    @property
    def last_month(self) -> int:
        return max(self.start, self.end - timedelta(microseconds=1)).month

    def monthly(self, counts: Mapping[int, int]) -> list[SeriesPoint]:
        return [
            SeriesPoint(label=MONTHS[month - 1], value=counts.get(month, 0)) for month in range(1, self.last_month + 1)
        ]

    def weekly(self, counts: Mapping[int, int]) -> list[SeriesPoint]:
        weeks = -((self.start - self.end) // WEEK)
        starts = (self.start + index * WEEK for index in range(weeks))
        return [
            SeriesPoint(label=f"{MONTHS[start.month - 1]} {start.day}", value=counts.get(index, 0))
            for index, start in enumerate(starts)
        ]


_MONTH = "toMonth(toTimeZone({column}, 'UTC'))"

_EVENTS_SQL = f"""
SELECT
    {_MONTH.format(column="timestamp")} AS month,
    uniq(person_id) AS active_people,
    countIf(event = {{flag_event}}) AS flag_evaluations,
    countIf(event = {{exception_event}}) AS exceptions,
    countIf(event = {{ai_generation_event}}) AS ai_generations
FROM events
WHERE timestamp >= {{start}} AND timestamp < {{end}} AND {{events}}
GROUP BY month
LIMIT 12
"""

# Weeks count from January 1 in whole seconds, so a bucket does not depend on the project's timezone or week start.
_PAGEVIEWS_WEEKLY_SQL = """
SELECT intDiv(dateDiff('second', {start}, timestamp), 604800) AS week, count() AS pageviews
FROM events
WHERE event = '$pageview' AND timestamp >= {start} AND timestamp < {end}
GROUP BY week
LIMIT 60
"""

_VISITORS_SQL = """
SELECT uniq(person_id) AS visitors
FROM events
WHERE event = '$pageview' AND timestamp >= {start} AND timestamp < {end}
"""

_CHANNELS_SQL = """
SELECT $channel_type AS channel, count() AS sessions
FROM sessions
WHERE $start_timestamp >= {start} AND $start_timestamp < {end}
GROUP BY channel
ORDER BY sessions DESC
LIMIT {max_channels}
"""

_NEW_PEOPLE_SQL = f"""
SELECT {_MONTH.format(column="created_at")} AS month, count() AS people
FROM persons
WHERE created_at >= {{start}} AND created_at < {{end}}
GROUP BY month
LIMIT 12
"""

# A recording that crosses midnight on the last day of a month counts in both months.
_RECORDINGS_SQL = f"""
SELECT {_MONTH.format(column="min_first_timestamp")} AS month, uniq(session_id) AS recordings
FROM raw_session_replay_events
WHERE min_first_timestamp >= {{start}} AND min_first_timestamp < {{end}}
GROUP BY month
LIMIT 12
"""


def fetch_stats(team_id: int, wrapped_id: str, products: Sequence[str]) -> None:
    team = Team.objects.get(id=team_id)
    stats = collect_stats(team, products, WrappedPeriod.for_year(WRAPPED_YEAR, timezone.now()))
    TodayWrapped.objects.for_team(team_id).filter(id=wrapped_id, status=WrappedStatus.COMPUTING).update(
        stats=STATS.dump_python(stats, mode="json")
    )


def collect_stats(team: Team, products: Sequence[str], period: WrappedPeriod) -> WrappedStats:
    """The event counts are the base of most scenes, so their failure fails the run and Temporal retries it.
    Every other query feeds one scene, and that scene is left out when its query fails."""
    used = frozenset(products)
    run = _Queries(team=team, period=period)
    events = run.rows("events", _EVENTS_SQL, {"events": _events_filter(used)}) if used & EVENT_PRODUCTS else []
    web = ProductKey.WEB_ANALYTICS in used
    return WrappedStats(
        year=period.year,
        last_month=period.last_month,
        products=list(products),
        active_people_monthly=period.monthly({row[0]: row[1] for row in events}),
        flag_evaluations=sum(row[2] for row in events),
        exceptions=sum(row[3] for row in events),
        ai_generations_monthly=period.monthly({row[0]: row[4] for row in events}),
        pageviews_weekly=period.weekly(dict(run.optional("pageviews_weekly", _PAGEVIEWS_WEEKLY_SQL))) if web else [],
        visitors=_first_value(run.optional("visitors", _VISITORS_SQL)) if web else 0,
        channels=[
            ChannelSessions(channel=str(channel or ""), sessions=sessions)
            for channel, sessions in (
                run.optional("channels", _CHANNELS_SQL, {"max_channels": ast.Constant(value=MAX_CHANNELS)})
                if web
                else []
            )
        ],
        new_people_monthly=period.monthly(dict(run.optional("new_people", _NEW_PEOPLE_SQL)))
        if ProductKey.PRODUCT_ANALYTICS in used
        else [],
        recordings_monthly=period.monthly(dict(run.optional("recordings", _RECORDINGS_SQL)))
        if ProductKey.SESSION_REPLAY in used
        else [],
    )


def _events_filter(used: frozenset[str]) -> ast.Expr:
    # Active people count every event. Without product analytics the scan narrows to the three counted events.
    if ProductKey.PRODUCT_ANALYTICS in used:
        return ast.Constant(value=True)
    return parse_expr("event IN {events}", {"events": ast.Tuple(exprs=[ast.Constant(value=e) for e in COUNTED_EVENTS])})


def _first_value(rows: list[Any]) -> int:
    return int(rows[0][0]) if rows else 0


@frozen
class _Queries:
    team: Team
    period: WrappedPeriod

    def rows(self, name: str, sql: str, placeholders: Mapping[str, ast.Expr] | None = None) -> list[Any]:
        values: dict[str, ast.Expr] = {
            "start": ast.Constant(value=self.period.start),
            "end": ast.Constant(value=self.period.end),
            "flag_event": ast.Constant(value=FLAG_EVENT),
            "exception_event": ast.Constant(value=EXCEPTION_EVENT),
            "ai_generation_event": ast.Constant(value=AI_GENERATION_EVENT),
            **(placeholders or {}),
        }
        used = {key: value for key, value in values.items() if f"{{{key}}}" in sql}
        with tags_context(product=Product.TODAY, feature=Feature.DIGEST, team_id=self.team.id, name=f"wrapped_{name}"):
            response = execute_hogql_query(
                query=sql,
                team=self.team,
                placeholders=used,
                workload=Workload.OFFLINE,
                settings=HogQLGlobalSettings(
                    max_execution_time=MAX_EXECUTION_TIME_SECONDS, timeout_overflow_mode="throw"
                ),
            )
        return response.results or []

    def optional(self, name: str, sql: str, placeholders: Mapping[str, ast.Expr] | None = None) -> list[Any]:
        return _or_empty(name, self.team.id, lambda: self.rows(name, sql, placeholders))


def _or_empty(name: str, team_id: int, query: Callable[[], list[Any]]) -> list[Any]:
    try:
        return query()
    except Exception as error:
        logger.warning("today_wrapped_query_failed", query=name, team_id=team_id, exc_info=True)
        capture_exception(error, {"product": "today", "query": name})
        return []
