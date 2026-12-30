import dataclasses

import time_machine
from posthog.test.base import (
    APIBaseTest,
    BaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    also_test_with_materialized_columns,
)

from django.utils.timezone import now

from dateutil.relativedelta import relativedelta
from parameterized import parameterized

from posthog.schema import CachedPathsQueryResponse, DashboardFilter, IntervalType, PathsFilter, PathsQuery, PathType

from posthog.hogql import ast

from posthog.models import Team

from products.product_analytics.backend.hogql_queries.paths.paths_query_runner import PathsQueryRunner


# This test file uses a batched method of event creation
# We collect all events per test into an array and batch create the events to reduce creation time
@dataclasses.dataclass
class MockEvent:
    event: str
    distinct_id: str
    team: Team
    timestamp: str
    properties: dict


class TestPaths(ClickhouseTestMixin, APIBaseTest):
    @also_test_with_materialized_columns(["$current_url", "$screen_name"], person_properties=["email"])
    def test_current_url_paths_and_logic(self):
        events = []
        _create_person(team_id=self.team.pk, distinct_ids=["fake"])
        events.extend(
            [
                _create_event(
                    properties={"$current_url": "/"},
                    distinct_id="fake",
                    event="$pageview",
                    team=self.team,
                    timestamp="2012-01-01 03:21:34",
                ),
                _create_event(
                    properties={"$current_url": "/about"},
                    distinct_id="fake",
                    event="$pageview",
                    team=self.team,
                    timestamp="2012-01-01 03:21:34",
                ),
            ]
        )

        _create_person(
            team_id=self.team.pk,
            distinct_ids=["person_1"],
            properties={"email": "test@posthog.com"},
        )
        events.append(
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:21:34",
            )
        )
        events.append(
            _create_event(
                properties={"$current_url": "/about"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:28:34",
            )
        )

        _create_person(team_id=self.team.pk, distinct_ids=["person_2a", "person_2b"])
        events.append(
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_2a",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:21:34",
            )
        )
        events.append(
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_2b",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:28:34",
            )
        )
        events.append(
            _create_event(
                properties={"$current_url": "/about"},
                distinct_id="person_2a",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:29:34",
            )
        )

        _create_person(team_id=self.team.pk, distinct_ids=["person_3"])
        events.append(
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:21:34",
            )
        )

        events.append(
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:28:34",
            )
        )

        _create_person(team_id=self.team.pk, distinct_ids=["person_4"])
        events.append(
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_4",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:21:34",
            )
        )
        events.append(
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_4",
                event="$pageview",
                team=self.team,
                timestamp="2012-01-14 03:28:34",
            )
        )

        with time_machine.travel("2012-01-15T03:21:34.000Z", tick=False):
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "pathsFilter": {},  # Not actually possible in frontend?!?
                },
                team=self.team,
            ).run()
            assert isinstance(result, CachedPathsQueryResponse)
            response = result.results

        self.assertEqual(response[0].source, "1_/", response)
        self.assertEqual(response[0].target, "2_/pricing")
        self.assertEqual(response[0].value, 2)

        self.assertEqual(response[1].source, "1_/")
        self.assertEqual(response[1].target, "2_/about")
        self.assertEqual(response[1].value, 1)

        self.assertEqual(response[2].source, "1_/pricing")
        self.assertEqual(response[2].target, "2_/")
        self.assertEqual(response[2].value, 1)

        self.assertEqual(response[3].source, "2_/pricing", response[3])
        self.assertEqual(response[3].target, "3_/about")
        self.assertEqual(response[3].value, 1)

        with time_machine.travel("2012-01-15T03:21:34.000Z", tick=False):
            date_from = now() - relativedelta(days=7)
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_from": date_from.strftime("%Y-%m-%d"),
                    },
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()

            assert hasattr(result, "results")
            self.assertEqual(len(result.results), 4)

            date_to = now()
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_to": date_to.strftime("%Y-%m-%d"),
                    },
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()

            assert isinstance(result, CachedPathsQueryResponse)
            self.assertEqual(len(result.results), 4)

            date_from = now() + relativedelta(days=7)
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_from": date_from.strftime("%Y-%m-%d"),
                    },
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()

            assert isinstance(result, CachedPathsQueryResponse)
            self.assertEqual(len(result.results), 0)

            date_to = now() - relativedelta(days=7)
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_to": date_to.strftime("%Y-%m-%d"),
                    },
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()

            assert isinstance(result, CachedPathsQueryResponse)
            self.assertEqual(len(result.results), 0)

            date_from = now() - relativedelta(days=7)
            date_to = now() + relativedelta(days=7)

            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_from": date_from.strftime("%Y-%m-%d"),
                        "date_to": date_to.strftime("%Y-%m-%d"),
                    },
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()
            assert isinstance(result, CachedPathsQueryResponse)
            self.assertEqual(len(result.results), 4)

            # Test account filter
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_from": date_from.strftime("%Y-%m-%d"),
                        "date_to": date_to.strftime("%Y-%m-%d"),
                    },
                    "filterTestAccounts": True,
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()

            assert isinstance(result, CachedPathsQueryResponse)
            self.assertEqual(len(result.results), 3)

            date_from = now() + relativedelta(days=7)
            date_to = now() - relativedelta(days=7)
            result = PathsQueryRunner(
                query={
                    "kind": "PathsQuery",
                    "dateRange": {
                        "date_from": date_from.strftime("%Y-%m-%d"),
                        "date_to": date_to.strftime("%Y-%m-%d"),
                    },
                    "pathsFilter": {},
                },
                team=self.team,
            ).run()

            assert isinstance(result, CachedPathsQueryResponse)
            self.assertEqual(len(result.results), 0)

    def test_custom_event_paths(self):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_3"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_4"])

        (
            _create_event(
                distinct_id="person_1",
                event="custom_event_1",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_1",
                event="custom_event_3",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
            ),
        )  # should be ignored,
        (
            _create_event(
                distinct_id="person_2",
                event="custom_event_1",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_2",
                event="custom_event_2",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_2",
                event="custom_event_3",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_3",
                event="custom_event_2",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_3",
                event="custom_event_1",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_4",
                event="custom_event_1",
                team=self.team,
                properties={},
            ),
        )
        (
            _create_event(
                distinct_id="person_4",
                event="custom_event_2",
                team=self.team,
                properties={},
            ),
        )

        r = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "includeEventTypes": ["custom_event"],
                },
            },
            team=self.team,
        ).run()
        assert isinstance(r, CachedPathsQueryResponse)
        response = r.results

        self.assertEqual(response[0].source, "1_custom_event_1", response)
        self.assertEqual(response[0].target, "2_custom_event_2")
        self.assertEqual(response[0].value, 2)

        self.assertEqual(response[1].source, "1_custom_event_1")
        self.assertEqual(response[1].target, "2_custom_event_3")
        self.assertEqual(response[1].value, 1)

        self.assertEqual(response[2].source, "1_custom_event_2")
        self.assertEqual(response[2].target, "2_custom_event_1")
        self.assertEqual(response[2].value, 1)

        self.assertEqual(response[3].source, "2_custom_event_2", response[3])
        self.assertEqual(response[3].target, "3_custom_event_3")
        self.assertEqual(response[3].value, 1)

    def test_custom_hogql_paths(self):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_3"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_4"])

        (
            _create_event(
                distinct_id="person_1",
                event="custom_event_1",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_1",
                event="custom_event_3",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
            ),
        )  # should be ignored,
        (
            _create_event(
                distinct_id="person_2",
                event="custom_event_1",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_2",
                event="custom_event_2",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_2",
                event="custom_event_3",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_3",
                event="custom_event_2",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_3",
                event="custom_event_1",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_4",
                event="custom_event_1",
                team=self.team,
                properties={"a": "!"},
            ),
        )
        (
            _create_event(
                distinct_id="person_4",
                event="custom_event_2",
                team=self.team,
                properties={"a": "!"},
            ),
        )

        r = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "includeEventTypes": ["hogql"],
                    "pathsHogQLExpression": "event || properties.a",
                },
            },
            team=self.team,
        ).run()
        assert isinstance(r, CachedPathsQueryResponse)
        response = r.results

        self.assertEqual(response[0].source, "1_custom_event_1!", response)
        self.assertEqual(response[0].target, "2_custom_event_2!")
        self.assertEqual(response[0].value, 2)

        self.assertEqual(response[1].source, "1_custom_event_1!")
        self.assertEqual(response[1].target, "2_custom_event_3!")
        self.assertEqual(response[1].value, 1)

        self.assertEqual(response[2].source, "1_custom_event_2!")
        self.assertEqual(response[2].target, "2_custom_event_1!")
        self.assertEqual(response[2].value, 1)

        self.assertEqual(response[3].source, "2_custom_event_2!", response[3])
        self.assertEqual(response[3].target, "3_custom_event_3!")
        self.assertEqual(response[3].value, 1)

    @parameterized.expand(
        [
            ("all_events", {}, ["1_custom_event_1"]),
            ("hogql_only", {"includeEventTypes": ["hogql"], "pathsHogQLExpression": "event"}, ["1_custom_event_1"]),
            ("flag_called_start_point", {"startPoint": "$feature_flag_called"}, []),
        ]
    )
    def test_paths_exclude_feature_flag_called(self, _name: str, paths_filter: dict, expected_sources: list[str]):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_event(distinct_id="person_1", event="custom_event_1", team=self.team, timestamp="2023-03-10 12:00:00")
        _create_event(
            distinct_id="person_1", event="$feature_flag_called", team=self.team, timestamp="2023-03-10 12:01:00"
        )
        _create_event(distinct_id="person_1", event="custom_event_2", team=self.team, timestamp="2023-03-10 12:02:00")

        r = PathsQueryRunner(
            query={"kind": "PathsQuery", "dateRange": {"date_from": "2023-03-01"}, "pathsFilter": paths_filter},
            team=self.team,
        ).run()
        assert isinstance(r, CachedPathsQueryResponse)

        assert [link.source for link in r.results] == expected_sources
        assert all(link.target == "2_custom_event_2" for link in r.results)

    def test_screen_paths(self):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2a", "person_2b"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_3"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_4"])

        (
            _create_event(
                properties={"$screen_name": "/"},
                distinct_id="person_1",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/about"},
                distinct_id="person_1",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/"},
                distinct_id="person_2b",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/pricing"},
                distinct_id="person_2a",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/about"},
                distinct_id="person_2b",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/pricing"},
                distinct_id="person_3",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/"},
                distinct_id="person_3",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/"},
                distinct_id="person_4",
                event="$screen",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$screen_name": "/pricing"},
                distinct_id="person_4",
                event="$screen",
                team=self.team,
            ),
        )

        r = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "includeEventTypes": ["$screen"],
                },
            },
            team=self.team,
        ).run()
        assert isinstance(r, CachedPathsQueryResponse)
        response = r.results

        self.assertEqual(response[0].source, "1_/", response)
        self.assertEqual(response[0].target, "2_/pricing")
        self.assertEqual(response[0].value, 2)

        self.assertEqual(response[1].source, "1_/")
        self.assertEqual(response[1].target, "2_/about")
        self.assertEqual(response[1].value, 1)

        self.assertEqual(response[2].source, "1_/pricing")
        self.assertEqual(response[2].target, "2_/")
        self.assertEqual(response[2].value, 1)

        self.assertEqual(response[3].source, "2_/pricing", response[3])
        self.assertEqual(response[3].target, "3_/about")
        self.assertEqual(response[3].value, 1)

    def test_paths_properties_filter(self):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_3"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_4"])

        (
            _create_event(
                properties={"$current_url": "/", "$browser": "Chrome"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about", "$browser": "Chrome"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/", "$browser": "Chrome"},
                distinct_id="person_2",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing", "$browser": "Chrome"},
                distinct_id="person_2",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about", "$browser": "Chrome"},
                distinct_id="person_2",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_4",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_4",
                event="$pageview",
                team=self.team,
            ),
        )

        r = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {},
                "properties": {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [
                                {
                                    "key": "$browser",
                                    "operator": "exact",
                                    "type": "event",
                                    "value": ["Chrome"],
                                }
                            ],
                        }
                    ],
                },
            },
            team=self.team,
        ).run()
        assert isinstance(r, CachedPathsQueryResponse)
        response = r.results

        self.assertEqual(response[0].source, "1_/")
        self.assertEqual(response[0].target, "2_/about")
        self.assertEqual(response[0].value, 1)

        self.assertEqual(response[1].source, "1_/")
        self.assertEqual(response[1].target, "2_/pricing")
        self.assertEqual(response[1].value, 1)

        self.assertEqual(response[2].source, "2_/pricing")
        self.assertEqual(response[2].target, "3_/about")
        self.assertEqual(response[2].value, 1)

    def test_paths_start(self):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_3"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_4"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_5a", "person_5b"])

        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_2",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing/"},
                distinct_id="person_2",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about"},
                distinct_id="person_2",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about/"},
                distinct_id="person_3",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_4",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing/"},
                distinct_id="person_4",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing"},
                distinct_id="person_5a",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about"},
                distinct_id="person_5b",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/pricing/"},
                distinct_id="person_5a",
                event="$pageview",
                team=self.team,
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/help"},
                distinct_id="person_5b",
                event="$pageview",
                team=self.team,
            ),
        )

        r = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "startPoint": "/pricing",
                },
            },
            team=self.team,
        ).run()
        assert isinstance(r, CachedPathsQueryResponse)
        response = r.results

        self.assertEqual(len(response), 5)

        self.assertTrue(
            response[0].dict().items() >= {"source": "1_/pricing", "target": "2_/about", "value": 2}.items()
        )
        self.assertTrue(response[1].dict().items() >= {"source": "1_/pricing", "target": "2_/", "value": 1}.items())
        self.assertTrue(response[2].dict().items() >= {"source": "2_/", "target": "3_/about", "value": 1}.items())
        self.assertTrue(
            response[3].dict().items() >= {"source": "2_/about", "target": "3_/pricing", "value": 1}.items()
        )
        self.assertTrue(response[4].dict().items() >= {"source": "3_/pricing", "target": "4_/help", "value": 1}.items())

        # ensure trailing slashes make no difference
        result = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "startPoint": "/pricing/",
                },
            },
            team=self.team,
        ).run()

        assert isinstance(result, CachedPathsQueryResponse)
        response = result.results

        self.assertEqual(len(response), 5)

        self.assertTrue(
            response[0].dict().items() >= {"source": "1_/pricing", "target": "2_/about", "value": 2}.items()
        )
        self.assertTrue(response[1].dict().items() >= {"source": "1_/pricing", "target": "2_/", "value": 1}.items())
        self.assertTrue(response[2].dict().items() >= {"source": "2_/", "target": "3_/about", "value": 1}.items())
        self.assertTrue(
            response[3].dict().items() >= {"source": "2_/about", "target": "3_/pricing", "value": 1}.items()
        )
        self.assertTrue(response[4].dict().items() >= {"source": "3_/pricing", "target": "4_/help", "value": 1}.items())

        result = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "startPoint": "/",
                },
            },
            team=self.team,
        ).run()

        assert isinstance(result, CachedPathsQueryResponse)
        response = result.results

        self.assertEqual(len(response), 3)

        self.assertTrue(response[0].dict().items() >= {"source": "1_/", "target": "2_/about", "value": 2}.items())
        self.assertTrue(response[1].dict().items() >= {"source": "1_/", "target": "2_/pricing", "value": 2}.items())
        self.assertTrue(
            response[2].dict().items() >= {"source": "2_/pricing", "target": "3_/about", "value": 1}.items()
        )

    @parameterized.expand(
        [
            ("both", "/pricing/", "/checkout/"),
            ("start_only", "/pricing/", "/checkout"),
            ("end_only", "/pricing", "/checkout/"),
        ]
    )
    def test_paths_start_and_end_trailing_slashes(self, _name: str, start_point: str, end_point: str) -> None:
        # `construct_event_hogql` strips trailing slashes from `$current_url`
        # before paths runs its `indexOf` checks. The runner must apply the same
        # normalization to `startPoint`/`endPoint` — otherwise a filter like
        # `/pricing/` silently returns zero results even though `/pricing` would.
        # Each endpoint goes through its own strip, so a trailing slash on only
        # one side is a distinct code path worth asserting.
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])

        for distinct_id in ("person_1", "person_2"):
            for url in ("/pricing/", "/about", "/checkout/"):
                _create_event(
                    properties={"$current_url": url},
                    distinct_id=distinct_id,
                    event="$pageview",
                    team=self.team,
                )

        baseline = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "startPoint": "/pricing",
                    "endPoint": "/checkout",
                },
            },
            team=self.team,
        ).run()
        assert isinstance(baseline, CachedPathsQueryResponse)
        self.assertGreater(len(baseline.results), 0)

        with_trailing_slashes = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "startPoint": start_point,
                    "endPoint": end_point,
                },
            },
            team=self.team,
        ).run()
        assert isinstance(with_trailing_slashes, CachedPathsQueryResponse)

        self.assertEqual(with_trailing_slashes.results, baseline.results)

    @parameterized.expand(
        [
            ("plain_target", "/products", "/products"),
            ("target_with_query_string", "/products", "/products/?color=blue"),
            ("hash_routed_target", "/#/products", "/#/products?color=blue"),
        ]
    )
    def test_paths_strip_query_string(self, _name: str, base_url: str, start_point: str) -> None:
        # Query strings must be cut before the trailing slash strip, so that
        # `/products/?color=red` merges with `/products` and not only with `/products/`.
        # The start point gets the same treatment, because the selector offers raw URLs.
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])

        for distinct_id, start_url in (
            ("person_1", f"{base_url}/?color=red"),
            ("person_2", f"{base_url}?sort=price"),
        ):
            for url in (start_url, "/checkout"):
                _create_event(
                    properties={"$current_url": url},
                    distinct_id=distinct_id,
                    event="$pageview",
                    team=self.team,
                )

        separate = PathsQueryRunner(
            query={"kind": "PathsQuery", "pathsFilter": {"startPoint": start_point}},
            team=self.team,
        ).run()
        assert isinstance(separate, CachedPathsQueryResponse)
        self.assertEqual(separate.results, [])

        merged = PathsQueryRunner(
            query={"kind": "PathsQuery", "pathsFilter": {"startPoint": start_point, "stripQueryString": True}},
            team=self.team,
        ).run()
        assert isinstance(merged, CachedPathsQueryResponse)
        self.assertEqual(len(merged.results), 1)
        self.assertTrue(
            merged.results[0].dict().items() >= {"source": f"1_{base_url}", "target": "2_/checkout", "value": 2}.items()
        )

    def test_paths_strip_query_string_excludes_events(self) -> None:
        # Exclusions come from the same picker as the start point, so they need the same cut.
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_person(team_id=self.team.pk, distinct_ids=["person_2"])

        for distinct_id in ("person_1", "person_2"):
            for url in ("/products?color=red", "/spam?ref=ad", "/checkout"):
                _create_event(
                    properties={"$current_url": url},
                    distinct_id=distinct_id,
                    event="$pageview",
                    team=self.team,
                )

        response = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {
                    "includeEventTypes": ["$pageview"],
                    "stripQueryString": True,
                    "excludeEvents": ["/spam?ref=ad"],
                },
            },
            team=self.team,
        ).run()
        assert isinstance(response, CachedPathsQueryResponse)
        self.assertEqual(len(response.results), 1)
        self.assertTrue(
            response.results[0].dict().items() >= {"source": "1_/products", "target": "2_/checkout", "value": 2}.items()
        )

    def test_paths_in_window(self):
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])

        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
                timestamp="2020-04-14 03:25:34",
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
                timestamp="2020-04-14 03:30:34",
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
                timestamp="2020-04-15 03:25:34",
            ),
        )
        (
            _create_event(
                properties={"$current_url": "/about"},
                distinct_id="person_1",
                event="$pageview",
                team=self.team,
                timestamp="2020-04-15 03:30:34",
            ),
        )

        date_from = "2020-04-13"
        result = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "dateRange": {
                    "date_from": date_from,
                },
                "pathsFilter": {},
            },
            team=self.team,
        ).run()

        assert isinstance(result, CachedPathsQueryResponse)
        response = result.results

        self.assertEqual(response[0].source, "1_/")
        self.assertEqual(response[0].target, "2_/about")
        self.assertEqual(response[0].value, 2)

    @time_machine.travel("2012-01-15T03:21:34.000Z", tick=False)
    def test_path_replacements_none_does_not_apply_team_cleaning(self):
        """pathReplacements=None (omitted) should not apply team cleaning — the frontend sets True explicitly."""
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_event(
            properties={"$current_url": "/merchant/123/dashboard"},
            distinct_id="person_1",
            event="$pageview",
            team=self.team,
            timestamp="2012-01-14 03:21:34",
        )
        _create_event(
            properties={"$current_url": "/merchant/456/dashboard"},
            distinct_id="person_1",
            event="$pageview",
            team=self.team,
            timestamp="2012-01-14 03:22:34",
        )

        self.team.path_cleaning_filters = [{"alias": "/merchant/:id/dashboard", "regex": "/merchant/\\d+/dashboard"}]
        self.team.save()

        # pathReplacements omitted (None) — team cleaning should NOT apply
        result = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {},
            },
            team=self.team,
        ).run()
        assert isinstance(result, CachedPathsQueryResponse)
        sources_and_targets = [r.source + r.target for r in result.results]
        combined = " ".join(sources_and_targets)
        assert "123" in combined or "456" in combined

    @time_machine.travel("2012-01-15T03:21:34.000Z", tick=False)
    def test_path_replacements_false_skips_team_cleaning(self):
        """pathReplacements=False should not apply team path cleaning filters."""
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_event(
            properties={"$current_url": "/merchant/123/dashboard"},
            distinct_id="person_1",
            event="$pageview",
            team=self.team,
            timestamp="2012-01-14 03:21:34",
        )
        _create_event(
            properties={"$current_url": "/merchant/456/dashboard"},
            distinct_id="person_1",
            event="$pageview",
            team=self.team,
            timestamp="2012-01-14 03:22:34",
        )

        self.team.path_cleaning_filters = [{"alias": "/merchant/:id/dashboard", "regex": "/merchant/\\d+/dashboard"}]
        self.team.save()

        # pathReplacements explicitly False — team cleaning should NOT apply
        result = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {"pathReplacements": False},
            },
            team=self.team,
        ).run()
        assert isinstance(result, CachedPathsQueryResponse)
        # URLs should remain uncleaned — distinct merchant IDs visible
        sources_and_targets = [r.source + r.target for r in result.results]
        combined = " ".join(sources_and_targets)
        assert "123" in combined or "456" in combined

    @time_machine.travel("2012-01-15T03:21:34.000Z", tick=False)
    def test_path_replacements_apply_capture_group_backreference_alias(self):
        """A team cleaning alias can reuse regex capture groups via re2 `\\1` syntax. The paths runner
        builds its own replaceRegexpAll chain, so this guards backreference substitution on that path
        separately from web analytics — a regression treating the alias as a literal would fail here."""
        _create_person(team_id=self.team.pk, distinct_ids=["person_1"])
        _create_event(
            properties={"$current_url": "/merchant/123/dashboard"},
            distinct_id="person_1",
            event="$pageview",
            team=self.team,
            timestamp="2012-01-14 03:21:34",
        )
        _create_event(
            properties={"$current_url": "/merchant/123/orders"},
            distinct_id="person_1",
            event="$pageview",
            team=self.team,
            timestamp="2012-01-14 03:22:34",
        )

        self.team.path_cleaning_filters = [{"alias": "/m/\\1/\\2", "regex": "/merchant/(\\d+)/(\\w+)"}]
        self.team.save()

        result = PathsQueryRunner(
            query={
                "kind": "PathsQuery",
                "pathsFilter": {"pathReplacements": True},
            },
            team=self.team,
        ).run()
        assert isinstance(result, CachedPathsQueryResponse)
        combined = " ".join(r.source + r.target for r in result.results)
        assert "/m/123/dashboard" in combined
        assert "/m/123/orders" in combined
        # The capture groups were substituted, not passed through literally.
        assert "\\1" not in combined


