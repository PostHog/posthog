import json
from datetime import timedelta
from typing import Any, Optional
from uuid import uuid4

import time_machine
from posthog.test.base import APIBaseTest, QueryMatchingTest
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.api.advanced_activity_logs import ActivityLogSerializer
from posthog.api.my_notifications import MyNotificationsSerializer
from posthog.auth import JwtAuthentication
from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.models import Organization, OrganizationMembership, PersonalAPIKey, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog, Detail, log_activity
from posthog.models.activity_logging.utils import activity_storage
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.session.activity import session_public_id
from posthog.session.keys import hashed_session_key
from posthog.test.authentication_checks import covers_authentication
from posthog.test.insight_queries import default_pageview_query

from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.property_access_control import PropertyAccessLevel
from products.event_definitions.backend.models import PropertyDefinition
from products.exports.backend.models.exported_asset import ExportedAsset
from products.exports.backend.tasks.csv_exporter import add_query_params


def _feature_flag_json_payload(key: str) -> dict:
    return {
        "key": key,
        "name": "",
        "filters": {
            "groups": [{"properties": [], "rollout_percentage": None}],
            "multivariate": None,
        },
        "deleted": False,
        "active": True,
        "created_by": None,
        "ensure_experience_continuity": False,
        "experiment_set": None,
    }


class TestActivityLog(APIBaseTest, QueryMatchingTest):
    def setUp(self) -> None:
        super().setUp()
        self.other_user = User.objects.create_and_join(
            organization=self.organization,
            email="other_user@posthog.com",
            password="",
        )
        self.third_user = User.objects.create_and_join(
            organization=self.organization,
            email="third_user@posthog.com",
            password="",
        )

        # user one has created 10 insights and 2 flags
        # user two has edited them all
        # user three has edited most of them after that
        self._create_and_edit_things()

        self.client.force_login(self.user)

    def tearDown(self):
        super().tearDown()
        self.client.force_login(self.user)

    def _create_insight(
        self,
        data: dict[str, Any],
        team_id: Optional[int] = None,
        expected_status: int = status.HTTP_201_CREATED,
    ) -> tuple[int, dict[str, Any]]:
        if team_id is None:
            team_id = self.team.id

        if "query" not in data:
            data["query"] = default_pageview_query()

        response = self.client.post(f"/api/projects/{team_id}/insights", data=data)
        self.assertEqual(response.status_code, expected_status)

        response_json = response.json()
        return response_json.get("id", None), response_json

    def _create_and_edit_things(self):
        with time_machine.travel("2023-08-17", tick=False) as frozen_time:
            # almost every change below will be more than 5 minutes apart
            created_insights = []
            for _ in range(0, 11):
                frozen_time.shift(timedelta(minutes=6))
                insight_id, _ = self._create_insight({})
                created_insights.append(insight_id)

            frozen_time.shift(timedelta(minutes=6))
            flag_one = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                _feature_flag_json_payload("one"),
            ).json()["id"]

            frozen_time.shift(timedelta(minutes=6))
            flag_two = self.client.post(
                f"/api/projects/{self.team.id}/feature_flags/",
                _feature_flag_json_payload("two"),
            ).json()["id"]

            frozen_time.shift(timedelta(minutes=6))

            notebook_json = self.client.post(
                f"/api/projects/{self.team.id}/notebooks/",
                {"content": "print('hello world')", "name": "notebook"},
            ).json()

            # other user now edits them
            notebook_version = self._edit_them_all(
                created_insights,
                flag_one,
                flag_two,
                notebook_json["short_id"],
                notebook_json["version"],
                self.other_user,
                frozen_time,
            )
            # third user edits them
            self._edit_them_all(
                created_insights,
                flag_one,
                flag_two,
                notebook_json["short_id"],
                notebook_version,
                self.third_user,
                frozen_time,
            )

    def _edit_them_all(
        self,
        created_insights: list[int],
        flag_one: str,
        flag_two: str,
        notebook_short_id: str,
        notebook_version: int,
        the_user: User,
        frozen_time: time_machine.Traveller,
    ) -> int:
        self.client.force_login(the_user)
        for created_insight_id in created_insights[:7]:
            frozen_time.shift(timedelta(minutes=6))
            update_response = self.client.patch(
                f"/api/projects/{self.team.id}/insights/{created_insight_id}",
                {"name": f"{created_insight_id}-insight-changed-by-{the_user.id}"},
            )
            self.assertEqual(update_response.status_code, status.HTTP_200_OK)

            frozen_time.shift(timedelta(minutes=6))
        assert (
            self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_one}",
                {"name": f"one-edited-by-{the_user.id}"},
            ).status_code
            == status.HTTP_200_OK
        )

        frozen_time.shift(timedelta(minutes=6))
        assert (
            self.client.patch(
                f"/api/projects/{self.team.id}/feature_flags/{flag_two}",
                {"name": f"two-edited-by-{the_user.id}"},
            ).status_code
            == status.HTTP_200_OK
        )

        frozen_time.shift(timedelta(minutes=6))
        # notebooks save while you're typing so, we get multiple activities per edit
        for typed_text in [
            "print",
            "print(",
            "print('hello world again')",
            "print('hello world again from ",
            f"print('hello world again from {the_user.id}')",
        ]:
            frozen_time.shift(timedelta(seconds=5))
            assert (
                self.client.patch(
                    f"/api/projects/{self.team.id}/notebooks/{notebook_short_id}",
                    {"content": typed_text, "version": notebook_version},
                ).status_code
                == status.HTTP_200_OK
            )
            notebook_version = notebook_version + 1

        return notebook_version

    def test_can_list_all_activity(self) -> None:
        # Enable org-level activity logs to include org-scoped records
        self.team.receive_org_level_activity_logs = True
        self.team.save()

        res = self.client.get(f"/api/projects/{self.team.id}/activity_log")

        assert res.status_code == status.HTTP_200_OK
        assert len(res.json()["results"]) == 39

    def test_list_query_count_does_not_grow_with_page_size(self) -> None:
        def query_count(page_size: int) -> int:
            with CaptureQueriesContext(connection) as ctx:
                res = self.client.get(f"/api/projects/{self.team.id}/activity_log?page_size={page_size}")
            assert res.status_code == status.HTTP_200_OK
            assert len(res.json()["results"]) == page_size
            return len(ctx)

        query_count(1)
        few = query_count(2)
        many = query_count(8)

        assert few == many, f"listing 8 entries cost {many} queries vs {few} for 2, so something N+1s"

    def test_can_list_all_activity_filtered_by_scope(self) -> None:
        res = self.client.get(f"/api/projects/{self.team.id}/activity_log?scope=FeatureFlag")
        assert res.status_code == status.HTTP_200_OK
        assert len(res.json()["results"]) == 6
        assert [r["scope"] for r in res.json()["results"]] == ["FeatureFlag"] * 6


