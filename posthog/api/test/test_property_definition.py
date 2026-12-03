import json
from datetime import datetime
from typing import Any, Optional, Union, cast

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, run_clickhouse_statement_in_parallel
from unittest.mock import ANY, patch

from django.core.cache import cache
from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import status

from posthog.clickhouse.client import sync_execute
from posthog.constants import AvailableFeature
from posthog.hogql_queries.utils.event_usage import PROPERTY_USAGE_APP_SOURCE
from posthog.models import ActivityLog, Organization, Team
from posthog.models.app_metrics2.sql import TRUNCATE_APP_METRICS2_TABLE_SQL
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.taxonomy import definition_search
from posthog.taxonomy.property_definition_api import (
    PropertyDefinitionQuerySerializer,
    PropertyDefinitionSerializer,
    PropertyDefinitionViewSet,
    PropertyUsageMetricsRequestSerializer,
    QueryContext,
    example_value_names,
)
from posthog.test.fixtures import create_app_metric2

from products.event_definitions.backend.models import (
    EventDefinition,
    EventProperty,
    PropertyDefinition,
    PropertyDefinitionMetadata,
)


def exclude_virtual_properties(results: list) -> list:
    return [r for r in results if not r.get("name", "").startswith("$virt_")]


class TestPropertyDefinitionAPI(APIBaseTest):
    EXPECTED_PROPERTY_DEFINITIONS: list[dict[str, Union[str, Optional[int], bool]]] = [
        {"name": "$browser", "is_numerical": False},
        {"name": "$current_url", "is_numerical": False},
        {"name": "$lib", "is_numerical": False},
        {"name": "$browser_version", "is_numerical": False},
        {"name": "is_first_movie", "is_numerical": False},
        {"name": "app_rating", "is_numerical": True},
        {"name": "plan", "is_numerical": False},
        {"name": "purchase", "is_numerical": True},
        {"name": "purchase_value", "is_numerical": True},
        {"name": "first_visit", "is_numerical": False},
    ]

    @staticmethod
    def _exclude_virtual(results: list) -> list:
        return exclude_virtual_properties(results)

    def setUp(self) -> None:
        super().setUp()

        EventDefinition.objects.get_or_create(team=self.team, name="$pageview")

        PropertyDefinition.objects.get_or_create(team=self.team, name="$current_url")
        PropertyDefinition.objects.get_or_create(team=self.team, name="$lib")
        PropertyDefinition.objects.get_or_create(team=self.team, name="$browser")
        PropertyDefinition.objects.get_or_create(team=self.team, name="$browser_version")
        PropertyDefinition.objects.get_or_create(team=self.team, name="first_visit")
        PropertyDefinition.objects.get_or_create(team=self.team, name="is_first_movie")
        PropertyDefinition.objects.get_or_create(team=self.team, name="app_rating", defaults={"is_numerical": True})
        PropertyDefinition.objects.get_or_create(team=self.team, name="plan")
        PropertyDefinition.objects.get_or_create(team=self.team, name="purchase_value", defaults={"is_numerical": True})
        PropertyDefinition.objects.get_or_create(team=self.team, name="purchase", defaults={"is_numerical": True})
        PropertyDefinition.objects.create(
            team=self.team, name="$initial_referrer", property_type="String"
        )  # We want to hide this property on events, but not on persons
        # We want to make sure that $session_entry_X properties are not returned
        PropertyDefinition.objects.get_or_create(team=self.team, name="$session_entry_utm_source")

        EventProperty.objects.get_or_create(team=self.team, event="$pageview", property="$browser")
        EventProperty.objects.get_or_create(team=self.team, event="$pageview", property="first_visit")
        EventProperty.objects.create(team=self.team, event="another_event", property="first_visit")

    @parameterized.expand(
        [
            ("event", PropertyDefinition.Type.EVENT, None, "event", None),
            ("group", PropertyDefinition.Type.GROUP, 0, "group", 0),
        ]
    )
    def test_individual_property_formats(
        self,
        _name: str,
        definition_type: int,
        group_type_index: Optional[int],
        expected_type: str,
        expected_group_type_index: Optional[int],
    ):
        property = PropertyDefinition.objects.create(
            team=self.team,
            name="timestamp_property",
            property_type="DateTime",
            type=definition_type,
            group_type_index=group_type_index,
        )
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/{property.id}")
        assert response.status_code == status.HTTP_200_OK
        expected = {
            "property_type": "DateTime",
            "type": expected_type,
            "group_type_index": expected_group_type_index,
        }
        assert {key: response.json()[key] for key in expected} == expected
        assert {key: PropertyDefinitionSerializer(property).data[key] for key in expected} == expected

    def test_warehouse_origin_provenance_is_exposed(self):
        origin = {"source_id": "s1", "table_name": "github.issues", "column": "plan_tier"}
        property = PropertyDefinition.objects.create(
            team=self.team,
            name="plan_tier",
            type=PropertyDefinition.Type.PERSON,
            warehouse_origin=origin,
        )
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/{property.id}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["warehouse_origin"] == origin

    def test_retrieve_with_non_uuid_id_returns_404(self):
        # Links built without a saved definition id (e.g. pinned defaults) request
        # `.../property_definitions/undefined` — that must 404, not 500 with a UUID ValueError.
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/undefined")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_list_property_definitions(self):
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/")
        assert response.status_code == status.HTTP_200_OK

        db_results = self._exclude_virtual(response.json()["results"])
        assert sorted(
            [{"name": r["name"], "is_numerical": r["is_numerical"]} for r in db_results],
            key=lambda x: str(x["name"]),
        ) == sorted(self.EXPECTED_PROPERTY_DEFINITIONS, key=lambda x: str(x["name"]))

    def test_list_property_definitions_with_excluded_properties(self):
        response = self.client.get(
            f'/api/projects/{self.team.pk}/property_definitions/?excluded_properties=["first_visit"]'
        )
        assert response.status_code == status.HTTP_200_OK

        db_results = self._exclude_virtual(response.json()["results"])
        assert len(db_results) == len(self.EXPECTED_PROPERTY_DEFINITIONS) - 1
        assert "first_visit" not in [r["name"] for r in db_results]

    @parameterized.expand(
        [
            ["malformed excluded_properties", "excluded_properties=abc"],
            ["malformed event_names", "event_names=%27"],
            ["malformed tags", "tags=abc"],
        ]
    )
    def test_list_property_definitions_rejects_malformed_json_query_params(self, _name: str, query: str) -> None:
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?{query}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_list_property_definitions_filtered_by_tag(self):
        for name, tags in (("plan", ["billing", "revenue"]), ("purchase", ["billing"])):
            definition = PropertyDefinition.objects.get(team=self.team, name=name)
            response = self.client.patch(
                f"/api/projects/{self.team.pk}/property_definitions/{definition.id}/", {"tags": tags}
            )
            assert response.status_code == status.HTTP_200_OK, response.json()

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/", {"tags": '["billing", "revenue"]'}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        # A property with both tags appears once, and no virtual property carries a tag.
        assert sorted(row["name"] for row in response.json()["results"]) == ["plan", "purchase"]
        assert response.json()["count"] == 2

    def test_list_property_definitions_with_exclude_restricted(self):
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel

        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()

        # restrict "$browser" for the current user
        prop_def = PropertyDefinition.objects.get(team=self.team, name="$browser")
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )

        # without exclude_restricted, $browser should still appear
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/")
        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert "$browser" in [r["name"] for r in db_results]

        # with exclude_restricted=true, $browser should be excluded
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?exclude_restricted=true")
        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert "$browser" not in [r["name"] for r in db_results]

    def test_list_property_definitions_exclude_restricted_does_not_affect_unrestricted(self):
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel

        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()

        # restrict "$browser" but not "plan"
        prop_def = PropertyDefinition.objects.get(team=self.team, name="$browser")
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.NONE.value,
        )

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?exclude_restricted=true")
        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert "plan" in [r["name"] for r in db_results]
        assert "$browser" not in [r["name"] for r in db_results]

    def test_list_property_definitions_exclude_restricted_read_access_still_visible(self):
        from posthog.constants import AvailableFeature

        from products.access_control.backend.models.property_access_control import PropertyAccessControl
        from products.access_control.backend.property_access_control import PropertyAccessLevel

        self.organization.available_product_features = [
            {"name": AvailableFeature.PROPERTY_ACCESS_CONTROL, "key": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()

        # set "$browser" to READ (not NONE) — should still be visible
        prop_def = PropertyDefinition.objects.get(team=self.team, name="$browser")
        PropertyAccessControl.objects.create(
            team=self.team,
            property_definition=prop_def,
            access_level=PropertyAccessLevel.READ.value,
        )

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?exclude_restricted=true")
        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert "$browser" in [r["name"] for r in db_results]

    def test_list_property_definitions_with_excluded_core_properties(self):
        # core property that doesn't start with $
        PropertyDefinition.objects.get_or_create(team=self.team, name="utm_medium")

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?exclude_core_properties=true")

        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert len(db_results) == 6

    def test_list_property_definitions_omits_person_property_setters(self):
        for name in ("$set", "$set_once"):
            PropertyDefinition.objects.get_or_create(team=self.team, name=name, property_type="String")

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?search=set")

        assert response.status_code == status.HTTP_200_OK
        names = [r["name"] for r in response.json()["results"]]
        assert "$set" not in names
        assert "$set_once" not in names

    def test_list_numerical_property_definitions(self):
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?is_numerical=true")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == 3

        assert sorted([_i["name"] for _i in response.json()["results"]]) == ["app_rating", "purchase", "purchase_value"]

    def test_pagination_of_property_definitions(self):
        PropertyDefinition.objects.bulk_create(
            [PropertyDefinition(team=self.team, name="z_property_{}".format(i)) for i in range(1, 301)]
        )
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/")
        assert response.status_code == status.HTTP_200_OK
        assert len(self._exclude_virtual(response.json()["results"])) == 100  # Default page size
        assert response.json()["results"][0]["name"] == "$browser"
        assert response.json()["results"][1]["name"] == "$browser_version"

        property_checkpoints = [
            180,
            270,
            90,
        ]  # Because Postgres's sorter does this: property_1; property_100, ..., property_2, property_200, ..., it's
        # easier to deterministically set the expected events

        for i in range(0, 3):
            response = self.client.get(response.json()["next"])
            assert response.status_code == status.HTTP_200_OK

            db_results = self._exclude_virtual(response.json()["results"])
            assert len(db_results) == (100 if i < 2 else 10)
            assert response.json()["results"][0]["name"] == f"z_property_{property_checkpoints[i]}"

    def test_cant_see_property_definitions_for_another_team(self):
        org = Organization.objects.create(name="Separate Org")
        team = Team.objects.create(organization=org, name="Default Project")
        team.event_properties = self.team.event_properties + [f"should_be_invisible_{i}" for i in range(0, 5)]
        team.save()

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/")
        assert response.status_code == status.HTTP_200_OK
        for item in response.json()["results"]:
            assert "should_be_invisible" not in item["name"]

        # Also can't fetch for a team to which the user doesn't have permissions
        response = self.client.get(f"/api/projects/{team.pk}/property_definitions/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json() == self.permission_denied_response("You don't have access to the project.")

    def test_list_all_property_definitions_without_search(self):
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions")
        assert response.status_code == status.HTTP_200_OK

        db_results = self._exclude_virtual(response.json()["results"])
        assert sorted([r["name"] for r in db_results]) == sorted(
            [
                "$browser",
                "$browser_version",
                "$current_url",
                "$lib",
                "app_rating",
                "first_visit",
                "is_first_movie",
                "plan",
                "purchase",
                "purchase_value",
            ]
        )

    @parameterized.expand(
        [
            ("Searching for properties starting with 'firs'", "firs", ["first_visit", "is_first_movie"]),
            ("Fuzzy search: 'p ting' matches 'app_rating'", "p ting", ["app_rating"]),
            ("Alias search: 'ary' matches '$lib' (library)", "ary", ["$lib"]),
            ("Alias search: 'brow ver' matches '$browser_version'", "brow ver", ["$browser_version"]),
            ("URL-encoded search for properties starting with '$cur'", "$cur", ["$current_url"]),
            ("Fuzzy search: 'hase ' matches properties containing 'chase'", "hase ", ["purchase", "purchase_value"]),
            ("Search matching multiple properties", "brow", ["$browser", "$browser_version"]),
            ("Shorter name preferred: 'visit' before 'first_visit'", "visit", ["visit", "first_visit"], ["visit"]),
            *[
                (
                    f"Underscore matches only an underscore, large project: {large_project}",
                    "$mcp_tool_name",
                    ["$mcp_tool_name"],
                    ["$mcp_tool_name", "$mcpXtoolXname"],
                    large_project,
                )
                for large_project in (False, True)
            ],
        ]
    )
    def test_property_search_returns_expected_results(
        self,
        _name: str,
        search_term: str,
        expected_property_names: list[str],
        extra_property_names: Optional[list[str]] = None,
        large_project: bool = False,
    ) -> None:
        for name in extra_property_names or []:
            PropertyDefinition.objects.create(team=self.team, name=name)
        if large_project:
            cache.clear()
            self.addCleanup(cache.clear)

        with patch.object(
            definition_search,
            "PROJECT_SCAN_MAX_DEFINITIONS",
            2 if large_project else definition_search.PROJECT_SCAN_MAX_DEFINITIONS,
        ):
            response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?search={search_term}")
        assert response.status_code == status.HTTP_200_OK

        assert [prop["name"] for prop in response.json()["results"]] == expected_property_names

        if search_term == "p ting":
            assert response.json()["results"][0]["is_seen_on_filtered_events"] is None

    def test_whitespace_search_does_not_change_default_ordering(self) -> None:
        default_response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/")
        assert default_response.status_code == status.HTTP_200_OK
        default_names = [r["name"] for r in default_response.json()["results"]]

        whitespace_search_response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?search=%20%20"
        )
        assert whitespace_search_response.status_code == status.HTTP_200_OK
        whitespace_search_names = [r["name"] for r in whitespace_search_response.json()["results"]]

        assert whitespace_search_names == default_names

    def test_property_search_with_event_filter_shows_event_association(self):
        # URL params: search=$ and event_names=["$pageview"]
        response = self.client.get(
            "/api/projects/@current/property_definitions/?search=%24&event_names=%5B%22%24pageview%22%5D"
        )
        assert response.status_code == status.HTTP_200_OK

        db_results = self._exclude_virtual(response.json()["results"])
        actual_results = [(r["name"], r["is_seen_on_filtered_events"]) for r in db_results]

        assert actual_results == [
            ("$browser", True),
            ("$lib", False),
            ("$current_url", False),
            ("$browser_version", False),
        ]

    def test_is_event_property_filter(self):
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?search=firs")
        assert response.status_code == status.HTTP_200_OK
        assert [r["name"] for r in response.json()["results"]] == [
            "first_visit",
            "is_first_movie",
        ]

        # specifying the event name doesn't filter the list,
        # instead it checks if the property has been seen with that event
        # previously it was necessary to _also_ send filter_by_event_names=(true or false) alongside the event name param
        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?event_names=%5B%22%24pageview%22%5D"
        )
        assert response.status_code == status.HTTP_200_OK

        db_results = self._exclude_virtual(response.json()["results"])
        assert sorted(
            [(r["name"], r["is_seen_on_filtered_events"]) for r in db_results],
            key=lambda tup: tup[0],
        ) == [
            ("$browser", True),
            ("$browser_version", False),
            ("$current_url", False),
            ("$lib", False),
            ("app_rating", False),
            ("first_visit", True),
            ("is_first_movie", False),
            ("plan", False),
            ("purchase", False),
            ("purchase_value", False),
        ]

        # get any properties that have been seen with $pageview event
        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?event_names=%5B%22%24pageview%22%5D&filter_by_event_names=true"
        )
        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert sorted(
            [(r["name"], r["is_seen_on_filtered_events"]) for r in db_results],
            key=lambda tup: tup[0],
        ) == [
            ("$browser", True),
            ("first_visit", True),
        ]
        # virtual properties are always included in scoped results
        virtual_results = [r for r in response.json()["results"] if r.get("virtual")]
        assert all(r["is_seen_on_filtered_events"] is True for r in virtual_results)

        # can combine the filters
        response = self.client.get(
            "/api/projects/@current/property_definitions/?search=firs&event_names=%5B%22%24pageview%22%5D&filter_by_event_names=true"
        )
        assert response.status_code == status.HTTP_200_OK
        db_results = self._exclude_virtual(response.json()["results"])
        assert [(r["name"], r["is_seen_on_filtered_events"]) for r in db_results] == [("first_visit", True)]

    def test_person_property_filter_setup(self):
        PropertyDefinition.objects.create(
            team=self.team,
            name="event property",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="person property",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="$initial_referrer",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )  # We want to hide this property on events, but not on persons
        PropertyDefinition.objects.create(
            team=self.team,
            name="another",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )

    @parameterized.expand(
        [
            (
                "no search returns all person properties sorted by name",
                "type=person",
                [
                    "$browser",
                    "$initial_browser",
                    "$initial_os",
                    "$initial_referrer",
                    "$os",
                    "another",
                    "person property",
                ],
            ),
            ("substring match on name", "type=person&search=prop", ["person property"]),
            ("type=event excludes person properties", "search=prop", ["event property"]),
            (
                "'latest' alone finds all 'Latest X' properties via label alias",
                "type=person&search=latest",
                ["$os", "$browser"],
            ),
            (
                "'late' matches same aliases ('late' is substring of 'Latest' labels)",
                "type=person&search=late",
                ["$os", "$browser"],
            ),
            (
                "'latest os' finds $os via label alias ('Latest OS'), excludes $initial_os",
                "type=person&search=latest os",
                ["$os"],
            ),
            (
                "'latest browser' finds $browser via label alias ('Latest browser'), excludes $initial_browser",
                "type=person&search=latest browser",
                ["$browser"],
            ),
            (
                "'initial' matches properties containing 'initial' in name (sorted by length)",
                "type=person&search=initial",
                ["$initial_os", "$initial_browser", "$initial_referrer"],
            ),
            (
                "'initial os' matches only $initial_os (both words must match)",
                "type=person&search=initial os",
                ["$initial_os"],
            ),
            (
                "'os' matches name substring and label alias",
                "type=person&search=os",
                ["$os", "$initial_os"],
            ),
        ]
    )
    def test_person_property_filters(self, _name: str, query_params: str, expected_results: list[str]) -> None:
        PropertyDefinition.objects.create(
            team=self.team,
            name="event property",
            property_type="String",
            type=PropertyDefinition.Type.EVENT,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="person property",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="$initial_referrer",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="another",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="$os",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="$initial_os",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="$browser",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="$initial_browser",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?{query_params}")
        assert response.status_code == status.HTTP_200_OK

        db_results = self._exclude_virtual(response.json()["results"])
        assert [row["name"] for row in db_results] == expected_results

    @parameterized.expand(
        [
            ("Search 'email a' matches via name substring", "type=person&search=email a", "email"),
            ("Search 'email ad' matches via label alias", "type=person&search=email ad", "email"),
            ("Search 'email address' matches via label alias", "type=person&search=email address", "email"),
        ]
    )
    def test_person_property_search_matches_label_alias(
        self, _name: str, query_params: str, expected_name: str
    ) -> None:
        PropertyDefinition.objects.create(
            team=self.team,
            name="email",
            property_type="String",
            type=PropertyDefinition.Type.PERSON,
        )

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?{query_params}")
        assert response.status_code == status.HTTP_200_OK
        assert any(prop["name"] == expected_name for prop in response.json()["results"])

    def test_viewset_runs_query_serializer_validation(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?type=group")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "group_type_index" in response.json()["detail"]

    @parameterized.expand(
        [
            (
                "Get all group1 properties",
                "type=group&group_type_index=1",
                ["group1 another", "group1 property", "$group_key", "$virt_revenue", "$virt_mrr"],
            ),
            (
                "Get all group2 properties",
                "type=group&group_type_index=2",
                ["group2 property", "$group_key", "$virt_revenue", "$virt_mrr"],
            ),
            (
                "Search group1 properties containing 'prop'",
                "type=group&search=prop&group_type_index=1",
                ["group1 property"],
            ),
            (
                "Search for the group key by its name",
                "type=group&search=group_key&group_type_index=1",
                ["$group_key"],
            ),
            (
                "Search for the group key by its label",
                "type=group&search=Group%20key&group_type_index=1",
                ["$group_key"],
            ),
        ]
    )
    def test_group_property_filter(self, _name: str, query_params: str, expected_results: list[str]) -> None:
        PropertyDefinition.objects.create(
            team=self.team,
            name="group1 property",
            property_type="String",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=1,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="group1 another",
            property_type="String",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=1,
        )
        PropertyDefinition.objects.create(
            team=self.team,
            name="group2 property",
            property_type="String",
            type=PropertyDefinition.Type.GROUP,
            group_type_index=2,
        )

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?{query_params}")
        assert response.status_code == status.HTTP_200_OK
        assert [row["name"] for row in response.json()["results"]] == expected_results

    @parameterized.expand(
        [
            ("Search for 'plan' without filter", "search=plan", 2, None),
            ("Search for 'plan' feature flags only", "search=plan&is_feature_flag=true", 1, ["$feature/plan"]),
            ("Search for 'plan' non-feature flags only", "search=plan&is_feature_flag=false", 1, ["plan"]),
        ]
    )
    def test_feature_flag_property_filter(
        self, _name: str, query_params: str, expected_count: int, expected_names: list[str] | None
    ) -> None:
        PropertyDefinition.objects.create(team=self.team, name="$feature/plan", property_type="String")

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?{query_params}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["count"] == expected_count

        if expected_names:
            assert [r["name"] for r in response.json()["results"]] == expected_names

    def test_feature_flag_filter_with_event_names_does_not_require_eventproperty_rows(self) -> None:
        PropertyDefinition.objects.create(team=self.team, name="$feature/my-flag", property_type="Boolean")
        PropertyDefinition.objects.create(team=self.team, name="$feature/other-flag", property_type="Boolean")
        # No EventProperty rows for $feature/* — this is the post-fix state

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/"
            f"?is_feature_flag=true&event_names=%5B%22%24pageview%22%5D&filter_by_event_names=true"
        )
        assert response.status_code == status.HTTP_200_OK
        names = [r["name"] for r in response.json()["results"]]
        assert "$feature/my-flag" in names
        assert "$feature/other-flag" in names
        assert all(r["is_seen_on_filtered_events"] is None for r in response.json()["results"])

    @patch("posthoganalytics.capture")
    def test_delete_property_definition(self, mock_capture):
        property_definition = PropertyDefinition.objects.create(
            team=self.team, name="test_property", property_type="String"
        )
        response = self.client.delete(f"/api/projects/{self.team.pk}/property_definitions/{property_definition.id}")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert PropertyDefinition.objects.filter(id=property_definition.id).count() == 0
        mock_capture.assert_called_once_with(
            distinct_id=self.user.distinct_id,
            event="property definition deleted",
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
                "name": "test_property",
                "type": "event",
            },
            groups={
                "instance": ANY,
                "organization": str(self.organization.id),
                "project": str(self.team.uuid),
            },
            send_feature_flags=False,
        )

        activity_log: Optional[ActivityLog] = ActivityLog.objects.filter(
            scope="PropertyDefinition", activity="deleted"
        ).first()
        assert activity_log is not None
        detail = cast(dict[str, Any], activity_log.detail)
        assert detail["type"] == "event"
        assert activity_log.item_id == str(property_definition.id)
        assert detail["name"] == "test_property"
        assert activity_log.activity == "deleted"

    def test_event_name_filter_json_contains_int(self):
        event_name_json = json.dumps([1])
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?event_names={event_name_json}")
        assert response.status_code == status.HTTP_200_OK

    @patch("posthog.models.Organization.is_feature_available", return_value=False)
    def test_update_property_definition_without_taxonomy_entitlement(self, mock_is_feature_available):
        property_definition = PropertyDefinition.objects.create(
            team=self.team, name="test_property", property_type="String"
        )

        response = self.client.patch(
            f"/api/projects/{self.team.pk}/property_definitions/{property_definition.id}",
            {"property_type": "Numeric"},
        )

        assert response.status_code == status.HTTP_200_OK

        property_definition.refresh_from_db()
        assert property_definition.property_type == "Numeric"
        assert property_definition.is_numerical
        assert response.json()["property_type"] == "Numeric"

    @patch("posthog.settings.EE_AVAILABLE", True)
    @patch("posthog.models.Organization.is_feature_available", return_value=True)
    def test_update_property_definition_with_taxonomy_entitlement(self, *mocks):
        property_definition = PropertyDefinition.objects.create(
            team=self.team, name="test_property", property_type="String"
        )

        response = self.client.patch(
            f"/api/projects/{self.team.pk}/property_definitions/{property_definition.id}",
            {"property_type": "Numeric", "verified": True},  # verified field only exists in enterprise serializer
        )

        assert response.status_code == status.HTTP_200_OK

        property_definition.refresh_from_db()
        assert property_definition.property_type == "Numeric"
        assert property_definition.is_numerical
        assert response.json()["property_type"] == "Numeric"

        # Verify the enterprise-only field was updated
        assert response.json()["verified"]

    @parameterized.expand(
        [
            (
                "Event property coexistence when custom event has no session_id",
                lambda self: EventProperty.objects.create(team=self.team, event="$pageview", property="$session_id"),
                {"custom_event": False, "$pageview": True},
            ),
            (
                "Event property coexistence when custom event has session_id",
                lambda self: EventProperty.objects.create(team=self.team, event="custom_event", property="$session_id"),
                {"custom_event": True, "$pageview": False},
            ),
            (
                "Cannot search other teams properties",
                lambda self: EventProperty.objects.create(
                    team=Team.objects.create(organization=self.organization, name="Another Team"),
                    event="custom_event",
                    property="$session_id",
                ),
                {"custom_event": False, "$pageview": False},
            ),
        ]
    )
    def test_event_property_coexistence(self, _name: str, setup_func, expected_results: dict[str, bool]) -> None:
        setup_func(self)

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/seen_together/?event_names=custom_event&event_names=$pageview&property_name=$session_id"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == expected_results

    def test_seen_together_runs_one_query_per_request(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for event_name in ["e1", "e2", "e3", "e4", "e5"]:
            EventProperty.objects.create(team=self.team, event=event_name, property="$session_id")

        # Build the query string with many event_names so a regression to the N+1
        # loop would show up as a query count that grows with the input size.
        event_name_params = "&".join(f"event_names=e{i}" for i in range(1, 11))

        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f"/api/projects/{self.team.pk}/property_definitions/seen_together/?{event_name_params}&property_name=$session_id"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "e1": True,
            "e2": True,
            "e3": True,
            "e4": True,
            "e5": True,
            "e6": False,
            "e7": False,
            "e8": False,
            "e9": False,
            "e10": False,
        }

        event_property_queries = [q for q in ctx.captured_queries if "posthog_eventproperty" in q["sql"]]
        assert len(event_property_queries) == 1, (
            f"expected a single posthog_eventproperty query, got {len(event_property_queries)}: "
            f"{[q['sql'] for q in event_property_queries]}"
        )

    def test_property_definition_project_id_coalesce(self):
        # Create legacy property with only team_id (old style)
        PropertyDefinition.objects.create(team=self.team, name="legacy_team_prop", property_type="String")
        # Create property with explicit project_id set (new style)
        PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.pk,  # Explicitly set project_id
            name="newer_prop",
            property_type="String",
        )
        # Create property for another team to verify isolation
        other_team = Team.objects.create(organization=self.organization)
        PropertyDefinition.objects.create(team=other_team, name="other_team_prop", property_type="String")

        response = self.client.get(f"/api/projects/{self.project.id}/property_definitions/")
        assert response.status_code == status.HTTP_200_OK

        # Should return properties with either project_id or team_id matching
        property_names = {p["name"] for p in response.json()["results"]}
        assert "legacy_team_prop" in property_names  # Found via team_id
        assert "newer_prop" in property_names  # Found via project_id
        assert "other_team_prop" not in property_names  # Different team, should not be found

    def test_property_definition_project_id_coalesce_detail(self):
        # Create legacy property with only team_id (old style)
        legacy_prop = PropertyDefinition.objects.create(team=self.team, name="legacy_team_prop", property_type="String")

        # Create property with explicit project_id set (new style)
        newer_prop = PropertyDefinition.objects.create(
            team=self.team,
            project_id=self.team.pk,  # Explicitly set project_id
            name="newer_prop",
            property_type="String",
        )

        # Create property for another team to verify isolation
        other_team = Team.objects.create(organization=self.organization)
        other_team_prop = PropertyDefinition.objects.create(
            team=other_team, name="other_team_prop", property_type="String"
        )

        # Test retrieving legacy property
        response = self.client.get(f"/api/projects/{self.project.id}/property_definitions/{legacy_prop.id}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "legacy_team_prop"

        # Test retrieving newer property
        response = self.client.get(f"/api/projects/{self.project.id}/property_definitions/{newer_prop.id}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "newer_prop"

        # Test retrieving other team's property should fail
        response = self.client.get(f"/api/projects/{self.project.id}/property_definitions/{other_team_prop.id}")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_virtual_property_numerical_filter(self):
        # Mock virtual properties to include some numerical ones
        with patch.object(
            PropertyDefinitionViewSet,
            "_BUILTIN_VIRTUAL_PERSON_PROPERTIES",
            [
                {
                    "id": "builtin_virt_initial_channel_type",
                    "name": "$virt_initial_channel_type",
                    "is_numerical": False,
                    "property_type": "String",
                    "tags": [],
                },
                {
                    "id": "builtin_virt_initial_referring_domain_type",
                    "name": "$virt_initial_referring_domain_type",
                    "is_numerical": False,
                    "property_type": "String",
                    "tags": [],
                },
                {
                    "id": "builtin_virt_session_count",
                    "name": "$virt_session_count",
                    "is_numerical": True,
                    "property_type": "Numeric",
                    "tags": [],
                },
                {
                    "id": "builtin_virt_pageview_count",
                    "name": "$virt_pageview_count",
                    "is_numerical": True,
                    "property_type": "Numeric",
                    "tags": [],
                },
                {
                    "id": "builtin_virt_revenue",
                    "name": "$virt_revenue",
                    "is_numerical": True,
                    "property_type": "Numeric",
                    "tags": [],
                },
                {
                    "id": "builtin_virt_mrr",
                    "name": "$virt_mrr",
                    "is_numerical": True,
                    "property_type": "Numeric",
                    "tags": [],
                },
            ],
        ):
            # Test numerical=true filter
            response = self.client.get(
                f"/api/projects/{self.team.pk}/property_definitions/?type=person&is_numerical=true"
            )
            assert response.status_code == status.HTTP_200_OK
            virtual_props = [prop for prop in response.json()["results"] if prop["name"].startswith("$virt_")]
            assert len(virtual_props) == 4
            assert all(prop["is_numerical"] for prop in virtual_props)
            assert all(
                prop["name"] in ["$virt_session_count", "$virt_pageview_count", "$virt_revenue", "$virt_mrr"]
                for prop in virtual_props
            )

            # Test numerical=false filter
            response = self.client.get(
                f"/api/projects/{self.team.pk}/property_definitions/?type=person&is_numerical=false"
            )
            assert response.status_code == status.HTTP_200_OK
            virtual_props = [prop for prop in response.json()["results"] if prop["name"].startswith("$virt_")]
            assert len(virtual_props) == 2
            assert all(not prop["is_numerical"] for prop in virtual_props)
            assert all(
                prop["name"] in ["$virt_initial_channel_type", "$virt_initial_referring_domain_type"]
                for prop in virtual_props
            )

    @parameterized.expand(
        [
            # (test_name, is_feature_flag, expected_virtual_props)
            ("Filter virtual properties that are feature flags", "true", {"$feature/virt_flag"}),
            ("Filter virtual properties that are not feature flags", "false", {"$virt_initial_channel_type"}),
        ]
    )
    def test_virtual_property_feature_flag_filter(
        self, _name: str, is_feature_flag: str, expected_virtual_props: set[str]
    ) -> None:
        # Mock virtual properties to include some feature flag ones
        with patch.object(
            PropertyDefinitionViewSet,
            "_BUILTIN_VIRTUAL_PERSON_PROPERTIES",
            [
                {
                    "id": "builtin_virt_initial_channel_type",
                    "name": "$virt_initial_channel_type",
                    "is_numerical": False,
                    "property_type": "String",
                    "tags": [],
                },
                {
                    "id": "builtin_virt_feature_flag",
                    "name": "$feature/virt_flag",
                    "is_numerical": False,
                    "property_type": "String",
                    "tags": [],
                },
            ],
        ):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/property_definitions/?type=person&is_feature_flag={is_feature_flag}"
            )
            assert response.status_code == status.HTTP_200_OK
            virtual_props = [
                prop
                for prop in response.json()["results"]
                if prop["name"].startswith("$virt_") or prop["name"].startswith("$feature/")
            ]
            assert {p["name"] for p in virtual_props} == expected_virtual_props

    def test_virtual_property_hidden_filter(self):
        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?type=person&exclude_hidden=true"
        )
        assert response.status_code == status.HTTP_200_OK
        # Virtual properties should still be included when excluding hidden
        virtual_props = [prop for prop in response.json()["results"] if prop.get("virtual")]
        assert {p["name"] for p in virtual_props} == {
            p["name"] for p in PropertyDefinitionViewSet._BUILTIN_VIRTUAL_PERSON_PROPERTIES
        }

    @parameterized.expand(
        [
            # (test_name, search_term, expected_property_name, search_type)
            ("Search by exact name", "initial_channel", "$virt_initial_channel_type", "name search"),
            ("Search by alias", "channel", "$virt_initial_channel_type", "alias search"),
        ]
    )
    def test_virtual_property_search(
        self, _name: str, search_term: str, expected_property_name: str, _search_type: str
    ) -> None:
        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?type=person&search={search_term}"
        )
        assert response.status_code == status.HTTP_200_OK
        # Should find the virtual property
        assert any(prop["name"] == expected_property_name for prop in response.json()["results"])

    def test_virtual_property_excluded_by_name(self):
        response = self.client.get(
            f'/api/projects/{self.team.pk}/property_definitions/?type=person&excluded_properties=["$virt_initial_channel_type"]'
        )
        assert response.status_code == status.HTTP_200_OK
        # Should exclude the specified virtual property
        assert not any(prop["name"] == "$virt_initial_channel_type" for prop in response.json()["results"])

        response = self.client.get(
            f'/api/projects/{self.team.pk}/property_definitions/?type=group&group_type_index=0&excluded_properties=["$virt_revenue"]'
        )
        assert response.status_code == status.HTTP_200_OK
        # Should exclude the specified virtual property
        assert not any(prop["name"] == "$virt_revenue" for prop in response.json()["results"])

    def test_virtual_property_excluded_by_core(self):
        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?type=person&exclude_core_properties=true"
        )
        assert response.status_code == status.HTTP_200_OK
        # Virtual properties should still be included when excluding core properties
        virtual_props = [prop for prop in response.json()["results"] if prop.get("virtual")]
        assert {p["name"] for p in virtual_props} == {
            p["name"] for p in PropertyDefinitionViewSet._BUILTIN_VIRTUAL_PERSON_PROPERTIES
        }

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/?type=group&group_type_index=0&exclude_core_properties=true"
        )
        assert response.status_code == status.HTTP_200_OK
        # Virtual properties should still be included when excluding core properties
        virtual_props = [prop for prop in response.json()["results"] if prop.get("virtual")]
        assert {p["name"] for p in virtual_props} == {
            p["name"] for p in PropertyDefinitionViewSet._BUILTIN_VIRTUAL_GROUP_PROPERTIES
        }

    def test_virtual_property_type_filter(self):
        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?type=person")
        assert response.status_code == status.HTTP_200_OK
        # Should include virtual properties when type=person
        virtual_props = [prop for prop in response.json()["results"] if prop.get("virtual")]
        assert {p["name"] for p in virtual_props} == {
            p["name"] for p in PropertyDefinitionViewSet._BUILTIN_VIRTUAL_PERSON_PROPERTIES
        }

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?type=group&group_type_index=0")
        assert response.status_code == status.HTTP_200_OK
        # Should include virtual properties when type=group
        virtual_props = [prop for prop in response.json()["results"] if prop.get("virtual")]
        assert {p["name"] for p in virtual_props} == {
            p["name"] for p in PropertyDefinitionViewSet._BUILTIN_VIRTUAL_GROUP_PROPERTIES
        }

        response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/?type=event")
        assert response.status_code == status.HTTP_200_OK
        # Should include virtual event properties (bot detection)
        virtual_props = [prop for prop in response.json()["results"] if prop.get("virtual")]
        assert {p["name"] for p in virtual_props} == {
            p["name"] for p in PropertyDefinitionViewSet._BUILTIN_VIRTUAL_EVENT_PROPERTIES
        }
        virtual_names = {p["name"] for p in virtual_props}
        assert "$virt_is_bot" in virtual_names
        assert "$virt_traffic_type" in virtual_names
        assert "$virt_traffic_category" in virtual_names
        assert "$virt_bot_name" in virtual_names


