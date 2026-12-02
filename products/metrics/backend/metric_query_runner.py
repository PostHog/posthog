"""Run time-series queries for one metric.

Aggregate each physical series before combining series.
Metric points store a fingerprint. Series rows store label maps.
Filters use fingerprints, and group-by joins labels after reduction.
"""

import re
import math
import bisect
import datetime as dt
from collections.abc import Iterator, Sequence
from functools import cached_property
from typing import Any, Literal, NamedTuple, Protocol
from zoneinfo import ZoneInfo

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.database.schema.metrics import HOGQL_MAX_BYTES_TO_READ_FOR_METRICS_USER_QUERIES
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.permissions import posthog_feature_flag_enabled

from products.metrics.backend.facade.contracts import MetricFilter, MetricGroupBy, MetricQueryTooManyRowsError
from products.metrics.backend.facade.enums import FilterOp, MetricType
from products.metrics.backend.metrics4_samples import (
    dedupe_points_limit_by,
    metric_name_expr,
    not_stale_marker_expr,
    samples_points_query,
)

AttributeScope = Literal["resource", "attribute", "auto"]

_ALLOWED_ATTRIBUTE_SCOPES: frozenset[str] = frozenset({"resource", "attribute", "auto"})

# Limit bucket rows. Raise an error instead of hiding recent buckets.
_ROW_LIMIT = 10000

# A query without an aggregation returns one line per series. Cap the lines
# so a high-cardinality metric cannot flood the chart or the cluster.
MAX_RAW_SERIES = 100

# Raw rows are one per (series, bucket), so the cap scales with the series cap.
_RAW_ROW_LIMIT = MAX_RAW_SERIES * 1000

# A series record updates every 30 minutes. The one-hour buffer allows late updates.
_SERIES_LAST_SEEN_BUFFER = dt.timedelta(hours=1)

# Limit the query range on the shared ClickHouse cluster.
# Counter and histogram queries read one bucket plus the predecessor lookback.
MAX_QUERY_SPAN = dt.timedelta(days=31)

# These queries use the shared logs cluster. Limit reads.
_QUERY_SETTINGS = HogQLGlobalSettings(
    max_bytes_to_read=HOGQL_MAX_BYTES_TO_READ_FOR_METRICS_USER_QUERIES,
    read_overflow_mode="throw",
)

# Ingestion extracts `service.name` to a column on both metrics tables.
# Map both spellings to that column for filters and group-bys.
_SERVICE_NAME_KEYS: frozenset[str] = frozenset({"service_name", "service.name"})


def attribute_field(name: str, *, scope: AttributeScope = "auto") -> ast.Expr:
    """Return a HogQL AST expression for a metric attribute.

    Labels are in `metric_series`. `scope` selects a resource, attribute, or
    resource-first map. Use an explicit scope to match empty strings.
    Service name always uses the extracted `service_name` column.
    """
    if scope not in _ALLOWED_ATTRIBUTE_SCOPES:
        raise ValueError(f"Unknown attribute scope: {scope!r}")

    if name in _SERVICE_NAME_KEYS:
        return ast.Field(chain=["service_name"])

    name_constant = ast.Constant(value=name)

    # Use `arrayElement`. Subscript syntax is invalid on physical Map columns.
    # It is ClickHouse's Map accessor and returns an empty string for missing keys.
    if scope == "resource":
        return parse_expr("arrayElement(resource_attributes, {name})", placeholders={"name": name_constant})
    if scope == "attribute":
        return parse_expr("arrayElement(attributes, {name})", placeholders={"name": name_constant})
    return parse_expr(
        "if(arrayElement(resource_attributes, {name}) != '', arrayElement(resource_attributes, {name}), arrayElement(attributes, {name}))",
        placeholders={"name": name_constant},
    )


class FieldResolver(Protocol):
    def __call__(self, name: str, *, scope: AttributeScope = "auto") -> ast.Expr: ...


def _series_key_expr() -> ast.Expr:
    """Return the key for one physical series.

    Ingestion includes name, type, service, and labels. It excludes
    `posthog.original_timestamp`.
    """
    return ast.Field(chain=["series_fingerprint"])


def _aggregation_expr(name: str, value: ast.Expr) -> ast.Expr:
    """Return a HogQL AST for cross-series aggregation.

    The inner query returns one value per series. This prevents scrape rate
    from changing the result. `count` therefore counts series.
    """
    if name == "sum":
        return ast.Call(name="sum", args=[value])
    if name == "avg":
        return ast.Call(name="avg", args=[value])
    if name == "count":
        return ast.Call(name="count", args=[])
    if name == "min":
        return ast.Call(name="min", args=[value])
    if name == "max":
        return ast.Call(name="max", args=[value])
    if name == "p95":
        return ast.Call(name="quantile", params=[ast.Constant(value=0.95)], args=[value])
    raise ValueError(f"Unsupported aggregation: {name!r}")


def _finite_or_none(value: float | None) -> float | None:
    """Return null for non-finite values so clients render a gap."""
    if value is None or not math.isfinite(value):
        return None
    return value


_ALLOWED_AGGREGATIONS: frozenset[str] = frozenset(
    {"sum", "avg", "count", "min", "max", "p95", "rate", "increase", "histogram_quantile"}
)

_ALLOWED_RANGE_FUNCTIONS: frozenset[str] = frozenset({"rate", "increase"})

# Range functions over the observation count of a histogram or summary, not its running sum.
_COUNT_RANGE_FUNCTIONS: dict[str, str] = {"count_rate": "rate", "count_increase": "increase"}
_COUNTED_METRIC_TYPES: frozenset[str] = frozenset(
    {MetricType.HISTOGRAM.value, MetricType.EXPONENTIAL_HISTOGRAM.value, MetricType.SUMMARY.value}
)

# Derive this from the contract enum to match ingestion values.
_ALLOWED_METRIC_TYPES: frozenset[str] = frozenset(t.value for t in MetricType)


def _histogram_quantile(quantile: float, bounds: list[float], counts: list[float]) -> float:
    """Calculate a Prometheus-style quantile from bounded bucket counts.

    Interpolate in the selected bucket. Clamp overflow to the highest bound.
    """
    total = sum(counts)
    if total <= 0 or not bounds:
        return 0.0
    rank = quantile * total
    cumulative = 0.0
    for index, count in enumerate(counts):
        cumulative += count
        if cumulative >= rank:
            if index >= len(bounds):
                return bounds[-1]
            upper = bounds[index]
            lower = bounds[index - 1] if index > 0 else min(0.0, bounds[0])
            if count == 0:
                return upper
            return lower + (upper - lower) * (rank - (cumulative - count)) / count
    return bounds[-1]


class MergedDistribution(NamedTuple):
    bounds: list[float]
    counts: list[float]
    # The edges the quantile estimate is accurate to; see `_resolution_edges`.
    resolution_bounds: list[float]
    fingerprints: set[int]
    # Distinct explicit bucket layouts merged. Exponential layouts shift between emissions, so they don't count.
    layout_count: int


@frozen
class _Histogram:
    bounds: list[float]
    counts: list[float]


@frozen
class _SourceBucket:
    lower: float
    upper: float
    count: float


