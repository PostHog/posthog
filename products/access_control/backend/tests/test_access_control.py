import json
import uuid
from contextlib import ExitStack

from unittest.mock import MagicMock, patch

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils.timezone import now

from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.project import Project
from posthog.models.tagged_item_registry import content_type_for
from posthog.models.team.team import Team
from posthog.models.user import User, UserType
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.utils import render_template

from products.access_control.backend.facade.api import PropertyAccessControlRuleNotFoundError
from products.access_control.backend.facade.object_names import display_model, resources_with_object_access_controls
from products.access_control.backend.facade.user_access_control import AccessSource
from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.access_control.backend.models.role import Role, RoleMembership
from products.access_control.backend.models.team_access_control_config import TeamAccessControlConfig
from products.ai_observability.backend.models.evaluations import Evaluation
from products.cohorts.backend.models.cohort import Cohort
from products.conversations.backend.models import Ticket
from products.dashboards.backend.models.dashboard import Dashboard
from products.event_definitions.backend.models import PropertyDefinition
from products.feature_flags.backend.models.feature_flag import FeatureFlag
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.session_replay.backend.facade.testing import create_playlist_row, create_recording_row
from products.warehouse_sources.backend.models import DataWarehouseTable, ExternalDataSource

from ee.api.test.base import APILicensedTest


