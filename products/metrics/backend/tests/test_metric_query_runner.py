import re
import json
import struct
import datetime as dt
import threading
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import pytest
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import Workload
from posthog.models import Team
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.metrics.backend.facade.api import _output_unit, _SeriesUnits, run_metric_query
from products.metrics.backend.facade.contracts import MetricFilter, MetricGroupBy, MetricQueryClause, MetricQueryRequest
from products.metrics.backend.facade.enums import AttributeScope, FilterOp, MetricAggregation, MetricRangeFunction
from products.metrics.backend.metric_query_runner import (
    _INTERVAL_LADDER,
    MetricQueryRunner,
    _align_to_interval,
    attribute_field,
)
from products.metrics.backend.metric_samples_query_runner import MetricSamplesQueryRunner, build_metric_query_runner
from products.metrics.backend.metrics4_samples import METRICS4_CUTOVER, STALE_NAN_BITS
from products.metrics.backend.query_counts import list_metric_query_counts
from products.metrics.backend.tests._seeder import batched_seeding, seed_metric, truncate_metrics_tables

STALE_NAN = struct.unpack("<d", struct.pack("<Q", STALE_NAN_BITS))[0]


@pytest.mark.usefixtures("clickhouse_database")
class TestAlignToInterval(ClickhouseTestMixin, SimpleTestCase):
    @parameterized.expand(
        [
            (project_timezone, interval)
            for project_timezone in ("UTC", "Asia/Kolkata")
            for interval, _, _ in _INTERVAL_LADDER
        ]
    )
    def test_matches_clickhouse_bucket_boundaries(self, project_timezone: str, interval: str) -> None:
        # The runner floors `date_from` on the project time grid.
        # This must match `toStartOfInterval` to keep the first bucket complete.
        awkward = dt.datetime(2026, 3, 11, 17, 47, 33, 123456, tzinfo=dt.UTC)
        aligned = _align_to_interval(awkward, interval, tzinfo=ZoneInfo(project_timezone))

        interval_call = next(expr for name, _, expr in _INTERVAL_LADDER if name == interval)
        interval_arg = interval_call.args[0]
        assert isinstance(interval_arg, ast.Constant)
        interval_sql = f"{interval_call.name}({interval_arg.value})"
        ((bucket_label,),) = sync_execute(
            f"SELECT toString(toStartOfInterval(toTimeZone(toDateTime64(%(ts)s, 6, 'UTC'), %(tz)s), {interval_sql}))",
            {"ts": awkward.strftime("%Y-%m-%d %H:%M:%S.%f"), "tz": project_timezone},
        )
        # Compare strings to avoid driver date conversion. This also covers weeks.
        clickhouse_aligned = dt.datetime.fromisoformat(bucket_label).replace(tzinfo=ZoneInfo(project_timezone))

        self.assertEqual(aligned, clickhouse_aligned)
        self.assertLessEqual(aligned, awkward)


class TestMetricQueryRunner(ClickhouseTestMixin, APIBaseTest):
    runner_class: type[MetricQueryRunner] = MetricQueryRunner

    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()

    def test_rejects_unsupported_aggregation(self):
        with self.assertRaises(ValueError):
            self.runner_class(
                team=self.team,
                metric_name="x",
                aggregation="median",
                date_from=timezone.now() - dt.timedelta(hours=1),
                date_to=timezone.now(),
            )

    def test_rejects_inverted_date_range(self):
        now = timezone.now()
        with self.assertRaises(ValueError):
            self.runner_class(
                team=self.team,
                metric_name="x",
                aggregation="sum",
                date_from=now,
                date_to=now - dt.timedelta(hours=1),
            )

    def test_rejects_too_wide_date_range(self):
        now = timezone.now()
        with self.assertRaises(ValueError):
            self.runner_class(
                team=self.team,
                metric_name="x",
                aggregation="sum",
                date_from=now - dt.timedelta(days=32),
                date_to=now,
            )

    @parameterized.expand(
        [
            ("too_fine_is_coarsened", dt.timedelta(days=2), "second_15", "minute_15"),
            ("fitting_interval_is_kept", dt.timedelta(hours=2), "second_15", "second_15"),
            ("limit_is_kept", dt.timedelta(minutes=125), "second_15", "second_15"),
            ("six_hours_is_coarsened", dt.timedelta(hours=6), "second_15", "minute"),
            ("thirty_minutes", dt.timedelta(days=2), "minute_30", "minute_30"),
        ]
    )
    def test_resolves_interval(self, _name, span, interval, expected):
        now = timezone.now()
        runner = self.runner_class(
            team=self.team,
            metric_name="x",
            aggregation="sum",
            date_from=now - span,
            date_to=now,
            interval=interval,
        )
        self.assertEqual(runner.interval, expected)

    def test_rejects_invalid_regex_filter(self):
        now = timezone.now()
        runner = self.runner_class(
            team=self.team,
            metric_name="x",
            aggregation="sum",
            date_from=now - dt.timedelta(hours=1),
            date_to=now,
            filters=(MetricFilter(key="container", op=FilterOp.REGEX, value="(["),),
        )
        with self.assertRaises(ValueError):
            runner.run()

    def test_raises_when_row_limit_truncates(self):
        anchor = timezone.now().replace(second=0, microsecond=0) - dt.timedelta(minutes=10)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_trunc",
            points=[(anchor + dt.timedelta(minutes=m), 1.0) for m in range(6)],
        )
        runner = self.runner_class(
            team=self.team,
            metric_name="m_trunc",
            aggregation="sum",
            date_from=anchor - dt.timedelta(minutes=1),
            date_to=anchor + dt.timedelta(minutes=10),
            interval="minute",
        )
        with patch("products.metrics.backend.metric_query_runner._ROW_LIMIT", 5):
            with self.assertRaises(ValueError):
                runner.run()

    def test_returns_empty_for_no_data(self):
        runner = self.runner_class(
            team=self.team,
            metric_name="http.server.duration",
            aggregation="sum",
            date_from=timezone.now() - dt.timedelta(hours=1),
            date_to=timezone.now(),
        )
        self.assertEqual(runner.run(), [])

    def test_aggregates_sum_per_bucket(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[
                (anchor - dt.timedelta(minutes=5), 2.0),
                (anchor - dt.timedelta(minutes=20), 4.0),
            ],
            labels={"pod": "a"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=5), 3.0)],
            labels={"pod": "b"},
        )
        # Exclude a different metric.
        seed_metric(
            team_id=self.team.id,
            metric_name="m2",
            points=[(anchor - dt.timedelta(minutes=5), 99.0)],
        )

        runner = self.runner_class(
            team=self.team,
            metric_name="m1",
            aggregation="sum",
            date_from=anchor - dt.timedelta(hours=1),
            date_to=anchor,
        )
        results = runner.run()

        values_by_bucket = {row["time"]: row["value"] for row in results}
        self.assertEqual(sum(values_by_bucket.values()), 9.0)

    @parameterized.expand(
        [
            # Raw samples sum to 66 and vary with scrape count.
            ("sum", 33.0),
            # Sample-weighted average is 11.0.
            ("avg", 16.5),
            # Raw samples count as 6.
            ("count", 2.0),
            # Raw samples would select the stale value 1.0.
            ("min", 3.0),
            ("max", 30.0),
        ]
    )
    def test_aggregations_run_across_series_not_samples(self, aggregation: str, expected: float):
        anchor = timezone.now().replace(second=0, microsecond=0)
        bucket = anchor - dt.timedelta(minutes=5)
        for pod, values in (("a", (1.0, 2.0, 3.0)), ("b", (10.0, 20.0, 30.0))):
            seed_metric(
                team_id=self.team.id,
                metric_name="m_multi",
                points=[(bucket + dt.timedelta(seconds=10 * i), value) for i, value in enumerate(values)],
                labels={"pod": pod},
            )

        runner = self.runner_class(
            team=self.team,
            metric_name="m_multi",
            aggregation=aggregation,
            date_from=anchor - dt.timedelta(hours=1),
            date_to=anchor,
        )

        self.assertEqual([row["value"] for row in runner.run()], [expected])

    @parameterized.expand([("sum",), ("avg",), ("count",)])
    def test_skips_prometheus_stale_markers(self, aggregation: str):
        anchor = timezone.now().replace(second=0, microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_stale",
            points=[(anchor - dt.timedelta(minutes=20), 2.0), (anchor - dt.timedelta(minutes=5), STALE_NAN)],
            labels={"pod": "a"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m_stale",
            points=[(anchor - dt.timedelta(minutes=5), 3.0)],
            labels={"pod": "b"},
        )

        rows = self.runner_class(
            team=self.team,
            metric_name="m_stale",
            aggregation=aggregation,
            date_from=anchor - dt.timedelta(hours=1),
            date_to=anchor,
        ).run()

        expected = [1.0, 1.0] if aggregation == "count" else [2.0, 3.0]
        self.assertEqual([row["value"] for row in rows], expected)

    def test_unaligned_date_from_reads_the_whole_first_bucket(self):
        # Relative presets can start inside a bucket. The whole bucket must count.
        anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor + dt.timedelta(seconds=5), 3.0)],
            labels={"pod": "a"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor + dt.timedelta(seconds=40), 4.0)],
            labels={"pod": "b"},
        )

        rows = self.runner_class(
            team=self.team,
            metric_name="m1",
            aggregation="sum",
            date_from=anchor + dt.timedelta(seconds=20),
            date_to=anchor + dt.timedelta(minutes=1),
            interval="minute",
        ).run()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 7.0)
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, anchor)

    def test_first_bucket_is_whole_on_a_project_away_from_utc(self):
        # In a half-hour time zone, a UTC floor can drop the first bucket.
        self.team.timezone = "Asia/Kolkata"
        self.team.save()
        bucket_start = dt.datetime(2026, 9, 17, 7, 30, tzinfo=dt.UTC)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(bucket_start + dt.timedelta(minutes=15), 3.0)],
        )

        rows = self.runner_class(
            team=self.team,
            metric_name="m1",
            aggregation="sum",
            date_from=bucket_start + dt.timedelta(minutes=45),
            date_to=bucket_start + dt.timedelta(hours=1),
            interval="hour",
        ).run()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["value"], 3.0)
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, bucket_start)

    def test_synthetic_original_timestamp_does_not_split_a_series(self):
        anchor = timezone.now().replace(second=0, microsecond=0)
        bucket = anchor - dt.timedelta(minutes=5)
        # Ingestion excludes `posthog.original_timestamp` from series identity.
        for index, value in enumerate((1.0, 2.0, 3.0)):
            seed_metric(
                team_id=self.team.id,
                metric_name="m_skewed",
                points=[(bucket + dt.timedelta(seconds=10 * index), value)],
                labels={"pod": "a", "posthog.original_timestamp": f"2020-01-0{index + 1}T00:00:00+00:00"},
            )

        runner = self.runner_class(
            team=self.team,
            metric_name="m_skewed",
            aggregation="sum",
            date_from=anchor - dt.timedelta(hours=1),
            date_to=anchor,
        )

        self.assertEqual([row["value"] for row in runner.run()], [3.0])

    def test_reads_points_ingested_without_observed_timestamps(self):
        # Both points sit in one storage hour, so ingest writes a single samples row.
        anchor = timezone.now().replace(minute=0, second=0, microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=50), 2.0), (anchor - dt.timedelta(minutes=49), 3.0)],
        )

        stored = sync_execute(
            "SELECT length(timestamp_arr), length(observed_timestamp_arr) FROM metrics4_samples WHERE team_id = %(team_id)s",
            {"team_id": self.team.id},
        )
        runner = self.runner_class(
            team=self.team,
            metric_name="m1",
            aggregation="sum",
            date_from=anchor - dt.timedelta(hours=1),
            date_to=anchor,
        )

        self.assertEqual(stored, [(2, 0)])
        self.assertEqual(sum(row["value"] for row in runner.run()), 5.0)

    def test_respects_team_isolation(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=99999,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=5), 5.0)],
        )

        runner = self.runner_class(
            team=self.team,
            metric_name="m1",
            aggregation="sum",
            date_from=anchor - dt.timedelta(hours=1),
            date_to=anchor,
        )
        self.assertEqual(runner.run(), [])