def _exponential_upper_edges(bounds: list[float], counts: list[Any]) -> tuple[list[float], list[Any]]:
    """Convert an exponential histogram's stored edges into ascending upper edges for the quantile.

    Ingest stores the zero bucket as 0, then for each negative bucket `[-base**(i+1), -base**i)` its edge
    nearest zero, then for each positive bucket `(base**i, base**(i+1)]` its lower edge. Consecutive
    stored edges give `base`. A sign with only one bucket gives no `base`, so that bucket becomes zero-width
    at its stored edge, which is inside its true range. Empty buckets fill the gaps between ranges.

    A bucket shares its inner edge with its neighbor, so that edge reuses the neighbor's exact stored
    value instead of recomputing it as `bound * base`: the two can differ in the last bit, which makes
    the edges stop being sorted. Only the outermost bucket on each side has no neighbor to reuse, so it
    falls back to the computed edge.
    """
    negative = [(bound, count) for bound, count in zip(bounds, counts) if bound < 0]
    positive = [(bound, count) for bound, count in zip(bounds, counts) if bound > 0]
    buckets: list[tuple[float, float, Any]] = [(0.0, 0.0, count) for bound, count in zip(bounds, counts) if bound == 0]
    if negative:
        base = negative[1][0] / negative[0][0] if len(negative) > 1 else 1.0
        buckets += [
            (negative[i + 1][0] if i + 1 < len(negative) else bound * base, bound, count)
            for i, (bound, count) in enumerate(negative)
        ]
    if positive:
        base = positive[1][0] / positive[0][0] if len(positive) > 1 else 1.0
        buckets += [
            (bound, positive[i + 1][0] if i + 1 < len(positive) else bound * base, count)
            for i, (bound, count) in enumerate(positive)
        ]
    buckets.sort(key=lambda bucket: (bucket[1], bucket[0]))

    edges: list[float] = []
    ascending: list[Any] = []
    for lower, upper, count in buckets:
        previous = edges[-1] if edges else min(0.0, upper)
        if lower != previous:
            edges.append(lower)
            ascending.append(0)
        edges.append(upper)
        ascending.append(count)
    return edges, ascending


def _source_buckets(bounds: Sequence[float], counts: Sequence[float]) -> Iterator[_SourceBucket]:
    """Yield the edges and count of each bucket that holds observations.

    Counts past the last edge are the overflow bucket, whose upper edge is infinite. With no edges at
    all, every observation is in one bucket that is open at both ends.
    """
    for index, count in enumerate(counts):
        if not count:
            continue
        if index >= len(bounds):
            yield _SourceBucket(lower=bounds[-1] if bounds else -math.inf, upper=math.inf, count=count)
        else:
            yield _SourceBucket(
                lower=bounds[index - 1] if index > 0 else min(0.0, bounds[0]), upper=bounds[index], count=count
            )


def _row_distribution(row: Sequence[Any], group_count: int) -> _Histogram:
    """Bounds and counts for one `_build_histogram_query` row, as ascending upper edges.

    Converts an exponential histogram's stored lower edges to upper edges; other layouts are
    already upper edges and pass through unchanged.
    """
    bounds, counts = list(row[1 + group_count]), list(row[2 + group_count])
    if row[4 + group_count] == MetricType.EXPONENTIAL_HISTOGRAM.value:
        bounds, counts = _exponential_upper_edges(bounds, counts)
    return _Histogram(bounds=bounds, counts=counts)


def _merge_histograms(distributions: Sequence[_Histogram]) -> _Histogram:
    """Merge bucket counts of different layouts onto the union of their edges.

    A source bucket spreads over the union buckets it covers, in proportion to their width, which is the
    same linear assumption the quantile interpolation makes. A source overflow bucket goes to the next
    union bucket above its lowest edge, so its quantile stays near that edge as Prometheus reports it.
    One sweep over the bucket ends keeps the work near-linear in the number of source buckets.
    """
    layouts = {tuple(distribution.bounds) for distribution in distributions}
    if len(layouts) == 1:
        width = max(len(distribution.counts) for distribution in distributions)
        merged = [0.0] * width
        for distribution in distributions:
            for index, count in enumerate(distribution.counts):
                merged[index] += count
        return _Histogram(bounds=list(next(iter(layouts))), counts=merged)

    edges = sorted({bound for layout in layouts for bound in layout})
    merged = [0.0] * (len(edges) + 1)
    density_changes: dict[float, float] = {}
    open_changes: dict[float, int] = {}
    for distribution in distributions:
        for bucket in _source_buckets(distribution.bounds, distribution.counts):
            lower, upper = bucket.lower, bucket.upper
            if upper == math.inf:
                merged[bisect.bisect_right(edges, lower)] += bucket.count
            elif upper <= lower:
                merged[bisect.bisect_left(edges, upper)] += bucket.count
            else:
                density = bucket.count / (upper - lower)
                density_changes[lower] = density_changes.get(lower, 0.0) + density
                density_changes[upper] = density_changes.get(upper, 0.0) - density
                open_changes[lower] = open_changes.get(lower, 0) + 1
                open_changes[upper] = open_changes.get(upper, 0) - 1

    density = 0.0
    open_buckets = 0
    # The union edges split the sweep too, so each segment lies inside one union bucket.
    positions = sorted({*density_changes, *edges})
    for position, following in zip(positions, positions[1:]):
        open_buckets += open_changes.get(position, 0)
        # Reset when no bucket is open, so float error cannot leave a tiny density behind.
        density = density + density_changes.get(position, 0.0) if open_buckets else 0.0
        if density > 0:
            merged[bisect.bisect_left(edges, following)] += density * (following - position)
    return _Histogram(bounds=edges, counts=merged)


def _resolution_edges(distributions: Sequence[_Histogram], edges: list[float]) -> list[float]:
    """The merged edges that no source bucket with observations straddles.

    Splitting a coarse bucket onto finer edges adds no precision, so only these edges tell how close
    the quantile estimate is to the true value.
    """
    coverage = [0] * (len(edges) + 1)
    for distribution in distributions:
        for bucket in _source_buckets(distribution.bounds, distribution.counts):
            start = bisect.bisect_right(edges, bucket.lower)
            end = len(edges) if bucket.upper == math.inf else bisect.bisect_left(edges, bucket.upper)
            if start < end:
                coverage[start] += 1
                coverage[end] -= 1
    resolution: list[float] = []
    straddled = 0
    for index, edge in enumerate(edges):
        straddled += coverage[index]
        if not straddled:
            resolution.append(edge)
    return resolution


# Target about 60 chart buckets.
_TARGET_BUCKET_COUNT = 60

# Upper bound on buckets in one query. A finer interval is coarsened to stay under it.
_MAX_BUCKET_COUNT = 500

# List intervals from finest to coarsest.
_INTERVAL_LADDER: list[tuple[str, dt.timedelta, ast.Call]] = [
    ("second_15", dt.timedelta(seconds=15), ast.Call(name="toIntervalSecond", args=[ast.Constant(value=15)])),
    ("second_30", dt.timedelta(seconds=30), ast.Call(name="toIntervalSecond", args=[ast.Constant(value=30)])),
    ("minute", dt.timedelta(minutes=1), ast.Call(name="toIntervalMinute", args=[ast.Constant(value=1)])),
    ("minute_5", dt.timedelta(minutes=5), ast.Call(name="toIntervalMinute", args=[ast.Constant(value=5)])),
    ("minute_15", dt.timedelta(minutes=15), ast.Call(name="toIntervalMinute", args=[ast.Constant(value=15)])),
    ("minute_30", dt.timedelta(minutes=30), ast.Call(name="toIntervalMinute", args=[ast.Constant(value=30)])),
    ("hour", dt.timedelta(hours=1), ast.Call(name="toIntervalHour", args=[ast.Constant(value=1)])),
    ("hour_6", dt.timedelta(hours=6), ast.Call(name="toIntervalHour", args=[ast.Constant(value=6)])),
    ("day", dt.timedelta(days=1), ast.Call(name="toIntervalDay", args=[ast.Constant(value=1)])),
    ("week", dt.timedelta(weeks=1), ast.Call(name="toIntervalWeek", args=[ast.Constant(value=1)])),
]


