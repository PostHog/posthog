import re
import json
import hashlib
import dataclasses
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from django.core.cache import cache
from django.db.models import QuerySet
from django.utils import timezone

from posthog.schema import AnyPropertyFilterDiscriminated, DateRange, EventPropertyFilter

from posthog.hogql import ast
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import BaseHogQLError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.property_access_types import RestrictedProperty
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import clone_expr

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.hogql_queries.utils.caller_context import map_in_caller_context
from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models.instance_setting import get_instance_setting
from posthog.models.person import Person
from posthog.models.person.util import get_persons_mapped_by_distinct_id
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.personhog_client.caller_tag import personhog_caller_tag
from posthog.utils import generate_cache_key

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    split_restricted_property_names,
)
from products.access_control.backend.facade.property_access import restriction_fingerprint
from products.mcp_analytics.backend import intent_generation, mcp_harness
from products.mcp_analytics.backend.constants import MAX_SNAPSHOT_CLUSTERS, MCP_TOOL_CALL_EVENT
from products.mcp_analytics.backend.custom_harnesses import custom_harness_rules
from products.mcp_analytics.backend.facade import contracts, enums
from products.mcp_analytics.backend.facade.contracts import CustomHarnessRule
from products.mcp_analytics.backend.hogql_queries.base import missing_capability_report_expr, shared_filter_exprs
from products.mcp_analytics.backend.models import MCPAnalyticsSubmission, MCPIntentClusterSnapshot, MCPSession

# How long a snapshot may sit in COMPUTING before we assume the run died and
# auto-recover. Must exceed the compute activity's schedule_to_close budget
# (1300s, covering queue wait + both attempts — see intent_clustering
# constants); past that, nothing can still legitimately write a final status,
# so the row is a dead run whose worker never reached _mark_error.
STALE_COMPUTING_THRESHOLD = timedelta(minutes=25)

_MCP_TOOL_CALLS_SQL = """
SELECT
    uuid AS event_id,
    timestamp,
    toString(properties.$mcp_tool_name) AS tool_name,
    toString(properties.$mcp_intent) AS intent,
    toString(properties.$mcp_is_error) AS is_error_raw,
    toString(properties.$mcp_error_message) AS error_message,
    toString(properties.$mcp_duration_ms) AS duration_ms_raw,
    JSONExtractRaw(properties, '$mcp_parameters') AS parameters,
    JSONExtractRaw(properties, '$mcp_response') AS response,
    toString(properties.$mcp_error_type) AS error_type,
    toString(properties.$mcp_error_status) AS error_status,
    toString(properties.$mcp_exec_verb) AS exec_verb,
    toString(properties.$mcp_exec_target_tool) AS exec_target_tool,
    JSONExtractRaw(properties, '$mcp_input_keys') AS input_keys,
    toString(properties.$mcp_error_code) AS error_code,
    toString(properties.$mcp_error_field) AS error_field,
    toString(properties.$mcp_llm_model) AS llm_model
FROM events
WHERE event = {event}
    AND timestamp >= {date_from}
    AND {date_to_bound}
    AND $session_id = {session_id}
    AND {shared_filters}
ORDER BY timestamp ASC, event_id ASC
LIMIT {limit}
OFFSET {offset}
"""


def list_submissions(team: Team, kind: enums.SubmissionKind) -> QuerySet[MCPAnalyticsSubmission]:
    return MCPAnalyticsSubmission.objects.filter(team=team, kind=kind).order_by("-created_at")


def shared_filters_expr(
    team: Team,
    properties: list[AnyPropertyFilterDiscriminated] | None,
    filter_test_accounts: bool,
) -> ast.Expr:
    """The MCP analytics tabs' shared property filters as one event-level HogQL expression.

    The raw SQL here ANDs a single placeholder into its WHERE, so the runners' list form is folded
    into one expression, with ``true`` when nothing is selected.
    """
    exprs = shared_filter_exprs(team, properties, filter_test_accounts)
    return ast.And(exprs=exprs) if exprs else ast.Constant(value=True)


def _filters_cache_fragment(
    team: Team, properties: list[AnyPropertyFilterDiscriminated] | None, filter_test_accounts: bool
) -> str:
    dumped = [prop.model_dump(mode="json", exclude_none=True) for prop in (properties or [])]
    test_account_filters = team.test_account_filters if filter_test_accounts else []
    return json.dumps([dumped, test_account_filters], sort_keys=True)


SESSION_SORT_FIELDS: frozenset[str] = frozenset(
    {
        "session_id",
        "session_start",
        "session_end",
        "duration_seconds",
        "tool_call_count",
        "mcp_client_name",
        "distinct_id",
    }
)
DEFAULT_SESSION_SORT_COLUMN = "session_start"

# Default window when the caller doesn't pass a date range. Matches the dashboard
# default so both tabs show the same set of sessions out of the box. The UI always
# sends an explicit range; this only covers param-less API/token callers.
DEFAULT_SESSIONS_DATE_FROM = "-7d"
SESSION_OVERLAP_BUFFER = timedelta(days=7)

# Short TTL so concurrent dashboard tabs / auto-refreshes share one ClickHouse
# aggregation instead of each re-running it — long enough to absorb a burst,
# short enough that "Reload" still feels live.
SESSIONS_CACHE_TTL_SECONDS = 30

# The activity view polls every 60 s. Restricted members each get their own entry, so it
# expires before their next poll. Unrestricted members share one entry, so it can live longer;
# empty overviews skip the cache, so a new team still sees its first call on the next poll.
ACTIVITY_OVERVIEW_CACHE_TTL_SECONDS = 20
UNRESTRICTED_ACTIVITY_OVERVIEW_CACHE_TTL_SECONDS = 5 * 60
# Setup mode polls with a refresh, and anyone signed in can send one, so a cached entry recomputes
# at most once in this window. A concurrent refresh gets the cached entry instead of a second run.
ACTIVITY_OVERVIEW_REFRESH_COOLDOWN_SECONDS = 5

_IS_ERROR_SQL = "toString(properties.$mcp_is_error) IN ('true', '1') AS is_error"
_ERROR_CALLS_SQL = "countIf(matches AND is_error) AS error_calls"

# One row per $session_id, aggregated straight from events. The column shape
# (min/max/count/groupUniqArray/argMax) maps 1:1 onto a future AggregatingMergeTree
# if per-team volume ever warrants materialising it. The __UPPERCASE__ markers are
# validated structural fragments injected before parsing; {placeholders} are HogQL
# value placeholders.
#
# Session-level windowing: find sessions with a matching event inside the selected
# window, then aggregate within a bounded overlap. The timestamp bound lets the
# events sort key prune the scan. Longer sessions need a session-indexed source
# for complete stats without reading the team's full event history.
#
# The shared filters are a per-event `matches` flag rather than a WHERE clause, so they
# narrow *what the session did* (tool_call_count, tools_used, and which client and user
# the row names) without moving *when it ran* within the scan. session_start must stay
# the first scanned event, not the first matching call: it bounds the detail scan and
# intent generation. A session with no matching event is dropped by the HAVING.
#
# NB: the session id reads from the `$session_id` field, NOT `properties.$session_id`.
# `$session_id` is a materialised events column; the `properties.` accessor renders it
# null-wrapped in SELECT but the raw column in HAVING/ORDER, so the search HAVING would
# mismatch the GROUP BY key and ClickHouse rejects it. The bare field renders the raw
# column consistently across SELECT/GROUP/HAVING/ORDER.
_MCP_SESSIONS_SQL = f"""
SELECT
    session_id,
    min(timestamp) AS session_start,
    max(timestamp) AS session_end,
    dateDiff('second', min(timestamp), max(timestamp)) AS duration_seconds,
    countIf(matches) AS tool_call_count,
    groupUniqArrayIf(tool_name, matches) AS tools_used,
    argMaxIf(event_distinct_id, timestamp, matches) AS distinct_id,
    argMaxIf(client_name, timestamp, matches) AS mcp_client_name,
    {_ERROR_CALLS_SQL}
FROM (
    __PAGE_SESSIONS__
    SELECT
        $session_id AS session_id,
        timestamp,
        distinct_id AS event_distinct_id,
        properties.$mcp_tool_name AS tool_name,
        properties.$mcp_client_name AS client_name,
        {_IS_ERROR_SQL},
        {{shared_filters}} AS matches
    FROM events
    WHERE event = {{event}}
        AND timestamp >= {{scan_from}}
        AND timestamp <= {{scan_to}}
        -- $session_id is a materialised String column — '' (not NULL) for sessionless
        -- events — so a bare `!= ''` drops them without a coalesce.
        AND $session_id != ''
        __SESSIONS__
)
GROUP BY session_id
-- Session-level inclusion: at least one *matching* event inside the requested window.
HAVING countIf(matches AND timestamp >= {{window_from}} AND timestamp <= {{window_to}}) > 0
    __SEARCH__
    __HAS_ERRORS__
ORDER BY __ORDER__
__PAGE__
"""

