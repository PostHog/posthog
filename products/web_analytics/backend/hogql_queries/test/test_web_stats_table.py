import math
from collections import defaultdict
from contextlib import ExitStack
from typing import Any, Optional

import unittest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    flush_persons_and_events,
    skip_clickhouse_query_snapshots,
    snapshot_clickhouse_queries,
)
from unittest.mock import patch

from django.test import override_settings

import numpy as np
from parameterized import parameterized
from pydantic.dataclasses import dataclass

from posthog.schema import (
    ActionConversionGoal,
    BounceRatePageViewMode,
    CompareFilter,
    CustomEventConversionGoal,
    DateRange,
    EventPropertyFilter,
    HogQLQueryModifiers,
    PropertyOperator,
    SessionPropertyFilter,
    SessionTableVersion,
    WebAnalyticsOrderByDirection,
    WebAnalyticsOrderByFields,
    WebAnalyticsSampling,
    WebStatsBreakdown,
    WebStatsTableQuery,
)

from posthog.hogql.context import HogQLContext
from posthog.hogql.printer import prepare_and_print_ast

from posthog import redis
from posthog.clickhouse.query_tagging import get_query_tags, reset_query_tags
from posthog.models import Element
from posthog.models.utils import uuid7

from products.actions.backend.facade.contracts import Action
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.cohort import Cohort
from products.web_analytics.backend.hogql_queries.session_restriction_preflight import (
    cached_sessions_per_day,
    cached_web_sessions_per_day,
)
from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner
from products.web_analytics.backend.hogql_queries.test.first_pageview_attribution_test_base import (
    FirstPageviewAttributionTestMixin,
)
from products.web_analytics.backend.hogql_queries.web_stats_lazy_precompute import can_use_lazy_precompute

nan_value = float("nan")


@dataclass
class PageViewProperties:
    pathname: str
    timestamp: str
    scroll: float = 0
    duration: float | None = 0


class FloatAwareTestCase(unittest.TestCase):
    def assertEqual(self, first, second, msg=None):
        try:
            self._assertEqualRecursive(first, second)
        except AssertionError as e:
            raise self.failureException(msg or str(e)) from e

    def _assertEqualRecursive(self, a, b, msg=None, path="root"):
        if isinstance(a, float) and isinstance(b, float):
            if math.isnan(a) and math.isnan(b):
                return None
            else:
                self.assertAlmostEqual(first=a, second=b, places=7, msg=f"{msg or ''} Float mismatch at {path}")
        elif isinstance(a, list | tuple) and isinstance(b, list | tuple):
            super().assertEqual(len(a), len(b), f"{msg or ''} Length mismatch at {path}")
            for i, (x, y) in enumerate(zip(a, b)):
                self._assertEqualRecursive(x, y, msg=msg, path=f"{path}[{i}]")
        elif isinstance(a, dict) and isinstance(b, dict):
            super().assertEqual(a.keys(), b.keys(), f"{msg or ''} Dict key mismatch at {path}")
            for k in a:
                self._assertEqualRecursive(a[k], b[k], msg=msg, path=f"{path}[{repr(k)}]")
        else:
            super().assertEqual(a, b, f"{msg or ''} Mismatch at {path}")


