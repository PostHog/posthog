"""DRF views for the alpha metrics product.

Mirrors the shape of `products/logs/backend/api.py` so the two surfaces stay
recognizable.
"""

import re
import json
import datetime as dt
from collections.abc import Iterable
from dataclasses import asdict
from typing import cast
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.db import models
from django.utils import timezone

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, ParseError, PermissionDenied, Throttled
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.schema import MetricsDashboardVariable, MetricsDashboardVariableSelection, MetricsDashboardVariableSource

from posthog.api.documentation import _FallbackSerializer
from posthog.api.query import CONCURRENCY_LIMIT_RETRY_AFTER_SECONDS, CONCURRENCY_LIMIT_USER_MESSAGE
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.snuffle_proxy import SNUFFLE_API_FEATURE_FLAG
from posthog.auth import is_mcp_request
from posthog.clickhouse.client.limit import ConcurrencyLimitExceeded
from posthog.clickhouse.query_tagging import Feature, Product, get_query_tag_value, tag_queries
from posthog.event_usage import report_user_action
from posthog.exceptions import InsufficientScope
from posthog.hogql_queries.query_runner import api_queries_budget_enforcement_enabled, get_api_queries_budget_status
from posthog.models import Team, User
from posthog.permissions import posthog_feature_flag_enabled, scopes_caller_lacks
from posthog.rate_limit import ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle
from posthog.scopes.catalog import APIScopeObject
from posthog.utils import relative_date_parse

from products.metrics.backend.facade.api import (
    MAX_SERIES_PER_CLAUSE,
    characterize_metric_anomaly,
    check_metric_variable_regex,
    derived_metric_resources,
    get_derived_series_status,
    get_metrics_overview,
    is_derived_metric_name,
    list_metric_attribute_keys,
    list_metric_attribute_values,
    list_metric_error_spikes,
    list_metric_event_samples,
    list_metric_names,
    list_metric_picker_names,
    list_metric_query_counts,
    list_metric_variable_options,
    metric_instant_window,
    promql_step_hint,
    run_metric_instant_query,
    run_metric_query,
    run_promql_instant_query,
    run_promql_query,
    team_has_metrics,
)
from products.metrics.backend.facade.contracts import (
    DEFAULT_QUERY_COUNT_DAYS,
    MAX_CLAUSES_PER_QUERY,
    MAX_PROMQL_LENGTH,
    MAX_QUERY_COUNT_DAYS,
    MAX_SPARKLINE_BATCH_SIZE,
    METRICS_ERROR_OVERLAYS_FEATURE_FLAG,
    MetricFilter,
    MetricGroupBy,
    MetricQueryClause,
    MetricQueryRequest,
    MetricSeries,
    PromQLQueryError,
    PromQLQueryTimeoutError,
)
from products.metrics.backend.facade.enums import (
    AttributeScope,
    FilterOp,
    MetricAggregation,
    MetricNameMatchMode,
    MetricRangeFunction,
    MetricType,
)

__all__ = ["MetricsViewSet"]


class MetricAttributeScope(models.TextChoices):
    RESOURCE = "resource", "resource"
    ATTRIBUTE = "attribute", "attribute"
    AUTO = "auto", "auto"


# Same name and choices as `matchedOn` on the logs and traces attribute endpoints,
# so that all three share the `MatchedOnEnum` schema component.
class MatchedOn(models.TextChoices):
    KEY = "key", "key"
    VALUE = "value", "value"


class MetricQueryAggregation(models.TextChoices):
    NONE = "none", "none"
    SUM = "sum", "sum"
    AVG = "avg", "avg"
    COUNT = "count", "count"
    MIN = "min", "min"
    MAX = "max", "max"
    P95 = "p95", "p95"
    RATE = "rate", "rate"
    INCREASE = "increase", "increase"
    HISTOGRAM_QUANTILE = "histogram_quantile", "histogram_quantile"
    COUNT_RATE = "count_rate", "count_rate"
    COUNT_INCREASE = "count_increase", "count_increase"


class MetricAnomalyAggregation(models.TextChoices):
    SUM = "sum", "sum"
    AVG = "avg", "avg"
    COUNT = "count", "count"
    MIN = "min", "min"
    MAX = "max", "max"
    P95 = "p95", "p95"
    RATE = "rate", "rate"
    INCREASE = "increase", "increase"
    HISTOGRAM_QUANTILE = "histogram_quantile", "histogram_quantile"
    COUNT_RATE = "count_rate", "count_rate"
    COUNT_INCREASE = "count_increase", "count_increase"


class Op(models.TextChoices):
    EQ = "eq", "eq"
    NEQ = "neq", "neq"
    REGEX = "regex", "regex"
    NOT_REGEX = "not_regex", "not_regex"


class _MetricFilterSerializer(serializers.Serializer):
    key = serializers.CharField(
        max_length=255,
        help_text="Attribute name to filter on, without any type-tag suffix (e.g. 'k8s.pod.name', 'env').",
    )
    op = serializers.ChoiceField(
        choices=Op.choices,
        default="eq",
        help_text="Comparison operator. 'regex'/'not_regex' use RE2 syntax. Negative operators also match rows that lack the key entirely, mirroring Prometheus negative matchers.",
    )
    value = serializers.CharField(
        allow_blank=True,
        max_length=1024,
        help_text="Value to compare against. For regex operators this is the pattern.",
    )
    scope = serializers.ChoiceField(
        choices=MetricAttributeScope.choices,
        default="auto",
        help_text="Where the attribute lives: 'resource' = per-target resource attributes (k8s.pod.name, service.version), 'attribute' = per-datapoint attributes (http.method, path), 'auto' = resource first with per-datapoint fallback. Use 'auto' unless you know the exact scope.",
    )


class _MetricGroupBySerializer(serializers.Serializer):
    key = serializers.CharField(
        max_length=255,
        help_text="Attribute name to split series by (e.g. 'k8s.pod.name', 'env').",
    )
    scope = serializers.ChoiceField(
        choices=MetricAttributeScope.choices,
        default="auto",
        help_text="Where the attribute lives; same semantics as filter scope. Use 'auto' unless you know the exact scope.",
    )


class _MetricClauseSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=64,
        help_text="Clause name a formula refers to (e.g. 'a').",
    )
    metricName = serializers.CharField(
        max_length=255,
        help_text="Exact metric name this clause queries.",
    )
    metricType = serializers.ChoiceField(
        choices=[t.value for t in MetricType],
        required=False,
        allow_null=True,
        help_text="Constrain the query to one metric type. A name can exist as several types (e.g. a counter and a gauge); without this, rows of every type sharing the name are blended into one aggregate. Get the type from 'metric-names-list'.",
    )
    aggregation = serializers.ChoiceField(
        choices=MetricQueryAggregation.choices,
        default="sum",
        help_text="Aggregation applied per time bucket; same semantics as the top-level aggregation.",
    )
    rangeFunction = serializers.ChoiceField(
        choices=MetricRangeFunction.choices,
        required=False,
        allow_null=True,
        help_text="Counter-aware transform applied to each series before the aggregation: 'rate' (per-second) or 'increase'. Combine with 'none' to get one rate line per series. Do not combine with the 'rate' or 'increase' aggregations.",
    )
    quantile = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0.0,
        max_value=1.0,
        help_text="Quantile in (0, 1) for 'histogram_quantile'.",
    )
    apdexThresholdMs = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0.001,
        help_text="Apdex threshold T in milliseconds for 'posthog.derived.spans.apdex': a request is satisfied at or under T and tolerating up to 4T. Defaults to 500. Ignored for other metrics.",
    )
    filters = _MetricFilterSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Label predicates ANDed together for this clause.",
    )
    groupBy = _MetricGroupBySerializer(
        many=True,
        required=False,
        default=list,
        help_text="Labels to split this clause into separate series by.",
    )


class MetricQueryInterval(models.TextChoices):
    SECOND_15 = "second_15", "second_15"
    SECOND_30 = "second_30", "second_30"
    MINUTE = "minute", "minute"
    MINUTE_5 = "minute_5", "minute_5"
    MINUTE_15 = "minute_15", "minute_15"
    MINUTE_30 = "minute_30", "minute_30"
    HOUR = "hour", "hour"
    HOUR_6 = "hour_6", "hour_6"
    DAY = "day", "day"
    WEEK = "week", "week"


class MetricQueryOutput(models.TextChoices):
    POINTS = "points", "points"
    SUMMARY = "summary", "summary"


# ASCII digits with a length cap: `\d` also matches other scripts, which makes the parser backtrack quadratically.
_RELATIVE_DATE_RE = re.compile(r"^(-[0-9]{1,6}[Mhdwmy]|now)$")
# PostHog-wide, lowercase m is months and capital M is minutes, so "-30m" reads 30 months back.
_LOWERCASE_MONTHS_RE = re.compile(r"^-([0-9]{1,6})m$")
_DEFAULT_QUERY_LOOKBACK = dt.timedelta(hours=24)
# More than the furthest an instant builder query reads back: three week-wide buckets after aligning to a week.
_INSTANT_LOOKBACK_LIMIT = dt.timedelta(weeks=5)


class _PromQLBackendUnavailable(APIException):
    status_code = 503
    default_code = "promql_backend_unavailable"
    default_detail = "The PromQL query backend failed. Try again later."


