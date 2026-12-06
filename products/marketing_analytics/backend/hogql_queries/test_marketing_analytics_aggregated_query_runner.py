from datetime import UTC, datetime
from typing import Optional

import time_machine
from posthog.test.base import BaseTest, ClickhouseTestMixin
from unittest.mock import Mock, patch

from django.test import override_settings

from posthog.schema import (
    BaseMathType,
    CompareFilter,
    DateRange,
    MarketingAnalyticsAggregatedQuery,
    NodeKind,
    SessionTableVersion,
)

from posthog.hogql.database.database import Database
from posthog.hogql.parser import parse_select
from posthog.hogql.test.utils import pretty_print_in_tests

from products.marketing_analytics.backend.hogql_queries.marketing_analytics_aggregated_query_runner import (
    MarketingAnalyticsAggregatedQueryRunner,
)


class TestMarketingAnalyticsAggregatedQueryRunner(ClickhouseTestMixin, BaseTest):
    """Test suite for MarketingAnalyticsAggregatedQueryRunner."""

    maxDiff = None
    CLASS_DATA_LEVEL_SETUP = False

    def setUp(self):
        super().setUp()
        self.default_date_range = DateRange(date_from="2023-01-01", date_to="2023-01-31")
        self.default_query = MarketingAnalyticsAggregatedQuery(
            dateRange=self.default_date_range,
            properties=[],
        )

    def _create_query_runner(
        self, query: Optional[MarketingAnalyticsAggregatedQuery] = None
    ) -> MarketingAnalyticsAggregatedQueryRunner:
        if query is None:
            query = self.default_query
        return MarketingAnalyticsAggregatedQueryRunner(query=query, team=self.team)

    def test_join_uses_match_key_not_or_condition(self):
        """Verify the JOIN uses match_key instead of OR condition (ClickHouse doesn't support OR in JOIN ON)."""
        # Set up a conversion goal so the JOIN is generated
        self.team.marketing_analytics_config.conversion_goals = [
            {
                "kind": NodeKind.EVENTS_NODE,
                "event": "purchase",
                "conversion_goal_id": "test_goal",
                "conversion_goal_name": "Test Purchase",
                "name": "purchase",
                "math": BaseMathType.TOTAL,
                "schema_map": {"utm_campaign_name": "utm_campaign", "utm_source_name": "utm_source"},
            }
        ]
        self.team.marketing_analytics_config.save()

        runner = self._create_query_runner()

        # Mock the adapters to return a simple query
        mock_adapter = Mock()
        mock_adapter.get_source_id.return_value = "test_source"
        mock_adapter.build_query.return_value = parse_select(
            "SELECT 'Campaign' as campaign, 'id1' as id, 'google' as source, "
            "100 as impressions, 10 as clicks, 50.0 as cost, 5 as reported_conversion, "
            "'Campaign' as match_key"
        )

        with patch.object(runner, "_get_marketing_source_adapters", return_value=[mock_adapter]):
            query = runner.to_query()

        hogql = query.to_hogql()

        # Verify match_key is used for the JOIN (not campaign OR id)
        assert "campaign_costs.match_key" in hogql, f"JOIN should use match_key field. Got: {hogql}"
        assert "ucg.match_key" in hogql, f"JOIN should reference ucg.match_key. Got: {hogql}"

        # Verify there's no OR condition in the JOIN
        # The old code had: (campaign_costs.campaign = ucg.campaign) OR (campaign_costs.id = ucg.id)
        assert "or(equals(campaign_costs.campaign" not in hogql.lower(), (
            f"JOIN should NOT use OR condition with campaign field. Got: {hogql}"
        )

        # Snapshot the query
        assert pretty_print_in_tests(hogql, self.team.pk) == self.snapshot

    def test_roas_column_is_excluded_from_the_generic_sum_wrapper(self):
        # A per-row ratio: in the aggregated mapping SUM() gives sum-of-ratios, not the total.
        self.team.marketing_analytics_config.conversion_goals = [
            {
                "kind": NodeKind.EVENTS_NODE,
                "event": "purchase",
                "conversion_goal_id": "revenue_goal",
                "conversion_goal_name": "Revenue",
                "name": "purchase",
                "math": "sum",
                "math_property": "revenue",
                "counts_as_revenue": True,
                "schema_map": {"utm_campaign_name": "utm_campaign", "utm_source_name": "utm_source"},
            }
        ]
        self.team.marketing_analytics_config.save()

        runner = self._create_query_runner()

        mock_adapter = Mock()
        mock_adapter.get_source_id.return_value = "test_source"
        mock_adapter.build_query.return_value = parse_select(
            "SELECT 'Campaign' as campaign, 'id1' as id, 'google' as source, "
            "100 as impressions, 10 as clicks, 50.0 as cost, 5 as reported_conversion, "
            "'Campaign' as match_key"
        )

        with patch.object(runner, "_get_marketing_source_adapters", return_value=[mock_adapter]):
            query = runner.to_query()

        hogql = query.to_hogql()

        assert "AS ROAS" not in hogql, f"ROAS must not be emitted (and summed) by the aggregated runner. Got: {hogql}"
        assert "AS Revenue" in hogql, f"the revenue goal column itself should still be summed. Got: {hogql}"

    def test_compare_shares_database_across_periods(self):
        query = MarketingAnalyticsAggregatedQuery(
            dateRange=self.default_date_range,
            compareFilter=CompareFilter(compare=True),
            properties=[],
        )
        runner = self._create_query_runner(query)

        mock_adapter = Mock()
        mock_adapter.get_source_id.return_value = "test_source"
        mock_adapter.supports_level.return_value = True
        mock_adapter.build_query.return_value = parse_select(
            "SELECT 'Campaign' as campaign, 'id1' as id, 'google' as source, "
            "100 as impressions, 10 as clicks, 50.0 as cost, 5 as reported_conversion, "
            "25.0 as reported_conversion_value, 'Campaign' as match_key"
        )

        with (
            patch.object(
                MarketingAnalyticsAggregatedQueryRunner,
                "_get_marketing_source_adapters",
                return_value=[mock_adapter],
            ),
            patch.object(Database, "create_for", wraps=Database.create_for) as create_for_spy,
        ):
            runner.calculate_with_compare()

        assert create_for_spy.call_count == 1, (
            f"both periods must share one HogQL database (the previous runner has no user); "
            f"Database.create_for ran {create_for_spy.call_count} times"
        )

    def test_compare_previous_period_not_zeroed_under_user_scoped_adapters(self):
        # Adapters resolve only for a user-scoped runner (warehouse RBAC); a user-less previous runner
        # gets none, falls back to the empty cost source, and zeroes the previous period.
        query = MarketingAnalyticsAggregatedQuery(
            dateRange=self.default_date_range,
            compareFilter=CompareFilter(compare=True),
            properties=[],
        )
        runner = MarketingAnalyticsAggregatedQueryRunner(query=query, team=self.team, user=self.user)

        mock_adapter = Mock()
        mock_adapter.get_source_id.return_value = "test_source"
        mock_adapter.supports_level.return_value = True
        mock_adapter.build_query.return_value = parse_select(
            "SELECT 'Campaign' as campaign, 'id1' as id, 'google' as source, "
            "100 as impressions, 10 as clicks, 50.0 as cost, 5 as reported_conversion, "
            "25.0 as reported_conversion_value, 'Campaign' as match_key"
        )

        def rbac_adapters(runner_self, date_range):
            return [mock_adapter] if runner_self.user is not None else []

        with patch.object(
            MarketingAnalyticsAggregatedQueryRunner,
            "_get_marketing_source_adapters",
            autospec=True,
            side_effect=rbac_adapters,
        ):
            response = runner.calculate()

        cost = response.results["Cost"]
        assert cost.value == 50.0
        assert cost.previous == 50.0, f"previous fell back to the empty cost source (user-less runner): {cost.previous}"


@time_machine.travel("2026-12-05T12:00:00Z", tick=False)
class TestMarketingAnalyticsSessionTableVersion(BaseTest):
    def test_a_recent_range_keeps_the_default_sessions_table(self) -> None:
        # Attribution reads sessions from before the date range, back over the attribution window.
        self.team.created_at = datetime(2024, 1, 1, tzinfo=UTC)
        self.team.save()

        with (
            patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "sessions-v3-rollout",
            ),
            override_settings(CLOUD_DEPLOYMENT="US"),
        ):
            runner = MarketingAnalyticsAggregatedQueryRunner(
                query=MarketingAnalyticsAggregatedQuery(dateRange=DateRange(date_from="-7d"), properties=[]),
                team=self.team,
            )

        assert runner.modifiers.sessionTableVersion == SessionTableVersion.AUTO
