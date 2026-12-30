from datetime import UTC, datetime

from unittest.mock import PropertyMock, patch

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.schema import DateRange, MarketingAnalyticsDrillDownLevel

from posthog.hogql import ast
from posthog.hogql.placeholders import replace_placeholders

from posthog.hogql_queries.utils.query_date_range import QueryDateRange
from posthog.models import Team
from posthog.models.team.team_marketing_analytics_config import TeamMarketingAnalyticsConfig

from products.warehouse_sources.backend.facade.models import DataWarehouseTable

from .base import HierarchicalNativeAdsConfig, QueryContext
from .bing_ads import BingAdsAdapter

_REPORT_METRICS = [
    "time_period",
    "impressions",
    "clicks",
    "spend",
    "conversions",
    "revenue",
    "currency_code",
]
_CAMPAIGN_COLUMNS = ["campaign_id", "campaign_name"]
_AD_GROUP_COLUMNS = [*_CAMPAIGN_COLUMNS, "ad_group_id", "ad_group_name"]
_AD_COLUMNS = [*_AD_GROUP_COLUMNS, "ad_id", "ad_title"]


class TestBingAdsAdapter(SimpleTestCase):
    def setUp(self) -> None:
        self.team = Team(id=1)
        self.enterContext(
            patch.object(
                Team,
                "marketing_analytics_config",
                new_callable=PropertyMock,
                return_value=TeamMarketingAnalyticsConfig(team=self.team),
            )
        )

    def _table(self, name: str, fields: list[str]) -> DataWarehouseTable:
        return DataWarehouseTable(name=name, columns=dict.fromkeys(fields, "String"))

    def _adapter(self, drill_down_level: MarketingAnalyticsDrillDownLevel) -> BingAdsAdapter:
        ad_group_report = self._table("bingads_ad_group_performance_report", [*_AD_GROUP_COLUMNS, *_REPORT_METRICS])
        ad_report = self._table("bingads_ad_performance_report", [*_AD_COLUMNS, *_REPORT_METRICS])
        return BingAdsAdapter(
            HierarchicalNativeAdsConfig(
                source_type="BingAds",
                source_id="bing-source",
                campaign_table=self._table("bingads_campaigns", ["id", "name", "status"]),
                stats_table=self._table("bingads_campaign_performance_report", [*_CAMPAIGN_COLUMNS, *_REPORT_METRICS]),
                adset_table=ad_group_report,
                adset_stats_table=ad_group_report,
                ad_table=ad_report,
                ad_stats_table=ad_report,
            ),
            QueryContext(
                team=self.team,
                date_range=QueryDateRange(
                    date_range=DateRange(date_from="2026-09-01", date_to="2026-09-02"),
                    team=self.team,
                    interval=None,
                    now=datetime(2026, 9, 3, tzinfo=UTC),
                ),
                base_currency="EUR",
                drill_down_level=drill_down_level,
            ),
        )

    def _sql(self, adapter: BingAdsAdapter) -> str:
        query = adapter.build_query()
        assert query is not None
        return replace_placeholders(
            query,
            {
                "time_window_min": ast.Constant(value="2026-09-01"),
                "time_window_max": ast.Constant(value="2026-09-03"),
            },
        ).to_hogql()

    @parameterized.expand(
        [
            ("campaign", MarketingAnalyticsDrillDownLevel.CAMPAIGN, "bingads_campaign_performance_report"),
            ("ad_group", MarketingAnalyticsDrillDownLevel.AD_GROUP, "bingads_ad_group_performance_report"),
            ("ad", MarketingAnalyticsDrillDownLevel.AD, "bingads_ad_performance_report"),
        ]
    )
    def test_queries_anchor_on_the_performance_report_without_an_entity_join(
        self, _name: str, level: MarketingAnalyticsDrillDownLevel, expected_report: str
    ) -> None:
        sql = self._sql(self._adapter(level))

        assert f"FROM {expected_report}" in sql
        # The campaigns entity table can lag behind or lack deleted campaigns entirely.
        # Keeping it out of the query means every report row keeps its spend.
        assert "bingads_campaigns" not in sql
        assert "JOIN" not in sql.upper()
        assert f"toString({expected_report}.campaign_name) AS campaign" in sql
        assert f"toString({expected_report}.campaign_id) AS id" in sql
        if level == MarketingAnalyticsDrillDownLevel.CAMPAIGN:
            assert f"toString({expected_report}.campaign_name) AS match_key" in sql
        else:
            assert "SELECT '' AS match_key" in sql
        assert f"GROUP BY toString({expected_report}.campaign_name), toString({expected_report}.campaign_id)" in sql

    def test_campaign_level_query_keeps_report_spend_without_entity_rows(self) -> None:
        sql = self._sql(self._adapter(MarketingAnalyticsDrillDownLevel.CAMPAIGN))

        assert "ifNull(toFloat(bingads_campaign_performance_report.spend), 0)" in sql
        assert "bingads_campaign_performance_report.campaign_id" in sql
        assert "bingads_campaigns" not in sql