# A server-side subquery, since a long list of session IDs would not fit in the GET request's URL.
_FEEDBACK_SESSIONS_EXPR = """$session_id IN (
    SELECT $session_id
    FROM events
    WHERE {missing_capability_report}
        AND timestamp >= {scan_from}
        AND timestamp <= {scan_to}
        AND $session_id != ''
)"""

_SESSIONS_IN_WINDOW_FILTER = """AND $session_id IN (
SELECT $session_id
FROM events
WHERE event = {event}
    AND timestamp >= {window_from}
    AND timestamp <= {window_to}
    AND $session_id != ''
    AND {shared_filters}
)"""

# The page's sessions, picked from columns stored outside `properties` apart from the error flag.
# Parsing `properties` for every event in the scan is most of the cost of _MCP_SESSIONS_SQL, so the
# outer query parses it only for these sessions. Sorts and searches on tools or client can't use it.
# An error filter uses it only when the window, in whole days, is at least as long as SESSION_OVERLAP_BUFFER,
# because it reads the error flag for every event in the scan, and a shorter window is a small part of that scan.
_SESSIONS_PAGE_SQL = """
WITH (
    SELECT tuple(min(session_start), max(session_end), groupArray(session_id))
    FROM (
        SELECT
            session_id,
            min(timestamp) AS session_start,
            max(timestamp) AS session_end,
            dateDiff('second', min(timestamp), max(timestamp)) AS duration_seconds,
            countIf(matches) AS tool_call_count,
            argMaxIf(event_distinct_id, timestamp, matches) AS distinct_id
            __PAGE_ERROR_CALLS__
        FROM (
            SELECT
                $session_id AS session_id,
                timestamp,
                distinct_id AS event_distinct_id,
                __PAGE_IS_ERROR__
                {shared_filters} AS matches
            FROM events
            WHERE event = {event}
                AND timestamp >= {scan_from}
                AND timestamp <= {scan_to}
                AND $session_id != ''
                __CANDIDATES__
        )
        GROUP BY session_id
        HAVING countIf(matches AND timestamp >= {window_from} AND timestamp <= {window_to}) > 0
            __HAS_ERRORS__
        ORDER BY __ORDER__
        LIMIT {limit}
        OFFSET {offset}
    )
) AS page_sessions
"""

_PAGE_SESSIONS_FILTER = """AND timestamp >= tupleElement(page_sessions, 1)
        AND timestamp <= tupleElement(page_sessions, 2)
        AND $session_id IN tupleElement(page_sessions, 3)"""

_PAGE_IS_ERROR_SQL = f"{_IS_ERROR_SQL},"
_PAGE_ERROR_CALLS_SQL = f", {_ERROR_CALLS_SQL}"

_PAGE_SQL = "LIMIT {limit} OFFSET {offset}"
# The page query already skipped `offset` rows. The limit stays explicit because HogQL caps a
# query without one at its default row limit, which is smaller than the largest page.
_PAGED_SESSIONS_LIMIT_SQL = "LIMIT {limit}"

_SORT_FIELDS_READING_PROPERTIES = frozenset({"mcp_client_name"})

# Search is post-aggregation (folded into HAVING) so a match returns the whole session,
# not just the matching events. tools_used / distinct_id / mcp_client_name are aggregates,
# so they can only be filtered after GROUP BY.
_SESSION_SEARCH_FILTER = (
    "AND (session_id ILIKE {search} "
    "OR distinct_id ILIKE {search} "
    "OR mcp_client_name ILIKE {search} "
    "OR arrayExists(t -> t ILIKE {search}, tools_used))"
)

_SESSION_HAS_ERRORS_FILTER = {True: "AND error_calls > 0", False: "AND error_calls = 0"}


def _normalise_order_by(order_by: str) -> tuple[str, bool]:
    """Validate the order_by query param into ``(column, descending)``.

    Accepts a single column with an optional leading '-' for descending. Falls
    back to the default if the field isn't whitelisted; we never ORDER BY an
    arbitrary client-supplied column.
    """
    raw = (order_by or "").strip()
    if not raw:
        return DEFAULT_SESSION_SORT_COLUMN, True
    descending = raw.startswith("-")
    field = raw.lstrip("-")
    if field not in SESSION_SORT_FIELDS:
        return DEFAULT_SESSION_SORT_COLUMN, True
    return field, descending


def _sessions_cache_key(
    team_id: int,
    limit: int,
    offset: int,
    search: str,
    order_by: str,
    date_from: str,
    date_to: str,
    has_errors: bool | None,
    feedback_only: bool,
    filters: str,
    user_id: int | None,
) -> str:
    payload = f"mcp_sessions_{date_from}_{date_to}_{limit}_{offset}_{search}_{order_by}_{has_errors}_{feedback_only}_{filters}_{user_id}"
    return generate_cache_key(team_id, payload)


def list_mcp_sessions(
    team: Team,
    limit: int,
    offset: int,
    search: str = "",
    order_by: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    has_errors: bool | None = None,
    feedback_only: bool = False,
    properties: list[AnyPropertyFilterDiscriminated] | None = None,
    filter_test_accounts: bool = False,
    user: User | None = None,
) -> contracts.MCPSessionsPage:
    """List a page of MCP sessions for a team, aggregated on the fly from $mcp_tool_call events.

    One row per $session_id whose session overlaps the selected window, grouped in ClickHouse and
    scoped to the team. Stats include calls up to ``SESSION_OVERLAP_BUFFER`` outside the window;
    longer sessions are clipped so the events sort key can prune the scan.
    Over-fetches one row to report ``has_next`` (replay-style) without a separate count query.
    Results are cached briefly so concurrent dashboard refreshes share a single aggregation.

    ``date_from`` / ``date_to`` accept PostHog date strings (relative like ``-7d`` or absolute
    ISO timestamps), resolved via ``QueryDateRange`` like the dashboard. ``date_from`` defaults to
    ``DEFAULT_SESSIONS_DATE_FROM`` when omitted.

    ``search`` does case-insensitive substring matching across session_id,
    distinct_id, mcp_client_name, and any element of tools_used. ``order_by`` is a
    whitelisted column name; prefix with '-' for descending.

    ``has_errors`` keeps only sessions with at least one errored call (``True``) or none
    (``False``); ``None`` keeps both. It counts the same matching calls as ``tool_call_count``.

    ``properties`` and ``filter_test_accounts`` are the tabs' shared filters. A session with no
    matching event is dropped; a session that keeps some reports how many of *its* calls matched
    (``tool_call_count``, ``tools_used``) while ``session_start`` / ``session_end`` describe the
    scanned session span, because those bound the detail and intent scans.

    ``user`` is the caller. It carries through to ``execute_hogql_query`` so property-level access
    control is evaluated for that member, not with the project defaults, because ``properties`` is
    caller-supplied and would otherwise read restricted properties.

    Person email/name are resolved from distinct_id via personhog. ``intent`` is
    empty until the ad-hoc summary endpoint (separate PR) fills the intent seam.
    """
    effective_date_from = date_from or DEFAULT_SESSIONS_DATE_FROM
    cache_key = _sessions_cache_key(
        team.id,
        limit,
        offset,
        search,
        order_by,
        effective_date_from,
        date_to or "",
        has_errors,
        feedback_only,
        _filters_cache_fragment(team, properties, filter_test_accounts),
        # Property-level access control is evaluated per member, so two members can get different
        # rows from the same filters. Key the cache by the caller to keep them apart.
        user.pk if user is not None else None,
    )
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    page = _query_mcp_sessions(
        team,
        limit=limit,
        offset=offset,
        search=search,
        order_by=order_by,
        date_from=effective_date_from,
        date_to=date_to,
        has_errors=has_errors,
        feedback_only=feedback_only,
        properties=properties,
        filter_test_accounts=filter_test_accounts,
        user=user,
    )
    # Don't cache empty results: a newly set-up team's first sessions would
    # otherwise stay hidden for the full TTL.
    if page.results:
        cache.set(cache_key, page, SESSIONS_CACHE_TTL_SECONDS)
    return page


