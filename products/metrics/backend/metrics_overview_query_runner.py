"""No FINAL: the distinct counts and the `max()` reads give the same result on unmerged duplicate rows.

The series `last_seen` can lag the newest sample. Capture sends the series labels on the first sample
of each label window only, and `metric_series` takes rows only from labelled samples. So the
overview also reads the newest sample time from `metric_samples`, which takes every sample, and
keeps the later of the two. The `service_freshness_by_hour` projection answers that read without the
timestamp arrays.

Capture keeps sample timestamps up to 24 hours ahead of the server clock, so `last_seen` is capped at now.
"""

import datetime as dt
import contextvars
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from django.core.cache import cache

from opentelemetry import trace
from opentelemetry.trace import Span

from posthog.schema import HogQLQueryModifiers, HogQLQueryResponse

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.database.schema.metrics import HOGQL_MAX_BYTES_TO_READ_FOR_METRICS_USER_QUERIES
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.dataclasses import frozen
from posthog.models import Team
from posthog.settings import TEST

from products.metrics.backend.facade.contracts import MetricsOverview, MetricsServiceOverview

tracer = trace.get_tracer(__name__)

_QUERY_SETTINGS = HogQLGlobalSettings(
    max_bytes_to_read=HOGQL_MAX_BYTES_TO_READ_FOR_METRICS_USER_QUERIES,
    read_overflow_mode="break",
)

MAX_SERVICES = 500

# The newest-sample read returns the most recent services first. When a project has more services than this bound,
# a second read gets the listed services that the first read left out.
MAX_NEWEST_SAMPLE_SERVICES = 10 * MAX_SERVICES

DEFAULT_LOOKBACK = dt.timedelta(days=1)

# The overview page polls every 30 seconds. With the same TTL, all open tabs and viewers of a team share one read.
OVERVIEW_CACHE_TTL_SECONDS = 30


@frozen
class _ServiceRollup:
    service_name: str
    metric_names: int
    series: int
    last_seen: dt.datetime


@frozen
class _ServicesRollup:
    services: tuple[_ServiceRollup, ...]
    series: int
    last_seen: dt.datetime | None


@frozen
class _NewestSamples:
    overall: dt.datetime | None
    by_service: Mapping[str, dt.datetime]


def _newest(series_last_seen: dt.datetime | None, newest_sample: dt.datetime | None) -> dt.datetime | None:
    if series_last_seen is None or newest_sample is None:
        return series_last_seen or newest_sample
    return max(series_last_seen, newest_sample)


def _set_query_timing_attributes(span: Span, response: HogQLQueryResponse) -> None:
    timings = {timing.k: timing.t for timing in response.timings or ()}
    if (query_seconds := timings.get(".")) is not None:
        span.set_attribute("query.seconds", query_seconds)
    if (clickhouse_seconds := timings.get("./clickhouse_execute")) is not None:
        span.set_attribute("clickhouse.seconds", clickhouse_seconds)


