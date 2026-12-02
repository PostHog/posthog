from typing import Any

from posthog.test.base import APIBaseTest

from parameterized import parameterized
from rest_framework import status

from posthog.models import OrganizationMembership, User

from products.access_control.backend.models.role import Role, RoleMembership


def board(*tile_titles: str) -> dict[str, Any]:
    return {
        "version": 2,
        "title": "Template",
        "tabs": [
            {
                "id": "overview",
                "title": "Overview",
                "tiles": [
                    {
                        "id": f"tile-{index}",
                        "place": {"x": 0, "y": index * 8, "w": 24, "h": 8},
                        "panel": {"type": "markdown", "title": title, "config": {"text": ""}},
                    }
                    for index, title in enumerate(tile_titles)
                ],
            }
        ],
    }


class TestAccountViewTemplates(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.endpoint = f"/api/projects/{self.team.id}/account_view_templates/"
        self.views_endpoint = f"/api/projects/{self.team.id}/account_views/"
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.member = User.objects.create_and_join(
            self.organization, "member@example.com", "testtest", level=OrganizationMembership.Level.MEMBER
        )
        self.member_role = Role.objects.create(name="Customer success", organization=self.organization)
        self.other_role = Role.objects.create(name="Billing", organization=self.organization)
        RoleMembership.objects.create(role=self.member_role, user=self.member)

    def _create(self, name: str, role: Role | None) -> dict:
        response = self.client.post(
            self.endpoint,
            {
                "name": name,
                "engine": "dashboards-v2",
                "content": board("Notes"),
                "role_id": str(role.id) if role else None,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        return response.json()

    def test_member_sees_project_wide_and_own_role_templates_and_admin_scope_all_sees_every_template(self) -> None:
        self._create("Account health", None)
        self._create("Renewal prep", self.member_role)
        self._create("Invoices", self.other_role)

        self.client.force_login(self.member)
        visible = self.client.get(self.endpoint)
        self.assertEqual(visible.status_code, status.HTTP_200_OK, visible.json())
        self.assertEqual(
            [(item["name"], item["role"]) for item in visible.json()],
            [
                ("Account health", None),
                ("Renewal prep", {"id": str(self.member_role.id), "name": "Customer success"}),
            ],
        )
        self.assertEqual(self.client.get(f"{self.endpoint}?scope=all").status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_login(self.user)
        everything = self.client.get(f"{self.endpoint}?scope=all")
        self.assertEqual(everything.status_code, status.HTTP_200_OK, everything.json())
        self.assertEqual([item["name"] for item in everything.json()], ["Account health", "Invoices", "Renewal prep"])

    def test_member_cannot_create_templates(self) -> None:
        self.client.force_login(self.member)
        response = self.client.post(
            self.endpoint,
            {"name": "Mine", "engine": "dashboards-v2", "content": board("Notes")},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.json())
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"{self.endpoint}?scope=all").json(), [])

    @parameterized.expand(
        [
            ("identity_key", {"content": {**board("Notes"), "tabs": [{**board()["tabs"][0], "account_id": "a"}]}}),
            ("no_tabs", {"content": {"version": 2, "title": "Empty", "tabs": []}}),
            ("markdown_shape_for_v2", {"content": {"type": "doc", "content": []}}),
            ("foreign_role", {"role_id": "00000000-0000-0000-0000-000000000001"}),
        ]
    )
    def test_invalid_template_is_rejected(self, _name: str, override: dict) -> None:
        response = self.client.post(
            self.endpoint,
            {"name": "Broken", "engine": "dashboards-v2", "content": board("Notes"), **override},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(self.client.get(f"{self.endpoint}?scope=all").json(), [])

    def _edit_template(self, template: dict, *tile_titles: str) -> dict:
        self.client.force_login(self.user)
        response = self.client.patch(
            f"{self.endpoint}{template['id']}/", {"content": board(*tile_titles)}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        return response.json()["content"]

    def _create_view_as_member(self, template: dict) -> dict:
        self.client.force_login(self.member)
        response = self.client.post(
            self.views_endpoint, {"name": "From template", "source_template_id": template["id"]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        return response.json()

    def _patch_view(self, view: dict, body: dict) -> Any:
        return self.client.patch(
            f"{self.views_endpoint}{view['id']}/", {**body, "version": view["version"]}, format="json"
        )

    def test_view_from_template_reads_template_content_until_it_stops_syncing(self) -> None:
        hidden = self._create("Invoices", self.other_role)
        template = self._create("Account health", None)
        self.client.force_login(self.member)
        rejected = self.client.post(
            self.views_endpoint, {"name": "Hidden", "source_template_id": hidden["id"]}, format="json"
        )
        self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST, rejected.json())

        view = self._create_view_as_member(template)
        self.assertEqual(
            (view["engine"], view["synced_with_template"], view["source_template"]),
            ("dashboards-v2", True, {"id": template["id"], "name": "Account health"}),
        )

        renewal = self._edit_template(template, "Renewal")
        self.client.force_login(self.member)
        view = self.client.get(f"{self.views_endpoint}{view['id']}/").json()
        self.assertEqual(view["content"], renewal)

        content_only = self._patch_view(view, {"content": board("Mine")})
        self.assertEqual(content_only.status_code, status.HTTP_400_BAD_REQUEST, content_only.json())
        self.assertEqual(self.client.get(f"{self.views_endpoint}{view['id']}/").json(), view)

        detached = self._patch_view(view, {"synced_with_template": False})
        self.assertEqual(detached.status_code, status.HTTP_200_OK, detached.json())
        self.assertEqual((detached.json()["synced_with_template"], detached.json()["content"]), (False, renewal))

        later = self._edit_template(template, "Later")
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(f"{self.views_endpoint}{view['id']}/").json()["content"], renewal)

        resynced = self._patch_view(detached.json(), {"synced_with_template": True})
        self.assertEqual(resynced.status_code, status.HTTP_200_OK, resynced.json())
        self.assertEqual((resynced.json()["synced_with_template"], resynced.json()["content"]), (True, later))

    def test_deleting_template_detaches_synced_views_with_its_last_content(self) -> None:
        template = self._create("Account health", None)
        view = self._create_view_as_member(template)
        final = self._edit_template(template, "Final")

        self.assertEqual(
            self.client.delete(f"{self.endpoint}{template['id']}/").status_code, status.HTTP_204_NO_CONTENT
        )

        self.client.force_login(self.member)
        after = self.client.get(f"{self.views_endpoint}{view['id']}/").json()
        self.assertEqual(
            (after["synced_with_template"], after["source_template"], after["content"]), (False, None, final)
        )