@snapshot_clickhouse_queries
class TestWebStatsTableQueryRunner(
    FirstPageviewAttributionTestMixin, ClickhouseTestMixin, APIBaseTest, FloatAwareTestCase
):
    QUERY_TIMESTAMP = "2025-01-29"

    def _calculate_pageview_statistics(self, groups_of_pageviews: list[list[PageViewProperties]]):
        per_path_durations: defaultdict[Any, list] = defaultdict(list)
        total_view_counts: defaultdict[Any, int] = defaultdict(int)
        per_path_user_count: defaultdict[Any, set] = defaultdict(set)

        for person_idx, person in enumerate(groups_of_pageviews):
            for page_view in person:
                per_path_durations[page_view.pathname].append(page_view.duration)
                total_view_counts[page_view.pathname] += 1
                per_path_user_count[page_view.pathname].add(person_idx)

        def calculate_p90(values: list[float | None]) -> float | None:
            filtered_values = [v for v in values if v is not None]

            if len(filtered_values) == 0:
                return None

            return float(np.percentile(filtered_values, 90))

        results = {}
        for path, durations in per_path_durations.items():
            results[path] = {
                "user_count": len(per_path_user_count[path]),
                "view_count": total_view_counts[path],
                "p90_duration": calculate_p90(durations),
            }

        return results

    def _create_events(self, data, event="$pageview"):
        person_result = []
        for id, timestamps in data:
            with time_machine.travel(timestamps[0][0], tick=False):
                person_result.append(
                    _create_person(
                        team_id=self.team.pk,
                        distinct_ids=[id],
                        properties={
                            "name": id,
                            **({"email": "test@posthog.com"} if id == "test" else {}),
                        },
                    )
                )
            for timestamp, session_id, *extra in timestamps:
                url = None
                elements = None
                screen_name = None
                if event == "$pageview":
                    url = extra[0] if extra else None
                elif event == "$screen":
                    screen_name = extra[0] if extra else None
                elif event == "$autocapture":
                    elements = extra[0] if extra else None
                properties = extra[1] if extra and len(extra) > 1 else {}

                _create_event(
                    team=self.team,
                    event=event,
                    distinct_id=id,
                    timestamp=timestamp,
                    properties={
                        "$session_id": session_id,
                        "$pathname": url,
                        "$current_url": url,
                        "$screen_name": screen_name,
                        **properties,
                    },
                    elements=elements,
                )
        return person_result

    def _create_pageviews(self, distinct_id: str, list_page_view_properties: list[PageViewProperties]):
        person_time = list_page_view_properties[0].timestamp

        with time_machine.travel(person_time, tick=False):
            person_result = _create_person(
                team_id=self.team.pk,
                distinct_ids=[distinct_id],
                properties={
                    "name": distinct_id,
                    **({"email": "test@posthog.com"} if distinct_id == "test" else {}),
                },
            )
            session_id = str(uuid7(person_time))
            prev_page_view_properties: PageViewProperties | None = None

            for page_view in list_page_view_properties:
                prev_pathname = prev_page_view_properties.pathname if prev_page_view_properties else None
                prev_scroll = prev_page_view_properties.scroll if prev_page_view_properties else None
                prev_duration = prev_page_view_properties.duration if prev_page_view_properties else None

                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=distinct_id,
                    timestamp=page_view.timestamp,
                    properties={
                        "$session_id": session_id,
                        "$pathname": page_view.pathname,
                        "$current_url": "http://www.example.com" + page_view.pathname,
                        "$prev_pageview_pathname": prev_pathname,
                        "$prev_pageview_duration": prev_duration,
                        "$prev_pageview_max_scroll_percentage": prev_scroll,
                        "$prev_pageview_max_content_percentage": prev_scroll,
                    },
                )
                prev_page_view_properties = page_view

            if prev_page_view_properties:
                _create_event(
                    team=self.team,
                    event="$pageleave",
                    distinct_id=distinct_id,
                    timestamp=prev_page_view_properties.timestamp,
                    properties={
                        "$session_id": session_id,
                        "$pathname": prev_page_view_properties.pathname,
                        "$current_url": "http://www.example.com" + page_view.pathname,
                        "$prev_pageview_pathname": prev_page_view_properties.pathname,
                        "$prev_pageview_duration": prev_page_view_properties.duration,
                        "$prev_pageview_max_scroll_percentage": prev_page_view_properties.scroll,
                        "$prev_pageview_max_content_percentage": prev_page_view_properties.scroll,
                    },
                )
        return person_result

    def _run_web_stats_table_query(
        self,
        date_from,
        date_to,
        breakdown_by=WebStatsBreakdown.PAGE,
        limit=None,
        path_cleaning_filters=None,
        include_bounce_rate=False,
        include_scroll_depth=False,
        include_avg_time_on_page=False,
        include_host=False,
        properties=None,
        compare_filter=None,
        action: Optional[Action] = None,
        custom_event: Optional[str] = None,
        session_table_version: SessionTableVersion = SessionTableVersion.V2,
        filter_test_accounts: Optional[bool] = False,
        bounce_rate_mode: Optional[BounceRatePageViewMode] = BounceRatePageViewMode.COUNT_PAGEVIEWS,
        orderBy=None,
    ):
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            modifiers = HogQLQueryModifiers(
                sessionTableVersion=session_table_version, bounceRatePageViewMode=bounce_rate_mode
            )
            query = WebStatsTableQuery(
                dateRange=DateRange(date_from=date_from, date_to=date_to),
                properties=properties or [],
                breakdownBy=breakdown_by,
                limit=limit,
                doPathCleaning=bool(path_cleaning_filters),
                includeBounceRate=include_bounce_rate,
                includeScrollDepth=include_scroll_depth,
                includeAvgTimeOnPage=include_avg_time_on_page,
                includeHost=include_host,
                compareFilter=compare_filter,
                conversionGoal=ActionConversionGoal(actionId=action.id)
                if action
                else CustomEventConversionGoal(customEventName=custom_event)
                if custom_event
                else None,
                filterTestAccounts=filter_test_accounts,
                orderBy=orderBy,
            )
            self.team.path_cleaning_filters = path_cleaning_filters or []
            runner = WebStatsTableQueryRunner(team=self.team, query=query, modifiers=modifiers)
            return runner.calculate()

    def test_no_crash_when_no_data(self):
        results = self._run_web_stats_table_query(
            "2023-12-08",
            "2023-12-15",
        ).results
        assert [] == results

    def test_increase_in_users(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-13"))
        s2 = str(uuid7("2023-12-10"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a, "/"), ("2023-12-03", s1a, "/login"), ("2023-12-13", s1b, "/docs")]),
                ("p2", [("2023-12-10", s2, "/")]),
            ]
        )

        results = self._run_web_stats_table_query("2023-12-01", "2023-12-11").results

        self.assertEqual(
            [
                ["/", (2, None), (2, None), 2 / 3, ""],
                ["/login", (1, None), (1, None), 1 / 3, ""],
            ],
            results,
        )

    def test_increase_in_users_on_mobile(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-13"))
        s2 = str(uuid7("2023-12-10"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a, "Home"), ("2023-12-03", s1a, "Login"), ("2023-12-13", s1b, "Docs")]),
                ("p2", [("2023-12-10", s2, "Home")]),
            ],
            event="$screen",
        )

        results = self._run_web_stats_table_query(
            "2023-12-01", "2023-12-11", breakdown_by=WebStatsBreakdown.SCREEN_NAME
        ).results

        assert [
            ["Home", (2, None), (2, None), 2 / 3, ""],
            ["Login", (1, None), (1, None), 1 / 3, ""],
        ] == results

    def test_in_app_browser_breakdown_groups_by_webview_app_and_drops_regular_traffic(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))
        s3 = str(uuid7("2023-12-04"))
        s4 = str(uuid7("2023-12-05"))
        # The regular-browser pageview has no $webview_app and must be dropped, not shown as a
        # "(not set)" row: the in-app browser tile answers "which host apps", not "how much
        # traffic is not in-app".
        self._create_events(
            [
                ("li1", [("2023-12-02", s1, "/", {"$webview_app": "LinkedIn"})]),
                ("li2", [("2023-12-03", s2, "/", {"$webview_app": "LinkedIn"})]),
                ("ig1", [("2023-12-04", s3, "/", {"$webview_app": "Instagram"})]),
                ("web1", [("2023-12-05", s4, "/")]),
            ]
        )

        results = self._run_web_stats_table_query(
            "2023-12-01", "2023-12-11", breakdown_by=WebStatsBreakdown.IN_APP_BROWSER
        ).results

        assert [row[0] for row in results] == ["LinkedIn", "Instagram"]
        assert all(row[0] not in (None, "") for row in results)

    def test_all_time(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-13"))
        s2 = str(uuid7("2023-12-10"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a, "/"), ("2023-12-03", s1a, "/login"), ("2023-12-13", s1b, "/docs")]),
                ("p2", [("2023-12-10", s2, "/")]),
            ]
        )

        results = self._run_web_stats_table_query("all", "2023-12-15").results

        assert [
            ["/", (2, None), (2, None), 2 / 4, ""],
            ["/docs", (1, None), (1, None), 1 / 4, ""],
            ["/login", (1, None), (1, None), 1 / 4, ""],
        ] == results

    def test_comparison(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-13"))
        s2 = str(uuid7("2023-12-10"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a, "/"), ("2023-12-03", s1a, "/login"), ("2023-12-13", s1b, "/docs")]),
                ("p2", [("2023-12-10", s2, "/")]),
            ]
        )

        results = self._run_web_stats_table_query(
            "2023-12-06", "2023-12-13", compare_filter=CompareFilter(compare=True)
        ).results

        assert [
            ["/", (1, 1), (1, 1), 1 / 2, ""],
            ["/docs", (1, 0), (1, 0), 1 / 2, ""],
            ["/login", (0, 1), (0, 1), 0, ""],
        ] == results

    def test_filter_test_accounts(self):
        s1 = str(uuid7("2023-12-02"))
        # Create 1 test account
        self._create_events([("test", [("2023-12-02", s1, "/"), ("2023-12-03", s1, "/login")])])

        results = self._run_web_stats_table_query("2023-12-01", "2023-12-03", filter_test_accounts=True).results

        assert [] == results

    def test_dont_filter_test_accounts(self):
        s1 = str(uuid7("2023-12-02"))
        # Create 1 test account
        self._create_events([("test", [("2023-12-02", s1, "/"), ("2023-12-03", s1, "/login")])])

        results = self._run_web_stats_table_query("2023-12-01", "2023-12-03", filter_test_accounts=False).results

        assert [["/", (1.0, None), (1.0, None), 1 / 2, ""], ["/login", (1.0, None), (1.0, None), 1 / 2, ""]] == results

    def test_breakdown_channel_type_doesnt_throw(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-13"))
        s2 = str(uuid7("2023-12-10"))
        # not really testing the functionality yet, which is tested elsewhere, just that it runs
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a, "/"), ("2023-12-03", s1a, "/login"), ("2023-12-13", s1b, "/docs")]),
                ("p2", [("2023-12-10", s2, "/")]),
            ]
        )

        results = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
        ).results

        assert 1 == len(results)

    def test_limit(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/"), ("2023-12-03", s1, "/login")]),
                ("p2", [("2023-12-10", s2, "/")]),
            ]
        )

        response_1 = self._run_web_stats_table_query("all", "2023-12-15", limit=1)
        # The visitors fraction should still be 2/3, as there were 3 total users even if only 2 were returned by this query
        assert [
            ["/", (2, None), (2, None), 2 / 3, ""],
        ] == response_1.results
        assert response_1.hasMore is True

        response_2 = self._run_web_stats_table_query("all", "2023-12-15", limit=2)
        assert [
            ["/", (2, None), (2, None), 2 / 3, ""],
            ["/login", (1, None), (1, None), 1 / 3, ""],
        ] == response_2.results
        assert response_2.hasMore is False

    def test_path_cleaning_filters(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        s3 = str(uuid7("2023-12-10"))
        s4 = str(uuid7("2023-12-11"))
        s5 = str(uuid7("2023-12-11"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/cleaned/123/path/456")]),
                ("p2", [("2023-12-10", s2, "/cleaned/123")]),
                ("p3", [("2023-12-10", s3, "/cleaned/456")]),
                ("p4", [("2023-12-11", s4, "/not-cleaned")]),
                ("p5", [("2023-12-11", s5, "/thing_a")]),
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                {"regex": "\\/cleaned\\/\\d+", "alias": "/cleaned/:id"},
                {"regex": "\\/path\\/\\d+", "alias": "/path/:id"},
                {"regex": "thing_a", "alias": "thing_b"},
                {"regex": "thing_b", "alias": "thing_c"},
            ],
        ).results

        assert [
            ["/cleaned/:id", (2, None), (2, None), 2 / 5, ""],
            ["/cleaned/:id/path/:id", (1, None), (1, None), 1 / 5, ""],
            ["/not-cleaned", (1, None), (1, None), 1 / 5, ""],
            ["/thing_c", (1, None), (1, None), 1 / 5, ""],
        ] == results

    def test_path_cleaning_filters_with_cleaned_path_property(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        s3 = str(uuid7("2023-12-10"))
        s4 = str(uuid7("2023-12-11"))
        s5 = str(uuid7("2023-12-11"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/cleaned/123/path/456")]),
                ("p2", [("2023-12-10", s2, "/cleaned/123")]),
                ("p3", [("2023-12-10", s3, "/cleaned/456")]),
                ("p4", [("2023-12-11", s4, "/not-cleaned")]),
                ("p5", [("2023-12-11", s5, "/thing_a")]),
            ]
        )

        # Send a property filter that it's just like a cleaned path filter
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                {"regex": "\\/cleaned\\/\\d+", "alias": "/cleaned/:id"},
                {"regex": "\\/path\\/\\d+", "alias": "/path/:id"},
                {"regex": "thing_a", "alias": "thing_b"},
                {"regex": "thing_b", "alias": "thing_c"},
            ],
            properties=[
                EventPropertyFilter(
                    key="$pathname", operator=PropertyOperator.IS_CLEANED_PATH_EXACT, value="/cleaned/:id"
                )
            ],
        ).results

        # 2 events because we have 2 events that match this cleaned path
        assert [
            ["/cleaned/:id", (2, None), (2, None), 2 / 2, ""],
        ] == results

        # Send a property filter that when cleaned will look like a cleaned path filter
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                {"regex": "\\/cleaned\\/\\d+", "alias": "/cleaned/:id"},
                {"regex": "\\/path\\/\\d+", "alias": "/path/:id"},
                {"regex": "thing_a", "alias": "thing_b"},
                {"regex": "thing_b", "alias": "thing_c"},
            ],
            properties=[
                EventPropertyFilter(
                    key="$pathname", operator=PropertyOperator.IS_CLEANED_PATH_EXACT, value="/cleaned/123456"
                )
            ],
        ).results

        assert [
            ["/cleaned/:id", (2, None), (2, None), 2 / 2, ""],
        ] == results

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                {"regex": "\\/cleaned\\/\\d+", "alias": "/cleaned/:id"},
                {"regex": "\\/path\\/\\d+", "alias": "/path/:id"},
                {"regex": "thing_a", "alias": "thing_b"},
                {"regex": "thing_b", "alias": "thing_c"},
            ],
            properties=[
                EventPropertyFilter(
                    key="$pathname", operator=PropertyOperator.IS_CLEANED_PATH_NOT_EXACT, value=["/cleaned/:id"]
                )
            ],
        ).results

        assert [
            ["/cleaned/:id/path/:id", (1, None), (1, None), 1 / 3, ""],
            ["/not-cleaned", (1, None), (1, None), 1 / 3, ""],
            ["/thing_c", (1, None), (1, None), 1 / 3, ""],
        ] == results

    def test_path_cleaning_filters_with_cleanable_path_property(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        s3 = str(uuid7("2023-12-10"))
        s4 = str(uuid7("2023-12-11"))
        s5 = str(uuid7("2023-12-11"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/cleaned/123/path/456")]),
                ("p2", [("2023-12-10", s2, "/cleaned/123")]),
                ("p3", [("2023-12-10", s3, "/cleaned/456")]),
                ("p4", [("2023-12-11", s4, "/not-cleaned")]),
                ("p5", [("2023-12-11", s5, "/thing_a")]),
            ]
        )

        # Send a property filter that when cleaned will look like a cleaned path filter
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[{"regex": "\\/cleaned\\/\\d+", "alias": "/cleaned/:id"}],
            properties=[
                EventPropertyFilter(
                    key="$pathname", operator=PropertyOperator.IS_CLEANED_PATH_EXACT, value="/cleaned/123456"
                )
            ],
        ).results

        assert [
            ["/cleaned/:id", (2, None), (2, None), 2 / 2, ""],
        ] == results

    def test_path_cleaning_filters_with_multiple_capture_groups(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        s3 = str(uuid7("2023-12-11"))
        s4 = str(uuid7("2023-12-12"))

        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/item/123/detail/456")]),
                ("p2", [("2023-12-10", s2, "/item/789/detail/101")]),
                ("p3", [("2023-12-11", s3, "/item/999/detail/777")]),
                ("p4", [("2023-12-12", s4, "/other/123/path")]),  # Should not match
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                {"regex": "\\/item\\/(\\d+)\\/detail\\/(\\d+)", "alias": "/item/<id>/detail/<detail_id>"},
            ],
        ).results

        # All matching paths should be grouped under the same alias pattern
        assert [
            ["/item/<id>/detail/<detail_id>", (3.0, None), (3.0, None), 3 / 4, ""],
            ["/other/123/path", (1.0, None), (1.0, None), 1 / 4, ""],
        ] == results

    def test_path_cleaning_filters_with_capture_group_backreference(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        s3 = str(uuid7("2023-12-11"))
        s4 = str(uuid7("2023-12-12"))

        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/item/123/detail/456")]),
                ("p2", [("2023-12-10", s2, "/item/123/detail/789")]),  # same item, different detail
                ("p3", [("2023-12-11", s3, "/item/999/detail/111")]),
                ("p4", [("2023-12-12", s4, "/other/1/path")]),  # Should not match
            ]
        )

        # The alias reuses capture group 1 with re2 `\1` syntax, keeping the item id and dropping the
        # detail segment. This is passed straight to ClickHouse `replaceRegexpAll`, so it guards that
        # the alias is never re-escaped or treated as a literal on its way to the query.
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                {"regex": "\\/item\\/(\\d+)\\/detail\\/\\d+", "alias": "/item/\\1"},
            ],
        ).results

        assert [
            ["/item/123", (2.0, None), (2.0, None), 2 / 4, ""],
            ["/item/999", (1.0, None), (1.0, None), 1 / 4, ""],
            ["/other/1/path", (1.0, None), (1.0, None), 1 / 4, ""],
        ] == results

    def test_path_cleaning_filters_applied_in_order(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-10"))
        s3 = str(uuid7("2023-12-11"))
        s4 = str(uuid7("2023-12-12"))
        s5 = str(uuid7("2023-12-13"))

        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/admin/settings/users")]),  # Should match specific rule first
                ("p2", [("2023-12-10", s2, "/admin/dashboard")]),  # Should match general admin rule
                ("p3", [("2023-12-11", s3, "/user/123/profile")]),  # Should match user rule
                ("p4", [("2023-12-12", s4, "/user/456/settings")]),  # Should match user rule
                ("p5", [("2023-12-13", s5, "/other/path")]),  # Should not match any rule
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            path_cleaning_filters=[
                # More specific rule first - should match /admin/settings/* paths
                {"regex": "\\/admin\\/settings\\/.*", "alias": "/admin/settings/<page>"},
                # More general rule second - should match remaining /admin/* paths
                {"regex": "\\/admin\\/.*", "alias": "/admin/<section>"},
                # Another rule for user paths
                {"regex": "\\/user\\/\\d+\\/.*", "alias": "/user/<id>/<page>"},
            ],
        ).results

        # The actual results show that ALL rules are applied in sequence using the previous rule's result as input
        # That is why the general /admin/.* gets two results and we don't see a `/admin/settings/<page>`
        assert [
            ["/admin/<section>", (2.0, None), (2.0, None), 2 / 5, ""],  # Both admin paths matched this general rule
            ["/user/<id>/<page>", (2.0, None), (2.0, None), 2 / 5, ""],  # Both user paths
            ["/other/path", (1.0, None), (1.0, None), 1 / 5, ""],  # unchanged
        ] == results

    def test_path_cleaning_with_order_field_and_baseline_urls(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))
        s3 = str(uuid7("2023-12-04"))
        s4 = str(uuid7("2023-12-05"))

        self._create_events(
            [
                ("p1", [("2023-12-02", s1, "/item/2197346/detail1/11234")]),
                ("p2", [("2023-12-03", s2, "/item/2206728/list/2668776/baseline")]),
                ("p3", [("2023-12-04", s3, "/item/5555/list/6666/spp/insessionForm/7777")]),
                ("p4", [("2023-12-05", s4, "/item/123")]),
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-06",
            path_cleaning_filters=[
                {
                    "regex": r"/item/(\d+)/list/(\d+)/spp/insessionForm/(\d+)",
                    "alias": "/item/<id>/list/<list_id>/spp/insessionForm/<form>",
                    "order": 0,  # Most specific first
                },
                {"regex": r"/item/(\d+)/detail1/(\d+)", "alias": "/item/<id>/detail1/<consultation>", "order": 1},
                {
                    "regex": r"/item/(\d+)/list/(\d+)",
                    "alias": "/item/<id>/list/<list_id>",
                    "order": 2,  # General list rule - should handle baseline URLs correctly
                },
                {
                    "regex": r"/item/(\d+)",
                    "alias": "/item/<id>",
                    "order": 3,  # Most general last
                },
            ],
        ).results

        expected_results = [
            ["/item/<id>/detail1/<consultation>", (1.0, None), (1.0, None), 1 / 4, ""],
            ["/item/<id>/list/<list_id>/spp/insessionForm/<form>", (1.0, None), (1.0, None), 1 / 4, ""],
            ["/item/<id>/list/<list_id>/baseline", (1.0, None), (1.0, None), 1 / 4, ""],
            ["/item/<id>", (1.0, None), (1.0, None), 1 / 4, ""],
        ]

        assert sorted(results) == sorted(expected_results)

    def test_bounce_rate_one_user(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
        ).results

        assert [
            ["/a", (1, 0), (1, 0), (0, None), 1 / 3, ""],
            ["/b", (1, 0), (1, 0), (None, None), 1 / 3, ""],
            ["/c", (1, 0), (1, 0), (None, None), 1 / 3, ""],
        ] == results

    def test_bounce_rate(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p2",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.9),
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:01", scroll=0.9),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:02", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:03", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p3",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
        ).results

        assert [
            ["/a", (3, 0), (4, 0), (1 / 3, None), 3 / 7, ""],
            ["/b", (2, 0), (2, 0), (None, None), 2 / 7, ""],
            ["/c", (2, 0), (2, 0), (None, None), 2 / 7, ""],
        ] == results

    def test_bounce_rate_with_property(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p2",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.9),
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:01", scroll=0.9),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:02", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:03", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p3",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
            properties=[EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/a")],
        ).results

        assert [
            ["/a", (3, 0), (4, 0), (1 / 3, None), 1, ""],
        ] == results

    def test_bounce_rate_path_cleaning(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a/123", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b/123", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c/123", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
            path_cleaning_filters=[
                {"regex": "\\/a\\/\\d+", "alias": "/a/:id"},
                {"regex": "\\/b\\/\\d+", "alias": "/b/:id"},
                {"regex": "\\/c\\/\\d+", "alias": "/c/:id"},
            ],
        ).results

        assert [
            ["/a/:id", (1, 0), (1, 0), (0, None), 1 / 3, ""],
            ["/b/:id", (1, 0), (1, 0), (None, None), 1 / 3, ""],
            ["/c/:id", (1, 0), (1, 0), (None, None), 1 / 3, ""],
        ] == results

    def test_entry_bounce_rate_one_user(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.INITIAL_PAGE,
            include_bounce_rate=True,
        ).results

        assert [
            ["/a", (1, None), (3, None), (0, None), 1, ""],
        ] == results

    def test_entry_bounce_rate(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p2",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.9),
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:01", scroll=0.9),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:02", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:03", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p3",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.INITIAL_PAGE,
            include_bounce_rate=True,
        ).results

        assert [
            ["/a", (3, None), (8, None), (1 / 3, None), 1, ""],
        ] == results

    def test_entry_bounce_rate_with_property(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p2",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.9),
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:01", scroll=0.9),
                PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:02", scroll=0.2),
                PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:03", scroll=0.9),
            ],
        )
        self._create_pageviews(
            "p3",
            [
                PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", scroll=0.1),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.INITIAL_PAGE,
            include_bounce_rate=True,
            properties=[EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/a")],
        ).results

        assert [
            ["/a", (3, None), (4, None), (1 / 3, None), 3 / 3, ""],
        ] == results

    def test_entry_bounce_rate_path_cleaning(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/a/123", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/b/123", timestamp="2023-12-02T12:00:01", scroll=0.2),
                PageViewProperties(pathname="/c/123", timestamp="2023-12-02T12:00:02", scroll=0.9),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.INITIAL_PAGE,
            include_bounce_rate=True,
            path_cleaning_filters=[
                {"regex": "\\/a\\/\\d+", "alias": "/a/:id"},
                {"regex": "\\/b\\/\\d+", "alias": "/b/:id"},
                {"regex": "\\/c\\/\\d+", "alias": "/c/:id"},
            ],
        ).results

        assert [
            ["/a/:id", (1, None), (3, None), (0, None), 1, ""],
        ] == results

    def test_source_medium_campaign(self):
        d1 = "d1"
        s1 = str(uuid7("2024-06-26"))

        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={
                "name": d1,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-06-26",
            properties={"$session_id": s1, "utm_source": "google", "$referring_domain": "google.com"},
        )

        d2 = "d2"
        s2 = str(uuid7("2024-06-26"))
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d2],
            properties={
                "name": d2,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-06-26",
            properties={"$session_id": s2, "$referring_domain": "news.ycombinator.com", "utm_medium": "referral"},
        )

        results = self._run_web_stats_table_query(
            "all",
            "2024-06-27",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE_MEDIUM_CAMPAIGN,
        ).results

        assert [
            ["google / (none) / (none)", (1, None), (1, None), 1 / 2, ""],
            ["referrer:news.ycombinator.com / referral / (none)", (1, None), (1, None), 1 / 2, ""],
        ] == results

    def test_null_in_utm_tags(self):
        d1 = "d1"
        s1 = str(uuid7("2024-06-26"))

        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={
                "name": d1,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-06-26",
            properties={"$session_id": s1, "utm_source": "google"},
        )

        d2 = "d2"
        s2 = str(uuid7("2024-06-26"))
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d2],
            properties={
                "name": d2,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-06-26",
            properties={
                "$session_id": s2,
            },
        )

        results = self._run_web_stats_table_query(
            "all",
            "2024-06-27",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE,
        ).results

        assert [["google", (1, None), (1, None), 1 / 2, ""], [None, (1, None), (1, None), 1 / 2, ""]] == results

    def _seed_first_pageview_session(self, properties, distinct_id="d1", day="2024-06-26"):
        session_id = str(uuid7(day))
        _create_person(team_id=self.team.pk, distinct_ids=[distinct_id], properties={"name": distinct_id})
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=distinct_id,
            timestamp=f"{day}T10:00:00",
            properties={"$session_id": session_id, **properties},
        )
        return session_id

    def _breakdown_values(self, breakdown):
        return [row[0] for row in self._run_web_stats_table_query("all", "2024-06-27", breakdown_by=breakdown).results]

    def test_first_pageview_attribution_ignores_non_pageview_first_event(self):
        self._seed_ssr_poisoned_session()

        assert self._breakdown_values(WebStatsBreakdown.INITIAL_UTM_SOURCE) == [None]
        assert self._breakdown_values(WebStatsBreakdown.INITIAL_CHANNEL_TYPE) == ["Direct"]

        assert self._breakdown_values(WebStatsBreakdown.FIRST_PAGEVIEW_UTM_SOURCE) == ["google"]
        assert self._breakdown_values(WebStatsBreakdown.FIRST_PAGEVIEW_CHANNEL_TYPE) == ["Paid Search"]

    @parameterized.expand(
        [
            ("referral_unknown_domain", {"$referring_domain": "someblog.example"}, "Referral"),
            ("gad_source_only", {"$referring_domain": "$direct", "gad_source": "1"}, "Paid Search"),
            ("bare_direct", {"$referring_domain": "$direct"}, "Direct"),
        ]
    )
    def test_first_pageview_channel_type_buckets(self, _name, properties, expected):
        # These buckets all depend on the IS [NOT] NULL branches of the channel
        # type expression, which silently die (print as comparisons against a
        # NULL literal) if the argMin aggregate leaks into the comparisons.
        self._seed_first_pageview_session(properties)

        assert self._breakdown_values(WebStatsBreakdown.FIRST_PAGEVIEW_CHANNEL_TYPE) == [expected]

    def test_first_pageview_attribution_ignores_conversion_goal_events(self):
        d1, day = "d1", "2024-06-26"
        s1 = str(uuid7(day))
        _create_person(team_id=self.team.pk, distinct_ids=[d1], properties={"name": d1})
        _create_event(
            team=self.team,
            event="custom_event",
            distinct_id=d1,
            timestamp=f"{day}T10:00:00",
            properties={"$session_id": s1, "$referring_domain": "$direct"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp=f"{day}T10:00:05",
            properties={"$session_id": s1, "utm_source": "google"},
        )

        response = self._run_web_stats_table_query(
            "all",
            "2024-06-27",
            breakdown_by=WebStatsBreakdown.FIRST_PAGEVIEW_UTM_SOURCE,
            custom_event="custom_event",
        )

        # The conversion event precedes the first pageview (the SSR pattern this
        # feature fixes) but must not win the attribution argMin — while still
        # being counted as a conversion.
        assert [["google", (1, None), (1, None), (1, None), (1, None), 1, ""]] == response.results

    def test_first_pageview_attribution_excludes_sessionless_events(self):
        self._seed_first_pageview_session({"utm_source": "google"})
        _create_person(team_id=self.team.pk, distinct_ids=["d2"], properties={"name": "d2"})
        for second in range(2):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id="d2",
                timestamp=f"2024-06-26T11:00:0{second}",
                properties={"utm_source": "facebook"},
            )

        # Events without a session id can't be attributed to a session's first
        # pageview and must not collapse into a merged catch-all group.
        assert self._breakdown_values(WebStatsBreakdown.FIRST_PAGEVIEW_UTM_SOURCE) == ["google"]

    def test_first_pageview_attribution_anchors_all_properties_to_one_event(self):
        d1, day = "d1", "2024-06-26"
        s1 = str(uuid7(day))
        _create_person(team_id=self.team.pk, distinct_ids=[d1], properties={"name": d1})
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp=f"{day}T10:00:00",
            properties={"$session_id": s1, "$referring_domain": "someblog.example"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp=f"{day}T10:00:10",
            properties={
                "$session_id": s1,
                "$referring_domain": "someblog.example",
                "gclid": "abc",
                "utm_source": "google",
            },
        )

        # Every property must come from the first pageview alone: the later
        # gclid/utm_source must not stitch a paid channel onto referral traffic.
        assert self._breakdown_values(WebStatsBreakdown.FIRST_PAGEVIEW_CHANNEL_TYPE) == ["Referral"]
        assert self._breakdown_values(WebStatsBreakdown.FIRST_PAGEVIEW_UTM_SOURCE) == [None]

    def test_first_pageview_attribution_flag_flips_initial_breakdowns(self):
        self._seed_ssr_poisoned_session()

        assert self._breakdown_values(WebStatsBreakdown.INITIAL_UTM_SOURCE) == [None]
        assert self._breakdown_values(WebStatsBreakdown.INITIAL_CHANNEL_TYPE) == ["Direct"]

        with self._patch_first_pageview_flag():
            assert self._breakdown_values(WebStatsBreakdown.INITIAL_UTM_SOURCE) == ["google"]
            assert self._breakdown_values(WebStatsBreakdown.INITIAL_CHANNEL_TYPE) == ["Paid Search"]

    def test_first_pageview_attribution_flag_changes_cache_key(self):
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2024-06-01", date_to="2024-06-30"),
            properties=[],
            breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
        )

        def cache_key(flag_on):
            with self._patch_first_pageview_flag(enabled=flag_on):
                return WebStatsTableQueryRunner(team=self.team, query=query).get_cache_key()

        def runtime_hash(flag_on):
            with self._patch_first_pageview_flag(enabled=flag_on):
                return WebStatsTableQueryRunner(team=self.team, query=query).get_query_identity().runtime_hash

        assert cache_key(flag_on=False) != cache_key(flag_on=True)
        assert runtime_hash(flag_on=False) != runtime_hash(flag_on=True)

    def test_first_pageview_attribution_bypasses_lazy_precompute(self):
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2024-06-01", date_to="2024-06-30"),
            properties=[],
            breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
        )

        def lazy_eligible(flag_on):
            with (
                patch(
                    "products.web_analytics.backend.hogql_queries.web_stats_lazy_precompute._can_use_lazy_precompute_shared",
                    return_value=True,
                ),
                self._patch_first_pageview_flag(enabled=flag_on),
            ):
                return can_use_lazy_precompute(WebStatsTableQueryRunner(team=self.team, query=query))

        assert lazy_eligible(flag_on=False) is True
        assert lazy_eligible(flag_on=True) is False

    @parameterized.expand(
        [
            ("channel_type", "$channel_type", WebStatsBreakdown.INITIAL_CHANNEL_TYPE, "Paid Search"),
            ("utm_source", "$entry_utm_source", WebStatsBreakdown.INITIAL_UTM_SOURCE, "google"),
            ("referring_domain", "$entry_referring_domain", WebStatsBreakdown.INITIAL_REFERRING_DOMAIN, "google.com"),
        ]
    )
    def test_first_pageview_attribution_rewrites_drill_down_filters(self, _name, property_key, breakdown, row_value):
        # Clicking a breakdown row filters on the stored session property, which
        # still carries the poisoned entry attribution, so the tile only returns
        # the clicked row when the filter is rewritten too.
        self._seed_ssr_poisoned_session()

        def drilled_down_values(flag_on):
            with self._patch_first_pageview_flag(enabled=flag_on):
                return [
                    row[0]
                    for row in self._run_web_stats_table_query(
                        "all",
                        "2024-06-27",
                        breakdown_by=breakdown,
                        properties=[
                            SessionPropertyFilter(key=property_key, value=row_value, operator=PropertyOperator.EXACT)
                        ],
                    ).results
                ]

        assert drilled_down_values(flag_on=True) == [row_value]
        assert drilled_down_values(flag_on=False) == []

    @parameterized.expand(
        [
            (
                "multi_value_exact",
                ["paid", "cpc", "ppc", "paidsearch", "paidSocial", "paid_social"],
                PropertyOperator.EXACT,
                ["cpc"],
            ),
            ("multi_value_exact_matching_both", ["cpc", "email"], PropertyOperator.EXACT, ["cpc", "email"]),
            ("single_element_list", ["cpc"], PropertyOperator.EXACT, ["cpc"]),
            ("empty_list", [], PropertyOperator.EXACT, ["cpc", "email"]),
            ("multi_value_is_not", ["cpc", "paid"], PropertyOperator.IS_NOT, ["email"]),
        ]
    )
    def test_first_pageview_attribution_rewrites_list_valued_filters(self, _name, filter_value, operator, expected):
        self._seed_ssr_poisoned_session()
        self._seed_first_pageview_session({"utm_medium": "email"}, distinct_id="d2")

        with self._patch_first_pageview_flag(enabled=True):
            results = self._run_web_stats_table_query(
                "all",
                "2024-06-27",
                breakdown_by=WebStatsBreakdown.INITIAL_UTM_MEDIUM,
                properties=[SessionPropertyFilter(key="$entry_utm_medium", value=filter_value, operator=operator)],
            ).results

        assert sorted(row[0] for row in results) == expected

    @parameterized.expand([("bounce_rate", False), ("bounce_rate_and_avg_time", True)])
    @skip_clickhouse_query_snapshots
    def test_first_pageview_attribution_rewrites_drill_down_on_paths_tile(self, _name, include_avg_time_on_page):
        # The Paths tile splits user filters across three separate events scans
        # instead of the single `all_properties` clause the Sources tiles use, so
        # it needs the rewrite wired into each of them.
        self._seed_ssr_poisoned_session()

        def drilled_down_paths(flag_on):
            with self._patch_first_pageview_flag(enabled=flag_on):
                return self._run_web_stats_table_query(
                    "all",
                    "2024-06-27",
                    breakdown_by=WebStatsBreakdown.PAGE,
                    include_bounce_rate=True,
                    include_avg_time_on_page=include_avg_time_on_page,
                    properties=[
                        SessionPropertyFilter(key="$channel_type", value="Paid Search", operator=PropertyOperator.EXACT)
                    ],
                ).results

        expected = (
            [["/landing", (1, 0), (1, 0), (0.0, 0.0), (0.0, 0.0), 1.0, ""]]
            if include_avg_time_on_page
            else [["/landing", (1, 0), (1, 0), (None, None), 1.0, ""]]
        )
        assert drilled_down_paths(flag_on=True) == expected
        assert drilled_down_paths(flag_on=False) == []

    def test_first_pageview_attribution_filter_changes_cache_key(self):
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2024-06-01", date_to="2024-06-30"),
            properties=[
                SessionPropertyFilter(key="$channel_type", value="Paid Search", operator=PropertyOperator.EXACT)
            ],
            breakdownBy=WebStatsBreakdown.PAGE,
        )

        def cache_key(flag_on):
            with self._patch_first_pageview_flag(enabled=flag_on):
                return WebStatsTableQueryRunner(team=self.team, query=query).get_cache_key()

        assert cache_key(flag_on=False) != cache_key(flag_on=True)

    def test_first_pageview_attribution_filter_bypasses_preaggregated_tables(self):
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2024-06-01", date_to="2024-06-30"),
            properties=[
                SessionPropertyFilter(key="$channel_type", value="Paid Search", operator=PropertyOperator.EXACT)
            ],
            breakdownBy=WebStatsBreakdown.PAGE,
        )

        def preagg_eligible(flag_on):
            with self._patch_first_pageview_flag(enabled=flag_on):
                runner = WebStatsTableQueryRunner(team=self.team, query=query)
                return runner.preaggregated_query_builder.can_use_preaggregated_tables()

        assert preagg_eligible(flag_on=False) is True
        assert preagg_eligible(flag_on=True) is False

    def test_is_not_set_filter(self):
        d1 = "d1"
        s1 = str(uuid7("2024-06-26"))

        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={
                "name": d1,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-06-26",
            properties={"$session_id": s1, "utm_source": "google"},
        )

        d2 = "d2"
        s2 = str(uuid7("2024-06-26"))
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d2],
            properties={
                "name": d2,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-06-26",
            properties={
                "$session_id": s2,
            },
        )

        results = self._run_web_stats_table_query(
            "all",
            "2024-06-27",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE,
            properties=[EventPropertyFilter(key="utm_source", operator=PropertyOperator.IS_NOT_SET)],
        ).results

        assert [[None, (1, None), (1, None), 1, ""]] == results

    def test_same_user_multiple_sessions(self):
        d1 = "d1"
        s1 = str(uuid7("2024-07-30"))
        s2 = str(uuid7("2024-07-30"))
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={
                "name": d1,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"$session_id": s1, "utm_source": "google", "$pathname": "/path"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"$session_id": s2, "utm_source": "google", "$pathname": "/path"},
        )

        # Try this with a query that uses session properties
        results_session = self._run_web_stats_table_query(
            "all",
            "2024-07-31",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE,
        ).results
        assert [["google", (1, None), (2, None), 1, ""]] == results_session

        # Try this with a query that uses event properties
        results_event = self._run_web_stats_table_query(
            "all",
            "2024-07-31",
            breakdown_by=WebStatsBreakdown.PAGE,
        ).results
        assert [["/path", (1, None), (2, None), 1, ""]] == results_event

        # Try this with a query using the bounce rate
        results_event = self._run_web_stats_table_query(
            "all", "2024-07-31", breakdown_by=WebStatsBreakdown.PAGE, include_bounce_rate=True
        ).results
        assert [["/path", (1, 0), (2, 0), (None, None), 1, ""]] == results_event

    def test_no_session_id(self):
        d1 = "d1"
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={
                "name": d1,
            },
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"utm_source": "google", "$pathname": "/path"},
        )

        # Don't show session property breakdowns type of sessions with no session id
        results = self._run_web_stats_table_query(
            "all",
            "2024-07-31",
            breakdown_by=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
        ).results
        assert [] == results
        results = self._run_web_stats_table_query(
            "all",
            "2024-07-31",
            breakdown_by=WebStatsBreakdown.INITIAL_PAGE,
        ).results
        assert [] == results

        # Show event property breakdowns of page view events even without session id
        results = self._run_web_stats_table_query(
            "all",
            "2024-07-31",
            breakdown_by=WebStatsBreakdown.PAGE,
        ).results

        assert [["/path", (1, None), (1, None), 1, ""]] == results

    def test_cohort_test_filters(self):
        d1 = "d1"
        s1 = str(uuid7("2024-07-30"))
        d2 = "d2"
        s2 = str(uuid7("2024-07-30"))
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={"name": d1, "email": "test@example.com"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"$session_id": s1, "$pathname": "/path1"},
        )
        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d2],
            properties={"name": d2, "email": "d2@hedgebox.net"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-07-30",
            properties={"$session_id": s2, "$pathname": "/path2"},
        )

        real_users_cohort = Cohort.objects.create(
            team=self.team,
            name="Real persons",
            description="People who don't belong to the Hedgebox team.",
            groups=[
                {
                    "properties": [
                        {
                            "key": "email",
                            "type": "person",
                            "value": "@hedgebox.net$",
                            "operator": "not_regex",
                        }
                    ]
                }
            ],
        )
        self.team.test_account_filters = [{"key": "id", "type": "cohort", "value": real_users_cohort.pk}]

        flush_persons_and_events()
        real_users_cohort.calculate_people_ch(pending_version=0)

        # Test that the cohort filter works
        results = self._run_web_stats_table_query(
            "all",
            None,
            filter_test_accounts=True,
            breakdown_by=WebStatsBreakdown.PAGE,
        ).results

        assert results == [["/path1", (1, None), (1, None), 1, ""]]

    def test_language_filter(self):
        d1, s1 = "d1", str(uuid7("2024-07-30"))
        d2, s2 = "d2", str(uuid7("2024-07-30"))

        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d1],
            properties={"name": d1, "email": "test@example.com"},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"$session_id": s1, "$pathname": "/path1", "$browser_language": "en-US"},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"$session_id": s1, "$pathname": "/path2", "$browser_language": "en-US"},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d1,
            timestamp="2024-07-30",
            properties={"$session_id": s1, "$pathname": "/path3", "$browser_language": "en-GB"},
        )

        _create_person(
            team_id=self.team.pk,
            distinct_ids=[d2],
            properties={"name": d2, "email": "d2@hedgebox.net"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-07-30",
            properties={"$session_id": s2, "$pathname": "/path2", "$browser_language": "pt-BR"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-07-30",
            properties={"$session_id": s2, "$pathname": "/path3", "$browser_language": "pt-BR"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=d2,
            timestamp="2024-07-30",
            properties={"$session_id": s2, "$pathname": "/path4", "$browser_language": "nl"},
        )

        flush_persons_and_events()

        results = self._run_web_stats_table_query(
            "all",
            None,
            breakdown_by=WebStatsBreakdown.LANGUAGE,
            filter_test_accounts=True,
        ).results

        # We can't assert on this directly because we're using topK and that's probabilistic
        # which is causing this to be flaky (en-GB happens sometimes),
        # we'll instead assert on a reduced form where we're
        # not counting the country, but only the locale
        # assert results == [["en-US", (1, 0), (3, 0)], ["pt-BR", (1, 0), (2, 0)], ["nl-", (1, 0), (1, 0)]]

        country_results = [result[0].split("-")[0] for result in results]
        assert country_results == ["en", "pt", "nl"]

    def test_timezone_filter_general(self):
        before_date = "2024-07-14"
        after_date = "2024-07-16"

        for idx, (timezone_offset, before_session_id, after_session_id) in enumerate(
            [
                (0, str(uuid7(before_date)), str(uuid7(after_date))),  # UTC
                (-330, str(uuid7(before_date)), str(uuid7(after_date))),  # Calcutta UTC+5:30
                (240, str(uuid7(before_date)), str(uuid7(after_date))),  # New York UTC-4
                (180, str(uuid7(before_date)), str(uuid7(after_date))),  # Brasilia UTC-3
            ]
        ):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[timezone_offset],
                properties={"name": before_session_id, "email": f"{timezone_offset}@example.com"},
            )

            # Always one event in the before_date
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=timezone_offset,
                timestamp=before_date,
                properties={
                    "$session_id": before_session_id,
                    "$pathname": f"/path/landing",
                    "$timezone_offset": timezone_offset,
                },
            )

            # Several events in the actual range
            for i in range(idx + 1):
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=timezone_offset,
                    timestamp=after_date,
                    properties={
                        "$session_id": after_session_id,
                        "$pathname": f"/path{i}",
                        "$timezone_offset": timezone_offset,
                    },
                )

        results = self._run_web_stats_table_query(
            "2024-07-15",  # Period is since July first, we create some events before that date, and some after
            None,
            breakdown_by=WebStatsBreakdown.TIMEZONE,
        ).results

        # Brasilia UTC-3, New York UTC-4, Calcutta UTC+5:30, UTC
        assert results == [
            [-3, (1, None), (4, None), 1 / 4, ""],
            [-4, (1, None), (3, None), 1 / 4, ""],
            [5.5, (1, None), (2, None), 1 / 4, ""],
            [0, (1, None), (1, None), 1 / 4, ""],
        ]

    def test_timezone_filter_with_invalid_timezone_offset(self):
        date = "2024-07-30"

        for idx, (distinct_id, session_id) in enumerate(
            [
                (None, str(uuid7(date))),
                ("Timezone_not_exists", str(uuid7(date))),
                ("", str(uuid7(date))),
            ]
        ):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=[str(distinct_id)],
                properties={"name": session_id, "email": f"{distinct_id}@example.com"},
            )

            for i in range(idx + 1):
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=str(distinct_id),
                    timestamp=date,
                    properties={"$session_id": session_id, "$pathname": f"/path{i}", "$timezone_offset": distinct_id},
                )

            results = self._run_web_stats_table_query(
                "all",
                None,
                breakdown_by=WebStatsBreakdown.TIMEZONE,
            ).results

            # Invalid timezone offsets collapse to a single NULL row instead of being dropped,
            # so totals stay consistent with the overview tile (the frontend renders this as
            # "(not set)").
            assert len(results) == 1
            assert results[0][0] is None
            assert results[0][1][0] == idx + 1  # visitors == number of distinct persons seen so far
            assert results[0][2][0] == sum(range(idx + 2))  # views == cumulative pageview count

    def test_conversion_goal_no_conversions(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "https://www.example.com/foo")]),
            ]
        )

        action = create_action(
            team=self.team,
            name="Visited Bar",
            steps_json=[{"event": "$pageview", "url": "https://www.example.com/bar", "url_matching": "regex"}],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01", "2023-12-03", breakdown_by=WebStatsBreakdown.PAGE, action=action
        )

        self.assertEqual(
            [["https://www.example.com/foo", (1, None), (0, None), (0, None), (0, None), nan_value, ""]],
            response.results,
        )
        assert [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.total_conversions",
            "context.columns.unique_conversions",
            "context.columns.conversion_rate",
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ] == response.columns

    def test_conversion_goal_one_pageview_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "https://www.example.com/foo")]),
            ]
        )

        action = create_action(
            team=self.team,
            name="Visited Foo",
            steps_json=[
                {
                    "event": "$pageview",
                    "url": "https://www.example.com/foo",
                    "url_matching": "regex",
                }
            ],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01", "2023-12-03", breakdown_by=WebStatsBreakdown.PAGE, action=action
        )

        response = self._run_web_stats_table_query(
            "2023-12-01", "2023-12-03", breakdown_by=WebStatsBreakdown.PAGE, action=action
        )

        assert [["https://www.example.com/foo", (1, None), (1, None), (1, None), (1, None), 1, ""]] == response.results
        assert [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.total_conversions",
            "context.columns.unique_conversions",
            "context.columns.conversion_rate",
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ] == response.columns

    def test_conversion_goal_one_custom_event_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "https://www.example.com/foo")]),
            ],
            event="custom_event",
        )

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE,  # Allow the breakdown value to be non-null
            custom_event="custom_event",
        )

        assert [[None, (1, None), (1, None), (1, None), (1, None), 1, ""]] == response.results
        assert [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.total_conversions",
            "context.columns.unique_conversions",
            "context.columns.conversion_rate",
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ] == response.columns

    def test_conversion_goal_one_custom_action_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1)]),
            ],
            event="custom_event",
        )

        action = create_action(
            team=self.team,
            name="Did Custom Event",
            steps_json=[
                {
                    "event": "custom_event",
                }
            ],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE,  # Allow the breakdown value to be non-null
            action=action,
        )

        assert [[None, (1, None), (1, None), (1, None), (1, None), 1, ""]] == response.results
        assert [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.total_conversions",
            "context.columns.unique_conversions",
            "context.columns.conversion_rate",
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ] == response.columns

    def test_conversion_goal_one_autocapture_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1, [Element(nth_of_type=1, nth_child=0, tag_name="button", text="Pay $10")])]),
            ],
            event="$autocapture",
        )

        action = create_action(
            team=self.team,
            name="Paid $10",
            steps_json=[
                {
                    "event": "$autocapture",
                    "tag_name": "button",
                    "text": "Pay $10",
                }
            ],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.INITIAL_UTM_SOURCE,  # Allow the breakdown value to be non-null
            action=action,
        )

        assert [[None, (1, None), (1, None), (1, None), (1, None), 1, ""]] == response.results
        assert [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.total_conversions",
            "context.columns.unique_conversions",
            "context.columns.conversion_rate",
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ] == response.columns

    def test_conversion_rate(self):
        s1 = str(uuid7("2023-12-01"))
        s2 = str(uuid7("2023-12-01"))
        s3 = str(uuid7("2023-12-01"))

        self._create_events(
            [
                (
                    "p1",
                    [
                        ("2023-12-01", s1, "https://www.example.com/foo"),
                        ("2023-12-01", s1, "https://www.example.com/foo"),
                    ],
                ),
                (
                    "p2",
                    [
                        ("2023-12-01", s2, "https://www.example.com/foo"),
                        ("2023-12-01", s2, "https://www.example.com/bar"),
                    ],
                ),
                ("p3", [("2023-12-01", s3, "https://www.example.com/bar")]),
            ]
        )

        action = create_action(
            team=self.team,
            name="Visited Foo",
            steps_json=[
                {
                    "event": "$pageview",
                    "url": "https://www.example.com/foo",
                    "url_matching": "regex",
                }
            ],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01", "2023-12-03", breakdown_by=WebStatsBreakdown.PAGE, action=action
        )

        assert [
            ["https://www.example.com/foo", (2, None), (3, None), (2, None), (1, None), 2 / 2, ""],
            ["https://www.example.com/bar", (2, None), (0, None), (0, None), (0, None), 0 / 2, ""],
        ] == response.results
        assert [
            "context.columns.breakdown_value",
            "context.columns.visitors",
            "context.columns.total_conversions",
            "context.columns.unique_conversions",
            "context.columns.conversion_rate",
            "context.columns.ui_fill_fraction",
            "context.columns.cross_sell",
        ] == response.columns

    def test_bounce_rate_with_multiple_pathname_filters(self):
        self._create_pageviews(
            "user1",
            [
                PageViewProperties(
                    pathname="/onboarding/portfolio-selection", timestamp="2023-12-02T12:00:00", scroll=0.5
                ),
                PageViewProperties(pathname="/", timestamp="2023-12-02T12:00:30", scroll=0.3),
            ],
        )

        self._create_pageviews(
            "user2",
            [
                PageViewProperties(pathname="/", timestamp="2023-12-02T12:00:00", scroll=0.1),
            ],
        )

        self._create_pageviews(
            "user3",
            [
                PageViewProperties(
                    pathname="/onboarding/portfolio-selection", timestamp="2023-12-02T12:00:00", scroll=0.1
                ),
            ],
        )

        self._create_pageviews(
            "user4",
            [
                PageViewProperties(pathname="/onboarding/goals", timestamp="2023-12-02T12:00:30", scroll=0.8),
                PageViewProperties(pathname="/onboarding/funding", timestamp="2023-12-02T12:01:00", scroll=0.9),
            ],
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
            properties=[
                EventPropertyFilter(
                    key="$pathname", operator=PropertyOperator.EXACT, value=["/onboarding/portfolio-selection", "/"]
                ),
            ],
        ).results

        assert len(results) == 2

        portfolio_row = next((row for row in results if row[0] == "/onboarding/portfolio-selection"), None)
        home_row = next((row for row in results if row[0] == "/"), None)

        assert portfolio_row is not None
        assert home_row is not None

        assert portfolio_row[3][0] == 0.5  # 50% bounce rate (1 of 2 sessions bounced)
        assert home_row[3][0] == 1.0  # 100% bounce rate (1 of 1 sessions bounced)

    def test_sorting_by_visitors(self):
        s1 = str(uuid7("2023-12-01"))
        s2 = str(uuid7("2023-12-01"))
        s3 = str(uuid7("2023-12-01"))

        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "/path1")]),
                ("p2", [("2023-12-01", s2, "/path1"), ("2023-12-01", s2, "/path2")]),
                ("p3", [("2023-12-01", s3, "/path1"), ("2023-12-01", s3, "/path2"), ("2023-12-01", s3, "/path3")]),
            ]
        )

        # Test ascending order
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.VISITORS, WebAnalyticsOrderByDirection.ASC),
        ).results

        assert [row[0] for row in results] == ["/path3", "/path2", "/path1"]

        # Test descending order
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.VISITORS, WebAnalyticsOrderByDirection.DESC),
        ).results

        assert [row[0] for row in results] == ["/path1", "/path2", "/path3"]

    def test_sorting_by_views(self):
        s1 = str(uuid7("2023-12-01"))
        s2 = str(uuid7("2023-12-01"))
        s3 = str(uuid7("2023-12-01"))

        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "/path1")]),
                ("p2", [("2023-12-01", s2, "/path2"), ("2023-12-01", s2, "/path2")]),
                ("p3", [("2023-12-01", s3, "/path3"), ("2023-12-01", s3, "/path3"), ("2023-12-01", s3, "/path3")]),
            ]
        )

        # Test ascending order
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.VIEWS, WebAnalyticsOrderByDirection.ASC),
        ).results

        assert [row[0] for row in results] == ["/path1", "/path2", "/path3"]

        # Test descending order
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.VIEWS, WebAnalyticsOrderByDirection.DESC),
        ).results

        assert [row[0] for row in results] == ["/path3", "/path2", "/path1"]

    def test_sorting_by_bounce_rate(self):
        self._create_pageviews(
            "p1",
            [
                PageViewProperties(pathname="/path1", timestamp="2023-12-02T12:00:00", scroll=0.1),  # Bounce
            ],
        )
        self._create_pageviews(
            "p2",
            [
                PageViewProperties(pathname="/path2", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/path2", timestamp="2023-12-02T12:00:01", scroll=0.2),  # No bounce
            ],
        )
        self._create_pageviews(
            "p3",
            [
                PageViewProperties(pathname="/path3", timestamp="2023-12-02T12:00:00", scroll=0.1),
                PageViewProperties(pathname="/path3", timestamp="2023-12-02T12:00:01", scroll=0.1),
                PageViewProperties(pathname="/path3", timestamp="2023-12-02T12:00:02", scroll=0.2),  # No bounce
            ],
        )

        # Test ascending order
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
            orderBy=(WebAnalyticsOrderByFields.BOUNCE_RATE, WebAnalyticsOrderByDirection.ASC),
        ).results

        assert [row[0] for row in results] == ["/path2", "/path3", "/path1"]

        # Test descending order
        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_bounce_rate=True,
            orderBy=(WebAnalyticsOrderByFields.BOUNCE_RATE, WebAnalyticsOrderByDirection.DESC),
        ).results

        assert [row[0] for row in results] == ["/path1", "/path3", "/path2"]

    def test_sorting_by_total_conversions(self):
        s1 = str(uuid7("2023-12-01"))
        s2 = str(uuid7("2023-12-01"))
        s3 = str(uuid7("2023-12-01"))

        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "/foo"), ("2023-12-01", s1, "/foo")]),
                ("p2", [("2023-12-01", s2, "/foo"), ("2023-12-01", s2, "/bar")]),
                ("p3", [("2023-12-01", s3, "/bar")]),
            ]
        )

        action = create_action(
            team=self.team,
            name="Visited Foo",
            steps_json=[{"event": "$pageview", "url": "/foo", "url_matching": "regex"}],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.TOTAL_CONVERSIONS, WebAnalyticsOrderByDirection.ASC),
            action=action,
        )

        assert [row[0] for row in response.results] == ["/bar", "/foo"]

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.TOTAL_CONVERSIONS, WebAnalyticsOrderByDirection.DESC),
            action=action,
        )

        assert [row[0] for row in response.results] == ["/foo", "/bar"]

    def test_sorting_by_conversion_rate(self):
        s1 = str(uuid7("2023-12-01"))
        s2 = str(uuid7("2023-12-01"))
        s3 = str(uuid7("2023-12-01"))

        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "/foo"), ("2023-12-01", s1, "/foo")]),
                ("p2", [("2023-12-01", s2, "/foo"), ("2023-12-01", s2, "/bar")]),
                ("p3", [("2023-12-01", s3, "/bar")]),
            ]
        )

        action = create_action(
            team=self.team,
            name="Visited Foo",
            steps_json=[{"event": "$pageview", "url": "/foo", "url_matching": "regex"}],
        )

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.CONVERSION_RATE, WebAnalyticsOrderByDirection.ASC),
            action=action,
        )

        assert [row[0] for row in response.results] == ["/bar", "/foo"]

        response = self._run_web_stats_table_query(
            "2023-12-01",
            "2023-12-03",
            breakdown_by=WebStatsBreakdown.PAGE,
            orderBy=(WebAnalyticsOrderByFields.CONVERSION_RATE, WebAnalyticsOrderByDirection.DESC),
            action=action,
        )

        assert [row[0] for row in response.results] == ["/foo", "/bar"]

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_can_use_preaggregated_tables_with_channel_type_filter(self):
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            breakdownBy=WebStatsBreakdown.DEVICE_TYPE,
            properties=[SessionPropertyFilter(key="$channel_type", value="Direct", operator="exact", type="session")],
        )
        runner = WebStatsTableQueryRunner(team=self.team, query=query)
        pre_agg_builder = runner.preaggregated_query_builder
        assert pre_agg_builder.can_use_preaggregated_tables()

    def test_avg_time_on_page_one_user(self):
        page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=10),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:10", duration=5),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:20", duration=30),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:30", duration=60),
        ]

        self._create_pageviews("p1", page_views)

        stats = self._calculate_pageview_statistics([page_views])

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_avg_time_on_page=True,
        ).results

        self.assertEqual(
            [
                [
                    "/a",  # breakdown (page / path)
                    (stats["/a"]["user_count"], 0),  # (visitors_this_month, visitors_last_month)
                    (stats["/a"]["view_count"], 0),  # (views_this_month, views_last_month)
                    (stats["/a"]["p90_duration"], 0),  # (p90_time_on_page_this_month, p90_time_on_page_last_month)
                    (0, 0),
                    1 / len(results),  # ui fill fraction
                    "",
                ],
            ],
            results,
        )

    def test_avg_time_on_page_multiple_users(self):
        p1_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=30),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:10", duration=20),
        ]

        p2_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:20", duration=60),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:30", duration=40),
        ]

        p3_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:40", duration=10),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:50", duration=15),
        ]

        self._create_pageviews("p1", p1_page_views)
        self._create_pageviews("p2", p2_page_views)
        self._create_pageviews("p3", p3_page_views)

        stats = self._calculate_pageview_statistics([p1_page_views, p2_page_views, p3_page_views])

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_avg_time_on_page=True,
        ).results

        self.assertEqual(
            [
                [
                    "/a",
                    (stats["/a"]["user_count"], 0),
                    (stats["/a"]["view_count"], 0),
                    (stats["/a"]["p90_duration"], 0),
                    (0, 0),
                    1 / len(results),
                    "",
                ],
            ],
            results,
        )

    def test_avg_time_on_multiple_routes_and_users(self):
        p1_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=30),
            PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:30", duration=20),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:50", duration=3),
        ]

        p2_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:30", duration=10),
            PageViewProperties(pathname="/c", timestamp="2023-12-02T12:00:40", duration=40),
        ]

        p3_page_views = [
            PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:50", duration=10),
            PageViewProperties(pathname="/c", timestamp="2023-12-02T12:01:00", duration=15),
        ]

        p4_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=40),
            PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:40", duration=25),
            PageViewProperties(pathname="/c", timestamp="2023-12-02T12:01:50", duration=13),
        ]

        self._create_pageviews("p1", p1_page_views)
        self._create_pageviews("p2", p2_page_views)
        self._create_pageviews("p3", p3_page_views)
        self._create_pageviews("p4", p4_page_views)

        stats = self._calculate_pageview_statistics([p1_page_views, p2_page_views, p3_page_views, p4_page_views])

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_avg_time_on_page=True,
        ).results

        self.assertEqual(
            [
                [
                    "/a",
                    (stats["/a"]["user_count"], 0),
                    (stats["/a"]["view_count"], 0),
                    (stats["/a"]["p90_duration"], 0),
                    (0, 0),
                    1 / len(results),
                    "",
                ],
                [
                    "/b",
                    (stats["/a"]["user_count"], 0),
                    (stats["/b"]["view_count"], 0),
                    (stats["/b"]["p90_duration"], 0),
                    (0, 0),
                    1 / len(results),
                    "",
                ],
                [
                    "/c",
                    (stats["/a"]["user_count"], 0),
                    (stats["/c"]["view_count"], 0),
                    (stats["/c"]["p90_duration"], 0),
                    (0, 0),
                    1 / len(results),
                    "",
                ],
            ],
            results,
        )

    def test_avg_time_can_compare(self):
        m1_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-03", duration=30),
        ]

        m2_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-13", duration=120),
        ]

        self._create_pageviews("p1", m1_page_views)
        self._create_pageviews("p2", m2_page_views)

        m1_stats = self._calculate_pageview_statistics([m1_page_views])
        m2_stats = self._calculate_pageview_statistics([m2_page_views])

        results = self._run_web_stats_table_query(
            "2023-12-06",
            "2023-12-13",
            breakdown_by=WebStatsBreakdown.PAGE,
            compare_filter=CompareFilter(compare=True),
            include_avg_time_on_page=True,
        ).results

        self.assertEqual(
            [
                [
                    "/a",
                    (m2_stats["/a"]["user_count"], m1_stats["/a"]["user_count"]),
                    (m2_stats["/a"]["view_count"], m1_stats["/a"]["view_count"]),
                    (m2_stats["/a"]["p90_duration"], m1_stats["/a"]["p90_duration"]),
                    (1, 1),
                    1 / len(results),
                    "",
                ],
            ],
            results,
        )

    def test_time_on_page_caps_at_24_hours(self):
        page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=60),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:01:00", duration=100000),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T22:01:00", duration=120),
        ]

        self._create_pageviews("p1", page_views)

        capped_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=60),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:01:00", duration=86400),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T22:01:00", duration=120),
        ]
        stats = self._calculate_pageview_statistics([capped_page_views])

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_avg_time_on_page=True,
        ).results

        self.assertEqual(
            [
                [
                    "/a",
                    (stats["/a"]["user_count"], 0),
                    (stats["/a"]["view_count"], 0),
                    (stats["/a"]["p90_duration"], 0),
                    (0, 0),
                    1 / len(results),
                    "",
                ],
            ],
            results,
        )

    def test_calculate_pageview_statistics_p90_single_session(self):
        p1_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=30),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:50", duration=15),
        ]

        stats = self._calculate_pageview_statistics([p1_page_views])

        self.assertAlmostEqual(stats["/a"]["p90_duration"], 28.5, places=2)

    def test_calculate_pageview_statistics_p90_multiple_sessions(self):
        p1_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=25),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:50", duration=40),
        ]

        p2_page_views = [
            PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:00", duration=30),
            PageViewProperties(pathname="/b", timestamp="2023-12-02T12:00:50", duration=15),
        ]

        p3_page_views = [
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=17),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:00:00", duration=28),
        ]

        stats = self._calculate_pageview_statistics([p1_page_views, p2_page_views, p3_page_views])

        self.assertAlmostEqual(stats["/a"]["p90_duration"], 36.4, places=2)

    def test_calculate_pageview_statistics_excludes_null_durations(self):
        p1_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:00:00", duration=None),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:01:40", duration=50),
        ]
        p2_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:02:00", duration=80),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:03:20", duration=50),
        ]
        p3_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:04:00", duration=60),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:05:00", duration=50),
        ]
        p4_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:06:00", duration=40),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:06:40", duration=50),
        ]

        stats = self._calculate_pageview_statistics([p1_page_views, p2_page_views, p3_page_views, p4_page_views])

        self.assertAlmostEqual(stats["/start"]["p90_duration"], 76.0, places=2)

    def test_null_prev_pageview_duration_excluded_from_p90(self):
        p1_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:00:00", duration=None),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:01:40", duration=50),
        ]
        p2_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:02:00", duration=80),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:03:20", duration=50),
        ]
        p3_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:04:00", duration=60),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:05:00", duration=50),
        ]
        p4_page_views = [
            PageViewProperties(pathname="/start", timestamp="2023-12-02T12:06:00", duration=40),
            PageViewProperties(pathname="/a", timestamp="2023-12-02T12:06:40", duration=50),
        ]

        self._create_pageviews("p1", p1_page_views)
        self._create_pageviews("p2", p2_page_views)
        self._create_pageviews("p3", p3_page_views)
        self._create_pageviews("p4", p4_page_views)

        stats = self._calculate_pageview_statistics([p1_page_views, p2_page_views, p3_page_views, p4_page_views])

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_avg_time_on_page=True,
        ).results

        start_result = next(r for r in results if r[0] == "/start")
        self.assertAlmostEqual(start_result[3][0], stats["/start"]["p90_duration"], places=2)

    @parameterized.expand(
        [
            (WebStatsBreakdown.PAGE,),
            (WebStatsBreakdown.INITIAL_PAGE,),
            (WebStatsBreakdown.EXIT_PAGE,),
        ]
    )
    def test_include_host_concatenates_host_and_path(self, breakdown):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))
        s3 = str(uuid7("2023-12-04"))

        self._create_events(
            [
                (
                    "p1",
                    [
                        (
                            "2023-12-02 10:00:00",
                            s1,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                        (
                            "2023-12-02 10:01:00",
                            s1,
                            "/features",
                            {"$host": "example.com", "$current_url": "https://example.com/features"},
                        ),
                    ],
                ),
                (
                    "p2",
                    [
                        (
                            "2023-12-03 10:00:00",
                            s2,
                            "/landing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/landing"},
                        ),
                        (
                            "2023-12-03 10:01:00",
                            s2,
                            "/pricing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/pricing"},
                        ),
                    ],
                ),
                (
                    "p3",
                    [
                        (
                            "2023-12-04 10:00:00",
                            s3,
                            "/pricing",
                            {"$host": "example.com", "$current_url": "https://example.com/pricing"},
                        ),
                    ],
                ),
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=breakdown,
            include_host=True,
        ).results

        breakdown_values = [r[0] for r in results]

        if breakdown == WebStatsBreakdown.PAGE:
            assert "example.com/landing" in breakdown_values
            assert "subdomain.example.com/landing" in breakdown_values
            assert "example.com/features" in breakdown_values
            assert "subdomain.example.com/pricing" in breakdown_values
            assert "example.com/pricing" in breakdown_values
        elif breakdown == WebStatsBreakdown.INITIAL_PAGE:
            assert "example.com/landing" in breakdown_values
            assert "subdomain.example.com/landing" in breakdown_values
            assert "example.com/pricing" in breakdown_values
        elif breakdown == WebStatsBreakdown.EXIT_PAGE:
            assert "example.com/features" in breakdown_values
            assert "subdomain.example.com/pricing" in breakdown_values
            assert "example.com/pricing" in breakdown_values

    @parameterized.expand(
        [
            (WebStatsBreakdown.PAGE,),
            (WebStatsBreakdown.INITIAL_PAGE,),
            (WebStatsBreakdown.EXIT_PAGE,),
        ]
    )
    def test_include_host_false_returns_path_only(self, breakdown):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))

        self._create_events(
            [
                (
                    "p1",
                    [
                        (
                            "2023-12-02",
                            s1,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                        (
                            "2023-12-02",
                            s1,
                            "/features",
                            {"$host": "example.com", "$current_url": "https://example.com/features"},
                        ),
                    ],
                ),
                (
                    "p2",
                    [
                        (
                            "2023-12-03",
                            s2,
                            "/landing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/landing"},
                        ),
                        (
                            "2023-12-03",
                            s2,
                            "/pricing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/pricing"},
                        ),
                    ],
                ),
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=breakdown,
            include_host=False,
        ).results

        breakdown_values = [r[0] for r in results]

        assert "/landing" in breakdown_values
        assert "example.com/landing" not in breakdown_values
        assert "subdomain.example.com/landing" not in breakdown_values

    def test_include_host_page_breakdown_groups_same_paths_on_different_hosts_separately(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))
        s3 = str(uuid7("2023-12-04"))

        self._create_events(
            [
                (
                    "p1",
                    [
                        (
                            "2023-12-02",
                            s1,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                        (
                            "2023-12-02",
                            s1,
                            "/features",
                            {"$host": "example.com", "$current_url": "https://example.com/features"},
                        ),
                    ],
                ),
                (
                    "p2",
                    [
                        (
                            "2023-12-03",
                            s2,
                            "/landing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/landing"},
                        ),
                    ],
                ),
                (
                    "p3",
                    [
                        (
                            "2023-12-04",
                            s3,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                    ],
                ),
            ]
        )

        results_with_host = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_host=True,
        ).results

        results_without_host = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.PAGE,
            include_host=False,
        ).results

        with_host_dict = {r[0]: r[1] for r in results_with_host}
        without_host_dict = {r[0]: r[1] for r in results_without_host}

        assert with_host_dict["example.com/landing"][0] == 2
        assert with_host_dict["subdomain.example.com/landing"][0] == 1
        assert without_host_dict["/landing"][0] == 3

    def test_include_host_initial_page_breakdown_with_bounce_rate(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))

        self._create_events(
            [
                (
                    "p1",
                    [
                        (
                            "2023-12-02",
                            s1,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                        (
                            "2023-12-02",
                            s1,
                            "/features",
                            {"$host": "example.com", "$current_url": "https://example.com/features"},
                        ),
                    ],
                ),
                (
                    "p2",
                    [
                        (
                            "2023-12-03",
                            s2,
                            "/pricing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/pricing"},
                        ),
                    ],
                ),
            ]
        )

        results = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.INITIAL_PAGE,
            include_bounce_rate=True,
            include_host=True,
        ).results

        breakdown_values = {r[0]: r for r in results}

        assert "example.com/landing" in breakdown_values
        assert "subdomain.example.com/pricing" in breakdown_values

    def test_include_host_exit_page_breakdown_counts_correctly(self):
        s1 = str(uuid7("2023-12-02"))
        s2 = str(uuid7("2023-12-03"))
        s3 = str(uuid7("2023-12-04"))

        self._create_events(
            [
                (
                    "p1",
                    [
                        (
                            "2023-12-02 10:00:00",
                            s1,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                        (
                            "2023-12-02 10:01:00",
                            s1,
                            "/features",
                            {"$host": "example.com", "$current_url": "https://example.com/features"},
                        ),
                    ],
                ),
                (
                    "p2",
                    [
                        (
                            "2023-12-03 10:00:00",
                            s2,
                            "/pricing",
                            {"$host": "subdomain.example.com", "$current_url": "https://subdomain.example.com/pricing"},
                        ),
                        (
                            "2023-12-03 10:01:00",
                            s2,
                            "/features",
                            {
                                "$host": "subdomain.example.com",
                                "$current_url": "https://subdomain.example.com/features",
                            },
                        ),
                    ],
                ),
                (
                    "p3",
                    [
                        (
                            "2023-12-04 10:00:00",
                            s3,
                            "/landing",
                            {"$host": "example.com", "$current_url": "https://example.com/landing"},
                        ),
                        (
                            "2023-12-04 10:01:00",
                            s3,
                            "/features",
                            {"$host": "example.com", "$current_url": "https://example.com/features"},
                        ),
                    ],
                ),
            ]
        )

        results_with_host = self._run_web_stats_table_query(
            "all",
            "2023-12-15",
            breakdown_by=WebStatsBreakdown.EXIT_PAGE,
            include_host=True,
        ).results

        results_dict = {r[0]: r[1] for r in results_with_host}

        assert results_dict["example.com/features"][0] == 2
        assert results_dict["subdomain.example.com/features"][0] == 1


class TestWebStatsTableNoJoinFastPath(ClickhouseTestMixin, APIBaseTest):
    QUERY_TIMESTAMP = "2025-01-29"

    def _create_pageviews(self) -> tuple[str, str, str]:
        s1, s2, s3 = str(uuid7("2025-01-10")), str(uuid7("2025-01-11")), str(uuid7("2025-01-12"))
        for distinct_id, session_id, path_timestamps in [
            ("user_a", s1, [("/", "2025-01-10T10:00:00Z"), ("/pricing", "2025-01-10T10:05:00Z")]),
            ("user_a", s2, [("/pricing", "2025-01-11T09:00:00Z")]),
            ("user_b", s3, [("/", "2025-01-12T12:00:00Z"), ("/", "2025-01-12T12:00:30Z")]),
        ]:
            with time_machine.travel(path_timestamps[0][1], tick=False):
                _create_person(team_id=self.team.pk, distinct_ids=[distinct_id])
            for pathname, ts in path_timestamps:
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=distinct_id,
                    timestamp=ts,
                    properties={
                        "$session_id": session_id,
                        "$pathname": pathname,
                        "$host": "example.com",
                        "$current_url": f"https://example.com{pathname}",
                    },
                )
        # A server-side pageview with no session: the join path drops it (NULL session
        # start), so the no-join counts side must exclude it too.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="user_b",
            timestamp="2025-01-12T13:00:00Z",
            properties={"$pathname": "/", "$current_url": "https://example.com/"},
        )
        flush_persons_and_events()
        return s1, s2, s3

    def _make_runner(self, **query_kwargs) -> WebStatsTableQueryRunner:
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2025-01-08", date_to="2025-01-15"),
            breakdownBy=query_kwargs.pop("breakdownBy", WebStatsBreakdown.PAGE),
            includeBounceRate=query_kwargs.pop("includeBounceRate", True),
            properties=query_kwargs.pop("properties", []),
            **query_kwargs,
        )
        return WebStatsTableQueryRunner(team=self.team, query=query)

    @parameterized.expand([(False,), (True,)])
    def test_no_join_paths_results_match_join_path(self, include_avg_time: bool):
        self._create_pageviews()

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk]):
                fast_runner = self._make_runner(includeAvgTimeOnPage=include_avg_time)
                assert fast_runner.query_strategy().startswith("stats_table_no_join_path_bounce")
                fast_results = fast_runner.calculate().results

            join_runner = self._make_runner(includeAvgTimeOnPage=include_avg_time)
            assert not join_runner.query_strategy().startswith("stats_table_no_join")
            join_results = join_runner.calculate().results

        assert sorted(r[0] for r in fast_results) == sorted(r[0] for r in join_results)
        fast_by_path = {r[0]: r[1:] for r in fast_results}
        join_by_path = {r[0]: r[1:] for r in join_results}
        for path, join_row in join_by_path.items():
            assert fast_by_path[path] == join_row, f"{path}: {fast_by_path[path]} != {join_row}"

    @parameterized.expand(
        [
            ("clean_page_query", {}, True),
            (
                "event_property_filter",
                {"properties": [EventPropertyFilter(key="$host", operator=PropertyOperator.EXACT, value="a.com")]},
                False,
            ),
            ("conversion_goal", {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")}, False),
            ("non_page_breakdown", {"breakdownBy": WebStatsBreakdown.INITIAL_CHANNEL_TYPE}, False),
            # PAGE without bounce displays no session-derived column, so it now
            # takes the simple-breakdown no-join path (single events scan).
            ("no_bounce_rate", {"includeBounceRate": False}, True),
        ]
    )
    def test_no_join_paths_strategy_selection(self, _name: str, query_kwargs: dict, expect_no_join: bool):
        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk]):
            runner = self._make_runner(**query_kwargs)
            assert runner.query_strategy().startswith("stats_table_no_join") == expect_no_join

    def test_no_join_paths_requires_team_allowlist(self):
        runner = self._make_runner()
        assert not runner.query_strategy().startswith("stats_table_no_join")

    def _create_autocapture_in_single_pageview_session(self, session_id: str):
        # The single-pageview session of user_a would be a bounce; an autocapture makes it not one,
        # and that event is not a pageview, so the sessionless shape has to scan every event type.
        _create_event(
            team=self.team,
            event="$autocapture",
            distinct_id="user_a",
            timestamp="2025-01-11T09:00:05Z",
            properties={"$session_id": session_id, "$current_url": "https://example.com/pricing"},
        )
        flush_persons_and_events()

    def _make_sessionless_runner(self, **query_kwargs) -> WebStatsTableQueryRunner:
        return self._make_runner(modifiers=HogQLQueryModifiers(webAnalyticsSessionlessShape=True), **query_kwargs)

    @parameterized.expand(
        [
            ("page_bounce", {}, "stats_table_sessionless_path_bounce"),
            (
                "page_bounce_avg_time",
                {"includeAvgTimeOnPage": True},
                "stats_table_sessionless_path_bounce_and_avg_time",
            ),
            (
                "entry_page_bounce",
                {"breakdownBy": WebStatsBreakdown.INITIAL_PAGE},
                "stats_table_sessionless_entry_exit_breakdown",
            ),
            (
                "entry_page_host",
                {"breakdownBy": WebStatsBreakdown.INITIAL_PAGE, "includeBounceRate": False, "includeHost": True},
                "stats_table_sessionless_entry_exit_breakdown",
            ),
            (
                "exit_page_bounce",
                {"breakdownBy": WebStatsBreakdown.EXIT_PAGE},
                "stats_table_sessionless_entry_exit_breakdown",
            ),
            (
                "exit_page_compare",
                {"breakdownBy": WebStatsBreakdown.EXIT_PAGE, "compareFilter": CompareFilter(compare=True)},
                "stats_table_sessionless_entry_exit_breakdown",
            ),
        ]
    )
    def test_sessionless_results_match_join_path(self, _name: str, query_kwargs: dict, strategy: str):
        _, single_pageview_session, _ = self._create_pageviews()
        self._create_autocapture_in_single_pageview_session(single_pageview_session)

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            fast_runner = self._make_sessionless_runner(**query_kwargs)
            assert fast_runner.query_strategy() == strategy
            fast_results = fast_runner.calculate().results

            join_runner = self._make_runner(**query_kwargs)
            assert not join_runner.query_strategy().startswith("stats_table_sessionless")
            join_results = join_runner.calculate().results

        assert sorted(r[0] for r in fast_results) == sorted(r[0] for r in join_results)
        fast_by_path = {r[0]: r[1:] for r in fast_results}
        join_by_path = {r[0]: r[1:] for r in join_results}
        for path, join_row in join_by_path.items():
            assert fast_by_path[path] == join_row, f"{path}: {fast_by_path[path]} != {join_row}"

    @parameterized.expand(
        [
            ("page_without_bounce", {"includeBounceRate": False}),
            (
                "event_property_filter",
                {"properties": [EventPropertyFilter(key="$host", operator=PropertyOperator.EXACT, value="a.com")]},
            ),
            ("conversion_goal", {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")}),
            ("non_path_breakdown", {"breakdownBy": WebStatsBreakdown.DEVICE_TYPE}),
        ]
    )
    def test_sessionless_not_selected_outside_its_shapes(self, _name: str, query_kwargs: dict):
        assert not self._make_sessionless_runner(**query_kwargs).query_strategy().startswith("stats_table_sessionless")

    def _create_channel_sessions(self):
        with time_machine.travel("2025-01-01T09:00:00Z", tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["organic"])
            _create_person(team_id=self.team.pk, distinct_ids=["paid"])
            _create_person(team_id=self.team.pk, distinct_ids=["direct"])
        for distinct_id, session_day, entry_props, timestamps in [
            ("organic", "2025-01-03", {"$referring_domain": "www.google.com"}, ["2025-01-03T10:00:00Z"]),
            (
                "organic",
                "2025-01-10",
                {"$referring_domain": "www.google.com"},
                ["2025-01-10T10:00:00Z", "2025-01-10T10:05:00Z"],
            ),
            ("paid", "2025-01-11", {"utm_source": "google", "utm_medium": "cpc"}, ["2025-01-11T09:00:00Z"]),
            (
                "direct",
                "2025-01-12",
                {"$referring_domain": "$direct"},
                ["2025-01-12T12:00:00Z", "2025-01-12T12:01:00Z"],
            ),
            # Starts before the queried range, with a pageview inside it.
            (
                "paid",
                "2025-01-07T23:50:00Z",
                {"utm_source": "google", "utm_medium": "cpc"},
                ["2025-01-07T23:50:00Z", "2025-01-08T00:10:00Z"],
            ),
        ]:
            session_id = str(uuid7(session_day))
            for index, ts in enumerate(timestamps):
                pathname = "/" if index == 0 else "/pricing"
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=distinct_id,
                    timestamp=ts,
                    properties={
                        "$session_id": session_id,
                        "$pathname": pathname,
                        "$current_url": f"https://example.com{pathname}",
                        **(entry_props if index == 0 else {}),
                    },
                )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="direct",
            timestamp="2025-01-12T13:00:00Z",
            properties={"$pathname": "/"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="paid",
            timestamp="2025-01-11T09:30:00Z",
            properties={"$session_id": "legacy-session", "$pathname": "/"},
        )
        flush_persons_and_events()

    @parameterized.expand(
        [
            ("no_filters", [], False),
            ("compare", [], True),
            ("event_filter", [EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/")], True),
        ]
    )
    def test_channel_type_two_phase_matches_join_path(self, _name, properties, compare):
        self._create_channel_sessions()

        def results(allowlisted: bool, expected_strategy: str) -> list:
            with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk] if allowlisted else []):
                runner = self._make_runner(
                    breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
                    includeBounceRate=False,
                    properties=properties,
                    compareFilter=CompareFilter(compare=compare),
                )
                assert runner.query_strategy() == expected_strategy
                return sorted(runner.calculate().results, key=str)

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            two_phase = results(True, "stats_table_channel_type_two_phase")
            join = results(False, "stats_table_channel_type")

        assert two_phase == join
        assert len(join) >= 2

    def _create_server_only_sessions(self, count: int) -> None:
        # Sessions whose only events are server-side, like a team that also sends AI or backend events with a
        # $session_id. They sit in the sessions table but no web analytics query reads them.
        for index in range(count):
            _create_event(
                team=self.team,
                event="$ai_generation",
                distinct_id="organic",
                timestamp=f"2025-01-1{index % 5}T08:00:00Z",
                properties={"$session_id": str(uuid7(f"2025-01-1{index % 5}"))},
            )
        flush_persons_and_events()

    @parameterized.expand(
        [
            ("two_phase", True, True, [], "stats_table_channel_type_two_phase"),
            (
                "two_phase_event_filter",
                True,
                True,
                [EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/")],
                "stats_table_channel_type_two_phase",
            ),
            ("join", False, True, [], "stats_table_channel_type"),
            ("join_with_bounce_rate", True, False, [], "stats_table_channel_type"),
            ("two_phase_sessions_v3", True, True, [], "stats_table_channel_type_two_phase", "v3"),
            ("join_sessions_v3", False, True, [], "stats_table_channel_type", "v3"),
        ]
    )
    def test_session_restriction_keeps_channel_results(
        self,
        _name: str,
        no_join_rollout: bool,
        two_phase_shape: bool,
        properties: list,
        expected_strategy: str,
        session_table_version: str = "v2",
    ):
        self.team.modifiers = {"sessionTableVersion": session_table_version}
        self.team.save()
        raw_table = "raw_sessions_v3" if session_table_version == "v3" else "raw_sessions"
        self._create_channel_sessions()
        self._create_server_only_sessions(10)

        def run(restrict: bool) -> tuple[list, str]:
            with (
                override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk] if no_join_rollout else []),
                patch.object(WebStatsTableQueryRunner, "_session_restriction_flag_enabled", restrict),
                patch(
                    "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE",
                    0,
                ),
            ):
                runner = self._make_runner(
                    breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
                    includeBounceRate=not two_phase_shape,
                    properties=properties,
                )
                assert runner.query_strategy() == expected_strategy
                original_execute = runner.paginator.execute_hogql_query
                executed_sql: list[str] = []

                def record_sql(*args, **kwargs):
                    response = original_execute(*args, **kwargs)
                    executed_sql.append(response.clickhouse or "")
                    return response

                with patch.object(runner.paginator, "execute_hogql_query", side_effect=record_sql):
                    results = runner.calculate().results
                return sorted(results, key=str), " ".join(executed_sql[0].split())

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            restricted, restricted_sql = run(True)
            unrestricted, unrestricted_sql = run(False)

        assert f"globalIn({raw_table}.session_id_v7" in restricted_sql, restricted_sql
        assert f"globalIn({raw_table}.session_id_v7" not in unrestricted_sql, unrestricted_sql
        assert restricted == unrestricted
        assert len(unrestricted) >= 2

    @parameterized.expand(
        [
            ("restricted", True, 10, True, True),
            ("declined_when_events_match_most_sessions", True, 0, False, False),
            ("flag_off", False, 10, False, None),
        ]
    )
    def test_session_restriction_decision_is_tagged(
        self,
        _name: str,
        flag_enabled: bool,
        server_only_sessions: int,
        expected_restricted: bool,
        expected_tag: Optional[bool],
    ):
        self._create_channel_sessions()
        self._create_server_only_sessions(server_only_sessions)
        reset_query_tags()

        with (
            time_machine.travel(self.QUERY_TIMESTAMP, tick=False),
            override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk]),
            patch.object(WebStatsTableQueryRunner, "_session_restriction_flag_enabled", flag_enabled),
            patch(
                "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE",
                0,
            ),
        ):
            runner = self._make_runner(breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE, includeBounceRate=False)
            runner.calculate()

        tags = get_query_tags()
        assert runner.restrict_sessions is expected_restricted
        assert tags.web_analytics_sessions_restricted is expected_tag
        if flag_enabled:
            assert tags.web_analytics_session_restriction_matching_sessions
            assert tags.web_analytics_session_restriction_sessions_in_range is not None
            assert (
                tags.web_analytics_session_restriction_sessions_in_range
                - tags.web_analytics_session_restriction_matching_sessions
                == server_only_sessions
            )
            assert tags.web_analytics_session_restriction_preflight_ms is not None
        else:
            assert tags.web_analytics_session_restriction_matching_sessions is None
            assert tags.web_analytics_session_restriction_sessions_in_range is None
            assert tags.web_analytics_session_restriction_preflight_ms is None

    def _run_restriction_preflight(self, **query_kwargs) -> tuple[WebStatsTableQueryRunner, list]:
        reset_query_tags()
        with (
            time_machine.travel(self.QUERY_TIMESTAMP, tick=False),
            patch.object(WebStatsTableQueryRunner, "_session_restriction_flag_enabled", True),
            patch(
                "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE",
                0,
            ),
        ):
            runner = self._make_runner(breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE, **query_kwargs)
            results = runner.calculate().results
        return runner, sorted(results, key=str)

    @parameterized.expand(
        [
            # The goal's session filter is the only branch of the event type OR that reads a session field, so the
            # pushdown would keep only the goal's sessions, and the pageview-only sessions would lose their channel.
            (
                "conversion_goal_with_session_filter",
                {
                    "conversionGoal": CustomEventConversionGoal(
                        customEventName="signup",
                        properties=[
                            SessionPropertyFilter(key="$entry_pathname", operator=PropertyOperator.EXACT, value="/")
                        ],
                    )
                },
            ),
            # The pushdown would keep only the second branch of this test-account filter, so the session that never
            # visits / would lose its channel.
            (
                "or_filter_mixing_session_and_event_branches",
                {"filterTestAccounts": True},
                [
                    {
                        "type": "hogql",
                        "key": "properties.$pathname = '/pricing' or (session.$entry_pathname = '/' and properties.$pathname = '/')",
                    }
                ],
            ),
        ]
    )
    def test_session_restriction_skips_queries_the_pushdown_would_narrow(
        self, _name: str, query_kwargs: dict, test_account_filters: Optional[list] = None
    ):
        if test_account_filters is not None:
            self.team.test_account_filters = test_account_filters
            self.team.save()
        self._create_channel_sessions()
        self._create_server_only_sessions(10)
        goal_session, pricing_only_session = str(uuid7("2025-01-13")), str(uuid7("2025-01-14"))
        for event, ts, session_id, pathname in [
            ("$pageview", "2025-01-13T09:00:00Z", goal_session, "/"),
            ("signup", "2025-01-13T09:05:00Z", goal_session, "/"),
            ("$pageview", "2025-01-14T09:00:00Z", pricing_only_session, "/pricing"),
        ]:
            _create_event(
                team=self.team,
                event=event,
                distinct_id="paid",
                timestamp=ts,
                properties={
                    "$session_id": session_id,
                    "$pathname": pathname,
                    "$current_url": f"https://example.com{pathname}",
                    "utm_source": "google",
                },
            )
        flush_persons_and_events()

        runner, restricted = self._run_restriction_preflight(**query_kwargs)
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            unrestricted = sorted(
                self._make_runner(breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE, **query_kwargs)
                .calculate()
                .results,
                key=str,
            )

        # repr, because a rate over zero visitors is NaN, and NaN never equals itself.
        assert repr(restricted) == repr(unrestricted)
        assert runner.restrict_sessions is False
        assert len(unrestricted) >= 2

    def test_session_restriction_preflight_ignores_person_filters_the_pushdown_drops(self):
        self._create_channel_sessions()
        self._create_server_only_sessions(10)
        self.team.test_account_filters = [
            {"key": "email", "value": "nobody@example.com", "operator": "exact", "type": "person"}
        ]
        self.team.save()

        self._run_restriction_preflight(includeBounceRate=True)
        unfiltered_matching = get_query_tags().web_analytics_session_restriction_matching_sessions
        # Both reads share a cache key, because the key leaves person filters out. The second read has to count.
        redis.get_client().flushdb()
        self._run_restriction_preflight(includeBounceRate=True, filterTestAccounts=True)
        filtered_matching = get_query_tags().web_analytics_session_restriction_matching_sessions

        # The lazy join's pushdown keeps only events fields, so it ships every session the person filter removes.
        assert unfiltered_matching
        assert filtered_matching == unfiltered_matching

    def test_session_restriction_preflight_is_shared_by_reads_with_the_same_key(self):
        self._create_channel_sessions()
        self._create_server_only_sessions(10)
        host_filter = EventPropertyFilter(key="$host", value="example.com", operator=PropertyOperator.EXACT)

        reads = []
        for properties in ([], [], [host_filter]):
            self._run_restriction_preflight(includeBounceRate=False, properties=properties)
            tags = get_query_tags()
            reads.append(
                (
                    tags.web_analytics_session_restriction_preflight_cached,
                    tags.web_analytics_session_restriction_sessions_in_range,
                )
            )

        first, second, other_filter = reads
        assert first[1]
        assert (first[0], second, other_filter[0]) == (False, (True, first[1]), False)
        # The range ended two weeks before the read, so its count says nothing about the team's current volume.
        assert cached_sessions_per_day(self.team.pk, "raw_sessions") is None
        assert cached_sessions_per_day(self.team.pk, "raw_sessions_v3") is None

    def test_session_restriction_holds_cached_counts_to_the_lower_cap(self):
        self._create_channel_sessions()
        self._create_server_only_sessions(10)

        reads = []
        # A share of zero puts every cached count over the lower cap, and leaves the cap of a fresh count alone.
        with patch(
            "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_RESTRICTION_CACHED_COUNT_CAP_SHARE",
            0,
        ):
            for _ in range(2):
                runner, _results = self._run_restriction_preflight(includeBounceRate=False)
                reads.append(
                    (get_query_tags().web_analytics_session_restriction_preflight_cached, runner.restrict_sessions)
                )

        assert reads == [(False, True), (True, False)]

    def test_session_restriction_declines_a_range_that_ends_before_it_starts(self):
        self._create_channel_sessions()
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2025-01-15", date_to="2025-01-14"),
            breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
            properties=[],
        )

        reset_query_tags()
        with (
            time_machine.travel("2025-01-15", tick=False),
            patch.object(WebStatsTableQueryRunner, "_session_restriction_flag_enabled", True),
        ):
            runner = WebStatsTableQueryRunner(team=self.team, query=query)
            runner.calculate()

        assert runner.restrict_sessions is False
        assert get_query_tags().web_analytics_session_restriction_sessions_in_range is None
        assert cached_web_sessions_per_day(self.team.pk) is None

    @parameterized.expand(
        [
            # The estimates come from the first read's count. An event filter can bring a read under the cap, so
            # a filtered read still counts, and no filter makes a small range large.
            ("small_range", {}, "small_range", "small_range"),
            (
                "matching_over_cap",
                {"SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE": 0, "SESSION_ID_SET_MAX_MATCHING_SESSIONS": 0},
                "matching_over_cap",
                None,
            ),
        ]
    )
    def test_session_restriction_skips_the_preflight_from_cached_estimates(
        self, _name: str, thresholds: dict[str, int], unfiltered_skip: Optional[str], filtered_skip: Optional[str]
    ):
        self._create_channel_sessions()
        self._create_server_only_sessions(10)
        host_filter = EventPropertyFilter(key="$host", value="example.com", operator=PropertyOperator.EXACT)
        runner_module = "products.web_analytics.backend.hogql_queries.web_analytics_query_runner"

        reads = []
        for properties in ([], [], [host_filter]):
            reset_query_tags()
            with ExitStack() as stack:
                # The read happens on the last day of the range, because only a current range stores estimates.
                stack.enter_context(time_machine.travel("2025-01-15", tick=False))
                stack.enter_context(patch.object(WebStatsTableQueryRunner, "_session_restriction_flag_enabled", True))
                for name, value in thresholds.items():
                    stack.enter_context(patch(f"{runner_module}.{name}", value))
                self._make_runner(
                    breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE, includeBounceRate=False, properties=properties
                ).calculate()
            tags = get_query_tags()
            reads.append(
                (
                    tags.web_analytics_session_restriction_preflight_skipped,
                    tags.web_analytics_session_restriction_sessions_in_range is not None,
                    tags.web_analytics_sessions_restricted,
                )
            )

        counted, skipped, filtered = reads
        assert counted == (None, True, False)
        assert skipped == (unfiltered_skip, False, False)
        assert filtered[:2] == (filtered_skip, filtered_skip is None)

    def test_session_restriction_preflight_counts_only_the_compared_periods(self):
        self._create_channel_sessions()
        self._create_server_only_sessions(10)
        # Server-only sessions between the period and the same period a year earlier, which neither period reads.
        for day in ("2024-05-01", "2024-07-01", "2024-09-01"):
            _create_event(
                team=self.team,
                event="$ai_generation",
                distinct_id="organic",
                timestamp=f"{day}T08:00:00Z",
                properties={"$session_id": str(uuid7(day))},
            )
        flush_persons_and_events()

        self._run_restriction_preflight(compareFilter=CompareFilter(compare=True, compare_to="-1y"))

        tags = get_query_tags()
        assert tags.web_analytics_session_restriction_matching_sessions
        assert tags.web_analytics_session_restriction_sessions_in_range is not None
        assert (
            tags.web_analytics_session_restriction_sessions_in_range
            - tags.web_analytics_session_restriction_matching_sessions
            == 10
        )

    @parameterized.expand(
        [
            ("visitors_and_views", {}, True, "stats_table_channel_type_two_phase"),
            ("bounce_rate", {"includeBounceRate": True}, True, "stats_table_channel_type"),
            ("traffic_metrics", {"includeTrafficMetrics": True}, True, "stats_table_channel_type"),
            (
                "conversion_goal",
                {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")},
                True,
                "stats_table_channel_type",
            ),
            (
                "session_property_filter",
                {
                    "properties": [
                        SessionPropertyFilter(key="$channel_type", value="Direct", operator=PropertyOperator.EXACT)
                    ]
                },
                True,
                "stats_table_channel_type",
            ),
            ("team_not_in_rollout", {}, False, "stats_table_channel_type"),
            (
                "thirty_days_with_compare",
                {
                    "dateRange": DateRange(date_from="2024-12-30", date_to="2025-01-29"),
                    "compareFilter": CompareFilter(compare=True),
                },
                True,
                "stats_table_channel_type_two_phase",
            ),
            (
                "ninety_days",
                {"dateRange": DateRange(date_from="2024-10-31", date_to="2025-01-29")},
                True,
                "stats_table_channel_type",
            ),
        ]
    )
    def test_channel_type_two_phase_selection(self, _name, query_kwargs, allowlisted, expected_strategy):
        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk] if allowlisted else []):
            runner = WebStatsTableQueryRunner(
                team=self.team,
                query=WebStatsTableQuery(
                    dateRange=query_kwargs.pop("dateRange", DateRange(date_from="2025-01-08", date_to="2025-01-15")),
                    breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
                    includeBounceRate=query_kwargs.pop("includeBounceRate", False),
                    properties=query_kwargs.pop("properties", []),
                    **query_kwargs,
                ),
            )
            assert runner.query_strategy() == expected_strategy

    @parameterized.expand(
        [
            ("device_type", WebStatsBreakdown.DEVICE_TYPE, [], True),
            (
                "device_type_filtered",
                WebStatsBreakdown.DEVICE_TYPE,
                [EventPropertyFilter(key="$host", operator=PropertyOperator.EXACT, value="a.com")],
                True,
            ),
            ("country", WebStatsBreakdown.COUNTRY, [], True),
            # Breakdown value reads session-entry fields -> needs the join.
            ("initial_utm_source", WebStatsBreakdown.INITIAL_UTM_SOURCE, [], False),
            ("initial_channel_type", WebStatsBreakdown.INITIAL_CHANNEL_TYPE, [], False),
            # Session-property FILTERS also need the join (the predicate reads
            # session fields; routing to no-join would silently re-add the join).
            (
                "session_property_filter",
                WebStatsBreakdown.DEVICE_TYPE,
                [SessionPropertyFilter(key="$channel_type", value="Direct", operator=PropertyOperator.EXACT)],
                False,
            ),
        ]
    )
    def test_simple_breakdown_no_join_selection(self, _name, breakdown_by, properties, expect_no_join):
        # No allowlist: the simple-breakdown no-join path is shape-gated only,
        # and filtered queries are eligible (single scan, filters inline).
        runner = WebStatsTableQueryRunner(
            team=self.team,
            query=WebStatsTableQuery(
                dateRange=DateRange(date_from="2025-01-01", date_to="2025-01-29"),
                properties=properties,
                breakdownBy=breakdown_by,
            ),
        )
        is_no_join = runner.query_strategy() == "stats_table_no_join_simple_breakdown"
        assert is_no_join == expect_no_join


