from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.schema import PersonsOnEventsMode

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.printer.utils import to_printed_hogql
from posthog.hogql.query import execute_hogql_query
from posthog.hogql.visitor import CloningVisitor

from posthog.clickhouse.client.connection import Workload
from posthog.clickhouse.query_tagging import Product, tag_queries, tags_context
from posthog.dataclasses import frozen
from posthog.errors import (
    ClickHouseEstimatedQueryExecutionTimeTooLong,
    ClickHouseQueryMemoryLimitExceeded,
    ClickHouseQueryTimeOut,
)
from posthog.hogql_queries.ai.ai_column_rewriter import EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES
from posthog.models import Team, User

from products.ai_observability.backend.logic.instrumentation.signal_queries import (
    event_declines_session,
    sdk_generation_identified,
)

from .trace_expression_queries import (
    EVENTS_COLUMNS,
    Aggregate,
    event_is_otel,
    trace_cost,
    trace_errored,
    trace_first_timestamp,
    trace_has,
    trace_identified_person_id,
    trace_latency,
    trace_session_key,
)
from .trace_metrics import NO_TRACES, BucketSize, MetricKey, PeriodTotals, bucket_starts, previous_window
from .trace_selection import TraceSelection, TraceWindow, shift
from .trace_selection_queries import period_traces, selection_database, trace_hash

METRICS_QUERY_NAME = "ai_trace_metrics"
_METRICS_QUERY_SECONDS = 30
_BUCKET_FUNCTIONS = {BucketSize.HOUR: "toStartOfHour", BucketSize.DAY: "toStartOfDay"}
_BUCKET_STEPS = {BucketSize.HOUR: "INTERVAL 1 HOUR", BucketSize.DAY: "INTERVAL 1 DAY"}
# Aggregates over one row per trace. The tile read and each tile's insight query both use them, so the two agree.
_TOTALS = {
    "traces": "count()",
    "errored": "countIf(has_error)",
    "cost": "sum(ifNull(trace_cost, 0))",
    "sessions": "uniqIf(trace_session_key, isNotNull(trace_session_key))",
    "users": "uniqIf(trace_user_id, isNotNull(trace_user_id))",
    "p50_latency_s": "quantile(0.5)(trace_latency_s)",
    "p95_latency_s": "quantile(0.95)(trace_latency_s)",
    "p99_latency_s": "quantile(0.99)(trace_latency_s)",
    "traces_with_cost": "countIf(isNotNull(trace_cost))",
    "traces_with_latency": "countIf(isNotNull(trace_latency_s))",
    "traces_with_session": "countIf(isNotNull(trace_session_key))",
    "traces_declining_session": "countIf(declines_session)",
    "traces_with_identified_generation": "countIf(has_identified_generation)",
    "traces_with_non_otel_generation": "countIf(has_non_otel_generation)",
}
_SERIES = {
    MetricKey.COST: _TOTALS["cost"],
    MetricKey.USERS: _TOTALS["users"],
    MetricKey.SESSIONS: _TOTALS["sessions"],
    MetricKey.TRACES: _TOTALS["traces"],
    # Nullable, so a bucket the fill adds has no error rate, as on the tile, rather than a rate of zero.
    MetricKey.ERROR_RATE: f"{_TOTALS['errored']} / nullIf({_TOTALS['traces']}, 0)",
    MetricKey.P95_LATENCY: _TOTALS["p95_latency_s"],
}


@frozen
class TraceMetricsRows:
    current: PeriodTotals
    previous: PeriodTotals
    buckets: dict[datetime, PeriodTotals]


class TraceMetricsTooHeavyError(Exception):
    pass


_OVERRIDDEN_PERSON_MODES = frozenset(
    {
        PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
        PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
    }
)
_RAW_PERSON_ID = "identified_event_person_id"
_RAW_DISTINCT_ID_HASH = "identified_distinct_id_hash"


def _overrides_persons_after_grouping(team: Team) -> bool:
    # In these modes HogQL reads an event's person through a join on the overrides of its distinct id, and a join under
    # the per-trace grouping makes ClickHouse gather every shard's events on one node, which runs out of memory on long
    # ranges. A trace needs only one person, so the read keeps the person its earliest identified event stored, and the
    # hash of that event's distinct id, and applies the override once per trace.
    return team.person_on_events_mode in _OVERRIDDEN_PERSON_MODES


def _trace_user_values(team: Team, aggregate: Aggregate) -> dict[str, ast.Expr]:
    if not _overrides_persons_after_grouping(team):
        return {"trace_user_id": trace_identified_person_id(EVENTS_COLUMNS, aggregate)}
    stored_person = replace(EVENTS_COLUMNS, person=ast.Field(chain=["event_person_id"]))
    distinct_id_hash = replace(EVENTS_COLUMNS, person=ast.Call(name="cityHash64", args=[EVENTS_COLUMNS.distinct_id]))
    return {
        _RAW_PERSON_ID: trace_identified_person_id(stored_person, aggregate),
        _RAW_DISTINCT_ID_HASH: trace_identified_person_id(distinct_id_hash, aggregate),
    }