class TestMetricsQueryAPI(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()

    def test_query_requires_authentication(self):
        self.client.logout()
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={"query": {"metricName": "m1", "aggregation": "sum", "dateFrom": "2026-01-01T00:00:00Z"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_query_rejects_top_level_metric_type_with_clauses(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "clauses": [{"name": "a", "metricName": "m1", "aggregation": "sum"}],
                    "metricType": "gauge",
                    "dateFrom": "2026-01-01T00:00:00Z",
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_query_validates_required_fields(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={"query": {"aggregation": "sum", "dateFrom": "2026-01-01T00:00:00Z"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_query_validates_aggregation_choice(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={"query": {"metricName": "m1", "aggregation": "median", "dateFrom": "2026-01-01T00:00:00Z"}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_query_with_no_matching_series_returns_a_hint(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "missing_metric",
                    "aggregation": "max",
                    "dateFrom": (timezone.now() - dt.timedelta(hours=1)).isoformat(),
                }
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(all(series["points"] == [] for series in response.json()["results"]))
        self.assertIn("metric-names-list", response.json()["hint"])

    @parameterized.expand([("relative", {"dateFrom": "-1h"}), ("max_lookback", {"dateFrom": "-31d"}), ("omitted", {})])
    def test_query_accepts_relative_or_omitted_date_from(self, _name: str, date_params: dict[str, str]):
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(timezone.now().replace(microsecond=0) - dt.timedelta(minutes=10), 4.0)],
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={"query": {"metricName": "m1", "aggregation": "sum", **date_params}},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(sum(point["value"] for point in response.json()["results"][0]["points"]), 4.0)

    def test_omitted_date_from_covers_the_24_hours_before_date_to(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(team_id=self.team.id, metric_name="m1", points=[(anchor - dt.timedelta(hours=2), 1.0)])
        seed_metric(team_id=self.team.id, metric_name="m1", points=[(anchor - dt.timedelta(hours=30), 10.0)])

        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "m1",
                    "aggregation": "sum",
                    "dateTo": (anchor - dt.timedelta(hours=1)).isoformat(),
                }
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(sum(point["value"] for point in response.json()["results"][0]["points"]), 1.0)

    @parameterized.expand(
        [
            ("days", {"dateFrom": "-1000000000d"}),
            ("years", {"dateFrom": "-10000y"}),
            ("non_ascii_digits", {"dateFrom": "-1\u0661h"}),
            ("default_window_before_year_one", {"dateTo": "0001-01-01T12:00:00Z"}),
        ]
    )
    def test_query_rejects_out_of_range_relative_date(self, _name: str, date_params: dict[str, str]):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={"query": {"metricName": "m1", "aggregation": "sum", **date_params}},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_query_returns_aggregated_points(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=10), 1.0)],
            labels={"pod": "a"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=10), 2.0)],
            labels={"pod": "b"},
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "m1",
                    "aggregation": "sum",
                    "dateFrom": (anchor - dt.timedelta(hours=1)).isoformat(),
                    "dateTo": anchor.isoformat(),
                }
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertIn("results", body)
        self.assertNotIn("hint", body)
        self.assertEqual(len(body["results"]), 1)
        series = body["results"][0]
        self.assertEqual(series["labels"], {})
        self.assertEqual(series["metric_name"], "m1")
        self.assertEqual(series["clause"], "a")
        self.assertEqual(sum(point["value"] for point in series["points"]), 3.0)


class TestAttributeField(ClickhouseTestMixin, APIBaseTest):
    """Test `attribute_field` with real `metric_series` queries."""

    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()

    def _select_attribute(self, expr: ast.Expr, metric_name: str) -> str | None:
        query = parse_select(
            """
                SELECT {expr} AS value FROM posthog.metric_series
                WHERE metric_name = {metric_name} LIMIT 1
            """,
            placeholders={"expr": expr, "metric_name": ast.Constant(value=metric_name)},
        )
        assert isinstance(query, ast.SelectQuery)
        response = execute_hogql_query(
            query_type="AttributeFieldTest",
            query=query,
            team=self.team,
            workload=Workload.METRICS,
        )
        if not response.results:
            return None
        return response.results[0][0]

    def test_rejects_unknown_scope(self):
        with self.assertRaises(ValueError):
            attribute_field("container", scope="bogus")  # type: ignore[arg-type]

    def test_resource_scope_reads_resource_attributes(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_resource",
            points=[(anchor, 1.0)],
            resource_labels={"service_version": "1.2.3"},
        )
        value = self._select_attribute(attribute_field("service_version", scope="resource"), "m_resource")
        self.assertEqual(value, "1.2.3")

    @parameterized.expand(
        [
            (f"{key}_{scope}", key, scope)
            for key in ("service_name", "service.name")
            for scope in ("auto", "resource", "attribute")
        ]
    )
    def test_service_name_resolves_to_first_class_column(self, _name: str, key: str, scope: str) -> None:
        # Ingestion extracts service name to a column in every scope.
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_service",
            points=[(anchor, 1.0)],
            service_name="logs-ingestion",
        )
        value = self._select_attribute(attribute_field(key, scope=scope), "m_service")  # type: ignore[arg-type]
        self.assertEqual(value, "logs-ingestion")

    def test_attribute_scope_reads_attributes_via_alias(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_attribute",
            points=[(anchor, 1.0)],
            labels={"http_method": "POST"},
        )
        value = self._select_attribute(attribute_field("http_method", scope="attribute"), "m_attribute")
        self.assertEqual(value, "POST")

    def test_auto_scope_prefers_resource_when_present(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_auto_resource",
            points=[(anchor, 1.0)],
            resource_labels={"container": "capture-logs"},
            labels={"container": "should-not-win"},
        )
        value = self._select_attribute(attribute_field("container"), "m_auto_resource")
        self.assertEqual(value, "capture-logs")

    def test_auto_scope_falls_back_to_attribute_when_resource_empty(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_auto_attribute",
            points=[(anchor, 1.0)],
            labels={"endpoint": "/api/projects/2/metrics/query"},
        )
        value = self._select_attribute(attribute_field("endpoint"), "m_auto_attribute")
        self.assertEqual(value, "/api/projects/2/metrics/query")

    def test_auto_scope_returns_empty_when_neither_present(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m_auto_missing",
            points=[(anchor, 1.0)],
        )
        value = self._select_attribute(attribute_field("nonexistent"), "m_auto_missing")
        self.assertEqual(value, "")


class TestRunMetricQueryFacade(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()

    def _request(self, **overrides):
        anchor = timezone.now().replace(microsecond=0)
        defaults: dict[str, Any] = {
            "clauses": (MetricQueryClause(name="a", metric_name="m1", aggregation=MetricAggregation.SUM),),
            "date_from": anchor - dt.timedelta(hours=1),
            "date_to": anchor,
        }
        defaults.update(overrides)
        return MetricQueryRequest(**defaults)

    def test_single_clause_returns_one_series_with_empty_labels(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=10), 1.5)],
            service_name="svc-a",
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=10), 2.5)],
            service_name="svc-b",
        )

        series = run_metric_query(team=self.team, request=self._request())

        self.assertEqual(len(series), 1)
        self.assertEqual(series[0].labels, {})
        self.assertEqual(series[0].metric_name, "m1")
        self.assertEqual(series[0].clause, "a")
        self.assertEqual(sum(p.value for p in series[0].points), 4.0)

    def test_counts_one_query_for_each_metric_it_reads(self):
        run_metric_query(
            team=self.team,
            request=self._request(
                clauses=(
                    MetricQueryClause(name="a", metric_name="m1", aggregation=MetricAggregation.SUM),
                    MetricQueryClause(name="b", metric_name="m2", aggregation=MetricAggregation.SUM),
                    MetricQueryClause(name="c", metric_name="m1", aggregation=MetricAggregation.AVG),
                )
            ),
        )

        counts = list_metric_query_counts(self.team)
        self.assertEqual({count.metric_name: count.query_count for count in counts}, {"m1": 1, "m2": 1})

    def test_attaches_ingested_unit_to_series(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="ms",
            points=[(anchor - dt.timedelta(minutes=10), 1.5)],
        )

        series = run_metric_query(team=self.team, request=self._request())

        self.assertEqual(len(series), 1)
        self.assertEqual(series[0].unit, "ms")

    def test_inconsistent_units_across_merged_series_leave_unit_unset(self):
        """An ungrouped query merges series; if they disagree on the unit there
        is no correct single unit, so the series carries none rather than an
        arbitrary one."""
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="ms",
            points=[(anchor - dt.timedelta(minutes=10), 1.5)],
            service_name="svc-a",
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="s",
            points=[(anchor - dt.timedelta(minutes=10), 2.5)],
            service_name="svc-b",
        )

        series = run_metric_query(team=self.team, request=self._request())

        self.assertEqual(len(series), 1)
        self.assertIsNone(series[0].unit)

    def test_mixed_unit_and_unitless_merge_leaves_unit_unset(self):
        """A unitless series merged with a unit-carrying one is still a mixed
        result: the unit only applies when every contributing series agrees."""
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="ms",
            points=[(anchor - dt.timedelta(minutes=10), 1.5)],
            service_name="svc-a",
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=10), 2.5)],
            service_name="svc-b",
        )

        series = run_metric_query(team=self.team, request=self._request())

        self.assertEqual(len(series), 1)
        self.assertIsNone(series[0].unit)

    @parameterized.expand(
        [
            ("two_series_merged", 2, False),
            # More series than the default HogQL row limit of 100, and than the 100 series a grouped clause keeps.
            ("many_series_merged", 200, False),
            ("many_series_grouped", 200, True),
        ]
    )
    def test_consistent_units_across_series_attach(self, _name, series_count, grouped):
        anchor = timezone.now().replace(microsecond=0)
        with batched_seeding():
            for index in range(series_count):
                seed_metric(
                    team_id=self.team.id,
                    metric_name="m1",
                    unit="ms",
                    points=[(anchor - dt.timedelta(minutes=10), 1.5)],
                    labels={"pod": str(index)},
                )
        clause = MetricQueryClause(
            name="a",
            metric_name="m1",
            aggregation=MetricAggregation.SUM,
            group_by=(MetricGroupBy(key="pod"),) if grouped else (),
        )

        series = run_metric_query(team=self.team, request=self._request(clauses=(clause,)))

        self.assertEqual({s.unit for s in series}, {"ms"})

    def test_grouped_series_attach_their_own_unit(self):
        """Grouped series each get the unit of their underlying series, so two
        groups of one metric can carry different units."""
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="ms",
            points=[(anchor - dt.timedelta(minutes=10), 1.5)],
            labels={"pod": "a"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="s",
            points=[(anchor - dt.timedelta(minutes=10), 2.5)],
            labels={"pod": "b"},
        )

        series = run_metric_query(
            team=self.team,
            request=self._request(
                clauses=(
                    MetricQueryClause(
                        name="a",
                        metric_name="m1",
                        aggregation=MetricAggregation.SUM,
                        group_by=(MetricGroupBy(key="pod"),),
                    ),
                )
            ),
        )

        self.assertEqual(len(series), 2)
        by_pod = {s.labels["pod"]: s for s in series}
        self.assertEqual(by_pod["a"].unit, "ms")
        self.assertEqual(by_pod["b"].unit, "s")

    def test_series_without_unit_has_none(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            points=[(anchor - dt.timedelta(minutes=10), 1.5)],
        )

        series = run_metric_query(team=self.team, request=self._request())

        self.assertEqual(len(series), 1)
        self.assertIsNone(series[0].unit)

    def test_formula_series_carries_no_unit(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            unit="ms",
            points=[(anchor - dt.timedelta(minutes=10), 2.0)],
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m2",
            unit="s",
            points=[(anchor - dt.timedelta(minutes=10), 4.0)],
        )

        series = run_metric_query(
            team=self.team,
            request=self._request(
                clauses=(
                    MetricQueryClause(name="a", metric_name="m1", aggregation=MetricAggregation.SUM),
                    MetricQueryClause(name="b", metric_name="m2", aggregation=MetricAggregation.SUM),
                ),
                formula="a / b",
            ),
        )

        self.assertEqual(len(series), 1)
        self.assertEqual(series[0].clause, "formula")
        self.assertIsNone(series[0].unit)

    @parameterized.expand(
        [
            ("count_counts_series", MetricAggregation.COUNT, None, None),
            ("rate_is_per_second", MetricAggregation.SUM, MetricRangeFunction.RATE, "ms/s"),
        ]
    )
    def test_series_unit_is_the_unit_of_the_output(self, _name, aggregation, range_function, expected_unit):
        anchor = timezone.now().replace(second=0, microsecond=0) - dt.timedelta(minutes=30)
        seed_metric(
            team_id=self.team.id,
            metric_name="m1",
            metric_type="sum",
            is_monotonic=True,
            unit="ms",
            points=[(anchor, 0.0), (anchor + dt.timedelta(seconds=30), 30.0)],
        )

        series = run_metric_query(
            team=self.team,
            request=self._request(
                clauses=(
                    MetricQueryClause(
                        name="a", metric_name="m1", aggregation=aggregation, range_function=range_function
                    ),
                ),
                date_from=anchor - dt.timedelta(minutes=1),
                date_to=anchor + dt.timedelta(minutes=2),
                interval="minute",
            ),
        )

        self.assertEqual(len(series), 1)
        self.assertEqual(series[0].unit, expected_unit)

    def test_quantile_095_maps_to_p95(self):
        anchor = timezone.now().replace(microsecond=0)
        seed_metric(team_id=self.team.id, metric_name="m1", points=[(anchor - dt.timedelta(minutes=10), 5.0)])

        series = run_metric_query(
            team=self.team,
            request=self._request(
                clauses=(
                    MetricQueryClause(
                        name="a", metric_name="m1", aggregation=MetricAggregation.QUANTILE, quantile=0.95
                    ),
                )
            ),
        )
        self.assertEqual(len(series), 1)

    @parameterized.expand(
        [
            (
                "quantile_other_than_p95",
                {
                    "clauses": (
                        MetricQueryClause(
                            name="a", metric_name="m1", aggregation=MetricAggregation.QUANTILE, quantile=0.5
                        ),
                    )
                },
            ),
        ]
    )
    def test_not_yet_supported_features_raise_value_error(self, _name, overrides):
        with self.assertRaises(ValueError):
            run_metric_query(team=self.team, request=self._request(**overrides))