class BaseAccessControlTest(APILicensedTest):
    def setUp(self):
        super().setUp()
        self._set_access_control_available(True)

    def _set_access_control_available(self, available: bool) -> None:
        self.organization.available_product_features = (
            [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
                {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
            ]
            if available
            else []
        )
        self.organization.save()

    def _put_project_access_control(self, data=None):
        payload = {"access_level": "admin"}

        if data:
            payload.update(data)

        return self.client.put(
            "/api/projects/@current/access_controls",
            payload,
        )

    def _put_global_access_control(self, data=None):
        payload = {"access_level": "editor"}
        if data:
            payload.update(data)

        return self.client.put(
            "/api/projects/@current/resource_access_controls",
            payload,
        )

    def _org_membership(self, level: OrganizationMembership.Level = OrganizationMembership.Level.ADMIN):
        self.organization_membership.level = level
        self.organization_membership.save()


class TestAccessControlProjectLevelAPI(BaseAccessControlTest):
    def test_project_change_rejected_if_not_org_admin(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self._put_project_access_control()
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()

    @parameterized.expand(
        [
            ("retrieve", "get", ""),
            ("update", "patch", ""),
            ("destroy", "delete", ""),
            ("access_controls", "put", "access_controls"),
        ]
    )
    def test_org_nested_current_project_resolves_only_within_the_url_organization(
        self, name: str, method: str, action_path: str
    ) -> None:
        self._org_membership(OrganizationMembership.Level.MEMBER)
        other_org, _, _ = Organization.objects.bootstrap(self.user)
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save(update_fields=["current_organization", "current_team"])
        payloads = {
            "update": {"name": "Renamed"},
            "access_controls": {"access_level": "admin", "organization_member": str(self.organization_membership.id)},
        }

        res = getattr(self.client, method)(
            f"/api/organizations/{other_org.id}/projects/@current/{action_path}", payloads.get(name), format="json"
        )
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.content

        self.team.refresh_from_db()
        assert self.team.name != "Renamed"
        assert not AccessControl.objects.filter(team=self.team).exists()

        res = self.client.get(f"/api/organizations/{self.organization.id}/projects/@current/{action_path}")
        assert res.status_code == status.HTTP_200_OK, res.content

    def test_org_nested_current_project_404s_when_its_team_is_in_another_organization(self) -> None:
        other_org, _, _ = Organization.objects.bootstrap(self.user)
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save(update_fields=["current_organization", "current_team"])
        Project.objects.filter(id=self.project.id).update(organization=other_org)

        res = self.client.get(f"/api/organizations/{other_org.id}/projects/@current/")
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.content

    def test_project_change_accepted_if_org_admin(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self._put_project_access_control()
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_project_change_accepted_if_org_owner(self):
        self._org_membership(OrganizationMembership.Level.OWNER)
        res = self._put_project_access_control()
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_project_removed_with_null(self):
        self._org_membership(OrganizationMembership.Level.OWNER)
        res = self._put_project_access_control()
        res = self._put_project_access_control({"access_level": None})
        assert res.status_code == status.HTTP_204_NO_CONTENT

    def test_rule_changes_are_written_to_the_activity_log(self):
        self._org_membership(OrganizationMembership.Level.OWNER)
        subject = {"organization_member": str(self.organization_membership.id)}
        for level in ("member", "admin", None):
            self._put_project_access_control({**subject, "access_level": level})

        logs = list(ActivityLog.objects.filter(scope="AccessControl").order_by("created_at"))
        details = [log.detail or {} for log in logs]
        assert [(log.activity, detail["changes"][0]["after"]) for log, detail in zip(logs, details)] == [
            ("created", "member"),
            ("updated", "admin"),
            ("deleted", None),
        ]
        assert {log.user for log in logs} == {self.user}
        assert details[0]["name"] == f'access rule for a member on project "{self.team.name}"'
        assert details[0]["context"] == {
            "resource": "project",
            "resource_id": str(self.team.id),
            "resource_name": self.team.name,
            "access_level": "member",
            "role_id": None,
            "role_name": None,
            "organization_member_id": str(self.organization_membership.id),
        }

    def test_project_change_if_in_access_control(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        # Add ourselves to access
        res = self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        self._org_membership(OrganizationMembership.Level.MEMBER)

        # Now change ourselves to a member
        res = self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "member"}
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["access_level"] == "member"

        # Now try and change our own membership and fail!
        res = self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN
        assert res.json()["detail"] == "Must be admin to modify project permissions."

    def test_project_change_rejected_if_not_in_organization(self):
        self.organization_membership.delete()
        res = self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    def test_project_change_rejected_if_bad_access_level(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self._put_project_access_control({"access_level": "bad"})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json()["detail"] == "Invalid access level. Must be one of: none, member, admin", res.json()

    def test_invalid_organization_member_id_error_message(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self._put_project_access_control({"organization_member": "not-a-valid-uuid", "access_level": "member"})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json()["attr"] == "organization_member"
        # Should not mention "UUID" in the error message
        assert "UUID" not in res.json()["detail"]
        # Should provide helpful guidance
        assert "organization member id" in res.json()["detail"]
        assert "/api/organizations/" in res.json()["detail"]

    def test_role_based_access_control_rejected_without_role_based_access_feature(self):
        # Drop ROLE_BASED_ACCESS, keep ACCESS_CONTROL — same shape as the UI gate
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        self._org_membership(OrganizationMembership.Level.ADMIN)
        role = Role.objects.create(name="Engineering", organization=self.organization)

        res = self._put_project_access_control({"role": str(role.id), "access_level": "admin"})
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert "Role-based access" in res.json()["detail"]

        # Member-level writes still work — only the role-backed write is blocked
        res = self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_project_change_rejected_if_role_belongs_to_another_organization(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        other_organization = Organization.objects.create(name="Other organization")
        foreign_role = Role.objects.create(name="Foreign role", organization=other_organization)

        res = self._put_project_access_control({"role": str(foreign_role.id), "access_level": "admin"})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json()["detail"] == "The role must belong to the same organization as this project."

    def test_project_change_rejected_if_member_belongs_to_another_organization(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        other_organization = Organization.objects.create(name="Other organization")
        foreign_membership = OrganizationMembership.objects.create(
            organization=other_organization, user=self.user, level=OrganizationMembership.Level.MEMBER
        )

        res = self._put_project_access_control(
            {"organization_member": str(foreign_membership.id), "access_level": "admin"}
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json()["detail"] == "The member must belong to the same organization as this project."


class TestAccessControlMinimumLevelValidation(BaseAccessControlTest):
    def test_action_access_level_cannot_be_below_viewer(self):
        """Test that action access level cannot be set below minimum 'viewer'"""
        self._org_membership(OrganizationMembership.Level.ADMIN)
        from products.actions.backend.facade.testing import create_action

        action = create_action(team=self.team, name="test action")

        res = self.client.put(
            f"/api/projects/@current/actions/{action.id}/access_controls",
            {"access_level": "none"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert "cannot be set below the minimum 'viewer'" in res.json()["detail"]

    def test_action_access_level_accepts_viewer_and_above(self):
        """Test that action access level accepts viewer, editor, and manager"""
        self._org_membership(OrganizationMembership.Level.ADMIN)
        from products.actions.backend.facade.testing import create_action

        action = create_action(team=self.team, name="test action")

        for level in ["viewer", "editor", "manager"]:
            res = self.client.put(
                f"/api/projects/@current/actions/{action.id}/access_controls",
                {"access_level": level},
            )
            assert res.status_code == status.HTTP_200_OK, f"Failed for level {level}: {res.json()}"

    def test_activity_log_access_level_cannot_be_above_viewer(self):
        """Test that activity_log access level cannot be set above maximum 'viewer'"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        for level in ["editor", "manager"]:
            res = self.client.put(
                "/api/projects/@current/resource_access_controls",
                {"resource": "activity_log", "access_level": level},
            )
            assert res.status_code == status.HTTP_400_BAD_REQUEST, f"Failed for level {level}: {res.json()}"
            assert "cannot be set above the maximum 'viewer'" in res.json()["detail"]

    def test_toolbar_access_level_cannot_be_above_viewer(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)

        for level in ["editor", "manager"]:
            res = self.client.put(
                "/api/projects/@current/resource_access_controls",
                {"resource": "toolbar", "access_level": level},
            )
            assert res.status_code == status.HTTP_400_BAD_REQUEST, f"Failed for level {level}: {res.json()}"
            assert "cannot be set above the maximum 'viewer'" in res.json()["detail"]

    def test_activity_log_access_restricted_for_users_without_access(self):
        """Test that users without access to activity_log cannot access activity log endpoints"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        res = self.client.put(
            "/api/projects/@current/resource_access_controls",
            {"resource": "activity_log", "access_level": "none"},
        )
        assert res.status_code == status.HTTP_200_OK, f"Failed to set access control: {res.json()}"

        from products.access_control.backend.models.access_control import AccessControl

        ac = AccessControl.objects.filter(team=self.team, resource="activity_log", resource_id=None).first()
        assert ac is not None, "Access control was not created"
        assert ac.access_level == "none", f"Access level is {ac.access_level}, expected 'none'"

        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self.client.get("/api/projects/@current/activity_log/")
        assert res.status_code == status.HTTP_403_FORBIDDEN, f"Expected 403, got {res.status_code}: {res.json()}"

        res = self.client.get("/api/projects/@current/advanced_activity_logs/")
        assert res.status_code == status.HTTP_403_FORBIDDEN, f"Expected 403, got {res.status_code}: {res.json()}"


# The actions viewset serves contracts, so these endpoints reach the action through its ObjectAccessRef.
class TestObjectAccessControlsOnAContractBackedView(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        from products.actions.backend.facade.testing import create_action

        self._org_membership(OrganizationMembership.Level.MEMBER)
        self.creator = self._create_user("creator@example.com")
        self.action = create_action(team=self.team, name="test action", created_by=self.creator)
        AccessControl.objects.create(
            team=self.team,
            resource="action",
            resource_id=str(self.action.id),
            organization_member=self.organization_membership,
            access_level="viewer",
        )

    def test_access_controls_resolve_the_viewer_level(self):
        res = self.client.get(f"/api/projects/@current/actions/{self.action.id}/access_controls")

        assert res.status_code == status.HTTP_200_OK, res.json()
        body = res.json()
        assert (body["user_access_level"], body["user_can_edit_access_levels"]) == ("viewer", False)
        assert body["inherited_access"]["source"] == "system_default"

    def test_users_with_access_name_where_each_level_comes_from(self):
        res = self.client.get(f"/api/projects/@current/actions/{self.action.id}/users_with_access")

        assert res.status_code == status.HTTP_200_OK, res.json()
        levels = {user["user_id"]: (user["access_level"], user["access_source"]) for user in res.json()["users"]}
        assert levels[str(self.user.uuid)] == ("viewer", AccessSource.EXPLICIT_MEMBER.value)
        assert levels[str(self.creator.uuid)] == ("manager", AccessSource.CREATOR.value)


class TestAccessControlResourceLevelAPI(BaseAccessControlTest):
    def setUp(self):
        super().setUp()

        self.notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="0", title="first notebook"
        )

        self.other_user = self._create_user("other_user")
        self.other_user_notebook = Notebook.objects.create(
            team=self.team, created_by=self.other_user, short_id="1", title="first notebook"
        )

    def _get_access_controls(self):
        return self.client.get(f"/api/projects/@current/notebooks/{self.notebook.short_id}/access_controls")

    def _put_access_control(self, data=None, notebook_id=None):
        payload = {
            "access_level": "editor",
        }

        if data:
            payload.update(data)
        return self.client.put(
            f"/api/projects/@current/notebooks/{notebook_id or self.notebook.short_id}/access_controls",
            payload,
        )

    def test_get_access_controls(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self._get_access_controls()
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json() == {
            "access_controls": [],
            "available_access_levels": ["none", "viewer", "editor", "manager"],
            "user_access_level": "manager",
            "default_access_level": "editor",
            "user_can_edit_access_levels": True,
            "minimum_access_level": "none",
            "maximum_access_level": "manager",
            # No rule anywhere above this notebook, so the resource's built-in default applies
            "inherited_access": {
                "access_level": "editor",
                "source": "system_default",
                "source_subject": None,
                "source_resource": "notebook",
                "source_resource_id": None,
                "source_display_name": None,
            },
        }

    def test_get_access_controls_resolves_the_project_wide_level_it_falls_back_to(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        role = Role.objects.create(name="Engineering", organization=self.organization)
        for payload in [
            {"resource": "notebook", "access_level": "viewer"},
            # Role rules grant to role members only — they must not be reported as the everyone-level
            {"resource": "notebook", "access_level": "editor", "role": str(role.id)},
            # A rule on another resource must not leak into this notebook's fallback
            {"resource": "dashboard", "access_level": "none"},
        ]:
            res = self._put_global_access_control(payload)
            assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_access_controls()
        assert res.status_code == status.HTTP_200_OK, res.json()
        inherited = res.json()["inherited_access"]
        assert inherited["access_level"] == "viewer"
        assert (inherited["source"], inherited["source_subject"], inherited["source_resource"]) == (
            "resource",
            "default",
            "notebook",
        )

    def test_inherited_resource_follows_the_resource_it_actually_inherits_from(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self._put_global_access_control({"resource": "session_recording", "access_level": "viewer"})
        assert res.status_code == status.HTTP_200_OK, res.json()
        playlist = create_playlist_row(team_id=self.team.id, created_by_id=self.user.id, short_id="abc123")

        res = self.client.get(f"/api/projects/@current/session_recording_playlists/{playlist.short_id}/access_controls")
        assert res.status_code == status.HTTP_200_OK, res.json()
        # Playlists are gated by the session_recording rules, so that's what "no override" falls back to
        inherited = res.json()["inherited_access"]
        assert inherited["access_level"] == "viewer"
        assert (inherited["source"], inherited["source_resource"]) == ("resource", "session_recording")

    def test_inherited_access_resolves_through_a_table_source(self):
        # The old inline re-derivation ignored the fallback-parent tier, so a table under a
        # restricted source displayed the tables-wide level instead of the source's
        self._org_membership(OrganizationMembership.Level.ADMIN)
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src",
            connection_id="conn",
            destination_id="dest",
            source_type="Stripe",
            prefix="test",
        )
        table = DataWarehouseTable.objects.create(
            team=self.team, name="customers", format="Parquet", external_data_source=source, columns={}
        )
        AccessControl.objects.create(
            team=self.team, resource="external_data_source", resource_id=str(source.id), access_level="viewer"
        )

        res = self.client.get(f"/api/projects/@current/warehouse_tables/{table.id}/access_controls")
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["inherited_access"] == {
            "access_level": "viewer",
            "source": "parent_object",
            "source_subject": "default",
            "source_resource": "external_data_source",
            "source_resource_id": str(source.id),
            "source_display_name": "Stripe",
        }

    def test_project_reports_no_inherited_level(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.get("/api/projects/@current/access_controls")
        assert res.status_code == status.HTTP_200_OK, res.json()
        # Nothing sits above a project, so it must report no inherited level — that absence is what
        # keeps "No override" an object-default affordance rather than a project-level one
        assert res.json()["inherited_access"] is None

    def test_change_rejected_if_not_org_admin(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self._put_access_control(notebook_id=self.other_user_notebook.short_id)
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()

    def test_change_accepted_if_org_admin(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self._put_access_control(notebook_id=self.other_user_notebook.short_id)
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_change_accepted_if_creator_of_the_resource(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self._put_access_control(notebook_id=self.notebook.short_id)
        assert res.status_code == status.HTTP_200_OK, res.json()


class TestAccessControlObjectCap(BaseAccessControlTest):
    """
    Caps distinct objects with per-object access control overrides per (team, resource).
    See ACCESS_CONTROL_MAX_OBJECTS_PER_RESOURCE in posthog/rbac/user_access_control.py.
    """

    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        # Patch the cap to a small value so tests don't have to create 1000 rows.
        self.cap_patcher = patch(
            "products.access_control.backend.presentation.access_control.ACCESS_CONTROL_MAX_OBJECTS_PER_RESOURCE", 3
        )
        self.cap_patcher.start()
        self.addCleanup(self.cap_patcher.stop)

    def _make_dashboard(self, name: str) -> Dashboard:
        return Dashboard.objects.create(team=self.team, created_by=self.user, name=name)

    def _put_dashboard_ac(self, dashboard: Dashboard, payload: dict):
        return self.client.put(
            f"/api/projects/@current/dashboards/{dashboard.id}/access_controls",
            payload,
        )

    def _fill_to_cap(self, count: int) -> list[Dashboard]:
        """Create `count` dashboards each with one AC row (consuming `count` slots)."""
        dashboards = [self._make_dashboard(f"d{i}") for i in range(count)]
        for d in dashboards:
            res = self._put_dashboard_ac(d, {"access_level": "viewer"})
            assert res.status_code == status.HTTP_200_OK, res.json()
        return dashboards

    def test_new_object_rejected_at_cap(self):
        self._fill_to_cap(3)  # cap is 3
        new_dashboard = self._make_dashboard("d4")

        res = self._put_dashboard_ac(new_dashboard, {"access_level": "viewer"})

        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert "Reached the limit of 3 dashboards with access control overrides" in json.dumps(res.json())

    def test_additional_rule_on_existing_object_allowed_at_cap(self):
        dashboards = self._fill_to_cap(3)
        # Add a second AC row on an already-restricted dashboard (different role override).
        role = Role.objects.create(organization=self.organization, name="viewers")
        res = self._put_dashboard_ac(
            dashboards[0],
            {"role": str(role.id), "access_level": "editor"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_update_existing_rule_allowed_at_cap(self):
        dashboards = self._fill_to_cap(3)
        # Bump an existing default rule from viewer to editor.
        res = self._put_dashboard_ac(dashboards[0], {"access_level": "editor"})
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_delete_allowed_at_cap(self):
        dashboards = self._fill_to_cap(3)
        res = self._put_dashboard_ac(dashboards[0], {"access_level": None})
        assert res.status_code == status.HTTP_204_NO_CONTENT, res.content

    def test_resource_level_default_not_capped(self):
        # The 3-object cap is on resource_id IS NOT NULL rows; resource-level
        # (project-wide) defaults are unrelated and must not be blocked.
        self._fill_to_cap(3)
        res = self.client.put(
            "/api/projects/@current/resource_access_controls",
            {"resource": "dashboard", "access_level": "viewer"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_cap_is_per_resource_not_per_team(self):
        # Filling the dashboard slots must not block creating object-level rules for
        # other resources (notebooks here).
        self._fill_to_cap(3)
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, short_id="nb1", title="nb1")
        res = self.client.put(
            f"/api/projects/@current/notebooks/{notebook.short_id}/access_controls",
            {"access_level": "viewer"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_below_cap_create_works(self):
        self._fill_to_cap(2)
        new_dashboard = self._make_dashboard("d3")
        res = self._put_dashboard_ac(new_dashboard, {"access_level": "viewer"})
        assert res.status_code == status.HTTP_200_OK, res.json()


class TestResourceAccessControlsSecurityValidation(BaseAccessControlTest):
    """
    Regression tests for privilege escalation via resource_access_controls endpoint.

    The resource_access_controls endpoint (is_resource_level=True) must only be available
    on the project viewset. If exposed on other viewsets (notebooks, dashboards, etc.),
    an attacker could use an object they own to bypass authorization checks and write
    arbitrary access controls for any resource, including the project itself.
    """

    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="0", title="attacker notebook"
        )

    def test_resource_access_controls_rejected_on_notebook_viewset(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.put(
            f"/api/projects/@current/notebooks/{self.notebook.short_id}/resource_access_controls",
            {"resource": "project", "access_level": "admin"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert "Resource-level access controls can only be configured for projects" in res.json()["detail"]

    def test_resource_access_controls_get_rejected_on_notebook_viewset(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.get(
            f"/api/projects/@current/notebooks/{self.notebook.short_id}/resource_access_controls",
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert "Resource-level access controls can only be configured for projects" in res.json()["detail"]

    def test_resource_access_controls_rejected_on_dashboard_viewset(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="attacker dashboard")
        res = self.client.put(
            f"/api/projects/@current/dashboards/{dashboard.id}/resource_access_controls",
            {"resource": "project", "access_level": "admin"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert "Resource-level access controls can only be configured for projects" in res.json()["detail"]

    def test_cannot_escalate_to_project_admin_via_own_notebook(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.put(
            f"/api/projects/@current/notebooks/{self.notebook.short_id}/resource_access_controls",
            {
                "resource": "project",
                "resource_id": str(self.team.id),
                "organization_member": str(self.organization_membership.id),
                "access_level": "admin",
            },
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

    def test_cannot_write_arbitrary_resource_controls_via_own_notebook(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.put(
            f"/api/projects/@current/notebooks/{self.notebook.short_id}/resource_access_controls",
            {"resource": "dashboard", "access_level": "none"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

    def test_resource_access_controls_allowed_on_project_viewset(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.put(
            "/api/projects/@current/resource_access_controls",
            {"resource": "dashboard", "access_level": "editor"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_resource_access_controls_with_spoofed_resource_id_rejected(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="target dashboard")
        res = self.client.put(
            "/api/projects/@current/resource_access_controls",
            {
                "resource": "dashboard",
                "resource_id": str(dashboard.id),
                "access_level": "none",
            },
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert "Cannot modify access controls for a resource different from the URL target" in res.json()["detail"]


class TestResourceAccessControlsViaProjectId(BaseAccessControlTest):
    """
    Tests that the resource_access_controls endpoint works correctly when
    addressed via an explicit project ID (e.g. PUT /api/projects/<id>/resource_access_controls)
    rather than the @current alias.
    """

    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="0", title="attacker notebook"
        )

    def _project_url(self, suffix: str) -> str:
        return f"/api/projects/{self.project.id}/{suffix}"

    def test_put_resource_access_controls_via_project_id_succeeds_for_admin(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.put(
            self._project_url("resource_access_controls"),
            {"resource": "dashboard", "access_level": "editor"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["resource"] == "dashboard"
        assert res.json()["access_level"] == "editor"

    def test_get_resource_access_controls_via_project_id_succeeds_for_admin(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.get(self._project_url("resource_access_controls"))
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert "access_controls" in res.json()

    def test_put_resource_access_controls_via_project_id_rejected_for_member(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.put(
            self._project_url("resource_access_controls"),
            {"resource": "dashboard", "access_level": "none"},
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()

    def test_put_resource_access_controls_via_project_id_creates_correct_access_control(self):
        from products.access_control.backend.models.access_control import AccessControl

        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.put(
            self._project_url("resource_access_controls"),
            {"resource": "notebook", "access_level": "viewer"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        ac = AccessControl.objects.get(team=self.team, resource="notebook", resource_id=None)
        assert ac.access_level == "viewer"
        assert ac.organization_member is None
        assert ac.role is None

    def test_put_resource_access_controls_via_project_id_with_spoofed_resource_id_rejected(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="target")
        res = self.client.put(
            self._project_url("resource_access_controls"),
            {
                "resource": "dashboard",
                "resource_id": str(dashboard.id),
                "access_level": "none",
            },
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert "Cannot modify access controls for a resource different from the URL target" in res.json()["detail"]

    def test_member_cannot_escalate_via_notebook_to_project_resource_access_controls(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.put(
            f"/api/projects/{self.project.id}/notebooks/{self.notebook.short_id}/resource_access_controls",
            {
                "resource": "project",
                "resource_id": str(self.team.id),
                "organization_member": str(self.organization_membership.id),
                "access_level": "admin",
            },
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert "Resource-level access controls can only be configured for projects" in res.json()["detail"]

    def test_delete_resource_access_control_via_project_id(self):
        from products.access_control.backend.models.access_control import AccessControl

        self._org_membership(OrganizationMembership.Level.ADMIN)

        res = self.client.put(
            self._project_url("resource_access_controls"),
            {"resource": "dashboard", "access_level": "viewer"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert AccessControl.objects.filter(team=self.team, resource="dashboard", resource_id=None).exists()

        res = self.client.put(
            self._project_url("resource_access_controls"),
            {"resource": "dashboard", "access_level": None},
        )
        assert res.status_code == status.HTTP_204_NO_CONTENT
        assert not AccessControl.objects.filter(team=self.team, resource="dashboard", resource_id=None).exists()


class TestUsersWithAccessAPI(BaseAccessControlTest):
    """Test the new users_with_access endpoint"""

    def setUp(self):
        super().setUp()

        # Create additional users for testing
        self.user2 = self._create_user("user2@example.com")
        self.user3 = self._create_user("user3@example.com")
        self.user4 = self._create_user("user4@example.com")

        # Create a notebook for testing
        self.notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="0", title="test notebook"
        )

        # Create a role for testing
        self.role = Role.objects.create(name="Test Role", organization=self.organization)

    def _get_users_with_access(self, notebook_id=None):
        return self.client.get(
            f"/api/projects/@current/notebooks/{notebook_id or self.notebook.short_id}/users_with_access"
        )

    def _put_notebook_access_control(self, notebook_id: str, data=None):
        payload = {
            "access_level": "editor",
        }
        if data:
            payload.update(data)
        return self.client.put(
            f"/api/projects/@current/notebooks/{notebook_id}/access_controls",
            payload,
        )

    def test_default_access_includes_all_org_members(self):
        """Test that by default all organization members have access"""
        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        assert data["total_count"] == 4  # user, user2, user3, user4
        assert len(data["users"]) == 4
        # Check that all users are included with default access
        user_ids = [user["user_id"] for user in data["users"]]
        assert str(self.user.uuid) in user_ids
        assert str(self.user2.uuid) in user_ids
        assert str(self.user3.uuid) in user_ids
        assert str(self.user4.uuid) in user_ids

        # Check that creator has highest access level
        creator_user = next(user for user in data["users"] if user["user_id"] == str(self.user.uuid))
        assert creator_user["access_level"] == "manager"
        assert creator_user["access_source"] == AccessSource.CREATOR.value

        # Check that other users have default access level (not "none")
        other_users = [user for user in data["users"] if user["user_id"] != str(self.user.uuid)]
        for user in other_users:
            assert user["access_level"] != "none"

    def test_org_admin_has_highest_access(self):
        """Test that org admins get highest access level"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Create a notebook by another user so we can test org admin access
        other_notebook = Notebook.objects.create(
            team=self.team, created_by=self.user2, short_id="2", title="other notebook"
        )

        res = self.client.get(f"/api/projects/@current/notebooks/{other_notebook.short_id}/users_with_access")
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        admin_user = next(user for user in data["users"] if user["user_id"] == str(self.user.uuid))
        assert admin_user["access_level"] == "manager"
        assert admin_user["access_source"] == AccessSource.ORGANIZATION_ADMIN.value

    def test_explicit_access_control_shows_correct_source(self):
        """Test that explicit access controls are properly identified"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Give user2 explicit access
        res = self._put_notebook_access_control(
            self.notebook.short_id,
            {
                "organization_member": str(self.user2.organization_memberships.get(organization=self.organization).id),
                "access_level": "viewer",
            },
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        user2_data = next(user for user in data["users"] if user["user_id"] == str(self.user2.uuid))
        assert user2_data["access_level"] == "viewer"
        assert user2_data["access_source"] == AccessSource.EXPLICIT_MEMBER.value

    def test_role_based_access_shows_correct_source(self):
        """Test that role-based access is properly identified"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Add user2 to role
        RoleMembership.objects.create(
            user=self.user2,
            role=self.role,
            organization_member=self.user2.organization_memberships.get(organization=self.organization),
        )

        # Give role access to notebook
        res = self._put_notebook_access_control(
            self.notebook.short_id, {"role": str(self.role.id), "access_level": "viewer"}
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        user2_data = next(user for user in data["users"] if user["user_id"] == str(self.user2.uuid))
        assert user2_data["access_level"] == "viewer"
        assert user2_data["access_source"] == AccessSource.EXPLICIT_ROLE.value

    def test_project_level_access_shows_correct_source(self):
        """Test that project-level access is properly identified"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Give user2 project-level access
        res = self._put_project_access_control(
            {
                "organization_member": str(self.user2.organization_memberships.get(organization=self.organization).id),
                "access_level": "admin",
            }
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        user2_data = next(user for user in data["users"] if user["user_id"] == str(self.user2.uuid))
        assert user2_data["access_level"] == "editor"
        assert user2_data["access_source"] == AccessSource.PROJECT_ADMIN.value

    def test_no_access_users_excluded(self):
        """Test that users with no access are excluded"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Set notebook to no access by default
        res = self._put_notebook_access_control(self.notebook.short_id, {"access_level": "none"})
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        # Only creator should have access (others are excluded due to "none" access level)
        assert data["total_count"] == 1  # Only creator has access
        creator_user = next(user for user in data["users"] if user["user_id"] == str(self.user.uuid))
        assert creator_user["access_level"] == "manager"
        assert creator_user["access_source"] == AccessSource.CREATOR.value

        # Other users should be excluded entirely
        other_user_ids = [str(self.user2.uuid), str(self.user3.uuid), str(self.user4.uuid)]
        for user_id in other_user_ids:
            assert not any(user["user_id"] == user_id for user in data["users"])

    def test_access_level_prioritization(self):
        """Test that higher access levels take precedence"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Give user2 explicit viewer access
        res = self._put_notebook_access_control(
            self.notebook.short_id,
            {
                "organization_member": str(self.user2.organization_memberships.get(organization=self.organization).id),
                "access_level": "viewer",
            },
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        # Make user2 org admin (should override explicit access)
        user2_membership = self.user2.organization_memberships.get(organization=self.organization)
        user2_membership.level = OrganizationMembership.Level.ADMIN
        user2_membership.save()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        user2_data = next(user for user in data["users"] if user["user_id"] == str(self.user2.uuid))
        assert user2_data["access_level"] == "manager"
        assert user2_data["access_source"] == AccessSource.ORGANIZATION_ADMIN.value

    def test_users_sorted_by_access_level_then_email(self):
        """Test that users are sorted by access level (highest first) then by email"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Give different access levels to different users
        res = self._put_notebook_access_control(
            self.notebook.short_id,
            {
                "organization_member": str(self.user2.organization_memberships.get(organization=self.organization).id),
                "access_level": "viewer",
            },
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._put_notebook_access_control(
            self.notebook.short_id,
            {
                "organization_member": str(self.user3.organization_memberships.get(organization=self.organization).id),
                "access_level": "editor",
            },
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        # Should be sorted: manager (creator), editor (user3), editor (user4 default), viewer (user2)
        assert data["users"][0]["access_level"] == "manager"  # creator
        assert data["users"][1]["access_level"] == "editor"  # user3
        assert data["users"][2]["access_level"] == "editor"  # user4 (default)
        assert data["users"][3]["access_level"] == "viewer"  # user2

    def _count_users_with_access_queries(self, expected_total_count: int) -> int:
        captures = [CaptureQueriesContext(connections[db]) for db in self.databases]
        with ExitStack() as stack:
            for capture in captures:
                stack.enter_context(capture)
            res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["total_count"] == expected_total_count
        return sum(len(capture.captured_queries) for capture in captures)

    def test_query_count_does_not_grow_with_member_count(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        RoleMembership.objects.create(
            user=self.user2,
            role=self.role,
            organization_member=self.user2.organization_memberships.get(organization=self.organization),
        )
        res = self._put_notebook_access_control(
            self.notebook.short_id, {"role": str(self.role.id), "access_level": "viewer"}
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        res = self._put_notebook_access_control(
            self.notebook.short_id,
            {
                "organization_member": str(self.user3.organization_memberships.get(organization=self.organization).id),
                "access_level": "editor",
            },
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        self._get_users_with_access()  # warm one-off caches
        queries_with_four_members = self._count_users_with_access_queries(expected_total_count=4)

        for index in range(10):
            self._create_user(f"member{index}@example.com")

        assert self._count_users_with_access_queries(expected_total_count=14) == queries_with_four_members

    def test_endpoint_requires_permission(self):
        """Test that the endpoint requires appropriate permissions"""
        # Set project-level access to "none" as admin first
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self._put_project_access_control({"access_level": "none"})
        assert res.status_code == status.HTTP_200_OK, res.json()

        # Switch to member level
        self._org_membership(OrganizationMembership.Level.MEMBER)

        # Try to access another user's notebook
        other_notebook = Notebook.objects.create(
            team=self.team, created_by=self.user2, short_id="1", title="other notebook"
        )

        res = self._get_users_with_access(other_notebook.short_id)
        assert res.status_code == status.HTTP_403_FORBIDDEN

    def test_endpoint_returns_correct_user_data(self):
        """Test that the endpoint returns all required user data fields"""
        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        user_data = data["users"][0]  # First user

        # Check all required fields are present
        assert "user_id" in user_data
        assert "access_level" in user_data
        assert "access_source" in user_data
        assert "organization_membership_id" in user_data
        assert "organization_membership_level" in user_data

        # Check data types
        assert isinstance(user_data["user_id"], str)
        assert isinstance(user_data["access_level"], str)
        assert isinstance(user_data["access_source"], str)

    def test_endpoint_works_with_different_resource_types(self):
        """Test that the endpoint works with different resource types (notebooks, dashboards, etc.)"""
        self._org_membership(OrganizationMembership.Level.MEMBER)

        # Test with dashboard
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="test dashboard")

        res = self.client.get(f"/api/projects/@current/dashboards/{dashboard.id}/users_with_access")
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        assert data["total_count"] >= 1
        assert any(user["user_id"] == str(self.user.uuid) for user in data["users"])

    def test_endpoint_handles_empty_organization(self):
        """Test that the endpoint handles organizations with no members gracefully"""
        self._org_membership(OrganizationMembership.Level.MEMBER)

        # Remove all other users from organization
        OrganizationMembership.objects.filter(organization=self.organization).exclude(user=self.user).delete()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        assert data["total_count"] == 1
        assert data["users"][0]["user_id"] == str(self.user.uuid)

    def test_project_level_none_access_excludes_users(self):
        """Test that when project-level access is set to 'none', users without project access are excluded from the list"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Set project-level access to "none"
        res = self._put_project_access_control({"access_level": "none"})
        assert res.status_code == status.HTTP_200_OK, res.json()

        # Give user2 explicit project access so they should still appear
        res = self._put_project_access_control(
            {
                "organization_member": str(self.user2.organization_memberships.get(organization=self.organization).id),
                "access_level": "member",
            }
        )
        assert res.status_code == status.HTTP_200_OK, res.json()

        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        # Creator and user2 should have access, others should be excluded due to project-level "none" access
        assert data["total_count"] == 2
        user_ids = [user["user_id"] for user in data["users"]]
        assert str(self.user.uuid) in user_ids  # creator
        assert str(self.user2.uuid) in user_ids  # explicit project access
        assert str(self.user3.uuid) not in user_ids  # no project access
        assert str(self.user4.uuid) not in user_ids  # no project access

        # Check that creator has highest access level
        creator_user = next(user for user in data["users"] if user["user_id"] == str(self.user.uuid))
        assert creator_user["access_level"] == "manager"
        assert creator_user["access_source"] == AccessSource.CREATOR.value

        # Check that user2 has project-level access
        user2_data = next(user for user in data["users"] if user["user_id"] == str(self.user2.uuid))
        assert user2_data["access_level"] == "editor"  # default resource access level
        assert user2_data["access_source"] == AccessSource.PROJECT_ADMIN.value

    def test_only_active_users_included(self):
        """Test that only active users are included in the users_with_access endpoint"""
        self._org_membership(OrganizationMembership.Level.ADMIN)

        # Create an inactive user and add them to the organization
        inactive_user = self._create_user("inactive_user@example.com")
        inactive_user.is_active = False
        inactive_user.save()

        # Get users with access
        res = self._get_users_with_access()
        assert res.status_code == status.HTTP_200_OK, res.json()

        data = res.json()
        user_ids = [user["user_id"] for user in data["users"]]

        # Verify inactive user is not included
        assert str(inactive_user.uuid) not in user_ids

        # Verify active users are still included
        assert str(self.user.uuid) in user_ids
        assert str(self.user2.uuid) in user_ids
        assert str(self.user3.uuid) in user_ids
        assert str(self.user4.uuid) in user_ids


class TestGlobalAccessControlsPermissions(BaseAccessControlTest):
    def setUp(self):
        super().setUp()

        self.role = Role.objects.create(name="Engineers", organization=self.organization)
        self.role_membership = RoleMembership.objects.create(user=self.user, role=self.role)

    def test_admin_can_always_access(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_global_access_control({"resource": "feature_flag", "access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        assert self.client.get("/api/projects/@current/feature_flags").status_code == status.HTTP_200_OK

    def test_forbidden_access_if_resource_wide_control_in_place(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_global_access_control({"resource": "feature_flag", "access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert self.client.get("/api/projects/@current/feature_flags").status_code == status.HTTP_403_FORBIDDEN
        assert self.client.post("/api/projects/@current/feature_flags").status_code == status.HTTP_403_FORBIDDEN

    def test_forbidden_write_access_if_resource_wide_control_in_place(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_global_access_control({"resource": "feature_flag", "access_level": "viewer"}).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert self.client.get("/api/projects/@current/feature_flags").status_code == status.HTTP_200_OK
        assert self.client.post("/api/projects/@current/feature_flags").status_code == status.HTTP_403_FORBIDDEN

    def test_access_granted_with_granted_role(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_global_access_control({"resource": "feature_flag", "access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        assert (
            self._put_global_access_control(
                {"resource": "feature_flag", "access_level": "viewer", "role": self.role.id}
            ).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert self.client.get("/api/projects/@current/feature_flags").status_code == status.HTTP_200_OK
        assert self.client.post("/api/projects/@current/feature_flags").status_code == status.HTTP_403_FORBIDDEN

        self.role_membership.delete()
        assert self.client.get("/api/projects/@current/feature_flags").status_code == status.HTTP_403_FORBIDDEN


class TestAccessControlPermissions(BaseAccessControlTest):
    """
    Test actual permissions being applied for a resource (notebooks as an example)
    """

    def setUp(self):
        super().setUp()
        self.other_user = self._create_user("other_user")

        self.other_user_notebook = Notebook.objects.create(
            team=self.team, created_by=self.other_user, title="not my notebook"
        )

        self.notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="my notebook")

    def _post_notebook(self):
        return self.client.post("/api/projects/@current/notebooks/", {"title": "notebook"})

    def _patch_notebook(self, id: str):
        return self.client.patch(f"/api/projects/@current/notebooks/{id}", {"title": "new-title"})

    def _get_notebook(self, id: str):
        return self.client.get(f"/api/projects/@current/notebooks/{id}")

    def _put_notebook_access_control(self, notebook_id: str, data=None):
        payload = {
            "access_level": "editor",
        }

        if data:
            payload.update(data)
        return self.client.put(
            f"/api/projects/@current/notebooks/{notebook_id}/access_controls",
            payload,
        )

    def test_default_allows_all_access(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        assert self._get_notebook(self.other_user_notebook.short_id).status_code == status.HTTP_200_OK
        assert self._patch_notebook(id=self.other_user_notebook.short_id).status_code == status.HTTP_200_OK
        res = self._post_notebook()
        assert res.status_code == status.HTTP_201_CREATED
        assert self._patch_notebook(id=res.json()["short_id"]).status_code == status.HTTP_200_OK

    def test_rejects_all_access_without_project_access(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert self._put_project_access_control({"access_level": "none"}).status_code == status.HTTP_200_OK
        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert self._get_notebook(self.other_user_notebook.short_id).status_code == status.HTTP_403_FORBIDDEN
        assert self._patch_notebook(id=self.other_user_notebook.short_id).status_code == status.HTTP_403_FORBIDDEN
        assert self._post_notebook().status_code == status.HTTP_403_FORBIDDEN

    def test_permits_access_with_member_control(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert self._put_project_access_control({"access_level": "none"}).status_code == status.HTTP_200_OK
        assert (
            self._put_project_access_control(
                {"access_level": "member", "organization_member": str(self.organization_membership.id)}
            ).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert self._get_notebook(self.other_user_notebook.short_id).status_code == status.HTTP_200_OK
        assert self._patch_notebook(id=self.other_user_notebook.short_id).status_code == status.HTTP_200_OK
        assert self._post_notebook().status_code == status.HTTP_201_CREATED

    def test_rejects_edit_access_with_resource_control(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        # Set other notebook to only allow view access by default
        assert (
            self._put_notebook_access_control(self.other_user_notebook.short_id, {"access_level": "viewer"}).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert self._get_notebook(self.other_user_notebook.short_id).status_code == status.HTTP_200_OK
        assert self._patch_notebook(id=self.other_user_notebook.short_id).status_code == status.HTTP_403_FORBIDDEN
        assert self._post_notebook().status_code == status.HTTP_201_CREATED

    def test_rejects_view_access_if_not_creator(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        # Set other notebook to only allow view access by default
        assert (
            self._put_notebook_access_control(self.other_user_notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        assert (
            self._put_notebook_access_control(self.notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        # Access to other notebook is denied
        assert self._get_notebook(self.other_user_notebook.short_id).status_code == status.HTTP_403_FORBIDDEN
        assert self._patch_notebook(id=self.other_user_notebook.short_id).status_code == status.HTTP_403_FORBIDDEN
        # As creator, access to my notebook is still permitted
        assert self._get_notebook(self.notebook.short_id).status_code == status.HTTP_200_OK
        assert self._patch_notebook(id=self.notebook.short_id).status_code == status.HTTP_200_OK

    def test_org_level_endpoints_work(self):
        assert self.client.get("/api/organizations/@current/plugins").status_code == status.HTTP_200_OK


class TestAccessControlQueryCounts(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self.other_user = self._create_user("other_user")

        self.other_user_notebook = Notebook.objects.create(
            team=self.team, created_by=self.other_user, title="not my notebook"
        )

        self.notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="my notebook")

        # Baseline call to trigger caching of one off things like instance settings
        content_type_for(Dashboard)
        self.client.get(f"/api/projects/@current/notebooks/{self.notebook.short_id}")
        # Tag lookups read content types through a process-wide cache. Fill it here so the counts
        # do not depend on which tests ran before in the same worker.
        ContentType.objects.get_for_models(Dashboard, FeatureFlag)

    def _count_queries(self, url: str) -> int:
        captures = [CaptureQueriesContext(connections[db]) for db in self.databases]
        with ExitStack() as stack:
            for capture in captures:
                stack.enter_context(capture)
            self.client.get(url)
        return sum(len(capture.captured_queries) for capture in captures)

    def _assert_access_control_adds_queries(self, url: str, expected_extra_queries: int) -> None:
        self._set_access_control_available(False)
        self.client.get(url)
        queries_without_access_control = self._count_queries(url)

        self._set_access_control_available(True)
        self.client.get(url)
        with self.assertNumQueries(queries_without_access_control + expected_extra_queries):
            self.client.get(url)

    def test_query_counts(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        my_dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="my dashboard")
        other_user_dashboard = Dashboard.objects.create(
            team=self.team, created_by=self.other_user, name="other user dashboard"
        )

        # Access controls total 3 extra queries - 1 for org membership, 1 for the user roles, 1 for the preloaded access controls
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/dashboards/{my_dashboard.id}?no_items_field=true", expected_extra_queries=5
        )

        # Accessing a different users dashboard doesn't +1 as the preload works using the pk
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/dashboards/{other_user_dashboard.id}?no_items_field=true", expected_extra_queries=5
        )

        # Getting my own notebook is the same as a dashboard - 3 extra queries
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/notebooks/{self.notebook.short_id}", expected_extra_queries=5
        )

        # Except when accessing a different notebook where we _also_ need to check as we are not the creator and the pk is not the same (short_id)
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/notebooks/{self.other_user_notebook.short_id}", expected_extra_queries=5
        )

        # Project access loads the user's roles and the project's access controls once each, which adds 2 queries
        # We call this endpoint as we don't want to include all the extra queries that rendering the project uses
        self._assert_access_control_adds_queries(
            "/api/projects/@current/is_generating_demo_data", expected_extra_queries=2
        )

        # When accessing the list of notebooks we have extra queries due to checking for role based access and filtering out items
        self._assert_access_control_adds_queries("/api/projects/@current/notebooks/", expected_extra_queries=5)

    def test_query_counts_with_preload_optimization(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        my_dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="my dashboard")
        other_user_dashboard = Dashboard.objects.create(
            team=self.team, created_by=self.other_user, name="other user dashboard"
        )

        # Access controls total 3 extra queries - 1 for org membership, 1 for the user roles, 1 for the preloaded access controls
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/dashboards/{my_dashboard.id}?no_items_field=true", expected_extra_queries=5
        )

        # Accessing a different users dashboard doesn't +1 as the preload works using the pk
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/dashboards/{other_user_dashboard.id}?no_items_field=true", expected_extra_queries=5
        )

    def test_query_counts_only_adds_1_for_non_pk_resources(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        # Getting my own notebook is the same as a dashboard - 3 extra queries
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/notebooks/{self.notebook.short_id}", expected_extra_queries=5
        )

        # Except when accessing a different notebook where we _also_ need to check as we are not the creator and the pk is not the same (short_id)
        self._assert_access_control_adds_queries(
            f"/api/projects/@current/notebooks/{self.other_user_notebook.short_id}", expected_extra_queries=5
        )

    def test_query_counts_stable_for_project_access(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)

        # Project access loads the user's roles and the project's access controls once each, which adds 2 queries
        # We call this endpoint as we don't want to include all the extra queries that rendering the project uses
        self._assert_access_control_adds_queries(
            "/api/projects/@current/is_generating_demo_data", expected_extra_queries=2
        )

        # When accessing the list of notebooks we have extra queries due to checking for role based access and filtering out items
        self._assert_access_control_adds_queries("/api/projects/@current/notebooks/", expected_extra_queries=5)

    def test_query_counts_stable_when_listing_resources(self):
        # When accessing the list of notebooks we have extra queries due to checking for role based access and filtering out items
        self._assert_access_control_adds_queries("/api/projects/@current/notebooks/", expected_extra_queries=5)

    def test_query_counts_stable_when_listing_resources_including_access_control_info(self):
        content_type_for(FeatureFlag)
        for i in range(10):
            FeatureFlag.objects.create(team=self.team, created_by=self.other_user, key=f"flag-{i}")

        self._assert_access_control_adds_queries("/api/projects/@current/feature_flags/", expected_extra_queries=5)

        for i in range(10):
            FeatureFlag.objects.create(team=self.team, created_by=self.other_user, key=f"flag-{10 + i}")

        # More flags add no access control queries
        self._assert_access_control_adds_queries("/api/projects/@current/feature_flags/", expected_extra_queries=5)


class TestAccessControlFiltering(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self.other_user = self._create_user("other_user")

        self.other_user_notebook = Notebook.objects.create(
            team=self.team, created_by=self.other_user, title="not my notebook"
        )

        self.notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="my notebook")

    def _put_notebook_access_control(self, notebook_id: str, data=None):
        payload = {
            "access_level": "editor",
        }

        if data:
            payload.update(data)
        return self.client.put(
            f"/api/projects/@current/notebooks/{notebook_id}/access_controls",
            payload,
        )

    def _get_notebooks(self):
        return self.client.get("/api/projects/@current/notebooks/")

    def test_default_allows_all_access(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        assert len(self._get_notebooks().json()["results"]) == 2

    def test_does_not_list_notebooks_without_access(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_notebook_access_control(self.other_user_notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        assert (
            self._put_notebook_access_control(self.notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self._get_notebooks()
        assert len(res.json()["results"]) == 1
        assert res.json()["results"][0]["id"] == str(self.notebook.id)

    def test_list_notebooks_with_explicit_access(self):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_notebook_access_control(self.other_user_notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )
        assert (
            self._put_notebook_access_control(
                self.other_user_notebook.short_id,
                {"organization_member": str(self.organization_membership.id), "access_level": "viewer"},
            ).status_code
            == status.HTTP_200_OK
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self._get_notebooks()
        assert len(res.json()["results"]) == 2

    @parameterized.expand([("default", "", 1), ("admin_include_all", "?admin_include_all=true", 2)])
    def test_org_admin_lists_a_restricted_notebook_only_when_asking_for_all(
        self, _name: str, query: str, expected: int
    ) -> None:
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_notebook_access_control(self.other_user_notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )

        res = self.client.get(f"/api/projects/@current/notebooks/{query}")

        assert len(res.json()["results"]) == expected

    def test_search_results_exclude_restricted_objects(self):
        res = self.client.get("/api/projects/@current/search?q=my notebook")
        assert len(res.json()["results"]) == 2

        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert (
            self._put_notebook_access_control(self.other_user_notebook.short_id, {"access_level": "none"}).status_code
            == status.HTTP_200_OK
        )

        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self.client.get("/api/projects/@current/search?q=my notebook")
        assert len(res.json()["results"]) == 1


class TestAccessControlProjectFiltering(BaseAccessControlTest):
    """
    Projects are listed in multiple places and ways so we need to test all of them here
    """

    def setUp(self):
        super().setUp()
        self.other_team = Team.objects.create(organization=self.organization, name="other team")
        self.other_team_2 = Team.objects.create(organization=self.organization, name="other team 2")

    def _put_project_access_control_as_admin(self, team_id: int, data=None):
        self._org_membership(OrganizationMembership.Level.ADMIN)
        payload = {
            "access_level": "editor",
        }

        if data:
            payload.update(data)
        res = self.client.put(
            f"/api/projects/{team_id}/access_controls",
            payload,
        )

        self._org_membership(OrganizationMembership.Level.MEMBER)

        assert res.status_code == status.HTTP_200_OK, res.json()
        return res

    def _get_posthog_app_context(self):
        mock_template = MagicMock()
        with patch("posthog.utils.get_template", return_value=mock_template):
            mock_request = MagicMock()
            mock_request.user = self.user
            mock_request.GET = {"deferred_app_context": "0"}
            render_template("index.html", request=mock_request, context={})

            # Get the context passed to the template
            return mock_template.render.call_args[0][0]["posthog_app_context"]

    def test_default_lists_all_projects(self):
        assert len(self.client.get("/api/projects").json()["results"]) == 3
        me_response = self.client.get("/api/users/@me").json()
        assert len(me_response["organization"]["teams"]) == 3

    def test_does_not_list_projects_without_access(self):
        self._put_project_access_control_as_admin(self.other_team.id, {"access_level": "none"})
        assert len(self.client.get("/api/projects").json()["results"]) == 2
        me_response = self.client.get("/api/users/@me").json()
        assert len(me_response["organization"]["teams"]) == 2

    def test_always_lists_all_projects_if_org_admin(self):
        self._put_project_access_control_as_admin(self.other_team.id, {"access_level": "none"})
        self._org_membership(OrganizationMembership.Level.ADMIN)
        assert len(self.client.get("/api/projects").json()["results"]) == 3
        me_response = self.client.get("/api/users/@me").json()
        assert len(me_response["organization"]["teams"]) == 3

    def test_switching_organization_skips_a_project_the_member_cannot_access(self):
        self._put_project_access_control_as_admin(self.team.id, {"access_level": "none"})

        response = self.client.patch("/api/users/@me/", {"set_current_organization": str(self.organization.id)})

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.user.refresh_from_db()
        assert self.user.current_team_id == self.other_team.id

    def test_switching_organization_refuses_a_scoped_key_whose_project_is_hidden(self):
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="Scoped key",
            secure_value=hash_key_value(token),
            scopes=["user:write"],
            scoped_teams=[self.team.id],
        )
        self._put_project_access_control_as_admin(self.team.id, {"access_level": "none"})
        self.client.logout()

        response = self.client.patch(
            "/api/users/@me/",
            {"set_current_organization": str(self.organization.id)},
            headers={"authorization": f"Bearer {token}"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        self.user.refresh_from_db()
        assert self.user.current_team_id == self.team.id

    def test_template_render_filters_teams(self):
        app_context = self._get_posthog_app_context()
        assert len(app_context["current_user"]["organization"]["teams"]) == 3
        assert app_context["current_team"]["id"] == self.team.id
        assert app_context["current_team"]["user_access_level"] == "admin"

        self._put_project_access_control_as_admin(self.team.id, {"access_level": "none"})
        app_context = self._get_posthog_app_context()
        assert len(app_context["current_user"]["organization"]["teams"]) == 2
        assert app_context["current_team"] is None


# TODO: Add tests to check that a dashboard can't be edited if the user doesn't have access


class TestAccessControlScopeRequirements(BaseAccessControlTest):
    """
    Test that access control endpoints require the correct scopes
    """

    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)

    def test_access_controls_get_requires_access_control_read_scope(self):
        """Test that GET requests to access_controls endpoint require access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key",
            secure_value=hash_key_value(key_value),
            scopes=["project:read"],  # Only project:read, no access_control:read
        )

        response = self.client.get(
            "/api/projects/@current/access_controls", headers={"authorization": f"Bearer {key_value}"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:read" in response.json()["detail"]

    def test_resource_access_controls_get_requires_access_control_read_scope(self):
        """Test that GET requests to resource_access_controls endpoint require access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key",
            secure_value=hash_key_value(key_value),
            scopes=["project:read"],  # Only project:read, no access_control:read
        )

        response = self.client.get(
            "/api/projects/@current/resource_access_controls", headers={"authorization": f"Bearer {key_value}"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:read" in response.json()["detail"]

    def test_deprecated_global_access_controls_get_requires_access_control_read_scope(self):
        """Test that GET requests to deprecated global_access_controls endpoint require access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key",
            secure_value=hash_key_value(key_value),
            scopes=["project:read"],  # Only project:read, no access_control:read
        )

        response = self.client.get(
            "/api/projects/@current/global_access_controls", headers={"authorization": f"Bearer {key_value}"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:read" in response.json()["detail"]

    def test_access_controls_get_succeeds_with_access_control_read_scope(self):
        """Test that GET requests to access_controls endpoint succeed with access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="test_key", secure_value=hash_key_value(key_value), scopes=["access_control:read"]
        )

        response = self.client.get(
            "/api/projects/@current/access_controls", headers={"authorization": f"Bearer {key_value}"}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_resource_access_controls_get_succeeds_with_access_control_read_scope(self):
        """Test that GET requests to resource_access_controls endpoint succeed with access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="test_key", secure_value=hash_key_value(key_value), scopes=["access_control:read"]
        )

        response = self.client.get(
            "/api/projects/@current/resource_access_controls", headers={"authorization": f"Bearer {key_value}"}
        )
        assert response.status_code == status.HTTP_200_OK

    def test_notebook_access_controls_get_requires_access_control_read_scope(self):
        """Test that GET requests to notebook access_controls endpoint require access_control:read scope"""
        notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="test-scope", title="test notebook"
        )

        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key",
            secure_value=hash_key_value(key_value),
            scopes=["project:read"],  # Only project:read, no access_control:read
        )

        response = self.client.get(
            f"/api/projects/@current/notebooks/{notebook.short_id}/access_controls",
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:read" in response.json()["detail"]

    def test_notebook_access_controls_get_succeeds_with_access_control_read_scope(self):
        """Test that GET requests to notebook access_controls endpoint succeed with access_control:read scope"""
        notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="test-scope", title="test notebook"
        )

        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="test_key", secure_value=hash_key_value(key_value), scopes=["access_control:read"]
        )

        response = self.client.get(
            f"/api/projects/@current/notebooks/{notebook.short_id}/access_controls",
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_notebook_access_controls_put_fails_with_only_read_scope(self):
        """Test that PUT requests to notebook access_controls endpoint fail with only access_control:read scope"""
        notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="test-scope", title="test notebook"
        )

        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:read"],  # Only read scope, no write permissions
        )

        response = self.client.put(
            f"/api/projects/@current/notebooks/{notebook.short_id}/access_controls",
            {"organization_member": str(self.organization_membership.id), "access_level": "viewer"},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:write" in response.json()["detail"]

    def test_notebook_access_controls_put_succeeds_with_write_scope(self):
        """Test that PUT requests to notebook access_controls endpoint succeed with access_control:write scope"""
        notebook = Notebook.objects.create(
            team=self.team, created_by=self.user, short_id="test-scope", title="test notebook"
        )

        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key_write",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:write"],  # Write scope required for PUT
        )

        response = self.client.put(
            f"/api/projects/@current/notebooks/{notebook.short_id}/access_controls",
            {"organization_member": str(self.organization_membership.id), "access_level": "viewer"},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_project_access_controls_put_fails_with_only_read_scope(self):
        """Test that PUT requests to project access_controls endpoint fail with only access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key_project_read",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:read"],  # Only read scope, no write permissions
        )

        response = self.client.put(
            f"/api/projects/@current/access_controls",
            {"access_level": "editor"},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:write" in response.json()["detail"]

    def test_project_access_controls_put_succeeds_with_write_scope(self):
        """Test that PUT requests to project access_controls endpoint succeed with access_control:write scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key_project_write",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:write"],  # Write scope required for PUT
        )

        response = self.client.put(
            f"/api/projects/@current/access_controls",
            {"access_level": "admin", "resource": "project", "resource_id": str(self.team.id)},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_resource_access_controls_put_fails_with_only_read_scope(self):
        """Test that PUT requests to resource_access_controls endpoint fail with only access_control:read scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key_global_read",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:read"],  # Only read scope, no write permissions
        )

        response = self.client.put(
            f"/api/projects/@current/resource_access_controls",
            {"access_level": "editor", "resource": "notebook"},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "access_control:write" in response.json()["detail"]

    def test_resource_access_controls_put_succeeds_with_write_scope(self):
        """Test that PUT requests to resource_access_controls endpoint succeed with access_control:write scope"""
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key_global_write",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:write"],  # Write scope required for PUT
        )

        response = self.client.put(
            f"/api/projects/@current/resource_access_controls",
            {"access_level": "editor", "resource": "dashboard"},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert response.status_code == status.HTTP_200_OK


class TestAccessControlDefaultsEndpoint(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)

    def test_response_structure(self):
        """Verify the JSON response has all expected keys."""
        self._put_project_access_control({"access_level": "member"})
        self._put_global_access_control({"resource": "dashboard", "access_level": "viewer"})

        res = self.client.get("/api/projects/@current/access_control_defaults")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()

        # Response: available levels, edit permission, project default, per-resource defaults
        expected_top_level_keys = {
            "available_project_levels",
            "available_resource_levels",
            "can_edit",
            "project_access_level",
            "resource_access_levels",
        }
        assert expected_top_level_keys <= set(data.keys())
        assert data["project_access_level"] == "member"

        # Resource entries: saved level and min/max constraints
        expected_resource_entry_keys = {"access_level", "minimum", "maximum"}
        assert expected_resource_entry_keys <= set(data["resource_access_levels"]["dashboard"].keys())
        assert data["resource_access_levels"]["dashboard"]["access_level"] == "viewer"

    def test_no_overrides_returns_default_project_level(self):
        """Without explicit defaults, project uses system default; resources have no saved level."""
        res = self.client.get("/api/projects/@current/access_control_defaults")
        data = res.json()
        from products.access_control.backend.facade.user_access_control import default_access_level

        assert data["project_access_level"] == default_access_level("project")
        for entry in data["resource_access_levels"].values():
            assert entry["access_level"] is None

    def test_all_resources_present(self):
        """All controllable resources appear in resource_access_levels."""
        res = self.client.get("/api/projects/@current/access_control_defaults")
        data = res.json()
        assert "dashboard" in data["resource_access_levels"]
        assert "feature_flag" in data["resource_access_levels"]
        assert "insight" in data["resource_access_levels"]
        assert "data_catalog" in data["resource_access_levels"]

    def test_only_returns_current_team_defaults(self):
        """Access controls from other teams are not included."""
        from products.access_control.backend.models.access_control import AccessControl

        # Set defaults on current team
        self._put_project_access_control({"access_level": "member"})
        self._put_global_access_control({"resource": "dashboard", "access_level": "viewer"})

        # Create another team and set different defaults directly in DB
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        AccessControl.objects.create(
            team=other_team, resource="project", resource_id=str(other_team.id), access_level="admin"
        )
        AccessControl.objects.create(team=other_team, resource="dashboard", access_level="editor")

        # Request should only return current team's defaults
        res = self.client.get("/api/projects/@current/access_control_defaults")
        data = res.json()
        assert data["project_access_level"] == "member"
        assert data["resource_access_levels"]["dashboard"]["access_level"] == "viewer"


class TestAccessControlRolesEndpoint(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self.role = Role.objects.create(name="Engineering", organization=self.organization)

    def test_query_count_does_not_grow_with_roles(self):
        # Every role resolves through the walker from one shared pool; a per-role fetch creeping
        # back in (e.g. each subject loading the team's rules itself) would make this page N+1
        def query_count() -> int:
            with CaptureQueriesContext(connection) as ctx:
                res = self.client.get("/api/projects/@current/access_control_roles")
            assert res.status_code == status.HTTP_200_OK, res.json()
            return len(ctx.captured_queries)

        with_few = query_count()
        for i in range(10):
            Role.objects.create(name=f"Role {i}", organization=self.organization)
        assert query_count() <= with_few

    def _find_role(self, results, role_id):
        return next((r for r in results if str(r["role_id"]) == str(role_id)), None)

    def test_response_structure(self):
        """Verify the JSON response has all expected keys at each level."""
        self._put_project_access_control({"role": str(self.role.id), "access_level": "admin"})

        res = self.client.get("/api/projects/@current/access_control_roles")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()

        # Response: available levels, edit permission, results list
        expected_top_level_keys = {"available_project_levels", "available_resource_levels", "can_edit", "results"}
        assert expected_top_level_keys <= set(data.keys())

        # Role entry: id, name, project access, per-resource access
        role_data = self._find_role(data["results"], self.role.id)
        assert role_data is not None
        expected_role_keys = {"role_id", "role_name", "project", "resources"}
        assert expected_role_keys <= set(role_data.keys())
        assert role_data["role_id"] == str(self.role.id)
        assert role_data["role_name"] == "Engineering"

        # Access entries: saved level, effective/inherited levels, constraints
        expected_access_entry_keys = {
            "access_level",
            "effective_access_level",
            "inherited_access",
            "minimum",
            "maximum",
        }
        assert expected_access_entry_keys <= set(role_data["project"].keys())
        assert expected_access_entry_keys <= set(role_data["resources"]["dashboard"].keys())

    def test_returns_all_roles(self):
        """All organization roles appear in the results list."""
        role2 = Role.objects.create(name="Support", organization=self.organization)

        res = self.client.get("/api/projects/@current/access_control_roles")
        data = res.json()
        assert len(data["results"]) == 2
        assert self._find_role(data["results"], self.role.id) is not None
        assert self._find_role(data["results"], role2.id) is not None

    def test_saved_overrides_returned(self):
        """Role-specific overrides appear in access_level field."""
        self._put_project_access_control({"role": str(self.role.id), "access_level": "admin"})
        self._put_global_access_control({"resource": "dashboard", "access_level": "editor", "role": str(self.role.id)})

        res = self.client.get("/api/projects/@current/access_control_roles")
        role_data = self._find_role(res.json()["results"], self.role.id)
        assert role_data["project"]["access_level"] == "admin"
        assert role_data["resources"]["dashboard"]["access_level"] == "editor"

    def test_no_overrides_returns_nulls(self):
        """Without role-specific overrides, access_level is null."""
        res = self.client.get("/api/projects/@current/access_control_roles")
        role_data = self._find_role(res.json()["results"], self.role.id)
        assert role_data["project"]["access_level"] is None
        for entry in role_data["resources"].values():
            assert entry["access_level"] is None

    def test_project_admin_does_not_affect_resource_effective_level(self):
        """Project-level admin default does not grant resource-level access."""
        self._put_project_access_control({"access_level": "admin"})

        res = self.client.get("/api/projects/@current/access_control_roles")
        role_data = self._find_role(res.json()["results"], self.role.id)

        # Project: effective admin from project default
        assert role_data["project"]["access_level"] is None
        assert role_data["project"]["effective_access_level"] == "admin"
        assert role_data["project"]["inherited_access"]["access_level"] == "admin"
        assert role_data["project"]["inherited_access"]["source_subject"] == "default"

        # Resource: project admin does not cascade to resources — feature flags stay on their
        # built-in default, and the entry says so rather than reporting nothing
        ff = role_data["resources"]["feature_flag"]
        assert ff["access_level"] is None
        assert ff["effective_access_level"] == "editor"
        assert ff["inherited_access"]["source"] == "system_default"

    def test_project_defaults_populated_without_explicit_entries(self):
        """Project defaults should use hardcoded defaults when no AccessControl entries exist."""
        from products.access_control.backend.models.access_control import AccessControl

        # Ensure no access controls exist for this team
        AccessControl.objects.filter(team=self.team).delete()

        res = self.client.get("/api/projects/@current/access_control_roles")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()

        # All roles should have effective project access from the hardcoded default
        role_data = self._find_role(data["results"], self.role.id)

        # Project: effective "admin" from hardcoded default (default_access_level("project") == "admin")
        assert role_data["project"]["access_level"] is None
        assert role_data["project"]["effective_access_level"] == "admin"
        assert role_data["project"]["inherited_access"]["access_level"] == "admin"
        assert role_data["project"]["inherited_access"]["source"] == "system_default"

        # Resources: no rules anywhere, so the built-in default applies and is attributed as such
        ff = role_data["resources"]["feature_flag"]
        assert ff["access_level"] is None
        assert ff["effective_access_level"] == "editor"
        assert ff["inherited_access"]["source"] == "system_default"

    def test_only_returns_current_team_role_overrides(self):
        """Role overrides from other teams are not included."""
        from products.access_control.backend.models.access_control import AccessControl

        # Set role override on current team
        self._put_project_access_control({"role": str(self.role.id), "access_level": "member"})

        # Create another team and set different role override directly in DB
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        AccessControl.objects.create(
            team=other_team, resource="project", resource_id=str(other_team.id), role=self.role, access_level="admin"
        )

        # Request should only return current team's role overrides
        res = self.client.get("/api/projects/@current/access_control_roles")
        role_data = self._find_role(res.json()["results"], self.role.id)
        assert role_data["project"]["access_level"] == "member"

    def test_role_overrides_ignored_when_role_based_access_not_available(self):
        """Without ROLE_BASED_ACCESS, role-based overrides (project- and resource-level)
        are inert at runtime, so the per-role preview must show the resource/project
        default as the effective level."""
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        # Project default 'member', role-based project override 'admin'
        self._put_project_access_control({"access_level": "member"})
        self._put_project_access_control({"role": str(self.role.id), "access_level": "admin"})
        # Dashboard default 'viewer', role-based override 'manager'
        self._put_global_access_control({"resource": "dashboard", "access_level": "viewer"})
        self._put_global_access_control({"resource": "dashboard", "access_level": "manager", "role": str(self.role.id)})

        res = self.client.get("/api/projects/@current/access_control_roles")
        role_data = self._find_role(res.json()["results"], self.role.id)

        # Resource-level role override must be ignored
        dashboard = role_data["resources"]["dashboard"]
        assert dashboard["effective_access_level"] == "viewer"
        assert dashboard["inherited_access"]["access_level"] == "viewer"
        assert dashboard["inherited_access"]["source_subject"] == "default"

        # Project-level role override must also be ignored — falls back to project default
        project = role_data["project"]
        assert project["access_level"] is None
        assert project["effective_access_level"] == "member"


class TestAccessControlMembersEndpoint(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self.user2 = self._create_user("user2@example.com")
        self.user2_membership = self.user2.organization_memberships.get(organization=self.organization)
        self.role = Role.objects.create(name="Engineering", organization=self.organization)

    def _query_count(self, url: str) -> int:
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(url)
        assert res.status_code == status.HTTP_200_OK, res.json()
        return len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_members(self):
        # Every member resolves through the walker; a per-member fetch creeping back in would make
        # this page N+1 (it was, before the rules were preloaded once for all subjects)
        for i in range(3):
            user = self._create_user(f"early{i}@example.com")
            membership = user.organization_memberships.get(organization=self.organization)
            RoleMembership.objects.create(user=user, role=self.role, organization_member=membership)
        with_few = self._query_count("/api/projects/@current/access_control_members")

        for i in range(12):
            user = self._create_user(f"late{i}@example.com")
            membership = user.organization_memberships.get(organization=self.organization)
            RoleMembership.objects.create(user=user, role=self.role, organization_member=membership)
        with_many = self._query_count("/api/projects/@current/access_control_members")

        assert with_many <= with_few

    def _find_member(self, results, membership_id):
        return next((m for m in results if str(m["organization_membership_id"]) == str(membership_id)), None)

    def test_response_structure(self):
        """Verify the JSON response has all expected keys at each level."""
        self._put_project_access_control(
            {"organization_member": str(self.user2_membership.id), "access_level": "admin"}
        )

        res = self.client.get("/api/projects/@current/access_control_members")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()

        # Response: available levels, edit permission, results list
        expected_top_level_keys = {"available_project_levels", "available_resource_levels", "can_edit", "results"}
        assert expected_top_level_keys <= set(data.keys())

        # Member entry: user info, org level, project access, per-resource access
        member_data = self._find_member(data["results"], self.user2_membership.id)
        assert member_data is not None
        expected_member_keys = {
            "organization_membership_id",
            "user",
            "organization_level",
            "role_ids",
            "project",
            "resources",
        }
        assert expected_member_keys <= set(member_data.keys())
        assert member_data["organization_membership_id"] == str(self.user2_membership.id)
        assert member_data["role_ids"] == []

        # User object: identity fields
        expected_user_keys = {"uuid", "first_name", "last_name", "email"}
        assert expected_user_keys <= set(member_data["user"].keys())
        assert member_data["user"]["email"] == "user2@example.com"

        # Access entries: saved level, effective/inherited levels, constraints
        expected_access_entry_keys = {
            "access_level",
            "effective_access_level",
            "inherited_access",
            "minimum",
            "maximum",
        }
        assert expected_access_entry_keys <= set(member_data["project"].keys())
        assert expected_access_entry_keys <= set(member_data["resources"]["dashboard"].keys())

    @parameterized.expand(
        [
            ("access_control_members?user_type=human", UserType.HUMAN),
            ("access_control_members?user_type=service_account", UserType.SERVICE_ACCOUNT),
        ]
    )
    def test_returns_only_accounts_of_the_requested_type(self, endpoint: str, user_type: UserType) -> None:
        self.user2.type = UserType.SERVICE_ACCOUNT
        self.user2.save(update_fields=["type"])
        res = self.client.get(f"/api/projects/@current/{endpoint}")
        assert res.status_code == status.HTTP_200_OK
        results = res.json()["results"]
        expected = self.user2_membership if user_type == UserType.SERVICE_ACCOUNT else self.organization_membership
        assert [row["organization_membership_id"] for row in results] == [str(expected.id)]
        assert results[0]["user"]["type"] == user_type

    def test_unfiltered_members_include_both_account_types(self) -> None:
        self.user2.type = UserType.SERVICE_ACCOUNT
        self.user2.save(update_fields=["type"])
        response = self.client.get("/api/projects/@current/access_control_members")
        assert response.status_code == status.HTTP_200_OK
        assert {row["user"]["type"] for row in response.json()["results"]} == {UserType.HUMAN, UserType.SERVICE_ACCOUNT}
        detail = self.client.get(f"/api/projects/@current/access_control_members?member_id={self.user2_membership.id}")
        assert detail.status_code == status.HTTP_200_OK
        assert detail.json()["results"][0]["organization_membership_id"] == str(self.user2_membership.id)
        self.user2.is_active = False
        self.user2.save(update_fields=["is_active"])
        assert len(self.client.get("/api/projects/@current/access_control_members").json()["results"]) == 1

    @parameterized.expand([("invalid",), ("",)])
    def test_invalid_user_type(self, user_type: str) -> None:
        response = self.client.get("/api/projects/@current/access_control_members", {"user_type": user_type})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_service_account_details_include_saved_and_inherited_access(self) -> None:
        self.user2.type = UserType.SERVICE_ACCOUNT
        self.user2.save(update_fields=["type"])
        self._put_project_access_control({"role": str(self.role.id), "access_level": "member"})
        RoleMembership.objects.create(user=self.user2, role=self.role, organization_member=self.user2_membership)
        self._put_global_access_control(
            {"resource": "dashboard", "access_level": "editor", "organization_member": str(self.user2_membership.id)}
        )
        res = self.client.get(
            f"/api/projects/@current/access_control_members?user_type=service_account&member_id={self.user2_membership.id}"
        )
        assert res.status_code == status.HTTP_200_OK
        [entry] = res.json()["results"]
        assert entry["organization_membership_id"] == str(self.user2_membership.id)
        assert entry["project"]["effective_access_level"] == "member"
        assert entry["project"]["inherited_access"]["source_subject"] == "role"
        assert entry["resources"]["dashboard"]["access_level"] == "editor"
        assert entry["role_ids"] == [str(self.role.id)]
        assert (
            self.client.get(
                f"/api/projects/@current/access_control_members?user_type=human&member_id={self.user2_membership.id}"
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )
        assert (
            self.client.get(
                f"/api/projects/@current/access_control_members?user_type=service_account&member_id={self.organization_membership.id}"
            ).status_code
            == status.HTTP_404_NOT_FOUND
        )

    def test_service_accounts_follow_project_visibility(self) -> None:
        self.user2.type = UserType.SERVICE_ACCOUNT
        self.user2.save(update_fields=["type"])
        self._put_project_access_control({"access_level": "none"})
        self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "member"}
        )
        self.organization.members_can_see_org_members = False
        self.organization.save()
        self._org_membership(OrganizationMembership.Level.MEMBER)
        url = "/api/projects/@current/access_control_members?user_type=service_account"
        assert self.client.get(url).json()["results"] == []
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self._put_project_access_control(
            {"organization_member": str(self.user2_membership.id), "access_level": "member"}
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)
        [entry] = self.client.get(url).json()["results"]
        assert entry["organization_membership_id"] == str(self.user2_membership.id)

    @parameterized.expand([("project:read", status.HTTP_403_FORBIDDEN), ("access_control:read", status.HTTP_200_OK)])
    def test_service_account_access_requires_access_control_read(self, scope: str, expected_status: int) -> None:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="access test", secure_value=hash_key_value(key_value), scopes=[scope]
        )
        self.client.logout()
        res = self.client.get(
            "/api/projects/@current/access_control_members?user_type=service_account",
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert res.status_code == expected_status, res.json()

    def test_saved_overrides_returned(self):
        """Member-specific overrides appear in access_level field."""
        self._put_project_access_control(
            {"organization_member": str(self.user2_membership.id), "access_level": "admin"}
        )
        self._put_global_access_control(
            {"resource": "dashboard", "access_level": "editor", "organization_member": str(self.user2_membership.id)}
        )

        res = self.client.get("/api/projects/@current/access_control_members")
        member_data = self._find_member(res.json()["results"], self.user2_membership.id)
        assert member_data["project"]["access_level"] == "admin"
        assert member_data["resources"]["dashboard"]["access_level"] == "editor"

    def test_no_overrides_returns_nulls(self):
        """Without member-specific overrides, access_level is null."""
        res = self.client.get("/api/projects/@current/access_control_members")
        member_data = self._find_member(res.json()["results"], self.user2_membership.id)
        assert member_data["project"]["access_level"] is None
        for entry in member_data["resources"].values():
            assert entry["access_level"] is None

    def test_member_roles_affect_effective_access(self):
        """Member's effective access includes permissions from their roles."""
        self._put_project_access_control({"access_level": "member"})
        self._put_project_access_control({"role": str(self.role.id), "access_level": "admin"})
        RoleMembership.objects.create(user=self.user2, role=self.role, organization_member=self.user2_membership)

        res = self.client.get("/api/projects/@current/access_control_members")
        member_data = self._find_member(res.json()["results"], self.user2_membership.id)
        # No direct member override, effective and inherited from role
        assert member_data["project"]["access_level"] is None
        assert member_data["project"]["effective_access_level"] == "admin"
        assert member_data["project"]["inherited_access"]["access_level"] == "admin"
        assert member_data["project"]["inherited_access"]["source_subject"] == "role"
        assert member_data["role_ids"] == [str(self.role.id)]

    def test_project_admin_does_not_affect_resource_effective_level(self):
        """Project-level admin default does not grant resource-level access."""
        self._put_project_access_control({"access_level": "admin"})

        res = self.client.get("/api/projects/@current/access_control_members")
        member_data = self._find_member(res.json()["results"], self.user2_membership.id)

        # Project: effective admin from project default
        assert member_data["project"]["access_level"] is None
        assert member_data["project"]["effective_access_level"] == "admin"
        assert member_data["project"]["inherited_access"]["access_level"] == "admin"
        assert member_data["project"]["inherited_access"]["source_subject"] == "default"

        # Resource: project admin does not cascade to resources — feature flags stay on their
        # built-in default, and the entry says so rather than reporting nothing
        ff = member_data["resources"]["feature_flag"]
        assert ff["access_level"] is None
        assert ff["effective_access_level"] == "editor"
        assert ff["inherited_access"]["source"] == "system_default"

    def test_project_defaults_populated_without_explicit_entries(self):
        """Project defaults should use hardcoded defaults when no AccessControl entries exist."""
        from products.access_control.backend.models.access_control import AccessControl

        # Ensure no access controls exist for this team
        AccessControl.objects.filter(team=self.team).delete()

        res = self.client.get("/api/projects/@current/access_control_members")
        assert res.status_code == status.HTTP_200_OK
        data = res.json()

        # All members should have effective project access from the hardcoded default
        member_data = self._find_member(data["results"], self.user2_membership.id)

        # Project: effective "admin" from hardcoded default (default_access_level("project") == "admin")
        assert member_data["project"]["access_level"] is None
        assert member_data["project"]["effective_access_level"] == "admin"
        assert member_data["project"]["inherited_access"]["access_level"] == "admin"
        assert member_data["project"]["inherited_access"]["source"] == "system_default"

        # Resources: no rules anywhere, so the built-in default applies and is attributed as such
        ff = member_data["resources"]["feature_flag"]
        assert ff["access_level"] is None
        assert ff["effective_access_level"] == "editor"
        assert ff["inherited_access"]["source"] == "system_default"

    def test_role_overrides_ignored_when_role_based_access_not_available(self):
        """When the organization does not have the ROLE_BASED_ACCESS feature, role-based
        overrides (project- and resource-level) must not influence a member's effective
        access. The member should fall back to the default at each level."""
        # Remove the ROLE_BASED_ACCESS feature, keep ACCESS_CONTROL
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()

        # Make user2 a regular member so org-admin highest-access doesn't mask the bug
        self.user2_membership.level = OrganizationMembership.Level.MEMBER
        self.user2_membership.save()

        # Project default 'member', role-based project override 'admin'
        self._put_project_access_control({"access_level": "member"})
        self._put_project_access_control({"role": str(self.role.id), "access_level": "admin"})
        # Default dashboard access for the project is 'viewer'
        self._put_global_access_control({"resource": "dashboard", "access_level": "viewer"})
        # A role-based resource override grants 'manager' on dashboards
        self._put_global_access_control({"resource": "dashboard", "access_level": "manager", "role": str(self.role.id)})
        # user2 is in that role
        RoleMembership.objects.create(user=self.user2, role=self.role, organization_member=self.user2_membership)

        res = self.client.get("/api/projects/@current/access_control_members")
        member_data = self._find_member(res.json()["results"], self.user2_membership.id)

        # Resource-level: role override must be ignored, fall back to project default
        dashboard = member_data["resources"]["dashboard"]
        assert dashboard["effective_access_level"] == "viewer"
        assert dashboard["inherited_access"]["access_level"] == "viewer"
        assert dashboard["inherited_access"]["source_subject"] == "default"

        # Project-level: role override must also be ignored, fall back to project default
        project = member_data["project"]
        assert project["effective_access_level"] == "member"
        assert project["inherited_access"]["access_level"] == "member"
        assert project["inherited_access"]["source_subject"] == "default"

    def test_members_without_project_access_hidden_when_org_restricts_member_list_visibility(self):
        # Private project: default access "none", explicit grants for everyone but user3 and the org admin
        user3 = self._create_user("user3@example.com")
        user3_membership = user3.organization_memberships.get(organization=self.organization)
        org_admin = self._create_user("admin4@example.com")
        org_admin_membership = org_admin.organization_memberships.get(organization=self.organization)
        org_admin_membership.level = OrganizationMembership.Level.ADMIN
        org_admin_membership.save()
        self._put_project_access_control({"access_level": "none"})
        self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "member"}
        )
        self._put_project_access_control(
            {"organization_member": str(self.user2_membership.id), "access_level": "member"}
        )

        # Non-editor with default visibility: full roster (current behavior preserved)
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.get("/api/projects/@current/access_control_members")
        assert self._find_member(res.json()["results"], user3_membership.id) is not None

        self.organization.members_can_see_org_members = False
        self.organization.save()

        # Non-editor with restricted visibility: members without project-scoped access are
        # hidden — including org admins, whose implicit access doesn't count
        res = self.client.get("/api/projects/@current/access_control_members")
        data = res.json()
        assert data["can_edit"] is False
        assert self._find_member(data["results"], user3_membership.id) is None
        assert self._find_member(data["results"], org_admin_membership.id) is None
        assert self._find_member(data["results"], self.user2_membership.id) is not None
        assert self._find_member(data["results"], self.organization_membership.id) is not None

        # Org admins always see the full roster so they can grant access
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.get("/api/projects/@current/access_control_members")
        results = res.json()["results"]
        assert self._find_member(results, user3_membership.id) is not None
        assert self._find_member(results, org_admin_membership.id) is not None

        # Explicit project admins who aren't org admins can edit, but still don't see the full roster
        self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.get("/api/projects/@current/access_control_members")
        data = res.json()
        assert data["can_edit"] is True
        assert self._find_member(data["results"], user3_membership.id) is None

    @parameterized.expand([(UserType.HUMAN,), (UserType.SERVICE_ACCOUNT,)])
    def test_hidden_member_detail_returns_404(self, user_type: UserType) -> None:
        self.user2.type = user_type
        self.user2.save(update_fields=["type"])
        self._put_project_access_control({"access_level": "none"})
        self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        self.organization.members_can_see_org_members = False
        self.organization.save()
        self._org_membership(OrganizationMembership.Level.MEMBER)

        for filters in ({}, {"user_type": user_type}):
            response = self.client.get(
                "/api/projects/@current/access_control_members",
                {"member_id": str(self.user2_membership.id), **filters},
            )
            assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_only_returns_current_team_member_overrides(self):
        """Member overrides from other teams are not included."""
        from products.access_control.backend.models.access_control import AccessControl

        # Set member override on current team
        self._put_project_access_control(
            {"organization_member": str(self.user2_membership.id), "access_level": "member"}
        )

        # Create another team and set different member override directly in DB
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        AccessControl.objects.create(
            team=other_team,
            resource="project",
            resource_id=str(other_team.id),
            organization_member=self.user2_membership,
            access_level="admin",
        )

        # Request should only return current team's member overrides
        res = self.client.get("/api/projects/@current/access_control_members")
        member_data = self._find_member(res.json()["results"], self.user2_membership.id)
        assert member_data["project"]["access_level"] == "member"


# A viewset gaining or losing AccessControlViewSetMixin changes this set. Regenerate with
# `pytest products/access_control/backend/tests/test_access_control.py --snapshot-update` so the change shows up in
# review, and give the settings picker a look for the new resource while at it.
def test_resources_with_object_access_controls_snapshot(snapshot):
    assert sorted(resources_with_object_access_controls()) == snapshot


# Carrying the mixin is not enough to reach the settings picker: a resource also needs a resolvable
# display name, and the defaults endpoint drops those that don't have one. A resource present in the
# snapshot above but missing here dropped out silently and needs an entry in
# _MODELS_NOT_IN_ENTITY_MAP, or has no objects worth picking.
def test_resources_served_to_the_object_rule_picker_snapshot(snapshot):
    assert sorted(r for r in resources_with_object_access_controls() if display_model(r)) == snapshot


class TestAccessControlSubjectRulesEndpoints(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)

    @parameterized.expand(
        [
            ("member_objects", "access_control_member_objects", "member_id"),
            ("member_properties", "access_control_member_properties", "member_id"),
            ("role_objects", "access_control_role_objects", "role_id"),
            ("role_properties", "access_control_role_properties", "role_id"),
            ("members_list", "access_control_members", "member_id"),
            ("service_accounts_list", "access_control_members?user_type=service_account", "member_id"),
            ("roles_list", "access_control_roles", "role_id"),
        ]
    )
    def test_subject_from_another_organization_is_404(self, _name: str, endpoint: str, param: str) -> None:
        other_org = Organization.objects.create(name="Other org")
        other_user = User.objects.create_and_join(other_org, "other-org-user@posthog.com", None)
        other_membership = OrganizationMembership.objects.get(user=other_user, organization=other_org)
        other_role = Role.objects.create(name="Other org role", organization=other_org)

        subject_id = other_membership.id if param == "member_id" else other_role.id
        res = self.client.get(f"/api/projects/@current/{endpoint}{'&' if '?' in endpoint else '?'}{param}={subject_id}")
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    @parameterized.expand(
        [
            ("member_objects", "access_control_member_objects"),
            ("member_properties", "access_control_member_properties"),
            ("members_list", "access_control_members"),
        ]
    )
    def test_member_endpoints_denied_to_plain_members_when_org_restricts_member_list_visibility(self, _name, endpoint):
        other_user = self._create_user("colleague@example.com")
        other_membership = other_user.organization_memberships.get(organization=self.organization)
        self.organization.members_can_see_org_members = False
        self.organization.save()

        # Plain project members are who the setting hides member details from
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.get(f"/api/projects/@current/{endpoint}?member_id={other_membership.id}")
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

        # An explicit project admin who isn't an org admin manages access from the filtered list,
        # so the detail endpoints stay available to them
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self._put_project_access_control(
            {"organization_member": str(self.organization_membership.id), "access_level": "admin"}
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.get(f"/api/projects/@current/{endpoint}?member_id={other_membership.id}")
        assert res.status_code == status.HTTP_200_OK, res.json()

        # Org admins are unaffected by the setting
        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.get(f"/api/projects/@current/{endpoint}?member_id={other_membership.id}")
        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_member_filter_narrows_the_members_list_to_one_row(self):
        User.objects.create_and_join(self.organization, "second-member@posthog.com", None)
        res = self.client.get(
            f"/api/projects/@current/access_control_members?member_id={self.organization_membership.id}"
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        results = res.json()["results"]
        assert [r["organization_membership_id"] for r in results] == [str(self.organization_membership.id)]

    def test_role_filter_narrows_the_roles_list_to_one_row(self):
        role = Role.objects.create(name="Engineering", organization=self.organization)
        Role.objects.create(name="Support", organization=self.organization)
        res = self.client.get(f"/api/projects/@current/access_control_roles?role_id={role.id}")
        assert res.status_code == status.HTTP_200_OK, res.json()
        results = res.json()["results"]
        assert [r["role_id"] for r in results] == [str(role.id)]

    def test_object_search_and_lookup(self):
        Dashboard.objects.create(team=self.team, name="Growth dashboard", created_by=self.user)
        insight = Insight.objects.create(
            team=self.team, derived_name="Weekly signups", saved=True, created_by=self.user
        )
        notebook = Notebook.objects.create(team=self.team, title="Q3 planning", created_by=self.user)

        res = self.client.get("/api/projects/@current/access_control_object_search?resource=notebook&search=q3")
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [(r["id"], r["name"]) for r in res.json()["results"]] == [(str(notebook.id), "Q3 planning")]

        # An insight URL carries the short_id; the lookup returns the pk that rules store
        res = self.client.get(
            f"/api/projects/@current/access_control_object_search?resource=insight&id={insight.short_id}"
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [(r["id"], r["name"]) for r in res.json()["results"]] == [(str(insight.id), "Weekly signups")]

        # Notebook URLs carry a short_id too
        res = self.client.get(
            f"/api/projects/@current/access_control_object_search?resource=notebook&id={notebook.short_id}"
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [(r["id"], r["name"]) for r in res.json()["results"]] == [(str(notebook.id), "Q3 planning")]

        res = self.client.get("/api/projects/@current/access_control_object_search?resource=webhook")
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

    def test_object_search_labels_a_ticket_by_its_number(self):
        ticket = Ticket.objects.create(team=self.team, ticket_number=66184)

        res = self.client.get("/api/projects/@current/access_control_object_search?resource=ticket&search=6618")
        assert res.status_code == status.HTTP_200_OK, res.json()
        # A bare number doesn't read as an object, so the label matches the ticket page's own title
        assert [(r["id"], r["name"]) for r in res.json()["results"]] == [(str(ticket.id), "Ticket: 66184")]

    def test_object_search_labels_an_evaluation_by_name(self):
        evaluation = Evaluation.objects.create(
            team=self.team,
            name="Helpful evaluator",
            evaluation_type="hog",
            evaluation_config={"source": "return true"},
            output_type="boolean",
        )

        res = self.client.get("/api/projects/@current/access_control_object_search?resource=evaluation&search=Helpful")

        assert res.status_code == status.HTTP_200_OK
        assert [(r["id"], r["name"]) for r in res.json()["results"]] == [(str(evaluation.id), "Helpful evaluator")]

    def test_object_search_finds_objects_whose_deleted_flag_is_null(self):
        # SessionRecording.deleted has no default, so rows carry NULL, which filter(deleted=False)
        # drops: the picker returned nothing at all for the resource
        recording_id = create_recording_row(team_id=self.team.id, session_id="abc-123")

        res = self.client.get(
            "/api/projects/@current/access_control_object_search?resource=session_recording&search=abc-123"
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [(r["id"], r["name"]) for r in res.json()["results"]] == [(recording_id, "abc-123")]

    def test_object_rules_write_addresses_objects_by_pk(self):
        notebook = Notebook.objects.create(team=self.team, title="Q3 planning", created_by=self.user)
        member_id = str(self.organization_membership.id)
        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {
                "resource": "notebook",
                "resource_id": str(notebook.id),
                "access_level": "viewer",
                "organization_member": member_id,
            },
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        rows = self.client.get(f"/api/projects/@current/access_control_member_objects?member_id={member_id}").json()[
            "results"
        ]
        assert [(r["resource"], r["resource_id"], r["name"]) for r in rows] == [
            ("notebook", str(notebook.id), "Q3 planning")
        ]

        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {
                "resource": "notebook",
                "resource_id": str(notebook.id),
                "access_level": None,
                "organization_member": member_id,
            },
        )
        assert res.status_code == status.HTTP_204_NO_CONTENT
        rows = self.client.get(f"/api/projects/@current/access_control_member_objects?member_id={member_id}").json()[
            "results"
        ]
        assert rows == []

    def test_object_rules_write_only_clears_rules_on_a_soft_deleted_object(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Retired", created_by=self.user, deleted=True)
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(dashboard.id), access_level="none"
        )

        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {"resource": "dashboard", "resource_id": str(dashboard.id), "access_level": "viewer"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {"resource": "dashboard", "resource_id": str(dashboard.id), "access_level": None},
        )
        assert res.status_code == status.HTTP_204_NO_CONTENT, res.content
        assert not AccessControl.objects.filter(resource="dashboard", resource_id=str(dashboard.id)).exists()

    def test_object_rules_list_hides_rules_on_soft_deleted_objects(self):
        live = Dashboard.objects.create(team=self.team, name="Live", created_by=self.user)
        retired = Dashboard.objects.create(team=self.team, name="Retired", created_by=self.user, deleted=True)
        for dashboard in (live, retired):
            AccessControl.objects.create(
                team=self.team, resource="dashboard", resource_id=str(dashboard.id), access_level="none"
            )

        res = self.client.get("/api/projects/@current/access_control_default_objects")
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [r["resource_id"] for r in res.json()["results"]] == [str(live.id)]
        assert AccessControl.objects.filter(resource="dashboard", resource_id=str(retired.id)).exists()

    # llm_provider_key guards the resources model_to_resource cannot map by model name (LLMProviderKey
    # lowercases to "llmproviderkey"): the endpoints must pass the resource explicitly or the
    # access-level filter silently no-ops
    @parameterized.expand(
        [
            ("dashboard", "dashboard"),
            ("llm_provider_key", "llmproviderkey"),
        ]
    )
    def test_object_search_and_rules_hide_objects_the_member_cannot_see(self, resource, model_name):
        # Someone else's object: creators keep access to their own
        owner = User.objects.create_and_join(self.organization, "owner@posthog.com", None)
        model = apps.get_model(
            app_label="dashboards" if resource == "dashboard" else "ai_observability", model_name=model_name
        )
        hidden = model.objects.create(team=self.team, name="Confidential thing", created_by=owner)
        AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=str(hidden.id),
            access_level="none",
            organization_member=self.organization_membership,
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self.client.get(
            f"/api/projects/@current/access_control_object_search?resource={resource}&search=Confidential"
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["results"] == []

        res = self.client.get(f"/api/projects/@current/access_control_object_search?resource={resource}&id={hidden.id}")
        assert res.json()["results"] == []

        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {"resource": resource, "resource_id": str(hidden.id), "access_level": "editor"},
        )
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    def test_object_rules_write_requires_access_control_write_scope(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Scoped", created_by=self.user)
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="test_key",
            secure_value=hash_key_value(key_value),
            scopes=["access_control:read"],
        )

        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {"resource": "dashboard", "resource_id": str(dashboard.id), "access_level": "viewer"},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert "access_control:write" in res.json()["detail"]

    def test_object_rules_write_keeps_permission_and_level_validation(self):
        creator = User.objects.create_and_join(self.organization, "creator@posthog.com", None)
        dashboard = Dashboard.objects.create(team=self.team, name="Locked", created_by=creator)

        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {"resource": "dashboard", "resource_id": str(dashboard.id), "access_level": "bad"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self.client.put(
            "/api/projects/@current/access_control_object_rules",
            {"resource": "dashboard", "resource_id": str(dashboard.id), "access_level": "viewer"},
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()

    def test_default_objects_returns_only_rows_without_a_subject(self):
        shared = Dashboard.objects.create(team=self.team, name="Shared dashboard", created_by=self.user)
        scoped = Dashboard.objects.create(team=self.team, name="Scoped dashboard", created_by=self.user)
        role = Role.objects.create(name="Engineering", organization=self.organization)
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(shared.id), access_level="editor"
        )
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=str(scoped.id),
            access_level="none",
            organization_member=self.organization_membership,
        )
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(scoped.id), access_level="viewer", role=role
        )

        res = self.client.get("/api/projects/@current/access_control_default_objects")
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [(r["resource_id"], r["access_level"]) for r in res.json()["results"]] == [(str(shared.id), "editor")]

    def test_member_objects_excludes_the_project_access_row(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Growth", created_by=self.user)
        AccessControl.objects.create(
            team=self.team,
            resource="project",
            resource_id=str(self.team.id),
            access_level="admin",
            organization_member=self.organization_membership,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=str(dashboard.id),
            access_level="editor",
            organization_member=self.organization_membership,
        )

        res = self.client.get(
            f"/api/projects/@current/access_control_member_objects?member_id={self.organization_membership.id}"
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert [r["resource"] for r in res.json()["results"]] == ["dashboard"]

    def test_object_names_resolve_with_raw_id_fallback(self):
        dashboard = Dashboard.objects.create(team=self.team, name="Growth dashboard", created_by=self.user)
        insight = Insight.objects.create(
            id=dashboard.id, team=self.team, derived_name="Weekly signups", created_by=self.user
        )
        AccessControl.objects.create(
            team=self.team, resource="dashboard", resource_id=str(dashboard.id), access_level="editor"
        )
        AccessControl.objects.create(
            team=self.team, resource="insight", resource_id=str(insight.id), access_level="viewer"
        )
        AccessControl.objects.create(team=self.team, resource="dashboard", resource_id="999999", access_level="none")
        table = DataWarehouseTable.objects.create(
            team=self.team, name="events_parquet", format="Parquet", url_pattern="s3://bucket/events/*"
        )
        AccessControl.objects.create(
            team=self.team, resource="warehouse_table", resource_id=str(table.id), access_level="editor"
        )

        res = self.client.get("/api/projects/@current/access_control_default_objects")
        assert res.status_code == status.HTTP_200_OK, res.json()
        rows = {(r["resource"], r["resource_id"]): r for r in res.json()["results"]}
        assert rows[("dashboard", str(dashboard.id))]["name"] == "Growth dashboard"
        # Insight.name is empty, so the derived name shows, with short_id alongside for linking
        assert rows[("insight", str(insight.id))]["name"] == "Weekly signups"
        assert rows[("insight", str(insight.id))]["short_id"] == insight.short_id
        # Resolved through _MODELS_NOT_IN_ENTITY_MAP, since search doesn't index warehouse tables
        assert rows[("warehouse_table", str(table.id))]["name"] == "events_parquet"
        # A rule pointing at a missing object keeps the raw id as its name
        assert rows[("dashboard", "999999")]["name"] == "999999"


class TestCohortUsedInAccessControl(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self.other_user = self._create_user("other_user")

    def _cohort_flag_filters(self, cohort_id: int) -> dict:
        return {"groups": [{"properties": [{"key": "id", "value": cohort_id, "type": "cohort"}]}]}

    def _create_cohort_with_restricted_flag(self) -> Cohort:
        # Two flags reference the cohort; "hidden-flag" gets object-level "none" access.
        # Leaves the current user as an org ADMIN.
        cohort = Cohort.objects.create(team=self.team, name="Target Cohort")
        FeatureFlag.objects.create(
            team=self.team,
            created_by=self.user,
            key="visible-flag",
            name="Visible Flag",
            filters=self._cohort_flag_filters(cohort.id),
        )
        hidden_flag = FeatureFlag.objects.create(
            team=self.team,
            created_by=self.other_user,
            key="hidden-flag",
            name="Hidden Flag",
            filters=self._cohort_flag_filters(cohort.id),
        )

        self._org_membership(OrganizationMembership.Level.ADMIN)
        res = self.client.put(
            f"/api/projects/@current/feature_flags/{hidden_flag.id}/access_controls",
            {"access_level": "none"},
        )
        assert res.status_code == status.HTTP_200_OK, res.json()
        return cohort

    def test_used_in_excludes_flags_without_access(self):
        cohort = self._create_cohort_with_restricted_flag()
        self._org_membership(OrganizationMembership.Level.MEMBER)

        res = self.client.get(f"/api/projects/@current/cohorts/{cohort.id}/used_in")
        assert res.status_code == status.HTTP_200_OK, res.json()
        block = res.json()["feature_flags"]
        assert [flag["key"] for flag in block["results"]] == ["visible-flag"]
        assert block["total"] == 1
        assert block["hidden"] == 1
        assert block["has_more"] is False

    def test_used_in_includes_restricted_flags_for_org_admins(self):
        cohort = self._create_cohort_with_restricted_flag()

        res = self.client.get(f"/api/projects/@current/cohorts/{cohort.id}/used_in")
        assert res.status_code == status.HTTP_200_OK, res.json()
        block = res.json()["feature_flags"]
        assert [flag["key"] for flag in block["results"]] == ["visible-flag", "hidden-flag"]
        assert block["total"] == 2
        assert block["hidden"] == 0
        assert block["has_more"] is False

    def _create_reference(self, resource: str, cohort: Cohort, created_by: User, archived: bool = False) -> int:
        reference = {"type": "cohort", "key": "id", "value": cohort.id}
        if resource == "insight":
            return Insight.objects.create(
                team=self.team,
                created_by=created_by,
                query={
                    "kind": "DataTableNode",
                    "source": {"kind": "EventsQuery", "select": ["*"], "properties": [reference]},
                },
            ).id
        if resource == "cohort":
            return Cohort.objects.create(
                team=self.team,
                created_by=created_by,
                name="Outer Cohort",
                filters={"properties": {"type": "OR", "values": [{"type": "OR", "values": [reference]}]}},
            ).id
        return FeatureFlag.objects.create(
            team=self.team,
            created_by=created_by,
            key=f"flag-{uuid.uuid4().hex[:8]}",
            active=not archived,
            archived=archived,
            filters=self._cohort_flag_filters(cohort.id),
        ).id

    @parameterized.expand(
        [
            ("insight_member", "insight", "insights", OrganizationMembership.Level.MEMBER, False, 1, 1),
            ("insight_admin", "insight", "insights", OrganizationMembership.Level.ADMIN, False, 2, 0),
            ("cohort_member", "cohort", "cohorts", OrganizationMembership.Level.MEMBER, False, 1, 1),
            ("cohort_admin", "cohort", "cohorts", OrganizationMembership.Level.ADMIN, False, 2, 0),
            # An archived flag never blocks a delete, so it is not a hidden blocker.
            ("archived_flag_member", "feature_flag", "feature_flags", OrganizationMembership.Level.MEMBER, True, 1, 0),
        ]
    )
    def test_used_in_counts_hidden_references_that_block_a_delete(
        self,
        _name: str,
        resource: str,
        block_key: str,
        level: OrganizationMembership.Level,
        hidden_is_archived: bool,
        total: int,
        hidden: int,
    ):
        cohort = Cohort.objects.create(team=self.team, name="Target Cohort")
        self._create_reference(resource, cohort, created_by=self.user)
        hidden_id = self._create_reference(resource, cohort, created_by=self.other_user, archived=hidden_is_archived)
        AccessControl.objects.create(team=self.team, resource=resource, resource_id=str(hidden_id), access_level="none")
        self._org_membership(level)

        res = self.client.get(f"/api/projects/@current/cohorts/{cohort.id}/used_in")
        assert res.status_code == status.HTTP_200_OK, res.json()
        block = res.json()[block_key]
        assert (len(block["results"]), block["total"], block["hidden"]) == (total, total, hidden)


class TestOrganizationMemberProjectAccess(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self.user2 = self._create_user("user2@example.com")
        self.user2_membership = self.user2.organization_memberships.get(organization=self.organization)
        self.role = Role.objects.create(name="Engineering", organization=self.organization)
        self.team_b = Team.objects.create(organization=self.organization, name="Team B")
        self.team_c = Team.objects.create(organization=self.organization, name="Team C")

    def _project_rule(self, team: Team, access_level: str, **subject) -> AccessControl:
        return AccessControl.objects.create(
            team=team, resource="project", resource_id=str(team.id), access_level=access_level, **subject
        )

    def _get(self, **query):
        res = self.client.get("/api/organizations/@current/members/project_access", query)
        assert res.status_code == status.HTTP_200_OK, res.json()
        return res.json()["results"]

    def _projects(self, results, membership_id) -> dict[str, dict]:
        entry = next(m for m in results if m["organization_membership_id"] == str(membership_id))
        return {p["team_name"]: p for p in entry["projects"]}

    def test_lists_every_project_with_the_level_and_the_rule_behind_it(self):
        self._project_rule(self.team, "admin", organization_member=self.user2_membership)
        self._project_rule(self.team_b, "member", role=self.role)
        RoleMembership.objects.create(user=self.user2, role=self.role, organization_member=self.user2_membership)
        self._project_rule(self.team_c, "none")

        projects = self._projects(self._get(), self.user2_membership.id)
        assert [(name, p["access_level"]) for name, p in projects.items()] == [
            ("Default project", "admin"),
            ("Team B", "member"),
            ("Team C", "none"),
        ]
        assert projects["Default project"]["resolved"]["source_subject"] == "member"
        assert projects["Team B"]["resolved"]["source_subject"] == "role"
        assert projects["Team B"]["resolved"]["subject_name"] == "Engineering"
        assert projects["Team C"]["resolved"]["source_subject"] == "default"

        # Org admins bypass the rules on every project
        admin_projects = self._projects(self._get(), self.organization_membership.id)
        assert {p["access_level"] for p in admin_projects.values()} == {"admin"}
        assert admin_projects["Team C"]["resolved"]["source"] == "org_admin"

    def test_hides_projects_the_requester_cannot_reach(self):
        self._project_rule(self.team_b, "none")
        self._org_membership(OrganizationMembership.Level.MEMBER)

        projects = self._projects(self._get(), self.user2_membership.id)
        assert set(projects) == {"Default project", "Team C"}

    def test_restricted_member_list_visibility_narrows_the_roster(self):
        self.organization.members_can_see_org_members = False
        self.organization.save()
        hidden_user = self._create_user("hidden@example.com")
        hidden_membership = hidden_user.organization_memberships.get(organization=self.organization)
        # user2 shares the default project with the requester; the hidden user shares nothing
        self._project_rule(self.team, "none")
        self._project_rule(self.team, "member", organization_member=self.user2_membership)
        self._project_rule(self.team, "member", organization_member=self.organization_membership)
        self._project_rule(self.team_b, "none")
        self._project_rule(self.team_c, "none")
        self._org_membership(OrganizationMembership.Level.MEMBER)

        results = self._get()
        assert {m["organization_membership_id"] for m in results} == {
            str(self.organization_membership.id),
            str(self.user2_membership.id),
        }
        assert str(hidden_membership.id) not in {m["organization_membership_id"] for m in results}
        res = self.client.get("/api/organizations/@current/members/project_access", {"email": "hidden@example.com"})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    @parameterized.expand(
        [
            ("member_id", lambda membership: {"member_id": membership.id}),
            ("email_case_insensitive", lambda membership: {"email": membership.user.email.upper()}),
        ]
    )
    def test_filter_narrows_to_one_member_and_unknown_member_is_404(self, _name, query_for):
        results = self._get(**query_for(self.user2_membership))
        assert [m["organization_membership_id"] for m in results] == [str(self.user2_membership.id)]

        other_org = Organization.objects.create(name="Other org")
        other_user = User.objects.create_and_join(other_org, "other-org-user@posthog.com", None)
        other_membership = OrganizationMembership.objects.get(user=other_user, organization=other_org)
        res = self.client.get("/api/organizations/@current/members/project_access", query_for(other_membership))
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    @parameterized.expand([("email_alone", {"email": ""}), ("with_member_id", {"email": "", "member_id": None})])
    def test_blank_email_filter_is_rejected(self, _name, query):
        if "member_id" in query:
            query = {**query, "member_id": self.user2_membership.id}
        res = self.client.get("/api/organizations/@current/members/project_access", query)
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

    def test_email_filter_does_not_match_a_homoglyph_address(self):
        self._create_user("owner@\u0131bm.example")
        res = self.client.get("/api/organizations/@current/members/project_access", {"email": "owner@ibm.example"})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    def test_membership_level_decides_without_the_entitlement(self):
        self._set_access_control_available(False)
        # A stale rule from before the downgrade must not be consulted
        self._project_rule(self.team, "admin", organization_member=self.user2_membership)

        projects = self._projects(self._get(), self.user2_membership.id)
        assert {(p["access_level"], p["resolved"]["source"]) for p in projects.values()} == {
            ("member", "org_membership")
        }
        admin_projects = self._projects(self._get(), self.organization_membership.id)
        assert {(p["access_level"], p["resolved"]["source"]) for p in admin_projects.values()} == {
            ("admin", "org_admin")
        }

    def test_query_count_does_not_grow_with_members_or_projects(self):
        def query_count() -> int:
            with CaptureQueriesContext(connection) as ctx:
                res = self.client.get("/api/organizations/@current/members/project_access")
            assert res.status_code == status.HTTP_200_OK, res.json()
            return len(ctx.captured_queries)

        query_count()  # warms the per-process caches so the baseline counts only the request
        baseline = query_count()
        for i in range(3):
            user = self._create_user(f"extra-{i}@example.com")
            membership = user.organization_memberships.get(organization=self.organization)
            RoleMembership.objects.create(user=user, role=self.role, organization_member=membership)
        assert query_count() == baseline

        # Each project costs one query for its rules; nothing per (member, project) pair
        Team.objects.create(organization=self.organization, name="Team D")
        assert query_count() == baseline + 1


class TestAccessControlSubjectRuleWrites(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        colleague = self._create_user("colleague@example.com")
        self.colleague_membership = colleague.organization_memberships.get(organization=self.organization)
        self.role = Role.objects.create(name="Engineering", organization=self.organization)
        self.dashboard = Dashboard.objects.create(team=self.team, name="Growth", created_by=self.user)

    def _subject(self, subject: str) -> dict:
        if subject == "member":
            return {"member_id": str(self.colleague_membership.id)}
        if subject == "role":
            return {"role_id": str(self.role.id)}
        return {}

    def _put(self, subject: str, body: dict, **kwargs):
        return self.client.put(f"/api/projects/@current/access_control_{subject}_rules", body, **kwargs)

    @parameterized.expand(
        [
            (f"{subject}_{scope}", subject, scope)
            for subject in ("default", "member", "role")
            for scope in ("project", "resource", "object")
        ]
    )
    def test_writes_a_rule_per_subject_and_scope(self, _name, subject, scope):
        body = {
            "project": {"resource": "project", "resource_id": str(self.team.id), "access_level": "admin"},
            "resource": {"resource": "dashboard", "access_level": "editor"},
            "object": {"resource": "dashboard", "resource_id": str(self.dashboard.id), "access_level": "viewer"},
        }[scope]
        res = self._put(subject, {**body, **self._subject(subject)})
        assert res.status_code == status.HTTP_200_OK, res.json()

        expected_resource_id = {"project": str(self.team.id), "resource": None, "object": str(self.dashboard.id)}[scope]
        row = AccessControl.objects.get(team=self.team, resource=body["resource"])
        assert row.resource_id == expected_resource_id
        assert row.access_level == body["access_level"]
        assert str(row.organization_member_id or "") == self._subject(subject).get("member_id", "")
        assert str(row.role_id or "") == self._subject(subject).get("role_id", "")
        assert res.json() == {
            "resource": body["resource"],
            "resource_id": expected_resource_id,
            "access_level": body["access_level"],
            "member_id": self._subject(subject).get("member_id"),
            "role_id": self._subject(subject).get("role_id"),
        }

    def test_null_level_clears_the_rule_and_clearing_again_is_idempotent(self):
        body = {"resource": "dashboard", "access_level": "viewer", **self._subject("member")}
        assert self._put("member", body).status_code == status.HTTP_200_OK
        assert self._put("member", {**body, "access_level": "editor"}).status_code == status.HTTP_200_OK

        res = self._put("member", {**body, "access_level": None})
        assert res.status_code == status.HTTP_204_NO_CONTENT
        assert not AccessControl.objects.filter(team=self.team, resource="dashboard").exists()
        assert self._put("member", {**body, "access_level": None}).status_code == status.HTTP_204_NO_CONTENT

        entry = self.client.get(
            f"/api/projects/@current/access_control_members?member_id={self.colleague_membership.id}"
        ).json()["results"][0]["resources"]["dashboard"]
        assert entry["access_level"] is None

    @parameterized.expand([("default",), ("member",), ("role",)])
    def test_write_requires_access_control_write_scope(self, subject):
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="read only", secure_value=hash_key_value(key_value), scopes=["access_control:read"]
        )
        res = self._put(
            subject,
            {"resource": "dashboard", "access_level": "viewer", **self._subject(subject)},
            headers={"authorization": f"Bearer {key_value}"},
        )
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert "access_control:write" in res.json()["detail"]

    def test_member_rule_requires_a_visible_member(self):
        res = self._put("member", {"resource": "dashboard", "access_level": "viewer"})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json()["attr"] == "member_id"

        other_org = Organization.objects.create(name="Other org")
        other_user = User.objects.create_and_join(other_org, "other-org-user@posthog.com", None)
        other_membership = OrganizationMembership.objects.get(user=other_user, organization=other_org)
        res = self._put(
            "member",
            {"resource": "dashboard", "access_level": "viewer", "member_id": str(other_membership.id)},
        )
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

        # A plain member in an organization that hides its member list cannot address other members
        self.organization.members_can_see_org_members = False
        self.organization.save()
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self._put("member", {"resource": "dashboard", "access_level": "viewer", **self._subject("member")})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    def test_role_rule_requires_the_role_based_access_feature_and_an_org_role(self):
        other_role = Role.objects.create(name="Other org role", organization=Organization.objects.create(name="O"))
        res = self._put("role", {"resource": "dashboard", "access_level": "viewer", "role_id": str(other_role.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        res = self._put("role", {"resource": "dashboard", "access_level": "viewer", **self._subject("role")})
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert not AccessControl.objects.filter(team=self.team, role=self.role).exists()

    @parameterized.expand(
        [
            ("inheritance_child_without_object", {"resource": "warehouse_table", "access_level": "viewer"}),
            ("organization", {"resource": "organization", "access_level": "admin"}),
            ("project_with_foreign_id", {"resource": "project", "resource_id": "999", "access_level": "admin"}),
            ("project_without_id", {"resource": "project", "access_level": "admin"}),
            ("level_out_of_bounds", {"resource": "dashboard", "access_level": "owner"}),
        ]
    )
    def test_rejects_scopes_that_store_an_inert_rule(self, _name, body):
        res = self._put("default", body)
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert not AccessControl.objects.filter(team=self.team).exists()

    def test_object_rule_on_a_hidden_object_is_404(self):
        owner = User.objects.create_and_join(self.organization, "owner@posthog.com", None)
        hidden = Dashboard.objects.create(team=self.team, name="Confidential", created_by=owner)
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=str(hidden.id),
            access_level="none",
            organization_member=self.organization_membership,
        )
        self._org_membership(OrganizationMembership.Level.MEMBER)
        res = self._put("default", {"resource": "dashboard", "resource_id": str(hidden.id), "access_level": "editor"})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

    def _property_definition(self) -> PropertyDefinition:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL},
        ]
        self.organization.save()
        return PropertyDefinition.objects.create(
            team=self.team, name="salary", property_type="Numeric", type=PropertyDefinition.Type.EVENT
        )

    @parameterized.expand([("default",), ("member",), ("role",)])
    def test_property_rule_per_subject_sets_and_clears(self, subject):
        prop = self._property_definition()
        body = {"resource": "property_definition", "resource_id": str(prop.id), **self._subject(subject)}

        res = self._put(subject, {**body, "access_level": "none"})
        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["access_level"] == "none"
        row = PropertyAccessControl.objects.get(team=self.team, property_definition=prop)
        assert str(row.organization_member_id or "") == self._subject(subject).get("member_id", "")
        assert str(row.role_id or "") == self._subject(subject).get("role_id", "")

        assert self._put(subject, {**body, "access_level": "read"}).status_code == status.HTTP_200_OK
        assert self._put(subject, {**body, "access_level": None}).status_code == status.HTTP_204_NO_CONTENT
        assert not PropertyAccessControl.objects.filter(team=self.team).exists()
        assert self._put(subject, {**body, "access_level": None}).status_code == status.HTTP_204_NO_CONTENT

    def test_property_rule_clear_that_loses_a_race_is_still_a_204(self):
        prop = self._property_definition()
        body = {"resource": "property_definition", "resource_id": str(prop.id), "access_level": None}
        # The rule vanishes between the request and the delete, as a concurrent clear would make it
        with patch(
            "products.access_control.backend.facade.api.delete_property_access_control",
            side_effect=PropertyAccessControlRuleNotFoundError,
        ):
            res = self._put("default", body)
        assert res.status_code == status.HTTP_204_NO_CONTENT

    def test_property_rule_validation(self):
        prop = self._property_definition()
        base = {"resource": "property_definition", "resource_id": str(prop.id)}

        res = self._put("default", {"resource": "property_definition", "access_level": "read"})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        res = self._put("default", {**base, "access_level": "viewer"})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        res = self._put("default", {**base, "resource_id": str(uuid.uuid4()), "access_level": "read"})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()
        # A property name instead of the id, for a set and for a clear
        res = self._put("default", {**base, "resource_id": "salary", "access_level": "read"})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()
        res = self._put("default", {**base, "resource_id": "salary", "access_level": None})
        assert res.status_code == status.HTTP_404_NOT_FOUND, res.json()

        # Property access without role-based access: role rules stay gated like every other scope
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.PROPERTY_ACCESS_CONTROL, "name": AvailableFeature.PROPERTY_ACCESS_CONTROL},
        ]
        self.organization.save()
        res = self._put("role", {**base, "access_level": "read", **self._subject("role")})
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        res = self._put("default", {**base, "access_level": "read"})
        assert res.status_code == status.HTTP_403_FORBIDDEN, res.json()
        assert not PropertyAccessControl.objects.filter(team=self.team).exists()


class TestAccessControlManagedByTerraform(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self.terraform_user = User.objects.create_and_join(
            self.organization, "terraform@example.com", None, level=OrganizationMembership.Level.ADMIN
        )
        self.terraform_membership = OrganizationMembership.objects.get(
            user=self.terraform_user, organization=self.organization
        )
        TeamAccessControlConfig.objects.create(
            team=self.team,
            terraform_managed_by=self.terraform_membership,
            is_managed_by_terraform=True,
            terraform_last_applied_at=now(),
        )

    def _put_default_rule(self):
        return self.client.put(
            "/api/projects/@current/access_control_default_rules",
            {"resource": "dashboard", "access_level": "viewer"},
            format="json",
        )

    @parameterized.expand(
        [
            ("org_admin", OrganizationMembership.Level.ADMIN),
            ("member", OrganizationMembership.Level.MEMBER),
        ]
    )
    def test_everyone_but_the_managing_account_is_refused(self, _name, level):
        self._org_membership(level)
        for response in (
            self._put_global_access_control({"resource": "feature_flag"}),
            self._put_project_access_control(),
            self._put_default_rule(),
        ):
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        # A member is refused by the existing admin check first, so only the admin sees the managed message
        if level == OrganizationMembership.Level.ADMIN:
            assert "managed with Terraform" in self._put_default_rule().json()["detail"]
        assert AccessControl.objects.filter(team=self.team).count() == 0

    def test_the_managing_account_writes_rules_without_a_terraform_user_agent(self):
        self.client.force_login(self.terraform_user)
        assert self._put_global_access_control({"resource": "feature_flag"}).status_code == status.HTTP_200_OK
        assert self._put_default_rule().status_code == status.HTTP_200_OK
        assert AccessControl.objects.filter(team=self.team).count() == 2

    def test_object_rules_are_refused_too(self):
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        response = self.client.put(
            f"/api/projects/@current/dashboards/{dashboard.id}/access_controls", {"access_level": "viewer"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_a_lock_with_no_account_refuses_everyone(self):
        TeamAccessControlConfig.objects.filter(team=self.team).update(terraform_managed_by=None)
        assert self._put_global_access_control({"resource": "feature_flag"}).status_code == status.HTTP_403_FORBIDDEN

    def test_removing_the_terraform_account_disables_the_lock(self):
        self.terraform_membership.delete()
        config = TeamAccessControlConfig.objects.get(team=self.team)
        assert config.terraform_managed_by is None and config.is_managed_by_terraform is False
        assert self._put_global_access_control({"resource": "feature_flag"}).status_code == status.HTTP_200_OK

    def test_turning_the_lock_off_hands_the_rules_back(self):
        assert self.client.get("/api/projects/@current/access_control_defaults").json()["is_managed_by_terraform"]
        TeamAccessControlConfig.objects.filter(team=self.team).update(is_managed_by_terraform=False)
        assert self._put_global_access_control({"resource": "feature_flag"}).status_code == status.HTTP_200_OK
        assert not self.client.get("/api/projects/@current/access_control_defaults").json()["is_managed_by_terraform"]

    @parameterized.expand(
        [
            ("access_control_defaults",),
            ("access_control_roles",),
            ("access_control_members",),
            ("access_control_members?user_type=service_account",),
        ]
    )
    def test_payloads_turn_off_editing_for_everyone_but_the_terraform_account(self, action: str) -> None:
        response = self.client.get(f"/api/projects/@current/{action}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["can_edit"] is False

        self.client.force_login(self.terraform_user)
        body = self.client.get(f"/api/projects/@current/{action}").json()
        assert body["can_edit"] is True

    def test_object_panel_turns_off_editing(self):
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        body = self.client.get(f"/api/projects/@current/dashboards/{dashboard.id}/access_controls").json()
        assert body["user_can_edit_access_levels"] is False

    def test_deleting_a_role_with_rules_in_a_managed_project_is_refused(self):
        role = Role.objects.create(name="Flag editors", organization=self.organization)
        AccessControl.objects.create(team=self.team, resource="feature_flag", access_level="editor", role=role)
        response = self.client.delete(f"/api/organizations/@current/roles/{role.id}")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert Role.objects.filter(id=role.id).exists()

        self.client.force_login(self.terraform_user)
        assert (
            self.client.delete(f"/api/organizations/@current/roles/{role.id}").status_code == status.HTTP_204_NO_CONTENT
        )

    def test_deleting_a_role_without_rules_there_is_allowed(self):
        role = Role.objects.create(name="Unused", organization=self.organization)
        assert (
            self.client.delete(f"/api/organizations/@current/roles/{role.id}").status_code == status.HTTP_204_NO_CONTENT
        )


TERRAFORM_USER_AGENT = "posthog/terraform-provider; version: 1.0.24"


class TestAccessControlTerraformLockAPI(BaseAccessControlTest):
    def setUp(self):
        super().setUp()
        self._org_membership(OrganizationMembership.Level.ADMIN)
        self.url = f"/api/projects/{self.team.id}/access_control_management"
        self.terraform_user = User.objects.create_and_join(
            self.organization, "terraform@example.com", None, level=OrganizationMembership.Level.ADMIN
        )
        self.terraform_key = self._api_key(self.terraform_user)

    def _api_key(self, user: User) -> str:
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=user, label="terraform", secure_value=hash_key_value(key_value), scopes=["*"]
        )
        return key_value

    def _write_rule(self, headers: dict[str, str], resource: str = "feature_flag"):
        return self.client.put(
            f"/api/projects/{self.team.id}/resource_access_controls",
            {"resource": resource, "access_level": "editor"},
            format="json",
            headers=headers,
        )

    def _terraform_write(self, key: str, resource: str = "feature_flag"):
        return self._write_rule({"authorization": f"Bearer {key}", "user-agent": TERRAFORM_USER_AGENT}, resource)

    def _managed_by_user(self) -> User | None:
        config = (
            TeamAccessControlConfig.objects.filter(team=self.team).select_related("terraform_managed_by__user").first()
        )
        return config.terraform_managed_by.user if config and config.terraform_managed_by else None

    def test_a_terraform_write_marks_the_project_with_the_key_owner(self):
        assert self.client.get(self.url).json() == {
            "managed": False,
            "terraform_last_applied_at": None,
            "has_terraform_account": False,
        }

        self.client.logout()
        assert self._terraform_write(self.terraform_key).status_code == status.HTTP_200_OK
        assert self._managed_by_user() == self.terraform_user

        self.client.force_login(self.user)
        body = self.client.get(self.url).json()
        assert body["managed"] is True and body["terraform_last_applied_at"] is not None
        assert self._put_global_access_control({"resource": "dashboard"}).status_code == status.HTTP_403_FORBIDDEN

    def test_an_api_key_without_the_terraform_user_agent_does_not_mark_it(self):
        self.client.logout()
        response = self._write_rule({"authorization": f"Bearer {self.terraform_key}"})
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._managed_by_user() is None

    def test_a_session_with_the_terraform_user_agent_does_not_mark_it(self):
        response = self._write_rule({"user-agent": TERRAFORM_USER_AGENT})
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._managed_by_user() is None

    def test_another_terraform_account_takes_over(self):
        self.client.logout()
        self._terraform_write(self.terraform_key)
        rotated_user = User.objects.create_and_join(
            self.organization, "terraform-rotated@example.com", None, level=OrganizationMembership.Level.ADMIN
        )
        response = self._terraform_write(self._api_key(rotated_user), resource="dashboard")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._managed_by_user() == rotated_user

    def test_turning_it_off_hands_the_rules_back(self):
        self.client.logout()
        self._terraform_write(self.terraform_key)
        self.client.force_login(self.user)

        response = self.client.put(self.url, {"managed": False}, format="json")
        assert response.json()["managed"] is False
        assert response.json()["terraform_last_applied_at"] is not None
        assert self._put_global_access_control({"resource": "dashboard"}).status_code == status.HTTP_200_OK
        assert self._managed_by_user() == self.terraform_user

    def test_turning_it_back_on_locks_to_the_terraform_account(self):
        self.client.logout()
        self._terraform_write(self.terraform_key)
        self.client.force_login(self.user)
        self.client.put(self.url, {"managed": False}, format="json")

        response = self.client.put(self.url, {"managed": True}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["managed"] is True
        assert self._managed_by_user() == self.terraform_user
        assert self._put_global_access_control({"resource": "dashboard"}).status_code == status.HTTP_403_FORBIDDEN

    def test_enabling_before_the_first_terraform_write_locks_everyone_out_until_it(self):
        response = self.client.put(self.url, {"managed": True}, format="json")
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["managed"] is True
        assert response.json()["has_terraform_account"] is False
        assert self._put_global_access_control({"resource": "dashboard"}).status_code == status.HTTP_403_FORBIDDEN

        self.client.logout()
        assert self._terraform_write(self.terraform_key).status_code == status.HTTP_200_OK
        assert self._managed_by_user() == self.terraform_user

    def test_a_terraform_write_turns_it_back_on(self):
        self.client.logout()
        self._terraform_write(self.terraform_key)
        self.client.force_login(self.user)
        self.client.put(self.url, {"managed": False}, format="json")

        self.client.logout()
        self._terraform_write(self.terraform_key, resource="dashboard")
        self.client.force_login(self.user)
        assert self.client.get(self.url).json()["managed"] is True

    def test_a_member_can_read_but_not_turn_it_off(self):
        self._org_membership(OrganizationMembership.Level.MEMBER)
        assert self.client.get(self.url).status_code == status.HTTP_200_OK
        assert self.client.put(self.url, {"managed": False}, format="json").status_code == status.HTTP_403_FORBIDDEN
