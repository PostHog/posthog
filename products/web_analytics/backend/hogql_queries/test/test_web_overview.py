from datetime import UTC, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    create_person_id_override_by_distinct_id,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest.mock import MagicMock, patch

from django.test import override_settings

from parameterized import parameterized

from posthog.schema import (
    ActionConversionGoal,
    BounceRatePageViewMode,
    CompareFilter,
    CustomEventConversionGoal,
    DashboardFilter,
    DateRange,
    EventPropertyFilter,
    HogQLQueryModifiers,
    IntervalType,
    PersonsOnEventsMode,
    PropertyOperator,
    SamplingRate,
    SessionPropertyFilter,
    SessionTableVersion,
    WebAnalyticsSampling,
    WebOverviewQuery,
    WebOverviewQueryResponse,
    WebStatsBreakdown,
    WebStatsTableQuery,
)

from posthog.hogql import ast
from posthog.hogql.constants import LimitContext
from posthog.hogql.context import HogQLContext
from posthog.hogql.printer import prepare_and_print_ast
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.execute import sync_execute
from posthog.models import Element, Team
from posthog.models.utils import uuid7
from posthog.settings import HOGQL_INCREASED_MAX_EXECUTION_TIME

from products.actions.backend.facade.contracts import Action
from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.cohort import Cohort
from products.web_analytics.backend.hogql_queries.stats_table import WebStatsTableQueryRunner
from products.web_analytics.backend.hogql_queries.test.first_pageview_attribution_test_base import (
    FirstPageviewAttributionTestMixin,
)
from products.web_analytics.backend.hogql_queries.web_dimensional_precompute import DimensionalJobIds
from products.web_analytics.backend.hogql_queries.web_dimensional_read import DimensionalWebOverviewQueryBuilder
from products.web_analytics.backend.hogql_queries.web_overview import WebOverviewQueryRunner
from products.web_analytics.backend.hogql_queries.web_overview_pre_aggregated import (
    WebOverviewPreAggregatedQueryBuilder,
)


