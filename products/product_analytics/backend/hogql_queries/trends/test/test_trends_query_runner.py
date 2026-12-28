import re
import zoneinfo
import itertools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any, Optional

import pytest
import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_flag_evaluations,
    _create_person,
    also_test_with_materialized_columns,
    flush_persons_and_events,
    materialized,
    snapshot_clickhouse_queries,
)
from unittest.mock import MagicMock, call, patch

from django.test import override_settings

from parameterized import parameterized
from pydantic import ValidationError
from rest_framework.exceptions import ValidationError as DRFValidationError

from posthog.schema import (
    ActionsNode,
    BaseMathType,
    Breakdown,
    BreakdownFilter,
    BreakdownItem,
    BreakdownType,
    ChartDisplayType,
    CompareFilter,
    CompareItem,
    CountPerActorMathType,
    DateRange,
    DayItem,
    EventMetadataPropertyFilter,
    EventPropertyFilter,
    EventsNode,
    FilterLogicalOperator,
    GroupMathType,
    GroupNode,
    HogQLQueryModifiers,
    InCohortVia,
    IntervalType,
    MathGroupTypeIndex,
    MetricSummary,
    MultipleBreakdownType,
    PersonPropertyFilter,
    PersonsOnEventsMode,
    PropertyMathType,
    PropertyOperator,
    Series as InsightActorsQuerySeries,
    TrendsFilter,
    TrendsFormulaNode,
    TrendsQuery,
    TrendsQueryResponse,
)

from posthog.hogql import ast
from posthog.hogql.constants import MAX_SELECT_RETURNED_ROWS, LimitContext
from posthog.hogql.database.database import Database
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.multi_query import SharingQuery
from posthog.hogql.multi_query_execution import MultiQueryExecutor, SharedOutcome
from posthog.hogql.query import HogQLQueryExecutor, execute_hogql_query
from posthog.hogql.query_stats import query_stats_scope

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.client.execute import sync_execute
from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.hogql_queries.utils.breakdowns import (
    BREAKDOWN_NULL_DISPLAY,
    BREAKDOWN_NULL_STRING_LABEL,
    BREAKDOWN_OTHER_DISPLAY,
    BREAKDOWN_OTHER_STRING_LABEL,
)
from posthog.models.event.util import bulk_create_events
from posthog.models.group.util import create_group
from posthog.models.team.team import Team, WeekStartDay
from posthog.settings import HOGQL_INCREASED_MAX_EXECUTION_TIME
from posthog.test.test_utils import create_group_type_mapping_without_created_at

from products.actions.backend.facade.testing import create_action
from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.facade.enums import PropertyDefinitionType, PropertyType
from products.event_definitions.backend.facade.testing import (
    create_property_definition,
    property_definition_exists,
    set_property_type,
)
from products.feature_flags.backend.facade.enums import FlagEvaluationsMode
from products.feature_flags.backend.models.organization_feature_flags_config import OrganizationFeatureFlagsConfig
from products.product_analytics.backend.hogql_queries.trends.trends_query_runner import TrendsQueryRunner


def _flag_call_event_series(team: Team, flag_keys: list[str]) -> EventsNode:
    return EventsNode(
        event="$feature_flag_called",
        properties=[EventPropertyFilter(key="$feature_flag", value=flag_keys, operator=PropertyOperator.EXACT)],
    )


def _flag_call_action_series(team: Team, flag_keys: list[str]) -> ActionsNode:
    action = create_action(
        team=team,
        name="called a flag",
        steps_json=[
            {
                "event": "$feature_flag_called",
                "properties": [{"key": "$feature_flag", "type": "event", "value": flag_key, "operator": "exact"}],
            }
            for flag_key in flag_keys
        ],
    )
    return ActionsNode(id=action.id)


@dataclass
class Series:
    event: str
    timestamps: list[str]


@dataclass
class GroupTestProperties:
    group0_properties: Optional[dict[str, str | int]] = None
    group1_properties: Optional[dict[str, str | int]] = None
    group2_properties: Optional[dict[str, str | int]] = None
    group3_properties: Optional[dict[str, str | int]] = None
    group4_properties: Optional[dict[str, str | int]] = None


@dataclass
class SeriesFixture:
    distinct_id: str
    events: list[Series]
    properties: dict[str, str | int]
    group_properties: Optional[GroupTestProperties] = None