class TestRunMetricQueryInParallel(SimpleTestCase):
    def test_the_clause_queries_and_the_unit_lookup_run_at_the_same_time_and_close_their_connections(self) -> None:
        # Each query waits until all three run, so a serial run breaks the barrier.
        barrier = threading.Barrier(3, timeout=5)
        anchor = dt.datetime(2026, 1, 1, 12, tzinfo=dt.UTC)

        class _Runner:
            def run(self) -> list[dict[str, Any]]:
                barrier.wait()
                return [{"time": anchor.isoformat(), "value": 1.0, "labels": {}, "series_fingerprints": [1]}]

        def units(_team: Team, _names: set[str]) -> _SeriesUnits:
            barrier.wait()
            return _SeriesUnits(by_fingerprint={1: "ms"})

        with (
            override_settings(IN_UNIT_TESTING=False),
            patch("products.metrics.backend.facade.api.build_metric_query_runner", side_effect=lambda **_: _Runner()),
            patch("products.metrics.backend.facade.api._series_units", side_effect=units),
            patch("products.metrics.backend.facade.api.record_metric_queries"),
            patch("products.metrics.backend.facade.api.connection") as connection,
        ):
            series = run_metric_query(
                team=Team(id=1),
                request=MetricQueryRequest(
                    clauses=(
                        MetricQueryClause(name="a", metric_name="m1", aggregation=MetricAggregation.SUM),
                        MetricQueryClause(name="b", metric_name="m2", aggregation=MetricAggregation.SUM),
                    ),
                    date_from=anchor - dt.timedelta(hours=1),
                    date_to=anchor,
                ),
            )

        assert [(item.clause, item.unit, [point.value for point in item.points]) for item in series] == [
            ("a", "ms", [1.0]),
            ("b", "ms", [1.0]),
        ]
        # Each worker closes the Postgres connection that it opened.
        assert connection.close.call_count == 3


class TestOutputUnit(SimpleTestCase):
    @parameterized.expand(
        [
            ("sum_keeps_unit", "ms", MetricAggregation.SUM, None, "ms"),
            ("max_keeps_unit", "By", MetricAggregation.MAX, None, "By"),
            ("increase_keeps_unit", "ms", MetricAggregation.INCREASE, None, "ms"),
            ("increase_range_keeps_unit", "ms", MetricAggregation.SUM, MetricRangeFunction.INCREASE, "ms"),
            ("histogram_quantile_keeps_unit", "s", MetricAggregation.HISTOGRAM_QUANTILE, None, "s"),
            ("count_drops_unit", "ms", MetricAggregation.COUNT, None, None),
            ("count_after_rate_drops_unit", "ms", MetricAggregation.COUNT, MetricRangeFunction.RATE, None),
            ("rate_aggregation_per_second", "ms", MetricAggregation.RATE, None, "ms/s"),
            ("rate_range_per_second", "By", MetricAggregation.AVG, MetricRangeFunction.RATE, "By/s"),
            ("rate_of_annotation", "{request}", MetricAggregation.RATE, None, "{request}/s"),
            ("rate_of_one", "1", MetricAggregation.RATE, None, "1/s"),
            ("rate_of_unitless", "", MetricAggregation.RATE, None, "1/s"),
            ("unitless_without_rate", "", MetricAggregation.SUM, None, None),
            ("rate_of_disagreeing_units", None, MetricAggregation.RATE, None, None),
            ("count_rate_is_observations_per_second", "s", MetricAggregation.COUNT_RATE, None, "1/s"),
            ("count_rate_of_disagreeing_units", None, MetricAggregation.COUNT_RATE, None, "1/s"),
            ("count_increase_is_a_plain_number", "s", MetricAggregation.COUNT_INCREASE, None, None),
            (
                "unitless_seconds_histogram_quantile",
                "",
                MetricAggregation.HISTOGRAM_QUANTILE,
                None,
                "s",
                "latency_seconds",
            ),
            ("unitless_bytes_histogram_quantile", "", MetricAggregation.HISTOGRAM_QUANTILE, None, "By", "size_bytes"),
            ("ingested_unit_wins_over_name", "ms", MetricAggregation.HISTOGRAM_QUANTILE, None, "ms", "latency_seconds"),
            (
                "disagreeing_units_ignore_name",
                None,
                MetricAggregation.HISTOGRAM_QUANTILE,
                None,
                None,
                "latency_seconds",
            ),
            ("unitless_seconds_gauge_average", "", MetricAggregation.AVG, None, None, "start_time_seconds"),
        ]
    )
    def test_output_unit(self, _name, ingested, aggregation, range_function, expected, metric_name="m1"):
        quantile = 0.5 if aggregation.needs_quantile else None
        clause = MetricQueryClause(
            name="a", metric_name=metric_name, aggregation=aggregation, range_function=range_function, quantile=quantile
        )
        self.assertEqual(_output_unit(ingested, clause), expected)


