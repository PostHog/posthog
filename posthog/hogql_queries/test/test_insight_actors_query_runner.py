import re
from decimal import Decimal
from typing import Any, Optional

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    snapshot_clickhouse_queries,
)

from parameterized import parameterized

from posthog.schema import (
    ActorsQuery,
    BaseMathType,
    ChartDisplayType,
    DateRange,
    EventsNode,
    FunnelsQuery,
    HogQLQueryModifiers,
    InsightActorsQuery,
    MathGroupTypeIndex,
    PersonPropertyFilter,
    PersonsArgMaxVersion,
    RevenueAnalyticsEventItem,
    RevenueCurrencyPropertyConfig,
    TrendsFilter,
    TrendsQuery,
)

from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client import sync_execute
from posthog.hogql_queries.actors_query_runner import ActorsQueryRunner
from posthog.hogql_queries.insight_actors_query_runner import InsightActorsQueryRunner
from posthog.models.group.util import create_group
from posthog.test.test_utils import create_group_type_mapping_without_created_at


class TestInsightActorsQueryRunner(ClickhouseTestMixin, APIBaseTest):
    maxDiff = None

    def _create_test_groups(self):
        create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:1",
            properties={"name": "org1"},
        )
        create_group(
            team_id=self.team.pk,
            group_type_index=0,
            group_key="org:2",
            properties={"name": "org2"},
        )

    def _create_events(self, data, event="$pageview"):
        for id, timestamps in data:
            with time_machine.travel(timestamps[0], tick=False):
                _create_person(
                    team_id=self.team.pk,
                    distinct_ids=[id],
                    properties={
                        "name": id,
                        **({"email": "test@posthog.com"} if id == "p1" else {}),
                    },
                )
            for timestamp in timestamps:
                _create_event(
                    team=self.team, event=event, distinct_id=id, timestamp=timestamp, properties={"$group_0": "org:1"}
                )

    def _create_test_events(self):
        self._create_events(
            data=[
                (
                    "p1",
                    [
                        "2020-01-11T12:00:00Z",
                        "2020-01-12T12:00:00Z",
                        "2020-01-13T12:00:00Z",
                        "2020-01-15T12:00:00Z",
                        "2020-01-17T12:00:00Z",
                        "2020-01-19T12:00:00Z",
                    ],
                ),
                ("p2", ["2020-01-09T12:00:00Z", "2020-01-12T12:00:00Z"]),
                ("p3", ["2020-01-12T12:00:00Z"]),
                ("p4", ["2020-01-15T12:00:00Z"]),
            ]
        )

    def select(self, query: str, placeholders: Optional[dict[str, Any]] = None, modifiers: Optional[dict] = None):
        if placeholders is None:
            placeholders = {}
        return execute_hogql_query(
            query=query,
            team=self.team,
            placeholders=placeholders,
            modifiers=HogQLQueryModifiers(**modifiers) if modifiers else None,
        )

    @parameterized.expand(
        [
            ("implicit", ["properties.name"], None, ["properties.name", "event_distinct_ids"]),
            ("default", None, None, ["person", "id", "person.$delete", "event_distinct_ids"]),
            ("default_opt_out", None, False, ["person", "id", "person.$delete"]),
            ("explicit_opt_out", ["event_distinct_ids"], False, ["event_distinct_ids"]),
        ]
    )
    def test_insight_persons_trends_query_event_distinct_id_projection(
        self, _name: str, select: list[str] | None, include_event_distinct_ids: bool | None, expected_columns: list[str]
    ) -> None:
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        actors_query = ActorsQuery(
            select=select,
            includeEventDistinctIds=include_event_distinct_ids,
            source=InsightActorsQuery(
                day="2020-01-09",
                source=TrendsQuery(
                    dateRange=DateRange(date_from="2020-01-09", date_to="2020-01-19"),
                    series=[EventsNode(event="$pageview")],
                    properties=[
                        PersonPropertyFilter(type="person", key="email", value="tom@posthog.com", operator="is_not")
                    ],
                ),
            ),
        )
        actor_query_response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        self.assertEqual(actor_query_response.columns, expected_columns)

    @time_machine.travel("2020-02-01T12:00:00Z", tick=False)
    def test_power_users_can_omit_event_distinct_ids(self) -> None:
        self._create_test_events()
        for day in ("2019-12-29", "2019-12-30", "2019-12-31"):
            _create_event(team=self.team, event="$pageview", distinct_id="p4", timestamp=f"{day}T12:00:00Z")
        _create_event(
            team=self.team,
            event="purchase",
            distinct_id="p2",
            timestamp="2020-01-20T12:00:00Z",
            properties={"amount": 1000},
        )
        self.team.test_account_filters = [
            {"type": "person", "key": "email", "value": "test@posthog.com", "operator": "is_not"}
        ]
        self.team.save()
        self.team.revenue_analytics_config.events = [
            RevenueAnalyticsEventItem(
                eventName="purchase",
                revenueProperty="amount",
                revenueCurrencyProperty=RevenueCurrencyPropertyConfig(static="USD"),
                currencyAwareDecimal=True,
            )
        ]
        self.team.revenue_analytics_config.save()

        columns = ["person_display_name -- Person", "event_count", "$virt_mrr", "$virt_revenue", "last_seen_at"]
        query = ActorsQuery(
            select=columns,
            source=InsightActorsQuery(
                source=TrendsQuery(
                    series=[EventsNode(event="$pageview", math=BaseMathType.DAU)],
                    dateRange=DateRange(date_from="-30d"),
                    interval="day",
                    trendsFilter=TrendsFilter(display=ChartDisplayType.ACTIONS_TABLE),
                    filterTestAccounts=True,
                ),
                series=0,
            ),
            limit=1,
            orderBy=["event_count DESC"],
        )
        with self.capture_select_queries() as queries:
            original = ActorsQueryRunner(query=query, team=self.team).calculate()
            projected = ActorsQueryRunner(
                query=query.model_copy(update={"includeEventDistinctIds": False}), team=self.team
            ).calculate()

        original_sql, projected_sql = [sql for sql in queries if "source.event_count" in sql and "last_seen_at" in sql]
        original_plan = sync_execute(f"EXPLAIN PLAN actions = 1 {original_sql}", team_id=self.team.pk)
        projected_plan = sync_execute(f"EXPLAIN PLAN actions = 1 {projected_sql}", team_id=self.team.pk)
        self.assertTrue(any("groupUniqArray(distinct_id)" in line for (line,) in original_plan))
        self.assertFalse(any("groupUniqArray(distinct_id)" in line for (line,) in projected_plan))

        self.assertEqual(original.columns, [*columns, "event_distinct_ids"])
        self.assertEqual(projected.columns, columns)
        self.assertEqual(projected.results, [original.results[0][:-1]])
        self.assertEqual(projected.results[0][0]["display_name"], "p2")
        self.assertEqual(projected.results[0][1], 2)
        self.assertEqual(projected.results[0][3], Decimal("10.00"))
        self.assertIsNotNone(projected.results[0][4])
        self.assertTrue(projected.hasMore)

    def test_insight_persons_trends_query_with_argmaxV1_no_event_distinct(self):
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        with self.capture_queries(lambda query: re.match(r"^SELECT\s+name\s+AS\s+name", query) is not None) as queries:
            response = self.select(
                """
                select * from (
                    <ActorsQuery select={['properties.name']}>
                        <InsightActorsQuery day='2020-01-09'>
                            <TrendsQuery
                                dateRange={<DateRange date_from='2020-01-09' date_to='2020-01-19' />}
                                series={[<EventsNode event='$pageview' />]}
                                properties={[<PersonPropertyFilter type='person' key='email' value='tom@posthog.com' operator='is_not' />]}
                            />
                        </InsightActorsQuery>
                    </ActorsQuery>
                )
                """,
                modifiers={"personsArgMaxVersion": PersonsArgMaxVersion.V1},
            )

        self.assertEqual([("p2",)], response.results)
        assert "globalIn(id," in queries[0]
        self.assertEqual(2, queries[0].count("toTimeZone(e.timestamp, 'US/Pacific') AS timestamp"))

    @snapshot_clickhouse_queries
    def test_insight_persons_trends_query_with_argmaxV1(self):
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        with self.capture_queries(lambda query: re.match(r"^SELECT\s+name\s+AS\s+name", query) is not None) as queries:
            response = self.select(
                """
                select * from (
                    <ActorsQuery select={['properties.name', 'event_distinct_ids']}>
                        <InsightActorsQuery day='2020-01-09'>
                            <TrendsQuery
                                dateRange={<DateRange date_from='2020-01-09' date_to='2020-01-19' />}
                                series={[<EventsNode event='$pageview' />]}
                                properties={[<PersonPropertyFilter type='person' key='email' value='tom@posthog.com' operator='is_not' />]}
                            />
                        </InsightActorsQuery>
                    </ActorsQuery>
                )
                """,
                modifiers={"personsArgMaxVersion": PersonsArgMaxVersion.V1},
            )

        self.assertEqual([("p2", ["p2"])], response.results)
        assert "globalIn(id," in queries[0]
        self.assertEqual(2, queries[0].count("toTimeZone(e.timestamp, 'US/Pacific') AS timestamp"))

    @snapshot_clickhouse_queries
    def test_insight_persons_trends_query_with_argmaxV2(self):
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        with self.capture_queries(lambda query: re.match(r"^SELECT\s+name\s+AS\s+name", query) is not None) as queries:
            response = self.select(
                """
                select * from (
                    <ActorsQuery select={['properties.name', 'event_distinct_ids']}>
                        <InsightActorsQuery day='2020-01-09'>
                            <TrendsQuery
                                dateRange={<DateRange date_from='2020-01-09' date_to='2020-01-19' />}
                                series={[<EventsNode event='$pageview' />]}
                                properties={[<PersonPropertyFilter type='person' key='email' value='tom@posthog.com' operator='is_not' />]}
                            />
                        </InsightActorsQuery>
                    </ActorsQuery>
                )
                """,
                modifiers={"personsArgMaxVersion": PersonsArgMaxVersion.V2},
            )

        self.assertEqual([("p2", ["p2"])], response.results)
        assert "globalIn(person.id" in queries[0]
        self.assertEqual(2, queries[0].count("toTimeZone(e.timestamp, 'US/Pacific') AS timestamp"))

    @snapshot_clickhouse_queries
    def test_insight_events_trends_query(self):
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        response = self.select(
            """
            select * from (
                <EventsQuery select={['distinct_id']} after='all'>
                    <InsightActorsQuery day='2020-01-12'>
                        <TrendsQuery
                            dateRange={<DateRange date_from='2020-01-09' date_to='2020-01-19' />}
                            series={[<EventsNode event='$pageview' />]}
                        />
                    </InsightActorsQuery>
                </EventsQuery>
            )
            """,
            modifiers={"personsArgMaxVersion": PersonsArgMaxVersion.V2},
        )

        self.assertCountEqual(["p1", "p2", "p3"], [x[0] for x in response.results])

    @snapshot_clickhouse_queries
    def test_insight_persons_trends_groups_query(self):
        self._create_test_groups()
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        response = self.select(
            """
            select * from (
                <ActorsQuery select={['properties.name']}>
                    <InsightActorsQuery day='2020-01-09'>
                        <TrendsQuery
                            dateRange={<DateRange date_from='2020-01-01' date_to='2020-01-19' />}
                            series={[<EventsNode event='$pageview' math='unique_group' math_group_type_index={0} />]}
                        />
                    </InsightActorsQuery>
                </ActorsQuery>
            )
            """
        )

        self.assertEqual([("org1",)], response.results)

    def test_insight_actors_trends_weekly_active_groups(self):
        self._create_test_groups()
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        response = self.select(
            """
            select * from (
                <ActorsQuery select={['properties.name']}>
                    <InsightActorsQuery day='2020-01-09'>
                        <TrendsQuery
                            dateRange={<DateRange date_from='2020-01-01' date_to='2020-01-19' />}
                            series={[<EventsNode event='$pageview' math='weekly_active' math_group_type_index={0} />]}
                        />
                    </InsightActorsQuery>
                </ActorsQuery>
            )
            """
        )

        self.assertEqual([("org1",)], response.results)

    def test_insight_actors_trends_monthly_active_groups(self):
        self._create_test_groups()
        self._create_test_events()
        self.team.timezone = "US/Pacific"
        self.team.save()

        response = self.select(
            """
            select * from (
                <ActorsQuery select={['properties.name']}>
                    <InsightActorsQuery day='2020-01-09'>
                        <TrendsQuery
                            dateRange={<DateRange date_from='2020-01-01' date_to='2020-01-19' />}
                            series={[<EventsNode event='$pageview' math='monthly_active' math_group_type_index={0} />]}
                        />
                    </InsightActorsQuery>
                </ActorsQuery>
            )
            """
        )

        self.assertEqual([("org1",)], response.results)

    def test_group_type_index_property_weekly_active(self):
        query = InsightActorsQuery(
            source=TrendsQuery(
                series=[
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.WEEKLY_ACTIVE,
                        math_group_type_index=MathGroupTypeIndex.NUMBER_1,
                    )
                ]
            )
        )

        runner = InsightActorsQueryRunner(query=query, team=self.team)
        self.assertEqual(runner.group_type_index, 1)

    def test_group_type_index_property_monthly_active(self):
        query = InsightActorsQuery(
            source=TrendsQuery(
                series=[
                    EventsNode(
                        event="$pageview",
                        math=BaseMathType.MONTHLY_ACTIVE,
                        math_group_type_index=MathGroupTypeIndex.NUMBER_2,
                    )
                ]
            )
        )

        runner = InsightActorsQueryRunner(query=query, team=self.team)
        self.assertEqual(runner.group_type_index, 2)

    def test_group_type_index_property_plain_insight_actors_wrapping_funnels(self):
        # A plain InsightActorsQuery can wrap a FunnelsQuery. group_type_index must read the source
        # aggregation instead of failing on the wrapper node type.
        query = InsightActorsQuery(
            source=FunnelsQuery(
                aggregation_group_type_index=0,
                series=[EventsNode(event="$pageview"), EventsNode(event="$pageview")],
            )
        )

        runner = InsightActorsQueryRunner(query=query, team=self.team)
        self.assertEqual(runner.group_type_index, 0)