class TestActivityLogAuditLogsGate(APIBaseTest):
    @parameterized.expand(
        [
            ("activity_log/",),
            ("advanced_activity_logs/",),
            ("advanced_activity_logs/?is_csv_export=1",),
            ("advanced_activity_logs/?schema=ocsf&include_values=true",),
        ]
    )
    def test_legacy_destination_values_are_masked(self, endpoint: str) -> None:
        detail = {
            "name": "Example destination",
            "changes": [
                {
                    "type": "HogFunction",
                    "field": field,
                    "action": "changed",
                    "before": "example-private-before",
                    "after": "example-private-after",
                }
                for field in ("inputs", "mappings", "draft", "encrypted_inputs", "draft_encrypted_inputs", "transpiled")
            ]
            + [
                {"type": "HogFunction", "field": "name", "action": "changed", "before": "Old name", "after": "New name"}
            ],
        }
        entry = ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            user=self.user,
            scope="HogFunction",
            activity="updated",
            item_id="example-function",
            detail=detail,
        )
        flow_entry = ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            user=self.user,
            scope="HogFlow",
            activity="updated",
            item_id="example-flow",
            detail={
                "name": "Example workflow",
                "changes": [
                    {
                        "type": "HogFlow",
                        "field": "actions",
                        "action": "changed",
                        "before": [{"config": {"inputs": {"token": {"value": "example-private-flow"}}}}],
                        "after": [],
                    }
                ],
            },
        )
        response = self.client.get(f"/api/projects/{self.team.id}/{endpoint}")
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.content.decode()
        assert str(entry.id) in body
        assert str(flow_entry.id) in body
        assert "example-private" not in body
        assert "masked" in body
        assert "New name" in body
        entry.refresh_from_db()
        assert entry.detail == detail

    def _log_group_property_changes_with_restricted_plan(self, level: OrganizationMembership.Level) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = level
        self.organization_membership.save()
        plan = PropertyDefinition.objects.create(
            team=self.team, name="plan", type=PropertyDefinition.Type.GROUP, group_type_index=0
        )
        PropertyAccessControl.objects.create(
            team=self.team, property_definition=plan, access_level=PropertyAccessLevel.NONE.value
        )
        for name, before, after in (
            ("plan", "example-plan-before", "example-plan-after"),
            ("industry", "example-industry-before", "example-industry-after"),
        ):
            ActivityLog.objects.create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                user=self.user,
                scope="Group",
                activity="update_property",
                item_id="1",
                detail={
                    "name": name,
                    "changes": [{"type": "Group", "action": "changed", "before": before, "after": after}],
                },
            )
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            user=self.user,
            scope="FeatureFlag",
            activity="updated",
            item_id="2",
            detail={
                "name": "plan",
                "changes": [
                    {
                        "type": "FeatureFlag",
                        "field": "key",
                        "action": "changed",
                        "before": "old-key",
                        "after": "new-key",
                    }
                ],
            },
        )

    @parameterized.expand(
        [
            (f"{endpoint}_{name}", endpoint, level, hidden)
            for endpoint in ("activity_log/", "advanced_activity_logs/", "advanced_activity_logs/?is_csv_export=1")
            for name, level, hidden in (
                ("member", OrganizationMembership.Level.MEMBER, True),
                ("admin", OrganizationMembership.Level.ADMIN, False),
            )
        ]
    )
    def test_group_property_values_follow_property_access_control(
        self, _name: str, endpoint: str, level: OrganizationMembership.Level, hidden: bool
    ) -> None:
        self._log_group_property_changes_with_restricted_plan(level)

        from products.access_control.backend.facade import api as access_control_api

        with patch.object(
            access_control_api,
            "get_restricted_group_property_names_by_type_index",
            wraps=access_control_api.get_restricted_group_property_names_by_type_index,
        ) as load_restrictions:
            response = self.client.get(f"/api/projects/{self.team.id}/{endpoint}")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert load_restrictions.called is hidden
        body = response.content.decode()
        assert ("example-plan-before" in body) is not hidden
        assert ("example-plan-after" in body) is not hidden
        assert "example-industry-before" in body
        assert "example-industry-after" in body
        assert "old-key" in body
        assert "new-key" in body

    @parameterized.expand(
        [
            (f"{filter_kind}_{name}", filter_kind, level, hidden)
            for filter_kind in ("search_text", "exact", "contains")
            for name, level, hidden in (
                ("member", OrganizationMembership.Level.MEMBER, True),
                ("admin", OrganizationMembership.Level.ADMIN, False),
            )
        ]
    )
    def test_value_filters_skip_group_entries_with_hidden_property_values(
        self, _name: str, filter_kind: str, level: OrganizationMembership.Level, hidden: bool
    ) -> None:
        self._log_group_property_changes_with_restricted_plan(level)

        for value, scope, name, expected in (
            ("example-plan-after", "Group", "plan", not hidden),
            ("example-industry-after", "Group", "industry", True),
            ("new-key", "FeatureFlag", "plan", True),
        ):
            query = (
                {"search_text": value}
                if filter_kind == "search_text"
                else {"detail_filters": json.dumps({"changes[].after": {"operation": filter_kind, "value": value}})}
            )
            response = self.client.get(f"/api/projects/{self.team.id}/advanced_activity_logs/", query)

            assert response.status_code == status.HTTP_200_OK, response.content
            matches = {(result["scope"], result["detail"]["name"]) for result in response.json()["results"]}
            assert ((scope, name) in matches) is expected, (value, matches)

    # (label, property name, group type index logged on the entry, whether a member sees its values)
    _GROUP_TYPE_ENTRIES: tuple[tuple[str, str, Optional[int], bool], ...] = (
        ("plan-type-0", "plan", 0, False),
        ("plan-type-1", "plan", 1, True),
        ("plan-without-type", "plan", None, False),
        ("customer-type-1", "customer", 1, False),
        ("customer-type-0", "customer", 0, True),
        ("customer-ssn-type-1", "customer.ssn", 1, False),
        ("customer-tier-type-1", "customer.tier", 1, True),
        ("industry-without-type", "industry", None, True),
    )

    def _log_group_changes_with_rules_per_group_type(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        for restricted_name, restricted_group_type_index in (("plan", 0), ("customer.ssn", 1)):
            PropertyAccessControl.objects.create(
                team=self.team,
                property_definition=PropertyDefinition.objects.create(
                    team=self.team,
                    name=restricted_name,
                    type=PropertyDefinition.Type.GROUP,
                    group_type_index=restricted_group_type_index,
                ),
                access_level=PropertyAccessLevel.NONE.value,
            )
        for label, name, group_type_index, _visible in self._GROUP_TYPE_ENTRIES:
            detail: dict[str, Any] = {
                "name": name,
                "changes": [
                    {
                        "type": "Group",
                        "action": "changed",
                        "before": f"example-{label}-before",
                        "after": f"example-{label}-after",
                    }
                ],
            }
            if group_type_index is not None:
                detail["context"] = {"group_type_index": group_type_index}
            ActivityLog.objects.create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                user=self.user,
                scope="Group",
                activity="update_property",
                item_id=label,
                detail=detail,
            )

    @parameterized.expand(
        [
            ("activity_log", "activity_log/"),
            ("advanced_activity_logs", "advanced_activity_logs/"),
            ("advanced_activity_logs_csv", "advanced_activity_logs/?is_csv_export=1"),
        ]
    )
    def test_group_property_values_match_rules_by_group_type_and_path(self, _name: str, path: str) -> None:
        self._log_group_changes_with_rules_per_group_type()

        response = self.client.get(f"/api/projects/{self.team.id}/{path}")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.content.decode()
        for label, _entry_name, _group_type_index, visible in self._GROUP_TYPE_ENTRIES:
            assert (f"example-{label}-before" in body) is visible, label
            assert (f"example-{label}-after" in body) is visible, label

    def test_value_filters_match_rules_by_group_type_and_path(self) -> None:
        self._log_group_changes_with_rules_per_group_type()

        for label, _name, _group_type_index, visible in self._GROUP_TYPE_ENTRIES:
            response = self.client.get(
                f"/api/projects/{self.team.id}/advanced_activity_logs/", {"search_text": f"example-{label}-after"}
            )

            assert response.status_code == status.HTTP_200_OK, response.content
            assert ({result["item_id"] for result in response.json()["results"]} == {label}) is visible, label

    @parameterized.expand(
        [
            ("activity_log/",),
            ("advanced_activity_logs/",),
            ("advanced_activity_logs/?is_csv_export=1",),
            ("advanced_activity_logs/?schema=ocsf",),
        ]
    )
    def test_only_allowlisted_credential_ids_reach_the_endpoint(self, endpoint: str) -> None:
        for credential_type, credential_id, impersonated_by_id in (
            ("personal_api_key", "example-key-id", None),
            ("service_jwt", "example-internal-audience", 424242),
        ):
            ActivityLog.objects.create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                user=self.user,
                scope="Experiment",
                activity="created",
                credential_type=credential_type,
                credential_id=credential_id,
                impersonated_by_id=impersonated_by_id,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/{endpoint}")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.content.decode()
        assert "personal_api_key" in body
        assert "example-key-id" in body
        assert "example-internal-audience" not in body
        assert "impersonated_by_id" not in body
        assert "424242" not in body

    @parameterized.expand([("activity_log",), ("advanced_activity_logs",)])
    def test_endpoint_blocked_on_cloud_without_audit_logs_feature(self, endpoint: str) -> None:
        self.organization.available_product_features = []
        self.organization.save()

        with self.is_cloud(True):
            res = self.client.get(f"/api/projects/{self.team.id}/{endpoint}/")

        assert res.status_code == status.HTTP_402_PAYMENT_REQUIRED

    @parameterized.expand([("activity_log",), ("advanced_activity_logs",)])
    def test_endpoint_allowed_on_cloud_with_audit_logs_feature(self, endpoint: str) -> None:
        self.organization.available_product_features = [{"key": AvailableFeature.AUDIT_LOGS, "name": "Activity logs"}]
        self.organization.save()

        with self.is_cloud(True):
            res = self.client.get(f"/api/projects/{self.team.id}/{endpoint}/")

        assert res.status_code == status.HTTP_200_OK

    @parameterized.expand([("activity_log",), ("advanced_activity_logs",)])
    def test_endpoint_allowed_on_self_hosted_without_audit_logs_feature(self, endpoint: str) -> None:
        self.organization.available_product_features = []
        self.organization.save()

        with self.is_cloud(False):
            res = self.client.get(f"/api/projects/{self.team.id}/{endpoint}/")

        assert res.status_code == status.HTTP_200_OK

    @parameterized.expand([("activity_log",), ("advanced_activity_logs",)])
    def test_endpoint_allowed_for_impersonator_without_audit_logs_feature(self, endpoint: str) -> None:
        self.organization.available_product_features = []
        self.organization.save()

        with self.is_cloud(True), patch("posthog.permissions.is_impersonated_session", return_value=True):
            res = self.client.get(f"/api/projects/{self.team.id}/{endpoint}/")

        assert res.status_code == status.HTTP_200_OK