def _query_mcp_sessions(
    team: Team,
    limit: int,
    offset: int,
    search: str,
    order_by: str,
    date_from: str,
    date_to: str | None,
    has_errors: bool | None,
    feedback_only: bool,
    properties: list[AnyPropertyFilterDiscriminated] | None,
    filter_test_accounts: bool,
    user: User | None,
) -> contracts.MCPSessionsPage:
    column, descending = _normalise_order_by(order_by)
    # Append the unique session_id as a tiebreaker so the sort is a *total* order.
    # Without it, ties on the sort column (e.g. equal session_end) make offset
    # pagination drop or repeat rows across pages.
    direction = "DESC" if descending else "ASC"
    order_text = f"{column} {direction}" if column == "session_id" else f"{column} {direction}, session_id ASC"

    # Resolve the date strings (relative like '-7d' or absolute ISO) to concrete bounds,
    # the same path the dashboard uses. Resolve both bounds here rather than via the
    # HogQL {filters} placeholder (which only yields one).
    query_date_range = QueryDateRange(
        date_range=DateRange(date_from=date_from, date_to=date_to),
        team=team,
        interval=None,
        now=timezone.now(),
    )
    window_from = query_date_range.date_from()
    window_to = query_date_range.date_to()

    shared_filters = shared_filters_expr(team, properties, filter_test_accounts)
    if feedback_only:
        shared_filters = ast.And(
            exprs=[
                shared_filters,
                parse_expr(
                    _FEEDBACK_SESSIONS_EXPR,
                    placeholders={
                        "missing_capability_report": missing_capability_report_expr(),
                        "scan_from": ast.Constant(value=window_from - SESSION_OVERLAP_BUFFER),
                        "scan_to": ast.Constant(value=window_to + SESSION_OVERLAP_BUFFER),
                    },
                ),
            ]
        )
    # Over-fetch one row to learn whether a next page exists, without a count query.
    placeholders: dict[str, ast.Expr] = {
        "event": ast.Constant(value=MCP_TOOL_CALL_EVENT),
        "scan_from": ast.Constant(value=window_from - SESSION_OVERLAP_BUFFER),
        "scan_to": ast.Constant(value=window_to + SESSION_OVERLAP_BUFFER),
        "window_from": ast.Constant(value=window_from),
        "window_to": ast.Constant(value=window_to),
        "limit": ast.Constant(value=limit + 1),
        "offset": ast.Constant(value=offset),
        "shared_filters": shared_filters,
    }

    search_text = ""
    term = search.strip()
    if term:
        search_text = _SESSION_SEARCH_FILTER
        placeholders["search"] = ast.Constant(value=f"%{term}%")

    has_errors_text = "" if has_errors is None else _SESSION_HAS_ERRORS_FILTER[has_errors]
    context = _sessions_query_context(team, user, properties, filter_test_accounts)
    window_days = round((window_to - window_from) / timedelta(days=1))
    error_filter_can_page_first = not has_errors_text or window_days >= SESSION_OVERLAP_BUFFER.days
    if not search_text and column not in _SORT_FIELDS_READING_PROPERTIES and error_filter_can_page_first:
        # The page query evaluates the filters on every event in the scan. When they read a JSON blob, narrowing to
        # sessions that match inside the window first reads less of it. Otherwise the narrowing is one more sequential
        # pass over events, which costs more than it saves.
        candidates_text = (
            _SESSIONS_IN_WINDOW_FILTER if _filters_read_event_json(team, user, shared_filters, context.database) else ""
        )
        page_sessions_text = (
            _SESSIONS_PAGE_SQL.replace("__PAGE_IS_ERROR__", _PAGE_IS_ERROR_SQL if has_errors_text else "")
            .replace("__PAGE_ERROR_CALLS__", _PAGE_ERROR_CALLS_SQL if has_errors_text else "")
            .replace("__CANDIDATES__", candidates_text)
        )
        sessions_text, page_text = _PAGE_SESSIONS_FILTER, _PAGED_SESSIONS_LIMIT_SQL
    else:
        page_sessions_text, sessions_text, page_text = "", _SESSIONS_IN_WINDOW_FILTER, _PAGE_SQL
    sql = (
        _MCP_SESSIONS_SQL.replace("__PAGE_SESSIONS__", page_sessions_text)
        .replace("__SESSIONS__", sessions_text)
        .replace("__PAGE__", page_text)
        .replace("__SEARCH__", search_text)
        .replace("__HAS_ERRORS__", has_errors_text)
        .replace("__ORDER__", order_text)
    )
    query = parse_select(sql, placeholders=placeholders)

    # name matches the endpoint operation_id so the query is traceable in query_log
    # (JSONExtractString(log_comment, 'name') = 'mcp_analytics_sessions_list').
    with tags_context(
        product=Product.MCP_ANALYTICS, feature=Feature.QUERY, team_id=team.id, name="mcp_analytics_sessions_list"
    ):
        response = execute_hogql_query(
            query=query,
            team=team,
            user=user,
            context=context,
        )

    rows = [_row_to_session_dict(row) for row in (response.results or [])]
    has_next = len(rows) > limit
    rows = rows[:limit]
    persons_by_distinct_id = _resolve_persons(team.id, [row["distinct_id"] for row in rows])
    intents_by_session = _attach_intents(team, [row["session_id"] for row in rows])
    results = [_to_session_contract(row, persons_by_distinct_id, intents_by_session) for row in rows]
    return contracts.MCPSessionsPage(results=results, has_next=has_next)


def _sessions_query_context(
    team: Team,
    user: User | None,
    properties: list[AnyPropertyFilterDiscriminated] | None,
    filter_test_accounts: bool,
) -> HogQLContext:
    # Building the full database loads the team's data warehouse catalog, which takes seconds on
    # teams with many sources. The session queries read only events and persons, so they skip it
    # unless a filter needs it.
    database = (
        Database.create_for_posthog_tables(team)
        if _filters_read_only_built_in_tables(team, properties, filter_test_accounts)
        else None
    )
    return HogQLContext(team_id=team.pk, team=team, user=user, database=database)


_EVENT_JSON_COLUMN = re.compile(r"\bevents\.(?:person_)?properties\b")


def _filters_read_event_json(team: Team, user: User | None, filters: ast.Expr, database: Database | None) -> bool:
    if isinstance(filters, ast.Constant):
        return False
    query = ast.SelectQuery(
        select=[ast.Constant(value=1)],
        select_from=ast.JoinExpr(table=ast.Field(chain=["events"])),
        where=clone_expr(filters),
    )
    context = HogQLContext(
        team_id=team.pk,
        team=team,
        user=user,
        database=database or Database.create_for_posthog_tables(team),
        modifiers=create_default_modifiers_for_team(team),
        enable_select_queries=True,
    )
    try:
        sql, _ = prepare_and_print_ast(query, context, dialect="clickhouse")
    except BaseHogQLError:
        return True
    return _EVENT_JSON_COLUMN.search(sql) is not None


def _row_to_session_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "session_id": row[0] or "",
        "session_start": row[1],
        "session_end": row[2],
        "duration_seconds": max(0, int(row[3] or 0)),
        "tool_call_count": int(row[4] or 0),
        "tools_used": [tool for tool in (row[5] or []) if tool],
        "distinct_id": row[6] or "",
        "mcp_client_name": row[7] or "",
        "error_calls": int(row[8] or 0),
    }


def _attach_intents(team: Team, session_ids: list[str]) -> dict[str, str]:
    """Look up persisted session intents keyed by session_id.

    A single indexed read over the page's session_ids against MCPSession; sessions
    whose intent hasn't been generated yet are simply absent. Intents are produced
    on demand via ``generate_session_intent``.
    """
    if not session_ids:
        return {}
    rows = MCPSession.objects.filter(team=team, session_id__in=session_ids).values_list("session_id", "intent")
    return {session_id: intent for session_id, intent in rows if intent}