class TestPathsDashboardFilters(BaseTest):
    def _runner(self) -> PathsQueryRunner:
        return PathsQueryRunner(query=PathsQuery(pathsFilter=PathsFilter()), team=self.team)

    def test_interval_override_silently_skipped_for_non_interval_query(self) -> None:
        runner = self._runner()

        runner.apply_dashboard_filters(DashboardFilter(interval=IntervalType.WEEK))

        assert not hasattr(runner.query, "interval")

    @parameterized.expand(
        [
            ("override_forces_on", None, True, True),
            ("override_forces_off", True, False, False),
            ("absent_override_leaves_query_untouched", True, None, True),
        ]
    )
    def test_dashboard_test_accounts_override(
        self, _name: str, initial: bool | None, dashboard_filter: bool | None, expected: bool
    ) -> None:
        runner = self._runner()
        if initial is not None:
            runner.query.filterTestAccounts = initial

        runner.apply_dashboard_filters(DashboardFilter(filterTestAccounts=dashboard_filter))

        assert runner.query.filterTestAccounts is expected

    @parameterized.expand(
        [
            ("custom_only", [PathType.CUSTOM_EVENT]),
            ("custom_with_pageview", [PathType.FIELD_PAGEVIEW, PathType.CUSTOM_EVENT]),
        ]
    )
    def test_custom_event_paths_include_feature_flag_view_and_interaction_events(
        self, _name: str, include_event_types: list[PathType]
    ) -> None:
        runner = PathsQueryRunner(
            query=PathsQuery(pathsFilter=PathsFilter(includeEventTypes=include_event_types)),
            team=self.team,
        )

        conditions = runner._get_event_query()
        assert len(conditions) == 1
        outer = conditions[0]
        assert isinstance(outer, ast.And)
        event_filter = outer.exprs[0]
        assert isinstance(event_filter, ast.Or)
        constants = {
            expr.right.value
            for expr in event_filter.exprs
            if isinstance(expr, ast.CompareOperation) and isinstance(expr.right, ast.Constant)
        }
        assert {"$feature_view", "$feature_interaction"} <= constants
        assert any(
            isinstance(expr, ast.Not) and isinstance(expr.expr, ast.Call) and expr.expr.name == "startsWith"
            for expr in event_filter.exprs
        )
