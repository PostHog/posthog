import uuid
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import Mock, patch

from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    CompareFilter,
    DateRange,
    MarketingAnalyticsDrillDownLevel,
    MarketingAnalyticsTableQuery,
    MarketingAnalyticsTableQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.parser import parse_select
from posthog.hogql.placeholders import replace_placeholders
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.execute import sync_execute
from posthog.clickhouse.preaggregation.marketing_costs_sql import DISTRIBUTED_MARKETING_COSTS_TABLE
from posthog.clickhouse.query_tagging import Feature, tags_context
from posthog.hogql_queries.utils.query_date_range import QueryDateRange

from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import LazyComputationResult
from products.analytics_platform.backend.models.preaggregation_job import PreaggregationJob
from products.marketing_analytics.backend.hogql_queries.adapters.base import (
    GoogleAdsConfig,
    MarketingSourceAdapter,
    QueryContext,
)
from products.marketing_analytics.backend.hogql_queries.adapters.factory import MarketingSourceFactory
from products.marketing_analytics.backend.hogql_queries.adapters.google_ads import GoogleAdsAdapter
from products.marketing_analytics.backend.hogql_queries.marketing_analytics_table_query_runner import (
    MarketingAnalyticsTableQueryRunner,
)
from products.marketing_analytics.backend.hogql_queries.marketing_lazy_precompute import REVALIDATION_TRIGGER
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.facade.testing import create_data_warehouse_table_from_csv

TEST_BUCKET = "test_marketing_costs"

# Wide range so we capture every CSV row; the direct read uses the same range.
WIDE_FROM = "2000-01-01"
WIDE_TO = "2100-01-01"

GOOGLE_CAMPAIGN_COLUMNS: dict[str, dict[str, str | bool]] = {
    "campaign_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
    "campaign_name": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
    "campaign_status": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
}
GOOGLE_STATS_COLUMNS: dict[str, dict[str, str | bool]] = {
    "campaign_id": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
    "segments_date": {"hogql": "StringDatabaseField", "clickhouse": "String", "schema_valid": True},
    "metrics_clicks": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "schema_valid": True},
    "metrics_cost_micros": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "schema_valid": True},
    "metrics_impressions": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "schema_valid": True},
    "metrics_conversions": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "schema_valid": True},
    "metrics_conversions_value": {"hogql": "FloatDatabaseField", "clickhouse": "Float64", "schema_valid": True},
}