class _PromQLQueryTimeout(APIException):
    status_code = 504
    default_code = "query_timeout"


_PROMQL_EXCLUDED_FIELDS = (
    "metricType",
    "aggregation",
    "rangeFunction",
    "quantile",
    "apdexThresholdMs",
    "filters",
    "groupBy",
    "formula",
)


@extend_schema_field(OpenApiTypes.STR)
class _RelativeOrIsoDateTimeField(serializers.DateTimeField):
    # Relative offsets and "now" stay strings so the body serializer resolves every bound against one clock read;
    # two separate clock reads would push a maximum-span lookback past the runner's limit.
    def to_internal_value(self, value: dt.datetime | str) -> dt.datetime | str:  # type: ignore[override]
        if isinstance(value, str):
            # relative_date_parse reads an uppercase H offset as no offset at all, so "-2H" would resolve to now.
            relative = re.sub(r"H$", "h", value.strip())
            if _RELATIVE_DATE_RE.match(relative):
                return relative
        return super().to_internal_value(value)


def _query_error(exc: ValueError, raw_date_from: object) -> ParseError:
    message = str(exc)
    if (
        message.startswith("date range too wide")
        and isinstance(raw_date_from, str)
        and (months := _LOWERCASE_MONTHS_RE.match(raw_date_from.strip()))
    ):
        count = months.group(1)
        message += f". '-{count}m' is {count} months back: use '-{count}M' for minutes; lowercase m means months"
    return ParseError(message)


def _resolve_query_bound(value: dt.datetime | str | None, *, now: dt.datetime, field: str) -> dt.datetime | None:
    if not isinstance(value, str):
        return value
    if value == "now":
        return now
    try:
        return relative_date_parse(value, ZoneInfo("UTC"), now=now)
    except (ValueError, OverflowError):
        raise serializers.ValidationError({field: f"'{value}' is too far back to be a valid date."})


class _MetricQueryBodySerializer(serializers.Serializer):
    metricName = serializers.CharField(
        max_length=255,
        required=False,
        help_text="Exact metric name to query (e.g. 'http.server.duration'). Single-clause shorthand — mutually exclusive with 'clauses'.",
    )
    metricType = serializers.ChoiceField(
        choices=[t.value for t in MetricType],
        required=False,
        allow_null=True,
        help_text="Constrain the query to one metric type. A name can exist as several types (e.g. a counter and a gauge); without this, rows of every type sharing the name are blended into one aggregate. Get the type from 'metric-names-list'.",
    )
    aggregation = serializers.ChoiceField(
        choices=MetricQueryAggregation.choices,
        required=False,
        help_text="Defaults to 'sum'. Aggregation applied per time bucket, always across series rather than across raw samples. 'sum', 'avg', 'min', 'max' and 'p95' reduce each series to its last sample in the bucket and then combine those, so the result does not scale with the scrape rate; 'count' is the number of series that reported. 'rate' (per-second) and 'increase' are counter-aware: per-series deltas with Prometheus counter-reset handling, temporality-aware (delta-temporality samples count as-is). 'histogram_quantile' interpolates from OTel histogram buckets and requires 'quantile'. 'count_rate' (per-second) and 'count_increase' are 'rate' and 'increase' over a histogram's or summary's observation count instead of its running sum, so they chart requests per second from a latency histogram; they take no 'rangeFunction'. 'none' skips the aggregation and returns one series per label set, at most 100, using each series' last sample per bucket; it cannot be combined with 'groupBy'.",
    )
    rangeFunction = serializers.ChoiceField(
        choices=MetricRangeFunction.choices,
        required=False,
        allow_null=True,
        help_text="Counter-aware transform applied to each series before the aggregation: 'rate' (per-second) or 'increase'. Combine with 'none' to get one rate line per series. Do not combine with the 'rate' or 'increase' aggregations.",
    )
    quantile = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0.0,
        max_value=1.0,
        help_text="Quantile in (0, 1) for 'histogram_quantile' (e.g. 0.95). Ignored for other aggregations.",
    )
    apdexThresholdMs = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0.001,
        help_text="Apdex threshold T in milliseconds for 'posthog.derived.spans.apdex': a request is satisfied at or under T and tolerating up to 4T. Defaults to 500. Ignored for other metrics.",
    )
    filters = _MetricFilterSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Label predicates ANDed together. Rows must satisfy every filter.",
    )
    groupBy = _MetricGroupBySerializer(
        many=True,
        required=False,
        default=list,
        help_text="Labels to split the result into separate series by. Series share one time grid and are capped at the 100 largest.",
    )
    interval = serializers.ChoiceField(
        choices=MetricQueryInterval.choices,
        required=False,
        allow_null=True,
        help_text="Bucket size for the shared time grid. Omit to auto-pick (~60 buckets across the range).",
    )
    # mypy can't see DRF's many_init routing max_length to the ListSerializer
    clauses = _MetricClauseSerializer(  # type: ignore[call-arg]
        many=True,
        required=False,
        max_length=MAX_CLAUSES_PER_QUERY,
        help_text=f"Full multi-clause form: each clause is an independent metric selection sharing the request's time grid (maximum {MAX_CLAUSES_PER_QUERY}). Mutually exclusive with 'metricName'.",
    )
    formula = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=512,
        help_text="Arithmetic over clause names evaluated server-side per grid point, e.g. '(a - b) / a'. Supports + - * / and parentheses; division by zero yields 0. When set, only the formula result series are returned.",
    )
    promql = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=MAX_PROMQL_LENGTH,
        help_text="PromQL expression, run as a range query over the request's time grid, e.g. 'sum by (job) (rate(http_requests_total[5m]))'. Use it to run an alert or runbook expression as written. Mutually exclusive with 'metricName' and 'clauses'; put label selectors and grouping in the expression instead of 'filters' and 'groupBy'. In PromQL, service.name is service_name and other label names with dots need quotes. A bucket that a series did not report is null, not zero.",
    )
    dateFrom = _RelativeOrIsoDateTimeField(
        required=False,
        help_text="Lower bound (inclusive) for the query range. ISO 8601, or a relative offset back from now such as '-30M' (minutes), '-1h', '-7d', '-2w' or '-1m' (months; lowercase m is months, capital M is minutes). Defaults to 24 hours before dateTo.",
    )
    dateTo = _RelativeOrIsoDateTimeField(
        required=False,
        help_text="Upper bound (exclusive) for the query range. ISO 8601 or a relative offset like dateFrom. Defaults to now if omitted.",
    )
    dropEmptySeries = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Leave out series whose every point is zero or null, and count them in 'omitted_empty_series'. Defaults to true for MCP clients and false otherwise.",
    )
    limit = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=MAX_SERIES_PER_CLAUSE,
        help_text="Return at most this many series, the ones with the largest summed absolute value, and count the rest in 'omitted_by_limit'. Applies after dropEmptySeries.",
    )

    instant = serializers.BooleanField(
        required=False,
        help_text="Return one value per series instead of a time series. PromQL runs as an instant query at 'time'. The builder returns the last complete bucket before 'time', 5 minutes wide unless 'interval' says otherwise. Each series then has 'value' and 'time' instead of 'points'. Cannot be combined with 'dateFrom', 'dateTo' or 'output'.",
    )
    time = _RelativeOrIsoDateTimeField(
        required=False,
        help_text="Evaluation time of an instant query: ISO 8601 or a relative offset like dateFrom. Defaults to now. Setting it makes the query instant.",
    )
    output = serializers.ChoiceField(
        choices=MetricQueryOutput.choices,
        required=False,
        help_text="'points' (default) returns every point. 'summary' runs the same range query but returns per series only 'last' (the last non-null value), its 'time', and 'min', 'max' and 'avg' over the non-null points.",
    )

    def validate(self, attrs: dict) -> dict:
        now = timezone.now()
        if attrs.get("time") is not None:
            attrs["instant"] = True
        if attrs.get("instant"):
            if set_fields := [field for field in ("dateFrom", "dateTo") if attrs.get(field) is not None]:
                raise serializers.ValidationError(
                    f"An instant query takes 'time', not {' or '.join(repr(f) for f in set_fields)}."
                )
            if attrs.get("output") == "summary":
                raise serializers.ValidationError(
                    "'output': 'summary' applies to range queries; an instant query already returns one value per series."
                )
            if (attrs.get("promql") or "").strip() and attrs.get("interval"):
                raise serializers.ValidationError(
                    "'interval' does not apply to an instant PromQL query: put the window in the expression, e.g. rate(x[5m])."
                )
            attrs["time"] = _resolve_query_bound(attrs.get("time"), now=now, field="time") or now
            try:
                attrs["time"] - _INSTANT_LOOKBACK_LIMIT
            except OverflowError:
                raise serializers.ValidationError({"time": "Too early for an instant query."})
            # Aligning 'time' to a bucket in the project timezone can move it past the latest datetime.
            try:
                attrs["time"] + _INSTANT_LOOKBACK_LIMIT
            except OverflowError:
                raise serializers.ValidationError({"time": "Too late for an instant query."})
        date_to = _resolve_query_bound(attrs.get("dateTo"), now=now, field="dateTo") or now
        date_from = _resolve_query_bound(attrs.get("dateFrom"), now=now, field="dateFrom")
        if date_from is None:
            try:
                date_from = date_to - _DEFAULT_QUERY_LOOKBACK
            except OverflowError:
                raise serializers.ValidationError({"dateTo": "Too early to leave 'dateFrom' unset."})
        attrs["dateFrom"] = date_from
        attrs["dateTo"] = date_to
        has_single = bool(attrs.get("metricName"))
        has_clauses = bool(attrs.get("clauses"))
        has_promql = bool((attrs.get("promql") or "").strip())
        if [has_single, has_clauses, has_promql].count(True) != 1:
            raise serializers.ValidationError("Provide exactly one of 'metricName', 'clauses' or 'promql'.")
        if has_promql:
            if set_fields := [field for field in _PROMQL_EXCLUDED_FIELDS if attrs.get(field)]:
                raise serializers.ValidationError(
                    f"'promql' cannot be combined with {', '.join(repr(f) for f in set_fields)}. "
                    "Put selectors, grouping and functions in the PromQL expression."
                )
            return attrs
        attrs.setdefault("aggregation", "sum")
        if attrs.get("formula") and not has_clauses:
            raise serializers.ValidationError("'formula' requires 'clauses'.")
        if has_clauses and attrs.get("metricType"):
            raise serializers.ValidationError(
                "'metricType' applies to the single-clause shorthand; set it per clause instead."
            )
        return attrs


