import json
import datetime
from collections.abc import Callable
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest, FuzzyInt, QueryMatchingTest, snapshot_postgres_queries
from unittest import mock
from unittest.mock import ANY, MagicMock, patch

from django.core.cache import cache
from django.db import connection
from django.db.models.signals import post_init
from django.test import SimpleTestCase, override_settings
from django.utils.timezone import now

from dateutil.parser import isoparse
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import ValidationError

from posthog.schema import DateRange, EventPropertyFilter, EventsNode, InsightVizNode, PropertyOperator, TrendsQuery

from posthog.hogql.errors import ExposedHogQLError

from posthog.api.test.dashboards import DashboardAPI
from posthog.caching.insight_result import InsightResult
from posthog.constants import AvailableFeature
from posthog.ip_restrictions import get_ip_restrictions_for_principal
from posthog.models import Tag, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_view_log import FileSystemViewLog
from posthog.models.group_type_mapping import (
    GROUP_TYPES_CACHE_KEY_PREFIX,
    GROUP_TYPES_STALE_CACHE_KEY_PREFIX,
    get_group_type_mapping_instance,
    update_group_type_mapping_fields,
)
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.quick_filter import QuickFilter
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.signals import mute_selected_signals
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.test.db_context_capturing import capture_db_queries
from posthog.test.insight_queries import browser_filtered_pageview_query, default_pageview_query, insight_query
from posthog.test.test_utils import create_group_type_mapping_without_created_at
from posthog.user_permissions import UserPermissions

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.alerts.backend.facade.platform import native_insight_alert_ids_by_insight
from products.alerts.backend.models.alert import AlertConfiguration, AlertSubscription, Threshold
from products.dashboards.backend.access import DashboardAccessMethod
from products.dashboards.backend.constants import MAX_GROUP_KEY_LENGTH, MAX_GROUP_TITLE_LENGTH, MAX_GROUPS
from products.dashboards.backend.facade import api as dashboards_api
from products.dashboards.backend.facade.api import apply_dashboard_template_json
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_templates import DashboardTemplate
from products.dashboards.backend.models.dashboard_tile import ButtonTile, DashboardTile, Text
from products.dashboards.backend.presentation.views.dashboard import (
    DashboardSerializer,
    DashboardTileErrorSerializer,
    _parse_tags_filter,
    serialize_tile_with_context,
)
from products.groups.backend.facade.api import create_group_type_detail_dashboard
from products.product_analytics.backend.facade.models import Insight, InsightVariable
from products.product_analytics.backend.presentation.insight import InsightSerializer

valid_template: dict = {
    "template_name": "Sign up conversion template with variables",
    "dashboard_description": "Use this template to see how many users sign up after visiting your pricing page.",
    "dashboard_filters": {},
    "tiles": [
        {
            "name": "Website Unique Users (Total)",
            "type": "INSIGHT",
            "color": "blue",
            "filters": {
                "events": [{"id": "$pageview", "math": "dau", "type": "events"}],
                "compare": True,
                "display": "BoldNumber",
                "insight": "TRENDS",
                "interval": "day",
                "date_from": "-30d",
            },
            "layouts": {
                "sm": {"h": 5, "i": "21", "w": 6, "x": 0, "y": 0, "minH": 5, "minW": 3},
                "xs": {"h": 5, "i": "21", "w": 1, "x": 0, "y": 0, "minH": 5, "minW": 1},
            },
            "description": "Shows the number of unique users that use your app every day.",
        },
    ],
    "variables": [],
    # purposely missing tags as they are not required
}


class TestDashboardTagFilter(SimpleTestCase):
    @parameterized.expand(
        [
            ("leading_space", [' ["tag", "tag2"]'], ["tag", "tag2"]),
            ("leading_json_whitespace", ['\t\r\n["tag"]'], ["tag"]),
            ("literal_tag_whitespace", [" tag"], [" tag"]),
            ("deeply_nested_array", ["[" * 100000], ["[" * 100000]),
            ("oversized_integer", ["[" + "1" * 5000 + "]"], ["[" + "1" * 5000 + "]"]),
        ]
    )
    def test_parse_tags_filter(self, _name: str, values: list[str], expected: list[str]) -> None:
        assert _parse_tags_filter(values) == expected