@override_settings(IN_UNIT_TESTING=True)
class TestMarketingCostsPrecompute(ClickhouseTestMixin, BaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        base = Path(__file__).parent
        campaign_table, *_rest, cleanup_c = create_data_warehouse_table_from_csv(
            base / "test/google_ads/campaign.csv",
            "google_ads_campaign_table",
            GOOGLE_CAMPAIGN_COLUMNS,
            f"{TEST_BUCKET}.campaign",
            self.team,
        )
        stats_table, *_rest2, cleanup_s = create_data_warehouse_table_from_csv(
            base / "test/google_ads/campaign_stats.csv",
            "google_ads_stats_table",
            GOOGLE_STATS_COLUMNS,
            f"{TEST_BUCKET}.stats",
            self.team,
        )
        self.addCleanup(cleanup_c)
        self.addCleanup(cleanup_s)
        self._campaign_table = campaign_table
        self._stats_table = stats_table

    def _adapter(self, date_range: QueryDateRange | None = None) -> GoogleAdsAdapter:
        config = GoogleAdsConfig(
            campaign_table=self._campaign_table,
            stats_table=self._stats_table,
            source_type="GoogleAds",
            source_id="google_test",
        )
        context = QueryContext(
            date_range=date_range
            or QueryDateRange(
                date_range=DateRange(date_from=WIDE_FROM, date_to=WIDE_TO),
                team=self.team,
                interval=None,
                now=datetime(2025, 1, 1),
            ),
            team=self.team,
            base_currency=self.team.base_currency or "USD",
            drill_down_level=MarketingAnalyticsDrillDownLevel.CAMPAIGN,
        )
        return GoogleAdsAdapter(config=config, context=context)

    def _execute(self, query: ast.Expr) -> tuple[list, list[str]]:
        result = execute_hogql_query(query.to_hogql(), self.team)
        return (result.results or [], list(result.columns or []))

    def _col(self, columns: list[str], name: str) -> int:
        return columns.index(name)

    @contextmanager
    def _table_runner(
        self, now: datetime, *, warmer: bool, compare: bool = False, execution_mode: str | None = None
    ) -> Iterator[MarketingAnalyticsTableQueryRunner]:
        with time_machine.travel(now, tick=False):
            runner = MarketingAnalyticsTableQueryRunner(
                query=MarketingAnalyticsTableQuery(
                    dateRange=DateRange(date_from="2024-03-01"),
                    compareFilter=CompareFilter(compare=compare),
                    limit=100,
                    offset=0,
                    properties=[],
                ),
                team=self.team,
            )
            runner.config.costs_precomputation_enabled = True
            with (
                patch.object(
                    MarketingSourceFactory,
                    "create_adapters",
                    lambda factory: [self._adapter(factory.context.date_range)],
                ),
                patch.object(MarketingSourceFactory, "get_valid_adapters", lambda _self, adapters: adapters),
                tags_context(feature=Feature.CACHE_WARMUP) if warmer else nullcontext(),
                tags_context(execution_mode=execution_mode) if execution_mode else nullcontext(),
            ):
                yield runner

    def _read_table(
        self, now: datetime, *, warmer: bool, compare: bool = False
    ) -> MarketingAnalyticsTableQueryResponse:
        with self._table_runner(now, warmer=warmer, compare=compare) as runner:
            return runner.calculate()

    def test_materialization_total_matches_direct_read(self):
        adapter = self._adapter()

        direct_query = adapter.build_query()
        assert direct_query is not None
        direct_rows, direct_cols = self._execute(direct_query)

        mat = adapter.build_materialization_query("google_test")
        assert mat is not None
        mat_query = replace_placeholders(
            mat,
            {"time_window_min": ast.Constant(value=WIDE_FROM), "time_window_max": ast.Constant(value=WIDE_TO)},
        )
        mat_rows, mat_cols = self._execute(mat_query)

        assert direct_rows, "direct read returned no rows — seed/CSV problem"
        assert mat_rows, "materialization returned no rows"

        # Per-day materialized cost, summed, must equal the direct (already campaign-summed) cost.
        direct_cost = sum(float(r[self._col(direct_cols, "cost")]) for r in direct_rows)
        mat_cost = sum(float(r[self._col(mat_cols, "cost")]) for r in mat_rows)
        assert abs(direct_cost - mat_cost) < 1e-6, f"cost diverged: direct={direct_cost} mat={mat_cost}"

    def test_materialization_populates_source_id_grain_and_date(self):
        adapter = self._adapter()
        mat = adapter.build_materialization_query("google_test")
        assert mat is not None
        mat_query = replace_placeholders(
            mat,
            {"time_window_min": ast.Constant(value=WIDE_FROM), "time_window_max": ast.Constant(value=WIDE_TO)},
        )
        rows, cols = self._execute(mat_query)
        assert rows

        source_ids = {r[self._col(cols, "source_id")] for r in rows}
        grains = {r[self._col(cols, "grain")] for r in rows}
        sources = {r[self._col(cols, "source_name")] for r in rows}
        assert source_ids == {"google_test"}
        assert grains == {"campaign"}
        assert sources == {"google"}
        # cost_date is a real per-day date (not the sentinel empty), enabling daily-window caching.
        assert all(r[self._col(cols, "cost_date")] is not None for r in rows)

    @parameterized.expand([("ahead_of_utc", "Asia/Tokyo"), ("utc", "UTC"), ("behind_utc", "America/Los_Angeles")])
    def test_daily_job_window_holds_only_its_own_cost_date(self, _name, team_timezone):
        self.team.timezone = team_timezone
        self.team.save()
        mat = self._adapter().build_materialization_query("google_test")
        assert mat is not None
        # Run the AST directly, because a to_hogql round trip drops the window's UTC timezone.
        mat_query = replace_placeholders(
            mat,
            {
                "time_window_min": ast.Constant(value=datetime(2024, 3, 16, tzinfo=UTC)),
                "time_window_max": ast.Constant(value=datetime(2024, 3, 17, tzinfo=UTC)),
            },
        )
        result = execute_hogql_query(mat_query, self.team)
        cols = list(result.columns or [])

        assert {r[self._col(cols, "cost_date")] for r in result.results or []} == {date(2024, 3, 16)}

    @parameterized.expand(
        [
            ("stale_and_matured_job", "c1", "c1"),
            # match_key is re-derived per job from the team's campaign_field_preferences, so a preference
            # flip writes the same real cell under two match_key values; the view must still collapse them.
            ("campaign_field_preference_flip", "Camp 1", "c1"),
        ]
    )
    def test_native_read_takes_latest_job_per_cell_not_sum(self, _name, match_key_old, match_key_new):
        # The same (campaign, day) cell materialized under two job_ids — a stale value and a matured one.
        # job_id is in the raw ReplacingMergeTree sort key, so both rows survive. The read filters by
        # source (not job_id) and goes through the `marketing_costs_precomputed` view, which must collapse the cell to
        # its latest-computed value (argMax), not sum the two rows.
        cell = {
            "source_id": "google_test",
            "source_name": "google",
            "grain": "campaign",
            "campaign_id": "c1",
            "campaign_name": "Camp 1",
            "cost_date": date(2023, 1, 15),
        }
        job_old, job_new = str(uuid.uuid4()), str(uuid.uuid4())
        rows = [
            (
                self.team.pk,
                job,
                cell["source_id"],
                cell["source_name"],
                cell["grain"],
                match_key,
                cell["campaign_id"],
                cell["campaign_name"],
                "",
                "",
                "",
                "",
                cell["cost_date"],
                cost,
                0.0,
                0.0,
                0.0,
                0.0,
                computed_at,
                date(2099, 1, 1),
            )
            for job, match_key, cost, computed_at in (
                (job_old, match_key_old, 100.0, datetime(2023, 1, 15, 10, 0)),
                (job_new, match_key_new, 150.0, datetime(2023, 1, 16, 10, 0)),
            )
        ]
        sync_execute(
            f"INSERT INTO {DISTRIBUTED_MARKETING_COSTS_TABLE()} "
            "(team_id, job_id, source_id, source_name, grain, match_key, campaign_id, campaign_name, "
            "ad_group_id, ad_group_name, ad_id, ad_name, cost_date, cost, clicks, impressions, "
            "reported_conversions, reported_conversion_value, computed_at, expires_at) VALUES",
            rows,
        )

        date_range = DateRange(date_from="2023-01-01", date_to="2023-01-31")
        runner = MarketingAnalyticsTableQueryRunner(
            query=MarketingAnalyticsTableQuery(dateRange=date_range, limit=100, offset=0, properties=[]),
            team=self.team,
        )
        read = runner._costs_native_read_query(
            [cell["source_id"]],
            MarketingAnalyticsDrillDownLevel.CAMPAIGN,
            QueryDateRange(date_range=date_range, team=self.team, interval=None, now=datetime(2025, 1, 1)),
        )
        result_rows, result_cols = self._execute(read)
        total_cost = sum(float(r[self._col(result_cols, MarketingSourceAdapter.cost_field)]) for r in result_rows)
        assert total_cost == 150.0, f"expected latest job cost 150 (argMax), got {total_cost} (sum would be 250)"

    @parameterized.expand(
        [
            ("utc", "UTC", datetime(2024, 3, 16, 14, 30, tzinfo=UTC)),
            # 19:00 on the 16th locally but the 17th in UTC, so flooring in UTC would drop the 16th.
            ("behind_utc", "America/Los_Angeles", datetime(2024, 3, 17, 2, 0, tzinfo=UTC)),
        ]
    )
    def test_all_time_keeps_the_first_day_of_cost_when_the_earliest_event_is_mid_day(
        self, _name, team_timezone, earliest_event_at
    ):
        self.team.timezone = team_timezone
        self.team.save()
        sync_execute(
            f"INSERT INTO {DISTRIBUTED_MARKETING_COSTS_TABLE()} "
            "(team_id, job_id, source_id, source_name, grain, match_key, campaign_id, campaign_name, "
            "ad_group_id, ad_group_name, ad_id, ad_name, cost_date, cost, clicks, impressions, "
            "reported_conversions, reported_conversion_value, computed_at, expires_at) VALUES",
            [
                (
                    self.team.pk,
                    str(uuid.uuid4()),
                    "google_test",
                    "google",
                    "campaign",
                    "c1",
                    "c1",
                    "Camp 1",
                    "",
                    "",
                    "",
                    "",
                    date(2024, 3, 16),
                    150.0,
                    0.0,
                    0.0,
                    0.0,
                    0.0,
                    datetime(2024, 3, 17, 10, 0),
                    date(2099, 1, 1),
                )
            ],
        )
        _create_event(team=self.team, event="$pageview", distinct_id="d1", timestamp=earliest_event_at)
        flush_persons_and_events()
        with time_machine.travel(datetime(2025, 1, 1, tzinfo=UTC), tick=False):
            runner = MarketingAnalyticsTableQueryRunner(
                query=MarketingAnalyticsTableQuery(
                    dateRange=DateRange(date_from="all"), limit=100, offset=0, properties=[]
                ),
                team=self.team,
            )
            all_time = runner.query_date_range
        first_day_onwards = QueryDateRange(
            date_range=DateRange(date_from="2024-03-16"), team=self.team, interval=None, now=datetime(2025, 1, 1)
        )

        def live_cost(date_range: QueryDateRange) -> float:
            query = self._adapter(date_range).build_query()
            assert query is not None
            rows, cols = self._execute(query)
            return sum(float(r[self._col(cols, "cost")]) for r in rows)

        native_rows, native_cols = self._execute(
            runner._costs_native_read_query(["google_test"], MarketingAnalyticsDrillDownLevel.CAMPAIGN, all_time)
        )

        assert sum(float(r[self._col(native_cols, MarketingSourceAdapter.cost_field)]) for r in native_rows) == 150.0
        assert live_cost(first_day_onwards) > 0
        assert live_cost(all_time) == live_cost(first_day_onwards)

    @parameterized.expand(
        [
            ("match_key", "Camp 1", "c1", False, 150.0, 1),
            ("campaign_name", "Old Name", "New Name", False, 300.0, 2),
            ("campaign_name", "Old Name", "New Name", True, 150.0, 1),
        ]
    )
    def test_native_read_dedups_when_label_changes_across_jobs(
        self, label_column, pre_value, post_value, dedup_v2, expected_cost, expected_rows
    ):
        base = {
            "source_id": "google_test",
            "source_name": "google",
            "grain": "campaign",
            "match_key": "c1",
            "campaign_id": "c1",
            "campaign_name": "Camp 1",
            "cost_date": date(2023, 1, 15),
        }

        def row(job_id, computed_at, **overrides):
            cell = {**base, **overrides}
            return (
                self.team.pk,
                job_id,
                cell["source_id"],
                cell["source_name"],
                cell["grain"],
                cell["match_key"],
                cell["campaign_id"],
                cell["campaign_name"],
                "",
                "",
                "",
                "",
                cell["cost_date"],
                150.0,
                0.0,
                0.0,
                0.0,
                0.0,
                computed_at,
                date(2099, 1, 1),
            )

        rows = [
            row(str(uuid.uuid4()), datetime(2023, 1, 16, 10, 0), **{label_column: pre_value}),
            row(str(uuid.uuid4()), datetime(2023, 1, 17, 10, 0), **{label_column: post_value}),
        ]
        sync_execute(
            f"INSERT INTO {DISTRIBUTED_MARKETING_COSTS_TABLE()} "
            "(team_id, job_id, source_id, source_name, grain, match_key, campaign_id, campaign_name, "
            "ad_group_id, ad_group_name, ad_id, ad_name, cost_date, cost, clicks, impressions, "
            "reported_conversions, reported_conversion_value, computed_at, expires_at) VALUES",
            rows,
        )

        date_range = DateRange(date_from="2023-01-01", date_to="2023-01-31")
        runner = MarketingAnalyticsTableQueryRunner(
            query=MarketingAnalyticsTableQuery(dateRange=date_range, limit=100, offset=0, properties=[]),
            team=self.team,
        )
        self.team._ma_costs_dedup_v2 = dedup_v2  # type: ignore[attr-defined]
        read = runner._costs_native_read_query(
            [base["source_id"]],
            MarketingAnalyticsDrillDownLevel.CAMPAIGN,
            QueryDateRange(date_range=date_range, team=self.team, interval=None, now=datetime(2025, 1, 1)),
        )
        result_rows, result_cols = self._execute(read)

        total_cost = sum(float(r[self._col(result_cols, MarketingSourceAdapter.cost_field)]) for r in result_rows)
        assert total_cost == expected_cost, (
            f"{label_column} changing across jobs with dedup_v2={dedup_v2}: expected {expected_cost}, got {total_cost}"
        )
        assert len(result_rows) == expected_rows, f"expected {expected_rows} row(s), got {len(result_rows)}"

        if expected_rows == 1:
            output_alias = {
                "match_key": MarketingSourceAdapter.match_key_field,
                "campaign_name": MarketingSourceAdapter.campaign_name_field,
            }[label_column]
            assert result_rows[0][self._col(result_cols, output_alias)] == post_value, (
                f"deduped row should carry the latest {label_column} '{post_value}', not the stale '{pre_value}'"
            )

    @parameterized.expand([("plain", False, False), ("compare", True, False), ("unstamped_latest_day", False, True)])
    def test_latest_day_stamp_comes_from_the_latest_day_window_not_the_oldest(
        self, _name, compare, unstamped_latest_day
    ):
        warmed_at = datetime(2024, 3, 20, 12, tzinfo=UTC)
        read_at = warmed_at + timedelta(days=3)
        latest_day_window_start = datetime(2024, 3, 23, tzinfo=UTC)

        self._read_table(warmed_at, warmer=True, compare=compare)
        # Three days on, the warmer rebuilds only the windows past their TTL; older days keep their jobs.
        self._read_table(read_at, warmer=True, compare=compare)
        if unstamped_latest_day:
            PreaggregationJob.objects.filter(team=self.team, time_range_start=latest_day_window_start).update(
                computed_at=None
            )
        response = self._read_table(read_at, warmer=False, compare=compare)

        assert response.latestDayComputedAt == (None if unstamped_latest_day else read_at.isoformat())
        if not unstamped_latest_day:
            assert response.dataComputedAt == warmed_at.isoformat()

    @parameterized.expand(
        [
            ("synced_after_the_warm", timedelta(hours=1), True),
            ("synced_before_the_warm", timedelta(hours=-1), False),
            ("never_synced_by_posthog", None, False),
        ]
    )
    def test_warmer_rebuilds_a_young_cost_window_once_its_source_synced(self, _name, synced_after_warm, rebuilt):
        warmed_at = datetime(2024, 3, 20, 12, tzinfo=UTC)
        rewarmed_at = warmed_at + timedelta(hours=2)
        if synced_after_warm is not None:
            source = ExternalDataSource.objects.create(
                team=self.team, source_id="google_test", connection_id="google_test", source_type="GoogleAds"
            )
            ExternalDataSchema.objects.create(
                team=self.team,
                source=source,
                name="campaign_stats",
                table=self._stats_table,
                sync_type_config={"last_full_run_at": (warmed_at + synced_after_warm).isoformat()},
            )

        self._read_table(warmed_at, warmer=True)
        response = self._read_table(rewarmed_at, warmer=True)

        assert response.latestDayComputedAt == (rewarmed_at if rebuilt else warmed_at).isoformat()

    @parameterized.expand(
        [
            ("plain_read", None, False, False, "UTC"),
            ("forced_refresh", "force_blocking", False, True, "UTC"),
            ("forced_refresh_ahead_of_utc", "force_blocking", False, True, "Asia/Tokyo"),
            ("async_forced_refresh", "force_async", False, True, "UTC"),
            ("forced_warmer", "force_blocking", True, False, "UTC"),
        ]
    )
    def test_forced_refresh_reads_only_the_revisable_cost_days_live(
        self, _name, execution_mode, warmer, recent_day_read_live, team_timezone
    ):
        self.team.timezone = team_timezone
        self.team.save()
        # Three days before this, so the recent day is the first one read live: the boundary day.
        warmed_at = datetime(2024, 3, 26, 12, tzinfo=UTC)
        old_day, recent_day = date(2024, 3, 16), date(2024, 3, 23)
        self._read_table(warmed_at, warmer=True)
        precomputed_cost = {old_day: 1000.0, recent_day: 9999.0}
        sync_execute(
            f"INSERT INTO {DISTRIBUTED_MARKETING_COSTS_TABLE()} "
            "(team_id, job_id, source_id, source_name, grain, match_key, campaign_id, campaign_name, "
            "ad_group_id, ad_group_name, ad_id, ad_name, cost_date, cost, clicks, impressions, "
            "reported_conversions, reported_conversion_value, computed_at, expires_at) VALUES",
            [
                (
                    *(self.team.pk, str(uuid.uuid4()), "google_test", "google", "campaign", "1023", "1023", "Camp"),
                    # computed_at past any real clock, so these rows beat whatever the warm wrote in the view's argMax.
                    *("", "", "", "", day, cost, 0.0, 0.0, 0.0, 0.0, datetime(2099, 1, 1), date(2099, 1, 1)),
                )
                for day, cost in precomputed_cost.items()
            ],
        )

        with self._table_runner(warmed_at + timedelta(hours=1), warmer=warmer, execution_mode=execution_mode) as runner:
            costs = runner._build_costs_from_precompute(runner.query_date_range)
            assert costs is not None
            rows, cols = self._execute(costs)
        total_cost = sum(float(r[self._col(cols, MarketingSourceAdapter.cost_field)]) for r in rows)

        live_recent_day_cost = self._live_cost_for_day(recent_day)
        assert live_recent_day_cost != precomputed_cost[recent_day]
        recent_day_cost = live_recent_day_cost if recent_day_read_live else precomputed_cost[recent_day]
        assert total_cost == precomputed_cost[old_day] + recent_day_cost

    def _live_cost_for_day(self, day: date) -> float:
        query = self._adapter(
            QueryDateRange(
                date_range=DateRange(date_from=day.isoformat(), date_to=day.isoformat()),
                team=self.team,
                interval=None,
                now=datetime(2025, 1, 1),
            )
        ).build_query()
        assert query is not None
        rows, cols = self._execute(query)
        return sum(float(r[self._col(cols, "cost")]) for r in rows)

    @parameterized.expand([("user_read", None, True), ("on_demand_revalidation", REVALIDATION_TRIGGER, False)])
    def test_on_demand_revalidation_never_builds_costs(self, _name, trigger, expect_costs_build):
        # The Celery revalidation runs userless with warehouse access control bypassed, and a user read
        # can trigger it. Cost rows it wrote would expose every source's spend to users denied a source.
        runner = MarketingAnalyticsTableQueryRunner(
            query=MarketingAnalyticsTableQuery(
                dateRange=DateRange(date_from="2023-01-01", date_to="2023-01-31"), limit=100, offset=0, properties=[]
            ),
            team=self.team,
        )
        runner.config.costs_precomputation_enabled = True

        with (
            tags_context(trigger=trigger),
            patch.object(runner, "_build_costs_from_precompute", return_value=None) as build_costs,
        ):
            runner.to_query()

        assert build_costs.called is expect_costs_build

    def test_one_unmaterializable_source_does_not_force_all_to_s3(self):
        # One source materializes, one can't. The result must read the native table for the materialized
        # source and keep only the other on the live S3 union — not fall back to S3 for everything.
        runner = MarketingAnalyticsTableQueryRunner(
            query=MarketingAnalyticsTableQuery(
                dateRange=DateRange(date_from="2023-01-01", date_to="2023-01-31"), limit=100, offset=0, properties=[]
            ),
            team=self.team,
        )
        runner.config.costs_precomputation_enabled = True

        good = Mock()
        good.get_source_id.return_value = "good"
        good.supports_level.return_value = True
        good.config.source_id = "good"
        good.build_materialization_query.return_value = parse_select("SELECT 1")

        bad = Mock()
        bad.get_source_id.return_value = "bad"
        bad.supports_level.return_value = True
        bad.config.source_id = "bad"
        bad.build_materialization_query.return_value = None  # cannot materialize -> stays on S3
        bad.build_query.return_value = parse_select("SELECT 'live_s3_marker' AS source")

        date_range = QueryDateRange(
            date_range=DateRange(date_from="2023-01-01", date_to="2023-01-31"),
            team=self.team,
            interval=None,
            now=datetime(2023, 2, 1),
        )
        ready = LazyComputationResult(ready=True, job_ids=[uuid.UUID("00000000-0000-0000-0000-000000000001")])
        with (
            patch.object(MarketingSourceFactory, "create_adapters", lambda self: [good, bad]),
            patch.object(MarketingSourceFactory, "get_valid_adapters", lambda self, adapters: adapters),
            patch(
                "products.marketing_analytics.backend.hogql_queries.marketing_analytics_base_query_runner.marketing_ensure_precomputed",
                return_value=ready,
            ),
        ):
            result = runner._build_costs_from_precompute(date_range)

        assert result is not None, "one unmaterializable source must not force every source back to S3"
        hogql = result.to_hogql()
        assert "marketing_costs_precomputed" in hogql, "materialized source should read the deduplicated view"
        assert "live_s3_marker" in hogql, "unmaterializable source should stay on the live S3 union"