class _MetricQueryRequestSerializer(serializers.Serializer):
    query = _MetricQueryBodySerializer(help_text="The metric query to execute.")


def _build_clause(data: dict, *, name: str) -> MetricQueryClause:
    """Validated wire clause (or single-clause shorthand body) → contract.

    The wire aggregation "p95" is contract QUANTILE(0.95)."""
    aggregation_raw: str = data["aggregation"]
    quantile: float | None = None
    if aggregation_raw == "p95":
        aggregation, quantile = MetricAggregation.QUANTILE, 0.95
    elif aggregation_raw == "histogram_quantile":
        aggregation, quantile = MetricAggregation.HISTOGRAM_QUANTILE, data.get("quantile")
    else:
        aggregation = MetricAggregation(aggregation_raw)

    metric_type_raw = data.get("metricType")
    range_function_raw = data.get("rangeFunction")
    return MetricQueryClause(
        name=name,
        metric_name=data["metricName"],
        aggregation=aggregation,
        quantile=quantile,
        metric_type=MetricType(metric_type_raw) if metric_type_raw else None,
        range_function=MetricRangeFunction(range_function_raw) if range_function_raw else None,
        apdex_threshold_ms=data.get("apdexThresholdMs"),
        filters=tuple(
            MetricFilter(key=f["key"], op=FilterOp(f["op"]), value=f["value"], scope=AttributeScope(f["scope"]))
            for f in data.get("filters") or []
        ),
        group_by=tuple(
            MetricGroupBy(key=g["key"], scope=AttributeScope(g["scope"])) for g in data.get("groupBy") or []
        ),
    )


class _MetricQueryPointSerializer(serializers.Serializer):
    time = serializers.CharField(help_text="Bucket start as ISO 8601 timestamp.")
    value = serializers.FloatField(
        allow_null=True,
        help_text="Aggregated value for the bucket. Null when the aggregate isn't representable (e.g. float overflow) — render as a gap.",
    )


class _MetricSeriesSerializer(serializers.Serializer):
    labels = serializers.DictField(
        child=serializers.CharField(),
        help_text="Label values identifying this series. Empty for an ungrouped query.",
    )
    points = _MetricQueryPointSerializer(
        many=True,
        required=False,
        help_text="Time-bucketed points, ordered by time ascending. Absent for instant queries and the summary output.",
    )
    value = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Instant queries only: the series' value at 'time'.",
    )
    time = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Instant queries: the time of 'value' (for the builder, the start of the bucket). Summary output: the time of 'last'.",
    )
    last = serializers.FloatField(
        required=False, allow_null=True, help_text="Summary output only: the last non-null value."
    )
    min = serializers.FloatField(
        required=False, allow_null=True, help_text="Summary output only: the smallest non-null value."
    )
    max = serializers.FloatField(
        required=False, allow_null=True, help_text="Summary output only: the largest non-null value."
    )
    avg = serializers.FloatField(
        required=False, allow_null=True, help_text="Summary output only: the mean of the non-null values."
    )
    metric_name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Metric the series was computed from. Null for formula results.",
    )
    clause = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Name of the query clause that produced this series.",
    )
    unit = serializers.CharField(
        required=False,
        allow_null=True,
        help_text='UCUM unit of the returned values, e.g. "By", "ms", "{request}/s". It is the ingested unit, except that a count of series has no unit and a rate is per second ("ms/s", or "1/s" for a counter without a unit). Null when the values have no unit, when merged series disagree on the unit, and for formula results.',
    )
    histogram_bounds = serializers.ListField(
        child=serializers.FloatField(),
        required=False,
        allow_null=True,
        help_text="Bucket upper edges a histogram_quantile series was estimated from. The true quantile can be anywhere between two edges. Null for other aggregations.",
    )
    histogram_layout_count = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Most distinct bucket layouts merged into one point of a histogram_quantile series. Above 1, series with different buckets were merged by bucket width. Null for other aggregations.",
    )


class _MetricQueryResponseSerializer(serializers.Serializer):
    results = _MetricSeriesSerializer(
        many=True,
        help_text="One series per (clause, label-set). A single ungrouped query returns exactly one series with empty labels.",
    )
    hint = serializers.CharField(
        required=False,
        help_text="Set when the query returned no points, with what to check before querying again, when a histogram_quantile merged different bucket layouts, with how to read the result, or when a PromQL step is wider than a range in the expression, so samples between steps are skipped.",
    )
    omitted_empty_series = serializers.IntegerField(
        required=False,
        help_text="Number of series left out because every point was zero or null. Set only when dropEmptySeries left some out.",
    )
    omitted_by_limit = serializers.IntegerField(
        required=False,
        help_text="Number of series left out by 'limit'. Set only when it left some out.",
    )
    url_params = serializers.CharField(
        required=False,
        help_text="Search params that open this query in the metrics viewer, e.g. /metrics?<url_params>. For a builder query the viewer cannot show (a 'resource' or 'attribute' scope, an unusual quantile), they open the viewer without it.",
    )


_NO_SERIES_HINT = (
    "The query returned no points, and the same query will return the same result. Look up the exact metric "
    "name and type with metric-names-list, remove or loosen filters, or widen the time range. With a formula, "
    "check that the clauses group by the same labels: only series with matching labels combine."
)


def _series_magnitude(series: MetricSeries) -> float:
    return sum(abs(point.value) for point in series.points if point.value is not None)


def _mixed_layouts_hint(layout_count: int) -> str:
    return (
        f"Series with {layout_count} bucket layouts were merged by bucket width, so each quantile is only as "
        "precise as histogram_bounds. PromQL histogram_quantile over sum by (le) of the _bucket series adds "
        "different layouts by le and can overstate high quantiles, up to the top finite bucket edge. To compare "
        "them, group by a label that separates the layouts, such as k8s.namespace.name or service_name."
    )


def _series_response(
    series: list[MetricSeries],
    *,
    drop_empty_series: bool = False,
    limit: int | None = None,
    shape: str = "points",
    url_params: str = "",
    step_hint: str | None = None,
) -> Response:
    response_data: dict = {}
    layout_count = max((s.histogram_layout_count or 0 for s in series), default=0)
    if not any(s.points for s in series):
        response_data["hint"] = _NO_SERIES_HINT
    elif layout_count > 1:
        response_data["hint"] = _mixed_layouts_hint(layout_count)
    elif step_hint:
        response_data["hint"] = step_hint
    if drop_empty_series:
        kept = [s for s in series if any(point.value for point in s.points)]
        if omitted := len(series) - len(kept):
            response_data["omitted_empty_series"] = omitted
        series = kept
    if limit is not None and len(series) > limit:
        # Keep the largest series but leave them in their original order, which groups them by clause.
        largest = set(sorted(range(len(series)), key=lambda index: -_series_magnitude(series[index]))[:limit])
        response_data["omitted_by_limit"] = len(series) - limit
        series = [s for index, s in enumerate(series) if index in largest]
    response_data["results"] = [_shape_series(s, shape) for s in series]
    if url_params:
        response_data["url_params"] = url_params
    return Response(response_data, status=status.HTTP_200_OK)


def _shape_series(series: MetricSeries, shape: str) -> dict:
    data = asdict(series)
    if shape == "points":
        return data
    points = data.pop("points")
    if shape == "instant":
        point = points[-1] if points else None
        return {**data, "value": point["value"] if point else None, "time": point["time"] if point else None}
    present = [point for point in points if point["value"] is not None]
    values = [point["value"] for point in present]
    return {
        **data,
        "last": values[-1] if values else None,
        "time": present[-1]["time"] if present else None,
        "min": min(values) if values else None,
        "max": max(values) if values else None,
        "avg": sum(values) / len(values) if values else None,
    }


def _response_options(request: Request, query_data: dict, team: Team) -> dict:
    drop_empty_series = query_data.get("dropEmptySeries")
    return {
        "drop_empty_series": is_mcp_request(request) if drop_empty_series is None else drop_empty_series,
        "limit": query_data.get("limit"),
        "shape": "instant" if query_data.get("instant") else query_data.get("output") or "points",
        "url_params": _viewer_url_params(request, query_data, team),
    }