def _per_trace_values(team: Team, aggregate: Aggregate) -> dict[str, ast.Expr]:
    return {
        "first_timestamp": trace_first_timestamp(EVENTS_COLUMNS, aggregate),
        "trace_latency_s": trace_latency(EVENTS_COLUMNS, aggregate),
        "trace_cost": trace_cost(EVENTS_COLUMNS, aggregate),
        "has_error": trace_errored(EVENTS_COLUMNS, aggregate),
        "trace_session_key": trace_session_key(EVENTS_COLUMNS, aggregate),
        "declines_session": trace_has(aggregate, event_declines_session(EVENTS_COLUMNS)),
        "has_identified_generation": trace_has(aggregate, sdk_generation_identified(EVENTS_COLUMNS)),
        "has_non_otel_generation": trace_has(
            aggregate,
            parse_expr("event = '$ai_generation' AND NOT {otel}", placeholders={"otel": event_is_otel(EVENTS_COLUMNS)}),
        ),
        **_trace_user_values(team, aggregate),
    }


def _with_trace_users(team: Team, traces: ast.SelectQuery) -> ast.SelectQuery:
    """`traces` with `trace_user_id` in place of the identified event's stored person and distinct id hash."""
    if not _overrides_persons_after_grouping(team):
        return traces
    # Under `join_use_nulls = 0` a trace with no override joins an empty distinct id, the same test HogQL's own
    # `person_id` makes.
    query = parse_select(
        f"""
        SELECT if(notEmpty(overrides.distinct_id), overrides.person_id, traces.{_RAW_PERSON_ID}) AS trace_user_id
        FROM {{traces}} AS traces
        LEFT JOIN (SELECT distinct_id, person_id FROM person_distinct_id_overrides) AS overrides
            ON traces.{_RAW_DISTINCT_ID_HASH} = cityHash64(overrides.distinct_id)
        """,
        placeholders={"traces": traces},
    )
    assert isinstance(query, ast.SelectQuery)
    query.select.extend(
        ast.Alias(alias=column.alias, expr=ast.Field(chain=["traces", column.alias]))
        for column in traces.select
        if isinstance(column, ast.Alias) and column.alias not in (_RAW_PERSON_ID, _RAW_DISTINCT_ID_HASH)
    )
    return query


def _period_traces(team: Team, selection: TraceSelection, previous: TraceWindow | None) -> ast.SelectQuery:
    # Each period holds its traces as the list holds them for that range, so the current Traces and Errors equal the
    # list's counts, and a trace in both periods counts for the current one. One grouping over both periods, keyed by a
    # 64-bit hash of the trace id, holds one small state per trace where a read per period would hold two, and regroup.
    return _with_trace_users(
        team,
        period_traces(
            team,
            selection,
            previous,
            key=ast.Alias(alias="trace_hash", expr=trace_hash()),
            holding=None,
            values=lambda aggregate: _per_trace_values(team, aggregate),
        ),
    )


def last_moment(window: TraceWindow) -> ast.Constant:
    return ast.Constant(value=shift(window.end, -timedelta(microseconds=1)))


def period_bucket(size: BucketSize, moment: ast.Expr, period_start: ast.Expr, period_last_moment: ast.Expr) -> ast.Expr:
    # A moment before its period lands in the period's first bucket, which bucket_starts floors the same way. The
    # period includes its end, and bucket_starts has no bucket starting there, so a moment exactly at the end lands in
    # the last bucket.
    return ast.Call(
        name=_BUCKET_FUNCTIONS[size],
        args=[
            parse_expr(
                "least(greatest({moment}, {start}), {last_moment})",
                placeholders={"moment": moment, "start": period_start, "last_moment": period_last_moment},
            )
        ],
    )


