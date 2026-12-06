import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import TypeVar

from django.conf import settings
from django.db import models
from django.utils import timezone

import structlog

from posthog.schema import (
    CacheMissResponse,
    CompareFilter,
    DateRange,
    HogQLFilters,
    ProductKey,
    QueryStatusResponse,
    WebAnalyticsOrderByDirection,
    WebAnalyticsOrderByFields,
    WebGoalsQuery,
    WebGoalsQueryResponse,
    WebOverviewItem,
    WebOverviewQuery,
    WebOverviewQueryResponse,
    WebStatsBreakdown,
    WebStatsTableQuery,
    WebStatsTableQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tag_queries, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.exceptions import ClickHouseAtCapacity
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models import Team
from posthog.models.event.new_events_schema import events_read_settings, events_read_table, use_new_events_schema
from posthog.models.user import User
from posthog.tasks.email_utils import (
    apply_digest_selection,
    compute_week_over_week_change,
    needs_digest_selection,
    pick_digest_project,
    save_digest_selection,
)

from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner
from products.web_analytics.backend.hogql_queries.web_goals import NoActionsError, WebGoalsQueryRunner
from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner

logger = structlog.get_logger(__name__)

DEFAULT_DIGEST_EXECUTION_MODE = ExecutionMode.RECENT_CACHE_CALCULATE_BLOCKING_IF_STALE
DIGEST_PROJECT_SETTING_KEY = "web_analytics_weekly_digest_project_enabled"
VISITOR_COUNTS_MAX_EXECUTION_TIME_SECONDS = 120
VISITOR_RANKING_DAYS = 7
TRAFFIC_LOOKBACK_DAYS = 17
MAX_CAPACITY_RETRIES = 2

DIGEST_METRIC_NOTES = [
    "Visitors, sessions, bounce rate and session duration count only sessions that contain at least one "
    "$pageview or $screen event. A direct count of the sessions table also includes sessions with other events, "
    "so it can be higher.",
    "Sessions, bounce rate and session duration count only sessions that start in the period. Pageviews can be "
    "above zero while sessions are zero, when every pageview belongs to a session that started earlier.",
    "The period covers the last `days` complete days in the project timezone: it starts at the start of the day "
    "`days` days ago and ends at the end of yesterday, so today's partial data is left out. The comparison period "
    "is the `days` complete days before that.",
]
_TEST_ACCOUNTS_EXCLUDED_NOTE = (
    "Visitors, pageviews, sessions, bounce rate, session duration, top pages and top sources exclude events from "
    "test accounts, as set in the project's test account filters. Goal conversions include them."
)
_TEST_ACCOUNTS_INCLUDED_NOTE = (
    'Test accounts are included, because the project\'s "Filter out internal and test users" default is off. '
    "Turn it on in project settings to exclude them here and in the web analytics dashboard."
)


def _digest_notes(filter_test_accounts: bool) -> list[str]:
    return [
        *DIGEST_METRIC_NOTES,
        _TEST_ACCOUNTS_EXCLUDED_NOTE if filter_test_accounts else _TEST_ACCOUNTS_INCLUDED_NOTE,
    ]


def _filter_test_accounts(team: Team) -> bool:
    """The digest follows the project default, the same way the web analytics dashboard and the
    query-web-* MCP tools do, so its headline numbers agree with theirs."""
    return bool(team.test_account_filters_default_checked)


def _digest_date_range_filter(days: int) -> DateRange:
    """Complete days only: a window that ran to now would set a partial day against a full one in the
    comparison period and overstate the change."""
    return DateRange(date_from=f"-{days}d", excludeIncompletePeriods=True)


class DigestDataStatus(models.TextChoices):
    OK = "ok", "OK"
    NO_WEB_SESSIONS = "no_web_sessions", "No web sessions"
    NO_SESSIONS = "no_sessions", "No sessions"
    UNKNOWN = "unknown", "Unknown"


DigestResponse = TypeVar("DigestResponse", WebOverviewQueryResponse, WebStatsTableQueryResponse, WebGoalsQueryResponse)


def _require_digest_response(
    response: DigestResponse | CacheMissResponse | QueryStatusResponse,
) -> DigestResponse:
    if isinstance(response, CacheMissResponse | QueryStatusResponse) or response.error:
        raise ValueError("Web analytics digest query did not return a successful result")
    return response


def _period(team: Team, date_from: str, date_to: str) -> dict[str, datetime]:
    return {
        "date_from": datetime.fromisoformat(date_from).replace(tzinfo=team.timezone_info),
        "date_to": datetime.fromisoformat(date_to).replace(tzinfo=team.timezone_info),
    }


def _default_overview() -> dict:
    return {
        "visitors": {"current": 0, "previous": None, "change": None},
        "pageviews": {"current": 0, "previous": None, "change": None},
        "sessions": {"current": 0, "previous": None, "change": None},
        "bounce_rate": {"current": 0, "previous": None, "change": None},
        "avg_session_duration": {"current": "0s", "previous": "0s", "change": None},
    }


def overview_query(team: Team, days: int, compare: bool = True) -> WebOverviewQuery:
    return _overview_query(team, _digest_date_range_filter(days), compare)


def _overview_query(team: Team, date_range: DateRange, compare: bool) -> WebOverviewQuery:
    return WebOverviewQuery(
        dateRange=date_range,
        compareFilter=CompareFilter(compare=compare),
        filterTestAccounts=_filter_test_accounts(team),
        properties=[],
    )


def overview_from_items(
    team: Team, items: Iterable[WebOverviewItem], *, date_from: str | None, date_to: str | None, compare: bool
) -> dict:
    result = _default_overview()
    if date_from and date_to:
        # A cached response can come from an earlier day, so keep the period that the numbers cover.
        result.update(_period(team, date_from, date_to))

    items_by_key = {item.key: item for item in items}

    for key, output_key, higher_is_better in [
        ("visitors", "visitors", True),
        ("views", "pageviews", True),
        ("sessions", "sessions", True),
    ]:
        item = items_by_key.get(key)
        if item:
            current = item.value or 0
            previous = item.previous or None
            result[output_key] = {
                "current": current,
                "previous": previous,
                "change": compute_week_over_week_change(current, previous, higher_is_better=higher_is_better),
            }

    bounce_item = items_by_key.get("bounce rate")
    if bounce_item:
        current_bounce = bounce_item.value if bounce_item.value is not None else 0
        prev_bounce = bounce_item.previous or None
        result["bounce_rate"] = {
            "current": round(current_bounce, 1),
            "previous": round(prev_bounce, 1) if prev_bounce is not None else None,
            "change": compute_week_over_week_change(
                current_bounce,
                prev_bounce,
                higher_is_better=False,
            ),
        }

    duration_item = items_by_key.get("session duration")
    if duration_item:
        current_duration = duration_item.value or 0
        prev_duration = duration_item.previous
        result["avg_session_duration"] = {
            "current": _format_duration(current_duration),
            "previous": _format_duration(prev_duration) if compare else None,
            "change": compute_week_over_week_change(
                current_duration,
                prev_duration,
                higher_is_better=True,
            ),
        }

    return result


def get_overview_for_team(
    team: Team,
    days: int = 7,
    compare: bool = True,
    *,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
) -> dict:
    response = run_overview_query(
        team,
        _digest_date_range_filter(days),
        compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )
    return overview_from_items(
        team, response.results, date_from=response.dateFrom, date_to=response.dateTo, compare=compare
    )


def run_overview_query(
    team: Team,
    date_range: DateRange,
    compare: bool,
    *,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
) -> WebOverviewQueryResponse:
    tag_queries(product=ProductKey.WEB_ANALYTICS, team_id=team.pk, name="weekly_digest:web_overview")
    runner = WebOverviewQueryRunner(
        team=team,
        query=_overview_query(team, date_range, compare),
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )
    return _require_digest_response(runner.run(execution_mode=execution_mode, user=user))


def _format_duration(seconds: float | None) -> str:
    """Format seconds into a human-readable string like '2m 34s'."""
    if seconds is None or seconds <= 0:
        return "0s"
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes = total // 60
    secs = total % 60
    if secs == 0:
        return f"{minutes}m"
    return f"{minutes}m {secs}s"


_STATS_TABLE_QUERY_NAMES = {
    WebStatsBreakdown.PAGE: "weekly_digest:top_pages",
    WebStatsBreakdown.INITIAL_REFERRING_DOMAIN: "weekly_digest:top_sources",
}


def run_stats_table_query(
    team: Team,
    breakdown_by: WebStatsBreakdown,
    limit: int,
    date_range: DateRange,
    compare: bool,
    *,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
) -> WebStatsTableQueryResponse:
    tag_queries(product=ProductKey.WEB_ANALYTICS, team_id=team.pk, name=_STATS_TABLE_QUERY_NAMES[breakdown_by])
    query = WebStatsTableQuery(
        breakdownBy=breakdown_by,
        dateRange=date_range,
        compareFilter=CompareFilter(compare=compare),
        limit=limit,
        orderBy=[WebAnalyticsOrderByFields.VISITORS, WebAnalyticsOrderByDirection.DESC],
        filterTestAccounts=_filter_test_accounts(team),
        properties=[],
    )
    runner = WebStatsTableQueryRunner(
        team=team, query=query, bypass_warehouse_access_control=bypass_warehouse_access_control
    )
    return _require_digest_response(runner.run(execution_mode=execution_mode, user=user))


def get_top_pages(
    team: Team,
    limit: int = 5,
    days: int = 7,
    compare: bool = True,
    *,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
) -> list[dict]:
    response = run_stats_table_query(
        team,
        WebStatsBreakdown.PAGE,
        limit,
        _digest_date_range_filter(days),
        compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )

    return top_pages_from_rows(response.results)


def top_pages_from_rows(rows: Iterable[Sequence]) -> list[dict]:
    return [
        {
            "host": "",
            "path": row[0] or "",
            "visitors": row[1][0],
            "change": compute_week_over_week_change(row[1][0], row[1][1], higher_is_better=True),
        }
        for row in rows
    ]


def get_top_sources(
    team: Team,
    limit: int = 5,
    days: int = 7,
    compare: bool = True,
    *,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
) -> list[dict]:
    response = run_stats_table_query(
        team,
        WebStatsBreakdown.INITIAL_REFERRING_DOMAIN,
        limit,
        _digest_date_range_filter(days),
        compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )

    return top_sources_from_rows(response.results)


def top_sources_from_rows(rows: Iterable[Sequence]) -> list[dict]:
    return [
        {
            "name": row[0] or "",
            "visitors": row[1][0],
            "change": compute_week_over_week_change(row[1][0], row[1][1], higher_is_better=True),
        }
        for row in rows
        if row[0]
    ]


def get_goals_for_team(
    team: Team,
    limit: int = 5,
    days: int = 7,
    compare: bool = True,
    *,
    date_range: DateRange | None = None,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
) -> list[dict]:
    tag_queries(product=ProductKey.WEB_ANALYTICS, team_id=team.pk, name="weekly_digest:goals")

    try:
        query = WebGoalsQuery(
            dateRange=date_range or _digest_date_range_filter(days),
            compareFilter=CompareFilter(compare=compare),
            properties=[],
        )
        runner = WebGoalsQueryRunner(
            team=team, query=query, bypass_warehouse_access_control=bypass_warehouse_access_control
        )
        response = _require_digest_response(runner.run(execution_mode=execution_mode, user=user))
    except NoActionsError:
        return []

    results = []
    for row in response.results[:limit]:
        name, _converting_users, (total_current, total_prev), _conversion_rate = row
        results.append(
            {
                "name": name,
                "conversions": total_current or 0,
                "change": compute_week_over_week_change(
                    total_current or 0,
                    total_prev,
                    higher_is_better=True,
                ),
            }
        )
    return results


def digest_period(team: Team, days: int, now: datetime | None = None) -> QueryDateRange:
    return QueryDateRange(
        date_range=_digest_date_range_filter(days),
        team=team,
        timezone_info=team.timezone_info,
        interval=None,
        now=(now or datetime.now()).astimezone(team.timezone_info),
    )


def explicit_date_range(period: QueryDateRange) -> DateRange:
    return DateRange(date_from=period.date_from_str, date_to=period.date_to_str, explicitDate=True)


def _has_sessions_in_range(team: Team, date_from: datetime, date_to: datetime) -> bool:
    tag_queries(product=ProductKey.WEB_ANALYTICS, team_id=team.pk, name="weekly_digest:session_probe")
    # The sessions tables keep only UUIDv7 session IDs, so events with other IDs never become session rows.
    query = parse_select(
        "SELECT 1 FROM events WHERE timestamp >= {date_from} AND timestamp < {date_to} "
        "AND bitAnd(bitShiftRight(events.$session_id_uuid, 76), 15) = 7 LIMIT 1",
        placeholders={
            "date_from": ast.Constant(value=date_from),
            "date_to": ast.Constant(value=date_to),
        },
    )
    response = execute_hogql_query(query_type="web_analytics_digest_session_probe", query=query, team=team)
    return bool(response.results)


def _zero_traffic_status(team: Team, date_from: datetime, date_to: datetime) -> DigestDataStatus:
    try:
        has_sessions = _has_sessions_in_range(team, date_from, date_to)
    except Exception as e:
        # The status only explains a zero, so a failed check must not discard metrics that loaded.
        logger.warning("WA digest could not check for sessions", team_id=team.id, error=str(e))
        capture_exception(e, {"team_id": team.id})
        return DigestDataStatus.UNKNOWN
    if has_sessions:
        # A plain zero reads as "no traffic", but the project has sessions that the web definition excludes.
        return DigestDataStatus.NO_WEB_SESSIONS
    return DigestDataStatus.NO_SESSIONS


def get_digest_metadata(team: Team, overview: dict, days: int = 7, *, probe_sessions: bool = True) -> dict:
    date_range = digest_period(team, days)
    date_from = overview.get("date_from", date_range.date_from())
    date_to = overview.get("date_to", date_range.date_to())
    if overview["sessions"]["current"] or overview["pageviews"]["current"]:
        data_status = DigestDataStatus.OK
    elif probe_sessions:
        data_status = _zero_traffic_status(team, date_from, date_to)
    else:
        data_status = DigestDataStatus.UNKNOWN

    filter_test_accounts = _filter_test_accounts(team)
    return {
        "data_status": data_status.value,
        "date_from": date_from,
        "date_to": date_to,
        "timezone": team.timezone,
        "filter_test_accounts": filter_test_accounts,
        "notes": _digest_notes(filter_test_accounts),
    }


def build_team_digest(
    team: Team,
    days: int = 7,
    compare: bool = True,
    *,
    execution_mode: ExecutionMode = DEFAULT_DIGEST_EXECUTION_MODE,
    user: User | None = None,
    bypass_warehouse_access_control: bool = False,
    probe_sessions: bool = True,
) -> dict:
    overview = get_overview_for_team(
        team,
        days=days,
        compare=compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )
    top_pages = get_top_pages(
        team,
        days=days,
        compare=compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )
    top_sources = get_top_sources(
        team,
        days=days,
        compare=compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )
    goals = get_goals_for_team(
        team,
        days=days,
        compare=compare,
        execution_mode=execution_mode,
        user=user,
        bypass_warehouse_access_control=bypass_warehouse_access_control,
    )

    return assemble_team_digest(
        team,
        overview,
        top_pages=top_pages,
        top_sources=top_sources,
        goals=goals,
        days=days,
        probe_sessions=probe_sessions,
    )


def assemble_team_digest(
    team: Team,
    overview: dict,
    *,
    top_pages: list[dict],
    top_sources: list[dict],
    goals: list[dict],
    days: int,
    probe_sessions: bool,
) -> dict:
    return {
        "team": team,
        **overview,
        "top_pages": top_pages,
        "top_sources": top_sources,
        "goals": goals,
        "metadata": get_digest_metadata(team, overview, days=days, probe_sessions=probe_sessions),
        "dashboard_url": _dashboard_url(team),
    }


def _dashboard_url(team: Team) -> str:
    return f"{settings.SITE_URL}/project/{team.pk}/web?utm_source=web_analytics_weekly_digest&utm_medium=email"


def build_zero_traffic_digest(team: Team, days: int = 7) -> dict:
    date_range = digest_period(team, days)
    return assemble_team_digest(
        team,
        {**_default_overview(), **_period(team, date_range.date_from_str, date_range.date_to_str)},
        top_pages=[],
        top_sources=[],
        goals=get_goals_for_team(team, days=days, bypass_warehouse_access_control=True),
        days=days,
        probe_sessions=False,
    )


def get_visitor_counts(team_ids: Collection[int]) -> dict[int, int]:
    team_ids_by_schema: dict[bool, list[int]] = {}
    for team_id in team_ids:
        team_ids_by_schema.setdefault(use_new_events_schema(team_id), []).append(team_id)
    counts: dict[int, int] = {}
    for new_schema, schema_team_ids in team_ids_by_schema.items():
        counts.update(_visitor_counts_from_table(schema_team_ids, new_schema))
    return counts


VISITOR_COUNTS_SQL = """
SELECT team_id, uniqIf(distinct_id, timestamp >= %(ranking_since)s)
FROM {events_table}
WHERE team_id IN %(team_ids)s
  AND event IN ('$pageview', '$screen')
  AND timestamp >= %(traffic_since)s
GROUP BY team_id
"""


FILTERED_VISITOR_COUNT_QUERY = """
SELECT uniq(distinct_id)
FROM events
WHERE event IN ('$pageview', '$screen')
  AND timestamp >= {since}
  AND {filters}
"""


def get_filtered_visitor_count(team: Team) -> int:
    with tags_context(
        product=Product.WEB_ANALYTICS,
        feature=Feature.DIGEST,
        name="weekly_digest:filtered_visitor_count",
        team_id=team.pk,
    ):
        response = execute_hogql_query(
            query=FILTERED_VISITOR_COUNT_QUERY,
            team=team,
            placeholders={"since": ast.Constant(value=timezone.now() - timedelta(days=VISITOR_RANKING_DAYS))},
            filters=HogQLFilters(filterTestAccounts=True),
            workload=Workload.OFFLINE,
        )
    return int(response.results[0][0] or 0) if response.results else 0


def _visitor_counts_from_table(team_ids: list[int], new_schema: bool) -> dict[int, int]:
    now = timezone.now()
    with tags_context(
        product=Product.WEB_ANALYTICS, feature=Feature.DIGEST, name="weekly_digest:visitor_counts", team_id=None
    ):
        rows = sync_execute(
            VISITOR_COUNTS_SQL.format(events_table=events_read_table(new_schema)),
            {
                "team_ids": team_ids,
                "ranking_since": now - timedelta(days=VISITOR_RANKING_DAYS),
                "traffic_since": now - timedelta(days=TRAFFIC_LOOKBACK_DAYS),
            },
            workload=Workload.OFFLINE,
            team_id=team_ids[0],
            settings={
                **events_read_settings(new_schema),
                "max_execution_time": VISITOR_COUNTS_MAX_EXECUTION_TIME_SECONDS,
            },
        )
    return dict(rows)


@frozen(frozen=False)
class CapacityRetryBudget:
    seconds_left: float

    def take(self, seconds: float) -> bool:
        if seconds > self.seconds_left:
            return False
        self.seconds_left -= seconds
        return True


T = TypeVar("T")


def with_capacity_retry(run: Callable[[], T], budget: CapacityRetryBudget | None) -> T:
    attempt = 0
    while True:
        try:
            return run()
        except ClickHouseAtCapacity as e:
            attempt += 1
            delay = e.wait * attempt
            if budget is None or attempt > MAX_CAPACITY_RETRIES or not budget.take(delay):
                raise
            logger.info("WA digest query hit ClickHouse capacity, retrying", attempt=attempt, delay=delay)
            time.sleep(delay)


@frozen
class TeamDigestBuild:
    digests: dict[int, dict]
    failed_teams: list[Team]


def ranking_visitor_counts(
    teams: Iterable[Team], visitor_counts: dict[int, int], retry_budget: CapacityRetryBudget | None
) -> dict[int, int]:
    ranked = dict(visitor_counts)
    for team in teams:
        if not (_filter_test_accounts(team) and team.test_account_filters and visitor_counts.get(team.id, 0) > 0):
            continue
        try:
            ranked[team.id] = with_capacity_retry(partial(get_filtered_visitor_count, team), retry_budget)
        except Exception as e:
            logger.warning(
                "wa digest filtered visitor count failed, ranking by all visitors", team_id=team.id, error=str(e)
            )
            capture_exception(e, {"team_id": team.id})
    return ranked


def build_team_digests(
    teams: Iterable[Team],
    *,
    zero_traffic_team_ids: Collection[int] = frozenset(),
    probe_sessions: bool = True,
    retry_budget: CapacityRetryBudget | None = None,
    build_with_traffic: Callable[[Team], dict] | None = None,
) -> TeamDigestBuild:
    if build_with_traffic is None:
        # The scheduled digest has no acting user, and it emits team-wide aggregates that recipients
        # only receive for projects they can access. Without the bypass, a test-account or action
        # filter that reads a warehouse join fails closed and the team section is lost.
        build_with_traffic = partial(
            build_team_digest, bypass_warehouse_access_control=True, probe_sessions=probe_sessions
        )
    digests: dict[int, dict] = {}
    failed_teams: list[Team] = []
    for team in teams:
        build = partial(build_zero_traffic_digest if team.id in zero_traffic_team_ids else build_with_traffic, team)
        try:
            digests[team.id] = with_capacity_retry(build, retry_budget)
        except Exception as e:
            logger.warning("WA digest could not build a team section", team_id=team.id, error=str(e))
            capture_exception(e, {"team_id": team.id})
            failed_teams.append(team)
    if failed_teams and not digests:
        raise RuntimeError("WA digest: no team section could be built")
    return TeamDigestBuild(digests=digests, failed_teams=failed_teams)


def needs_project_selection(user: User, *, org_team_ids: Collection[int]) -> bool:
    return needs_digest_selection(user, DIGEST_PROJECT_SETTING_KEY, org_team_ids)


def choose_project_for_user(
    user: User,
    visitor_counts: dict[int, int],
    *,
    visit_days: Mapping[int, int],
    org_team_ids: Collection[int],
) -> int | None:
    """For users who have no WA digest project enabled in this organization, choose the project they opened web analytics in on the most days, then the one with the most visitors.

    The choice is applied to the loaded user only. `save_project_selection` stores it.
    """
    team_id = pick_digest_project(
        user,
        {team_id: (visit_days.get(team_id, 0), visitors) for team_id, visitors in visitor_counts.items()},
        DIGEST_PROJECT_SETTING_KEY,
        sort_key=lambda ranking: ranking,
        org_team_ids=org_team_ids,
    )
    if team_id is not None:
        apply_digest_selection(user, DIGEST_PROJECT_SETTING_KEY, team_id)
    return team_id


def save_project_selection(user: User, team_id: int, *, org_team_ids: Collection[int]) -> bool:
    return save_digest_selection(user, DIGEST_PROJECT_SETTING_KEY, team_id, org_team_ids)