# The metrics viewer's URL contract lives in products/metrics/frontend/metricsSceneLogic.tsx and metricsLinks.ts.
_VIEWER_FILTER_OPERATORS = {"eq": "exact", "neq": "is_not", "regex": "regex", "not_regex": "not_regex"}
_VIEWER_HISTOGRAM_AGGREGATIONS = {0.5: "histogram_p50", 0.95: "histogram_p95", 0.99: "histogram_p99"}
# An instant query opens in the viewer over at least the hour before its time.
_VIEWER_INSTANT_WINDOW = dt.timedelta(hours=1)
# The viewer's clause names, from CLAUSE_NAME_PATTERN in metricsSceneLogic.tsx.
_VIEWER_CLAUSE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _viewer_clause(clause: dict, name: str) -> dict | None:
    """One builder clause in the viewer's `clauses` URL param, or None when the viewer cannot show it."""
    aggregation = clause.get("aggregation") or "sum"
    range_function = clause.get("rangeFunction")
    if aggregation in ("rate", "increase"):
        aggregation, range_function = "sum", aggregation
    if aggregation == "histogram_quantile":
        aggregation = _VIEWER_HISTOGRAM_AGGREGATIONS.get(clause.get("quantile") or 0.0)
        if aggregation is None:
            return None
    # The viewer has no Apdex threshold, so its link would score with the default one.
    if clause.get("apdexThresholdMs") is not None:
        return None
    filters = clause.get("filters") or []
    group_by = clause.get("groupBy") or []
    # The viewer reads attributes with scope 'auto' only.
    if any(item.get("scope", "auto") != "auto" for item in [*filters, *group_by]):
        return None
    # The viewer drops a filter whose value is empty, so its link would match more series.
    if any(f.get("value", "") == "" for f in filters):
        return None
    item: dict = {"name": name, "metricName": clause["metricName"]}
    if range_function:
        item["rangeFunction"] = range_function
    # The viewer has no aggregation for 'none': it leaves it out.
    if aggregation != "none":
        item["aggregation"] = aggregation
    if clause.get("metricType"):
        item["metricType"] = clause["metricType"]
    if group_by:
        item["groupBy"] = [g["key"] for g in group_by]
    if filters:
        item["filterGroup"] = {
            "type": "AND",
            "values": [
                {
                    "type": "AND",
                    "values": [
                        {
                            "type": "metric_attribute",
                            "key": f["key"],
                            "value": [f["value"]],
                            "operator": _VIEWER_FILTER_OPERATORS[f.get("op", "eq")],
                        }
                        for f in filters
                    ],
                }
            ],
        }
    return item


def _viewer_url_params(request: Request, query_data: dict, team: Team) -> str:
    """Search params that open the query in the metrics viewer, or just the viewer when it cannot show the query."""
    params: dict[str, str] = {"activeTab": "viewer"}
    promql = (query_data.get("promql") or "").strip()
    if promql:
        params |= {"language": "promql", "query": query_data["promql"]}
    else:
        if query_data.get("clauses"):
            # A formula refers to clauses by name, so a name the viewer rejects cannot be renamed alone.
            if not all(_VIEWER_CLAUSE_NAME.fullmatch(c["name"]) for c in query_data["clauses"]):
                return urlencode(params)
            clauses = [_viewer_clause(c, c["name"]) for c in query_data["clauses"]]
        else:
            clauses = [_viewer_clause(query_data, "a")]
        if any(c is None for c in clauses):
            return urlencode(params)
        params["clauses"] = json.dumps(clauses, separators=(",", ":"))
        if query_data.get("formula"):
            params["formula"] = query_data["formula"]
    if query_data.get("instant"):
        time: dt.datetime = query_data["time"]
        if promql:
            date_from, date_to = time - _VIEWER_INSTANT_WINDOW, time
        else:
            # The builder value is the last bucket of this window, which can end well before 'time'.
            window = metric_instant_window(team=team, time=time, interval=query_data.get("interval"))
            date_from, date_to = min(window.date_from, window.date_to - _VIEWER_INSTANT_WINDOW), window.date_to
        params |= {"dateFrom": date_from.isoformat(), "dateTo": date_to.isoformat()}
    else:
        # Keep a relative range relative, so the link shows the latest data when it is opened.
        raw = request.data.get("query") if isinstance(request.data, dict) else None
        raw = raw if isinstance(raw, dict) else {}
        for field in ("dateFrom", "dateTo"):
            value = raw.get(field)
            if isinstance(value, str) and value.strip():
                params[field] = value.strip()
            elif field == "dateFrom":
                params[field] = query_data["dateFrom"].isoformat()
    if query_data.get("interval") and not (promql and query_data.get("instant")):
        params["interval"] = query_data["interval"]
    return urlencode(params)


class _MetricAnomalyBodySerializer(serializers.Serializer):
    metricName = serializers.CharField(
        max_length=255,
        help_text="Exact metric name to characterize (e.g. 'metrics_rate_limiter_message_lag_seconds').",
    )
    anomalyFrom = serializers.DateTimeField(
        help_text="Start of the suspicious window (inclusive). ISO 8601 — e.g. when the alert fired or the graph started looking wrong.",
    )
    anomalyTo = serializers.DateTimeField(
        required=False,
        help_text="End of the suspicious window (exclusive). Defaults to now.",
    )
    baselineFrom = serializers.DateTimeField(
        required=False,
        help_text="Start of the healthy comparison window. Defaults to one anomaly-window-length before baselineTo.",
    )
    baselineTo = serializers.DateTimeField(
        required=False,
        help_text="End of the healthy comparison window. Defaults to anomalyFrom. Must not extend past anomalyFrom.",
    )
    aggregation = serializers.ChoiceField(
        choices=MetricAnomalyAggregation.choices,
        required=False,
        allow_null=True,
        help_text="Aggregation to characterize. Omit to auto-pick from the metric's OTel type (counter -> rate, gauge -> avg, histogram -> histogram_quantile 0.95).",
    )
    quantile = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0.0,
        max_value=1.0,
        help_text="Quantile for histogram_quantile. Defaults to 0.95.",
    )
    filters = _MetricFilterSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Label predicates narrowing which series are characterized.",
    )
    candidateKeys = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        help_text="Label keys to drill into when finding which label values moved. Omit to auto-discover the most common keys on this metric (plus service_name). Max 4 are used.",
    )


class _MetricAnomalyRequestSerializer(serializers.Serializer):
    query = _MetricAnomalyBodySerializer(help_text="The anomaly characterization to run.")


class _MetricAnomalyDimensionSerializer(serializers.Serializer):
    key = serializers.CharField(help_text="Label key that was drilled into.")
    # the name shadows rest_framework Field.label as far as mypy can tell;
    # DRF itself handles declared fields named `label` fine
    label = serializers.CharField(help_text="Label value this row describes.")  # type: ignore[assignment]
    baseline_value = serializers.FloatField(help_text="Mean value over the baseline window for this label value.")
    anomaly_value = serializers.FloatField(help_text="Mean value over the anomaly window for this label value.")
    change_ratio = serializers.FloatField(
        help_text="anomaly_value / baseline_value. A zero baseline yields the anomaly value itself (new traffic)."
    )


class MetricAnomalyDirection(models.TextChoices):
    UP = "up", "up"
    DOWN = "down", "down"
    FLAT = "flat", "flat"


class _MetricAnomalyReportSerializer(serializers.Serializer):
    metric_name = serializers.CharField(help_text="Metric that was characterized.")
    aggregation = serializers.CharField(help_text="Aggregation used (auto-picked when not specified).")
    interval = serializers.CharField(help_text="Bucket size of the analysis grid.")
    baseline_from = serializers.CharField(help_text="Baseline window start, ISO 8601.")
    baseline_to = serializers.CharField(help_text="Baseline window end, ISO 8601.")
    anomaly_from = serializers.CharField(help_text="Anomaly window start, ISO 8601.")
    anomaly_to = serializers.CharField(help_text="Anomaly window end, ISO 8601.")
    baseline_mean = serializers.FloatField(help_text="Mean over the baseline window.")
    baseline_stddev = serializers.FloatField(help_text="Population stddev over the baseline window.")
    anomaly_mean = serializers.FloatField(help_text="Mean over the anomaly window.")
    anomaly_peak = serializers.FloatField(help_text="Maximum bucket value in the anomaly window.")
    change_ratio = serializers.FloatField(
        help_text="anomaly_mean / baseline_mean. A zero baseline yields anomaly_mean itself."
    )
    direction = serializers.ChoiceField(
        choices=MetricAnomalyDirection.choices, help_text="Which way the metric moved versus the baseline."
    )
    onset_time = serializers.CharField(
        allow_null=True,
        help_text="First bucket clearly outside the baseline range (3 stddevs or 50% relative change), or null if no clear onset.",
    )
    partial_bucket_time = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Start of the last bucket when it ends after anomalyTo or now, so it holds only part of its samples. It stays in series but is left out of every statistic, the onset and the movers. Null when every bucket is complete.",
    )
    top_movers = _MetricAnomalyDimensionSerializer(
        many=True,
        help_text="Label values whose behavior changed the most between windows, largest change first. Empty when nothing moved or the metric has no labels.",
    )
    series = _MetricSeriesSerializer(
        help_text="The metric across baseline + anomaly windows on one grid, for plotting or further inspection."
    )