class TestWebStatsTableSessionIdSetFastPath(ClickhouseTestMixin, APIBaseTest):
    QUERY_TIMESTAMP = "2025-01-29"

    def _create_pageviews(self):
        s1, s2, s3 = str(uuid7("2025-01-10")), str(uuid7("2025-01-11")), str(uuid7("2025-01-12"))
        # One person per distinct_id, created once — a second `_create_person` for
        # the same distinct_id mints a second person, and events then carry
        # whichever person id existed at creation time, manufacturing the known
        # per-event vs per-session visitor-count drift inside a single session.
        with time_machine.travel("2025-01-10T09:00:00Z", tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_a"])
        with time_machine.travel("2025-01-12T09:00:00Z", tick=False):
            _create_person(team_id=self.team.pk, distinct_ids=["user_b"])
        for distinct_id, session_id, browser, path_timestamps in [
            ("user_a", s1, "Chrome", [("/", "2025-01-10T10:00:00Z"), ("/pricing", "2025-01-10T10:05:00Z")]),
            ("user_a", s2, "Chrome", [("/pricing", "2025-01-11T09:00:00Z")]),
            ("user_b", s3, "Firefox", [("/", "2025-01-12T12:00:00Z"), ("/", "2025-01-12T12:00:30Z")]),
        ]:
            for pathname, ts in path_timestamps:
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=distinct_id,
                    timestamp=ts,
                    properties={
                        "$session_id": session_id,
                        "$pathname": pathname,
                        "$browser": browser,
                        "$current_url": f"https://example.com{pathname}",
                    },
                )
        # Time-on-page signal so the avg-time parity assertion is non-vacuous.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="user_a",
            timestamp="2025-01-10T10:05:00Z",
            properties={
                "$session_id": s1,
                "$pathname": "/pricing",
                "$browser": "Chrome",
                "$prev_pageview_pathname": "/",
                "$prev_pageview_duration": 300,
            },
        )
        # Matching event with a malformed (non-UUID) session id: the id set must
        # drop it instead of aborting the whole query on a UUID conversion.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="user_b",
            timestamp="2025-01-12T13:00:00Z",
            properties={"$session_id": "legacy-session", "$pathname": "/", "$browser": "Chrome"},
        )
        flush_persons_and_events()

    def _make_runner(self, **query_kwargs) -> WebStatsTableQueryRunner:
        query = WebStatsTableQuery(
            dateRange=DateRange(date_from="2025-01-08", date_to="2025-01-15"),
            breakdownBy=query_kwargs.pop("breakdownBy", WebStatsBreakdown.PAGE),
            includeBounceRate=query_kwargs.pop("includeBounceRate", True),
            properties=query_kwargs.pop(
                "properties",
                [EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Chrome")],
            ),
            **query_kwargs,
        )
        return WebStatsTableQueryRunner(team=self.team, query=query)

    @parameterized.expand(
        [
            ("bounce_browser_filter", False, "$browser", "Chrome"),
            ("avg_time_browser_filter", True, "$browser", "Chrome"),
            # Only-$pathname filters leave the bounce side unfiltered (no id set);
            # counts still filter events-side.
            ("bounce_pathname_filter", False, "$pathname", "/pricing"),
        ]
    )
    def test_session_id_set_paths_results_match_join_path(
        self, _name: str, include_avg_time: bool, key: str, value: str
    ):
        self._create_pageviews()
        properties = [EventPropertyFilter(key=key, operator=PropertyOperator.EXACT, value=value)]

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                fast_runner = self._make_runner(includeAvgTimeOnPage=include_avg_time, properties=properties)
                assert fast_runner.query_strategy().startswith("stats_table_session_id_set")
                fast_results = fast_runner.calculate().results

            join_runner = self._make_runner(includeAvgTimeOnPage=include_avg_time, properties=properties)
            assert join_runner.query_strategy().startswith("stats_table_path_bounce")
            join_results = join_runner.calculate().results

        assert sorted(r[0] for r in fast_results) == sorted(r[0] for r in join_results)
        fast_by_path = {r[0]: r[1:] for r in fast_results}
        join_by_path = {r[0]: r[1:] for r in join_results}
        for path, join_row in join_by_path.items():
            assert fast_by_path[path] == join_row, f"{path}: {fast_by_path[path]} != {join_row}"

    @parameterized.expand(
        [
            ("event_property_filter", {}, True),
            ("pathname_only_filter", {"properties": [EventPropertyFilter(key="$pathname", value="/")]}, True),
            ("no_filters", {"properties": []}, False),
            (
                "session_property_filter",
                {"properties": [SessionPropertyFilter(key="$channel_type", value="Direct", operator="exact")]},
                False,
            ),
            ("conversion_goal", {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")}, False),
            ("non_page_breakdown", {"breakdownBy": WebStatsBreakdown.INITIAL_CHANNEL_TYPE}, False),
            ("no_bounce_rate", {"includeBounceRate": False}, False),
            # Sampling fields are accepted-but-ignored no-ops across web analytics,
            # so they must not kick eligible queries off the session-id-set path.
            ("sampling_enabled_ignored", {"sampling": WebAnalyticsSampling(enabled=True)}, True),
            ("sampling_factor_ignored", {"samplingFactor": 0.1}, True),
        ]
    )
    def test_session_id_set_paths_strategy_selection(self, _name: str, query_kwargs: dict, expected: bool):
        with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
            runner = self._make_runner(**query_kwargs)
            assert runner.query_strategy().startswith("stats_table_session_id_set") == expected

    def test_session_id_set_paths_requires_team_allowlist(self):
        runner = self._make_runner()
        assert not runner.query_strategy().startswith("stats_table_session_id_set")

    def test_session_id_set_paths_no_join_precedence(self):
        # An unfiltered query on a no-join-enrolled team keeps the plain no-join
        # strategy — the id-set variant is strictly for filtered queries.
        with override_settings(
            WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk],
            WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk],
        ):
            runner = self._make_runner(properties=[])
            assert runner.query_strategy().startswith("stats_table_no_join")

    @parameterized.expand(
        [
            # Non-pathname filter: bounce side gets the id set, pushed below the
            # sessions GROUP BY exactly once (moved, not copied).
            ("browser_filter", "$browser", "Chrome", 1),
            # Only-$pathname filter: no id set at all — the bounce side must stay
            # a plain unfiltered sessions scan, not pay an events scan for a
            # filter that can't constrain it.
            ("pathname_filter", "$pathname", "/pricing", 0),
        ]
    )
    def test_session_id_set_paths_pushes_id_filter_below_session_aggregation(
        self, _name: str, key: str, value: str, expected_global_in: int
    ):
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                runner = self._make_runner(
                    properties=[EventPropertyFilter(key=key, operator=PropertyOperator.EXACT, value=value)]
                )
                context = HogQLContext(
                    team_id=self.team.pk,
                    enable_select_queries=True,
                    modifiers=HogQLQueryModifiers(sessionIdPushdown=True),
                )
                sql, _ = prepare_and_print_ast(runner.to_query(), context=context, dialect="clickhouse")

        assert sql.count("globalIn(raw_sessions.session_id_v7") == expected_global_in, sql
        assert sql.count("globalIn(") == expected_global_in, sql

    def test_session_id_set_paths_executes_with_pushdown_modifier_and_tag(self):
        self._create_pageviews()

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                runner = self._make_runner()
                original_execute = runner.paginator.execute_hogql_query
                calls: list[tuple[Optional[str], Optional[HogQLQueryModifiers]]] = []

                def record_calls(*args, **kwargs):
                    calls.append((kwargs.get("query_type"), kwargs.get("modifiers")))
                    return original_execute(*args, **kwargs)

                with patch.object(runner.paginator, "execute_hogql_query", side_effect=record_calls):
                    runner.calculate()

        assert [c[0] for c in calls] == ["stats_table_session_id_set_path_bounce_query"], calls
        modifiers = calls[0][1]
        assert modifiers is not None and modifiers.sessionIdPushdown is True

    def test_session_id_set_paths_falls_back_to_join_when_filter_is_unselective(self):
        self._create_pageviews()

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                with patch(
                    "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_ID_SET_MAX_MATCHING_SESSIONS",
                    0,
                ):
                    runner = self._make_runner()
                    gated_results = runner.calculate().results
                    assert runner._session_id_set_selectivity_ok is False
                    # Over-cap must observably serve the join strategy.
                    assert runner.query_strategy() == "stats_table_path_bounce"

            join_results = self._make_runner().calculate().results

        assert gated_results == join_results