class TestMetricFilters(ClickhouseTestMixin, APIBaseTest):
    runner_class: type[MetricQueryRunner] = MetricQueryRunner

    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = timezone.now().replace(microsecond=0)
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=5), 1.0)],
            labels={"env": "prod", "path": "/api"},
            resource_labels={"k8s.pod.name": "web-1"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=5), 10.0)],
            labels={"env": "dev", "path": "/web"},
            resource_labels={"k8s.pod.name": "web-2"},
        )

    def _total(self, filters: tuple[MetricFilter, ...]) -> float:
        runner = self.runner_class(
            team=self.team,
            metric_name="req",
            aggregation="sum",
            date_from=self.anchor - dt.timedelta(hours=1),
            date_to=self.anchor,
            filters=filters,
        )
        return sum(row["value"] for row in runner.run())

    @parameterized.expand(
        [
            ("eq_attribute", MetricFilter(key="env", op=FilterOp.EQ, value="prod"), 1.0),
            ("neq_attribute", MetricFilter(key="env", op=FilterOp.NEQ, value="prod"), 10.0),
            ("regex", MetricFilter(key="path", op=FilterOp.REGEX, value="^/a"), 1.0),
            ("not_regex", MetricFilter(key="path", op=FilterOp.NOT_REGEX, value="^/a"), 10.0),
            (
                "eq_resource_scope",
                MetricFilter(key="k8s.pod.name", op=FilterOp.EQ, value="web-2", scope=AttributeScope.RESOURCE),
                10.0,
            ),
            (
                "auto_scope_falls_back_to_attribute",
                MetricFilter(key="env", op=FilterOp.EQ, value="dev", scope=AttributeScope.AUTO),
                10.0,
            ),
            ("eq_no_match", MetricFilter(key="env", op=FilterOp.EQ, value="staging"), 0.0),
            (
                "neq_matches_rows_lacking_key",
                MetricFilter(key="nonexistent", op=FilterOp.NEQ, value="x"),
                11.0,
            ),
        ]
    )
    def test_single_filter(self, _name, filter, expected_total):
        self.assertEqual(self._total((filter,)), expected_total)

    def test_filters_are_anded(self):
        self.assertEqual(
            self._total(
                (
                    MetricFilter(key="env", op=FilterOp.EQ, value="prod"),
                    MetricFilter(key="path", op=FilterOp.EQ, value="/api"),
                )
            ),
            1.0,
        )
        self.assertEqual(
            self._total(
                (
                    MetricFilter(key="env", op=FilterOp.EQ, value="prod"),
                    MetricFilter(key="path", op=FilterOp.EQ, value="/web"),
                )
            ),
            0.0,
        )

    def test_window_keeps_a_series_with_samples_outside_the_range(self):
        # The filter subquery bounds `metric_series` by `last_seen`, the series'
        # newest sample. Samples on either side of the chart window must not cost
        # the series its in-window points.
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[
                (self.anchor - dt.timedelta(hours=6), 3.0),
                (self.anchor - dt.timedelta(hours=2, minutes=30), 4.0),
                (self.anchor - dt.timedelta(minutes=5), 5.0),
            ],
            labels={"env": "staging", "path": "/api"},
        )
        runner = self.runner_class(
            team=self.team,
            metric_name="req",
            aggregation="sum",
            date_from=self.anchor - dt.timedelta(hours=3),
            date_to=self.anchor - dt.timedelta(hours=2),
            filters=(MetricFilter(key="env", op=FilterOp.EQ, value="staging"),),
        )
        self.assertEqual(sum(row["value"] for row in runner.run()), 4.0)

    def test_filters_via_api(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "req",
                    "aggregation": "sum",
                    "filters": [{"key": "env", "op": "eq", "value": "prod"}],
                    "dateFrom": (self.anchor - dt.timedelta(hours=1)).isoformat(),
                    "dateTo": self.anchor.isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        series = response.json()["results"][0]
        self.assertEqual(sum(p["value"] for p in series["points"]), 1.0)

    def test_filters_via_facade(self):
        series = run_metric_query(
            team=self.team,
            request=MetricQueryRequest(
                clauses=(
                    MetricQueryClause(
                        name="a",
                        metric_name="req",
                        aggregation=MetricAggregation.SUM,
                        filters=(MetricFilter(key="env", op=FilterOp.EQ, value="dev"),),
                    ),
                ),
                date_from=self.anchor - dt.timedelta(hours=1),
                date_to=self.anchor,
            ),
        )
        self.assertEqual(sum(p.value for p in series[0].points), 10.0)


class TestGroupBy(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = timezone.now().replace(microsecond=0, second=0)
        # `env=dev` needs zero-fill in the shared grid.
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=10), 1.0), (self.anchor - dt.timedelta(minutes=5), 2.0)],
            labels={"env": "prod"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=5), 10.0)],
            labels={"env": "dev"},
        )

    def _run(self, **request_overrides):
        defaults: dict[str, Any] = {
            "clauses": (
                MetricQueryClause(
                    name="a",
                    metric_name="req",
                    aggregation=MetricAggregation.SUM,
                    group_by=(MetricGroupBy(key="env"),),
                ),
            ),
            "date_from": self.anchor - dt.timedelta(hours=1),
            "date_to": self.anchor,
        }
        defaults.update(request_overrides)
        return run_metric_query(team=self.team, request=MetricQueryRequest(**defaults))

    def test_one_series_per_group_with_shared_zero_filled_grid(self):
        series = self._run()

        self.assertEqual(len(series), 2)
        by_env = {s.labels["env"]: s for s in series}
        self.assertEqual(set(by_env), {"prod", "dev"})

        prod_times = [p.time for p in by_env["prod"].points]
        dev_times = [p.time for p in by_env["dev"].points]
        self.assertEqual(prod_times, dev_times)

        self.assertEqual(sum(p.value for p in by_env["prod"].points), 3.0)
        self.assertEqual(sum(p.value for p in by_env["dev"].points), 10.0)
        # Zero-fill `dev` in the first bucket.
        self.assertIn(0.0, [p.value for p in by_env["dev"].points])

    def test_series_ordered_largest_first(self):
        series = self._run()
        self.assertEqual(series[0].labels["env"], "dev")

    def test_explicit_interval_respected(self):
        series = self._run(interval="minute_5")
        # Both points land in different five-minute buckets.
        by_env = {s.labels["env"]: s for s in series}
        self.assertEqual(len(by_env["prod"].points), len(by_env["dev"].points))

    @parameterized.expand([("removed_one_second_step", "second"), ("unknown", "fortnight")])
    def test_unknown_interval_raises(self, _name, interval):
        with self.assertRaises(ValueError):
            self._run(interval=interval)

    def test_group_by_resource_scope(self):
        truncate_metrics_tables()
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=5), 7.0)],
            resource_labels={"k8s.pod.name": "web-1"},
        )
        series = self._run(
            clauses=(
                MetricQueryClause(
                    name="a",
                    metric_name="req",
                    aggregation=MetricAggregation.SUM,
                    group_by=(MetricGroupBy(key="k8s.pod.name", scope=AttributeScope.RESOURCE),),
                ),
            )
        )
        self.assertEqual(series[0].labels, {"k8s.pod.name": "web-1"})

    def test_group_labels_survive_a_series_with_samples_outside_the_range(self):
        # The label join bounds `metric_series` by `last_seen` too. Dropping a
        # series with data in the window would regroup it under an empty label.
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[
                (self.anchor - dt.timedelta(hours=6), 5.0),
                (self.anchor - dt.timedelta(hours=2, minutes=30), 6.0),
                (self.anchor - dt.timedelta(minutes=5), 7.0),
            ],
            labels={"env": "staging"},
        )
        series = self._run(date_from=self.anchor - dt.timedelta(hours=3), date_to=self.anchor - dt.timedelta(hours=2))
        self.assertEqual([s.labels["env"] for s in series], ["staging"])
        self.assertEqual(sum(p.value for p in series[0].points), 6.0)

    def test_group_by_via_api(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "req",
                    "aggregation": "sum",
                    "groupBy": [{"key": "env"}],
                    "interval": "minute",
                    "dateFrom": (self.anchor - dt.timedelta(hours=1)).isoformat(),
                    "dateTo": self.anchor.isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertEqual({s["labels"]["env"] for s in results}, {"prod", "dev"})

    @parameterized.expand(
        [
            # The app reads every series, so a browser session keeps the all-zero one.
            ("app_keeps_every_series", False, {}, {"dev", "prod", "idle"}, None, None),
            ("mcp_drops_all_zero_series", True, {}, {"dev", "prod"}, 1, None),
            ("mcp_can_keep_all_zero_series", True, {"dropEmptySeries": False}, {"dev", "prod", "idle"}, None, None),
            ("limit_keeps_the_largest", False, {"limit": 1}, {"dev"}, None, 2),
            ("mcp_limit_counts_after_dropping", True, {"limit": 1}, {"dev"}, 1, 1),
        ]
    )
    def test_group_by_via_api_trims_series(
        self,
        _name: str,
        via_mcp: bool,
        options: dict[str, Any],
        expected_envs: set[str],
        omitted_empty: int | None,
        omitted_by_limit: int | None,
    ) -> None:
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=5), 0.0)],
            labels={"env": "idle"},
        )
        headers: dict[str, str] = {}
        if via_mcp:
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="mcp", user=self.user, secure_value=hash_key_value(token), scopes=["metrics:read"]
            )
            self.client.logout()
            headers = {"authorization": f"Bearer {token}", "user-agent": "posthog/mcp-server"}
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "req",
                    "aggregation": "sum",
                    "groupBy": [{"key": "env"}],
                    "interval": "minute",
                    "dateFrom": (self.anchor - dt.timedelta(hours=1)).isoformat(),
                    "dateTo": self.anchor.isoformat(),
                    **options,
                }
            },
            content_type="application/json",
            headers=headers,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        body = response.json()
        self.assertEqual({s["labels"]["env"] for s in body["results"]}, expected_envs)
        self.assertEqual(body.get("omitted_empty_series"), omitted_empty)
        self.assertEqual(body.get("omitted_by_limit"), omitted_by_limit)

    def _query_via_api(self, **options: Any) -> dict[str, Any]:
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={"query": {"metricName": "req", "aggregation": "sum", "groupBy": [{"key": "env"}], **options}},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        return response.json()

    @parameterized.expand(
        [
            # The bucket at anchor-4m is still filling at that time, so the last complete one is anchor-5m.
            ("last_bucket_has_samples", 4, {"prod": 2.0, "dev": 10.0}, 5),
            ("last_bucket_is_empty", 3, {"prod": None, "dev": None}, None),
        ]
    )
    def test_instant_builder_query_returns_the_last_complete_bucket(
        self, _name: str, minutes_before: int, expected: dict[str, float | None], bucket_minutes_before: int | None
    ) -> None:
        body = self._query_via_api(
            instant=True, interval="minute", time=(self.anchor - dt.timedelta(minutes=minutes_before)).isoformat()
        )

        by_env = {s["labels"]["env"]: s for s in body["results"]}
        self.assertEqual({env: s["value"] for env, s in by_env.items()}, expected)
        expected_time = (
            None if bucket_minutes_before is None else self.anchor - dt.timedelta(minutes=bucket_minutes_before)
        )
        time = by_env["prod"]["time"]
        self.assertEqual(time and dt.datetime.fromisoformat(time), expected_time)
        self.assertNotIn("points", by_env["prod"])

    def test_instant_builder_query_caps_series_by_the_evaluated_bucket(self) -> None:
        seed_metric(
            team_id=self.team.id,
            metric_name="req",
            points=[(self.anchor - dt.timedelta(minutes=7), 50.0)],
            labels={"env": "staging"},
        )
        with patch("products.metrics.backend.facade.api.MAX_SERIES_PER_CLAUSE", 1):
            body = self._query_via_api(
                instant=True, interval="minute", time=(self.anchor - dt.timedelta(minutes=4)).isoformat()
            )

        self.assertEqual([(s["labels"]["env"], s["value"]) for s in body["results"]], [("dev", 10.0)])

    def test_summary_builder_query_reduces_each_series(self) -> None:
        body = self._query_via_api(
            interval="minute",
            dateFrom=(self.anchor - dt.timedelta(hours=1)).isoformat(),
            dateTo=self.anchor.isoformat(),
            output="summary",
        )

        by_env = {s["labels"]["env"]: s for s in body["results"]}
        self.assertEqual(
            {env: (s["last"], s["min"], s["max"], s["avg"]) for env, s in by_env.items()},
            {"prod": (2.0, 1.0, 2.0, 1.5), "dev": (10.0, 0.0, 10.0, 5.0)},
        )

    def test_builder_query_links_to_the_metrics_viewer(self) -> None:
        body = self._query_via_api(
            filters=[{"key": "env", "op": "neq", "value": "staging"}],
            dateFrom="-1h",
            interval="minute",
        )

        params = parse_qs(body["url_params"])
        self.assertEqual(
            (params["activeTab"], params["dateFrom"], params["interval"]), (["viewer"], ["-1h"], ["minute"])
        )
        self.assertEqual(
            json.loads(params["clauses"][0]),
            [
                {
                    "name": "a",
                    "metricName": "req",
                    "aggregation": "sum",
                    "groupBy": ["env"],
                    "filterGroup": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "type": "metric_attribute",
                                        "key": "env",
                                        "value": ["staging"],
                                        "operator": "is_not",
                                    }
                                ],
                            }
                        ],
                    },
                }
            ],
        )

    @parameterized.expand(
        [
            ("non_auto_scope", {"metricName": "req", "groupBy": [{"key": "env", "scope": "resource"}]}),
            ("empty_filter_value", {"metricName": "req", "filters": [{"key": "env", "op": "neq", "value": ""}]}),
            ("uppercase_clause_name", {"clauses": [{"name": "A", "metricName": "req"}], "formula": "A * 2"}),
        ]
    )
    def test_builder_query_the_viewer_cannot_show_links_to_the_viewer(self, _name: str, query: dict) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query", data={"query": query}, content_type="application/json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["url_params"], "activeTab=viewer")

    def test_series_cap_keeps_largest(self):
        with patch("products.metrics.backend.facade.api.MAX_SERIES_PER_CLAUSE", 1):
            series = self._run()
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0].labels["env"], "dev")