class _HasMetricsResponseSerializer(serializers.Serializer):
    hasMetrics = serializers.BooleanField(help_text="Whether the team has ingested any metrics.")
    hasDerivedSources = serializers.BooleanField(
        help_text="Whether the team sent spans or logs in the last day, so series could be derived from them."
    )
    hasDerivedMetrics = serializers.BooleanField(
        help_text="Whether series derived from the team's spans and logs are available to chart."
    )


class _MetricsOverviewServiceSerializer(serializers.Serializer):
    service_name = serializers.CharField(help_text="Service that reported metrics inside the window.")
    metric_names = serializers.IntegerField(help_text="Distinct metric names this service reported in the window.")
    series = serializers.IntegerField(
        help_text="Distinct series (metric + label-set combinations) this service reported in the window."
    )
    last_seen = serializers.CharField(help_text="When this service's newest datapoint arrived, ISO 8601.")


class _MetricsOverviewResponseSerializer(serializers.Serializer):
    last_seen = serializers.CharField(
        allow_null=True,
        help_text="When the newest datapoint arrived across all series, ISO 8601. Unlike the counts this ignores the window, so it still answers 'when did ingestion stop'. Null when nothing was ever ingested.",
    )
    metric_names = serializers.IntegerField(help_text="Distinct metric names reported inside the window.")
    series = serializers.IntegerField(
        help_text="Distinct series (metric + label-set combinations) reported inside the window."
    )
    lookback_seconds = serializers.IntegerField(
        help_text="Length of the rollup window in seconds, so consumers can label the counts."
    )
    services = _MetricsOverviewServiceSerializer(
        many=True,
        help_text="Per-service rollup for the window, largest series count first. Capped at the 500 largest.",
    )


class _MetricValuesParamsSerializer(serializers.Serializer):
    value = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=255,
        help_text="Substring filter (case-insensitive) applied to metric names.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=1000,
        help_text="Max number of names to return. Defaults to 100; maximum 1000.",
    )
    service = serializers.CharField(
        required=False,
        allow_blank=True,
        default=None,
        max_length=1024,
        help_text=(
            "Comma-separated services to narrow the list to, e.g. `service=web,worker`. "
            "Omit for every service. Send it empty to select only series whose sender "
            "did not set `service.name`. A service name containing a comma cannot be "
            "selected."
        ),
    )

    def validate_service(self, value: str | None) -> list[str]:
        # Absent and empty mean different things, which is why the default is None
        # rather than "": omitting the param leaves the picker unscoped, while
        # sending it empty scopes to the senders that set no service name.
        if value is None:
            return []
        return [service.strip() for service in value.split(",")]


class _MetricCatalogListParamsSerializer(_MetricValuesParamsSerializer):
    value = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=255,
        help_text=(
            "Filter applied to metric names; `match` decides how. Empty lists every name, "
            "ordered by how many services report it."
        ),
    )
    match = serializers.ChoiceField(
        choices=MetricNameMatchMode.choices,
        required=False,
        default="substring",
        help_text=(
            "How `value` matches a name. `substring` (default) and `prefix` are case-insensitive. "
            "`regex` is an RE2 pattern run with ClickHouse match(): case-sensitive and unanchored, "
            "so use `^` and `$` to anchor and `(?i)` to ignore case."
        ),
    )
    sparklines = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Attach a 24-point sparkline of the last 6 hours to each name. Turn off for a smaller, faster response.",
    )
    first_seen = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Add `first_seen`: the earliest hour each name arrived in, within retention.",
    )
    series_stats = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Add `series_count` and `tag_key_count` for each name, over the last 24 hours.",
    )
    fold_histograms = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Fold a Prometheus classic histogram's `<name>_bucket`, `<name>_sum` and `<name>_count` into "
            "one `<name>_bucket` entry with `classic_histogram` set. Only folds when all three are in the page."
        ),
    )


class _MetricCatalogValuesParamsSerializer(_MetricValuesParamsSerializer):
    names = serializers.ListField(
        child=serializers.CharField(max_length=255, trim_whitespace=False),
        allow_empty=False,
        min_length=1,
        max_length=MAX_SPARKLINE_BATCH_SIZE,
        help_text="Exact metric names to load as a batch. Overrides value and limit.",
    )


class _MetricClassicHistogramSerializer(serializers.Serializer):
    base_name = serializers.CharField(help_text="The histogram's name without a suffix.")
    bucket = serializers.CharField(help_text="The `_bucket` name, with the `le` label. PromQL reads this one.")
    sum = serializers.CharField(help_text="The `_sum` name: the total of the observed values.")
    count = serializers.CharField(help_text="The `_count` name: the number of observations.")


class _MetricNameSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Metric name as it appears in the team's data.")
    metric_type = serializers.CharField(
        help_text="OTel metric type (gauge, sum, histogram, summary, exponential_histogram)."
    )
    unit = serializers.CharField(
        required=False, allow_blank=True, help_text="Unit of the metric value, if any (e.g. 'ms', 'By')."
    )
    last_seen = serializers.DateTimeField(
        required=False, allow_null=True, help_text="When the newest datapoint for this metric arrived, ISO 8601."
    )
    sparkline = serializers.ListField(
        child=serializers.FloatField(),
        required=False,
        help_text="A small downsampled series of the metric's recent shape, for a sparkline.",
    )
    first_seen = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text=(
            "Start of the earliest hour this metric arrived in, within retention, ISO 8601. "
            "Only present when `first_seen` was requested."
        ),
    )
    series_count = serializers.IntegerField(
        required=False,
        help_text=(
            "Approximate number of distinct series (label sets) in the last 24 hours. "
            "Only present when `series_stats` was requested."
        ),
    )
    tag_key_count = serializers.IntegerField(
        required=False,
        help_text=(
            "Number of distinct datapoint attribute keys in the last 24 hours. "
            "Only present when `series_stats` was requested."
        ),
    )
    classic_histogram = _MetricClassicHistogramSerializer(
        required=False,
        help_text="Set when this entry folds a Prometheus classic histogram's three names. Absent otherwise.",
    )


class _MetricPickerNameSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Metric name as it appears in the team's data.")
    metric_type = serializers.CharField(
        help_text="OTel metric type (gauge, sum, histogram, summary, exponential_histogram)."
    )


class _MetricNamesResponseSerializer(serializers.Serializer):
    results = _MetricNameSerializer(many=True, help_text="Distinct metric names ordered by recent activity.")


class _MetricPickerNamesResponseSerializer(serializers.Serializer):
    results = _MetricPickerNameSerializer(many=True, help_text="Distinct metric names ordered by recent activity.")


class _MetricQueryCountsParamsSerializer(serializers.Serializer):
    days = serializers.IntegerField(
        default=DEFAULT_QUERY_COUNT_DAYS,
        min_value=1,
        max_value=MAX_QUERY_COUNT_DAYS,
        help_text="Number of UTC days to count, today included.",
    )
    limit = serializers.IntegerField(
        default=100, min_value=1, max_value=1000, help_text="Maximum number of metrics to return."
    )


class _MetricQueryCountSerializer(serializers.Serializer):
    metric_name = serializers.CharField(help_text="Metric name as it appears in the team's data.")
    query_count = serializers.IntegerField(
        help_text="Number of builder and PromQL queries that read the metric in the window. SQL mode queries do not count."
    )
    last_queried_at = serializers.DateTimeField(help_text="When a query last read the metric, ISO 8601.")


class _MetricQueryCountsResponseSerializer(serializers.Serializer):
    results = _MetricQueryCountSerializer(
        many=True, help_text="Metrics that queries read in the window, the most queried first."
    )


class _MetricAttributeKeysParamsSerializer(serializers.Serializer):
    metricName = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=255,
        help_text="Exact metric name to limit attribute keys to. Omit to list keys across all metrics.",
    )
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=255,
        help_text="Substring filter (case-insensitive) applied to attribute keys.",
    )
    search_values = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Also list keys whose values contain the search term, on searches of 4 or more "
            "characters. Value matches come after key matches and carry matchedOn='value' with "
            "the matching matchedValue."
        ),
    )
    dateFrom = serializers.DateTimeField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Lower bound (inclusive) of the window keys are suggested from. ISO 8601. Defaults to 24 hours ago.",
    )
    dateTo = serializers.DateTimeField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Upper bound (exclusive) of the window. ISO 8601. Defaults to now.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=1000,
        help_text="Max number of keys to return. Defaults to 100; maximum 1000.",
    )


class _MetricAttributeValuesParamsSerializer(serializers.Serializer):
    key = serializers.CharField(
        max_length=255,
        help_text="Attribute key to list values for (e.g. 'env'). 'service_name'/'service.name' list service names.",
    )
    metricName = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=255,
        help_text="Exact metric name to limit values to. Omit to list values across all metrics.",
    )
    value = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=1024,
        help_text="Substring filter (case-insensitive) applied to values. Named 'value' to match the property-values autocomplete convention.",
    )
    dateFrom = serializers.DateTimeField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Lower bound (inclusive) of the window values are suggested from. ISO 8601. Defaults to 24 hours ago.",
    )
    dateTo = serializers.DateTimeField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Upper bound (exclusive) of the window. ISO 8601. Defaults to now.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=1000,
        help_text="Max number of values to return. Defaults to 100; maximum 1000.",
    )


