from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    _create_event,
    _create_person,
    flush_persons_and_events,
    snapshot_clickhouse_queries,
)

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.schema import CachedEventTaxonomyQueryResponse, EventTaxonomyItem, EventTaxonomyQuery

from posthog.hogql.context import HogQLContext
from posthog.hogql.printer import prepare_and_print_ast

from posthog.hogql_queries.ai.event_taxonomy_query_runner import EventTaxonomyQueryRunner, _sampled_taxonomy

from products.actions.backend.facade.testing import create_action
from products.event_definitions.backend.models import PropertyDefinition
from products.event_definitions.backend.models.property_definition import PropertyType


class TestSampledTaxonomyValues(SimpleTestCase):
    @parameterized.expand(
        [
            ("string", '"Chrome"', ["Chrome"]),
            ("integer", "10", ["10"]),
            ("float with a zero fraction", "2.0", ["2"]),
            ("small float", "1.5e-7", ["1.5e-7"]),
            ("large float", "1e21", ["1e21"]),
            ("boolean", "true", ["true"]),
            ("object", '{"plan": "pro", "seats": 3.0, "path": "a/b"}', ['{"plan":"pro","seats":3,"path":"a/b"}']),
            ("array", '[1, "a\\u2028b", null]', ['[1,"a\\u2028b",null]']),
            ("integer beyond 64 bits in an array", "[18446744073709551616, 1]", ['["18446744073709551616",1]']),
            ("lone surrogate escape", '"Hello \\ud83d"', None),
            ("null", "null", None),
            ("empty string", '""', None),
        ]
    )
    def test_values_are_the_text_clickhouse_returns(
        self, _name: str, value: str, sample_values: list[str] | None
    ) -> None:
        taxonomy = _sampled_taxonomy([(f'{{"prop": {value}}}', datetime(2026, 1, 1, tzinfo=UTC))], 5)

        expected = (
            [EventTaxonomyItem(property="prop", sample_values=sample_values, sample_count=1)] if sample_values else []
        )
        self.assertEqual(taxonomy, expected)


