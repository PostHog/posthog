from datetime import UTC, datetime, timedelta
from typing import Optional
from uuid import UUID

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    also_test_with_materialized_columns,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    ActorsQuery,
    BaseMathType,
    BreakdownFilter,
    Compare,
    CompareFilter,
    DateRange,
    EventsNode,
    FunnelsActorsQuery,
    FunnelsFilter,
    FunnelsQuery,
    FunnelVizType,
)

from posthog.hogql.functions.udfs import UDFS
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.workload import Workload
from posthog.hogql_queries.actors_query_runner import ActorsQueryRunner
from posthog.models.event.util import bulk_create_events
from posthog.models.team.team import Team
from posthog.test.test_journeys import journeys_for

from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.models.property_definition import PropertyDefinition, PropertyType
from products.product_analytics.backend.hogql_queries.funnels.funnels_query_runner import FunnelsQueryRunner
from products.session_replay.backend.queries.test.session_replay_sql import produce_replay_summary

FORMAT_TIME = "%Y-%m-%d 00:00:00"


def get_actors(
    funnels_query: FunnelsQuery,
    team: Team,
    funnel_step: Optional[int] = None,
    funnel_step_breakdown: Optional[str | float | list[str | float]] = None,
    funnel_trends_drop_off: Optional[bool] = None,
    funnel_trends_entrance_period_start: Optional[str] = None,
    offset: Optional[int] = None,
    include_recordings: bool = False,
    compare: Optional[Compare] = None,
) -> list[list]:
    funnel_actors_query = FunnelsActorsQuery(
        source=funnels_query,
        funnelStep=funnel_step,
        funnelStepBreakdown=funnel_step_breakdown,
        funnelTrendsDropOff=funnel_trends_drop_off,
        funnelTrendsEntrancePeriodStart=funnel_trends_entrance_period_start,
        includeRecordings=include_recordings,
        compare=compare,
    )
    actors_query = ActorsQuery(
        source=funnel_actors_query,
        offset=offset,
        select=["id", "person", *(["matched_recordings"] if include_recordings else [])],
    )
    response = ActorsQueryRunner(query=actors_query, team=team).calculate()
    return response.results