@override_settings(IN_UNIT_TESTING=True)
class TestTrendsQueryRunner(ClickhouseTestMixin, APIBaseTest):
    maxDiff = None

    default_date_from = "2020-01-09"
    default_date_to = "2020-01-19"

    def _create_events(self, data: list[SeriesFixture]):
        person_result = []
        properties_to_create: dict[str, PropertyType] = {}
        for person in data:
            first_timestamp = person.events[0].timestamps[0]

            for key, value in person.properties.items():
                if key not in properties_to_create:
                    if isinstance(value, bool):
                        type = PropertyType.Boolean
                    elif isinstance(value, int):
                        type = PropertyType.Numeric
                    else:
                        type = PropertyType.String
                    properties_to_create[key] = type

            with time_machine.travel(first_timestamp, tick=False):
                person_result.append(
                    _create_person(
                        team_id=self.team.pk,
                        distinct_ids=[person.distinct_id],
                        properties={
                            "name": person.distinct_id,
                            **({"email": "test@posthog.com"} if person.distinct_id == "p1" else {}),
                        },
                    )
                )
            for event in person.events:
                for timestamp in event.timestamps:
                    _create_event(
                        team=self.team,
                        event=event.event,
                        distinct_id=person.distinct_id,
                        timestamp=timestamp,
                        properties=person.properties,
                    )

        for key, value in properties_to_create.items():
            create_property_definition(team_id=self.team.id, name=key, property_type=value)

        return person_result

    def _create_test_events(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$browser": "Chrome", "prop": 10, "bool_field": True},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$browser": "Firefox", "prop": 20, "bool_field": False},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={"$browser": "Edge", "prop": 30, "bool_field": True},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$browser": "Safari", "prop": 40, "bool_field": False},
                ),
            ]
        )

    def _create_group(self, **kwargs):
        create_group(**kwargs)
        props = kwargs.get("properties")
        index = kwargs.get("group_type_index")

        if props is not None:
            for key, value in props.items():
                prop_def_exists = property_definition_exists(team_id=self.team.id, name=key)
                if prop_def_exists is False:
                    if isinstance(value, str):
                        type = PropertyType.String
                    elif isinstance(value, bool):
                        type = PropertyType.Boolean
                    elif isinstance(value, int):
                        type = PropertyType.Numeric
                    else:
                        type = PropertyType.String

                    create_property_definition(
                        team_id=self.team.id,
                        name=key,
                        property_type=type,
                        group_type_index=index,
                        type=PropertyDefinitionType.GROUP,
                    )

    def _create_test_groups(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="company", group_type_index=1
        )

        self._create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:5",
            properties={"name": "Hedgeflix", "industry": "finance"},
        )
        self._create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:6",
            properties={"name": "Hedgebox", "industry": "technology"},
        )
        self._create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:7",
            properties={"name": "Hedgebank", "industry": "finance"},
        )
        self._create_group(
            team_id=self.team.pk,
            group_type_index=1,
            group_key="company:10",
            properties={"name": "Hedgeheadquarters", "industry": "service", "employee_count": "50-249"},
        )

    def _create_test_events_for_groups(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$browser": "Chrome", "prop": 10, "bool_field": True, "$group_0": "org:5"},
                    group_properties=GroupTestProperties(
                        group0_properties={"industry": "finance"},
                    ),
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$browser": "Firefox", "prop": 20, "bool_field": False, "$group_0": "org:6"},
                    group_properties=GroupTestProperties(
                        group0_properties={"industry": "technology"},
                    ),
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={
                        "$browser": "Edge",
                        "prop": 30,
                        "bool_field": True,
                        "$group_0": "org:7",
                        "$group_1": "company:10",
                    },
                    group_properties=GroupTestProperties(
                        group0_properties={"industry": "finance"},
                        group1_properties={"industry": "service", "employee_count": "50-249"},
                    ),
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$browser": "Safari", "prop": 40, "bool_field": False, "$group_0": "company:10"},
                    group_properties=GroupTestProperties(
                        group0_properties={"industry": "service", "employee_count": "50-249"},
                    ),
                ),
            ]
        )

    def _create_trends_query(
        self,
        date_from: str,
        date_to: Optional[str],
        interval: IntervalType,
        series: Optional[list[EventsNode | ActionsNode]],
        trends_filters: Optional[TrendsFilter] = None,
        breakdown: Optional[BreakdownFilter] = None,
        compare_filters: Optional[CompareFilter] = None,
        filter_test_accounts: Optional[bool] = None,
        explicit_date: Optional[bool] = None,
        properties: Optional[Any] = None,
    ) -> TrendsQuery:
        query_series: list[EventsNode | ActionsNode] = [EventsNode(event="$pageview")] if series is None else series
        return TrendsQuery(
            dateRange=DateRange(date_from=date_from, date_to=date_to, explicitDate=explicit_date),
            interval=interval,
            series=query_series,
            trendsFilter=trends_filters,
            breakdownFilter=breakdown,
            compareFilter=compare_filters,
            filterTestAccounts=filter_test_accounts,
            properties=properties,
        )

    def _create_query_runner(
        self,
        date_from: str,
        date_to: Optional[str],
        interval: IntervalType,
        series: Optional[list[EventsNode | ActionsNode]],
        trends_filters: Optional[TrendsFilter] = None,
        breakdown: Optional[BreakdownFilter] = None,
        compare_filters: Optional[CompareFilter] = None,
        filter_test_accounts: Optional[bool] = None,
        hogql_modifiers: Optional[HogQLQueryModifiers] = None,
        limit_context: Optional[LimitContext] = None,
        explicit_date: Optional[bool] = None,
        properties: Optional[Any] = None,
    ) -> TrendsQueryRunner:
        query = self._create_trends_query(
            date_from=date_from,
            date_to=date_to,
            interval=interval,
            series=series,
            trends_filters=trends_filters,
            breakdown=breakdown,
            compare_filters=compare_filters,
            filter_test_accounts=filter_test_accounts,
            explicit_date=explicit_date,
            properties=properties,
        )
        return TrendsQueryRunner(team=self.team, query=query, modifiers=hogql_modifiers, limit_context=limit_context)

    def _run_trends_query(
        self,
        date_from: str,
        date_to: Optional[str],
        interval: IntervalType,
        series: Optional[list[EventsNode | ActionsNode]],
        trends_filters: Optional[TrendsFilter] = None,
        breakdown: Optional[BreakdownFilter] = None,
        compare_filters: Optional[CompareFilter] = None,
        properties: Optional[Any] = None,
        *,
        filter_test_accounts: Optional[bool] = None,
        hogql_modifiers: Optional[HogQLQueryModifiers] = None,
        limit_context: Optional[LimitContext] = None,
    ):
        return self._create_query_runner(
            date_from=date_from,
            date_to=date_to,
            interval=interval,
            series=series,
            trends_filters=trends_filters,
            breakdown=breakdown,
            compare_filters=compare_filters,
            properties=properties,
            filter_test_accounts=filter_test_accounts,
            hogql_modifiers=hogql_modifiers,
            limit_context=limit_context,
        ).calculate()

    def _average_by_path(
        self,
        values_by_day_and_path: Mapping[str, Mapping[str, Sequence[float | str | None]]],
        trends_filter: TrendsFilter,
        breakdown_filter: BreakdownFilter,
        flag: str | None = None,
        math_property: str = "duration",
    ) -> TrendsQueryResponse:
        for day, values_by_path in values_by_day_and_path.items():
            for path, values in values_by_path.items():
                for value in values:
                    _create_event(
                        team=self.team,
                        event="page_viewed",
                        distinct_id="user",
                        timestamp=f"{day}T12:00:00Z",
                        properties={"path": path} if value is None else {"path": path, math_property: value},
                    )
        flush_persons_and_events()

        with patch(
            "products.product_analytics.backend.hogql_queries.trends.trends_query_builder.feature_enabled_or_false",
            side_effect=lambda feature_flag, *args, **kwargs: feature_flag == flag,
        ):
            return self._run_trends_query(
                min(values_by_day_and_path),
                max(values_by_day_and_path),
                IntervalType.DAY,
                [EventsNode(event="page_viewed", math=PropertyMathType.AVG, math_property=math_property)],
                trends_filter,
                breakdown_filter,
            )

    @parameterized.expand(
        [
            ("unnamed", {}, None),
            ("custom_name_wins_over_name", {"name": "Views", "custom_name": "Page views"}, "Page views"),
            ("name_override", {"name": "Views"}, "Views"),
            ("name_matching_the_event", {"name": "$pageview"}, None),
        ]
    )
    def test_trends_label(self, _name: str, rename: dict[str, str], expected_custom_name: str | None):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview", **rename)],
            None,
            None,
        )

        self.assertEqual("$pageview", response.results[0]["label"])
        self.assertEqual(expected_custom_name, response.results[0]["custom_name"])

    def test_multi_series_builds_database_once(self):
        self._create_test_events()

        with patch.object(Database, "create_for", wraps=Database.create_for) as mock_create_for:
            response = self._run_trends_query(
                self.default_date_from,
                self.default_date_to,
                IntervalType.DAY,
                [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            )

        assert len(response.results) == 2
        assert mock_create_for.call_count == 1

    def test_series_over_the_same_rows_share_one_scan(self) -> None:
        self._create_test_events()
        # Make the event scan large enough that CTE reads don't dominate ClickHouse's read_rows statistic.
        bulk_create_events(
            [
                {
                    "event": "$pageview",
                    "distinct_id": "p1",
                    "team": self.team,
                    "timestamp": datetime(2020, 1, 12, 12),
                    "properties": {"$browser": "Chrome", "prop": 10},
                }
                for _ in range(600)
            ]
        )
        browser = EventPropertyFilter(key="$browser", value="Firefox", operator=PropertyOperator.EXACT)
        runner = self._create_query_runner(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [
                EventsNode(event="$pageview"),
                EventsNode(event="$pageview", math=BaseMathType.DAU),
                EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="prop"),
                EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="prop", properties=[browser]),
            ],
        )
        executors = [
            HogQLQueryExecutor(
                query_type="TrendsQuery",
                query=query,
                team=self.team,
                modifiers=runner.modifiers,
                limit_context=runner.limit_context,
                context=runner.build_hogql_context(),
            )
            for query in runner.to_queries()
        ]
        multi_query = MultiQueryExecutor()
        with patch("posthog.hogql.multi_query.posthoganalytics.feature_enabled", return_value=True):
            prepared = [
                multi_query.prepare(executor, query_id=str(index), scope_key="request")
                for index, executor in enumerate(executors)
            ]
        [group] = multi_query.plan([query for query in prepared if isinstance(query, SharingQuery)]).groups
        self.assertEqual((group.rule, group.query_ids), ("base_scan_fusion", ("0", "1", "2", "3")))

        with query_stats_scope() as shared_stats:
            shared = multi_query.execute_group(executors[0], group)
        with query_stats_scope() as separate_stats:
            separate = [executor.execute() for executor in executors]

        self.assertEqual(
            [outcome.response.results for outcome in shared.values() if isinstance(outcome, SharedOutcome)],
            [response.results for response in separate],
        )
        self.assertLess(shared_stats.rows_read, separate_stats.rows_read)

    def test_trends_count(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            None,
            None,
            None,
        )

        self.assertEqual(10, response.results[0]["count"])

    def test_trends_data(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            None,
            None,
            None,
        )

        self.assertEqual([1, 0, 1, 3, 1, 0, 2, 0, 1, 0, 1], response.results[0]["data"])

    @parameterized.expand(
        [
            (
                "quarter",
                IntervalType.QUARTER,
                "2021-03-31",
                ["2020-01-01", "2020-04-01", "2020-07-01", "2020-10-01", "2021-01-01"],
                [1, 2, 1, 0, 1],
            ),
            (
                "year",
                IntervalType.YEAR,
                "2021-12-31",
                ["2020-01-01", "2021-01-01"],
                [4, 1],
            ),
        ]
    )
    def test_trends_quarter_and_year_intervals(self, _name, interval, date_to, expected_days, expected_data):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-15T12:00:00Z",
                                "2020-04-10T12:00:00Z",
                                "2020-05-10T12:00:00Z",
                                "2020-09-01T12:00:00Z",
                                "2021-02-01T12:00:00Z",
                            ],
                        )
                    ],
                    properties={},
                )
            ]
        )

        response = self._run_trends_query("2020-01-01", date_to, interval, None, None, None)

        self.assertEqual(expected_days, response.results[0]["days"])
        self.assertEqual(expected_data, response.results[0]["data"])

    def _run_days_of_week_query(
        self, interval: IntervalType, days_of_week: list[int], date_from: str, date_to: str
    ) -> TrendsQueryResponse:
        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(date_from=date_from, date_to=date_to, daysOfWeek=days_of_week),
            interval=interval,
        )
        return TrendsQueryRunner(team=self.team, query=query).calculate()

    def test_days_of_week_filters_events_and_day_buckets(self):
        # 2020-01-06 is a Monday
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-06T12:00:00Z",  # Monday
                                "2020-01-07T12:00:00Z",  # Tuesday
                                "2020-01-11T12:00:00Z",  # Saturday
                            ],
                        )
                    ],
                    properties={},
                )
            ]
        )

        response = self._run_days_of_week_query(IntervalType.DAY, [1, 2], "2020-01-06", "2020-01-12")

        self.assertEqual(["2020-01-06", "2020-01-07"], response.results[0]["days"])
        self.assertEqual([1, 1], response.results[0]["data"])
        self.assertEqual(2, response.results[0]["count"])

    def test_days_of_week_restricts_events_within_longer_buckets(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",  # Saturday
                                "2020-01-12T12:00:00Z",  # Sunday
                                "2020-01-15T12:00:00Z",  # Wednesday
                                "2020-02-08T12:00:00Z",  # Saturday
                            ],
                        )
                    ],
                    properties={},
                )
            ]
        )

        response = self._run_days_of_week_query(IntervalType.MONTH, [6, 7], "2020-01-01", "2020-02-29")

        self.assertEqual(["2020-01-01", "2020-02-01"], response.results[0]["days"])
        self.assertEqual([2, 1], response.results[0]["data"])

    def test_days_of_week_uses_project_timezone(self):
        self.team.timezone = "US/Pacific"
        self.team.save()
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        # 06:00 UTC Sunday = 22:00 Saturday in US/Pacific
                        Series(event="$pageview", timestamps=["2020-01-12T06:00:00Z"]),
                    ],
                    properties={},
                )
            ]
        )

        response = self._run_days_of_week_query(IntervalType.DAY, [6], "2020-01-06", "2020-01-12")

        self.assertEqual(1, response.results[0]["count"])
        self.assertEqual(["2020-01-11"], response.results[0]["days"])

    def test_days_of_week_wau_counts_only_monday_events(self):
        # p1 fires on Mon Jan 13 and Tue Jan 14 — only the Monday event counts with daysOfWeek=[1]
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-13T12:00:00Z",  # Monday — counted in WAU
                                "2020-01-14T12:00:00Z",  # Tuesday — filtered out of aggregation
                            ],
                        )
                    ],
                    properties={},
                )
            ]
        )
        flush_persons_and_events()

        query = TrendsQuery(
            series=[EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)],
            dateRange=DateRange(date_from="2020-01-13", date_to="2020-01-20", daysOfWeek=[1]),
            interval=IntervalType.DAY,
        )
        response = TrendsQueryRunner(team=self.team, query=query).calculate()

        # With interval=day and daysOfWeek=[1], non-Monday buckets are removed from the response.
        # Jan 13 WAU window [Jan 7–13] includes p1's Monday event → count=1.
        # Jan 20 WAU window [Jan 14–20] has no Monday events (Tue Jan 14 is filtered) → count=0.
        assert response.results[0]["days"] == ["2020-01-13", "2020-01-20"]
        assert response.results[0]["data"] == [1, 0]

    def test_days_of_week_with_smoothing_is_rejected(self):
        # Smoothing would average the excluded days in as zeros; the runner must refuse the
        # combination instead of returning silently understated values
        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(date_from="2020-01-06", date_to="2020-01-12", daysOfWeek=[1, 2]),
            interval=IntervalType.DAY,
            trendsFilter=TrendsFilter(smoothingIntervals=7),
        )

        with self.assertRaises(DRFValidationError):
            TrendsQueryRunner(team=self.team, query=query).calculate()

    def test_days_of_week_with_formula(self):
        # Formula results carry action=None, which the bucket filter has to tolerate while it
        # slices the day axis
        self._create_test_events()

        query = TrendsQuery(
            series=[EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            dateRange=DateRange(
                date_from=self.default_date_from,  # 2020-01-09 (Thu)
                date_to=self.default_date_to,  # 2020-01-19 (Sun)
                daysOfWeek=[1, 2, 3, 4, 5],
            ),
            interval=IntervalType.DAY,
            trendsFilter=TrendsFilter(formulaNodes=[TrendsFormulaNode(formula="A+B")]),
        )
        response = TrendsQueryRunner(team=self.team, query=query).calculate()

        # Formula queries return only the formula result
        assert len(response.results) == 1
        formula_result = response.results[0]
        # 11 days Thu-Sun, weekend buckets removed leaves 7 weekdays
        assert formula_result["days"] == [
            "2020-01-09",  # Thu
            "2020-01-10",  # Fri
            "2020-01-13",  # Mon
            "2020-01-14",  # Tue
            "2020-01-15",  # Wed
            "2020-01-16",  # Thu
            "2020-01-17",  # Fri
        ]
        assert len(formula_result["data"]) == len(formula_result["days"])
        assert formula_result["count"] == sum(formula_result["data"])

    def test_days_of_week_with_compare_slices_each_period_on_its_own_axis(self):
        # Compare is the common case where two series carry different day axes, so it is what
        # exercises the per-axis index cache. The two periods drop weekends at different
        # positions, so reusing one series' kept indices would misalign the other.
        self._create_test_events()

        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(
                date_from="2020-01-15",  # Wed
                date_to="2020-01-19",  # Sun
                daysOfWeek=[1, 2, 3, 4, 5],
            ),
            interval=IntervalType.DAY,
            compareFilter=CompareFilter(compare=True),
        )
        response = TrendsQueryRunner(team=self.team, query=query).calculate()

        assert len(response.results) == 2
        assert response.results[0]["compare_label"] == "current"
        assert response.results[1]["compare_label"] == "previous"
        assert response.results[0]["days"] == ["2020-01-15", "2020-01-16", "2020-01-17"]
        assert response.results[1]["days"] == ["2020-01-10", "2020-01-13", "2020-01-14"]

    def test_days_of_week_with_cumulative_display(self):
        # Cumulative recomputes count from the final bucket instead of summing the buckets, so
        # the bucket filter has to leave a coherent running total behind
        self._create_test_events()

        query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(
                date_from=self.default_date_from,  # 2020-01-09 (Thu)
                date_to=self.default_date_to,  # 2020-01-19 (Sun)
                daysOfWeek=[1, 2, 3, 4, 5],
            ),
            interval=IntervalType.DAY,
            trendsFilter=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE),
        )
        response = TrendsQueryRunner(team=self.team, query=query).calculate()

        # Weekend events leave the aggregation entirely, so the running total only accumulates
        # the weekday counts [1, 0, 1, 0, 2, 0, 1]
        assert response.results[0]["days"] == [
            "2020-01-09",
            "2020-01-10",
            "2020-01-13",
            "2020-01-14",
            "2020-01-15",
            "2020-01-16",
            "2020-01-17",
        ]
        assert response.results[0]["data"] == [1, 1, 2, 2, 4, 4, 5]
        assert response.results[0]["count"] == response.results[0]["data"][-1]

    def test_exclude_incomplete_periods_drops_current_bucket(self):
        self._create_test_events()

        with time_machine.travel("2020-01-15T12:00:00Z", tick=False):
            query = TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange=DateRange(date_from="-7d", excludeIncompletePeriods=True),
                interval=IntervalType.DAY,
            )
            response = TrendsQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual("2020-01-14", response.results[0]["days"][-1])

    def test_exclude_incomplete_periods_drops_leading_partial_bucket(self):
        self._create_test_events()

        # 2020-01-19 is a Sunday (default week start), so -13d starts mid-week on Jan 6: the
        # partial Jan 6-11 bucket is dropped alongside the current week, leaving Jan 12-18 only
        with time_machine.travel("2020-01-19T12:00:00Z", tick=False):
            query = TrendsQuery(
                series=[EventsNode(event="$pageview")],
                dateRange=DateRange(date_from="-13d", excludeIncompletePeriods=True),
                interval=IntervalType.WEEK,
            )
            response = TrendsQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual(["2020-01-12"], response.results[0]["days"])

    def test_trends_days(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            None,
            None,
            None,
        )

        self.assertEqual(
            [
                "2020-01-09",
                "2020-01-10",
                "2020-01-11",
                "2020-01-12",
                "2020-01-13",
                "2020-01-14",
                "2020-01-15",
                "2020-01-16",
                "2020-01-17",
                "2020-01-18",
                "2020-01-19",
            ],
            response.results[0]["days"],
        )

    def test_trends_labels(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            None,
            None,
            None,
        )

        self.assertEqual(
            [
                "9-Jan-2020",
                "10-Jan-2020",
                "11-Jan-2020",
                "12-Jan-2020",
                "13-Jan-2020",
                "14-Jan-2020",
                "15-Jan-2020",
                "16-Jan-2020",
                "17-Jan-2020",
                "18-Jan-2020",
                "19-Jan-2020",
            ],
            response.results[0]["labels"],
        )

    def test_trends_labels_hour(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_from,
            IntervalType.HOUR,
            [EventsNode(event="$pageview")],
        )

        self.assertEqual(
            [
                "9-Jan 00:00",
            ],
            response.results[0]["labels"],
            response.results[0]["labels"],
        )

    def test_trends_multiple_series(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            hogql_modifiers=HogQLQueryModifiers(timings=True),
        )

        self.assertEqual(2, len(response.results))

        self.assertEqual("$pageview", response.results[0]["label"])
        self.assertEqual("$pageleave", response.results[1]["label"])

        self.assertEqual(10, response.results[0]["count"])
        self.assertEqual(6, response.results[1]["count"])

        self.assertEqual([1, 0, 1, 3, 1, 0, 2, 0, 1, 0, 1], response.results[0]["data"])
        self.assertEqual([0, 0, 1, 1, 3, 0, 0, 1, 0, 0, 0], response.results[1]["data"])

        # Check the timings
        response_groups = [
            k
            for k, _ in groupby(
                response.timings, key=lambda query_timing: "".join(re.findall(r"series_\d+", query_timing.k))
            )
        ]
        assert response_groups[0] == ""
        assert response_groups[1] == "series_0"
        assert response_groups[2] == "series_1"
        assert response_groups[3] == ""

    def test_formula(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formulas=["A+2*B"]),
        )

        self.assertEqual(1, len(response.results))
        self.assertEqual(22, response.results[0]["count"])
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual([1, 0, 3, 5, 7, 0, 2, 2, 1, 0, 1], response.results[0]["data"])

    def test_multiple_formulas(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formulas=["A+2*B", "A-B"]),
        )

        self.assertEqual(2, len(response.results))

        # First formula A+B
        self.assertEqual(22, response.results[0]["count"])
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual([1, 0, 3, 5, 7, 0, 2, 2, 1, 0, 1], response.results[0]["data"])

        # Second formula A-B
        self.assertEqual(4, response.results[1]["count"])
        self.assertEqual("Formula (A-B)", response.results[1]["label"])
        self.assertEqual([1, 0, 0, 2, -2, 0, 2, -1, 1, 0, 1], response.results[1]["data"])

    def test_ratio_formula_total_is_ratio_of_sums(self):
        self._create_test_events()

        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formulas=["A/B"]),
        )

        self.assertEqual(1, len(response.results))
        # Per-interval line stays as the daily ratio (division by zero renders as 0).
        self.assertEqual(
            [0, 0, 1, 3, 1 / 3, 0, 0, 0, 0, 0, 0],
            response.results[0]["data"],
        )
        # The total is the ratio of the summed series (sum(A)/sum(B) = 10/6), not the sum of the
        # daily ratios (which would be 1 + 3 + 1/3 = 4.333 and nonsensically overshoot the ratio).
        self.assertAlmostEqual(10 / 6, response.results[0]["count"])

    def test_formula_with_compare(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+2*B"),
            compare_filters=CompareFilter(compare=True),
        )

        # one for current, one for previous
        self.assertEqual(2, len(response.results))

        # current
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual(6, response.results[0]["count"])
        self.assertEqual([2, 2, 1, 0, 1], response.results[0]["data"])

        # previous
        self.assertEqual("previous", response.results[1]["compare_label"])
        self.assertEqual(15, response.results[1]["count"])
        self.assertEqual([0, 3, 5, 7, 0], response.results[1]["data"])

        # response shape
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual(True, response.results[0]["compare"])

    def test_formula_with_compare_to_day(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+2*B"),
            compare_filters=CompareFilter(compare=True, compare_to="-2d"),
        )

        # one for current, one for previous
        self.assertEqual(2, len(response.results))

        # current
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual(6, response.results[0]["count"])
        self.assertEqual([2, 2, 1, 0, 1], response.results[0]["data"])

        # previous
        self.assertEqual("previous", response.results[1]["compare_label"])
        self.assertEqual(12, response.results[1]["count"])
        self.assertEqual([7, 0, 2, 2, 1], response.results[1]["data"])

        # response shape
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual(True, response.results[0]["compare"])

    def test_metric_display_forces_compare(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.METRIC),
        )

        self.assertEqual(2, len(response.results))
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual("previous", response.results[1]["compare_label"])

    @parameterized.expand(
        [
            ("all_time", "all", TrendsFilter(display=ChartDisplayType.METRIC)),
            ("pill_hidden", "2020-01-15", TrendsFilter(display=ChartDisplayType.METRIC, metricShowChange=False)),
            (
                "latest_summary",
                "2020-01-15",
                TrendsFilter(display=ChartDisplayType.METRIC, metricSummary=MetricSummary.LATEST),
            ),
        ]
    )
    def test_metric_display_does_not_force_compare(self, _name, date_from, trends_filter):
        self._create_test_events()

        response = self._run_trends_query(
            date_from, None, IntervalType.DAY, [EventsNode(event="$pageview")], trends_filter
        )

        self.assertEqual(1, len(response.results))
        self.assertNotIn("compare_label", response.results[0])

    def test_metric_display_total_counts_unique_users_across_the_range(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.DAU)],
            TrendsFilter(display=ChartDisplayType.METRIC),
        )

        self.assertEqual([2, 0, 1, 0, 1], response.results[0]["data"])
        self.assertEqual(
            [("current", 2), ("previous", 3)],
            [(result["compare_label"], result["count"]) for result in response.results],
        )

    def test_metric_display_total_skips_the_excluded_incomplete_week(self):
        self._create_test_events()
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p5",
                    events=[Series(event="$pageview", timestamps=["2020-01-20T12:00:00Z"])],
                    properties={},
                )
            ]
        )

        with time_machine.travel("2020-01-21T12:00:00Z", tick=False):
            query = TrendsQuery(
                series=[EventsNode(event="$pageview", math=BaseMathType.DAU)],
                dateRange=DateRange(date_from="-9d", excludeIncompletePeriods=True),
                interval=IntervalType.WEEK,
                trendsFilter=TrendsFilter(display=ChartDisplayType.METRIC),
            )
            response = TrendsQueryRunner(team=self.team, query=query).calculate()

        self.assertEqual((["2020-01-12"], 4), (response.results[0]["days"], response.results[0]["count"]))

    def test_metric_display_formula_totals_cover_the_breakdown_values_of_the_sparklines(self):
        # Chrome has more daily users in sum, and Safari has more unique users across the range
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-15T12:00:00Z", "2020-01-16T12:00:00Z", "2020-01-17T12:00:00Z"],
                        ),
                        Series(event="$pageleave", timestamps=["2020-01-15T12:00:00Z"]),
                    ],
                    properties={"$browser": "Chrome"},
                ),
                *[
                    SeriesFixture(
                        distinct_id=distinct_id,
                        events=[Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"])],
                        properties={"$browser": "Safari"},
                    )
                    for distinct_id in ("p2", "p3", "p4")
                ],
            ]
        )

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [
                EventsNode(event="$pageview", math=BaseMathType.DAU),
                EventsNode(event="$pageleave", math=BaseMathType.DAU),
            ],
            TrendsFilter(display=ChartDisplayType.METRIC, formula="A+B"),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser", breakdown_limit=1),
        )

        self.assertCountEqual(
            [("Chrome", 2), ("$$_posthog_breakdown_other_$$", 3)],
            [
                (result["breakdown_value"], result["count"])
                for result in response.results
                if result["compare_label"] == "current"
            ],
        )

    def test_formula_with_compare_to_week(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formulas=["A+2*B"]),
            compare_filters=CompareFilter(compare=True, compare_to="-1w"),
        )

        # one for current, one for previous
        self.assertEqual(2, len(response.results))

        # current
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual(6, response.results[0]["count"])
        self.assertEqual([2, 2, 1, 0, 1], response.results[0]["data"])

        # previous
        self.assertEqual("previous", response.results[1]["compare_label"])
        self.assertEqual(9, response.results[1]["count"])
        self.assertEqual([0, 1, 0, 3, 5], response.results[1]["data"])

        # response shape
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual(True, response.results[0]["compare"])

    def test_formula_with_compare_total_value(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(
                formula="A+2*B",
                display=ChartDisplayType.BOLD_NUMBER,  # total value
            ),
            compare_filters=CompareFilter(compare=True),
        )

        # one for current, one for previous
        self.assertEqual(2, len(response.results))

        # current
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual(6, response.results[0]["aggregated_value"])

        # previous
        self.assertEqual("previous", response.results[1]["compare_label"])
        self.assertEqual(15, response.results[1]["aggregated_value"])

        # response shape
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual(0, response.results[0]["count"])  # it has always been so :shrug:
        self.assertEqual(None, response.results[0].get("data"))

    def test_formula_with_compare_to_total_value(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(
                formula="A+2*B",
                display=ChartDisplayType.BOLD_NUMBER,  # total value
            ),
            compare_filters=CompareFilter(compare=True, compare_to="-1w"),
        )

        # one for current, one for previous
        self.assertEqual(2, len(response.results))

        # current
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual(6, response.results[0]["aggregated_value"])

        # previous
        self.assertEqual("previous", response.results[1]["compare_label"])
        self.assertEqual(9, response.results[1]["aggregated_value"])

        # response shape
        self.assertEqual("Formula (A+2*B)", response.results[0]["label"])
        self.assertEqual(0, response.results[0]["count"])  # it has always been so :shrug:
        self.assertEqual(None, response.results[0].get("data"))

    def test_formula_with_breakdown(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        # one for each breakdown value
        assert len(response.results) == 4

        # chrome
        assert response.results[0]["breakdown_value"] == "Chrome"
        assert response.results[0]["count"] == 12
        assert response.results[0]["data"] == [0, 0, 3, 3, 3, 0, 1, 0, 1, 0, 1, 0]

        # firefox
        assert response.results[1]["breakdown_value"] == "Firefox"
        assert response.results[1]["count"] == 4

        # response shape
        assert response.results[0]["label"] == "Formula (A+2*B)"

    def test_formula_with_breakdown_and_compare(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
            CompareFilter(compare=True),
        )

        # chrome, ff and edge for previous, and chrome and safari for current
        assert len(response.results) == 5

        assert response.results[0]["compare_label"] == "current"
        assert response.results[0]["breakdown_value"] == "Chrome"
        assert response.results[0]["label"] == "Formula (A+2*B)"
        assert response.results[0]["count"] == 3
        assert response.results[0]["data"] == [1, 0, 1, 0, 1]

        assert response.results[1]["compare_label"] == "current"
        assert response.results[1]["breakdown_value"] == "Safari"
        assert response.results[1]["count"] == 3

        assert response.results[2]["compare_label"] == "previous"
        assert response.results[2]["label"] == "Formula (A+2*B)"
        assert response.results[2]["breakdown_value"] == "Chrome"
        assert response.results[2]["count"] == 9

    def test_formula_with_breakdown_and_compare_to(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
            CompareFilter(compare=True, compare_to="-3d"),
        )

        # chrome, ff, edge and safari for previous, and chrome and safari for current
        assert len(response.results) == 6

        assert response.results[0]["compare_label"] == "current"
        assert response.results[0]["breakdown_value"] == "Chrome"
        assert response.results[0]["label"] == "Formula (A+2*B)"
        assert response.results[0]["count"] == 3
        assert response.results[0]["data"] == [1, 0, 1, 0, 1]

        assert response.results[1]["compare_label"] == "current"
        assert response.results[1]["breakdown_value"] == "Safari"
        assert response.results[1]["count"] == 3

        assert response.results[2]["compare_label"] == "previous"
        assert response.results[2]["label"] == "Formula (A+2*B)"
        assert response.results[2]["breakdown_value"] == "Chrome"
        assert response.results[2]["count"] == 7
        assert response.results[2]["data"] == [3, 3, 0, 1, 0]

    def test_formula_with_breakdown_and_compare_total_value(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(
                formula="A+2*B",
                display=ChartDisplayType.BOLD_NUMBER,  # total value
            ),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
            CompareFilter(compare=True),
        )

        # chrome, ff and edge for previous, and chrome and safari for current
        assert len(response.results) == 5

        assert response.results[0]["compare_label"] == "current"
        assert response.results[0]["breakdown_value"] == "Chrome"
        assert response.results[0]["label"] == "Formula (A+2*B)"
        assert response.results[0]["aggregated_value"] == 3
        assert response.results[0]["count"] == 0
        assert response.results[0].get("data") is None

        assert response.results[1]["compare_label"] == "current"
        assert response.results[1]["breakdown_value"] == "Safari"
        assert response.results[1]["aggregated_value"] == 3

        assert response.results[2]["compare_label"] == "previous"
        assert response.results[2]["label"] == "Formula (A+2*B)"
        assert response.results[2]["breakdown_value"] == "Chrome"
        assert response.results[2]["aggregated_value"] == 9

    def test_trends_with_cohort_filter(self):
        self._create_test_events()
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p1",
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", properties=[{"key": "id", "value": cohort.pk, "type": "cohort"}])],
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 6
        assert response.results[0]["data"] == [0, 0, 1, 1, 1, 0, 1, 0, 1, 0, 1, 0]

    def test_trends_with_cohort_filter_other_team_in_project(self):
        self._create_test_events()
        other_team_in_project = Team.objects.create(organization=self.organization, project=self.project)
        cohort = Cohort.objects.create(
            team=other_team_in_project,  # Not self.team!
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p1 other team",
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", properties=[{"key": "id", "value": cohort.pk, "type": "cohort"}])],
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 6
        assert response.results[0]["data"] == [0, 0, 1, 1, 1, 0, 1, 0, 1, 0, 1, 0]

    def test_formula_with_multi_cohort_breakdown(self):
        self._create_test_events()
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p1",
        )
        cohort1.calculate_people_ch(pending_version=0)
        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p2",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p2",
        )
        cohort2.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+B"),
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, cohort2.pk]),
        )

        assert len(response.results) == 2

        assert response.results[0]["label"] == "Formula (A+B)"
        assert response.results[0]["breakdown_value"] == cohort1.pk
        assert response.results[0]["count"] == 9
        assert response.results[0]["data"] == [0, 0, 2, 2, 2, 0, 1, 0, 1, 0, 1, 0]

        assert response.results[1]["label"] == "Formula (A+B)"
        assert response.results[1]["breakdown_value"] == cohort2.pk
        assert response.results[1]["count"] == 3

    def test_cohort_breakdown_does_not_leak_series_filter_cohort(self):
        # Regression: when a trends series has a `person is in cohort` property filter AND the
        # breakdown is by a list of other cohorts, the LEFTJOIN_CONJOINED resolver unions every
        # referenced cohort into the `__in_cohort` join. Previously the breakdown column was
        # read straight from that join, so the series-filter cohort leaked in as an extra bar.
        self._create_test_events()
        cohort_breakdown_a = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "name", "value": "p1", "type": "person"}]}],
            name="breakdown a",
        )
        cohort_breakdown_a.calculate_people_ch(pending_version=0)
        cohort_breakdown_b = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "name", "value": "p2", "type": "person"}]}],
            name="breakdown b",
        )
        cohort_breakdown_b.calculate_people_ch(pending_version=0)
        cohort_series_filter = Cohort.objects.create(
            team=self.team,
            groups=[
                {"properties": [{"key": "name", "value": ["p1", "p2", "p3"], "type": "person", "operator": "exact"}]}
            ],
            name="series filter",
        )
        cohort_series_filter.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    properties=[{"key": "id", "value": cohort_series_filter.pk, "type": "cohort"}],
                )
            ],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.COHORT,
                breakdown=[cohort_breakdown_a.pk, cohort_breakdown_b.pk],
            ),
        )

        breakdown_values = {result["breakdown_value"] for result in response.results}
        assert breakdown_values == {cohort_breakdown_a.pk, cohort_breakdown_b.pk}
        assert cohort_series_filter.pk not in breakdown_values

    def test_trends_avg_session_duration_with_cohort_breakdown(self):
        # Regression test: queries with avg session_duration and multiple cohort
        # breakdowns should not crash with AttributeError on SelectQueryAliasType
        self._create_test_events()
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "name", "value": "p1", "type": "person"}]}],
            name="cohort p1",
        )
        cohort1.calculate_people_ch(pending_version=0)
        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "name", "value": "p2", "type": "person"}]}],
            name="cohort p2",
        )
        cohort2.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="$session_duration")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, cohort2.pk]),
        )

        assert len(response.results) == 2

        # Both cohorts aggregate to 0, so breakdown order is a nondeterministic tie — assert per-cohort.
        by_cohort = {r["breakdown_value"]: r for r in response.results}
        assert set(by_cohort) == {cohort1.pk, cohort2.pk}

        assert by_cohort[cohort1.pk]["label"] == "cohort p1"
        assert by_cohort[cohort1.pk]["count"] == 0
        assert len(by_cohort[cohort1.pk]["data"]) == 12
        assert len(by_cohort[cohort1.pk]["days"]) == 12

        assert by_cohort[cohort2.pk]["label"] == "cohort p2"
        assert by_cohort[cohort2.pk]["count"] == 0
        assert len(by_cohort[cohort2.pk]["data"]) == 12
        assert len(by_cohort[cohort2.pk]["days"]) == 12

    @parameterized.expand(
        [
            ("2_cohorts_limit_1", 2, 1),
            ("3_cohorts_limit_1", 3, 1),
            ("5_cohorts_limit_2", 5, 2),
        ]
    )
    def test_cohort_breakdown_with_lower_breakdown_limit(self, _name, cohort_count, breakdown_limit):
        # Regression: a breakdown_limit smaller than the number of selected cohorts
        # used to bucket the surplus cohorts as the "Other" sentinel, which then
        # crashed the label lookup in build_series_response with
        # ValueError: Field 'id' expected a number but got '$$_posthog_breakdown_other_$$'.
        self._create_test_events()
        cohorts = []
        for i in range(cohort_count):
            cohort = Cohort.objects.create(
                team=self.team,
                groups=[{"properties": [{"key": "name", "value": f"p{i + 1}", "type": "person"}]}],
                name=f"cohort p{i + 1}",
            )
            cohort.calculate_people_ch(pending_version=0)
            cohorts.append(cohort)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.COHORT,
                breakdown=[c.pk for c in cohorts],
                breakdown_limit=breakdown_limit,
            ),
        )

        breakdown_values = {result["breakdown_value"] for result in response.results}
        assert BREAKDOWN_OTHER_STRING_LABEL not in breakdown_values
        # Every emitted breakdown_value must be one of the selected cohort PKs.
        assert breakdown_values.issubset({c.pk for c in cohorts})

    @parameterized.expand(
        [
            ("total_value_display", TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE)),
            ("line_graph_display", None),
        ]
    )
    def test_cohort_breakdown_with_filter_only_cohort(self, _name, trends_filter):
        # Setup:
        #   - 4 narrow breakdown cohorts (one person each)
        #   - 1 broad filter-only cohort, used only in a series `person in cohort` filter
        #   - `breakdown_limit` below the cohort count
        # Runs through both outer-query paths (total-value rank and line-chart CTE chain).
        self._create_test_events()

        breakdown_cohorts = [
            Cohort.objects.create(
                team=self.team,
                groups=[{"properties": [{"key": "name", "value": name, "type": "person"}]}],
                name=f"breakdown {name}",
            )
            for name in ("p1", "p2", "p3", "p4")
        ]
        for cohort in breakdown_cohorts:
            cohort.calculate_people_ch(pending_version=0)

        # Broad enough to outrank any breakdown cohort — so if the filter-only cohort were to
        # leak into the breakdown, it would push a declared cohort past the limit.
        filter_only_cohort = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {"key": "name", "value": ["p1", "p2", "p3", "p4"], "type": "person", "operator": "exact"}
                    ]
                }
            ],
            name="filter only",
        )
        filter_only_cohort.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.DAU,
                    properties=[{"key": "id", "value": filter_only_cohort.pk, "type": "cohort"}],
                )
            ],
            trends_filter,
            BreakdownFilter(
                breakdown_type=BreakdownType.COHORT,
                breakdown=[c.pk for c in breakdown_cohorts],
                breakdown_limit=2,
            ),
        )

        breakdown_values = {result["breakdown_value"] for result in response.results}
        assert BREAKDOWN_OTHER_STRING_LABEL not in breakdown_values
        assert filter_only_cohort.pk not in breakdown_values
        assert breakdown_values.issubset({c.pk for c in breakdown_cohorts})

    def test_trends_avg_session_duration_with_event_breakdown(self):
        # Regression test: queries with avg session_duration and event property
        # breakdown should not crash with AttributeError on SelectQueryAliasType
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.WEEK,
            [EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="$session_duration")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        assert len(response.results) == 4

        breakdown_values = [result["breakdown_value"] for result in response.results]
        assert "Chrome" in breakdown_values
        assert "Firefox" in breakdown_values
        assert "Edge" in breakdown_values
        assert "Safari" in breakdown_values

        for result in response.results:
            assert result["count"] == 0
            assert len(result["data"]) == 3
            assert len(result["days"]) == 3

    def test_formula_with_multi_cohort_all_breakdown(self):
        self._create_test_events()
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p1",
        )
        cohort1.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+B"),
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, "all"]),
        )

        assert len(response.results) == 2

        response.results.sort(key=lambda r: r["count"])

        assert response.results[0]["label"] == "Formula (A+B)"
        assert response.results[0]["breakdown_value"] == cohort1.pk
        assert response.results[0]["count"] == 9
        assert response.results[0]["data"] == [0, 0, 2, 2, 2, 0, 1, 0, 1, 0, 1, 0]

        assert response.results[1]["label"] == "Formula (A+B)"
        assert response.results[1]["breakdown_value"] == "all"
        assert response.results[1]["count"] == 16
        assert response.results[1]["data"] == [1, 0, 2, 4, 4, 0, 2, 1, 1, 0, 1, 0]

    def test_multiple_formula_with_multi_cohort_all_breakdown(self):
        self._create_test_events()
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p1",
        )
        cohort1.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(
                formulaNodes=[
                    TrendsFormulaNode(formula="A+B", custom_name="Formula (A+B)"),
                    TrendsFormulaNode(formula="B+1", custom_name="Formula (B+1)"),
                ]
            ),
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, "all"]),
        )

        assert len(response.results) == 4

        response.results.sort(key=lambda r: r["count"])

        # The total is the formula applied to each series' summed values, so the constant in
        # `B+1` counts once, not once per interval: sum(B) + 1, not sum(B_i + 1).
        assert response.results[0]["label"] == "Formula (B+1)"
        assert response.results[0]["breakdown_value"] == cohort1.pk
        assert response.results[0]["count"] == 4
        assert response.results[0]["data"] == [1, 1, 2, 2, 2, 1, 1, 1, 1, 1, 1, 1]

        assert response.results[1]["label"] == "Formula (B+1)"
        assert response.results[1]["breakdown_value"] == "all"
        assert response.results[1]["count"] == 7
        assert response.results[1]["data"] == [1, 1, 2, 2, 4, 1, 1, 2, 1, 1, 1, 1]

        assert response.results[2]["label"] == "Formula (A+B)"
        assert response.results[2]["breakdown_value"] == cohort1.pk
        assert response.results[2]["count"] == 9
        assert response.results[2]["data"] == [0, 0, 2, 2, 2, 0, 1, 0, 1, 0, 1, 0]

        assert response.results[3]["label"] == "Formula (A+B)"
        assert response.results[3]["breakdown_value"] == "all"
        assert response.results[3]["count"] == 16
        assert response.results[3]["data"] == [1, 0, 2, 4, 4, 0, 2, 1, 1, 0, 1, 0]

        assert [result["custom_name"] for result in response.results] == [
            result["label"] for result in response.results
        ]

    def test_formula_with_multi_cohort_all_breakdown_with_compare(self):
        self._create_test_events()
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort p1",
        )
        cohort1.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+B"),
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, "all"]),
            compare_filters=CompareFilter(compare=True),
        )

        assert len(response.results) == 4

        response.results.sort(key=lambda r: r["count"])

        self.assertEqual(True, response.results[0]["compare"])
        self.assertEqual(True, response.results[1]["compare"])
        self.assertEqual(True, response.results[2]["compare"])
        self.assertEqual(True, response.results[3]["compare"])

        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual("current", response.results[1]["compare_label"])
        self.assertEqual("previous", response.results[2]["compare_label"])
        self.assertEqual("previous", response.results[3]["compare_label"])

        assert response.results[0]["label"] == "Formula (A+B)"
        assert response.results[0]["breakdown_value"] == cohort1.pk
        assert response.results[0]["count"] == 3
        assert response.results[0]["data"] == [1.0, 0.0, 1.0, 0.0, 1.0, 0.0]

        assert response.results[1]["label"] == "Formula (A+B)"
        assert response.results[1]["breakdown_value"] == "all"
        assert response.results[1]["count"] == 5
        assert response.results[1]["data"] == [2.0, 1.0, 1.0, 0.0, 1.0, 0.0]

        assert response.results[2]["label"] == "Formula (A+B)"
        assert response.results[2]["breakdown_value"] == cohort1.pk
        assert response.results[2]["count"] == 6
        assert response.results[2]["data"] == [0.0, 0.0, 2.0, 2.0, 2.0, 0.0]

        assert response.results[3]["label"] == "Formula (A+B)"
        assert response.results[3]["breakdown_value"] == "all"
        assert response.results[3]["count"] == 11
        assert response.results[3]["data"] == [1.0, 0.0, 2.0, 4.0, 4.0, 0.0]

    def test_formula_with_breakdown_and_no_data(self):
        self._create_test_events()

        # Neither side returns a response
        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageviewxxx"), EventsNode(event="$pageleavexxx")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.PERSON, breakdown="$browser"),
        )
        self.assertEqual(0, len(response.results))

        # One returns a response, the other side doesn't
        response = self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleavexxx")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.PERSON, breakdown="$browser"),
        )
        self.assertEqual([1, 0, 1, 3, 1, 0, 2, 0, 1, 0, 1], response.results[0]["data"])

    def test_formula_with_breakdown_empty_series_result(self):
        """
        Test that formulas with breakdown handle the edge case where the first series
        returns completely empty results (empty list), preventing IndexError.

        Regression test for: IndexError when accessing results[0][0] when results[0] is empty.
        This happens when series A has no events at all, but series B has breakdown values.
        """
        # Create events where series A ($pageview) has NO events,
        # but series B ($pageleave) has breakdown values for Chrome and Firefox
        _create_person(distinct_ids=["p1"], team=self.team, properties={"$browser": "Chrome"})
        _create_person(distinct_ids=["p2"], team=self.team, properties={"$browser": "Firefox"})

        # Only create $pageleave events (series B), no $pageview events (series A)
        _create_event(
            event="$pageleave",
            distinct_id="p1",
            team=self.team,
            timestamp="2020-01-11T12:00:00Z",
            properties={"$browser": "Chrome"},
        )
        _create_event(
            event="$pageleave",
            distinct_id="p2",
            team=self.team,
            timestamp="2020-01-12T12:00:00Z",
            properties={"$browser": "Firefox"},
        )

        flush_persons_and_events()

        # This should not raise IndexError even though series A has completely empty results
        # When creating fillers for series A, it tries to access results[0][0] for data length
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        # Should have results for both Chrome and Firefox breakdown values
        assert len(response.results) == 2

        # Verify Chrome result (A=0 filler, B=1)
        chrome_result = next((r for r in response.results if r["breakdown_value"] == "Chrome"), None)
        assert chrome_result is not None
        assert chrome_result["label"] == "Formula (A+2*B)"
        # A=0 (filler), B=1, so A+2*B = 0+2*1 = 2
        assert chrome_result["count"] == 2

        # Verify Firefox result (A=0 filler, B=1)
        firefox_result = next((r for r in response.results if r["breakdown_value"] == "Firefox"), None)
        assert firefox_result is not None
        assert firefox_result["label"] == "Formula (A+2*B)"
        # A=0 (filler), B=1, so A+2*B = 0+2*1 = 2
        assert firefox_result["count"] == 2

    @patch("posthog.hogql.query.sync_execute", wraps=sync_execute)
    def test_breakdown_is_context_aware(self, mock_sync_execute: MagicMock):
        self._create_test_events()

        self._run_trends_query(
            self.default_date_from,
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageviewxxx"), EventsNode(event="$pageleavexxx")],
            TrendsFilter(formula="A+2*B"),
            BreakdownFilter(breakdown_type=BreakdownType.PERSON, breakdown="$browser"),
            limit_context=LimitContext.QUERY_ASYNC,
        )

        self.assertEqual(mock_sync_execute.call_count, 3)
        for mock_execute_call_args in mock_sync_execute.call_args_list:
            self.assertIn(f" max_execution_time={HOGQL_INCREASED_MAX_EXECUTION_TIME},", mock_execute_call_args[0][0])

    def test_trends_compare(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(),
            compare_filters=CompareFilter(compare=True),
        )

        self.assertEqual(2, len(response.results))

        self.assertEqual(True, response.results[0]["compare"])
        self.assertEqual(True, response.results[1]["compare"])

        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual("previous", response.results[1]["compare_label"])

        self.assertEqual(
            [
                "2020-01-15",
                "2020-01-16",
                "2020-01-17",
                "2020-01-18",
                "2020-01-19",
            ],
            response.results[0]["days"],
        )
        self.assertEqual(
            [
                "2020-01-10",
                "2020-01-11",
                "2020-01-12",
                "2020-01-13",
                "2020-01-14",
            ],
            response.results[1]["days"],
        )

        self.assertEqual(
            ["15-Jan-2020", "16-Jan-2020", "17-Jan-2020", "18-Jan-2020", "19-Jan-2020"],
            response.results[0]["labels"],
        )

        self.assertEqual(
            ["10-Jan-2020", "11-Jan-2020", "12-Jan-2020", "13-Jan-2020", "14-Jan-2020"],
            response.results[1]["labels"],
        )

    @parameterized.expand(
        [
            # name, date_from, date_to, compare_filter, expected_from, expected_to
            ("no_compare", "2020-01-09", "2020-01-20", None, None, None),
            (
                "previous_period",
                "-7d",
                None,
                CompareFilter(compare=True),
                datetime(2020, 1, 1, 0, 0, 0),
                datetime(2020, 1, 8, 23, 59, 59, 999999),
            ),
            (
                "explicit_compare_to",
                "-7d",
                None,
                CompareFilter(compare=True, compare_to="-1w"),
                datetime(2020, 1, 1, 0, 0, 0),
                datetime(2020, 1, 8, 23, 59, 59, 999999),
            ),
        ]
    )
    def test_trends_resolved_compare_date_range(
        self, _name, date_from, date_to, compare_filter, expected_from, expected_to
    ):
        self._create_test_events()
        utc = zoneinfo.ZoneInfo("UTC")

        with time_machine.travel("2020-01-15T12:00:00Z", tick=False):
            response = self._run_trends_query(
                date_from,
                date_to,
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                TrendsFilter(),
                compare_filters=compare_filter,
            )

        if expected_from is None:
            self.assertIsNone(response.resolved_compare_date_range)
        else:
            assert response.resolved_compare_date_range is not None
            self.assertEqual(response.resolved_compare_date_range.date_from, expected_from.replace(tzinfo=utc))
            self.assertEqual(response.resolved_compare_date_range.date_to, expected_to.replace(tzinfo=utc))

    def test_trends_compare_weeks(self):
        self._create_test_events()

        with time_machine.travel("2020-01-24", tick=False):
            response = self._run_trends_query(
                "-7d",
                None,
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                TrendsFilter(),
                compare_filters=CompareFilter(compare=True),
            )

            self.assertEqual(2, len(response.results))

            self.assertEqual(True, response.results[0]["compare"])
            self.assertEqual(True, response.results[1]["compare"])

            self.assertEqual("current", response.results[0]["compare_label"])
            self.assertEqual("previous", response.results[1]["compare_label"])

            self.assertEqual(
                [
                    "2020-01-17",
                    "2020-01-18",
                    "2020-01-19",
                    "2020-01-20",
                    "2020-01-21",
                    "2020-01-22",
                    "2020-01-23",
                    "2020-01-24",
                ],
                response.results[0]["days"],
            )
            self.assertEqual(
                [
                    "2020-01-10",
                    "2020-01-11",
                    "2020-01-12",
                    "2020-01-13",
                    "2020-01-14",
                    "2020-01-15",
                    "2020-01-16",
                    "2020-01-17",
                ],
                response.results[1]["days"],
            )

            self.assertEqual(
                [
                    "17-Jan-2020",
                    "18-Jan-2020",
                    "19-Jan-2020",
                    "20-Jan-2020",
                    "21-Jan-2020",
                    "22-Jan-2020",
                    "23-Jan-2020",
                    "24-Jan-2020",
                ],
                response.results[0]["labels"],
            )

            self.assertEqual(
                [
                    "10-Jan-2020",
                    "11-Jan-2020",
                    "12-Jan-2020",
                    "13-Jan-2020",
                    "14-Jan-2020",
                    "15-Jan-2020",
                    "16-Jan-2020",
                    "17-Jan-2020",
                ],
                response.results[1]["labels"],
            )

    def test_trends_breakdowns(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == ["Chrome", "Firefox", "Edge", "Safari"]
        assert response.results[0]["label"] == "Chrome"
        assert response.results[1]["label"] == "Firefox"
        assert response.results[2]["label"] == "Edge"
        assert response.results[3]["label"] == "Safari"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_breakdowns_boolean(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="bool_field"),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 2
        assert breakdown_labels == ["true", "false"]

        assert response.results[0]["label"] == f"true"
        assert response.results[1]["label"] == f"false"

        assert response.results[0]["count"] == 7
        assert response.results[1]["count"] == 3

    def test_trends_breakdowns_histogram(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="prop",
                breakdown_histogram_bin_count=4,
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == ["[10,17.5]", "[17.5,25]", "[25,32.5]", "[32.5,40.01]"]

        assert response.results[0]["label"] == "[10,17.5]"
        assert response.results[1]["label"] == "[17.5,25]"
        assert response.results[2]["label"] == "[25,32.5]"
        assert response.results[3]["label"] == "[32.5,40.01]"

        assert response.results[0]["data"] == [0, 0, 1, 1, 1, 0, 1, 0, 1, 0, 1, 0]
        assert response.results[1]["data"] == [1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0]
        assert response.results[2]["data"] == [0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0]
        assert response.results[3]["data"] == [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0]

    def test_trends_breakdowns_session_duration_histogram(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="$session_duration")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="prop",
                breakdown_histogram_bin_count=4,
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == ["[10,17.5]", "[17.5,25]", "[25,32.5]", "[32.5,40.01]"]

        assert response.results[0]["label"] == "[10,17.5]"
        assert response.results[1]["label"] == "[17.5,25]"
        assert response.results[2]["label"] == "[25,32.5]"
        assert response.results[3]["label"] == "[32.5,40.01]"

    def test_trends_breakdowns_cohort(self):
        self._create_test_events()
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort",
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort.pk]),
        )

        assert len(response.results) == 1

        assert response.results[0]["label"] == f"cohort"
        assert response.results[0]["count"] == 6
        assert response.results[0]["data"] == [
            0,
            0,
            1,
            1,
            1,
            0,
            1,
            0,
            1,
            0,
            1,
            0,
        ]

    def test_trends_breakdowns_hogql(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.HOGQL, breakdown="properties.$browser"),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == ["Chrome", "Firefox", "Edge", "Safari"]
        assert response.results[0]["label"] == "Chrome"
        assert response.results[1]["label"] == "Firefox"
        assert response.results[2]["label"] == "Edge"
        assert response.results[3]["label"] == "Safari"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_breakdowns_multiple_hogql(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.HOGQL, breakdown="properties.$browser"),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 8
        assert breakdown_labels == ["Chrome", "Firefox", "Edge", "Safari", "Chrome", "Edge", "Firefox", "Safari"]
        assert response.results[0]["label"] == f"$pageview - Chrome"
        assert response.results[1]["label"] == f"$pageview - Firefox"
        assert response.results[2]["label"] == f"$pageview - Edge"
        assert response.results[3]["label"] == f"$pageview - Safari"
        assert response.results[4]["label"] == f"$pageleave - Chrome"
        assert response.results[5]["label"] == f"$pageleave - Edge"
        assert response.results[6]["label"] == f"$pageleave - Firefox"
        assert response.results[7]["label"] == f"$pageleave - Safari"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1
        assert response.results[4]["count"] == 3
        assert response.results[5]["count"] == 1
        assert response.results[6]["count"] == 1
        assert response.results[7]["count"] == 1

    def test_trends_breakdowns_and_compare(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
            CompareFilter(compare=True),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 5
        assert breakdown_labels == [
            "Chrome",
            "Safari",
            "Chrome",
            "Firefox",
            "Edge",
        ]

        assert response.results[0]["label"] == f"Chrome"
        assert response.results[1]["label"] == f"Safari"
        assert response.results[2]["label"] == f"Chrome"
        assert response.results[3]["label"] == f"Firefox"
        assert response.results[4]["label"] == f"Edge"

        assert response.results[0]["count"] == 3
        assert response.results[1]["count"] == 1
        assert response.results[2]["count"] == 3
        assert response.results[3]["count"] == 2
        assert response.results[4]["count"] == 1

        assert response.results[0]["compare_label"] == "current"
        assert response.results[1]["compare_label"] == "current"
        assert response.results[2]["compare_label"] == "previous"
        assert response.results[3]["compare_label"] == "previous"
        assert response.results[4]["compare_label"] == "previous"

        assert response.results[0]["compare"] is True
        assert response.results[1]["compare"] is True
        assert response.results[2]["compare"] is True
        assert response.results[3]["compare"] is True
        assert response.results[4]["compare"] is True

    def test_trends_breakdown_and_aggregation_query_orchestration(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.SUM, math_property="prop")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == ["Chrome", "Firefox", "Safari", "Edge"]
        assert response.results[0]["label"] == "Chrome"
        assert response.results[1]["label"] == "Firefox"
        assert response.results[2]["label"] == "Safari"
        assert response.results[3]["label"] == "Edge"

        assert response.results[0]["data"] == [
            0,
            0,
            10,
            10,
            10,
            0,
            10,
            0,
            10,
            0,
            10,
            0,
        ]

        assert response.results[1]["data"] == [
            20,
            0,
            0,
            20,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        ]
        assert response.results[2]["data"] == [
            0,
            0,
            0,
            0,
            0,
            0,
            40,
            0,
            0,
            0,
            0,
            0,
        ]
        assert response.results[3]["data"] == [
            0,
            0,
            0,
            30,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        ]

    def test_trends_breakdown_histogram_with_max_aggregation(self):
        """
        Test that when using max() math with histogram breakdowns, the histogram buckets
        correctly use max (not sum) when rolling up values from different raw breakdown values
        that fall into the same bucket.

        Setup:
        - breakdown_prop=1, agg_prop=100  -> bucket [1, 2.5]
        - breakdown_prop=2, agg_prop=200  -> bucket [1, 2.5] (same bucket)
        - breakdown_prop=3, agg_prop=150  -> bucket [2.5, 4.01]

        Before fix: bucket [1, 2.5] would show 300 (sum of 100+200)
        After fix: bucket [1, 2.5] should show 200 (max of 100, 200)
        """
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"breakdown_prop": 1, "agg_prop": 100},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"breakdown_prop": 2, "agg_prop": 200},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"breakdown_prop": 3, "agg_prop": 150},
                ),
            ]
        )

        response = self._run_trends_query(
            "2020-01-11",
            "2020-01-13",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.MAX, math_property="agg_prop")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="breakdown_prop",
                breakdown_histogram_bin_count=2,
            ),
        )

        assert len(response.results) == 2

        results_by_breakdown = {r["breakdown_value"]: r for r in response.results}

        assert results_by_breakdown["[1,2]"]["data"] == [0, 100.0, 0]

        assert results_by_breakdown["[2,3.01]"]["data"] == [0, 200.0, 0]

    def test_trends_breakdown_histogram_with_unsupported_math_type_raises_validation_error(self):
        with pytest.raises(DRFValidationError) as exc_info:
            self._run_trends_query(
                "2020-01-11",
                "2020-01-13",
                IntervalType.DAY,
                [EventsNode(event="$pageview", math=PropertyMathType.MEDIAN, math_property="agg_prop")],
                None,
                BreakdownFilter(
                    breakdown_type=BreakdownType.EVENT,
                    breakdown="breakdown_prop",
                    breakdown_histogram_bin_count=2,
                ),
            )
        assert exc_info.value.get_codes() == ["property_math_unsupported_with_histogram_breakdown"]

    @parameterized.expand(
        [
            # Numeric-looking values stored as strings register the property as
            # String, so the property-type swapper does not coerce it. The
            # histogram bin math (max - min) must still work rather than raising
            # ILLEGAL_TYPE_OF_ARGUMENT.
            ("numeric_strings", ["10", "40"], {"[10,25]", "[25,40.01]"}),
            # A stray non-numeric value must bucket as NULL (toFloat maps to
            # accurateCastOrNull) rather than throw and fail the whole query.
            (
                "mixed_with_non_numeric",
                ["10", "40", "abc"],
                {"[10,25]", "[25,40.01]", BREAKDOWN_NULL_STRING_LABEL},
            ),
            # Missing property entirely also buckets as NULL.
            (
                "mixed_with_missing",
                ["10", "40", None],
                {"[10,25]", "[25,40.01]", BREAKDOWN_NULL_STRING_LABEL},
            ),
        ]
    )
    def test_trends_histogram_breakdown_on_string_typed_property(self, _name, values, expected_buckets):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id=f"p{i}",
                    events=[Series(event="$pageview", timestamps=[f"2020-01-1{1 + i}T12:00:00Z"])],
                    properties={"str_amount": value} if value is not None else {},
                )
                for i, value in enumerate(values)
            ]
        )

        response = self._run_trends_query(
            "2020-01-11",
            "2020-01-15",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="str_amount",
                breakdown_histogram_bin_count=2,
            ),
        )

        assert {r["breakdown_value"] for r in response.results} == expected_buckets

    def test_trends_histogram_breakdown_on_string_typed_property_actors_drill_in(self):
        # The actors drill-in filter (_get_actors_query_where_expr) coerces the
        # property to a float the same way the breakdown column does — exercise
        # that path so the toFloatOrNull symmetry stays pinned end to end.
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"str_amount": "10"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"str_amount": "40"},
                ),
            ]
        )
        flush_persons_and_events()

        query_runner = self._create_query_runner(
            "2020-01-11",
            "2020-01-13",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="str_amount",
                breakdown_histogram_bin_count=2,
            ),
        )

        actors_query = query_runner.to_actors_query(
            time_frame="2020-01-11", series_index=0, breakdown_value="[10,25]", compare_value=None
        )
        result = execute_hogql_query(query=actors_query, team=self.team)
        actual_actor_ids = [row[2][0] for row in result.results]
        assert actual_actor_ids == ["p1"]

    def test_trends_aggregation_hogql(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math="hogql", math_hogql="sum(properties.prop)")],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [
            20,
            0,
            10,
            60,
            10,
            0,
            50,
            0,
            10,
            0,
            10,
            0,
        ]

    def test_trends_aggregation_total(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.TOTAL)],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 10

    def test_trends_aggregation_dau(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.DAU)],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [1, 0, 1, 3, 1, 0, 2, 0, 1, 0, 1, 0]

    def test_trends_aggregation_wau(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [1, 1, 2, 3, 3, 3, 4, 4, 4, 4, 2, 2]

    def test_trends_aggregation_wau_long_interval(self):
        """Test weekly active users with a week interval.

        When using WEEKLY_ACTIVE math with an interval of WEEK or greater,
        we should treat it like a normal unique users calculation (DAU) rather than
        the sliding window calculation used for daily intervals.
        """
        self._create_test_events()

        # First run the regular trends query to verify it works
        trends_query = self._create_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.WEEK,
            [EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)],
        )

        # Create a query runner and calculate the trends
        query_runner = TrendsQueryRunner(team=self.team, query=trends_query)
        response = query_runner.calculate()

        assert response.results[0]["data"] == [2, 4, 1]

        # Now run actors queries for each date range and verify the counts
        options = query_runner.to_actors_query_options()
        assert options.day is not None and len(options.day) == 3

        # Expected actor IDs for each week - based on our test event data
        expected_actors_by_week = [
            ["p1", "p2"],  # Week 1: Jan 9-15
            ["p1", "p2", "p3", "p4"],  # Week 2: Jan 16-22
            ["p1"],  # Week 3: Jan 23-29
        ]

        for i, day in enumerate(options.day):
            actors_query = query_runner.to_actors_query(time_frame=day.value, series_index=0)
            result = execute_hogql_query(query=actors_query, team=self.team)

            actual_actor_ids = [row[2][0] for row in result.results]
            expected_actor_ids = expected_actors_by_week[i]

            self.assertCountEqual(actual_actor_ids, expected_actor_ids)

    def test_trends_aggregation_mau(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.MONTHLY_ACTIVE)],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [1, 1, 2, 3, 3, 3, 4, 4, 4, 4, 4, 4]

    def test_trends_aggregation_mau_long_interval(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2019-12-31",
            "2020-02-01",
            IntervalType.MONTH,
            [EventsNode(event="$pageview", math=BaseMathType.MONTHLY_ACTIVE)],
            None,
            None,
        )

        assert response.results[0]["data"] == [0, 4, 0]

    def test_trends_aggregation_monthly_active_groups_long_interval(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        self._create_test_events_for_groups()

        response = self._run_trends_query(
            "2019-12-31",
            "2020-02-01",
            IntervalType.MONTH,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.MONTHLY_ACTIVE,
                    math_group_type_index=MathGroupTypeIndex.NUMBER_0,
                )
            ],
            None,
            None,
        )

        assert response.results[0]["data"] == [0, 4, 0]

    def test_trends_aggregation_unique(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.UNIQUE_SESSION)],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [1, 0, 1, 1, 1, 0, 1, 0, 1, 0, 1, 0]

    def test_trends_aggregation_property_sum(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.SUM, math_property="prop")],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [
            20,
            0,
            10,
            60,
            10,
            0,
            50,
            0,
            10,
            0,
            10,
            0,
        ]

    def test_trends_aggregation_property_avg(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="prop")],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [
            20,
            0,
            10,
            20,
            10,
            0,
            25,
            0,
            10,
            0,
            10,
            0,
        ]

    def test_trends_aggregation_per_actor_max(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=CountPerActorMathType.MAX_COUNT_PER_ACTOR)],
            None,
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [
            1,
            0,
            1,
            1,
            1,
            0,
            1,
            0,
            1,
            0,
            1,
            0,
        ]

    def test_trends_display_aggregate(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == []
        assert response.results[0]["days"] == []
        assert response.results[0]["count"] == 0
        assert response.results[0]["aggregated_value"] == 10

    def test_trends_display_aggregate_interval(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.MONTH,  # E.g. UI sets interval to month, but we need the total value across all days
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == []
        assert response.results[0]["days"] == []
        assert response.results[0]["count"] == 0
        assert response.results[0]["aggregated_value"] == 10

    def test_trends_display_cumulative(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE),
            None,
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 10
        assert response.results[0]["data"] == [
            1,
            1,
            2,
            5,
            6,
            6,
            8,
            8,
            9,
            9,
            10,
            10,
        ]

    def test_breakdown_values_limit(self):
        create_property_definition(team_id=self.team.id, name="breakdown_value", property_type=PropertyType.String)

        for value in list(range(30)):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"person_{value}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"breakdown_value": f"{value}"},
            )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT),
        )

        self.assertEqual(len(response.results), 26)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT, breakdown_limit=10),
        )
        self.assertEqual(len(response.results), 11)

        # Now hide other aggregation
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(
                breakdown="breakdown_value",
                breakdown_type=BreakdownType.EVENT,
                breakdown_limit=10,
                breakdown_hide_other_aggregation=True,
            ),
        )
        self.assertEqual(len(response.results), 10)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT),
            limit_context=LimitContext.EXPORT,
        )
        self.assertEqual(len(response.results), 30)

        # Test actions table - it shows total values

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_TABLE),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT, breakdown_limit=10),
        )
        self.assertEqual(len(response.results), 11)

        # Now hide other aggregation
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_TABLE),
            BreakdownFilter(
                breakdown="breakdown_value",
                breakdown_type=BreakdownType.EVENT,
                breakdown_limit=10,
                breakdown_hide_other_aggregation=True,
            ),
        )
        self.assertEqual(len(response.results), 10)

    def test_multiple_breakdowns_values_limit(self):
        create_property_definition(team_id=self.team.id, name="breakdown_value", property_type=PropertyType.String)

        for value in list(range(30)):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"person_{value}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"breakdown_value": f"{value}"},
            )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)]),
        )

        self.assertEqual(len(response.results), 26)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(
                breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)], breakdown_limit=10
            ),
        )
        self.assertEqual(len(response.results), 11)

        # Now hide other aggregation
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(
                breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)],
                breakdown_limit=10,
                breakdown_hide_other_aggregation=True,
            ),
        )
        self.assertEqual(len(response.results), 10)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)]),
            limit_context=LimitContext.EXPORT,
        )
        self.assertEqual(len(response.results), 30)

        # Test actions table - it shows total values

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_TABLE),
            BreakdownFilter(
                breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)], breakdown_limit=10
            ),
        )
        self.assertEqual(len(response.results), 11)

        # Now hide other aggregation
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_TABLE),
            BreakdownFilter(
                breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)],
                breakdown_limit=10,
                breakdown_hide_other_aggregation=True,
            ),
        )
        self.assertEqual(len(response.results), 10)

    def test_breakdown_values_unknown_property(self):
        # same as above test, just without creating the property definition
        for value in list(range(30)):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"person_{value}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"breakdown_value": f"{value}"},
            )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT),
        )

        self.assertEqual(len(response.results), 26)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT, breakdown_limit=10),
        )
        self.assertEqual(len(response.results), 11)

    def test_breakdown_values_world_map_limit(self):
        create_property_definition(team_id=self.team.id, name="breakdown_value", property_type=PropertyType.String)

        for value in list(range(250)):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"person_{value}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"breakdown_value": f"{value}"},
            )

        query_runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.WORLD_MAP),
            BreakdownFilter(breakdown="breakdown_value", breakdown_type=BreakdownType.EVENT),
        )
        query = query_runner.to_queries()[0]
        assert isinstance(query, ast.SelectQuery) and query.limit == ast.Constant(value=MAX_SELECT_RETURNED_ROWS)

        response = query_runner.calculate()
        assert len(response.results) == 250

    def test_previous_period_with_number_display(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
            None,
            compare_filters=CompareFilter(compare=True),
        )

        assert len(response.results) == 2

    def test_formula_rounding(self):
        _create_event(
            team=self.team,
            event="$pageleave",
            distinct_id="person_1",
            timestamp="2020-01-11T12:00:00Z",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="person_2",
            timestamp="2020-01-11T12:00:00Z",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="person_3",
            timestamp="2020-01-11T12:00:00Z",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="person_4",
            timestamp="2020-01-11T12:00:00Z",
            properties={},
        )

        response = self._run_trends_query(
            "2020-01-11T00:00:00Z",
            "2020-01-11T23:59:59Z",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formula="B/A"),
        )

        self.assertEqual(1, len(response.results))
        self.assertEqual([1 / 3], response.results[0]["data"])

    @also_test_with_materialized_columns(["$some_property"])
    def test_properties_filtering_with_materialized_columns_and_empty_string_as_property(self):
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="person_1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"$some_property": ""},
        )

        self.team.test_account_filters = [
            {
                "key": "$some_property",
                "value": ["other_value", "yet_another_value"],
                "operator": "is_not",
                "type": "event",
            },
        ]
        self.team.save()

        response = self._run_trends_query(
            date_from="2020-01-11T00:00:00Z",
            date_to="2020-01-11T23:59:59Z",
            interval=IntervalType.DAY,
            series=[EventsNode(event="$pageview")],
            filter_test_accounts=True,
        )

        assert response.results[0]["data"] == [1]

    def test_person_test_account_filters_return_the_same_series_without_the_persons_join(self):
        self.enterContext(materialized("person", "email"))
        for distinct_id, properties in [
            ("internal", {"email": "alice@internal.example"}),
            ("external", {"email": "bob@example.com"}),
            ("no_email", {}),
        ]:
            _create_person(team_id=self.team.pk, distinct_ids=[distinct_id], properties=properties)
            _create_event(team=self.team, event="$pageview", distinct_id=distinct_id, timestamp="2020-01-11T12:00:00Z")
        _create_event(team=self.team, event="$pageview", distinct_id="personless", timestamp="2020-01-11T12:00:00Z")
        flush_persons_and_events()
        self.team.test_account_filters = [
            {"key": "email", "type": "person", "operator": "not_icontains", "value": "@internal.example"}
        ]
        self.team.save()

        def run(rewrite: bool) -> tuple[list[int], list[str]]:
            with self.capture_select_queries() as queries:
                response = self._run_trends_query(
                    date_from="2020-01-11T00:00:00Z",
                    date_to="2020-01-11T23:59:59Z",
                    interval=IntervalType.DAY,
                    series=[EventsNode(event="$pageview")],
                    filter_test_accounts=True,
                    hogql_modifiers=HogQLQueryModifiers(
                        personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED,
                        negatedPersonFiltersNotIn=rewrite,
                    ),
                )
            return response.results[0]["data"], queries

        joined, _ = run(rewrite=False)
        rewritten, queries = run(rewrite=True)

        assert joined == [3]
        assert rewritten == joined
        assert any("where_optimization" in query for query in queries)
        assert not any(re.search(r"AS \w+__person ON", query) for query in queries)

    def test_smoothing(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(smoothingIntervals=7),
            None,
        )

        assert response.results[0]["data"] == [1, 0, 0, 1, 1, 1, 1, 1, 1, 1, 0, 0]

    @patch("posthog.hogql_queries.query_runner.create_default_modifiers_for_team")
    def test_cohort_modifier(self, patch_create_default_modifiers_for_team):
        self._create_test_events()

        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort1",
        )
        cohort1.calculate_people_ch(pending_version=0)

        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p2",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort2",
        )
        cohort2.calculate_people_ch(pending_version=0)

        modifiers = create_default_modifiers_for_team(self.team)

        patch_create_default_modifiers_for_team.return_value = modifiers

        self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, cohort2.pk]),
            hogql_modifiers=modifiers,
        )

        assert modifiers.inCohortVia == InCohortVia.LEFTJOIN_CONJOINED

    @patch("posthog.hogql_queries.query_runner.create_default_modifiers_for_team")
    def test_cohort_modifier_with_all_cohort(self, patch_create_default_modifiers_for_team):
        self._create_test_events()

        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort1",
        )
        cohort1.calculate_people_ch(pending_version=0)

        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p2",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort2",
        )
        cohort2.calculate_people_ch(pending_version=0)

        modifiers = create_default_modifiers_for_team(self.team)

        patch_create_default_modifiers_for_team.return_value = modifiers

        self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, cohort2.pk, "all"]),
            hogql_modifiers=modifiers,
        )

        assert modifiers.inCohortVia == InCohortVia.AUTO

    @patch("posthog.hogql_queries.query_runner.create_default_modifiers_for_team")
    def test_cohort_modifier_with_too_few_cohorts(self, patch_create_default_modifiers_for_team):
        self._create_test_events()

        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort1",
        )
        cohort1.calculate_people_ch(pending_version=0)

        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p2",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort2",
        )
        cohort2.calculate_people_ch(pending_version=0)

        modifiers = create_default_modifiers_for_team(self.team)

        patch_create_default_modifiers_for_team.return_value = modifiers

        self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort1.pk, cohort2.pk, "all"]),
            hogql_modifiers=modifiers,
        )

        assert modifiers.inCohortVia == InCohortVia.AUTO

    @parameterized.expand(
        [
            ("flag_off_no_breakdown", False, None, False),
            (
                "flag_off_session_multi",
                False,
                BreakdownFilter(breakdowns=[Breakdown(type=MultipleBreakdownType.SESSION, property="$channel_type")]),
                False,
            ),
            ("flag_on_no_breakdown", True, None, False),
            (
                "flag_on_event_multi",
                True,
                BreakdownFilter(breakdowns=[Breakdown(type=MultipleBreakdownType.EVENT, property="$browser")]),
                False,
            ),
            (
                "flag_on_session_multi",
                True,
                BreakdownFilter(breakdowns=[Breakdown(type=MultipleBreakdownType.SESSION, property="$channel_type")]),
                True,
            ),
            (
                "flag_on_session_legacy",
                True,
                BreakdownFilter(breakdown_type=BreakdownType.SESSION, breakdown="$channel_type"),
                True,
            ),
            (
                "flag_on_event_legacy",
                True,
                BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
                False,
            ),
        ]
    )
    @patch("products.product_analytics.backend.hogql_queries.trends.trends_query_runner.feature_enabled_or_false")
    def test_session_property_pre_aggregation_modifier_gate(
        self,
        _name: str,
        flag_enabled: bool,
        breakdown_filter: Optional[BreakdownFilter],
        expected: bool,
        patch_feature_enabled,
    ):
        patch_feature_enabled.return_value = flag_enabled
        runner = TrendsQueryRunner(
            team=self.team,
            query=TrendsQuery(series=[EventsNode(event="$pageview")], breakdownFilter=breakdown_filter),
        )
        assert runner.modifiers.sessionPropertyPreAggregation is expected

    @patch("products.product_analytics.backend.hogql_queries.trends.trends_query_runner.feature_enabled_or_false")
    def test_session_property_pre_aggregation_modifier_clears_on_dashboard_reapply(self, patch_feature_enabled):
        # apply_dashboard_filters re-runs __post_init__. The modifier must reflect the *current*
        # query state, not the initial one — so a session-breakdown query that gets overridden
        # with an event breakdown must clear the modifier back to False.
        from posthog.schema import DashboardFilter

        patch_feature_enabled.return_value = True
        runner = TrendsQueryRunner(
            team=self.team,
            query=TrendsQuery(
                series=[EventsNode(event="$pageview")],
                breakdownFilter=BreakdownFilter(
                    breakdowns=[Breakdown(type=MultipleBreakdownType.SESSION, property="$channel_type")]
                ),
            ),
        )
        assert runner.modifiers.sessionPropertyPreAggregation is True

        runner.apply_dashboard_filters(
            DashboardFilter(
                breakdown_filter=BreakdownFilter(
                    breakdowns=[Breakdown(type=MultipleBreakdownType.EVENT, property="$browser")]
                )
            )
        )
        assert runner.modifiers.sessionPropertyPreAggregation is False

    def test_raises_for_empty_series(self):
        query_runner = TrendsQueryRunner(
            team=self.team,
            query=TrendsQuery(
                series=[],
            ),
        )

        with self.assertRaises(DRFValidationError) as context:
            query_runner.calculate()

        self.assertIn("Trends insights require at least one series.", str(context.exception))

    @patch("products.product_analytics.backend.hogql_queries.trends.trends_query_runner.execute_hogql_query")
    def test_should_throw_exception(self, patch_sync_execute):
        patch_sync_execute.side_effect = Exception("Error thrown inside thread")

        with self.assertRaises(Exception) as e:
            self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                None,
                None,
            )

        self.assertEqual(
            str(e.exception),
            "Error thrown inside thread",
        )

    @parameterized.expand([("without_callback", False, 3), ("with_callback", True, 1)])
    @patch("products.product_analytics.backend.hogql_queries.trends.trends_query_runner.execute_hogql_query")
    def test_on_series_error_stops_the_queued_series_queries(
        self, _name: str, with_callback: bool, expected_queries: int, patch_execute: MagicMock
    ) -> None:
        error = ClickHouseQueryTimeOut()
        patch_execute.side_effect = error
        runner = self._create_query_runner(
            "2020-01-09", "2020-01-20", IntervalType.DAY, [EventsNode(event=event) for event in ("a", "b", "c")]
        )
        callback = MagicMock()
        if with_callback:
            runner.on_series_error = callback

        with self.assertRaises(ClickHouseQueryTimeOut):
            runner.calculate()

        assert patch_execute.call_count == expected_queries
        assert callback.call_args_list == ([call(error)] if with_callback else [])

    def test_to_actors_query_options(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=None, breakdown=None),
        )
        response = runner.to_actors_query_options()

        assert response.day == [
            DayItem(label="9-Jan-2020", value=datetime(2020, 1, 9, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="10-Jan-2020", value=datetime(2020, 1, 10, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="11-Jan-2020", value=datetime(2020, 1, 11, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="12-Jan-2020", value=datetime(2020, 1, 12, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="13-Jan-2020", value=datetime(2020, 1, 13, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="14-Jan-2020", value=datetime(2020, 1, 14, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="15-Jan-2020", value=datetime(2020, 1, 15, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="16-Jan-2020", value=datetime(2020, 1, 16, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="17-Jan-2020", value=datetime(2020, 1, 17, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="18-Jan-2020", value=datetime(2020, 1, 18, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="19-Jan-2020", value=datetime(2020, 1, 19, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="20-Jan-2020", value=datetime(2020, 1, 20, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
        ]

        assert response.breakdown is None

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.compare is None

    def test_to_actors_query_options_compare(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(),
            None,
            CompareFilter(compare=True),
        )
        response = runner.to_actors_query_options()

        assert response.day == [
            DayItem(label="9-Jan-2020", value=datetime(2020, 1, 9, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="10-Jan-2020", value=datetime(2020, 1, 10, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="11-Jan-2020", value=datetime(2020, 1, 11, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="12-Jan-2020", value=datetime(2020, 1, 12, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="13-Jan-2020", value=datetime(2020, 1, 13, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="14-Jan-2020", value=datetime(2020, 1, 14, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="15-Jan-2020", value=datetime(2020, 1, 15, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="16-Jan-2020", value=datetime(2020, 1, 16, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="17-Jan-2020", value=datetime(2020, 1, 17, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="18-Jan-2020", value=datetime(2020, 1, 18, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="19-Jan-2020", value=datetime(2020, 1, 19, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="20-Jan-2020", value=datetime(2020, 1, 20, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
        ]

        assert response.breakdown is None

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.compare == [
            CompareItem(label="Current", value="current"),
            CompareItem(label="Previous", value="previous"),
        ]

    def test_to_actors_query_options_compare_to(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(),
            None,
            compare_filters=CompareFilter(compare=True, compare_to="-1w"),
        )
        response = runner.to_actors_query_options()

        assert response.day == [
            DayItem(label="9-Jan-2020", value=datetime(2020, 1, 9, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="10-Jan-2020", value=datetime(2020, 1, 10, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="11-Jan-2020", value=datetime(2020, 1, 11, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="12-Jan-2020", value=datetime(2020, 1, 12, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="13-Jan-2020", value=datetime(2020, 1, 13, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="14-Jan-2020", value=datetime(2020, 1, 14, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="15-Jan-2020", value=datetime(2020, 1, 15, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="16-Jan-2020", value=datetime(2020, 1, 16, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="17-Jan-2020", value=datetime(2020, 1, 17, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="18-Jan-2020", value=datetime(2020, 1, 18, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="19-Jan-2020", value=datetime(2020, 1, 19, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
            DayItem(label="20-Jan-2020", value=datetime(2020, 1, 20, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC"))),
        ]

        assert response.breakdown is None

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.compare == [
            CompareItem(label="Current", value="current"),
            CompareItem(label="Previous", value="previous"),
        ]

    def test_to_actors_query_options_multiple_series(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            None,
            None,
        )
        response = runner.to_actors_query_options()

        assert response.series == [
            InsightActorsQuerySeries(label="$pageview", value=0),
            InsightActorsQuerySeries(label="$pageleave", value=1),
        ]

    def test_to_actors_query_options_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        # single breakdown
        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser", breakdown_limit=3),
        )

        response = runner.to_actors_query_options()
        assert response.day is not None
        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdown == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label=BREAKDOWN_OTHER_DISPLAY, value="$$_posthog_breakdown_other_$$"),
        ]

        # multiple breakdowns
        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(type=BreakdownType.EVENT, property="$browser")], breakdown_limit=3),
        )

        response = runner.to_actors_query_options()
        assert response.day is not None
        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns is not None
        assert response.breakdowns[0].values == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label=BREAKDOWN_OTHER_DISPLAY, value="$$_posthog_breakdown_other_$$"),
        ]

    def test_to_actors_query_options_breakdowns_boolean(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="bool_field"),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.breakdown == [
            BreakdownItem(label="true", value="true"),
            BreakdownItem(label="false", value="false"),
        ]

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(type=BreakdownType.EVENT, property="bool_field")]),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.breakdowns is not None
        assert response.breakdowns[0].values == [
            BreakdownItem(label="true", value="true"),
            BreakdownItem(label="false", value="false"),
        ]

    def test_to_actors_query_options_breakdowns_histogram(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="prop",
                breakdown_histogram_bin_count=4,
            ),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdown == [
            BreakdownItem(label="[10,17.5]", value="[10,17.5]"),
            BreakdownItem(label="[17.5,25]", value="[17.5,25]"),
            BreakdownItem(label="[25,32.5]", value="[25,32.5]"),
            BreakdownItem(label="[32.5,40.01]", value="[32.5,40.01]"),
            BreakdownItem(label='["",""]', value='["",""]'),
        ]

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(type=BreakdownType.EVENT, property="prop", histogram_bin_count=4)]),
        )
        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns is not None
        assert response.breakdowns[0].values == [
            BreakdownItem(label="[10,17.5]", value="[10,17.5]"),
            BreakdownItem(label="[17.5,25]", value="[17.5,25]"),
            BreakdownItem(label="[25,32.5]", value="[25,32.5]"),
            BreakdownItem(label="[32.5,40.01]", value="[32.5,40.01]"),
            BreakdownItem(label='["",""]', value='["",""]'),
        ]

    def test_to_actors_query_options_breakdowns_cohort(self):
        self._create_test_events()
        flush_persons_and_events()

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[
                {
                    "properties": [
                        {
                            "key": "name",
                            "value": "p1",
                            "type": "person",
                        }
                    ]
                }
            ],
            name="cohort",
        )
        cohort.calculate_people_ch(pending_version=0)

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[cohort.pk]),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.breakdown == [BreakdownItem(label="cohort", value=cohort.pk)]

    def test_to_actors_query_options_breakdowns_hogql(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown_type=BreakdownType.HOGQL, breakdown="properties.$browser"),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]

        assert response.breakdown == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label="Safari", value="Safari"),
        ]

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(type=BreakdownType.HOGQL, property="properties.$browser")]),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns is not None
        assert response.breakdowns[0].values == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label="Safari", value="Safari"),
        ]

    def test_to_actors_query_options_bar_value(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        response = runner.to_actors_query_options()

        assert response.day is None
        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdown == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label="Safari", value="Safari"),
        ]

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE),
            BreakdownFilter(breakdowns=[Breakdown(type=BreakdownType.EVENT, property="$browser")]),
        )

        response = runner.to_actors_query_options()

        assert response.day is None
        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns is not None
        assert response.breakdowns[0].values == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label="Safari", value="Safari"),
        ]

    def test_to_actors_query_options_multiple_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE),
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type=BreakdownType.EVENT, property="$browser"),
                    Breakdown(type=BreakdownType.EVENT, property="prop", histogram_bin_count=2),
                    Breakdown(type=BreakdownType.EVENT, property="bool_field"),
                ]
            ),
        )

        response = runner.to_actors_query_options()

        assert response.day is None
        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns is not None
        assert response.breakdowns[0].values == [
            BreakdownItem(label="Chrome", value="Chrome"),
            BreakdownItem(label="Firefox", value="Firefox"),
            BreakdownItem(label="Edge", value="Edge"),
            BreakdownItem(label="Safari", value="Safari"),
        ]
        assert response.breakdowns[1].values == [
            BreakdownItem(label="[10,25]", value="[10,25]"),
            BreakdownItem(label="[25,40.01]", value="[25,40.01]"),
            BreakdownItem(label='["",""]', value='["",""]'),
        ]
        assert response.breakdowns[2].values == [
            BreakdownItem(label="true", value="true"),
            BreakdownItem(label="false", value="false"),
        ]

    @patch("posthog.hogql.query.sync_execute", wraps=sync_execute)
    def test_limit_is_context_aware(self, mock_sync_execute: MagicMock):
        self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            limit_context=LimitContext.QUERY_ASYNC,
        )

        mock_sync_execute.assert_called_once()
        self.assertIn(f" max_execution_time={HOGQL_INCREASED_MAX_EXECUTION_TIME},", mock_sync_execute.call_args[0][0])

    def test_actors_query_explicit_dates(self):
        self._create_test_events()
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09 12:37:42",
            "2020-01-20 12:37:42",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            None,
            explicit_date=True,
        )

        # date_to starts at specific time
        response = runner.to_actors_query(
            time_frame="2020-01-09", series_index=0, breakdown_value=None, compare_value=None
        )
        assert response.select_from.table.where.exprs[0].right.value == datetime(  # type: ignore
            2020, 1, 9, 12, 37, 42, tzinfo=zoneinfo.ZoneInfo(key="UTC")
        )
        assert response.select_from.table.where.exprs[1].right.value == datetime(  # type: ignore
            2020, 1, 10, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC")
        )

        # date_from ends at specific time
        response = runner.to_actors_query(
            time_frame="2020-01-20", series_index=0, breakdown_value=None, compare_value=None
        )
        assert response.select_from.table.where.exprs[0].right.value == datetime(  # type: ignore
            2020, 1, 20, 0, 0, tzinfo=zoneinfo.ZoneInfo(key="UTC")
        )
        assert response.select_from.table.where.exprs[1].right.value == datetime(  # type: ignore
            2020, 1, 20, 12, 37, 42, tzinfo=zoneinfo.ZoneInfo(key="UTC")
        )

    def test_sampling_adjustment(self):
        for value in list(range(30)):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"person_{value}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"breakdown_value": f"{value}", "amount": 7},
            )

        # line graph
        runner = self._create_query_runner(
            "2020-01-01",
            "2020-01-31",
            IntervalType.MONTH,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )
        runner.query.samplingFactor = 0.1
        response = runner.calculate()
        assert len(response.results) == 1
        # 10% of 30 is 3, so check we're adjusting the results back up
        assert response.results[0]["count"] > 5 and response.results[0]["count"] < 30

        # big number
        runner = self._create_query_runner(
            "2020-01-01",
            "2020-01-31",
            IntervalType.MONTH,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
        )
        runner.query.samplingFactor = 0.1
        response = runner.calculate()
        assert len(response.results) == 1
        # 10% of 30 is 3, so check we're adjusting the results back up
        assert response.results[0]["aggregated_value"] > 5 and response.results[0]["aggregated_value"] < 30

        # property math is not scaled up
        runner = self._create_query_runner(
            "2020-01-01",
            "2020-01-31",
            IntervalType.MONTH,
            [EventsNode(event="$pageview", math=PropertyMathType.MAX, math_property="amount")],
            TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
        )
        runner.query.samplingFactor = 0.1
        response = runner.calculate()
        assert len(response.results) == 1
        assert response.results[0]["aggregated_value"] == 7

    def test_trends_multiple_event_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        # two breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(type="event", property="$browser"), Breakdown(type="event", property="prop")]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [["Chrome", "10"], ["Firefox", "20"], ["Edge", "30"], ["Safari", "40"]]
        assert response.results[0]["label"] == "Chrome::10"
        assert response.results[1]["label"] == "Firefox::20"
        assert response.results[2]["label"] == "Edge::30"
        assert response.results[3]["label"] == "Safari::40"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

        # three breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type="event", property="$browser"),
                    Breakdown(type="event", property="prop"),
                    Breakdown(type="event", property="bool_field"),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [
            ["Chrome", "10", "true"],
            ["Firefox", "20", "false"],
            ["Edge", "30", "true"],
            ["Safari", "40", "false"],
        ]
        assert response.results[0]["label"] == "Chrome::10::true"
        assert response.results[1]["label"] == "Firefox::20::false"
        assert response.results[2]["label"] == "Edge::30::true"
        assert response.results[3]["label"] == "Safari::40::false"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_multiple_breakdowns_have_max_limit(self):
        # max three breakdowns are allowed
        with pytest.raises(ValidationError, match=".*at most 3.*"):
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type="event", property="$browser"),
                    Breakdown(type="event", property="prop"),
                    Breakdown(type="event", property="bool_field"),
                    Breakdown(type="event", property="bool_field"),
                ]
            )

    def test_trends_event_and_person_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        # two breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(type="event", property="$browser"), Breakdown(type="person", property="name")]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [["Chrome", "p1"], ["Firefox", "p2"], ["Edge", "p3"], ["Safari", "p4"]]
        assert response.results[0]["label"] == "Chrome::p1"
        assert response.results[1]["label"] == "Firefox::p2"
        assert response.results[2]["label"] == "Edge::p3"
        assert response.results[3]["label"] == "Safari::p4"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_event_person_group_breakdowns(self):
        self._create_test_groups()
        self._create_test_events_for_groups()
        flush_persons_and_events()

        # two breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type="event", property="$browser"),
                    Breakdown(type="group", group_type_index=0, property="industry"),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [
            ["Chrome", "finance"],
            ["Firefox", "technology"],
            ["Edge", "finance"],
            ["Safari", "$$_posthog_breakdown_null_$$"],
        ]
        assert response.results[0]["label"] == "Chrome::finance"
        assert response.results[1]["label"] == "Firefox::technology"
        assert response.results[2]["label"] == "Edge::finance"
        assert response.results[3]["label"] == "Safari::$$_posthog_breakdown_null_$$"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_event_with_two_group_breakdowns(self):
        self._create_test_groups()
        self._create_test_events_for_groups()
        flush_persons_and_events()

        # two breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type="group", group_type_index=1, property="employee_count"),
                    Breakdown(type="group", group_type_index=0, property="industry"),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [
            ["50-249", "finance"],
            ["$$_posthog_breakdown_null_$$", "finance"],
            ["$$_posthog_breakdown_null_$$", "technology"],
            ["$$_posthog_breakdown_null_$$", "$$_posthog_breakdown_null_$$"],
        ]
        assert response.results[0]["label"] == "50-249::finance"
        assert response.results[1]["label"] == "$$_posthog_breakdown_null_$$::finance"
        assert response.results[2]["label"] == "$$_posthog_breakdown_null_$$::technology"
        assert response.results[3]["label"] == "$$_posthog_breakdown_null_$$::$$_posthog_breakdown_null_$$"
        assert response.results[0]["count"] == 1
        assert response.results[1]["count"] == 6
        assert response.results[2]["count"] == 2
        assert response.results[3]["count"] == 1

    def test_trends_event_with_three_group_breakdowns(self):
        self._create_test_groups()
        self._create_test_events_for_groups()
        flush_persons_and_events()

        # two breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type="group", group_type_index=0, property="industry"),
                    Breakdown(type="group", group_type_index=0, property="name"),
                    Breakdown(type="group", group_type_index=1, property="employee_count"),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [
            ["finance", "Hedgebank", "50-249"],
            ["finance", "Hedgeflix", "$$_posthog_breakdown_null_$$"],
            ["technology", "Hedgebox", "$$_posthog_breakdown_null_$$"],
            ["$$_posthog_breakdown_null_$$", "$$_posthog_breakdown_null_$$", "$$_posthog_breakdown_null_$$"],
        ]
        assert response.results[0]["label"] == "finance::Hedgebank::50-249"
        assert response.results[1]["label"] == "finance::Hedgeflix::$$_posthog_breakdown_null_$$"
        assert response.results[2]["label"] == "technology::Hedgebox::$$_posthog_breakdown_null_$$"
        assert (
            response.results[3]["label"]
            == "$$_posthog_breakdown_null_$$::$$_posthog_breakdown_null_$$::$$_posthog_breakdown_null_$$"
        )
        assert response.results[0]["count"] == 1
        assert response.results[1]["count"] == 6
        assert response.results[2]["count"] == 2
        assert response.results[3]["count"] == 1

    def test_trends_event_metadata_filter_group(self):
        self._create_test_groups()
        self._create_test_events_for_groups()
        flush_persons_and_events()

        # Equals
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    properties=[
                        EventMetadataPropertyFilter(
                            type="event_metadata", operator="exact", key="$group_0", value="org:5"
                        )
                    ],
                )
            ],
            None,
        )
        assert response.results[0]["count"] == 6

        # Not Equals
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    properties=[
                        EventMetadataPropertyFilter(
                            type="event_metadata", operator="is_not", key="$group_0", value="org:5"
                        )
                    ],
                )
            ],
            None,
        )

        assert response.results[0]["count"] == 4

    def test_trends_event_multiple_breakdowns_normalizes_url(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$url": "https://posthog.com/?"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$url": "https://posthog.com"},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={"$url": "https://posthog.com/foo/bar/#"},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$url": "https://posthog.com/foo/bar/"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$url", normalize_url=True),
                ]
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 2
        assert len(breakdown_labels) == 2
        assert breakdown_labels == [
            ["https://posthog.com"],
            ["https://posthog.com/foo/bar"],
        ]

        for normalize_url in (False, None):
            response = self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                None,
                BreakdownFilter(
                    breakdowns=[
                        Breakdown(property="$url", normalize_url=normalize_url),
                    ]
                ),
            )
            breakdown_labels = [result["breakdown_value"] for result in response.results]
            assert len(response.results) == 4
            assert len(breakdown_labels) == 4

    def test_trends_breakdown_with_path_cleaning_enabled(self):
        """Test that path cleaning is applied to breakdown values when enabled"""
        self.team.path_cleaning_filters = [
            {"regex": r"\/product\/\d+", "alias": "/product/:id"},
            {"regex": r"\/user\/\d+", "alias": "/user/:id"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/product/123"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": "/product/456"},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[Series(event="$pageview", timestamps=["2020-01-13T12:00:00Z"])],
                    properties={"$pathname": "/user/789"},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[Series(event="$pageview", timestamps=["2020-01-14T12:00:00Z"])],
                    properties={"$pathname": "/user/999"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown="$pathname", breakdown_path_cleaning=True),
        )

        breakdown_labels = sorted([result["breakdown_value"] for result in response.results])
        assert breakdown_labels == ["/product/:id", "/user/:id"]

    def test_trends_breakdown_with_path_cleaning_disabled(self):
        """Test that path cleaning is not applied when disabled"""
        self.team.path_cleaning_filters = [
            {"regex": r"\/product\/\d+", "alias": "/product/:id"},
            {"regex": r"\/user\/\d+", "alias": "/user/:id"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/product/123"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": "/product/456"},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[Series(event="$pageview", timestamps=["2020-01-13T12:00:00Z"])],
                    properties={"$pathname": "/user/789"},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[Series(event="$pageview", timestamps=["2020-01-14T12:00:00Z"])],
                    properties={"$pathname": "/user/999"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown="$pathname", breakdown_path_cleaning=False),
        )

        breakdown_labels = sorted([result["breakdown_value"] for result in response.results])
        assert breakdown_labels == ["/product/123", "/product/456", "/user/789", "/user/999"]

    def test_trends_breakdown_path_cleaning_with_chained_filters(self):
        """Test that multiple path cleaning filters are applied sequentially"""
        self.team.path_cleaning_filters = [
            {"regex": "thing_a", "alias": "thing_b"},
            {"regex": "thing_b", "alias": "thing_c"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/thing_a"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": "/other"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown="$pathname", breakdown_path_cleaning=True),
        )

        breakdown_labels = sorted([result["breakdown_value"] for result in response.results])
        assert breakdown_labels == ["/other", "/thing_c"]

    def test_trends_breakdown_path_cleaning_combined_with_url_normalization(self):
        """Test that path cleaning and URL normalization work together (path cleaning first)"""
        self.team.path_cleaning_filters = [
            {"regex": r"\/product\/\d+", "alias": "/product/:id"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$current_url": "https://example.com/product/123?utm_source=test"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$current_url": "https://example.com/product/456?utm_campaign=test#anchor"},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[Series(event="$pageview", timestamps=["2020-01-13T12:00:00Z"])],
                    properties={"$current_url": "https://example.com/other?foo=bar"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown="$current_url",
                breakdown_path_cleaning=True,
                breakdown_normalize_url=True,
            ),
        )

        breakdown_labels = sorted([result["breakdown_value"] for result in response.results])
        # Path cleaning happens first (transforms /product/123 to /product/:id)
        # Then URL normalization removes query params and fragments
        # But note: URL normalization doesn't fully clean - it keeps query params in some cases
        # The actual implementation shows path cleaning works on the pathname component
        assert len(breakdown_labels) == 3
        # Check that path cleaning was applied (all /product/* become /product/:id)
        product_urls = [url for url in breakdown_labels if "/product/:id" in url]
        assert len(product_urls) == 2
        # Check that the "other" URL is present
        other_urls = [url for url in breakdown_labels if "/other" in url]
        assert len(other_urls) == 1

    def test_trends_breakdown_path_cleaning_with_no_filters_configured(self):
        """Test that path cleaning disabled when no filters configured"""
        self.team.path_cleaning_filters = []
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/product/123"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": "/product/456"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown="$pathname", breakdown_path_cleaning=True),
        )

        breakdown_labels = sorted([result["breakdown_value"] for result in response.results])
        assert breakdown_labels == ["/product/123", "/product/456"]

    def test_trends_breakdown_path_cleaning_with_null_and_empty_values(self):
        """Test that path cleaning handles null and empty path values correctly"""
        self.team.path_cleaning_filters = [
            {"regex": r"\/product\/\d+", "alias": "/product/:id"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/product/123"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": ""},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[Series(event="$pageview", timestamps=["2020-01-13T12:00:00Z"])],
                    properties={},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown="$pathname", breakdown_path_cleaning=True),
        )

        breakdown_labels = sorted([result["breakdown_value"] for result in response.results])
        assert BREAKDOWN_NULL_STRING_LABEL in breakdown_labels or "" in breakdown_labels
        assert "/product/:id" in breakdown_labels

    def test_trends_breakdown_path_cleaning_with_multiple_breakdowns(self):
        """Test that path cleaning works with multiple breakdown properties"""
        self.team.path_cleaning_filters = [
            {"regex": r"\/product\/\d+", "alias": "/product/:id"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/product/123", "$browser": "Chrome"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": "/product/456", "$browser": "Firefox"},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[Series(event="$pageview", timestamps=["2020-01-13T12:00:00Z"])],
                    properties={"$pathname": "/other", "$browser": "Chrome"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$pathname", type=BreakdownType.EVENT),
                    Breakdown(property="$browser", type=BreakdownType.EVENT),
                ]
            ),
        )

        assert len(response.results) == 3

        for result in response.results:
            pathname, browser = result["breakdown_value"]
            if pathname not in ["/other"]:
                assert pathname in ["/product/123", "/product/456"]

    def test_trends_breakdown_path_cleaning_on_multiple_breakdowns_with_flag_enabled(self):
        """Test path cleaning on first breakdown when using multiple breakdowns"""
        self.team.path_cleaning_filters = [
            {"regex": r"\/product\/\d+", "alias": "/product/:id"},
        ]
        self.team.save()

        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[Series(event="$pageview", timestamps=["2020-01-11T12:00:00Z"])],
                    properties={"$pathname": "/product/123", "$browser": "Chrome"},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"])],
                    properties={"$pathname": "/product/456", "$browser": "Firefox"},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$pathname", type=BreakdownType.EVENT),
                    Breakdown(property="$browser", type=BreakdownType.EVENT),
                ],
                breakdown_path_cleaning=True,
            ),
        )

        assert len(response.results) == 2

        for result in response.results:
            pathname, browser = result["breakdown_value"]
            assert pathname == "/product/:id"
            assert browser in ["Chrome", "Firefox"]

    def test_trends_event_multiple_numeric_breakdowns(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 4},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 8},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={"$bin": 16},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$bin": 32},
                ),
                SeriesFixture(
                    distinct_id="p5",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$bin": 64},
                ),
                SeriesFixture(
                    distinct_id="p6",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T11:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$bin": 128},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$bin"),
                ],
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 6
        assert len(breakdown_labels) == 6
        assert breakdown_labels == [["4"], ["8"], ["128"], ["16"], ["32"], ["64"]]

    def test_trends_event_multiple_numeric_breakdowns_into_bins(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 4},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 8},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={"$bin": 16},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$bin": 32},
                ),
                SeriesFixture(
                    distinct_id="p5",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$bin": 64},
                ),
                SeriesFixture(
                    distinct_id="p6",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T11:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={"$bin": 128},
                ),
                SeriesFixture(
                    distinct_id="p7",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T11:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-16T12:00:00Z"]),
                    ],
                    properties={},
                ),
            ]
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$bin", histogram_bin_count=5),
                ],
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 5
        assert len(breakdown_labels) == 5
        assert breakdown_labels == [
            ["[4,28.8]"],
            ["[103.2,128.01]"],
            ["[28.8,53.6]"],
            ["[53.6,78.4]"],
            [BREAKDOWN_NULL_STRING_LABEL],
        ]
        assert [9, 1, 1, 1, 1] == [r["count"] for r in response.results]

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$bin", histogram_bin_count=5),
                ],
                breakdown_limit=2,
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 3
        assert len(breakdown_labels) == 3
        assert breakdown_labels == [
            ["[4,28.8]"],
            ["[103.2,128.01]"],
            [BREAKDOWN_OTHER_STRING_LABEL],
        ]
        assert [9, 1, 3] == [r["count"] for r in response.results]

    def test_trends_event_histogram_breakdowns_return_equal_result(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 4},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 8},
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={"$bin": 16},
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                        Series(event="$pageleave", timestamps=["2020-01-13T12:00:00Z"]),
                    ],
                    properties={},
                ),
            ]
        )
        flush_persons_and_events()

        single_breakdown_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdown="$bin", breakdown_histogram_bin_count=5),
        )
        multiple_breakdowns_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$bin", histogram_bin_count=5),
                ],
            ),
        )

        single_breakdown_values = [result["breakdown_value"] for result in single_breakdown_response.results]
        multiple_breakdown_values = [result["breakdown_value"][0] for result in multiple_breakdowns_response.results]

        assert len(single_breakdown_response.results) == len(multiple_breakdowns_response.results) == 4
        assert len(single_breakdown_values) == len(multiple_breakdown_values) == 4
        assert (
            single_breakdown_values
            == multiple_breakdown_values
            == [
                "[4,6.4]",
                "[6.4,8.8]",
                "[13.6,16.01]",
                BREAKDOWN_NULL_STRING_LABEL,
            ]
        )
        assert (
            [r["count"] for r in single_breakdown_response.results]
            == [r["count"] for r in multiple_breakdowns_response.results]
            == [6, 2, 1, 1]
        )

    def test_trends_event_breakdowns_handle_null(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                                "2020-01-15T12:00:00Z",
                                "2020-01-17T12:00:00Z",
                                "2020-01-19T12:00:00Z",
                            ],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-11T12:00:00Z",
                                "2020-01-12T12:00:00Z",
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$bin": 4},
                ),
                SeriesFixture(
                    distinct_id="p2",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={"$second_bin": 2},
                ),
            ]
        )
        flush_persons_and_events()

        # single
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown="$bin",
                breakdown_histogram_bin_count=10,
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 2
        assert len(breakdown_labels) == 2
        assert breakdown_labels == ["[4,4.01]", BREAKDOWN_NULL_STRING_LABEL]

        # single and the property is not included by the date range
        response = self._run_trends_query(
            "2020-01-14",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown="$second_bin",
                breakdown_histogram_bin_count=10,
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 1
        assert len(breakdown_labels) == 1
        # must return the placeholder value to ensure the frontend doesn't show an empty cell
        assert breakdown_labels == [BREAKDOWN_NULL_STRING_LABEL]

        # multiple
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(property="$bin", histogram_bin_count=10)]),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 2
        assert len(breakdown_labels) == 2
        assert breakdown_labels == [["[4,4.01]"], [BREAKDOWN_NULL_STRING_LABEL]]

        # multiple, two properties
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$bin", histogram_bin_count=10),
                    Breakdown(property="$second_bin", histogram_bin_count=10),
                ]
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 2
        assert len(breakdown_labels) == 2
        assert breakdown_labels == [
            ["[4,4.01]", BREAKDOWN_NULL_STRING_LABEL],
            [BREAKDOWN_NULL_STRING_LABEL, "[2,2.01]"],
        ]

        # multiple and the property is not included by the date range
        response = self._run_trends_query(
            "2020-01-14",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$second_bin", histogram_bin_count=10),
                ]
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 1
        assert len(breakdown_labels) == 1
        # must return the placeholder value to ensure the frontend doesn't show an empty cell
        assert breakdown_labels == [[BREAKDOWN_NULL_STRING_LABEL]]

    def test_trends_event_breakdowns_can_combine_bool_sting_and_numeric_in_any_order(self):
        self._create_test_events()
        flush_persons_and_events()

        breakdowns = [
            Breakdown(property="prop", histogram_bin_count=2),
            Breakdown(property="$browser"),
            Breakdown(property="bool_field"),
        ]
        for breakdown_filter in itertools.combinations(breakdowns, 3):
            response = self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                None,
                BreakdownFilter(breakdowns=breakdown_filter),
            )
            breakdown_labels = [sorted(result["breakdown_value"]) for result in response.results]

            assert len(response.results) == 4
            assert len(breakdown_labels) == 4
            assert breakdown_labels == [
                sorted(["[10,25]", "Chrome", "true"]),
                sorted(["[10,25]", "Firefox", "false"]),
                sorted(["[25,40.01]", "Edge", "true"]),
                sorted(["[25,40.01]", "Safari", "false"]),
            ]

    def test_trends_event_breakdowns_handle_none_histogram_bin_count(self):
        self._create_test_events()
        flush_persons_and_events()

        # multiple
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="prop", histogram_bin_count=2),
                    Breakdown(property="$browser", histogram_bin_count=None),
                ]
            ),
        )
        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert len(breakdown_labels) == 4
        assert breakdown_labels == [
            ["[10,25]", "Chrome"],
            ["[10,25]", "Firefox"],
            ["[25,40.01]", "Edge"],
            ["[25,40.01]", "Safari"],
        ]

    def test_trends_event_math_session_duration_with_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        s_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.MEDIAN, math_property="$session_duration")],
            None,
            BreakdownFilter(
                breakdown="$session_duration",
                breakdown_type=BreakdownType.SESSION,
            ),
        )
        m_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.MEDIAN, math_property="$session_duration")],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(property="$session_duration", type=MultipleBreakdownType.SESSION)],
            ),
        )

        single_breakdown_values = [result["breakdown_value"] for result in s_response.results]
        multiple_breakdown_values = [result["breakdown_value"][0] for result in m_response.results]

        assert len(s_response.results) == len(m_response.results) == 1
        assert len(single_breakdown_values) == len(multiple_breakdown_values) == 1
        assert single_breakdown_values == multiple_breakdown_values == ["0"]
        assert s_response.results[0]["label"] == m_response.results[0]["label"] == "0"
        assert s_response.results[0]["count"] == m_response.results[0]["count"] == 0

    def test_trends_event_math_session_duration_with_breakdowns_and_histogram_bins(self):
        self._create_test_events()
        flush_persons_and_events()

        s_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="$session_duration")],
            None,
            BreakdownFilter(
                breakdown="$session_duration", breakdown_type=BreakdownType.SESSION, breakdown_histogram_bin_count=4
            ),
        )
        m_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.AVG, math_property="$session_duration")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$session_duration", type=MultipleBreakdownType.SESSION, histogram_bin_count=4)
                ],
            ),
        )

        single_breakdown_values = [result["breakdown_value"] for result in s_response.results]
        multiple_breakdown_values = [result["breakdown_value"][0] for result in m_response.results]

        assert len(s_response.results) == len(m_response.results) == 1
        assert len(single_breakdown_values) == len(multiple_breakdown_values) == 1
        assert single_breakdown_values == multiple_breakdown_values == ["[0,0.01]"]
        assert s_response.results[0]["label"] == m_response.results[0]["label"] == "[0,0.01]"
        assert s_response.results[0]["count"] == m_response.results[0]["count"] == 0

    def test_trends_event_math_wau_with_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        s_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)],
            None,
            BreakdownFilter(breakdown="$session_duration", breakdown_type="session", breakdown_histogram_bin_count=4),
        )
        m_response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.WEEKLY_ACTIVE)],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(property="$session_duration", type="session", histogram_bin_count=4)],
            ),
        )

        single_breakdown_values = [result["breakdown_value"] for result in s_response.results]
        multiple_breakdown_values = [result["breakdown_value"][0] for result in m_response.results]

        assert len(s_response.results) == len(m_response.results) == 1
        assert len(single_breakdown_values) == len(multiple_breakdown_values) == 1
        assert single_breakdown_values == multiple_breakdown_values == ["[0,0.01]"]
        assert s_response.results[0]["label"] == m_response.results[0]["label"] == "[0,0.01]"
        assert s_response.results[0]["count"] == m_response.results[0]["count"] == 33

    def test_trends_event_math_mau_with_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        s_response = self._run_trends_query(
            "2020-01-09",
            "2020-02-10",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.MONTHLY_ACTIVE)],
            None,
            BreakdownFilter(breakdown="$browser"),
        )
        m_response = self._run_trends_query(
            "2020-01-09",
            "2020-02-10",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.MONTHLY_ACTIVE)],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(property="$browser", type="event")],
            ),
        )

        single_breakdown_values = [result["breakdown_value"] for result in s_response.results]
        multiple_breakdown_values = [result["breakdown_value"][0] for result in m_response.results]

        assert len(s_response.results) == len(m_response.results) == 4
        assert len(single_breakdown_values) == len(multiple_breakdown_values) == 4
        assert single_breakdown_values == multiple_breakdown_values == ["Firefox", "Chrome", "Edge", "Safari"]
        assert s_response.results[0]["count"] == m_response.results[0]["count"] == 33
        assert s_response.results[1]["count"] == m_response.results[1]["count"] == 31
        assert s_response.results[2]["count"] == m_response.results[2]["count"] == 30
        assert s_response.results[3]["count"] == m_response.results[3]["count"] == 27

    def test_trends_multiple_breakdowns_hogql(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(property="properties.$browser", type=MultipleBreakdownType.HOGQL)]),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == [["Chrome"], ["Firefox"], ["Edge"], ["Safari"]]
        assert response.results[0]["label"] == "Chrome"
        assert response.results[1]["label"] == "Firefox"
        assert response.results[2]["label"] == "Edge"
        assert response.results[3]["label"] == "Safari"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_multiple_breakdowns_hogql_and_numeric_prop(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="properties.$browser", type=MultipleBreakdownType.HOGQL),
                    Breakdown(property="prop", histogram_bin_count=2),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == [
            ["Chrome", "[10,25]"],
            ["Firefox", "[10,25]"],
            ["Edge", "[25,40.01]"],
            ["Safari", "[25,40.01]"],
        ]
        assert response.results[0]["label"] == "Chrome::[10,25]"
        assert response.results[1]["label"] == "Firefox::[10,25]"
        assert response.results[2]["label"] == "Edge::[25,40.01]"
        assert response.results[3]["label"] == "Safari::[25,40.01]"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1

    def test_trends_event_multiple_breakdowns_combined_types(self):
        """
        Test all possible combinations do not throw.
        """
        self._create_test_groups()
        self._create_test_events_for_groups()
        flush_persons_and_events()

        breakdowns = [
            Breakdown(property="prop", histogram_bin_count=2, type=MultipleBreakdownType.EVENT),
            Breakdown(property="$browser", type=MultipleBreakdownType.EVENT),
            Breakdown(property="bool_field", type=MultipleBreakdownType.EVENT),
            Breakdown(property="properties.$browser", type=MultipleBreakdownType.HOGQL),
            Breakdown(property="name", type=MultipleBreakdownType.PERSON),
            Breakdown(property="$session_duration", type=MultipleBreakdownType.SESSION),
            Breakdown(type="group", group_type_index=1, property="employee_count"),
            Breakdown(type="group", group_type_index=0, property="industry"),
        ]

        for breakdown_filter in itertools.permutations(breakdowns, 2):
            response = self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                None,
                BreakdownFilter(breakdowns=breakdown_filter),
            )
            breakdown_labels = [sorted(result["breakdown_value"]) for result in response.results]

            self.assertNotEqual(len(response.results), 0, breakdown_filter)
            self.assertNotEqual(len(breakdown_labels), 0, breakdown_filter)

    def test_trends_multiple_breakdowns_multiple_hogql(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(type=MultipleBreakdownType.HOGQL, property="properties.$browser")]),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 8
        assert breakdown_labels == [
            ["Chrome"],
            ["Firefox"],
            ["Edge"],
            ["Safari"],
            ["Chrome"],
            ["Edge"],
            ["Firefox"],
            ["Safari"],
        ]
        assert response.results[0]["label"] == f"$pageview - Chrome"
        assert response.results[1]["label"] == f"$pageview - Firefox"
        assert response.results[2]["label"] == f"$pageview - Edge"
        assert response.results[3]["label"] == f"$pageview - Safari"
        assert response.results[4]["label"] == f"$pageleave - Chrome"
        assert response.results[5]["label"] == f"$pageleave - Edge"
        assert response.results[6]["label"] == f"$pageleave - Firefox"
        assert response.results[7]["label"] == f"$pageleave - Safari"
        assert response.results[0]["count"] == 6
        assert response.results[1]["count"] == 2
        assert response.results[2]["count"] == 1
        assert response.results[3]["count"] == 1
        assert response.results[4]["count"] == 3
        assert response.results[5]["count"] == 1
        assert response.results[6]["count"] == 1
        assert response.results[7]["count"] == 1

    def test_to_insight_query_applies_multiple_breakdowns(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE),
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type=BreakdownType.EVENT, property="$browser"),
                    Breakdown(type=BreakdownType.EVENT, property="prop", histogram_bin_count=2),
                    Breakdown(type=BreakdownType.EVENT, property="bool_field"),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == [
            ["Chrome", "[10,25]", "true"],
            ["Firefox", "[10,25]", "false"],
            ["Edge", "[25,40.01]", "true"],
            ["Safari", "[25,40.01]", "false"],
        ]

    def test_to_actors_query_options_orders_options_with_histogram_breakdowns(self):
        self._create_test_events()
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p99",
                    events=[
                        Series(
                            event="$pageview",
                            timestamps=["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"],
                        ),
                        Series(
                            event="$pageleave",
                            timestamps=[
                                "2020-01-13T12:00:00Z",
                            ],
                        ),
                    ],
                    properties={},
                ),
            ]
        )
        flush_persons_and_events()

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdown_type=BreakdownType.EVENT,
                breakdown="prop",
                breakdown_histogram_bin_count=4,
            ),
        )

        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdown == [
            BreakdownItem(label="[10,17.5]", value="[10,17.5]"),
            BreakdownItem(label="[17.5,25]", value="[17.5,25]"),
            BreakdownItem(label="[25,32.5]", value="[25,32.5]"),
            BreakdownItem(label="[32.5,40.01]", value="[32.5,40.01]"),
            BreakdownItem(label='["",""]', value='["",""]'),
            BreakdownItem(label=BREAKDOWN_NULL_DISPLAY, value=BREAKDOWN_NULL_STRING_LABEL),
        ]

        runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(breakdowns=[Breakdown(type=BreakdownType.EVENT, property="prop", histogram_bin_count=4)]),
        )
        response = runner.to_actors_query_options()

        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns is not None
        assert response.series == [InsightActorsQuerySeries(label="$pageview", value=0)]
        assert response.breakdowns[0].values == [
            BreakdownItem(label="[10,17.5]", value="[10,17.5]"),
            BreakdownItem(label="[17.5,25]", value="[17.5,25]"),
            BreakdownItem(label="[25,32.5]", value="[25,32.5]"),
            BreakdownItem(label="[32.5,40.01]", value="[32.5,40.01]"),
            BreakdownItem(label='["",""]', value='["",""]'),
            BreakdownItem(label=BREAKDOWN_NULL_DISPLAY, value=BREAKDOWN_NULL_STRING_LABEL),
        ]

    def test_to_insight_query_applies_breakdown_limit(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE),
            BreakdownFilter(breakdown="$browser", breakdown_limit=2),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 3
        assert breakdown_labels == ["Chrome", "Firefox", BREAKDOWN_OTHER_STRING_LABEL]

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_BAR_VALUE),
            BreakdownFilter(breakdowns=[Breakdown(property="$browser")], breakdown_limit=2),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 3
        assert breakdown_labels == [["Chrome"], ["Firefox"], [BREAKDOWN_OTHER_STRING_LABEL]]

    def test_trends_table_uses_breakdown_bins(self):
        self._create_test_events()
        flush_persons_and_events()

        for display in [
            ChartDisplayType.ACTIONS_PIE,
            ChartDisplayType.ACTIONS_BAR_VALUE,
            ChartDisplayType.ACTIONS_TABLE,
        ]:
            response = self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                TrendsFilter(display=display),
                BreakdownFilter(
                    breakdown="prop",
                    breakdown_type=MultipleBreakdownType.EVENT,
                    breakdown_histogram_bin_count=2,
                    breakdown_limit=10,
                    breakdown_hide_other_aggregation=True,
                ),
            )

            breakdown_labels = [result["breakdown_value"] for result in response.results]
            assert len(response.results) == 2
            assert breakdown_labels == ["[10,25]", "[25,40.01]"]
            assert response.results[0]["aggregated_value"] == 8
            assert response.results[1]["aggregated_value"] == 2

            response = self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [EventsNode(event="$pageview")],
                TrendsFilter(display=display),
                BreakdownFilter(
                    breakdowns=[Breakdown(property="prop", type=MultipleBreakdownType.EVENT, histogram_bin_count=2)],
                    breakdown_limit=10,
                    breakdown_hide_other_aggregation=True,
                ),
            )

            breakdown_labels = [result["breakdown_value"] for result in response.results]
            assert len(response.results) == 2
            assert breakdown_labels == [["[10,25]"], ["[25,40.01]"]]
            assert response.results[0]["aggregated_value"] == 8
            assert response.results[1]["aggregated_value"] == 2

    def test_trends_math_first_time_for_user_basic(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 4
        assert response.results[0]["data"] == [1, 0, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0]

        # must not include the person with the id `p2`
        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 3
        assert response.results[0]["data"] == [0, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0]

        # must not include the persons with the ids `p1` and `p2`
        response = self._run_trends_query(
            "2020-01-12",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 2
        assert response.results[0]["data"] == [1, 0, 0, 1, 0, 0, 0, 0, 0]

        # no such persons
        response = self._run_trends_query(
            "2020-01-16",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 0
        assert response.results[0]["data"] == [0, 0, 0, 0, 0]

    @parameterized.expand(
        [
            # Full range: each group counted on the day of its first-ever pageview
            ("2020-01-09", 4, [1, 0, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0]),
            # Narrowed start drops groups whose first-ever pageview predates the range
            ("2020-01-12", 2, [1, 0, 0, 1, 0, 0, 0, 0, 0]),
        ]
    )
    def test_trends_math_first_time_for_group(self, date_from, expected_count, expected_data):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        self._create_test_events_for_groups()
        flush_persons_and_events()

        response = self._run_trends_query(
            date_from,
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=GroupMathType.FIRST_TIME_FOR_GROUP,
                    math_group_type_index=MathGroupTypeIndex.NUMBER_0,
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == expected_count
        assert response.results[0]["data"] == expected_data

    def test_trends_math_first_matching_event_for_group_applies_filter(self):
        create_group_type_mapping_without_created_at(
            team=self.team,
            project_id=self.team.project_id,
            group_type="organization",
            group_type_index=0,
        )
        self._create_test_events_for_groups()
        flush_persons_and_events()

        # Only the group on Chrome (org:5) matches; it is counted on its first matching pageview (2020-01-11)
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=GroupMathType.FIRST_MATCHING_EVENT_FOR_GROUP,
                    math_group_type_index=MathGroupTypeIndex.NUMBER_0,
                    properties=[EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT)],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]

    def test_trends_math_first_time_for_group_ignores_events_without_a_group(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        self._create_test_events_for_groups()
        # An event with no group key must not count as a group of its own, on any day
        _create_person(team_id=self.team.pk, distinct_ids=["no_group"])
        for timestamp in ["2020-01-10T12:00:00Z", "2020-01-14T12:00:00Z"]:
            _create_event(team=self.team, event="$pageview", distinct_id="no_group", timestamp=timestamp)
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=GroupMathType.FIRST_TIME_FOR_GROUP,
                    math_group_type_index=MathGroupTypeIndex.NUMBER_0,
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert response.results[0]["count"] == 4
        assert response.results[0]["data"] == [1, 0, 1, 1, 0, 0, 1, 0, 0, 0, 0, 0]

    def test_trends_math_first_time_for_group_actors_are_groups(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        self._create_test_events_for_groups()
        flush_persons_and_events()

        query_runner = self._create_query_runner(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=GroupMathType.FIRST_TIME_FOR_GROUP,
                    math_group_type_index=MathGroupTypeIndex.NUMBER_0,
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        # org:5's first-ever pageview is on 2020-01-11, so it is the only actor behind that day's count
        actors_query = query_runner.to_actors_query(time_frame="2020-01-11", series_index=0)
        result = execute_hogql_query(query=actors_query, team=self.team)

        assert [str(row[0]) for row in result.results] == ["org:5"]

    def test_trends_math_first_time_for_user_breakdowns_basic(self):
        self._create_test_events()
        flush_persons_and_events()

        # single breakdown
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="$browser"),
        )

        assert len(response.results) == 4

        count = [result["count"] for result in response.results]
        assert count == [1, 1, 1, 1]

        breakdowns = [result["breakdown_value"] for result in response.results]
        assert breakdowns == ["Chrome", "Edge", "Firefox", "Safari"]

        data = [result["data"] for result in response.results]
        matrix = [
            [0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0],
            [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0],
        ]
        assert data == matrix

        # multiple breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdowns=[Breakdown(property="$browser")]),
        )

        assert len(response.results) == 4

        count = [result["count"] for result in response.results]
        assert count == [1, 1, 1, 1]

        breakdowns = [result["breakdown_value"] for result in response.results]
        assert breakdowns == [["Chrome"], ["Edge"], ["Firefox"], ["Safari"]]

        data = [result["data"] for result in response.results]
        assert data == matrix

    def test_trends_math_first_time_for_user_breakdowns_with_bins(self):
        self._create_test_events()
        flush_persons_and_events()

        # single breakdown
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown="prop", breakdown_type=BreakdownType.EVENT, breakdown_histogram_bin_count=2),
        )

        assert len(response.results) == 2

        count = [result["count"] for result in response.results]
        assert count == [2, 2]

        breakdowns = [result["breakdown_value"] for result in response.results]
        assert breakdowns == ["[10,25]", "[25,40.01]"]

        data = [result["data"] for result in response.results]
        matrix = [
            [1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 1, 0, 0, 1, 0, 0, 0, 0, 0],
        ]
        assert data == matrix

        # multiple breakdowns
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdowns=[Breakdown(property="prop", type=BreakdownType.EVENT, histogram_bin_count=2)]),
        )

        assert len(response.results) == 2

        count = [result["count"] for result in response.results]
        assert count == [2, 2]

        breakdowns = [result["breakdown_value"] for result in response.results]
        assert breakdowns == [["[10,25]"], ["[25,40.01]"]]

        data = [result["data"] for result in response.results]
        assert data == matrix

    def test_trends_math_first_time_for_user_with_filters(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Chrome")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[PersonPropertyFilter(key="name", operator=PropertyOperator.EXACT, value="p4")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0]

    def test_trends_math_first_time_for_user_with_total_values(self):
        self._create_test_events()
        flush_persons_and_events()

        for display in [
            ChartDisplayType.ACTIONS_PIE,
            ChartDisplayType.ACTIONS_BAR_VALUE,
            ChartDisplayType.ACTIONS_TABLE,
            ChartDisplayType.BOLD_NUMBER,
        ]:
            response = self._run_trends_query(
                "2020-01-09",
                "2020-01-20",
                IntervalType.DAY,
                [
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=display),
            )

            assert len(response.results) == 1
            assert response.results[0]["aggregated_value"] == 4

            response = self._run_trends_query(
                "2020-01-14",
                "2020-01-20",
                IntervalType.DAY,
                [
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=display),
            )

            assert len(response.results) == 1
            assert response.results[0]["aggregated_value"] == 1

    def test_trends_math_first_time_for_user_handles_multiple_ids(self):
        timestamp = "2020-01-11T12:00:00Z"

        with time_machine.travel(timestamp, tick=False):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=["anon1", "p1"],
                properties={},
            )
            _create_person(
                team_id=self.team.pk,
                distinct_ids=["anon2", "p2"],
                properties={},
            )
            _create_person(
                team_id=self.team.pk,
                distinct_ids=["anon3"],
                properties={},
            )

        # p1
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="anon1",
            timestamp="2020-01-11T12:00:00Z",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-12T12:00:00Z",
            properties={},
        )

        # p2
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="anon2",
            timestamp="2020-01-12T12:00:00Z",
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp="2020-01-12T12:01:00Z",
            properties={},
        )

        # anon3
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="anon3",
            timestamp="2020-01-12T12:00:00Z",
            properties={},
        )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 3
        assert response.results[0]["data"] == [0, 0, 1, 2]

    def test_trends_math_first_time_for_user_filters_first_events(self):
        timestamp = "2020-01-11T12:00:00Z"

        with time_machine.travel(timestamp, tick=False):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=["anon1", "p1"],
                properties={},
            )

        # p1
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="anon1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"$browser": "Chrome"},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-12T12:00:00Z",
            properties={"$browser": "Safari"},
        )

        create_property_definition(team_id=self.team.id, name="$browser", property_type=PropertyType.String)

        # has data
        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Chrome")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 1, 0]

        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Chrome")],
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 1, 0]

        # no data
        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Safari")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 0
        assert response.results[0]["data"] == [0, 0, 0]

        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Safari")],
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 0
        assert response.results[0]["data"] == [0, 0, 0]

    def test_trends_math_first_time_for_user_prioritizes_first_event(self):
        timestamp = "2020-01-11T12:00:00Z"

        with time_machine.travel(timestamp, tick=False):
            _create_person(
                team_id=self.team.pk,
                distinct_ids=["p1"],
                properties={},
            )

        # p1
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"$browser": "Chrome"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"$browser": "Safari"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:01Z",
            properties={"$browser": "Firefox"},
        )

        create_property_definition(team_id=self.team.id, name="$browser", property_type=PropertyType.String)

        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Chrome")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 1, 0]

        # Tricky: events with the same timestamp but different properties will still be considered as a first-time appearance.
        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Safari")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 1, 0]

        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-12",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Firefox")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 0

    def test_trends_math_first_time_for_user_date_ranges(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_TIME_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Chrome")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert len(response.results[0]["days"]) == 12
        assert response.results[0]["days"][0] == "2020-01-09"
        assert response.results[0]["days"][11] == "2020-01-20"

    def test_trends_math_first_time_for_user_interval_types(self):
        self._create_test_events()
        flush_persons_and_events()

        with time_machine.travel("2020-01-20", tick=False):
            response = self._run_trends_query(
                "-180d",
                None,
                IntervalType.MONTH,
                [
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 4
        assert len(response.results[0]["days"]) == 7

        with time_machine.travel("2020-01-20", tick=False):
            response = self._run_trends_query(
                "-180d",
                None,
                IntervalType.WEEK,
                [
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 4
        assert len(response.results[0]["days"]) == 27

        with time_machine.travel("2020-01-20", tick=False):
            response = self._run_trends_query(
                "-30d",
                None,
                IntervalType.HOUR,
                [
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 4
        assert len(response.results[0]["days"]) == 721

        with time_machine.travel("2020-01-11T12:30:00Z", tick=False):
            response = self._run_trends_query(
                "-1h",
                None,
                IntervalType.MINUTE,
                [
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert len(response.results[0]["days"]) == 61

    def test_trends_math_first_time_for_user_all_events(self):
        self._create_test_events()
        flush_persons_and_events()

        with time_machine.travel("2020-01-20", tick=False):
            response = self._run_trends_query(
                "-180d",
                None,
                IntervalType.MONTH,
                [
                    EventsNode(
                        event=None,
                        math=BaseMathType.FIRST_TIME_FOR_USER,
                    )
                ],
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            )

            assert len(response.results) == 1
            assert response.results[0]["count"] == 4

    def test_trends_math_first_time_for_user_actions(self):
        self._create_test_events()
        flush_persons_and_events()

        action = create_action(
            team=self.team,
            name="viewed from chrome and left",
            steps_json=[
                {
                    "event": "$pageview",
                    "properties": [{"key": "$browser", "type": "event", "value": "Chrome", "operator": "icontains"}],
                },
                {
                    "event": "$pageleave",
                    "properties": [{"key": "$browser", "type": "event", "value": "Chrome", "operator": "icontains"}],
                },
            ],
        )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [ActionsNode(id=action.id, math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]

        action = create_action(
            team=self.team,
            name="viewed from chrome or firefox",
            steps_json=[
                {
                    "event": "$pageview",
                    "properties": [{"key": "$browser", "type": "event", "value": "Chrome", "operator": "icontains"}],
                },
                {
                    "event": "$pageview",
                    "properties": [{"key": "$browser", "type": "event", "value": "Firefox", "operator": "icontains"}],
                },
            ],
        )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [ActionsNode(id=action.id, math=BaseMathType.FIRST_TIME_FOR_USER)],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 2
        assert response.results[0]["data"] == [1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]

    @parameterized.expand(
        [
            ("event_series", _flag_call_event_series, ["probe-flag"], 2),
            ("event_series_with_two_flag_keys", _flag_call_event_series, ["probe-flag", "other-flag"], 3),
            ("action_series", _flag_call_action_series, ["probe-flag"], 2),
            ("action_with_two_flag_call_steps", _flag_call_action_series, ["probe-flag", "other-flag"], 3),
            ("daily_active_users", _flag_call_event_series, ["probe-flag"], 2, BaseMathType.DAU),
            (
                "breakdown_by_response",
                _flag_call_event_series,
                ["probe-flag"],
                2,
                None,
                BreakdownFilter(breakdown="$feature_flag_response", breakdown_type=BreakdownType.EVENT),
            ),
            ("test_account_filters", _flag_call_event_series, ["probe-flag"], 2, None, None, True),
            (
                "mode_1",
                _flag_call_event_series,
                ["probe-flag"],
                2,
                None,
                None,
                False,
                FlagEvaluationsMode.READ_FLAG_EVALUATIONS,
            ),
        ]
    )
    def test_flag_call_series_reads_flag_evaluations_when_the_org_reads_flag_evaluations(
        self,
        _name: str,
        series: Callable[[Team, list[str]], EventsNode | ActionsNode],
        flag_keys: list[str],
        expected_count: int,
        math: BaseMathType | None = None,
        breakdown: BreakdownFilter | None = None,
        filter_test_accounts: bool = False,
        mode: FlagEvaluationsMode = FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY,
    ):
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization, defaults={"flag_evaluations_mode": mode}
        )
        if filter_test_accounts:
            self.team.test_account_filters = [
                {"key": "email", "value": "@posthog.com", "operator": "not_icontains", "type": "person"}
            ]
            self.team.save()
        _create_flag_evaluations(self.team.pk, "probe-flag", count=2)
        _create_flag_evaluations(self.team.pk, "other-flag")
        _create_flag_evaluations(self.team.pk, "unselected-flag")
        node = series(self.team, flag_keys)
        if math is not None:
            node = node.model_copy(update={"math": math})

        # Mode 2 raises when the swapped query reads people differently, so the persons-on-events mode is fixed.
        # Mode 1 reads events on the native-JSON events table, so the events table is fixed too.
        response = self._run_trends_query(
            "-7d",
            None,
            IntervalType.DAY,
            [node],
            breakdown=breakdown,
            filter_test_accounts=filter_test_accounts,
            hogql_modifiers=HogQLQueryModifiers(
                personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS,
                useNewEventsSchema=False,
            ),
        )

        assert response.results[0]["count"] == expected_count
        if breakdown is not None:
            assert response.results[0]["breakdown_value"] == "true"

    def test_flag_call_series_broken_down_by_two_cohorts_reads_flag_evaluations_once_events_gets_no_flag_calls(self):
        OrganizationFeatureFlagsConfig.objects.update_or_create(
            organization=self.organization,
            defaults={"flag_evaluations_mode": FlagEvaluationsMode.FLAG_EVALUATIONS_ONLY},
        )
        cohorts = []
        for name, calls in (("p1", 2), ("p2", 1)):
            person = _create_person(team=self.team, distinct_ids=[name], properties={"name": name})
            _create_flag_evaluations(self.team.pk, "probe-flag", count=calls, distinct_id=name, person_id=person.uuid)
            cohort = Cohort.objects.create(
                team=self.team,
                groups=[{"properties": [{"key": "name", "value": name, "type": "person"}]}],
                name=f"cohort {name}",
            )
            cohort.calculate_people_ch(pending_version=0)
            cohorts.append(cohort)

        with patch(
            "posthog.hogql.database.database.feature_enabled_or_false",
            side_effect=lambda key, *args, **kwargs: key == "hogql-flag-calls-from-flag-evaluations",
        ):
            # Two cohorts make the runner join `__in_cohort`, and the series pin compares `event` without a table name.
            response = self._run_trends_query(
                "-7d",
                None,
                IntervalType.DAY,
                [_flag_call_event_series(self.team, ["probe-flag"])],
                breakdown=BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[c.pk for c in cohorts]),
                hogql_modifiers=HogQLQueryModifiers(
                    personsOnEventsMode=PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_ON_EVENTS
                ),
            )

        assert {result["breakdown_value"]: result["count"] for result in response.results} == {
            cohorts[0].pk: 2,
            cohorts[1].pk: 1,
        }

    def test_multiple_breakdowns_work_with_formula(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH, formula="A*10"),
            BreakdownFilter(breakdowns=[Breakdown(property="$browser", type=MultipleBreakdownType.EVENT)]),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]

        assert len(response.results) == 4
        assert breakdown_labels == [["Chrome"], ["Firefox"], ["Edge"], ["Safari"]]
        assert [result["data"] for result in response.results] == [
            [0, 0, 10, 10, 10, 0, 10, 0, 10, 0, 10, 0],
            [10, 0, 0, 10, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 10, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 0, 0, 0, 10, 0, 0, 0, 0, 0],
        ]

    def test_multiple_series_and_multiple_breakdowns_work_with_formula(self):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH, formula="A/B*100"),
            BreakdownFilter(
                breakdowns=[
                    Breakdown(property="$browser", type=MultipleBreakdownType.EVENT),
                    Breakdown(property="prop", type=MultipleBreakdownType.EVENT, histogram_bin_count=2),
                ]
            ),
        )

        breakdown_labels = [result["breakdown_value"] for result in response.results]
        assert len(response.results) == 4
        assert breakdown_labels == [
            ["Chrome", "[10,25]"],
            ["Firefox", "[10,25]"],
            ["Edge", "[25,40.01]"],
            ["Safari", "[25,40.01]"],
        ]
        assert [result["data"] for result in response.results] == [
            [0, 0, 100, 100, 100, 0, 100, 0, 100, 0, 100, 0],
            [100, 0, 0, 100, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 100, 0, 0, 0, 0, 0, 0, 0, 0],
            [0, 0, 0, 0, 0, 0, 100, 0, 0, 0, 0, 0],
        ]

    def test_trends_with_formula_and_multiple_breakdowns_hide_other_breakdowns(self):
        create_property_definition(team_id=self.team.id, name="breakdown_value", property_type=PropertyType.String)

        for value in list(range(30)):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"person_{value}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"breakdown_value": str(value)},
            )

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH, formula="A+B"),
            BreakdownFilter(
                breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)], breakdown_limit=10
            ),
        )
        breakdowns = [b for result in response.results for b in result["breakdown_value"]]
        self.assertIn(BREAKDOWN_OTHER_STRING_LABEL, breakdowns)

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageview")],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH, formula="A+B"),
            BreakdownFilter(
                breakdowns=[Breakdown(property="breakdown_value", type=MultipleBreakdownType.EVENT)],
                breakdown_limit=10,
                breakdown_hide_other_aggregation=True,
            ),
        )
        breakdowns = [b for result in response.results for b in result["breakdown_value"]]
        self.assertNotIn(BREAKDOWN_OTHER_STRING_LABEL, breakdowns)

    def test_trends_aggregation_total_with_null(self):
        self._create_events(
            [
                SeriesFixture(
                    distinct_id="p1",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-08T12:00:00Z"]),
                    ],
                    properties={
                        "$browser": "Chrome",
                        "prop": 30,
                        "bool_field": True,
                        "nullable_prop": "1.1",
                    },
                ),
                SeriesFixture(
                    distinct_id="p7",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                    ],
                    properties={
                        "$browser": "Chrome",
                        "prop": 30,
                        "bool_field": True,
                        "nullable_prop": "1.1",
                    },
                ),
                SeriesFixture(
                    distinct_id="p3",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-12T12:00:00Z"]),
                    ],
                    properties={
                        "$browser": "Chrome",
                        "prop": 30,
                        "bool_field": True,
                        "nullable_prop": "garbage",
                    },
                ),
                SeriesFixture(
                    distinct_id="p4",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-15T12:00:00Z"]),
                    ],
                    properties={
                        "$browser": "Chrome",
                        "prop": 40,
                        "bool_field": False,
                        "nullable_prop": "garbage",
                    },
                ),
                SeriesFixture(
                    distinct_id="p5",
                    events=[
                        Series(event="$pageview", timestamps=["2020-01-09T12:00:00Z"]),
                    ],
                    properties={
                        "$browser": "Chrome",
                        "prop": 40,
                        "bool_field": False,
                        "nullable_prop": "garbage",
                    },
                ),
            ]
        )

        # need to let property be inferred as a different type first and then override
        # to get the `toFloat` cast
        set_property_type(team_id=self.team.id, name="nullable_prop", property_type=PropertyType.Numeric)

        response = self._run_trends_query(
            "2020-01-08",
            "2020-01-15",
            IntervalType.DAY,
            [EventsNode(event="$pageview", math=PropertyMathType.SUM, math_property="nullable_prop")],
            None,
            BreakdownFilter(breakdown="$browser", breakdown_type=BreakdownType.EVENT),
        )

        assert len(response.results) == 1
        assert response.results[0]["data"] == [1.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.1]

    def test_trends_aggregation_first_matching_event_for_user(self):
        _create_person(
            team=self.team,
            distinct_ids=["p1"],
            properties={},
        )
        _create_person(
            team=self.team,
            distinct_ids=["p2"],
            properties={},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=f"p1",
            timestamp="2020-01-06T12:00:00Z",
            properties={"$browser": "Firefox"},
        )

        for i in range(1, 3):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-08T12:00:00Z",
                properties={"$browser": "Chrome"},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-09T12:00:00Z",
                properties={"$browser": "Chrome"},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-10T12:00:00Z",
                properties={"$browser": "Firefox"},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"$browser": "Firefox"},
            )

        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-08",
            "2020-01-11",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_MATCHING_EVENT_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Firefox")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == 1
        assert response.results[0]["data"] == [0, 0, 1, 0]

    def test_trends_aggregation_first_matching_event_for_user_with_breakdown_and_filter_being_the_same(self):
        _create_person(
            team=self.team,
            distinct_ids=["p1"],
            properties={},
        )
        _create_person(
            team=self.team,
            distinct_ids=["p2"],
            properties={},
        )
        _create_person(
            team=self.team,
            distinct_ids=["p3"],
            properties={},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id=f"p1",
            timestamp="2020-01-06T12:00:00Z",
            properties={"$browser": "Firefox"},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-10T12:00:00Z",
            properties={"$browser": "Firefox"},
        )

        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp="2020-01-10T12:00:00Z",
            properties={"$browser": "Firefox"},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p2",
            timestamp="2020-01-11T12:00:00Z",
            properties={"$browser": "Firefox"},
        )

        for i in range(1, 4):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-08T12:00:00Z",
                properties={"$browser": "Chrome"},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-09T12:00:00Z",
                properties={"$browser": "Chrome"},
            )

        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-08",
            "2020-01-11",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_MATCHING_EVENT_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Firefox")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="$browser"),
        )

        assert len(response.results) == 1

        # firefox
        assert response.results[0]["breakdown_value"] == "Firefox"
        assert response.results[0]["count"] == 1
        # match on 10th (p2) for third day in time range
        assert response.results[0]["data"] == [0, 0, 1, 0]

    def test_trends_aggregation_first_matching_event_for_user_with_breakdown_and_filter_being_different(self):
        _create_person(
            team=self.team,
            distinct_ids=["p1"],
            properties={},
        )
        _create_person(
            team=self.team,
            distinct_ids=["p2"],
            properties={},
        )

        for i in range(1, 3):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-08T12:00:00Z",
                properties={"$browser": "Chrome", "breakdown_prop": i},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-10T12:00:00Z",
                properties={"$browser": "Firefox", "breakdown_prop": i},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"$browser": "Firefox", "breakdown_prop": i},
            )
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id=f"p{i}",
                timestamp="2020-01-09T12:00:00Z",
                properties={"$browser": "Chrome", "breakdown_prop": i},
            )

        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-08",
            "2020-01-11",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=BaseMathType.FIRST_MATCHING_EVENT_FOR_USER,
                    properties=[EventPropertyFilter(key="$browser", operator=PropertyOperator.EXACT, value="Firefox")],
                )
            ],
            TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
            BreakdownFilter(breakdown_type=BreakdownType.EVENT, breakdown="breakdown_prop"),
        )

        response.results.sort(key=lambda x: x["breakdown_value"])

        assert len(response.results) == 2

        # 1
        assert response.results[0]["breakdown_value"] == "1"
        assert response.results[0]["count"] == 1
        # match on 10th (p2) for third day in time range
        assert response.results[0]["data"] == [0, 0, 1, 0]

        # 2
        assert response.results[1]["breakdown_value"] == "2"
        assert response.results[1]["count"] == 1
        # match on 10th (p2) for third day in time range
        assert response.results[1]["data"] == [0, 0, 1, 0]

    def test_multiple_formulas_with_compare_to_week(self):
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-15",
            "2020-01-19",
            IntervalType.DAY,
            [EventsNode(event="$pageview"), EventsNode(event="$pageleave")],
            TrendsFilter(formulas=["A+B", "A-B"]),
            compare_filters=CompareFilter(compare=True, compare_to="-1w"),
        )

        # two formulas, each with current and previous
        self.assertEqual(4, len(response.results))

        # First formula current
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual("Formula (A+B)", response.results[0]["label"])
        self.assertEqual([2, 1, 1, 0, 1], response.results[0]["data"])

        # First formula previous
        self.assertEqual("previous", response.results[1]["compare_label"])
        self.assertEqual("Formula (A+B)", response.results[1]["label"])
        self.assertEqual([0, 1, 0, 2, 4], response.results[1]["data"])

        # Second formula current
        self.assertEqual("current", response.results[2]["compare_label"])
        self.assertEqual("Formula (A-B)", response.results[2]["label"])
        self.assertEqual([2, -1, 1, 0, 1], response.results[2]["data"])

        # Second formula previous
        self.assertEqual("previous", response.results[3]["compare_label"])
        self.assertEqual("Formula (A-B)", response.results[3]["label"])
        self.assertEqual([0, 1, 0, 0, 2], response.results[3]["data"])

    def test_trends_aggregation_property_avg_person_property(self):
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["p1"],
            properties={"score": 5},
        )
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="p1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"score": 6},  # Event property with same name but different value
        )

        response = self._run_trends_query(
            date_from="2020-01-09",
            date_to="2020-01-19",
            interval=IntervalType.DAY,
            series=[
                EventsNode(
                    event="$pageview",
                    math=PropertyMathType.AVG,
                    math_property="score",
                    math_property_type="person_properties",  # Specify that we want to use the person property
                )
            ],
        )

        self.assertEqual(response.results[0]["count"], 5.0)  # Should use person property value
        self.assertEqual(response.results[0]["data"], [0.0, 0.0, 5.0] + [0.0] * 8)

    def _compare_trends_test(self, compare_filters: CompareFilter):
        """
        Test a TrendsQuery with daily aggregation that has compare to previous period enabled.
        It uses a -7d window, sets the team's timezone to US/Pacific, and generates events at 9PM and 11PM each day.
        """
        # Set the team's timezone to US/Pacific
        self.team.timezone = "US/Pacific"
        self.team.save()

        # Create a person
        _create_person(
            team_id=self.team.pk,
            distinct_ids=["test_user"],
            properties={},
        )

        # Get the current time and generate events for the past 15 days
        # We'll freeze time at 10PM Pacific time
        freeze_time_at = datetime.now(zoneinfo.ZoneInfo("US/Pacific")).replace(
            hour=22, minute=0, second=0, microsecond=0
        )

        # Generate one event at 9PM and another at 11PM each day for the past 16 days.
        # On the first day at 9 PM and on the last day at 11 PM, generate 10 events
        for days_ago in range(0, 15):
            event_date = freeze_time_at - timedelta(days=days_ago)

            # Create event at 9PM
            for _ in range(10 if days_ago == 14 else 1):
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id="test_user",
                    timestamp=(event_date - timedelta(hours=1)).isoformat(),  # 9PM
                    properties={"key": "value"},
                )

            # Create event at 11PM
            for _ in range(10 if days_ago == 0 else 1):
                _create_event(
                    team=self.team,
                    event="$pageview",
                    distinct_id="test_user",
                    timestamp=(event_date + timedelta(hours=1)).isoformat(),  # 11PM
                    properties={"key": "value"},
                )

        # Test line graph with explicit_date=False (whole day periods)
        with time_machine.travel(freeze_time_at.isoformat(), tick=False):
            response = TrendsQueryRunner(
                query=self._create_trends_query(
                    date_from="-7d",
                    date_to=None,
                    explicit_date=False,
                    interval=IntervalType.DAY,
                    series=[EventsNode(event="$pageview")],
                    trends_filters=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
                    compare_filters=compare_filters,
                ),
                team=self.team,
            ).calculate()

        # Verify the response
        self.assertEqual(2, len(response.results), "Should have 2 results (current and previous period)")

        # Check compare labels
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual("previous", response.results[1]["compare_label"])

        # Check that each period has 8 days of data (includes one extra day)
        self.assertEqual(8, len(response.results[0]["data"]))
        self.assertEqual(8, len(response.results[1]["data"]))

        # Each day should have 2 events (9PM and 11PM)
        for value in response.results[0]["data"][0:-1]:
            self.assertEqual(2, value)
        self.assertEqual(11, response.results[0]["data"][-1])

        for value in response.results[1]["data"][1:-1]:
            self.assertEqual(2, value)
        self.assertEqual(11, response.results[1]["data"][0])

        # Test line graph with explicit_date=True (rolling window with current time)
        with time_machine.travel(freeze_time_at.isoformat(), tick=False):
            response = TrendsQueryRunner(
                query=self._create_trends_query(
                    date_from="-7d",
                    date_to=None,
                    explicit_date=True,
                    interval=IntervalType.DAY,
                    series=[EventsNode(event="$pageview")],
                    trends_filters=TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH),
                    compare_filters=compare_filters,
                ),
                team=self.team,
            ).calculate()

        self.assertEqual(2, len(response.results), "Should have 2 results (current and previous period)")

        # Check compare labels
        self.assertEqual("current", response.results[0]["compare_label"])
        self.assertEqual("previous", response.results[1]["compare_label"])

        # Should have 8 days of data
        self.assertEqual(8, len(response.results[0]["data"]))
        self.assertEqual(8, len(response.results[1]["data"]))

        # With explicit_date=True: today=1 event (9PM only),
        # days between=2 events, oldest day=1 event (11PM only)
        self.assertEqual(1, response.results[0]["data"][0])
        for value in response.results[0]["data"][1:-1]:
            self.assertEqual(2, value)
        self.assertEqual(1, response.results[0]["data"][-1])

        # With explicit_date=True: today=1 event (9PM only),
        # days between=2 events, oldest day=1 event (11PM only)
        self.assertEqual(1, response.results[1]["data"][0])
        for value in response.results[1]["data"][1:-1]:
            self.assertEqual(2, value)
        self.assertEqual(1, response.results[1]["data"][-1])

        # Test with bold number and explicit_date=False (whole day periods)
        with time_machine.travel(freeze_time_at.isoformat(), tick=False):
            response = TrendsQueryRunner(
                query=self._create_trends_query(
                    date_from="-7d",
                    date_to=None,
                    explicit_date=False,
                    interval=IntervalType.DAY,
                    series=[EventsNode(event="$pageview")],
                    trends_filters=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
                    compare_filters=compare_filters,
                ),
                team=self.team,
            ).calculate()

        self.assertEqual(2, len(response.results), "Should have 2 results (current and previous period)")
        for result in response.results:
            # With explicit_date=False, the 7-day window is padded to full day boundaries
            # This includes the extra events at the boundaries (10 events at start and end)
            self.assertEqual(25, result["aggregated_value"])

        # Test with bold number and explicit_date=True (rolling window with current time)
        with time_machine.travel(freeze_time_at.isoformat(), tick=False):
            response = TrendsQueryRunner(
                query=self._create_trends_query(
                    date_from="-7d",
                    date_to=None,
                    interval=IntervalType.DAY,
                    series=[EventsNode(event="$pageview")],
                    trends_filters=TrendsFilter(display=ChartDisplayType.BOLD_NUMBER),
                    compare_filters=compare_filters,
                    explicit_date=True,
                ),
                team=self.team,
            ).calculate()

        self.assertEqual(2, len(response.results), "Should have 2 results (current and previous period)")
        for result in response.results:
            # With explicit_date=True, the rolling window is precise from now-7d to now
            # This excludes the extra events (exactly 7 days * 2 events = 14)
            self.assertEqual(14, result["aggregated_value"])

    def test_trends_daily_compare_to_previous_period(self):
        self._compare_trends_test(CompareFilter(compare=True))

    def test_trends_daily_compare_to_7_days_ago(self):
        self._compare_trends_test(CompareFilter(compare=True, compare_to="-7d"))

    def test_trends_all_time(self):
        self._create_test_events()

        response = self._run_trends_query(
            "all",
            self.default_date_to,
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
        )

        self.assertEqual(1, len(response.results))

        # Check the first day is included
        self.assertIn(
            "2020-01-09",
            response.results[0]["days"],
        )

    def test_cohort_breakdown_list_assertion_error_scenario(self):
        """
        In trends query runner, we run a couple things after init. When updating filters, make sure they get run again.
        """
        self._create_test_events()

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "name", "value": "p1", "type": "person"}]}],
            name="test cohort",
        )
        cohort.calculate_people_ch(pending_version=0)

        base_query = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            dateRange=DateRange(date_from="2020-01-09", date_to="2020-01-20"),
            interval=IntervalType.DAY,
        )

        # Apply filters_override with cohort breakdown list (like from dashboard)
        from posthog.schema import DashboardFilter

        filters_override = DashboardFilter(
            breakdown_filter=BreakdownFilter(
                breakdown_type=BreakdownType.COHORT,
                breakdown=[cohort.pk],  # This is a list - the problematic case
            )
        )

        runner = TrendsQueryRunner(team=self.team, query=base_query)
        runner.apply_dashboard_filters(filters_override)

        # This is the call that would fail with assertion error before the fix
        response = runner.calculate()

        # If we get here, the fix is working
        self.assertIsNotNone(response)
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0]["breakdown_value"], cohort.pk)

    def test_week_interval_includes_only_data_after_date_from(self):
        """
        When using week intervals, the data should only include data after the date_from and not the start of the week.
        """
        self._create_test_events()

        response = self._run_trends_query(
            "2020-01-14",
            "2020-01-16",
            IntervalType.WEEK,
            [EventsNode(event="$pageview")],
        )
        self.assertEqual(1, len(response.results))
        self.assertEqual(1, len(response.results[0]["days"]))
        self.assertEqual(2, response.results[0]["count"])

        # check it works correctly if the date_from is on the week start
        response = self._run_trends_query(
            "2020-01-12",
            "2020-01-16",
            IntervalType.WEEK,
            [EventsNode(event="$pageview")],
        )
        self.assertEqual(1, len(response.results))
        self.assertEqual(1, len(response.results[0]["days"]))
        self.assertEqual(6, response.results[0]["count"])

        # check it works correctly if the date_from is before the week start
        response = self._run_trends_query(
            "2020-01-10",
            "2020-01-16",
            IntervalType.WEEK,
            [EventsNode(event="$pageview")],
        )
        self.assertEqual(1, len(response.results))
        self.assertEqual(2, len(response.results[0]["days"]))
        self.assertEqual(7, response.results[0]["count"])

    def test_exact_time_range_with_larger_interval(self):
        """
        When filtering by a date range smaller than the grouping interval,
        explicitDate controls whether to use exact filtering or expand to interval boundaries.
        """
        # Create events spanning a month (Jan 1 - Jan 31, 2020)
        for day in range(1, 32):
            _create_event(
                team=self.team,
                event="$pageview",
                distinct_id="person1",
                timestamp=f"2020-01-{day:02d} 12:00:00",
            )
        flush_persons_and_events()

        # Test 1: Without explicitDate, filtering last 7 days with monthly interval only includes events in range
        with time_machine.travel("2020-01-31 23:59:59", tick=False):
            response_default = TrendsQueryRunner(
                query=TrendsQuery(
                    series=[EventsNode(event="$pageview")],
                    dateRange=DateRange(date_from="-7d", date_to=None, explicitDate=False),
                    interval=IntervalType.MONTH,
                ),
                team=self.team,
            ).calculate()

        self.assertEqual(1, len(response_default.results))
        self.assertEqual(
            8,
            response_default.results[0]["count"],
            "Without explicitDate, only includes events within the date range, not the entire month",
        )

        # Test 2: With explicitDate=True and explicit dates, STILL has issues (gets 6 instead of 7)
        with time_machine.travel("2020-01-31 23:59:59", tick=False):
            response_explicit = TrendsQueryRunner(
                query=TrendsQuery(
                    series=[EventsNode(event="$pageview")],
                    dateRange=DateRange(date_from="2020-01-25", date_to="2020-01-31", explicitDate=True),
                    interval=IntervalType.MONTH,
                ),
                team=self.team,
            ).calculate()

        self.assertEqual(1, len(response_explicit.results))
        # explicitDate has an off-by-one issue - gets 6 instead of 7
        self.assertEqual(
            6,
            response_explicit.results[0]["count"],
            "explicitDate=True still has issues, doesn't fully solve the problem",
        )

        # Test 3: With explicitDate=True and relative dates, should only include events within the 7-day filter
        with time_machine.travel("2020-01-31 23:59:59", tick=False):
            response_exact = TrendsQueryRunner(
                query=TrendsQuery(
                    series=[EventsNode(event="$pageview")],
                    dateRange=DateRange(date_from="-7d", date_to=None, explicitDate=True),
                    interval=IntervalType.MONTH,
                ),
                team=self.team,
            ).calculate()

        self.assertEqual(1, len(response_exact.results))
        self.assertEqual(
            7,
            response_exact.results[0]["count"],
            "With explicitDate=True, only includes events within the 7-day filter even with relative dates",
        )

    def test_breakdown_other_aggregates_correctly(self):
        """
        Test that the "Other" breakdown correctly sums values across all breakdown values
        that didn't make the top list, rather than taking the maximum.
        """
        create_property_definition(team_id=self.team.id, name="category", property_type=PropertyType.String)
        create_property_definition(team_id=self.team.id, name="ram_mb", property_type=PropertyType.Numeric)

        # Create events with many distinct breakdown values to trigger "Other"
        # We'll make sure top 3 categories by sum are A, B, C
        # And D, E go to "Other" with varying ram_mb values to detect sum vs max bug

        # Category A: 10 events with ram_mb=1000 each -> total 10000
        for i in range(10):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_a_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"category": "A", "ram_mb": 1000},
            )

        # Category B: 8 events with ram_mb=1000 each -> total 8000
        for i in range(8):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_b_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"category": "B", "ram_mb": 1000},
            )

        # Category C: 6 events with ram_mb=1000 each -> total 6000
        for i in range(6):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_c_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"category": "C", "ram_mb": 1000},
            )

        # Category D: 3 events -> goes to "Other"
        # Event 1: ram_mb=500
        # Event 2: ram_mb=1000
        # Event 3: ram_mb=2000 <- This is the MAX value in D
        # Sum: 3500 (correct), Max: 2000 (incorrect if bug exists)
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_d_1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"category": "D", "ram_mb": 500},
        )
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_d_2",
            timestamp="2020-01-11T12:00:00Z",
            properties={"category": "D", "ram_mb": 1000},
        )
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_d_3",
            timestamp="2020-01-11T12:00:00Z",
            properties={"category": "D", "ram_mb": 2000},
        )

        # Category E: 2 events -> goes to "Other"
        # Event 1: ram_mb=800
        # Event 2: ram_mb=1200
        # Sum: 2000
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_e_1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"category": "E", "ram_mb": 800},
        )
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_e_2",
            timestamp="2020-01-11T12:00:00Z",
            properties={"category": "E", "ram_mb": 1200},
        )

        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="server_created", math=PropertyMathType.SUM, math_property="ram_mb")],
            None,
            BreakdownFilter(breakdown="category", breakdown_type=BreakdownType.EVENT, breakdown_limit=3),
        )

        # Should have 4 results: A, B, C, and "Other"
        self.assertEqual(len(response.results), 4)

        breakdown_to_result = {result["breakdown_value"]: result for result in response.results}

        # Verify top 3 categories are correct (by sum: A=10000, B=8000, C=6000)
        self.assertIn("A", breakdown_to_result)
        self.assertIn("B", breakdown_to_result)
        self.assertIn("C", breakdown_to_result)
        self.assertIn("$$_posthog_breakdown_other_$$", breakdown_to_result)

        # Check the sums for known categories
        self.assertEqual(breakdown_to_result["A"]["data"][2], 10000.0)  # 10 * 1000
        self.assertEqual(breakdown_to_result["B"]["data"][2], 8000.0)  # 8 * 1000
        self.assertEqual(breakdown_to_result["C"]["data"][2], 6000.0)  # 6 * 1000

        # The critical assertion: "Other" should sum D + E
        # D sum: 500 + 1000 + 2000 = 3500
        # E sum: 800 + 1200 = 2000
        # Total Other sum: 5500 (correct)
        #
        # If the bug exists and it takes max of each category then sums:
        # D max: 2000, E max: 1200 -> total 3200 (incorrect)
        #
        # Or if it takes the overall max across all "Other" values: 2000 (incorrect)
        other_result = breakdown_to_result["$$_posthog_breakdown_other_$$"]
        self.assertEqual(
            other_result["data"][2],
            5500.0,
            "Other should sum all ram_mb values from categories D and E (3500 + 2000 = 5500), not take the max",
        )

    @parameterized.expand(
        [
            ("line", TrendsFilter(), [("/late", [0, 0, 7]), ("/steady", [1.5, 1.5, 1.5])]),
            ("smoothed", TrendsFilter(smoothingIntervals=2), [("/early", [3, 1, 0]), ("/late", [0, 0, 3])]),
            (
                "cumulative",
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE),
                [("/negative", [5, 5, 5]), ("/early", [3, 3, 3])],
            ),
        ]
    )
    def test_breakdown_limit_ranks_values_by_the_series_of_the_chart(
        self, _name: str, trends_filter: TrendsFilter, expected_named_rows: list[tuple[str, list[float]]]
    ) -> None:
        # Each chart ranks by the sum of its series. Smoothed, `/steady` ties with `/late`; cumulative, with `/early`.
        response = self._average_by_path(
            {
                "2020-01-11": {"/early": [3], "/negative": [5], "/steady": [1, 2]},
                "2020-01-12": {"/negative": [-6], "/steady": [1, 2]},
                "2020-01-13": {"/late": [7], "/steady": [1, 2]},
            },
            trends_filter,
            BreakdownFilter(breakdown="path", breakdown_type=BreakdownType.EVENT, breakdown_limit=2),
        )

        rows = [(result["breakdown_value"], result["data"]) for result in response.results]
        assert rows[:-1] == expected_named_rows
        assert rows[-1][0] == BREAKDOWN_OTHER_STRING_LABEL

    @parameterized.expand(
        [
            ("line", TrendsFilter(), None, False, [150, 300, 50, 70], [15, -21, 0, 30]),
            (
                "line_fewer_array_ops",
                TrendsFilter(),
                "trends-breakdown-fewer-array-ops",
                False,
                [150, 300, 50, 70],
                [15, -21, 0, 30],
            ),
            ("line_multiple_breakdowns", TrendsFilter(), None, True, [150, 300, 50, 70], [15, -21, 0, 30]),
            (
                "smoothed",
                TrendsFilter(smoothingIntervals=2),
                None,
                False,
                [150, (150 + 300) // 2, (300 + 50) // 2, (50 + 70) // 2],
                [15, (15 - 21) // 2, (-21 + 0) // 2, (0 + 30) // 2],
            ),
            # "Other" runs up to 15, -6, -6, 24, and the fill of the default query skips what is not above 0.
            (
                "cumulative",
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE),
                None,
                False,
                [150, 450, 500, 570],
                [15, 15, 15, 24],
            ),
            (
                "cumulative_fewer_array_ops",
                TrendsFilter(display=ChartDisplayType.ACTIONS_LINE_GRAPH_CUMULATIVE),
                "trends-breakdown-fewer-array-ops",
                False,
                [150, 450, 500, 570],
                [15, -6, -6, 24],
            ),
            (
                "table",
                TrendsFilter(display=ChartDisplayType.ACTIONS_TABLE),
                None,
                False,
                (100 + 200 + 300 + 50 + 70) / 5,
                (30 + 10 + 10 + 10 - 20 - 40 - 3 + 30) / 8,
            ),
        ]
    )
    @snapshot_clickhouse_queries
    def test_breakdown_other_averages_the_events_of_hidden_values(
        self,
        _name: str,
        trends_filter: TrendsFilter,
        flag: str | None,
        multiple: bool,
        expected_top: float | list[float],
        expected_other: float | list[float],
    ) -> None:
        # The hidden paths differ in event count. They average 15, then -21, then nothing (no duration), then 30.
        response = self._average_by_path(
            {
                "2020-01-11": {"/top": [100, 200], "/a": [30], "/b": [10, 10, 10]},
                "2020-01-12": {"/top": [300], "/b": [-20, -40], "/c": [-3, None]},
                "2020-01-13": {"/top": [50], "/a": [None], "/b": [None]},
                "2020-01-14": {"/top": [70], "/c": [30]},
            },
            trends_filter,
            BreakdownFilter(
                breakdowns=[Breakdown(property="path", type=MultipleBreakdownType.EVENT)], breakdown_limit=1
            )
            if multiple
            else BreakdownFilter(breakdown="path", breakdown_type=BreakdownType.EVENT, breakdown_limit=1),
            flag,
        )

        top, other = (["/top"], [BREAKDOWN_OTHER_STRING_LABEL]) if multiple else ("/top", BREAKDOWN_OTHER_STRING_LABEL)
        value_key = "aggregated_value" if trends_filter.display == ChartDisplayType.ACTIONS_TABLE else "data"
        assert [(result["breakdown_value"], result[value_key]) for result in response.results] == [
            (top, expected_top),
            (other, expected_other),
        ]

    def test_breakdown_other_averages_a_property_that_a_hidden_value_lacks(self) -> None:
        # The average of `$time` is NULL, and not 0, for `/b` on the first day. The values are seconds after 1970.
        response = self._average_by_path(
            {
                "2020-01-11": {"/top": ["1970-01-01 00:01:40"], "/a": ["1970-01-01 00:00:30"], "/b": [None]},
                "2020-01-12": {
                    "/top": ["1970-01-01 00:01:40"],
                    "/a": ["1970-01-01 00:00:30"],
                    "/b": ["1970-01-01 00:00:10"] * 3,
                },
                "2020-01-13": {"/top": ["1970-01-01 00:01:40"]},
            },
            TrendsFilter(),
            BreakdownFilter(breakdown="path", breakdown_type=BreakdownType.EVENT, breakdown_limit=1),
            math_property="$time",
        )

        assert [(result["breakdown_value"], result["data"]) for result in response.results] == [
            ("/top", [100, 100, 100]),
            (BREAKDOWN_OTHER_STRING_LABEL, [30, (30 + 10 + 10 + 10) / 4, 0]),
        ]

    def test_breakdown_other_with_histogram_bins_and_max_aggregation(self):
        """
        Test that the "Other" breakdown with histogram bins and MAX aggregation correctly
        takes the maximum, not sums values.
        """
        create_property_definition(team_id=self.team.id, name="vcpu", property_type=PropertyType.Numeric)
        create_property_definition(team_id=self.team.id, name="ram_mb", property_type=PropertyType.Numeric)

        # Create events with various vcpu values that will be binned
        # We'll use MAX aggregation on ram_mb

        # Bin 1: vcpu=[1,2] - should have high max to be in top 2
        # 5 events with varying ram_mb, max=10000
        for i, ram in enumerate([1000, 2000, 5000, 8000, 10000]):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_vcpu1_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"vcpu": 1, "ram_mb": ram},
            )

        # Bin 2: vcpu=[3,4] - should have high max to be in top 2
        # 5 events with varying ram_mb, max=9000
        for i, ram in enumerate([1000, 2000, 4000, 7000, 9000]):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_vcpu3_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"vcpu": 3, "ram_mb": ram},
            )

        # Bin 3: vcpu=[5,6] - will go to "Other"
        # 3 events, max=3000
        for i, ram in enumerate([500, 1500, 3000]):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_vcpu5_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"vcpu": 5, "ram_mb": ram},
            )

        # Bin 4: vcpu=[7,8] - will also go to "Other"
        # 2 events, max=2500
        for i, ram in enumerate([1200, 2500]):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_vcpu7_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"vcpu": 7, "ram_mb": ram},
            )

        flush_persons_and_events()

        # Use histogram bins with MAX aggregation and limit=2
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="server_created", math=PropertyMathType.MAX, math_property="ram_mb")],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(property="vcpu", histogram_bin_count=4)],
                breakdown_limit=2,
            ),
        )

        # Should have 3 results: 2 bins + "Other"
        self.assertEqual(len(response.results), 3)

        # Find the "Other" result (breakdown_value is a list when using multiple breakdowns)
        other_result = None
        for result in response.results:
            bv = result["breakdown_value"]
            if (
                isinstance(bv, list) and "$$_posthog_breakdown_other_$$" in bv
            ) or bv == "$$_posthog_breakdown_other_$$":
                other_result = result
                break

        self.assertIsNotNone(other_result, "Should have an 'Other' breakdown")
        assert other_result is not None  # for mypy

        # The critical assertion: "Other" should take MAX of all bins that didn't make top 2
        # Bin with vcpu=5 has max=3000
        # Bin with vcpu=7 has max=2500
        # So "Other" should show max(3000, 2500) = 3000
        #
        # If the bug exists and it sums instead of taking max:
        # It might show 3000 + 2500 = 5500 (incorrect - bigger than the max!)
        #
        # The user reported: "the Other suddenly is bigger than the previous max"
        # which would happen if it's summing (5500) instead of maxing (3000)
        self.assertEqual(
            other_result["data"][2],
            3000.0,
            "Other with MAX aggregation should take the maximum value across bins (max of 3000 and 2500 = 3000), not sum them (which would be 5500)",
        )

    def test_breakdown_other_with_histogram_bins_aggregates_correctly(self):
        """
        Test that the "Other" breakdown with histogram bins correctly sums values,
        not takes the maximum.
        """
        create_property_definition(team_id=self.team.id, name="vcpu", property_type=PropertyType.Numeric)
        create_property_definition(team_id=self.team.id, name="ram_mb", property_type=PropertyType.Numeric)

        # We'll create events with various vcpu values that will be binned
        # and have different ram_mb values to aggregate

        # Bin 1: vcpu=[1,2] - should have high total to be in top 2
        # 10 events with vcpu=1, ram_mb=1000 each -> total 10000
        for i in range(10):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_vcpu1_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"vcpu": 1, "ram_mb": 1000},
            )

        # Bin 2: vcpu=[3,4] - should have high total to be in top 2
        # 8 events with vcpu=3, ram_mb=1000 each -> total 8000
        for i in range(8):
            _create_event(
                team=self.team,
                event="server_created",
                distinct_id=f"person_vcpu3_{i}",
                timestamp="2020-01-11T12:00:00Z",
                properties={"vcpu": 3, "ram_mb": 1000},
            )

        # Bin 3: vcpu=[5,6] - will go to "Other"
        # 3 events with varying ram_mb values
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_vcpu5_1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"vcpu": 5, "ram_mb": 500},
        )
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_vcpu5_2",
            timestamp="2020-01-11T12:00:00Z",
            properties={"vcpu": 5, "ram_mb": 1000},
        )
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_vcpu5_3",
            timestamp="2020-01-11T12:00:00Z",
            properties={"vcpu": 5, "ram_mb": 3000},  # <- MAX value is 3000
        )
        # vcpu=5 total: 500 + 1000 + 3000 = 4500

        # Bin 4: vcpu=[7,8] - will also go to "Other"
        # 2 events
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_vcpu7_1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"vcpu": 7, "ram_mb": 800},
        )
        _create_event(
            team=self.team,
            event="server_created",
            distinct_id="person_vcpu7_2",
            timestamp="2020-01-11T12:00:00Z",
            properties={"vcpu": 7, "ram_mb": 1200},
        )
        # vcpu=7 total: 800 + 1200 = 2000

        flush_persons_and_events()

        # Use histogram bins with limit=2, so bins for vcpu=5 and vcpu=7 should go to "Other"
        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="server_created", math=PropertyMathType.SUM, math_property="ram_mb")],
            None,
            BreakdownFilter(
                breakdowns=[Breakdown(property="vcpu", histogram_bin_count=4)],
                breakdown_limit=2,
            ),
        )

        # Should have 3 results: 2 bins + "Other"
        self.assertEqual(len(response.results), 3)

        # Find the "Other" result (breakdown_value is a list when using multiple breakdowns)
        other_result = None
        for result in response.results:
            bv = result["breakdown_value"]
            if (
                isinstance(bv, list) and "$$_posthog_breakdown_other_$$" in bv
            ) or bv == "$$_posthog_breakdown_other_$$":
                other_result = result
                break

        self.assertIsNotNone(other_result, "Should have an 'Other' breakdown")
        assert other_result is not None  # for mypy

        # The critical assertion: "Other" should sum all bins that didn't make top 2
        # This should be: 4500 (vcpu=5) + 2000 (vcpu=7) = 6500
        #
        # If the bug exists, it might show:
        # - 3000 (the max single value across all "Other" events)
        # - 4500 (max of the bin totals if those were computed incorrectly)
        # - Some other incorrect value
        self.assertEqual(
            other_result["data"][2],
            6500.0,
            "Other should sum all ram_mb values from bins that didn't make the top 2 (4500 + 2000 = 6500), not take the max",
        )

    def test_group_node_or_operator_combines_events(self):
        """Test that GroupNode with OR operator correctly combines multiple events"""
        self._create_test_events()
        flush_persons_and_events()

        # Create a GroupNode that combines $pageview OR $pageleave with OR operator
        group_node = GroupNode(
            operator=FilterLogicalOperator.OR_,
            nodes=[
                EventsNode(event="$pageview"),
                EventsNode(event="$pageleave"),
            ],
        )

        response = TrendsQueryRunner(
            query=TrendsQuery(
                dateRange=DateRange(
                    date_from=self.default_date_from,
                    date_to=self.default_date_to,
                ),
                interval=IntervalType.DAY,
                series=[group_node],
            ),
            team=self.team,
        ).calculate()

        self.assertEqual(1, len(response.results))
        # Should combine all $pageview (10) + $pageleave (6) events = 16 total
        self.assertEqual(16, response.results[0]["count"])
        # Label should show combined events
        self.assertEqual("$pageview, $pageleave", response.results[0]["label"])

    @parameterized.expand(
        [
            # Zero / one effective filters previously bypassed the operator check via early returns.
            ("zero_nodes", []),
            ("one_node", [EventsNode(event="$pageview")]),
            ("two_nodes", [EventsNode(event="$pageview"), EventsNode(event="$pageleave")]),
        ]
    )
    def test_group_node_and_operator_is_rejected(self, _name, nodes):
        # AND groups aren't supported yet. Must fail validation rather than silently drop the
        # event filter (which would match every event and return wrong counts).
        group_node = GroupNode(operator=FilterLogicalOperator.AND_, nodes=nodes)

        with self.assertRaises(DRFValidationError):
            TrendsQueryRunner(
                query=TrendsQuery(
                    dateRange=DateRange(
                        date_from=self.default_date_from,
                        date_to=self.default_date_to,
                    ),
                    interval=IntervalType.DAY,
                    series=[group_node],
                ),
                team=self.team,
            ).calculate()

    def test_group_node_with_actions(self):
        """Test that GroupNode works with ActionsNode"""
        self._create_test_events()
        flush_persons_and_events()

        # Create an action for pageview
        page_action = create_action(
            team=self.team,
            name="Pageview Action",
            steps_json=[
                {"event": "$pageview"},
                {"event": "$pageleave"},
            ],
        )

        group_node = GroupNode(
            operator=FilterLogicalOperator.OR_,
            nodes=[
                ActionsNode(id=page_action.id),
                EventsNode(event="$pageleave"),
            ],
        )

        response = TrendsQueryRunner(
            query=TrendsQuery(
                dateRange=DateRange(
                    date_from=self.default_date_from,
                    date_to=self.default_date_to,
                ),
                interval=IntervalType.DAY,
                series=[group_node],
            ),
            team=self.team,
        ).calculate()

        self.assertEqual(1, len(response.results))
        # Should have the action name in the label
        self.assertIn("Pageview Action", response.results[0]["label"])
        self.assertIn("$pageleave", response.results[0]["label"])
        # Action matches pageview (10) + pageleave (6), combined with pageleave event (6) via OR = 16 total
        self.assertEqual(16, response.results[0]["count"])

    def test_group_node_with_breakdown(self):
        """Test that GroupNode works correctly with breakdowns"""
        self._create_test_events()
        flush_persons_and_events()

        group_node = GroupNode(
            operator=FilterLogicalOperator.OR_,
            nodes=[
                EventsNode(event="$pageview"),
                EventsNode(event="$pageleave"),
            ],
        )

        response = TrendsQueryRunner(
            query=TrendsQuery(
                dateRange=DateRange(
                    date_from=self.default_date_from,
                    date_to=self.default_date_to,
                ),
                interval=IntervalType.DAY,
                series=[group_node],
                breakdownFilter=BreakdownFilter(
                    breakdown="$browser",
                    breakdown_type=BreakdownType.EVENT,
                ),
            ),
            team=self.team,
        ).calculate()

        # Should have breakdown by browser
        self.assertGreater(len(response.results), 1)
        # Check that breakdown values are present
        breakdown_values = [r["breakdown_value"] for r in response.results]
        self.assertIn("Chrome", breakdown_values)
        self.assertIn("Firefox", breakdown_values)

    def test_group_node_with_properties_filter(self):
        """Test that GroupNode respects properties filters"""
        self._create_test_events()
        flush_persons_and_events()

        # Create a GroupNode with property filters on the values
        group_node = GroupNode(
            operator=FilterLogicalOperator.OR_,
            nodes=[
                EventsNode(
                    event="$pageview",
                    properties=[
                        EventPropertyFilter(
                            key="$browser",
                            value="Chrome",
                            operator=PropertyOperator.EXACT,
                            type="event",
                        )
                    ],
                ),
                EventsNode(event="$pageleave"),
            ],
        )

        response = TrendsQueryRunner(
            query=TrendsQuery(
                dateRange=DateRange(
                    date_from=self.default_date_from,
                    date_to=self.default_date_to,
                ),
                interval=IntervalType.DAY,
                series=[group_node],
            ),
            team=self.team,
        ).calculate()

        self.assertEqual(1, len(response.results))
        # Should only count Chrome $pageview events + all $pageleave events
        # Chrome has 6 pageviews, all users have 6 pageleave total
        self.assertEqual(12, response.results[0]["count"])

    def test_mixed_series_group_event_and_action(self):
        """
        Test a query with 3 different series types:
        1. GroupNode with 1 event ($pageleave) + 1 action (Page Action that combines pageview + pageleave)
        2. Single EventsNode ($pageview)
        3. Single ActionsNode (Pageview Action)
        """
        self._create_test_events()
        flush_persons_and_events()

        # Page Action combines both pageview and pageleave events
        page_action = create_action(
            team=self.team,
            name="Page Action",
            steps_json=[
                {"event": "$pageview"},
                {"event": "$pageleave"},
            ],
        )

        pageview_action = create_action(
            team=self.team,
            name="Pageview Action",
            steps_json=[
                {"event": "$pageview"},
            ],
        )

        # Series 1: GroupNode with 1 event + 1 action
        group_node = GroupNode(
            operator=FilterLogicalOperator.OR_,
            nodes=[
                EventsNode(event="$pageleave"),
                ActionsNode(id=page_action.id),
            ],
        )

        # Series 2: Single EventsNode
        single_event = EventsNode(event="$pageview")

        # Series 3: Single ActionsNode
        single_action = ActionsNode(id=pageview_action.id)

        response = TrendsQueryRunner(
            query=TrendsQuery(
                dateRange=DateRange(
                    date_from=self.default_date_from,
                    date_to=self.default_date_to,
                ),
                interval=IntervalType.DAY,
                series=[
                    group_node,
                    single_event,
                    single_action,
                ],
            ),
            team=self.team,
        ).calculate()

        # Should have results for all 3 series
        self.assertEqual(3, len(response.results))

        # First result: GroupNode ($pageleave event OR Page Action)
        # Page Action matches both $pageview (10) and $pageleave (6) = 16 total
        # With OR operator: $pageleave OR Page Action = all 16 events (since Page Action already includes pageleave)
        self.assertEqual(16, response.results[0]["count"])
        self.assertIn("$pageleave", response.results[0]["label"])
        self.assertIn("Page Action", response.results[0]["label"])
        self.assertEqual(0, response.results[0]["order"])

        # Second result: EventsNode (pageview only)
        self.assertEqual(10, response.results[1]["count"])
        self.assertEqual("$pageview", response.results[1]["label"])
        self.assertEqual(1, response.results[1]["order"])

        # Third result: ActionsNode (Pageview Action - matches only $pageview)
        self.assertEqual(10, response.results[2]["count"])
        self.assertEqual("Pageview Action", response.results[2]["label"])
        self.assertEqual(2, response.results[2]["order"])

        # Verify all series have proper data arrays
        for result in response.results:
            self.assertEqual(11, len(result["data"]), "Should have 11 days of data")
            self.assertEqual(result["count"], sum(result["data"]), "Count should equal sum of data points")

        # A series saved without a name displays the action's name from here, also inside a group.
        self.assertEqual(
            {str(page_action.id): "Page Action", str(pageview_action.id): "Pageview Action"}, response.action_names
        )

    @parameterized.expand(
        [
            (
                "event_property_filter_on_browser",
                EventPropertyFilter(key="$browser", value="Chrome", operator=PropertyOperator.EXACT, type="event"),
                # Chrome $pageview = 6 (p1), all $pageleave = 6 → 12
                12,
            ),
            (
                "person_property_filter_on_name",
                PersonPropertyFilter(key="name", value="p1", operator=PropertyOperator.EXACT, type="person"),
                # p1 $pageview = 6, all $pageleave = 6 → 12
                12,
            ),
            (
                "event_property_filter_on_browser_firefox",
                EventPropertyFilter(key="$browser", value="Firefox", operator=PropertyOperator.EXACT, type="event"),
                # Firefox $pageview = 2 (p2), all $pageleave = 6 → 8
                8,
            ),
        ]
    )
    @time_machine.travel("2020-01-20T00:00:00Z", tick=False)
    def test_group_node_property_filter_types(self, _name, property_filter, expected_count):
        self._create_test_events()
        flush_persons_and_events()

        group_node = GroupNode(
            operator=FilterLogicalOperator.OR_,
            nodes=[
                EventsNode(
                    event="$pageview",
                    properties=[property_filter],
                ),
                EventsNode(event="$pageleave"),
            ],
        )

        response = TrendsQueryRunner(
            query=TrendsQuery(
                dateRange=DateRange(
                    date_from=self.default_date_from,
                    date_to=self.default_date_to,
                ),
                interval=IntervalType.DAY,
                series=[group_node],
            ),
            team=self.team,
        ).calculate()

        assert len(response.results) == 1
        assert response.results[0]["count"] == expected_count

    def test_trends_breakdown_with_multibyte_value_at_truncation_boundary(self):
        """Regression test: ClickHouse's left() operates on bytes, not UTF-8 characters.
        When BREAKDOWN_VALUE_MAX_LENGTH (400) truncation lands in the middle of a multi-byte
        character, the result is invalid UTF-8 and clickhouse-driver returns bytes instead
        of str, causing TypeError in _format_breakdown_label.

        Fix: HogQL's left() now maps to leftUTF8() so truncation respects character boundaries."""
        # 401 Cyrillic chars = 802 bytes in UTF-8, well over the 400-char limit.
        # With the old byte-based left(..., 400), this would truncate at byte 400
        # (middle of a 2-byte char) producing invalid UTF-8.
        # With leftUTF8(..., 400), it truncates at 400 complete characters.
        long_value = "Б" * 401
        _create_person(team_id=self.team.pk, distinct_ids=["user1"], properties={"name": "user1"})
        _create_event(
            team=self.team,
            event="$pageview",
            distinct_id="user1",
            timestamp="2020-01-11T12:00:00Z",
            properties={"query": long_value},
        )
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [EventsNode(event="$pageview")],
            None,
            BreakdownFilter(
                breakdowns=[
                    Breakdown(type=MultipleBreakdownType.EVENT, property="query"),
                ]
            ),
        )

        assert len(response.results) == 1
        label = response.results[0]["label"]
        assert isinstance(label, str)
        # Verify truncation happened at character boundary, not byte boundary
        assert len(label) == 400
        assert label == "Б" * 400
        assert response.results[0]["count"] == 1

    @parameterized.expand(
        [
            ("avg", PropertyMathType.AVG),
            ("sum", PropertyMathType.SUM),
            ("median", PropertyMathType.MEDIAN),
        ]
    )
    @time_machine.travel("2020-01-20T00:00:00Z", tick=False)
    def test_session_duration_math_with_event_property_filter(self, _name, math_type):
        self._create_test_events()
        flush_persons_and_events()

        response = self._run_trends_query(
            "2020-01-09",
            "2020-01-20",
            IntervalType.DAY,
            [
                EventsNode(
                    event="$pageview",
                    math=math_type,
                    math_property="$session_duration",
                    properties=[
                        EventPropertyFilter(
                            key="$browser",
                            value="Chrome",
                            operator=PropertyOperator.EXACT,
                            type="event",
                        )
                    ],
                )
            ],
            None,
            BreakdownFilter(breakdown="$browser", breakdown_type=BreakdownType.EVENT),
        )

        # Should return exactly 1 breakdown group (Chrome, from the event property filter).
        # The filter restricts to Chrome-only events, so only the Chrome breakdown group appears.
        # Session duration values are 0 since test events lack real session data,
        # but getting exactly 1 result with the correct breakdown proves the filter propagated
        # through the session WHERE clause extractor without crashing or being dropped.
        assert len(response.results) == 1
        assert response.results[0]["breakdown_value"] == "Chrome"
        assert response.results[0]["count"] == 0.0
        assert len(response.results[0]["data"]) == 12  # 12 days from Jan 9 to Jan 20

    @parameterized.expand(
        [
            (
                "mid_week_monday_start",
                "2020-01-14",
                "2020-01-19",
                WeekStartDay.MONDAY,
                # Events on or after Jan 14: Jan 15 (2), Jan 17 (1), Jan 19 (1) = 4
                4,
            ),
            (
                "mid_week_sunday_start",
                "2020-01-14",
                "2020-01-19",
                WeekStartDay.SUNDAY,
                # Events on or after Jan 14: Jan 15 (2), Jan 17 (1), Jan 19 (1) = 4
                4,
            ),
            (
                "week_boundary_monday",
                "2020-01-13",
                "2020-01-19",
                WeekStartDay.MONDAY,
                # Events on or after Jan 13: Jan 13 (1), Jan 15 (2), Jan 17 (1), Jan 19 (1) = 5
                5,
            ),
        ]
    )
    @time_machine.travel("2020-01-20T00:00:00Z", tick=False)
    def test_week_interval_boundaries_with_week_start_day(
        self, _name, date_from, date_to, week_start_day, expected_count
    ):
        self._create_test_events()

        self.team.week_start_day = week_start_day
        self.team.save()

        response = self._run_trends_query(
            date_from,
            date_to,
            IntervalType.WEEK,
            [EventsNode(event="$pageview")],
        )

        assert len(response.results) == 1
        assert response.results[0]["count"] == expected_count


