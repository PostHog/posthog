from datetime import timedelta

from posthog.test.base import APIBaseTest
from unittest.mock import Mock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models import Organization, OrganizationMembership, SharingConfiguration, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.scoping import team_scope

from products.access_control.backend.models.access_control import AccessControl
from products.alerts.backend.models.alert import AlertConfiguration
from products.alerts_platform.backend.facade import testing as platform_testing
from products.dashboards.backend.models.dashboard import Dashboard
from products.mcp_store.backend.agents import get_built_in_agent
from products.mcp_store.backend.models import MCPGatewayServer, MCPServerInstallation, MCPServiceAccountServerAccess
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight
from products.session_replay.backend.facade.testing import create_recording_row


class TestOrganizationOffboarding(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.departing = User.objects.create_and_join(self.organization, "departing@example.com", None)
        self.url = f"/api/organizations/@current/members/{self.departing.uuid}/"

    def test_review_uses_publisher_with_creator_fallback_only_when_unknown(self) -> None:
        second_team = Team.objects.create(organization=self.organization, name="Second project")
        owned = Dashboard.objects.create(team=second_team, created_by=self.departing, name="Product overview")
        shared = Dashboard.objects.create(team=self.team, created_by=self.user, name="Weekly acquisition")
        for dashboard in (owned, shared):
            SharingConfiguration.objects.create(
                team=dashboard.team,
                dashboard=dashboard,
                enabled=True,
                password_required=dashboard == owned,
                shared_by=self.departing if dashboard == shared else None,
            )
        reshared = Dashboard.objects.create(team=self.team, created_by=self.departing)
        SharingConfiguration.objects.create(team=self.team, dashboard=reshared, enabled=True, shared_by=self.user)
        history_only = Dashboard.objects.create(team=self.team, created_by=self.user)
        SharingConfiguration.objects.create(team=self.team, dashboard=history_only, enabled=True)
        ActivityLog.objects.create(
            team_id=self.team.pk,
            user=self.departing,
            scope="Dashboard",
            activity="sharing enabled",
            item_id=str(history_only.pk),
        )
        inactive = Dashboard.objects.create(team=self.team, created_by=self.departing)
        SharingConfiguration.objects.create(team=self.team, dashboard=inactive, enabled=False)
        expired = Dashboard.objects.create(team=self.team, created_by=self.departing)
        SharingConfiguration.objects.create(
            team=self.team, dashboard=expired, enabled=True, expires_at=timezone.now() - timedelta(seconds=1)
        )
        response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        assert {(item["name"], item["team_id"]) for item in response.json()} == {
            ("Product overview", second_team.pk),
            ("Weekly acquisition", self.team.pk),
        }
        assert all("token" not in str(item) for item in response.json())
        assert {item["name"]: item["password_protected"] for item in response.json()} == {
            "Product overview": True,
            "Weekly acquisition": False,
        }
        assert {item["url"] for item in response.json()} == {
            f"/project/{second_team.pk}/dashboard/{owned.pk}",
            f"/project/{self.team.pk}/dashboard/{shared.pk}",
        }

    def test_preview_query_count_does_not_grow_with_insights(self) -> None:
        insight = Insight.objects.create(team=self.team, created_by=self.departing, name="First insight")
        SharingConfiguration.objects.create(team=self.team, insight=insight, enabled=True)
        self.client.get(self.url + "offboarding_preview/")
        with CaptureQueriesContext(connection) as first:
            response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        assert len(response.json()) == 1
        for index in range(2):
            insight = Insight.objects.create(team=self.team, created_by=self.departing, name=f"Insight {index}")
            SharingConfiguration.objects.create(team=self.team, insight=insight, enabled=True)
        with CaptureQueriesContext(connection) as expanded:
            response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        assert len(response.json()) == 3
        assert len(expanded) == len(first)

    def test_removal_preserves_all_dashboard_tokens_and_other_members_links(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.departing, is_shared=True)
        shares = [SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)]
        shares.append(
            SharingConfiguration.objects.create(
                team=self.team, dashboard=dashboard, enabled=True, expires_at=timezone.now() + timedelta(minutes=5)
            )
        )
        other = Dashboard.objects.create(team=self.team, created_by=self.user)
        other_share = SharingConfiguration.objects.create(team=self.team, dashboard=other, enabled=True)
        response = self.client.delete(self.url)
        assert response.status_code == 204
        assert not OrganizationMembership.objects.filter(user=self.departing, organization=self.organization).exists()
        for share in shares:
            share.refresh_from_db()
            assert share.enabled
        dashboard.refresh_from_db()
        other_share.refresh_from_db()
        assert dashboard.is_shared
        assert other_share.enabled

    def test_admin_can_disable_selected_dashboards(self) -> None:
        kept = Dashboard.objects.create(team=self.team, created_by=self.departing)
        disabled = Dashboard.objects.create(team=self.team, created_by=self.departing)
        kept_share = SharingConfiguration.objects.create(team=self.team, dashboard=kept, enabled=True)
        disabled_share = SharingConfiguration.objects.create(team=self.team, dashboard=disabled, enabled=True)
        response = self.client.patch(
            f"/api/projects/{self.team.pk}/dashboards/{disabled.pk}/sharing",
            {"enabled": False},
            format="json",
        )
        assert response.status_code == 200
        assert OrganizationMembership.objects.filter(user=self.departing, organization=self.organization).exists()
        disabled_share.refresh_from_db()
        assert not disabled_share.enabled
        response = self.client.delete(self.url)
        assert response.status_code == 204
        kept_share.refresh_from_db()
        disabled_share.refresh_from_db()
        assert kept_share.enabled
        assert not disabled_share.enabled

    def test_review_and_cleanup_are_scoped_to_organization(self) -> None:
        other_team = Team.objects.create(organization=Organization.objects.create(name="Other organization"))
        dashboard = Dashboard.objects.create(team=other_team, created_by=self.departing)
        share = SharingConfiguration.objects.create(team=other_team, dashboard=dashboard, enabled=True)
        assert self.client.get(self.url + "offboarding_preview/").json() == []
        assert self.client.delete(self.url).status_code == 204
        share.refresh_from_db()
        assert share.enabled

    def test_member_cannot_review_or_remove_another_member(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        assert self.client.get(self.url + "offboarding_preview/").status_code == 403
        assert self.client.delete(self.url).status_code == 403

    def test_self_removal_preserves_public_links(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, is_shared=True)
        share = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        url = f"/api/organizations/@current/members/{self.user.uuid}/"
        response = self.client.delete(url)
        assert response.status_code == 204
        share.refresh_from_db()
        dashboard.refresh_from_db()
        assert share.enabled
        assert dashboard.is_shared
        assert not OrganizationMembership.objects.filter(user=self.user, organization=self.organization).exists()

    @parameterized.expand([("dashboard",), ("insight",), ("notebook",)])
    @patch("posthog.api.sharing.export_asset_for_opengraph")
    def test_publishers_survive_rotation_without_activity_history(self, kind: str, _export: object) -> None:
        models: dict[str, type[Dashboard] | type[Insight] | type[Notebook]] = {
            "dashboard": Dashboard,
            "insight": Insight,
            "notebook": Notebook,
        }
        resource = models[kind].objects.create(team=self.team, created_by=self.user)
        lookup_id = resource.short_id if isinstance(resource, Notebook) else resource.pk
        route = "notebooks" if kind == "notebook" else f"{kind}s"
        self.client.force_login(self.departing)
        response = self.client.patch(
            f"/api/projects/{self.team.pk}/{route}/{lookup_id}/sharing/", {"enabled": True}, format="json"
        )
        assert response.status_code == 200
        share = SharingConfiguration.objects.get(team=self.team, **{kind: resource})
        assert share.shared_by_id == self.departing.pk
        rotated = share.rotate_access_token()
        assert rotated.shared_by_id == self.departing.pk
        ActivityLog.objects.filter(team_id=self.team.pk, user=self.departing).delete()
        self.client.force_login(self.user)
        response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == [f"public_link:{kind}:{self.team.pk}:{resource.pk}"]

    def test_review_and_disable_all_public_resource_kinds(self) -> None:
        insight = Insight.objects.create(team=self.team, created_by=self.departing, name="Weekly trends")
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, title="Analysis")
        create_recording_row(team_id=self.team.pk, session_id="offboarding-test-recording")
        insight_share = SharingConfiguration.objects.create(
            team=self.team, insight=insight, enabled=True, password_required=True
        )
        notebook_share = SharingConfiguration.objects.create(
            team=self.team, notebook=notebook, enabled=True, password_required=True, shared_by=self.departing
        )
        recording_share = SharingConfiguration.objects.create(
            team=self.team, recording_id="offboarding-test-recording", enabled=True, shared_by=self.departing
        )
        grace_share = SharingConfiguration.objects.create(
            team=self.team,
            notebook=notebook,
            enabled=True,
            password_required=True,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        deleted = Insight.objects.create(team=self.team, created_by=self.departing, deleted=True)
        SharingConfiguration.objects.create(team=self.team, insight=deleted, enabled=True)
        other = Notebook.objects.create(team=self.team, created_by=self.user)
        unrelated_share = SharingConfiguration.objects.create(team=self.team, notebook=other, enabled=True)
        response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        review = {item["kind"]: item for item in response.json()}
        assert set(review) == {"insight", "notebook", "recording"}
        assert review["insight"]["password_protected"]
        assert review["notebook"]["password_protected"]
        assert not review["recording"]["password_protected"]
        assert review["insight"]["url"] == f"/project/{self.team.pk}/insights/{insight.short_id}"
        assert review["notebook"]["url"] == f"/project/{self.team.pk}/notebooks/{notebook.short_id}"
        assert review["recording"]["url"] == f"/project/{self.team.pk}/replay/offboarding-test-recording"
        grace_share.password_required = False
        grace_share.save(update_fields=["password_required"])
        review = {item["kind"]: item for item in self.client.get(self.url + "offboarding_preview/").json()}
        assert not review["notebook"]["password_protected"]
        for kind, path in (("notebook", "notebooks"), ("recording", "session_recordings")):
            response = self.client.patch(
                f"/api/projects/{self.team.pk}/{path}/{review[kind]['resource_id']}/sharing",
                {"enabled": False},
                format="json",
            )
            assert response.status_code == 200
        response = self.client.delete(self.url)
        assert response.status_code == 204
        insight_share.refresh_from_db()
        assert insight_share.enabled
        for share in (notebook_share, grace_share, recording_share):
            share.refresh_from_db()
            assert not share.enabled
        unrelated_share.refresh_from_db()
        assert unrelated_share.enabled

    def test_preview_lists_created_active_alerts_and_removal_preserves_them(self) -> None:
        insight = Insight.objects.create(team=self.team, created_by=self.departing)
        kept = AlertConfiguration.objects.create(
            team=self.team, insight=insight, created_by=self.departing, name="Keep"
        )
        disabled = AlertConfiguration.objects.create(
            team=self.team, insight=insight, created_by=self.departing, name="Disabled", enabled=False
        )
        unrelated = AlertConfiguration.objects.create(
            team=self.team, insight=insight, created_by=self.user, name="Other"
        )
        kept.subscribed_users.add(self.user)
        with team_scope(self.team.id):
            native = platform_testing.create_configuration(
                team_id=self.team.id,
                name="No insight row",
                source_kind="insight",
                source_config={"insight_id": insight.id},
                check_interval_minutes=1440,
                owner="platform",
                legacy_configuration_id=None,
                created_by=self.departing,
            )
            platform_testing.create_configuration(
                team_id=self.team.id,
                name="On a deleted insight",
                source_kind="insight",
                source_config={"insight_id": Insight.objects.create(team=self.team, deleted=True).id},
                check_interval_minutes=1440,
                owner="platform",
                legacy_configuration_id=None,
                created_by=self.departing,
            )
        response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        assert sorted(item["id"] for item in response.json()) == sorted([f"alert:{kept.pk}", f"alert:{native.id}"])
        assert response.json()[0]["kind"] == "alert"
        assert self.client.delete(self.url).status_code == 204
        kept.refresh_from_db()
        disabled.refresh_from_db()
        unrelated.refresh_from_db()
        assert kept.enabled
        assert not disabled.enabled
        assert unrelated.enabled
        assert kept.subscribed_users.filter(pk=self.user.pk).exists()

    def test_preview_lists_mcp_connections_that_teammates_and_agents_lose(self) -> None:
        server = MCPGatewayServer.objects.for_team(self.team.id).create(
            team_id=self.team.id, name="Linear", url="https://mcp.linear.example.com/mcp"
        )
        own_connection = MCPServerInstallation.objects.create(
            team=self.team, user=self.departing, scope="personal", url=server.url, gateway_server=server
        )
        MCPServerInstallation.objects.create(
            team=self.team, user=self.departing, scope="shared", display_name="Notion", url="https://n.example.com/mcp"
        )
        MCPServerInstallation.objects.create(
            team=self.team, user=self.user, scope="shared", display_name="Teammate's", url="https://t.example.com/mcp"
        )
        support, scout = get_built_in_agent(self.team.id, "support"), get_built_in_agent(self.team.id, "scout")
        assert support is not None and scout is not None
        for agent, scope in ((support, "team"), (scout, "personal")):
            MCPServiceAccountServerAccess.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                user=self.departing,
                service_account=agent,
                gateway_server=server,
                installation=own_connection,
                scope=scope,
            )

        response = self.client.get(self.url + "offboarding_preview/")

        assert response.status_code == 200
        assert {(item["kind"], item["name"], item["agent_name"], item["server_url"]) for item in response.json()} == {
            ("mcp_shared_connection", "Notion", None, "https://n.example.com/mcp"),
            ("mcp_agent_grant", "Linear", support.name, server.url),
        }

    def test_self_leave_lists_only_mcp_connections_and_preserves_links_in_all_projects(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        hidden_team = Team.objects.create(organization=self.organization, name="Private project")
        AccessControl.objects.create(
            team=hidden_team, resource="project", resource_id=str(hidden_team.pk), access_level="none"
        )
        visible = Dashboard.objects.create(team=self.team, created_by=self.departing)
        hidden = Dashboard.objects.create(team=hidden_team, created_by=self.departing)
        for dashboard in (visible, hidden):
            SharingConfiguration.objects.create(team=dashboard.team, dashboard=dashboard, enabled=True)
        MCPServerInstallation.objects.create(
            team=self.team, user=self.departing, scope="shared", display_name="Notion", url="https://n.example.com/mcp"
        )
        assert len(self.client.get(self.url + "offboarding_preview/").json()) == 3
        self.client.force_login(self.departing)
        response = self.client.get(self.url + "offboarding_preview/")
        assert response.status_code == 200
        assert [(item["kind"], item["name"]) for item in response.json()] == [("mcp_shared_connection", "Notion")]
        assert self.client.delete(self.url).status_code == 204
        assert SharingConfiguration.objects.filter(dashboard__in=[visible, hidden], enabled=True).count() == 2

    def test_confirming_removal_preserves_current_sharing(self) -> None:
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.departing, is_shared=True)
        share = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        assert self.client.delete(self.url).status_code == 204
        share.refresh_from_db()
        assert share.enabled

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_immediate_sharing_changes_can_be_reversed_without_reviving_old_tokens(self, _export: Mock) -> None:
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.departing, is_shared=True)
        current = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        grace = SharingConfiguration.objects.create(
            team=self.team, dashboard=dashboard, enabled=True, expires_at=timezone.now() + timedelta(minutes=5)
        )
        expired = SharingConfiguration.objects.create(
            team=self.team, dashboard=dashboard, enabled=False, expires_at=timezone.now() - timedelta(minutes=5)
        )
        payload = {"enabled": False}
        assert (
            self.client.patch(
                f"/api/projects/{self.team.pk}/dashboards/{dashboard.pk}/sharing", payload, format="json"
            ).status_code
            == 200
        )
        assert not SharingConfiguration.objects.filter(team=self.team, dashboard=dashboard, enabled=True).exists()
        payload["enabled"] = True
        assert (
            self.client.patch(
                f"/api/projects/{self.team.pk}/dashboards/{dashboard.pk}/sharing", payload, format="json"
            ).status_code
            == 200
        )
        current.refresh_from_db()
        dashboard.refresh_from_db()
        grace.refresh_from_db()
        expired.refresh_from_db()
        assert current.enabled
        assert current.shared_by_id == self.user.pk
        assert dashboard.is_shared
        assert not grace.enabled
        assert not expired.enabled
        assert OrganizationMembership.objects.filter(user=self.departing, organization=self.organization).exists()
        assert ActivityLog.objects.filter(
            team_id=self.team.pk, scope="Dashboard", item_id=str(dashboard.pk), activity="sharing enabled"
        ).exists()
