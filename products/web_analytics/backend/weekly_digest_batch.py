import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict
from enum import StrEnum
from functools import partial
from itertools import batched
from typing import Any

import structlog

from posthog.schema import (
    BounceRatePageViewMode,
    MaterializationMode,
    PersonsOnEventsMode,
    PropertyGroupsMode,
    SessionsV2JoinMode,
    SessionTableVersion,
    WebOverviewItem,
)

from posthog.hogql.constants import MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY, HogQLGlobalSettings
from posthog.hogql.database.schema.sessions_v1 import DEFAULT_BOUNCE_RATE_DURATION_SECONDS
from posthog.hogql.database.schema.util.where_clause_extractor import SESSION_BUFFER_DAYS

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.execute import KillSwitchLevel, get_team_kill_switch_level
from posthog.clickhouse.kafka_engine import json_extract_trim_quotes
from posthog.clickhouse.materialized_columns import MaterializedColumn, get_materialized_column_for_property
from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.clickhouse.workload import Workload
from posthog.dataclasses import frozen
from posthog.errors import (
    CH_TRANSIENT_ERRORS,
    ClickHouseAtCapacity,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.exceptions_capture import capture_exception
from posthog.models import Team

from products.access_control.backend.facade.api import team_has_property_access_rules
from products.web_analytics.backend import weekly_digest
from products.web_analytics.backend.hogql_queries.first_pageview_flag import first_pageview_attribution_enabled
from products.web_analytics.backend.hogql_queries.web_dimensional_read import reads_dimensional
from products.web_analytics.backend.hogql_queries.web_lazy_precompute_common import is_team_above_volume_floor
from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner, to_data

logger = structlog.get_logger(__name__)

BATCH_MAX_TEAMS = 500
TOP_ROWS = 5
TRANSIENT_ATTEMPTS = 3
TRANSIENT_BACKOFF_SECONDS = 10
MAX_EXECUTION_TIME_SECONDS = 300
MAX_QUERIES_PER_CHUNK = 15
MAX_QUERY_SECONDS_PER_BUILD = 20 * 60

_QUERY_SETTINGS = HogQLGlobalSettings(
    max_execution_time=MAX_EXECUTION_TIME_SECONDS,
    max_bytes_before_external_group_by=MAX_BYTES_BEFORE_EXTERNAL_GROUP_BY,
).model_dump(exclude_none=True)

_SPLIT_ERRORS = (
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
    ClickHouseEstimatedQueryExecutionTimeTooLong,
)


class Ineligibility(StrEnum):
    ABOVE_VOLUME_FLOOR = "above_volume_floor"
    DIMENSIONAL_READS = "dimensional_reads"
    TEST_ACCOUNT_FILTERS = "test_account_filters"
    HOGQL_MODIFIERS = "hogql_modifiers"
    NO_JOIN_ROLLOUT_OFF = "no_join_rollout_off"
    FIRST_PAGEVIEW_ATTRIBUTION = "first_pageview_attribution"
    PROPERTY_ACCESS_RULES = "property_access_rules"
    TEAM_KILL_SWITCH = "team_kill_switch"


_SQL_SHAPING_MODIFIERS: dict[str, frozenset[Any]] = {
    "bounceRatePageViewMode": frozenset({BounceRatePageViewMode.COUNT_PAGEVIEWS}),
    "convertToProjectTimezone": frozenset({True}),
    "materializationMode": frozenset({MaterializationMode.LEGACY_NULL_AS_NULL}),
    "personsOnEventsMode": frozenset(
        {
            PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
            PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
        }
    ),
    "sessionTableVersion": frozenset({SessionTableVersion.AUTO, SessionTableVersion.V2}),
    "sessionsV2JoinMode": frozenset({SessionsV2JoinMode.UUID}),
    "useNewEventsSchema": frozenset({False}),
}
_STORED_MODIFIERS_WITHOUT_EFFECT = frozenset({"customBotDefinitions", "customChannelTypeRules"})


def _overview_runner(team: Team, days: int) -> WebOverviewQueryRunner:
    return WebOverviewQueryRunner(team=team, query=weekly_digest.overview_query(team, days))


def _pathname_column() -> MaterializedColumn | None:
    return get_materialized_column_for_property("events", "properties", "$pathname")


def _modifiers_supported(team: Team, runner: WebOverviewQueryRunner) -> bool:
    modifiers = runner.modifiers
    if any(getattr(modifiers, key) not in allowed for key, allowed in _SQL_SHAPING_MODIFIERS.items()):
        return False
    if modifiers.propertyGroupsMode in (PropertyGroupsMode.ENABLED, PropertyGroupsMode.OPTIMIZED) and (
        _pathname_column() is None
    ):
        return False
    stored = team.modifiers if isinstance(team.modifiers, dict) else {}
    return all(
        key in _SQL_SHAPING_MODIFIERS or key in _STORED_MODIFIERS_WITHOUT_EFFECT
        for key, value in stored.items()
        if value is not None
    )


def _protection_ineligibility(team: Team, runner: WebOverviewQueryRunner) -> Ineligibility | None:
    if get_team_kill_switch_level(team.pk) != KillSwitchLevel.OFF:
        return Ineligibility.TEAM_KILL_SWITCH
    if team_has_property_access_rules(team_id=team.pk):
        return Ineligibility.PROPERTY_ACCESS_RULES
    if runner._test_account_filters:
        return Ineligibility.TEST_ACCOUNT_FILTERS
    return None


def batch_eligibility(team: Team, days: int = 7) -> Ineligibility | None:
    if is_team_above_volume_floor(team.pk):
        return Ineligibility.ABOVE_VOLUME_FLOOR
    runner = _overview_runner(team, days)
    if reason := _protection_ineligibility(team, runner):
        return reason
    if reads_dimensional(runner):
        return Ineligibility.DIMENSIONAL_READS
    if not _modifiers_supported(team, runner):
        return Ineligibility.HOGQL_MODIFIERS
    if not runner.should_skip_session_join:
        return Ineligibility.NO_JOIN_ROLLOUT_OFF
    if first_pageview_attribution_enabled(team):
        return Ineligibility.FIRST_PAGEVIEW_ATTRIBUTION
    return None


@frozen
class _Window:
    timezone: str
    current_from: str
    current_to: str
    previous_from: str
    previous_to: str


def _window(team: Team, days: int) -> _Window:
    runner = _overview_runner(team, days)
    current = runner.query_date_range
    previous = runner.query_compare_to_date_range
    if previous is None:
        raise ValueError("The digest overview query always compares with the previous period")
    return _Window(
        timezone=team.timezone,
        current_from=current.date_from_str,
        current_to=current.date_to_str,
        previous_from=previous.date_from_str,
        previous_to=previous.date_to_str,
    )


def _pathname_expr() -> str:
    column = _pathname_column()
    if column is None:
        return json_extract_trim_quotes("events.properties", "'$pathname'")
    if column.is_nullable:
        return f"events.`{column.name}`"
    return f"nullIf(nullIf(events.`{column.name}`, ''), 'null')"


def _bound(period: str, edge: str) -> str:
    return f"assumeNotNull(toDateTime(%({period}_{edge})s, %(timezone)s))"


def _between(column: str, period: str) -> str:
    return f"and(greaterOrEquals({column}, {_bound(period, 'from')}), lessOrEquals({column}, {_bound(period, 'to')}))"


def _null_safe_between(column: str, period: str) -> str:
    return (
        f"and(ifNull(greaterOrEquals({column}, {_bound(period, 'from')}), 0), "
        f"ifNull(lessOrEquals({column}, {_bound(period, 'to')}), 0))"
    )


_EVENT_TIME = "toTimeZone(events.timestamp, %(timezone)s)"
_IN_EITHER_PERIOD = f"or({_between(_EVENT_TIME, 'current')}, {_between(_EVENT_TIME, 'previous')})"
_WEB_EVENT = "or(equals(events.event, '$pageview'), equals(events.event, '$screen'))"
_PERSON_ID = "if(not(empty(overrides.distinct_id)), overrides.person_id, events.person_id)"
_IS_UUID_V7 = "ifNull(equals(bitAnd(bitShiftRight(events.`$session_id_uuid`, 76), 15), 7), 0)"
_SESSION_START = "fromUnixTimestamp(intDiv(toUInt64(bitShiftRight(raw_sessions.session_id_v7, 80)), 1000))"
_SESSION_ID = (
    "toString(reinterpretAsUUID(bitOr(bitShiftLeft(raw_sessions.session_id_v7, 64), "
    "bitShiftRight(raw_sessions.session_id_v7, 64))))"
)
_SESSION_DURATION = (
    "dateDiff('second', min(toTimeZone(raw_sessions.min_timestamp, %(timezone)s)), "
    "max(toTimeZone(raw_sessions.max_timestamp, %(timezone)s)))"
)


def _session_window(period: str) -> str:
    return (
        f"and(greaterOrEquals({_SESSION_START}, minus({_bound(period, 'from')}, toIntervalDay({SESSION_BUFFER_DAYS}))), "
        f"lessOrEquals({_SESSION_START}, plus({_bound(period, 'to')}, toIntervalDay({SESSION_BUFFER_DAYS}))))"
    )


_SESSIONS_IN_WINDOWS = (
    f"in(raw_sessions.team_id, %(team_ids)s) AND or({_session_window('current')}, {_session_window('previous')})"
)
_OVERRIDES_JOIN = """
    LEFT OUTER JOIN (
        SELECT
            person_distinct_id_overrides.team_id AS team_id,
            person_distinct_id_overrides.distinct_id AS distinct_id,
            argMax(person_distinct_id_overrides.person_id, person_distinct_id_overrides.version) AS person_id
        FROM person_distinct_id_overrides
        WHERE in(person_distinct_id_overrides.team_id, %(team_ids)s)
        GROUP BY person_distinct_id_overrides.team_id, person_distinct_id_overrides.distinct_id
        HAVING equals(argMax(person_distinct_id_overrides.is_deleted, person_distinct_id_overrides.version), 0)
    ) AS overrides ON equals(events.team_id, overrides.team_id) AND equals(events.distinct_id, overrides.distinct_id)
"""

_OVERVIEW_EVENTS_SQL = f"""
SELECT
    events.team_id,
    uniqIf({_PERSON_ID}, {_between(_EVENT_TIME, "current")}),
    uniqIf({_PERSON_ID}, {_between(_EVENT_TIME, "previous")}),
    countIf({_between(_EVENT_TIME, "current")}),
    countIf({_between(_EVENT_TIME, "previous")})
FROM events
{_OVERRIDES_JOIN}
WHERE in(events.team_id, %(team_ids)s)
    AND isNotNull(events.`$session_id_uuid`)
    AND {_WEB_EVENT}
    AND {_IN_EITHER_PERIOD}
GROUP BY events.team_id
"""

_OVERVIEW_SESSIONS_SQL = f"""
SELECT
    team_id,
    uniqIf(session_id, {_between("start_timestamp", "current")}),
    uniqIf(session_id, {_between("start_timestamp", "previous")}),
    avgIf(session_duration, {_between("start_timestamp", "current")}),
    avgIf(session_duration, {_between("start_timestamp", "previous")}),
    avgIf(is_bounce, {_between("start_timestamp", "current")}),
    avgIf(is_bounce, {_between("start_timestamp", "previous")})
FROM (
    SELECT
        raw_sessions.team_id AS team_id,
        {_SESSION_ID} AS session_id,
        min(toTimeZone(raw_sessions.min_timestamp, %(timezone)s)) AS start_timestamp,
        {_SESSION_DURATION} AS session_duration,
        if(equals(uniqMerge(raw_sessions.pageview_uniq), 0), NULL, not(or(
            greater(uniqMerge(raw_sessions.pageview_uniq), 1),
            greater(uniqMerge(raw_sessions.autocapture_uniq), 0),
            greaterOrEquals({_SESSION_DURATION}, {DEFAULT_BOUNCE_RATE_DURATION_SECONDS})
        ))) AS is_bounce,
        uniqMerge(raw_sessions.pageview_uniq) AS pageview_count,
        uniqMerge(raw_sessions.screen_uniq) AS screen_count
    FROM raw_sessions
    WHERE {_SESSIONS_IN_WINDOWS}
    GROUP BY raw_sessions.team_id, raw_sessions.session_id_v7
)
WHERE or({_between("start_timestamp", "current")}, {_between("start_timestamp", "previous")})
    AND or(greater(pageview_count, 0), greater(screen_count, 0))
GROUP BY team_id
"""


def _top_rows_sql(
    *,
    breakdown: str,
    session_id: str,
    start_timestamp: str,
    sessions_join: str,
    having: str,
    between: Callable[[str, str], str],
) -> str:
    current_start = between("start_timestamp", "current")
    previous_start = between("start_timestamp", "previous")
    return f"""
SELECT
    team_id,
    breakdown_value,
    tuple(
        uniqIf(filtered_person_id, {current_start}),
        uniqIf(filtered_person_id, {previous_start})
    ) AS visitors,
    tuple(
        sumIf(filtered_pageview_count, {current_start}),
        sumIf(filtered_pageview_count, {previous_start})
    ) AS views
FROM (
    SELECT
        events.team_id AS team_id,
        any({_PERSON_ID}) AS filtered_person_id,
        count() AS filtered_pageview_count,
        {breakdown} AS breakdown_value,
        {session_id} AS session_id,
        {start_timestamp} AS start_timestamp
    FROM events
    {sessions_join}
    {_OVERRIDES_JOIN}
    WHERE in(events.team_id, %(team_ids)s) AND {_IN_EITHER_PERIOD} AND {_WEB_EVENT}
    GROUP BY team_id, session_id, breakdown_value
)
GROUP BY team_id, breakdown_value
{having}
ORDER BY team_id ASC, visitors DESC, views DESC, breakdown_value ASC
LIMIT {TOP_ROWS} BY team_id
"""


def _top_pages_sql() -> str:
    return _top_rows_sql(
        breakdown=_pathname_expr(),
        session_id=f"if({_IS_UUID_V7}, events.`$session_id`, NULL)",
        start_timestamp=(
            f"any(if({_IS_UUID_V7}, fromUnixTimestamp(intDiv(accurateCastOrNull("
            "bitShiftRight(events.`$session_id_uuid`, 80), 'Int64'), 1000)), NULL))"
        ),
        sessions_join="",
        having="HAVING isNotNull(breakdown_value)",
        between=_null_safe_between,
    )


_SESSIONS_JOIN = f"""
    LEFT JOIN (
        SELECT
            raw_sessions.team_id AS team_id,
            nullIf(nullIf(argMinMerge(raw_sessions.initial_referring_domain), 'null'), '') AS entry_referring_domain,
            {_SESSION_ID} AS session_id,
            min(toTimeZone(raw_sessions.min_timestamp, %(timezone)s)) AS start_timestamp,
            raw_sessions.session_id_v7 AS session_id_v7
        FROM raw_sessions
        WHERE {_SESSIONS_IN_WINDOWS}
        GROUP BY raw_sessions.team_id, raw_sessions.session_id_v7
    ) AS sessions ON equals(events.team_id, sessions.team_id)
        AND equals(events.`$session_id_uuid`, sessions.session_id_v7)
"""
_TOP_SOURCES_SQL = _top_rows_sql(
    breakdown="sessions.entry_referring_domain",
    session_id="sessions.session_id",
    start_timestamp="min(sessions.start_timestamp)",
    sessions_join=_SESSIONS_JOIN,
    having="",
    between=_between,
)


@frozen
class _ChunkRows:
    overview_events: dict[int, Sequence]
    overview_sessions: dict[int, Sequence]
    top_pages: dict[int, list[Sequence]]
    top_sources: dict[int, list[Sequence]]


def _execute(name: str, sql: str, params: dict) -> list:
    with tags_context(
        product=Product.WEB_ANALYTICS, feature=Feature.DIGEST, name=f"weekly_digest:batch_{name}", team_id=None
    ):
        return sync_execute(sql, params, workload=Workload.OFFLINE, settings=_QUERY_SETTINGS)


def _by_team(rows: list) -> dict[int, list[Sequence]]:
    grouped: dict[int, list[Sequence]] = defaultdict(list)
    for team_id, *values in rows:
        grouped[team_id].append(values)
    return grouped


def _query_chunk(window: _Window, team_ids: list[int]) -> _ChunkRows:
    params = {"team_ids": team_ids, **asdict(window)}
    return _ChunkRows(
        overview_events={row[0]: row[1:] for row in _execute("overview_events", _OVERVIEW_EVENTS_SQL, params)},
        overview_sessions={row[0]: row[1:] for row in _execute("overview_sessions", _OVERVIEW_SESSIONS_SQL, params)},
        top_pages=_by_team(_execute("top_pages", _top_pages_sql(), params)),
        top_sources=_by_team(_execute("top_sources", _TOP_SOURCES_SQL, params)),
    )


@frozen(frozen=False)
class _QueryBudget:
    queries_left: int
    deadline: float


def _query_with_recovery(
    window: _Window,
    teams: list[Team],
    retry_budget: weekly_digest.CapacityRetryBudget | None,
    query_budget: _QueryBudget,
) -> tuple[list[tuple[Team, _ChunkRows]], list[Team]]:
    team_ids = [team.pk for team in teams]
    for attempt in range(1, TRANSIENT_ATTEMPTS + 1):
        if query_budget.queries_left <= 0:
            logger.warning("WA digest batch is out of query attempts for its chunk", teams=len(teams))
            return [], teams
        if time.monotonic() >= query_budget.deadline:
            logger.warning("WA digest batch is out of query time", teams=len(teams))
            return [], teams
        query_budget.queries_left -= 1
        try:
            rows = weekly_digest.with_capacity_retry(lambda: _query_chunk(window, team_ids), retry_budget)
            return [(team, rows) for team in teams], []
        except ClickHouseAtCapacity as e:
            logger.warning("WA digest batch is over its capacity retry budget", teams=len(teams), error=str(e))
            return [], teams
        except CH_TRANSIENT_ERRORS as e:
            logger.warning("WA digest batch hit a transient error", attempt=attempt, teams=len(teams), error=str(e))
            if attempt < TRANSIENT_ATTEMPTS:
                time.sleep(TRANSIENT_BACKOFF_SECONDS * attempt)
        except _SPLIT_ERRORS as e:
            if len(teams) == 1:
                logger.warning("WA digest batch failed for a single team", team_id=teams[0].pk, error=str(e))
                return [], teams
            half = len(teams) // 2
            first_rows, first_fallback = _query_with_recovery(window, teams[:half], retry_budget, query_budget)
            second_rows, second_fallback = _query_with_recovery(window, teams[half:], retry_budget, query_budget)
            return first_rows + second_rows, first_fallback + second_fallback
        except Exception as e:
            capture_exception(e, {"team_ids": team_ids})
            return [], teams
    return [], teams


_NO_EVENTS = (0, 0, 0, 0)
_NO_SESSIONS = (0, 0, None, None, None, None)


def _overview_items(events: Sequence, sessions: Sequence) -> list[WebOverviewItem]:
    visitors, previous_visitors, views, previous_views = events
    sessions_count, previous_sessions, duration, previous_duration, bounce, previous_bounce = sessions
    return [
        WebOverviewItem(**to_data("visitors", "unit", visitors, previous_visitors)),
        WebOverviewItem(**to_data("views", "unit", views, previous_views)),
        WebOverviewItem(**to_data("sessions", "unit", sessions_count, previous_sessions)),
        WebOverviewItem(**to_data("session duration", "duration_s", duration, previous_duration)),
        WebOverviewItem(**to_data("bounce rate", "percentage", bounce, previous_bounce, is_increase_bad=True)),
    ]


def _assemble(team: Team, window: _Window, rows: _ChunkRows, days: int) -> dict:
    overview = weekly_digest.overview_from_items(
        team,
        _overview_items(
            rows.overview_events.get(team.pk, _NO_EVENTS), rows.overview_sessions.get(team.pk, _NO_SESSIONS)
        ),
        date_from=window.current_from,
        date_to=window.current_to,
        compare=True,
    )
    return weekly_digest.assemble_team_digest(
        team,
        overview,
        top_pages=weekly_digest.top_pages_from_rows(rows.top_pages.get(team.pk, [])),
        top_sources=weekly_digest.top_sources_from_rows(rows.top_sources.get(team.pk, [])),
        goals=weekly_digest.get_goals_for_team(team, days=days, bypass_warehouse_access_control=True),
        days=days,
        probe_sessions=False,
    )


@frozen
class BatchDigestBuild:
    digests: dict[int, dict]
    fallback_teams: list[Team]
    failed_teams: list[Team]


def build_team_digests_batched(
    teams: Sequence[Team], *, days: int = 7, retry_budget: weekly_digest.CapacityRetryBudget | None = None
) -> BatchDigestBuild:
    digests: dict[int, dict] = {}
    fallback_teams: list[Team] = []
    failed_teams: list[Team] = []
    teams_by_window: dict[_Window, list[Team]] = defaultdict(list)
    for team in teams:
        try:
            reason = _protection_ineligibility(team, _overview_runner(team, days))
        except Exception as e:
            logger.warning("WA digest batch could not recheck a team's protections", team_id=team.pk, error=str(e))
            capture_exception(e, {"team_id": team.pk})
            fallback_teams.append(team)
            continue
        if reason is not None:
            fallback_teams.append(team)
            continue
        teams_by_window[_window(team, days)].append(team)

    deadline = time.monotonic() + MAX_QUERY_SECONDS_PER_BUILD
    for window, window_teams in teams_by_window.items():
        for chunk in batched(window_teams, BATCH_MAX_TEAMS, strict=False):
            queried, chunk_fallback = _query_with_recovery(
                window,
                list(chunk),
                retry_budget,
                _QueryBudget(queries_left=MAX_QUERIES_PER_CHUNK, deadline=deadline),
            )
            fallback_teams.extend(chunk_fallback)
            for team, rows in queried:
                try:
                    digests[team.pk] = weekly_digest.with_capacity_retry(
                        partial(_assemble, team, window, rows, days), retry_budget
                    )
                except Exception as e:
                    logger.warning("WA digest batch could not build a team section", team_id=team.pk, error=str(e))
                    capture_exception(e, {"team_id": team.pk})
                    failed_teams.append(team)
    return BatchDigestBuild(digests=digests, fallback_teams=fallback_teams, failed_teams=failed_teams)