class MetricsOverviewQueryRunner:
    def __init__(self, team: Team, *, lookback: dt.timedelta = DEFAULT_LOOKBACK) -> None:
        if lookback <= dt.timedelta(0):
            raise ValueError("lookback must be positive")

        self.team = team
        self.lookback = lookback

    def _lookback_interval(self) -> ast.Call:
        return ast.Call(name="toIntervalSecond", args=[ast.Constant(value=int(self.lookback.total_seconds()))])

    def _run_freshness_fallback(self) -> dt.datetime | None:
        with tracer.start_as_current_span("metrics.overview.freshness") as span:
            span.set_attribute("team_id", self.team.pk)
            query = parse_select(
                """
                    SELECT max(toNullable(last_seen)) AS last_seen_at
                    FROM posthog.metric_series
                    WHERE last_seen >= (SELECT max(time_bucket) FROM posthog.metric_names)
                """
            )
            assert isinstance(query, ast.SelectQuery)

            response = execute_hogql_query(
                query_type="MetricsOverviewFreshnessQuery",
                query=query,
                team=self.team,
                workload=Workload.METRICS,
                settings=_QUERY_SETTINGS,
            )
            _set_query_timing_attributes(span, response)
            if not response.results:
                return None
            return response.results[0][0]

    def _run_newest_samples(self, since: ast.Expr, only_services: Sequence[str] = ()) -> _NewestSamples:
        """The newest sample time of the team, and of each service with samples at or after the hour of `since`.

        The read does not depend on the series rollup, so it can run at the same time as the other overview reads.
        Every sample of a series is at or after its labelled samples. So for a service that the rollup lists, the
        newest sample is in the lookback window, and a window bound gives the same result as a bound at the hour
        of that service's series `last_seen`.
        """
        with tracer.start_as_current_span("metrics.overview.newest_sample") as span:
            span.set_attribute("team_id", self.team.pk)
            # The service_freshness_by_hour projection answers this query only while it groups and filters on its keys
            # and aggregates the bare timestamp_max column. The time zone conversion stays outside max() for that reason.
            query = parse_select(
                """
                    SELECT
                        service_name,
                        toTimeZone(max(timestamp_max), 'UTC') AS newest_sample_at
                    FROM posthog.metric_samples
                    WHERE time_bucket >= toStartOfHour(toTimeZone({since}, 'UTC'))
                      AND {service_filter}
                    GROUP BY service_name
                    ORDER BY newest_sample_at DESC
                    LIMIT {limit}
                """,
                placeholders={
                    "since": since,
                    "service_filter": (
                        parse_expr(
                            "service_name IN {names}",
                            placeholders={"names": ast.Tuple(exprs=[ast.Constant(value=n) for n in only_services])},
                        )
                        if only_services
                        else ast.Constant(value=True)
                    ),
                    "limit": ast.Constant(value=len(only_services) or MAX_NEWEST_SAMPLE_SERVICES),
                },
            )
            assert isinstance(query, ast.SelectQuery)

            response = execute_hogql_query(
                query_type="MetricsOverviewNewestSampleQuery",
                query=query,
                team=self.team,
                workload=Workload.METRICS,
                settings=_QUERY_SETTINGS,
                modifiers=HogQLQueryModifiers(convertToProjectTimezone=False),
            )
            _set_query_timing_attributes(span, response)
            return _NewestSamples(
                overall=response.results[0][1] if response.results else None,
                by_service={row[0]: row[1] for row in response.results},
            )

    def _run_metric_names_count(self) -> int:
        with tracer.start_as_current_span("metrics.overview.metric_names") as span:
            span.set_attribute("team_id", self.team.pk)
            query = parse_select(
                """
                    SELECT uniqExact(metric_name) AS metric_names
                    FROM posthog.metric_names
                    WHERE time_bucket >= toStartOfHour(now() - {lookback})
                """,
                placeholders={"lookback": self._lookback_interval()},
            )
            assert isinstance(query, ast.SelectQuery)

            response = execute_hogql_query(
                query_type="MetricsOverviewMetricNamesQuery",
                query=query,
                team=self.team,
                workload=Workload.METRICS,
                settings=_QUERY_SETTINGS,
            )
            _set_query_timing_attributes(span, response)
            if not response.results:
                return 0
            return int(response.results[0][0])

    def _run_services(self) -> _ServicesRollup:
        with tracer.start_as_current_span("metrics.overview.services") as span:
            span.set_attribute("team_id", self.team.pk)
            # The services_by_hour projection answers this query only while it filters on time_bucket, uses uniq,
            # and aggregates the bare last_seen column. The time zone conversion stays outside max() for that reason.
            # Each series has one service, so the sum of the service counts counts each series once.
            query = parse_select(
                """
                    SELECT
                        service_name,
                        uniqExact(metric_name) AS metric_names,
                        uniq(series_fingerprint) AS series,
                        toTimeZone(max(last_seen), 'UTC') AS last_seen_at,
                        sum(uniq(series_fingerprint)) OVER () AS total_series,
                        toTimeZone(max(max(last_seen)) OVER (), 'UTC') AS total_last_seen_at
                    FROM posthog.metric_series
                    WHERE time_bucket >= toStartOfHour(toTimeZone(now() - {lookback}, 'UTC'))
                    GROUP BY service_name
                    ORDER BY series DESC, service_name ASC
                    LIMIT {limit}
                """,
                placeholders={"lookback": self._lookback_interval(), "limit": ast.Constant(value=MAX_SERVICES)},
            )
            assert isinstance(query, ast.SelectQuery)

            response = execute_hogql_query(
                query_type="MetricsOverviewServicesQuery",
                query=query,
                team=self.team,
                workload=Workload.METRICS,
                settings=_QUERY_SETTINGS,
                modifiers=HogQLQueryModifiers(convertToProjectTimezone=False),
            )
            _set_query_timing_attributes(span, response)
            span.set_attribute("services.count", len(response.results))
            if not response.results:
                return _ServicesRollup(services=(), series=0, last_seen=None)
            return _ServicesRollup(
                services=tuple(
                    _ServiceRollup(
                        service_name=row[0],
                        metric_names=int(row[1]),
                        series=int(row[2]),
                        last_seen=row[3],
                    )
                    for row in response.results
                ),
                series=int(response.results[0][4]),
                last_seen=response.results[0][5],
            )

    def run(self) -> MetricsOverview:
        with tracer.start_as_current_span("metrics.overview.run") as span:
            span.set_attribute("team_id", self.team.pk)
            span.set_attribute("lookback_seconds", int(self.lookback.total_seconds()))

            window_start = parse_expr("now() - {lookback}", placeholders={"lookback": self._lookback_interval()})
            if TEST:
                rollup = self._run_services()
                metric_names = self._run_metric_names_count()
                newest_samples = self._run_newest_samples(window_start)
            else:
                with ThreadPoolExecutor(max_workers=3, thread_name_prefix="metrics_overview") as executor:
                    services_future = executor.submit(contextvars.copy_context().run, self._run_services)
                    metric_names_future = executor.submit(contextvars.copy_context().run, self._run_metric_names_count)
                    newest_samples_future = executor.submit(
                        contextvars.copy_context().run, self._run_newest_samples, window_start
                    )
                    rollup = services_future.result()
                    metric_names = metric_names_future.result()
                    newest_samples = newest_samples_future.result()

            series_last_seen = rollup.last_seen
            if not rollup.services:
                # A quiet project has no series in the window, so its last sample can be older than the window.
                series_last_seen = self._run_freshness_fallback()
                newest_samples = (
                    self._run_newest_samples(ast.Constant(value=series_last_seen))
                    if series_last_seen is not None
                    else _NewestSamples(overall=None, by_service={})
                )
            missing = [s.service_name for s in rollup.services if s.service_name not in newest_samples.by_service]
            if missing and len(newest_samples.by_service) >= MAX_NEWEST_SAMPLE_SERVICES:
                listed = self._run_newest_samples(window_start, missing)
                newest_samples = _NewestSamples(
                    overall=newest_samples.overall, by_service={**newest_samples.by_service, **listed.by_service}
                )

            now = dt.datetime.now(dt.UTC)
            last_seen = _newest(series_last_seen, newest_samples.overall)

            return MetricsOverview(
                last_seen=min(last_seen, now).isoformat() if last_seen is not None else None,
                metric_names=metric_names,
                series=rollup.series,
                lookback_seconds=int(self.lookback.total_seconds()),
                services=tuple(
                    MetricsServiceOverview(
                        service_name=service.service_name,
                        metric_names=service.metric_names,
                        series=service.series,
                        last_seen=min(
                            max(
                                service.last_seen,
                                newest_samples.by_service.get(service.service_name, service.last_seen),
                            ),
                            now,
                        ).isoformat(),
                    )
                    for service in rollup.services
                ),
            )


def cached_metrics_overview(team: Team, *, lookback: dt.timedelta = DEFAULT_LOOKBACK) -> MetricsOverview:
    runner = MetricsOverviewQueryRunner(team=team, lookback=lookback)
    cache_key = f"team:{team.pk}:metrics_overview:{int(lookback.total_seconds())}"
    cached = cache.get(cache_key)
    if isinstance(cached, dict):
        try:
            return MetricsOverview(
                **{
                    **cached,
                    "services": tuple(MetricsServiceOverview(**service) for service in cached["services"]),
                }
            )
        except (KeyError, TypeError):
            pass

    overview = runner.run()
    cache.set(cache_key, asdict(overview), OVERVIEW_CACHE_TTL_SECONDS)
    return overview