def generate_session_intent(team: Team, session_id: str, date_from: datetime | None = None) -> str:
    """Return the session's intent summary, generating and persisting it on first request.

    Cache-on-empty: an existing non-empty ``MCPSession.intent`` is returned as-is. Otherwise the
    session's recorded ``$mcp_intent``s are summarised by an LLM and persisted (one row per
    ``(team, session_id)``). A session with no recorded intents returns ``NO_INTENT_MESSAGE``
    without an LLM call and without persisting anything, so it stays retryable and the listing
    doesn't surface a non-intent as an intent.
    Raises ``contracts.IntentGenerationUnavailable`` if the LLM is unreachable.

    ``date_from`` bounds the event scan; the UI passes the session's start (the same bound
    ``list_mcp_tool_calls`` uses) so any listed session stays summarisable.
    """
    existing = MCPSession.objects.filter(team=team, session_id=session_id).values_list("intent", flat=True).first()
    if existing:
        return existing

    intents = intent_generation.fetch_session_intents(team, session_id, date_from=date_from)
    if not intents:
        return intent_generation.NO_INTENT_MESSAGE

    summary = intent_generation.summarize_intents(intents, team)
    MCPSession.objects.update_or_create(team=team, session_id=session_id, defaults={"intent": summary})
    return summary


INTENT_DIGEST_CACHE_TTL = 60 * 60
# Floor on how often a project can trigger a fresh generation. The corpus hash alone cannot bound
# this: a busy server cycles its hundred most recent intents in well under a minute, so every
# dashboard refresh would miss the content-addressed key and call the LLM again. Serving the
# previous digest for a few minutes costs nothing: the card answers "what are agents working on
# lately", not "what happened in the last thirty seconds".
INTENT_DIGEST_MIN_REGENERATE_SECONDS = 10 * 60


def _cached_digest(cached: object) -> contracts.IntentDigest | None:
    """Rehydrate a cached digest, or None when the payload is absent or predates the current shape.

    Returning None sends the caller back to the LLM rather than raising, so a shape change that
    outlives its cache key degrades into one extra generation instead of a 500.
    """
    if not isinstance(cached, dict) or not isinstance(cached.get("themes"), list):
        return None
    try:
        themes = [contracts.IntentTheme(**theme) for theme in cached["themes"]]
    except TypeError:
        return None
    # Frozen dataclasses don't validate, so a payload with the right keys and wrong value types
    # would construct here and only fail later in the serializer, past the 503 handler.
    if any(not isinstance(theme.intent_count, int) or not isinstance(theme.tools, list) for theme in themes):
        return None
    return contracts.IntentDigest(
        digest=cached.get("summary"), intent_count=cached.get("intent_count", 0), themes=themes
    )


def generate_intent_digest(team: Team) -> contracts.IntentDigest:
    """Return a project-level LLM digest of what agents are trying to do, for the activity tab.

    A one-sentence summary plus up to five semantic themes. The LLM only groups the intents and
    names each group; counts, tools, and the verbatim example are resolved from the corpus by
    ``intent_generation.resolve_themes``, so nothing countable on the card is model-generated.

    Two cache layers, because the two ends of the volume range want opposite things. The
    content-addressed key means a quiet project never pays for a regeneration while its intents sit
    unchanged. The recency key bounds a busy project, whose corpus is different on every request, to
    one generation per ``INTENT_DIGEST_MIN_REGENERATE_SECONDS``. ``intent_count`` travels in the
    payload so a served digest always reports the corpus it was actually derived from, keeping the
    theme shares consistent with the total the card displays.

    A project with no recorded intents returns a null digest without an LLM call. Raises
    ``contracts.IntentGenerationUnavailable`` if the LLM is unreachable.
    """
    intents = intent_generation.fetch_recent_project_intents(team)
    if not intents:
        return contracts.IntentDigest(digest=None, intent_count=0)

    corpus_hash = hashlib.sha256("\x00".join(f"{intent}\x01{tool}" for intent, tool in intents).encode()).hexdigest()
    corpus_key = generate_cache_key(team.pk, f"mcp_intent_digest_v3/{corpus_hash}")
    recent_key = generate_cache_key(team.pk, "mcp_intent_digest_v3/recent")
    for key in (corpus_key, recent_key):
        cached = _cached_digest(cache.get(key))
        if cached is not None:
            return cached

    parsed = intent_generation.summarize_project_intents(intents, team)
    themes = intent_generation.resolve_themes(parsed, intents)
    payload = {
        "summary": parsed.summary,
        "intent_count": len(intents),
        "themes": [dataclasses.asdict(theme) for theme in themes],
    }
    cache.set(corpus_key, payload, INTENT_DIGEST_CACHE_TTL)
    cache.set(recent_key, payload, INTENT_DIGEST_MIN_REGENERATE_SECONDS)
    return contracts.IntentDigest(digest=parsed.summary, intent_count=len(intents), themes=themes)


# The activity queries read `properties.*`, which decompresses the properties column for
# every matching row, and the view is reachable at any project volume. 30 days is
# effectively all-time for the low-volume servers the activity stage exists for, and a
# hard cap on the scan for high-volume projects that open the tab.
ACTIVITY_WINDOW = timedelta(days=30)
ACTIVITY_TOP_TOOLS_LIMIT = 5
ACTIVITY_CLIENTS_LIMIT = 6
ACTIVITY_RECENT_CALLS_LIMIT = 20


def _activity_stats_sql(custom_rules: Sequence[CustomHarnessRule]) -> str:
    return f"""
SELECT
    count() AS total_calls,
    uniq(tool) AS distinct_tools,
    uniqIf(session_id, session_id != '') AS distinct_sessions,
    -- Counted over the resolved *label*, not the token: one client can arrive under
    -- several tokens (`codex-mcp-client` and the `openai-mcp … (Codex)` user-agent both
    -- mean Codex), which the Clients card folds into one row, so counting tokens would
    -- put "2 clients" next to a one-row card. The raw `$mcp_client_name` is absent from
    -- every non-initialize call and cannot be counted here at all.
    uniqIf({mcp_harness.harness_label_or_token_sql("h", custom_rules=custom_rules)}, h != '') AS distinct_clients,
    countIf(has_intent) AS calls_with_intent,
    countIf(is_error) AS error_calls
FROM (
    SELECT
        properties.$mcp_tool_name AS tool,
        $session_id AS session_id,
        coalesce(properties.$mcp_intent, '') != '' AS has_intent,
        {_IS_ERROR_SQL},
        {mcp_harness.HARNESS_TOKEN_SQL} AS h,
        {mcp_harness.HARNESS_DISPLAY_NAME_SQL} AS client_display
    FROM events
    WHERE event = {{tool_call_event}} AND timestamp >= {{date_from}}
        AND {{shared_filters}}
)
"""


_ACTIVITY_MISSING_CAPABILITY_SQL = """
SELECT count()
FROM events
WHERE ({missing_capability_report}) AND timestamp >= {date_from}
    AND {missing_capability_filters}
"""

_ACTIVITY_TOP_TOOLS_SQL = """
SELECT
    properties.$mcp_tool_name AS tool,
    count() AS calls,
    countIf(toString(properties.$mcp_is_error) IN ('true', '1')) AS errors
FROM events
WHERE event = {tool_call_event} AND properties.$mcp_tool_name IS NOT NULL AND timestamp >= {date_from}
    AND {shared_filters}
GROUP BY tool
ORDER BY calls DESC
LIMIT {limit}
"""


# Resolved through the canonical classifier rather than the raw `$mcp_client_name`,
# which is absent on any call that isn't the session's `initialize` — reading it alone
# left the large majority of calls unattributed and lumped whole clients under one
# "unknown" row. `HARNESS_TOKEN_SQL` falls back through the other identity signals the
# same event already carries, and the label bucketing folds one client's variant spellings
# (differing case, or a name carrying mcp-remote's proxy signature) into a single row.
# Unrecognized clients are named verbatim: this is a ranked top-N list, so a
# self-reported name is more use than collapsing it into "Other".
def _activity_clients_sql(custom_rules: Sequence[CustomHarnessRule]) -> str:
    return f"""
SELECT
    {mcp_harness.harness_label_or_token_sql("h", custom_rules=custom_rules)} AS client,
    sum(calls) AS calls
FROM (
    SELECT
        {mcp_harness.HARNESS_TOKEN_FROM_INPUTS_SQL} AS h,
        {mcp_harness.HARNESS_DISPLAY_NAME_FROM_INPUTS_SQL} AS client_display,
        count() AS calls
    FROM (
        SELECT {mcp_harness.HARNESS_INPUTS_SQL}
        FROM events
        WHERE event = {{tool_call_event}} AND timestamp >= {{date_from}}
            AND {{shared_filters}}
    )
    GROUP BY {mcp_harness.HARNESS_INPUT_COLUMNS_SQL}
)
GROUP BY client
ORDER BY calls DESC
LIMIT {{limit}}
"""


