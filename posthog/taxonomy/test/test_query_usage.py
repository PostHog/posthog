import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from posthog.test.base import BaseTest, ClickhouseTestMixin, run_clickhouse_statement_in_parallel
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import SimpleTestCase

from clickhouse_driver.errors import NetworkError, SocketTimeoutError
from parameterized import parameterized

from posthog.clickhouse.query_tagging import Feature, Product, get_query_tags
from posthog.errors import ClickHouseClusterMemoryLimitExceeded, ClickHouseQueryTimeOut
from posthog.hogql_queries.utils.event_usage import EVENT_USAGE_APP_SOURCE, PROPERTY_USAGE_APP_SOURCE
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.taxonomy.property_examples import fetch_example_values
from posthog.taxonomy.query_usage import (
    QueryUsageOrdering,
    TooManyDefinitionsToOrderByUsage,
    UsedDefinition,
    fetch_query_usage,
    fetch_query_usage_totals,
    plan_usage_page,
    query_usage_windows,
)
from posthog.test.fixtures import create_app_metric2


class TestQueryUsageWindows(SimpleTestCase):
    @parameterized.expand(
        [
            # 03:00 UTC on Dec 1 is still Nov 30 in Los Angeles, so the local calendar decides the days.
            ("utc", "UTC", date(2026, 11, 2), date(2026, 12, 1)),
            ("behind_utc", "America/Los_Angeles", date(2026, 11, 1), date(2026, 11, 30)),
        ]
    )
    def test_window_is_30_local_days_ending_today(
        self, _name: str, timezone: str, first_day: date, last_day: date
    ) -> None:
        now = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)

        windows = query_usage_windows(now, ZoneInfo(timezone))

        assert len(windows.days) == 30
        assert (windows.days[0], windows.days[-1]) == (first_day, last_day)
        assert windows.current_start == datetime.combine(first_day, datetime.min.time(), tzinfo=ZoneInfo(timezone))
        assert windows.previous_start == windows.current_start - timedelta(days=30)
        # The previous window crosses the end of daylight saving time in Los Angeles and still ends at the same
        # local time of day.
        assert windows.previous_end == now.astimezone(ZoneInfo(timezone)) - timedelta(days=30)


USED = [
    UsedDefinition(id=uuid.UUID(int=3), name="c", count=1),
    UsedDefinition(id=uuid.UUID(int=2), name="b", count=5),
    UsedDefinition(id=uuid.UUID(int=1), name="a", count=5),
]
# Three definitions with queries and three without match the filters.
TOTAL = 6


class TestPlanUsagePage(SimpleTestCase):
    @parameterized.expand(
        [
            ("most_first_page_is_all_used", QueryUsageOrdering.MOST_QUERIED, 0, 2, ["a", "b"], 0, 0),
            ("most_page_crosses_into_unused", QueryUsageOrdering.MOST_QUERIED, 2, 2, ["c"], 0, 1),
            ("most_page_is_all_unused", QueryUsageOrdering.MOST_QUERIED, 4, 2, [], 1, 2),
            ("most_page_past_the_end", QueryUsageOrdering.MOST_QUERIED, 6, 2, [], 3, 0),
            ("least_first_page_is_all_unused", QueryUsageOrdering.LEAST_QUERIED, 0, 2, [], 0, 2),
            ("least_page_crosses_into_used", QueryUsageOrdering.LEAST_QUERIED, 2, 2, ["c"], 2, 1),
            ("least_last_page_is_all_used", QueryUsageOrdering.LEAST_QUERIED, 4, 2, ["a", "b"], 4, 0),
            ("least_whole_list_in_one_page", QueryUsageOrdering.LEAST_QUERIED, 0, 10, ["c", "a", "b"], 0, 3),
            ("capped_most_fills_the_page_from_unused", QueryUsageOrdering.MOST_QUERIED, 2, 2, ["c"], 0, 1, None),
            ("capped_most_page_past_used", QueryUsageOrdering.MOST_QUERIED, 6, 2, [], 3, 2, None),
            ("capped_least_never_reaches_used", QueryUsageOrdering.LEAST_QUERIED, 4, 2, [], 4, 2, None),
        ]
    )
    def test_splits_the_page_between_used_and_unused(
        self,
        _name: str,
        ordering: QueryUsageOrdering,
        offset: int,
        limit: int,
        expected_used: list[str],
        expected_unused_offset: int,
        expected_unused_limit: int,
        total: int | None = TOTAL,
    ) -> None:
        plan = plan_usage_page(ordering, USED, total, offset, limit)

        assert [row.name for row in plan.used] == expected_used
        assert plan.unused_limit == expected_unused_limit
        if expected_unused_limit:
            assert plan.unused_offset == expected_unused_offset
        assert plan.unused_first == (ordering == QueryUsageOrdering.LEAST_QUERIED)