class TestRateIncrease(ClickhouseTestMixin, APIBaseTest):
    runner_class: type[MetricQueryRunner] = MetricQueryRunner

    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        # Use a minute boundary for stable bucket membership.
        self.anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)

    def _run(self, aggregation: str, **runner_overrides):
        defaults: dict[str, Any] = {
            "team": self.team,
            "metric_name": "requests_total",
            "aggregation": aggregation,
            "date_from": self.anchor - dt.timedelta(minutes=1),
            "date_to": self.anchor + dt.timedelta(minutes=2),
            "interval": "minute",
        }
        defaults.update(runner_overrides)
        return self.runner_class(**defaults).run()

    def _seed_counter(self, points, **kwargs):
        seed_metric(
            team_id=self.team.id,
            metric_name="requests_total",
            metric_type="sum",
            is_monotonic=True,
            points=points,
            **kwargs,
        )

    def test_increase_diffs_cumulative_samples_and_ignores_first(self):
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 100.0),
                (self.anchor + dt.timedelta(seconds=15), 105.0),
                (self.anchor + dt.timedelta(seconds=30), 110.0),
                (self.anchor + dt.timedelta(seconds=45), 115.0),
                (self.anchor + dt.timedelta(seconds=60), 120.0),
                (self.anchor + dt.timedelta(seconds=75), 125.0),
            ]
        )
        rows = self._run("increase")
        by_time = {row["time"]: row["value"] for row in rows}
        values = list(by_time.values())
        # The first sample contributes zero.
        self.assertEqual(values, [15.0, 10.0])

    @parameterized.expand(
        [
            ("increase", [10.0, 20.0]),
            ("rate", [10.0 / 60.0, 20.0 / 60.0]),
        ]
    )
    def test_first_bucket_diffs_against_the_sample_before_the_range(self, aggregation: str, expected: list[float]):
        # The first point needs a predecessor before `date_from`.
        self._seed_counter(
            [
                (self.anchor - dt.timedelta(seconds=90), 100.0),
                (self.anchor - dt.timedelta(seconds=30), 110.0),
                (self.anchor + dt.timedelta(seconds=30), 130.0),
            ]
        )
        rows = self._run(aggregation)
        for row, expected_value in zip(rows, expected):
            self.assertAlmostEqual(row["value"], expected_value)
        # The pre-range sample must not add a chart bucket.
        self.assertEqual(len(rows), len(expected))
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, self.anchor - dt.timedelta(minutes=1))

    @parameterized.expand(
        [
            ("increase", [20.0, 20.0, 20.0]),
            ("rate", [20.0 / 60.0, 20.0 / 60.0, 20.0 / 60.0]),
        ]
    )
    def test_unaligned_date_from_still_charts_a_complete_first_bucket(self, aggregation: str, expected: list[float]):
        # The first bucket must cover its full interval.
        self._seed_counter([(self.anchor + dt.timedelta(seconds=s), 100.0 + s / 3.0) for s in range(-60, 181, 15)])
        rows = self._run(
            aggregation,
            date_from=self.anchor + dt.timedelta(seconds=20),
            date_to=self.anchor + dt.timedelta(minutes=3),
        )
        for row, expected_value in zip(rows, expected):
            self.assertAlmostEqual(row["value"], expected_value)
        self.assertEqual(len(rows), len(expected))
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, self.anchor)

    def test_bucket_with_no_computable_increase_is_dropped_not_zero(self):
        # The predecessor is outside the lookback, and the counter is too large to have just started.
        # Return a gap, not zero.
        start = self.anchor - dt.timedelta(minutes=self.anchor.minute % 5)
        self._seed_counter(
            [
                (start - dt.timedelta(minutes=10), 10_000.0),
                (start, 10_100.0),
                (start + dt.timedelta(minutes=10), 10_200.0),
                (start + dt.timedelta(minutes=20), 10_300.0),
            ]
        )
        rows = self._run(
            "increase",
            date_from=start,
            date_to=start + dt.timedelta(minutes=30),
            interval="minute_5",
        )
        self.assertEqual([row["value"] for row in rows], [100.0, 100.0])
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, start + dt.timedelta(minutes=10))

    @parameterized.expand(
        [
            # 30 more observations over the minute; their summed duration grew by 3.0.
            ("count_increase", None, 30.0),
            ("count_rate", None, 0.5),
            ("count_rate", "histogram", 0.5),
            ("rate", "histogram", 0.05),
        ]
    )
    def test_count_functions_read_the_observation_count_of_a_histogram(
        self, aggregation: str, metric_type: str | None, expected: float
    ):
        # The first point is before the range, so the bucket diffs against it.
        for offset, duration_sum, count in [(-90, 1.0, 10), (0, 2.0, 20), (30, 4.0, 40)]:
            seed_metric(
                team_id=self.team.id,
                metric_name="http.server.request.duration",
                metric_type="histogram",
                points=[(self.anchor + dt.timedelta(seconds=offset), duration_sum)],
                histogram_bounds=[0.1, 1.0],
                histogram_counts=[count, 0, 0],
                count=count,
            )
        # A gauge under the same name stores count = 1 per point and must not count as observations.
        seed_metric(
            team_id=self.team.id,
            metric_name="http.server.request.duration",
            metric_type="gauge",
            points=[(self.anchor + dt.timedelta(seconds=s), 1_000.0 + s) for s in (-90, 0, 30)],
        )
        rows = self._run(aggregation, metric_name="http.server.request.duration", metric_type=metric_type)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["value"], expected)

    @parameterized.expand([("any_type", None, 43.0), ("histogram", "histogram", 23.0)])
    def test_count_increase_reads_classic_count_rows_of_a_histogram_capture_could_not_fold(
        self, _name: str, metric_type: str | None, expected: float
    ):
        for offset, count in [(-300, 1000), (20, 1020)]:
            seed_metric(
                team_id=self.team.id,
                metric_name="http_latency_seconds",
                metric_type="summary",
                points=[(self.anchor + dt.timedelta(seconds=offset), 1.0)],
                labels={"pod": "web-1"},
                count=count,
            )
        for offset, count in [(-420, 10), (30, 40)]:
            seed_metric(
                team_id=self.team.id,
                metric_name="http_latency_seconds",
                metric_type="histogram",
                points=[(self.anchor + dt.timedelta(seconds=offset), 1.0)],
                labels={"pod": "web-1"},
                histogram_bounds=[0.1, 1.0],
                histogram_counts=[count, 0, 0],
                count=count,
            )
        seed_metric(
            team_id=self.team.id,
            metric_name="http_latency_seconds_count",
            metric_type="sum",
            is_monotonic=True,
            points=[(self.anchor - dt.timedelta(seconds=120), 20.0)],
            labels={"pod": "web-1"},
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="http_latency_seconds_count",
            metric_type="sum",
            is_monotonic=True,
            points=[(self.anchor - dt.timedelta(seconds=120), 5.0), (self.anchor + dt.timedelta(seconds=30), 8.0)],
            labels={"pod": "web-2"},
        )
        rows = self._run("count_increase", metric_name="http_latency_seconds", metric_type=metric_type)
        self.assertEqual([row["value"] for row in rows], [expected])

    @parameterized.expand(
        [
            ("with_range_function", {"metric_type": "histogram", "range_function": "rate"}),
            ("on_a_gauge", {"metric_type": "gauge"}),
        ]
    )
    def test_count_rate_rejects(self, _name: str, overrides: dict[str, Any]):
        with self.assertRaises(ValueError):
            self._run("count_rate", **overrides)

    def test_rate_divides_by_bucket_seconds(self):
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 0.0),
                (self.anchor + dt.timedelta(seconds=30), 30.0),
            ]
        )
        rows = self._run("rate")
        self.assertEqual([row["value"] for row in rows], [0.5])

    def test_counter_reset_counts_post_reset_value(self):
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 1_000.0),
                (self.anchor + dt.timedelta(seconds=15), 1_010.0),
                (self.anchor + dt.timedelta(seconds=30), 5.0),
                (self.anchor + dt.timedelta(seconds=45), 15.0),
            ]
        )
        rows = self._run("increase")
        # The reset contributes its post-reset value.
        self.assertEqual([row["value"] for row in rows], [25.0])

    @parameterized.expand(
        [
            # A pod that served one request and was scraped until it went away: the counter starts at 1.
            ("one_request_then_flat", [1.0, 1.0, 1.0], 1.0),
            ("new_series_keeps_counting", [2.0, 5.0, 9.0], 9.0),
            # A lone sample has no next delta, so it counts only when it is small.
            ("lone_small_sample", [3.0], 3.0),
        ]
    )
    def test_new_series_counts_its_first_value_from_zero(self, _name: str, values: list[float], expected: float):
        # A counter that appears inside the range started there, as on a new pod. PromQL counts it from zero.
        self._seed_counter(
            [(self.anchor + dt.timedelta(seconds=15 * index), value) for index, value in enumerate(values)]
        )
        rows = self._run("increase")
        self.assertEqual(sum(row["value"] for row in rows), expected)

    def test_short_lived_series_add_up_like_promql(self):
        # Each pod's counter appears with the requests it served before its first scrape.
        for pod, values in {"a": [1.0, 1.0], "b": [2.0, 3.0], "c": [1.0, 4.0]}.items():
            self._seed_counter(
                [(self.anchor + dt.timedelta(seconds=15 * index), value) for index, value in enumerate(values)],
                labels={"pod": pod},
            )
        rows = self._run("increase")
        self.assertEqual(sum(row["value"] for row in rows), 1.0 + 3.0 + 4.0)

    @parameterized.expand(
        [
            ("keeps_counting", [1_000_000.0, 1_000_010.0, 1_000_020.0], 20.0),
            # The reset after the first sample must not read as a delta of a million.
            ("resets_next", [1_000_000.0, 5.0, 15.0], 15.0),
        ]
    )
    def test_large_first_value_is_a_counter_seen_late_not_a_new_series(
        self, _name: str, values: list[float], expected: float
    ):
        # A process that counted long before ingestion started must not add its whole history.
        self._seed_counter(
            [(self.anchor + dt.timedelta(seconds=15 * index), value) for index, value in enumerate(values)]
        )
        rows = self._run("increase")
        self.assertEqual(sum(row["value"] for row in rows), expected)

    @parameterized.expand(
        [
            ("delivered_once", [[(0, 3.0), (15, 4.0), (30, 5.0)]], False, 12.0),
            ("delivered_once_with_dedupe", [[(0, 3.0), (15, 4.0), (30, 5.0)]], True, 12.0),
            # An at-least-once replay sends the first points again in a new block, so
            # ClickHouse insert deduplication does not drop them.
            ("replayed_with_dedupe", [[(0, 3.0), (15, 4.0)], [(0, 3.0), (15, 4.0), (30, 5.0)]], True, 12.0),
            # Dedupe drops only exact copies, not a different point at the same time.
            ("same_time_different_value_with_dedupe", [[(0, 3.0)], [(0, 4.0)]], True, 7.0),
        ]
    )
    def test_delta_temporality_sums_samples_directly(
        self, _name: str, batches: list[list[tuple[int, float]]], dedupe: bool, expected: float
    ):
        for batch in batches:
            self._seed_counter(
                [(self.anchor + dt.timedelta(seconds=offset), value) for offset, value in batch],
                aggregation_temporality="delta",
            )
        with patch(
            "products.metrics.backend.metric_query_runner.posthog_feature_flag_enabled", return_value=dedupe
        ) as flag:
            rows = self._run("increase")
        self.assertEqual([row["value"] for row in rows], [expected])
        self.assertEqual(flag.call_args.args[0], "metrics-query-dedupe-points")

    @parameterized.expand(
        [
            # A copy cannot change argMax, so a last-value query skips the dedupe cost.
            ("last_value", "sum", {}, False),
            ("increase", "sum", {"range_function": "increase"}, True),
        ]
    )
    def test_dedupe_flag_applies_only_where_copies_change_the_result(
        self, _name: str, aggregation: str, overrides: dict[str, Any], expect_dedupe: bool
    ):
        with (
            patch("products.metrics.backend.metric_query_runner.posthog_feature_flag_enabled", return_value=True),
            patch(
                "products.metrics.backend.metric_query_runner.execute_hogql_query", wraps=execute_hogql_query
            ) as execute,
        ):
            self._run(aggregation, **overrides)
        self.assertEqual(bool(re.search(r"LIMIT 1\s+BY", execute.call_args.kwargs["query"].to_hogql())), expect_dedupe)

    def test_deltas_are_computed_per_underlying_series(self):
        # Diff each pod separately.
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 1000.0),
                (self.anchor + dt.timedelta(seconds=30), 1010.0),
            ],
            resource_labels={"k8s.pod.name": "web-1"},
        )
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=15), 5.0),
                (self.anchor + dt.timedelta(seconds=45), 10.0),
            ],
            resource_labels={"k8s.pod.name": "web-2"},
        )
        rows = self._run("increase")
        # web-1 adds 10. web-2 is a new counter, so its first 5 counts from zero, and then it adds 5.
        self.assertEqual([row["value"] for row in rows], [20.0])

    def test_rate_composes_with_group_by(self):
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 0.0),
                (self.anchor + dt.timedelta(seconds=30), 60.0),
            ],
            resource_labels={"k8s.pod.name": "web-1"},
        )
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 0.0),
                (self.anchor + dt.timedelta(seconds=30), 6.0),
            ],
            resource_labels={"k8s.pod.name": "web-2"},
        )
        rows = self._run(
            "increase",
            group_by=(MetricGroupBy(key="k8s.pod.name", scope=AttributeScope.RESOURCE),),
        )
        by_pod = {row["labels"]["k8s.pod.name"]: row["value"] for row in rows}
        self.assertEqual(by_pod, {"web-1": 60.0, "web-2": 6.0})

    def test_rate_via_facade_and_api(self):
        self._seed_counter(
            [
                (self.anchor + dt.timedelta(seconds=0), 0.0),
                (self.anchor + dt.timedelta(seconds=30), 30.0),
            ]
        )
        series = run_metric_query(
            team=self.team,
            request=MetricQueryRequest(
                clauses=(
                    MetricQueryClause(name="a", metric_name="requests_total", aggregation=MetricAggregation.RATE),
                ),
                date_from=self.anchor - dt.timedelta(minutes=1),
                date_to=self.anchor + dt.timedelta(minutes=2),
                interval="minute",
            ),
        )
        self.assertEqual([p.value for p in series[0].points], [0.5])

        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "requests_total",
                    "aggregation": "increase",
                    "interval": "minute",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=1)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=2)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [p["value"] for p in response.json()["results"][0]["points"]],
            [30.0],
        )