def _activity_recent_calls_sql(custom_rules: Sequence[CustomHarnessRule]) -> str:
    return f"""
SELECT
    timestamp,
    tool,
    intent,
    is_error,
    error_raw,
    duration_ms,
    -- Resolved, not raw: the live feed showed a blank caller on most rows otherwise.
    {mcp_harness.harness_label_or_token_sql("h", custom_rules=custom_rules)} AS client_name
FROM (
    SELECT
        timestamp,
        properties.$mcp_tool_name AS tool,
        properties.$mcp_intent AS intent,
        {_IS_ERROR_SQL},
        if(toString(properties.$mcp_is_error) IN ('true', '1'),
           coalesce(nullIf(toString(properties.$mcp_error_message), ''), toString(properties.$mcp_response)),
           NULL) AS error_raw,
        toFloat(properties.$mcp_duration_ms) AS duration_ms,
        {mcp_harness.HARNESS_TOKEN_SQL} AS h,
        {mcp_harness.HARNESS_DISPLAY_NAME_SQL} AS client_display
    FROM events
    WHERE event = {{tool_call_event}} AND timestamp >= {{date_from}}
        AND {{shared_filters}}
    ORDER BY timestamp DESC
    LIMIT {{limit}}
)
ORDER BY timestamp DESC
"""


def _extract_error_message(raw: Any) -> str | None:
    """Pull the human-readable text out of a failed call's error payload.

    ``$mcp_error_message`` is used verbatim when the SDK set it; otherwise ``$mcp_response``
    is an MCP content envelope ({"content": [{"type": "text", "text": ...}]}) to unwrap.
    """
    value = str(raw).strip() if raw is not None else ""
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, ValueError):
        # HogQL's property accessor strips a string value's outer quotes but keeps the
        # inner escapes; re-wrap to unescape, then parse the payload it encodes.
        try:
            parsed = json.loads(json.loads(f'"{value}"'))
        except (json.JSONDecodeError, ValueError):
            return value
    if isinstance(parsed, dict):
        content = parsed.get("content")
        if isinstance(content, list):
            for chunk in content:
                if isinstance(chunk, dict) and chunk.get("type") == "text" and isinstance(chunk.get("text"), str):
                    return chunk["text"] or None
        message = parsed.get("message")
        if isinstance(message, str) and message:
            return message
    return value


def _run_activity_query(
    team: Team,
    sql: str,
    name: str,
    placeholders: dict[str, ast.Expr],
    user: User | None,
    database: Database | None,
) -> list[Any]:
    query = parse_select(sql, placeholders={**placeholders})
    # Each thread needs its own context, because the executor writes to it while it runs.
    context = HogQLContext(team_id=team.pk, user=user, database=database)
    with tags_context(product=Product.MCP_ANALYTICS, feature=Feature.QUERY, team_id=team.id, name=name):
        response = execute_hogql_query(query=query, team=team, user=user, context=context)
    return response.results or []


def _shared_activity_database(team: Team, user: User | None) -> Database | None:
    if not get_instance_setting("HOGQL_SHARED_INSIGHT_DATABASE_ENABLED"):
        return None
    return Database.create_for(
        team=team,
        user=user,
        modifiers=create_default_modifiers_for_team(team),
        trigger="mcp_activity_overview",
    )


_BUILT_IN_TABLE_FILTER_TYPES = frozenset({"event", "person"})


def _filters_read_only_built_in_tables(
    team: Team, properties: list[AnyPropertyFilterDiscriminated] | None, filter_test_accounts: bool
) -> bool:
    # Other filter types (session, HogQL, cohort, warehouse) and $virt_* keys can read tables or fields
    # that the query database adds per member, so property restrictions alone don't decide
    # what the member sees.
    filters = [prop.model_dump(mode="json") for prop in (properties or [])]
    if filter_test_accounts:
        filters += team.test_account_filters or []
    return all(
        isinstance(f, dict)
        and f.get("type") in _BUILT_IN_TABLE_FILTER_TYPES
        and not str(f.get("key", "")).startswith("$virt")
        for f in filters
    )


def _activity_overview_cache_key(
    team: Team,
    properties: list[AnyPropertyFilterDiscriminated] | None,
    filter_test_accounts: bool,
    restrictions: set[RestrictedProperty],
    user: User | None,
) -> str:
    filters = _filters_cache_fragment(team, properties, filter_test_accounts)
    shared = _filters_read_only_built_in_tables(team, properties, filter_test_accounts)
    member = None if shared or user is None else user.pk
    return generate_cache_key(
        team.pk, f"mcp_activity_overview_{filters}_{restriction_fingerprint(restrictions)}_{member}"
    )


def get_activity_overview(
    team: Team,
    properties: list[AnyPropertyFilterDiscriminated] | None = None,
    filter_test_accounts: bool = False,
    user: User | None = None,
    refresh: bool = False,
) -> contracts.ActivityOverview:
    """Return everything the activity view renders, bounded to ``ACTIVITY_WINDOW``.

    Members without property restrictions share one cache entry, so it lives for minutes.
    Restricted members each have their own entry, which lives for less than one poll interval.
    """
    restrictions = get_restricted_properties_with_group_type_index_for_team(user=user, team_id=team.pk)
    cache_key = _activity_overview_cache_key(team, properties, filter_test_accounts, restrictions, user)
    refresh_cooldown_key = f"{cache_key}_refresh_cooldown"
    cached = cache.get(cache_key)
    if cached is not None and not (
        refresh and cache.add(refresh_cooldown_key, True, ACTIVITY_OVERVIEW_REFRESH_COOLDOWN_SECONDS)
    ):
        return cached

    overview = _query_activity_overview(team, properties, filter_test_accounts, user)
    # Don't cache an empty overview: a newly set-up team waits on this view for its first call.
    if overview.stats.total_calls:
        ttl = ACTIVITY_OVERVIEW_CACHE_TTL_SECONDS if restrictions else UNRESTRICTED_ACTIVITY_OVERVIEW_CACHE_TTL_SECONDS
        cache.set(cache_key, overview, ttl)
        cache.set(refresh_cooldown_key, True, ACTIVITY_OVERVIEW_REFRESH_COOLDOWN_SECONDS)
    return overview