class TestQueryUsageUnavailable(SimpleTestCase):
    @parameterized.expand(
        [
            ("timeout", ClickHouseQueryTimeOut()),
            ("memory_limit", ClickHouseClusterMemoryLimitExceeded()),
            ("network", NetworkError("connection refused")),
            ("socket_timeout", SocketTimeoutError("timed out")),
        ]
    )
    def test_returns_none_when_clickhouse_cannot_answer(self, _name: str, error: Exception) -> None:
        team = MagicMock(pk=1, timezone_info=ZoneInfo("UTC"))

        with patch("posthog.taxonomy.query_usage.sync_execute", side_effect=error):
            assert fetch_query_usage(team, EVENT_USAGE_APP_SOURCE, ["event:signed_up"], with_previous=True) is None

    def test_keeps_the_counts_when_the_previous_window_fails(self) -> None:
        cache.clear()
        team = MagicMock(pk=1, timezone_info=ZoneInfo("UTC"))
        today = datetime.now(UTC).date()

        with patch(
            "posthog.taxonomy.query_usage.sync_execute",
            side_effect=[[("event:signed_up", today, 4)], ClickHouseQueryTimeOut()],
        ):
            usage = fetch_query_usage(team, EVENT_USAGE_APP_SOURCE, ["event:signed_up"], with_previous=True)

        assert usage is not None
        assert usage["event:signed_up"].total == 4
        assert usage["event:signed_up"].previous_total is None

    def test_totals_skip_names_postgres_cannot_take(self) -> None:
        team = MagicMock(pk=1, timezone_info=ZoneInfo("UTC"))

        with patch(
            "posthog.taxonomy.query_usage.sync_execute",
            return_value=[("event:signed_up", 4), ("event:bad\x00name", 2)],
        ):
            assert fetch_query_usage_totals(team, EVENT_USAGE_APP_SOURCE, "event:") == {"event:signed_up": 4}

    def test_refuses_to_sort_when_too_many_definitions_have_usage(self) -> None:
        team = MagicMock(pk=1, timezone_info=ZoneInfo("UTC"))
        rows = [(f"event:e{index}", 1) for index in range(3)]

        with (
            patch("posthog.taxonomy.query_usage.MAX_DEFINITIONS_FOR_USAGE_ORDERING", 2),
            patch("posthog.taxonomy.query_usage.sync_execute", return_value=rows),
            self.assertRaises(TooManyDefinitionsToOrderByUsage),
        ):
            fetch_query_usage_totals(team, EVENT_USAGE_APP_SOURCE, "event:")