class TestFunnelPersons(ClickhouseTestMixin, APIBaseTest):
    def _create_sample_data_multiple_dropoffs(self):
        for i in range(35):
            _create_person(distinct_ids=[f"user_{i}"], team=self.team)
        flush_persons_and_events()
        events = []
        for i in range(5):
            events.append(
                {
                    "event": "step one",
                    "distinct_id": f"user_{i}",
                    "team": self.team,
                    "timestamp": "2021-05-01 00:00:00",
                }
            )
            events.append(
                {
                    "event": "step two",
                    "distinct_id": f"user_{i}",
                    "team": self.team,
                    "timestamp": "2021-05-03 00:00:00",
                }
            )
            events.append(
                {
                    "event": "step three",
                    "distinct_id": f"user_{i}",
                    "team": self.team,
                    "timestamp": "2021-05-05 00:00:00",
                }
            )

        for i in range(5, 15):
            events.append(
                {
                    "event": "step one",
                    "distinct_id": f"user_{i}",
                    "team": self.team,
                    "timestamp": "2021-05-01 00:00:00",
                }
            )
            events.append(
                {
                    "event": "step two",
                    "distinct_id": f"user_{i}",
                    "team": self.team,
                    "timestamp": "2021-05-03 00:00:00",
                }
            )

        for i in range(15, 35):
            events.append(
                {
                    "event": "step one",
                    "distinct_id": f"user_{i}",
                    "team": self.team,
                    "timestamp": "2021-05-01 00:00:00",
                }
            )
        bulk_create_events(events)

    def _create_browser_breakdown_events(self):
        person1 = _create_person(
            distinct_ids=["person1"],
            team_id=self.team.pk,
            properties={"$country": "PL"},
        )
        person2 = _create_person(
            distinct_ids=["person2"],
            team_id=self.team.pk,
            properties={"$country": "EE"},
        )
        journeys_for(
            {
                "person1": [
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 1, 12),
                        "properties": {"$browser": "Chrome", "$browser_version": "95"},
                    },
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 1, 13),
                        "properties": {"$browser": "Chrome", "$browser_version": "95"},
                    },
                    {
                        "event": "buy",
                        "timestamp": datetime(2020, 1, 1, 15),
                        "properties": {"$browser": "Chrome", "$browser_version": "95"},
                    },
                ],
                "person2": [
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 2, 14),
                        "properties": {"$browser": "Safari", "$browser_version": "14"},
                    },
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 2, 16),
                        "properties": {"$browser": "Safari", "$browser_version": "14"},
                    },
                ],
            },
            self.team,
            create_people=False,
        )

        return person1, person2

    @parameterized.expand(
        [
            ("first_step", 1, 35),
            ("last_step", 3, 5),
            ("second_step_dropoff", -2, 20),
            ("last_step_dropoff", -3, 10),
        ]
    )
    def test_step_actors(self, _name: str, funnel_step: int, expected_count: int) -> None:
        self._create_sample_data_multiple_dropoffs()
        query = FunnelsQuery(
            series=[EventsNode(event="step one"), EventsNode(event="step two"), EventsNode(event="step three")],
            interval="day",
            dateRange=DateRange(date_from="2021-05-01 00:00:00", date_to="2021-05-07 00:00:00"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
        )

        results = get_actors(query, self.team, funnel_step=funnel_step)

        self.assertEqual(expected_count, len(results))

    def test_missing_funnel_step_raises_validation_error(self) -> None:
        query = FunnelsQuery(
            series=[EventsNode(event="step one"), EventsNode(event="step two")],
            dateRange=DateRange(date_from="2021-05-01 00:00:00", date_to="2021-05-07 00:00:00"),
        )

        with self.assertRaisesMessage(ValidationError, "funnelStep is required"):
            get_actors(query, self.team, funnel_step=None)

    def _create_sample_data(self):
        for i in range(110):
            _create_person(distinct_ids=[f"user_{i}"], team=self.team)
            _create_event(
                event="step one",
                distinct_id=f"user_{i}",
                team=self.team,
                timestamp="2021-05-01 00:00:00",
            )
            _create_event(
                event="step two",
                distinct_id=f"user_{i}",
                team=self.team,
                timestamp="2021-05-03 00:00:00",
            )
            _create_event(
                event="step three",
                distinct_id=f"user_{i}",
                team=self.team,
                timestamp="2021-05-05 00:00:00",
            )

    def test_basic_offset(self):
        self._create_sample_data()
        query = FunnelsQuery(
            series=[EventsNode(event="step one"), EventsNode(event="step two"), EventsNode(event="step three")],
            interval="day",
            dateRange=DateRange(date_from="2021-05-01 00:00:00", date_to="2021-05-07 00:00:00"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
        )

        # fetch first 100 people
        results = get_actors(query, self.team, funnel_step=1)
        self.assertEqual(100, len(results))

        # fetch next 100 people (just 10 remaining)
        results = get_actors(query, self.team, funnel_step=1, offset=100)
        self.assertEqual(10, len(results))

    @also_test_with_materialized_columns(["$browser"])
    def test_first_step_breakdowns(self):
        person1, person2 = self._create_browser_breakdown_events()
        query = FunnelsQuery(
            series=[EventsNode(event="sign up"), EventsNode(event="play movie"), EventsNode(event="buy")],
            interval="day",
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="event", breakdown="$browser"),
        )

        results = get_actors(query, self.team, funnel_step=1)
        # self.assertCountEqual([val[0]["id"] for val in results], [person1.uuid, person2.uuid])
        self.assertCountEqual([results[0][0], results[1][0]], [person1.uuid, person2.uuid])

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["Chrome"])
        # self.assertCountEqual([val[0]["id"] for val in results], [person1.uuid])
        self.assertCountEqual([results[0][0]], [person1.uuid])

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["Safari"])
        # self.assertCountEqual([val[0]["id"] for val in results], [person2.uuid])
        self.assertCountEqual([results[0][0]], [person2.uuid])

    def test_first_step_breakdowns_with_multi_property_breakdown(self):
        person1, person2 = self._create_browser_breakdown_events()
        query = FunnelsQuery(
            series=[EventsNode(event="sign up"), EventsNode(event="play movie"), EventsNode(event="buy")],
            interval="day",
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="event", breakdown=["$browser", "$browser_version"]),
        )

        results = get_actors(query, self.team, funnel_step=1)
        # self.assertCountEqual([val[0]["id"] for val in results], [person1.uuid, person2.uuid])
        self.assertCountEqual([results[0][0], results[1][0]], [person1.uuid, person2.uuid])

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["Chrome", "95"])
        # self.assertCountEqual([val[0]["id"] for val in results], [person1.uuid])
        self.assertCountEqual([results[0][0]], [person1.uuid])

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["Safari", "14"])
        # self.assertCountEqual([val[0]["id"] for val in results], [person2.uuid])
        self.assertCountEqual([results[0][0]], [person2.uuid])

    @also_test_with_materialized_columns(person_properties=["$country"])
    def test_first_step_breakdown_person(self):
        person1, person2 = self._create_browser_breakdown_events()
        query = FunnelsQuery(
            series=[EventsNode(event="sign up"), EventsNode(event="play movie"), EventsNode(event="buy")],
            interval="day",
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="person", breakdown="$country"),
        )

        results = get_actors(query, self.team, funnel_step=1)
        # self.assertCountEqual([val[0]["id"] for val in results], [person1.uuid, person2.uuid])
        self.assertCountEqual([results[0][0], results[1][0]], [person1.uuid, person2.uuid])

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["EE"])
        # self.assertCountEqual([val[0]["id"] for val in results], [person2.uuid])
        self.assertCountEqual([results[0][0]], [person2.uuid])

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["PL"])
        # self.assertCountEqual([val[0]["id"] for val in results], [person1.uuid])
        self.assertCountEqual([results[0][0]], [person1.uuid])

    @also_test_with_materialized_columns(["$browser"], verify_no_jsonextract=False)
    def test_funnel_cohort_breakdown_persons(self):
        person = _create_person(distinct_ids=[f"person1"], team_id=self.team.pk, properties={"key": "value"})
        _create_event(
            team=self.team,
            event="sign up",
            distinct_id=f"person1",
            properties={},
            timestamp="2020-01-02T12:00:00Z",
        )
        cohort = Cohort.objects.create(
            team=self.team,
            name="test_cohort",
            groups=[{"properties": [{"key": "key", "value": "value", "type": "person"}]}],
        )
        cohort.calculate_people_ch(pending_version=0)

        query = FunnelsQuery(
            series=[EventsNode(event="sign up"), EventsNode(event="play movie"), EventsNode(event="buy")],
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="cohort", breakdown=[cohort.pk]),
        )

        results = get_actors(query, self.team, funnel_step=1)
        self.assertEqual(results[0][0], person.uuid)

    @snapshot_clickhouse_queries
    @time_machine.travel("2021-01-02 00:00:00.000Z", tick=False)
    def test_funnel_person_recordings(self):
        p1 = _create_person(distinct_ids=[f"user_1"], team=self.team)
        _create_event(
            event="step one",
            distinct_id="user_1",
            team=self.team,
            timestamp=timezone.now().strftime("%Y-%m-%d %H:%M:%S.%f"),
            properties={"$session_id": "s1", "$window_id": "w1"},
            event_uuid="11111111-1111-1111-1111-111111111111",
        )
        _create_event(
            event="step two",
            distinct_id="user_1",
            team=self.team,
            timestamp=(timezone.now() + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S.%f"),
            properties={"$session_id": "s2", "$window_id": "w2"},
            event_uuid="21111111-1111-1111-1111-111111111111",
        )

        produce_replay_summary(
            team_id=self.team.pk,
            session_id="s2",
            distinct_id="user_1",
            first_timestamp=timezone.now() + timedelta(days=1),
        )

        # First event, but no recording
        query = FunnelsQuery(
            series=[EventsNode(event="step one"), EventsNode(event="step two"), EventsNode(event="step three")],
            interval="day",
            dateRange=DateRange(date_from="2021-01-01", date_to="2021-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
        )

        results = get_actors(query, self.team, funnel_step=1, include_recordings=True)
        # self.assertEqual(results[0]["id"], p1.uuid)
        self.assertEqual(results[0][0], p1.uuid)
        self.assertEqual(
            # results[0]["matched_recordings"],
            list(results[0][2]),
            [],
        )

        # Second event, with recording
        results = get_actors(query, self.team, funnel_step=2, include_recordings=True)
        # self.assertEqual(results[0]["id"], p1.uuid)
        self.assertEqual(results[0][0], p1.uuid)
        self.assertEqual(
            # results[0]["matched_recordings"],
            list(results[0][2]),
            [
                {
                    "session_id": "s2",
                    "events": [
                        {
                            "uuid": UUID("21111111-1111-1111-1111-111111111111"),
                            "timestamp": timezone.now() + timedelta(days=1),
                            "window_id": "w2",
                        }
                    ],
                }
            ],
        )

        # Third event dropoff, with recording
        results = get_actors(query, self.team, funnel_step=-3, include_recordings=True)
        # self.assertEqual(results[0]["id"], p1.uuid)
        self.assertEqual(results[0][0], p1.uuid)
        self.assertEqual(
            # results[0]["matched_recordings"],
            list(results[0][2]),
            [
                {
                    "session_id": "s2",
                    "events": [
                        {
                            "uuid": UUID("21111111-1111-1111-1111-111111111111"),
                            "timestamp": timezone.now() + timedelta(days=1),
                            "window_id": "w2",
                        }
                    ],
                }
            ],
        )

        # Dropoff after a skipped optional step, with recording from the prior required step
        query_with_optional_step = FunnelsQuery(
            series=[
                EventsNode(event="step one"),
                EventsNode(event="step two"),
                EventsNode(event="optional step", optionalInFunnel=True),
                EventsNode(event="step three"),
            ],
            interval="day",
            dateRange=DateRange(date_from="2021-01-01", date_to="2021-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
        )
        with (
            patch("products.product_analytics.backend.hogql_queries.funnels.funnel.UDF_VERSION", 13),
            patch.object(UDFS["aggregate_funnel"], "clickhouse_name", "aggregate_funnel_v13"),
        ):
            results = get_actors(query_with_optional_step, self.team, funnel_step=-4, include_recordings=True)
            self.assertEqual(results[0][0], p1.uuid)
            self.assertEqual(
                list(results[0][2]),
                [
                    {
                        "session_id": "s2",
                        "events": [
                            {
                                "uuid": UUID("21111111-1111-1111-1111-111111111111"),
                                "timestamp": timezone.now() + timedelta(days=1),
                                "window_id": "w2",
                            }
                        ],
                    }
                ],
            )

    def test_parses_step_breakdown_correctly(self):
        person1 = _create_person(
            distinct_ids=["person1"],
            team_id=self.team.pk,
            properties={"$country": "PL"},
        )
        journeys_for(
            {
                "person1": [
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 1, 12),
                        "properties": {"$browser": "test''123"},
                    },
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 1, 13),
                        "properties": {"$browser": "test''123"},
                    },
                ],
            },
            self.team,
            create_people=False,
        )

        query = FunnelsQuery(
            series=[EventsNode(event="sign up"), EventsNode(event="play movie")],
            interval="day",
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="event", breakdown="$browser"),
        )

        results = get_actors(query, self.team, funnel_step=1, funnel_step_breakdown=["test'123"])
        self.assertCountEqual([results[0][0]], [person1.uuid])

    def test_first_time_math_basic(self):
        person1 = _create_person(
            distinct_ids=["person1"],
            team_id=self.team.pk,
        )
        journeys_for(
            {
                "person1": [
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 1, 12),
                    },
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 2, 12),
                    },
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 1, 13),
                    },
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 2, 13),
                    },
                ],
            },
            self.team,
            create_people=False,
        )

        query = FunnelsQuery(
            series=[
                EventsNode(event="sign up", math=BaseMathType.FIRST_TIME_FOR_USER),
                EventsNode(event="play movie"),
            ],
            interval="day",
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="event", breakdown="$browser"),
        )

        results = get_actors(query, self.team, funnel_step=1)
        self.assertCountEqual([results[0][0]], [person1.uuid])

        query = FunnelsQuery(
            series=[
                EventsNode(event="sign up", math=BaseMathType.FIRST_TIME_FOR_USER),
                EventsNode(event="play movie"),
            ],
            interval="day",
            dateRange=DateRange(date_from="2020-01-02", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
        )

        results = get_actors(query, self.team, funnel_step=1)
        self.assertEqual(len(results), 0)

    def test_first_time_math_multiple_ids(self):
        _create_person(
            distinct_ids=["anon1", "person1"],
            team_id=self.team.pk,
        )
        _create_person(
            distinct_ids=["anon2", "person2"],
            team_id=self.team.pk,
        )
        journeys_for(
            {
                "anon1": [
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 1, 12),
                    },
                ],
                "person1": [
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 1, 13),
                    },
                ],
                "anon2": [
                    {
                        "event": "sign up",
                        "timestamp": datetime(2019, 1, 1, 12),
                    },
                    {
                        "event": "sign up",
                        "timestamp": datetime(2020, 1, 1, 12),
                    },
                ],
                "person2": [
                    {
                        "event": "play movie",
                        "timestamp": datetime(2020, 1, 1, 13),
                    },
                ],
            },
            self.team,
            create_people=False,
        )

        query = FunnelsQuery(
            series=[
                EventsNode(event="sign up", math=BaseMathType.FIRST_TIME_FOR_USER),
                EventsNode(event="play movie"),
            ],
            interval="day",
            dateRange=DateRange(date_from="2020-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
        )

        results = get_actors(query, self.team, funnel_step=1)
        self.assertEqual(len(results), 1)
        self.assertCountEqual(set(results[0][1]["distinct_ids"]), {"person1", "anon1"})

        query = FunnelsQuery(
            series=[
                EventsNode(event="sign up", math=BaseMathType.FIRST_TIME_FOR_USER),
                EventsNode(event="play movie"),
            ],
            interval="day",
            dateRange=DateRange(date_from="2019-01-01", date_to="2020-01-08"),
            funnelsFilter=FunnelsFilter(funnelWindowIntervalUnit="day", funnelWindowInterval=7),
            breakdownFilter=BreakdownFilter(breakdown_type="event", breakdown="$browser"),
        )

        results = get_actors(query, self.team, funnel_step=1)
        self.assertEqual(len(results), 2)
        self.assertCountEqual(set(results[0][1]["distinct_ids"]), {"person1", "anon1"})
        self.assertCountEqual(set(results[1][1]["distinct_ids"]), {"person2", "anon2"})

    @parameterized.expand([(12, False), (12, True), (13, False), (13, True)])
    @time_machine.travel("2021-05-02", tick=False)
    def test_optional_funnel_step_recordings(self, udf_version: int, visit_optional_steps: bool) -> None:
        with (
            patch("products.product_analytics.backend.hogql_queries.funnels.funnel.UDF_VERSION", udf_version),
            patch.object(UDFS["aggregate_funnel"], "clickhouse_name", f"aggregate_funnel_v{udf_version}"),
        ):
            optional_steps = {2, 4}
            visited_steps = [1, 3]
            if visit_optional_steps:
                visited_steps = [1, 2, 3, 4]
            journeys_for(
                {
                    "replay-user": [
                        {
                            "event": f"step {step}",
                            "timestamp": datetime(2021, 5, 1, 0, step),
                            "event_uuid": str(UUID(int=step)),
                            "properties": {"$session_id": str(UUID(f"01800000-0000-7000-8000-{step:012d}"))},
                        }
                        for step in visited_steps
                    ]
                },
                self.team,
            )
            for step in visited_steps:
                produce_replay_summary(
                    team_id=self.team.pk,
                    session_id=str(UUID(f"01800000-0000-7000-8000-{step:012d}")),
                    distinct_id="replay-user",
                    first_timestamp=datetime(2021, 5, 1, 0, step, tzinfo=UTC),
                )
            query = FunnelsQuery(
                series=[
                    EventsNode(event=f"step {step}", optionalInFunnel=step in optional_steps) for step in range(1, 6)
                ],
                dateRange=DateRange(date_from="2021-05-01", date_to="2021-05-02"),
            )
            for funnel_step in [3, -5]:
                with self.subTest(funnel_step=funnel_step):
                    results = get_actors(query, self.team, funnel_step=funnel_step, include_recordings=True)
                    self.assertEqual(len(results), 1)
                    expected_steps = [3]
                    if udf_version == 12:
                        if not visit_optional_steps:
                            expected_steps = []
                        elif funnel_step == -5:
                            expected_steps = [4]
                    elif visit_optional_steps and funnel_step == -5:
                        expected_steps = [3, 4]
                    self.assertCountEqual(
                        [
                            (recording["session_id"], [event["uuid"] for event in recording["events"]])
                            for recording in results[0][2]
                        ],
                        [
                            (str(UUID(f"01800000-0000-7000-8000-{step:012d}")), [UUID(int=step)])
                            for step in expected_steps
                        ],
                    )

            if udf_version != 12:
                runner = FunnelsQueryRunner(query=query, team=self.team)
                runner.context.actorsQuery = FunnelsActorsQuery(source=query, funnelStep=-5, includeRecordings=True)
                runner.context.includeFinalMatchingEvents = True
                response = execute_hogql_query(
                    runner.to_actors_query(),
                    team=self.team,
                    query_type="test_funnel_final_recordings",
                    workload=Workload.ONLINE,
                )
                self.assertEqual(len(response.results), 1)
                self.assertEqual(response.results[0][1][0][1], UUID(int=3))

                last_step_before_drop_off = 4 if visit_optional_steps else 3
                self.assertEqual(
                    self._funnel_actor_timestamp(query, funnel_step=-5, column="timestamp"),
                    datetime(2021, 5, 1, 0, last_step_before_drop_off, tzinfo=UTC),
                )
                last_step_before_step_3 = 2 if visit_optional_steps else 1
                self.assertEqual(
                    self._funnel_actor_timestamp(query, funnel_step=3, column="min_timestamp"),
                    datetime(2021, 5, 1, 0, last_step_before_step_3, tzinfo=UTC),
                )

    def _funnel_actor_timestamp(self, query: FunnelsQuery, funnel_step: int, column: str) -> datetime:
        runner = FunnelsQueryRunner(query=query, team=self.team)
        runner.context.actorsQuery = FunnelsActorsQuery(source=query, funnelStep=funnel_step)
        runner.context.includeTimestamp = column == "timestamp"
        runner.context.includePrecedingTimestamp = column == "min_timestamp"
        response = execute_hogql_query(
            runner.to_actors_query(),
            team=self.team,
            query_type="test_funnel_paths_timestamps",
            workload=Workload.ONLINE,
        )
        assert response.columns is not None
        self.assertEqual(len(response.results), 1)
        return response.results[0][response.columns.index(column)]

    def test_optional_funnel_step_actors_query(self):
        journeys_for(
            {
                "user_skips_optional_step": [
                    {"event": "step one", "timestamp": datetime(2021, 5, 1, 0, 0, 0)},
                    {"event": "step three", "timestamp": datetime(2021, 5, 1, 0, 2, 0)},
                ],
            },
            self.team,
        )

        funnels_query = FunnelsQuery(
            series=[
                EventsNode(event="step one"),
                EventsNode(event="step two", optionalInFunnel=True),
                EventsNode(event="step three"),
            ],
            dateRange=DateRange(
                date_from="2021-05-01 00:00:00",
                date_to="2021-05-07 00:00:00",
            ),
            funnelsFilter=FunnelsFilter(funnelWindowInterval=7, funnelWindowIntervalUnit="day"),
        )

        funnel_actors_query = FunnelsActorsQuery(
            source=funnels_query,
            funnelStep=3,
        )

        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["id", "person"],
        )

        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()
        results = response.results

        self.assertEqual(len(results), 1)

    def test_optional_funnel_step_dropoff_actors_query(self):
        journeys_for(
            {
                "user_does_step1_only": [
                    {"event": "step one", "timestamp": datetime(2021, 5, 1, 0, 0, 0)},
                ],
                "user_does_step1_and_2_only": [
                    {"event": "step one", "timestamp": datetime(2021, 5, 1, 0, 0, 0)},
                    {"event": "step two", "timestamp": datetime(2021, 5, 1, 0, 1, 0)},
                ],
                "user_does_all_steps": [
                    {"event": "step one", "timestamp": datetime(2021, 5, 1, 0, 0, 0)},
                    {"event": "step two", "timestamp": datetime(2021, 5, 1, 0, 1, 0)},
                    {"event": "step three", "timestamp": datetime(2021, 5, 1, 0, 2, 0)},
                ],
            },
            self.team,
        )

        funnels_query = FunnelsQuery(
            series=[
                EventsNode(event="step one"),
                EventsNode(event="step two", optionalInFunnel=True),
                EventsNode(event="step three"),
            ],
            dateRange=DateRange(
                date_from="2021-05-01 00:00:00",
                date_to="2021-05-07 00:00:00",
            ),
            funnelsFilter=FunnelsFilter(funnelWindowInterval=7, funnelWindowIntervalUnit="day"),
        )

        # Dropoff at step 3: users who did step 1 (required) but not step 3
        # This should include both users who skipped the optional step 2 and users who did it
        funnel_actors_query = FunnelsActorsQuery(
            source=funnels_query,
            funnelStep=-3,
        )

        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["id", "person"],
        )

        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()
        results = response.results

        # Should return 2 users: user_does_step1_only and user_does_step1_and_2_only
        self.assertEqual(len(results), 2)