@snapshot_clickhouse_queries
class TestWebOverviewQueryRunner(FirstPageviewAttributionTestMixin, ClickhouseTestMixin, APIBaseTest):
    QUERY_TIMESTAMP = "2025-01-29"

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
                lcp_score = None
                revenue = None
                currency = None
                if event == "$pageview":
                    url = extra[0] if extra else None
                elif event == "$autocapture":
                    elements = extra[0] if extra else None
                elif event == "$web_vitals":
                    lcp_score = extra[0] if extra else None
                elif event.startswith("purchase"):
                    revenue = extra[0] if extra else None
                    currency = extra[1] if extra and len(extra) > 1 and extra[1] else None
                properties = extra[1] if extra and len(extra) > 1 and isinstance(extra[1], dict) else {}

                _create_event(
                    team=self.team,
                    event=event,
                    distinct_id=id,
                    timestamp=timestamp,
                    properties={
                        "$session_id": session_id,
                        "$current_url": url,
                        "$web_vitals_LCP_value": lcp_score,
                        "revenue": revenue,
                        "currency": currency,
                        **properties,
                    },
                    elements=elements,
                )
        return person_result

    def _run_web_overview_query(
        self,
        date_from: str,
        date_to: str,
        session_table_version: SessionTableVersion = SessionTableVersion.V2,
        compare: bool = True,
        limit_context: Optional[LimitContext] = None,
        filter_test_accounts: Optional[bool] = False,
        action: Optional[Action] = None,
        custom_event: Optional[str] = None,
        bounce_rate_mode: Optional[BounceRatePageViewMode] = BounceRatePageViewMode.COUNT_PAGEVIEWS,
    ):
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            modifiers = HogQLQueryModifiers(
                sessionTableVersion=session_table_version, bounceRatePageViewMode=bounce_rate_mode
            )
            query = WebOverviewQuery(
                dateRange=DateRange(date_from=date_from, date_to=date_to),
                properties=[],
                compareFilter=CompareFilter(compare=compare) if compare else None,
                modifiers=modifiers,
                filterTestAccounts=filter_test_accounts,
                conversionGoal=ActionConversionGoal(actionId=action.id)
                if action
                else CustomEventConversionGoal(customEventName=custom_event)
                if custom_event
                else None,
            )
            runner = WebOverviewQueryRunner(team=self.team, query=query, limit_context=limit_context)
            response = runner.calculate()
            WebOverviewQueryResponse.model_validate(response)
            return response

    def test_first_pageview_attribution_rewrites_session_filters(self):
        self._seed_ssr_poisoned_session()

        def visitors_for_paid_search(flag_on):
            with self._patch_first_pageview_flag(flag_on), time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
                query = WebOverviewQuery(
                    dateRange=DateRange(date_from="2024-06-01", date_to="2024-06-30"),
                    properties=[
                        SessionPropertyFilter(key="$channel_type", value="Paid Search", operator=PropertyOperator.EXACT)
                    ],
                    modifiers=HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V2),
                )
                results = WebOverviewQueryRunner(team=self.team, query=query).calculate().results
                return next(item.value for item in results if item.key == "visitors")

        assert visitors_for_paid_search(flag_on=True) == 1
        assert not visitors_for_paid_search(flag_on=False)

    def test_no_crash_when_no_data(self):
        results = self._run_web_overview_query(
            "2023-12-08",
            "2023-12-15",
        ).results
        assert [item.key for item in results] == [
            "visitors",
            "views",
            "sessions",
            "session duration",
            "bounce rate",
        ]

        results = self._run_web_overview_query("2023-12-08", "2023-12-15").results
        assert [item.key for item in results] == [
            "visitors",
            "views",
            "sessions",
            "session duration",
            "bounce rate",
        ]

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
        results = self._run_web_overview_query("2023-12-08", "2023-12-15", action=action).results

        assert [item.key for item in results] == [
            "visitors",
            "total conversions",
            "unique conversions",
            "conversion rate",
        ]

    @parameterized.expand([("without_conversion_goal", False), ("with_conversion_goal", True)])
    @patch("products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query")
    def test_empty_hogql_results_do_not_crash(self, _name: str, with_conversion_goal: bool, mock_execute: MagicMock):
        # The live events query can legitimately return zero rows; that used to hit a bare
        # `assert response.results` and surface as a 5xx. It should return an empty overview instead.
        mock_execute.return_value = MagicMock(results=[])

        action = None
        if with_conversion_goal:
            action = create_action(
                team=self.team,
                name="Visited Foo",
                steps_json=[{"event": "$pageview"}],
            )

        response = self._run_web_overview_query("2023-12-08", "2023-12-15", action=action)

        assert all(item.value is None and item.previous is None for item in response.results)
        expected_keys = (
            ["visitors", "total conversions", "unique conversions", "conversion rate"]
            if with_conversion_goal
            else ["visitors", "views", "sessions", "session duration", "bounce rate"]
        )
        assert [item.key for item in response.results] == expected_keys

    def test_increase_in_users(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-12"))
        s2 = str(uuid7("2023-12-11"))

        self._create_events(
            [
                ("p1", [("2023-12-02", s1a), ("2023-12-03", s1a), ("2023-12-12", s1b)]),
                ("p2", [("2023-12-11", s2)]),
            ]
        )

        results = self._run_web_overview_query(
            "2023-12-08",
            "2023-12-15",
        ).results

        visitors = results[0]
        self.assertEqual("visitors", visitors.key)
        self.assertEqual(2, visitors.value)
        self.assertEqual(1, visitors.previous)
        self.assertEqual(100, visitors.changeFromPreviousPct)

        views = results[1]
        self.assertEqual("views", views.key)
        self.assertEqual(2, views.value)
        self.assertEqual(2, views.previous)
        self.assertEqual(0, views.changeFromPreviousPct)

        sessions = results[2]
        self.assertEqual("sessions", sessions.key)
        self.assertEqual(2, sessions.value)
        self.assertEqual(1, sessions.previous)
        self.assertEqual(100, sessions.changeFromPreviousPct)

        duration_s = results[3]
        self.assertEqual("session duration", duration_s.key)
        self.assertEqual(0, duration_s.value)
        self.assertEqual(60 * 60 * 24, duration_s.previous)
        self.assertEqual(-100, duration_s.changeFromPreviousPct)

        bounce = results[4]
        self.assertEqual("bounce rate", bounce.key)
        self.assertEqual(100, bounce.value)
        self.assertEqual(0, bounce.previous)
        self.assertEqual(None, bounce.changeFromPreviousPct)

    def test_increase_in_users_using_mobile(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-12"))
        s2 = str(uuid7("2023-12-11"))

        self._create_events(
            [
                ("p1", [("2023-12-02", s1a), ("2023-12-03", s1a), ("2023-12-12", s1b)]),
                ("p2", [("2023-12-11", s2)]),
            ],
            event="$screen",
        )

        results = self._run_web_overview_query(
            "2023-12-08",
            "2023-12-15",
            bounce_rate_mode=BounceRatePageViewMode.UNIQ_PAGE_SCREEN_AUTOCAPTURES,  # bounce rate won't work in the other modes
        ).results

        visitors = results[0]
        self.assertEqual("visitors", visitors.key)
        self.assertEqual(2, visitors.value)
        self.assertEqual(1, visitors.previous)
        self.assertEqual(100, visitors.changeFromPreviousPct)

        views = results[1]
        self.assertEqual("views", views.key)
        self.assertEqual(2, views.value)
        self.assertEqual(2, views.previous)
        self.assertEqual(0, views.changeFromPreviousPct)

        sessions = results[2]
        self.assertEqual("sessions", sessions.key)
        self.assertEqual(2, sessions.value)
        self.assertEqual(1, sessions.previous)
        self.assertEqual(100, sessions.changeFromPreviousPct)

        duration_s = results[3]
        self.assertEqual("session duration", duration_s.key)
        self.assertEqual(0, duration_s.value)
        self.assertEqual(60 * 60 * 24, duration_s.previous)
        self.assertEqual(-100, duration_s.changeFromPreviousPct)

        bounce = results[4]
        self.assertEqual("bounce rate", bounce.key)
        self.assertEqual(100, bounce.value)
        self.assertEqual(0, bounce.previous)
        self.assertEqual(None, bounce.changeFromPreviousPct)

    def test_all_time(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-12"))
        s2 = str(uuid7("2023-12-11"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a), ("2023-12-03", s1a), ("2023-12-12", s1b)]),
                ("p2", [("2023-12-11", s2)]),
            ]
        )

        results = self._run_web_overview_query(
            "all",
            "2023-12-15",
            compare=False,
        ).results

        visitors = results[0]
        self.assertEqual("visitors", visitors.key)
        self.assertEqual(2, visitors.value)
        self.assertEqual(None, visitors.previous)
        self.assertEqual(None, visitors.changeFromPreviousPct)

        views = results[1]
        self.assertEqual("views", views.key)
        self.assertEqual(4, views.value)
        self.assertEqual(None, views.previous)
        self.assertEqual(None, views.changeFromPreviousPct)

        sessions = results[2]
        self.assertEqual("sessions", sessions.key)
        self.assertEqual(3, sessions.value)
        self.assertEqual(None, sessions.previous)
        self.assertEqual(None, sessions.changeFromPreviousPct)

        duration_s = results[3]
        self.assertEqual("session duration", duration_s.key)
        self.assertEqual(60 * 60 * 24 / 3, duration_s.value)
        self.assertEqual(None, duration_s.previous)
        self.assertEqual(None, duration_s.changeFromPreviousPct)

        bounce = results[4]
        self.assertAlmostEqual(100 * 2 / 3, bounce.value)
        self.assertEqual(None, bounce.previous)
        self.assertEqual(None, bounce.changeFromPreviousPct)

    def test_comparison(self):
        s1a = str(uuid7("2023-12-02"))
        s1b = str(uuid7("2023-12-12"))
        s2 = str(uuid7("2023-12-11"))
        self._create_events(
            [
                ("p1", [("2023-12-02", s1a), ("2023-12-03", s1a), ("2023-12-12", s1b)]),
                ("p2", [("2023-12-11", s2)]),
            ]
        )

        results = self._run_web_overview_query(
            "2023-12-06",
            "2023-12-13",
            compare=True,
        ).results

        visitors = results[0]
        self.assertEqual("visitors", visitors.key)
        self.assertEqual(2, visitors.value)
        self.assertEqual(1, visitors.previous)
        self.assertEqual(100, visitors.changeFromPreviousPct)

        views = results[1]
        self.assertEqual("views", views.key)
        self.assertEqual(2, views.value)
        self.assertEqual(2, views.previous)
        self.assertEqual(0, views.changeFromPreviousPct)

        sessions = results[2]
        self.assertEqual("sessions", sessions.key)
        self.assertEqual(2, sessions.value)
        self.assertEqual(1, sessions.previous)
        self.assertEqual(100, sessions.changeFromPreviousPct)

        duration_s = results[3]
        self.assertEqual("session duration", duration_s.key)
        self.assertEqual(0, duration_s.value)
        self.assertEqual(60 * 60 * 24, duration_s.previous)
        self.assertEqual(-100, duration_s.changeFromPreviousPct)

        bounce = results[4]
        self.assertAlmostEqual(100, bounce.value)
        self.assertEqual(0, bounce.previous)
        self.assertEqual(None, bounce.changeFromPreviousPct)

    def test_filter_test_accounts(self):
        s1 = str(uuid7("2023-12-02"))
        # Create 1 test account
        self._create_events([("test", [("2023-12-02", s1), ("2023-12-03", s1)])])

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", filter_test_accounts=True).results

        visitors = results[0]
        self.assertEqual(0, visitors.value)

        views = results[1]
        self.assertEqual(0, views.value)

        sessions = results[2]
        self.assertEqual(0, sessions.value)

        duration_s = results[3]
        self.assertEqual(None, duration_s.value)

        bounce = results[4]
        self.assertEqual("bounce rate", bounce.key)
        self.assertEqual(None, bounce.value)

    def test_filter_cohort(self):
        cohort = Cohort.objects.create(team=self.team, name="test")
        self.team.test_account_filters = [
            {
                "key": "id",
                "value": cohort.id,
                "type": "cohort",
            },
        ]
        self.team.save()
        s1 = str(uuid7("2023-12-02"))
        # Create 1 test account
        self._create_events([("test", [("2023-12-02", s1), ("2023-12-03", s1)])])

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", filter_test_accounts=True).results

        visitors = results[0]
        self.assertEqual(0, visitors.value)

        views = results[1]
        self.assertEqual(0, views.value)

        sessions = results[2]
        self.assertEqual(0, sessions.value)

        duration_s = results[3]
        self.assertEqual(None, duration_s.value)

        bounce = results[4]
        self.assertEqual("bounce rate", bounce.key)
        self.assertEqual(None, bounce.value)

    def test_dont_filter_test_accounts(self):
        s1 = str(uuid7("2023-12-02"))
        # Create 1 test account
        self._create_events([("test", [("2023-12-02", s1), ("2023-12-03", s1)])])

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", filter_test_accounts=False).results

        visitors = results[0]
        self.assertEqual(1, visitors.value)

    def test_correctly_counts_pageviews_in_long_running_session(self):
        # this test is important when using the v1 sessions table as the raw sessions table will have 3 entries, one per day
        s1 = str(uuid7("2023-12-01"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1), ("2023-12-02", s1), ("2023-12-03", s1)]),
            ]
        )

        results = self._run_web_overview_query(
            "2023-12-01",
            "2023-12-03",
        ).results

        visitors = results[0]
        self.assertEqual(1, visitors.value)

        views = results[1]
        self.assertEqual(3, views.value)

        sessions = results[2]
        self.assertEqual(1, sessions.value)

    def test_conversion_goal_no_conversions(self):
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
                    "url": "https://www.example.com/bar",
                    "url_matching": "regex",
                }
            ],
        )

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", action=action).results

        visitors = results[0]
        assert visitors.value == 1

        conversion = results[1]
        assert conversion.value == 0

        unique_conversions = results[2]
        assert unique_conversions.value == 0

        conversion_rate = results[3]
        assert conversion_rate.value == 0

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

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", action=action).results

        visitors = results[0]
        assert visitors.value == 1

        conversion = results[1]
        assert conversion.value == 1

        unique_conversions = results[2]
        assert unique_conversions.value == 1

        conversion_rate = results[3]
        assert conversion_rate.value == 100

    @parameterized.expand([("event", False), ("action", True)])
    def test_goal_properties_preserve_visitors_and_deduplicate_customers(self, _name: str, use_action: bool) -> None:
        s1, s2 = str(uuid7("2023-12-01")), str(uuid7("2023-12-02"))
        self._create_events(
            [
                ("p1", [("2023-12-01", s1, "https://example.com")]),
                ("p2", [("2023-12-02", s2, "https://example.com")]),
            ]
        )
        self._create_events(
            [
                ("p1", [("2023-12-01", s1, None, {"plan": "paid"}), ("2023-12-01", s1, None, {"plan": "paid"})]),
                ("p2", [("2023-12-02", s2, None, {"plan": "free"})]),
            ],
            event="customer_created",
        )
        properties = [EventPropertyFilter(key="plan", value="paid", operator=PropertyOperator.EXACT)]
        goal: ActionConversionGoal | CustomEventConversionGoal
        if use_action:
            action = create_action(team=self.team, name="Customer created", steps_json=[{"event": "customer_created"}])
            goal = ActionConversionGoal(actionId=action.id, properties=properties)
        else:
            goal = CustomEventConversionGoal(customEventName="customer_created", properties=properties)
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-12-01", date_to="2023-12-03"), properties=[], conversionGoal=goal
        )
        results = {
            item.key: item.value for item in WebOverviewQueryRunner(team=self.team, query=query).calculate().results
        }
        assert results["visitors"] == 2
        assert results["total conversions"] == 2
        assert results["unique conversions"] == 1
        assert results["conversion rate"] == 50
        self._create_events(
            [(f"goal_only_{i}", [("2023-12-02", str(uuid7("2023-12-02")), None, {"plan": "paid"})]) for i in range(3)],
            event="customer_created",
        )
        for selected_goal, include_traffic in [(goal, True), (None, True), (goal, None)]:
            table = WebStatsTableQueryRunner(
                team=self.team,
                query=WebStatsTableQuery(
                    dateRange=query.dateRange,
                    properties=[],
                    breakdownBy=WebStatsBreakdown.INITIAL_CHANNEL_TYPE,
                    conversionGoal=selected_goal,
                    includeTrafficMetrics=include_traffic,
                ),
            ).calculate()
            assert table.columns is not None
            row = dict(zip(table.columns, table.results[0]))
            if include_traffic:
                assert row["context.columns.sessions"][0] == 2
                assert row["context.columns.views"][0] == 2
                assert row["context.columns.visitors"][0] == 2
            else:
                assert "context.columns.sessions" not in row
                assert row["context.columns.visitors"][0] == 5
            if selected_goal:
                assert row["context.columns.unique_conversions"][0] == 4
                assert row["context.columns.conversion_rate"][0] == (2 if include_traffic else 0.8)

    def test_conversion_goal_one_custom_event_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events([("p1", [("2023-12-01", s1, "https://www.example.com/foo")])])
        self._create_events([("p1", [("2023-12-01", s1)])], event="custom_event")

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", custom_event="custom_event").results

        visitors = results[0]
        assert visitors.value == 1

        conversion = results[1]
        assert conversion.value == 1

        unique_conversions = results[2]
        assert unique_conversions.value == 1

        conversion_rate = results[3]
        assert conversion_rate.value == 100

    def test_conversion_goal_one_custom_action_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events([("p1", [("2023-12-01", s1, "https://www.example.com/foo")])])
        self._create_events([("p1", [("2023-12-01", s1)])], event="custom_event")

        action = create_action(
            team=self.team,
            name="Did Custom Event",
            steps_json=[
                {
                    "event": "custom_event",
                }
            ],
        )

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", action=action).results

        visitors = results[0]
        assert visitors.value == 1

        conversion = results[1]
        assert conversion.value == 1

        unique_conversions = results[2]
        assert unique_conversions.value == 1

        conversion_rate = results[3]
        assert conversion_rate.value == 100

    def test_conversion_goal_one_autocapture_conversion(self):
        s1 = str(uuid7("2023-12-01"))
        self._create_events([("p1", [("2023-12-01", s1, "https://www.example.com/foo")])])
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

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", action=action).results

        visitors = results[0]
        assert visitors.value == 1

        conversion = results[1]
        assert conversion.value == 1

        unique_conversions = results[2]
        assert unique_conversions.value == 1

        conversion_rate = results[3]
        assert conversion_rate.value == 100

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

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", action=action).results

        visitors = results[0]
        assert visitors.value == 3

        conversion = results[1]
        assert conversion.value == 3

        unique_conversions = results[2]
        assert unique_conversions.value == 2

        conversion_rate = results[3]
        self.assertAlmostEqual(conversion_rate.value, 100 * 2 / 3)

    @patch("posthog.hogql.query.sync_execute", wraps=sync_execute)
    def test_limit_is_context_aware(self, mock_sync_execute: MagicMock):
        self._run_web_overview_query("2023-12-01", "2023-12-03", limit_context=LimitContext.QUERY_ASYNC)

        mock_sync_execute.assert_called_once()
        self.assertIn(f" max_execution_time={HOGQL_INCREASED_MAX_EXECUTION_TIME},", mock_sync_execute.call_args[0][0])

    def test_no_previous_when_comparison_disabled_but_conversion_goal_enabled(self):
        # See: https://posthoghelp.zendesk.com/agent/tickets/29100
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

        results = self._run_web_overview_query("2023-12-01", "2023-12-03", action=action, compare=False).results

        visitors = results[0]
        assert visitors.value == 3
        assert visitors.previous is None
        assert visitors.changeFromPreviousPct is None

        conversion = results[1]
        assert conversion.value == 3
        assert conversion.previous is None
        assert conversion.changeFromPreviousPct is None

        unique_conversions = results[2]
        assert unique_conversions.value == 2
        assert unique_conversions.previous is None
        assert unique_conversions.changeFromPreviousPct is None

        conversion_rate = results[3]
        self.assertAlmostEqual(conversion_rate.value, 100 * 2 / 3)
        assert conversion_rate.previous is None
        assert conversion_rate.changeFromPreviousPct is None

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_it_should_use_preaggregated_tables_with_fixed_dates_and_no_other_filters(self):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        pre_agg_builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertTrue(
            pre_agg_builder.can_use_preaggregated_tables(), "Should use pre-aggregated tables for historical data"
        )

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_can_use_preaggregated_tables_with_current_date(self):
        today = datetime.now(UTC).date().isoformat()
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to=today),
            properties=[],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        pre_agg_builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertTrue(
            pre_agg_builder.can_use_preaggregated_tables(),
            "Should use pre-aggregated tables when date range includes current date (using UNION ALL with hourly tables)",
        )

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_all_time_preaggregated_range_includes_the_first_hour(self) -> None:
        s1 = str(uuid7("2023-11-01"))
        self._create_events([("p1", [("2023-11-01T12:34:56", s1)])])
        query = WebOverviewQuery(dateRange=DateRange(date_from="all"), properties=[])
        runner = WebOverviewQueryRunner(team=self.team, query=query)

        builder = DimensionalWebOverviewQueryBuilder(runner, DimensionalJobIds(stats=[uuid7()], bounces=[uuid7()]))
        period_filters = builder.get_date_ranges()

        assert isinstance(period_filters.current_period, ast.And)
        lower_bound = period_filters.current_period.exprs[0]
        assert isinstance(lower_bound, ast.CompareOperation)
        assert lower_bound.right == ast.Constant(value=datetime(2023, 11, 1, 12, tzinfo=UTC))

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_cannot_use_preaggregated_tables_with_unsupported_properties(self):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[{"key": "unsupported_property", "value": "value"}],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        pre_agg_builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertFalse(
            pre_agg_builder.can_use_preaggregated_tables(),
            "Should not use pre-aggregated tables with unsupported properties",
        )

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_can_use_preaggregated_tables_with_conversion_goal(self):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[],
            conversionGoal=CustomEventConversionGoal(customEventName="custom_event"),
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        pre_agg_builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertTrue(
            pre_agg_builder.can_use_preaggregated_tables(), "Should use pre-aggregated tables with conversion goal"
        )

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_can_use_preaggregated_tables_with_supported_properties(self):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[{"key": "$host", "value": "app.posthog.com"}],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        pre_agg_builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertTrue(
            pre_agg_builder.can_use_preaggregated_tables(), "Should use pre-aggregated tables with supported properties"
        )

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_can_use_preaggregated_tables_with_channel_type_filter(self):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[SessionPropertyFilter(key="$channel_type", value="Direct", operator="exact", type="session")],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        pre_agg_builder = runner.preaggregated_query_builder
        assert pre_agg_builder.can_use_preaggregated_tables()

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    @snapshot_clickhouse_queries
    def test_web_overview_with_channel_type_filter_execution(self):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[SessionPropertyFilter(key="$channel_type", value="Direct", operator="exact", type="session")],
            modifiers=HogQLQueryModifiers(useWebAnalyticsPreAggregatedTables=True),
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)

        assert runner.preaggregated_query_builder.can_use_preaggregated_tables()

    @time_machine.travel("2023-12-15T12:00:00Z", tick=False)
    def test_preaggregated_queries_use_utc_filtering(self) -> None:
        # Set team timezone to something other than UTC
        self.team.timezone = "America/New_York"  # UTC-5 (or UTC-4 during DST)
        self.team.save()

        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[],
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        job_ids = DimensionalJobIds(stats=[uuid7()], bounces=[uuid7()])
        hogql_query = DimensionalWebOverviewQueryBuilder(runner, job_ids).get_query()

        context_with_tz = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(convertToProjectTimezone=True),
        )
        sql_with_tz, _ = prepare_and_print_ast(hogql_query, context=context_with_tz, dialect="clickhouse")

        context_utc = HogQLContext(
            team_id=self.team.pk,
            enable_select_queries=True,
            modifiers=HogQLQueryModifiers(convertToProjectTimezone=False),
        )
        sql_utc, _ = prepare_and_print_ast(hogql_query, context=context_utc, dialect="clickhouse")

        assert "web_bounces_dimensional_preaggregated.period_bucket, toDateTime64(" in sql_utc
        assert "toTimeZone(web_bounces_dimensional_preaggregated.period_bucket," not in sql_utc

        assert "toTimeZone(web_bounces_dimensional_preaggregated.period_bucket," in sql_with_tz

    def test_convertToProjectTimezone_affects_date_range_calculation(self):
        # Set team to PST timezone
        self.team.timezone = "America/Los_Angeles"  # UTC-8
        self.team.save()

        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[],
        )

        # Test with convertToProjectTimezone=True (should use team timezone for date range)
        modifiers_with_tz = HogQLQueryModifiers(convertToProjectTimezone=True)
        runner_with_tz = WebOverviewQueryRunner(team=self.team, query=query, modifiers=modifiers_with_tz)

        # Test with convertToProjectTimezone=False (should use UTC for date range)
        modifiers_utc = HogQLQueryModifiers(convertToProjectTimezone=False)
        runner_utc = WebOverviewQueryRunner(team=self.team, query=query, modifiers=modifiers_utc)

        # Check that date ranges use different timezones
        assert runner_with_tz.query_date_range._timezone_info == ZoneInfo("America/Los_Angeles")
        assert runner_utc.query_date_range._timezone_info == ZoneInfo("UTC")

        # Verify the actual datetime calculations differ by the timezone offset
        date_with_tz = runner_with_tz.query_date_range.date_from()
        date_utc = runner_utc.query_date_range.date_from()

        # November 1, 2023 was PDT (UTC-7), so "2023-11-01" parsed in PDT becomes 07:00 UTC
        # date_utc (UTC 00:00) - date_with_tz (PDT 00:00 = UTC 07:00) = -7 hours
        assert (date_utc - date_with_tz).total_seconds() == -7 * 3600

        # The key verification: both dates represent the same calendar date but different UTC times
        # This ensures that convertToProjectTimezone=False properly forces UTC date range calculation
        assert date_with_tz.tzinfo.key == "America/Los_Angeles"  # Team timezone used
        assert date_utc.tzinfo.key == "UTC"  # UTC timezone used

        # Both represent "2023-11-01" in their respective timezones but different absolute times
        assert date_with_tz.date() == date_utc.date()  # Same calendar date
        assert date_with_tz != date_utc  # Different absolute times

    @snapshot_clickhouse_queries
    def test_convertToProjectTimezone_date_range_sql_snapshot(self):
        self.team.timezone = "America/Los_Angeles"
        self.team.save()

        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2023-11-01", date_to="2023-11-30"),
            properties=[],
        )

        # Test with convertToProjectTimezone=True (should use team timezone for date range)
        modifiers_with_tz = HogQLQueryModifiers(convertToProjectTimezone=True)
        runner_with_tz = WebOverviewQueryRunner(team=self.team, query=query, modifiers=modifiers_with_tz)

        # Test with convertToProjectTimezone=False (should use UTC for date range)
        modifiers_utc = HogQLQueryModifiers(convertToProjectTimezone=False)
        runner_utc = WebOverviewQueryRunner(team=self.team, query=query, modifiers=modifiers_utc)

        # Generate SQL to capture in snapshots - the date boundaries should be different
        runner_with_tz.calculate()
        runner_utc.calculate()

        # Verify timezone info is used correctly in date range calculation
        tz_date_range = runner_with_tz.query_date_range
        utc_date_range = runner_utc.query_date_range

        # Team timezone should be used when convertToProjectTimezone=True
        assert tz_date_range.date_from().tzinfo.key == "America/Los_Angeles"
        # UTC should be used when convertToProjectTimezone=False
        assert utc_date_range.date_from().tzinfo.key == "UTC"

    def test_compare_to_date_range_respects_convertToProjectTimezone(self):
        self.team.timezone = "Asia/Tokyo"
        self.team.save()

        query = WebOverviewQuery(
            dateRange=DateRange(date_from="-24h"),
            properties=[],
            compareFilter=CompareFilter(compare=True),
        )

        # Test with UTC modifier - both main and compare date ranges should use UTC
        modifiers_utc = HogQLQueryModifiers(convertToProjectTimezone=False)
        runner_utc = WebOverviewQueryRunner(team=self.team, query=query, modifiers=modifiers_utc)

        assert runner_utc.query_date_range._timezone_info == ZoneInfo("UTC")
        assert runner_utc.query_compare_to_date_range._timezone_info == ZoneInfo("UTC")

        # Test with team timezone - both should use team timezone
        modifiers_tz = HogQLQueryModifiers(convertToProjectTimezone=True)
        runner_tz = WebOverviewQueryRunner(team=self.team, query=query, modifiers=modifiers_tz)

        assert runner_tz.query_date_range._timezone_info == ZoneInfo("Asia/Tokyo")
        assert runner_tz.query_compare_to_date_range._timezone_info == ZoneInfo("Asia/Tokyo")

    @parameterized.expand(
        [
            (IntervalType.HOUR, IntervalType.HOUR),
            (IntervalType.DAY, IntervalType.DAY),
            (None, IntervalType.DAY),
        ]
    )
    def test_query_date_range_uses_query_interval(self, query_interval, expected_interval):
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="-24h"),
            properties=[],
            interval=query_interval,
        )
        runner = WebOverviewQueryRunner(team=self.team, query=query)
        assert runner.query_date_range._interval == expected_interval

    @parameterized.expand(
        [
            ("today_by_hour", "dStart", IntervalType.HOUR),
            ("month_to_date_by_day", "mStart", IntervalType.DAY),
            ("last_7_days_by_hour", "-7d", IntervalType.HOUR),
        ]
    )
    @time_machine.travel("2024-05-16T14:20:00Z", tick=False)
    def test_compare_window_is_sized_to_the_elapsed_current_period(
        self, _name: str, date_from: str, interval: IntervalType
    ) -> None:
        runner = WebOverviewQueryRunner(
            team=self.team,
            query=WebOverviewQuery(
                dateRange=DateRange(date_from=date_from),
                interval=interval,
                properties=[],
                compareFilter=CompareFilter(compare=True),
            ),
        )

        current = runner.query_date_range
        previous = runner.query_compare_to_date_range
        assert previous is not None

        assert previous.date_to() - previous.date_from() == current.date_to() - current.date_from()
        assert previous.date_to() < current.date_from()

    @parameterized.expand(
        [
            # (name, hours_delta, explicit_date_to, expected_is_recent)
            ("1_hour_no_explicit_date_to", 1, False, True),
            ("6_hours_no_explicit_date_to", 6, False, True),
            ("7_hours_no_explicit_date_to", 7, False, False),
            ("24_hours_no_explicit_date_to", 24, False, False),
            ("1_hour_with_explicit_date_to", 1, True, False),
            ("6_hours_with_explicit_date_to", 6, True, False),
        ]
    )
    def test_is_recent_relative_date_range(self, _name, hours_delta, explicit_date_to, expected_is_recent):
        now = datetime(2025, 1, 31, 12, 0, 0, tzinfo=UTC)
        date_from = now - timedelta(hours=hours_delta)

        query = WebOverviewQuery(
            dateRange=DateRange(date_to=now.isoformat() if explicit_date_to else None),
            properties=[],
        )

        runner = MagicMock()
        runner.query = query
        runner.team = self.team
        runner.modifiers = HogQLQueryModifiers(convertToProjectTimezone=False)

        mock_date_range = MagicMock()
        mock_date_range.date_from.return_value = date_from
        mock_date_range.date_to.return_value = now
        runner.query_date_range = mock_date_range
        runner.query_compare_to_date_range = None

        builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertEqual(builder._is_recent_relative_date_range(), expected_is_recent)

    def test_can_use_preaggregated_tables_rejects_recent_relative_date_range(self):
        now = datetime(2025, 1, 31, 12, 0, 0, tzinfo=UTC)
        date_from = now - timedelta(hours=3)

        query = WebOverviewQuery(
            dateRange=DateRange(),  # No explicit date_to means query ends at "now"
            properties=[],
        )

        runner = MagicMock()
        runner.query = query
        runner.team = self.team
        runner.modifiers = HogQLQueryModifiers(convertToProjectTimezone=False)

        mock_date_range = MagicMock()
        mock_date_range.date_from.return_value = date_from
        mock_date_range.date_to.return_value = now
        runner.query_date_range = mock_date_range
        runner.query_compare_to_date_range = None

        builder = WebOverviewPreAggregatedQueryBuilder(runner)
        self.assertFalse(builder.can_use_preaggregated_tables())