@override_settings(IN_UNIT_TESTING=True)
class TestEventTaxonomyQueryRunner(ClickhouseTestMixin, APIBaseTest):
    @override_settings(CLICKHOUSE_HOGQL_USE_NEW_EVENTS_SCHEMA=True)
    def test_targeted_properties_read_individual_json_subcolumns(self):
        runner = EventTaxonomyQueryRunner(
            team=self.team,
            query=EventTaxonomyQuery(event="event1", properties=["$host", "custom_property"]),
        )

        sql, _ = prepare_and_print_ast(
            runner.to_query(),
            HogQLContext(team_id=self.team.pk, enable_select_queries=True, use_new_events_schema=True),
            "clickhouse",
        )

        self.assertIn("events.properties.`$host`", sql)
        self.assertIn("events.properties.custom_property", sql)
        self.assertNotIn("JSONExtractKeysAndValuesRaw", sql)

    @snapshot_clickhouse_queries
    def test_event_taxonomy_query_runner(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Chrome", "$country": "US"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Safari", "$country": "UK"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Firefox", "$country": "US"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Mobile Safari", "$country": "UK"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Netscape", "$country": "US"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Mobile Chrome", "$country": "UK"},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual(len(response.results), 2)
        self.assertEqual(response.results[0].property, "$browser")
        self.assertEqual(
            response.results[0].sample_values,
            [
                "Mobile Chrome",
                "Netscape",
                "Mobile Safari",
                "Firefox",
                "Safari",
            ],
        )
        self.assertEqual(response.results[0].sample_count, 6)
        self.assertEqual(response.results[1].property, "$country")
        self.assertEqual(response.results[1].sample_values, ["UK", "US"])
        self.assertEqual(response.results[1].sample_count, 2)

    def test_event_taxonomy_query_filters_by_event(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Chrome", "$country": "US"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Chrome", "$country": "UK"},
            team=self.team,
        )
        _create_event(
            event="event2",
            distinct_id="person1",
            properties={"$browser": "Safari", "$country": "UK"},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual(len(response.results), 2)
        self.assertEqual(response.results[0].property, "$country")
        self.assertEqual(response.results[0].sample_values, ["UK", "US"])
        self.assertEqual(response.results[0].sample_count, 2)
        self.assertEqual(response.results[1].property, "$browser")
        self.assertEqual(response.results[1].sample_values, ["Chrome"])
        self.assertEqual(response.results[1].sample_count, 1)

    def test_event_taxonomy_query_excludes_properties(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser__name": "Chrome", "$country": "US"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$set": "data", "$set_once": "data"},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "$country")
        self.assertEqual(response.results[0].sample_values, ["US"])
        self.assertEqual(response.results[0].sample_count, 1)

    def test_event_taxonomy_includes_properties_from_multiple_persons(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_person(
            distinct_ids=["person2"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$browser": "Chrome", "$country": "US"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person2",
            properties={"$browser": "Chrome", "$screen": "1024x768"},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        results = sorted(response.results, key=lambda x: x.property)
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0].property, "$browser")
        self.assertEqual(results[0].sample_values, ["Chrome"])
        self.assertEqual(results[0].sample_count, 1)
        self.assertEqual(results[1].property, "$country")
        self.assertEqual(results[1].sample_values, ["US"])
        self.assertEqual(results[1].sample_count, 1)
        self.assertEqual(results[2].property, "$screen")
        self.assertEqual(results[2].sample_values, ["1024x768"])
        self.assertEqual(results[2].sample_count, 1)

    def test_caching(self):
        now = timezone.now()

        with time_machine.travel(now, tick=False):
            _create_person(
                distinct_ids=["person1"],
                properties={"email": "person1@example.com"},
                team=self.team,
            )
            _create_event(
                event="event1",
                distinct_id="person1",
                team=self.team,
            )

            runner = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1"))
            response = runner.run()

            assert isinstance(response, CachedEventTaxonomyQueryResponse)
            self.assertEqual(len(response.results), 0)

            key = response.cache_key
            _create_event(
                event="event1",
                distinct_id="person1",
                properties={"$browser": "Chrome"},
                team=self.team,
            )
            flush_persons_and_events()

            runner = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1"))
            response = runner.run()

            assert isinstance(response, CachedEventTaxonomyQueryResponse)
            self.assertEqual(response.cache_key, key)
            self.assertEqual(len(response.results), 0)

        with time_machine.travel(now + timedelta(minutes=59), tick=False):
            runner = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1"))
            response = runner.run()

            assert isinstance(response, CachedEventTaxonomyQueryResponse)
            self.assertEqual(len(response.results), 0)

        with time_machine.travel(now + timedelta(minutes=61), tick=False):
            runner = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1"))
            response = runner.run()

            assert isinstance(response, CachedEventTaxonomyQueryResponse)
            self.assertEqual(len(response.results), 1)

    def test_limit(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )

        for i in range(100):
            _create_event(
                event="event1",
                distinct_id="person1",
                properties={
                    f"prop_{i + 10}": "value",
                    f"prop_{i + 100}": "value",
                    f"prop_{i + 1000}": "value",
                    f"prop_{i + 10000}": "value",
                    f"prop_{i + 100000}": "value",
                    f"prop_{i + 1000000}": "value",
                },
                team=self.team,
            )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual(len(response.results), 500)
        self.assertTrue(response.hasMore)

    def test_samples_the_newest_100_events_of_the_event(self):
        now = timezone.now()
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"outside_sample": "value"},
            timestamp=now - timedelta(minutes=101),
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"oldest_in_sample": "value"},
            timestamp=now - timedelta(minutes=100),
            team=self.team,
        )
        for minutes_ago in range(1, 100):
            _create_event(
                event="event1",
                distinct_id="person1",
                properties={"in_sample": "value"},
                timestamp=now - timedelta(minutes=minutes_ago),
                team=self.team,
            )
        for _ in range(5):
            _create_event(
                event="event2",
                distinct_id="person1",
                properties={"other_event": "value"},
                timestamp=now,
                team=self.team,
            )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual({item.property for item in response.results}, {"in_sample", "oldest_in_sample"})

    def test_property_taxonomy_returns_unique_values_for_specified_property(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_person(
            distinct_ids=["person2"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )

        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$host": "us.posthog.com"},
            team=self.team,
        )

        for _ in range(10):
            _create_event(
                event="event1",
                distinct_id="person1",
                properties={"$host": "posthog.com"},
                team=self.team,
            )

        for _ in range(3):
            _create_event(
                event="event1",
                distinct_id="person2",
                properties={"$host": "eu.posthog.com"},
                team=self.team,
            )

        response = EventTaxonomyQueryRunner(
            team=self.team, query=EventTaxonomyQuery(event="event1", properties=["$host"])
        ).calculate()
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "$host")
        self.assertEqual(response.results[0].sample_values, ["posthog.com", "eu.posthog.com", "us.posthog.com"])
        self.assertEqual(response.results[0].sample_count, 3)

    def test_property_taxonomy_filters_events_by_event_name(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_person(
            distinct_ids=["person2"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )

        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$host": "us.posthog.com", "$browser": "Chrome"},
            team=self.team,
        )

        for _ in range(10):
            _create_event(
                event="event2",
                distinct_id="person1",
                properties={"$host": "posthog.com", "prop": 10},
                team=self.team,
            )

        for _ in range(3):
            _create_event(
                event="event1",
                distinct_id="person2",
                team=self.team,
            )

        response = EventTaxonomyQueryRunner(
            team=self.team, query=EventTaxonomyQuery(event="event1", properties=["$host"])
        ).calculate()
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "$host")
        self.assertEqual(response.results[0].sample_values, ["us.posthog.com"])
        self.assertEqual(response.results[0].sample_count, 1)

    def test_property_taxonomy_handles_multiple_properties_in_query(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_person(
            distinct_ids=["person2"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )

        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$host": "us.posthog.com", "$browser": "Chrome"},
            team=self.team,
        )

        for _ in range(5):
            _create_event(
                event="event1",
                distinct_id="person1",
                properties={"$host": "posthog.com", "prop": 10},
                team=self.team,
            )

        for _ in range(3):
            _create_event(
                event="event1",
                distinct_id="person2",
                team=self.team,
            )

        response = EventTaxonomyQueryRunner(
            team=self.team, query=EventTaxonomyQuery(event="event1", properties=["$host", "prop"])
        ).calculate()
        self.assertEqual(len(response.results), 2)
        self.assertEqual(response.results[0].property, "$host")
        self.assertEqual(response.results[0].sample_values, ["posthog.com", "us.posthog.com"])
        self.assertEqual(response.results[0].sample_count, 2)
        self.assertEqual(response.results[1].property, "prop")
        self.assertEqual(response.results[1].sample_values, ["10"])
        self.assertEqual(response.results[1].sample_count, 1)

    def test_property_taxonomy_includes_events_with_partial_property_matches(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$host": "us.posthog.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person2",
            properties={"prop": 10},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(
            team=self.team, query=EventTaxonomyQuery(event="event1", properties=["$host", "prop"])
        ).calculate()
        self.assertEqual(len(response.results), 2)
        self.assertEqual(response.results[0].property, "$host")
        self.assertEqual(response.results[0].sample_values, ["us.posthog.com"])
        self.assertEqual(response.results[0].sample_count, 1)
        self.assertEqual(response.results[1].property, "prop")
        self.assertEqual(response.results[1].sample_values, ["10"])
        self.assertEqual(response.results[1].sample_count, 1)

    def test_query_count(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"prop": "1"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person2",
            properties={"prop": "2"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person2",
            properties={"prop": "3"},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(
            team=self.team, query=EventTaxonomyQuery(event="event1", properties=["prop"], maxPropertyValues=1)
        ).calculate()
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "prop")
        self.assertEqual(response.results[0].sample_count, 3)
        self.assertEqual(len(response.results[0].sample_values), 1)

    def test_feature_flags_properties_are_omitted(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"$feature/ai": "1"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person2",
            properties={"prop": "2"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person2",
            properties={
                "prop": "3",
                "$feature/dashboard": "0",
                "$feature_flags": {"another_flag": "true"},
                "$active_feature_flags": ["another_flag"],
            },
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "prop")
        self.assertEqual(response.results[0].sample_count, 2)

    def test_dynamic_property_patterns_are_omitted(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={
                "$feature_enrollment/beta-flag": "true",
                "$feature_interaction/new-dashboard": "true",
                "$product_tour_dismissed/tour123": "true",
                "$product_tour_shown/tour123": "true",
                "$product_tour_completed/tour456": "true",
                "survey_dismissed/abc": "true",
                "survey_responded/abc": "true",
                "visible_prop": "value",
            },
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(event="event1")).calculate()
        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "visible_prop")

    @snapshot_clickhouse_queries
    def test_retrieves_action_properties(self):
        action = create_action(
            team=self.team,
            name="action1",
            steps_json=[{"event": "$pageview"}],
        )
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="$pageview",
            distinct_id="person1",
            properties={"ai": "true"},
            team=self.team,
        )
        _create_event(
            event="$pageview",
            distinct_id="person1",
            properties={"dashboard": "true"},
            team=self.team,
        )
        _create_event(
            event="event",
            distinct_id="person1",
            properties={"prop": "3", "$feature/dashboard": "0", "$feature_flags": {"another_flag": "true"}},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(team=self.team, query=EventTaxonomyQuery(actionId=action.id)).calculate()
        self.assertEqual(len(response.results), 2)
        self.assertListEqual([item.property for item in response.results], ["ai", "dashboard"])

    @snapshot_clickhouse_queries
    def test_property_taxonomy_handles_numeric_property_values(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )

        # Create numeric property definition
        PropertyDefinition.objects.create(
            project=self.team.project,
            team=self.team,
            name="zero_duration_recording_count_in_period",
            type=PropertyDefinition.Type.EVENT,
            property_type=PropertyType.Numeric,
        )

        # Numeric property value event
        _create_event(
            event="organization usage report",
            distinct_id="person1",
            properties={"organization_id": "org123", "zero_duration_recording_count_in_period": 0},
            team=self.team,
        )
        _create_event(
            event="organization usage report",
            distinct_id="person1",
            properties={"organization_id": "org456", "zero_duration_recording_count_in_period": 10},
            team=self.team,
        )
        _create_event(
            event="organization usage report",
            distinct_id="person1",
            properties={"organization_id": "org789", "zero_duration_recording_count_in_period": 100},
            team=self.team,
        )
        # Empty string value for numeric property event
        _create_event(
            event="organization usage report",
            distinct_id="person1",
            properties={"organization_id": "org000", "zero_duration_recording_count_in_period": ""},
            team=self.team,
        )
        # Missing numeric property event
        _create_event(
            event="organization usage report",
            distinct_id="person1",
            properties={"organization_id": "org999"},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(
            team=self.team,
            query=EventTaxonomyQuery(
                event="organization usage report", properties=["zero_duration_recording_count_in_period"]
            ),
        ).calculate()

        self.assertEqual(len(response.results), 1)
        self.assertEqual(response.results[0].property, "zero_duration_recording_count_in_period")
        self.assertEqual(response.results[0].sample_count, 3)
        self.assertIn("0", response.results[0].sample_values)
        self.assertIn("10", response.results[0].sample_values)
        self.assertIn("100", response.results[0].sample_values)
        self.assertNotIn('""', response.results[0].sample_values)

    def test_property_taxonomy_handles_empty_string_values(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )

        # Empty string value for numeric property event
        _create_event(
            event="organization usage report",
            distinct_id="person1",
            properties={"organization_id": "org000", "zero_duration_recording_count_in_period": ""},
            team=self.team,
        )

        response = EventTaxonomyQueryRunner(
            team=self.team,
            query=EventTaxonomyQuery(
                event="organization usage report", properties=["zero_duration_recording_count_in_period"]
            ),
        ).calculate()

        self.assertEqual(len(response.results), 0)

    def test_pagination_with_limit_and_offset(self):
        _create_person(
            distinct_ids=["person1"],
            properties={"email": "person1@example.com"},
            team=self.team,
        )
        _create_event(
            event="event1",
            distinct_id="person1",
            properties={"prop_a": "1", "prop_b": "2", "prop_c": "3"},
            team=self.team,
        )

        # First page
        response = EventTaxonomyQueryRunner(
            team=self.team,
            query=EventTaxonomyQuery(event="event1", properties=["prop_a", "prop_b", "prop_c"], limit=2, offset=0),
        ).calculate()

        self.assertEqual(len(response.results), 2)
        self.assertTrue(response.hasMore)
        self.assertEqual(response.limit, 2)
        self.assertEqual(response.offset, 0)

        # Second page
        response = EventTaxonomyQueryRunner(
            team=self.team,
            query=EventTaxonomyQuery(event="event1", properties=["prop_a", "prop_b", "prop_c"], limit=2, offset=2),
        ).calculate()

        self.assertEqual(len(response.results), 1)
        self.assertFalse(response.hasMore)
        self.assertEqual(response.limit, 2)
        self.assertEqual(response.offset, 2)