class TestHistogramQuantileRunner(ClickhouseTestMixin, APIBaseTest):
    runner_class: type[MetricQueryRunner] = MetricQueryRunner

    CLASS_DATA_LEVEL_SETUP = True

    BOUNDS = [0.1, 0.5, 1.0]

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)

    def _seed_histogram(self, points_with_counts, temporality="cumulative", bounds=None, **kwargs):
        for timestamp, counts in points_with_counts:
            seed_metric(
                team_id=self.team.id,
                metric_name="latency",
                metric_type="histogram",
                aggregation_temporality=temporality,
                histogram_bounds=bounds or self.BOUNDS,
                histogram_counts=counts,
                count=sum(counts),
                points=[(timestamp, 0.0)],
                **kwargs,
            )

    def _run(self, quantile=0.5, **overrides):
        defaults: dict[str, Any] = {
            "team": self.team,
            "metric_name": "latency",
            "aggregation": "histogram_quantile",
            "quantile": quantile,
            "date_from": self.anchor - dt.timedelta(minutes=1),
            "date_to": self.anchor + dt.timedelta(minutes=2),
            "interval": "minute",
        }
        defaults.update(overrides)
        return self.runner_class(**defaults).run()

    def test_requires_quantile(self):
        with self.assertRaises(ValueError):
            self._run(quantile=None)
        with self.assertRaises(ValueError):
            self._run(quantile=1.5)

    def test_group_by_service_name_column(self):
        # Pass `service_name` to the outer group-by.
        self._seed_histogram([(self.anchor, [10, 0, 0, 0])], temporality="delta", service_name="svc-a")
        self._seed_histogram([(self.anchor, [0, 0, 10, 0])], temporality="delta", service_name="svc-b")
        rows = self._run(group_by=(MetricGroupBy(key="service_name"),))
        self.assertEqual(sorted(row["labels"]["service_name"] for row in rows), ["svc-a", "svc-b"])

    @parameterized.expand([("apart", 30), ("same_timestamp", 0)])
    def test_delta_histogram_combines_every_distribution(self, _name: str, second_offset_seconds: int) -> None:
        self._seed_histogram(
            [
                (self.anchor, [10, 0, 0, 0]),
                (self.anchor + dt.timedelta(seconds=second_offset_seconds), [0, 0, 10, 0]),
            ],
            temporality="delta",
        )
        rows = self._run(0.25)
        # Either distribution alone puts p25 at 0.025 or 0.625.
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["value"], 0.05)

    def test_cumulative_histogram_diffs_per_series(self):
        # The first cumulative sample contributes nothing.
        self._seed_histogram(
            [
                (self.anchor + dt.timedelta(seconds=0), [1000, 1000, 1000, 0]),
                (self.anchor + dt.timedelta(seconds=30), [1010, 1010, 1010, 0]),
            ],
            temporality="cumulative",
        )
        rows = self._run(0.5)
        # The window p50 is 0.3.
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["value"], 0.3)

    @parameterized.expand(
        [
            ("bucket_rows", {"0.1": 110, "0.5": 210, "1": 310, "+Inf": 310}, None, None),
            ("partial_fold", {"0.1": 110, "0.5": 210}, [1.0], None),
            ("partial_fold_histogram_type", {"0.1": 110, "0.5": 210}, [1.0], "histogram"),
        ]
    )
    def test_reads_classic_bucket_rows_of_a_histogram_capture_could_not_fold(
        self, _name: str, bucket_rows: dict[str, int], folded_bounds: list[float] | None, metric_type: str | None
    ):
        later = self.anchor + dt.timedelta(seconds=30)
        self._seed_histogram([(self.anchor, [100, 100, 100, 0])], labels={"pod": "web-1"})
        if folded_bounds is not None:
            self._seed_histogram([(later, [310, 0])], bounds=folded_bounds, labels={"pod": "web-1"})
        for le, cumulative in bucket_rows.items():
            seed_metric(
                team_id=self.team.id,
                metric_name="latency_bucket",
                metric_type="sum",
                is_monotonic=True,
                points=[(later, float(cumulative))],
                labels={"pod": "web-1", "le": le},
            )
        self._seed_histogram([(self.anchor, [0, 0, 1000, 0]), (later, [0, 0, 1010, 0])], labels={"pod": "web-2"})

        rows = self._run(0.25, metric_type=metric_type)

        # web-1 adds [10, 0, 0, 0] and web-2 adds [0, 0, 10, 0], so p25 is halfway into the first bucket.
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["value"], 0.05)

    @parameterized.expand(
        [
            ("skewed", [[0, 0, 1, 0], [10, 0, 1, 0]], 11, 0.725),
            ("lone", [[0, 0, 1, 0]], 1, 0.975),
            ("flat", [[0, 0, 1, 0], [0, 0, 1, 0]], 1, 0.975),
            ("lone_below_threshold", [[0, 0, 9, 0]], 9, 0.975),
            ("lone_at_threshold", [[0, 0, 10, 0]], 0, None),
            ("threshold_uses_total", [[9, 9, 9, 0]], 0, None),
            ("historical", [[0, 0, 1000, 0], [10, 0, 1000, 0]], 10, 0.095),
            ("below_threshold", [[0, 0, 19, 0], [1, 0, 19, 0]], 20, 0.5 + 0.5 * 18 / 19),
            ("at_threshold", [[0, 0, 20, 0], [1, 0, 20, 0]], 1, 0.095),
            ("reset_below_threshold", [[0, 0, 19, 0], [1, 0, 0, 0]], 20, 0.5 + 0.5 * 18 / 19),
            ("reset_at_threshold", [[0, 0, 20, 0], [1, 0, 0, 0]], 1, 0.095),
            ("historical_then_reset", [[0, 0, 1000, 0], [1, 0, 0, 0]], 1, 0.095),
        ]
    )
    def test_cumulative_first_distribution_matches_count_increase(
        self, _name: str, samples: list[list[int]], expected_count: int, expected_p95: float | None
    ) -> None:
        self._seed_histogram([(self.anchor + dt.timedelta(seconds=15 * i), counts) for i, counts in enumerate(samples)])

        count_rows = self._run(quantile=None, aggregation="count_increase")
        self.assertEqual(sum(row["value"] for row in count_rows), expected_count)
        runner = self.runner_class(
            team=self.team,
            metric_name="latency",
            aggregation="histogram_quantile",
            quantile=0.95,
            date_from=self.anchor - dt.timedelta(minutes=1),
            date_to=self.anchor + dt.timedelta(minutes=2),
            interval="minute",
        )
        distributions = runner.histogram_rows()
        self.assertEqual(sum(sum(row[2]) for row in distributions), expected_count)
        rows = runner.quantile_rows(distributions)
        if expected_p95 is None:
            self.assertEqual(rows, [])
        else:
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(rows[0]["value"], expected_p95)

    def test_first_bucket_diffs_against_the_histogram_before_the_range(self):
        self._seed_histogram(
            [
                (self.anchor - dt.timedelta(seconds=90), [0, 0, 1, 0]),
                (self.anchor - dt.timedelta(seconds=30), [10, 0, 1, 0]),
            ],
            temporality="cumulative",
        )
        rows = self._run(0.95)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["value"], 0.095)
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, self.anchor - dt.timedelta(minutes=1))

    def test_unaligned_date_from_keeps_the_first_buckets_full_distribution(self):
        # Include growth from the first partial bucket.
        self._seed_histogram(
            [
                (self.anchor, [100, 100, 100, 0]),
                (self.anchor + dt.timedelta(seconds=20), [110, 100, 100, 0]),
                (self.anchor + dt.timedelta(seconds=40), [110, 110, 100, 0]),
            ],
            temporality="cumulative",
        )
        rows = self._run(
            0.5,
            date_from=self.anchor + dt.timedelta(seconds=30),
            date_to=self.anchor + dt.timedelta(minutes=1),
        )
        self.assertEqual(len(rows), 1)
        # The window p50 is in the first bucket.
        self.assertAlmostEqual(rows[0]["value"], 0.1)
        earliest = dt.datetime.fromisoformat(rows[0]["time"]).astimezone(dt.UTC)
        self.assertEqual(earliest, self.anchor)

    @parameterized.expand(
        [
            ("two_series", {"resource_labels": {"k8s.pod.name": "other"}}),
            # One series changes its buckets inside one hour. The merge must keep each point on its own layout.
            ("one_series_after_merge", {}),
        ]
    )
    def test_mismatched_bounds_merge_onto_one_layout(self, _name, second_series_labels):
        # Two endpoints with their own buckets chart together instead of failing.
        self._seed_histogram([(self.anchor + dt.timedelta(seconds=0), [10, 0, 0, 0])], temporality="delta")
        self._seed_histogram(
            [(self.anchor + dt.timedelta(seconds=10), [0, 10, 0, 0])],
            temporality="delta",
            bounds=[0.2, 0.6, 2.0],
            **second_series_labels,
        )
        sync_execute("OPTIMIZE TABLE metrics4_samples FINAL")
        rows = self._run(0.75)
        self.assertEqual(len(rows), 1)
        # Union edges [0.1, 0.2, 0.5, 0.6, 1.0, 2.0] get counts [10, 0, 7.5, 2.5, 0, 0, 0], so p75 is 2/3 into (0.2, 0.5].
        self.assertAlmostEqual(rows[0]["value"], 0.4)
        # The (0.2, 0.6] bucket holds observations, so the 0.5 edge adds no precision.
        self.assertEqual(rows[0]["histogram_bounds"], [0.1, 0.2, 0.6, 1.0, 2.0])

    @parameterized.expand(
        [
            ("count_length", [101, 101, 101, 0, 0], [0.1, 0.5, 1.0]),
            ("bounds", [101, 101, 101, 0], [0.2, 0.6, 2.0]),
        ]
    )
    def test_cumulative_layout_change_emits_no_point(
        self, _name: str, next_counts: list[int], next_bounds: list[float]
    ) -> None:
        self._seed_histogram([(self.anchor, [100, 100, 100, 0])])
        self._seed_histogram([(self.anchor + dt.timedelta(seconds=30), next_counts)], bounds=next_bounds)
        self.assertEqual(self._run(0.5), [])

    def test_exponential_histogram_reads_upper_edges(self):
        # Ingest stores lower edges [0.1, 0.2, 0.4]: every value is in (0.2, 0.4].
        seed_metric(
            team_id=self.team.id,
            metric_name="latency",
            metric_type="exponential_histogram",
            aggregation_temporality="delta",
            histogram_bounds=[0.1, 0.2, 0.4],
            histogram_counts=[0, 10, 0],
            points=[(self.anchor, 0.0)],
        )
        rows = self._run(0.5)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["value"], 0.3)
        self.assertEqual(rows[0]["histogram_bounds"], [0.1, 0.2, 0.4, 0.8])

    def test_rows_carry_the_bucket_edges(self):
        self._seed_histogram([(self.anchor, [10, 10, 10, 0])], temporality="delta")
        rows = self._run(0.5)
        self.assertEqual(rows[0]["histogram_bounds"], self.BOUNDS)

    def test_histogram_quantile_via_api(self):
        self._seed_histogram(
            [(self.anchor + dt.timedelta(seconds=0), [10, 10, 10, 0])],
            temporality="delta",
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "latency",
                    "aggregation": "histogram_quantile",
                    "quantile": 0.5,
                    "interval": "minute",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=1)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=2)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        points = response.json()["results"][0]["points"]
        self.assertEqual(len(points), 1)
        self.assertAlmostEqual(points[0]["value"], 0.3)
        # The chart reads the edges to tell how coarse the estimate is.
        self.assertEqual(response.json()["results"][0]["histogram_bounds"], self.BOUNDS)

    @parameterized.expand(
        [
            ("single_query", {"metricName": "latency", "aggregation": "histogram_quantile", "quantile": 0.99}, 1),
            (
                "formula",
                {
                    "clauses": [
                        {"name": "a", "metricName": "latency", "aggregation": "histogram_quantile", "quantile": 0.99}
                    ],
                    "formula": "a * 1000",
                },
                1000,
            ),
        ]
    )
    def test_histogram_quantile_via_api_merges_layouts_and_says_so(self, _name, query, scale):
        # Two workloads export one histogram name with different buckets. The coarse layout
        # holds 0.7% of observations above 8.1, and the fine one holds 1% of them, all below 0.5.
        self._seed_histogram(
            [(self.anchor, [900, 50, 30, 7, 6, 7])], temporality="delta", bounds=[0.1, 0.3, 0.9, 2.7, 8.1]
        )
        self._seed_histogram(
            [(self.anchor, [10, 0, 0])],
            temporality="delta",
            bounds=[0.5, 75.0],
            resource_labels={"k8s.namespace.name": "billing"},
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    **query,
                    "interval": "minute",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=1)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=2)).isoformat(),
                }
            },
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [series] = response.json()["results"]
        [point] = series["points"]
        # Summing the two layouts by le, as PromQL does, leaves the fine layout out of every bucket from
        # 0.9 up and puts p99 in +Inf, read as 75. Merged by width, 1003 of 1010 are at or below 8.1.
        self.assertAlmostEqual(point["value"], (2.7 + 5.4 * 2.9 / 6) * scale)
        self.assertEqual(series["histogram_layout_count"], 2)
        self.assertIn("2 bucket layouts", response.json()["hint"])

    def test_histogram_quantile_via_api_requires_quantile(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "latency",
                    "aggregation": "histogram_quantile",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=1)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestMultiClauseAndFormulas(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)
        # Use per-minute error and request buckets.
        seed_metric(
            team_id=self.team.id,
            metric_name="errors",
            points=[(self.anchor + dt.timedelta(seconds=10), 2.0), (self.anchor + dt.timedelta(seconds=70), 4.0)],
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="requests",
            points=[(self.anchor + dt.timedelta(seconds=10), 10.0), (self.anchor + dt.timedelta(seconds=70), 20.0)],
        )

    def _request(self, formula=None, clauses=None):
        return MetricQueryRequest(
            clauses=clauses
            or (
                MetricQueryClause(name="a", metric_name="errors", aggregation=MetricAggregation.SUM),
                MetricQueryClause(name="b", metric_name="requests", aggregation=MetricAggregation.SUM),
            ),
            date_from=self.anchor - dt.timedelta(minutes=1),
            date_to=self.anchor + dt.timedelta(minutes=2),
            interval="minute",
            formula=formula,
        )

    def test_multi_clause_returns_all_series_on_shared_grid(self):
        series = run_metric_query(team=self.team, request=self._request())
        self.assertEqual(len(series), 2)
        by_clause = {s.clause: s for s in series}
        self.assertEqual([p.value for p in by_clause["a"].points], [2.0, 4.0])
        self.assertEqual([p.value for p in by_clause["b"].points], [10.0, 20.0])
        self.assertEqual(
            [p.time for p in by_clause["a"].points],
            [p.time for p in by_clause["b"].points],
        )

    def test_formula_error_rate(self):
        series = run_metric_query(team=self.team, request=self._request(formula="a / b"))
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0].clause, "formula")
        self.assertIsNone(series[0].metric_name)
        self.assertEqual([p.value for p in series[0].points], [0.2, 0.2])

    def test_formula_matches_grouped_series_by_label_set(self):
        truncate_metrics_tables()
        for env, errors, requests in [("prod", 1.0, 10.0), ("dev", 3.0, 6.0)]:
            seed_metric(
                team_id=self.team.id,
                metric_name="errors",
                points=[(self.anchor + dt.timedelta(seconds=10), errors)],
                labels={"env": env},
            )
            seed_metric(
                team_id=self.team.id,
                metric_name="requests",
                points=[(self.anchor + dt.timedelta(seconds=10), requests)],
                labels={"env": env},
            )
        group = (MetricGroupBy(key="env"),)
        series = run_metric_query(
            team=self.team,
            request=self._request(
                formula="a / b",
                clauses=(
                    MetricQueryClause(
                        name="a", metric_name="errors", aggregation=MetricAggregation.SUM, group_by=group
                    ),
                    MetricQueryClause(
                        name="b", metric_name="requests", aggregation=MetricAggregation.SUM, group_by=group
                    ),
                ),
            ),
        )
        by_env = {s.labels["env"]: [p.value for p in s.points] for s in series}
        self.assertEqual(by_env, {"prod": [0.1], "dev": [0.5]})

    def test_formula_broadcasts_ungrouped_clause(self):
        truncate_metrics_tables()
        for env, errors in [("prod", 2.0), ("dev", 6.0)]:
            seed_metric(
                team_id=self.team.id,
                metric_name="errors",
                points=[(self.anchor + dt.timedelta(seconds=10), errors)],
                labels={"env": env},
            )
        seed_metric(
            team_id=self.team.id,
            metric_name="requests",
            points=[(self.anchor + dt.timedelta(seconds=10), 20.0)],
        )
        series = run_metric_query(
            team=self.team,
            request=self._request(
                formula="a / b",
                clauses=(
                    MetricQueryClause(
                        name="a",
                        metric_name="errors",
                        aggregation=MetricAggregation.SUM,
                        group_by=(MetricGroupBy(key="env"),),
                    ),
                    MetricQueryClause(name="b", metric_name="requests", aggregation=MetricAggregation.SUM),
                ),
            ),
        )
        by_env = {s.labels["env"]: [p.value for p in s.points] for s in series}
        self.assertEqual(by_env, {"prod": [0.1], "dev": [0.3]})

    def test_unknown_clause_in_formula_raises(self):
        with self.assertRaises(ValueError):
            run_metric_query(team=self.team, request=self._request(formula="a / zz"))

    def test_clauses_and_formula_via_api(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "clauses": [
                        {"name": "a", "metricName": "errors", "aggregation": "sum"},
                        {"name": "b", "metricName": "requests", "aggregation": "sum"},
                    ],
                    "formula": "(b - a) / b",
                    "interval": "minute",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=1)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=2)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        series = response.json()["results"][0]
        self.assertEqual(series["clause"], "formula")
        self.assertEqual([p["value"] for p in series["points"]], [0.8, 0.8])

    def test_api_rejects_both_shorthand_and_clauses(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "errors",
                    "clauses": [{"name": "a", "metricName": "errors"}],
                    "dateFrom": (self.anchor - dt.timedelta(minutes=1)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestMetricTypeIsolation(ClickhouseTestMixin, APIBaseTest):
    runner_class: type[MetricQueryRunner] = MetricQueryRunner

    """Test type isolation for metrics with the same name."""

    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)
        # Use one counter and one gauge with the same name.
        seed_metric(
            team_id=self.team.id,
            metric_name="m_collide",
            points=[(self.anchor, 5.0)],
            metric_type="sum",
            aggregation_temporality="delta",
            is_monotonic=True,
        )
        seed_metric(
            team_id=self.team.id,
            metric_name="m_collide",
            points=[(self.anchor, 42.0)],
            metric_type="gauge",
        )

    def _run(self, aggregation: str, metric_type: str | None, **kwargs: Any) -> list[dict[str, Any]]:
        return self.runner_class(
            team=self.team,
            metric_name="m_collide",
            aggregation=aggregation,
            date_from=self.anchor - dt.timedelta(minutes=5),
            date_to=self.anchor + dt.timedelta(minutes=5),
            metric_type=metric_type,
            **kwargs,
        ).run()

    @parameterized.expand(
        [
            # Metric types must not blend.
            ("gauge_avg", "avg", "gauge", 42.0),
            ("counter_sum", "sum", "sum", 5.0),
            ("counter_increase", "increase", "sum", 5.0),
        ]
    )
    def test_type_filter_isolates_series(self, _name: str, aggregation: str, metric_type: str, expected: float):
        rows = self._run(aggregation, metric_type)
        assert [row["value"] for row in rows] == [expected]

    def test_without_type_filter_all_rows_still_match(self):
        # No metric type keeps the previous behavior.
        rows = self._run("count", None)
        assert [row["value"] for row in rows] == [2]

    def test_rejects_unknown_metric_type(self):
        with self.assertRaises(ValueError):
            self._run("avg", "flurble")

    def test_histogram_quantile_ignores_same_named_non_histogram_rows(self):
        seed_metric(
            team_id=self.team.id,
            metric_name="m_collide",
            points=[(self.anchor, 30.0)],
            metric_type="histogram",
            aggregation_temporality="delta",
            histogram_bounds=[10.0, 50.0, 100.0],
            histogram_counts=[0, 10, 0, 0],
        )
        # Histogram queries constrain their metric type.
        rows = self._run("histogram_quantile", None, quantile=0.5)
        assert len(rows) == 1
        # p50 interpolates to 30 in the `(10, 50]` bucket.
        assert abs(rows[0]["value"] - 30.0) < 1e-9

    def test_api_accepts_metric_type(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "m_collide",
                    "aggregation": "avg",
                    "metricType": "gauge",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=5)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=5)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        series = response.json()["results"][0]
        self.assertEqual([p["value"] for p in series["points"]], [42.0])