class _MetricAttributeKeySerializer(serializers.Serializer):
    name = serializers.CharField(
        help_text="Attribute key as it appears on the team's metrics (e.g. 'env', 'k8s.pod.name')."
    )
    value_count = serializers.IntegerField(help_text="Number of distinct values for this attribute in recent data.")
    matchedOn = serializers.ChoiceField(
        choices=MatchedOn.choices,
        required=False,
        help_text="Set to 'value' when the key matched through one of its values. Absent when its name matched.",
    )
    matchedValue = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="One value that matched the search; only set when matchedOn is 'value'.",
    )


class _MetricAttributeKeysResponseSerializer(serializers.Serializer):
    results = _MetricAttributeKeySerializer(
        many=True,
        help_text="Distinct attribute keys (datapoint and resource attributes merged), ordered by distinct value count descending.",
    )
    count = serializers.IntegerField(help_text="Number of keys returned.")


class _MetricAttributeValueSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="The attribute value (same as name; kept for picker compatibility).")
    name = serializers.CharField(help_text="The attribute value.")
    count = serializers.IntegerField(help_text="Number of data points observed with this value in the window.")


class _MetricAttributeValuesResponseSerializer(serializers.Serializer):
    results = _MetricAttributeValueSerializer(
        many=True, help_text="Observed values for the requested key, most frequent first."
    )


class MetricVariableSource(models.TextChoices):
    CUSTOM = "custom", "custom"
    PROMQL = "promql", "promql"
    SQL = "sql", "sql"
    TEXTBOX = "textbox", "textbox"


class _MetricVariableSelectionSerializer(serializers.Serializer):
    name = serializers.RegexField(
        r"^[A-Za-z_][A-Za-z0-9_]*$",
        max_length=128,
        help_text="Variable name. Queries refer to it as `$name`.",
    )
    values = serializers.ListField(
        child=serializers.CharField(max_length=1024, allow_blank=True, trim_whitespace=False),
        max_length=1000,
        help_text="The selected values. When `all` is true, the options that All stands for.",
    )
    all = serializers.BooleanField(required=False, default=False, help_text="True when the variable is set to All.")
    allValue = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        default=None,
        max_length=1024,
        trim_whitespace=False,
        help_text="The text that All puts in a PromQL query. `.*` when it is empty.",
    )


class _MetricVariableOptionsRequestSerializer(serializers.Serializer):
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=MetricVariableSource.choices,
        help_text="Where the options come from: a static list, a PromQL query, a SQL query, or free text.",
    )
    query = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        default=None,
        max_length=10_000,
        help_text=(
            "The options query when `source` is `promql` or `sql`. It can refer to other variables as `$name`. "
            "PromQL supports label_values(label), label_values(selector, label), label_names(), metrics(regex) "
            "and query_result(expr). SQL returns the options in its first column."
        ),
    )
    customValues = serializers.ListField(
        child=serializers.CharField(max_length=1024, allow_blank=True, trim_whitespace=False),
        required=False,
        allow_null=True,
        default=None,
        max_length=1000,
        help_text="The options when `source` is `custom`.",
    )
    regex = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        default=None,
        max_length=1024,
        trim_whitespace=False,
        help_text=(
            "A regex that filters the options of a query, as `pattern` or `/pattern/flags`. "
            "With a capture group, each option is its first group. An invalid regex is rejected before any query runs."
        ),
    )
    variables = _MetricVariableSelectionSerializer(
        many=True,
        required=False,
        default=list,
        help_text="The current selection of the other dashboard variables that the query can refer to.",
    )
    dateFrom = serializers.CharField(
        required=False,
        allow_null=True,
        default=None,
        max_length=64,
        help_text=(
            "Start of the window that options come from, as in a dashboard date filter: "
            "ISO 8601 or a relative date such as '-7d'. Defaults to 24 hours ago."
        ),
    )
    dateTo = serializers.CharField(
        required=False,
        allow_null=True,
        default=None,
        max_length=64,
        help_text="End of the window that options come from, in the same format as dateFrom. Defaults to now.",
    )

    def validate_regex(self, value: str | None) -> str | None:
        try:
            check_metric_variable_regex(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value


class _MetricVariableOptionsResponseSerializer(serializers.Serializer):
    results = serializers.ListField(
        child=serializers.CharField(), help_text="The options of the variable, at most 1,000."
    )


class _MetricSamplesBodySerializer(serializers.Serializer):
    metricName = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text=(
            "Exact metric name to list raw emissions for (e.g. 'http.server.duration'). "
            "Omit to list emissions across all metric names — allowed only with traceId "
            "(the trace->metrics pivot)."
        ),
    )
    dateFrom = serializers.DateTimeField(
        help_text="Lower bound (inclusive) for the sample window. ISO 8601.",
    )
    dateTo = serializers.DateTimeField(
        required=False,
        help_text="Upper bound (exclusive) for the sample window. Defaults to now if omitted.",
    )
    traceId = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Restrict to emissions on this trace (hex trace id, as the tracing product uses) — the reverse metric->trace pivot. Omit for all traces.",
    )
    spanId = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Restrict to emissions recorded on this span (hex span id). Requires traceId, since a span id is only unique within its trace.",
    )
    metricType = serializers.ChoiceField(
        choices=[t.value for t in MetricType],
        required=False,
        allow_null=True,
        help_text="Constrain the emissions to one metric type. A name can exist as several types (e.g. a counter and a gauge); without this, emissions of every type sharing the name are listed together. Pass the same value used for the chart so both describe the same series.",
    )
    filters = _MetricFilterSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Label predicates ANDed together, matched against each emission's series. Pass the same filters used for the chart so the emissions listed are the ones behind it.",
    )
    limit = serializers.IntegerField(
        required=False,
        default=100,
        min_value=1,
        max_value=1000,
        help_text="Max emissions to return, newest first. Defaults to 100, capped at 1000.",
    )

    def validate(self, attrs: dict) -> dict:
        if not attrs.get("metricName") and not attrs.get("traceId"):
            raise serializers.ValidationError("metricName or traceId is required.")
        if attrs.get("spanId") and not attrs.get("traceId"):
            raise serializers.ValidationError("spanId requires traceId.")
        return attrs


class _MetricSamplesRequestSerializer(serializers.Serializer):
    query = _MetricSamplesBodySerializer(help_text="The raw-emissions query to execute.")


class _MetricEventSampleSerializer(serializers.Serializer):
    timestamp = serializers.CharField(help_text="When the metric was emitted, ISO 8601.")
    metric_name = serializers.CharField(help_text="Metric this emission belongs to.")
    metric_type = serializers.CharField(
        help_text="OTel metric type: gauge, sum, histogram, summary, or exponential_histogram."
    )
    value = serializers.FloatField(
        help_text="The emitted value. For histogram/summary points this is the distribution sum; pair with count."
    )
    count = serializers.IntegerField(
        help_text="Observations behind this point: 1 for gauges/counters, the distribution count for histograms/summaries."
    )
    unit = serializers.CharField(help_text="Unit of the value, if any.")
    aggregation_temporality = serializers.CharField(
        help_text="For counters: 'delta' or 'cumulative' (decides whether rate() must diff). Empty for gauges."
    )
    is_monotonic = serializers.BooleanField(help_text="True for monotonically increasing counters.")
    service_name = serializers.CharField(help_text="Service that emitted the metric.")
    trace_id = serializers.CharField(
        help_text="Trace this emission belongs to (hex, same form the tracing product uses); empty if none. Use it to pivot to the trace.",
    )
    span_id = serializers.CharField(help_text="Span this emission belongs to (hex); empty if none.")
    attributes = serializers.DictField(
        child=serializers.CharField(),
        help_text="Per-emission attributes (high-cardinality labels on the data point).",
    )
    resource_attributes = serializers.DictField(
        child=serializers.CharField(),
        help_text="Attributes of the resource (host, pod, service version) that emitted the metric.",
    )


class _MetricSamplesResponseSerializer(serializers.Serializer):
    results = _MetricEventSampleSerializer(
        many=True,
        help_text="Raw emissions ordered by timestamp descending.",
    )


class _MetricErrorSpikesParamsSerializer(serializers.Serializer):
    dateFrom = serializers.DateTimeField(
        help_text="Lower bound (inclusive) for the spike window. ISO 8601.",
    )
    dateTo = serializers.DateTimeField(
        required=False,
        help_text="Upper bound (exclusive) for the spike window. Defaults to now if omitted.",
    )


class _MetricErrorSpikeSerializer(serializers.Serializer):
    detected_at = serializers.CharField(help_text="When the error spike was detected, ISO 8601.")
    issue_id = serializers.CharField(help_text="Error Tracking issue that spiked.")
    issue_name = serializers.CharField(
        allow_null=True,
        help_text="Issue name, if one is set.",
    )


class _MetricErrorSpikesResponseSerializer(serializers.Serializer):
    results = _MetricErrorSpikeSerializer(
        many=True,
        help_text=(
            "Error Tracking issue spikes detected in the window, newest first. Team-wide: not yet "
            "scoped to a specific metric's service."
        ),
    )