class TestPropertyDefinitionListStatementTimeout(APIBaseTest):
    def test_cancelled_list_query_returns_a_retryable_503(self) -> None:
        # Postgres cancels the statement, psycopg raises, and Django re-raises it as a bare
        # OperationalError. Without the handler that renders as a 500, which the taxonomic filter
        # shows as "no properties" rather than as a failure the user can retry.
        slow_count_sql = "SELECT count(*) AS full_count FROM (SELECT pg_sleep(3)) s WHERE %(project_id)s IS NOT NULL"

        with (
            patch.object(QueryContext, "as_count_sql", return_value=slow_count_sql),
            patch("posthog.taxonomy.property_definition_api.DEFINITION_LIST_STATEMENT_TIMEOUT_MS", 250),
        ):
            response = self.client.get(f"/api/projects/{self.team.pk}/property_definitions/")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert response.json()["code"] == "property_definitions_timeout"


class TestPropertyDefinitionQuerySerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ["defaults", {}],
            ["event with event_names", {"type": "event", "event_names": '["foo","bar"]'}],
            ["empty excluded_properties list", {"excluded_properties": "[]"}],
            ["tags at the write limits", {"tags": json.dumps(["t" * 255] * 100)}],
            ["person", {"type": "person"}],
            ["group with valid index", {"type": "group", "group_type_index": 3}],
        ]
    )
    def test_valid_query(self, _name: str, data: dict[str, Any]) -> None:
        assert PropertyDefinitionQuerySerializer(data=data).is_valid()

    @parameterized.expand(
        [
            ["event_names set for non-event type", {"type": "person", "event_names": '["foo","bar"]'}],
            ["event_names not JSON", {"type": "event", "event_names": "abc"}],
            ["event_names not a list", {"type": "event", "event_names": '{"foo": 1}'}],
            ["excluded_properties not JSON", {"excluded_properties": "abc"}],
            ["excluded_properties not a list", {"excluded_properties": "1"}],
            ["excluded_properties with nested list", {"excluded_properties": '[["foo"]]'}],
            ["more tags than a tag write allows", {"tags": json.dumps([f"t{i}" for i in range(101)])}],
            ["tag name longer than a tag write allows", {"tags": json.dumps(["t" * 256])}],
            ["group type without index", {"type": "group"}],
            ["group_type_index above limit", {"type": "group", "group_type_index": 77}],
            ["negative group_type_index", {"type": "group", "group_type_index": -1}],
            ["group_type_index set for non-group type", {"type": "event", "group_type_index": 3}],
        ]
    )
    def test_invalid_query(self, _name: str, data: dict[str, Any]) -> None:
        assert not PropertyDefinitionQuerySerializer(data=data).is_valid()