class TestQueryUsageQueryTags(SimpleTestCase):
    # The usage reads run in order: the current window, the coverage lookup, and the previous window, which runs
    # only because the coverage lookup returns a row.
    @parameterized.expand(
        [
            (
                "event_usage",
                lambda team: fetch_query_usage(team, EVENT_USAGE_APP_SOURCE, ["event:signed_up"], with_previous=True),
                [[], [(1,)], []],
                Feature.EVENT_DEFINITION_SCENE,
            ),
            (
                "property_usage",
                lambda team: fetch_query_usage(
                    team, PROPERTY_USAGE_APP_SOURCE, ["property:event:plan"], with_previous=True
                ),
                [[], [(1,)], []],
                Feature.PROPERTY_DEFINITION_SCENE,
            ),
            (
                "property_totals",
                lambda team: fetch_query_usage_totals(team, PROPERTY_USAGE_APP_SOURCE, "property:event:"),
                [[]],
                Feature.PROPERTY_DEFINITION_SCENE,
            ),
            (
                "property_examples",
                lambda team: fetch_example_values(team, ["plan"]),
                [[]],
                Feature.PROPERTY_DEFINITION_SCENE,
                "posthog.taxonomy.property_examples.sync_execute",
            ),
        ]
    )
    def test_every_read_carries_the_definition_page_tags(
        self,
        _name: str,
        read: Callable[[Any], object],
        results: list[list[tuple]],
        feature: Feature,
        sync_execute_path: str = "posthog.taxonomy.query_usage.sync_execute",
    ) -> None:
        cache.clear()
        team = MagicMock(pk=1, timezone_info=ZoneInfo("UTC"))
        sent_tags = []
        remaining_results = iter(results)

        def run_query(*args, **kwargs):
            tags = get_query_tags()
            sent_tags.append((tags.product, tags.feature, tags.team_id))
            return next(remaining_results)

        with patch(sync_execute_path, side_effect=run_query):
            read(team)

        assert sent_tags == [(Product.PRODUCT_ANALYTICS, feature, 1)] * len(results)


class TestFetchQueryUsage(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        run_clickhouse_statement_in_parallel([TRUNCATE_APP_METRICS2_TABLE_SQL])

    def test_counts_the_current_and_previous_windows_for_the_team_only(self) -> None:
        now = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        windows = query_usage_windows(now, ZoneInfo("UTC"))
        for team_id, app_source, instance_id, count, timestamp in [
            (self.team.pk, EVENT_USAGE_APP_SOURCE, "event:signed_up", 3, now - timedelta(hours=1)),
            (self.team.pk, EVENT_USAGE_APP_SOURCE, "event:signed_up", 2, windows.current_start + timedelta(hours=1)),
            (self.team.pk, EVENT_USAGE_APP_SOURCE, "event:signed_up", 5, windows.previous_end - timedelta(hours=1)),
            # Usage before the previous window proves tracking covered all of it.
            (self.team.pk, EVENT_USAGE_APP_SOURCE, "event:other", 1, windows.previous_start - timedelta(days=2)),
            (self.team.pk + 1000, EVENT_USAGE_APP_SOURCE, "event:signed_up", 99, now - timedelta(hours=1)),
            (self.team.pk, PROPERTY_USAGE_APP_SOURCE, "property:event:plan", 4, now - timedelta(hours=1)),
        ]:
            create_app_metric2(
                team_id=team_id,
                app_source=app_source,
                instance_id=instance_id,
                metric_name="viewed",
                count=count,
                timestamp=timestamp,
            )

        usage = fetch_query_usage(
            self.team, EVENT_USAGE_APP_SOURCE, ["event:signed_up", "event:never"], with_previous=True, now=now
        )

        assert usage is not None
        signed_up = usage["event:signed_up"]
        assert (signed_up.total, signed_up.previous_total) == (5, 5)
        assert (signed_up.daily[0].count, signed_up.daily[-1].count) == (2, 3)
        assert signed_up.daily[-1].date == now.date()
        assert (usage["event:never"].total, usage["event:never"].previous_total) == (0, 0)

        property_usage = fetch_query_usage(
            self.team, PROPERTY_USAGE_APP_SOURCE, ["property:event:plan"], with_previous=True, now=now
        )
        assert property_usage is not None
        assert (property_usage["property:event:plan"].total, property_usage["property:event:plan"].previous_total) == (
            4,
            None,
        )
