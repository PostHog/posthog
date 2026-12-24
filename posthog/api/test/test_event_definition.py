import dataclasses
from datetime import datetime, timedelta
from typing import Any, Optional, cast
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, run_clickhouse_statement_in_parallel
from unittest.mock import ANY, patch

from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import dateutil.parser
from parameterized import parameterized
from rest_framework import status

from posthog.api.event_definition import (
    DEFINITION_USAGE_SECTION_FLAG,
    create_event_definitions_count_sql,
    create_event_definitions_sql,
)
from posthog.api.test.test_organization import create_organization
from posthog.api.test.test_team import create_team
from posthog.api.test.test_user import create_user
from posthog.constants import EventDefinitionType
from posthog.hogql_queries.utils.event_usage import EVENT_USAGE_APP_SOURCE
from posthog.models import ActivityLog, Organization, Tag, Team
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.taxonomy import definition_search
from posthog.test.fixtures import create_app_metric2

from products.actions.backend.facade.testing import create_action
from products.event_definitions.backend.models import EventDefinition


@time_machine.travel("2020-01-02", tick=False)
class TestEventDefinitionAPI(APIBaseTest):
    demo_team: Team = None  # type: ignore

    EXPECTED_EVENT_DEFINITIONS: list[dict[str, Any]]

    @classmethod
    def setUpTestData(cls):
        cls.organization = create_organization(name="test org")
        cls.demo_team = create_team(organization=cls.organization)
        cls.user = create_user("user", "pass", cls.organization)

        cls.EXPECTED_EVENT_DEFINITIONS = [
            {"name": "installed_app", "last_seen_at": datetime.now() - timedelta(days=1)},
            {"name": "rated_app", "last_seen_at": datetime.now() - timedelta(days=12)},
            {"name": "purchase", "last_seen_at": datetime.now() - timedelta(days=3)},
            {"name": "entered_free_trial", "last_seen_at": datetime.now() - timedelta(hours=1)},
            {"name": "watched_movie", "last_seen_at": None},
            {"name": "$pageview", "last_seen_at": datetime.now() - timedelta(hours=1, minutes=4)},
        ]

        for event_definition in cls.EXPECTED_EVENT_DEFINITIONS:
            create_event_definitions(event_definition, team_id=cls.demo_team.pk)
            capture_event(
                event=EventFixture(
                    event=event_definition["name"],
                    team_id=cls.demo_team.pk,
                    distinct_id="abc",
                    timestamp=datetime(2020, 1, 1),
                    properties={},
                )
            )

    def test_list_event_definitions(self):
        response = self.client.get("/api/projects/@current/event_definitions/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == len(self.EXPECTED_EVENT_DEFINITIONS)
        assert len(response.json()["results"]) == len(self.EXPECTED_EVENT_DEFINITIONS)

        for item in self.EXPECTED_EVENT_DEFINITIONS:
            response_item: dict[str, Any] = next(
                (_i for _i in response.json()["results"] if _i["name"] == item["name"]),
                {},
            )
            assert abs((dateutil.parser.isoparse(response_item["created_at"]) - timezone.now()).total_seconds()) < 1

    def test_list_event_definitions_scopes_by_project_across_environments(self):
        # Rows written before the project backfill have project_id NULL and scope by team_id; rows written
        # since carry project_id. Both must be visible from any environment of the project, and a sibling
        # project's rows must not. Guards the scope predicate against a rewrite to only one of the columns.
        other_env = Team.objects.create(
            organization=self.organization, project_id=self.demo_team.project_id, name="staging env"
        )
        other_project_team = create_team(organization=self.organization)
        EventDefinition.objects.create(team=other_env, project_id=self.demo_team.project_id, name="from_other_env")
        EventDefinition.objects.create(
            team=other_project_team, project_id=other_project_team.project_id, name="from_other_project"
        )

        response = self.client.get("/api/projects/@current/event_definitions/")

        assert response.status_code == status.HTTP_200_OK
        result_names = {r["name"] for r in response.json()["results"]}
        assert "from_other_env" in result_names
        assert "from_other_project" not in result_names
        assert {d["name"] for d in self.EXPECTED_EVENT_DEFINITIONS} <= result_names

    def test_list_event_definitions_with_excluded_properties(self):
        response = self.client.get(
            '/api/projects/@current/event_definitions/?excluded_properties=["installed_app", "purchase"]'
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == len(self.EXPECTED_EVENT_DEFINITIONS) - 2
        result_names = [r["name"] for r in response.json()["results"]]
        assert "installed_app" not in result_names
        assert "purchase" not in result_names

    @parameterized.expand(
        [
            (f"{name}_{'large' if large_project else 'small'}", search, filters, expected_names, large_project)
            for name, search, filters, expected_names in [
                ("disabled", "pgeview", {}, []),
                ("fallback", "pgeview", {"fuzzy_search": "true"}, ["$pageview"]),
                (
                    "excluded",
                    "pgeview",
                    {"fuzzy_search": "true", "excluded_properties": '["$pageview"]'},
                    [],
                ),
                ("exact_first", "page", {"fuzzy_search": "true"}, ["$pageview"]),
                ("event_type", "pgeview", {"fuzzy_search": "true", "event_type": "event_custom"}, []),
            ]
            for large_project in (False, True)
        ]
    )
    def test_list_event_definitions_fuzzy_fallback(
        self, _name: str, search: str, filters: dict[str, str], expected_names: list[str], large_project: bool
    ) -> None:
        cache.clear()
        with (
            patch.object(
                definition_search,
                "PROJECT_SCAN_MAX_DEFINITIONS",
                2 if large_project else definition_search.PROJECT_SCAN_MAX_DEFINITIONS,
            ),
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get("/api/projects/@current/event_definitions/", data={"search": search, **filters})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == len(expected_names)
        assert [item["name"] for item in response.json()["results"]] == expected_names
        # The global trigram index reads every tenant's posting lists, so only a large project may use it.
        if filters.get("fuzzy_search") and search == "pgeview":
            fuzzy_sql = " ".join(q["sql"] for q in captured.captured_queries if "pgeview" in q["sql"])
            assert ("show_limit()" in fuzzy_sql) is not large_project

    def test_list_event_definitions_fuzzy_fallback_scopes_by_project(self) -> None:
        other_project_team = create_team(organization=self.organization)
        EventDefinition.objects.create(team=other_project_team, name="pgeview")

        response = self.client.get(
            "/api/projects/@current/event_definitions/", data={"search": "pgeview", "fuzzy_search": "true"}
        )

        assert response.status_code == status.HTTP_200_OK
        assert [item["name"] for item in response.json()["results"]] == ["$pageview"]

    @parameterized.expand(
        [
            ("boolean", "true"),
            ("number", "5"),
            ("object", '{"a": 1}'),
        ]
    )
    def test_list_event_definitions_ignores_non_list_tags_filter(self, _name, tags_value):
        response = self.client.get("/api/projects/@current/event_definitions/", data={"tags": tags_value})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == len(self.EXPECTED_EVENT_DEFINITIONS)

    def test_list_event_definitions_filtered_by_tag_pages_in_sql(self):
        # The tag filter used to read every definition in the project to collect ids. It now pages in
        # SQL, so the page has to stay bounded, the count has to cover every match, and a definition
        # that carries two of the filtered tags must still appear once.
        bulk_url = f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/"
        tagged_names = ["installed_app", "purchase"]
        ids = [str(EventDefinition.objects.get(team=self.demo_team, name=name).id) for name in tagged_names]
        self.client.post(bulk_url, {"ids": ids, "action": "add", "tags": ["billing"]})
        self.client.post(bulk_url, {"ids": ids[:1], "action": "add", "tags": ["revenue"]})

        response = self.client.get(
            f"/api/projects/{self.demo_team.pk}/event_definitions/",
            data={"tags": '["billing", "revenue"]', "limit": "1"},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["count"] == len(tagged_names)
        assert [result["name"] for result in response.json()["results"]] == ["installed_app"]

    @parameterized.expand(
        [
            ("limit", "limit=9223372036854775808"),
            ("offset", "offset=9223372036854775808"),
        ]
    )
    def test_list_event_definitions_accepts_out_of_range_bigint_pagination(self, _name, query_string):
        response = self.client.get(f"/api/projects/@current/event_definitions/?{query_string}")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == len(self.EXPECTED_EVENT_DEFINITIONS)

    def test_list_event_definitions_caps_the_limit_for_rows_and_next_link(self):
        with patch("posthog.api.event_definition.CappedCountLimitOffsetPagination.max_limit", 2):
            response = self.client.get("/api/projects/@current/event_definitions/?limit=5")

        body = response.json()
        assert response.status_code == status.HTTP_200_OK, body
        assert len(body["results"]) == 2
        assert "offset=2" in body["next"]
        assert "limit=2" in body["next"]

    @parameterized.expand(
        [
            ("repeated", "names=installed_app&names=purchase&names=missing_event"),
            ("comma_separated", "names=installed_app,purchase,missing_event"),
        ]
    )
    def test_list_event_definitions_with_exact_names(self, _name, query_string):
        response = self.client.get(f"/api/projects/@current/event_definitions/?{query_string}")

        assert response.status_code == status.HTTP_200_OK
        assert {result["name"] for result in response.json()["results"]} == {"installed_app", "purchase"}

    @parameterized.expand(
        [
            (
                "ordering=name",
                [
                    ("$pageview", "2020-01-01T22:56:00Z"),
                    ("entered_free_trial", "2020-01-01T23:00:00Z"),
                    ("installed_app", "2020-01-01T00:00:00Z"),
                    ("purchase", "2019-12-30T00:00:00Z"),
                    ("rated_app", "2019-12-21T00:00:00Z"),
                    ("watched_movie", None),
                ],
            ),
            (
                "ordering=-name",
                [
                    ("watched_movie", None),
                    ("rated_app", "2019-12-21T00:00:00Z"),
                    ("purchase", "2019-12-30T00:00:00Z"),
                    ("installed_app", "2020-01-01T00:00:00Z"),
                    ("entered_free_trial", "2020-01-01T23:00:00Z"),
                    ("$pageview", "2020-01-01T22:56:00Z"),
                ],
            ),
            (
                "ordering=-last_seen_at::date&ordering=name",
                [
                    ("$pageview", "2020-01-01T22:56:00Z"),
                    ("entered_free_trial", "2020-01-01T23:00:00Z"),
                    ("installed_app", "2020-01-01T00:00:00Z"),
                    ("purchase", "2019-12-30T00:00:00Z"),
                    ("rated_app", "2019-12-21T00:00:00Z"),
                    ("watched_movie", None),
                ],
            ),
            (
                "ordering=-last_seen_at::date&ordering=-name",
                [
                    ("installed_app", "2020-01-01T00:00:00Z"),
                    ("entered_free_trial", "2020-01-01T23:00:00Z"),
                    ("$pageview", "2020-01-01T22:56:00Z"),
                    ("purchase", "2019-12-30T00:00:00Z"),
                    ("rated_app", "2019-12-21T00:00:00Z"),
                    ("watched_movie", None),
                ],
            ),
            (
                "ordering=-last_seen_at::date",
                [
                    ("$pageview", "2020-01-01T22:56:00Z"),
                    ("entered_free_trial", "2020-01-01T23:00:00Z"),
                    ("installed_app", "2020-01-01T00:00:00Z"),
                    ("purchase", "2019-12-30T00:00:00Z"),
                    ("rated_app", "2019-12-21T00:00:00Z"),
                    ("watched_movie", None),
                ],
            ),
            (
                # The generated client joins `ordering: string[]` with commas.
                "ordering=-last_seen_at::date,-name",
                [
                    ("installed_app", "2020-01-01T00:00:00Z"),
                    ("entered_free_trial", "2020-01-01T23:00:00Z"),
                    ("$pageview", "2020-01-01T22:56:00Z"),
                    ("purchase", "2019-12-30T00:00:00Z"),
                    ("rated_app", "2019-12-21T00:00:00Z"),
                    ("watched_movie", None),
                ],
            ),
        ]
    )
    def test_list_event_definitions_ordering(self, query_params, expected_results):
        response = self.client.get(f"/api/projects/@current/event_definitions/?{query_params}")
        assert response.status_code == status.HTTP_200_OK
        assert [(r["name"], r["last_seen_at"]) for r in response.json()["results"]] == expected_results

    @parameterized.expand(
        [
            (
                "above_the_name_threshold_pages_by_name",
                "",
                2,
                [
                    "$pageview",
                    "aardvark",
                    "entered_free_trial",
                    "installed_app",
                    "purchase",
                    "rated_app",
                    "watched_movie",
                ],
            ),
            (
                "below_the_name_threshold_keeps_recency",
                "",
                100,
                [
                    "$pageview",
                    "entered_free_trial",
                    "installed_app",
                    "purchase",
                    "rated_app",
                    "aardvark",
                    "watched_movie",
                ],
            ),
            (
                "explicit_order_is_kept",
                "?ordering=-name",
                2,
                [
                    "watched_movie",
                    "rated_app",
                    "purchase",
                    "installed_app",
                    "entered_free_trial",
                    "aardvark",
                    "$pageview",
                ],
            ),
            (
                "unknown_ordering_field_is_not_explicit",
                "?ordering=event",
                2,
                [
                    "$pageview",
                    "aardvark",
                    "entered_free_trial",
                    "installed_app",
                    "purchase",
                    "rated_app",
                    "watched_movie",
                ],
            ),
            (
                "only_stale_keeps_the_bounded_path",
                "?only_stale=true",
                2,
                ["$pageview", "aardvark", "entered_free_trial", "installed_app", "purchase", "rated_app"],
            ),
        ]
    )
    def test_large_project_default_order_and_capped_count(
        self, _name: str, query_string: str, name_order_min: int, expected_names: list[str]
    ):
        # Last seen before every fixture, so recency and name order disagree about where it goes.
        create_event_definitions(
            {"name": "aardvark", "last_seen_at": datetime.now() - timedelta(days=200)}, team_id=self.demo_team.pk
        )
        # The project's size is cached per project, so an earlier request in this class must not decide it.
        cache.clear()
        with (
            patch.object(definition_search, "PROJECT_SCAN_MAX_DEFINITIONS", 2),
            patch.object(definition_search, "NAME_ORDER_MIN_DEFINITIONS", name_order_min),
            patch("posthog.api.event_definition.LARGE_PROJECT_COUNT_CAP", 3),
            usage_section_flag(True),
        ):
            response = self.client.get(f"/api/projects/@current/event_definitions/{query_string}")

        assert response.status_code == status.HTTP_200_OK
        assert [r["name"] for r in response.json()["results"]] == expected_names
        assert response.json()["count"] == 3
        assert response.json()["count_is_capped"] is True

    @parameterized.expand(
        [
            ("search", {"search": "app"}, 2, True),
            # Postgres applies the stale cutoff with its own clock, which time_machine does not freeze, so every
            # dated fixture is stale and only the never-seen definition remains.
            ("exclude_stale", {"exclude_stale": "true"}, 1, False),
            ("verified", {"verified": "true"}, 1, False),
            ("names", {"names": "installed_app,purchase"}, 2, False),
            ("tags", {"tags": '["billing"]'}, 2, False),
            ("posthog_events", {"event_type": "event_posthog"}, 1, False),
        ]
    )
    def test_large_project_sparse_filter_counts_exactly(
        self, _name: str, query: dict[str, str], expected_count: int, sizes_the_project: bool
    ):
        ids = [str(EventDefinition.objects.get(team=self.demo_team, name=n).id) for n in ("installed_app", "purchase")]
        self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/",
            {"ids": ids, "action": "add", "tags": ["billing"]},
        )
        cache.clear()
        with (
            patch.object(definition_search, "PROJECT_SCAN_MAX_DEFINITIONS", 2),
            patch.object(definition_search, "NAME_ORDER_MIN_DEFINITIONS", 2),
            patch("posthog.api.event_definition.LARGE_PROJECT_COUNT_CAP", 1),
        ):
            response = self.client.get("/api/projects/@current/event_definitions/", data=query)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["count"] == expected_count
        assert response.json()["count_is_capped"] is False
        size_cache_key = f"taxonomy_definition_count:posthog_eventdefinition:{self.demo_team.project_id}"
        assert (cache.get(size_cache_key) is not None) is sizes_the_project

    def test_capped_count_is_flagged_and_still_pages(self):
        cache.clear()
        with (
            patch.object(definition_search, "PROJECT_SCAN_MAX_DEFINITIONS", 2),
            patch("posthog.api.event_definition.LARGE_PROJECT_COUNT_CAP", 3),
        ):
            response = self.client.get("/api/projects/@current/event_definitions/?limit=3")

        body = response.json()
        assert response.status_code == status.HTTP_200_OK
        assert body["count"] == 3
        assert body["count_is_capped"] is True
        assert len(body["results"]) == 3
        assert body["next"] is not None

    def test_capped_count_pages_more_than_one_page_past_the_cap(self):
        cache.clear()
        with (
            patch.object(definition_search, "PROJECT_SCAN_MAX_DEFINITIONS", 2),
            patch("posthog.api.event_definition.LARGE_PROJECT_COUNT_CAP", 1),
        ):
            offsets = [
                self.client.get(f"/api/projects/@current/event_definitions/?limit=1&offset={o}") for o in (1, 2, 3)
            ]

        for response in offsets:
            assert response.status_code == status.HTTP_200_OK
            assert len(response.json()["results"]) == 1, response.json()
            assert response.json()["next"] is not None

    def test_uncapped_count_reports_the_flag_as_false(self):
        cache.clear()
        response = self.client.get("/api/projects/@current/event_definitions/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count_is_capped"] is False

    @patch("posthoganalytics.capture")
    def test_delete_event_definition(self, mock_capture):
        event_definition: EventDefinition = EventDefinition.objects.create(team=self.demo_team, name="test_event")
        response = self.client.delete(f"/api/projects/@current/event_definitions/{event_definition.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert EventDefinition.objects.filter(id=event_definition.id).count() == 0
        mock_capture.assert_called_once_with(
            distinct_id=self.user.distinct_id,
            event="event definition deleted",
            properties={
                "source": ANY,
                "$current_url": ANY,
                "$host": ANY,
                "$pathname": ANY,
                "$session_id": ANY,
                "was_impersonated": ANY,
                "access_method": ANY,
                "user_agent": ANY,
                "mcp_user_agent": ANY,
                "mcp_client_name": ANY,
                "mcp_client_version": ANY,
                "mcp_protocol_version": ANY,
                "mcp_oauth_client_name": ANY,
                "$set_once": ANY,
                "name": "test_event",
            },
            groups={
                "instance": ANY,
                "organization": str(self.organization.id),
                "project": str(self.demo_team.uuid),
            },
            send_feature_flags=False,
        )

        activity_log: Optional[ActivityLog] = ActivityLog.objects.filter(scope="EventDefinition").first()
        assert activity_log is not None
        assert activity_log.activity == "deleted"
        assert activity_log.item_id == str(event_definition.id)
        assert activity_log.scope == "EventDefinition"
        assert activity_log.detail is not None
        assert activity_log.detail["name"] == str(event_definition.name)

    def test_pagination_of_event_definitions(self):
        EventDefinition.objects.bulk_create(
            [EventDefinition(team=self.demo_team, name=f"z_event_{i}") for i in range(1, 301)]
        )

        response = self.client.get("/api/projects/@current/event_definitions/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 306
        assert len(response.json()["results"]) == 100  # Default page size
        assert response.json()["results"][0]["name"] == "$pageview"
        assert response.json()["results"][1]["name"] == "entered_free_trial"

        event_checkpoints = [
            184,
            274,
            94,
        ]  # Because Postgres's sorter does this: event_1; event_100, ..., event_2, event_200, ..., it's
        # easier to deterministically set the expected events

        for i in range(0, 3):
            response = self.client.get(response.json()["next"])
            assert response.status_code == status.HTTP_200_OK

            assert response.json()["count"] == 306
            assert len(response.json()["results"]) == (100 if i < 2 else 6)  # Each page has 100 except the last one
            assert response.json()["results"][0]["name"] == f"z_event_{event_checkpoints[i]}"

        EventDefinition.objects.bulk_create(
            [
                EventDefinition(team=self.demo_team, name="checkout_step_alpha"),
                EventDefinition(team=self.demo_team, name="checkout_step_beta"),
            ]
        )
        response = self.client.get(
            "/api/projects/@current/event_definitions/",
            data={"search": "checkuot_step", "fuzzy_search": "true", "limit": "1", "offset": "1"},
        )
        assert response.json()["count"] == 2
        assert len(response.json()["results"]) == 1

    def test_list_reads_only_the_requested_page_from_postgres(self):
        EventDefinition.objects.bulk_create(
            [EventDefinition(team=self.demo_team, name=f"z_event_{i}") for i in range(1, 301)]
        )

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get("/api/projects/@current/event_definitions/?limit=10")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 306
        # The large-project probe is a bounded count that also orders by name, so only the page fetches count here.
        page_fetches = [
            query["sql"]
            for query in captured.captured_queries
            if "FROM posthog_eventdefinition" in query["sql"]
            and "ORDER BY" in query["sql"]
            and "count(*)" not in query["sql"]
        ]
        assert page_fetches
        assert all("LIMIT 10" in sql for sql in page_fetches)

        expected_names = sorted(f"z_event_{i}" for i in range(1, 301))
        for offset in (0, 11, 300, 301):
            with self.subTest(offset=offset):
                response = self.client.get(
                    "/api/projects/@current/event_definitions/",
                    data={"search": "z_event", "ordering": "-last_seen_at", "limit": 10, "offset": offset},
                )
                assert response.status_code == status.HTTP_200_OK
                assert response.json()["count"] == 300
                assert [row["name"] for row in response.json()["results"]] == expected_names[offset : offset + 10]

        response = self.client.get("/api/projects/@current/event_definitions/?search=missing_event&limit=10")
        assert response.json()["count"] == 0
        assert response.json()["results"] == []

    def test_cant_see_event_definitions_for_another_team(self):
        org = Organization.objects.create(name="Separate Org")
        team = Team.objects.create(organization=org, name="Default Project")

        EventDefinition.objects.create(team=team, name="should_be_invisible")

        response = self.client.get("/api/projects/@current/event_definitions/")
        assert response.status_code == status.HTTP_200_OK
        for item in response.json()["results"]:
            assert "should_be_invisible" not in item["name"]

        # Also can't fetch for a team to which the user doesn't have permissions
        response = self.client.get(f"/api/projects/{team.pk}/event_definitions/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json() == self.permission_denied_response("You don't have access to the project.")

    def test_query_event_definitions(self):
        # Regular search
        response = self.client.get("/api/projects/@current/event_definitions/?search=app")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2  # rated app, installed app

        # Search should be case insensitive
        response = self.client.get("/api/projects/@current/event_definitions/?search=App")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2  # rated app, installed app

        # Fuzzy search 1
        response = self.client.get("/api/projects/@current/event_definitions/?search=free tri")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        for item in response.json()["results"]:
            assert item["name"] in ["entered_free_trial"]

        # Handles URL encoding properly
        response = self.client.get("/api/projects/@current/event_definitions/?search=free%20tri%20")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        for item in response.json()["results"]:
            assert item["name"] in ["entered_free_trial"]

        # Fuzzy search 2
        response = self.client.get("/api/projects/@current/event_definitions/?search=ed mov")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        for item in response.json()["results"]:
            assert item["name"] in ["watched_movie"]

    @parameterized.expand(
        [
            ("shorter match first for 'app'", "app", ["rated_app", "installed_app"]),
            ("shorter match first for uppercase 'APP'", "APP", ["rated_app", "installed_app"]),
            ("shorter match first for encoded ' app '", "%20app%20", ["rated_app", "installed_app"]),
            (
                "multiple matches sorted by length for 'ed'",
                "ed",
                ["rated_app", "installed_app", "watched_movie", "entered_free_trial"],
            ),
        ]
    )
    def test_search_results_ordered_by_name_length(
        self, _name: str, search_term: str, expected_names: list[str]
    ) -> None:
        response = self.client.get(f"/api/projects/@current/event_definitions/?search={search_term}")
        assert response.status_code == status.HTTP_200_OK
        result_names = [r["name"] for r in response.json()["results"]]
        assert result_names == expected_names

    @parameterized.expand(
        [
            ("served_field", "name", ["installed_app", "rated_app"]),
            ("events_table_unserved_field", "event", ["installed_app", "rated_app"]),
        ]
    )
    def test_search_keeps_explicit_ordering(self, _name: str, ordering: str, expected_names: list[str]) -> None:
        response = self.client.get(f"/api/projects/@current/event_definitions/?search=app&ordering={ordering}")
        assert response.status_code == status.HTTP_200_OK
        result_names = [r["name"] for r in response.json()["results"]]
        assert result_names == expected_names

    def test_whitespace_search_does_not_change_default_ordering(self) -> None:
        default_response = self.client.get("/api/projects/@current/event_definitions/")
        assert default_response.status_code == status.HTTP_200_OK
        default_names = [r["name"] for r in default_response.json()["results"]]

        whitespace_search_response = self.client.get("/api/projects/@current/event_definitions/?search=%20%20")
        assert whitespace_search_response.status_code == status.HTTP_200_OK
        whitespace_search_names = [r["name"] for r in whitespace_search_response.json()["results"]]

        assert whitespace_search_names == default_names

    def test_event_type_event(self):
        action = create_action(team=self.demo_team, name="action1_app")

        response = self.client.get("/api/projects/@current/event_definitions/?search=app&event_type=event")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 2
        assert response.json()["results"][0]["name"] != action.name

    def test_event_type_event_custom(self):
        response = self.client.get("/api/projects/@current/event_definitions/?event_type=event_custom")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 5

    def test_event_type_event_posthog(self):
        response = self.client.get("/api/projects/@current/event_definitions/?event_type=event_posthog")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 1
        assert response.json()["results"][0]["name"] == "$pageview"

    def test_unknown_event_type_is_rejected(self):
        response = self.client.get("/api/projects/@current/event_definitions/?event_type=events")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "event_type"

    @parameterized.expand([("all",), ("action_event",)])
    def test_legacy_event_type_returns_the_same_rows_as_event(self, event_type: str):
        baseline = self.client.get("/api/projects/@current/event_definitions/?search=app&event_type=event")
        response = self.client.get(f"/api/projects/@current/event_definitions/?search=app&event_type={event_type}")

        assert response.status_code == status.HTTP_200_OK
        assert [r["name"] for r in response.json()["results"]] == [r["name"] for r in baseline.json()["results"]]

    @patch("posthog.settings.EE_AVAILABLE", True)
    @patch("posthog.models.Organization.is_feature_available", return_value=True)
    def test_update_event_definition_with_taxonomy_entitlement(self, *mocks):
        event_definition = EventDefinition.objects.create(team=self.demo_team, name="test_event")

        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{event_definition.id}",
            {"verified": True},  # verified field only exists in enterprise serializer
        )

        assert response.status_code == status.HTTP_200_OK

        # Verify the enterprise-only field was updated
        assert response.json()["verified"]

    def test_create_event_definition_basic(self):
        """Test creating a basic event definition with just a name"""
        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {"name": "my_custom_event"},
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["name"] == "my_custom_event"
        assert response.json()["created_at"] is None
        assert response.json()["last_seen_at"] is None

        # Verify it was actually created in the database
        event_def = EventDefinition.objects.get(name="my_custom_event", team=self.demo_team)
        assert event_def.created_at is None
        assert event_def.last_seen_at is None

        # Verify activity log was created
        activity_log = ActivityLog.objects.filter(
            scope="EventDefinition", activity="created", item_id=str(event_def.id)
        ).first()
        assert activity_log is not None
        assert activity_log.detail is not None
        detail = cast(dict[str, Any], activity_log.detail)
        assert detail["name"] == "my_custom_event"

    @patch("posthog.api.event_definition.EE_AVAILABLE", False)
    def test_create_event_definition_rejects_enterprise_metadata_without_ee(self):
        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {
                "name": "event_with_unsupported_metadata",
                "description": "This cannot be stored without EE.",
                "verified": True,
                "hidden": False,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "This field is not supported by this deployment.",
            "attr": "description",
        }
        assert not EventDefinition.objects.filter(name="event_with_unsupported_metadata", team=self.demo_team).exists()

    def test_create_event_definition_duplicate_name(self):
        """Test that creating an event with a duplicate name fails"""
        EventDefinition.objects.create(team=self.demo_team, name="existing_event")

        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {"name": "existing_event"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_event_definition_missing_name(self):
        """Test that creating an event without a name fails"""
        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_event_definition_with_tags(self):
        """Test creating an event definition with tags"""
        response = self.client.post(
            "/api/projects/@current/event_definitions/",
            {"name": "tagged_event", "tags": ["important", "production"]},
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["name"] == "tagged_event"
        # Just verify the event was created successfully
        # Tag handling is managed by TaggedItemSerializerMixin
        event_def = EventDefinition.objects.get(name="tagged_event", team=self.demo_team)
        assert event_def is not None

    def test_by_name_returns_event_definition(self):
        response = self.client.get("/api/projects/@current/event_definitions/by_name/?name=installed_app")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "installed_app"

    @parameterized.expand(
        [
            (
                "filters_to_configured_entries_when_names_given",
                [("order_placed", "order_id"), ("event_without_primary", None)],
                "?names=order_placed&names=event_without_primary&names=missing_event",
                {"order_placed": "order_id"},
            ),
            (
                "returns_all_configured_entries_when_no_names_given",
                [("evt_a", "prop_a"), ("evt_b", "prop_b")],
                "",
                {"evt_a": "prop_a", "evt_b": "prop_b"},
            ),
            (
                "omits_entries_with_empty_string_primary_property",
                [("evt_blank", ""), ("evt_real", "real_prop")],
                "",
                {"evt_real": "real_prop"},
            ),
        ]
    )
    def test_primary_properties_endpoint_demo_team_scope(self, _name, seed_rows, query_string, expected_body):
        for name, primary_property in seed_rows:
            EventDefinition.objects.create(team=self.demo_team, name=name, primary_property=primary_property)

        response = self.client.get(f"/api/projects/@current/event_definitions/primary_properties/{query_string}")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"primary_properties": expected_body}

    def test_primary_properties_endpoint_is_team_scoped(self):
        other_team = create_team(organization=self.organization)
        EventDefinition.objects.create(team=other_team, name="other_team_event", primary_property="leak")

        response = self.client.get(
            "/api/projects/@current/event_definitions/primary_properties/?names=other_team_event"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"primary_properties": {}}

    @patch("posthog.settings.EE_AVAILABLE", True)
    @patch("posthog.models.Organization.is_feature_available", return_value=True)
    def test_update_event_definition_primary_property(self, *mocks):
        event_definition = EventDefinition.objects.create(team=self.demo_team, name="checkout_started")

        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{event_definition.id}",
            {"primary_property": "checkout_id"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["primary_property"] == "checkout_id"

        event_definition.refresh_from_db()
        assert event_definition.primary_property == "checkout_id"

    @patch("posthog.settings.EE_AVAILABLE", True)
    @patch("posthog.models.Organization.is_feature_available", return_value=True)
    def test_clear_event_definition_primary_property(self, *mocks):
        event_definition = EventDefinition.objects.create(
            team=self.demo_team, name="checkout_started", primary_property="checkout_id"
        )

        response = self.client.patch(
            f"/api/projects/@current/event_definitions/{event_definition.id}",
            {"primary_property": None},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["primary_property"] is None

        event_definition.refresh_from_db()
        assert event_definition.primary_property is None

    def test_by_name_not_found(self):
        response = self.client.get("/api/projects/@current/event_definitions/by_name/?name=nonexistent")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_with_non_uuid_id_returns_404(self):
        # Links built without a saved definition id (e.g. pinned defaults) request
        # `.../event_definitions/undefined` — that must 404, not 500 with a UUID ValueError.
        response = self.client.get("/api/projects/@current/event_definitions/undefined")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_by_name_missing_param(self):
        response = self.client.get("/api/projects/@current/event_definitions/by_name/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_event_definition_cross_team_isolation(self):
        """Test that manually created events are isolated by team"""
        # Create an event in demo_team
        response1 = self.client.post(
            "/api/projects/@current/event_definitions/",
            {"name": "team_specific_event"},
        )
        assert response1.status_code == status.HTTP_201_CREATED

        # Verify the event exists in the database for demo_team
        event_def = EventDefinition.objects.get(name="team_specific_event", team=self.demo_team)
        assert event_def is not None

        # Verify it cannot be accessed by a different team
        other_team = create_team(organization=self.organization)
        other_team_event_exists = EventDefinition.objects.filter(name="team_specific_event", team=other_team).exists()
        assert not other_team_event_exists

    def test_bulk_update_tags_with_uuid_ids(self):
        # Event definitions have UUID PKs and are not an object-level access-controlled resource, so the
        # inherited mixin action (integer PKs + per-object access filter) can't be reused. If that override
        # regresses, UUID ids 400 on the integer serializer or every object gets filtered out as inaccessible.
        ed1 = EventDefinition.objects.create(team=self.demo_team, name="bulk_a")
        ed2 = EventDefinition.objects.create(team=self.demo_team, name="bulk_b")

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/",
            {"ids": [str(ed1.id), str(ed2.id)], "action": "add", "tags": ["pii", "billing"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        assert data["skipped"] == []
        assert {row["id"]: sorted(row["tags"]) for row in data["updated"]} == {
            str(ed1.id): ["billing", "pii"],
            str(ed2.id): ["billing", "pii"],
        }
        for ed in (ed1, ed2):
            assert sorted(ed.tagged_items.values_list("tag__name", flat=True)) == ["billing", "pii"]

    def test_bulk_update_tags_ignores_event_definitions_in_other_project(self):
        # Project-scoping / IDOR guard: a definition in another project must be reported "Not found" and left untouched.
        other_team = create_team(organization=create_organization(name="other org"))
        foreign = EventDefinition.objects.create(team=other_team, name="foreign_event")

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/",
            {"ids": [str(foreign.id)], "action": "add", "tags": ["pii"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        assert data["updated"] == []
        assert data["skipped"] == [{"id": str(foreign.id), "reason": "Not found"}]
        assert foreign.tagged_items.count() == 0

    def test_bulk_update_tags_cleans_orphan_tags_for_every_team_in_project(self):
        # Project-scoped bulk updates can span multiple environments (teams) in one project, so orphan
        # cleanup must run for each affected team — not just the last object's, which would leave orphan
        # Tag rows behind in every other environment.
        other_env = Team.objects.create(
            organization=self.organization, project_id=self.demo_team.project_id, name="staging env"
        )
        ed_a = EventDefinition.objects.create(team=self.demo_team, name="env_a_event")
        ed_b = EventDefinition.objects.create(team=other_env, name="env_b_event")
        bulk_url = f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/"
        # Seed a distinct tag in each environment that the batch below then orphans.
        self.client.post(bulk_url, {"ids": [str(ed_a.id)], "action": "set", "tags": ["orphan_a"]})
        self.client.post(bulk_url, {"ids": [str(ed_b.id)], "action": "set", "tags": ["orphan_b"]})
        assert Tag.objects.filter(name="orphan_a", team=self.demo_team).exists()
        assert Tag.objects.filter(name="orphan_b", team=other_env).exists()

        response = self.client.post(
            bulk_url, {"ids": [str(ed_a.id), str(ed_b.id)], "action": "set", "tags": ["shared"]}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not Tag.objects.filter(name="orphan_a", team=self.demo_team).exists()
        assert not Tag.objects.filter(name="orphan_b", team=other_env).exists()

    def test_bulk_update_tags_logs_activity_per_event_definition(self):
        # The single-object update path leaves a tags audit trail; the bulk path must too, or tagging
        # 50 definitions is silent while tagging one is logged. Guards that the override threads an
        # activity context through to apply_bulk_tag_changes.
        ed1 = EventDefinition.objects.create(team=self.demo_team, name="logged_a")
        ed2 = EventDefinition.objects.create(team=self.demo_team, name="logged_b")

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/",
            {"ids": [str(ed1.id), str(ed2.id)], "action": "add", "tags": ["pii"]},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        logs = ActivityLog.objects.filter(
            scope="EventDefinition", activity="changed", item_id__in=[str(ed1.id), str(ed2.id)]
        )
        assert {log.item_id for log in logs} == {str(ed1.id), str(ed2.id)}
        log = logs.get(item_id=str(ed1.id))
        assert log.detail is not None
        assert log.detail["changes"] == [
            {"type": "EventDefinition", "action": "changed", "field": "tags", "before": [], "after": ["pii"]}
        ]

    def test_bulk_update_tags_noop_does_not_log_activity(self):
        # Adding a tag a definition already has changes nothing; it must not write an empty activity
        # entry. Guards the current_tags != new_tags skip in apply_bulk_tag_changes.
        ed = EventDefinition.objects.create(team=self.demo_team, name="noop_event")
        self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/",
            {"ids": [str(ed.id)], "action": "set", "tags": ["kept"]},
        )
        ActivityLog.objects.filter(scope="EventDefinition").delete()

        response = self.client.post(
            f"/api/projects/{self.demo_team.pk}/event_definitions/bulk_update_tags/",
            {"ids": [str(ed.id)], "action": "add", "tags": ["kept"]},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not ActivityLog.objects.filter(scope="EventDefinition", item_id=str(ed.id)).exists()


class TestScoutEventDefinitionWrites(APIBaseTest):
    def _authenticate(self, *, scout: bool) -> None:
        application = OAuthApplication.objects.create(
            name="Event definition scout test",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
        )
        scopes = ["event_definition:read", "event_definition:write"]
        if scout:
            scopes.append("signal_scout_internal:write")
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_event_definition_scout_{scout}",
            scope=" ".join(scopes),
            expires=timezone.now() + timedelta(hours=1),
            scoped_teams=[self.team.id],
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

    @parameterized.expand(
        [
            ("tags", True, "patch", "detail", {"tags": ["governance:no-description"]}, status.HTTP_200_OK),
            ("tags_put", True, "put", "detail", {"tags": ["governance:no-description"]}, status.HTTP_403_FORBIDDEN),
            ("description", True, "patch", "detail", {"description": "A purchase"}, status.HTTP_403_FORBIDDEN),
            ("tags_and_verified", True, "patch", "detail", {"tags": [], "verified": True}, status.HTTP_403_FORBIDDEN),
            ("hidden", True, "patch", "detail", {"hidden": True}, status.HTTP_403_FORBIDDEN),
            ("create", True, "post", "event_definitions", {"name": "new_event"}, status.HTTP_403_FORBIDDEN),
            ("delete", True, "delete", "detail", None, status.HTTP_403_FORBIDDEN),
            ("bulk_add", True, "post", "bulk_update_tags", {"action": "add", "tags": ["x"]}, status.HTTP_200_OK),
            ("bulk_set", True, "post", "bulk_update_tags", {"action": "set", "tags": ["x"]}, status.HTTP_403_FORBIDDEN),
            ("bulk_verify", True, "post", "bulk_update_verified", {"verified": True}, status.HTTP_403_FORBIDDEN),
            ("bulk_hide", True, "post", "bulk_update_hidden", {"hidden": True}, status.HTTP_403_FORBIDDEN),
            ("event_schema", True, "post", "event_schemas", {}, status.HTTP_403_FORBIDDEN),
            ("property_group", True, "post", "schema_property_groups", {"name": "Checkout"}, status.HTTP_403_FORBIDDEN),
            ("media_preview", True, "post", "object_media_previews", {}, status.HTTP_403_FORBIDDEN),
            ("person_delete", False, "delete", "detail", None, status.HTTP_204_NO_CONTENT),
            (
                "person_bulk_set",
                False,
                "post",
                "bulk_update_tags",
                {"action": "set", "tags": ["x"]},
                status.HTTP_200_OK,
            ),
        ]
    )
    def test_scout_may_change_only_tags(
        self, _name: str, scout: bool, method: str, target: str, body: dict | None, expected_status: int
    ) -> None:
        definition = EventDefinition.objects.create(team=self.team, name="purchase")
        self._authenticate(scout=scout)
        base = f"/api/projects/{self.team.id}"
        path = {
            "detail": f"{base}/event_definitions/{definition.id}/",
            "bulk_update_tags": f"{base}/event_definitions/bulk_update_tags/",
            "bulk_update_verified": f"{base}/event_definitions/bulk_update_verified/",
            "bulk_update_hidden": f"{base}/event_definitions/bulk_update_hidden/",
        }.get(target, f"{base}/{target}/")
        if target.startswith("bulk_") and body is not None:
            body = {"ids": [str(definition.id)], **body}

        response = getattr(self.client, method)(path, body)

        assert response.status_code == expected_status, response.content
        assert EventDefinition.objects.filter(id=definition.id).exists() == (
            expected_status != status.HTTP_204_NO_CONTENT
        )


class TestCreateEventDefinitionsSql(SimpleTestCase):
    @parameterized.expand([("enterprise", True), ("open source", False)])
    def test_selects_columns_in_a_stable_order(self, _name: str, is_enterprise: bool):
        sql = create_event_definitions_sql(EventDefinitionType.EVENT, is_enterprise=is_enterprise)
        select_clause = sql.split("SELECT ", 1)[1].split("FROM", 1)[0]
        columns = [column.strip() for column in select_clause.split(",")]
        assert columns == sorted(columns)

    def test_joins_the_metadata_table_with_a_left_join(self):
        sql = create_event_definitions_sql(EventDefinitionType.EVENT, is_enterprise=True)
        assert "LEFT JOIN event_definitions_eventdefinitionmetadata" in sql
        assert "FULL OUTER JOIN" not in sql

    def test_not_null_sort_keys_carry_no_nulls_clause(self):
        # `name ASC NULLS FIRST` cannot use the unique index, whose default order is NULLS LAST.
        sql = create_event_definitions_sql(
            EventDefinitionType.EVENT, order_expressions=[("last_seen_at::date", "DESC"), ("name", "ASC")]
        )
        assert "last_seen_at::date DESC NULLS LAST" in sql
        assert "name ASC" in sql
        assert "name ASC NULLS" not in sql

    def test_bounded_count_stops_at_the_cap(self):
        sql = create_event_definitions_count_sql(EventDefinitionType.EVENT, bounded=True)
        assert sql.startswith("SELECT count(*) FROM (SELECT 1")
        # The ORDER BY keeps the planner on the project-scoped index instead of a sequential scan with LIMIT.
        assert "ORDER BY posthog_eventdefinition.name LIMIT %(count_cap)s) bounded" in sql


class TestEventDefinitionListStatementTimeout(APIBaseTest):
    def test_cancelled_list_query_returns_a_retryable_503(self) -> None:
        slow_count_sql = "SELECT count(*) FROM (SELECT pg_sleep(3)) s WHERE %(project_id)s IS NOT NULL"

        with (
            patch("posthog.api.event_definition.create_event_definitions_count_sql", return_value=slow_count_sql),
            patch("posthog.api.event_definition.DEFINITION_LIST_STATEMENT_TIMEOUT_MS", 250),
        ):
            response = self.client.get(f"/api/projects/{self.team.pk}/event_definitions/")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "event_definitions_timeout"


class TestEventDefinitionQueryUsage(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        run_clickhouse_statement_in_parallel([TRUNCATE_APP_METRICS2_TABLE_SQL])

    def test_include_query_usage_on_list_and_retrieve(self) -> None:
        used = EventDefinition.objects.create(team=self.team, name="signed_up")
        EventDefinition.objects.create(team=self.team, name="never_queried")
        create_app_metric2(
            team_id=self.team.pk,
            app_source=EVENT_USAGE_APP_SOURCE,
            instance_id="event:signed_up",
            metric_name="viewed",
            count=4,
        )
        url = f"/api/projects/{self.team.pk}/event_definitions/"

        listed = {row["name"]: row["query_usage"] for row in self.client.get(url).json()["results"]}
        assert listed == {"signed_up": None, "never_queried": None}

        listed = {
            row["name"]: row["query_usage"]
            for row in self.client.get(url, {"include": "query_usage"}).json()["results"]
        }
        assert (listed["signed_up"]["total"], listed["never_queried"]["total"]) == (4, 0)
        assert listed["signed_up"]["daily"][-1]["count"] == 4
        assert listed["signed_up"]["previous_total"] is None

        retrieved = self.client.get(f"{url}{used.id}/", {"include": "query_usage"}).json()["query_usage"]
        assert retrieved["total"] == 4

    @parameterized.expand(
        [
            ("most_queried", "-query_usage", True, ["b", "c", "a", "d"]),
            ("least_queried", "query_usage", True, ["a", "d", "c", "b"]),
            ("ignored_without_the_flag", "-query_usage", False, ["a", "b", "c", "d"]),
        ]
    )
    def test_orders_by_query_usage_across_pages(
        self, _name: str, ordering: str, flag_on: bool, expected: list[str]
    ) -> None:
        for name in ("a", "b", "c", "d"):
            EventDefinition.objects.create(team=self.team, name=name)
        for name, count in (("b", 5), ("c", 1)):
            create_app_metric2(
                team_id=self.team.pk,
                app_source=EVENT_USAGE_APP_SOURCE,
                instance_id=f"event:{name}",
                metric_name="viewed",
                count=count,
            )
        url = f"/api/projects/{self.team.pk}/event_definitions/"

        with usage_section_flag(flag_on):
            pages = [self.client.get(url, {"ordering": ordering, "limit": 2, "offset": offset}) for offset in (0, 2)]

        assert [row["name"] for page in pages for row in page.json()["results"]] == expected

    def test_least_queried_pages_reach_queried_events_when_the_count_is_capped(self) -> None:
        for name in ("a", "b", "c", "d"):
            EventDefinition.objects.create(team=self.team, name=name)
        for name, count in (("b", 5), ("c", 1)):
            create_app_metric2(
                team_id=self.team.pk,
                app_source=EVENT_USAGE_APP_SOURCE,
                instance_id=f"event:{name}",
                metric_name="viewed",
                count=count,
            )
        url = f"/api/projects/{self.team.pk}/event_definitions/"

        with (
            patch.object(definition_search, "PROJECT_SCAN_MAX_DEFINITIONS", 2),
            patch("posthog.api.event_definition.LARGE_PROJECT_COUNT_CAP", 3),
            usage_section_flag(True),
        ):
            pages = [
                self.client.get(url, {"ordering": "query_usage", "limit": 2, "offset": offset}).json()
                for offset in (0, 2)
            ]

        assert pages[0]["count_is_capped"] is True
        assert [row["name"] for page in pages for row in page["results"]] == ["a", "d", "c", "b"]


class TestEventDefinitionExcludeStale(APIBaseTest):
    """Stale filter tests need real wall-clock times so the Postgres NOW() comparison
    in `exclude_stale` matches the fixture last_seen_at values. The other test class is
    wrapped in a frozen clock which Postgres NOW() does not respect."""

    @parameterized.expand(
        [
            (
                "default keeps stale events",
                "",
                {"fresh_event", "stale_event", "ancient_event", "never_seen_event"},
            ),
            (
                "explicit false keeps stale events",
                "?exclude_stale=false",
                {"fresh_event", "stale_event", "ancient_event", "never_seen_event"},
            ),
            (
                "true hides stale events but keeps never-seen",
                "?exclude_stale=true",
                {"fresh_event", "never_seen_event"},
            ),
        ]
    )
    def test_exclude_stale_filter(self, _description: str, query_string: str, expected_names: set[str]) -> None:
        now = timezone.now()
        EventDefinition.objects.create(team=self.team, name="fresh_event", last_seen_at=now - timedelta(days=1))
        EventDefinition.objects.create(team=self.team, name="stale_event", last_seen_at=now - timedelta(days=45))
        EventDefinition.objects.create(team=self.team, name="ancient_event", last_seen_at=now - timedelta(days=365))
        EventDefinition.objects.create(team=self.team, name="never_seen_event", last_seen_at=None)

        response = self.client.get(f"/api/projects/{self.team.pk}/event_definitions/{query_string}")
        assert response.status_code == status.HTTP_200_OK
        names = {row["name"] for row in response.json()["results"]}
        assert names == expected_names


@dataclasses.dataclass
class EventFixture:
    """
    Little utility struct for creating test event data
    """

    event: str
    team_id: int
    distinct_id: str
    timestamp: datetime
    properties: dict[str, Any]


def usage_section_flag(enabled: bool):
    return patch(
        "posthog.api.event_definition.posthoganalytics.feature_enabled",
        side_effect=lambda key, *args, **kwargs: enabled and key == DEFINITION_USAGE_SECTION_FLAG,
    )


def capture_event(event: EventFixture):
    """
    Creates an event, given an event dict. Currently just puts this data
    directly into clickhouse, but could be created via api to get better parity
    with real world, and could provide the abstraction over if we are using
    clickhouse or postgres as the primary backend
    """
    from posthog.models.event.util import create_event

    team = Team.objects.get(id=event.team_id)
    create_event(
        event_uuid=uuid4(),
        team=team,
        distinct_id=event.distinct_id,
        timestamp=event.timestamp,
        event=event.event,
        properties=event.properties,
    )


def create_event_definitions(event_definition: dict, team_id: int) -> EventDefinition:
    created_definition = EventDefinition.objects.create(name=event_definition["name"], team_id=team_id)
    if event_definition["last_seen_at"]:
        created_definition.last_seen_at = event_definition["last_seen_at"]
        created_definition.save()

    return created_definition
