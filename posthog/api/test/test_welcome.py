from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import Organization, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.organization_invite import OrganizationInvite

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard


class TestWelcomeEndpoint(APIBaseTest):
    def setUp(self):
        cache.clear()
        super().setUp()

    def test_returns_current_organization_name(self):
        response = self.client.get("/api/organizations/@current/welcome/current/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["organization_name"], self.organization.name)
        self.assertIn("team_members", data)
        self.assertIn("recent_activity", data)
        self.assertIn("popular_dashboards", data)
        self.assertIn("products_in_use", data)
        self.assertIn("suggested_next_steps", data)

    def test_empty_org_renders_empty_cards(self):
        response = self.client.get("/api/organizations/@current/welcome/current/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["team_members"], [])
        self.assertEqual(data["recent_activity"], [])
        self.assertEqual(data["popular_dashboards"], [])
        # Always falls back to at least one suggested step.
        self.assertGreaterEqual(len(data["suggested_next_steps"]), 1)

    @parameterized.expand(
        [
            ("different_first_name", "Founder", "", "Alex", "", "Founder"),
            ("no_first_name_uses_email_local_part", "", "", "Alex", "", "founder"),
            ("same_first_name_uses_full_name", "Alex", "Lee", "alex", "Kim", "Alex Lee"),
            ("same_full_name_uses_email", "Alex", "Lee", "Alex", "Lee", "founder@example.com"),
            ("same_first_name_no_last_name_uses_email", "Alex", "", "Alex", "", "founder@example.com"),
        ]
    )
    def test_inviter_returned_from_invited_by_on_membership(
        self, _name, inviter_first, inviter_last, invitee_first, invitee_last, expected_name
    ):
        founder = User.objects.create_and_join(
            self.organization, "founder@example.com", None, inviter_first, last_name=inviter_last
        )
        self.user.first_name = invitee_first
        self.user.last_name = invitee_last
        self.user.save(update_fields=["first_name", "last_name"])
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.invited_by = founder
        membership.save(update_fields=["invited_by"])

        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        self.assertEqual(data["inviter"], {"name": expected_name, "email": founder.email})

    def test_inviter_falls_back_to_lingering_invite_row(self):
        """Fallback for pre-1102 memberships or legacy paths that didn't populate invited_by."""
        founder = User.objects.create_and_join(self.organization, "founder@example.com", None, "Founder")
        OrganizationInvite.objects.create(
            organization=self.organization,
            target_email=self.user.email,
            created_by=founder,
        )
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        self.assertIsNotNone(data["inviter"])
        self.assertEqual(data["inviter"]["email"], founder.email)

    def test_returns_teammates_excluding_self(self):
        other = User.objects.create_and_join(self.organization, "teammate@example.com", None, "Teammate")
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        emails = [m["email"] for m in data["team_members"]]
        self.assertIn(other.email, emails)
        self.assertNotIn(self.user.email, emails)

    def test_team_members_respect_member_list_visibility(self):
        project_mate = User.objects.create_and_join(self.organization, "mate@example.com", None, "Mate")
        User.objects.create_and_join(self.organization, "hidden@example.com", None, "Hidden")
        # Private project: default "none" with explicit grants for the requester and one project mate
        AccessControl.objects.create(
            team=self.team, resource="project", resource_id=str(self.team.id), access_level="none"
        )
        for membership in (
            self.organization_membership,
            project_mate.organization_memberships.get(organization=self.organization),
        ):
            AccessControl.objects.create(
                team=self.team,
                resource="project",
                resource_id=str(self.team.id),
                organization_member=membership,
                access_level="member",
            )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.members_can_see_org_members = False
        self.organization.save()

        response = self.client.get("/api/organizations/@current/welcome/current/")
        emails = [m["email"] for m in response.json()["team_members"]]
        self.assertEqual(emails, [project_mate.email])

    def test_members_never_logged_in_show_never_status(self):
        User.objects.create_and_join(self.organization, "never@example.com", None, "Never")
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        never_member = next((m for m in data["team_members"] if m["email"] == "never@example.com"), None)
        assert never_member is not None
        self.assertEqual(never_member["last_active"], "never")

    def test_recent_activity_dedupes_by_item(self):
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="Insight",
            activity="updated",
            item_id="123",
            detail={"name": "My insight"},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="Insight",
            activity="updated",
            item_id="123",
            detail={"name": "My insight"},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        self.assertEqual(len(data["recent_activity"]), 1)
        self.assertEqual(data["recent_activity"][0]["entity_name"], "My insight")

    def test_recent_activity_keeps_only_dashboards_the_viewer_can_open(self):
        visible = Dashboard.objects.create(team=self.team, name="Visible")
        blocked = Dashboard.objects.create(team=self.team, name="Blocked")
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(blocked.id), access_level="none"
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        rows = [
            (str(visible.id), {"name": "Visible"}),
            (str(blocked.id), {"name": "Blocked"}),
            ("b-1", {"name": "Board", "type": "dashboard_v2"}),
        ]
        for item_id, detail in rows:
            ActivityLog.objects.create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                scope="Dashboard",
                activity="updated",
                item_id=item_id,
                detail=detail,
                user=self.user,
                is_system=False,
                was_impersonated=False,
            )
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        response = self.client.get("/api/organizations/@current/welcome/current/")
        activity = response.json()["recent_activity"]
        self.assertEqual([a["entity_name"] for a in activity], ["Visible"])
        self.assertNotIn("_dashboard", activity[0])

    def test_recent_activity_keeps_only_flags_the_viewer_can_read(self):
        flag_ids = {
            key: str(
                self.client.post(
                    f"/api/projects/{self.team.id}/feature_flags/",
                    {"key": key, "filters": {"groups": [{"properties": [], "rollout_percentage": 100}]}},
                    format="json",
                ).json()["id"]
            )
            for key in ("visible", "blocked")
        }
        ActivityLog.objects.filter(team_id=self.team.id, scope="FeatureFlag").delete()
        AccessControl.objects.create(
            team=self.team, resource="feature_flag", resource_id=flag_ids["blocked"], access_level="none"
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        for key, flag_id in flag_ids.items():
            ActivityLog.objects.create(
                team_id=self.team.id,
                organization_id=self.organization.id,
                scope="FeatureFlag",
                activity="updated",
                item_id=flag_id,
                detail={"name": key},
                user=self.user,
                is_system=False,
                was_impersonated=False,
            )
        self.client.get("/api/organizations/@current/welcome/current/")

        member = User.objects.create_and_join(self.organization, "member@example.com", None, "Member")
        self.client.force_login(member)
        activity = self.client.get("/api/organizations/@current/welcome/current/").json()["recent_activity"]
        self.assertEqual([a["entity_name"] for a in activity], ["visible"])
        self.assertNotIn("_feature_flag", activity[0])

    def test_recent_activity_insight_url_uses_short_id(self):
        dashboard = Dashboard.objects.create(team=self.team, name="My dashboard")
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="Insight",
            activity="created",
            item_id="1001",
            detail={"name": "My insight", "short_id": "AaVQ8Ijw"},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="Insight",
            activity="created",
            item_id="123",
            detail={"name": "Legacy insight"},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="Dashboard",
            activity="created",
            item_id=str(dashboard.id),
            detail={"name": "My dashboard"},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        urls_by_name = {item["entity_name"]: item["entity_url"] for item in data["recent_activity"]}
        self.assertEqual(urls_by_name["My insight"], f"/project/{self.team.id}/insights/AaVQ8Ijw")
        self.assertIsNone(urls_by_name["Legacy insight"])
        self.assertEqual(urls_by_name["My dashboard"], f"/project/{self.team.id}/dashboard/{dashboard.id}")

    def test_recent_activity_truncates_long_entity_names(self):
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="Insight",
            activity="created",
            item_id="42",
            detail={"name": "x" * 5000},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        self.assertEqual(len(data["recent_activity"][0]["entity_name"]), 200)

    @parameterized.expand([("foreign_team",), ("private_project",)])
    def test_recent_activity_excludes_foreign_team_rows(self, source: str):
        """Rows from teams the user can't access (or teams outside this org) must not leak."""
        if source == "private_project":
            private_team = Team.objects.create(organization=self.organization, name="Private")
            AccessControl.objects.create(
                team=private_team, resource="project", resource_id=str(private_team.id), access_level="none"
            )
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            team_id = private_team.id
        else:
            # Use a team id that doesn't belong to this org — we don't need a real Team row, the endpoint
            # only filters by team_id membership in the current org's team set.
            team_id = 9_999_999
        ActivityLog.objects.create(
            team_id=team_id,
            scope="Insight",
            activity="created",
            item_id="42",
            detail={"name": "Cross-org leak"},
            user=self.user,
            is_system=False,
            was_impersonated=False,
        )
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        entity_names = [item["entity_name"] for item in data["recent_activity"]]
        self.assertNotIn("Cross-org leak", entity_names)

    def test_popular_dashboards(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Top dashboard")
        dashboard.last_accessed_at = timezone.now()
        dashboard.save()
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        self.assertEqual(len(data["popular_dashboards"]), 1)
        self.assertEqual(data["popular_dashboards"][0]["name"], "Top dashboard")

    def test_popular_dashboards_hide_a_blocked_dashboard_after_an_admin_fills_the_cache(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Restricted", last_accessed_at=timezone.now())
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(dashboard.id), access_level="none"
        )
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        admin_view = self.client.get("/api/organizations/@current/welcome/current/").json()
        self.assertEqual([d["name"] for d in admin_view["popular_dashboards"]], ["Restricted"])

        member = User.objects.create_and_join(self.organization, "member@example.com", None, "Member")
        self.client.force_login(member)
        member_view = self.client.get("/api/organizations/@current/welcome/current/").json()
        self.assertEqual(member_view["popular_dashboards"], [])

    def test_recent_activity_drops_a_cached_dashboard_entry_without_its_reference(self):
        with patch(
            "posthog.api.welcome._get_recent_activity",
            return_value=[
                {
                    "type": "Dashboard.updated",
                    "actor_name": "A",
                    "entity_name": "Old",
                    "entity_url": None,
                    "timestamp": "2026-12-01T00:00:00+00:00",
                },
                {
                    "type": "FeatureFlag.updated",
                    "actor_name": "A",
                    "entity_name": "Old flag",
                    "entity_url": None,
                    "timestamp": "2026-12-01T00:00:00+00:00",
                },
                {
                    "type": "Insight.updated",
                    "actor_name": "A",
                    "entity_name": "Kept",
                    "entity_url": None,
                    "timestamp": "2026-12-01T00:00:00+00:00",
                },
            ],
        ):
            response = self.client.get("/api/organizations/@current/welcome/current/")
        self.assertEqual([a["entity_name"] for a in response.json()["recent_activity"]], ["Kept"])

    def test_products_in_use_from_ingested_events(self):
        self.team.ingested_event = True
        self.team.save()
        response = self.client.get("/api/organizations/@current/welcome/current/")
        data = response.json()
        self.assertIn("product_analytics", data["products_in_use"])

    def test_is_organization_first_user_true_for_direct_signup(self):
        """Users who created the org (no inviter on their membership) are first users."""
        org = Organization.objects.create(name="Org-direct-signup")
        member = User.objects.create_and_join(org, "creator@example.com", "password")
        member.current_organization = org
        member.save()
        self.client.force_login(member)
        response = self.client.get("/api/users/@me/")
        self.assertTrue(response.json()["is_organization_first_user"])

    def test_is_organization_first_user_false_for_invitee(self):
        """Users whose membership has an invited_by FK (invite acceptance) are not first users."""
        org = Organization.objects.create(name="Org-invitee")
        creator = User.objects.create_and_join(org, "creator-invitee@example.com", "password")
        invitee = User.objects.create_and_join(org, "invitee@example.com", "password")
        # Simulate that this user arrived via OrganizationInvite.use() — i.e. invited_by is populated.
        OrganizationMembership.objects.filter(organization=org, user=invitee).update(invited_by=creator)
        invitee.current_organization = org
        invitee.save()
        self.client.force_login(invitee)
        response = self.client.get("/api/users/@me/")
        self.assertFalse(response.json()["is_organization_first_user"])

    def test_unauthenticated_cannot_access_welcome(self):
        self.client.logout()
        response = self.client.get("/api/organizations/@current/welcome/current/")
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))