def _metrics_query(team: Team, selection: TraceSelection, size: BucketSize) -> ast.SelectQuery:
    current = selection.window
    previous = previous_window(current)
    period_start = parse_expr(
        "if(in_current, {current_start}, {previous_start})",
        placeholders={
            "current_start": ast.Constant(value=current.start),
            "previous_start": ast.Constant(value=previous.start),
        },
    )
    period_last_moment = parse_expr(
        "if(in_current, {current_last}, {previous_last})",
        placeholders={"current_last": last_moment(current), "previous_last": last_moment(previous)},
    )
    # Each period yields one row per bucket and one total row, the one `grouping(bucket)` marks. p95, sessions and
    # users do not add up across buckets, so the totals come from that row.
    most_rows = len(bucket_starts(previous, size)) + len(bucket_starts(current, size)) + 2
    # Totals sort first, so the LIMIT can only ever cut a bucket row.
    query = parse_select(
        """
        SELECT in_current, {bucket} AS bucket, grouping(bucket) AS is_period_total
        FROM {traces}
        GROUP BY GROUPING SETS ((in_current), (in_current, bucket))
        ORDER BY is_period_total DESC
        LIMIT {most_rows}
        """,
        placeholders={
            "bucket": period_bucket(size, ast.Field(chain=["first_timestamp"]), period_start, period_last_moment),
            "most_rows": ast.Constant(value=most_rows),
            "traces": _period_traces(team, selection, previous),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    query.select.extend(ast.Alias(alias=name, expr=parse_expr(aggregate)) for name, aggregate in _TOTALS.items())
    return query


def _series_query(team: Team, selection: TraceSelection, size: BucketSize, key: MetricKey) -> ast.SelectQuery:
    """The tile's series from the current period's read alone, since the tile read keeps a current trace's row from
    that read. Buckets with no trace are filled in, as the tile's series has them."""
    window = selection.window
    floor = _BUCKET_FUNCTIONS[size]
    # The fill bounds go through the bucket function, so they have the bucket's type, which WITH FILL requires. The
    # end bound may add a bucket past the window, and the LIMIT drops it.
    query = parse_select(
        """
        SELECT {bucket} AS bucket, {value} AS value
        FROM {traces}
        GROUP BY bucket
        ORDER BY bucket WITH FILL FROM {first_bucket} TO {last_bucket} + {step} STEP {step}
        LIMIT {buckets}
        """,
        placeholders={
            "bucket": period_bucket(
                size, ast.Field(chain=["first_timestamp"]), ast.Constant(value=window.start), last_moment(window)
            ),
            "value": parse_expr(_SERIES[key]),
            "traces": _period_traces(team, selection, None),
            "first_bucket": ast.Call(name=floor, args=[ast.Constant(value=window.start)]),
            "last_bucket": ast.Call(name=floor, args=[ast.Constant(value=window.end)]),
            "step": parse_expr(_BUCKET_STEPS[size]),
            "buckets": ast.Constant(value=len(bucket_starts(window, size))),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    return query


class _OverriddenPropertyTypes(CloningVisitor):
    # The tile read types these properties as strings through its query context, which printed HogQL does not carry.
    # A property read would take the team's type for them, and a number type turns a non-numeric id into NULL before
    # any cast. Reading the stored text from the JSON is what the property swapper leaves alone.
    def visit_field(self, node: ast.Field) -> ast.Expr:
        match node.chain:
            case ["properties", str(name)] if EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES.get(name) == "String":
                return parse_expr(
                    "replaceRegexpAll(nullIf(nullIf(JSONExtractRaw(properties, {name}), ''), 'null'), '^\"|\"$', '')",
                    placeholders={"name": ast.Constant(value=name)},
                )
        return super().visit_field(node)


def metrics_insight_queries(team: Team, selection: TraceSelection, size: BucketSize) -> dict[MetricKey, str]:
    """Each tile's series as HogQL to run as an SQL insight. Reads the team's schema from Postgres but runs no
    ClickHouse query."""
    database = selection_database(team, selection) or Database.create_for(team=team)
    return {
        key: to_printed_hogql(
            _OverriddenPropertyTypes().visit(_series_query(team, selection, size, key)), team, database=database
        )
        for key in MetricKey
    }


def _execute(team: Team, user: User | None, selection: TraceSelection, query: ast.SelectQuery) -> list[dict[str, Any]]:
    try:
        with tags_context(product=Product.LLM_ANALYTICS):
            tag_queries(name=METRICS_QUERY_NAME)
            response = execute_hogql_query(
                query=query,
                team=team,
                user=user,
                query_type=METRICS_QUERY_NAME,
                workload=Workload.ONLINE,
                context=HogQLContext(
                    team_id=team.pk,
                    user=user,
                    database=selection_database(team, selection),
                    property_type_overrides=EVENTS_FALLBACK_PROPERTY_TYPE_OVERRIDES,
                ),
                settings=HogQLGlobalSettings(max_execution_time=_METRICS_QUERY_SECONDS, timeout_overflow_mode="throw"),
            )
    except (ClickHouseQueryTimeOut, ClickHouseEstimatedQueryExecutionTimeTooLong) as error:
        raise TraceMetricsTooHeavyError() from error
    except ClickHouseQueryMemoryLimitExceeded as error:
        if error.is_per_query_limit:
            raise TraceMetricsTooHeavyError() from error
        raise
    return [dict(zip(response.columns or [], row)) for row in response.results]


def _totals(row: dict[str, Any]) -> PeriodTotals:
    return PeriodTotals(**{column: row[column] for column in _TOTALS})


def load_trace_metrics(team: Team, user: User | None, selection: TraceSelection, size: BucketSize) -> TraceMetricsRows:
    """ClickHouse floors buckets in the project's zone, so the selection's window must be in that zone too for
    `bucket_starts` to match them. The buckets are keyed by their start in UTC. Leaves out the trace search."""
    rows = _execute(team, user, selection, _metrics_query(team, selection, size))
    periods = {bool(row["in_current"]): _totals(row) for row in rows if row["is_period_total"]}
    return TraceMetricsRows(
        current=periods.get(True, NO_TRACES),
        previous=periods.get(False, NO_TRACES),
        # In the project's zone, the two buckets of the hour a clock goes back would collapse into one key.
        buckets={
            row["bucket"].astimezone(UTC): _totals(row)
            for row in rows
            if row["in_current"] and not row["is_period_total"]
        },
    )