class TestOrganizationAdvancedActivityLogsViewSet(APIBaseTest):
    """Tests for the org-scoped activity logs viewset at /api/organizations/<id>/advanced_activity_logs/."""

    def setUp(self) -> None:
        super().setUp()
        self.user.is_staff = False
        self.user.save()
        # Promote the seeded user to admin for the happy-path tests; downgrade per-test as needed.
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.ADMIN
        )
        # Audit logs feature must be unlocked for the org so the cloud paywall doesn't pre-empt the
        # access-control checks under test.
        self.organization.available_product_features = [{"key": AvailableFeature.AUDIT_LOGS, "name": "Activity logs"}]
        self.organization.save()

        self.other_team_in_org = Team.objects.create(organization=self.organization, name="Other team in org")

        self.outside_organization = Organization.objects.create(name="Outside org")
        self.outside_team = Team.objects.create(organization=self.outside_organization, name="Outside team")

        self._seed_activity_rows()

    def _seed_activity_rows(self) -> None:
        # Project-scoped row in primary team (both team_id and organization_id populated)
        log_activity(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=self.user,
            was_impersonated=False,
            item_id="flag-1",
            scope="FeatureFlag",
            activity="created",
            detail=Detail(name="seed"),
            force_save=True,
        )
        # Project-scoped row in the second team of the same org
        log_activity(
            organization_id=self.organization.id,
            team_id=self.other_team_in_org.id,
            user=self.user,
            was_impersonated=False,
            item_id="insight-1",
            scope="Insight",
            activity="created",
            detail=Detail(name="seed"),
            force_save=True,
        )
        # Org-scoped row (team_id is null)
        log_activity(
            organization_id=self.organization.id,
            team_id=None,
            user=self.user,
            was_impersonated=False,
            item_id=str(uuid4()),
            scope="Organization",
            activity="updated",
            detail=Detail(name="seed"),
            force_save=True,
        )
        # Row in a completely different organization — must NOT be visible
        log_activity(
            organization_id=self.outside_organization.id,
            team_id=self.outside_team.id,
            user=self.user,
            was_impersonated=False,
            item_id="flag-outside",
            scope="FeatureFlag",
            activity="created",
            detail=Detail(name="seed"),
            force_save=True,
        )

    def _list(self, **query) -> Any:
        url = f"/api/organizations/{self.organization.id}/advanced_activity_logs/"
        return self.client.get(url, data=query)

    def test_admin_sees_all_org_rows(self) -> None:
        # Spot-check that the endpoint returns org-wide content (not just an empty 200)
        # when the requester is allowed in. Permission gating itself is covered below.
        res = self._list()

        assert res.status_code == status.HTTP_200_OK
        results = res.json()["results"]
        item_ids = {row["item_id"] for row in results}
        assert "flag-1" in item_ids
        assert "insight-1" in item_ids
        # Org-scoped row appears
        assert any(row["scope"] == "Organization" for row in results)
        # Cross-org row does NOT appear
        assert "flag-outside" not in item_ids

    @parameterized.expand(
        [
            ("project_activity_log", "projects", "activity_log"),
            ("project_advanced_activity_logs", "projects", "advanced_activity_logs"),
            ("organization_advanced_activity_logs", "organizations", "advanced_activity_logs"),
        ]
    )
    def test_legacy_loop_rows_are_hidden(self, _name: str, parent: str, endpoint: str) -> None:
        log_activity(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=self.user,
            was_impersonated=False,
            item_id="loop-1",
            scope="Loop",
            activity="updated",
            detail=Detail(name="seed"),
            force_save=True,
        )
        parent_id = self.team.id if parent == "projects" else self.organization.id

        res = self.client.get(f"/api/{parent}/{parent_id}/{endpoint}/")

        assert res.status_code == status.HTTP_200_OK
        item_ids = {row["item_id"] for row in res.json()["results"]}
        assert "flag-1" in item_ids
        assert "loop-1" not in item_ids

    def test_invalid_filter_is_rejected(self) -> None:
        # Wiring guard: the viewset must run AdvancedActivityLogFiltersSerializer on the query params.
        # The exhaustive filter-shape matrix is unit-tested without a DB in
        # TestAdvancedActivityLogFiltersSerializerValidation (advanced_activity_logs/test_filters.py).
        res = self._list(ip_addresses="not-an-ip")
        assert res.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("owner", OrganizationMembership.Level.OWNER, status.HTTP_200_OK),
            ("admin", OrganizationMembership.Level.ADMIN, status.HTTP_200_OK),
            ("member", OrganizationMembership.Level.MEMBER, status.HTTP_403_FORBIDDEN),
            ("non_member", None, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_access_control_by_membership_level(self, _name: str, level: Optional[int], expected_status: int) -> None:
        if level is None:
            outsider = User.objects.create_and_join(
                organization=self.outside_organization, email="outsider@example.com", password=""
            )
            self.client.force_login(outsider)
        else:
            OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(level=level)

        res = self._list()

        assert res.status_code == expected_status

    def test_team_ids_filter_narrows_to_selected_projects(self) -> None:
        res = self._list(team_ids=self.team.id)

        assert res.status_code == status.HTTP_200_OK
        item_ids = {row["item_id"] for row in res.json()["results"]}
        assert item_ids == {"flag-1"}

    def test_audit_logs_feature_required_on_cloud(self) -> None:
        self.organization.available_product_features = []
        self.organization.save()

        with self.is_cloud(True):
            res = self._list()

        assert res.status_code == status.HTTP_402_PAYMENT_REQUIRED

    def test_export_endpoint_is_disabled_on_organization_route(self) -> None:
        url = f"/api/organizations/{self.organization.id}/advanced_activity_logs/export/"
        res = self.client.post(url, data={"format": "csv"}, format="json")

        assert res.status_code == status.HTTP_400_BAD_REQUEST


class TestOrganizationAdvancedActivityLogsAvailableFilters(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        OrganizationMembership.objects.filter(user=self.user, organization=self.organization).update(
            level=OrganizationMembership.Level.ADMIN
        )
        self.organization.available_product_features = [{"key": AvailableFeature.AUDIT_LOGS, "name": "Activity logs"}]
        self.organization.save()

        self.other_team = Team.objects.create(organization=self.organization, name="Other team")
        log_activity(
            organization_id=self.organization.id,
            team_id=self.team.id,
            user=self.user,
            was_impersonated=False,
            item_id="flag-1",
            scope="FeatureFlag",
            activity="created",
            detail=Detail(name="seed"),
            force_save=True,
        )
        log_activity(
            organization_id=self.organization.id,
            team_id=self.other_team.id,
            user=self.user,
            was_impersonated=False,
            item_id="insight-1",
            scope="Insight",
            activity="updated",
            detail=Detail(name="seed"),
            force_save=True,
        )

    def test_available_filters_returns_org_wide_static_filters(self) -> None:
        # Small-org branch (live computation path) — covered by default in tests.
        url = f"/api/organizations/{self.organization.id}/advanced_activity_logs/available_filters/"
        res = self.client.get(url)

        assert res.status_code == status.HTTP_200_OK
        body = res.json()
        scopes = {entry["value"] for entry in body["static_filters"]["scopes"]}
        # Both project-level scopes appear because the queryset is org-wide
        assert {"FeatureFlag", "Insight"}.issubset(scopes)
        activities = {entry["value"] for entry in body["static_filters"]["activities"]}
        assert {"created", "updated"}.issubset(activities)


class TestActivityLogBearerAuthAttribution(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    def _create_experiment_and_get_activity(
        self, auth_header: str | None, flag_key: str, extra_headers: dict[str, str] | None = None
    ) -> ActivityLog:
        headers = dict(extra_headers or {})
        if auth_header:
            headers["authorization"] = auth_header
        response = self.client.post(
            f"/api/projects/{self.team.id}/experiments/",
            {"name": "Bearer auth experiment", "feature_flag_key": flag_key},
            headers=headers,
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return ActivityLog.objects.get(scope="Experiment", activity="created", item_id=str(response.json()["id"]))

    def _create_personal_api_key(self) -> tuple[str, PersonalAPIKey]:
        value = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="Test", user=self.user, secure_value=hash_key_value(value), scopes=["*"]
        )
        return value, key

    def test_personal_api_key_write_is_attributed_to_key_owner(self) -> None:
        value, key = self._create_personal_api_key()

        log = self._create_experiment_and_get_activity(f"Bearer {value}", "pat-attribution-flag")

        assert log.is_system is False
        assert log.user == self.user
        assert (log.credential_type, log.credential_id, log.impersonated_by_id) == ("personal_api_key", key.id, None)

    def test_session_write_records_the_session_public_id(self) -> None:
        self.client.force_login(self.user)

        log = self._create_experiment_and_get_activity(None, "session-attribution-flag")

        session_key = self.client.session.session_key
        assert session_key is not None
        assert log.user == self.user
        assert (log.credential_type, log.credential_id) == (
            "session",
            str(session_public_id(hashed_session_key(session_key))),
        )
        assert activity_storage.get_credential() is None

    @parameterized.expand([("personal_api_key",), ("oauth",)])
    def test_bearer_credential_replaces_the_session_credential(self, credential_type: str) -> None:
        self.client.force_login(self.user)
        if credential_type == "personal_api_key":
            value, key = self._create_personal_api_key()
            auth_header, expected_id = f"Bearer {value}", key.id
        else:
            token = self._create_oauth_token()
            auth_header, expected_id = f"Bearer {token.token}", str(token.application_id)

        log = self._create_experiment_and_get_activity(
            auth_header,
            f"{credential_type}-over-session-flag",
            extra_headers={"x-posthog-client": "session"},
        )

        assert (log.credential_type, log.credential_id) == (credential_type, expected_id)
        assert log.client == "session"

    def test_login_records_the_session_it_creates(self) -> None:
        self.user.is_email_verified = True
        self.user.save()

        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        assert response.status_code == status.HTTP_200_OK, response.json()

        log = ActivityLog.objects.get(scope="User", activity="logged_in", item_id=str(self.user.id))
        session_key = self.client.session.session_key
        assert session_key is not None
        assert (log.credential_type, log.credential_id) == (
            "session",
            str(session_public_id(hashed_session_key(session_key))),
        )

    @covers_authentication(JwtAuthentication)
    def test_internal_jwt_write_is_attributed_to_the_token_user(self) -> None:
        token = encode_jwt({"id": self.user.id}, timedelta(minutes=15), PosthogJwtAudience.IMPERSONATED_USER)

        log = self._create_experiment_and_get_activity(f"Bearer {token}", "internal-jwt-attribution-flag")

        assert log.is_system is False
        assert log.user == self.user
        assert (log.credential_type, log.credential_id) == ("internal_jwt", None)

    def _create_oauth_token(self, impersonated_by: User | None = None) -> OAuthAccessToken:
        application = OAuthApplication.objects.create(
            name="Test OAuth App",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        return OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_activity_attribution_token",
            expires=timezone.now() + timedelta(hours=1),
            scope="experiment:write feature_flag:write",
            impersonated_by=impersonated_by,
        )

    def test_oauth_token_write_is_attributed_to_token_user(self) -> None:
        token = self._create_oauth_token()

        log = self._create_experiment_and_get_activity(f"Bearer {token.token}", "oauth-attribution-flag")

        assert log.is_system is False
        assert log.user == self.user
        assert log.was_impersonated is False
        assert (log.credential_type, log.credential_id, log.impersonated_by_id) == (
            "oauth",
            str(token.application_id),
            None,
        )

    def test_impersonation_minted_oauth_token_write_is_marked_impersonated(self) -> None:
        staff_user = User.objects.create_and_join(self.organization, "staff@posthog.com", None)
        token = self._create_oauth_token(impersonated_by=staff_user)

        log = self._create_experiment_and_get_activity(f"Bearer {token.token}", "oauth-impersonation-flag")

        assert log.user == self.user
        assert log.was_impersonated is True
        assert log.impersonated_by_id == staff_user.id

    @patch("posthog.api.advanced_activity_logs.viewset.exporter.export_asset.delay")
    def test_activity_log_export_preserves_oauth_authorization(self, _mock_exporter_task) -> None:
        token = self._create_oauth_token()
        token.scope = "activity_log:read"
        token.save(update_fields=["scope"])

        response = self.client.post(
            f"/api/projects/{self.team.id}/advanced_activity_logs/export/",
            {"format": "csv"},
            headers={"authorization": f"Bearer {token.token}"},
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        exported_asset = ExportedAsset.objects.get(id=response.json()["id"])
        assert exported_asset.source_authentication == ExportedAsset.SourceAuthentication.OAUTH_ACCESS_TOKEN
        assert exported_asset.source_credential_id == str(token.id)


class TestAdvancedActivityLogExportPath(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.other_user = User.objects.create_and_join(self.organization, "other@example.com", None)
        for item_id, user, activity in (
            ("flag-created", self.user, "created"),
            ("flag-updated", self.other_user, "updated"),
            ("flag-deleted", None, "deleted"),
        ):
            log_activity(
                organization_id=self.organization.id,
                team_id=self.team.id,
                user=user,
                was_impersonated=False,
                item_id=item_id,
                scope="FeatureFlag",
                activity=activity,
                detail=Detail(name=item_id),
                force_save=True,
            )

    @parameterized.expand(
        [
            ("multiple_users", "users", lambda self: [str(self.user.uuid), str(self.other_user.uuid)]),
            ("multiple_activities", "activities", lambda _self: ["created", "updated"]),
            ("explicit_false", "is_system", lambda _self: False),
        ]
    )
    @patch("posthog.api.advanced_activity_logs.viewset.exporter.export_asset.delay")
    def test_export_path_keeps_every_filter_value(
        self, _name: str, filter_key: str, value: Any, _mock_exporter_task: Any
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/advanced_activity_logs/export/",
            {"format": "csv", "filters": {filter_key: value(self)}},
            format="json",
        )
        assert response.status_code == status.HTTP_202_ACCEPTED
        exported_asset = ExportedAsset.objects.get(id=response.json()["id"])
        assert exported_asset.export_context is not None
        export_path = exported_asset.export_context["path"]

        # The exporter rewrites the stored path and replays it against the list endpoint, so a
        # filter must survive both the stored encoding and that rewrite.
        replay = self.client.get(add_query_params(export_path, {"limit": "100", "is_csv_export": "1"}))

        assert replay.status_code == status.HTTP_200_OK
        assert {row["item_id"] for row in replay.json()["results"]} == {"flag-created", "flag-updated"}


class TestActivityLogSerializerFields(SimpleTestCase):
    def test_credential_fields_are_not_serialized_in_notifications(self) -> None:
        log = ActivityLog(
            scope="Experiment",
            activity="created",
            credential_type="personal_api_key",
            credential_id="key-id",
            impersonated_by_id=1,
        )

        data = MyNotificationsSerializer(log).data

        assert {"credential_type", "credential_id", "impersonated_by_id"}.isdisjoint(data)

    @parameterized.expand(
        [
            ("session", "session", "session-public-id", False, None, "session-public-id"),
            ("personal_api_key", "personal_api_key", "key-id", False, None, "key-id"),
            ("project_secret_key", "project_secret_key", "key-id", False, None, "key-id"),
            ("oauth_hides_the_application", "oauth", "application-id", False, None, None),
            ("service_jwt_hides_the_audience", "service_jwt", "internal-service", False, None, None),
            ("impersonated_session_hides_the_staff_session", "session", "session-public-id", True, 1, None),
        ]
    )
    def test_advanced_serializer_shows_credential_id_only_for_allowlisted_types(
        self,
        _name: str,
        credential_type: str,
        credential_id: str,
        was_impersonated: bool,
        impersonated_by_id: Optional[int],
        expected_credential_id: Optional[str],
    ) -> None:
        log = ActivityLog(
            scope="Experiment",
            activity="created",
            was_impersonated=was_impersonated,
            credential_type=credential_type,
            credential_id=credential_id,
            impersonated_by_id=impersonated_by_id,
        )

        data = ActivityLogSerializer(log).data

        assert (data["credential_type"], data["credential_id"]) == (credential_type, expected_credential_id)
        assert "impersonated_by_id" not in data