class TestWebOverviewNoJoinFastPath(ClickhouseTestMixin, APIBaseTest):
    QUERY_TIMESTAMP = "2025-01-29"

    @override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[], WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=0)
    @time_machine.travel(QUERY_TIMESTAMP, tick=False)
    def test_conversion_goal_with_legacy_session_id(self) -> None:
        team, _ = Team.objects.get_or_create(
            id=2, defaults={"organization": self.organization, "project": self.team.project}
        )
        test_run_id = str(uuid7())
        _create_person(team_id=team.pk, distinct_ids=[test_run_id])
        for event in ["$pageview", "signup"]:
            _create_event(
                team=team,
                event=event,
                distinct_id=test_run_id,
                timestamp="2025-01-10T12:00:00Z",
                properties={
                    "$session_id": f"legacy-{test_run_id}",
                    "$current_url": "https://example.com/",
                    "test_run_id": test_run_id,
                },
            )

        response = WebOverviewQueryRunner(
            team=team,
            query=WebOverviewQuery(
                dateRange=DateRange(date_from="2025-01-08", date_to="2025-01-15"),
                properties=[EventPropertyFilter(key="test_run_id", value=test_run_id, operator=PropertyOperator.EXACT)],
                filterTestAccounts=False,
                conversionGoal=CustomEventConversionGoal(customEventName="signup"),
                modifiers=HogQLQueryModifiers(sessionTableVersion=SessionTableVersion.V1),
            ),
        ).calculate()

        assert {item.key: item.value for item in response.results} == {
            "visitors": 1,
            "total conversions": 1,
            "unique conversions": 1,
            "conversion rate": 100,
        }

    def _create_pageviews(self) -> tuple[str, str, str]:
        s1, s2, s3 = str(uuid7("2025-01-10")), str(uuid7("2025-01-11")), str(uuid7("2025-01-12"))
        for distinct_id, session_id, timestamps in [
            ("user_a", s1, ["2025-01-10T10:00:00Z", "2025-01-10T10:05:00Z", "2025-01-10T10:20:00Z"]),
            ("user_a", s2, ["2025-01-11T09:00:00Z"]),
            ("user_b", s3, ["2025-01-12T12:00:00Z", "2025-01-12T12:00:30Z"]),
        ]:
            with time_machine.travel(timestamps[0], tick=False):
                _create_person(team_id=self.team.pk, distinct_ids=[distinct_id])
            for ts in timestamps:
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id=distinct_id,
                    timestamp=ts,
                    properties={"$session_id": session_id, "$current_url": "https://example.com/"},
                )
        # Sessionless (server-side) pageview: the join path drops it via the session
        # start HAVING, so the no-join events side must exclude it explicitly.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="user_b",
            timestamp="2025-01-12T13:00:00Z",
            properties={"$current_url": "https://example.com/"},
        )
        return s1, s2, s3

    def _make_runner(self, **query_kwargs) -> WebOverviewQueryRunner:
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2025-01-08", date_to="2025-01-15"),
            properties=query_kwargs.pop("properties", []),
            **query_kwargs,
        )
        return WebOverviewQueryRunner(team=self.team, query=query)

    @parameterized.expand([(True,), (False,)])
    def test_no_join_results_match_join_path(self, compare: bool):
        self._create_pageviews()

        kwargs = {"compareFilter": CompareFilter(compare=True)} if compare else {}
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk]):
                fast_runner = self._make_runner(**kwargs)
                assert fast_runner.should_skip_session_join
                fast_results = fast_runner.calculate().results

            join_runner = self._make_runner(**kwargs)
            assert not join_runner.should_skip_session_join
            join_results = join_runner.calculate().results

        assert [item.key for item in fast_results] == [item.key for item in join_results]
        for fast, join in zip(fast_results, join_results):
            assert fast.value == join.value, f"{fast.key}: {fast.value} != {join.value}"
            assert fast.previous == join.previous, f"{fast.key} previous: {fast.previous} != {join.previous}"

    @parameterized.expand(
        [
            ("clean_query", {}, True),
            (
                "event_property_filter",
                {"properties": [EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/")]},
                False,
            ),
            ("conversion_goal", {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")}, False),
            # Sampling is not applied by web analytics runners, so a sampling
            # object on the query — the frontend historically attached a dormant
            # {enabled: false, forceSamplingRate: 1/10} to every tile — must not
            # kick eligible queries off the fast path.
            (
                "dormant_sampling_object_ignored",
                {
                    "sampling": WebAnalyticsSampling(
                        enabled=False, forceSamplingRate=SamplingRate(numerator=1, denominator=10)
                    )
                },
                True,
            ),
            ("sampling_enabled_ignored", {"sampling": WebAnalyticsSampling(enabled=True)}, True),
            ("sampling_factor_ignored", {"samplingFactor": 0.1}, True),
        ]
    )
    def test_no_join_eligibility(self, _name: str, query_kwargs: dict, expected: bool):
        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk]):
            runner = self._make_runner(**query_kwargs)
            assert runner.should_skip_session_join == expected

    def _create_autocapture_in_single_pageview_session(self, session_id: str):
        # The single-pageview session of user_a would be a bounce; an autocapture makes it not one,
        # and that event is not a pageview, so the sessionless shape has to scan every event type.
        _create_event(
            team=self.team,
            event="$autocapture",
            distinct_id="user_a",
            timestamp="2025-01-11T09:00:05Z",
            properties={"$session_id": session_id, "$current_url": "https://example.com/"},
        )

    def _make_sessionless_runner(self, **query_kwargs) -> WebOverviewQueryRunner:
        return self._make_runner(modifiers=HogQLQueryModifiers(webAnalyticsSessionlessShape=True), **query_kwargs)

    @parameterized.expand([(True,), (False,)])
    def test_sessionless_results_match_join_path(self, compare: bool):
        _, single_pageview_session, _ = self._create_pageviews()
        self._create_autocapture_in_single_pageview_session(single_pageview_session)

        kwargs = {"compareFilter": CompareFilter(compare=True)} if compare else {}
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            fast_runner = self._make_sessionless_runner(**kwargs)
            assert fast_runner.should_use_sessionless_shape
            fast_results = fast_runner.calculate().results

            join_runner = self._make_runner(**kwargs)
            assert not join_runner.should_use_sessionless_shape
            join_results = join_runner.calculate().results

        assert [item.key for item in fast_results] == [item.key for item in join_results]
        for fast, join in zip(fast_results, join_results):
            assert fast.value == join.value, f"{fast.key}: {fast.value} != {join.value}"
            assert fast.previous == join.previous, f"{fast.key} previous: {fast.previous} != {join.previous}"

    @parameterized.expand(
        [
            ("clean_query", {}, True),
            (
                "event_property_filter",
                {"properties": [EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/")]},
                False,
            ),
            ("conversion_goal", {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")}, False),
        ]
    )
    def test_sessionless_eligibility(self, _name: str, query_kwargs: dict, expected: bool):
        assert self._make_sessionless_runner(**query_kwargs).should_use_sessionless_shape == expected
        assert not self._make_runner(**query_kwargs).should_use_sessionless_shape

    def test_sessionless_counts_a_mid_session_identify_as_one_visitor(self):
        identifying_session, later_session = str(uuid7("2025-01-13")), str(uuid7("2025-01-14"))
        _create_person(team_id=self.team.pk, distinct_ids=["anon_c"])
        _create_person(team_id=self.team.pk, distinct_ids=["user_c"])
        for distinct_id, session_id, timestamp in [
            ("anon_c", identifying_session, "2025-01-13T10:00:00Z"),
            ("user_c", identifying_session, "2025-01-13T10:05:00Z"),
            ("user_c", later_session, "2025-01-14T10:00:00Z"),
        ]:
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=distinct_id,
                timestamp=timestamp,
                properties={"$session_id": session_id, "$current_url": "https://example.com/"},
            )
        flush_persons_and_events()
        create_person_id_override_by_distinct_id("anon_c", "user_c", self.team.pk)

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            sessionless = self._make_sessionless_runner().calculate().results
            join = (
                self._make_runner(
                    modifiers=HogQLQueryModifiers(
                        personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
                    )
                )
                .calculate()
                .results
            )

        def visitors(results) -> float:
            return next(item.value for item in results if item.key == "visitors")

        assert (visitors(sessionless), visitors(join)) == (1, 1)

    def test_no_join_ineligible_when_team_not_allowlisted_or_test_filters_apply(self):
        runner = self._make_runner()
        assert not runner.should_skip_session_join

        self.team.test_account_filters = [
            {"key": "email", "value": "@posthog.com", "operator": "not_icontains", "type": "person"}
        ]
        self.team.save()
        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk]):
            runner = self._make_runner(filterTestAccounts=True)
            assert not runner.should_skip_session_join


@pytest.mark.usefixtures("unittest_snapshot")
class TestWebOverviewSessionIdSetFastPath(ClickhouseTestMixin, APIBaseTest):
    QUERY_TIMESTAMP = "2025-01-29"
    snapshot: Any

    def _create_pageviews(self):
        s1, s2, s3 = str(uuid7("2025-01-10")), str(uuid7("2025-01-11")), str(uuid7("2025-01-12"))
        for distinct_id, session_id, path_timestamps in [
            ("user_a", s1, [("/pricing", "2025-01-10T10:00:00Z"), ("/docs", "2025-01-10T10:05:00Z")]),
            ("user_a", s2, [("/docs", "2025-01-11T09:00:00Z")]),
            ("user_b", s3, [("/pricing", "2025-01-12T12:00:00Z"), ("/pricing", "2025-01-12T12:00:30Z")]),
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
                        "$current_url": f"https://example.com{pathname}",
                    },
                )
        # A matching pageview with a malformed (non-UUID) session id: the join path
        # leaves it unmatched; the session-id-set id set must drop it instead of feeding
        # a toUUID() conversion that aborts the whole query.
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="user_b",
            timestamp="2025-01-12T13:00:00Z",
            properties={"$session_id": "legacy-session", "$pathname": "/pricing"},
        )

    def _make_runner(self, **query_kwargs) -> WebOverviewQueryRunner:
        query = WebOverviewQuery(
            dateRange=DateRange(date_from="2025-01-08", date_to="2025-01-15"),
            properties=query_kwargs.pop(
                "properties",
                [EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/pricing")],
            ),
            **query_kwargs,
        )
        return WebOverviewQueryRunner(team=self.team, query=query)

    @parameterized.expand([(True,), (False,)])
    def test_session_id_set_results_match_join_path(self, compare: bool):
        self._create_pageviews()

        kwargs = {"compareFilter": CompareFilter(compare=True)} if compare else {}
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                fast_runner = self._make_runner(**kwargs)
                assert fast_runner.should_use_session_id_set
                assert not fast_runner.should_skip_session_join
                fast_results = fast_runner.calculate().results

            join_runner = self._make_runner(**kwargs)
            assert not join_runner.should_use_session_id_set
            join_results = join_runner.calculate().results

        assert [item.key for item in fast_results] == [item.key for item in join_results]
        for fast, join in zip(fast_results, join_results):
            assert fast.value == join.value, f"{fast.key}: {fast.value} != {join.value}"
            assert fast.previous == join.previous, f"{fast.key} previous: {fast.previous} != {join.previous}"

    @parameterized.expand(
        [
            ("event_property_filter", {}, True),
            ("no_filters", {"properties": []}, False),
            (
                "session_property_filter",
                {
                    "properties": [
                        SessionPropertyFilter(key="$channel_type", operator=PropertyOperator.EXACT, value="Direct")
                    ]
                },
                False,
            ),
            (
                "mixed_filters",
                {
                    "properties": [
                        EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/pricing"),
                        SessionPropertyFilter(key="$channel_type", operator=PropertyOperator.EXACT, value="Direct"),
                    ]
                },
                False,
            ),
            ("conversion_goal", {"conversionGoal": CustomEventConversionGoal(customEventName="purchase")}, False),
            # Sampling fields are accepted-but-ignored no-ops across web analytics,
            # so they must not kick eligible queries off the session-id-set path.
            ("sampling_enabled_ignored", {"sampling": WebAnalyticsSampling(enabled=True)}, True),
            ("sampling_factor_ignored", {"samplingFactor": 0.1}, True),
        ]
    )
    def test_session_id_set_eligibility(self, _name: str, query_kwargs: dict, expected: bool):
        with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
            runner = self._make_runner(**query_kwargs)
            assert runner.should_use_session_id_set == expected

    @parameterized.expand(
        [
            ("flag_expands_beyond_allowlist", False, True, True),
            ("flag_off_fails_closed", False, False, False),
            ("allowlist_independent_of_flag", True, False, True),
            ("flag_evaluation_error_fails_closed", False, RuntimeError("flag service down"), False),
        ]
    )
    def test_session_id_set_feature_flag_gating(
        self, _name: str, in_allowlist: bool, flag_behavior: bool | Exception, expected: bool
    ):
        allowlist = [self.team.pk] if in_allowlist else []
        flag_mock_kwargs = (
            {"side_effect": flag_behavior} if isinstance(flag_behavior, Exception) else {"return_value": flag_behavior}
        )
        with (
            override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=allowlist),
            patch(
                "products.web_analytics.backend.hogql_queries.first_pageview_flag.posthoganalytics.feature_enabled",
                **flag_mock_kwargs,
            ),
        ):
            runner = self._make_runner(
                properties=[EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/pricing")]
            )
            assert runner.should_use_session_id_set == expected

    @parameterized.expand(
        [
            ("flag_on_with_session_filter", True, "session", None, True),
            ("flag_off", False, "session", None, False),
            ("flag_on_without_session_filter", True, "event", None, False),
            ("query_modifier_wins_over_flag", True, "session", False, False),
        ]
    )
    def test_session_filter_global_join_feature_flag_gating(
        self, _name: str, flag_on: bool, filter_type: str, requested: bool | None, expected: bool
    ):
        property_filter = (
            SessionPropertyFilter(key="$entry_referring_domain", operator=PropertyOperator.EXACT, value="a.example.com")
            if filter_type == "session"
            else EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/pricing")
        )
        with patch(
            "products.web_analytics.backend.hogql_queries.first_pageview_flag.posthoganalytics.feature_enabled",
            return_value=flag_on,
        ):
            runner = self._make_runner(
                properties=[property_filter],
                modifiers=HogQLQueryModifiers(sessionFilterGlobalJoin=requested),
            )
        assert bool(runner.modifiers.sessionFilterGlobalJoin) == expected

    def test_session_filter_global_join_follows_dashboard_session_filter(self):
        with patch(
            "products.web_analytics.backend.hogql_queries.first_pageview_flag.posthoganalytics.feature_enabled",
            return_value=True,
        ):
            runner = self._make_runner(
                properties=[EventPropertyFilter(key="$pathname", operator=PropertyOperator.EXACT, value="/pricing")]
            )
            assert not runner.modifiers.sessionFilterGlobalJoin
            runner.apply_dashboard_filters(
                DashboardFilter(
                    properties=[
                        SessionPropertyFilter(
                            key="$entry_referring_domain", operator=PropertyOperator.EXACT, value="a.example.com"
                        )
                    ]
                )
            )
        assert runner.modifiers.sessionFilterGlobalJoin

    @parameterized.expand(
        [
            (
                "event_test_filter",
                [{"key": "$host", "type": "event", "operator": "exact", "value": "example.com"}],
                True,
            ),
            (
                "person_test_filter",
                [{"key": "email", "type": "person", "operator": "not_icontains", "value": "@posthog.com"}],
                True,
            ),
            ("cohort_test_filter", [{"key": "id", "type": "cohort", "value": 1}], False),
        ]
    )
    def test_session_id_set_supports_event_and_person_test_account_filters(self, _name, filters, expected):
        self.team.test_account_filters = filters
        self.team.save()
        with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
            runner = self._make_runner(filterTestAccounts=True)
            assert runner.should_use_session_id_set == expected

    def test_session_id_set_with_test_filters_matches_join_path(self):
        self._create_pageviews()
        self.team.test_account_filters = [
            {"key": "$pathname", "type": "event", "operator": "not_icontains", "value": "/docs"}
        ]
        self.team.save()

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                fast_runner = self._make_runner(filterTestAccounts=True)
                assert fast_runner.should_use_session_id_set
                fast_results = fast_runner.calculate().results
            join_results = self._make_runner(filterTestAccounts=True).calculate().results

        for fast, join in zip(fast_results, join_results):
            assert fast.value == join.value, f"{fast.key}: {fast.value} != {join.value}"

    @parameterized.expand(
        [
            ("unfiltered", [], False),
            ("unfiltered_compare", [], True),
            ("filtered", None, False),
        ]
    )
    def test_session_restriction_keeps_join_results(self, _name: str, properties: Optional[list], compare: bool):
        self._create_pageviews()
        # Sessions with only server-side events: the restriction drops them from the sessions side.
        for day in ("2025-01-09", "2025-01-10", "2025-01-11", "2025-01-12", "2025-01-13"):
            _create_event(
                team=self.team,
                event="$ai_generation",
                distinct_id="user_a",
                timestamp=f"{day}T08:00:00Z",
                properties={"$session_id": str(uuid7(day))},
            )
        kwargs: dict[str, Any] = {"compareFilter": CompareFilter(compare=True)} if compare else {}
        if properties is not None:
            kwargs["properties"] = properties

        def run(restrict: bool) -> tuple[list, str]:
            executed_sql: list[str] = []

            def record_sql(*args, **query_kwargs):
                response = execute_hogql_query(*args, **query_kwargs)
                if query_kwargs.get("query_type") == "web_overview_query":
                    executed_sql.append(" ".join((response.clickhouse or "").split()))
                return response

            with (
                patch.object(WebOverviewQueryRunner, "_session_restriction_flag_enabled", restrict),
                patch(
                    "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_RESTRICTION_MIN_SESSIONS_IN_RANGE",
                    0,
                ),
                patch(
                    "products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query",
                    side_effect=record_sql,
                ),
            ):
                results = self._make_runner(**kwargs).calculate().results
            assert len(executed_sql) == 1
            return [(r.key, r.value, r.previous) for r in results], executed_sql[0]

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            restricted, restricted_sql = run(True)
            unrestricted, unrestricted_sql = run(False)

        assert "globalIn(raw_sessions.session_id_v7" in restricted_sql, restricted_sql
        assert "globalIn(raw_sessions.session_id_v7" not in unrestricted_sql, unrestricted_sql
        assert restricted == unrestricted

    def test_session_id_set_requires_team_allowlist(self):
        runner = self._make_runner()
        assert not runner.should_use_session_id_set

    def test_session_id_set_pushes_id_filter_below_session_aggregation(self):
        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                runner = self._make_runner()
                context = HogQLContext(
                    team_id=self.team.pk,
                    enable_select_queries=True,
                    modifiers=HogQLQueryModifiers(sessionIdPushdown=True),
                )
                sql, _ = prepare_and_print_ast(runner.to_query(), context=context, dialect="clickhouse")

        # The rewrite is fail-open, so without this assertion a silent break would
        # keep results correct while regressing the sessions scan back to
        # aggregating every session in range.
        assert "globalIn(raw_sessions.session_id_v7" in sql
        # The pushdown must MOVE the id filter, not copy it: a retained outer
        # predicate makes ClickHouse execute the identical GLOBAL IN id-subquery
        # twice — one extra full filtered-events scan per query.
        assert sql.count("globalIn(") == 1
        # Full-shape lock on the generated SQL, complementing the targeted
        # assertions above — any change to the rendered fast-path query shows up
        # in review as a snapshot diff.
        generalized = self.generalize_sql(sql)
        assert generalized == self.sql_snapshot(generalized)

    def test_session_id_set_executes_with_pushdown_modifier_and_tag(self):
        # The fast path only pays off if _calculate actually flips the
        # sessionIdPushdown modifier on the executed query — the rewrite fails
        # open, so dropping the modifier wiring would keep every parity test
        # green while silently regressing the sessions scan.
        self._create_pageviews()
        calls: list[tuple[Optional[str], Optional[HogQLQueryModifiers]]] = []

        def record_calls(*args, **kwargs):
            calls.append((kwargs.get("query_type"), kwargs.get("modifiers")))
            return execute_hogql_query(*args, **kwargs)

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                with patch(
                    "products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query",
                    side_effect=record_calls,
                ):
                    self._make_runner().calculate()

        main_calls = [c for c in calls if c[0] == "web_overview_session_id_set_query"]
        assert len(main_calls) == 1, calls
        modifiers = main_calls[0][1]
        assert modifiers is not None and modifiers.sessionIdPushdown is True

    def test_session_id_set_falls_back_to_join_when_preflight_query_fails(self):
        self._create_pageviews()
        calls: list[Optional[str]] = []

        def fail_preflight(*args, **kwargs):
            if kwargs.get("query_type") == "web_overview_session_id_set_preflight":
                raise Exception("clickhouse unavailable")
            calls.append(kwargs.get("query_type"))
            return execute_hogql_query(*args, **kwargs)

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                # The preflight executes from the shared base module; the main
                # query from the runner module — both must be intercepted.
                with (
                    patch(
                        "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.execute_hogql_query",
                        side_effect=fail_preflight,
                    ),
                    patch(
                        "products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query",
                        side_effect=fail_preflight,
                    ),
                ):
                    runner = self._make_runner()
                    fallback_results = runner.calculate().results
                    assert runner._session_id_set_selectivity_ok is False

            join_results = self._make_runner().calculate().results

        # The fallback must be observable, not just an internal flag: the main
        # query has to run as the plain join (results alone can't distinguish the
        # branches — the two paths are result-equivalent by design).
        assert calls == ["web_overview_query"]
        for fallback, join in zip(fallback_results, join_results):
            assert fallback.value == join.value, f"{fallback.key}: {fallback.value} != {join.value}"

    def test_session_id_set_falls_back_to_join_when_filter_is_unselective(self):
        self._create_pageviews()
        calls: list[Optional[str]] = []

        def record_calls(*args, **kwargs):
            calls.append(kwargs.get("query_type"))
            return execute_hogql_query(*args, **kwargs)

        with time_machine.travel(self.QUERY_TIMESTAMP, tick=False):
            with override_settings(WEB_ANALYTICS_SESSION_ID_SET_TEAM_IDS=[self.team.pk]):
                with patch(
                    "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.SESSION_ID_SET_MAX_MATCHING_SESSIONS",
                    0,
                ):
                    # The preflight executes from the shared base module; the main
                    # query from the runner module — record both.
                    with (
                        patch(
                            "products.web_analytics.backend.hogql_queries.web_analytics_query_runner.execute_hogql_query",
                            side_effect=record_calls,
                        ),
                        patch(
                            "products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query",
                            side_effect=record_calls,
                        ),
                    ):
                        runner = self._make_runner()
                        gated_results = runner.calculate().results
                        assert runner._session_id_set_selectivity_ok is False

            join_results = self._make_runner().calculate().results

        # Over-cap must observably serve the join — this is the memory guard
        # against shipping unbounded GLOBAL IN sets to shards.
        assert calls == ["web_overview_session_id_set_preflight", "web_overview_query"]
        for gated, join in zip(gated_results, join_results):
            assert gated.value == join.value, f"{gated.key}: {gated.value} != {join.value}"


class TestWebOverviewNoJoinRolloutPercent(ClickhouseTestMixin, APIBaseTest):
    def _runner(self) -> WebOverviewQueryRunner:
        query = WebOverviewQuery(dateRange=DateRange(date_from="-7d"), properties=[])
        return WebOverviewQueryRunner(team=self.team, query=query)

    def test_percent_rollout_buckets_deterministically_by_team(self):
        bucket = self.team.pk % 100
        cases = [
            (0, False),
            (bucket, False),
            (bucket + 1, True),
            (100, True),
        ]
        for percent, expected in cases:
            with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[], WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=percent):
                assert self._runner().should_skip_session_join == expected, f"percent={percent}"

    def test_allowlist_wins_regardless_of_percent(self):
        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk], WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=0):
            assert self._runner().should_skip_session_join

    def test_no_join_executions_emit_their_own_query_type_tag(self):
        from posthog.hogql import query as hogql_query_module

        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[self.team.pk], WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=0):
            with patch(
                "products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query",
                wraps=hogql_query_module.execute_hogql_query,
            ) as spy:
                self._runner().calculate()
        assert spy.call_args.kwargs["query_type"] == "web_overview_no_join_query"

        with override_settings(WEB_ANALYTICS_NO_JOIN_TEAM_IDS=[], WEB_ANALYTICS_NO_JOIN_ROLLOUT_PERCENT=0):
            with patch(
                "products.web_analytics.backend.hogql_queries.web_overview.execute_hogql_query",
                wraps=hogql_query_module.execute_hogql_query,
            ) as spy:
                self._runner().calculate()
        assert spy.call_args.kwargs["query_type"] == "web_overview_query"
