import json
import functools
from datetime import timedelta
from typing import Optional, cast
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import (
    APIBaseTest,
    ClickhouseTestMixin,
    QueryMatchingTest,
    _create_event,
    _create_person,
    also_test_with_materialized_columns,
    flush_persons_and_events,
    override_settings,
    snapshot_clickhouse_queries,
    snapshot_postgres_queries_context,
)
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from clickhouse_driver.errors import ServerException
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.api.person import PersonLimitOffsetPagination, tag_client_query_id
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import get_query_tag_value, reset_query_tags
from posthog.constants import AvailableFeature
from posthog.hogql_queries.serialized_actors import get_serialized_people
from posthog.models import Organization, Person, Team
from posthog.models.async_deletion import AsyncDeletion, DeletionType
from posthog.models.person.bulk_delete import PersonDeletionFailure, PersonDeletionStep, PersonProfileDeletionResult
from posthog.models.person.missing_person import uuidFromDistinctId
from posthog.models.person.util import (
    create_person as create_person_in_ch,
    create_person_distinct_id,
    get_person_by_distinct_id,
    get_person_by_id,
    get_person_by_uuid,
)
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.team.team_revenue_analytics_config import TeamRevenueAnalyticsConfig
from posthog.personhog_client.fake_client import fake_personhog_client, get_active_fake
from posthog.test.persons import add_distinct_id, create_person, delete_person

from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.property_access_control import PropertyAccessLevel
from products.cohorts.backend.models.cohort import Cohort
from products.event_definitions.backend.models import PropertyDefinition