def _pick_interval(
    date_from: dt.datetime, date_to: dt.datetime, target_bucket_count: int = _TARGET_BUCKET_COUNT
) -> str:
    """Pick the finest interval that keeps bucket count at or below the target."""
    span = date_to - date_from
    for name, step, _ in _INTERVAL_LADDER:
        if span / step <= target_bucket_count:
            return name
    return _INTERVAL_LADDER[-1][0]


def _resolve_interval(date_from: dt.datetime, date_to: dt.datetime, interval: str | None) -> str:
    """Return the requested interval (or the auto pick), raised to the finest step that keeps
    the bucket count within `_MAX_BUCKET_COUNT`."""
    names = [name for name, _, _ in _INTERVAL_LADDER]
    if interval is not None and interval not in names:
        raise ValueError(f"Unknown interval: {interval!r}")
    index = names.index(interval or _pick_interval(date_from, date_to))
    span = date_to - date_from
    while index < len(names) - 1 and span / _INTERVAL_LADDER[index][1] > _MAX_BUCKET_COUNT:
        index += 1
    return names[index]


def _interval_expr(name: str) -> ast.Call:
    for entry_name, _, expr in _INTERVAL_LADDER:
        if entry_name == name:
            return expr
    raise ValueError(f"Unknown interval: {name!r}")


def _interval_step(name: str) -> dt.timedelta:
    for entry_name, step, _ in _INTERVAL_LADDER:
        if entry_name == name:
            return step
    raise ValueError(f"Unknown interval: {name!r}")


def _align_to_interval(timestamp: dt.datetime, interval: str, *, tzinfo: ZoneInfo) -> dt.datetime:
    """Floor a timestamp to the ClickHouse bucket grid.

    Use the project timezone to keep the first bucket complete. Do not use
    `interval_specs.align`, which uses different week and sub-hour rules.
    """
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=dt.UTC)
    local = timestamp.astimezone(tzinfo)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if interval == "week":
        # ClickHouse week intervals start on Monday. `toStartOfWeek` defaults to Sunday.
        return (midnight - dt.timedelta(days=midnight.weekday())).astimezone(dt.UTC)
    if interval == "day":
        return midnight.astimezone(dt.UTC)
    # Use elapsed time from local midnight. This keeps DST boundaries aligned.
    step = _interval_step(interval)
    return midnight.astimezone(dt.UTC) + (local.astimezone(dt.UTC) - midnight.astimezone(dt.UTC)) // step * step


# Use Prometheus's default lookback. It supports scrapes slower than a bucket.
# A five-minute lookback reads the same hourly granules as a shorter one.
_MIN_COUNTER_LOOKBACK = dt.timedelta(minutes=5)


def counter_lookback(interval: str) -> dt.timedelta:
    """Return the counter and histogram predecessor lookback.

    The first in-range sample needs its prior sample. Queries remove pre-range
    rows before returning results. Diagnostics uses the same lookback.
    """
    return max(_interval_step(interval), _MIN_COUNTER_LOOKBACK)


def _filter_condition(filter: MetricFilter, field_for: FieldResolver = attribute_field) -> ast.Expr:
    """Return one label predicate as a HogQL boolean expression.

    Negative matchers include missing map keys, as in Prometheus.
    """
    field = field_for(filter.key, scope=filter.scope.value)
    if filter.op in (FilterOp.REGEX, FilterOp.NOT_REGEX):
        # Return 400 for invalid patterns. Python accepts all valid RE2 syntax.
        try:
            re.compile(filter.value)
        except re.error as exc:
            raise ValueError(f"Invalid regular expression for filter {filter.key!r}: {exc}")
    placeholders: dict[str, ast.Expr] = {"field": field, "value": ast.Constant(value=filter.value)}
    if filter.op == FilterOp.EQ:
        return parse_expr("{field} = {value}", placeholders=placeholders)
    if filter.op == FilterOp.NEQ:
        return parse_expr("{field} != {value}", placeholders=placeholders)
    if filter.op == FilterOp.REGEX:
        return parse_expr("match({field}, {value})", placeholders=placeholders)
    if filter.op == FilterOp.NOT_REGEX:
        return parse_expr("not match({field}, {value})", placeholders=placeholders)
    raise ValueError(f"Unsupported filter op: {filter.op!r}")


def filters_expr(filters: Sequence[MetricFilter], *, field_for: FieldResolver = attribute_field) -> ast.Expr:
    """AND of all filter conditions; TRUE when there are none.

    `field_for` resolves a label key to the expression it compares, for tables other than `metrics`.
    """
    if not filters:
        return ast.Constant(value=True)
    conditions = [_filter_condition(f, field_for) for f in filters]
    if len(conditions) == 1:
        return conditions[0]
    return ast.And(exprs=conditions)


def time_range_expr(date_from: dt.datetime, date_to: dt.datetime) -> ast.Expr:
    """Limit a `metrics` read to `[date_from, date_to)`.

    Timestamp gives the exact range. UTC `time_bucket` lets ClickHouse skip
    granules.
    """
    return parse_expr(
        """
            timestamp >= {date_from}
            AND timestamp < {date_to}
            AND time_bucket >= {bucket_from}
            AND time_bucket <= {bucket_to}
        """,
        placeholders={
            "date_from": ast.Constant(value=date_from),
            "date_to": ast.Constant(value=date_to),
            "bucket_from": ast.Constant(value=_utc_hour(date_from)),
            "bucket_to": ast.Constant(value=_utc_hour(date_to)),
        },
    )


# Drops points that a replayed Kafka batch wrote twice. Off until its query cost is measured.
METRICS_QUERY_DEDUPE_POINTS_FLAG = "metrics-query-dedupe-points"


def dedupe_points_enabled(team: Team) -> bool:
    return posthog_feature_flag_enabled(
        METRICS_QUERY_DEDUPE_POINTS_FLAG,
        str(team.uuid),
        organization_id=team.organization_id,
        team_id=team.pk,
        only_evaluate_locally=True,
    )


def _utc_hour(value: dt.datetime) -> dt.datetime:
    return value.astimezone(dt.UTC).replace(minute=0, second=0, microsecond=0)


def points_query(
    *,
    from_samples: bool,
    columns: Sequence[str],
    metric_names: Sequence[str] | None,
    date_from: dt.datetime,
    date_to: dt.datetime,
    timezone: str,
    row_filters: Sequence[ast.Expr] = (),
    point_filters: Sequence[ast.Expr] = (),
    samples_row_filters: Sequence[ast.Expr] = (),
    dedupe_points: bool = False,
) -> ast.SelectQuery:
    """Return one row per metric point in `[date_from, date_to)`.

    `from_samples` reads `metric_samples`. Use it only when the range starts at
    or after the metrics4 cut-over. Otherwise read the `metrics` view.
    `row_filters` can use only columns that are constant in a series-hour.
    `samples_row_filters` apply only to `metric_samples`, for example array lookups.
    `dedupe_points` drops exact copies of a point, as written by a replayed Kafka batch.
    Neither source returns Prometheus stale markers.
    """
    if from_samples:
        return samples_points_query(
            columns=columns,
            metric_names=metric_names,
            date_from=date_from,
            date_to=date_to,
            timezone=timezone,
            row_filters=[*row_filters, *samples_row_filters],
            point_filters=point_filters,
            dedupe_points=dedupe_points,
        )
    query = parse_select(
        "SELECT 1 FROM posthog.metrics WHERE {name_filter} AND {time_range}",
        placeholders={"name_filter": metric_name_expr(metric_names), "time_range": time_range_expr(date_from, date_to)},
    )
    assert isinstance(query, ast.SelectQuery) and query.where is not None
    query.select = [ast.Field(chain=[column]) for column in columns]
    query.where = ast.And(exprs=[query.where, not_stale_marker_expr(), *row_filters, *point_filters])
    if dedupe_points:
        query.limit_by = dedupe_points_limit_by([column for column in columns if column != "series_fingerprint"])
    return query