class TestNonFiniteAggregates(ClickhouseTestMixin, APIBaseTest):
    runner_class: type[MetricQueryRunner] = MetricQueryRunner

    """Test null gaps for non-finite aggregates."""

    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)

    def _seed_huge(self, count: int) -> None:
        # Use two series. Repeated samples collapse to one value.
        for index in range(count):
            seed_metric(
                team_id=self.team.id,
                metric_name="m_huge",
                points=[(self.anchor, 1e308)],
                labels={"shard": str(index)},
            )

    def _run(self, aggregation: str) -> list[dict[str, Any]]:
        return self.runner_class(
            team=self.team,
            metric_name="m_huge",
            aggregation=aggregation,
            date_from=self.anchor - dt.timedelta(minutes=5),
            date_to=self.anchor + dt.timedelta(minutes=5),
        ).run()

    @parameterized.expand([("sum",), ("avg",)])
    def test_overflowing_bucket_returns_null_gap(self, aggregation: str):
        self._seed_huge(2)
        rows = self._run(aggregation)
        assert [row["value"] for row in rows] == [None]

    def test_large_finite_value_survives(self):
        self._seed_huge(1)
        rows = self._run("avg")
        assert [row["value"] for row in rows] == [1e308]

    def test_overflow_serializes_as_json_null_via_api(self):
        self._seed_huge(2)
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "metricName": "m_huge",
                    "aggregation": "sum",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=5)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=5)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        values = [p["value"] for p in response.json()["results"][0]["points"]]
        assert values == [None]

    def test_formula_overflow_returns_null_gap(self):
        self._seed_huge(1)
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "clauses": [{"name": "a", "metricName": "m_huge", "aggregation": "avg"}],
                    "formula": "a * a",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=5)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=5)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        values = [p["value"] for p in response.json()["results"][0]["points"]]
        assert values == [None]

    def test_formula_propagates_clause_null_gap(self):
        # The clause sum overflows before formula evaluation.
        self._seed_huge(2)
        response = self.client.post(
            f"/api/projects/{self.team.id}/metrics/query",
            data={
                "query": {
                    "clauses": [{"name": "a", "metricName": "m_huge", "aggregation": "sum"}],
                    "formula": "a + 1",
                    "dateFrom": (self.anchor - dt.timedelta(minutes=5)).isoformat(),
                    "dateTo": (self.anchor + dt.timedelta(minutes=5)).isoformat(),
                }
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        values = [p["value"] for p in response.json()["results"][0]["points"]]
        assert values == [None]


class TestHistogramQuantileRunnerOnSamples(TestHistogramQuantileRunner):
    runner_class = MetricSamplesQueryRunner


class TestMetricFiltersOnSamples(TestMetricFilters):
    runner_class = MetricSamplesQueryRunner


class TestMetricQueryRunnerOnSamples(TestMetricQueryRunner):
    runner_class = MetricSamplesQueryRunner


class TestMetricTypeIsolationOnSamples(TestMetricTypeIsolation):
    runner_class = MetricSamplesQueryRunner


class TestNonFiniteAggregatesOnSamples(TestNonFiniteAggregates):
    runner_class = MetricSamplesQueryRunner


class TestRateIncreaseOnSamples(TestRateIncrease):
    runner_class = MetricSamplesQueryRunner


class TestUnaggregatedSeries(ClickhouseTestMixin, APIBaseTest):
    CLASS_DATA_LEVEL_SETUP = True

    def setUp(self):
        super().setUp()
        truncate_metrics_tables()
        self.anchor = (timezone.now() - dt.timedelta(minutes=30)).replace(second=0, microsecond=0)

    def _seed_pod(self, pod: str, points, metric_name: str = "requests_total") -> None:
        seed_metric(
            team_id=self.team.id,
            metric_name=metric_name,
            metric_type="sum",
            is_monotonic=True,
            points=points,
            resource_labels={"k8s.pod.name": pod},
            labels={"env": "prod"},
        )

    def _run(self, **clause_overrides):
        clause: dict[str, Any] = {
            "name": "a",
            "metric_name": "requests_total",
            "aggregation": MetricAggregation.NONE,
        }
        clause.update(clause_overrides)
        return run_metric_query(
            team=self.team,
            request=MetricQueryRequest(
                clauses=(MetricQueryClause(**clause),),
                date_from=self.anchor - dt.timedelta(minutes=1),
                date_to=self.anchor + dt.timedelta(minutes=2),
                interval="minute",
            ),
        )

    def test_one_series_per_physical_series_keeping_only_distinguishing_labels(self):
        self._seed_pod("web-1", [(self.anchor + dt.timedelta(seconds=10), 5.0)])
        self._seed_pod("web-2", [(self.anchor + dt.timedelta(seconds=10), 7.0)])

        series = self._run()

        self.assertEqual({s.labels["k8s.pod.name"] for s in series}, {"web-1", "web-2"})
        self.assertTrue(all("env" not in s.labels for s in series))
        self.assertEqual(
            {s.labels["k8s.pod.name"]: [p.value for p in s.points][-1] for s in series},
            {"web-1": 5.0, "web-2": 7.0},
        )

    def test_keeps_the_most_recently_reporting_series_when_over_the_cap(self):
        for index in range(4):
            self._seed_pod(f"web-{index}", [(self.anchor + dt.timedelta(seconds=index * 10), 1.0)])

        with patch("products.metrics.backend.metric_query_runner.MAX_RAW_SERIES", 2):
            series = self._run()

        self.assertEqual({s.labels["k8s.pod.name"] for s in series}, {"web-2", "web-3"})

    def test_rate_function_runs_per_series_and_sums_like_the_legacy_rate(self):
        for pod, last in (("web-1", 60.0), ("web-2", 6.0)):
            self._seed_pod(
                pod,
                [(self.anchor + dt.timedelta(seconds=0), 0.0), (self.anchor + dt.timedelta(seconds=30), last)],
            )

        per_series = self._run(range_function=MetricRangeFunction.RATE)
        summed = self._run(aggregation=MetricAggregation.SUM, range_function=MetricRangeFunction.RATE)
        legacy = self._run(aggregation=MetricAggregation.RATE)

        self.assertEqual(
            {s.labels["k8s.pod.name"]: [p.value for p in s.points][-1] for s in per_series},
            {"web-1": 1.0, "web-2": 0.1},
        )
        self.assertEqual([p.value for p in summed[0].points], [p.value for p in legacy[0].points])

    def test_rejects_group_by_without_an_aggregation(self):
        with self.assertRaises(ValueError):
            MetricQueryClause(
                name="a",
                metric_name="requests_total",
                aggregation=MetricAggregation.NONE,
                group_by=(MetricGroupBy(key="env"),),
            )


class TestBuildMetricQueryRunner(APIBaseTest):
    @parameterized.expand(
        [
            ("before_cutover", "sum", None, METRICS4_CUTOVER - dt.timedelta(hours=1), MetricQueryRunner),
            ("at_cutover", "sum", None, METRICS4_CUTOVER, MetricSamplesQueryRunner),
            ("lookback_crosses_cutover", "rate", "minute", METRICS4_CUTOVER, MetricQueryRunner),
            (
                "lookback_after_cutover",
                "rate",
                "minute",
                METRICS4_CUTOVER + dt.timedelta(hours=1),
                MetricSamplesQueryRunner,
            ),
        ]
    )
    def test_selects_runner_by_scan_start(
        self,
        _name: str,
        aggregation: str,
        interval: str | None,
        date_from: dt.datetime,
        expected: type[MetricQueryRunner],
    ) -> None:
        runner = build_metric_query_runner(
            team=self.team,
            metric_name="m",
            aggregation=aggregation,
            date_from=date_from,
            date_to=date_from + dt.timedelta(hours=2),
            interval=interval,
        )
        self.assertIs(type(runner), expected)