@extend_schema(tags=["metrics"])
class MetricsViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "metrics"
    serializer_class = _FallbackSerializer

    @extend_schema(responses={200: _HasMetricsResponseSerializer})
    @action(detail=False, methods=["GET"], required_scopes=["metrics:read"])
    def has_metrics(self, request: Request, *args, **kwargs) -> Response:
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)
        has_metrics = team_has_metrics(self.team)
        derived = get_derived_series_status(
            self.team, can_read=lambda resource: self._can_read_derived_source(request, resource)
        )

        report_user_action(
            request.user,
            "metrics has_metrics checked",
            {
                "has_metrics": has_metrics,
                "has_derived_sources": derived.has_sources,
                "has_derived_metrics": derived.enabled,
            },
            team=self.team,
            request=request,
        )

        payload = _HasMetricsResponseSerializer(
            {
                "hasMetrics": has_metrics,
                "hasDerivedSources": derived.has_sources,
                "hasDerivedMetrics": derived.enabled,
            }
        )
        return Response(payload.data, status=status.HTTP_200_OK)

    @extend_schema(responses={200: _MetricsOverviewResponseSerializer})
    @action(
        detail=False,
        methods=["GET"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def overview(self, request: Request, *args, **kwargs) -> Response:
        """Ingestion rollup for the overview page: freshness of the newest
        datapoint plus per-service metric/series counts over the last day."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        overview = get_metrics_overview(team=self.team)

        report_user_action(
            request.user,
            "metrics overview viewed",
            {
                "service_count": len(overview.services),
                "has_ingested": overview.last_seen is not None,
            },
            team=self.team,
            request=request,
        )

        return Response(asdict(overview), status=status.HTTP_200_OK)

    @extend_schema(
        methods=["GET"],
        parameters=[_MetricCatalogListParamsSerializer],
        responses={200: _MetricNamesResponseSerializer},
    )
    @extend_schema(
        methods=["POST"],
        request=_MetricCatalogValuesParamsSerializer,
        responses={200: _MetricNamesResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET", "POST"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def values(self, request: Request, *args, **kwargs) -> Response:
        """Distinct metric names for the team. Backs the catalog UI."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        params = (
            _MetricCatalogValuesParamsSerializer(data=request.data)
            if request.method == "POST"
            else _MetricCatalogListParamsSerializer(data=request.query_params)
        )
        params.is_valid(raise_exception=True)

        try:
            results = list_metric_names(
                team=self.team,
                search=params.validated_data["value"],
                limit=params.validated_data["limit"],
                services=params.validated_data["service"],
                names=params.validated_data.get("names", []),
                match=params.validated_data.get("match", "substring"),
                include_sparklines=params.validated_data.get("sparklines", True),
                include_first_seen=params.validated_data.get("first_seen", False),
                include_series_stats=params.validated_data.get("series_stats", False),
                fold_histograms=params.validated_data.get("fold_histograms", False),
            )
        except ValueError as exc:
            raise ParseError(str(exc))

        return Response({"results": results}, status=status.HTTP_200_OK)

    @extend_schema(
        parameters=[_MetricValuesParamsSerializer],
        responses={200: _MetricPickerNamesResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def names(self, request: Request, *args, **kwargs) -> Response:
        """Distinct metric names for the viewer picker, without sparklines or caching."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        params = _MetricValuesParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        try:
            results = list_metric_picker_names(
                team=self.team,
                search=params.validated_data["value"],
                limit=params.validated_data["limit"],
                services=params.validated_data["service"],
            )
        except ValueError as exc:
            raise ParseError(str(exc))

        return Response({"results": results}, status=status.HTTP_200_OK)

    @extend_schema(
        parameters=[_MetricQueryCountsParamsSerializer],
        responses={200: _MetricQueryCountsResponseSerializer},
    )
    @action(detail=False, methods=["GET"], required_scopes=["metrics:read"])
    def query_counts(self, request: Request, *args, **kwargs) -> Response:
        """How often queries read each metric of the team. A metric that no query reads is not in the list."""
        params = _MetricQueryCountsParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        counts = list_metric_query_counts(
            team=self.team, days=params.validated_data["days"], limit=params.validated_data["limit"]
        )

        report_user_action(
            request.user,
            "metrics query counts viewed",
            {"days": params.validated_data["days"], "metric_count": len(counts)},
            team=self.team,
            request=request,
        )

        return Response(
            _MetricQueryCountsResponseSerializer({"results": [asdict(count) for count in counts]}).data,
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        parameters=[_MetricAttributeKeysParamsSerializer],
        responses={200: _MetricAttributeKeysResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def attributes(self, request: Request, *args, **kwargs) -> Response:
        """Attribute keys ordered by distinct series count, from highest to
        lowest. `metricName` limits choices to one metric."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        params = _MetricAttributeKeysParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        self._enforce_derived_source_access(request, [params.validated_data["metricName"]])

        try:
            results = list_metric_attribute_keys(
                team=self.team,
                metric_name=params.validated_data["metricName"],
                search=params.validated_data["search"],
                search_values=params.validated_data["search_values"],
                date_from=params.validated_data["dateFrom"],
                date_to=params.validated_data["dateTo"],
                limit=params.validated_data["limit"],
            )
        except ValueError as exc:
            raise ParseError(str(exc))

        return Response({"results": results, "count": len(results)}, status=status.HTTP_200_OK)

    @extend_schema(
        parameters=[_MetricAttributeValuesParamsSerializer],
        responses={200: _MetricAttributeValuesResponseSerializer},
    )
    @action(
        detail=False,
        methods=["GET"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def attribute_values(self, request: Request, *args, **kwargs) -> Response:
        """Observed values for one metric attribute key, most frequent first.
        Backs the filter bar's value autocomplete. `metricName` limits choices
        to one metric."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        params = _MetricAttributeValuesParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        self._enforce_derived_source_access(request, [params.validated_data["metricName"]])

        try:
            results = list_metric_attribute_values(
                team=self.team,
                key=params.validated_data["key"],
                metric_name=params.validated_data["metricName"],
                search=params.validated_data["value"],
                date_from=params.validated_data["dateFrom"],
                date_to=params.validated_data["dateTo"],
                limit=params.validated_data["limit"],
            )
        except ValueError as exc:
            raise ParseError(str(exc))

        return Response({"results": results}, status=status.HTTP_200_OK)

    @extend_schema(
        request=_MetricVariableOptionsRequestSerializer,
        responses={200: _MetricVariableOptionsResponseSerializer},
    )
    @action(
        detail=False,
        methods=["POST"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def variable_options(self, request: Request, *args, **kwargs) -> Response:
        """The options of one dashboard variable, for the variable selects on dashboards."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        body = _MetricVariableOptionsRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        # PromQL goes to Snuffle, which has its own gate, as the PromQL insights and the Prometheus API do.
        if data["source"] == MetricVariableSource.PROMQL and not posthog_feature_flag_enabled(
            SNUFFLE_API_FEATURE_FLAG,
            str(cast(User, request.user).distinct_id),
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
        ):
            raise PermissionDenied("PromQL variable queries are not enabled for this project.")
        self._enforce_api_queries_budget()
        variables = [
            MetricsDashboardVariable(
                name=selection["name"],
                source=MetricsDashboardVariableSource.CUSTOM,
                includeAll=selection["all"],
                allValue=selection["allValue"],
                current=MetricsDashboardVariableSelection(values=selection["values"], all=selection["all"]),
            )
            for selection in data["variables"]
        ]
        try:
            results = list_metric_variable_options(
                team=self.team,
                source=MetricsDashboardVariableSource(data["source"]),
                query=data["query"],
                custom_values=data["customValues"],
                regex=data["regex"],
                variables=variables,
                date_from=data["dateFrom"],
                date_to=data["dateTo"],
            )
        except ConcurrencyLimitExceeded as exc:
            raise Throttled(wait=CONCURRENCY_LIMIT_RETRY_AFTER_SECONDS, detail=CONCURRENCY_LIMIT_USER_MESSAGE) from exc
        except PromQLQueryTimeoutError as exc:
            raise _PromQLQueryTimeout(str(exc)) from exc
        except ValueError as exc:
            raise ParseError(str(exc))

        return Response({"results": results}, status=status.HTTP_200_OK)

    def _enforce_api_queries_budget(self) -> None:
        if get_query_tag_value("access_method") != "personal_api_key":
            return
        tag_queries(api_queries_budgeted=True)
        if api_queries_budget_enforcement_enabled(self.team):
            budget = get_api_queries_budget_status(self.team)
            if budget is not None and budget.remaining_bytes <= 0:
                raise Throttled(
                    wait=budget.retry_after_seconds,
                    detail="ClickHouse query byte budget exhausted. Try again later.",
                )

    @extend_schema(request=_MetricQueryRequestSerializer, responses={200: _MetricQueryResponseSerializer})
    @action(
        detail=False,
        methods=["POST"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def query(self, request: Request, *args, **kwargs) -> Response:
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        body = _MetricQueryRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        query_data = body.validated_data["query"]

        date_to: dt.datetime = query_data.get("dateTo") or timezone.now()
        raw_date_from = (request.data.get("query") or {}).get("dateFrom")
        if (query_data.get("promql") or "").strip():
            return self._run_promql_query(request, query_data, date_to, raw_date_from)
        try:
            if query_data.get("clauses"):
                clauses = tuple(_build_clause(c, name=c["name"]) for c in query_data["clauses"])
            else:
                clauses = (_build_clause(query_data, name="a"),)
            self._enforce_derived_source_access(request, [clause.metric_name for clause in clauses])
            if query_data.get("instant"):
                series = run_metric_instant_query(
                    team=self.team,
                    clauses=clauses,
                    time=query_data["time"],
                    interval=query_data.get("interval"),
                    formula=query_data.get("formula"),
                )
            else:
                metric_request = MetricQueryRequest(
                    clauses=clauses,
                    date_from=query_data["dateFrom"],
                    date_to=date_to,
                    interval=query_data.get("interval"),
                    formula=query_data.get("formula"),
                )
                series = run_metric_query(team=self.team, request=metric_request)
        except ValueError as exc:
            raise _query_error(exc, raw_date_from) from exc

        report_user_action(
            request.user,
            "metrics query ran",
            {
                "language": "builder",
                "aggregations": sorted({c.aggregation.value for c in clauses}),
                "clause_count": len(clauses),
                "has_formula": query_data.get("formula") is not None,
                "instant": bool(query_data.get("instant")),
                "output": query_data.get("output"),
                "series_count": len(series),
                "result_count": sum(len(s.points) for s in series),
                "is_derived": any(is_derived_metric_name(c.metric_name) for c in clauses),
            },
            team=self.team,
            request=request,
        )

        return _series_response(series, **_response_options(request, query_data, self.team))

    def _can_read_derived_source(self, request: Request, resource: APIScopeObject) -> bool:
        return not scopes_caller_lacks(
            request, [f"{resource}:read"]
        ) and self.user_access_control.check_access_level_for_resource(resource, "viewer")

    def _enforce_derived_source_access(self, request: Request, metric_names: Iterable[str]) -> None:
        # A derived metric reads spans or logs, so metrics access alone must not expose their attributes.
        resources = derived_metric_resources(metric_names)
        missing = scopes_caller_lacks(request, [f"{resource}:read" for resource in resources])
        if missing:
            raise InsufficientScope(
                missing, detail=f"Derived metrics read spans or logs, so they also need: {', '.join(missing)}."
            )
        for resource in resources:
            if not self.user_access_control.check_access_level_for_resource(resource, "viewer"):
                raise PermissionDenied(f"You do not have access to {resource}.")

    def _run_promql_query(
        self, request: Request, query_data: dict, date_to: dt.datetime, raw_date_from: object
    ) -> Response:
        if not posthog_feature_flag_enabled(
            SNUFFLE_API_FEATURE_FLAG,
            str(cast(User, request.user).distinct_id),
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
        ):
            raise PermissionDenied("PromQL queries are not enabled for this project.")
        self._enforce_api_queries_budget()
        step_hint = None
        try:
            if query_data.get("instant"):
                series = run_promql_instant_query(team=self.team, expr=query_data["promql"], time=query_data["time"])
            else:
                series = run_promql_query(
                    team=self.team,
                    expr=query_data["promql"],
                    date_from=query_data["dateFrom"],
                    date_to=date_to,
                    interval=query_data.get("interval"),
                )
                step_hint = promql_step_hint(
                    expr=query_data["promql"],
                    date_from=query_data["dateFrom"],
                    date_to=date_to,
                    interval=query_data.get("interval"),
                )
        except ConcurrencyLimitExceeded as exc:
            raise Throttled(wait=CONCURRENCY_LIMIT_RETRY_AFTER_SECONDS, detail=CONCURRENCY_LIMIT_USER_MESSAGE) from exc
        except PromQLQueryTimeoutError as exc:
            raise _PromQLQueryTimeout(str(exc)) from exc
        except PromQLQueryError as exc:
            if exc.transient:
                raise _PromQLBackendUnavailable(str(exc)) from exc
            raise ParseError(str(exc))
        except ValueError as exc:
            raise _query_error(exc, raw_date_from) from exc

        report_user_action(
            request.user,
            "metrics query ran",
            {
                "language": "promql",
                "instant": bool(query_data.get("instant")),
                "output": query_data.get("output"),
                "series_count": len(series),
                "result_count": sum(len(s.points) for s in series),
            },
            team=self.team,
            request=request,
        )
        return _series_response(series, **_response_options(request, query_data, self.team), step_hint=step_hint)

    @extend_schema(request=_MetricSamplesRequestSerializer, responses={200: _MetricSamplesResponseSerializer})
    @action(detail=False, methods=["POST"], required_scopes=["metrics:read"])
    def samples(self, request: Request, *args, **kwargs) -> Response:
        """Raw individual emissions for a metric (the events model), newest
        first — backs the Samples view and the metric->trace pivot."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        body = _MetricSamplesRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        query_data = body.validated_data["query"]

        filters = tuple(
            MetricFilter(key=f["key"], op=FilterOp(f["op"]), value=f["value"], scope=AttributeScope(f["scope"]))
            for f in query_data.get("filters") or []
        )
        try:
            samples = list_metric_event_samples(
                team=self.team,
                metric_name=query_data.get("metricName") or None,
                date_from=query_data["dateFrom"],
                date_to=query_data.get("dateTo") or timezone.now(),
                trace_id=query_data.get("traceId") or None,
                span_id=query_data.get("spanId") or None,
                filters=filters,
                metric_type=MetricType(query_data["metricType"]) if query_data.get("metricType") else None,
                limit=query_data.get("limit") or 100,
            )
        except ValueError as exc:
            raise ParseError(str(exc))

        report_user_action(
            request.user,
            "metrics samples listed",
            {
                "sample_count": len(samples),
                "has_trace_filter": bool(query_data.get("traceId")),
                "filter_count": len(filters),
            },
            team=self.team,
            request=request,
        )

        return Response({"results": [asdict(s) for s in samples]}, status=status.HTTP_200_OK)

    @extend_schema(
        parameters=[_MetricErrorSpikesParamsSerializer], responses={200: _MetricErrorSpikesResponseSerializer}
    )
    # Both scopes: the response is Error Tracking data, so a token scoped to metrics
    # alone must not reach it (scopes gate the token; the access-control check below
    # gates the user).
    @action(detail=False, methods=["GET"], required_scopes=["metrics:read", "error_tracking:read"])
    def error_spikes(self, request: Request, *args, **kwargs) -> Response:
        """Error Tracking issue spikes detected in a time window — backs the
        metrics chart's error-spike overlay (PoC). Team-wide: not yet scoped
        to the metric's own service."""
        # Layered on top of the viewset's `metrics` gate: the overlay is a PoC
        # kept to staff only, so it needs its own flag even once metrics is on.
        if not posthog_feature_flag_enabled(
            METRICS_ERROR_OVERLAYS_FEATURE_FLAG,
            str(cast(User, request.user).distinct_id),
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
        ):
            raise PermissionDenied("The metrics error-spike overlay is not enabled for this user.")

        # This action serves Error Tracking data (issue ids and names), so the caller
        # needs view access to that resource too — metrics access alone must not leak
        # it. The frontend hides the overlay on the same condition.
        if not self.user_access_control.check_access_level_for_resource("error_tracking", "viewer"):
            raise PermissionDenied("You do not have access to error tracking.")

        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        params = _MetricErrorSpikesParamsSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)

        spikes = list_metric_error_spikes(
            team=self.team,
            date_from=params.validated_data["dateFrom"],
            date_to=params.validated_data.get("dateTo") or timezone.now(),
        )

        return Response({"results": [asdict(s) for s in spikes]}, status=status.HTTP_200_OK)

    @extend_schema(request=_MetricAnomalyRequestSerializer, responses={200: _MetricAnomalyReportSerializer})
    @action(
        detail=False,
        methods=["POST"],
        required_scopes=["metrics:read"],
        throttle_classes=[ClickHouseBurstRateThrottle, ClickHouseSustainedRateThrottle],
    )
    def characterize(self, request: Request, *args, **kwargs) -> Response:
        """Characterize a metric anomaly: compare an anomaly window against a
        baseline, find the onset, and rank which label values moved."""
        tag_queries(product=Product.METRICS, feature=Feature.QUERY)

        body = _MetricAnomalyRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        query_data = body.validated_data["query"]

        filters = tuple(
            MetricFilter(key=f["key"], op=FilterOp(f["op"]), value=f["value"], scope=AttributeScope(f["scope"]))
            for f in query_data.get("filters") or []
        )
        try:
            report = characterize_metric_anomaly(
                team=self.team,
                metric_name=query_data["metricName"],
                anomaly_from=query_data["anomalyFrom"],
                anomaly_to=query_data.get("anomalyTo") or timezone.now(),
                baseline_from=query_data.get("baselineFrom"),
                baseline_to=query_data.get("baselineTo"),
                aggregation=query_data.get("aggregation"),
                quantile=query_data.get("quantile"),
                filters=filters,
                candidate_keys=tuple(query_data["candidateKeys"]) if query_data.get("candidateKeys") else None,
            )
        except ValueError as exc:
            raise ParseError(str(exc))

        report_user_action(
            request.user,
            "metrics anomaly characterized",
            {
                "aggregation": report.aggregation,
                "direction": report.direction,
                "mover_count": len(report.top_movers),
            },
            team=self.team,
            request=request,
        )

        return Response(asdict(report), status=status.HTTP_200_OK)