def type_filter_expr(metric_type: str | None) -> ast.Expr:
    """Limit rows to one metric type.

    The same name can have distinct counter and gauge series. Return true when
    no type was requested.
    """
    if metric_type is None:
        return ast.Constant(value=True)
    return parse_expr("metric_type = {metric_type}", placeholders={"metric_type": ast.Constant(value=metric_type)})


def _active_since_expr(date_from: dt.datetime | None) -> ast.Expr:
    """Bound a `metric_series` read to series that could have later samples.

    Keep a one-hour buffer for delayed series updates. `metric_series2` indexes
    `last_seen`, so the bound skips old parts.

    TRUE when `date_from` is None, for callers (the bucket decomposition) that
    want every series regardless of when it was last seen.
    """
    if date_from is None:
        return ast.Constant(value=True)
    return parse_expr(
        "last_seen >= {date_from}",
        placeholders={"date_from": ast.Constant(value=date_from - _SERIES_LAST_SEEN_BUFFER)},
    )


def _inf_expr() -> ast.Expr:
    return parse_expr("assumeNotNull(toFloat('inf'))")


def _metric_names_expr(metric_name: str | Sequence[str]) -> ast.Expr:
    return metric_name_expr((metric_name,) if isinstance(metric_name, str) else tuple(metric_name))