def _query_activity_overview(
    team: Team,
    properties: list[AnyPropertyFilterDiscriminated] | None,
    filter_test_accounts: bool,
    user: User | None,
) -> contracts.ActivityOverview:
    """Compute everything the activity view renders, bounded to ``ACTIVITY_WINDOW``.

    The four queries are independent, so they run concurrently. Served serially their
    latency summed, which left the summary sentence landing long after the live feed
    below it had rendered — the feed's own total is an index-only ``count()``, while
    every query here reads properties across the whole window.

    ``properties`` and ``filter_test_accounts`` are the tabs' shared filters. Event-property
    filters narrow the tool-call sections. Person/session filters and test-account exclusions also
    narrow missing-capability reports, whose events do not carry tool-call properties.

    ``user`` is the caller. It carries through to ``execute_hogql_query`` so property-level access
    control is evaluated for that member, not with the project defaults, because ``properties`` is
    caller-supplied and would otherwise read restricted properties.
    """
    date_from = ast.Constant(value=timezone.now() - ACTIVITY_WINDOW)
    tool_call_event = ast.Constant(value=MCP_TOOL_CALL_EVENT)
    shared_filters = shared_filters_expr(team, properties, filter_test_accounts)
    missing_capability_filters = shared_filters_expr(
        team,
        [
            property_filter
            for property_filter in properties or []
            if not isinstance(property_filter, EventPropertyFilter)
        ],
        filter_test_accounts,
    )

    # Building the database costs more Python time than most of these queries spend in
    # ClickHouse, and the threads share the GIL, so build it once for all five.
    database = _shared_activity_database(team, user)
    rules = custom_harness_rules(team)

    def run_query(spec: tuple[str, str, object]) -> list[Any]:
        assert isinstance(spec[2], dict)
        return _run_activity_query(
            team, spec[0], spec[1], {**spec[2], "shared_filters": shared_filters}, user, database
        )

    stats_rows, missing_capability_rows, top_tools_rows, clients_rows, recent_calls_rows = map_in_caller_context(
        run_query,
        [
            (
                _activity_stats_sql(rules),
                "mcp_analytics_activity_stats",
                {
                    "tool_call_event": tool_call_event,
                    "date_from": date_from,
                },
            ),
            (
                _ACTIVITY_MISSING_CAPABILITY_SQL,
                "mcp_analytics_activity_missing_capabilities",
                {
                    "missing_capability_report": missing_capability_report_expr(),
                    "missing_capability_filters": missing_capability_filters,
                    "date_from": date_from,
                },
            ),
            (
                _ACTIVITY_TOP_TOOLS_SQL,
                "mcp_analytics_activity_top_tools",
                {
                    "tool_call_event": tool_call_event,
                    "date_from": date_from,
                    "limit": ast.Constant(value=ACTIVITY_TOP_TOOLS_LIMIT),
                },
            ),
            (
                _activity_clients_sql(rules),
                "mcp_analytics_activity_clients",
                {
                    "tool_call_event": tool_call_event,
                    "date_from": date_from,
                    "limit": ast.Constant(value=ACTIVITY_CLIENTS_LIMIT),
                },
            ),
            (
                _activity_recent_calls_sql(rules),
                "mcp_analytics_activity_recent_calls",
                {
                    "tool_call_event": tool_call_event,
                    "date_from": date_from,
                    "limit": ast.Constant(value=ACTIVITY_RECENT_CALLS_LIMIT),
                },
            ),
        ],
        thread_name_prefix="mcp_activity",
    )

    stats_row = stats_rows[0] if stats_rows else [0] * 6
    missing_capability_row = missing_capability_rows[0] if missing_capability_rows else [0]
    stats = contracts.ActivityStats(
        total_calls=_parse_int(stats_row[0]) or 0,
        distinct_tools=_parse_int(stats_row[1]) or 0,
        distinct_sessions=_parse_int(stats_row[2]) or 0,
        distinct_clients=_parse_int(stats_row[3]) or 0,
        calls_with_intent=_parse_int(stats_row[4]) or 0,
        error_calls=_parse_int(stats_row[5]) or 0,
        missing_capability_reports=_parse_int(missing_capability_row[0]) or 0,
    )

    top_tools = [
        contracts.ActivityToolRow(tool=str(row[0] or ""), calls=_parse_int(row[1]) or 0, errors=_parse_int(row[2]) or 0)
        for row in top_tools_rows
    ]

    clients = [
        contracts.ActivityClientRow(client=str(row[0]) if row[0] else "", calls=_parse_int(row[1]) or 0)
        for row in clients_rows
    ]

    recent_calls = [
        contracts.ActivityRecentCall(
            timestamp=row[0],
            tool=str(row[1] or ""),
            intent=str(row[2]) if row[2] else None,
            is_error=bool(row[3]),
            error_message=_extract_error_message(row[4]),
            duration_ms=float(row[5]) if row[5] is not None else None,
            client_name=str(row[6]) if row[6] else None,
        )
        for row in recent_calls_rows
    ]

    return contracts.ActivityOverview(stats=stats, top_tools=top_tools, clients=clients, recent_calls=recent_calls)


def _resolve_persons(team_id: int, distinct_ids: list[str]) -> dict[str, Person]:
    unique_ids = list({distinct_id for distinct_id in distinct_ids if distinct_id})
    if not unique_ids:
        return {}
    with personhog_caller_tag("mcp-analytics/persons"):
        return get_persons_mapped_by_distinct_id(team_id, unique_ids)


def _person_display(person: Person | None) -> dict[str, str]:
    if person is None:
        return {"email": "", "name": ""}
    props = person.properties or {}
    return {
        "email": str(props.get("email") or ""),
        "name": str(props.get("name") or ""),
    }


def _to_session_contract(
    row: dict[str, Any],
    persons_by_distinct_id: dict[str, Person],
    intents_by_session: dict[str, str],
) -> contracts.MCPSession:
    person_display = _person_display(persons_by_distinct_id.get(row["distinct_id"]))
    return contracts.MCPSession(
        session_id=row["session_id"],
        tool_calls=row["tool_call_count"],
        error_calls=row["error_calls"],
        session_start=row["session_start"],
        session_end=row["session_end"],
        distinct_id_count=0,
        tools_used=row["tools_used"],
        mcp_client_name=row["mcp_client_name"],
        distinct_id=row["distinct_id"],
        person_email=person_display["email"],
        person_name=person_display["name"],
        intent=intents_by_session.get(row["session_id"], ""),
    )


def list_mcp_tool_calls(
    team: Team,
    session_id: str,
    limit: int,
    offset: int,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    properties: list[AnyPropertyFilterDiscriminated] | None = None,
    filter_test_accounts: bool = False,
    user: User | None = None,
) -> contracts.MCPToolCallsPage:
    """List a page of a session's $mcp_tool_call events in chronological order.

    ``date_from`` is the timestamp lower bound that lets the events sort key prune the scan
    (``$session_id`` alone isn't in the sort key). The caller passes the session's start so the
    detail view stays correct for sessions older than the default ``SESSION_EVENTS_LOOKBACK``;
    when omitted it falls back to that window for param-less API/token callers. ``date_to`` is the
    matching upper bound; the caller passes the session's end so an older session's scan stops there
    instead of reading every event up to now.

    ``limit`` / ``offset`` page through the session's calls; over-fetch one row to report
    ``has_next`` without a separate count query.

    ``properties`` and ``filter_test_accounts`` are the tabs' shared filters, so the detail view
    shows the same calls the session list counted.

    ``user`` is the caller. It carries through to ``execute_hogql_query`` so property-level access
    control is evaluated for that member, not with the project defaults, because ``properties`` is
    caller-supplied and would otherwise read restricted properties.
    """
    query = parse_select(
        _MCP_TOOL_CALLS_SQL,
        placeholders={
            "event": ast.Constant(value=MCP_TOOL_CALL_EVENT),
            "date_from": ast.Constant(value=date_from or (timezone.now() - intent_generation.SESSION_EVENTS_LOOKBACK)),
            "date_to_bound": (
                parse_expr("timestamp <= {date_to}", placeholders={"date_to": ast.Constant(value=date_to)})
                if date_to
                else ast.Constant(value=True)
            ),
            "session_id": ast.Constant(value=session_id),
            "limit": ast.Constant(value=limit + 1),
            "offset": ast.Constant(value=offset),
            "shared_filters": shared_filters_expr(team, properties, filter_test_accounts),
        },
    )
    with tags_context(
        product=Product.MCP_ANALYTICS, feature=Feature.QUERY, team_id=team.id, name="mcp_analytics_sessions_tool_calls"
    ):
        response = execute_hogql_query(
            query=query,
            team=team,
            user=user,
            context=_sessions_query_context(team, user, properties, filter_test_accounts),
        )
    rows = response.results or []
    has_next = len(rows) > limit
    results = [
        contracts.MCPToolCall(
            event_id=str(row[0]) if row[0] else "",
            timestamp=row[1],
            tool_name=row[2] or "",
            intent=row[3] or "",
            is_error=str(row[4]).lower() in ("true", "1"),
            error_message=row[5] or "",
            duration_ms=_parse_int(row[6]),
            parameters=row[7] or "",
            response=row[8] or "",
            error_type=row[9] or "",
            error_status=row[10] or "",
            exec_verb=row[11] or "",
            exec_target_tool=row[12] or "",
            input_keys=_string_list(row[13]),
            error_code=row[14] or "",
            error_field=row[15] or "",
            llm_model=row[16] or "",
        )
        for row in rows[:limit]
    ]
    return contracts.MCPToolCallsPage(results=results, has_next=has_next)


