from datetime import datetime, timedelta

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin

from parameterized import parameterized

from posthog.hogql.scripts.multi_query_bench import run_batch
from posthog.hogql.scripts.multi_query_corpus import (
    DEFAULT_WINDOW,
    CorpusBatch,
    ExpectedGroup,
    HogQLSource,
    build_corpus,
    synthetic_events,
)

from posthog.models.event.util import bulk_create_events

from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

BATCHES = {batch.name: batch for batch in build_corpus()}
NOW = datetime(DEFAULT_WINDOW.end.year, DEFAULT_WINDOW.end.month, DEFAULT_WINDOW.end.day) + timedelta(days=1)


class TestMultiQueryHarness(ClickhouseTestMixin, BaseTest):
    @parameterized.expand(
        [
            (name,)
            for name in (
                "daily_counts",
                "property_filter",
                "duplicate_tiles",
                "overlapping_windows",
                "mixed_dashboard",
                "table_alias",
                "daily_alias",
                "weekly_and_monthly",
                "mixed_spellings",
                "unsupported_buckets",
                "trends_series",
                "trends_same_event",
                "nested_daily_rows",
                "trends_breakdown",
                "trends_total_value",
                "set_filters",
                "shared_subquery",
                "shared_subquery_different_filters",
            )
        ]
    )
    def test_prepared_batch_shares_as_expected_and_matches_separate_results(self, name: str) -> None:
        batch = BATCHES[name]
        with time_machine.travel(NOW, tick=False):
            bulk_create_events(list(synthetic_events(self.team, DEFAULT_WINDOW, 600)))

            report = run_batch(batch, self.team)

        shared = {(group.rule, group.query_ids) for group in report.plan.groups if len(group.query_ids) > 1}
        self.assertEqual(shared, {(group.rule, group.query_ids) for group in batch.expected_groups})
        rejections = {(r.query_id, r.rule, r.reason, False) for r in report.plan.rejections} | {
            (r.query_id, r.rule, r.reason, True) for r in report.lifted_rejections
        }
        for expected in batch.expected_rejections:
            self.assertIn((expected.query_id, expected.rule, expected.reason, expected.limit_lifted), rejections)
        self.assertEqual(report.mismatches, ())
        self.assertTrue(all(result.rows for result in report.results.values()), report.results)
        self.assertEqual(
            (report.separate.executions, report.combined.executions), (report.query_count, len(report.plan.groups))
        )
        if batch.expected_groups:
            self.assertLess(report.combined.rows_read, report.separate.rows_read)

    def test_fused_scan_leaves_out_groups_that_a_query_filters_away(self) -> None:
        days = (
            "SELECT count() AS days, sum(total) AS events FROM (SELECT count() AS total, toDate(timestamp) AS day "
            f"FROM events WHERE event = '$pageview' AND {DEFAULT_WINDOW.where()}{{}} GROUP BY day)"
        )
        batch = CorpusBatch(
            name="filtered_days",
            description="Days with pageviews, and days with Chrome pageviews",
            sources=(
                HogQLSource(query_id="all", hogql=days.format("")),
                HogQLSource(query_id="chrome", hogql=days.format(" AND properties.$browser = 'Chrome'")),
            ),
            expected_groups=(ExpectedGroup(rule="base_scan_fusion", query_ids=("all", "chrome")),),
        )
        start = datetime(DEFAULT_WINDOW.start.year, DEFAULT_WINDOW.start.month, DEFAULT_WINDOW.start.day, 12)
        with time_machine.travel(NOW, tick=False):
            bulk_create_events(
                [
                    {
                        "event": "$pageview",
                        "distinct_id": "user",
                        "team": self.team,
                        "timestamp": start + timedelta(days=day),
                        "properties": {"$browser": browser},
                    }
                    for day, browser in enumerate(("Chrome", "Safari", "Safari"))
                ]
            )

            report = run_batch(batch, self.team)

        self.assertEqual([group.rule for group in report.plan.groups], ["base_scan_fusion"])
        self.assertEqual(report.mismatches, ())
        self.assertEqual(
            {query_id: result.rows for query_id, result in report.results.items()},
            {"all": ((3, 3),), "chrome": ((1, 1),)},
        )

    def test_tiles_over_one_saved_view_compute_it_once(self) -> None:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="daily_usage",
            query={
                "kind": "HogQLQuery",
                "query": "SELECT toDate(timestamp) AS day, count() AS events, uniq(distinct_id) AS people "
                f"FROM events WHERE {DEFAULT_WINDOW.where()} GROUP BY day",
            },
            columns={"day": "Date", "events": "Int64", "people": "Int64"},
        )
        recent = "WHERE day >= '2026-01-03'"
        batch = CorpusBatch(
            name="saved_view",
            description="Three tiles that read one saved view, written without a LIMIT",
            sources=(
                HogQLSource(query_id="events", hogql=f"SELECT day, events FROM daily_usage {recent} ORDER BY day"),
                HogQLSource(query_id="people", hogql=f"SELECT day, people FROM daily_usage {recent} ORDER BY day"),
                HogQLSource(query_id="total", hogql=f"SELECT sum(events) AS total FROM daily_usage {recent}"),
            ),
            expected_groups=(ExpectedGroup(rule="shared_subquery", query_ids=("events", "people", "total")),),
        )
        with time_machine.travel(NOW, tick=False):
            bulk_create_events(list(synthetic_events(self.team, DEFAULT_WINDOW, 600)))

            report = run_batch(batch, self.team)

        self.assertEqual(
            [(group.rule, group.query_ids) for group in report.plan.groups],
            [("shared_subquery", ("events", "people", "total"))],
        )
        self.assertEqual(report.mismatches, ())
        self.assertEqual(report.results["total"].rows, ((428,),))
        self.assertLess(report.combined.rows_read, report.separate.rows_read)