class TestTrendsQueryRunnerParallelExecution(ClickhouseTestMixin, APIBaseTest):
    """Runs without override_settings(IN_UNIT_TESTING=True) so the queries go through the executor."""

    def _run(
        self,
        series: list[EventsNode],
        breakdown: Optional[BreakdownFilter] = None,
        ch_user: ClickHouseUser = ClickHouseUser.DEFAULT,
    ) -> TrendsQueryResponse:
        return TrendsQueryRunner(
            team=self.team,
            ch_user=ch_user,
            query=TrendsQuery(
                dateRange=DateRange(date_from="2020-01-09", date_to="2020-01-20"),
                interval=IntervalType.DAY,
                series=series,
                breakdownFilter=breakdown,
            ),
        ).calculate()

    @parameterized.expand([(ClickHouseUser.DEFAULT,), (ClickHouseUser.SIGNALS,)])
    def test_every_series_comes_back_when_the_queries_run_through_the_executor(self, ch_user: ClickHouseUser) -> None:
        _create_person(distinct_ids=["p1"], team=self.team)
        for event in ("a", "b", "c"):
            _create_event(team=self.team, event=event, distinct_id="p1", timestamp="2020-01-11T12:00:00Z")
        flush_persons_and_events()

        with patch(
            "products.product_analytics.backend.hogql_queries.trends.trends_query_runner.execute_hogql_query",
            wraps=execute_hogql_query,
        ) as query:
            response = self._run([EventsNode(event=event) for event in ("a", "b", "c")], ch_user=ch_user)
        assert len(query.call_args_list) == 3
        assert all(call.kwargs["ch_user"] == ch_user for call in query.call_args_list)

        self.assertEqual([result["label"] for result in response.results], ["a", "b", "c"])
        self.assertEqual([sum(result["data"]) for result in response.results], [1, 1, 1])

    def test_empty_cohort_breakdown_returns_no_results_instead_of_raising(self):
        response = self._run(
            [EventsNode(event="$pageview")],
            breakdown=BreakdownFilter(breakdown_type=BreakdownType.COHORT, breakdown=[]),
        )

        self.assertEqual(response.results, [])