def _string_list(raw: str | None) -> list[str]:
    # Event properties are client-supplied, so a malformed or hostile value reads as no keys.
    try:
        value = json.loads(raw) if raw else []
    except (ValueError, RecursionError):
        return []
    if not isinstance(value, list):
        return []
    # isprintable() also drops lone surrogates, which the JSON renderer cannot encode.
    return [item for item in value if isinstance(item, str) and item.strip() and item.isprintable()]


def _parse_int(value: str | int | None) -> int | None:
    if value is None or value == "" or value == "null":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _scope_blob_to_tool(
    clusters_raw: list[Any], tools_raw: list[Any], overlaps_raw: list[Any], tool: str
) -> tuple[list[Any], list[Any], list[Any]]:
    """Narrow a snapshot blob to one tool's slice of it.

    Keeps the tool's pivot entry, the clusters that entry references, the clusters
    whose error switches name the tool (the detail panel lists those), and the
    overlap pairs it belongs to. Everything else is other tools' data that a
    single-tool view would download and discard.
    """
    tools = [item for item in tools_raw if isinstance(item, dict) and item.get("tool") == tool]
    wanted_cluster_ids = {
        entry.get("cluster_id") for item in tools for entry in item.get("clusters", []) if isinstance(entry, dict)
    }
    clusters = [
        item
        for item in clusters_raw
        if isinstance(item, dict)
        and (
            item.get("id") in wanted_cluster_ids
            or any(
                isinstance(switch, dict) and tool in (switch.get("from_tool"), switch.get("to_tool"))
                for switch in item.get("switches", [])
            )
        )
    ]
    overlaps = [
        item for item in overlaps_raw if isinstance(item, dict) and tool in (item.get("tool_a"), item.get("tool_b"))
    ]
    return clusters, tools, overlaps


# Event properties the snapshot copies text from. The snapshot is computed once per
# team and shared, so property access control has to be applied when it is read.
INTENT_TEXT_PROPERTIES = frozenset({"$mcp_intent"})
TOOL_DESCRIPTION_PROPERTIES = frozenset({"$mcp_tool_description", "$mcp_exec_tool_call_description"})


def get_intent_cluster_snapshot(
    team: Team, *, user: User | None, tool: str | None = None
) -> contracts.IntentClusterSnapshot:
    """Return the current intent cluster snapshot for a team, as ``user`` may read it.

    When ``user`` can't read ``$mcp_intent``, every intent string (cluster labels,
    samples, long-tail samples, recurring texts) comes back empty and
    ``intent_text_redacted`` is set. Tool descriptions are blanked the same way.

    ``tool`` narrows clusters, pivot, and overlaps to that tool's slice; the
    coverage meta stays whole-snapshot because it describes the run. Surfaces
    that render one tool use it so they don't download the full blob.

    When no snapshot exists yet, returns an empty IDLE one so callers can
    render the "compute" CTA without distinguishing "missing" from "empty".

    Defensive side effect: any row stuck in COMPUTING past
    STALE_COMPUTING_THRESHOLD is auto-flipped to ERROR so the UI can offer
    a retry. The Temporal activity may have died between writing COMPUTING
    and writing its final status (no worker on the queue, worker OOM, etc.)
    and otherwise has no path back to a usable state.
    """
    MCPIntentClusterSnapshot.objects.filter(
        team=team,
        status=MCPIntentClusterSnapshot.Status.COMPUTING,
        updated_at__lt=timezone.now() - STALE_COMPUTING_THRESHOLD,
    ).update(
        status=MCPIntentClusterSnapshot.Status.ERROR,
        error_message="Clustering didn't finish in time. Retry to start a new run.",
    )

    snapshot = MCPIntentClusterSnapshot.objects.filter(team=team).select_related("last_computed_by").first()
    if snapshot is None:
        return contracts.IntentClusterSnapshot(
            status=MCPIntentClusterSnapshot.Status.IDLE,
            error_message="",
            last_computed_at=None,
            last_computed_by_email="",
            clusters=[],
            computed_with=None,
        )

    blob = snapshot.clusters or {}
    clusters_raw = blob.get("clusters", []) if isinstance(blob, dict) else []
    tools_raw = blob.get("tools", []) if isinstance(blob, dict) else []
    overlaps_raw = blob.get("tool_overlaps", []) if isinstance(blob, dict) else []
    meta_raw = blob.get("computed_with") if isinstance(blob, dict) else None

    # Snapshots persisted before build_snapshot capped its output can hold
    # hundreds of clusters — cap at read time too, keeping the highest-volume
    # ones (the same ranking build_snapshot persists).
    if len(clusters_raw) > MAX_SNAPSHOT_CLUSTERS:
        clusters_raw = sorted(
            (item for item in clusters_raw if isinstance(item, dict)),
            key=lambda item: int(item.get("call_count", 0) or 0),
            reverse=True,
        )[:MAX_SNAPSHOT_CLUSTERS]

    if tool is not None:
        clusters_raw, tools_raw, overlaps_raw = _scope_blob_to_tool(clusters_raw, tools_raw, overlaps_raw, tool)

    long_tail_raw = blob.get("long_tail") if isinstance(blob, dict) else None
    # The recurring list is whole-snapshot automation, not part of any one tool's slice.
    recurring_raw = blob.get("recurring", []) if isinstance(blob, dict) and tool is None else []

    result = contracts.IntentClusterSnapshot(
        status=snapshot.status,
        error_message=snapshot.error_message,
        last_computed_at=snapshot.last_computed_at,
        last_computed_by_email=snapshot.last_computed_by.email if snapshot.last_computed_by else "",
        clusters=[_to_cluster_dto(item) for item in clusters_raw if isinstance(item, dict)],
        computed_with=_to_meta_dto(meta_raw) if isinstance(meta_raw, dict) else None,
        tools=[_to_tool_pivot_dto(item) for item in tools_raw if isinstance(item, dict)],
        tool_overlaps=[_to_overlap_dto(item) for item in overlaps_raw if isinstance(item, dict)],
        long_tail=_to_long_tail_dto(long_tail_raw) if isinstance(long_tail_raw, dict) and tool is None else None,
        recurring=[_to_recurring_dto(item) for item in recurring_raw if isinstance(item, dict)],
    )
    return _redact_restricted_snapshot_text(team, user, result)


def _redact_restricted_snapshot_text(
    team: Team, user: User | None, snapshot: contracts.IntentClusterSnapshot
) -> contracts.IntentClusterSnapshot:
    restricted = split_restricted_property_names(
        get_restricted_properties_with_group_type_index_for_team(user=user, team_id=team.pk)
    ).event
    if TOOL_DESCRIPTION_PROPERTIES & restricted:
        snapshot = dataclasses.replace(
            snapshot, tools=[dataclasses.replace(t, description=None) for t in snapshot.tools]
        )
    if not INTENT_TEXT_PROPERTIES & restricted:
        return snapshot
    return dataclasses.replace(
        snapshot,
        intent_text_redacted=True,
        clusters=[dataclasses.replace(c, label="", sample_intents=[]) for c in snapshot.clusters],
        long_tail=dataclasses.replace(snapshot.long_tail, sample_intents=[]) if snapshot.long_tail else None,
        recurring=[dataclasses.replace(r, intent_text="", sample_variants=[]) for r in snapshot.recurring],
    )


def _to_long_tail_dto(item: dict[str, Any]) -> contracts.IntentClusterLongTail:
    return contracts.IntentClusterLongTail(
        intent_count=int(item.get("intent_count", 0)),
        session_count=int(item.get("session_count", 0)),
        call_count=int(item.get("call_count", 0)),
        error_count=int(item.get("error_count", 0)),
        error_rate_pct=float(item.get("error_rate_pct", 0.0)),
        sample_intents=[str(s) for s in item.get("sample_intents", []) if isinstance(s, str)],
    )


def _to_recurring_dto(item: dict[str, Any]) -> contracts.RecurringIntentEntry:
    return contracts.RecurringIntentEntry(
        intent_text=str(item.get("intent_text", "")),
        session_count=int(item.get("session_count", 0)),
        call_count=int(item.get("call_count", 0)),
        error_count=int(item.get("error_count", 0)),
        error_rate_pct=float(item.get("error_rate_pct", 0.0)),
        variant_count=int(item.get("variant_count", 1)),
        sample_variants=[str(s) for s in item.get("sample_variants", []) if isinstance(s, str)],
    )