class TestExampleValueNames(SimpleTestCase):
    @parameterized.expand(
        [
            ["restricted child hides its parent object", {"customer.ssn"}],
            ["restricted object hides its flat child keys", {"customer"}],
        ]
    )
    def test_leaves_out_properties_that_overlap_a_restriction(self, _name: str, restricted: set[str]) -> None:
        definitions = [
            PropertyDefinition(name=name, type=PropertyDefinition.Type.EVENT)
            for name in ("customer", "customer.ssn", "customer_tier", "plan")
        ]

        assert example_value_names(definitions, restricted) == ["customer_tier", "plan"]


class TestPropertyUsageMetricsRequestSerializer(SimpleTestCase):
    @parameterized.expand(
        [
            ["empty list", {"properties": []}],
            ["too many properties", {"properties": [{"name": f"p{i}"} for i in range(101)]}],
            ["missing name", {"properties": [{"type": "event"}]}],
            ["invalid type", {"properties": [{"type": "insight", "name": "$browser"}]}],
            ["group without group type index", {"properties": [{"type": "group", "name": "industry"}]}],
            ["group type index on an event property", {"properties": [{"name": "$browser", "group_type_index": 0}]}],
            [
                "group type index out of range",
                {"properties": [{"type": "group", "name": "industry", "group_type_index": 5}]},
            ],
        ]
    )
    def test_invalid_payload(self, _name: str, data: dict[str, Any]) -> None:
        assert not PropertyUsageMetricsRequestSerializer(data=data).is_valid()

    def test_type_defaults_to_event(self) -> None:
        serializer = PropertyUsageMetricsRequestSerializer(data={"properties": [{"name": "$browser"}]})
        assert serializer.is_valid()
        assert serializer.validated_data["properties"] == [{"type": "event", "name": "$browser"}]

    def test_keeps_surrounding_whitespace_in_names(self) -> None:
        serializer = PropertyUsageMetricsRequestSerializer(data={"properties": [{"name": " plan "}]})
        assert serializer.is_valid()
        assert serializer.validated_data["properties"][0]["name"] == " plan "


class TestPropertyUsageMetricsAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        cache.clear()

    @patch("posthog.taxonomy.property_definition_api.sync_execute")
    def test_returns_counts_zero_fills_and_caches(self, mock_sync_execute) -> None:
        mock_sync_execute.return_value = [("property:event:$browser", 42), ("property:group:1:industry", 7)]
        payload = {
            "properties": [
                {"type": "event", "name": "$browser"},
                {"name": "$os"},
                {"type": "group", "name": "industry", "group_type_index": 0},
                {"type": "group", "name": "industry", "group_type_index": 1},
            ]
        }

        response = self.client.post(
            f"/api/projects/{self.team.pk}/property_definitions/usage_metrics/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "results": [
                {"type": "event", "name": "$browser", "group_type_index": None, "query_usage_30_day": 42},
                {"type": "event", "name": "$os", "group_type_index": None, "query_usage_30_day": 0},
                {"type": "group", "name": "industry", "group_type_index": 0, "query_usage_30_day": 0},
                {"type": "group", "name": "industry", "group_type_index": 1, "query_usage_30_day": 7},
            ]
        }
        assert mock_sync_execute.call_args.kwargs["team_id"] == self.team.pk

        response = self.client.post(
            f"/api/projects/{self.team.pk}/property_definitions/usage_metrics/", payload, format="json"
        )

        assert response.status_code == status.HTTP_200_OK
        assert mock_sync_execute.call_count == 1

    def test_rejects_empty_property_list(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/property_definitions/usage_metrics/", {"properties": []}, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST


EVENT_PROPERTY_NAMES = {"a", "b", "c", "d", "e"}


class TestPropertyDefinitionQueryUsage(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        run_clickhouse_statement_in_parallel([TRUNCATE_APP_METRICS2_TABLE_SQL])
        for name in sorted(EVENT_PROPERTY_NAMES):
            PropertyDefinition.objects.create(team=self.team, name=name, type=PropertyDefinition.Type.EVENT)
        self.person_b = PropertyDefinition.objects.create(team=self.team, name="b", type=PropertyDefinition.Type.PERSON)
        for instance_id, count in [
            ("property:event:b", 5),
            ("property:event:c", 1),
            ("property:event:e", 5),
            ("property:person:b", 50),
        ]:
            create_app_metric2(
                team_id=self.team.pk,
                app_source=PROPERTY_USAGE_APP_SOURCE,
                instance_id=instance_id,
                metric_name="viewed",
                count=count,
            )
        self.url = f"/api/projects/{self.team.pk}/property_definitions/"

    def _event_rows(self, **params: Any) -> list[dict[str, Any]]:
        response = self.client.get(self.url, {"type": "event", **params})
        assert response.status_code == status.HTTP_200_OK, response.json()
        return [row for row in response.json()["results"] if row["name"] in EVENT_PROPERTY_NAMES]

    @parameterized.expand(
        [
            ("most_queried", "-query_usage", ["b", "e", "c", "a", "d"]),
            ("least_queried", "query_usage", ["a", "d", "c", "b", "e"]),
        ]
    )
    def test_orders_by_query_usage_across_pages(self, _name: str, ordering: str, expected: list[str]) -> None:
        rows = [row for offset in (0, 2, 4) for row in self._event_rows(ordering=ordering, limit=2, offset=offset)]

        assert [row["name"] for row in rows] == expected
        assert {row["name"]: row["query_usage"]["total"] for row in rows} == {"a": 0, "b": 5, "c": 1, "d": 0, "e": 5}

    def test_include_query_usage_on_list_and_retrieve(self) -> None:
        assert {row["name"]: row["query_usage"] for row in self._event_rows()} == dict.fromkeys(EVENT_PROPERTY_NAMES)
        assert {row["name"]: row["query_usage"]["total"] for row in self._event_rows(include="query_usage")} == {
            "a": 0,
            "b": 5,
            "c": 1,
            "d": 0,
            "e": 5,
        }

        retrieved = self.client.get(f"{self.url}{self.person_b.id}/", {"include": "query_usage"}).json()
        assert retrieved["query_usage"]["total"] == 50

    def test_detail_requests_ignore_the_usage_sort(self) -> None:
        with patch("posthog.taxonomy.property_definition_api.fetch_query_usage_totals") as fetch_totals:
            response = self.client.get(f"{self.url}{self.person_b.id}/", {"ordering": "-query_usage"})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["name"] == "b"
        fetch_totals.assert_not_called()

    @parameterized.expand(
        [
            (
                "too_many_queried_properties",
                "posthog.taxonomy.query_usage.MAX_DEFINITIONS_FOR_USAGE_ORDERING",
                2,
                status.HTTP_400_BAD_REQUEST,
                "too_many_definitions_to_order_by_usage",
            ),
            (
                "counts_time_out",
                "posthog.taxonomy.property_definition_api.fetch_query_usage_totals",
                lambda *args, **kwargs: None,
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "query_usage_unavailable",
            ),
        ]
    )
    def test_refuses_the_usage_sort(
        self, _name: str, target: str, replacement: Any, expected_status: int, expected_code: str
    ) -> None:
        with patch(target, replacement):
            response = self.client.get(self.url, {"type": "event", "ordering": "-query_usage"})

        assert response.status_code == expected_status
        assert response.json()["code"] == expected_code


class TestPropertyDefinitionExampleValues(ClickhouseTestMixin, APIBaseTest):
    def test_lists_the_first_values_of_visible_event_properties(self) -> None:
        from ee.models.property_definition import EnterprisePropertyDefinition

        PropertyDefinition.objects.create(team=self.team, name="plan", type=PropertyDefinition.Type.EVENT)
        PropertyDefinition.objects.create(team=self.team, name="never_seen", type=PropertyDefinition.Type.EVENT)
        # The metadata row the list reads `hidden` from is written on commit.
        with self.captureOnCommitCallbacks(execute=True):
            EnterprisePropertyDefinition.objects.create(
                team=self.team, name="secret", type=PropertyDefinition.Type.EVENT
            )
        PropertyDefinitionMetadata.all_teams.filter(team=self.team, property_definition__name="secret").update(
            hidden=True
        )
        now = datetime.now()
        sync_execute(
            "INSERT INTO property_values (team_id, property_type, property_key, property_value, property_count, last_seen) VALUES",
            [
                (self.team.pk, "event", "plan", value, 1, now)
                # An unmerged duplicate must not take one of the three places.
                for value in ("pro", "free", "enterprise", "basic", "basic")
            ]
            + [(self.team.pk, "event", "secret", "hunter2", 1, now)],
        )

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/", {"type": "event", "include": "example_values"}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        examples = {
            row["name"]: row["example_values"]
            for row in response.json()["results"]
            if row["name"] in {"plan", "never_seen", "secret"}
        }
        assert (examples["plan"], examples["never_seen"], examples["secret"]) == (
            ["basic", "enterprise", "free"],
            [],
            None,
        )

    def test_example_values_are_left_out_without_query_access(self) -> None:
        from products.access_control.backend.facade.testing import create_access_control

        PropertyDefinition.objects.create(team=self.team, name="plan", type=PropertyDefinition.Type.EVENT)
        sync_execute(
            "INSERT INTO property_values (team_id, property_type, property_key, property_value, property_count, last_seen) VALUES",
            [(self.team.pk, "event", "plan", "pro", 1, datetime.now())],
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        create_access_control(
            team_id=self.team.pk,
            resource="query",
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )
        cache.clear()

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/", {"type": "event", "include": "example_values"}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        plan = next(row for row in response.json()["results"] if row["name"] == "plan")
        assert plan["example_values"] is None

    @parameterized.expand(
        [
            (
                "definitions_only",
                ["property_definition:read"],
                {"include": "example_values"},
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "definitions_and_queries",
                ["property_definition:read", "query:read"],
                {"include": "example_values"},
                status.HTTP_200_OK,
            ),
            ("definitions_only_without_examples", ["property_definition:read"], {}, status.HTTP_200_OK),
        ]
    )
    def test_example_values_need_query_read_on_api_keys(
        self, _name: str, scopes: list[str], params: dict[str, str], expected_status: int
    ) -> None:
        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Definitions key",
            user=self.user,
            secure_value=hash_key_value(personal_api_key),
            scopes=scopes,
        )
        self.client.logout()

        response = self.client.get(
            f"/api/projects/{self.team.pk}/property_definitions/",
            {"type": "event", **params},
            HTTP_AUTHORIZATION=f"Bearer {personal_api_key}",
        )

        assert response.status_code == expected_status, response.json()