@override_settings(IN_UNIT_TESTING=True)
class TestDashboard(APIBaseTest, QueryMatchingTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {
                "key": AvailableFeature.ACCESS_CONTROL,
                "name": AvailableFeature.ACCESS_CONTROL,
            },
        ]

        self.organization.save()
        self.dashboard_api = DashboardAPI(self.client, self.team, self.assertEqual)

    @snapshot_postgres_queries
    def test_retrieve_dashboard_list(self):
        dashboard_names = ["a dashboard", "b dashboard"]
        for dashboard_name in dashboard_names:
            self.dashboard_api.create_dashboard({"name": dashboard_name})

        with self.assertNumQueries(12):
            response_data = self.dashboard_api.list_dashboards()
        self.assertEqual(
            [dashboard["name"] for dashboard in response_data["results"]],
            dashboard_names,
        )

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_non_web_retrieve_fires_dashboard_read_event(self, mock_report_user_action: mock.Mock) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        mock_report_user_action.reset_mock()

        self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/", HTTP_X_POSTHOG_CLIENT="mcp")

        mock_report_user_action.assert_any_call(
            self.user,
            "dashboard read",
            {"dashboard_id": dashboard_id, "creation_mode": "default"},
            team=ANY,
            request=ANY,
        )

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_web_retrieve_does_not_fire_dashboard_read_event(self, mock_report_user_action: mock.Mock) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        mock_report_user_action.reset_mock()

        self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/")

        read_calls = [c for c in mock_report_user_action.call_args_list if c.args[1:2] == ("dashboard read",)]
        self.assertEqual(read_calls, [])

    def test_list_filter_by_tag(self):
        self.dashboard_api.create_dashboard({"name": "tagged", "tags": ["tag"]})
        self.dashboard_api.create_dashboard({"name": "also tagged", "tags": ["tag2"]})
        self.dashboard_api.create_dashboard({"name": "not tagged"})

        with self.assertNumQueries(12):
            response = self.dashboard_api.list_dashboards(
                expected_status=status.HTTP_200_OK, query_params={"tags": ["tag"]}
            )

        assert response["count"] == 1
        assert response["results"][0]["name"] == "tagged"

    @parameterized.expand(
        [
            ("repeated params", ["tag", "tag2"]),
            ("json array", json.dumps(["tag", "tag2"])),
        ]
    )
    def test_list_filter_by_multiple_tags(self, _name: str, tags_param: list[str] | str):
        self.dashboard_api.create_dashboard({"name": "tagged", "tags": ["tag"]})
        self.dashboard_api.create_dashboard({"name": "also tagged", "tags": ["tag2"]})
        self.dashboard_api.create_dashboard({"name": "not tagged"})
        self.dashboard_api.create_dashboard({"name": "not with the right tag", "tags": ["wrong-tag"]})

        with self.assertNumQueries(12):
            response = self.dashboard_api.list_dashboards(
                expected_status=status.HTTP_200_OK, query_params={"tags": tags_param}
            )

        assert response["count"] == 2
        dashboard_names = {dashboard["name"] for dashboard in response["results"]}
        assert dashboard_names == {"tagged", "also tagged"}

    @parameterized.expand(
        [
            (
                "exact match wins over partial matches",
                ["Ad Sales", "Email Sales", "Sales", "Sales Funnel", "Salesforce sync", "Weekly Sales", "Unrelated"],
                "Sales",
                "Sales",
                ["Unrelated"],
            ),
            (
                "typo / transposition still matches via trigram",
                ["Dashboard overview", "Unrelated"],
                "dahsboard",
                "Dashboard overview",
                ["Unrelated"],
            ),
            (
                "prefix-as-you-type",
                ["Marketing funnel", "Engineering metrics"],
                "Marke",
                "Marketing funnel",
                ["Engineering metrics"],
            ),
            (
                "case-insensitive: lower",
                ["VMS Feature - History Browser - Nova", "Engineering metrics"],
                "nova",
                "VMS Feature - History Browser - Nova",
                ["Engineering metrics"],
            ),
            (
                "case-insensitive: upper",
                ["VMS Feature - History Browser - Nova", "Engineering metrics"],
                "NOVA",
                "VMS Feature - History Browser - Nova",
                ["Engineering metrics"],
            ),
        ]
    )
    def test_list_filter_by_search_relevance(self, _name, dashboard_names, search, expected_first, excluded):
        for name in dashboard_names:
            self.dashboard_api.create_dashboard({"name": name})

        response = self.dashboard_api.list_dashboards(query_params={"search": search})
        result_names = [d["name"] for d in response["results"]]

        assert result_names, f"expected at least one match for {search!r}, got nothing"
        assert result_names[0] == expected_first, f"expected {expected_first!r} first, got {result_names}"
        for name in excluded:
            assert name not in result_names, f"expected {name!r} excluded, got {result_names}"

    def test_list_filter_by_creator(self):
        mine_id, _ = self.dashboard_api.create_dashboard({"name": "mine"})
        theirs_id, _ = self.dashboard_api.create_dashboard({"name": "theirs"})
        other_user = User.objects.create_and_join(self.organization, "dashboard-creator@example.com", None)
        Dashboard.objects.filter(id=theirs_id).update(created_by=other_user)

        response = self.dashboard_api.list_dashboards(query_params={"created_by": str(self.user.uuid)})

        assert [d["id"] for d in response["results"]] == [mine_id]
        self.dashboard_api.list_dashboards(
            query_params={"created_by": "not-a-uuid"}, expected_status=status.HTTP_400_BAD_REQUEST
        )

    def test_list_filter_by_search_matches_description_with_lower_rank_than_name(self):
        # Description matches are kept but rank below name matches.
        name_match_id, _ = self.dashboard_api.create_dashboard({"name": "revenue"})
        description_match_id, _ = self.dashboard_api.create_dashboard(
            {"name": "Q4 review", "description": "Quarterly revenue dashboard"}
        )
        self.dashboard_api.create_dashboard({"name": "Unrelated", "description": "nothing here"})

        response = self.dashboard_api.list_dashboards(query_params={"search": "revenue"})
        result_ids = [d["id"] for d in response["results"]]

        assert result_ids[:2] == [name_match_id, description_match_id]
        assert all(d["name"] != "Unrelated" for d in response["results"])

    def test_list_filter_by_search_handles_null_name_with_description_match(self):
        # Dashboard.name is nullable. Without coalescing the trigram annotations to 0.0
        # the unnamed row's `_search_score` would be NULL, and Postgres orders NULLS FIRST
        # in DESC — so an unnamed row matched on description alone would wrongly outrank
        # a row matched on name.
        named_match_id, _ = self.dashboard_api.create_dashboard({"name": "Marketing funnel"})
        unnamed_match = Dashboard.objects.create(team=self.team, name=None, description="A marketing-focused overview")

        response = self.dashboard_api.list_dashboards(query_params={"search": "marketing"})
        result_ids = [d["id"] for d in response["results"]]

        assert named_match_id in result_ids
        assert unnamed_match.id in result_ids
        assert result_ids.index(named_match_id) < result_ids.index(unnamed_match.id), (
            f"named match should rank above unnamed description match, got {result_ids}"
        )

    def test_list_filter_by_search_is_team_scoped(self):
        other_team = Team.objects.create(organization=self.organization)
        Dashboard.objects.create(team=other_team, name="Sales Funnel")
        own_id, _ = self.dashboard_api.create_dashboard({"name": "Sales Funnel"})

        response = self.dashboard_api.list_dashboards(query_params={"search": "Sales"})
        result_ids = [d["id"] for d in response["results"]]

        assert result_ids == [own_id]

    def test_list_filter_by_search_combines_with_tag_filter(self):
        target_id, _ = self.dashboard_api.create_dashboard({"name": "Sales", "tags": ["finance"]})
        self.dashboard_api.create_dashboard({"name": "Sales Funnel", "tags": ["marketing"]})
        self.dashboard_api.create_dashboard({"name": "Other", "tags": ["finance"]})

        response = self.dashboard_api.list_dashboards(query_params={"search": "Sales", "tags": ["finance"]})
        result_ids = [d["id"] for d in response["results"]]

        assert result_ids == [target_id]

    def test_list_filter_by_search_decides_match_tier_after_tag_filter(self):
        self.dashboard_api.create_dashboard({"name": "sales dashboard", "tags": ["marketing"]})
        similar_id, _ = self.dashboard_api.create_dashboard({"name": "dahsboard metrics", "tags": ["finance"]})

        response = self.dashboard_api.list_dashboards(query_params={"search": "dashboard", "tags": ["finance"]})
        results = response["results"]

        assert [(d["id"], d["search_match_type"]) for d in results] == [(similar_id, "similar")], (
            "an exact match removed by the tag filter must not suppress the similar matches that survive it"
        )

    @parameterized.expand(
        [
            ("whitespace-only", "   "),
            ("empty", ""),
        ]
    )
    def test_list_filter_by_search_blank_returns_all(self, _name, search):
        a_id, _ = self.dashboard_api.create_dashboard({"name": "Alpha"})
        b_id, _ = self.dashboard_api.create_dashboard({"name": "Beta"})

        response = self.dashboard_api.list_dashboards(query_params={"search": search})
        result_ids = {d["id"] for d in response["results"]}

        assert {a_id, b_id}.issubset(result_ids)

    @parameterized.expand(
        [
            ("plain symbols", "&|!"),
            ("sql-injection-shaped", "'; DROP TABLE--"),
        ]
    )
    def test_list_filter_by_search_pathological_input_does_not_500(self, _name, search):
        # No `to_tsquery` to trip on unsafe characters; trigram tolerates anything
        # the URL layer admits. We pin the contract that pathological inputs return
        # an empty result set rather than raising.
        self.dashboard_api.create_dashboard({"name": "Dashboard overview"})

        response = self.dashboard_api.list_dashboards(
            query_params={"search": search},
            expected_status=status.HTTP_200_OK,
        )

        assert response["results"] == []

    @parameterized.expand(
        [
            ("at cap (200)", 200, status.HTTP_200_OK),
            ("just over cap (201)", 201, status.HTTP_400_BAD_REQUEST),
            ("very long (10k)", 10_000, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_list_filter_by_search_enforces_length_cap(self, _name, length, expected_status):
        self.dashboard_api.create_dashboard({"name": "Dashboard overview"})

        response = self.dashboard_api.list_dashboards(
            query_params={"search": "a" * length},
            expected_status=expected_status,
        )

        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response["attr"] == "search", f"expected error scoped to 'search', got {response}"
            assert "200 characters" in response["detail"], (
                f"expected error detail to mention the cap, got {response['detail']}"
            )

    @parameterized.expand(
        [
            ("email in name", "alerts+ops@example.com", "alerts+ops@example.com"),
            ("uuid in name", "run 1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed", "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"),
            ("dotted identifier", "com.acme.billing dashboard", "com.acme.billing"),
        ]
    )
    def test_list_filter_by_search_matches_literal_substring_below_trigram_threshold(
        self, _name, dashboard_name, search
    ):
        matching_id, _ = self.dashboard_api.create_dashboard({"name": dashboard_name})
        self.dashboard_api.create_dashboard({"name": "Totally unrelated"})

        response = self.dashboard_api.list_dashboards(query_params={"search": search})
        results = response["results"]

        match_type_by_id = {d["id"]: d["search_match_type"] for d in results}
        assert match_type_by_id.get(matching_id) == "exact", (
            "a literal substring must match and be labelled exact even when it scores below the trigram thresholds"
        )
        assert all(d["name"] != "Totally unrelated" for d in results)

    def test_list_filter_by_search_hides_similar_matches_when_exact_matches_exist(self):
        for name in ("dashboard overview", "sales dashboard", "dahsboard metrics", "Engineering metrics"):
            self.dashboard_api.create_dashboard({"name": name})

        response = self.dashboard_api.list_dashboards(query_params={"search": "dashboard"})
        results = response["results"]

        match_type_by_name = {d["name"]: d["search_match_type"] for d in results}
        assert match_type_by_name == {
            "dashboard overview": "exact",
            "sales dashboard": "exact",
        }, "similar matches must be hidden when exact matches exist"

    def test_list_filter_by_search_match_type_absent_without_search(self):
        self.dashboard_api.create_dashboard({"name": "Alpha"})

        response = self.dashboard_api.list_dashboards()
        results = response["results"]

        assert results
        assert all("search_match_type" not in d for d in results)

    def test_list_filter_by_search_matches_tag_content(self):
        tagged_id, _ = self.dashboard_api.create_dashboard({"name": "Q4 review", "tags": ["revenue-forecast"]})
        self.dashboard_api.create_dashboard({"name": "Unrelated", "tags": ["marketing"]})

        response = self.dashboard_api.list_dashboards(query_params={"search": "revenue-forecast"})
        results = response["results"]

        match_type_by_id = {d["id"]: d["search_match_type"] for d in results}
        assert match_type_by_id.get(tagged_id) == "exact", "a dashboard whose tag name contains the term must match"
        assert all(d["name"] != "Unrelated" for d in results)

    def test_list_filter_by_search_does_not_duplicate_dashboard_with_multiple_matching_tags(self):
        target_id, _ = self.dashboard_api.create_dashboard(
            {"name": "needle", "tags": ["needle-tag-a", "needle-tag-b", "needle-tag-c"]}
        )

        response = self.dashboard_api.list_dashboards(query_params={"search": "needle"})
        matching = [d["id"] for d in response["results"] if d["id"] == target_id]

        assert len(matching) == 1, (
            f"search=needle must return the dashboard once even though three tags + the name match it; "
            f"got {len(matching)} copies."
        )

    def test_list_includes_last_viewed_at_from_filesystem_logs(self):
        dashboard_recent_id, _ = self.dashboard_api.create_dashboard({"name": "Recently viewed"})
        dashboard_unseen_id, _ = self.dashboard_api.create_dashboard({"name": "Never viewed"})

        other_team = Team.objects.create(organization=self.organization)

        with time_machine.travel("2024-01-01T12:00:00Z", tick=False):
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type="dashboard",
                ref=str(dashboard_recent_id),
            )

        with time_machine.travel("2024-02-01T12:00:00Z", tick=False):
            FileSystemViewLog.objects.create(
                team=other_team,
                user=self.user,
                type="dashboard",
                ref=str(dashboard_unseen_id),
            )

        response = self.dashboard_api.list_dashboards(parent="environment")
        results_by_id = {dashboard["id"]: dashboard for dashboard in response["results"]}

        assert results_by_id[dashboard_recent_id]["last_viewed_at"] is not None
        assert isoparse(results_by_id[dashboard_recent_id]["last_viewed_at"]) == isoparse("2024-01-01T12:00:00+00:00")
        assert results_by_id[dashboard_unseen_id]["last_viewed_at"] is None

    @parameterized.expand(
        [
            (
                "pinned only",
                {"pinned": "true", "exclude_generated": "true"},
                ["Recently viewed", "Earlier viewed", "Never viewed"],
            ),
            (
                "recently viewed first",
                {"ordering": "-last_viewed_at"},
                ["Unpinned", "Never viewed", "Recently viewed", "Earlier viewed"],
            ),
        ]
    )
    def test_list_dashboards_orders_by_last_viewed_at(self, _name: str, query_params: dict, expected: list[str]):
        recently_viewed_id, _ = self.dashboard_api.create_dashboard({"name": "Recently viewed", "pinned": True})
        earlier_viewed_id, _ = self.dashboard_api.create_dashboard({"name": "Earlier viewed", "pinned": True})
        self.dashboard_api.create_dashboard({"name": "Never viewed", "pinned": True})
        self.dashboard_api.create_dashboard({"name": "Unpinned"})

        with time_machine.travel("2024-01-01T12:00:00Z", tick=False):
            FileSystemViewLog.objects.create(
                team=self.team, user=self.user, type="dashboard", ref=str(earlier_viewed_id)
            )
        with time_machine.travel("2024-02-01T12:00:00Z", tick=False):
            FileSystemViewLog.objects.create(
                team=self.team, user=self.user, type="dashboard", ref=str(recently_viewed_id)
            )

        response = self.dashboard_api.list_dashboards(parent="environment", query_params=query_params)

        names = [dashboard["name"] for dashboard in response["results"]]
        assert [name for name in names if name in expected] == expected

    @parameterized.expand(
        [
            ("default order", {}),
            ("pinned only", {"pinned": "true"}),
            ("search", {"search": "Tied"}),
        ]
    )
    def test_list_dashboards_pages_tied_rows_without_gaps_or_repeats(self, _name: str, query_params: dict) -> None:
        tied_ids = [self.dashboard_api.create_dashboard({"name": "Tied", "pinned": True})[0] for _ in range(5)]

        paged_ids: list[int] = []
        for offset in range(0, len(tied_ids), 2):
            response = self.dashboard_api.list_dashboards(
                parent="environment",
                query_params={**query_params, "limit": 2, "offset": offset},
            )
            paged_ids.extend(dashboard["id"] for dashboard in response["results"])

        assert paged_ids == sorted(tied_ids)

    def test_list_includes_folder_from_filesystem(self):
        filed_id, _ = self.dashboard_api.create_dashboard(
            {"name": "Filed dashboard", "_create_in_folder": "Marketing/Website"}
        )
        unfiled_id, _ = self.dashboard_api.create_dashboard({"name": "Unfiled dashboard"})

        response = self.dashboard_api.list_dashboards(parent="environment")
        results_by_id = {dashboard["id"]: dashboard for dashboard in response["results"]}

        # The folder is the file system path without the dashboard's own name
        assert results_by_id[filed_id]["folder"] == "Marketing/Website"
        # Dashboards created without an explicit folder land in the default unfiled folder
        assert results_by_id[unfiled_id]["folder"] == "Unfiled/Dashboards"

    def test_list_includes_the_file_system_entry_needed_to_move_a_dashboard(self):
        filed_id, _ = self.dashboard_api.create_dashboard(
            {"name": "Filed dashboard", "_create_in_folder": "Marketing/Website"}
        )

        response = self.dashboard_api.list_dashboards(parent="environment")
        result = {dashboard["id"]: dashboard for dashboard in response["results"]}[filed_id]

        entry = FileSystem.objects.get(team=self.team, type="dashboard", ref=str(filed_id), shortcut=False)
        # Together these are everything a move needs, so the list page never looks the entry up again.
        assert result["file_system_id"] == str(entry.id)
        assert result["file_system_path"] == entry.path
        # Unlike `folder`, the path keeps the dashboard's own name as its last segment
        assert result["file_system_path"] == "Marketing/Website/Filed dashboard"

    def test_list_picks_the_same_entry_every_time_when_a_dashboard_has_several(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "Twice filed", "_create_in_folder": "First"})
        second = FileSystem.objects.create(
            team=self.team, path="Second/Twice filed", type="dashboard", ref=str(dashboard_id), created_by=self.user
        )
        first = FileSystem.objects.get(team=self.team, type="dashboard", ref=str(dashboard_id), shortcut=False)
        first = min([first, second], key=lambda entry: entry.id)

        response = self.dashboard_api.list_dashboards(parent="environment")
        result = {dashboard["id"]: dashboard for dashboard in response["results"]}[dashboard_id]

        # Both annotations must resolve the same row, or a move would target one and report the other
        assert result["file_system_id"] == str(first.id)
        assert result["file_system_path"] == first.path

    def test_updating_a_dashboard_keeps_its_file_system_entry_in_the_response(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard(
            {"name": "Filed dashboard", "_create_in_folder": "Marketing/Website"}
        )
        entry = FileSystem.objects.get(team=self.team, type="dashboard", ref=str(dashboard_id), shortcut=False)

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"pinned": True})

        # The list gates "Move to another folder" on these, so an update that drops them un-files the row
        assert updated["file_system_id"] == str(entry.id)
        assert updated["file_system_path"] == entry.path

    def test_creating_a_dashboard_from_a_template_returns_its_file_system_entry(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": valid_template, "_create_in_folder": "Unfiled/Dashboards"},
        )
        assert response.status_code == 200, response.content

        created = response.json()
        entry = FileSystem.objects.get(team=self.team, type="dashboard", ref=str(created["id"]), shortcut=False)
        # This endpoint serializes a dashboard the list annotation never touched, and the list stores the
        # response as-is, so without the entry the new row offers no way to file it until a reload.
        assert created["file_system_id"] == str(entry.id)
        assert created["file_system_path"] == entry.path
        assert created["folder"] == "Unfiled/Dashboards"

    def test_creating_a_dashboard_returns_its_file_system_entry(self):
        dashboard_id, created = self.dashboard_api.create_dashboard(
            {"name": "Fresh dashboard", "_create_in_folder": "Marketing/Website"}
        )
        entry = FileSystem.objects.get(team=self.team, type="dashboard", ref=str(dashboard_id), shortcut=False)

        # The save signal files the dashboard, so a response saying otherwise disables its move action
        # until the list is reloaded.
        assert created["file_system_id"] == str(entry.id)
        assert created["file_system_path"] == entry.path

    def test_renaming_a_dashboard_returns_the_new_file_system_path(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard(
            {"name": "Old name", "_create_in_folder": "Marketing/Website"}
        )

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"name": "New name"})

        # The path's last segment is the dashboard's own name, and a move re-files the row under whatever
        # that segment says, so a stale path would rename the entry back.
        assert updated["file_system_path"] == "Marketing/Website/New name"

    def test_list_reports_no_file_system_entry_when_the_dashboard_has_none(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "Entryless dashboard"})
        FileSystem.objects.filter(team=self.team, type="dashboard", ref=str(dashboard_id)).delete()

        response = self.dashboard_api.list_dashboards(parent="environment")
        result = {dashboard["id"]: dashboard for dashboard in response["results"]}[dashboard_id]

        assert result["file_system_id"] is None
        assert result["file_system_path"] is None
        assert result["folder"] is None

    @parameterized.expand(
        [
            # The named folder matches only the dashboard filed directly in it — nested sub-folders excluded
            ("named_folder", "Marketing/Website", "in_folder"),
            # The empty string is the project root (the `depth=1`, no-prefix branch of _apply_folder_filter)
            ("project_root", "", "root"),
        ]
    )
    def test_list_filters_by_folder(self, _name: str, folder: str, expected_key: str):
        ids = {
            "in_folder": self.dashboard_api.create_dashboard(
                {"name": "In folder", "_create_in_folder": "Marketing/Website"}
            )[0],
            "nested": self.dashboard_api.create_dashboard(
                {"name": "Nested deeper", "_create_in_folder": "Marketing/Website/Landing"}
            )[0],
            "other": self.dashboard_api.create_dashboard({"name": "Other folder", "_create_in_folder": "Product"})[0],
            "root": self.dashboard_api.create_dashboard({"name": "Root dashboard", "_create_in_folder": ""})[0],
        }

        response = self.dashboard_api.list_dashboards(parent="environment", query_params={"folder": folder})
        result_ids = {dashboard["id"] for dashboard in response["results"]}

        # Set equality asserts the match is exact — every other dashboard (nested, other folder, root/named) is excluded
        assert result_ids == {ids[expected_key]}

    @snapshot_postgres_queries
    def test_retrieve_dashboard(self):
        dashboard = Dashboard.objects.create(team=self.team, name="private dashboard", created_by=self.user)

        with patch("products.dashboards.backend.access.record_dashboard_access") as mock_record_access:
            response_data = self.dashboard_api.get_dashboard(dashboard.pk)

        mock_record_access.assert_called_once_with(DashboardAccessMethod.HUMAN)

        self.assertIsNotNone(response_data["last_accessed_at"])
        self.assertEqual(response_data["name"], "private dashboard")
        self.assertEqual(response_data["description"], "")
        self.assertEqual(response_data["created_by"]["distinct_id"], self.user.distinct_id)
        self.assertEqual(response_data["created_by"]["first_name"], self.user.first_name)
        self.assertEqual(response_data["creation_mode"], "default")

    def test_create_basic_dashboard(self):
        # the front end sends an empty description even if not allowed to add one
        _, response_data = self.dashboard_api.create_dashboard({"name": "My new dashboard", "description": ""})

        self.assertEqual(response_data["name"], "My new dashboard")
        self.assertEqual(response_data["description"], "")
        self.assertEqual(response_data["tags"], [])
        self.assertEqual(response_data["creation_mode"], "default")

        instance = Dashboard.objects.get(id=response_data["id"])
        self.assertEqual(instance.name, "My new dashboard")

    def test_update_dashboard(self):
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="private dashboard",
            created_by=self.user,
            creation_mode="template",
        )
        _, response_data = self.dashboard_api.update_dashboard(
            dashboard.pk, {"name": "dashboard new name", "creation_mode": "duplicate"}
        )

        self.assertEqual(response_data["name"], "dashboard new name")
        self.assertEqual(response_data["created_by"]["distinct_id"], self.user.distinct_id)
        self.assertEqual(response_data["creation_mode"], "template")

        dashboard.refresh_from_db()
        self.assertEqual(dashboard.name, "dashboard new name")

    def test_update_dashboard_last_refresh(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard", created_by=self.user)
        last_refresh = now().replace(microsecond=0)

        self.dashboard_api.update_dashboard(dashboard.pk, {"last_refresh": last_refresh.isoformat()})

        dashboard.refresh_from_db()
        self.assertEqual(dashboard.last_refresh, last_refresh)

    def test_dashboard_tile_spacing_is_saved_and_duplicated(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"grid_spacing": "relaxed"})
        self.assertEqual(updated["customization"], {"tile_spacing": "relaxed"})

        Dashboard.objects.filter(id=dashboard_id).update(customization={"show_legend": False})
        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"grid_spacing": "wide"})
        self.assertEqual(updated["customization"], {"tile_spacing": "wide"})

        copied_id, copied = self.dashboard_api.create_dashboard({"name": "copy", "use_dashboard": dashboard_id})
        self.assertEqual(copied["customization"], {"tile_spacing": "wide"})
        self.assertEqual(
            Dashboard.objects.get(id=copied_id).customization, {"show_legend": False, "tile_spacing": "wide"}
        )

    def test_dashboard_groups_are_saved_replaced_cleared_and_duplicated(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        _, updated = self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "grid_spacing": "relaxed",
                "groups": {
                    "plans": {"title": "Pricing plans", "collapsed": True, "color": "purple"},
                    "regions": {},
                },
            },
        )
        self.assertEqual(
            updated["customization"],
            {
                "tile_spacing": "relaxed",
                "group_titles": {"plans": "Pricing plans"},
                "groups": {
                    "plans": {"title": "Pricing plans", "collapsed": True, "color": "purple"},
                    "regions": {"collapsed": False, "color": None},
                },
            },
        )

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"groups": {"plans": {"title": "Plans"}}})
        plans_only = {
            "tile_spacing": "relaxed",
            "group_titles": {"plans": "Plans"},
            "groups": {"plans": {"title": "Plans", "collapsed": False, "color": None}},
        }
        self.assertEqual(updated["customization"], plans_only)
        self.assertEqual(
            Dashboard.objects.get(id=dashboard_id).customization,
            {"tile_spacing": "relaxed", "groups": {"plans": {"title": "Plans"}}},
        )

        _, copied = self.dashboard_api.create_dashboard({"name": "copy", "use_dashboard": dashboard_id})
        self.assertEqual(copied["customization"], plans_only)

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"groups": None})
        self.assertEqual(updated["customization"], {"tile_spacing": "relaxed"})

    @parameterized.expand(
        [
            ("replace", {" plans ": "New plans", "new": "New group"}, {"plans": "New plans", "new": "New group"}),
            ("empty", {}, {}),
            ("null", None, {}),
        ]
    )
    def test_legacy_group_titles_preserve_group_settings(
        self, _name: str, titles: dict[str, str] | None, expected_titles: dict[str, str]
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        settings = {"collapsed": True, "color": "purple"}
        Dashboard.objects.filter(id=dashboard_id).update(
            customization={
                "tile_spacing": "relaxed",
                "group_titles": {"legacy": "Legacy title"},
                "groups": {"plans": {"title": "Plans", **settings}, "regions": {"title": "Regions", **settings}},
            }
        )

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {"group_titles": titles})

        stored_groups: dict[str, dict[str, Any]] = {"plans": dict(settings), "regions": dict(settings)}
        for key, title in expected_titles.items():
            stored_groups.setdefault(key, {})["title"] = title
        self.assertEqual(updated["customization"].get("group_titles", {}), expected_titles)
        self.assertEqual(
            updated["customization"]["groups"],
            {key: {"collapsed": False, "color": None, **group} for key, group in stored_groups.items()},
        )
        self.assertEqual(
            Dashboard.objects.get(id=dashboard_id).customization, {"tile_spacing": "relaxed", "groups": stored_groups}
        )

    def test_legacy_group_titles_on_create_are_stored_as_groups(self) -> None:
        dashboard_id, response = self.dashboard_api.create_dashboard(
            {"name": "dashboard", "group_titles": {"plans": "Plans"}}
        )

        self.assertEqual(response["customization"]["group_titles"], {"plans": "Plans"})
        self.assertEqual(
            Dashboard.objects.get(id=dashboard_id).customization, {"groups": {"plans": {"title": "Plans"}}}
        )

    @parameterized.expand([("create",), ("update",)])
    def test_groups_and_group_titles_together_are_rejected(self, action: str) -> None:
        data = {"group_titles": {"old": "Old"}, "groups": {"new": {"title": "New"}}}
        if action == "create":
            _, response = self.dashboard_api.create_dashboard(
                {"name": "dashboard", **data}, expected_status=status.HTTP_400_BAD_REQUEST
            )
        else:
            dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
            _, response = self.dashboard_api.update_dashboard(
                dashboard_id, data, expected_status=status.HTTP_400_BAD_REQUEST
            )

        self.assertEqual(response["attr"], "groups")

    @parameterized.expand(
        [
            ("drop_groups_left_with_only_a_title", 100, False, 1),
            ("keep_settings_at_limit", 99, True, 100),
            ("reject_above_limit", 100, True, None),
        ]
    )
    def test_legacy_group_titles_respect_group_limit(
        self, _name: str, count: int, collapsed: bool, expected_count: int | None
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        customization = {
            "groups": {
                str(index): {"title": "Old title", **({"collapsed": True} if collapsed else {})}
                for index in range(count)
            }
        }
        Dashboard.objects.filter(id=dashboard_id).update(customization=customization)
        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {"group_titles": {"new": "New title"}},
            expected_status=status.HTTP_400_BAD_REQUEST if expected_count is None else status.HTTP_200_OK,
        )
        if expected_count is None:
            self.assertEqual(response["attr"], "group_titles")
            self.assertEqual(Dashboard.objects.get(id=dashboard_id).customization, customization)
        else:
            self.assertEqual(len(response["customization"]["groups"]), expected_count)
            self.assertEqual(response["customization"]["group_titles"], {"new": "New title"})

    def test_writing_groups_replaces_group_titles_saved_earlier(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        Dashboard.objects.filter(id=dashboard_id).update(customization={"group_titles": {"plans": "Pricing plans"}})

        self.dashboard_api.update_dashboard(dashboard_id, {"groups": {"regions": {"title": "Regions"}}})

        self.assertEqual(
            Dashboard.objects.get(id=dashboard_id).customization, {"groups": {"regions": {"title": "Regions"}}}
        )

    def test_dashboard_group_keys_are_stripped_to_match_tile_group_keys(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})
        tile_id = self.dashboard_api.get_dashboard(dashboard_id)["tiles"][0]["id"]

        self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_id, "group_key": " plans "}]})
        _, updated = self.dashboard_api.update_dashboard(
            dashboard_id, {"groups": {" plans ": {"title": "Pricing plans"}}}
        )

        dashboard = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        stripped = {"plans": {"title": "Pricing plans", "collapsed": False, "color": None}}
        self.assertEqual(updated["customization"], {"groups": stripped, "group_titles": {"plans": "Pricing plans"}})
        self.assertEqual(dashboard["tiles"][0]["group_key"], "plans")
        self.assertEqual(dashboard["customization"]["groups"], stripped)

    @parameterized.expand(
        [
            ("blank_key", {"   ": {}}),
            ("too_long_key", {"k" * 101: {}}),
            ("keys_equal_after_strip", {"plans": {}, " plans ": {}}),
            ("null_character_key", {"plans\u0000": {}}),
            ("too_many_groups", {f"group-{index}": {} for index in range(101)}),
            ("title_too_long", {"plans": {"title": "t" * 201}}),
            ("unknown_color", {"plans": {"color": "pink"}}),
            ("settings_not_an_object", {"plans": "Pricing plans"}),
        ]
    )
    def test_dashboard_groups_are_rejected_when_invalid(self, _name: str, groups: dict) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id, {"groups": groups}, expected_status=status.HTTP_400_BAD_REQUEST
        )

        self.assertTrue(response["attr"].startswith("groups"), response)

    @parameterized.expand(
        [
            ("layout_compaction", "horizontal"),
            ("layout_compaction", "stable"),
            ("group_display", "tabs"),
        ]
    )
    def test_dashboard_display_mode_is_saved_and_duplicated(self, setting: str, mode: str) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        _, updated = self.dashboard_api.update_dashboard(dashboard_id, {setting: mode})
        self.assertEqual(updated["customization"], {setting: mode})

        copied_id, copied = self.dashboard_api.create_dashboard({"name": "copy", "use_dashboard": dashboard_id})
        self.assertEqual(copied["customization"], {setting: mode})
        self.assertEqual(Dashboard.objects.get(id=copied_id).customization, {setting: mode})

    @parameterized.expand(
        [
            ("layout_compaction", "dashboard grid compaction configured", "vertical", "horizontal"),
            ("group_display", "dashboard group display configured", "sections", "tabs"),
        ]
    )
    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_dashboard_display_mode_reports_every_mode_change(
        self, setting: str, event: str, default_mode: str, other_mode: str, mock_report_user_action: MagicMock
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        mock_report_user_action.reset_mock()

        self.dashboard_api.update_dashboard(dashboard_id, {setting: other_mode})
        self.dashboard_api.update_dashboard(dashboard_id, {setting: default_mode})

        mode_calls = [call for call in mock_report_user_action.call_args_list if call.args[1] == event]
        self.assertEqual(
            [call.args[2] for call in mode_calls],
            [
                {"dashboard_id": dashboard_id, f"previous_{setting}": default_mode, setting: other_mode},
                {"dashboard_id": dashboard_id, f"previous_{setting}": other_mode, setting: default_mode},
            ],
        )

    def test_dashboard_tile_spacing_recovers_from_malformed_customization(self):
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard", customization=[])

        retrieved = self.dashboard_api.get_dashboard(dashboard.id)
        self.assertEqual(retrieved["customization"], {})

        _, updated = self.dashboard_api.update_dashboard(dashboard.id, {"grid_spacing": "condensed"})
        self.assertEqual(updated["customization"], {"tile_spacing": "condensed"})

    def test_dashboard_tile_spacing_requires_a_known_preset(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {"grid_spacing": "extra-wide"},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(response["attr"], "grid_spacing")

    @parameterized.expand([("layout_compaction",), ("group_display",)])
    def test_dashboard_display_mode_requires_a_known_mode(self, setting: str) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {setting: "none"},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(response["attr"], setting)

    @patch("products.product_analytics.backend.presentation.insight.record_dashboard_cache_outcome")
    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    def test_update_dashboard_does_not_record_cache_outcomes(
        self,
        mock_calculate: mock.MagicMock,
        mock_record_outcome: mock.MagicMock,
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Dashboard", created_by=self.user)
        insight = Insight.objects.create(
            team=self.team,
            created_by=self.user,
            query={"kind": "DataTableNode", "source": {"kind": "EventsQuery", "select": ["*"]}},
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        mock_calculate.return_value = InsightResult(
            result=[],
            last_refresh=now(),
            cache_key="cache-key",
            is_cached=False,
            timezone=self.team.timezone,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
            {"name": "Updated dashboard"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_record_outcome.assert_not_called()

    def test_cannot_update_dashboard_with_invalid_filters(self) -> None:
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="private dashboard",
            created_by=self.user,
            creation_mode="template",
        )
        self.dashboard_api.update_dashboard(
            dashboard.pk,
            {
                "filters": [
                    {
                        "key": "brand",
                        "value": ["1"],
                        "operator": "exact",
                        "type": "event",
                    }
                ]
            },
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        dashboard.refresh_from_db()
        self.assertEqual(dashboard.filters, {})

    def test_can_clear_dashboard_filters(self) -> None:
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="dashboard",
            created_by=self.user,
            filters={"date_from": "-7d"},
        )

        self.dashboard_api.update_dashboard(dashboard.pk, {"filters": {}})

        dashboard.refresh_from_db()
        self.assertEqual(dashboard.filters, {})

    def test_cannot_update_dashboard_with_invalid_variables(self):
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="dashboard",
            created_by=self.user,
            variables={"existing": "value"},
        )
        _, response = self.dashboard_api.update_dashboard(
            dashboard.pk,
            {"variables": ["not", "a", "dict"]},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(response["detail"], "Variables must be a dictionary")

        dashboard.refresh_from_db()
        self.assertEqual(dashboard.variables, {"existing": "value"})

    def test_create_dashboard_item(self):
        dashboard = Dashboard.objects.create(team=self.team, name="public dashboard")
        self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard.pk],
                "name": "dashboard item",
                "last_refresh": now(),  # This happens when you duplicate a dashboard item, caused error,
            }
        )

        dashboard_item = Insight.objects.get()
        self.assertEqual(dashboard_item.name, "dashboard item")
        self.assertEqual(list(dashboard_item.dashboards.all()), [dashboard])
        # Short ID is automatically generated
        self.assertRegex(dashboard_item.short_id, r"[0-9A-Za-z_-]{8}")

    def test_shared_dashboard(self):
        self.client.logout()
        dashboard = Dashboard.objects.create(team=self.team, name="public dashboard")
        SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, access_token="testtoken", enabled=True)

        response = self.client.get("/shared_dashboard/testtoken")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_shared_dashboard_does_not_expose_where_it_is_filed(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard(
            {"name": "public dashboard", "_create_in_folder": "Acquisitions/Project Falcon"}
        )
        dashboard = Dashboard.objects.get(id=dashboard_id)
        SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, access_token="testtoken", enabled=True)
        self.client.logout()

        response = self.client.get("/shared_dashboard/testtoken")
        assert response.status_code == status.HTTP_200_OK

        # The share page serializes the dashboard straight off the sharing configuration, so the fields fall
        # back to reading the entry. Every one of them names a folder an anonymous viewer must not see.
        payload = response.content.decode()
        assert "Project Falcon" not in payload
        assert "Acquisitions" not in payload

    def test_return_cached_results_bleh(self):
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard")

        query = browser_filtered_pageview_query()

        item = Insight.objects.create(query=query, team=self.team, short_id="item11")
        DashboardTile.objects.create(dashboard=dashboard, insight=item)
        item2 = Insight.objects.create(query=query, team=self.team, short_id="item22")
        DashboardTile.objects.create(dashboard=dashboard, insight=item2)
        response = self.dashboard_api.get_dashboard(dashboard.pk, query_params={"refresh": False, "use_cache": True})
        self.assertEqual(response["tiles"][0]["insight"]["result"], None)

        # cache results
        response = self.client.get(f"/api/projects/{self.team.id}/insights/{item.pk}?refresh=true").json()

        response = self.client.get(f"/api/projects/{self.team.id}/insights/{item2.pk}?refresh=true").json()

        # Now the dashboard has data without having to refresh
        response = self.dashboard_api.get_dashboard(dashboard.pk, query_params={"refresh": False, "use_cache": True})
        last_accessed_at = Dashboard.objects.get().last_accessed_at
        assert last_accessed_at is not None
        self.assertAlmostEqual(
            last_accessed_at,
            now(),
            delta=datetime.timedelta(seconds=5),
        )
        self.assertEqual(response["tiles"][0]["insight"]["result"][0]["count"], 0)

    def test_impersonated_view_does_not_bump_last_accessed_at(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard", created_by=self.user)

        with patch("products.dashboards.backend.presentation.views.dashboard.is_impersonated", return_value=True):
            response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.pk}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        dashboard.refresh_from_db()
        self.assertIsNone(dashboard.last_accessed_at)

    # :KLUDGE: avoid making extra queries that are explicitly not cached in tests. Avoids false N+1-s.
    @override_settings(PERSON_ON_EVENTS_OVERRIDE=False, PERSON_ON_EVENTS_V2_OVERRIDE=False)
    @snapshot_postgres_queries
    def test_adding_insights_is_not_nplus1_for_gets(self):
        with mute_selected_signals():
            dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

            baseline = 11
            # Each dashboard GET that materializes at least one insight runner performs one
            # property-access-control feature check, memoized across all runners on the dashboard
            # by `get_restricted_properties_for_team`'s per-scope cache. It costs no Postgres
            # queries: the runner passes its already-loaded team, so the check skips the Team
            # lookup, and with the feature unavailable no PropertyAccessControl rows are read.

            with self.assertNumQueries(baseline + 10):
                self.dashboard_api.get_dashboard(dashboard_id, query_params={"no_items_field": "true"})

            # baseline + 10 + 7 once at least one insight materializes. Three of the 7 read the
            # revenue, marketing and customer analytics configs that go into the query cache key,
            # and one reads the insights' alerts that only the alerts platform keeps.
            self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
            with self.assertNumQueries(baseline + 10 + 7):
                self.dashboard_api.get_dashboard(dashboard_id, query_params={"no_items_field": "true"})

            self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
            with self.assertNumQueries(baseline + 10 + 7):
                self.dashboard_api.get_dashboard(dashboard_id, query_params={"no_items_field": "true"})

        self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
        with self.assertNumQueries(baseline + 10 + 7):
            self.dashboard_api.get_dashboard(dashboard_id, query_params={"no_items_field": "true"})

    @parameterized.expand([("get",), ("stream",)])
    def test_insight_alerts_do_not_nplus1_dashboard_gets(self, endpoint: str) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})

        def _add_insight_with_alerts() -> None:
            insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
            threshold = Threshold.objects.create(
                team=self.team,
                insight_id=insight_id,
                created_by=self.user,
                configuration={"type": "absolute", "bounds": {"upper": 1}},
            )
            # one threshold alert and one detector alert — AlertSerializer emits threshold and
            # subscribed_users per alert, the two relations that regress to per-alert queries
            for alert_threshold in (threshold, None):
                alert = AlertConfiguration.objects.create(
                    team=self.team,
                    insight_id=insight_id,
                    created_by=self.user,
                    name="alert",
                    threshold=alert_threshold,
                    condition={"type": "absolute_value"},
                    config={"type": "TrendsAlertConfig", "series_index": 0},
                    detector_config=None if alert_threshold else {"type": "zscore", "threshold": 3},
                )
                AlertSubscription.objects.create(user=self.user, alert_configuration=alert, created_by=self.user)

        def _dashboard_reads() -> tuple[int, int]:
            # A streamed tile queries from another thread, which the query capture does not see, so the
            # reads of the alerts kept only on the platform are counted at the alerts facade as well.
            with (
                capture_db_queries() as ctx,
                patch(
                    "products.alerts.backend.facade.platform.native_insight_alert_ids_by_insight",
                    wraps=native_insight_alert_ids_by_insight,
                ) as platform_reads,
            ):
                if endpoint == "stream":
                    streamed = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/stream_tiles/")
                    b"".join(streamed.streaming_content)  # type: ignore[attr-defined]
                else:
                    self.dashboard_api.get_dashboard(dashboard_id, query_params={"no_items_field": "true"})
            return len(ctx.captured_queries), platform_reads.call_count

        _add_insight_with_alerts()
        _dashboard_reads()  # warmup: absorbs one-off writes like last_accessed_at
        baseline = _dashboard_reads()

        _add_insight_with_alerts()
        _add_insight_with_alerts()
        self.assertEqual(_dashboard_reads(), baseline)
        self.assertEqual(baseline[1], 1)

    @snapshot_postgres_queries
    def test_listing_dashboards_is_not_nplus1(self) -> None:
        self.client.logout()

        self.organization.available_product_features = []
        self.organization.save()

        # Set up restricted access (equivalent of old access_control)
        AccessControl.objects.create(
            team=self.team,
            access_level="none",
            resource="project",
            resource_id=str(self.team.id),
        )

        user_with_collaboration = User.objects.create_and_join(
            self.organization, "no-collaboration-feature@posthog.com", None
        )

        # Grant access to the new user
        AccessControl.objects.create(
            team=self.team,
            access_level="member",
            resource="project",
            resource_id=str(self.team.id),
            organization_member=user_with_collaboration.organization_memberships.first(),
        )

        self.client.force_login(user_with_collaboration)
        get_ip_restrictions_for_principal(user_with_collaboration)

        with self.assertNumQueries(6):
            self.dashboard_api.list_dashboards()

        for i in range(5):
            dashboard_id, _ = self.dashboard_api.create_dashboard({"name": f"dashboard-{i}", "description": i})
            for j in range(3):
                self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": f"insight-{j}"})

            with self.assertNumQueries(FuzzyInt(8, 10)):
                self.dashboard_api.list_dashboards(query_params={"limit": 300})

    def test_listing_dashboards_does_not_include_tiles(self) -> None:
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard-1"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard-2"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_two_id, dashboard_one_id], "name": f"insight"})

        assert len(self.dashboard_api.get_dashboard(dashboard_one_id)["tiles"]) == 1
        assert len(self.dashboard_api.get_dashboard(dashboard_two_id)["tiles"]) == 1

        response = self.dashboard_api.list_dashboards(query_params={"limit": 100})

        assert [r.get("items", None) for r in response["results"]] == [None, None]
        assert [r.get("tiles", None) for r in response["results"]] == [None, None]

    def test_loading_individual_dashboard_does_not_prefetch_all_possible_tiles(self) -> None:
        dashboard_one = Dashboard.objects.create(team=self.team, name="dashboard-1")
        dashboard_two = Dashboard.objects.create(team=self.team, name="dashboard-2")
        shared_insight = Insight.objects.create(team=self.team, name="shared", query=default_pageview_query())
        shared_tile = DashboardTile.objects.create(dashboard=dashboard_one, insight=shared_insight)
        dashboard_one_only_tile = DashboardTile.objects.create(
            dashboard=dashboard_one,
            insight=Insight.objects.create(team=self.team, name="dashboard-1 only", query=default_pageview_query()),
        )
        # The response lists every dashboard that holds the shared insight. The GET therefore also loads this tile.
        DashboardTile.objects.create(dashboard=dashboard_two, insight=shared_insight)
        unrelated_tile = DashboardTile.objects.create(
            dashboard=dashboard_two,
            insight=Insight.objects.create(team=self.team, name="dashboard-2 only", query=default_pageview_query()),
        )

        loaded_tile_ids: set[int] = set()

        def record_loaded_tile(instance: DashboardTile, **kwargs: object) -> None:
            loaded_tile_ids.add(instance.pk)

        post_init.connect(record_loaded_tile, sender=DashboardTile)
        try:
            self.dashboard_api.get_dashboard(dashboard_one.pk)
        finally:
            post_init.disconnect(record_loaded_tile, sender=DashboardTile)

        assert {shared_tile.pk, dashboard_one_only_tile.pk} <= loaded_tile_ids
        assert unrelated_tile.pk not in loaded_tile_ids

    def test_no_cache_available(self):
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard")
        with time_machine.travel("2020-01-04T13:00:01Z", tick=False):
            # Pretend we cached something a while ago, but we won't have anything in the redis cache
            insight = Insight.objects.create(
                query=browser_filtered_pageview_query(),
                team=self.team,
                last_refresh=now(),
            )
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        with time_machine.travel("2020-01-20T13:00:01Z", tick=False):
            response = self.dashboard_api.get_dashboard(dashboard.pk)

        self.assertEqual(response["tiles"][0]["insight"]["result"], None)
        self.assertEqual(response["tiles"][0]["last_refresh"], None)

    def test_refresh_cache(self):
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard")

        with time_machine.travel("2020-01-04T13:00:01Z", tick=False):
            # Pretend we cached something a while ago, but we won't have anything in the redis cache
            item_default: Insight = Insight.objects.create(
                query=browser_filtered_pageview_query(),
                team=self.team,
                order=0,
            )
            DashboardTile.objects.create(dashboard=dashboard, insight=item_default)
            item_trends: Insight = Insight.objects.create(
                query=insight_query(
                    {
                        "kind": "TrendsQuery",
                        "series": [{"kind": "EventsNode", "event": "$pageview"}],
                        "interval": "day",
                        "trendsFilter": {"display": "ActionsLineGraph"},
                    }
                ),
                team=self.team,
                order=1,
            )
        DashboardTile.objects.create(dashboard=dashboard, insight=item_trends)

        with time_machine.travel("2020-01-20T13:00:01Z", tick=False):
            response_data = self.dashboard_api.get_dashboard(dashboard.pk, query_params={"refresh": True})

            self.assertEqual(response_data["tiles"][0]["is_cached"], False)
            self.assertIsNotNone(response_data["tiles"][0]["insight"]["result"])
            self.assertIsNotNone(response_data["tiles"][0]["insight"]["last_refresh"])
            self.assertIsNotNone(response_data["tiles"][0]["last_refresh"])
            self.assertEqual(response_data["tiles"][0]["insight"]["result"][0]["count"], 0)

            self.assertAlmostEqual(
                isoparse(response_data["tiles"][0]["last_refresh"]),
                now(),
                delta=datetime.timedelta(seconds=5),
            )
            self.assertAlmostEqual(
                isoparse(response_data["tiles"][1]["last_refresh"]),
                now(),
                delta=datetime.timedelta(seconds=5),
            )

    def test_dashboard_endpoints(self):
        # create
        _, response_json = self.dashboard_api.create_dashboard({"name": "Default", "pinned": "true"})
        self.assertEqual(response_json["name"], "Default")
        self.assertEqual(response_json["creation_mode"], "default")
        self.assertEqual(response_json["pinned"], True)

        # retrieve
        response = self.dashboard_api.list_dashboards()
        pk = Dashboard.objects.first().pk  # type: ignore
        self.assertEqual(response["results"][0]["id"], pk)
        self.assertEqual(response["results"][0]["name"], "Default")

        # soft-delete
        self.dashboard_api.soft_delete(pk, "dashboards")
        self.dashboard_api.get_dashboard(pk, expected_status=status.HTTP_404_NOT_FOUND)
        response = self.dashboard_api.list_dashboards()
        self.assertEqual(len(response["results"]), 0)

        # restore after soft-deletion
        self.dashboard_api.update_dashboard(pk, {"deleted": False})

        response = self.dashboard_api.list_dashboards()
        self.assertEqual(len(response["results"]), 1)

        self.dashboard_api.get_dashboard(pk, expected_status=status.HTTP_200_OK)

    def test_dashboard_restore_logs_activity(self):
        ActivityLog.objects.all().delete()
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "Activity board"})

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")
        self.dashboard_api.update_dashboard(dashboard_id, {"deleted": False})

        log = ActivityLog.objects.get(scope="Dashboard", activity="restored", item_id=str(dashboard_id))
        assert log.detail["name"] == "Activity board"  # type: ignore

    @patch(
        "products.dashboards.backend.presentation.views.dashboard.DashboardSerializer._validate_tiles_before_saving",
        side_effect=ValidationError("rejected"),
    )
    @patch("products.dashboards.backend.presentation.views.dashboard.clear_dashboard_from_group_type_mapping")
    def test_rejected_delete_keeps_group_type_mapping(self, mock_clear, _mock_validate) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "Group board"})

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/", {"deleted": True}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_clear.assert_not_called()

    @parameterized.expand([("viewer",), ("none",)])
    def test_dashboard_delete_and_restore_skip_insights_the_member_cannot_edit(self, insight_access: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "Team"})
        locked_id, _ = self.dashboard_api.create_insight({"name": "Locked", "dashboards": [dashboard_id]})
        open_id, _ = self.dashboard_api.create_insight({"name": "Open", "dashboards": [dashboard_id]})
        AccessControl.objects.create(
            team=self.team, resource="insight", resource_id=str(locked_id), access_level=insight_access
        )
        member = self._create_user("member@example.com", level=OrganizationMembership.Level.MEMBER)
        self.client.force_login(member)

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/bulk_delete/",
            {"ids": [dashboard_id], "delete_insights": True},
            format="json",
        )

        assert response.json()["skipped_insights"] == [locked_id]
        assert Insight.objects_including_soft_deleted.get(id=locked_id).deleted is False
        assert Insight.objects_including_soft_deleted.get(id=open_id).deleted is True

        Insight.objects_including_soft_deleted.filter(id=locked_id).update(deleted=True)
        response = self.client.patch(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/", {"deleted": False})

        assert response.json()["skipped_insights"] == [locked_id]
        assert Insight.objects_including_soft_deleted.get(id=locked_id).deleted is True
        assert Insight.objects_including_soft_deleted.get(id=open_id).deleted is False
        tiles = DashboardTile.objects_including_soft_deleted.filter(dashboard_id=dashboard_id)
        assert tiles.get(insight_id=locked_id).deleted is True
        assert tiles.get(insight_id=open_id).deleted is False

    def test_dashboard_write_key_cannot_cascade_to_insights(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "For the key"})
        insight_id, _ = self.dashboard_api.create_insight({"name": "Requests", "dashboards": [dashboard_id]})
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="dashboards only",
            user=self.user,
            secure_value=hash_key_value(token),
            scopes=["dashboard:write"],
            scoped_teams=[],
            scoped_organizations=[],
        )
        self.client.logout()

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/bulk_delete/",
            {"ids": [dashboard_id], "delete_insights": True},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert Insight.objects_including_soft_deleted.get(id=insight_id).deleted is False

        Dashboard.objects.filter(id=dashboard_id).update(deleted=True)
        Insight.objects_including_soft_deleted.filter(id=insight_id).update(deleted=True)
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/",
            {"deleted": False},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert Insight.objects_including_soft_deleted.get(id=insight_id).deleted is True

    def test_delete_does_not_delete_insights_by_default(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})
        insight_id, _ = self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard_id],
                "name": "some_item",
            }
        )

        dashboard_before_delete = self.dashboard_api.get_dashboard(dashboard_id)
        assert len(dashboard_before_delete["tiles"]) == 1

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")
        self.dashboard_api.get_dashboard(dashboard_id, expected_status=status.HTTP_404_NOT_FOUND)
        self.dashboard_api.get_insight(insight_id, self.team.id, expected_status=status.HTTP_200_OK)

        with self.assertRaises(DashboardTile.DoesNotExist):
            DashboardTile.objects.get(dashboard_id=dashboard_id, insight_id=insight_id)

        tile = DashboardTile.objects_including_soft_deleted.get(dashboard_id=dashboard_id, insight_id=insight_id)
        assert tile.deleted is True

    @parameterized.expand([(False,), (True,)])
    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_bulk_delete_insights_option_and_project_boundary(
        self, delete_insights: bool, mock_report_user_action: MagicMock
    ) -> None:
        first_id, _ = self.dashboard_api.create_dashboard({"name": "First board"})
        second_id, _ = self.dashboard_api.create_dashboard({"name": "Second board"})
        insight_id, _ = self.dashboard_api.create_insight({"name": "Requests", "dashboards": [first_id, second_id]})
        remaining_id, _ = self.dashboard_api.create_dashboard({"name": "Remaining board"})
        shared_insight_id, _ = self.dashboard_api.create_insight(
            {"name": "Shared requests", "dashboards": [first_id, second_id, remaining_id]}
        )
        other_team = Team.objects.create(organization=self.organization)
        other_dashboard = Dashboard.objects.create(team=other_team, name="Other board")

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/bulk_delete/",
            {"ids": [first_id, second_id, first_id, other_dashboard.id], "delete_insights": delete_insights},
            format="json",
        )

        assert response.status_code == 200
        assert response.json() == {
            "deleted": [first_id, second_id],
            "skipped": [{"id": other_dashboard.id, "reason": "Dashboard not found"}],
            "skipped_insights": [],
        }
        bulk_events = [
            call for call in mock_report_user_action.call_args_list if call.args[1] == "dashboards bulk deleted"
        ]
        assert len(bulk_events) == 1
        assert bulk_events[0].args == (
            self.user,
            "dashboards bulk deleted",
            {"requested_count": 3, "deleted_count": 2, "skipped_count": 1, "delete_insights": delete_insights},
        )
        assert bulk_events[0].kwargs == {"team": self.team, "request": mock.ANY}
        assert Dashboard.objects.filter(team=self.team, id__in=[first_id, second_id]).count() == 0
        assert Dashboard.objects.filter(team=other_team, id=other_dashboard.id).exists()
        assert Insight.objects.filter(team=self.team, id=insight_id).exists() is not delete_insights
        assert Insight.objects.filter(team=self.team, id=shared_insight_id).exists()
        assert DashboardTile.objects.filter(dashboard_id=remaining_id, insight_id=shared_insight_id).exists()
        assert not DashboardTile.objects.filter(dashboard_id__in=[first_id, second_id]).exists()
        assert not FileSystem.objects.filter(
            team=self.team, type="dashboard", ref__in=[str(first_id), str(second_id)]
        ).exists()
        assert (
            ActivityLog.objects.filter(
                team_id=self.team.id, scope="Dashboard", activity="deleted", item_id__in=[str(first_id), str(second_id)]
            ).count()
            == 2
        )

    @parameterized.expand([([],), ([0],), (list(range(1, 102)),)])
    def test_bulk_delete_rejects_invalid_ids(self, ids: list[int]) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/bulk_delete/", {"ids": ids}, format="json"
        )
        assert response.status_code == 400

    def test_bulk_delete_skips_dashboards_without_edit_access(self) -> None:
        editable_id, _ = self.dashboard_api.create_dashboard({"name": "Editable board"})
        viewer_id, _ = self.dashboard_api.create_dashboard({"name": "View-only board"})
        user = self._create_user("dashboard-viewer@example.com", level=OrganizationMembership.Level.MEMBER)
        membership = user.organization_memberships.get(organization=self.organization)
        for dashboard_id, access_level in ((editable_id, "editor"), (viewer_id, "viewer")):
            AccessControl.objects.create(
                team=self.team,
                resource="dashboard",
                resource_id=str(dashboard_id),
                access_level=access_level,
                organization_member=membership,
            )
        self.client.force_login(user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/bulk_delete/",
            {"ids": [editable_id, viewer_id]},
            format="json",
        )

        assert response.status_code == 200
        assert response.json() == {
            "deleted": [editable_id],
            "skipped": [{"id": viewer_id, "reason": "You do not have permission to edit this dashboard"}],
            "skipped_insights": [],
        }
        assert Dashboard.objects.filter(team=self.team, id=viewer_id).exists()

    def test_delete_dashboard_can_delete_tiles(self):
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})

        insight_on_one_dashboard_id, _ = self.dashboard_api.create_insight(
            {"name": "on one dashboard", "dashboards": [dashboard_one_id]}
        )

        insight_on_two_dashboards_id, _ = self.dashboard_api.create_insight(
            {
                "name": "on two dashboards",
                "dashboards": [dashboard_one_id, dashboard_two_id],
            }
        )

        dashboard_one_before_delete = self.dashboard_api.get_dashboard(dashboard_one_id)
        assert len(dashboard_one_before_delete["tiles"]) == 2

        dashboard_two_before_delete = self.dashboard_api.get_dashboard(dashboard_two_id)
        assert len(dashboard_two_before_delete["tiles"]) == 1

        self.dashboard_api.soft_delete(dashboard_one_id, "dashboards", {"delete_insights": True})

        self.dashboard_api.get_insight(
            insight_on_one_dashboard_id,
            self.team.id,
            expected_status=status.HTTP_404_NOT_FOUND,
        )
        self.dashboard_api.get_insight(
            insight_on_two_dashboards_id,
            self.team.id,
            expected_status=status.HTTP_200_OK,
        )

        dashboard_two_after_delete = self.dashboard_api.get_dashboard(dashboard_two_id)
        assert len(dashboard_two_after_delete["tiles"]) == 1

    def test_delete_dashboard_with_insights_removes_filesystem_entries(self):
        """
        Cascading insight deletion via the dashboard endpoint uses bulk update under the hood,
        which bypasses signals. The serializer must explicitly resync FileSystem entries so the
        Recents sidebar stops surfacing dead references.
        """
        from posthog.models.file_system.file_system import FileSystem

        dashboard_id, _ = self.dashboard_api.create_dashboard({})
        insight_id, _ = self.dashboard_api.create_insight(
            {"name": "to be cascade-deleted", "dashboards": [dashboard_id]}
        )

        insight = Insight.objects.get(id=insight_id)
        assert FileSystem.objects.filter(team=self.team, type="insight", ref=insight.short_id).exists()
        FileSystemViewLog.objects.create(team=self.team, user=self.user, type="insight", ref=insight.short_id)

        self.dashboard_api.soft_delete(dashboard_id, "dashboards", {"delete_insights": True})

        insight.refresh_from_db()
        assert insight.deleted is True
        assert not FileSystem.objects.filter(team=self.team, type="insight", ref=insight.short_id).exists()
        assert not FileSystemViewLog.objects.filter(team=self.team, type="insight", ref=insight.short_id).exists()

    def test_undelete_dashboard_restores_insight_filesystem_entries(self):
        """Undoing a cascade delete must re-create FileSystem entries via the resync helper."""
        from posthog.models.file_system.file_system import FileSystem

        dashboard_id, _ = self.dashboard_api.create_dashboard({})
        insight_id, _ = self.dashboard_api.create_insight({"name": "round-tripped", "dashboards": [dashboard_id]})
        insight = Insight.objects.get(id=insight_id)

        self.dashboard_api.soft_delete(dashboard_id, "dashboards", {"delete_insights": True})
        assert not FileSystem.objects.filter(team=self.team, type="insight", ref=insight.short_id).exists()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/",
            {"deleted": False},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        insight.refresh_from_db()
        assert insight.deleted is False
        assert FileSystem.objects.filter(team=self.team, type="insight", ref=insight.short_id).exists()

    def test_delete_dashboard_clears_primary_dashboard(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({})
        self.team.primary_dashboard_id = dashboard_id
        self.team.save()
        dashboards_api.set_home_tab_dashboard(team_id=self.team.id, dashboard_id=dashboard_id)

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")

        self.team.refresh_from_db()
        assert self.team.primary_dashboard is None
        assert dashboards_api.home_tab_dashboard_id(team_id=self.team.id) is None

    def test_home_dashboard_ignores_bulk_soft_deleted_dashboard(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Home")
        dashboards_api.set_home_tab_dashboard(team_id=self.team.id, dashboard_id=dashboard.id)

        Dashboard.objects.filter(pk=dashboard.pk).update(deleted=True)

        assert dashboards_api.home_tab_dashboard_id(team_id=self.team.id) is None

    def test_delete_dashboard_resets_group_type_detail_dashboard_if_needed(self):
        group_type = create_group_type_mapping_without_created_at(
            team=self.team, project_id=self.team.project_id, group_type="organization", group_type_index=0
        )

        dashboard_id = create_group_type_detail_dashboard(
            self.team, self.user, group_type="organization", name_singular=None, name_plural=None
        )
        update_group_type_mapping_fields(group_type, fields={"detail_dashboard_id": dashboard_id}, caller_tag="test")

        cache_key = f"{GROUP_TYPES_CACHE_KEY_PREFIX}{self.team.project_id}"
        stale_cache_key = f"{GROUP_TYPES_STALE_CACHE_KEY_PREFIX}{self.team.project_id}"
        cache.set(cache_key, [{"stale": True}], 300)
        cache.set(stale_cache_key, [{"stale": True}], 300)

        with self.captureOnCommitCallbacks(execute=True):
            self.dashboard_api.soft_delete(dashboard_id, "dashboards", {"delete_insights": True})
        self.assertIsNone(cache.get(cache_key))
        self.assertIsNone(cache.get(stale_cache_key))
        # Strong consistency bypasses the cache so this read doesn't re-populate the keys asserted above.
        group_type = get_group_type_mapping_instance(
            project_id=self.team.project_id, group_type_index=group_type.group_type_index, consistency="strong"
        )
        self.assertIsNone(group_type.detail_dashboard_id)

    def test_dashboard_items(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})
        insight_id, _ = self.dashboard_api.create_insight(
            {
                "query": InsightVizNode(
                    source=TrendsQuery(series=[EventsNode(event="$pageview")], dateRange=DateRange(date_from="-7d"))
                ).model_dump(),
                "dashboards": [dashboard_id],
                "name": "some_item",
            }
        )

        response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(response["tiles"]), 1)
        self.assertEqual(response["tiles"][0]["insight"]["name"], "some_item")
        self.assertEqual(response["tiles"][0]["insight"]["query"]["source"]["dateRange"]["date_from"], "-14d")

        item_response = self.client.get(f"/api/projects/{self.team.id}/insights/").json()
        self.assertEqual(item_response["results"][0]["name"], "some_item")

        # delete
        self.dashboard_api.soft_delete(insight_id, "insights")
        items_response = self.client.get(f"/api/projects/{self.team.id}/insights/").json()
        self.assertEqual(len(items_response["results"]), 0)

        excludes_deleted_insights_response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(excludes_deleted_insights_response["tiles"]), 0)
        self.assertEqual(len(excludes_deleted_insights_response["tiles"]), 0)

    def test_dashboard_insights_out_of_synch_with_tiles_are_not_shown(self):
        """
        regression test reported by customer, insight was deleted without deleting its tiles and was still shown
        """
        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})
        insight_id, _ = self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard_id],
                "name": "some_item",
            }
        )
        out_of_synch_insight_id, _ = self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard_id],
                "name": "out of synch",
            }
        )

        response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(response["tiles"]), 2)

        Insight.objects.filter(id=out_of_synch_insight_id).update(deleted=True)
        assert DashboardTile.objects.get(insight_id=out_of_synch_insight_id).deleted is None

        excludes_deleted_insights_response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(excludes_deleted_insights_response["tiles"]), 1)

        # if loaded directly e.g. when shared/exported it doesn't use the ViewSet's queryset...
        # so delete filtering needs to be in more places
        dashboard = Dashboard.objects.get(id=dashboard_id)
        mock_view = MagicMock()
        mock_view.action = "retrieve"
        mock_request = MagicMock()
        mock_request.query_params.get.return_value = None
        mock_request.user = self.user

        # Create a proper user access control for the serializer
        user_access_control = UserAccessControl(self.user, organization_id=str(self.user.current_organization_id))

        dashboard_data = DashboardSerializer(
            dashboard,
            context={
                "view": mock_view,
                "request": mock_request,
                "get_team": lambda: self.team,
                "insight_variables": [],
                "user_access_control": user_access_control,
            },
        ).data
        assert len(dashboard_data["tiles"]) == 1

    def test_removing_already_soft_deleted_tile_is_idempotent(self):
        """
        Regression test: removing a tile whose underlying insight was already soft-deleted
        (so the tile row itself has deleted=True via cascade) used to 500 with
        IntegrityError on dash_tile_exactly_one_related_object, because update_or_create
        looked up through the default manager that hides soft-deleted rows and then fell
        through to CREATE with only {id, dashboard, deleted} fields set.
        """
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "d"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "i"})
        tile = DashboardTile.objects.get(insight_id=insight_id, dashboard_id=dashboard_id)

        self.dashboard_api.soft_delete(insight_id, "insights")
        tile.refresh_from_db()
        assert tile.deleted is True, "cascade should mark the tile as soft-deleted when its insight is deleted"

        _, body = self.dashboard_api.update_dashboard(
            dashboard_id,
            {"tiles": [{"id": tile.id, "deleted": True}]},
        )
        assert body["id"] == dashboard_id
        assert DashboardTile.objects_including_soft_deleted.get(id=tile.id).deleted is True

    @parameterized.expand(
        [
            ("negative x", {"x": -1, "y": 0, "w": 6, "h": 5}),
            ("negative y", {"x": 0, "y": -1, "w": 6, "h": 5}),
            ("zero width", {"x": 0, "y": 0, "w": 0, "h": 5}),
            ("zero height", {"x": 0, "y": 0, "w": 6, "h": 0}),
            ("extends past grid", {"x": 10, "y": 0, "w": 3, "h": 5}),
        ]
    )
    def test_layout_patch_rejects_invalid_desktop_grid_box(self, _name: str, layout: dict[str, int]) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})
        tile = DashboardTile.objects.get(insight_id=insight_id, dashboard_id=dashboard_id)

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {"tiles": [{"id": tile.id, "layouts": {"sm": layout}}]},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        assert response["attr"].startswith("layouts__sm__")

    def test_layout_patch_merges_breakpoint_with_existing_layout(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})
        tile = DashboardTile.objects.get(insight_id=insight_id, dashboard_id=dashboard_id)
        desktop_layout = {"x": 2, "y": 3, "w": 6, "h": 5}
        tile.layouts = {"sm": desktop_layout, "xs": {"x": 0, "y": 3, "w": 1, "h": 5}}
        tile.save()

        self.dashboard_api.update_dashboard(
            dashboard_id,
            {"tiles": [{"id": tile.id, "layouts": {"xs": {"x": 0, "y": 8, "w": 1, "h": 4}}}]},
        )

        tile.refresh_from_db()
        assert tile.layouts == {"sm": desktop_layout, "xs": {"x": 0, "y": 8, "w": 1, "h": 4}}

    def test_layout_patch_succeeds_on_dashboard_with_mixed_tile_state(self):
        """
        Coverage for layout edits on a dashboard with a realistic mix of tile states:
        alive insight tiles with proper sm layouts, alive insight tiles whose layouts
        are still ``{}``, tiles whose underlying insight has been soft-deleted (cascade
        soft-deletes the tile row), tiles soft-deleted directly, plus a text and button
        tile with empty layouts.

        The frontend's saveEditModeChanges sends ``{id, layouts: {sm: ...}}`` for every
        VISIBLE tile (i.e. tiles returned by GET, which excludes soft-deleted rows and
        rows pointing at soft-deleted insights). The PATCH must succeed AND the new
        layouts must actually be persisted.
        """
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "mixed-tile-state"})

        # 5 alive insight tiles that we will give proper sm layouts.
        with_layout_insight_ids: list[int] = []
        for i in range(5):
            insight_id, _ = self.dashboard_api.create_insight(
                {"dashboards": [dashboard_id], "name": f"with-layout-{i}"}
            )
            with_layout_insight_ids.append(insight_id)

        # 3 alive insight tiles whose layouts stay {} (creation default).
        for i in range(3):
            self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": f"empty-layout-{i}"})

        # 2 tiles whose insight gets soft-deleted -> tile cascades to deleted=True
        for i in range(2):
            insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": f"cascade-{i}"})
            self.dashboard_api.soft_delete(insight_id, "insights")

        # 2 tiles soft-deleted directly via PATCH (insight stays alive)
        for i in range(2):
            insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": f"direct-{i}"})
            tile_to_remove = DashboardTile.objects.get(insight_id=insight_id, dashboard_id=dashboard_id)
            self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_to_remove.id, "deleted": True}]})

        # 1 text tile and 1 button tile, both with empty layouts
        self.dashboard_api.create_text_tile(dashboard_id, text="hello")
        self.dashboard_api.create_button_tile(dashboard_id, url="https://example.com", text="click")

        # Sanity: persist {} layouts on the empty-layout insight tiles (creation default is {})
        for tile in DashboardTile.objects.filter(dashboard_id=dashboard_id):
            assert isinstance(tile.layouts, dict)

        # Set realistic sm layouts on the first 5 insight tiles
        for y, insight_id in enumerate(with_layout_insight_ids):
            tile = DashboardTile.objects.get(insight_id=insight_id, dashboard_id=dashboard_id)
            tile.layouts = {
                "sm": {
                    "h": 5,
                    "i": str(tile.id),
                    "w": 6,
                    "x": 0,
                    "y": y * 5,
                    "minH": 2,
                    "minW": 2,
                    "moved": False,
                    "static": False,
                }
            }
            tile.save()

        # Fetch the dashboard like the frontend does, then send the same shape PATCH
        dashboard_response = self.dashboard_api.get_dashboard(dashboard_id)
        visible_tiles = dashboard_response["tiles"]
        assert len(visible_tiles) == 5 + 3 + 1 + 1, "GET should hide soft-deleted and cascade-deleted tiles"

        # Mirror frontend saveEditModeChanges: layouts: tile.layouts?.sm ? {sm: tile.layouts.sm} : {}
        layouts_payload = []
        expected_layouts_by_tile_id: dict[int, dict] = {}
        for idx, tile in enumerate(visible_tiles):
            sm = (tile.get("layouts") or {}).get("sm")
            if sm:
                # Move it slightly to simulate a real edit
                new_sm = {**sm, "y": sm["y"] + 1}
            else:
                # Frontend just resized this previously-empty tile
                new_sm = {
                    "h": 5,
                    "i": str(tile["id"]),
                    "w": 6,
                    "x": 0,
                    "y": 100 + idx,
                    "minH": 2,
                    "minW": 2,
                    "moved": False,
                    "static": False,
                }
            new_layouts = {"sm": new_sm}
            layouts_payload.append({"id": tile["id"], "layouts": new_layouts})
            expected_layouts_by_tile_id[tile["id"]] = {"sm": {key: new_sm[key] for key in ("x", "y", "w", "h")}}

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}",
            {"tiles": layouts_payload},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, (
            f"expected 200, got {response.status_code} body={response.content[:500]}"
        )

        # Crucial: assert the helper actually wrote the new layouts. Without this, the test
        # would still pass if `_update_existing_tile_display_fields` silently no-op'd everything.
        for tile_id, expected_layouts in expected_layouts_by_tile_id.items():
            persisted = DashboardTile.objects.get(id=tile_id)
            assert persisted.layouts == expected_layouts, (
                f"tile {tile_id} layouts not persisted — expected {expected_layouts}, got {persisted.layouts}"
            )

    @parameterized.expand(
        [
            ("tile_belongs_to_another_dashboard",),
            ("tile_id_does_not_exist_anywhere",),
        ]
    )
    def test_layout_patch_rejects_unknown_tile_id(self, scenario: str) -> None:
        """
        Regression: the layout-only branch of ``_update_tiles`` was using ``update_or_create``,
        which silently fell through to INSERT when the (id, dashboard) pair didn't match an
        existing row. The INSERT carried no insight/text/button_tile FK and tripped the partial
        CHECK constraint ``dash_tile_exactly_one_related_object``, returning a generic 500.

        Two real-world ways this triggers in production:
          - ``tile_belongs_to_another_dashboard``: cross-dashboard kea state contamination —
            the frontend posts a tile id that exists, but on a different dashboard.
          - ``tile_id_does_not_exist_anywhere``: the tile was hard-deleted or never existed.

        In both cases the API must reject the full patch before it changes the valid tile.
        """
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "target"})
        valid_insight, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "valid"})
        valid_tile = DashboardTile.objects.get(insight_id=valid_insight, dashboard_id=dashboard_id)

        stranger_tile: DashboardTile | None = None
        stranger_layouts_before: dict | None = None
        stranger_dashboard_before: int | None = None
        if scenario == "tile_belongs_to_another_dashboard":
            other_dashboard, _ = self.dashboard_api.create_dashboard({"name": "other"})
            stranger_insight, _ = self.dashboard_api.create_insight(
                {"dashboards": [other_dashboard], "name": "stranger"}
            )
            stranger_tile = DashboardTile.objects.get(insight_id=stranger_insight, dashboard_id=other_dashboard)
            unknown_tile_id = stranger_tile.id
            stranger_layouts_before = dict(stranger_tile.layouts)
            stranger_dashboard_before = stranger_tile.dashboard_id
        else:
            unknown_tile_id = 99_999_999

        new_layouts = {"sm": {"h": 7, "i": str(valid_tile.id), "w": 8, "x": 1, "y": 2, "minH": 2, "minW": 2}}
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}",
            {
                "tiles": [
                    {"id": valid_tile.id, "layouts": new_layouts},
                    {"id": unknown_tile_id, "layouts": {"sm": {"x": 99, "y": 99, "w": 1, "h": 1}}},
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content[:500]

        valid_tile.refresh_from_db()
        assert valid_tile.layouts == {}, "valid tile layouts should not change when another tile ID is invalid"

        if stranger_tile is not None:
            stranger_tile.refresh_from_db()
            assert stranger_tile.layouts == stranger_layouts_before, "stranger tile must NOT be touched"
            assert stranger_tile.dashboard_id == stranger_dashboard_before, (
                "stranger tile must NOT be moved to the target dashboard"
            )
        else:
            assert not DashboardTile.objects_including_soft_deleted.filter(id=unknown_tile_id).exists(), (
                "unknown id must not have created a new row"
            )

    def test_dashboard_insight_tiles_can_be_loaded_correct_context(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})
        insight_id, _ = self.dashboard_api.create_insight(
            {
                "query": InsightVizNode(
                    source=TrendsQuery(series=[EventsNode(event="$pageview")], dateRange=DateRange(date_from="-7d"))
                ).model_dump(),
                "dashboards": [dashboard_id],
                "name": "some_item",
            }
        )

        response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(response["tiles"]), 1)
        tile = response["tiles"][0]

        assert tile["insight"]["id"] == insight_id
        assert tile["insight"]["query"]["source"]["dateRange"]["date_from"] == "-14d"

    def test_dashboard_filtering_on_properties(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-24h"}})
        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "filters": {
                    "date_from": "-24h",
                    "properties": [{"key": "prop", "value": "val"}],
                }
            },
        )

        self.assertEqual(response["filters"]["properties"], [{"key": "prop", "value": "val"}])

        insight_id, _ = self.dashboard_api.create_insight(
            {
                "query": InsightVizNode(
                    source=TrendsQuery(series=[EventsNode(event="$pageview")], dateRange=DateRange(date_from="-7d"))
                ).model_dump(),
                "dashboards": [dashboard_id],
                "name": "some_item",
            }
        )

        response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(response["tiles"]), 1)
        self.assertEqual(response["tiles"][0]["insight"]["name"], "some_item")
        self.assertEqual(
            response["tiles"][0]["insight"]["query"]["source"]["properties"],
            [
                {
                    "key": "prop",
                    "label": None,
                    "operator": "exact",
                    "type": "event",
                    "value": "val",
                }
            ],
        )

    def test_dashboard_interval_and_test_account_overrides_round_trip(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-24h"}})

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {"filters": {"date_from": "-24h", "interval": "week", "filterTestAccounts": True}},
        )

        self.assertEqual(response["filters"]["interval"], "week")
        self.assertEqual(response["filters"]["filterTestAccounts"], True)

        read_back = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(read_back["filters"]["interval"], "week")
        self.assertEqual(read_back["filters"]["filterTestAccounts"], True)

    def test_dashboard_filter_is_applied_even_if_insight_is_created_before_dashboard(self):
        insight_id, _ = self.dashboard_api.create_insight(
            {
                "name": "some_item",
                "query": InsightVizNode(
                    source=TrendsQuery(series=[EventsNode(event="$pageview")], dateRange=DateRange(date_from="-7d"))
                ).model_dump(),
            }
        )

        dashboard_id, _ = self.dashboard_api.create_dashboard({"filters": {"date_from": "-14d"}})

        # add the insight to the dashboard
        self.dashboard_api.add_insight_to_dashboard([dashboard_id], insight_id)

        response = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(response["tiles"][0]["insight"]["query"]["source"]["dateRange"]["date_from"], "-14d")

        # which doesn't change the insight's filter
        response = self.dashboard_api.get_insight(insight_id)
        self.assertEqual(response["query"]["source"]["dateRange"]["date_from"], "-7d")

    def test_dashboard_items_history_per_user(self):
        test_user = User.objects.create_and_join(self.organization, "test@test.com", None)

        Insight.objects.create(filters={"hello": "test"}, team=self.team, created_by=test_user)

        self.dashboard_api.create_insight({})

        response = self.client.get(f"/api/projects/{self.team.id}/insights/?user=true").json()
        self.assertEqual(response["count"], 1)

    def test_dashboard_item_layout(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "asdasd", "pinned": True})

        insight_id, _ = self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard_id],
                "name": "another",
            }
        )

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id)
        tiles = dashboard_json["tiles"]
        assert len(tiles) == 1

        # layouts used to live on insights, but moved onto the relation from a dashboard to its insights
        self.dashboard_api.set_tile_layout(dashboard_id, expected_tiles_to_update=1)

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        first_tile_layouts = dashboard_json["tiles"][0]["layouts"]

        self.assertTrue("sm" in first_tile_layouts)

    def test_dashboard_tile_color_can_be_set_for_new_or_existing_tiles(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "asdasd", "pinned": True})

        insight_id, _ = self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard_id],
                "name": "another",
            }
        )

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id)
        tiles = dashboard_json["tiles"]
        assert len(tiles) == 1
        tile_id = tiles[0]["id"]

        self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "tiles": [
                    {
                        "id": tile_id,
                        "color": "red",
                        "is_cached": True,  # included to ensure we can update existing tiles with this readonly property
                    },
                    {
                        "id": tile_id + 1,
                        "color": "red",
                        "is_cached": True,  # included to ensure we can update new tiles with this readonly property
                        "text": {"body": "an example"},
                        "layouts": {},
                    },
                ]
            },
        )

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        assert dashboard_json["tiles"][0]["color"] == "red"

    def test_dashboard_tile_show_description_can_be_toggled(self):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test", "pinned": True})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id)
        tile_id = dashboard_json["tiles"][0]["id"]
        assert dashboard_json["tiles"][0]["show_description"] is None

        self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_id, "show_description": True}]})
        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        assert dashboard_json["tiles"][0]["show_description"] is True

        self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_id, "show_description": False}]})
        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        assert dashboard_json["tiles"][0]["show_description"] is False

    @parameterized.expand([("shared_insight", False), ("deep_copy", True)])
    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_dashboard_tile_group_key_and_badge_are_set_duplicated_and_cleared(
        self, _name: str, duplicate_tiles: bool, mock_report_user_action: MagicMock
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})
        tile_id = self.dashboard_api.get_dashboard(dashboard_id)["tiles"][0]["id"]
        mock_report_user_action.reset_mock()

        self.dashboard_api.update_dashboard(
            dashboard_id, {"tiles": [{"id": tile_id, "group_key": " plans ", "badge": "winner"}]}
        )
        tile = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})["tiles"][0]
        self.assertEqual((tile["group_key"], tile["badge"]), ("plans", "winner"))

        self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_id, "badge": "winner"}]})
        marking_calls = [
            call for call in mock_report_user_action.call_args_list if call.args[1] == "dashboard tile marking changed"
        ]
        self.assertEqual(len(marking_calls), 1)
        self.assertEqual(marking_calls[0].args[2]["badge"], "winner")
        group_created_calls = [
            call for call in mock_report_user_action.call_args_list if call.args[1] == "dashboard tile group created"
        ]
        self.assertEqual(
            [call.args[2] for call in group_created_calls],
            [{"dashboard_id": dashboard_id, "group_display": "sections", "group_count": 1}],
        )

        _, copied = self.dashboard_api.create_dashboard(
            {"name": "copy", "use_dashboard": dashboard_id, "duplicate_tiles": duplicate_tiles}
        )
        self.assertEqual((copied["tiles"][0]["group_key"], copied["tiles"][0]["badge"]), ("plans", "winner"))

        self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_id, "group_key": "", "badge": None}]})
        tile = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})["tiles"][0]
        self.assertEqual((tile["group_key"], tile["badge"]), (None, None))

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {"tiles": [{"id": tile_id, "badge": "loser"}]},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(response["attr"], "badge")

    def test_duplicating_a_dashboard_keeps_a_tile_with_a_legacy_or_group_override(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})
        legacy_override = {"properties": {"type": "OR", "values": [{"key": "plan", "value": "free", "type": "event"}]}}
        DashboardTile.objects.filter(dashboard_id=dashboard_id).update(filters_overrides=legacy_override)

        _, copied = self.dashboard_api.create_dashboard(
            {"name": "copy", "use_dashboard": dashboard_id, "duplicate_tiles": True}
        )

        self.assertEqual(copied["tiles"][0]["filters_overrides"], legacy_override)

    def test_copying_a_tile_with_a_legacy_or_group_override_to_a_shared_dashboard(self) -> None:
        source_id, _ = self.dashboard_api.create_dashboard({"name": "source"})
        destination_id, _ = self.dashboard_api.create_dashboard({"name": "destination"})
        self.dashboard_api.create_insight({"dashboards": [source_id], "name": "insight"})
        legacy_override = {"properties": {"type": "OR", "values": [{"key": "plan", "value": "free", "type": "event"}]}}
        DashboardTile.objects.filter(dashboard_id=source_id).update(filters_overrides=legacy_override)
        SharingConfiguration.objects.create(team=self.team, dashboard_id=destination_id, enabled=True)
        tile_id = DashboardTile.objects.get(dashboard_id=source_id).id

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{destination_id}/copy_tile",
            {"fromDashboardId": source_id, "tileId": tile_id},
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    @parameterized.expand(
        [
            ("unknown_badge", {"badge": "Winner"}, "badge"),
            ("non_string_group_key", {"group_key": 5}, "group_key"),
            ("null_character_group_key", {"group_key": "plans\u0000"}, "group_key"),
        ]
    )
    def test_invalid_tile_marking_is_rejected_before_anything_is_saved(
        self, _name: str, invalid_marking: dict, expected_attr: str
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "first"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "second"})
        first_tile_id, second_tile_id = [tile["id"] for tile in self.dashboard_api.get_dashboard(dashboard_id)["tiles"]]

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "groups": {"plans": {"title": "Pricing plans"}},
                "tiles": [
                    {"id": first_tile_id, "badge": "winner"},
                    {"id": second_tile_id, **invalid_marking},
                ],
            },
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertEqual(response["attr"], expected_attr)
        dashboard = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        self.assertEqual([tile["badge"] for tile in dashboard["tiles"]], [None, None])
        self.assertEqual(dashboard["customization"], {})

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_dashboard_tile_group_created_is_reported_once_per_new_group_for_content_tiles(
        self, mock_report_user_action: MagicMock
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        mock_report_user_action.reset_mock()

        self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "tiles": [
                    {"text": {"body": "a"}, "layouts": {}, "group_key": "plans"},
                    {"text": {"body": "b"}, "layouts": {}, "group_key": "plans"},
                ]
            },
        )

        group_created_calls = [
            call for call in mock_report_user_action.call_args_list if call.args[1] == "dashboard tile group created"
        ]
        self.assertEqual(
            [call.args[2] for call in group_created_calls],
            [{"dashboard_id": dashboard_id, "group_display": "sections", "group_count": 1}],
        )

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_dashboard_tile_group_created_ignores_tiles_hidden_by_a_deleted_insight(
        self, mock_report_user_action: MagicMock
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id], "name": "insight"})
        tile_id = self.dashboard_api.get_dashboard(dashboard_id)["tiles"][0]["id"]
        self.dashboard_api.update_dashboard(dashboard_id, {"tiles": [{"id": tile_id, "group_key": "plans"}]})
        Insight.objects.filter(team=self.team).update(deleted=True)
        mock_report_user_action.reset_mock()

        self.dashboard_api.update_dashboard(
            dashboard_id, {"tiles": [{"text": {"body": "a"}, "layouts": {}, "group_key": "plans"}]}
        )

        group_created_calls = [
            call for call in mock_report_user_action.call_args_list if call.args[1] == "dashboard tile group created"
        ]
        self.assertEqual(
            [call.args[2] for call in group_created_calls],
            [{"dashboard_id": dashboard_id, "group_display": "sections", "group_count": 1}],
        )

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_dashboard_tile_group_created_is_not_reported_when_the_update_rolls_back(
        self, mock_report_user_action: MagicMock
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        mock_report_user_action.reset_mock()

        self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "tiles": [
                    {"text": {"body": "a"}, "layouts": {}, "group_key": "plans"},
                    {"id": 999999, "group_key": "plans"},
                ]
            },
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertEqual(
            [call for call in mock_report_user_action.call_args_list if call.args[1] == "dashboard tile group created"],
            [],
        )

    @parameterized.expand(
        [
            ("unknown_badge", {"badge": "Winner"}, "badge"),
            ("non_string_group_key", {"group_key": 5}, "group_key"),
        ]
    )
    def test_invalid_marking_on_a_content_edit_is_rejected_before_anything_is_saved(
        self, _name: str, invalid_marking: dict, expected_attr: str
    ) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "test"})
        _, created = self.dashboard_api.create_text_tile(dashboard_id, text="original")
        text_tile = created["tiles"][0]

        _, response = self.dashboard_api.update_dashboard(
            dashboard_id,
            {
                "name": "renamed",
                "groups": {"plans": {"title": "Pricing plans"}},
                "tiles": [{"id": text_tile["id"], "text": {"body": "edited"}, **invalid_marking}],
            },
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertEqual(response["attr"], expected_attr)
        dashboard = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        self.assertEqual(dashboard["name"], "test")
        self.assertEqual(dashboard["customization"], {})
        self.assertEqual(dashboard["tiles"][0]["text"]["body"], "original")

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_dashboard_from_template(self, mock_report_user_action):
        _, response = self.dashboard_api.create_dashboard({"name": "another", "use_template": "DEFAULT_APP"})
        self.assertGreater(Insight.objects.count(), 1)
        self.assertEqual(response["creation_mode"], "template")

        # Assert analytics are sent
        mock_report_user_action.assert_called_once_with(
            self.user,
            "dashboard created",
            {
                "created_at": mock.ANY,
                "creation_mode": "template",
                "dashboard_id": response["id"],
                "duplicated": False,
                "duplicated_from_dashboard_id": None,
                "from_template": True,
                "group_count": 0,
                "group_display": "sections",
                "has_description": True,
                "is_shared": False,
                "item_count": 6,
                "pinned": False,
                "tags_count": 0,
                "template_key": "DEFAULT_APP",
            },
            team=ANY,
            request=ANY,
        )

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_soft_delete_reports_dashboard_deleted(self, mock_report_user_action):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "to delete"})
        mock_report_user_action.reset_mock()

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")

        mock_report_user_action.assert_called_once_with(
            self.user,
            "dashboard deleted",
            {
                "created_at": mock.ANY,
                "creation_mode": "default",
                "dashboard_id": dashboard_id,
                "has_description": False,
                "pinned": False,
            },
            team=ANY,
            request=ANY,
        )

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_update_reports_dashboard_updated_with_creation_mode(self, mock_report_user_action):
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "to rename"})
        mock_report_user_action.reset_mock()

        self.dashboard_api.update_dashboard(dashboard_id, {"name": "renamed"})

        mock_report_user_action.assert_called_once_with(
            self.user,
            "dashboard updated",
            {
                "created_at": mock.ANY,
                "creation_mode": "default",
                "dashboard_id": dashboard_id,
                "group_count": 0,
                "group_display": "sections",
                "has_description": False,
                "is_shared": False,
                "item_count": 0,
                "pinned": False,
                "tags_count": 0,
            },
            team=ANY,
            request=ANY,
        )

    def test_invalid_template_key_returns_400(self):
        _, response = self.dashboard_api.create_dashboard(
            {"name": "bad template", "use_template": "NONEXISTENT_KEY_abc123"},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(response["attr"], "use_template")

    @parameterized.expand(
        [
            ("null", None, {}),
            ("empty", {}, {}),
            ("populated", {"date_from": "-7d"}, {"date_from": "-7d"}),
        ]
    )
    def test_use_template_dashboard_filters(
        self, _name: str, template_filters: dict | None, expected_filters: dict
    ) -> None:
        template = DashboardTemplate.objects.create(
            team=self.team,
            template_name="Dashboard filters template",
            scope=DashboardTemplate.Scope.ONLY_TEAM,
            dashboard_filters=template_filters,
            tiles=[{"type": "TEXT", "body": "Template content", "layouts": {}}],
        )

        dashboard_id, response = self.dashboard_api.create_dashboard({"use_template": template.template_name})

        assert Dashboard.objects.get(id=dashboard_id, team=self.team).filters == expected_filters
        assert response["tiles"][0]["text"]["body"] == "Template content"

    def test_use_template_rolls_back_partial_creation(self) -> None:
        template_name = "invalid-agent-context"
        DashboardTemplate.objects.create(
            team=self.team,
            template_name=template_name,
            scope=DashboardTemplate.Scope.ONLY_TEAM,
            dashboard_description="",
            dashboard_filters={},
            tiles=[
                {"type": "TEXT", "body": "Valid tile", "layouts": {}},
                {
                    "type": "TEXT",
                    "body": "Invalid tile",
                    "agent_context": "x" * 10_001,
                    "layouts": {},
                },
            ],
        )
        dashboard_count = Dashboard.objects.filter(team=self.team).count()
        text_count = Text.objects.filter(team=self.team).count()

        self.dashboard_api.create_dashboard(
            {"name": "partial dashboard", "use_template": template_name},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        assert Dashboard.objects.filter(team=self.team).count() == dashboard_count
        assert Text.objects.filter(team=self.team).count() == text_count

    @parameterized.expand(
        [
            ("same_team_only_team", "self", "team", status.HTTP_201_CREATED),
            ("global", "none", "global", status.HTTP_201_CREATED),
            ("same_org_organization", "sibling", "organization", status.HTTP_201_CREATED),
            ("other_team_only_team", "other", "team", status.HTTP_400_BAD_REQUEST),
            ("other_org_organization", "other", "organization", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_use_template_respects_team_scoping(self, _name: str, owner: str, scope: str, expected_status: int) -> None:
        if owner == "self":
            template_team: Team | None = self.team
        elif owner == "sibling":
            template_team = Team.objects.create(organization=self.organization, name="sibling team")
        elif owner == "other":
            other_org = Organization.objects.create(name="other org")
            template_team = Team.objects.create(organization=other_org, name="other team")
        else:
            template_team = None

        template_name = f"probe-{owner}"
        DashboardTemplate.objects.create(
            team=template_team,
            template_name=template_name,
            scope=scope,
            dashboard_description="probe-description",
            dashboard_filters={},
            tiles=[{"type": "TEXT", "body": "probe-tile-body", "layouts": {}, "color": None}],
            tags=["probe-tag"],
        )

        dashboard_id, response = self.dashboard_api.create_dashboard(
            {"name": "probe", "use_template": template_name},
            expected_status=expected_status,
        )

        if expected_status == status.HTTP_201_CREATED:
            self.assertEqual(response["creation_mode"], "template")
            dashboard = Dashboard.objects.get(id=dashboard_id, team=self.team)
            self.assertEqual(dashboard.description, "probe-description")
            tag_names = list(dashboard.tagged_items.values_list("tag__name", flat=True))
            self.assertIn("probe-tag", tag_names)
        else:
            self.assertEqual(response["attr"], "use_template")
            for dashboard in Dashboard.objects.filter(team=self.team, name="probe"):
                self.assertNotIn("probe-description", dashboard.description or "")
                tag_names = list(dashboard.tagged_items.values_list("tag__name", flat=True))
                self.assertNotIn("probe-tag", tag_names)

    def test_dashboard_creation_validation(self):
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)

        # invalid - both use_template and use_dashboard are set
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_template": "DEFAULT_APP", "use_dashboard": 1},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        # invalid - use_template is set and use_dashboard empty string
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_template": "DEFAULT_APP", "use_dashboard": ""},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        # valid - use_template empty and use_dashboard is not set
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_template": ""},
            expected_status=status.HTTP_201_CREATED,
        )

        # valid - only use_template is set
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_template": "DEFAULT_APP"},
            expected_status=status.HTTP_201_CREATED,
        )

        # valid - only use_dashboard is set
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_dashboard": existing_dashboard.id},
            expected_status=status.HTTP_201_CREATED,
        )

        # valid - use_dashboard is set and use_template empty string
        self.dashboard_api.create_dashboard(
            {
                "name": "another",
                "use_template": "",
                "use_dashboard": existing_dashboard.id,
            },
            expected_status=status.HTTP_201_CREATED,
        )

        # valid - both use_template and use_dashboard are not set
        self.dashboard_api.create_dashboard(
            {"name": "another"},
            expected_status=status.HTTP_201_CREATED,
        )

    def test_dashboard_creation_mode(self):
        # template
        _, response = self.dashboard_api.create_dashboard({"name": "another", "use_template": "DEFAULT_APP"})
        self.assertEqual(response["creation_mode"], "template")

        # duplicate
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        _, response = self.dashboard_api.create_dashboard(
            {"name": "another", "use_dashboard": existing_dashboard.id},
        )
        self.assertEqual(response["creation_mode"], "duplicate")

        # default
        _, response = self.dashboard_api.create_dashboard(
            {"name": "another"},
        )
        self.assertEqual(response["creation_mode"], "default")

    def test_dashboard_duplication_uses_copy_on_write_for_text_tiles(self) -> None:
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        insight_one_id, _ = self.dashboard_api.create_insight(
            {"dashboards": [existing_dashboard.pk], "name": "the insight"}
        )
        _, dashboard_with_tiles = self.dashboard_api.create_text_tile(existing_dashboard.id, text="source body")
        original_text_tile = next(t for t in dashboard_with_tiles["tiles"] if t.get("text"))
        original_text = Text.objects.get(id=original_text_tile["text"]["id"])
        original_text.agent_context = "source context"
        original_text.save(update_fields=["agent_context"])
        _, dashboard_with_buttons = self.dashboard_api.create_button_tile(existing_dashboard.id)
        original_button_tile = next(t for t in dashboard_with_buttons["tiles"] if t.get("button_tile"))

        viewer = User.objects.create_and_join(self.organization, "viewer@posthog.com", None)
        AccessControl.objects.create(
            resource="dashboard",
            resource_id=str(existing_dashboard.id),
            team=self.team,
            access_level="viewer",
            organization_member=viewer.organization_memberships.get(organization=self.organization),
        )
        self.client.force_login(viewer)

        duplicate_id, duplicate_response = self.dashboard_api.create_dashboard(
            {"name": "another", "use_dashboard": existing_dashboard.id}
        )

        insight_tile = next(t for t in duplicate_response["tiles"] if t.get("insight"))
        text_tile = next(t for t in duplicate_response["tiles"] if t.get("text"))
        assert insight_tile["insight"]["id"] == insight_one_id
        assert insight_tile["insight"]["name"] == "the insight"

        assert text_tile["text"]["id"] == original_text_tile["text"]["id"]

        invalid_text_tile = {
            **text_tile,
            "text": {**text_tile["text"], "body": "invalid update"},
            "layouts": {"sm": {"x": 0, "y": 0, "w": 0, "h": 1}},
        }
        self.dashboard_api.update_text_tile(
            duplicate_id,
            invalid_text_tile,
            expected_status=status.HTTP_400_BAD_REQUEST,
        )
        shared_tile = DashboardTile.objects.get(id=text_tile["id"])
        original_text.refresh_from_db()
        assert shared_tile.text_id == original_text.id
        assert original_text.body == "source body"

        text_tile["text"]["body"] = "duplicate body"
        text_tile["text"]["agent_context"] = "duplicate context"
        self.dashboard_api.update_text_tile(duplicate_id, text_tile)

        source_text_tile = next(
            tile for tile in self.dashboard_api.get_dashboard(existing_dashboard.id)["tiles"] if tile.get("text")
        )
        duplicate_text_tile = next(
            tile for tile in self.dashboard_api.get_dashboard(duplicate_id)["tiles"] if tile.get("text")
        )
        assert source_text_tile["text"]["id"] == original_text_tile["text"]["id"]
        assert source_text_tile["text"]["body"] == "source body"
        assert source_text_tile["text"]["agent_context"] == "source context"
        assert duplicate_text_tile["text"]["id"] != original_text_tile["text"]["id"]
        assert duplicate_text_tile["text"]["body"] == "duplicate body"
        assert duplicate_text_tile["text"]["agent_context"] == "duplicate context"

        button_tile = next(t for t in duplicate_response["tiles"] if t.get("button_tile"))
        assert button_tile["button_tile"]["id"] == original_button_tile["button_tile"]["id"]
        button_tile["button_tile"]["url"] = "https://example.com/duplicate"
        self.dashboard_api.update_dashboard(duplicate_id, {"tiles": [button_tile]})

        source_button = ButtonTile.objects.get(id=original_button_tile["button_tile"]["id"])
        duplicate_button_tile = DashboardTile.objects.get(id=button_tile["id"])
        assert source_button.url == "https://example.com"
        assert duplicate_button_tile.button_tile_id != source_button.id
        assert duplicate_button_tile.button_tile is not None
        assert duplicate_button_tile.button_tile.url == "https://example.com/duplicate"

    def test_dashboard_duplication_without_tile_duplicate_excludes_soft_deleted_tiles(self):
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        insight_one_id, _ = self.dashboard_api.create_insight(
            {"dashboards": [existing_dashboard.pk], "name": "the insight"}
        )
        _, dashboard_with_tiles = self.dashboard_api.create_text_tile(existing_dashboard.id)
        insight_two_id, _ = self.dashboard_api.create_insight(
            {"dashboards": [existing_dashboard.pk], "name": "the second insight"}
        )
        dashboard_json = self.dashboard_api.get_dashboard(existing_dashboard.pk)
        assert len(dashboard_json["tiles"]) == 3
        tile_to_delete = dashboard_json["tiles"][2]
        assert tile_to_delete["insight"]["id"] == insight_two_id

        self.dashboard_api.update_dashboard(
            existing_dashboard.pk,
            {"tiles": [{"id": tile_to_delete["id"], "deleted": True}]},
        )
        dashboard_json = self.dashboard_api.get_dashboard(existing_dashboard.pk)
        assert len(dashboard_json["tiles"]) == 2

        _, duplicate_response = self.dashboard_api.create_dashboard(
            {"name": "another", "use_dashboard": existing_dashboard.pk}
        )
        assert len(duplicate_response["tiles"]) == 2

    def test_dashboard_duplication_can_duplicate_tiles(self):
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        insight_one_id, _ = self.dashboard_api.create_insight(
            {"dashboards": [existing_dashboard.pk], "name": "the insight"}
        )
        _, dashboard_with_tiles = self.dashboard_api.create_text_tile(existing_dashboard.id)

        _, duplicate_response = self.dashboard_api.create_dashboard(
            {
                "name": "another",
                "use_dashboard": existing_dashboard.id,
                "duplicate_tiles": True,
            }
        )

        insight_tile = next(t for t in duplicate_response["tiles"] if t.get("insight"))
        text_tile = next(t for t in duplicate_response["tiles"] if t.get("text"))
        assert insight_tile["insight"]["id"] != insight_one_id
        assert insight_tile["insight"]["name"] == "the insight (Copy)"

        original_text_tile = next(t for t in dashboard_with_tiles["tiles"] if t.get("text"))
        assert text_tile["text"]["id"] != original_text_tile["text"]["id"]

    def test_dashboard_duplication_reports_a_tile_it_cannot_copy(self) -> None:
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        # A name already at the column limit no longer fits once duplication appends " (Copy)",
        # so the copy fails validation. Any tile that fails it used to reach save() on an invalid
        # serializer and return a 500 naming nothing.
        self.dashboard_api.create_insight({"dashboards": [existing_dashboard.pk], "name": "n" * 400})

        _, response = self.dashboard_api.create_dashboard(
            {
                "name": "another",
                "use_dashboard": existing_dashboard.id,
                "duplicate_tiles": True,
            },
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        assert "Can't copy the insight" in response["detail"]

    @parameterized.expand(
        [
            ("with_layouts", {"sm": {"x": 6, "y": 0, "w": 6, "h": 5}}, {"sm": {"x": 6, "y": 0, "w": 6, "h": 5}}),
            ("without_layouts", None, {}),
        ]
    )
    def test_duplicate_tile_within_dashboard_uses_provided_layouts(
        self, _name: str, input_layouts: dict | None, expected_layouts: dict
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="test dashboard", created_by=self.user)
        insight = Insight.objects.create(query=default_pageview_query(), team=self.team, last_refresh=now())
        original_tile = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight,
            layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 5}},
        )

        duplicate_request: dict = {"id": original_tile.id}
        if input_layouts is not None:
            duplicate_request["layouts"] = input_layouts

        _, response = self.dashboard_api.update_dashboard(
            dashboard.id,
            {"duplicate_tiles": [duplicate_request]},
        )

        tiles = response["tiles"]
        assert len(tiles) == 2

        new_tile = next(t for t in tiles if t["id"] != original_tile.id)
        assert new_tile["layouts"] == expected_layouts

    def test_dashboard_duplication_can_duplicate_tiles_without_editing_name_if_there_is_none(self) -> None:
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        self.dashboard_api.create_insight({"dashboards": [existing_dashboard.pk], "name": None})
        self.dashboard_api.create_text_tile(existing_dashboard.pk)

        _, duplicate_response = self.dashboard_api.create_dashboard(
            {
                "name": "another",
                "use_dashboard": existing_dashboard.pk,
                "duplicate_tiles": True,
            }
        )

        assert duplicate_response is not None
        assert len(duplicate_response.get("tiles", [])) == 2

        # Every serialized tile carries both "insight" and "text" keys (the absent one is None),
        # so select by which is populated — not by key presence or list order, which isn't guaranteed.
        insight_tile = next(tile for tile in duplicate_response["tiles"] if tile.get("insight"))
        text_tile = next(tile for tile in duplicate_response["tiles"] if tile.get("text"))

        assert insight_tile["insight"]["name"] is None
        assert text_tile["text"] is not None

    def test_dashboard_duplication(self):
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        insight1 = Insight.objects.create(filters={"name": "test1"}, team=self.team, last_refresh=now())
        tile1 = DashboardTile.objects.create(dashboard=existing_dashboard, insight=insight1)
        insight2 = Insight.objects.create(filters={"name": "test2"}, team=self.team, last_refresh=now())
        tile2 = DashboardTile.objects.create(dashboard=existing_dashboard, insight=insight2)
        _, response = self.dashboard_api.create_dashboard({"name": "another", "use_dashboard": existing_dashboard.pk})
        self.assertEqual(response["creation_mode"], "duplicate")

        self.assertEqual(len(response["tiles"]), len(existing_dashboard.insights.all()))

        existing_dashboard_item_id_set = {tile1.pk, tile2.pk}
        response_item_id_set = {x.get("id", None) for x in response["tiles"]}
        # check both sets are disjoint to verify that the new items' ids are different than the existing items

        self.assertTrue(existing_dashboard_item_id_set.isdisjoint(response_item_id_set))

        for item in response["tiles"]:
            self.assertNotEqual(item.get("dashboard", None), existing_dashboard.pk)

    def test_invalid_dashboard_duplication(self):
        # pass a random number (non-existent dashboard id) as use_dashboard
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_dashboard": 12345},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

    def test_duplication_fail_for_different_team(self):
        another_team = Team.objects.create(organization=self.organization)
        another_team_dashboard = Dashboard.objects.create(team=another_team, name="Another Team's Dashboard")
        self.dashboard_api.create_dashboard(
            {"name": "another", "use_dashboard": another_team_dashboard.id},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

    def test_dashboard_duplication_copies_filters(self):
        """Test that dashboard filters are copied when duplicating a dashboard"""
        filters = {
            "date_from": "-7d",
            "date_to": None,
            "properties": [{"key": "$browser", "value": "Chrome", "type": "event"}],
        }
        existing_dashboard = Dashboard.objects.create(
            team=self.team, name="Dashboard with filters", created_by=self.user, filters=filters
        )

        # Duplicate the dashboard
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk}
        )

        # Verify filters were copied in response
        self.assertEqual(response["filters"], filters)

        # Verify filters were copied in database
        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        self.assertEqual(duplicated_dashboard.filters, filters)

    def test_dashboard_duplication_explicit_filters_override(self):
        """Test that explicitly provided filters override source dashboard filters"""
        original_filters = {"date_from": "-7d"}
        new_filters = {"date_from": "-30d", "properties": [{"key": "$browser", "value": "Firefox"}]}

        existing_dashboard = Dashboard.objects.create(
            team=self.team, name="Dashboard with filters", created_by=self.user, filters=original_filters
        )

        # Duplicate with explicit filters
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk, "filters": new_filters}
        )

        # Explicit filters should take priority
        self.assertEqual(response["filters"], new_filters)

        # Verify in database
        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        self.assertEqual(duplicated_dashboard.filters, new_filters)

    def test_dashboard_duplication_without_filters(self):
        """Test that dashboards without filters can be duplicated successfully"""
        existing_dashboard = Dashboard.objects.create(
            team=self.team, name="Dashboard without filters", created_by=self.user
        )

        # Duplicate the dashboard (filters should default to empty dict)
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk}
        )

        # Verify filters are empty
        self.assertEqual(response["filters"], {})

        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        self.assertEqual(duplicated_dashboard.filters, {})

    def test_dashboard_duplication_copies_breakdown_colors(self):
        """Test that breakdown_colors are copied during duplication"""
        # The shape the frontend persists: a list of BreakdownColorConfig objects
        breakdown_colors = [
            {"breakdownValue": "Chrome", "breakdownType": "event", "colorToken": "preset-1", "source": "manual"},
            {"breakdownValue": "Firefox", "breakdownType": "event", "colorToken": "preset-2", "source": "manual"},
        ]
        existing_dashboard = Dashboard.objects.create(
            team=self.team,
            name="Dashboard with colors",
            created_by=self.user,
            breakdown_colors=breakdown_colors,
        )

        # Duplicate the dashboard
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk}
        )

        # Verify breakdown_colors are copied
        self.assertEqual(response["breakdown_colors"], breakdown_colors)

        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        self.assertEqual(duplicated_dashboard.breakdown_colors, breakdown_colors)

    @parameterized.expand(
        [
            ("object_keyed_by_breakdown_value", {"Chrome": "preset-1"}, "breakdown_colors"),
            # Belongs at the endpoint, not in the field matrix: the update is a PATCH, so DRF
            # resolves the entry's required keys against the serializer's partial flag. An error
            # inside an entry names the entry and the key, so the attr carries a path.
            ("entry_missing_the_color_token", [{"breakdownValue": "Chrome"}], "breakdown_colors__0__colorToken"),
        ]
    )
    def test_dashboard_rejects_breakdown_colors_that_cannot_apply(
        self, _name: str, value: object, expected_attr: str
    ) -> None:
        # Wiring guard: the viewset has to reject the value rather than store it. The shape matrix
        # lives in products/dashboards/backend/tests/api/test_dashboard_filters_validation.py, which
        # needs no database.
        dashboard = Dashboard.objects.create(team=self.team, name="Dashboard", created_by=self.user)

        _, response = self.dashboard_api.update_dashboard(
            dashboard.pk,
            {"breakdown_colors": value},
            expected_status=status.HTTP_400_BAD_REQUEST,
        )

        self.assertEqual(response["attr"], expected_attr)
        dashboard.refresh_from_db()
        self.assertEqual(dashboard.breakdown_colors, [])

    def test_dashboard_duplication_copies_variables(self):
        """Test that variables are copied during duplication"""
        variable = InsightVariable.objects.create(
            team=self.team, name="Test Variable", code_name="test_var", default_value="default", type="String"
        )
        existing_dashboard = Dashboard.objects.create(
            team=self.team,
            name="Dashboard with variables",
            created_by=self.user,
            variables={
                str(variable.id): {
                    "code_name": variable.code_name,
                    "variableId": str(variable.id),
                    "value": "overridden_value",
                }
            },
        )

        # Duplicate the dashboard
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk}
        )

        # Verify variables are copied
        self.assertIsNotNone(response["variables"])
        variables = response["variables"]
        assert variables is not None
        self.assertEqual(len(variables), 1)
        self.assertIn(str(variable.id), variables)
        self.assertEqual(variables[str(variable.id)]["code_name"], variable.code_name)
        self.assertEqual(variables[str(variable.id)]["value"], "overridden_value")

        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        assert duplicated_dashboard.variables is not None
        self.assertEqual(duplicated_dashboard.variables[str(variable.id)]["value"], "overridden_value")

    def test_dashboard_duplication_copies_data_color_theme_id(self):
        """Test that data_color_theme_id is copied during duplication"""
        from posthog.models.data_color_theme import DataColorTheme

        # Create a color theme
        color_theme = DataColorTheme.objects.create(
            team=self.team, name="Test Theme", colors=["#FF0000", "#00FF00", "#0000FF"], created_by=self.user
        )

        existing_dashboard = Dashboard.objects.create(
            team=self.team,
            name="Dashboard with theme",
            created_by=self.user,
            data_color_theme_id=color_theme.id,
        )

        # Duplicate the dashboard
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk}
        )

        # Verify data_color_theme_id is copied
        self.assertEqual(response["data_color_theme_id"], color_theme.id)

        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        self.assertEqual(duplicated_dashboard.data_color_theme_id, color_theme.id)

    def test_dashboard_duplication_copies_quick_filter_ids(self):
        qf1 = QuickFilter.objects.create(team=self.team, name="Filter 1", property_name="prop1")
        qf2 = QuickFilter.objects.create(team=self.team, name="Filter 2", property_name="prop2")
        qf3 = QuickFilter.objects.create(team=self.team, name="Filter 3", property_name="prop3")
        quick_filter_ids = [str(qf1.id), str(qf2.id), str(qf3.id)]

        existing_dashboard = Dashboard.objects.create(
            team=self.team,
            name="Dashboard with quick filters",
            created_by=self.user,
            quick_filter_ids=quick_filter_ids,
        )

        # Duplicate the dashboard
        _, response = self.dashboard_api.create_dashboard(
            {"name": "Duplicated dashboard", "use_dashboard": existing_dashboard.pk}
        )

        # Verify quick_filter_ids is copied
        self.assertEqual(response["quick_filter_ids"], quick_filter_ids)

        duplicated_dashboard = Dashboard.objects.get(id=response["id"])
        self.assertEqual(duplicated_dashboard.quick_filter_ids, quick_filter_ids)

    @parameterized.expand(
        [
            ("not_a_list", "not-a-list", status.HTTP_400_BAD_REQUEST),
            ("invalid_uuid", ["not-a-uuid"], status.HTTP_400_BAD_REQUEST),
            ("nonexistent_ids", ["00000000-0000-0000-0000-000000000001"], status.HTTP_400_BAD_REQUEST),
            ("empty_list", [], status.HTTP_200_OK),
            ("null_coerced_to_empty_list", None, status.HTTP_200_OK),
        ]
    )
    def test_dashboard_patch_quick_filter_ids_validation(self, _name, value, expected_status):
        dashboard = Dashboard.objects.create(team=self.team, name="test dashboard", created_by=self.user)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/dashboards/{dashboard.id}/",
            {"quick_filter_ids": value},
            format="json",
        )

        self.assertEqual(response.status_code, expected_status)

    def test_dashboard_patch_quick_filter_ids_with_existing_filters(self):
        qf1 = QuickFilter.objects.create(team=self.team, name="Filter 1", property_name="prop1")
        qf2 = QuickFilter.objects.create(team=self.team, name="Filter 2", property_name="prop2")
        dashboard = Dashboard.objects.create(team=self.team, name="test dashboard", created_by=self.user)

        response = self.client.patch(
            f"/api/environments/{self.team.id}/dashboards/{dashboard.id}/",
            {"quick_filter_ids": [str(qf1.id), str(qf2.id)]},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["quick_filter_ids"], [str(qf1.id), str(qf2.id)])

    def test_return_cached_results_dashboard_has_filters(self):
        # create a dashboard with two 7-day insights
        query_7d = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            properties=[EventPropertyFilter(key="$browser", value="Mac OS X", operator=PropertyOperator.EXACT)],
            dateRange=DateRange(date_from="-7d"),
        ).model_dump()
        dashboard: Dashboard = Dashboard.objects.create(team=self.team, name="dashboard")
        self.dashboard_api.create_insight({"query": query_7d, "dashboards": [dashboard.pk]})
        self.dashboard_api.create_insight({"query": query_7d, "dashboards": [dashboard.pk]})

        # warms the query cache for these 7-day insights
        response = self.client.post(f"/api/projects/{self.team.pk}/query/", data={"query": query_7d})
        self.assertEqual(response.status_code, 200)

        # confirm that the dashboard returns the cached result (8 days)
        dashboard_json = self.dashboard_api.get_dashboard(dashboard.pk)
        self.assertEqual(len(dashboard_json["tiles"][0]["insight"]["result"][0]["days"]), 8)

        # set a filter on the dashboard
        _, patch_response_json = self.dashboard_api.update_dashboard(
            dashboard.pk,
            {"filters": {"date_from": "-24h"}},
        )

        # check that the immediate dashboard response clears the old cached result (result is None),
        # confirming stale 7-day data is not reused
        self.assertEqual(patch_response_json["tiles"][0]["insight"]["result"], None)
        dashboard.refresh_from_db()
        self.assertEqual(dashboard.filters, {"date_from": "-24h"})

        # warms the query cache for these 24-hour insights
        query_24h = TrendsQuery(
            series=[EventsNode(event="$pageview")],
            properties=[EventPropertyFilter(key="$browser", value="Mac OS X", operator=PropertyOperator.EXACT)],
            dateRange=DateRange(date_from="-24h"),
        ).model_dump()
        response = self.client.post(f"/api/projects/{self.team.pk}/query/", data={"query": query_24h})
        self.assertEqual(response.status_code, 200)

        # confirm that the dashboard returns the cached result (2 days)
        dashboard_json = self.dashboard_api.get_dashboard(dashboard.pk)
        self.assertEqual(len(dashboard_json["tiles"][0]["insight"]["result"][0]["days"]), 2)

    def test_insights_with_no_insight_set(self):
        # We were saving some insights on the default dashboard with no insight
        dashboard = Dashboard.objects.create(team=self.team, name="Dashboard", created_by=self.user)
        item = Insight.objects.create(
            filters={"events": [{"id": "$pageview"}]},
            team=self.team,
            last_refresh=now(),
        )
        DashboardTile.objects.create(insight=item, dashboard=dashboard)
        response = self.dashboard_api.get_dashboard(dashboard.pk)
        tile_insight = response["tiles"][0]["insight"]
        self.assertIsNone(tile_insight["query"])

    def test_retrieve_dashboard_different_team(self):
        team2 = Team.objects.create(organization=Organization.objects.create(name="a"))
        dashboard = Dashboard.objects.create(team=team2, name="dashboard", created_by=self.user)
        self.dashboard_api.get_dashboard(dashboard.pk, team_id=team2.pk, expected_status=status.HTTP_403_FORBIDDEN)

    def test_patch_api_as_form_data(self):
        customization = {"groups": {"plans": {"title": "Plans"}}}
        dashboard = Dashboard.objects.create(
            team=self.team, name="dashboard", created_by=self.user, customization=customization
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.pk}/",
            data="name=replaced",
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["name"], "replaced")
        self.assertEqual(Dashboard.objects.get(id=dashboard.pk).customization, customization)

    def test_dashboard_does_not_load_insight_that_was_deleted(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id]})

        self.dashboard_api.soft_delete(insight_id, "insights")
        dashboard = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(dashboard["tiles"], [])

    def test_can_soft_delete_insight_after_soft_deleting_dashboard(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id]})

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")

        insight_json = self.dashboard_api.get_insight(insight_id=insight_id)
        self.assertEqual(insight_json["dashboard_tiles"], [])

        self.dashboard_api.soft_delete(insight_id, "insights")

    def test_can_soft_delete_dashboard_after_soft_deleting_insight(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id]})

        self.dashboard_api.soft_delete(insight_id, "insights")

        self.dashboard_api.get_insight(insight_id=insight_id, expected_status=status.HTTP_404_NOT_FOUND)

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id)
        self.assertEqual(len(dashboard_json["tiles"]), 0)

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")

    def test_hard_delete_is_forbidden(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        api_response = self.client.delete(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}")
        self.assertEqual(api_response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.dashboard_api.get_dashboard(dashboard_id, expected_status=status.HTTP_200_OK)

    def test_soft_delete_can_be_reversed_with_patch(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
        self.dashboard_api.create_text_tile(dashboard_id)

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id, expected_status=status.HTTP_200_OK)
        self.assertEqual(len(dashboard_json["tiles"]), 2, dashboard_json["tiles"])

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")

        self.dashboard_api.update_dashboard(dashboard_id, {"deleted": False})

        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id, expected_status=status.HTTP_200_OK)
        self.assertEqual(len(dashboard_json["tiles"]), 2, dashboard_json["tiles"])

    def test_soft_delete_does_not_delete_tiles(self) -> None:
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "to delete"})
        other_dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "not to delete"})
        insight_one_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id, other_dashboard_id]})
        insight_two_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
        self.dashboard_api.create_text_tile(dashboard_id)

        self.dashboard_api.soft_delete(dashboard_id, "dashboards")

        insight_one_json = self.dashboard_api.get_insight(insight_id=insight_one_id)
        assert [t["dashboard_id"] for t in insight_one_json["dashboard_tiles"]] == [other_dashboard_id]
        assert insight_one_json["deleted"] is False
        insight_two_json = self.dashboard_api.get_insight(insight_id=insight_two_id)
        assert [t["dashboard_id"] for t in insight_two_json["dashboard_tiles"]] == []
        assert insight_two_json["deleted"] is False

    def test_can_copy_tile_between_dashboards(self) -> None:
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard one"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard two"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_one_id]})

        dashboard_one = self.dashboard_api.get_dashboard(dashboard_one_id)
        assert len(dashboard_one["tiles"]) == 1
        dashboard_two = self.dashboard_api.get_dashboard(dashboard_two_id)
        assert len(dashboard_two["tiles"]) == 0

        tile_id = dashboard_one["tiles"][0]["id"]
        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_two_id}/copy_tile",
            {"fromDashboardId": dashboard_one_id, "tileId": tile_id},
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["tiles"]) == 1

        dashboard_one = self.dashboard_api.get_dashboard(dashboard_one_id)
        assert len(dashboard_one["tiles"]) == 1
        dashboard_two = self.dashboard_api.get_dashboard(dashboard_two_id)
        assert len(dashboard_two["tiles"]) == 1
        assert dashboard_two["tiles"][0]["insight"]["id"] == insight_id

    def test_copy_tile_rejects_when_insight_already_on_destination(self) -> None:
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard one"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard two"})
        _, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_one_id, dashboard_two_id]})

        dashboard_one = self.dashboard_api.get_dashboard(dashboard_one_id)
        tile_id = dashboard_one["tiles"][0]["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_two_id}/copy_tile",
            {"fromDashboardId": dashboard_one_id, "tileId": tile_id},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already" in json.dumps(response.json()).lower()

    def test_can_copy_text_tile_between_dashboards(self) -> None:
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard one"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard two"})
        _, dashboard_one = self.dashboard_api.create_text_tile(dashboard_one_id, text="hello")

        assert len(dashboard_one["tiles"]) == 1
        tile = dashboard_one["tiles"][0]
        assert tile["text"]["dashboard_tiles"] == [
            {"id": ANY, "dashboard_id": dashboard_one_id, "deleted": None},
        ]

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_two_id}/copy_tile",
            {"fromDashboardId": dashboard_one_id, "tileId": tile["id"]},
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["tiles"]) == 1
        assert response.json()["tiles"][0]["text"]["body"] == "hello"

        response2 = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_two_id}/copy_tile",
            {"fromDashboardId": dashboard_one_id, "tileId": tile["id"]},
        )
        assert response2.status_code == status.HTTP_400_BAD_REQUEST
        assert "already" in json.dumps(response2.json()).lower()

    def test_copy_tile_restores_soft_deleted_insight_tile_on_destination(self) -> None:
        dashboard_a_id, _ = self.dashboard_api.create_dashboard({"name": "a"})
        dashboard_b_id, _ = self.dashboard_api.create_dashboard({"name": "b"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_a_id, dashboard_b_id]})

        self.dashboard_api.update_insight(insight_id, {"dashboards": [dashboard_a_id]})

        assert len(self.dashboard_api.get_dashboard(dashboard_b_id)["tiles"]) == 0

        dashboard_a = self.dashboard_api.get_dashboard(dashboard_a_id)
        tile_id = dashboard_a["tiles"][0]["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_b_id}/copy_tile",
            {"fromDashboardId": dashboard_a_id, "tileId": tile_id},
        )
        assert response.status_code == status.HTTP_200_OK
        dashboard_b = self.dashboard_api.get_dashboard(dashboard_b_id)
        assert len(dashboard_b["tiles"]) == 1
        assert dashboard_b["tiles"][0]["insight"]["id"] == insight_id

    def test_can_move_tile_between_dashboards(self) -> None:
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard one"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard two"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_one_id]})

        dashboard_one = self.dashboard_api.get_dashboard(dashboard_one_id)
        assert len(dashboard_one["tiles"]) == 1
        dashboard_two = self.dashboard_api.get_dashboard(dashboard_two_id)
        assert len(dashboard_two["tiles"]) == 0

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_one_id}/move_tile",
            {"tile": dashboard_one["tiles"][0], "to_dashboard": dashboard_two_id},
        )
        assert patch_response.status_code == status.HTTP_200_OK
        assert patch_response.json()["tiles"] == []

        dashboard_two = self.dashboard_api.get_dashboard(dashboard_two_id)
        assert len(dashboard_two["tiles"]) == 1
        assert dashboard_two["tiles"][0]["insight"]["id"] == insight_id

    @parameterized.expand(
        [
            ("copy_insight_tile", "insight", "copy_tile", None),
            ("copy_text_tile", "text", "copy_tile", None),
            ("move_insight_tile", "insight", "move_tile", None),
            ("move_text_tile", "text", "move_tile", None),
            ("move_tile_within_same_dashboard", "insight", "move_tile_same_dashboard", "plans"),
        ]
    )
    def test_copy_or_move_tile_to_another_dashboard_drops_group_key_and_keeps_badge(
        self, _name: str, kind: str, action: str, expected_group_key: str | None
    ) -> None:
        source_id, _ = self.dashboard_api.create_dashboard({"name": "source"})
        destination_id, _ = self.dashboard_api.create_dashboard({"name": "destination"})
        if kind == "insight":
            self.dashboard_api.create_insight({"dashboards": [source_id]})
        else:
            self.dashboard_api.create_text_tile(source_id, text="hello")
        tile_id = self.dashboard_api.get_dashboard(source_id)["tiles"][0]["id"]
        self.dashboard_api.update_dashboard(
            source_id, {"tiles": [{"id": tile_id, "group_key": "plans", "badge": "winner"}]}
        )

        if action == "copy_tile":
            response = self.client.post(
                f"/api/projects/{self.team.id}/dashboards/{destination_id}/copy_tile",
                {"fromDashboardId": source_id, "tileId": tile_id},
            )
        else:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{source_id}/move_tile",
                {
                    "tile": {"id": tile_id},
                    "to_dashboard": source_id if action == "move_tile_same_dashboard" else destination_id,
                },
            )
        assert response.status_code == status.HTTP_200_OK

        landed_on = source_id if action == "move_tile_same_dashboard" else destination_id
        landed_tile = self.dashboard_api.get_dashboard(landed_on)["tiles"][0]
        assert (landed_tile["group_key"], landed_tile["badge"]) == (expected_group_key, "winner")
        if action == "copy_tile":
            source_tile = self.dashboard_api.get_dashboard(source_id)["tiles"][0]
            assert (source_tile["group_key"], source_tile["badge"]) == ("plans", "winner")

    def test_move_text_tile_succeeds_when_destination_has_soft_deleted_shadow_tile(self) -> None:
        """Soft-deleted rows still hold unique (dashboard, text_id); moving must delete them first."""
        dashboard_a_id, _ = self.dashboard_api.create_dashboard({"name": "a"})
        dashboard_b_id, _ = self.dashboard_api.create_dashboard({"name": "b"})
        text = Text.objects.create(team=self.team, body="hello", created_by=self.user)
        tile_a = DashboardTile.objects.create(
            dashboard_id=dashboard_a_id,
            text=text,
            layouts={},
        )
        DashboardTile.objects_including_soft_deleted.create(
            dashboard_id=dashboard_b_id,
            text=text,
            deleted=True,
            layouts={},
        )
        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_a_id}/move_tile",
            {"tile": {"id": tile_a.id}, "to_dashboard": dashboard_b_id},
        )
        assert patch_response.status_code == status.HTTP_200_OK
        dashboard_b = self.dashboard_api.get_dashboard(dashboard_b_id)
        assert len(dashboard_b["tiles"]) == 1
        assert dashboard_b["tiles"][0]["text"]["id"] == text.id

    def test_move_tile_between_dashboards_is_project_scoped(self) -> None:
        other_org, _, other_team = Organization.objects.bootstrap(self.user, name="other org")
        other_dashboard = Dashboard.objects.create(team=other_team, name="other dashboard")

        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "my dashboard"})
        self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
        dashboard = self.dashboard_api.get_dashboard(dashboard_id)
        tile = dashboard["tiles"][0]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/move_tile",
            {"tile": tile, "to_dashboard": other_dashboard.id},
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

        dashboard = self.dashboard_api.get_dashboard(dashboard_id)
        assert len(dashboard["tiles"]) == 1

    def test_move_tile_foreign_team_text_is_copied_on_edit(self) -> None:
        destination_team = Team.objects.create(organization=self.organization, project=self.project)
        source_dashboard = Dashboard.objects.create(team=self.team, name="Source Dashboard")
        destination_dashboard = Dashboard.objects.create(team=destination_team, name="Destination Dashboard")
        text = Text.objects.create(body="original", team=self.team, created_by=self.user)
        tile = DashboardTile.objects.create(dashboard=source_dashboard, text=text)

        move_response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{source_dashboard.id}/move_tile",
            {"tile": {"id": tile.id}, "to_dashboard": destination_dashboard.id},
        )
        self.assertEqual(move_response.status_code, status.HTTP_200_OK)

        tile.refresh_from_db()
        self.assertEqual(tile.team_id, destination_team.id)
        self.assertEqual(tile.text_id, text.id, "the moved tile still points at the source team's text")

        update_response = self.client.post(
            f"/api/environments/{destination_team.id}/dashboards/{destination_dashboard.id}/update_text_tile/",
            {"tile_id": tile.id, "body": "edited from destination team"},
            content_type="application/json",
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK)

        text.refresh_from_db()
        tile.refresh_from_db()
        self.assertEqual(text.body, "original", "the source team's text must not be mutated")
        self.assertNotEqual(tile.text_id, text.id)
        tile_text = tile.text
        assert tile_text is not None
        self.assertEqual(tile_text.team_id, destination_team.id)
        self.assertEqual(tile_text.body, "edited from destination team")

    @parameterized.expand([("source",), ("target",), ("insight",)])
    def test_move_tile_respects_access_control(self, blocked: str) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        user2 = self._create_user("test2@posthog.com", level=OrganizationMembership.Level.MEMBER)

        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard one"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard two"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_one_id]})
        dashboard_one = self.dashboard_api.get_dashboard(dashboard_one_id)
        tile = dashboard_one["tiles"][0]

        blocked_resource, blocked_id = {
            "source": ("dashboard", dashboard_one_id),
            "target": ("dashboard", dashboard_two_id),
            "insight": ("insight", insight_id),
        }[blocked]
        AccessControl.objects.create(
            resource=blocked_resource, resource_id=blocked_id, team=self.team, access_level="none"
        )

        self.client.force_login(user2)

        move_response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_one_id}/move_tile",
            {"tile": tile, "to_dashboard": dashboard_two_id},
        )
        self.assertEqual(move_response.status_code, status.HTTP_403_FORBIDDEN)

    def test_update_text_tile_cannot_hijack_other_teams_tile(self) -> None:
        other_org, _, other_team = Organization.objects.bootstrap(self.user, name="other org")
        other_dashboard = Dashboard.objects.create(team=other_team, name="other dashboard")
        other_text = Text.objects.create(team=other_team, body="secret text", created_by=self.user)
        other_tile = DashboardTile.objects.create(dashboard=other_dashboard, text=other_text)

        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "my dashboard"})

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}",
            {"tiles": [{"id": other_tile.id, "text": {"id": other_text.id, "body": "hijacked"}}]},
        )
        assert response.status_code != status.HTTP_200_OK

        other_text.refresh_from_db()
        assert other_text.body == "secret text"

        other_tile.refresh_from_db()
        assert other_tile.dashboard_id == other_dashboard.id

    @parameterized.expand(
        [
            ("text", "patch"),
            ("text", "update_text_tile"),
            ("button_tile", "patch"),
            ("text", "copy_tile"),
            ("text", "duplicate"),
        ]
    )
    def test_tile_mutation_rejects_move_before_lock(self, content_field: str, endpoint: str) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Source")
        destination = Dashboard.objects.create(team=self.team, name="Destination")
        if content_field == "text":
            content: Text | ButtonTile = Text.objects.create(team=self.team, body="Original")
            content_data = {"id": content.id, "body": "Updated"}
        else:
            content = ButtonTile.objects.create(team=self.team, url="https://example.com/original", text="Original")
            content_data = {"id": str(content.id), "url": "https://example.com/updated", "text": "Updated"}
        tile = DashboardTile.objects.create(dashboard=dashboard, **{content_field: content})
        copy_destination = Dashboard.objects.create(team=self.team, name="Copy destination")
        private_text = Text.objects.create(team=self.team, body="Private content")
        dashboard_count = Dashboard.objects.count()
        moved = False

        def move_before_lock(
            execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
        ) -> object:
            nonlocal moved
            if not moved and "FOR UPDATE" in sql and DashboardTile._meta.db_table in sql:
                moved = True
                updates: dict[str, object] = {"dashboard": destination}
                if endpoint in ("copy_tile", "duplicate"):
                    updates["text"] = private_text
                DashboardTile.objects.filter(pk=tile.pk).update(**updates)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(move_before_lock):
            if endpoint == "patch":
                response = self.client.patch(
                    f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                    {"tiles": [{"id": tile.id, content_field: content_data}]},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.json()["attr"], content_field)
            elif endpoint == "update_text_tile":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/update_text_tile/",
                    {"tile_id": tile.id, "body": "Updated"},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            elif endpoint == "copy_tile":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/dashboards/{copy_destination.id}/copy_tile/",
                    {"fromDashboardId": dashboard.id, "tileId": tile.id},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertFalse(DashboardTile.objects.filter(dashboard=copy_destination).exists())
            else:
                response = self.client.post(
                    f"/api/projects/{self.team.id}/dashboards/",
                    {"name": "Copy", "use_dashboard": dashboard.id},
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(Dashboard.objects.count(), dashboard_count)

        self.assertTrue(moved)
        content.refresh_from_db()
        self.assertEqual(content.body if isinstance(content, Text) else content.text, "Original")

    def test_update_rolls_back_earlier_tile_text_copy_when_a_later_tile_fails(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        other_dashboard = Dashboard.objects.create(team=self.team, name="Other Dashboard")
        shared_text = Text.objects.create(body="original", team=self.team, created_by=self.user)
        tile = DashboardTile.objects.create(dashboard=dashboard, text=shared_text)
        DashboardTile.objects.create(dashboard=other_dashboard, text=shared_text)

        second_text = Text.objects.create(body="second", team=self.team, created_by=self.user)
        second_tile = DashboardTile.objects.create(dashboard=dashboard, text=second_text)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
            {
                "tiles": [
                    {"id": tile.id, "text": {"id": shared_text.id, "body": "edited before failure"}},
                    # second_tile's real text is second_text, so this id mismatch fails validation
                    {"id": second_tile.id, "text": {"id": shared_text.id, "body": "mismatched text id"}},
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        shared_text.refresh_from_db()
        tile.refresh_from_db()
        self.assertEqual(shared_text.body, "original")
        self.assertEqual(
            tile.text_id, shared_text.id, "the tile must still point at the shared text, not an orphaned copy"
        )

    @parameterized.expand([(False, False), (True, False), (False, True)])
    def test_update_shared_button_tile_isolates_source(self, source_deleted: bool, foreign_team: bool) -> None:
        source_team = (
            Team.objects.create(organization=self.organization, project=self.project) if foreign_team else self.team
        )
        source = Dashboard.objects.create(team=source_team, name="Source", deleted=source_deleted)
        destination = Dashboard.objects.create(team=self.team, name="Destination")
        button = ButtonTile.objects.create(
            team=source_team, url="https://example.com/source", text="Source", created_by=self.user
        )
        source_tile = DashboardTile.objects.create(dashboard=source, button_tile=button, deleted=source_deleted)
        tile = DashboardTile.objects.create(dashboard=destination, button_tile=button)
        button_count = ButtonTile.objects.count()
        tile_data = {
            "id": tile.id,
            "button_tile": {"id": str(button.id), "url": "https://example.com/edited", "text": "Edited"},
        }

        invalid_response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{destination.id}",
            {"tiles": [{**tile_data, "layouts": {"sm": {"x": 0, "y": 0, "w": 0, "h": 1}}}]},
            format="json",
        )
        assert invalid_response.status_code == status.HTTP_400_BAD_REQUEST
        tile.refresh_from_db()
        assert tile.button_tile_id == button.id
        assert ButtonTile.objects.count() == button_count

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{destination.id}", {"tiles": [tile_data]}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        button.refresh_from_db()
        tile.refresh_from_db()
        source_tile.refresh_from_db()
        assert button.url == "https://example.com/source"
        assert source_tile.button_tile_id == button.id
        assert tile.button_tile_id != button.id
        assert tile.button_tile is not None
        assert tile.button_tile.team_id == destination.team_id
        assert tile.button_tile.url == "https://example.com/edited"
        assert tile.button_tile.text == "Edited"

    def test_cannot_inject_insight_id_into_tile_update(self) -> None:
        other_org, _, other_team = Organization.objects.bootstrap(self.user, name="other org")
        other_insight = Insight.objects.create(team=other_team, name="secret insight")

        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "my dashboard"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_id]})
        dashboard_json = self.dashboard_api.get_dashboard(dashboard_id)
        tile_id = dashboard_json["tiles"][0]["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_id}",
            {"tiles": [{"id": tile_id, "color": "blue", "insight_id": other_insight.id}]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        tile = DashboardTile.objects.get(id=tile_id)
        assert tile.insight_id == insight_id
        assert tile.color == "blue", "allowlisted field should still update"

    def test_cannot_modify_text_tile_from_another_dashboard(self) -> None:
        dashboard_a_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard A"})
        dashboard_b_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard B"})

        self.dashboard_api.create_text_tile(dashboard_b_id, text="original text on B")
        dashboard_b_json = self.dashboard_api.get_dashboard(dashboard_b_id)
        text_tile_on_b = dashboard_b_json["tiles"][0]["text"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_a_id}",
            {"tiles": [{"text": {"id": text_tile_on_b["id"], "body": "hijacked via dashboard A"}}]},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "text"
        assert "not found" in response.json()["detail"].lower()

        text_obj = Text.objects.get(id=text_tile_on_b["id"])
        assert text_obj.body == "original text on B"

    def test_cannot_modify_button_tile_from_another_dashboard(self) -> None:
        dashboard_a_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard A"})
        dashboard_b_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard B"})

        self.dashboard_api.create_button_tile(dashboard_b_id, url="https://example.com", text="original")
        dashboard_b_json = self.dashboard_api.get_dashboard(dashboard_b_id)
        button_tile_on_b = dashboard_b_json["tiles"][0]["button_tile"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard_a_id}",
            {
                "tiles": [
                    {
                        "button_tile": {
                            "id": button_tile_on_b["id"],
                            "url": "https://evil.com",
                            "text": "hijacked",
                            "placement": "left",
                            "style": "primary",
                        }
                    }
                ]
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "button_tile"
        assert "not found" in response.json()["detail"].lower()

        btn = ButtonTile.objects.get(id=button_tile_on_b["id"])
        assert btn.text == "original"

    def test_relations_on_insights_when_dashboards_were_deleted(self) -> None:
        dashboard_one_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard one"})
        dashboard_two_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard two"})
        insight_id, _ = self.dashboard_api.create_insight({"dashboards": [dashboard_one_id, dashboard_two_id]})

        self.dashboard_api.soft_delete(dashboard_one_id, "dashboards")

        insight_after_dashboard_deletion = self.dashboard_api.get_insight(insight_id)
        assert [t["dashboard_id"] for t in insight_after_dashboard_deletion["dashboard_tiles"]] == [dashboard_two_id]

        dashboard_two_json = self.dashboard_api.get_dashboard(dashboard_two_id)
        expected_dashboards_on_insight = [
            t["dashboard_id"] for t in dashboard_two_json["tiles"][0]["insight"]["dashboard_tiles"]
        ]
        assert expected_dashboards_on_insight == [dashboard_two_id]

    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_create_from_template_json(self, mock_report_user_action) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": valid_template, "creation_context": "onboarding"},
            headers={"Referer": "https://posthog.com/my-referer", "X-Posthog-Session-Id": "my-session-id"},
        )
        self.assertEqual(response.status_code, 200, response.content)

        dashboard_id = response.json()["id"]

        dashboard = self.dashboard_api.get_dashboard(dashboard_id)

        self.assertEqual(dashboard["name"], valid_template["template_name"], dashboard)
        self.assertEqual(dashboard["description"], valid_template["dashboard_description"])
        self.assertEqual(
            dashboard["created_by"], dashboard["created_by"] | {"first_name": "", "email": "user1@posthog.com"}
        )

        self.assertEqual(len(dashboard["tiles"]), 1)

        mock_report_user_action.assert_called_once_with(
            self.user,
            "dashboard created",
            {
                "created_at": mock.ANY,
                "creation_context": "onboarding",
                "creation_mode": "default",
                "dashboard_id": dashboard["id"],
                "duplicated": False,
                "from_template": True,
                "group_count": 0,
                "group_display": "sections",
                "has_description": True,
                "is_shared": False,
                "item_count": 1,
                "pinned": False,
                "tags_count": 0,
                "template_key": valid_template["template_name"],
                "template_scope": None,
            },
            team=ANY,
            request=ANY,
        )

    @parameterized.expand(
        [
            (None, None),
            ("team", "team"),
            ("global", "global"),
            ("feature_flag", "feature_flag"),
        ]
    )
    @patch("products.dashboards.backend.presentation.views.dashboard.report_user_action")
    def test_create_from_template_json_analytics_template_scope(
        self, scope_in_body: str | None, expected_template_scope: str | None, mock_report_user_action: MagicMock
    ) -> None:
        template = valid_template if scope_in_body is None else {**valid_template, "scope": scope_in_body}
        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )
        assert response.status_code == 200, response.content
        props = mock_report_user_action.call_args[0][2]
        assert props["template_scope"] == expected_template_scope

    def test_create_from_template_json_accepts_api_shaped_created_by_nested_object(self) -> None:
        """Regression: frontend may POST the template list payload including read-only nested created_by."""
        template = {
            **valid_template,
            "created_by": {
                "id": self.user.id,
                "uuid": str(self.user.uuid),
                "distinct_id": self.user.distinct_id,
                "first_name": "ad",
                "last_name": "",
                "email": "test1@posthog.com",
                "is_email_verified": True,
                "hedgehog_config": None,
                "role_at_organization": "engineering",
            },
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )
        assert response.status_code == 200, response.content

    def test_create_from_template_json_must_provide_at_least_one_tile(self) -> None:
        template: dict = {**valid_template, "tiles": []}

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )
        assert response.status_code == 400, response.json()

    def test_create_from_template_json_can_provide_text_tile(self) -> None:
        template: dict = {
            **valid_template,
            "tiles": [
                {
                    "type": "TEXT",
                    "body": "hello world",
                    "agent_context": "Use completed checkout events for this metric.",
                    "layouts": {},
                }
            ],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )
        assert response.status_code == 200

        dashboard_id = response.json()["id"]
        assert response.json()["tiles"] == [
            {
                "button_tile": None,
                "color": None,
                "filters_overrides": {},
                "id": ANY,
                "insight": None,
                "is_cached": False,
                "last_refresh": None,
                "layouts": {},
                "order": 0,
                "show_description": None,
                "widget": None,
                "text": {
                    "agent_context": "Use completed checkout events for this metric.",
                    "body": "hello world",
                    "created_by": None,
                    "dashboard_tiles": [
                        {"dashboard_id": dashboard_id, "deleted": None, "id": ANY},
                    ],
                    "id": ANY,
                    "last_modified_at": ANY,
                    "last_modified_by": None,
                    "team": self.team.pk,
                },
                "transparent_background": None,
                "group_key": None,
                "badge": None,
            },
        ]

    @parameterized.expand([("template_json",), ("saved_template",)])
    def test_dashboard_from_template_keeps_tile_groups_and_customization(self, source: str) -> None:
        template: dict = {
            **valid_template,
            "tiles": [
                {"type": "TEXT", "body": "grouped", "layouts": {}, "group_key": "plans"},
                {"type": "TEXT", "body": "loose", "layouts": {}},
            ],
            "customization": {
                "tile_spacing": "tight",
                "groups": {"plans": {"title": "Plans", "color": "green"}},
            },
        }

        if source == "template_json":
            response = self.client.post(
                f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
                {"template": template},
                format="json",
            )
            assert response.status_code == 200, response.content
            dashboard_id = response.json()["id"]
        else:
            response = self.client.post(
                f"/api/projects/{self.team.id}/dashboard_templates",
                {**template, "scope": "team"},
                format="json",
            )
            assert response.status_code == 201, response.content
            dashboard_id, _ = self.dashboard_api.create_dashboard(
                {"name": "from saved template", "use_template": template["template_name"]}
            )

        dashboard = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        assert dashboard["customization"] == {
            "tile_spacing": "tight",
            "groups": {"plans": {"title": "Plans", "color": "green", "collapsed": False}},
            "group_titles": {"plans": "Plans"},
        }
        assert {tile["text"]["body"]: tile["group_key"] for tile in dashboard["tiles"]} == {
            "grouped": "plans",
            "loose": None,
        }

    @parameterized.expand(
        [
            ("groups_empty", {"groups": {}}, {"tile_spacing": "tight"}),
            ("groups_null", {"groups": None}, {"tile_spacing": "tight"}),
            (
                "group_titles_keep_template_settings",
                {"group_titles": {"plans": "Renamed"}},
                {
                    "tile_spacing": "tight",
                    "groups": {"plans": {"title": "Renamed", "color": "green", "collapsed": False}},
                    "group_titles": {"plans": "Renamed"},
                },
            ),
        ]
    )
    def test_dashboard_from_template_applies_requested_groups(
        self, _name: str, request_groups: dict, expected_customization: dict
    ) -> None:
        template = {
            **valid_template,
            "tiles": [{"type": "TEXT", "body": "grouped", "layouts": {}, "group_key": "plans"}],
            "customization": {"tile_spacing": "tight", "groups": {"plans": {"title": "Plans", "color": "green"}}},
            "scope": "team",
        }
        response = self.client.post(f"/api/projects/{self.team.id}/dashboard_templates", template, format="json")
        assert response.status_code == 201, response.content

        dashboard_id, _ = self.dashboard_api.create_dashboard(
            {"name": "from saved template", "use_template": template["template_name"], **request_groups}
        )

        dashboard = self.dashboard_api.get_dashboard(dashboard_id, query_params={"refresh": False})
        assert dashboard["customization"] == expected_customization

    @parameterized.expand(
        [
            ("oversized_agent_context", {"agent_context": "x" * 10_001}, None, {"attr": None}),
            ("long_tile_group_key", {"group_key": "k" * (MAX_GROUP_KEY_LENGTH + 1)}, None, {"attr": None}),
            (
                "null_character_tile_group_key",
                {"group_key": "plans\u0000"},
                None,
                {"attr": "tiles", "detail": "Group keys can't contain null characters."},
            ),
            (
                "too_many_groups",
                {},
                {"groups": {f"group-{index}": {} for index in range(MAX_GROUPS + 1)}},
                {"attr": "customization", "detail": f"A dashboard can have at most {MAX_GROUPS} groups."},
            ),
            (
                "long_group_key",
                {},
                {"groups": {"k" * (MAX_GROUP_KEY_LENGTH + 1): {"title": "Long"}}},
                {"attr": "customization", "detail": f"Group keys can have at most {MAX_GROUP_KEY_LENGTH} characters."},
            ),
            (
                "long_legacy_group_title",
                {},
                {"group_titles": {"plans": "t" * (MAX_GROUP_TITLE_LENGTH + 1)}},
                {"attr": "customization__group_titles__plans"},
            ),
        ]
    )
    def test_create_from_template_json_rejects_invalid_template(
        self, _name: str, tile_fields: dict, customization: dict | None, expected_error: dict[str, str | None]
    ) -> None:
        template: dict = {
            **valid_template,
            "tiles": [{"type": "TEXT", "body": "hello world", "layouts": {}, **tile_fields}],
            "customization": customization,
        }
        dashboard_count = Dashboard.objects.count()
        text_count = Text.objects.count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert {key: response.json()[key] for key in expected_error} == expected_error
        assert Dashboard.objects.count() == dashboard_count
        assert Text.objects.count() == text_count

    def test_create_from_template_rejects_oversized_agent_context(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        template: dict[str, Any] = {
            "template_name": "Oversized agent context",
            "dashboard_description": "",
            "dashboard_filters": {},
            "tiles": [
                {
                    "type": "TEXT",
                    "body": "Dashboard summary",
                    "agent_context": "x" * 10_001,
                    "layouts": {},
                }
            ],
        }
        text_count = Text.objects.count()

        with self.assertRaisesRegex(ValueError, "Agent context cannot exceed 10000 characters"):
            apply_dashboard_template_json(
                team_id=self.team.id, dashboard_id=dashboard.id, template=template, user_id=self.user.id
            )

        assert Text.objects.count() == text_count

    @parameterized.expand(
        [
            ("inline_fields", {"type": "BUTTON", "url": "/replay/home", "text": "Watch replays", "layouts": {}}),
            (
                "nested_button_tile",
                {"type": "BUTTON", "button_tile": {"url": "/replay/home", "text": "Watch replays"}, "layouts": {}},
            ),
        ]
    )
    def test_create_from_template_json_can_provide_button_tile(self, _name: str, button_tile: dict) -> None:
        template: dict = {**valid_template, "tiles": [button_tile]}

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )
        assert response.status_code == 200, response.json()

        tiles = response.json()["tiles"]
        assert len(tiles) == 1
        assert tiles[0]["button_tile"]["url"] == "/replay/home"
        assert tiles[0]["button_tile"]["text"] == "Watch replays"

    def test_create_from_template_json_can_provide_query_tile(self) -> None:
        template: dict = {
            **valid_template,
            # client provides an incorrect "empty" filter alongside a query
            "tiles": [
                {
                    "type": "INSIGHT",
                    "query": {
                        "kind": "DataTableNode",
                        "columns": ["person", "id", "created_at", "person.$delete"],
                        "source": {
                            "kind": "EventsQuery",
                            "select": ["*"],
                        },
                    },
                    "filters": {"date_from": None},
                    "layouts": {},
                }
            ],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": template},
        )
        assert response.status_code == 200

        self_user_basic_serialized = {
            "type": self.user.type,
            "id": self.user.id,
            "uuid": str(self.user.uuid),
            "distinct_id": self.user.distinct_id,
            "first_name": self.user.first_name,
            "last_name": self.user.last_name,
            "email": self.user.email,
            "is_email_verified": None,
            "hedgehog_config": None,
            "role_at_organization": None,
        }

        assert response.json()["tiles"] == [
            {
                "color": None,
                "filters_overrides": {},
                "id": ANY,
                "insight": {
                    "columns": None,
                    "created_at": ANY,
                    "created_by": self_user_basic_serialized,
                    "dashboard_tiles": [
                        {
                            "dashboard_id": response.json()["id"],
                            "deleted": None,
                            "id": ANY,
                        }
                    ],
                    "deleted": False,
                    "derived_name": None,
                    "description": None,
                    "favorited": False,
                    "filter_override_context": None,
                    "filters_hash": ANY,
                    "hasMore": None,
                    "id": ANY,
                    "is_cached": False,
                    "is_sample": True,
                    "last_modified_at": ANY,
                    "last_modified_by": self_user_basic_serialized,
                    "last_viewed_at": ANY,
                    "last_refresh": None,
                    "name": None,
                    "next_allowed_client_refresh": None,
                    "alerts": [],
                    "cache_target_age": ANY,
                    "order": None,
                    "query": {
                        "kind": "DataTableNode",
                        "columns": ["person", "id", "created_at", "person.$delete"],
                        "source": {
                            "kind": "EventsQuery",
                            "select": ["*"],
                        },
                    },
                    "resolved_date_range": ANY,
                    "resolved_compare_date_range": None,
                    "action_names": None,
                    "query_status": None,
                    "query_scan": None,
                    "warnings": None,
                    "result": None,
                    "saved": True,
                    "short_id": ANY,
                    "tags": [],
                    "timezone": None,
                    "updated_at": ANY,
                    "user_access_level": "manager",
                    "hogql": ANY,
                    "types": ANY,
                },
                "button_tile": None,
                "is_cached": False,
                "last_refresh": None,
                "layouts": {},
                "order": 0,
                "show_description": None,
                "text": None,
                "transparent_background": None,
                "group_key": None,
                "badge": None,
                "widget": None,
            },
        ]

    def test_invalid_template_receives_400_response(self) -> None:
        invalid_template = {"not a": "template"}

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/create_from_template_json",
            {"template": invalid_template},
        )
        assert response.status_code == 400, response.json()

        response_data = response.json()
        assert response_data["type"] == "validation_error"
        assert response_data["code"] == "invalid_input"
        assert response_data["attr"] is None

        # Check that the error message contains the key validation error information
        detail = response_data["detail"]
        assert "'template_name' is a required property" in detail
        assert "Failed validating 'required' in schema" in detail
        assert "{'not a': 'template'}" in detail

    def test_dashboard_duplication_breakdown_histogram_bin_count_none(self):
        existing_dashboard = Dashboard.objects.create(team=self.team, name="existing dashboard", created_by=self.user)
        insight1 = Insight.objects.create(
            filters={
                "name": "test1",
                "breakdown_histogram_bin_count": None,
                "breakdown_limit": None,
                "breakdown_hide_other_aggregation": None,
            },
            team=self.team,
            last_refresh=now(),
        )
        tile1 = DashboardTile.objects.create(dashboard=existing_dashboard, insight=insight1)
        _, response = self.dashboard_api.create_dashboard({"name": "another", "use_dashboard": existing_dashboard.pk})

        self.assertEqual(response["creation_mode"], "duplicate")
        self.assertEqual(len(response["tiles"]), len(existing_dashboard.insights.all()))

        existing_dashboard_item_id_set = {tile1.pk}
        response_item_id_set = {x.get("id", None) for x in response["tiles"]}
        # check both sets are disjoint to verify that the new items' ids are different than the existing items

        self.assertTrue(existing_dashboard_item_id_set.isdisjoint(response_item_id_set))

        for item in response["tiles"]:
            self.assertNotEqual(item.get("dashboard", None), existing_dashboard.pk)

    def test_dashboard_variables(self):
        variable = InsightVariable.objects.create(
            team=self.team, name="Test 1", code_name="test_1", default_value="some_default_value", type="String"
        )
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="dashboard 1",
            created_by=self.user,
            variables={
                str(variable.id): {
                    "code_name": variable.code_name,
                    "variableId": str(variable.id),
                    "value": "some override value",
                }
            },
        )
        insight = Insight.objects.create(
            filters={},
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "select {variables.test_1}",
                    "variables": {
                        str(variable.id): {
                            "code_name": variable.code_name,
                            "variableId": str(variable.id),
                        }
                    },
                },
                "chartSettings": {},
                "tableSettings": {},
            },
            team=self.team,
            last_refresh=now(),
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response_data = self.dashboard_api.get_dashboard(dashboard.pk)

        assert response_data["variables"] is not None
        assert isinstance(response_data["variables"], dict)
        assert len(response_data["variables"].keys()) == 1
        for key, value in response_data["variables"].items():
            assert key == str(variable.id)
            assert value["code_name"] == variable.code_name
            assert value["variableId"] == str(variable.id)
            assert value["value"] == "some override value"

    def test_clearing_the_last_dashboard_variable_persists(self):
        variable = InsightVariable.objects.create(
            team=self.team, name="Test 1", code_name="test_1", default_value="some_default_value", type="String"
        )
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="dashboard 1",
            created_by=self.user,
            variables={
                str(variable.id): {
                    "code_name": variable.code_name,
                    "variableId": str(variable.id),
                    "value": "some override value",
                }
            },
        )

        _, response_data = self.dashboard_api.update_dashboard(dashboard.pk, {"variables": {}})

        assert response_data["persisted_variables"] is None
        dashboard.refresh_from_db()
        assert dashboard.variables == {}

    def test_dashboard_variables_stale(self):
        # if a variable is deleted/updated, the dashboard should not show the stale variable

        variable = InsightVariable.objects.create(
            team=self.team, name="Test 1", code_name="test_1", default_value="some_default_value", type="String"
        )
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="dashboard 1",
            created_by=self.user,
            variables={
                str(variable.id): {
                    "code_name": variable.code_name,
                    "variableId": str(variable.id),
                    "value": "some override value",
                }
            },
        )
        insight = Insight.objects.create(
            filters={},
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "select {variables.test_1}",
                    "variables": {
                        str(variable.id): {
                            "code_name": variable.code_name,
                            "variableId": str(variable.id),
                        }
                    },
                },
                "chartSettings": {},
                "tableSettings": {},
            },
            team=self.team,
            last_refresh=now(),
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response_data = self.dashboard_api.get_dashboard(dashboard.pk, query_params={"refresh": "blocking"})

        assert response_data["variables"] is not None
        assert isinstance(response_data["variables"], dict)
        assert len(response_data["variables"].keys()) == 1
        for key, value in response_data["variables"].items():
            assert key == str(variable.id)
            assert value["code_name"] == variable.code_name
            assert value["variableId"] == str(variable.id)
            assert value["value"] == "some override value"

        assert response_data["tiles"][0]["insight"]["query"]["source"]["variables"] is not None
        assert response_data["tiles"][0]["insight"]["query"]["source"]["variables"] == {
            str(variable.id): {
                "code_name": variable.code_name,
                "value": "some override value",
                "variableId": str(variable.id),
            }
        }
        assert response_data["tiles"][0]["insight"]["result"][0][0] == "some override value"

        variable.delete()

        # recreate the variable
        variable2 = InsightVariable.objects.create(
            team=self.team, name="Test 1", code_name="test_1", default_value="some_default_value", type="String"
        )

        response_data = self.dashboard_api.get_dashboard(dashboard.pk, query_params={"refresh": "blocking"})

        assert response_data["variables"] is not None
        assert isinstance(response_data["variables"], dict)
        assert len(response_data["variables"].keys()) == 1
        for key, value in response_data["variables"].items():
            assert key == str(variable2.id)
            assert value["code_name"] == variable2.code_name
            assert value["variableId"] == str(variable2.id)
            assert value["value"] == "some override value"

        assert response_data["tiles"][0]["insight"]["query"]["source"]["variables"] is not None
        assert response_data["tiles"][0]["insight"]["query"]["source"]["variables"] == {
            str(variable2.id): {
                "code_name": variable2.code_name,
                "value": "some override value",
                "variableId": str(variable2.id),
            }
        }
        assert response_data["tiles"][0]["insight"]["result"][0][0] == "some override value"

    def test_dashboard_access_control_filtering(self) -> None:
        """Test that dashboards are properly filtered based on access control."""

        user2 = User.objects.create_and_join(self.organization, "test2@posthog.com", None)

        visible_dashboard = Dashboard.objects.create(
            team=self.team,
            name="Public Dashboard",
            created_by=self.user,
        )
        hidden_dashboard = Dashboard.objects.create(
            team=self.team,
            name="Hidden Dashboard",
            created_by=self.user,
        )
        AccessControl.objects.create(
            resource="dashboard", resource_id=hidden_dashboard.id, team=self.team, access_level="none"
        )

        # Verify we can access visible dashboards
        self.client.force_login(user2)
        response = self.client.get(f"/api/projects/{self.team.pk}/dashboards/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        dashboard_ids = [dashboard["id"] for dashboard in response.json()["results"]]
        self.assertIn(visible_dashboard.id, dashboard_ids)
        self.assertNotIn(hidden_dashboard.id, dashboard_ids)

        # Verify we can access all dashboards as creator
        self.client.force_login(self.user)
        response = self.client.get(f"/api/projects/{self.team.pk}/dashboards/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(visible_dashboard.id, [dashboard["id"] for dashboard in response.json()["results"]])
        self.assertIn(hidden_dashboard.id, [dashboard["id"] for dashboard in response.json()["results"]])

    def test_dashboard_create_in_folder(self):
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/",
            {
                "name": "My Foldered Dashboard",
                "_create_in_folder": "Marketing/Website/Conversion",
            },
            format="json",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED, create_response.json())
        created_dashboard_id = create_response.json()["id"]

        dashboard = Dashboard.objects.get(id=created_dashboard_id)
        assert dashboard.name == "My Foldered Dashboard"

        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(
            team=self.team,
            type="dashboard",
            ref=str(created_dashboard_id),
        ).first()
        assert fs_entry is not None, "Expected a FileSystem entry for this new Dashboard."
        assert "Marketing/Website/Conversion" in fs_entry.path, "Folder path is missing or incorrect."

    def test_dashboard_variable_overrides(self):
        var1 = InsightVariable.objects.create(
            team=self.team, name="Variable 1", code_name="variable_1", default_value=10, type="Number"
        )
        var2 = InsightVariable.objects.create(
            team=self.team, name="Variable 2", code_name="variable_2", default_value=10, type="Number"
        )
        var3 = InsightVariable.objects.create(
            team=self.team, name="Variable 3", code_name="variable_3", default_value=10, type="Number"
        )
        var4 = InsightVariable.objects.create(
            team=self.team, name="Variable 4", code_name="variable_4", default_value=10, type="Number"
        )

        dashboard = Dashboard.objects.create(
            name="Insight variables",
            team=self.team,
            variables={
                str(var2.id): {
                    "code_name": var2.code_name,
                    "variableId": str(var2.id),
                    "value": 20,  # override
                }
            },
        )

        insight1 = Insight.objects.create(
            team=self.team,
            name="Variable default",
            description="Shows the default value of the variable.",
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "SELECT {variables.variable_1}",
                    "variables": {
                        str(var1.id): {
                            "code_name": var1.code_name,
                            "variableId": str(var1.id),
                        }
                    },
                },
                "display": "BoldNumber",
            },
        )
        insight2 = Insight.objects.create(
            team=self.team,
            name="Dashboard override",
            description="Shows a dashboard override of the variable.",
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "SELECT {variables.variable_2}",
                    "variables": {
                        str(var2.id): {
                            "code_name": var2.code_name,
                            "variableId": str(var2.id),
                        }
                    },
                },
                "display": "BoldNumber",
            },
        )
        insight3 = Insight.objects.create(
            team=self.team,
            name="Insight override",
            description="Shows an insight override of the variable.",
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "SELECT {variables.variable_3}",
                    "variables": {
                        str(var3.id): {
                            "code_name": var3.code_name,
                            "variableId": str(var3.id),
                            "value": 30,  # override
                        }
                    },
                },
                "display": "BoldNumber",
            },
        )
        insight4 = Insight.objects.create(
            team=self.team,
            name="Temporary override",
            description="Shows a temporary variable override through the URL.",
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "SELECT {variables.variable_4}",
                    "variables": {
                        str(var4.id): {
                            "code_name": var4.code_name,
                            "variableId": str(var4.id),
                        }
                    },
                },
                "display": "BoldNumber",
            },
        )
        # TODO: adding one erroring insight fails the whole dashboard
        # insight5 = Insight.objects.create(
        #     team=self.team,
        #     name="Missing variable",
        #     description="Shows a validatione error for a missing variable.",
        #     query={
        #         "kind": "DataVisualizationNode",
        #         "source": {
        #             "kind": "HogQLQuery",
        #             "query": "SELECT {variables.var_missing}",
        #             "variables": {
        #                 "missing_variable_id": {
        #                     "code_name": "var_missing",
        #                     "variableId": "missing_variable_id",
        #                 }
        #             },
        #         },
        #         "display": "BoldNumber",
        #     },
        # )

        DashboardTile.objects.create(insight=insight1, dashboard=dashboard)
        DashboardTile.objects.create(insight=insight2, dashboard=dashboard)
        DashboardTile.objects.create(insight=insight3, dashboard=dashboard)
        DashboardTile.objects.create(insight=insight4, dashboard=dashboard)
        # DashboardTile.objects.create(insight=insight5, dashboard=dashboard)
        dashboard.save()

        response_data = self.dashboard_api.get_dashboard(
            dashboard.pk,
            query_params={
                "refresh": "blocking",
                "variables_override": json.dumps(
                    {
                        str(var4.id): {
                            "code_name": var4.code_name,
                            "variableId": str(var4.id),
                            "value": 40,  # temporary override
                        }
                    }
                ),
            },
        )

        # We test five different configurations of insight variables on dashboards:
        # 1. The default value of the variable (should be 10).
        assert response_data["tiles"][0]["insight"]["name"] == "Variable default"
        assert response_data["tiles"][0]["insight"]["result"][0][0] == 10

        # 2. The dashboard overriding the variable value (should be 20).
        assert response_data["tiles"][1]["insight"]["name"] == "Dashboard override"
        assert response_data["tiles"][1]["insight"]["result"][0][0] == 20

        # 3. The insight overriding the variable value (should be 30).
        assert response_data["tiles"][2]["insight"]["name"] == "Insight override"
        assert response_data["tiles"][2]["insight"]["result"][0][0] == 30

        # 4. A temporary variable override, through the URL (should be 40).
        # TODO: Currently the temporary overrides need to have all dashboard overrides,
        # as they replace them entirely. Might want to change this.
        assert response_data["tiles"][3]["insight"]["name"] == "Temporary override"
        assert response_data["tiles"][3]["insight"]["result"][0][0] == 40

        # 5. A missing variable, which should raise a validation error.
        # tbd

    def test_persisted_fields_consistency_between_regular_and_sse_endpoints(self):
        dashboard_filters = {"date_from": "-24h", "properties": [{"key": "test_prop", "value": "test_value"}]}

        variable = InsightVariable.objects.create(
            team=self.team, name="Test Variable", code_name="test_var", default_value="default_value", type="String"
        )
        dashboard_variables = {
            str(variable.id): {
                "code_name": variable.code_name,
                "variableId": str(variable.id),
                "value": "override_value",
            }
        }

        dashboard = Dashboard.objects.create(
            team=self.team,
            name="Test Dashboard",
            created_by=self.user,
            filters=dashboard_filters,
            variables=dashboard_variables,
        )

        insight = Insight.objects.create(
            filters={},
            query={
                "kind": "DataVisualizationNode",
                "source": {
                    "kind": "HogQLQuery",
                    "query": "select {variables.test_var}",
                    "variables": {
                        str(variable.id): {
                            "code_name": variable.code_name,
                            "variableId": str(variable.id),
                        }
                    },
                },
                "chartSettings": {},
                "tableSettings": {},
            },
            team=self.team,
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        dashboard_id = dashboard.id

        regular_response = self.dashboard_api.get_dashboard(dashboard_id)

        sse_response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/stream_tiles/")
        self.assertEqual(sse_response.status_code, 200)

        sse_content = b"".join(sse_response.streaming_content).decode("utf-8")  # type: ignore

        metadata_line = None
        for line in sse_content.split("\n"):
            if line.startswith("data: ") and '"type":"metadata"' in line:
                metadata_line = line[6:]
                break

        self.assertIsNotNone(metadata_line, f"Could not find metadata in SSE response. Content: {repr(sse_content)}")
        sse_data = json.loads(metadata_line)  # type: ignore
        sse_dashboard = sse_data["dashboard"]

        self.assertEqual(
            regular_response.get("persisted_filters"),
            sse_dashboard.get("persisted_filters"),
            "persisted_filters should be the same in both endpoints",
        )
        self.assertEqual(
            regular_response.get("persisted_variables"),
            sse_dashboard.get("persisted_variables"),
            "persisted_variables should be the same in both endpoints",
        )
        self.assertEqual(
            regular_response.get("team_id"),
            sse_dashboard.get("team_id"),
            "team_id should be the same in both endpoints",
        )

        self.assertEqual(regular_response["persisted_filters"], dashboard_filters)
        self.assertEqual(sse_dashboard["persisted_filters"], dashboard_filters)
        self.assertEqual(regular_response["persisted_variables"], dashboard_variables)
        self.assertEqual(sse_dashboard["persisted_variables"], dashboard_variables)

    def test_tile_insights_carry_alerts_on_regular_and_sse_endpoints(self):
        # Alert threshold lines on dashboards render from the tile insight's inline alerts, and
        # InsightSerializer.get_alerts silently serializes [] when the loading path forgot the
        # alerts prefetch — so both dashboard-loading endpoints must emit them.
        dashboard_id, _ = self.dashboard_api.create_dashboard({"name": "dashboard"})
        insight_id, _ = self.dashboard_api.create_insight(
            {
                "dashboards": [dashboard_id],
                "query": {
                    "kind": "DataVisualizationNode",
                    "source": {"kind": "HogQLQuery", "query": "select count() from events"},
                },
            }
        )
        threshold = Threshold.objects.create(
            team=self.team,
            insight_id=insight_id,
            created_by=self.user,
            configuration={"type": "absolute", "bounds": {"upper": 1}},
        )
        alert = AlertConfiguration.objects.create(
            team=self.team,
            insight_id=insight_id,
            created_by=self.user,
            name="tile alert",
            threshold=threshold,
            condition={"type": "absolute_value"},
            config={"type": "HogQLAlertConfig", "evaluation": "last_row"},
        )

        regular_response = self.dashboard_api.get_dashboard(dashboard_id)
        assert [a["id"] for a in regular_response["tiles"][0]["insight"]["alerts"]] == [str(alert.id)]

        sse_response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/stream_tiles/")
        assert sse_response.status_code == status.HTTP_200_OK
        sse_content = b"".join(sse_response.streaming_content).decode("utf-8")  # type: ignore
        metadata_line = next(
            (
                line[len("data: ") :]
                for line in sse_content.split("\n")
                if line.startswith("data: ") and '"type":"metadata"' in line
            ),
            None,
        )
        assert metadata_line is not None, f"Could not find metadata in SSE response. Content: {repr(sse_content)}"
        streamed_tiles = json.loads(metadata_line)["dashboard"]["tiles"]
        assert [a["id"] for a in streamed_tiles[0]["insight"]["alerts"]] == [str(alert.id)]

    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    def test_dashboard_refresh_serializes_broken_query_tile_in_place(self, mock_calculate: MagicMock) -> None:
        mock_calculate.side_effect = ExposedHogQLError("Invalid HogQL syntax")
        dashboard = Dashboard.objects.create(team=self.team, name="dashboard with broken tile", created_by=self.user)
        insight = Insight.objects.create(
            team=self.team,
            query={"kind": "DataTableNode", "source": {"kind": "EventsQuery", "select": ["*"]}},
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response = self.client.get(f"/api/environments/{self.team.id}/dashboards/{dashboard.id}/?refresh=blocking")

        # The failure must ride on the tile insight's query_status, not trip get_tiles' generic
        # DashboardTileError fallback, and must not fail the whole response.
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        tile = response.json()["tiles"][0]
        self.assertIsNone(tile.get("error"))
        query_status = tile["insight"]["query_status"]
        self.assertTrue(query_status["error"])
        self.assertIn("Invalid HogQL syntax", query_status["error_message"])
        self.assertEqual(query_status["error_code"], "hogql_error")

    def test_streamed_tile_error_preserves_insight_metadata_without_exception_detail(self):
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="Test Dashboard",
            created_by=self.user,
            filters={},
        )
        insight = Insight.objects.create(
            team=self.team,
            name="Browser usage",
            filters={},
            query={
                "kind": "InsightVizNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                },
            },
        )
        tile = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight,
        )

        request = MagicMock()
        request.user = self.user
        request.query_params = {}
        request.data = {}
        context = {
            "request": request,
            "team_id": self.team.id,
            "get_team": lambda: self.team,
            "insight_variables": [],
            "dashboard": dashboard,
            "raw_results_supported": True,
            "user_access_control": UserAccessControl(self.user, team=self.team),
        }
        with patch.object(InsightSerializer, "get_result", side_effect=RuntimeError("select secret_customer_property")):
            order, streamed_tile = serialize_tile_with_context(tile, 0, context)

        self.assertEqual(order, 0)

        self.assertEqual(streamed_tile["id"], tile.id)
        self.assertEqual(streamed_tile["insight"]["id"], insight.id)
        self.assertEqual(streamed_tile["insight"]["name"], "Browser usage")
        self.assertEqual(streamed_tile["insight"]["query"], insight.query)
        self.assertEqual(
            streamed_tile["error"],
            {
                "type": "DashboardTileError",
                "message": "There is a problem loading this dashboard tile.",
            },
        )
        self.assertNotIn("secret_customer_property", json.dumps(streamed_tile))

    def test_streamed_tile_error_redacts_insight_metadata_for_restricted_user(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        restricted_user = self._create_user("restricted@posthog.com", level=OrganizationMembership.Level.MEMBER)

        dashboard = Dashboard.objects.create(
            team=self.team,
            name="Test Dashboard",
            created_by=self.user,
            filters={},
        )
        insight = Insight.objects.create(
            team=self.team,
            name="Confidential usage",
            filters={},
            query={
                "kind": "InsightVizNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                },
            },
        )
        tile = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight,
        )
        AccessControl.objects.create(resource="insight", resource_id=insight.id, team=self.team, access_level="none")

        request = MagicMock()
        request.user = restricted_user
        request.query_params = {}
        request.data = {}
        context = {
            "request": request,
            "team_id": self.team.id,
            "get_team": lambda: self.team,
            "insight_variables": [],
            "dashboard": dashboard,
            "raw_results_supported": True,
            "user_access_control": UserAccessControl(restricted_user, team=self.team),
        }
        with patch.object(InsightSerializer, "get_result", side_effect=RuntimeError("boom")):
            order, streamed_tile = serialize_tile_with_context(tile, 0, context)

        self.assertEqual(order, 0)
        self.assertEqual(streamed_tile["error"]["type"], "DashboardTileError")

        insight_payload = streamed_tile["insight"]
        self.assertEqual(insight_payload["id"], insight.id)
        self.assertEqual(insight_payload["short_id"], insight.short_id)
        self.assertEqual(insight_payload["user_access_level"], "none")

        self.assertNotIn("name", insight_payload)
        self.assertNotIn("query", insight_payload)
        self.assertNotIn("filters", insight_payload)

    def test_non_streamed_dashboard_degrades_to_error_tile_on_insight_failure(self):
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="Test Dashboard",
            created_by=self.user,
            filters={},
        )
        insight = Insight.objects.create(
            team=self.team,
            name="Browser usage",
            filters={},
            query={
                "kind": "InsightVizNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                },
            },
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        request = MagicMock()
        request.user = self.user
        request.query_params = {}
        request.data = {}
        user_permissions = UserPermissions(self.user, team=self.team)
        mock_view = MagicMock()
        mock_view.action = "retrieve"
        mock_view.user_permissions = user_permissions
        context = {
            "request": request,
            "view": mock_view,
            "team_id": self.team.id,
            "get_team": lambda: self.team,
            "insight_variables": [],
            "dashboard": dashboard,
            "raw_results_supported": True,
            "user_access_control": UserAccessControl(self.user, team=self.team),
            "user_permissions": user_permissions,
        }
        with patch.object(InsightSerializer, "get_result", side_effect=RuntimeError("boom")):
            dashboard_data = DashboardSerializer(dashboard, context=context).data

        tiles = dashboard_data["tiles"]
        self.assertEqual(len(tiles), 1)
        failed_tile = tiles[0]
        self.assertEqual(failed_tile["insight"]["id"], insight.id)
        self.assertEqual(failed_tile["insight"]["name"], "Browser usage")
        self.assertEqual(
            failed_tile["error"],
            {"type": "DashboardTileError", "message": "There is a problem loading this dashboard tile."},
        )
        self.assertNotIn("boom", json.dumps(dashboard_data))

    def test_streamed_tile_error_falls_back_to_minimal_tile_when_fallback_serializer_fails(self):
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="Test Dashboard",
            created_by=self.user,
            filters={},
        )
        insight = Insight.objects.create(
            team=self.team,
            name="Confidential usage",
            filters={},
            query={
                "kind": "InsightVizNode",
                "source": {
                    "kind": "TrendsQuery",
                    "series": [{"kind": "EventsNode", "event": "$pageview"}],
                },
            },
        )
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        request = MagicMock()
        request.user = self.user
        request.query_params = {}
        request.data = {}
        context = {
            "request": request,
            "team_id": self.team.id,
            "get_team": lambda: self.team,
            "insight_variables": [],
            "dashboard": dashboard,
            "raw_results_supported": True,
            "user_access_control": UserAccessControl(self.user, team=self.team),
        }
        with (
            patch.object(InsightSerializer, "get_result", side_effect=RuntimeError("primary boom")),
            patch.object(
                DashboardTileErrorSerializer,
                "to_representation",
                side_effect=RuntimeError("fallback boom"),
            ),
        ):
            order, streamed_tile = serialize_tile_with_context(tile, 0, context)

        self.assertEqual(order, 0)
        self.assertEqual(streamed_tile["id"], tile.id)
        self.assertEqual(
            streamed_tile["error"],
            {"type": "DashboardTileError", "message": "There is a problem loading this dashboard tile."},
        )
        self.assertNotIn("insight", streamed_tile)
        self.assertNotIn("Confidential usage", json.dumps(streamed_tile))

    @parameterized.expand(
        [
            (
                "llm-analytics",
                "AI observability default",
                "Overview of your AI usage, costs, and performance",
                9,
                ["ai-observability"],
            ),
            ("mcp-analytics", "MCP Analytics Default", "Overview of your MCP usage.", 3, []),
        ]
    )
    def test_create_unlisted_dashboard_creates_tags(
        self,
        tag: str,
        expected_name: str,
        expected_description: str,
        expected_insight_count: int,
        expected_insight_tags: list[str],
    ) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.id}/dashboards/create_unlisted_dashboard/",
            {"tag": tag},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        dashboard = Dashboard.objects.get(id=response.json()["id"])

        # Verify dashboard was created with unlisted mode
        self.assertEqual(dashboard.creation_mode, "unlisted")
        self.assertEqual(
            (dashboard.name, dashboard.description, dashboard.filters),
            (expected_name, expected_description, {"date_from": "-7d"}),
        )

        # Verify tags were created
        tags = list(dashboard.tagged_items.values_list("tag__name", flat=True))
        self.assertEqual(tags, [tag])

        insights = Insight.objects.filter(dashboard_tiles__dashboard=dashboard)
        self.assertEqual(insights.count(), expected_insight_count)
        for insight in insights:
            self.assertEqual(
                list(insight.tagged_items.values_list("tag__name", flat=True)),
                expected_insight_tags,
            )

    def test_create_unlisted_dashboard_enforces_uniqueness(self):
        """Test that creating duplicate unlisted dashboards returns 409"""
        # Create first dashboard
        response = self.client.post(
            f"/api/environments/{self.team.id}/dashboards/create_unlisted_dashboard/",
            {"tag": "llm-analytics"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Try to create duplicate
        response = self.client.post(
            f"/api/environments/{self.team.id}/dashboards/create_unlisted_dashboard/",
            {"tag": "llm-analytics"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("already exists", response.json()["error"])

    @parameterized.expand([("mixed_case", "Finance"), ("upper_case_with_whitespace", " FINANCE ")])
    def test_filter_dashboards_by_tag_matches_stored_tag_names(self, _name: str, tag: str) -> None:
        tagged = Dashboard.objects.create(team=self.team, name="Tagged Dashboard")
        untagged = Dashboard.objects.create(team=self.team, name="Untagged Dashboard")
        tagged.tagged_items.create(tag=Tag.objects.create(name="finance", team=self.team))

        response = self.client.get(f"/api/environments/{self.team.id}/dashboards/", {"tags": tag})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [d["id"] for d in response.json()["results"]]
        self.assertIn(tagged.id, ids)
        self.assertNotIn(untagged.id, ids)

    def test_create_unlisted_dashboard_reads_dashboards_from_the_writer(self) -> None:
        # Tests configure no "replica" alias, so a Dashboard read routed to it raises instead of
        # silently missing the uncommitted row the way a real replica does.
        def route_dashboard_reads_to_replica(model: type, **hints: Any) -> str:
            return "replica" if model is Dashboard else "default"

        with patch("django.db.router.db_for_read", side_effect=route_dashboard_reads_to_replica):
            response = self.client.post(
                f"/api/environments/{self.team.id}/dashboards/create_unlisted_dashboard/",
                {"tag": "llm-analytics"},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())

    @parameterized.expand(
        [
            ("use_template", "", {"name": "from template", "use_template": "DEFAULT_APP"}, status.HTTP_201_CREATED),
            ("template_json", "create_from_template_json", {"template": valid_template}, status.HTTP_200_OK),
        ]
    )
    def test_template_dashboard_reloads_from_the_writer(
        self, _name: str, action: str, payload: dict[str, Any], expected_status: int
    ) -> None:
        # Only a reload of a Dashboard instance goes to the missing "replica" alias. These endpoints
        # also make Dashboard reads that tolerate replica lag, such as the count before the limit check.
        def route_dashboard_reloads_to_replica(model: type, **hints: Any) -> str:
            return "replica" if model is Dashboard and isinstance(hints.get("instance"), Dashboard) else "default"

        with patch("django.db.router.db_for_read", side_effect=route_dashboard_reloads_to_replica):
            response = self.client.post(f"/api/environments/{self.team.id}/dashboards/{action}", payload, format="json")

        self.assertEqual(response.status_code, expected_status, response.json())

    def test_filter_dashboards_by_creation_mode(self):
        """Test that dashboards can be filtered by creation_mode query param"""
        # Create dashboards with different creation modes
        unlisted = Dashboard.objects.create(
            team=self.team,
            name="Unlisted Dashboard",
            creation_mode="unlisted",
        )
        normal = Dashboard.objects.create(
            team=self.team,
            name="Normal Dashboard",
            creation_mode="default",
        )
        template = Dashboard.objects.create(
            team=self.team,
            name="Template Dashboard",
            creation_mode="template",
        )

        # Filter by unlisted
        response = self.client.get(f"/api/environments/{self.team.id}/dashboards/?creation_mode=unlisted")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [d["id"] for d in response.json()["results"]]
        self.assertIn(unlisted.id, ids)
        self.assertNotIn(normal.id, ids)
        self.assertNotIn(template.id, ids)

        # Filter by default
        response = self.client.get(f"/api/environments/{self.team.id}/dashboards/?creation_mode=default")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [d["id"] for d in response.json()["results"]]
        self.assertNotIn(unlisted.id, ids)
        self.assertIn(normal.id, ids)
        self.assertNotIn(template.id, ids)

    def test_reorder_tiles(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight1 = Insight.objects.create(team=self.team, name="Insight 1")
        insight2 = Insight.objects.create(team=self.team, name="Insight 2")
        tile1 = DashboardTile.objects.create(dashboard=dashboard, insight=insight1)
        tile2 = DashboardTile.objects.create(dashboard=dashboard, insight=insight2)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile2.pk, tile1.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["id"], dashboard.pk)

        tile1.refresh_from_db()
        tile2.refresh_from_db()
        # tiles with no existing layout fall back to the default 6-wide × 5-tall:
        # tile2 lands at (0,0), tile1 packs to its right at (6,0)
        self.assertEqual(tile2.layouts["sm"], {"x": 0, "y": 0, "w": 6, "h": 5})
        self.assertEqual(tile1.layouts["sm"], {"x": 6, "y": 0, "w": 6, "h": 5})
        # xs is the 1-column mobile grid; w must always be 1
        self.assertEqual(tile1.layouts["xs"]["w"], 1)
        self.assertEqual(tile2.layouts["xs"]["w"], 1)

    def test_reorder_tiles_invalid_tile_ids(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [999999]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_reorder_tiles_on_deleted_dashboard_returns_404(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard", deleted=True)
        insight = Insight.objects.create(team=self.team, name="Insight 1")
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_reorder_tiles_duplicate_tile_ids_returns_400(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight = Insight.objects.create(team=self.team, name="Insight 1")
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile.pk, tile.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["detail"], "tile_order must contain unique tile IDs")

    def test_reorder_tiles_empty_tile_order_returns_400(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": []},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_reorder_tiles_with_text_tiles(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        text1 = Text.objects.create(body="Text tile 1", team=self.team)
        text2 = Text.objects.create(body="Text tile 2", team=self.team)
        tile1 = DashboardTile.objects.create(dashboard=dashboard, text=text1)
        tile2 = DashboardTile.objects.create(dashboard=dashboard, text=text2)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile2.pk, tile1.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        tile1.refresh_from_db()
        tile2.refresh_from_db()
        self.assertEqual(tile2.layouts["sm"], {"x": 0, "y": 0, "w": 6, "h": 5})
        self.assertEqual(tile1.layouts["sm"], {"x": 6, "y": 0, "w": 6, "h": 5})
        self.assertEqual(tile1.layouts["xs"]["w"], 1)
        self.assertEqual(tile2.layouts["xs"]["w"], 1)

    def test_reorder_tiles_with_mixed_tile_types(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight = Insight.objects.create(team=self.team, name="Insight 1")
        text = Text.objects.create(body="Text tile", team=self.team)
        insight_tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        text_tile = DashboardTile.objects.create(dashboard=dashboard, text=text)

        # Reorder: text first, insight second
        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [text_tile.pk, insight_tile.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        text_tile.refresh_from_db()
        insight_tile.refresh_from_db()
        self.assertEqual(text_tile.layouts["sm"], {"x": 0, "y": 0, "w": 6, "h": 5})
        self.assertEqual(insight_tile.layouts["sm"], {"x": 6, "y": 0, "w": 6, "h": 5})
        self.assertEqual(text_tile.layouts["xs"]["w"], 1)
        self.assertEqual(insight_tile.layouts["xs"]["w"], 1)

    def test_reorder_tiles_preserves_existing_widths_by_default(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight1 = Insight.objects.create(team=self.team, name="Insight 1")
        insight2 = Insight.objects.create(team=self.team, name="Insight 2")
        # Both tiles have been manually resized to full row width and a custom height
        tile1 = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight1,
            layouts={"sm": {"x": 0, "y": 0, "w": 12, "h": 8}, "xs": {"x": 0, "y": 0, "w": 1, "h": 8}},
        )
        tile2 = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight2,
            layouts={"sm": {"x": 0, "y": 8, "w": 12, "h": 8}, "xs": {"x": 0, "y": 8, "w": 1, "h": 8}},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile2.pk, tile1.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        tile1.refresh_from_db()
        tile2.refresh_from_db()
        # Widths and heights are preserved; positions are repacked in the new order
        self.assertEqual(tile2.layouts["sm"], {"x": 0, "y": 0, "w": 12, "h": 8})
        self.assertEqual(tile1.layouts["sm"], {"x": 0, "y": 8, "w": 12, "h": 8})
        # xs is the 1-column mobile grid; w must always be 1 regardless of sm width
        self.assertEqual(tile1.layouts["xs"]["w"], 1)
        self.assertEqual(tile2.layouts["xs"]["w"], 1)

    def test_reorder_tiles_preserve_packs_mixed_widths(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight1 = Insight.objects.create(team=self.team, name="Insight 1")
        insight2 = Insight.objects.create(team=self.team, name="Insight 2")
        insight3 = Insight.objects.create(team=self.team, name="Insight 3")
        tile1 = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight1,
            layouts={"sm": {"x": 0, "y": 0, "w": 4, "h": 5}},
        )
        tile2 = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight2,
            layouts={"sm": {"x": 0, "y": 0, "w": 8, "h": 5}},
        )
        tile3 = DashboardTile.objects.create(
            dashboard=dashboard,
            insight=insight3,
            layouts={"sm": {"x": 0, "y": 0, "w": 12, "h": 5}},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile1.pk, tile2.pk, tile3.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        tile1.refresh_from_db()
        tile2.refresh_from_db()
        tile3.refresh_from_db()
        # tile1 (w=4) at (0,0); tile2 (w=8) packs to its right at (4,0); tile3 (w=12) wraps to next row.
        self.assertEqual((tile1.layouts["sm"]["x"], tile1.layouts["sm"]["y"], tile1.layouts["sm"]["w"]), (0, 0, 4))
        self.assertEqual((tile2.layouts["sm"]["x"], tile2.layouts["sm"]["y"], tile2.layouts["sm"]["w"]), (4, 0, 8))
        self.assertEqual((tile3.layouts["sm"]["x"], tile3.layouts["sm"]["y"], tile3.layouts["sm"]["w"]), (0, 5, 12))
        # xs is the single-column mobile stack: tiles stack top-to-bottom in list order,
        # accumulating each tile's height independently of the sm packing.
        self.assertEqual(tile1.layouts["xs"], {"x": 0, "y": 0, "w": 1, "h": 5})
        self.assertEqual(tile2.layouts["xs"], {"x": 0, "y": 5, "w": 1, "h": 5})
        self.assertEqual(tile3.layouts["xs"], {"x": 0, "y": 10, "w": 1, "h": 5})

    def test_reorder_tiles_preserve_packs_into_lowest_segment_with_uneven_heights(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight1 = Insight.objects.create(team=self.team, name="Insight 1")
        insight2 = Insight.objects.create(team=self.team, name="Insight 2")
        insight3 = Insight.objects.create(team=self.team, name="Insight 3")
        # Two half-width tiles of different heights, then a third half-width tile.
        tile1 = DashboardTile.objects.create(
            dashboard=dashboard, insight=insight1, layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 3}}
        )
        tile2 = DashboardTile.objects.create(
            dashboard=dashboard, insight=insight2, layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 5}}
        )
        tile3 = DashboardTile.objects.create(
            dashboard=dashboard, insight=insight3, layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 2}}
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile1.pk, tile2.pk, tile3.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        tile1.refresh_from_db()
        tile2.refresh_from_db()
        tile3.refresh_from_db()
        # tile1 (h=3) at (0,0); tile2 packs right at (6,0). Left column is now lower (3) than the
        # right (5), so tile3 must slot into the lower-left segment at (0,3) rather than below tile2.
        self.assertEqual(tile1.layouts["sm"], {"x": 0, "y": 0, "w": 6, "h": 3})
        self.assertEqual(tile2.layouts["sm"], {"x": 6, "y": 0, "w": 6, "h": 5})
        self.assertEqual(tile3.layouts["sm"], {"x": 0, "y": 3, "w": 6, "h": 2})
        # xs stacks in list order accumulating each tile's own height (0, 3, then 3+5=8),
        # independent of the lowest-segment sm packing that placed tile3 at sm y=3.
        self.assertEqual(tile1.layouts["xs"], {"x": 0, "y": 0, "w": 1, "h": 3})
        self.assertEqual(tile2.layouts["xs"], {"x": 0, "y": 3, "w": 1, "h": 5})
        self.assertEqual(tile3.layouts["xs"], {"x": 0, "y": 8, "w": 1, "h": 2})

    @parameterized.expand(
        [
            (
                "two_column",
                [
                    {"x": 0, "y": 0, "w": 6, "h": 5},
                    {"x": 6, "y": 0, "w": 6, "h": 5},
                    {"x": 0, "y": 5, "w": 6, "h": 5},
                    {"x": 6, "y": 5, "w": 6, "h": 5},
                ],
            ),
            (
                "three_column",
                [
                    {"x": 0, "y": 0, "w": 4, "h": 5},
                    {"x": 4, "y": 0, "w": 4, "h": 5},
                    {"x": 8, "y": 0, "w": 4, "h": 5},
                    {"x": 0, "y": 5, "w": 4, "h": 5},
                ],
            ),
            (
                "full_width",
                [
                    {"x": 0, "y": 0, "w": 12, "h": 5},
                    {"x": 0, "y": 5, "w": 12, "h": 5},
                    {"x": 0, "y": 10, "w": 12, "h": 5},
                    {"x": 0, "y": 15, "w": 12, "h": 5},
                ],
            ),
        ]
    )
    def test_reorder_tiles_layout_mode_overrides_existing_widths(self, layout_mode: str, expected_layouts: list[dict]):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        # Four tiles so the row the mode wraps on is observable, not just the first row
        tiles = [
            DashboardTile.objects.create(
                dashboard=dashboard,
                insight=Insight.objects.create(team=self.team, name=f"Insight {index}"),
                layouts={"sm": {"x": (index * 4) % 12, "y": 0, "w": 4, "h": 8}},
            )
            for index in range(4)
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile.pk for tile in tiles], "layout": layout_mode},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        for tile, expected in zip(tiles, expected_layouts):
            tile.refresh_from_db()
            self.assertEqual(tile.layouts["sm"], expected)
            self.assertEqual(tile.layouts["xs"]["w"], 1)

    def test_reorder_tiles_invalid_layout_returns_400(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight = Insight.objects.create(team=self.team, name="Insight 1")
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/reorder_tiles/",
            {"tile_order": [tile.pk], "layout": "stacked"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("text", "text", "## Section heading\n\nIntro markdown."),
            ("image", "image", "![Dashboard image](https://example.com/image.png)"),
        ]
    )
    def test_create_text_tile_accepts_tile_types(self, _name: str, tile_type: str, tile_body: str) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        agent_context = "Use completed checkout events for this metric."

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/create_text_tile/",
            {
                "type": tile_type,
                "body": tile_body,
                "agent_context": agent_context,
                "layouts": {"sm": {"x": 0, "y": 0, "w": 12, "h": 1}},
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        body = response.json()
        self.assertIsNotNone(body["id"])
        self.assertIsNone(body["insight"])
        self.assertEqual(body["text"]["body"], tile_body)
        self.assertEqual(body["text"]["agent_context"], agent_context)
        self.assertEqual(body["layouts"]["sm"], {"x": 0, "y": 0, "w": 12, "h": 1})

        dashboard_response = self.client.get(f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/")
        self.assertEqual(dashboard_response.status_code, status.HTTP_200_OK)
        tiles = dashboard_response.json()["tiles"]
        self.assertEqual(len(tiles), 1)
        self.assertEqual(tiles[0]["text"]["body"], tile_body)
        self.assertEqual(tiles[0]["text"]["agent_context"], agent_context)

    def test_create_text_tile_without_layouts_uses_default(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/create_text_tile/",
            {"body": "Just a divider"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["text"]["body"], "Just a divider")

    def test_agent_context_is_omitted_without_ai_data_processing_approval(self) -> None:
        self.organization.is_ai_data_processing_approved = False
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/create_text_tile/",
            {"body": "Dashboard summary", "agent_context": "Private agent context"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("agent_context", response.json()["text"])

        dashboard_response = self.client.get(f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/")
        self.assertEqual(dashboard_response.status_code, status.HTTP_200_OK)
        self.assertNotIn("agent_context", dashboard_response.json()["tiles"][0]["text"])

    @parameterized.expand(
        [
            ("empty", ""),
            ("over_max_length", "x" * 4001),
        ]
    )
    def test_create_text_tile_rejects_invalid_body(self, _name, body):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/create_text_tile/",
            {"body": body},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_text_tile_on_deleted_dashboard_returns_404(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard", deleted=True)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/create_text_tile/",
            {"body": "Some text"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_text_tile_updates_body_context_and_layout(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        source_team = Team.objects.create(organization=self.organization, project=self.project)
        source_dashboard = Dashboard.objects.create(team=source_team, name="Source Dashboard")
        text = Text.objects.create(
            body="original",
            agent_context="Original context",
            team=source_team,
            created_by=self.user,
        )
        tile = DashboardTile.objects.create(
            dashboard=dashboard,
            text=text,
            layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 1}},
        )
        source_tile = DashboardTile.objects.create(dashboard=source_dashboard, text=text)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/update_text_tile/",
            {
                "tile_id": tile.pk,
                "body": "## Updated heading",
                "agent_context": "Use paid plan events for this metric.",
                "layouts": {"sm": {"x": 0, "y": 5, "w": 12, "h": 2}},
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()
        self.assertEqual(body["text"]["body"], "## Updated heading")
        self.assertEqual(body["text"]["agent_context"], "Use paid plan events for this metric.")
        self.assertEqual(body["layouts"]["sm"], {"x": 0, "y": 5, "w": 12, "h": 2})

        text.refresh_from_db()
        tile.refresh_from_db()
        source_tile.refresh_from_db()
        self.assertEqual(text.body, "original")
        self.assertEqual(text.agent_context, "Original context")
        self.assertEqual(source_tile.text_id, text.id)
        self.assertNotEqual(tile.text_id, text.id)
        tile_text = tile.text
        assert tile_text is not None
        self.assertEqual(tile_text.team_id, self.team.id)
        self.assertEqual(tile_text.body, "## Updated heading")
        self.assertEqual(tile_text.agent_context, "Use paid plan events for this metric.")
        self.assertEqual(tile_text.last_modified_by, self.user)
        self.assertEqual(tile.layouts["sm"], {"x": 0, "y": 5, "w": 12, "h": 2})

    def test_update_text_tile_leaves_omitted_fields_unchanged(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        text = Text.objects.create(body="original", agent_context="Keep this context", team=self.team)
        tile = DashboardTile.objects.create(
            dashboard=dashboard,
            text=text,
            layouts={"sm": {"x": 1, "y": 2, "w": 6, "h": 1}},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/update_text_tile/",
            {"tile_id": tile.pk, "body": "new body"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        tile.refresh_from_db()
        self.assertEqual(tile.layouts["sm"], {"x": 1, "y": 2, "w": 6, "h": 1})
        text.refresh_from_db()
        self.assertEqual(text.body, "new body")
        self.assertEqual(text.agent_context, "Keep this context")

    def test_create_text_tile_rejects_agent_context_over_max_length(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/create_text_tile/",
            {"body": "Valid body", "agent_context": "x" * 10001},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("null", None),
            ("empty", ""),
        ]
    )
    def test_update_text_tile_rejects_empty_or_null_body(self, _name, body):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        text = Text.objects.create(body="original", team=self.team)
        tile = DashboardTile.objects.create(dashboard=dashboard, text=text)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/update_text_tile/",
            {"tile_id": tile.pk, "body": body},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        text.refresh_from_db()
        self.assertEqual(text.body, "original")

    def test_update_text_tile_rejects_insight_tile(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Test Dashboard")
        insight = Insight.objects.create(team=self.team, name="Insight 1")
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/dashboards/{dashboard.pk}/update_text_tile/",
            {"tile_id": tile.pk, "body": "should fail"},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _make_unknown_tile_id_args(self):
        dashboard_a = Dashboard.objects.create(team=self.team, name="A")
        dashboard_b = Dashboard.objects.create(team=self.team, name="B")
        text = Text.objects.create(body="A's tile", team=self.team)
        tile_on_a = DashboardTile.objects.create(dashboard=dashboard_a, text=text)
        return [
            ("unknown_tile_id", dashboard_a.pk, 9999999),
            ("tile_on_other_dashboard", dashboard_b.pk, tile_on_a.pk),
        ]

    def test_update_text_tile_returns_404_for_unknown_tile(self):
        for name, dashboard_pk, tile_id in self._make_unknown_tile_id_args():
            with self.subTest(name):
                response = self.client.post(
                    f"/api/environments/{self.team.pk}/dashboards/{dashboard_pk}/update_text_tile/",
                    {"tile_id": tile_id, "body": "should fail"},
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_add_insight_to_multiple_dashboards_via_patch(self):
        dashboard1 = Dashboard.objects.create(team=self.team, name="Dashboard 1")
        dashboard2 = Dashboard.objects.create(team=self.team, name="Dashboard 2")
        insight = Insight.objects.create(team=self.team, name="Shared Insight")

        # Add insight to first dashboard
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/insights/{insight.pk}/",
            {"dashboards": [dashboard1.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([t["dashboard_id"] for t in response.json()["dashboard_tiles"]], [dashboard1.pk])
        self.assertTrue(DashboardTile.objects.filter(dashboard=dashboard1, insight=insight).exists())

        # Append to second dashboard — must include both IDs (full replacement)
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/insights/{insight.pk}/",
            {"dashboards": [dashboard1.pk, dashboard2.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertCountEqual(
            [t["dashboard_id"] for t in response.json()["dashboard_tiles"]], [dashboard1.pk, dashboard2.pk]
        )
        self.assertTrue(DashboardTile.objects.filter(dashboard=dashboard1, insight=insight).exists())
        self.assertTrue(DashboardTile.objects.filter(dashboard=dashboard2, insight=insight).exists())

    def test_omitting_dashboard_from_dashboards_removes_tile(self):
        dashboard1 = Dashboard.objects.create(team=self.team, name="Dashboard 1")
        dashboard2 = Dashboard.objects.create(team=self.team, name="Dashboard 2")
        insight = Insight.objects.create(team=self.team, name="Shared Insight")
        DashboardTile.objects.create(dashboard=dashboard1, insight=insight)
        DashboardTile.objects.create(dashboard=dashboard2, insight=insight)

        # Remove from dashboard2 by only including dashboard1
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/insights/{insight.pk}/",
            {"dashboards": [dashboard1.pk]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([t["dashboard_id"] for t in response.json()["dashboard_tiles"]], [dashboard1.pk])
        self.assertTrue(DashboardTile.objects.filter(dashboard=dashboard1, insight=insight).exists())
        self.assertFalse(DashboardTile.objects.filter(dashboard=dashboard2, insight=insight, deleted=False).exists())