# bool is a subclass of int, so the isinstance check has to exclude it explicitly —
# otherwise a boolean in the blob silently coerces to 1.0 / 1 instead of being rejected.
def _opt_float(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _opt_int(value: Any) -> int | None:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _to_cluster_dto(item: dict[str, Any]) -> contracts.IntentCluster:
    journey_raw = item.get("journey")
    return contracts.IntentCluster(
        id=int(item.get("id", 0)),
        label=str(item.get("label", "")),
        intent_count=int(item.get("intent_count", 0)),
        session_count=int(item.get("session_count", 0)),
        call_count=int(item.get("call_count", 0)),
        error_count=int(item.get("error_count", 0)),
        error_rate_pct=float(item.get("error_rate_pct", 0.0)),
        routing_entropy=float(item.get("routing_entropy", 0.0)),
        tool_distribution=[
            contracts.IntentClusterToolEntry(
                tool=str(entry.get("tool", "")),
                count=int(entry.get("count", 0)),
                pct=float(entry.get("pct", 0.0)),
                errors=int(entry.get("errors", 0)),
                error_rate_pct=float(entry.get("error_rate_pct", 0.0)),
            )
            for entry in item.get("tool_distribution", [])
            if isinstance(entry, dict)
        ],
        sample_intents=[str(s) for s in item.get("sample_intents", []) if isinstance(s, str)],
        journey=_to_journey_dto(journey_raw) if isinstance(journey_raw, dict) else None,
        switches=[
            contracts.ClusterSwitch(
                from_tool=str(entry.get("from_tool", "")),
                to_tool=str(entry.get("to_tool", "")),
                count=int(entry.get("count", 0)),
            )
            for entry in item.get("switches", [])
            if isinstance(entry, dict)
        ],
        self_retries=[
            contracts.ClusterSelfRetry(tool=str(entry.get("tool", "")), count=int(entry.get("count", 0)))
            for entry in item.get("self_retries", [])
            if isinstance(entry, dict)
        ],
    )


def _to_tool_pivot_dto(item: dict[str, Any]) -> contracts.ToolPivot:
    return contracts.ToolPivot(
        tool=str(item.get("tool", "")),
        call_count=int(item.get("call_count", 0)),
        error_count=int(item.get("error_count", 0)),
        session_count=int(item.get("session_count", 0)),
        contested_score=_opt_float(item.get("contested_score")),
        advertised_sessions=int(item.get("advertised_sessions", 0)),
        called_when_advertised=int(item.get("called_when_advertised", 0)),
        discovery_rate_pct=_opt_float(item.get("discovery_rate_pct")),
        description=str(item["description"]) if item.get("description") else None,
        # Pre-cap count, so the UI never presents a capped entry list as the whole
        # story. Blobs written before it existed fall back to the entries they have.
        n_clusters_served=_opt_int(item.get("n_clusters_served")) or len(item.get("clusters", [])),
        clusters=[_to_tool_pivot_cluster_dto(entry) for entry in item.get("clusters", []) if isinstance(entry, dict)],
    )


def _to_tool_pivot_cluster_dto(entry: dict[str, Any]) -> contracts.ToolPivotClusterEntry:
    competitor_raw = entry.get("top_competitor")
    return contracts.ToolPivotClusterEntry(
        cluster_id=int(entry.get("cluster_id", 0)),
        calls=int(entry.get("calls", 0)),
        capture_pct=float(entry.get("capture_pct", 0.0)),
        rank=int(entry.get("rank", 0)),
        description_fit=_opt_float(entry.get("description_fit")),
        top_competitor=(
            contracts.ToolPivotCompetitor(
                tool=str(competitor_raw.get("tool", "")), pct=float(competitor_raw.get("pct", 0.0))
            )
            if isinstance(competitor_raw, dict)
            else None
        ),
    )


def _to_overlap_dto(item: dict[str, Any]) -> contracts.ToolOverlap:
    return contracts.ToolOverlap(
        tool_a=str(item.get("tool_a", "")),
        tool_b=str(item.get("tool_b", "")),
        contested_calls=int(item.get("contested_calls", 0)),
        sessions_with_both=int(item.get("sessions_with_both", 0)),
        sessions_with_either=int(item.get("sessions_with_either", 0)),
        top_cluster_id=int(item.get("top_cluster_id", 0)),
    )


def _to_journey_path_dto(path: dict[str, Any]) -> contracts.IntentClusterJourneyPath:
    return contracts.IntentClusterJourneyPath(
        steps=[str(s) if s is not None else None for s in path.get("steps", [])],
        outcome=str(path.get("outcome", "completed")),
        count=int(path.get("count", 0)),
    )


def _to_journey_dto(journey: dict[str, Any]) -> contracts.IntentClusterJourney:
    return contracts.IntentClusterJourney(
        paths=[_to_journey_path_dto(p) for p in journey.get("paths", []) if isinstance(p, dict)],
        total_sessions=int(journey.get("total_sessions", 0)),
        leak=(_to_journey_path_dto(journey["leak"]) if isinstance(journey.get("leak"), dict) else None),
    )


def _to_meta_dto(meta: dict[str, Any]) -> contracts.IntentClusterSnapshotMeta:
    return contracts.IntentClusterSnapshotMeta(
        distance_threshold=float(meta.get("distance_threshold", 0.0)),
        embedding_model=str(meta.get("embedding_model", "")),
        n_intents=int(meta.get("n_intents", 0)),
        n_clusters=int(meta.get("n_clusters", 0)),
        corpus=str(meta["corpus"]) if meta.get("corpus") else None,
        sampled_sessions=_opt_int(meta.get("sampled_sessions")),
        window_sessions=_opt_int(meta.get("window_sessions")),
        session_coverage_pct=_opt_float(meta.get("session_coverage_pct")),
        intent_coverage_pct=_opt_float(meta.get("intent_coverage_pct")),
        imputed_call_pct=_opt_float(meta.get("imputed_call_pct")),
        unattributed_call_pct=_opt_float(meta.get("unattributed_call_pct")),
        corpus_call_coverage_pct=_opt_float(meta.get("corpus_call_coverage_pct")),
        advertisement_coverage_pct=_opt_float(meta.get("advertisement_coverage_pct")),
        n_tools=_opt_int(meta.get("n_tools")),
        dropped_tools=_opt_int(meta.get("dropped_tools")),
        dropped_overlap_pairs=_opt_int(meta.get("dropped_overlap_pairs")),
        description_coverage_pct=_opt_float(meta.get("description_coverage_pct")),
    )


def create_feedback_submission(
    team: Team, created_by: User | None, submission: contracts.CreateFeedbackSubmission
) -> MCPAnalyticsSubmission:
    return MCPAnalyticsSubmission.objects.create(
        team=team,
        created_by=created_by,
        kind=MCPAnalyticsSubmission.Kind.FEEDBACK,
        goal=submission.goal,
        summary=submission.feedback,
        category=submission.category,
        attempted_tool=submission.context.attempted_tool,
        mcp_client_name=submission.context.mcp_client_name,
        mcp_client_version=submission.context.mcp_client_version,
        mcp_protocol_version=submission.context.mcp_protocol_version,
        mcp_transport=submission.context.mcp_transport,
        mcp_session_id=submission.context.mcp_session_id,
        mcp_trace_id=submission.context.mcp_trace_id,
    )


def create_missing_capability_submission(
    team: Team, created_by: User | None, submission: contracts.CreateMissingCapabilitySubmission
) -> MCPAnalyticsSubmission:
    return MCPAnalyticsSubmission.objects.create(
        team=team,
        created_by=created_by,
        kind=MCPAnalyticsSubmission.Kind.MISSING_CAPABILITY,
        goal=submission.goal,
        summary=submission.missing_capability,
        blocked=submission.blocked,
        attempted_tool=submission.context.attempted_tool,
        mcp_client_name=submission.context.mcp_client_name,
        mcp_client_version=submission.context.mcp_client_version,
        mcp_protocol_version=submission.context.mcp_protocol_version,
        mcp_transport=submission.context.mcp_transport,
        mcp_session_id=submission.context.mcp_session_id,
        mcp_trace_id=submission.context.mcp_trace_id,
    )