class TestPerson(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def test_legacy_get_person_by_id(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["distinct_id"],
            properties={"email": "someone@gmail.com"},
            immediate=True,
        )
        flush_persons_and_events()

        # with self.assertNumQueries(7):
        response = self.client.get(f"/api/person/{person.pk}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], person.pk)

    @also_test_with_materialized_columns(event_properties=["email"], person_properties=["email", "name"])
    @snapshot_clickhouse_queries
    def test_search(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id"],
            properties={"email": "someone@gmail.com"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id_2"],
            properties={"email": "another@gmail.com", "name": "james"},
        )
        _create_person(team=self.team, distinct_ids=["distinct_id_3"], properties={"name": "jane"})

        flush_persons_and_events()
        response = self.client.get("/api/person/?search=another@gm")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([result.get("matched_fields") for result in response.json()["results"]], [None])

        response = self.client.get("/api/person/?search=distinct_id_3&include_matched_fields=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([result["matched_fields"] for result in response.json()["results"]], [["distinct_id"]])

    @staticmethod
    def _persons_list_slo_events(capture: mock.MagicMock) -> list[dict]:
        return [
            call.kwargs["properties"]
            for call in capture.call_args_list
            if call.kwargs["event"] == "slo_operation_completed"
            and call.kwargs["properties"]["operation"] == "persons_list"
        ]

    @parameterized.expand(
        [
            ("partial search", "?search=another@gm", True, False, "clickhouse", "person"),
            ("no search", "", False, False, "clickhouse", "person"),
            ("exact identifier", "?search=someone@gmail.com", True, False, "exact_identifier", None),
            (
                "exact identifier and email property",
                "?search=someone@gmail.com&include_matched_fields=true",
                True,
                False,
                "exact_identifier_and_email",
                "person",
            ),
            ("client query id", "?search=another@gm&client_query_id=abc-123", True, True, "clickhouse", "person"),
        ]
    )
    def test_person_list_emits_slo_event(
        self,
        _name: str,
        query: str,
        expected_has_search: bool,
        expected_has_client_query_id: bool,
        expected_answered_by: str,
        expected_actor_type: Optional[str],
    ) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["someone@gmail.com"],
            properties={"email": "another@gmail.com"},
            immediate=True,
        )
        flush_persons_and_events()

        with mock.patch("posthog.slo.events.posthoganalytics.capture") as capture:
            response = self.client.get(f"/api/person/{query}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        completed = self._persons_list_slo_events(capture)
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["has_search"], expected_has_search)
        self.assertEqual(completed[0]["has_client_query_id"], expected_has_client_query_id)
        self.assertEqual(completed[0]["answered_by"], expected_answered_by)
        self.assertEqual(completed[0]["outcome"], "success")
        self.assertEqual(completed[0]["result_count"], 1)
        self.assertGreater(completed[0]["duration_ms"], 0)
        # Only the ClickHouse path runs the actors query runner, which is what tags the actor type.
        self.assertEqual(completed[0].get("actor_type"), expected_actor_type)

    def test_cancelled_search_is_marked_on_the_slo_event(self) -> None:
        with (
            mock.patch(
                "posthog.hogql_queries.actors_query_runner.ActorsQueryRunner.calculate",
                side_effect=ServerException("Query was cancelled", code=394),
            ),
            mock.patch("posthog.slo.events.posthoganalytics.capture") as capture,
        ):
            response = self.client.get("/api/person/?search=someone&client_query_id=abc-123")
        self.assertEqual(response.status_code, 499)

        completed = self._persons_list_slo_events(capture)
        self.assertEqual(len(completed), 1)
        self.assertTrue(completed[0]["cancelled"])
        # Returning is not an error, so the operation still reports success. `cancelled` is what
        # keeps an abandoned search from reading as a fast one in the latency percentiles.
        self.assertEqual(completed[0]["outcome"], "success")

    @parameterized.expand(
        [
            ("accepts a uuid", "5d92fb51-5088-45e8-91b2-843aef3d69bd", status.HTTP_200_OK),
            ("rejects an over long id", "a" * 129, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_search_with_client_query_id(self, _name: str, client_query_id: str, expected_status: int) -> None:
        response = self.client.get(f"/api/person/?search=someone&client_query_id={client_query_id}")
        self.assertEqual(response.status_code, expected_status)

    @parameterized.expand(
        [
            ("actors query", "posthog.hogql_queries.actors_query_runner.ActorsQueryRunner.calculate", ""),
            ("total count query", "posthog.hogql.query.execute_hogql_query", "&include_total=true"),
        ]
    )
    def test_search_answers_499_when_the_query_was_cancelled(
        self, _name: str, patch_target: str, extra_params: str
    ) -> None:
        with mock.patch(patch_target, side_effect=ServerException("Query was cancelled", code=394)):
            response = self.client.get(f"/api/person/?search=someone{extra_params}")
        self.assertEqual(response.status_code, 499)

    @parameterized.expand(
        [
            ("partial term", "?search=someone", status.HTTP_500_INTERNAL_SERVER_ERROR, None, None),
            (
                "email hit",
                "?search=someone@gmail.com&include_matched_fields=true",
                status.HTTP_200_OK,
                "exact_identifier_and_email",
                ["distinct_id", "email"],
            ),
            (
                "email hit past the first page",
                "?search=someone@gmail.com&offset=1&include_matched_fields=true",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                None,
                None,
            ),
        ]
    )
    def test_search_on_a_query_error_that_is_not_a_cancellation(
        self,
        _name: str,
        query: str,
        expected_status: int,
        expected_answered_by: Optional[str],
        expected_matched_fields: Optional[list[str]],
    ) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["someone@gmail.com"],
            properties={"email": "someone@gmail.com"},
            immediate=True,
        )
        # Below `calculate`, so the runner's own SLO tags still apply.
        with (
            mock.patch(
                "posthog.hogql_queries.paginators.execute_hogql_query",
                side_effect=ServerException("Boom", code=999),
            ),
            mock.patch("posthog.slo.events.posthoganalytics.capture") as capture,
        ):
            response = self.client.get(f"/api/person/{query}")
        self.assertEqual(response.status_code, expected_status)
        if expected_matched_fields is not None:
            self.assertEqual(
                [result["matched_fields"] for result in response.json()["results"]], [expected_matched_fields]
            )

        completed = self._persons_list_slo_events(capture)
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["outcome"], "failure")
        self.assertTrue(completed[0]["has_search"])
        self.assertEqual(completed[0].get("answered_by"), expected_answered_by)

    @also_test_with_materialized_columns(event_properties=["email"], person_properties=["email"])
    @snapshot_clickhouse_queries
    def test_search_person_id(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["distinct_id"],
            properties={"email": "someone@gmail.com"},
        )
        flush_persons_and_events()
        response = self.client.get(f"/api/person/?search={person.uuid}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)

    def test_search_by_exact_identifier_skips_clickhouse(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["someone@gmail.com"],
            properties={"email": "someone@gmail.com"},
            immediate=True,
        )
        anonymous_distinct_id = "0198f3c1-6c2a-7a5b-9d41-9a1b2c3d4e5f"
        anonymous = _create_person(
            team=self.team,
            distinct_ids=[anonymous_distinct_id],
            properties={"email": "another@gmail.com"},
            immediate=True,
        )
        flush_persons_and_events()

        # `limit=1` fills the page with the single match, so a page-full paginator would offer a
        # second page. Following it would leave the fast path and run the ClickHouse search for
        # results that cannot exist.
        for url, expected in [
            (f"/api/person/?search={person.uuid}&limit=1", [person]),
            (f"/api/person/?search={person.uuid}&limit=1&offset=1&include_matched_fields=true", []),
            ("/api/person/?search=someone@gmail.com&limit=1", [person]),
            (f"/api/person/?search={anonymous_distinct_id}&limit=1", [anonymous]),
            ("/api/person/?distinct_id=someone@gmail.com&limit=1", [person]),
            ("/api/person/?distinct_id=someone@gmail.com&limit=1&offset=1&include_matched_fields=true", []),
        ]:
            with self.subTest(url=url), self.capture_select_queries() as clickhouse_queries:
                response = self.client.get(url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    [result["id"] for result in response.json()["results"]], [str(match.uuid) for match in expected]
                )
                self.assertIsNone(response.json()["next"])
            self.assertEqual(clickhouse_queries, [])

    def test_search_by_email_lists_the_property_matches_behind_the_distinct_id_hit(self) -> None:
        by_distinct_id = _create_person(
            team=self.team,
            distinct_ids=["abe@example.com"],
            properties={"email": "abe@example.com"},
            immediate=True,
        )
        by_property = _create_person(
            team=self.team,
            distinct_ids=["0198f3c1-6c2a-7a5b-9d41-9a1b2c3d4e5f"],
            properties={"email": "abe@example.com"},
            immediate=True,
        )
        by_title_cased_property = _create_person(
            team=self.team,
            distinct_ids=["0198f3c1-6c2a-7a5b-9d41-9a1b2c3d4e60"],
            properties={"Email": "abe@example.com"},
            created_at=timezone.now() - timedelta(days=1),
            immediate=True,
        )
        PropertyDefinition.objects.create(team=self.team, name="Email", type=PropertyDefinition.Type.PERSON)
        by_name = _create_person(
            team=self.team,
            distinct_ids=["0198f3c1-6c2a-7a5b-9d41-9a1b2c3d4e61"],
            properties={"name": "abe@example.com"},
            created_at=timezone.now() - timedelta(days=2),
            immediate=True,
        )
        _create_person(
            team=self.team, distinct_ids=["zoe@example.com"], properties={"email": "zoe@example.com"}, immediate=True
        )
        flush_persons_and_events()

        with self.capture_select_queries() as clickhouse_queries:
            response = self.client.get(
                "/api/person/?search=abe@example.com&include_total=true&include_matched_fields=true"
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(result["id"], result["matched_fields"]) for result in response.json()["results"]],
            [
                (str(by_distinct_id.uuid), ["distinct_id", "email"]),
                (str(by_property.uuid), ["email"]),
                (str(by_title_cased_property.uuid), ["email"]),
                (str(by_name.uuid), ["name"]),
            ],
        )
        self.assertEqual(response.json()["count"], 4)
        self.assertIsNone(response.json()["next"])
        # The distinct ID scan is what makes the fuzzy search slow.
        person_queries = [
            query for query in clickhouse_queries if "system.columns" not in query and "system.tables" not in query
        ]
        self.assertEqual(len(person_queries), 2)
        for query in person_queries:
            self.assertNotIn("person_distinct_id2", query)

        listed: list[str] = []
        next_url: Optional[str] = (
            "/api/person/?search=abe@example.com&limit=1&include_total=true&include_matched_fields=true"
        )
        while next_url:
            with self.capture_select_queries() as clickhouse_queries:
                response = self.client.get(next_url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.json()["count"], 4)
            listed.extend(result["id"] for result in response.json()["results"])
            for query in clickhouse_queries:
                self.assertNotIn("person_distinct_id2", query)
            next_url = response.json()["next"]
        self.assertEqual(
            listed,
            [str(by_distinct_id.uuid), str(by_property.uuid), str(by_title_cased_property.uuid), str(by_name.uuid)],
        )

    def test_search_by_email_tags_the_distinct_id_hit_past_the_hydration_cap(self) -> None:
        _create_person(team=self.team, distinct_ids=["abe@example.com"], properties={"name": "Abe"}, immediate=True)
        flush_persons_and_events()

        hydrate_no_distinct_ids = functools.partial(get_serialized_people, distinct_id_limit=0)
        with mock.patch("posthog.api.person.get_serialized_people", new=hydrate_no_distinct_ids):
            response = self.client.get("/api/person/?search=abe@example.com&include_matched_fields=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(result["distinct_ids"], result["matched_fields"]) for result in response.json()["results"]],
            [([], ["distinct_id"])],
        )

    def test_search_by_exact_identifier_still_applies_other_filters(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["someone@gmail.com"],
            properties={"email": "someone@gmail.com"},
            immediate=True,
        )
        flush_persons_and_events()

        other_email = json.dumps(
            [{"key": "email", "value": "another@gmail.com", "operator": "exact", "type": "person"}]
        )
        response = self.client.get(f"/api/person/?search=someone@gmail.com&properties={other_email}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])

        response = self.client.get("/api/person/?search=someone@gmail.com&offset=1")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])

    @also_test_with_materialized_columns(event_properties=["email"], person_properties=["email"])
    @snapshot_clickhouse_queries
    def test_properties(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id"],
            properties={"email": "someone@gmail.com"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id_2"],
            properties={"email": "another@gmail.com"},
        )
        _create_person(team=self.team, distinct_ids=["distinct_id_3"], properties={})
        flush_persons_and_events()

        response = self.client.get(
            "/api/person/?properties={}".format(
                json.dumps(
                    [
                        {
                            "key": "email",
                            "operator": "is_set",
                            "value": "is_set",
                            "type": "person",
                        }
                    ]
                )
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 2)

        response = self.client.get(
            "/api/person/?properties={}".format(
                json.dumps(
                    [
                        {
                            "key": "email",
                            "operator": "icontains",
                            "value": "another@gm",
                            "type": "person",
                        }
                    ]
                )
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)

    @parameterized.expand(
        [
            ("hogql", {"type": "hogql", "key": "properties.email like '%@example.com'"}, 2),
            ("type_less_person", {"key": "email", "value": "someone@example.com"}, 1),
        ]
    )
    def test_properties_without_an_operator(self, _name: str, prop: dict, expected_count: int) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id"],
            properties={"email": "someone@example.com"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id_2"],
            properties={"email": "another@example.com"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id_3"],
            properties={"email": "nobody@other.test"},
        )
        flush_persons_and_events()

        response = self.client.get("/api/person/?properties={}".format(json.dumps([prop])))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(len(response.json()["results"]), expected_count)

    @also_test_with_materialized_columns(person_properties=["random_prop"])
    @snapshot_clickhouse_queries
    def test_person_property_values(self):
        _create_person(
            distinct_ids=["person_1"],
            team=self.team,
            properties={"random_prop": "asdf", "some other prop": "with some text"},
        )
        _create_person(
            distinct_ids=["person_2"],
            team=self.team,
            properties={"random_prop": "asdf"},
        )
        _create_person(
            distinct_ids=["person_3"],
            team=self.team,
            properties={"random_prop": "qwerty"},
        )
        _create_person(
            distinct_ids=["person_4"],
            team=self.team,
            properties={"something_else": "qwerty"},
        )
        flush_persons_and_events()

        response = self.client.get("/api/person/values/?key=random_prop")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()["results"]
        self.assertEqual(response_data[0]["name"], "asdf")
        self.assertEqual(response_data[0]["count"], 2)
        self.assertEqual(response_data[1]["name"], "qwerty")
        self.assertEqual(response_data[1]["count"], 1)
        self.assertEqual(len(response_data), 2)

        response = self.client.get("/api/person/values/?key=random_prop&value=qw")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"][0]["name"], "qwerty")
        self.assertEqual(response.json()["results"][0]["count"], 1)

    @parameterized.expand(
        [
            ("default", "", "RECENT_CACHE_CALCULATE_ASYNC_IF_STALE_AND_BLOCKING_ON_MISS"),
            ("refresh_force_blocking", "refresh=force_blocking", "CALCULATE_BLOCKING_ALWAYS"),
            ("refresh_force_cache", "refresh=force_cache", "CACHE_ONLY_NEVER_CALCULATE"),
            ("refresh_async", "refresh=async", "RECENT_CACHE_CALCULATE_ASYNC_IF_STALE"),
        ]
    )
    @time_machine.travel("2020-01-10", tick=False)
    def test_person_property_values_refresh(self, _name, param, expected_mode_name):
        from posthog.hogql_queries.property_values_query_runner import PropertyValuesQueryResponse
        from posthog.hogql_queries.query_runner import ExecutionMode

        _create_person(distinct_ids=["u1"], team=self.team, properties={"country": "US"})
        flush_persons_and_events()

        url = "/api/person/values/?key=country"
        if param:
            url += f"&{param}"

        with mock.patch(
            "posthog.hogql_queries.property_values_query_runner.PropertyValuesQueryRunner.run",
            return_value=PropertyValuesQueryResponse(results=[]),
        ) as mock_run:
            self.client.get(url)
            mock_run.assert_called_once()
            args, kwargs = mock_run.call_args
            assert args[0] == ExecutionMode[expected_mode_name]
            assert "analytics_props" in kwargs

    @also_test_with_materialized_columns(event_properties=["email"], person_properties=["email"])
    @snapshot_clickhouse_queries
    def test_filter_person_email(self):
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id", "another_one"],
            properties={"email": "someone@gmail.com"},
            is_identified=True,
            immediate=True,
        )
        person2: Person = _create_person(
            team=self.team,
            distinct_ids=["distinct_id_2"],
            properties={"email": "another@gmail.com"},
            immediate=True,
        )
        flush_persons_and_events()

        # Filter
        response = self.client.get("/api/person/?email=another@gmail.com")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["id"], str(person2.uuid))
        self.assertEqual(response.json()["results"][0]["uuid"], str(person2.uuid))
        self.assertEqual(response.json()["results"][0]["properties"]["email"], "another@gmail.com")
        self.assertEqual(response.json()["results"][0]["distinct_ids"], ["distinct_id_2"])

    @snapshot_clickhouse_queries
    def test_filter_person_prop(self):
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id", "another_one"],
            properties={"email": "someone@gmail.com"},
            is_identified=True,
            immediate=True,
        )
        person2: Person = _create_person(
            team=self.team,
            distinct_ids=["distinct_id_2"],
            properties={"email": "another@gmail.com", "some_prop": "some_value"},
            immediate=True,
        )
        flush_persons_and_events()

        # Filter
        response = self.client.get(
            "/api/person/?properties={}".format(
                json.dumps([{"key": "some_prop", "value": "some_value", "type": "person"}])
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["id"], str(person2.uuid))
        self.assertEqual(response.json()["results"][0]["uuid"], str(person2.uuid))

    @override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @snapshot_clickhouse_queries
    def test_filter_person_list(self):
        person1: Person = _create_person(
            team=self.team,
            distinct_ids=["distinct_id", "another_one"],
            properties={"email": "someone@gmail.com"},
            is_identified=True,
            immediate=True,
        )
        person2: Person = _create_person(
            team=self.team,
            distinct_ids=["distinct_id_2"],
            properties={"email": "another@gmail.com"},
            immediate=True,
        )
        flush_persons_and_events()

        # Filter by distinct ID
        # with self.assertNumQueries(11):
        response = self.client.get("/api/person/?distinct_id=distinct_id")  # must be exact matches
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["id"], str(person1.uuid))

        response = self.client.get("/api/person/?distinct_id=another_one")  # can search on any of the distinct IDs
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["id"], str(person1.uuid))

        # Filter by email
        response = self.client.get("/api/person/?email=another@gmail.com")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["id"], str(person2.uuid))

        # Non-matches return an empty list
        response = self.client.get("/api/person/?email=inexistent")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 0)

        response = self.client.get("/api/person/?distinct_id=inexistent")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 0)

        response = self.client.get("/api/person/?distinct_id=inexistent&include_total")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"results": [], "next": None, "previous": None, "count": 0})

    def test_cant_see_another_organization_pii_with_filters(self):
        # Completely different organization
        another_org: Organization = Organization.objects.create()
        another_team: Team = Team.objects.create(organization=another_org)
        _create_person(team=another_team, distinct_ids=["distinct_id", "x_another_one"])
        _create_person(
            team=another_team,
            distinct_ids=["x_distinct_id_2"],
            properties={"email": "team2_another@gmail.com"},
        )

        # Person in current team
        person: Person = _create_person(team=self.team, distinct_ids=["distinct_id"], immediate=True)

        # Filter by distinct ID
        response = self.client.get("/api/person/?distinct_id=distinct_id")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(
            response.json()["results"][0]["id"], str(person.uuid)
        )  # note that even with shared distinct IDs, only the person from the same team is returned

        response = self.client.get("/api/person/?distinct_id=x_another_one")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], [])

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_delete_person(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        _create_event(event="test", team=self.team, distinct_id="anonymous_id")
        _create_event(event="test", team=self.team, distinct_id="someone_else")

        with snapshot_postgres_queries_context(
            self,
            custom_query_matcher=lambda query: (
                f"DELETE FROM posthog_person WHERE team_id = {self.team.pk} AND id = {person.pk}" in query
            ),
        ):
            response = self.client.delete(f"/api/person/{person.uuid}/")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.content, b"")  # Empty response
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person.uuid)))

        response = self.client.delete(f"/api/person/{person.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self._assert_person_activity(
            person_id=None,  # can't query directly for deleted person
            expected=[
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "deleted",
                    "scope": "Person",
                    "item_id": str(person.pk),
                    # don't store deleted person's name, so user primary key
                    "detail": {
                        "changes": None,
                        "trigger": None,
                        "type": None,
                        "name": str(person.uuid),
                        "short_id": None,
                    },
                    "created_at": "2021-08-25T22:09:14.252000Z",
                }
            ],
        )

        ch_persons = sync_execute(
            "SELECT version, is_deleted, properties FROM person FINAL WHERE team_id = %(team_id)s and id = %(uuid)s",
            {"team_id": self.team.pk, "uuid": person.uuid},
        )
        self.assertEqual([(1, 1, "{}")], ch_persons)
        # No async deletion is scheduled
        self.assertEqual(AsyncDeletion.objects.filter(team_id=self.team.id).count(), 0)
        ch_events = sync_execute(
            "SELECT count() FROM events WHERE team_id = %(team_id)s",
            {"team_id": self.team.pk},
        )[0][0]
        self.assertEqual(ch_events, 3)

    @parameterized.expand(
        [
            ("postgres_tombstone_fails", "posthog.models.person.bulk_delete.tombstone_persons_in_postgres", 503, False),
            ("activity_log_fails", "posthog.models.person.bulk_delete.bulk_log_activity", 202, True),
        ]
    )
    def test_delete_person_fails_only_when_person_remains(self, _name, target, expected_status, person_gone):
        person = _create_person(team=self.team, distinct_ids=["person_1"], immediate=True)

        with mock.patch(target, side_effect=Exception("DB connection lost")):
            response = self.client.delete(f"/api/person/{person.uuid}/")

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(get_person_by_uuid(self.team.pk, str(person.uuid)) is None, person_gone)
        if expected_status == 503:
            data = response.json()
            self.assertEqual(data["code"], "person_deletion_failed")
            self.assertIn("tombstone_postgres", data["detail"])

    @parameterized.expand([("deleted", False, status.HTTP_202_ACCEPTED), ("held_by_another_op", True, 503)])
    def test_delete_person_through_the_lifecycle_saga_with_the_request_deadline(self, _name, held, expected):
        person = _create_person(team=self.team, distinct_ids=["person_1"], immediate=True)
        fake = get_active_fake()
        if held:
            fake.hold_lifecycle_mark(team_id=self.team.pk, person_id=person.pk)

        with self.settings(PERSONHOG_WRITE_PATH="leader", PERSON_DELETE_LIFECYCLE_REQUEST_TIMEOUT_MS=4_000):
            response = self.client.delete(f"/api/person/{person.uuid}/")

        self.assertEqual(response.status_code, expected)
        [call] = [call for call in fake.calls if call.method == "lifecycle.delete_persons"]
        self.assertEqual((list(call.request.person_ids), call.timeout), ([person.pk], 4.0))
        self.assertEqual(get_person_by_uuid(self.team.pk, str(person.uuid)) is None, not held)

    @parameterized.expand(
        [
            ("publish_failed", PersonDeletionStep.PUBLISH_CLICKHOUSE_TOMBSTONE, 1, status.HTTP_202_ACCEPTED),
            ("tombstone_call_failed", PersonDeletionStep.TOMBSTONE_POSTGRES, 0, 503),
        ]
    )
    def test_delete_person_fails_only_when_the_tombstone_did_not_land(self, _name, failed_step, deleted, expected):
        person = _create_person(team=self.team, distinct_ids=["person_1"], immediate=True)
        failures = [PersonDeletionFailure(step=failed_step, person_uuid=person.uuid, error="down")]
        with mock.patch(
            "posthog.api.person.delete_persons_profile",
            return_value=PersonProfileDeletionResult(deleted_count=deleted, failures=failures),
        ):
            response = self.client.delete(f"/api/person/{person.uuid}/")

        self.assertEqual(response.status_code, expected)

    @parameterized.expand([("listed_by_clickhouse", True, status.HTTP_202_ACCEPTED), ("absent", False, 404)])
    def test_delete_person_missing_from_the_persons_db(self, _name, in_clickhouse, expected_status):
        person_uuid = str(uuid4())
        if in_clickhouse:
            create_person_in_ch(uuid=person_uuid, team_id=self.team.pk, version=5, properties={}, is_deleted=False)

        response = self.client.delete(f"/api/projects/{self.team.pk}/persons/{person_uuid}/?delete_events=true")

        self.assertEqual(response.status_code, expected_status)
        queued = set(AsyncDeletion.objects.filter(team_id=self.team.pk).values_list("key", flat=True))
        if in_clickhouse:
            ch_persons = sync_execute(
                "SELECT argMax(is_deleted, version) FROM person FINAL WHERE team_id = %(team_id)s AND id = %(uuid)s",
                {"team_id": self.team.pk, "uuid": person_uuid},
            )
            self.assertEqual(ch_persons, [(1,)])
            self.assertEqual(queued, {person_uuid})
        else:
            self.assertEqual(response.json()["detail"], "Person not found.")
            self.assertEqual(queued, set())

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_delete_person_and_events(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        _create_event(event="test", team=self.team, distinct_id="anonymous_id")
        _create_event(event="test", team=self.team, distinct_id="someone_else")

        response = self.client.delete(f"/api/person/{person.uuid}/?delete_events=true")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.content, b"")  # Empty response
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person.uuid)))

        ch_persons = sync_execute(
            "SELECT version, is_deleted, properties FROM person FINAL WHERE team_id = %(team_id)s and id = %(uuid)s",
            {"team_id": self.team.pk, "uuid": person.uuid},
        )
        self.assertEqual([(1, 1, "{}")], ch_persons)

        # async deletion scheduled and executed
        async_deletion = cast(AsyncDeletion, AsyncDeletion.objects.filter(team_id=self.team.id).first())
        self.assertEqual(async_deletion.deletion_type, DeletionType.Person)
        self.assertEqual(async_deletion.key, str(person.uuid))
        self.assertIsNone(async_deletion.delete_verified_at)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    @mock.patch("posthog.api.person.queue_person_recording_deletion")
    def test_delete_person_and_recordings(self, _mock_queue_delete):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )

        response = self.client.delete(f"/api/person/{person.uuid}/?delete_recordings=true&delete_events=true")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.content, b"")  # Empty response
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person.uuid)))

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    @mock.patch("posthog.api.person.queue_person_recording_deletion")
    def test_delete_person_and_recordings_and_events(self, _mock_queue_delete):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        _create_event(event="test", team=self.team, distinct_id="anonymous_id")
        _create_event(event="test", team=self.team, distinct_id="someone_else")

        response = self.client.delete(f"/api/person/{person.uuid}/?delete_recordings=true&delete_events=true")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.content, b"")  # Empty response
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person.uuid)))

        ch_persons = sync_execute(
            "SELECT version, is_deleted, properties FROM person FINAL WHERE team_id = %(team_id)s and id = %(uuid)s",
            {"team_id": self.team.pk, "uuid": person.uuid},
        )
        self.assertEqual([(1, 1, "{}")], ch_persons)

        # async deletion scheduled and executed
        async_deletion = cast(AsyncDeletion, AsyncDeletion.objects.filter(team_id=self.team.id).first())
        self.assertEqual(async_deletion.deletion_type, DeletionType.Person)
        self.assertEqual(async_deletion.key, str(person.uuid))
        self.assertIsNone(async_deletion.delete_verified_at)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_bulk_delete_ids(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        person2 = _create_person(
            team=self.team,
            distinct_ids=["person_2", "anonymous_id_2"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        _create_event(event="test", team=self.team, distinct_id="anonymous_id")
        _create_event(event="test", team=self.team, distinct_id="someone_else")

        response = self.client.post(
            f"/api/person/bulk_delete/", {"ids": [person.uuid, person2.uuid], "delete_events": True}
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.content)
        data = response.json()
        self.assertEqual(data["persons_found"], 2)
        self.assertEqual(data["persons_deleted"], 2)
        self.assertTrue(data["events_queued_for_deletion"])
        self.assertFalse(data["recordings_queued_for_deletion"])
        self.assertEqual(data["deletion_errors"], [])
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person.uuid)))
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person2.uuid)))

        response = self.client.delete(f"/api/person/{person.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        ch_persons = sync_execute(
            "SELECT version, is_deleted, properties FROM person FINAL WHERE team_id = %(team_id)s and id = %(uuid)s",
            {"team_id": self.team.pk, "uuid": person.uuid},
        )
        self.assertEqual([(1, 1, "{}")], ch_persons)

        # async deletion scheduled and executed
        async_deletion = cast(AsyncDeletion, AsyncDeletion.objects.filter(team_id=self.team.id).first())
        self.assertEqual(async_deletion.deletion_type, DeletionType.Person)
        self.assertEqual(async_deletion.key, str(person.uuid))
        self.assertIsNone(async_deletion.delete_verified_at)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_bulk_delete_distinct_id(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_person(
            team=self.team,
            distinct_ids=["person_2", "anonymous_id_2"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        _create_event(event="test", team=self.team, distinct_id="anonymous_id")
        _create_event(event="test", team=self.team, distinct_id="someone_else")

        response = self.client.post(f"/api/person/bulk_delete/", {"distinct_ids": ["anonymous_id", "person_2"]})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.content)
        data = response.json()
        self.assertEqual(data["persons_found"], 2)
        self.assertEqual(data["persons_deleted"], 2)
        self.assertFalse(data["events_queued_for_deletion"])
        self.assertFalse(data["recordings_queued_for_deletion"])
        self.assertEqual(data["deletion_errors"], [])
        self.assertIsNone(get_person_by_uuid(self.team.pk, str(person.uuid)))
        self.assertIsNone(get_person_by_distinct_id(self.team.pk, "person_2"))

        response = self.client.delete(f"/api/person/{person.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        ch_persons = sync_execute(
            "SELECT version, is_deleted, properties FROM person FINAL WHERE team_id = %(team_id)s and id = %(uuid)s",
            {"team_id": self.team.pk, "uuid": person.uuid},
        )
        self.assertEqual([(1, 1, "{}")], ch_persons)
        # No async deletion is scheduled
        self.assertEqual(AsyncDeletion.objects.filter(team_id=self.team.id).count(), 0)
        ch_events = sync_execute(
            "SELECT count() FROM events WHERE team_id = %(team_id)s",
            {"team_id": self.team.pk},
        )[0][0]
        self.assertEqual(ch_events, 3)

    def test_bulk_delete_with_keep_person(self):
        """Test that bulk_delete with keep_person=True doesn't delete the person record"""
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        flush_persons_and_events()

        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [person.uuid], "delete_events": True, "keep_person": True},
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertEqual(data["persons_found"], 1)
        self.assertEqual(data["persons_deleted"], 0)
        self.assertTrue(data["events_queued_for_deletion"])
        self.assertEqual(data["deletion_errors"], [])
        # Person should still exist
        self.assertIsNotNone(get_person_by_uuid(self.team.pk, str(person.uuid)))
        # But async deletion for events should be scheduled
        async_deletion = cast(AsyncDeletion, AsyncDeletion.objects.filter(team_id=self.team.id).first())
        self.assertIsNotNone(async_deletion)
        self.assertEqual(async_deletion.deletion_type, DeletionType.Person)
        self.assertEqual(async_deletion.key, str(person.uuid))

    @mock.patch("posthog.api.person.queue_person_recording_deletion")
    def test_bulk_delete_with_recordings(self, _mock_queue_delete):
        """Test that bulk_delete queues recording deletion"""
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            properties={"$os": "Chrome"},
            immediate=True,
        )

        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [person.uuid], "delete_recordings": True},
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertEqual(data["persons_found"], 1)
        self.assertEqual(data["persons_deleted"], 1)
        self.assertFalse(data["events_queued_for_deletion"])
        self.assertTrue(data["recordings_queued_for_deletion"])
        self.assertEqual(data["deletion_errors"], [])

    def test_bulk_delete_validation_too_many_ids(self):
        """Test that bulk_delete rejects more than 1000 IDs"""
        # Test with ids
        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [str(uuid4()) for _ in range(1001)]},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("1000", str(response.content))

        # Test with distinct_ids
        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"distinct_ids": [f"id_{i}" for i in range(1001)]},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("1000", str(response.content))

    def test_bulk_delete_validation_missing_ids(self):
        """Test that bulk_delete requires either ids or distinct_ids"""
        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"delete_events": True},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("distinct_ids or ids", str(response.content))

    def test_bulk_delete_validation_rejects_both_ids_and_distinct_ids(self):
        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [str(uuid4())], "distinct_ids": ["did_1"]},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not both", str(response.content))

    def test_bulk_delete_no_matching_persons(self):
        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [str(uuid4()), str(uuid4())], "delete_events": True},
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertEqual(data["persons_found"], 0)
        self.assertEqual(data["persons_deleted"], 0)
        self.assertFalse(data["events_queued_for_deletion"])
        self.assertEqual(data["deletion_errors"], [])
        self.assertEqual(AsyncDeletion.objects.filter(team_id=self.team.id).count(), 0)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_deletion_status_lists_pending_deletions(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            properties={"$os": "Chrome"},
            immediate=True,
        )

        self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [person.uuid], "delete_events": True},
        )

        response = self.client.get(f"/api/person/deletion_status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["person_uuid"], str(person.uuid))
        self.assertEqual(data["results"][0]["status"], "pending")
        self.assertIsNone(data["results"][0]["delete_verified_at"])

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_deletion_status_filters_by_status(self):
        person1 = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            immediate=True,
        )
        person2 = _create_person(
            team=self.team,
            distinct_ids=["person_2"],
            immediate=True,
        )

        # Create one pending and one completed deletion
        AsyncDeletion.objects.create(
            deletion_type=DeletionType.Person,
            team_id=self.team.id,
            key=str(person1.uuid),
        )
        AsyncDeletion.objects.create(
            deletion_type=DeletionType.Person,
            team_id=self.team.id,
            key=str(person2.uuid),
            delete_verified_at="2021-08-25T23:00:00Z",
        )

        # Filter pending
        response = self.client.get(f"/api/person/deletion_status/?status=pending")
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["person_uuid"], str(person1.uuid))
        self.assertEqual(data["results"][0]["status"], "pending")

        # Filter completed
        response = self.client.get(f"/api/person/deletion_status/?status=completed")
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["person_uuid"], str(person2.uuid))
        self.assertEqual(data["results"][0]["status"], "completed")

        # All
        response = self.client.get(f"/api/person/deletion_status/")
        data = response.json()
        self.assertEqual(data["count"], 2)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_deletion_status_filters_by_person_uuid(self):
        person1 = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            immediate=True,
        )
        person2 = _create_person(
            team=self.team,
            distinct_ids=["person_2"],
            immediate=True,
        )

        AsyncDeletion.objects.create(
            deletion_type=DeletionType.Person,
            team_id=self.team.id,
            key=str(person1.uuid),
        )
        AsyncDeletion.objects.create(
            deletion_type=DeletionType.Person,
            team_id=self.team.id,
            key=str(person2.uuid),
        )

        response = self.client.get(f"/api/person/deletion_status/?person_uuid={person1.uuid}")
        data = response.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["person_uuid"], str(person1.uuid))

    @mock.patch("posthog.models.person.util.publish_person_tombstone")
    def test_bulk_delete_partial_publish_failure_reports_the_person_and_still_counts_it_deleted(self, mock_publish):
        person1 = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            immediate=True,
        )
        person2 = _create_person(
            team=self.team,
            distinct_ids=["person_2"],
            immediate=True,
        )

        mock_publish.side_effect = [Exception("Kafka produce failed"), []]

        response = self.client.post(
            f"/api/person/bulk_delete/",
            {"ids": [person1.uuid, person2.uuid]},
        )

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertEqual(data["persons_found"], 2)
        # Both Postgres tombstones landed; the failed publish is reported, not counted as a missed delete.
        self.assertEqual(data["persons_deleted"], 2)
        self.assertEqual(len(data["deletion_errors"]), 1)
        self.assertEqual(data["deletion_errors"][0]["person_uuid"], str(person1.uuid))
        self.assertEqual(data["deletion_errors"][0]["step"], "publish_clickhouse_tombstone")
        self.assertNotIn("detail", data["deletion_errors"][0])

    @mock.patch(
        "posthog.models.person.bulk_delete.tombstone_persons_in_postgres",
        side_effect=Exception("DB connection lost"),
    )
    def test_bulk_delete_total_failure_reports_every_person(self, _mock_tombstone):
        person1 = _create_person(team=self.team, distinct_ids=["person_1"], immediate=True)
        person2 = _create_person(team=self.team, distinct_ids=["person_2"], immediate=True)

        response = self.client.post("/api/person/bulk_delete/", {"ids": [person1.uuid, person2.uuid]})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertEqual(data["persons_found"], 2)
        self.assertEqual(data["persons_deleted"], 0)
        self.assertEqual(
            sorted(error["person_uuid"] for error in data["deletion_errors"]),
            sorted([str(person1.uuid), str(person2.uuid)]),
        )
        self.assertEqual({error["step"] for error in data["deletion_errors"]}, {"tombstone_postgres"})
        self.assertIsNotNone(get_person_by_uuid(self.team.pk, str(person1.uuid)))
        self.assertIsNotNone(get_person_by_uuid(self.team.pk, str(person2.uuid)))

    def test_deletion_status_rejects_invalid_status(self):
        """Test that deletion_status returns 400 for invalid status filter"""
        response = self.client.get(f"/api/person/deletion_status/?status=invalid")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deletion_status_rejects_invalid_person_uuid(self):
        """Test that deletion_status returns 400 for non-UUID person_uuid"""
        response = self.client.get(f"/api/person/deletion_status/?person_uuid=not-a-uuid")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deletion_status_excludes_other_teams(self):
        other_team = Team.objects.create(organization=self.organization, name="other team")

        AsyncDeletion.objects.create(
            deletion_type=DeletionType.Person,
            team_id=other_team.id,
            key=str(uuid4()),
        )
        AsyncDeletion.objects.create(
            deletion_type=DeletionType.Person,
            team_id=self.team.id,
            key=str(uuid4()),
        )

        response = self.client.get(f"/api/person/deletion_status/")
        data = response.json()
        self.assertEqual(data["count"], 1)

    def test_destroy_with_keep_person_param(self):
        """Test that destroy endpoint respects keep_person parameter"""
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1"],
            properties={"$os": "Chrome"},
            immediate=True,
        )

        response = self.client.delete(f"/api/person/{person.uuid}/?keep_person=true&delete_events=true")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        # Person should still exist when keep_person=true
        self.assertIsNotNone(get_person_by_uuid(self.team.pk, str(person.uuid)))
        # But async deletion should be scheduled
        self.assertEqual(AsyncDeletion.objects.filter(team_id=self.team.id).count(), 1)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_split_people_keep_props(self) -> None:
        # created first
        person1 = _create_person(
            team=self.team,
            distinct_ids=["1", "2", "3"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
        )

        with fake_personhog_client() as fake:
            fake.add_person(
                team_id=self.team.id,
                person_id=person1.pk,
                uuid=str(person1.uuid),
                distinct_ids=["1", "2", "3"],
            )

            self.client.post("/api/person/{}/split/".format(person1.pk), {"main_distinct_id": "1"})

            split_calls = fake.assert_called("split_person", times=1)
            self.assertEqual(list(split_calls[0].request.distinct_ids_to_split), ["2", "3"])
            # "1" stays on the original; "2" and "3" each land on their own new person
            self.assertEqual(fake._persons_by_distinct_id[(self.team.id, "1")].id, person1.pk)
            moved = {did: fake._persons_by_distinct_id[(self.team.id, did)].id for did in ["2", "3"]}
            self.assertNotIn(person1.pk, moved.values())
            self.assertNotEqual(moved["2"], moved["3"])

        # Properties stay on the original person when a main_distinct_id is given
        self.assertEqual(person1.properties, {"$browser": "whatever", "$os": "Mac OS X"})

        self._assert_person_activity(
            person_id=person1.uuid,
            expected=[
                {
                    "user": {"first_name": "", "email": "user1@posthog.com"},
                    "activity": "split_person",
                    "scope": "Person",
                    "item_id": str(person1.pk),
                    "detail": {
                        "changes": [
                            {
                                "type": "Person",
                                "action": "split",
                                "field": None,
                                "before": None,
                                "after": {"distinct_ids": ["1", "2", "3"]},
                            }
                        ],
                        "name": str(person1.uuid),
                        "trigger": None,
                        "type": None,
                        "short_id": None,
                    },
                    "created_at": "2021-08-25T22:09:14.252000Z",
                }
            ],
        )

    def test_split_people_delete_props(self) -> None:
        # created first
        person1 = _create_person(
            team=self.team,
            distinct_ids=["1", "2", "3"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        with fake_personhog_client() as fake:
            fake.add_person(
                team_id=self.team.id,
                person_id=person1.pk,
                uuid=str(person1.uuid),
                distinct_ids=["1", "2", "3"],
            )

            response = self.client.post("/api/person/{}/split/".format(person1.pk))

            # Without a main_distinct_id the first distinct_id stays; the rest split off
            split_calls = fake.assert_called("split_person", times=1)
            self.assertEqual(list(split_calls[0].request.distinct_ids_to_split), ["2", "3"])
            self.assertEqual(fake._persons_by_distinct_id[(self.team.id, "1")].id, person1.pk)

        # Properties are always kept on the original person
        self.assertEqual(person1.properties, {"$browser": "whatever", "$os": "Mac OS X"})
        self.assertTrue(response.json()["success"])

    def test_split_people_partial_moves_only_specified_ids(self) -> None:
        person1 = _create_person(
            team=self.team,
            distinct_ids=["keep1", "move1", "keep2", "move2"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        with fake_personhog_client() as fake:
            fake.add_person(
                team_id=self.team.id,
                person_id=person1.pk,
                uuid=str(person1.uuid),
                distinct_ids=["keep1", "move1", "keep2", "move2"],
            )

            response = self.client.post(
                "/api/person/{}/split/".format(person1.pk),
                {"distinct_ids_to_split": ["move1", "move2"]},
            )
            self.assertEqual(response.status_code, 201, response.content)
            self.assertTrue(response.json()["success"])

            split_calls = fake.assert_called("split_person", times=1)
            self.assertEqual(list(split_calls[0].request.distinct_ids_to_split), ["move1", "move2"])

            # Kept distinct_ids stay on the original; each moved one lands on its own new person.
            for did in ["keep1", "keep2"]:
                self.assertEqual(fake._persons_by_distinct_id[(self.team.id, did)].id, person1.pk)
            moved = {did: fake._persons_by_distinct_id[(self.team.id, did)].id for did in ["move1", "move2"]}
            self.assertNotIn(person1.pk, moved.values())
            self.assertNotEqual(moved["move1"], moved["move2"])

        # The partial-split guarantee: the original person keeps its properties.
        original = get_person_by_id(self.team.id, person1.pk)
        assert original is not None
        self.assertEqual(original.properties, {"$browser": "whatever", "$os": "Mac OS X"})

    def test_split_people_partial_rejects_unknown_distinct_id(self) -> None:
        person1 = _create_person(
            team=self.team,
            distinct_ids=["a", "b"],
            properties={},
            immediate=True,
        )

        response = self.client.post(
            "/api/person/{}/split/".format(person1.pk),
            {"distinct_ids_to_split": ["a", "not_on_this_person"]},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not_on_this_person", response.content.decode())

        # Nothing should have moved.
        original = get_person_by_id(self.team.id, person1.pk)
        assert original is not None
        self.assertCountEqual(original.distinct_ids, ["a", "b"])

    @parameterized.expand(
        [
            ("every_id_listed", {"distinct_ids_to_split": ["b", "a", "a"]}, "must leave at least one distinct ID"),
            ("unknown_main_id", {"main_distinct_id": "not_on_this_person"}, "not on this person"),
        ]
    )
    def test_split_people_rejects_a_split_that_leaves_no_distinct_id(
        self, _name: str, payload: dict, message: str
    ) -> None:
        person1 = _create_person(team=self.team, distinct_ids=["a", "b"], properties={}, immediate=True)

        with mock.patch("posthog.api.person.split_person.delay") as split_task:
            response = self.client.post(f"/api/person/{person1.pk}/split/", payload, content_type="application/json")

        self.assertEqual(response.status_code, 400)
        self.assertIn(message, response.content.decode())
        split_task.assert_not_called()

    def test_split_people_partial_rejects_combined_with_main_distinct_id(self) -> None:
        person1 = _create_person(
            team=self.team,
            distinct_ids=["a", "b", "c"],
            properties={},
            immediate=True,
        )

        response = self.client.post(
            "/api/person/{}/split/".format(person1.pk),
            {"distinct_ids_to_split": ["b"], "main_distinct_id": "a"},
        )
        self.assertEqual(response.status_code, 400)

    def test_split_people_partial_rejects_invalid_payload(self) -> None:
        person1 = _create_person(
            team=self.team,
            distinct_ids=["a", "b"],
            properties={},
            immediate=True,
        )

        # Empty list.
        response = self.client.post(
            "/api/person/{}/split/".format(person1.pk),
            {"distinct_ids_to_split": []},
        )
        self.assertEqual(response.status_code, 400)

        # Wrong type for the field.
        response = self.client.post(
            "/api/person/{}/split/".format(person1.pk),
            {"distinct_ids_to_split": "a"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

        # List with non-string entries.
        response = self.client.post(
            "/api/person/{}/split/".format(person1.pk),
            {"distinct_ids_to_split": [1, 2]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_update_multiple_person_properties_validation(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        response = self.client.patch(f"/api/person/{person.uuid}", {"foo": "bar", "bar": "baz"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            self.validation_error_response("required", "This field is required.", "properties"),
        )

    @parameterized.expand(
        [
            ("key_and_value", {"key": "foo", "value": "bar"}, {"foo": "bar"}),
            ("properties_object", {"properties": {"foo": "bar", "baz": 1}}, {"foo": "bar", "baz": 1}),
        ]
    )
    @mock.patch("posthog.api.person.capture_internal")
    def test_new_update_person_properties(self, _name, payload, expected, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        response = self.client.post(f"/api/person/{person.uuid}/update_property", payload, format="json")

        self.assertEqual(response.status_code, 202)
        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$set",
            event_source="person_viewset",
            distinct_id="some_distinct_id",
            timestamp=mock.ANY,
            properties={
                "$set": expected,
            },
            process_person_profile=True,
        )

    @mock.patch("posthog.api.person.capture_internal")
    def test_update_person_properties_rejects_an_oversized_payload(self, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever"},
            immediate=True,
        )

        response = self.client.post(
            f"/api/person/{person.uuid}/update_property",
            {"properties": {f"key_{i}": "x" * 2000 for i in range(500)}},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        mock_capture.assert_not_called()

    @mock.patch("posthog.api.person.PersonViewSet._get_non_writable_person_properties")
    def test_update_person_properties_rejects_a_non_writable_key_anywhere_in_the_object(
        self, mock_non_writable
    ) -> None:
        mock_non_writable.return_value = {"locked"}
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever"},
            immediate=True,
        )

        response = self.client.post(
            f"/api/person/{person.uuid}/update_property",
            {"properties": {"writable": "ok", "locked": "nope"}},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("locked", response.json()["detail"])

    @parameterized.expand(
        [
            ("single_key", "foo", ["foo"]),
            ("list_of_keys", ["foo", "bar"], ["foo", "bar"]),
        ]
    )
    @mock.patch("posthog.api.person.capture_internal")
    def test_new_delete_person_properties(self, _name, unset, expected, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"foo": "a", "bar": "b"},
            immediate=True,
        )

        self.client.post(f"/api/person/{person.uuid}/delete_property", {"$unset": unset}, format="json")

        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$delete_person_property",
            event_source="person_viewset",
            distinct_id="some_distinct_id",
            timestamp=mock.ANY,
            properties={
                "$unset": expected,
            },
            process_person_profile=True,
        )

    @parameterized.expand(
        [
            ("empty_list", {"$unset": []}, set()),
            ("blank_key_in_list", {"$unset": ["foo", ""]}, set()),
            ("non_string_key", {"$unset": ["foo", 123]}, set()),
            ("missing_unset", {}, set()),
            ("non_dict_body", ["foo"], set()),
            ("oversized_list", {"$unset": ["k"] * 1001}, set()),
            ("forbidden_key_in_list", {"$unset": ["foo", "secret"]}, {"secret"}),
        ]
    )
    @mock.patch("posthog.api.person.capture_internal")
    def test_delete_property_rejects_invalid_or_forbidden_unset(self, _name, body, non_writable, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"foo": "a", "secret": "b"},
            immediate=True,
        )

        with mock.patch(
            "posthog.api.person.PersonViewSet._get_non_writable_person_properties",
            return_value=non_writable,
        ):
            response = self.client.post(
                f"/api/person/{person.uuid}/delete_property",
                body,
                format="json",
            )

        self.assertEqual(response.status_code, 400)
        mock_capture.assert_not_called()

    @mock.patch("posthog.api.person.capture_internal")
    def test_delete_property_names_every_forbidden_key(self, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"foo": "a", "secret": "b", "hidden": "c"},
            immediate=True,
        )

        with mock.patch(
            "posthog.api.person.PersonViewSet._get_non_writable_person_properties",
            return_value={"secret", "hidden"},
        ):
            response = self.client.post(
                f"/api/person/{person.uuid}/delete_property",
                {"$unset": ["foo", "secret", "hidden"]},
                format="json",
            )

        self.assertEqual(response.status_code, 400)
        self.assertIn("hidden, secret", response.json()["detail"])
        mock_capture.assert_not_called()

    @mock.patch("posthog.api.person.capture_internal")
    @mock.patch("posthog.api.person.get_person_by_pk_or_uuid")
    def test_delete_property_rejects_person_without_distinct_ids(self, mock_get_person, mock_capture) -> None:
        mock_get_person.return_value = mock.Mock(distinct_ids=[])

        response = self.client.post(
            f"/api/person/{uuid4()}/delete_property",
            {"$unset": "foo"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("no distinct IDs", response.json()["detail"])
        mock_capture.assert_not_called()

    @mock.patch("posthog.api.person.capture_internal")
    def test_update_person_property_by_numeric_id(self, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        self.client.post(f"/api/person/{person.id}/update_property", {"key": "foo", "value": "bar"})

        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$set",
            event_source="person_viewset",
            distinct_id="some_distinct_id",
            timestamp=mock.ANY,
            properties={
                "$set": {"foo": "bar"},
            },
            process_person_profile=True,
        )

    @mock.patch("posthog.api.person.capture_internal")
    def test_delete_person_property_by_numeric_id(self, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        self.client.post(f"/api/person/{person.id}/delete_property", {"$unset": "foo"})

        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$delete_person_property",
            event_source="person_viewset",
            distinct_id="some_distinct_id",
            timestamp=mock.ANY,
            properties={
                "$unset": ["foo"],
            },
            process_person_profile=True,
        )

    @mock.patch("posthog.api.person.capture_internal")
    def test_update_person_property_with_null_value(self, mock_capture) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        response = self.client.post(
            f"/api/person/{person.uuid}/update_property",
            {"key": "foo", "value": None},
            format="json",
        )

        self.assertEqual(response.status_code, 202)
        mock_capture.assert_called_once_with(
            token=self.team.api_token,
            event_name="$set",
            event_source="person_viewset",
            distinct_id="some_distinct_id",
            timestamp=mock.ANY,
            properties={
                "$set": {"foo": None},
            },
            process_person_profile=True,
        )

    def test_update_person_property_missing_value_returns_400(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever"},
            immediate=True,
        )

        response = self.client.post(
            f"/api/person/{person.uuid}/update_property",
            {"key": "foo"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], "value")

    def test_update_person_property_missing_key_returns_400(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["some_distinct_id"],
            properties={"$browser": "whatever"},
            immediate=True,
        )

        response = self.client.post(
            f"/api/person/{person.uuid}/update_property",
            {"value": "bar"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["attr"], "key")

    def test_return_non_anonymous_name(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=[
                "distinct_id1",
                "17787c3099427b-0e8f6c86323ea9-33647309-1aeaa0-17787c30995b7c",
            ],
        )
        _create_person(
            team=self.team,
            distinct_ids=[
                "17787c327b-0e8f623ea9-336473-1aeaa0-17787c30995b7c",
                "distinct_id2",
            ],
        )
        flush_persons_and_events()

        response = self.client.get("/api/person/").json()

        self.assertEqual(response["results"][0]["name"], "distinct_id2")
        self.assertEqual(response["results"][1]["name"], "distinct_id1")

        self.assertCountEqual(
            response["results"][0]["distinct_ids"],
            ["17787c327b-0e8f623ea9-336473-1aeaa0-17787c30995b7c", "distinct_id2"],
        )
        self.assertCountEqual(
            response["results"][1]["distinct_ids"],
            [
                "distinct_id1",
                "17787c3099427b-0e8f6c86323ea9-33647309-1aeaa0-17787c30995b7c",
            ],
        )

    def test_person_display_name(self) -> None:
        self.team.person_display_name_properties = ["custom_name", "custom_email"]
        self.team.save()
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id1"],
            properties={
                "custom_name": "someone",
                "custom_email": "someone@custom.com",
                "email": "someone@gmail.com",
            },
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id2"],
            properties={
                "custom_email": "another_one@custom.com",
                "email": "another_one@gmail.com",
            },
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id3"],
            properties={"email": "yet_another_one@gmail.com"},
        )
        flush_persons_and_events()

        response = self.client.get("/api/person/").json()

        results = response["results"][::-1]  # results are in reverse order
        self.assertEqual(results[0]["name"], "someone")
        self.assertEqual(results[1]["name"], "another_one@custom.com")
        self.assertEqual(results[2]["name"], "distinct_id3")

    def test_person_display_name_defaults(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id1"],
            properties={"name": "someone", "email": "someone@gmail.com"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id2"],
            properties={"name": "another_one"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["distinct_id3"],
        )
        flush_persons_and_events()

        response = self.client.get("/api/person/").json()

        results = response["results"][::-1]  # results are in reverse order
        self.assertEqual(results[0]["name"], "someone@gmail.com")
        self.assertEqual(results[1]["name"], "another_one")
        self.assertEqual(results[2]["name"], "distinct_id3")

    def test_person_cohorts(self) -> None:
        PropertyDefinition.objects.create(
            team=self.team, name="number", property_type="Numeric", type=PropertyDefinition.Type.PERSON
        )
        _create_person(
            team=self.team,
            distinct_ids=["1"],
            properties={"$some_prop": "something", "number": 1},
        )
        person2 = _create_person(
            team=self.team,
            distinct_ids=["2"],
            properties={"$some_prop": "something", "number": 2},
            immediate=True,
        )
        cohort1 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
        )
        cohort2 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "number", "value": 1, "type": "person"}]}],
            name="cohort2",
        )
        cohort3 = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "number", "value": 2, "type": "person"}]}],
            name="cohort3",
        )
        cohort1.calculate_people_ch(pending_version=0)
        cohort2.calculate_people_ch(pending_version=0)
        cohort3.calculate_people_ch(pending_version=0)

        cohort4 = Cohort.objects.create(
            team=self.team,
            groups=[],
            is_static=True,
            last_calculation=timezone.now(),
            name="cohort4",
        )
        cohort4.insert_users_by_list(["2"])

        response = self.client.get(f"/api/person/cohorts/?person_id={person2.uuid}").json()
        response["results"].sort(key=lambda cohort: cohort["name"])
        self.assertEqual(len(response["results"]), 3)
        self.assertLessEqual(
            {"id": cohort1.id, "count": 2, "name": cohort1.name}.items(), response["results"][0].items()
        )
        self.assertLessEqual(
            {"id": cohort3.id, "count": 1, "name": cohort3.name}.items(), response["results"][1].items()
        )
        self.assertLessEqual(
            {"id": cohort4.id, "count": 1, "name": cohort4.name}.items(), response["results"][2].items()
        )

    def test_person_cohorts_with_cohort_version(self) -> None:
        PropertyDefinition.objects.create(
            team=self.team, name="number", property_type="Numeric", type=PropertyDefinition.Type.PERSON
        )
        person = _create_person(
            team=self.team,
            distinct_ids=["1"],
            properties={"$some_prop": "something", "number": 1},
        )

        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
        )

        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(f"/api/person/cohorts/?person_id={person.uuid}").json()
        self.assertEqual(len(response["results"]), 1)
        self.assertLessEqual({"id": cohort.id, "count": 1, "name": cohort.name}.items(), response["results"][0].items())

        # Update the group to no longer include person
        cohort.groups = [{"properties": [{"key": "no", "value": "no", "type": "person"}]}]
        cohort.save()
        cohort.calculate_people_ch(pending_version=1)

        response = self.client.get(f"/api/person/cohorts/?person_id={person.uuid}").json()
        self.assertEqual(len(response["results"]), 0)

    def test_person_cohorts_returns_minimal_fields(self) -> None:
        """Verify that person cohorts endpoint returns only minimal fields (id, name, count)."""
        person = _create_person(
            team=self.team,
            distinct_ids=["1"],
            properties={"$some_prop": "something"},
            immediate=True,
        )
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(f"/api/person/cohorts/?person_id={person.uuid}")
        self.assertEqual(response.status_code, 200, response.json())
        data = response.json()

        self.assertEqual(len(data["results"]), 1)
        # CohortMinimalSerializer only returns id, name, count
        self.assertEqual(set(data["results"][0].keys()), {"id", "name", "count"})

    def test_person_cohorts_via_nested_project_url(self) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["1"],
            properties={"$some_prop": "something"},
            immediate=True,
        )
        cohort = Cohort.objects.create(
            team=self.team,
            groups=[{"properties": [{"key": "$some_prop", "value": "something", "type": "person"}]}],
            name="cohort1",
        )
        cohort.calculate_people_ch(pending_version=0)

        response = self.client.get(f"/api/projects/{self.team.id}/persons/cohorts/?person_id={person.uuid}")
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["name"], "cohort1")

    def test_split_person_clickhouse(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["1", "2", "3"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        with fake_personhog_client() as fake:
            fake.add_person(
                team_id=self.team.id,
                person_id=person.pk,
                uuid=str(person.uuid),
                distinct_ids=["1", "2", "3"],
            )

            response = self.client.post("/api/person/{}/split/".format(person.uuid)).json()
            self.assertTrue(response["success"])

        # ClickHouse ends up with the original person plus one new person per
        # split distinct_id, each with its deterministic UUID.
        expected_person_by_did = {
            "1": person.uuid,
            "2": uuidFromDistinctId(self.team.pk, "2"),
            "3": uuidFromDistinctId(self.team.pk, "3"),
        }
        clickhouse_people = sync_execute(
            "SELECT id FROM person FINAL WHERE team_id = %(team_id)s",
            {"team_id": self.team.pk},
        )
        self.assertCountEqual(clickhouse_people, [(uuid,) for uuid in expected_person_by_did.values()])

        pdis2 = sync_execute(
            "SELECT person_id, distinct_id, is_deleted FROM person_distinct_id2 FINAL WHERE team_id = %(team_id)s",
            {"team_id": self.team.pk},
        )

        self.assertEqual(len(pdis2), 3)
        for distinct_id, expected_uuid in expected_person_by_did.items():
            matching_row = next(row for row in pdis2 if row[1] == distinct_id)
            self.assertEqual(matching_row, (expected_uuid, distinct_id, 0))

    def test_split_person_overrides_delete_version(self):
        """
        Test that split person correctly sets version to override deleted persons.

        When a person is deleted, the delete event uses version + 100 (e.g., version 100).
        When splitting, the new person should use version + 101 (e.g., version 101) to ensure
        ClickHouse sees the split person as more recent than the delete event.
        """
        # Create person A with UUID derived from the distinct_id (same UUID that split will use)
        person_a_uuid = uuidFromDistinctId(self.team.pk, "deleted_user")
        person_a = create_person(
            team=self.team,
            uuid=person_a_uuid,
            version=0,
        )
        add_distinct_id(person=person_a, distinct_id="deleted_user", version=0)
        create_person_in_ch(
            team_id=self.team.pk,
            uuid=str(person_a.uuid),
            version=0,
        )
        create_person_distinct_id(
            team_id=self.team.pk,
            distinct_id="deleted_user",
            person_id=str(person_a.uuid),
            version=0,
        )

        # Delete person A (this creates a delete event with version 100 = 0 + 100)
        delete_person(person_a)

        # Create person B with a different distinct_id (will also have version 0 by default)
        person_b = _create_person(
            team=self.team,
            distinct_ids=["active_user"],
            immediate=True,
        )

        # Manually add the deleted distinct_id to person B (simulating a merge scenario)
        # This would happen in a real scenario where events come in for the deleted distinct_id
        add_distinct_id(person=person_b, distinct_id="deleted_user", version=2)
        create_person_distinct_id(
            team_id=self.team.pk,
            distinct_id="deleted_user",
            person_id=str(person_b.uuid),
            version=2,
        )

        # Now person_b has both "active_user" and "deleted_user"
        self.assertEqual(set(person_b.distinct_ids), {"active_user", "deleted_user"})

        # Split person B
        with fake_personhog_client() as fake:
            fake.add_person(
                team_id=self.team.pk,
                person_id=person_b.pk,
                uuid=str(person_b.uuid),
                distinct_ids=["active_user", "deleted_user"],
                distinct_id_versions={"deleted_user": 2},
            )

            response = self.client.post("/api/person/{}/split/".format(person_b.uuid)).json()
            self.assertTrue(response["success"])

        # Verify ClickHouse has the correct state
        ch_persons = sync_execute(
            """
            SELECT id, version, is_deleted
            FROM person
            FINAL
            WHERE team_id = %(team_id)s AND id IN (
                SELECT DISTINCT person_id
                FROM person_distinct_id2
                FINAL
                WHERE team_id = %(team_id)s AND distinct_id = 'deleted_user'
            )
            ORDER BY version DESC
            """,
            {"team_id": self.team.pk},
        )

        # Should have exactly one person (the split creates a new one with version 101)
        self.assertEqual(len(ch_persons), 1)
        _, version, is_deleted = ch_persons[0]

        # The split person should have version 101 (person_b version 0 + 101)
        # which is higher than the delete version 100 (person_a version 0 + 100)
        self.assertEqual(version, 101)
        self.assertEqual(is_deleted, 0)

        # Verify person_distinct_id2 for the deleted_user distinct_id
        ch_pdis = sync_execute(
            """
            SELECT person_id, distinct_id, version, is_deleted
            FROM person_distinct_id2
            FINAL
            WHERE team_id = %(team_id)s AND distinct_id = 'deleted_user'
            """,
            {"team_id": self.team.pk},
        )

        self.assertEqual(len(ch_pdis), 1)
        _, pdi_distinct_id, _, pdi_is_deleted = ch_pdis[0]
        self.assertEqual(pdi_distinct_id, "deleted_user")
        self.assertEqual(pdi_is_deleted, 0)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_patch_user_property_activity(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["1", "2", "3"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
            immediate=True,
        )

        created_person = self.client.get("/api/person/{}/".format(person.uuid)).json()
        created_person["properties"]["a"] = "b"
        response = self.client.patch("/api/person/{}/".format(person.uuid), created_person)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        self.client.get("/api/person/{}/".format(person.uuid))

        self._assert_person_activity(
            person_id=person.uuid,
            expected=[
                {
                    "user": {
                        "first_name": self.user.first_name,
                        "email": self.user.email,
                    },
                    "activity": "updated",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "Person",
                    "item_id": str(person.pk),
                    "detail": {
                        "changes": [
                            {
                                "type": "Person",
                                "action": "changed",
                                "field": "properties",
                                "before": None,
                                "after": None,
                            }
                        ],
                        "trigger": None,
                        "type": None,
                        "name": None,
                        "short_id": None,
                    },
                }
            ],
        )

    def test_activity_page_past_the_last_page_is_empty(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["1"],
            properties={"$browser": "whatever"},
            immediate=True,
        )
        created_person = self.client.get(f"/api/person/{person.uuid}/").json()
        created_person["properties"]["a"] = "b"
        self.client.patch(f"/api/person/{person.uuid}/", created_person)

        response = self.client.get("/api/person/activity?limit=100&page=2")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        page = response.json()
        self.assertEqual(page["results"], [])
        self.assertEqual(page["total_count"], 1)
        self.assertIsNone(page["next"])
        self.assertIsNotNone(page["previous"])

    @parameterized.expand(
        [
            ("junk_page", "page=not-a-number"),
            ("junk_limit", "limit=not-a-number"),
            ("page_below_one", "page=0"),
            ("limit_below_one", "limit=0"),
        ]
    )
    def test_activity_rejects_invalid_pagination_params(self, _name: str, query: str):
        response = self.client.get(f"/api/person/activity?{query}")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("junk_limit", "limit=not-a-number"),
            ("junk_offset", "offset=not-a-number"),
        ]
    )
    def test_list_rejects_non_integer_pagination_params(self, _name: str, query: str):
        response = self.client.get(f"/api/person/?{query}")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_csv_export(self):
        _create_person(
            team=self.team,
            distinct_ids=["1", "2", "3"],
            properties={"$browser": "whatever", "$os": "Mac OS X"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["4"],
            properties={"$browser": "whatever", "$os": "Windows"},
        )

        flush_persons_and_events()
        response = self.client.get("/api/person.csv")
        self.assertEqual(len(response.content.splitlines()), 3, response.content)

        response = self.client.get(
            "/api/person.csv?properties={}".format(json.dumps([{"key": "$os", "value": "Windows", "type": "person"}]))
        )
        self.assertEqual(len(response.content.splitlines()), 2)

        response = self.client.get("/api/person.csv?search=4&include_matched_fields=true")
        lines = response.content.splitlines()
        self.assertGreater(len(lines), 1)
        self.assertNotIn(b"matched_fields", lines[0])

    @override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_pagination_limit(self):
        created_ids = []

        for index in range(0, 19):
            created_ids.append(str(index + 100))
            create_person(  # creating without _create_person to guarentee created_at ordering
                team=self.team,
                distinct_ids=[str(index + 100)],
                properties={"$browser": "whatever", "$os": "Windows"},
            )

        # Very occasionally, a person might be deleted in postgres but not in Clickhouse due to network issues or whatever
        # In this case Clickhouse will return a user that then doesn't get returned by postgres.
        # We would return an empty "next" url.
        # Now we just return 9 people instead
        create_person_in_ch(team_id=self.team.pk, version=0)
        # The HogQL database build creates the revenue analytics row on a team's first query.
        # Create it here so the count below covers only the queries every request makes.
        get_or_create_team_extension(self.team, TeamRevenueAnalyticsConfig)

        returned_ids = []
        # The property-access-control feature check reuses the request's already-loaded team,
        # so listing persons no longer pays a per-request Team lookup (was 16). +1 for the
        # saved-expressions fetch in the HogQL database build. +1 each for the shared-database
        # kill-switch, projection kill-switch, properties-narrowing and flag-cache TTL instance
        # settings, cold-cache here but TTL-cached per worker in production. +1 for the organization's flag_evaluations mode
        # lookup in the HogQL database build. +1 for the MCP custom harness fetch in the HogQL database build, which later
        # requests read from Redis.
        with self.assertNumQueries(18):
            response = self.client.get("/api/person/?limit=10").json()
        self.assertEqual(len(response["results"]), 9)
        returned_ids += [x["distinct_ids"][0] for x in response["results"]]
        response_next = self.client.get(response["next"]).json()
        returned_ids += [x["distinct_ids"][0] for x in response_next["results"]]
        self.assertEqual(len(response_next["results"]), 10)

        created_ids.reverse()  # ids are returned in desc order
        self.assertEqual(returned_ids, created_ids, returned_ids)

        # 16 as above, plus the include_total counting queries (was 20); the count runs a second
        # HogQL database build, which pays the saved-expressions fetch again. +2 because each of
        # the two HogQL database builds looks up the organization's flag_evaluations mode. +1 for the
        # revenue analytics config, which each request reads on its own Team instance.
        with self.assertNumQueries(20):
            response_include_total = self.client.get("/api/person/?limit=10&include_total").json()
        self.assertEqual(response_include_total["count"], 20)  #  With `include_total`, the total count is returned too

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_pagination_no_gaps_or_duplicates_when_created_at_is_tied(self):
        # Bulk-created persons can share an identical created_at, so the `created_at DESC` ordering
        # falls to the `id DESC` tiebreaker. Page boundaries must stay disjoint and complete: every
        # person returned exactly once, with no gaps or duplicates across pages — the failure mode
        # that actually matters on this high-traffic paginated endpoint.
        uuids = [UUID(f"00000000-0000-0000-0000-0000000000{i:02d}") for i in range(1, 8)]
        for person_uuid in uuids:
            create_person(team=self.team, distinct_ids=[str(person_uuid)], uuid=person_uuid)

        expected = {str(person_uuid) for person_uuid in uuids}
        full = [row["id"] for row in self.client.get("/api/person/?limit=100").json()["results"]]
        self.assertEqual(set(full), expected)
        self.assertEqual(len(full), len(uuids))  # complete in a single page

        # Paging with a small limit must cover exactly the same set, once each.
        paged: list[str] = []
        url: Optional[str] = "/api/person/?limit=2"
        while url:
            page = self.client.get(url).json()
            paged += [row["id"] for row in page["results"]]
            url = page["next"]
        self.assertEqual(len(paged), len(uuids))  # no person lost or repeated at a page boundary
        self.assertEqual(set(paged), expected)  # union of pages == full set, gapless and dup-free

        with mock.patch.object(PersonLimitOffsetPagination, "max_limit", 3):
            capped = self.client.get("/api/person/?limit=100").json()
        self.assertEqual(len(capped["results"]), 3)
        self.assertIsNotNone(capped["next"])

    def test_retrieve_person(self):
        person = create_person(  # creating without _create_person to guarentee created_at ordering
            team=self.team, distinct_ids=["123456789"]
        )

        response = self.client.get(f"/api/person/{person.id}").json()

        assert response["id"] == person.id
        assert response["uuid"] == str(person.uuid)
        assert response["distinct_ids"] == ["123456789"]

    def test_retrieve_person_by_uuid(self):
        person = create_person(  # creating without _create_person to guarentee created_at ordering
            team=self.team, distinct_ids=["123456789"]
        )

        response = self.client.get(f"/api/person/{person.uuid}").json()

        assert response["id"] == person.id
        assert response["uuid"] == str(person.uuid)
        assert response["distinct_ids"] == ["123456789"]

    def test_retrieve_person_by_distinct_id_with_useful_error(self):
        response = self.client.get(f"/api/person/NOT_A_UUID").json()

        assert (
            response["detail"]
            == "The ID provided does not look like a personID. If you are using a distinctId, please use /persons?distinct_id=NOT_A_UUID instead."
        )

    def _get_person_activity(
        self,
        person_id: Optional[str] = None,
        *,
        expected_status: int = status.HTTP_200_OK,
    ):
        if person_id:
            url = f"/api/person/{person_id}/activity"
        else:
            url = f"/api/person/activity"

        activity = self.client.get(url)
        self.assertEqual(activity.status_code, expected_status)
        return activity.json()

    def _assert_person_activity(self, person_id: Optional[str], expected: list[dict]):
        activity_response = self._get_person_activity(person_id)

        activity: list[dict] = activity_response["results"]
        for item in activity:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)
        self.maxDiff = None
        self.assertCountEqual(activity, expected)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_delete_events_only(self):
        person = _create_person(
            team=self.team,
            distinct_ids=["person_1", "anonymous_id"],
            properties={"$os": "Chrome"},
            immediate=True,
        )
        _create_event(event="test", team=self.team, distinct_id="person_1")
        _create_event(event="test", team=self.team, distinct_id="anonymous_id")
        _create_event(event="test", team=self.team, distinct_id="someone_else")

        flush_persons_and_events()

        response = self.client.post(f"/api/person/{person.uuid}/delete_events/")

        assert response.status_code == status.HTTP_202_ACCEPTED
        assert response.content == b""  # Empty response

        # Person still exists
        self.assertIsNotNone(get_person_by_uuid(self.team.pk, str(person.uuid)))

        # async deletion scheduled
        async_deletion = cast(AsyncDeletion, AsyncDeletion.objects.filter(team_id=self.team.id).first())
        assert async_deletion.deletion_type == DeletionType.Person
        assert async_deletion.key == str(person.uuid)
        assert async_deletion.delete_verified_at is None

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_delete_person_events_not_found(self):
        # Use a valid UUID that doesn't exist in the database
        non_existent_uuid = "11111111-1111-1111-1111-111111111111"

        response = self.client.post(f"/api/person/{non_existent_uuid}/delete_events/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json()["detail"] == "Person not found."

    def test_batch_by_distinct_ids_happy_path(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["user_1"],
            properties={"email": "user1@example.com"},
            immediate=True,
        )
        _create_person(
            team=self.team,
            distinct_ids=["user_2"],
            properties={"email": "user2@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": ["user_1", "user_2"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertIn("user_1", results)
        self.assertIn("user_2", results)
        self.assertEqual(results["user_1"]["properties"]["email"], "user1@example.com")
        self.assertEqual(results["user_2"]["properties"]["email"], "user2@example.com")

    def test_batch_by_distinct_ids_caps_distinct_ids_at_ten(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=[f"id_{i}" for i in range(12)],
            properties={"email": "many@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": ["id_0"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertIn("id_0", results)
        self.assertLessEqual(len(results["id_0"]["distinct_ids"]), 10)

    def test_batch_by_distinct_ids_missing_ids(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["existing_user"],
            properties={"email": "exists@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": ["existing_user", "nonexistent_1", "nonexistent_2"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertIn("existing_user", results)
        self.assertNotIn("nonexistent_1", results)
        self.assertNotIn("nonexistent_2", results)

    def test_batch_by_distinct_ids_same_person_multiple_ids(self) -> None:
        _create_person(
            team=self.team,
            distinct_ids=["id_a", "id_b"],
            properties={"email": "multi@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": ["id_a", "id_b"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertIn("id_a", results)
        self.assertIn("id_b", results)
        self.assertEqual(results["id_a"]["uuid"], results["id_b"]["uuid"])

    def test_batch_by_distinct_ids_empty_list(self) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": []},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], {})

    def test_batch_by_distinct_ids_invalid_input(self) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": "not_a_list"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["results"], {})

    def test_batch_by_distinct_ids_cross_team_isolation(self) -> None:
        other_org, _, _ = Organization.objects.bootstrap(None, name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        _create_person(
            team=other_team,
            distinct_ids=["other_team_user"],
            properties={"email": "other@example.com"},
            immediate=True,
        )
        _create_person(
            team=self.team,
            distinct_ids=["my_team_user"],
            properties={"email": "mine@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": ["my_team_user", "other_team_user"]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertIn("my_team_user", results)
        self.assertNotIn("other_team_user", results)

    def test_batch_by_distinct_ids_truncates_at_max_batch_size(self) -> None:
        distinct_ids = [f"user_{i}" for i in range(201)]

        _create_person(
            team=self.team,
            distinct_ids=[distinct_ids[200]],
            properties={"email": "last@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/batch_by_distinct_ids/",
            {"distinct_ids": distinct_ids},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]
        self.assertNotIn(distinct_ids[200], results)


class TestTagClientQueryId(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_query_tags()

    @parameterized.expand(
        [
            ("uuid", "5d92fb51-5088-45e8-91b2-843aef3d69bd"),
            ("underscores", "req_1_alice"),
            ("at the length limit", "a" * 128),
        ]
    )
    def test_names_the_clickhouse_query(self, _name: str, client_query_id: str) -> None:
        tag_client_query_id(client_query_id)
        self.assertEqual(get_query_tag_value("client_query_id"), client_query_id)

    def test_ignores_a_missing_id(self) -> None:
        tag_client_query_id(None)
        self.assertIsNone(get_query_tag_value("client_query_id"))

    def test_rejects_an_id_past_the_length_limit(self) -> None:
        with self.assertRaises(ValidationError):
            tag_client_query_id("a" * 129)
        self.assertIsNone(get_query_tag_value("client_query_id"))


class TestPersonFromClickhouse(TestPerson):
    @override_settings(PERSON_ON_EVENTS_V2_OVERRIDE=False)
    def test_pagination_limit(self):
        created_ids = []

        for index in range(0, 19):
            created_ids.append(str(index + 100))
            create_person(  # creating without _create_person to guarentee created_at ordering
                team=self.team,
                distinct_ids=[str(index + 100)],
                properties={"$browser": "whatever", "$os": "Windows"},
            )
        returned_ids = []
        response = self.client.get("/api/person/?limit=10").json()
        self.assertEqual(len(response["results"]), 10)
        returned_ids += [x["distinct_ids"][0] for x in response["results"]]
        response_next = self.client.get(response["next"]).json()
        returned_ids += [x["distinct_ids"][0] for x in response_next["results"]]
        self.assertEqual(len(response_next["results"]), 9)

        created_ids.reverse()  # ids are returned in desc order
        self.assertEqual(returned_ids, created_ids, returned_ids)

        response_include_total = self.client.get("/api/person/?limit=10&include_total").json()
        self.assertEqual(response_include_total["count"], 19)  #  With `include_total`, the total count is returned too


class TestPersonBatchRestrictedProperties(ClickhouseTestMixin, APIBaseTest):
    # Regression: batch_by_distinct_ids / batch_by_uuids built MinimalPersonSerializer with a bare
    # {"get_team": ...} context, skipping get_serializer_context() — so restricted_person_properties
    # was never injected and field-level access control was bypassed. The single-person GET path
    # strips restricted properties; the batch paths must too.
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        restricted = PropertyDefinition.objects.create(
            team=self.team, name="ssn", property_type="String", type=PropertyDefinition.Type.PERSON
        )
        # A default rule (no member/role) restricts the property for the default test user, a plain MEMBER.
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=restricted, access_level=PropertyAccessLevel.NONE.value
        )

    @parameterized.expand(["batch_by_distinct_ids", "batch_by_uuids"])
    def test_batch_endpoint_strips_restricted_person_properties(self, action: str) -> None:
        person = _create_person(
            team=self.team,
            distinct_ids=["restricted_user"],
            properties={"email": "visible@example.com", "ssn": "123-45-6789"},
            immediate=True,
        )
        flush_persons_and_events()

        if action == "batch_by_distinct_ids":
            body: dict[str, list[str]] = {"distinct_ids": ["restricted_user"]}
            result_key = "restricted_user"
        else:
            body = {"uuids": [str(person.uuid)]}
            result_key = str(person.uuid)

        response = self.client.post(
            f"/api/environments/{self.team.id}/persons/{action}/",
            body,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        properties = response.json()["results"][result_key]["properties"]
        self.assertEqual(properties.get("email"), "visible@example.com")
        self.assertNotIn("ssn", properties)

    @parameterized.expand(
        [
            ("restricted_user", None, False),
            ("allowed_user", PropertyAccessLevel.READ, True),
        ]
    )
    def test_properties_at_time_respects_property_access_control(
        self, _name: str, member_access_level: Optional[PropertyAccessLevel], ssn_visible: bool
    ) -> None:
        if member_access_level is not None:
            PropertyAccessControl.objects.create(
                team=self.team,
                property_definition=PropertyDefinition.objects.get(team=self.team, name="ssn"),
                organization_member=self.organization_membership,
                access_level=member_access_level.value,
            )

        _create_person(
            team=self.team,
            distinct_ids=["pit_user"],
            properties={"email": "visible@example.com", "ssn": "123-45-6789"},
            immediate=True,
        )
        _create_event(
            event="$set",
            team=self.team,
            distinct_id="pit_user",
            properties={"$set": {"email": "visible@example.com", "ssn": "123-45-6789"}},
            timestamp="2024-06-01T10:00:00Z",
        )
        _create_event(
            event="$set_once",
            team=self.team,
            distinct_id="pit_user",
            properties={"$set_once": {"ssn": "999-99-9999", "plan": "free"}},
            timestamp="2024-06-01T09:00:00Z",
        )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/environments/{self.team.id}/persons/properties_at_time/",
            {"distinct_id": "pit_user", "timestamp": "2024-06-01T12:00:00Z", "include_set_once": "true"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        properties = response.json()["properties"]
        self.assertEqual(properties.get("email"), "visible@example.com")
        self.assertEqual(properties.get("plan"), "free")
        if ssn_visible:
            self.assertEqual(properties.get("ssn"), "123-45-6789")
        else:
            self.assertNotIn("ssn", properties)
            self.assertNotIn("123-45-6789", response.content.decode())
            self.assertNotIn("999-99-9999", response.content.decode())

    def test_properties_at_time_hides_nested_restricted_property(self) -> None:
        self._restrict_person_property("profile.tax_id")
        _create_person(team=self.team, distinct_ids=["pit_nested"], properties={}, immediate=True)
        _create_event(
            event="$set",
            team=self.team,
            distinct_id="pit_nested",
            properties={"$set": {"profile": {"tax_id": "T-1", "plan": "pro"}}},
            timestamp="2024-06-01T10:00:00Z",
        )
        flush_persons_and_events()

        response = self.client.get(
            f"/api/environments/{self.team.id}/persons/properties_at_time/",
            {"distinct_id": "pit_nested", "timestamp": "2024-06-01T12:00:00Z"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["properties"], {"profile": {"plan": "pro"}})
        self.assertNotIn("T-1", response.content.decode())

    @mock.patch("posthog.models.person.point_in_time_properties.execute_hogql_query")
    def test_properties_at_time_passes_requesting_user_to_hogql(self, mock_execute_hogql_query) -> None:
        mock_execute_hogql_query.return_value = mock.Mock(results=[])
        _create_person(team=self.team, distinct_ids=["pit_user"], properties={}, immediate=True)
        flush_persons_and_events()

        response = self.client.get(
            f"/api/environments/{self.team.id}/persons/properties_at_time/",
            {"distinct_id": "pit_user", "timestamp": "2024-06-01T12:00:00Z"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        kwargs = mock_execute_hogql_query.call_args.kwargs
        self.assertEqual(kwargs["user"], self.user)
        self.assertEqual(kwargs["context"].user, self.user)

    def test_list_filter_and_total_apply_a_member_scoped_restriction(self) -> None:
        tier = PropertyDefinition.objects.create(
            team=self.team, name="tier", property_type="String", type=PropertyDefinition.Type.PERSON
        )
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=tier,
            organization_member=self.organization_membership,
            access_level=PropertyAccessLevel.NONE.value,
        )
        _create_person(team=self.team, distinct_ids=["gold_user"], properties={"tier": "gold"}, immediate=True)
        flush_persons_and_events()
        filters = json.dumps([{"key": "tier", "value": "gold", "type": "person", "operator": "exact"}])

        response = self.client.get("/api/person/", {"properties": filters, "include_total": ""})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["results"], [])
        self.assertEqual(response.json()["count"], 0)

    @parameterized.expand(
        [
            ("person_read_cannot_run_hogql_filter", ["person:read"], status.HTTP_403_FORBIDDEN),
            ("query_read_can_run_hogql_filter", ["person:read", "query:read"], status.HTTP_200_OK),
        ]
    )
    def test_hogql_property_filter_needs_query_read_scope(self, _name, scopes, expected_status) -> None:
        key = self.create_personal_api_key_with_scopes(scopes)
        filters = json.dumps([{"type": "hogql", "key": "1 = 1"}])

        response = self.client.get(
            f"/api/environments/{self.team.id}/persons/",
            {"properties": filters},
            headers={"authorization": f"Bearer {key}"},
        )

        self.assertEqual(response.status_code, expected_status, response.content)

    def test_search_does_not_tag_a_restricted_property(self) -> None:
        email = PropertyDefinition.objects.create(
            team=self.team, name="email", property_type="String", type=PropertyDefinition.Type.PERSON
        )
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=email, access_level=PropertyAccessLevel.NONE.value
        )
        _create_person(
            team=self.team,
            distinct_ids=["hidden@example.com"],
            properties={"email": "hidden@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        response = self.client.get("/api/person/?search=hidden@example.com&include_matched_fields=true")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [(result["properties"], result["matched_fields"]) for result in response.json()["results"]],
            [({}, ["distinct_id"])],
        )

    def _restrict_person_property(self, name: str) -> None:
        definition = PropertyDefinition.objects.create(
            team=self.team, name=name, property_type="String", type=PropertyDefinition.Type.PERSON
        )
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=definition, access_level=PropertyAccessLevel.NONE.value
        )

    def test_nested_restriction_hides_child_value(self) -> None:
        self._restrict_person_property("profile.tax_id")
        person = _create_person(
            team=self.team,
            distinct_ids=["nested_user"],
            properties={
                "profile": {"tax_id": "T-1", "plan": "pro"},
                "accounts": [{"id": 1}],
                "profile.tax_id": "T-1",
            },
            immediate=True,
        )
        flush_persons_and_events()

        retrieved = self.client.get(f"/api/environments/{self.team.id}/persons/{person.uuid}/")
        listed = self.client.get(f"/api/environments/{self.team.id}/persons/")

        self.assertEqual(retrieved.status_code, status.HTTP_200_OK)
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        expected = {"profile": {"plan": "pro"}, "accounts": [{"id": 1}]}
        self.assertEqual(retrieved.json()["properties"], expected)
        self.assertEqual([result["properties"] for result in listed.json()["results"]], [expected])

    def test_display_name_skips_restricted_property(self) -> None:
        self._restrict_person_property("email")
        person = _create_person(
            team=self.team,
            distinct_ids=["display_user"],
            properties={"email": "hidden@example.com"},
            immediate=True,
        )
        flush_persons_and_events()

        retrieved = self.client.get(f"/api/environments/{self.team.id}/persons/{person.uuid}/")
        listed = self.client.get(f"/api/environments/{self.team.id}/persons/")

        self.assertEqual(retrieved.json()["name"], "display_user")
        self.assertEqual([result["name"] for result in listed.json()["results"]], ["display_user"])

    def test_values_for_parent_of_restricted_property_are_empty(self) -> None:
        self._restrict_person_property("profile.tax_id")

        response = self.client.get("/api/person/values/?key=profile")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"results": [], "refreshing": False})