class TestFunnelSessionActors(ClickhouseTestMixin, APIBaseTest):
    """Tests for funnel actors when aggregating by session_id."""

    def _create_session_funnel_data(self):
        from posthog.models.utils import uuid7

        self.session_id_1 = str(uuid7("2021-01-02 00:00:00"))
        self.session_id_2 = str(uuid7("2021-01-03 00:00:00"))

        self.person = _create_person(
            distinct_ids=["user_1"],
            team_id=self.team.pk,
            properties={"email": "test@example.com", "name": "Test User", "$browser": "Chrome"},
        )
        _create_event(
            event="step one",
            distinct_id="user_1",
            team=self.team,
            timestamp="2021-01-02 00:00:00",
            properties={"$session_id": self.session_id_1},
        )
        _create_event(
            event="step two",
            distinct_id="user_1",
            team=self.team,
            timestamp="2021-01-02 01:00:00",
            properties={"$session_id": self.session_id_1},
        )
        _create_event(
            event="step one",
            distinct_id="user_1",
            team=self.team,
            timestamp="2021-01-03 00:00:00",
            properties={"$session_id": self.session_id_2},
        )

    def _base_funnels_query(self, viz_type=FunnelVizType.STEPS) -> FunnelsQuery:
        return FunnelsQuery(
            series=[
                EventsNode(event="step one"),
                EventsNode(event="step two"),
            ],
            dateRange=DateRange(date_from="2021-01-01", date_to="2021-01-08"),
            funnelsFilter=FunnelsFilter(
                funnelAggregateByHogQL="properties.$session_id",
                funnelWindowInterval=7,
                funnelWindowIntervalUnit="day",
                funnelVizType=viz_type,
            ),
        )

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_returns_sessions_with_person(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=1)
        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert "person" in response.columns
        assert len(response.results) == 2

        session_ids = {str(row[0]["session_id"]) for row in response.results}
        assert session_ids == {self.session_id_1, self.session_id_2}

        person_col_index = response.columns.index("person")
        for row in response.results:
            person_data = row[person_col_index]
            assert person_data is not None
            assert "properties" in person_data
            assert person_data["properties"]["email"] == "test@example.com"

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_step_completed(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=2)
        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert len(response.results) == 1
        assert str(response.results[0][0]["session_id"]) == self.session_id_1

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_dropoff(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=-2)
        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert len(response.results) == 1
        assert str(response.results[0][0]["session_id"]) == self.session_id_2

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_trends_session_actors(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query(viz_type=FunnelVizType.TRENDS)
        funnel_actors_query = FunnelsActorsQuery(
            source=funnels_query,
            funnelTrendsDropOff=False,
            funnelTrendsEntrancePeriodStart="2021-01-02T00:00:00+00:00",
        )
        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert "person" in response.columns
        assert len(response.results) == 1
        assert str(response.results[0][0]["session_id"]) == self.session_id_1

        person_col_index = response.columns.index("person")
        person_data = response.results[0][person_col_index]
        assert person_data is not None
        assert person_data["properties"]["email"] == "test@example.com"

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_trends_session_actors_dropoff(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query(viz_type=FunnelVizType.TRENDS)
        funnel_actors_query = FunnelsActorsQuery(
            source=funnels_query,
            funnelTrendsDropOff=True,
            funnelTrendsEntrancePeriodStart="2021-01-03T00:00:00+00:00",
        )
        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert "person" in response.columns
        assert len(response.results) == 1
        assert str(response.results[0][0]["session_id"]) == self.session_id_2

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_search_by_email(self):
        self._create_session_funnel_data()
        PropertyDefinition.objects.create(
            team=self.team,
            name="name",
            property_type=PropertyType.Numeric,
            is_numerical=True,
            type=PropertyDefinition.Type.PERSON,
        )

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=1)

        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
            search="test@example.com",
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert len(response.results) == 2
        session_ids = {str(row[0]["session_id"]) for row in response.results}
        assert session_ids == {self.session_id_1, self.session_id_2}

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_search_by_name(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=1)

        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
            search="Test User",
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert len(response.results) == 2
        session_ids = {str(row[0]["session_id"]) for row in response.results}
        assert session_ids == {self.session_id_1, self.session_id_2}

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_search_email_no_match(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=1)

        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
            search="non-existing@example.com",
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert len(response.results) == 0

    @time_machine.travel("2021-01-08 00:00:00.000Z", tick=False)
    def test_funnel_session_actors_search_name_no_match(self):
        self._create_session_funnel_data()

        funnels_query = self._base_funnels_query()
        funnel_actors_query = FunnelsActorsQuery(source=funnels_query, funnelStep=1)

        actors_query = ActorsQuery(
            source=funnel_actors_query,
            select=["actor"],
            search="non existing",
        )
        response = ActorsQueryRunner(query=actors_query, team=self.team).calculate()

        assert len(response.results) == 0


@override_settings(IN_UNIT_TESTING=True)
class TestFunnelComparePersons(ClickhouseTestMixin, APIBaseTest):
    def _compare_query(self, compare_to: Optional[str] = None) -> FunnelsQuery:
        return FunnelsQuery(
            dateRange=DateRange(date_from="2021-06-07 00:00:00", date_to="2021-06-13 23:59:59"),
            interval="day",
            series=[EventsNode(event="step one"), EventsNode(event="step two")],
            funnelsFilter=FunnelsFilter(
                funnelVizType=FunnelVizType.STEPS,
                funnelWindowInterval=7,
                funnelWindowIntervalUnit="day",
            ),
            compareFilter=CompareFilter(compare=True, compare_to=compare_to),
        )

    def _seed_two_periods(self) -> None:
        # Current window 2021-06-07..06-13 holds one converter; the default previous window
        # (prior 7 days, 2021-05-31..06-06) holds two. Distinct counts make the period the
        # actors query scoped to unambiguous: 1=current, 2=previous, 3=combined (a bug).
        journeys_for(
            {
                "current_user": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 8, 10)},
                    {"event": "step two", "timestamp": datetime(2021, 6, 8, 11)},
                ],
                "previous_user_a": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 1, 10)},
                    {"event": "step two", "timestamp": datetime(2021, 6, 1, 11)},
                ],
                "previous_user_b": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 2, 10)},
                    {"event": "step two", "timestamp": datetime(2021, 6, 2, 11)},
                ],
            },
            self.team,
        )

    def test_previous_period_bar_returns_previous_period_actors(self):
        self._seed_two_periods()

        results = get_actors(self._compare_query(), self.team, funnel_step=1, compare=Compare.PREVIOUS)

        self.assertEqual(len(results), 2)

    def _seed_converters_and_dropoffs(self) -> None:
        # Current window 2021-06-07..06-13: 1 full conversion + 1 drop-off after step one.
        # Previous window 2021-05-31..06-06: 2 full conversions + 1 drop-off after step one.
        # Period-distinct totals at every step pin which window the actors query scoped to.
        journeys_for(
            {
                "current_converter": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 8, 10)},
                    {"event": "step two", "timestamp": datetime(2021, 6, 8, 11)},
                ],
                "current_dropoff": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 9, 10)},
                ],
                "previous_converter_a": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 1, 10)},
                    {"event": "step two", "timestamp": datetime(2021, 6, 1, 11)},
                ],
                "previous_converter_b": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 2, 10)},
                    {"event": "step two", "timestamp": datetime(2021, 6, 2, 11)},
                ],
                "previous_dropoff": [
                    {"event": "step one", "timestamp": datetime(2021, 6, 3, 10)},
                ],
            },
            self.team,
        )

    @parameterized.expand(
        [
            ("current_entrants", Compare.CURRENT, 1, 2),
            ("current_converted", Compare.CURRENT, 2, 1),
            ("current_dropoff", Compare.CURRENT, -2, 1),
            ("previous_entrants", Compare.PREVIOUS, 1, 3),
            ("previous_converted", Compare.PREVIOUS, 2, 2),
            ("previous_dropoff", Compare.PREVIOUS, -2, 1),
        ]
    )
    def test_period_scoping_across_step_types(
        self, _name: str, compare: Compare, funnel_step: int, expected_count: int
    ) -> None:
        self._seed_converters_and_dropoffs()

        results = get_actors(self._compare_query(), self.team, funnel_step=funnel_step, compare=compare)

        self.assertEqual(expected_count, len(results))

    def test_actor_count_matches_bar_count(self) -> None:
        self._seed_converters_and_dropoffs()
        query = self._compare_query()

        rows = FunnelsQueryRunner(query=query, team=self.team).calculate().results
        bar_count = {(row["compare_label"], row["order"]): row["count"] for row in rows}

        # The number of actors behind each bar must equal the count rendered on that bar.
        for compare in (Compare.CURRENT, Compare.PREVIOUS):
            label = compare.value
            for order, funnel_step in ((0, 1), (1, 2)):
                actors = get_actors(query, self.team, funnel_step=funnel_step, compare=compare)
                self.assertEqual(
                    bar_count[(label, order)],
                    len(actors),
                    f"{label} step {funnel_step} actor count must match the bar count",
                )

    def test_non_compare_actors_unchanged(self) -> None:
        # A funnel without compare must ignore the period field and return its single-range actors.
        self._seed_converters_and_dropoffs()
        query = FunnelsQuery(
            dateRange=DateRange(date_from="2021-06-07 00:00:00", date_to="2021-06-13 23:59:59"),
            interval="day",
            series=[EventsNode(event="step one"), EventsNode(event="step two")],
            funnelsFilter=FunnelsFilter(
                funnelVizType=FunnelVizType.STEPS,
                funnelWindowInterval=7,
                funnelWindowIntervalUnit="day",
            ),
        )

        self.assertEqual(len(get_actors(query, self.team, funnel_step=1)), 2)
        self.assertEqual(len(get_actors(query, self.team, funnel_step=2)), 1)
