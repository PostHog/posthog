from datetime import UTC, datetime

from posthog.test.base import BaseTest
from unittest import mock

from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    BaseMathType,
    DateRange,
    EventsNode,
    IntervalType,
    LifecycleQuery,
    SessionTableVersion,
    TrendsQuery,
)

from products.product_analytics.backend.hogql_queries.lifecycle.lifecycle_query_runner import LifecycleQueryRunner
from products.product_analytics.backend.hogql_queries.trends.trends_query_runner import TrendsQueryRunner


class TestSessionsTableForTheReadStart(BaseTest):
    @parameterized.expand(
        [
            (
                "lifecycle_reads_the_month_before_the_range",
                LifecycleQueryRunner,
                LifecycleQuery(
                    series=[EventsNode(event="$pageview")],
                    dateRange=DateRange(date_from="2026-11-01"),
                    interval=IntervalType.MONTH,
                ),
                SessionTableVersion.AUTO,
            ),
            (
                "lifecycle_reads_the_day_before_the_range",
                LifecycleQueryRunner,
                LifecycleQuery(
                    series=[EventsNode(event="$pageview")],
                    dateRange=DateRange(date_from="2026-11-15"),
                    interval=IntervalType.DAY,
                ),
                SessionTableVersion.V3,
            ),
            (
                "monthly_active_users_read_before_the_range",
                TrendsQueryRunner,
                TrendsQuery(
                    series=[EventsNode(event="$pageview", math=BaseMathType.MONTHLY_ACTIVE)],
                    dateRange=DateRange(date_from="2026-11-15"),
                ),
                SessionTableVersion.AUTO,
            ),
            (
                "total_count_reads_the_range",
                TrendsQueryRunner,
                TrendsQuery(series=[EventsNode(event="$pageview")], dateRange=DateRange(date_from="2026-11-15")),
                SessionTableVersion.V3,
            ),
        ]
    )
    def test_v3_needs_the_earliest_read_inside_the_coverage(
        self, _name: str, runner_class: type, query: LifecycleQuery | TrendsQuery, expected: SessionTableVersion
    ) -> None:
        self.team.created_at = datetime(2024, 1, 1, tzinfo=UTC)
        self.team.save()

        with (
            mock.patch("posthog.hogql.modifiers.is_cloud", return_value=True),
            mock.patch(
                "posthog.ph_client.feature_enabled_or_false",
                side_effect=lambda key, *args, **kwargs: key == "sessions-v3-rollout",
            ),
            override_settings(CLOUD_DEPLOYMENT="US"),
        ):
            runner = runner_class(query=query, team=self.team)

        assert runner.modifiers.sessionTableVersion == expected
