from typing import Any, cast

from posthog.test.base import APIBaseTest

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, Team, UserHomeSettings
from posthog.test.id_jag import id_jag_access_token

from products.access_control.backend.facade.testing import create_access_control


class TestUserHomeSettingsAPI(APIBaseTest):
    @parameterized.expand(
        [
            ("current_project_in_token_organization", False, status.HTTP_200_OK),
            ("current_project_in_other_organization", True, status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_id_jag_token_reaches_only_its_organizations_current_project(
        self, _name: str, current_project_elsewhere: bool, expected_status: int
    ) -> None:
        token = id_jag_access_token(self.user, self.organization, "user:read")
        if current_project_elsewhere:
            _, _, other_team = Organization.objects.bootstrap(self.user)
            self.user.current_team = other_team
            self.user.save()
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.client.get("/api/user_home_settings/@me/")

        self.assertEqual(response.status_code, expected_status, response.content)

    def test_retrieve_empty_settings(self):
        response = self.client.get("/api/user_home_settings/@me/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "tabs": [],
                "homepage": None,
                "primary_dashboard": None,
                "primary_dashboard_is_personal": False,
            },
        )

    @parameterized.expand(
        [
            ("a dashboard in this project", "own", None, status.HTTP_200_OK, True),
            ("no dashboard", None, None, status.HTTP_200_OK, True),
            ("a dashboard in another project", "other", None, status.HTTP_400_BAD_REQUEST, False),
            ("a dashboard in a project the user is denied", "own", "deny", status.HTTP_400_BAD_REQUEST, False),
            ("a dashboard deleted after the pick", "own", "delete", status.HTTP_200_OK, False),
        ]
    )
    def test_choosing_a_primary_dashboard_changes_only_the_users_today_page(
        self, _name: str, pick: str | None, then: str | None, expected_status: int, pick_kept: bool
    ) -> None:
        def create_dashboard(team: Team, name: str) -> int:
            response = self.client.post(f"/api/projects/{team.id}/dashboards/", {"name": name}, format="json")
            return response.json()["id"]

        project_dashboard_id = create_dashboard(self.team, "Project")
        self.team.primary_dashboard_id = project_dashboard_id
        self.team.save()
        other_team = Team.objects.create(organization=self.organization, name="Other")
        dashboard_id = {
            "own": create_dashboard(self.team, "Mine"),
            "other": create_dashboard(other_team, "Elsewhere"),
            None: None,
        }[pick]
        if then == "deny":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save()
            create_access_control(
                team_id=self.team.id, resource="project", resource_id=str(self.team.id), access_level="none"
            )

        response = self.client.patch("/api/user_home_settings/@me/", {"primary_dashboard": dashboard_id}, format="json")
        if then == "delete":
            self.client.patch(f"/api/projects/{self.team.id}/dashboards/{dashboard_id}/", {"deleted": True})

        self.assertEqual(response.status_code, expected_status, response.content)
        self.team.refresh_from_db()
        self.assertEqual(self.team.primary_dashboard_id, project_dashboard_id)
        retrieved = self.client.get("/api/user_home_settings/@me/").json()
        self.assertEqual(
            (retrieved["primary_dashboard"], retrieved["primary_dashboard_is_personal"]),
            (dashboard_id, True) if pick_kept else (None, False),
        )

    def test_update_tabs_and_homepage(self):
        payload = {
            "tabs": [
                {
                    "id": "tab-1",
                    "pathname": "/a",
                    "search": "?q=1",
                    "hash": "#section",
                    "title": "Tab A",
                    "iconType": "blank",
                    "active": True,
                }
            ],
            "homepage": {
                "id": "home-1",
                "pathname": "/home",
                "search": "",
                "hash": "",
                "title": "Homepage",
                "iconType": "blank",
                "active": False,
            },
        }

        response = self.client.patch(
            "/api/user_home_settings/@me/",
            payload,
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        tabs_payload = cast(list[dict[str, Any]], payload["tabs"])
        expected_tab = {k: v for k, v in tabs_payload[0].items() if k != "active"}
        expected_tab["pinned"] = True
        homepage_payload = cast(dict[str, Any], payload["homepage"])
        expected_homepage = {k: v for k, v in homepage_payload.items() if k != "active"}
        expected_homepage["pinned"] = True

        self.assertEqual(
            response.json(),
            {
                "tabs": [expected_tab],
                "homepage": expected_homepage,
                "primary_dashboard": None,
                "primary_dashboard_is_personal": False,
            },
        )

        stored = UserHomeSettings.objects.get(user=self.user, team=self.team)
        self.assertEqual(len(stored.tabs), 1)
        stored_tab = cast(dict[str, Any], stored.tabs[0])
        self.assertEqual(stored_tab["id"], "tab-1")
        self.assertEqual(stored_tab["pinned"], True)
        self.assertNotIn("active", stored_tab)
        self.assertIsNotNone(stored.homepage)
        homepage = cast(dict[str, Any], stored.homepage)
        self.assertEqual(homepage["id"], "home-1")
        self.assertEqual(homepage["pinned"], True)

        self.assertFalse(UserHomeSettings.objects.filter(user=None, team=self.team).exists())

    def test_homepage_can_be_cleared(self):
        instance = UserHomeSettings.objects.create(
            user=self.user,
            team=self.team,
            tabs=[{"id": "tab-1", "pathname": "/a", "search": "", "hash": "", "title": "Tab A", "pinned": True}],
            homepage={"id": "tab-1", "pathname": "/a", "search": "", "hash": "", "title": "Tab A", "pinned": True},
        )

        response = self.client.patch(
            "/api/user_home_settings/@me/",
            {"homepage": None},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        instance.refresh_from_db()
        self.assertIsNone(instance.homepage)