def series_label_keys_query(
    metric_names: Sequence[str],
    filters: Sequence[MetricFilter],
    date_from: dt.datetime,
    *,
    bucket_name: str | None = None,
) -> ast.SelectQuery:
    """Return one hash of the full label set for each series of `metric_names`.

    Series of different names or types that carry the same labels get the same key.
    Like the series fingerprint, the key leaves out `posthog.original_timestamp`.

    With `bucket_name`, the series of that name are classic histogram buckets: their key also
    leaves out `le`, so every bucket of one histogram gets the key of its folded rows, and the
    `le` column gives each bucket's upper edge. `le` is NULL for other series and for a value
    that is not a number.
    """
    query = parse_select(
        """
            SELECT
                series_fingerprint,
                any(cityHash64(tuple(
                    service_name,
                    arraySort(arrayZip(mapKeys(resource_attributes), mapValues(resource_attributes))),
                    arraySort(arrayFilter(
                        pair -> tupleElement(pair, 1) != 'posthog.original_timestamp'
                            AND NOT (metric_name = {bucket_name} AND tupleElement(pair, 1) = 'le'),
                        arrayZip(mapKeys(attributes), mapValues(attributes))
                    ))
                ))) AS label_key
            FROM posthog.metric_series
            WHERE {metric_name}
              AND {active_since}
              AND {filters}
            GROUP BY series_fingerprint
        """,
        placeholders={
            "metric_name": _metric_names_expr(metric_names),
            "bucket_name": ast.Constant(value=bucket_name or ""),
            "active_since": _active_since_expr(date_from),
            "filters": filters_expr(filters),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    if bucket_name is not None:
        # Capture writes `le` in Go's shortest float format, so the overflow bucket is `+Inf`.
        query.select.append(
            ast.Alias(
                alias="le",
                expr=parse_expr(
                    """
                        any(if(
                            metric_name = {bucket_name},
                            if(arrayElement(attributes, 'le') = '+Inf', {inf}, toFloat(arrayElement(attributes, 'le'))),
                            NULL
                        ))
                    """,
                    placeholders={"bucket_name": ast.Constant(value=bucket_name), "inf": _inf_expr()},
                ),
            )
        )
    return query


def series_scope_expr(
    metric_name: str | Sequence[str],
    filters: Sequence[MetricFilter],
    date_from: dt.datetime | None = None,
    *,
    metric_type: str | None = None,
    limit: int | None = None,
) -> ast.Expr:
    """Limit `metrics` rows to series that match label filters.

    Labels are in `metric_series`, so filters select matching fingerprints.
    Without filters, points with missing series rows still count.

    `limit` keeps only that many series, the most recently seen first. It
    always reads `metric_series`, so a series without a row there is dropped.
    """
    if not filters and limit is None:
        return ast.Constant(value=True)
    query = parse_select(
        """
            SELECT series_fingerprint
            FROM posthog.metric_series
            WHERE {metric_name}
              AND {active_since}
              AND {filters}
              AND {metric_type}
            GROUP BY series_fingerprint
        """,
        placeholders={
            "metric_name": _metric_names_expr(metric_name),
            "active_since": _active_since_expr(date_from),
            "filters": filters_expr(filters),
            "metric_type": type_filter_expr(metric_type),
        },
    )
    assert isinstance(query, ast.SelectQuery)
    if limit is not None:
        query.order_by = [
            ast.OrderExpr(expr=parse_expr("max(last_seen)"), order="DESC"),
            ast.OrderExpr(expr=ast.Field(chain=["series_fingerprint"]), order="ASC"),
        ]
        query.limit = ast.Constant(value=limit)
    return ast.CompareOperation(op=ast.CompareOperationOp.In, left=ast.Field(chain=["series_fingerprint"]), right=query)


def series_labels_query(metric_name: str, date_from: dt.datetime | None = None) -> ast.SelectQuery:
    """Return full label maps for each metric series.

    Group rows to avoid duplicate joins. `date_from` limits active series.
    Without it, return every series for bucket decomposition.
    """
    query = parse_select(
        """
            SELECT
                series_fingerprint,
                any(service_name) AS service_name,
                any(attributes) AS attributes,
                any(resource_attributes) AS resource_attributes
            FROM posthog.metric_series
            WHERE metric_name = {metric_name}
              AND {active_since}
            GROUP BY series_fingerprint
        """,
        placeholders={"metric_name": ast.Constant(value=metric_name), "active_since": _active_since_expr(date_from)},
    )
    assert isinstance(query, ast.SelectQuery)
    return query


def series_group_labels_query(
    metric_name: str | Sequence[str], group_by: Sequence[MetricGroupBy], date_from: dt.datetime | None = None
) -> ast.SelectQuery:
    """Return group-by labels for each series as `group_0`, `group_1`, and so on.

    Read only the group labels to avoid joining full maps. `any()` is safe
    because labels are constant within a series.
    """
    query = parse_select(
        """
            SELECT series_fingerprint
            FROM posthog.metric_series
            WHERE {metric_name}
              AND {active_since}
            GROUP BY series_fingerprint
        """,
        placeholders={"metric_name": _metric_names_expr(metric_name), "active_since": _active_since_expr(date_from)},
    )
    assert isinstance(query, ast.SelectQuery)
    for index, group in enumerate(group_by):
        label = ast.Call(name="toString", args=[attribute_field(group.key, scope=group.scope.value)])
        query.select.append(ast.Alias(alias=f"group_{index}", expr=ast.Call(name="any", args=[label])))
    return query


class MetricQueryRunner:
    """Run the query on the `metrics` view, which also reads `metrics2` data before the cut-over."""

    reads_samples: bool = False

    def __init__(
        self,
        team: Team,
        metric_name: str,
        aggregation: str | None,
        date_from: dt.datetime,
        date_to: dt.datetime,
        filters: Sequence[MetricFilter] = (),
        group_by: Sequence[MetricGroupBy] = (),
        interval: str | None = None,
        quantile: float | None = None,
        metric_type: str | None = None,
        range_function: str | None = None,
        max_series_fingerprints: int | None = None,
    ) -> None:
        """`aggregation=None` returns one row per series and bucket, for at most `MAX_RAW_SERIES` series.

        `max_series_fingerprints` caps each row's `series_fingerprints` to its smallest values, so a caller that
        only needs a sample does not receive every series of a bucket.

        The legacy `rate` and `increase` aggregations mean a range function with a sum across series.
        `count_rate` and `count_increase` are the same over the `count` column of histogram and summary rows.
        """
        self.counter_column = "value"
        if aggregation in _COUNT_RANGE_FUNCTIONS:
            if range_function is not None:
                raise ValueError(f"range_function cannot combine with the {aggregation} aggregation")
            if metric_type is not None and metric_type not in _COUNTED_METRIC_TYPES:
                raise ValueError(f"{aggregation} needs a histogram or summary metric, not {metric_type!r}")
            aggregation, range_function = "sum", _COUNT_RANGE_FUNCTIONS[aggregation]
            self.counter_column = "count"
        elif aggregation in _ALLOWED_RANGE_FUNCTIONS:
            if range_function is not None:
                raise ValueError("range_function cannot combine with the rate or increase aggregation")
            aggregation, range_function = "sum", aggregation
        if aggregation is not None and aggregation not in _ALLOWED_AGGREGATIONS:
            raise ValueError(f"Unsupported aggregation: {aggregation!r}")
        if range_function is not None and range_function not in _ALLOWED_RANGE_FUNCTIONS:
            raise ValueError(f"Unsupported range function: {range_function!r}")
        if aggregation is None and group_by:
            raise ValueError("group_by needs an aggregation; without one every series stays separate")
        if aggregation == "histogram_quantile" and range_function is not None:
            raise ValueError("histogram_quantile cannot combine with a range function")
        if metric_type is not None and metric_type not in _ALLOWED_METRIC_TYPES:
            raise ValueError(f"Unknown metric_type: {metric_type!r}")
        if date_to <= date_from:
            raise ValueError("date_to must be after date_from")
        if date_to - date_from > MAX_QUERY_SPAN:
            raise ValueError(f"date range too wide; the maximum span is {MAX_QUERY_SPAN.days} days")
        if aggregation == "histogram_quantile":
            if quantile is None or not 0.0 < quantile < 1.0:
                raise ValueError("histogram_quantile requires a quantile in (0, 1)")

        self.team = team
        self.metric_name = metric_name
        self.aggregation = aggregation
        self.range_function = range_function
        self.interval = _resolve_interval(date_from, date_to, interval)
        # Start at the bucket boundary so the first bucket is complete.
        self.date_from = _align_to_interval(date_from, self.interval, tzinfo=team.timezone_info)
        self.date_to = date_to
        self.filters = tuple(filters)
        self.group_by = tuple(group_by)
        self.quantile = quantile
        self.metric_type = metric_type
        self.max_series_fingerprints = max_series_fingerprints

    @property
    def scan_from(self) -> dt.datetime:
        """The earliest point time that the query reads, including the predecessor lookback."""
        if self.range_function is not None or self.aggregation == "histogram_quantile":
            return self.date_from - counter_lookback(self.interval)
        return self.date_from

    def run(self) -> list[dict[str, Any]]:
        """Bucketed rows: `{"time", "value", "labels", "series_fingerprints"}`.
        `labels` carries one entry per group_by key (always `{}` without
        group_by). `series_fingerprints` lists the physical series the bucket
        aggregated, so the facade can resolve per-series attributes (unit)
        honestly even when the bucket merged several series."""
        if self.aggregation == "histogram_quantile":
            return self._run_histogram_quantile()
        if self.range_function is not None:
            query = self._build_counter_query()
        else:
            query = self._build_simple_query()

        response = execute_hogql_query(
            query_type="MetricQuery",
            query=query,
            team=self.team,
            workload=Workload.METRICS,
            settings=_QUERY_SETTINGS,
        )
        self._raise_on_truncation(response.results)

        group_count = len(self.group_by)
        rows: list[dict[str, Any]] = []
        for row in response.results:
            rows.append(
                {
                    "time": row[0].isoformat() if isinstance(row[0], dt.datetime) else row[0],
                    "value": _finite_or_none(row[1 + group_count]),
                    "labels": {group.key: row[1 + index] for index, group in enumerate(self.group_by)},
                    "series_fingerprints": row[2 + group_count],
                }
            )
        return rows

    @property
    def _row_limit(self) -> int:
        return _RAW_ROW_LIMIT if self.aggregation is None else _ROW_LIMIT

    def _run_histogram_quantile(self) -> list[dict[str, Any]]:
        """Calculate quantiles from the distributions that ClickHouse sums."""
        return self.quantile_rows(self.histogram_rows())

    def histogram_rows(self) -> list[Any]:
        """The summed distributions, one row per (time, *group labels, bounds, metric type):
        `(time, *group labels, bounds, counts, series_fingerprints, metric_type)`."""
        response = execute_hogql_query(
            query_type="MetricQuery",
            query=self._bound_series_fingerprints(self._build_histogram_query()),
            team=self.team,
            workload=Workload.METRICS,
            settings=_QUERY_SETTINGS,
        )
        self._raise_on_truncation(response.results)
        return response.results

    def quantile_rows(self, results: list[Any]) -> list[dict[str, Any]]:
        """Bucketed quantile rows from rows shaped like `histogram_rows`."""
        assert self.quantile is not None
        rows: list[dict[str, Any]] = []
        for key, merged in self.merged_distributions(results).items():
            bounds, counts = merged.bounds, merged.counts
            if sum(counts) <= 0:
                # The bucket has no computable increase. Return a gap, not zero.
                continue
            rows.append(
                {
                    "time": key[0].isoformat() if isinstance(key[0], dt.datetime) else key[0],
                    "value": _finite_or_none(_histogram_quantile(self.quantile, bounds, counts)),
                    "labels": {group.key: key[1 + index] for index, group in enumerate(self.group_by)},
                    "series_fingerprints": sorted(merged.fingerprints),
                    "histogram_bounds": merged.resolution_bounds,
                    "histogram_layout_count": merged.layout_count,
                }
            )
        return rows

    def merged_distributions(
        self, results: list[Any], edges: Sequence[float] = ()
    ) -> dict[tuple[Any, ...], MergedDistribution]:
        """Merge the rows of `_build_histogram_query` into one distribution per (time, *group labels).

        Each row holds one bucket layout. Exponential layouts move between emissions and custom
        buckets differ per series, so the layouts of one time bucket merge before the quantile.
        Pass `edges` to merge every distribution onto at least those edges.
        """
        group_count = len(self.group_by)
        layouts: dict[tuple[Any, ...], list[_Histogram]] = {}
        fingerprints: dict[tuple[Any, ...], set[int]] = {}
        explicit_layouts: dict[tuple[Any, ...], set[tuple[float, ...]]] = {}
        for row in results:
            key = tuple(row[: 1 + group_count])
            layouts.setdefault(key, []).append(_row_distribution(row, group_count))
            fingerprints.setdefault(key, set()).update(row[3 + group_count])
            if row[4 + group_count] != MetricType.EXPONENTIAL_HISTOGRAM.value:
                explicit_layouts.setdefault(key, set()).add(tuple(row[1 + group_count]))
        extra = [_Histogram(bounds=list(edges), counts=[0.0] * (len(edges) + 1))] if edges else []
        merged: dict[tuple[Any, ...], MergedDistribution] = {}
        for key, distributions in layouts.items():
            histogram = _merge_histograms([*distributions, *extra])
            merged[key] = MergedDistribution(
                bounds=histogram.bounds,
                counts=histogram.counts,
                resolution_bounds=_resolution_edges(distributions, histogram.bounds),
                fingerprints=fingerprints[key],
                layout_count=len(explicit_layouts.get(key, ())),
            )
        return merged

    def histogram_edges(self, results: list[Any]) -> list[float]:
        """The union of the bucket upper edges in the rows of `_build_histogram_query`."""
        group_count = len(self.group_by)
        edges: set[float] = set()
        for row in results:
            edges.update(_row_distribution(row, group_count).bounds)
        return sorted(edges)

    def _raise_on_truncation(self, results: list[Any]) -> None:
        """Raise an error when the row limit drops recent buckets."""
        if len(results) >= self._row_limit:
            raise MetricQueryTooManyRowsError(
                "query produced too many (time bucket, series) rows; "
                "use a coarser interval, a narrower range, an aggregation, or a lower-cardinality group_by"
            )

    def _splice_group_columns(self, query: ast.SelectQuery) -> None:
        """Add group labels between `time` and `value`.

        Join series labels by fingerprint only when the query groups results.
        Missing series rows use empty labels.
        """
        if not self.group_by:
            return
        assert query.group_by is not None
        assert query.select_from is not None and query.select_from.alias == "s"
        query.select_from.next_join = ast.JoinExpr(
            join_type="LEFT JOIN",
            table=series_group_labels_query(self._series_metric_names, self.group_by, self.date_from),
            alias="ser",
            constraint=ast.JoinConstraint(
                expr=parse_expr("s.series_fingerprint = ser.series_fingerprint"), constraint_type="ON"
            ),
        )
        # The joined query resolves labels as `group_i`.
        # The outer query reads `ser.group_i`, not label maps.
        for index in range(len(self.group_by)):
            alias = f"group_{index}"
            query.select.insert(1 + index, ast.Alias(alias=alias, expr=ast.Field(chain=["ser", alias])))
            query.group_by.append(ast.Field(chain=[alias]))

    @cached_property
    def _classic_count_name(self) -> str | None:
        """The `_count` series of a Prometheus classic histogram with this name, for the count functions.

        Capture converts a classic histogram to one histogram row only when one remote-write
        request carries its `_sum` and `+Inf` bucket. When the sender splits the histogram across
        requests, the components stay separate rows, so the observation count of those scrapes
        is only in `<name>_count`. Without those rows a series can have few histogram points,
        and its predecessor is then often outside the lookback.
        """
        if self.counter_column != "count" or self.metric_type not in (None, MetricType.HISTOGRAM.value):
            return None
        return f"{self.metric_name}_count"

    @cached_property
    def _classic_bucket_name(self) -> str | None:
        """The `_bucket` series of a Prometheus classic histogram with this name, for `histogram_quantile`.

        For the same reason as `_classic_count_name`, the bucket counts of a histogram that capture
        could not convert are only in the `<name>_bucket` rows.
        """
        if self.aggregation != "histogram_quantile" or self.metric_type not in (None, MetricType.HISTOGRAM.value):
            return None
        return f"{self.metric_name}_bucket"

    @property
    def _classic_component_name(self) -> str | None:
        return self._classic_count_name or self._classic_bucket_name

    @property
    def _series_metric_names(self) -> tuple[str, ...]:
        if self._classic_component_name is None:
            return (self.metric_name,)
        return (self.metric_name, self._classic_component_name)

    def _type_filter_expr(self) -> ast.Expr:
        if self.counter_column == "count" and self.metric_type is None:
            # Every other type stores count = 1 per point, which would count samples, not observations.
            native = parse_expr(
                "metric_type IN {types}",
                placeholders={"types": ast.Tuple(exprs=[ast.Constant(value=t) for t in sorted(_COUNTED_METRIC_TYPES)])},
            )
        else:
            native = type_filter_expr(self.metric_type)
        if self._classic_component_name is None:
            return native
        # Capture writes the classic `_count` and `_bucket` components as `sum` rows.
        return parse_expr(
            "if(metric_name = {name}, {native}, metric_type = 'sum')",
            placeholders={"name": ast.Constant(value=self.metric_name), "native": native},
        )

    def _series_scope_expr(self) -> ast.Expr:
        if self.aggregation is None:
            return series_scope_expr(
                self.metric_name,
                self.filters,
                self.date_from,
                metric_type=self.metric_type,
                limit=MAX_RAW_SERIES,
            )
        return series_scope_expr(self._series_metric_names, self.filters, self.date_from)

    def _points_query(
        self, columns: Sequence[str], point_filters: Sequence[ast.Expr] = (), dedupe_points: bool = True
    ) -> ast.SelectQuery:
        return points_query(
            from_samples=self.reads_samples,
            columns=columns,
            metric_names=self._series_metric_names,
            date_from=self.scan_from,
            date_to=self.date_to,
            timezone=self.team.timezone,
            row_filters=(self._series_scope_expr(), self._type_filter_expr()),
            point_filters=point_filters,
            dedupe_points=dedupe_points and self._dedupe_points,
        )

    @cached_property
    def _dedupe_points(self) -> bool:
        return dedupe_points_enabled(self.team)

    def _combine_series(self, per_series: ast.SelectQuery) -> ast.SelectQuery:
        """Combine the per-series query, whose rows are `(time, series_fingerprint, series_value)`.

        Without an aggregation, each row stays a separate point of one series.
        Group-by joins labels by fingerprint after the combine.
        """
        if self.aggregation is None:
            query = parse_select(
                """
                    SELECT
                        time AS time,
                        series_value AS value,
                        array(s.series_fingerprint) AS series_fingerprints
                    FROM (SELECT 1) AS s
                    ORDER BY time ASC, s.series_fingerprint ASC
                    LIMIT {row_limit}
                """,
                placeholders={"row_limit": ast.Constant(value=self._row_limit)},
            )
        else:
            query = parse_select(
                """
                    SELECT
                        time AS time,
                        {aggregation} AS value,
                        groupUniqArray(s.series_fingerprint) AS series_fingerprints
                    FROM (SELECT 1) AS s
                    GROUP BY time
                    ORDER BY time ASC
                    LIMIT {row_limit}
                """,
                placeholders={
                    "aggregation": _aggregation_expr(self.aggregation, ast.Field(chain=["series_value"])),
                    "row_limit": ast.Constant(value=self._row_limit),
                },
            )
        assert isinstance(query, ast.SelectQuery) and query.select_from is not None
        query.select_from.table = per_series
        self._splice_group_columns(query)
        return self._bound_series_fingerprints(query)

    def _bound_series_fingerprints(self, query: ast.SelectQuery) -> ast.SelectQuery:
        if self.max_series_fingerprints is None:
            return query
        for column in query.select:
            if isinstance(column, ast.Alias) and column.alias == "series_fingerprints":
                column.expr = ast.Call(
                    name="arraySlice",
                    args=[
                        ast.Call(name="arraySort", args=[column.expr]),
                        ast.Constant(value=1),
                        ast.Constant(value=self.max_series_fingerprints),
                    ],
                )
        return query

    def _build_simple_query(self) -> ast.SelectQuery:
        """Build queries over each series' last value per bucket.

        Reduce each series to its last value per bucket before aggregation.
        """
        # `metrics` is registered only in the `posthog.` HogQL namespace.
        per_series = parse_select(
            """
                SELECT
                    toStartOfInterval(timestamp, {interval}) AS time,
                    series_fingerprint AS series_fingerprint,
                    argMax(value, timestamp) AS series_value
                FROM {points}
                GROUP BY time, {series_key}
            """,
            placeholders={
                "interval": _interval_expr(self.interval),
                # A copy cannot change argMax, so skip the dedupe cost.
                "points": self._points_query(("timestamp", "series_fingerprint", "value"), dedupe_points=False),
                "series_key": _series_key_expr(),
            },
        )
        assert isinstance(per_series, ast.SelectQuery)
        return self._combine_series(per_series)

    def _build_counter_query(self) -> ast.SelectQuery:
        """Build rate and increase queries from per-series deltas.

        Cumulative metrics diff each sample and handle resets. Delta metrics
        use sample values. The lookback provides a predecessor before the
        requested range.

        A sample without a predecessor usually starts a new series, such as a
        counter on a new pod. It counts from zero when its value is small next
        to the following delta, as in VictoriaMetrics' `increase`. That delta
        handles a reset like any other sample. A larger value means the counter
        ran before we saw it, so the sample is a gap.
        """
        step_seconds = _interval_step(self.interval).total_seconds()
        divisor = step_seconds if self.range_function == "rate" else 1.0
        per_series = parse_select(
            """
                SELECT
                    toStartOfInterval(sample_timestamp, {interval}) AS time,
                    series_fingerprint AS series_fingerprint,
                    sum(contribution) / {divisor} AS series_value
                FROM (
                    SELECT
                        timestamp AS sample_timestamp,
                        series_fingerprint AS series_fingerprint,
                        multiIf(
                            aggregation_temporality = 'delta', value,
                            isNull(prev_value),
                                if(
                                    abs(value) < 10 * (
                                        multiIf(
                                            isNull(next_value), 0,
                                            assumeNotNull(next_value) >= value, assumeNotNull(next_value) - value,
                                            assumeNotNull(next_value)
                                        ) + 1
                                    ),
                                    value,
                                    NULL
                                ),
                            value >= assumeNotNull(prev_value), value - assumeNotNull(prev_value),
                            value
                        ) AS contribution
                    FROM (
                        SELECT
                            timestamp,
                            series_fingerprint,
                            counter_value AS value,
                            aggregation_temporality,
                            lagInFrame(toNullable(counter_value)) OVER (
                                PARTITION BY series_key
                                ORDER BY timestamp ASC
                                ROWS BETWEEN 1 PRECEDING AND 1 PRECEDING
                            ) AS prev_value,
                            leadInFrame(toNullable(counter_value)) OVER (
                                PARTITION BY series_key
                                ORDER BY timestamp ASC
                                ROWS BETWEEN 1 FOLLOWING AND 1 FOLLOWING
                            ) AS next_value
                        FROM {counter_points}
                    )
                )
                WHERE sample_timestamp >= {date_from}
                GROUP BY time, series_fingerprint
                HAVING isNotNull(series_value)
            """,
            placeholders={
                "interval": _interval_expr(self.interval),
                "divisor": ast.Constant(value=divisor),
                "counter_points": self._counter_points_query(),
                "date_from": ast.Constant(value=self.date_from),
            },
        )
        assert isinstance(per_series, ast.SelectQuery)
        return self._combine_series(per_series)

    def _counter_points_query(self) -> ast.SelectQuery:
        """Return `(timestamp, series_fingerprint, aggregation_temporality, counter_value, series_key)` per point.

        Deltas are taken within one `series_key`. With classic `_count` rows, the key is the label set,
        so the histogram rows and the `_count` rows of one histogram form one sequence.
        """
        if self._classic_count_name is None:
            query = parse_select(
                """
                    SELECT
                        timestamp,
                        series_fingerprint,
                        aggregation_temporality,
                        {counter_value} AS counter_value,
                        {series_key} AS series_key
                    FROM {points}
                """,
                placeholders={
                    "counter_value": (
                        ast.Call(name="toFloat", args=[ast.Field(chain=["count"])])
                        if self.counter_column == "count"
                        else ast.Field(chain=["value"])
                    ),
                    "series_key": _series_key_expr(),
                    "points": self._points_query(
                        ("timestamp", "series_fingerprint", self.counter_column, "aggregation_temporality")
                    ),
                },
            )
        else:
            # A series without a `metric_series` row keeps its own fingerprint as its key. The key keeps
            # the type, so only the classic `_count` rows (type `sum`) join the histogram sequence.
            query = parse_select(
                """
                    SELECT
                        p.timestamp AS timestamp,
                        p.series_fingerprint AS series_fingerprint,
                        p.aggregation_temporality AS aggregation_temporality,
                        if(p.metric_type = 'sum', p.value, toFloat(p.count)) AS counter_value,
                        if(
                            ifNull(k.label_key, 0) = 0,
                            p.series_fingerprint,
                            cityHash64(tuple(k.label_key, if(p.metric_type = 'sum', 'histogram', p.metric_type)))
                        ) AS series_key
                    FROM {points} AS p
                    LEFT JOIN {label_keys} AS k ON p.series_fingerprint = k.series_fingerprint
                """,
                placeholders={
                    "points": self._points_query(
                        ("timestamp", "series_fingerprint", "metric_type", "value", "count", "aggregation_temporality")
                    ),
                    "label_keys": series_label_keys_query(self._series_metric_names, self.filters, self.scan_from),
                },
            )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _build_histogram_query(self) -> ast.SelectQuery:
        """Build histogram distributions with rate and increase semantics."""
        # Use the counter first-sample rule on the total so admission cannot distort the distribution.
        query = parse_select(
            """
                SELECT
                    toStartOfInterval(sample_timestamp, {interval}) AS time,
                    s.histogram_bounds AS bounds,
                    sumForEach(contribution_counts) AS counts,
                    groupUniqArray(s.series_fingerprint) AS series_fingerprints,
                    s.metric_type AS metric_type
                FROM (
                    SELECT
                        timestamp AS sample_timestamp,
                        series_fingerprint AS series_fingerprint,
                        histogram_bounds AS histogram_bounds,
                        metric_type AS metric_type,
                        multiIf(
                            aggregation_temporality = 'delta', counts_f,
                            empty(prev_counts),
                                if(
                                    observation_count < 10 * (
                                        multiIf(
                                            isNull(next_count), 0,
                                            assumeNotNull(next_count) >= observation_count,
                                                assumeNotNull(next_count) - observation_count,
                                            assumeNotNull(next_count)
                                        ) + 1
                                    ),
                                    counts_f,
                                    arrayMap(x -> 0.0, counts_f)
                                ),
                            prev_bounds != histogram_bounds OR length(prev_counts) != length(counts_f),
                                arrayMap(x -> 0.0, counts_f),
                            arrayAll((c, p) -> c >= p, counts_f, prev_counts), arrayMap((c, p) -> c - p, counts_f, prev_counts),
                            counts_f
                        ) AS contribution_counts
                    FROM (
                        SELECT
                            timestamp,
                            series_fingerprint,
                            aggregation_temporality,
                            histogram_bounds,
                            metric_type,
                            counts_f,
                            toFloat(arraySum(counts_f)) AS observation_count,
                            lagInFrame(counts_f) OVER (
                                PARTITION BY series_key
                                ORDER BY timestamp ASC
                                ROWS BETWEEN 1 PRECEDING AND 1 PRECEDING
                            ) AS prev_counts,
                            lagInFrame(histogram_bounds) OVER (
                                PARTITION BY series_key
                                ORDER BY timestamp ASC
                                ROWS BETWEEN 1 PRECEDING AND 1 PRECEDING
                            ) AS prev_bounds,
                            leadInFrame(toNullable(observation_count)) OVER (
                                PARTITION BY series_key
                                ORDER BY timestamp ASC
                                ROWS BETWEEN 1 FOLLOWING AND 1 FOLLOWING
                            ) AS next_count
                        FROM {histogram_points}
                    )
                ) AS s
                WHERE sample_timestamp >= {date_from}
                GROUP BY time, bounds, metric_type
                ORDER BY time ASC
                LIMIT {row_limit}
            """,
            placeholders={
                "interval": _interval_expr(self.interval),
                "histogram_points": self._histogram_points_query(),
                "date_from": ast.Constant(value=self.date_from),
                "row_limit": ast.Constant(value=_ROW_LIMIT),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        self._splice_group_columns(query)
        return query

    def _histogram_points_query(self) -> ast.SelectQuery:
        """Return `(timestamp, series_fingerprint, aggregation_temporality, histogram_bounds, metric_type, counts_f,
        series_key)` per distribution.

        Deltas are taken within one `series_key`. With classic `_bucket` rows, the cumulative explicit
        histograms of one label set form one sequence. At each timestamp, its distribution is
        assembled from the cumulative count at each `le` edge, taken from the folded row, the
        `_bucket` rows, or both: a sender can split one histogram across requests, so capture
        folds part of the buckets and keeps the rest as rows.
        """
        columns = ["timestamp", "series_fingerprint", "aggregation_temporality", "histogram_bounds", "metric_type"]
        if self._classic_bucket_name is None:
            query = parse_select(
                """
                    SELECT
                        timestamp,
                        series_fingerprint,
                        aggregation_temporality,
                        histogram_bounds,
                        metric_type,
                        arrayMap(x -> assumeNotNull(toFloat(x)), histogram_counts) AS counts_f,
                        {series_key} AS series_key
                    FROM {points}
                """,
                placeholders={
                    "series_key": _series_key_expr(),
                    "points": self._points_query(
                        (*columns, "histogram_counts"),
                        point_filters=(parse_expr("notEmpty(histogram_counts)"),),
                    ),
                },
            )
            assert isinstance(query, ast.SelectQuery)
            return query

        # A delta, exponential, or unlabelled series keeps its own fingerprint as its key and each of its
        # rows as a distribution, as does a folded row whose counts do not fit its bounds. A bucket without a `metric_series` row has no known `le`, so it is dropped.
        # A label set's distribution needs its `+Inf` count and counts that grow with `le`, as capture
        # requires before it folds, so a timestamp with a bucket missing or inconsistent is skipped.
        query = parse_select(
            """
                SELECT
                    timestamp,
                    tupleElement(distribution, 1) AS series_fingerprint,
                    tupleElement(distribution, 2) AS aggregation_temporality,
                    tupleElement(distribution, 3) AS metric_type,
                    tupleElement(distribution, 4) AS histogram_bounds,
                    tupleElement(distribution, 5) AS counts_f,
                    series_key
                FROM (
                SELECT
                    timestamp,
                    arraySort(arrayFlatten(groupArray(point_pairs))) AS sorted_pairs,
                    arrayFilter(
                        (pair, i) -> i = length(sorted_pairs)
                            OR tupleElement(arrayElement(sorted_pairs, i + 1), 1) != tupleElement(pair, 1),
                        sorted_pairs,
                        arrayEnumerate(sorted_pairs)
                    ) AS pairs,
                    arrayMap(pair -> tupleElement(pair, 2), pairs) AS cumulative,
                    arrayPushFront(arrayPopBack(cumulative), 0.0) AS previous_cumulative,
                    arrayJoin(
                        if(
                            classic,
                            [tuple(
                                argMax(point_fingerprint, fingerprint_rank),
                                any(point_temporality),
                                any(point_type),
                                arrayPopBack(arrayMap(pair -> tupleElement(pair, 1), pairs)),
                                arrayMap((c, p) -> c - p, cumulative, previous_cumulative)
                            )],
                            groupArray(
                                tuple(point_fingerprint, point_temporality, point_type, point_bounds, point_counts)
                            )
                        )
                    ) AS distribution,
                    series_key
                FROM (
                    SELECT
                        p.timestamp AS timestamp,
                        p.series_fingerprint AS point_fingerprint,
                        p.aggregation_temporality AS point_temporality,
                        p.metric_name = {bucket_name} AS is_bucket,
                        if(is_bucket, 'histogram', p.metric_type) AS point_type,
                        p.histogram_bounds AS point_bounds,
                        arrayMap(x -> assumeNotNull(toFloat(x)), p.histogram_counts) AS point_counts,
                        ifNull(k.label_key, 0) != 0
                            AND point_type = 'histogram'
                            AND point_temporality = 'cumulative'
                            AND (is_bucket OR length(p.histogram_counts) = length(p.histogram_bounds) + 1) AS classic,
                        if(classic, cityHash64(tuple(k.label_key, 'histogram')), p.series_fingerprint) AS series_key,
                        multiIf(
                            is_bucket, [tuple(assumeNotNull(k.le), p.value)],
                            classic, arrayZip(
                                arrayPushBack(p.histogram_bounds, {inf}),
                                arrayCumSum(arrayMap(x -> assumeNotNull(toFloat(x)), p.histogram_counts))
                            ),
                            []
                        ) AS point_pairs,
                        tuple(NOT is_bucket, ifNull(k.le, 0.0)) AS fingerprint_rank
                    FROM {points} AS p
                    LEFT JOIN {label_keys} AS k ON p.series_fingerprint = k.series_fingerprint
                    WHERE NOT is_bucket OR (ifNull(k.label_key, 0) != 0 AND isNotNull(k.le) AND NOT isNaN(k.le))
                )
                GROUP BY timestamp, series_key, classic
                HAVING NOT classic OR (
                    tupleElement(arrayElement(pairs, -1), 1) = {inf}
                    AND arrayAll((c, p) -> c >= p, cumulative, previous_cumulative)
                )
                )
            """,
            placeholders={
                "bucket_name": ast.Constant(value=self._classic_bucket_name),
                "inf": _inf_expr(),
                "points": self._points_query(
                    (*columns, "metric_name", "histogram_counts", "value"),
                    point_filters=(
                        parse_expr(
                            "metric_name = {bucket_name} OR notEmpty(histogram_counts)",
                            placeholders={"bucket_name": ast.Constant(value=self._classic_bucket_name)},
                        ),
                    ),
                ),
                "label_keys": series_label_keys_query(
                    self._series_metric_names, self.filters, self.scan_from, bucket_name=self._classic_bucket_name
                ),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query
