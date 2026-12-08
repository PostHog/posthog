import json
from collections.abc import Callable
from datetime import timedelta
from functools import wraps
from typing import Any
from urllib.parse import quote

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, Mock, patch

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpResponse
from django.utils import timezone
from django.utils.timezone import now

from parameterized import param, parameterized
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from posthog.api.property_filter_access_gate import table_blocking_property_filters
from posthog.api.query_access_check import denied_query_resources
from posthog.api.sharing import (
    SHARING_RESOURCE_ACCESS_CHECKS,
    _assert_every_shareable_resource_is_gated,
    _log_share_password_attempt,
    check_can_access_sharing_configuration,
    shared_url_as_png,
)
from posthog.api.sharing_publish_gate import check_can_add_insight_to_dashboard, dashboard_filter_leaves
from posthog.auth import SharingPasswordProtectedAuthentication
from posthog.constants import AvailableFeature
from posthog.jwt import PosthogJwtAudience, decode_jwt
from posthog.models import ActivityLog, OrganizationMembership, Team
from posthog.models.data_color_theme import DataColorTheme
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.share_password import SharePassword
from posthog.models.sharing_configuration import SharingConfiguration
from posthog.models.user import User
from posthog.test.authentication_checks import covers_authentication
from posthog.test.insight_queries import browser_filtered_pageview_query
from posthog.test.warehouse_access import WAREHOUSE_ACCESS_CONTROL_FLAG, deny_warehouse_table_to_member

from products.access_control.backend.models.access_control import AccessControl
from products.access_control.backend.models.property_access_control import PropertyAccessControl
from products.actions.backend.facade.testing import create_action
from products.alerts.backend.models.alert import AlertConfiguration
from products.cohorts.backend.models.cohort import Cohort
from products.dashboards.backend.access import DashboardAccessMethod
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import ButtonTile, DashboardTile, Text
from products.dashboards.backend.models.dashboard_widget import DashboardWidget
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.event_definitions.backend.models import PropertyDefinition
from products.exports.backend.models.exported_asset import ExportedAsset, get_render_access_token
from products.notebooks.backend.models import Notebook
from products.product_analytics.backend.facade.models import Insight, InsightVariable
from products.subscriptions.backend.facade.testing import create_subscription


def mock_exporter_template(test_func):
    """
    Decorator to mock render_template for sharing tests.

    This provides a simplified version of the exporter template that always includes
    the exported_data in both window.POSTHOG_EXPORTED_DATA and the response body,
    simulating what the actual built exporter.html template would do.
    """

    @wraps(test_func)
    def wrapper(self, *args, **kwargs):
        def mock_render_side_effect(template_name, request, context, **kwargs):
            from django.http import HttpResponse

            if template_name == "exporter.html" and context and context.get("exported_data"):
                exported_data_str = context["exported_data"]
                # Create a simplified version of the exporter template
                html_content = f"""<!doctype html>
<html>
    <head>
        <script id="posthog-exported-data" type="application/json">{exported_data_str}</script>
        <script>
            try {{
                window.POSTHOG_EXPORTED_DATA = JSON.parse(
                    JSON.parse(document.getElementById('posthog-exported-data').textContent)
                );
            }} catch (e) {{
                console.error('Failed to parse exported data:', e);
                window.POSTHOG_EXPORTED_DATA = {{}};
            }}
        </script>
    </head>
    <body>
        <div>{exported_data_str}</div>
        <div id="root"></div>
    </body>
</html>"""
                return HttpResponse(html_content)
            else:
                # For non-exporter templates, return a simple response
                return HttpResponse('<html><body>{"dashboard": "content"}</body></html>')

        with patch("posthog.api.sharing.render_template") as mock_render_template:
            mock_render_template.side_effect = mock_render_side_effect
            return test_func(self, *args, **kwargs)

    return wrapper


def _exported_data(response: HttpResponse) -> dict:
    html = response.content.decode()
    marker = '<script id="posthog-exported-data" type="application/json">'
    start = html.index(marker) + len(marker)
    end = html.index("</script>", start)
    encoded_data = json.loads(html[start:end])
    return json.loads(encoded_data) if isinstance(encoded_data, str) else encoded_data


@parameterized.expand(
    [
        ["http://localhost:8000/something", "http://localhost:8000/something.png"],
        [
            "http://localhost:8000/something?query=string",
            "http://localhost:8000/something.png?query=string",
        ],
        [
            "http://localhost:8000/something?query=string&another=one",
            "http://localhost:8000/something.png?query=string&another=one",
        ],
        [
            "http://localhost:8000/something?query=string&another=one#withhash",
            "http://localhost:8000/something.png?query=string&another=one#withhash",
        ],
        [
            "http://localhost:8000/something#withhash",
            "http://localhost:8000/something.png#withhash",
        ],
    ]
)
def test_shared_image_alternative(url: str, expected_url: str) -> None:
    assert shared_url_as_png(url) == expected_url


class TestSharing(APIBaseTest):
    dashboard: Dashboard = None  # type: ignore
    insight: Insight = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.dashboard = Dashboard.objects.create(team=cls.team, name="example dashboard", created_by=cls.user)
        cls.insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=cls.team,
            created_by=cls.user,
        )

    @time_machine.travel("2022-01-01", tick=False)
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_gets_sharing_config(self, patched_exporter_task: Mock):
        assert SharingConfiguration.objects.count() == 0

        # First get the initial config (not saved yet)
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing")
        assert SharingConfiguration.objects.count() == 0
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data == {
            "access_token": data["access_token"],
            "created_at": None,
            "enabled": False,
            "password_required": False,
            "settings": None,
            "share_passwords": [],
            "user_access_level": "editor",
            "has_relevant_access_controls": False,
        }

    @parameterized.expand(
        [
            param("dashboard", resource="dashboard"),
            param("notebook", resource="notebook", shared_resource="notebook"),
            param("insight", resource="insight", shared_resource="insight"),
            param("project", resource="project"),
            param("source", resource="external_data_source"),
            param("warehouse_objects", resource="warehouse_objects"),
            param("table", resource="warehouse_table"),
            param("table_object", resource="warehouse_table", resource_id="example-object"),
            param("view", resource="warehouse_view"),
            param("property", resource="property_definition"),
            param("no_rules", expected=False),
            param("unrelated_rules", resource="feature_flag", expected=False),
            param("unavailable_feature", resource="dashboard", entitled=False, expected=False),
            param("other_team", resource="dashboard", other_team=True, expected=False),
            param("other_team_property", resource="property_definition", other_team=True, expected=False),
        ]
    )
    def test_sharing_config_reports_relevant_access_controls(
        self,
        _name: str,
        *,
        resource: str | None = None,
        resource_id: str | None = None,
        shared_resource: str = "dashboard",
        entitled: bool = True,
        other_team: bool = False,
        expected: bool = True,
    ) -> None:
        self.organization.available_product_features = (
            [{"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}] if entitled else []
        )
        self.organization.save()
        rule_team = Team.objects.create(organization=self.organization) if other_team else self.team
        if resource == "property_definition":
            definition = PropertyDefinition.objects.create(
                team=rule_team, name="example_property", type=PropertyDefinition.Type.EVENT
            )
            PropertyAccessControl.objects.create(team=rule_team, property_definition=definition, access_level="none")
        elif resource:
            AccessControl.objects.create(
                team=rule_team,
                resource=resource,
                resource_id=resource_id,
                access_level="viewer",
            )

        if shared_resource == "notebook":
            notebook = Notebook.objects.create(team=self.team, created_by=self.user)
            url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/sharing"
        elif shared_resource == "insight":
            url = f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing"
        else:
            url = f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing"
        response = self.client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["has_relevant_access_controls"] is expected

    @parameterized.expand(
        [
            ("shared", "/shared/{token}", DashboardAccessMethod.SHARED),
            ("embedded", "/embedded/{token}", DashboardAccessMethod.EMBEDDED),
        ]
    )
    @patch("products.dashboards.backend.access.record_dashboard_access")
    @mock_exporter_template
    def test_shared_dashboard_records_access_method(
        self,
        _name: str,
        path: str,
        expected_access_method: DashboardAccessMethod,
        mock_record_access: Mock,
    ) -> None:
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        config = SharingConfiguration.objects.create(team=self.team, dashboard=self.dashboard, enabled=True)

        response = self.client.get(path.format(token=config.access_token))

        assert response.status_code == status.HTTP_200_OK
        mock_record_access.assert_called_once_with(expected_access_method)
        exported_data = TestSharedCohortInlining._parse_exported_data(response.content.decode())
        assert exported_data["dashboard"]["last_accessed_at"] is not None

    @parameterized.expand(["shared_dashboard", "shared", "embedded"])
    def test_shared_password_submission_outside_management_ip_policy(self, route: str) -> None:
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        config = SharingConfiguration.objects.create(
            team=self.team, dashboard=self.dashboard, enabled=True, password_required=True
        )
        _, password = SharePassword.create_password(sharing_configuration=config, created_by=self.user)
        url = f"/{route}/{config.access_token}"

        incorrect = self.client.post(url, {"password": "incorrect-password"})
        correct = self.client.post(url, {"password": password})

        assert incorrect.status_code == status.HTTP_401_UNAUTHORIZED, incorrect.content
        assert correct.status_code == status.HTTP_200_OK, correct.content
        assert correct.json()["shareToken"]

    @patch("posthog.api.sharing.render_template")
    @covers_authentication(SharingPasswordProtectedAuthentication)
    def test_password_protected_dashboard_does_not_add_social_metadata(self, mock_render_template: Mock) -> None:
        sharing_configuration = SharingConfiguration.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            enabled=True,
            password_required=True,
        )
        share_password, _ = SharePassword.create_password(
            sharing_configuration=sharing_configuration,
            created_by=self.user,
        )
        mock_render_template.return_value = HttpResponse("")
        share_url = f"/shared_dashboard/{sharing_configuration.access_token}"

        unlock_response = self.client.get(share_url)

        assert unlock_response.status_code == status.HTTP_200_OK
        assert mock_render_template.call_args.kwargs["context"]["add_safe_og_tags"] == self.dashboard
        assert mock_render_template.call_args.kwargs["context"]["add_og_tags"] is None

        self.client.cookies["posthog_sharing_token"] = sharing_configuration.generate_password_protected_token(
            share_password
        )

        response = self.client.get(share_url)

        assert response.status_code == status.HTTP_200_OK
        assert mock_render_template.call_args.kwargs["context"]["add_safe_og_tags"] == self.dashboard
        assert mock_render_template.call_args.kwargs["context"]["add_og_tags"] is False

    @time_machine.travel("2022-01-01", tick=False)
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_does_not_change_token_when_toggling_enabled_state(self, patched_exporter_task: Mock):
        assert SharingConfiguration.objects.count() == 0
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        initial_data = response.json()
        assert SharingConfiguration.objects.count() == 1
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing")
        assert response.json() == {
            "access_token": initial_data["access_token"],
            "created_at": "2022-01-01T00:00:00Z",
            "enabled": True,
            "password_required": False,
            "settings": None,
            "share_passwords": [],
            "user_access_level": "editor",
            "has_relevant_access_controls": False,
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": False},
        )
        assert response.json() == {
            "access_token": initial_data["access_token"],
            "created_at": "2022-01-01T00:00:00Z",
            "enabled": False,
            "password_required": False,
            "settings": None,
            "share_passwords": [],
            "user_access_level": "editor",
            "has_relevant_access_controls": False,
        }

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_can_edit_enabled_state(self, patched_exporter_task: Mock):
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        data = response.json()
        assert response.status_code == status.HTTP_200_OK
        assert data["enabled"]
        assert SharingConfiguration.objects.get(dashboard=self.dashboard).shared_by_id == self.user.id

        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}")

        assert response.json()["is_shared"]
        assert ActivityLog.objects.filter(scope="SharingConfiguration").count() == 0

        self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": False},
        )

        dashboard_sharing_logs = ActivityLog.objects.filter(
            scope="Dashboard", activity__in=["sharing enabled", "sharing disabled"]
        ).order_by("created_at")
        assert [(x.activity, x.user_id) for x in dashboard_sharing_logs] == [
            ("sharing enabled", self.user.id),
            ("sharing disabled", self.user.id),
        ]

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_resharing_replaces_publisher_but_other_edits_preserve_it(self, _export: Mock) -> None:
        other = User.objects.create_and_join(self.organization, "publisher@example.com", None)
        configuration = SharingConfiguration.objects.create(
            team=self.team, dashboard=self.dashboard, enabled=True, shared_by=other
        )
        url = f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing"
        payloads: list[dict[str, object]] = [{"settings": {}}, {"enabled": False}]
        for payload in payloads:
            assert self.client.patch(url, payload, format="json").status_code == 200
            configuration.refresh_from_db()
            assert configuration.shared_by_id == other.id
        assert self.client.patch(url, {"enabled": True}, format="json").status_code == 200
        configuration.refresh_from_db()
        assert configuration.shared_by_id == self.user.id

    @parameterized.expand([("insight", "Insight"), ("notebook", "Notebook")])
    @patch("posthog.api.sharing.export_asset_for_opengraph")
    def test_settings_edits_do_not_log_publishing(self, kind: str, scope: str, _export: Mock) -> None:
        resource = self.insight if kind == "insight" else Notebook.objects.create(team=self.team, created_by=self.user)
        identifier = resource.short_id if isinstance(resource, Notebook) else resource.pk
        url = f"/api/projects/{self.team.id}/{kind}s/{identifier}/sharing"
        assert self.client.patch(url, {"enabled": True}, format="json").status_code == 200
        logs = ActivityLog.objects.filter(scope=scope, item_id=str(identifier), activity="sharing enabled")
        assert logs.count() == 1
        detail = logs.get().detail
        assert detail is not None
        assert detail["changes"][0]["before"] is False
        assert self.client.patch(url, {"settings": {}}, format="json").status_code == 200
        assert logs.count() == 1

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_can_edit_enabled_state_for_insight(self, patched_exporter_task: Mock):
        assert ActivityLog.objects.filter(scope="SharingConfiguration").count() == 0

        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing",
            {"enabled": True},
        )
        data = response.json()
        assert response.status_code == status.HTTP_200_OK
        assert data["enabled"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing",
            {"enabled": False},
        )
        data = response.json()
        assert response.status_code == status.HTTP_200_OK
        assert data["enabled"] is False

        insight_logs = ActivityLog.objects.filter(scope="Insight").order_by("created_at")
        assert [x.activity for x in list(insight_logs)] == [
            "sharing enabled",
            "exported for opengraph image",
            "sharing disabled",
        ]

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_exports_image_when_sharing(self, patched_exporter_task: Mock):
        assert ExportedAsset.objects.count() == 0

        self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )

        assert ExportedAsset.objects.count() == 1
        asset = ExportedAsset.objects.first()
        assert asset is not None
        assert asset.export_format == "image/png"

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_should_adopt_legacy_share_token_on_read_without_enabling(self, patched_exporter_task: Mock):
        dashboard = Dashboard.objects.create(team=self.team, name="example dashboard", created_by=self.user)
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing")
        initial_token = response.json()["access_token"]
        assert initial_token
        assert not response.json()["enabled"]

        dashboard.share_token = "my_test_token"
        dashboard.is_shared = True
        dashboard.save()

        # A read adopts the legacy token onto the config, but must not turn sharing on: a stale
        # legacy is_shared=True can never make a private dashboard public without an explicit PATCH.
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing")
        data = response.json()
        assert data["access_token"] == "my_test_token"
        assert not data["enabled"]

        dashboard.share_token = None
        dashboard.is_shared = False
        dashboard.save()

        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing")
        data = response.json()
        assert data["access_token"] == "my_test_token"
        assert not data["enabled"]

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_read_does_not_enable_sharing_from_stale_legacy_is_shared(self, _patched_exporter_task: Mock):
        # An active (disabled) config exists with one token while the dashboard still carries a stale
        # legacy share_token + is_shared=True pointing at a different token. Reading the sharing config
        # must never persist enabled=True: a plain GET can't make a private dashboard publicly reachable.
        dashboard = Dashboard.objects.create(team=self.team, name="critical dashboard", created_by=self.user)
        active_config = SharingConfiguration.objects.create(
            team=self.team,
            dashboard=dashboard,
            enabled=False,
            access_token="active_token",
        )
        dashboard.share_token = "stale_legacy_token"
        dashboard.is_shared = True
        dashboard.save(update_fields=["share_token", "is_shared"])

        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing")

        assert response.status_code == status.HTTP_200_OK
        assert not response.json()["enabled"]
        active_config.refresh_from_db()
        assert active_config.enabled is False
        # No active config for this dashboard may end up enabled off the back of a read.
        assert not SharingConfiguration.objects.filter(
            dashboard=dashboard, expires_at__isnull=True, enabled=True
        ).exists()

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_should_not_be_affected_by_collaboration_rules(self, _patched_exporter_task: Mock):
        other_user = User.objects.create_and_join(self.organization, "a@x.com", None)
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="example dashboard",
            created_by=other_user,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing",
            {"enabled": True},
        )

        assert response.status_code == 200

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_should_not_get_deleted_item(self, _patched_exporter_task: Mock):
        dashboard = Dashboard.objects.create(
            team=self.team,
            name="example dashboard",
            created_by=self.user,
            share_token="my_test_token",
            is_shared=True,
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing",
            {"enabled": True},
        )
        response = self.client.get(f"/shared_dashboard/my_test_token")
        assert response.status_code == 200
        response = self.client.patch(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}", {"deleted": True})
        assert response.status_code == 200
        response = self.client.get(f"/shared_dashboard/my_test_token")
        assert response.status_code == 404

    @parameterized.expand(
        [
            "/exporter/something.png?token=my_test_token",
            "/shared_dashboard/something.png?token=my_test_token",
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("posthog.api.sharing.asset_for_token")
    def test_can_get_shared_dashboard_asset_with_no_content_but_content_location(
        self,
        url: str,
        patched_asset_for_token,
        patched_get_presigned_url,
        _patched_exporter_task: Mock,
    ) -> None:
        asset = ExportedAsset.objects.create(
            team_id=self.team.id,
            export_format=ExportedAsset.ExportFormat.PNG,
            content=None,
            content_location="some object url",
        )
        patched_asset_for_token.return_value = (asset, None)

        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"

        response = self.client.get(url)

        assert response.status_code == 302
        assert response["Location"] == "https://s3.example.com/presigned-url"
        patched_get_presigned_url.assert_called_once_with(
            "some object url",
            content_type="image/png",
            content_disposition=None,
        )

    @parameterized.expand(["insights", "dashboards"])
    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_shared_thing_can_generate_open_graph_image(
        self, type: str, patched_exporter_task: Mock, patched_get_presigned_url: Mock
    ) -> None:
        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"

        target = self.insight if type == "insights" else self.dashboard

        self._setup_patched_exporter(patched_exporter_task)

        assert ExportedAsset.objects.count() == 0

        share_response = self.client.patch(
            f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing",
            {"enabled": True},
        )
        access_token = share_response.json()["access_token"]

        item_opengraph_image = self.client.get("/shared/" + access_token + ".png")

        assert ExportedAsset.objects.count() == 1
        assert item_opengraph_image.status_code == 302
        assert item_opengraph_image["Location"] == "https://s3.example.com/presigned-url"

    @parameterized.expand(["insights", "dashboards"])
    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_shared_thing_uses_placeholder_while_open_graph_image_is_pending(
        self, type: str, patched_exporter_task: Mock, patched_get_presigned_url: Mock
    ) -> None:
        target = self.insight if type == "insights" else self.dashboard
        share_response = self.client.patch(
            f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing",
            {"enabled": True},
        )
        image_url = f"/shared/{share_response.json()['access_token']}.png"

        pending_response = self.client.get(image_url)

        assert pending_response.status_code == 302
        assert pending_response["Location"] == "/static/blank-dashboard-hog.png"
        assert pending_response["Cache-Control"] == "no-store"
        patched_exporter_task.assert_called_once()

        exported_asset = ExportedAsset.objects.get(team_id=self.team.id)
        exported_asset.content_location = "some object url"
        exported_asset.save(update_fields=["content_location"])
        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"

        ready_response = self.client.get(image_url)

        assert ready_response.status_code == 302
        assert ready_response["Location"] == "https://s3.example.com/presigned-url"

    @parameterized.expand(["insights", "dashboards"])
    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_shared_thing_can_reuse_existing_generated_open_graph_image(
        self, type: str, patched_exporter_task: Mock, patched_get_presigned_url: Mock
    ) -> None:
        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"

        self._setup_patched_exporter(patched_exporter_task)

        target = self.insight if type == "insights" else self.dashboard

        share_response = self.client.patch(
            f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing",
            {"enabled": True},
        )
        access_token = share_response.json()["access_token"]

        # generation was called when sharing was enabled
        patched_exporter_task.reset_mock()

        item_opengraph_image = self.client.get("/shared/" + access_token + ".png")

        # and not again on loading the image
        patched_exporter_task.assert_not_called()

        assert ExportedAsset.objects.count() == 1
        assert item_opengraph_image.status_code == 302
        assert item_opengraph_image["Location"] == "https://s3.example.com/presigned-url"

    def _setup_patched_exporter(self, patched_exporter_task):
        def add_content_location_on_task_run(*args, **kwargs):
            asset = ExportedAsset.objects.get(team_id=self.team.id)
            asset.content_location = "some object url"
            asset.save()

            return MagicMock()

        patched_exporter_task.side_effect = add_content_location_on_task_run

    @parameterized.expand(["insights", "dashboards"])
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_shared_preview_ignores_exports_with_selected_filters(self, type: str, _exporter: Mock) -> None:
        target = self.insight if type == "insights" else self.dashboard
        ExportedAsset.objects.create(
            team=self.team,
            insight=self.insight if type == "insights" else None,
            dashboard=self.dashboard if type == "dashboards" else None,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context={"filters_override": {"date_from": "-90d"}},
            content_location="selected-filters.png",
            created_by=self.user,
        )
        share_response = self.client.patch(
            f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing", {"enabled": True}
        )

        response = self.client.get(f"/shared/{share_response.json()['access_token']}.png")

        assert response.status_code == 302
        assert response["Location"] == "/static/blank-dashboard-hog.png"
        assert ExportedAsset.objects.count() == 2

    @parameterized.expand(["insights", "dashboards"])
    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_shared_insight_can_regenerate_stale_existing_generated_open_graph_image(
        self, type: str, patched_exporter_task: Mock, patched_get_presigned_url: Mock
    ) -> None:
        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"
        self._setup_patched_exporter(patched_exporter_task)

        target = self.insight if type == "insights" else self.dashboard

        # Create an asset that's past its expiry (PNG assets expire after 180 days)
        time_in_the_past = now() - timedelta(days=181)
        with time_machine.travel(time_in_the_past, tick=False):
            share_response = self.client.patch(
                f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing",
                {"enabled": True},
            )
            # enabling creates an asset with expires_after set to 180 days from creation
            assert ExportedAsset.objects_including_ttl_deleted.count() == 1
            original_asset = ExportedAsset.objects_including_ttl_deleted.first()

        access_token = share_response.json()["access_token"]

        # Asset is now expired and filtered out by the default manager
        assert ExportedAsset.objects.count() == 0

        item_opengraph_image = self.client.get("/shared/" + access_token + ".png")
        assert item_opengraph_image.status_code == 302
        assert item_opengraph_image["Location"] == "https://s3.example.com/presigned-url"

        assert ExportedAsset.objects.count() == 1
        final_asset = ExportedAsset.objects.first()
        assert final_asset is not None
        assert original_asset is not None
        assert final_asset.id != original_asset.id

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_can_refresh_sharing_access_token_for_dashboard(self, patched_exporter_task: Mock):
        # Enable sharing
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        initial_data = response.json()
        initial_token = initial_data["access_token"]
        assert initial_token

        # Refresh the token
        response = self.client.post(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing/refresh/")
        assert response.status_code == status.HTTP_200_OK
        refreshed_data = response.json()

        # Token should be different
        assert refreshed_data["access_token"] != initial_token
        assert refreshed_data["enabled"] is True

        # Verify the token persists
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing")
        assert response.json()["access_token"] == refreshed_data["access_token"]

        # Verify activity log was created
        activity_logs = ActivityLog.objects.filter(scope="Dashboard", activity="access token refreshed")
        assert activity_logs.count() == 1
        first = activity_logs.first()
        assert first is not None
        assert first.item_id == str(self.dashboard.id)

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_can_refresh_sharing_access_token_for_insight(self, patched_exporter_task: Mock):
        # First enable sharing
        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing",
            {"enabled": True},
        )
        initial_data = response.json()
        initial_token = initial_data["access_token"]
        assert initial_token

        # Refresh the token
        response = self.client.post(f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing/refresh/")
        assert response.status_code == status.HTTP_200_OK
        refreshed_data = response.json()

        # Token should be different
        assert refreshed_data["access_token"] != initial_token
        assert refreshed_data["enabled"] is True

        # Verify activity log was created
        activity_logs = ActivityLog.objects.filter(activity="access token refreshed")
        assert activity_logs.count() == 1
        first = activity_logs.first()
        assert first is not None
        assert first.item_id == str(self.insight.id)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_refresh_token_grace_period(self, patched_exporter_task: Mock):
        # Enable sharing
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        initial_token = response.json()["access_token"]

        # Refresh the token
        response = self.client.post(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing/refresh/")
        assert response.status_code == status.HTTP_200_OK
        new_token = response.json()["access_token"]
        assert new_token != initial_token

        # Old token should still work immediately after refresh
        response = self.client.get(f"/shared/{initial_token}")
        assert response.status_code == 200

        # New token should also work
        response = self.client.get(f"/shared/{new_token}")
        assert response.status_code == 200

        # Within grace period (4 minutes later), old token should still work
        # Note: Grace period is 5 minutes (SHARING_TOKEN_GRACE_PERIOD_SECONDS)
        with time_machine.travel("2025-01-01 00:04:00", tick=False):
            response = self.client.get(f"/shared/{initial_token}")
            assert response.status_code == 200

        # After grace period (6 minutes later), old token should not work
        with time_machine.travel("2025-01-01 00:06:00", tick=False):
            response = self.client.get(f"/shared/{initial_token}")
            assert response.status_code == 404

        # New token should still work after grace period
        with time_machine.travel("2025-01-01 00:06:00", tick=False):
            response = self.client.get(f"/shared/{new_token}")
            assert response.status_code == 200

    def test_token_uniqueness_constraints(self):
        """Test that token uniqueness is enforced at the database level"""
        from posthog.models.sharing_configuration import SharingConfiguration

        # Create first sharing configuration with a specific token
        config1 = SharingConfiguration.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            enabled=True,
        )
        # Token should be auto-generated
        assert config1.access_token is not None
        original_token = config1.access_token

        # Try to manually set another config with the same token - should fail due to DB constraint
        config2 = SharingConfiguration(
            team=self.team,
            insight=self.insight,
            enabled=True,
            access_token=original_token,  # Duplicate token
        )

        # This should raise IntegrityError due to unique constraint
        from django.db import IntegrityError

        with self.assertRaises(IntegrityError):
            config2.save()

    def test_token_rotation_creates_new_config(self):
        """Test that token rotation creates a new configuration and expires the old one"""
        from posthog.models.sharing_configuration import SharingConfiguration

        # Enable sharing
        self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        original_config = SharingConfiguration.objects.get(dashboard=self.dashboard, expires_at__isnull=True)

        # Refresh the token
        response = self.client.post(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing/refresh/")
        assert response.status_code == status.HTTP_200_OK
        new_token = response.json()["access_token"]

        # Should have created a new config
        new_config = SharingConfiguration.objects.get(dashboard=self.dashboard, expires_at__isnull=True)
        assert new_config.access_token == new_token
        assert new_config.pk != original_config.pk
        assert new_config.shared_by_id == original_config.shared_by_id == self.user.id

        # Old config should be expired
        original_config.refresh_from_db()
        assert original_config.expires_at is not None
        assert original_config.expires_at > timezone.now()  # Should be in the future

    @parameterized.expand(
        [
            # action, expected active configs after the call: reads leave duplicates alone,
            # authorized writes (patch/refresh) collapse them to one.
            ("get", 2),
            ("patch", 1),
            ("refresh", 1),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_sharing_endpoints_succeed_with_duplicate_active_configs(
        self, action: str, expected_active_configs: int, _patched_exporter_task: Mock
    ) -> None:
        share_settings = {"whitelabel": True, "hideExtraDetails": True}
        dashboard = Dashboard.objects.create(team=self.team, name="duplicate sharing dashboard", created_by=self.user)
        for token in ("duplicate_token_one", "duplicate_token_two"):
            SharingConfiguration.objects.create(
                team=self.team,
                dashboard=dashboard,
                enabled=True,
                access_token=token,
                settings=share_settings,
            )

        base_url = f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing"
        if action == "get":
            response = self.client.get(base_url)
        elif action == "patch":
            response = self.client.patch(base_url, {"enabled": True})
        else:
            response = self.client.post(f"{base_url}/refresh/")

        assert response.status_code == status.HTTP_200_OK
        assert (
            SharingConfiguration.objects.filter(dashboard=dashboard, expires_at__isnull=True).count()
            == expected_active_configs
        )
        body = response.json()
        assert body["enabled"] is True
        assert body["settings"] == share_settings

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_legacy_dashboard_share_token_does_not_500_when_token_already_used(
        self, _patched_exporter_task: Mock
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="legacy token dashboard", created_by=self.user)
        SharingConfiguration.objects.create(
            team=self.team,
            dashboard=dashboard,
            enabled=True,
            access_token="active_token",
        )
        expired_config = SharingConfiguration.objects.create(
            team=self.team,
            dashboard=dashboard,
            enabled=True,
            access_token="legacy_token",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        dashboard.share_token = expired_config.access_token
        dashboard.is_shared = True
        dashboard.save(update_fields=["share_token", "is_shared"])

        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing")

        assert response.status_code == status.HTTP_200_OK
        dashboard.refresh_from_db()
        assert dashboard.share_token == "active_token"
        assert dashboard.is_shared is True
        assert response.json()["access_token"] == "active_token"

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_sharing_configuration_settings_field_defaults(self, patched_exporter_task: Mock):
        """Test that settings field defaults to empty dict"""
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "settings" in data
        assert data["settings"] is None

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_can_update_settings_field(self, patched_exporter_task: Mock):
        """Test that settings field can be updated"""
        # First enable sharing
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_200_OK

        # Update settings
        settings_data = {"whitelabel": True, "customSetting": "value"}
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"settings": settings_data},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["settings"] == {
            "whitelabel": True,
        }

        # Verify settings persists
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing")
        assert response.json()["settings"] == {
            "whitelabel": True,
        }

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_settings_preserved_on_token_rotation(self, patched_exporter_task: Mock):
        """Test that settings are preserved when rotating access tokens"""
        # Enable sharing with comprehensive settings
        settings_data = {
            "whitelabel": True,
            "noHeader": True,
            "showInspector": False,
            "legend": True,
            "detailed": False,
        }
        settings_data_with_custom_option = {
            **settings_data,
            "customOption": "test2",
        }
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": settings_data_with_custom_option},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["settings"] == settings_data

        # Refresh the token
        response = self.client.post(f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing/refresh/")
        assert response.status_code == status.HTTP_200_OK

        # Settings should be preserved
        assert response.json()["settings"] == settings_data

    # @freeze_time("2023-12-15")  # Before ship date

    # def test_all_query_params_work_for_old_configs(self, patched_exporter_task: Mock):
    #     """Test that all query params work for configurations created before ship date"""
    #     # Ensure organization has white labelling feature
    #     self.organization.available_product_features = [
    #         {"key": AvailableFeature.WHITE_LABELLING, "name": "white_labelling"},
    #     ]
    #     self.organization.save()

    #     self.client.force_login(self.user)

    #     response = self.client.patch(
    #         f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
    #         {"enabled": True},
    #     )
    #     access_token = response.json()["access_token"]

    #     # Test all options via query params work for old config
    #     response = self.client.get(
    #         f"/shared/{access_token}?whitelabel=true&noHeader=true&legend=true&detailed=true&showInspector=true"
    #     )
    #     assert response.status_code == 200
    #     content = response.content.decode()
    #     assert '\\"whitelabel\\": true' in content
    #     assert '\\"noHeader\\": true' in content
    #     assert '\\"legend\\": true' in content
    #     assert '\\"detailed\\": true' in content
    #     assert '\\"showInspector\\": true' in content

    # @freeze_time("2025-10-15")  # After ship date

    # def test_all_query_params_ignored_for_new_configs(self, patched_exporter_task: Mock):
    #     """Test that all query params are ignored for configurations created after ship date"""
    #     # Ensure organization has white labelling feature
    #     self.organization.available_product_features = [
    #         {"key": AvailableFeature.WHITE_LABELLING, "name": "white_labelling"},
    #     ]
    #     self.organization.save()

    #     self.client.force_login(self.user)

    #     response = self.client.patch(
    #         f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
    #         {"enabled": True},
    #     )

    #     assert response.status_code == 200
    #     access_token = response.json()["access_token"]

    #     # Test all options via query params are ignored for new config
    #     response = self.client.get(f"/shared/{access_token}?whitelabel=true&noHeader=true&legend=true&detailed=true")
    #     assert response.status_code == 200
    #     content = response.content.decode()
    #     # None of the options should be active since they're not in settings
    #     assert '\\"whitelabel\\": true' not in content
    #     assert '\\"noHeader\\": true' not in content
    #     assert '\\"legend\\": true' not in content
    #     assert '\\"detailed\\": true' not in content

    # @freeze_time("2025-10-15")  # After ship date

    # def test_all_options_from_settings_work_for_new_configs(self, patched_exporter_task: Mock):
    #     """Test that all options from settings work for new configurations"""
    #     # Create sharing configuration with all options in settings
    #     self.organization.available_product_features = [
    #         {"key": AvailableFeature.WHITE_LABELLING, "name": "white_labelling"},
    #     ]
    #     self.organization.save()

    #     self.client.force_login(self.user)

    #     settings_data = {"whitelabel": True, "noHeader": True, "legend": True, "detailed": True, "showInspector": True}
    #     response = self.client.patch(
    #         f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
    #         {"enabled": True, "settings": settings_data},
    #     )
    #     access_token = response.json()["access_token"]

    #     # Test all options from settings work
    #     response = self.client.get(f"/shared/{access_token}")
    #     assert response.status_code == 200
    #     content = response.content.decode()
    #     assert '\\"whitelabel\\": true' in content
    #     assert '\\"noHeader\\": true' in content
    #     assert '\\"legend\\": true' in content
    #     assert '\\"detailed\\": true' in content
    #     assert '\\"showInspector\\": true' in content

    # @freeze_time("2025-10-15")  # After ship date

    # def test_settings_override_query_params_for_new_configs(self, patched_exporter_task: Mock):
    #     """Test that settings take precedence over query params for configurations created after ship date"""
    #     # Ensure organization has white labelling feature
    #     self.organization.available_product_features = [
    #         {"key": AvailableFeature.WHITE_LABELLING, "name": "white_labelling"},
    #     ]
    #     self.organization.save()

    #     # Force login to ensure authentication state is correct
    #     self.client.force_login(self.user)

    #     # Create sharing configuration with specific settings (whitelabel=True, noHeader=False)
    #     settings_data = {"whitelabel": True, "noHeader": False, "legend": True}
    #     response = self.client.patch(
    #         f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
    #         {"enabled": True, "settings": settings_data},
    #     )
    #     access_token = response.json()["access_token"]

    #     # Test with conflicting query params - should use settings, not query params
    #     response = self.client.get(f"/shared/{access_token}?whitelabel=false&noHeader=true&legend=false&detailed=true")
    #     assert response.status_code == 200
    #     content = response.content.decode()

    #     # Should use settings values, not query param values
    #     assert '\\"whitelabel\\": true' in content  # settings: true, query: false -> should be true
    #     assert '\\"legend\\": true' in content  # settings: true, query: false -> should be true

    #     # Should NOT have noHeader (settings: false, query: true -> should be false/not present)
    #     assert '\\"noHeader\\": true' not in content

    #     # Should NOT have detailed (not in settings, query: true -> should not be present)
    #     assert '\\"detailed\\": true' not in content

    @parameterized.expand(["insights", "dashboards"])
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_settings_field_works_for_both_insights_and_dashboards(self, type: str, patched_exporter_task: Mock):
        """Test that settings field works for both insights and dashboards"""
        target = self.insight if type == "insights" else self.dashboard
        settings_data = {
            "whitelabel": True,
            "noHeader": False,
            "showInspector": True,
            "legend": False,
            "detailed": True,
        }
        settings_data_with_custom_option = {
            **settings_data,
            "customOption": "test",
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing",
            {"enabled": True, "settings": settings_data_with_custom_option},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["settings"] == settings_data

        # Verify settings persists
        response = self.client.get(f"/api/projects/{self.team.id}/{type}/{target.pk}/sharing")
        assert response.json()["settings"] == settings_data

    def test_sharing_configuration_model_settings_default(self):
        """Test that the model's settings field defaults to empty dict"""
        from posthog.models.sharing_configuration import SharingConfiguration

        config = SharingConfiguration.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            enabled=True,
        )
        assert config.settings is None

        # Test with explicit settings
        config_with_settings = SharingConfiguration.objects.create(
            team=self.team, insight=self.insight, enabled=True, settings={"whitelabel": True, "custom": "value"}
        )
        assert config_with_settings.settings == {"whitelabel": True, "custom": "value"}

    def test_rotate_access_token_preserves_settings(self):
        """Test that rotating access token preserves the settings"""
        from posthog.models.sharing_configuration import SharingConfiguration

        # Create config with comprehensive settings
        settings_data = {
            "whitelabel": True,
            "noHeader": False,
            "showInspector": True,
            "legend": False,
            "detailed": True,
            "customSetting": "preserved",
        }
        original_config = SharingConfiguration.objects.create(
            team=self.team, dashboard=self.dashboard, enabled=True, settings=settings_data
        )

        # Rotate token
        new_config = original_config.rotate_access_token()

        # Settings should be preserved
        assert new_config.settings == settings_data
        assert new_config.access_token != original_config.access_token
        assert new_config.enabled == original_config.enabled


class TestSharingConfigurationSerializerValidation(APIBaseTest):
    """Test the serializer validation for settings field"""

    dashboard: Dashboard = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dashboard = Dashboard.objects.create(team=cls.team, name="test dashboard", created_by=cls.user)

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_valid_settings_are_accepted(self, patched_exporter_task: Mock):
        """Test that valid settings are accepted and validated"""
        valid_settings = {
            "whitelabel": True,
            "noHeader": False,
            "showInspector": True,
            "legend": False,
            "detailed": True,
            "theme": "dark",
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": valid_settings},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["settings"] == valid_settings

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_partial_settings_are_filled_with_defaults(self, patched_exporter_task: Mock):
        """Test that partial settings are filled with defaults during validation"""
        partial_settings = {"whitelabel": True, "legend": True, "theme": "light"}

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": partial_settings},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        # Should have defaults filled in
        expected_settings = {
            "whitelabel": True,
            "legend": True,
            "theme": "light",
        }
        assert data["settings"] == expected_settings

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_unknown_settings_are_filtered_out(self, patched_exporter_task: Mock):
        """Test that unknown settings fields are filtered out during validation"""
        settings_with_unknown = {
            "whitelabel": True,
            "unknownField": "should be removed",
            "anotherBadField": 123,
            "legend": False,
        }

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": settings_with_unknown},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        # Unknown fields should be filtered out, defaults filled in
        expected_settings = {
            "whitelabel": True,
            "legend": False,
        }
        assert data["settings"] == expected_settings

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_null_settings_are_accepted(self, patched_exporter_task: Mock):
        """Test that null settings are accepted"""
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": None},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["settings"] is None

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_empty_settings_get_defaults(self, patched_exporter_task: Mock):
        """Test that empty settings dictionary gets filled with defaults"""
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": {}},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        # Empty dict should be filled with defaults
        assert data["settings"] == {}

    def test_invalid_settings_type_rejected(self):
        """Test that invalid settings type is rejected"""
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True, "settings": "invalid string"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        errors = response.json()
        assert "settings" in errors["detail"]
        assert "Invalid settings format" in str(errors["detail"])

    def test_settings_validation_works_for_insights_too(self):
        """Test that settings validation works for insights as well as dashboards"""
        insight = Insight.objects.create(
            filters={"events": [{"id": "$pageview"}]},
            team=self.team,
            created_by=self.user,
        )

        valid_settings = {"whitelabel": True, "detailed": True}

        with patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/insights/{insight.id}/sharing",
                {"enabled": True, "settings": valid_settings},
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()

        expected_settings = {
            "whitelabel": True,
            "detailed": True,
        }
        assert data["settings"] == expected_settings

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    @mock_exporter_template
    def test_shared_resource_blocked_when_organization_disallows_public_sharing(self, _patched_exporter_task: Mock):
        """Test that shared resources return 404 when organization.allow_publicly_shared_resources is False and feature is enabled"""
        self.organization.available_product_features = [
            {"key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS, "name": "organization_security_settings"},
        ]
        self.organization.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_200_OK
        access_token = response.json()["access_token"]

        response = self.client.get(f"/shared/{access_token}")
        assert response.status_code == 200

        self.organization.allow_publicly_shared_resources = False
        self.organization.save()

        response = self.client.get(f"/shared/{access_token}")
        assert response.status_code == 404

    @parameterized.expand(
        [
            # Org has public sharing DISABLED: only purpose-scoped tokens get through, and only at the matching surface.
            ("sharing_off_public_on_page", False, "public", "page", 404),
            ("sharing_off_public_on_file", False, "public", "file", 404),
            ("sharing_off_render_on_page", False, "render", "page", 200),
            ("sharing_off_render_on_file", False, "render", "file", 404),
            ("sharing_off_subscription_on_page", False, "subscription", "page", 404),
            ("sharing_off_subscription_on_file", False, "subscription", "file", 200),
            # Org has public sharing ENABLED: public tokens work on both surfaces; purpose tokens still pinned to their surface.
            ("sharing_on_public_on_page", True, "public", "page", 200),
            ("sharing_on_public_on_file", True, "public", "file", 200),
            ("sharing_on_render_on_page", True, "render", "page", 200),
            ("sharing_on_render_on_file", True, "render", "file", 404),
            ("sharing_on_subscription_on_page", True, "subscription", "page", 404),
            ("sharing_on_subscription_on_file", True, "subscription", "file", 200),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    @patch("posthog.api.sharing.render_template")
    def test_exported_asset_token_access_matrix(
        self,
        _name: str,
        sharing_enabled: bool,
        token_kind: str,
        url_kind: str,
        expected_status: int,
        mock_render_template: Mock,
        _patched_exporter_task: Mock,
    ) -> None:
        """
        Truth table for ExportedAsset token access. Two axes interact:
          - organization.allow_publicly_shared_resources (on/off)
          - JWT purpose claim (public / render / subscription_delivery) vs URL surface (page / file).

        Render and subscription_delivery tokens are internal-purpose and bypass the org-level public-sharing
        block, but each is pinned to a single URL surface so an intercepted token can't be repurposed.
        """
        mock_render_template.return_value = HttpResponse("<html><body>POSTHOG_EXPORTED_DATA</body></html>")

        self.organization.available_product_features = [
            {"key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS, "name": "organization_security_settings"},
        ]
        self.organization.allow_publicly_shared_resources = sharing_enabled
        self.organization.save()

        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            export_format=ExportedAsset.ExportFormat.PNG,
            content=b"image",
        )

        token = {
            "public": lambda: asset.get_public_content_url().split("token=")[1],
            "render": lambda: get_render_access_token(asset),
            "subscription": lambda: asset.get_subscription_delivery_content_url().split("token=")[1],
        }[token_kind]()

        path = {
            "page": "/exporter",
            "file": f"/exporter/{asset.filename}",
        }[url_kind]

        response = self.client.get(f"{path}?token={token}")
        assert response.status_code == expected_status

    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_exported_asset_public_url_blocked_when_organization_disallows_public_sharing(
        self, _patched_exporter_task: Mock, patched_get_presigned_url: Mock
    ):
        """
        Regression test: previously, disabling org-level public sharing only blocked
        `/shared/<token>` (SharingConfiguration path) but left `/exporter/...?token=<jwt>`
        (ExportedAsset public token path) returning content. Both surfaces must respect
        the kill switch.
        """
        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"
        self.organization.available_product_features = [
            {"key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS, "name": "organization_security_settings"},
        ]
        self.organization.save()

        # Enable sharing and create a publicly-accessible ExportedAsset for the dashboard.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{self.dashboard.id}/sharing",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_200_OK

        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            export_format=ExportedAsset.ExportFormat.PNG,
            content_location="some object url",
        )
        exporter_url = asset.get_public_content_url()

        # Sanity check: public token URL works while public sharing is allowed.
        response = self.client.get(exporter_url)
        assert response.status_code == 302

        # Disable public sharing at the org level.
        self.organization.allow_publicly_shared_resources = False
        self.organization.save()

        # ExportedAsset public token URL must now be blocked, same as /shared/...
        response = self.client.get(exporter_url)
        assert response.status_code == 404

    @patch("products.exports.backend.models.exported_asset.object_storage.get_presigned_url")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_exported_asset_public_url_blocked_for_password_protected_share_when_disallowed(
        self, _patched_exporter_task: Mock, patched_get_presigned_url: Mock
    ):
        """
        A known ExportedAsset public token URL must not bypass the org-level kill switch even
        when the underlying SharingConfiguration is password-protected.
        """
        patched_get_presigned_url.return_value = "https://s3.example.com/presigned-url"
        self.organization.available_product_features = [
            {"key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS, "name": "organization_security_settings"},
            {"key": AvailableFeature.ACCESS_CONTROL, "name": "access_control"},
        ]
        self.organization.save()

        SharingConfiguration.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            enabled=True,
            password_required=True,
        )
        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            export_format=ExportedAsset.ExportFormat.PNG,
            content_location="some object url",
        )
        exporter_url = asset.get_public_content_url()

        self.organization.allow_publicly_shared_resources = False
        self.organization.save()

        response = self.client.get(exporter_url)
        assert response.status_code == 404


class TestSharePasswordLogging(APIBaseTest):
    """Test the _log_share_password_attempt function for activity logging"""

    dashboard: Dashboard = None  # type: ignore
    sharing_config: SharingConfiguration = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.dashboard = Dashboard.objects.create(team=cls.team, name="test dashboard", created_by=cls.user)
        cls.sharing_config = SharingConfiguration.objects.create(
            team=cls.team,
            dashboard=cls.dashboard,
            access_token="test_access_token_123456",
            enabled=True,
            password_required=True,
        )

    def test_log_share_password_attempt_success(self):
        """Test successful password validation logging"""
        # Create a SharePassword
        share_password = SharePassword.objects.create(
            sharing_configuration=self.sharing_config,
            password_hash="test_hash",
            note="Test password for dashboard access",
            created_by=self.user,
        )

        # Mock request with IP
        mock_request = Mock()
        mock_request.META = {"REMOTE_ADDR": "192.168.1.100"}
        mock_request.headers = {}

        # Clear any existing activity logs
        ActivityLog.objects.filter(scope="Dashboard").delete()

        # Call the function
        _log_share_password_attempt(
            resource=self.sharing_config, request=mock_request, success=True, validated_password=share_password
        )

        # Check activity log was created
        activity_logs = ActivityLog.objects.filter(scope="Dashboard")
        assert activity_logs.count() == 1

        log = activity_logs.first()
        assert log is not None
        assert log.activity == "share_login_success"
        assert log.team_id == self.team.id
        assert log.organization_id == self.team.organization.id
        assert log.user is None  # Anonymous user
        assert log.was_impersonated is False
        assert log.item_id == str(self.dashboard.id)  # Uses dashboard ID as item_id

        # Check detail contains expected data
        assert log.detail is not None
        assert log.detail["name"] == "test dashboard"  # Should now contain the actual dashboard name
        assert len(log.detail["changes"]) == 1

        change = log.detail["changes"][0]
        assert change["type"] == "Dashboard"
        assert change["action"] == "changed"
        assert change["field"] == "authentication_attempt"

        change_data = change["after"]
        assert change_data["access_token_suffix"] == "123456"  # Last 6 chars
        assert change_data["client_ip"] == "192.168.1.100"
        assert change_data["success"] is True
        assert change_data["resource_type"] == "dashboard"
        assert change_data["password_id"] == str(share_password.id)
        assert change_data["password_note"] == "Test password for dashboard access"

    def test_log_share_password_attempt_failure(self):
        """Test failed password validation logging"""
        # Mock request with different IP
        mock_request = Mock()
        mock_request.META = {"REMOTE_ADDR": "10.0.0.5"}
        mock_request.headers = {}

        # Clear any existing activity logs
        ActivityLog.objects.filter(scope="Dashboard").delete()

        # Call the function for failed attempt
        _log_share_password_attempt(resource=self.sharing_config, request=mock_request, success=False)

        # Check activity log was created
        activity_logs = ActivityLog.objects.filter(scope="Dashboard")
        assert activity_logs.count() == 1

        log = activity_logs.first()
        assert log is not None
        assert log.activity == "share_login_failed"
        assert log.team_id == self.team.id
        assert log.organization_id == self.team.organization.id
        assert log.user is None  # Anonymous user
        assert log.was_impersonated is False
        assert log.item_id == str(self.dashboard.id)  # Uses dashboard ID as item_id

        # Check detail contains expected data
        assert log.detail is not None
        assert log.detail["name"] == "test dashboard"  # Should now contain the actual dashboard name
        assert len(log.detail["changes"]) == 1

        change = log.detail["changes"][0]
        assert change["type"] == "Dashboard"
        assert change["action"] == "changed"
        assert change["field"] == "authentication_attempt"

        change_data = change["after"]
        assert change_data["access_token_suffix"] == "123456"  # Last 6 chars
        assert change_data["client_ip"] == "10.0.0.5"
        assert change_data["success"] is False
        assert change_data["resource_type"] == "dashboard"
        assert "password_id" not in change_data  # No password_id for failed attempts


class TestExportCacheKeyFlow(APIBaseTest):
    """Test that cache_keys parameter is correctly parsed and passed to InsightSerializer."""

    insight: Insight
    sharing_config: SharingConfiguration
    exported_asset: ExportedAsset

    @parameterized.expand([("render", True), ("shared", False)])
    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @mock_exporter_template
    def test_dashboard_export_uses_selected_filters_without_saving_them(
        self, _name: str, is_renderer: bool, mock_calculate: MagicMock
    ) -> None:
        dashboard = Dashboard.objects.create(team=self.team, name="Export filters", filters={"date_from": "-7d"})
        DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
        self._calculated_result(mock_calculate)
        selected_filters = {"date_from": "-90d", "date_to": "2026-01-01"}
        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=dashboard,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context={"filters_override": selected_filters},
        )
        share = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        url = f"/exporter?token={get_render_access_token(asset)}" if is_renderer else f"/shared/{share.access_token}"
        separator = "&" if is_renderer else "?"
        response = self.client.get(f"{url}{separator}filters_override={quote(json.dumps(selected_filters))}")
        assert response.status_code == 200
        assert _exported_data(response)["dashboard"]["filters"] == (
            selected_filters if is_renderer else {"date_from": "-7d"}
        )
        exported_query = _exported_data(response)["dashboard"]["tiles"][0]["insight"]["query"]
        assert exported_query["source"]["after"] == ("-90d" if is_renderer else "-7d")
        dashboard.refresh_from_db()
        assert dashboard.filters == {"date_from": "-7d"}

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.insight = Insight.objects.create(
            team=cls.team,
            name="Test Insight",
            query={"kind": "DataTableNode", "source": {"kind": "EventsQuery", "select": ["*"]}},
        )
        cls.sharing_config = SharingConfiguration.objects.create(
            team=cls.team,
            insight=cls.insight,
            enabled=True,
        )
        cls.exported_asset = ExportedAsset.objects.create(
            team=cls.team,
            insight=cls.insight,
            export_format=ExportedAsset.ExportFormat.PNG,
        )

    def _render_url(self, cache_keys_param: str) -> str:
        # The render-purpose token the image-export worker mints for browserless.
        return f"/exporter?token={get_render_access_token(self.exported_asset)}&cache_keys={cache_keys_param}"

    def _own_team_cache_key(self) -> str:
        return f"cache_{self.team.pk}_abc123"

    @staticmethod
    def _cached_entry(mock_query_cache_cls: MagicMock, marker: str) -> None:
        mock_entry = MagicMock()
        mock_entry.as_full_response.return_value = {
            "results": [{"count": 42, "note": marker}],
            "last_refresh": "2024-01-01T00:00:00Z",
            "timezone": "UTC",
            "resolved_date_range": {"date_from": "2023-12-25T00:00:00Z", "date_to": "2023-12-31T23:59:59Z"},
            "resolved_compare_date_range": {"date_from": "2023-12-18T00:00:00Z", "date_to": "2023-12-24T23:59:59Z"},
        }
        mock_query_cache_cls.return_value.lookup.return_value.entry = mock_entry

    @staticmethod
    def _calculated_result(mock_calculate: MagicMock) -> None:
        from posthog.caching.insight_result import InsightResult

        mock_calculate.return_value = InsightResult(
            result=[{"count": 50}],
            cache_key="calculated_cache_key",
            is_cached=False,
            last_refresh=None,
            timezone="UTC",
        )

    @parameterized.expand([("render", True), ("shared", False)])
    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @mock_exporter_template
    def test_threshold_snapshot_is_only_used_by_the_export_renderer(
        self, _name: str, is_renderer: bool, mock_calculate: MagicMock
    ) -> None:
        self.insight.query = {"kind": "BIVisualizationNode"}
        self.insight.save(update_fields=["query"])
        self.exported_asset.export_context = {"reference_lines": [{"label": "Threshold snapshot", "value": 250}]}
        self.exported_asset.save(update_fields=["export_context"])
        self._calculated_result(mock_calculate)
        url = self._render_url("") if is_renderer else f"/shared/{self.sharing_config.access_token}"
        response = self.client.get(url)
        assert response.status_code == 200
        assert (b"Threshold snapshot" in response.content) is is_renderer
        self.insight.refresh_from_db()
        assert "chartSettings" not in self.insight.query

    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @patch("products.product_analytics.backend.presentation.insight.QueryCache")
    @mock_exporter_template
    def test_cache_keys_parameter_triggers_direct_cache_lookup(self, mock_query_cache_cls, mock_calculate):
        """Test that cache_keys param causes InsightSerializer to use direct cache lookup and skip calculation."""
        self._cached_entry(mock_query_cache_cls, "warmed-by-the-exporter")

        cache_key = self._own_team_cache_key()
        cache_keys_param = quote(json.dumps({str(self.insight.id): cache_key}))

        response = self.client.get(self._render_url(cache_keys_param))

        assert response.status_code == 200
        assert b"warmed-by-the-exporter" in response.content
        exported_insight = _exported_data(response)["insight"]
        assert exported_insight["is_cached"] is True
        assert exported_insight["resolved_date_range"] == {
            "date_from": "2023-12-25T00:00:00Z",
            "date_to": "2023-12-31T23:59:59Z",
        }
        assert exported_insight["resolved_compare_date_range"] == {
            "date_from": "2023-12-18T00:00:00Z",
            "date_to": "2023-12-24T23:59:59Z",
        }
        mock_query_cache_cls.assert_called_once_with(team_id=self.insight.team_id, cache_key=cache_key)
        mock_calculate.assert_not_called()

    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @patch("products.product_analytics.backend.presentation.insight.QueryCache")
    @mock_exporter_template
    def test_cache_miss_falls_back_to_normal_calculation(self, mock_query_cache_cls, mock_calculate):
        """Test that cache miss on expected key falls back to normal calculation."""
        mock_query_cache_cls.return_value.lookup.return_value.entry = None  # Cache miss
        self._calculated_result(mock_calculate)

        cache_key = self._own_team_cache_key()
        cache_keys_param = quote(json.dumps({str(self.insight.id): cache_key}))

        response = self.client.get(self._render_url(cache_keys_param))

        assert response.status_code == 200
        mock_query_cache_cls.assert_called_once_with(team_id=self.insight.team_id, cache_key=cache_key)
        mock_calculate.assert_called_once()

    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @patch("products.product_analytics.backend.presentation.insight.QueryCache")
    @mock_exporter_template
    def test_invalid_cache_keys_param_continues_without_it(self, mock_query_cache_cls, mock_calculate):
        """Test that invalid cache_keys parameter is ignored and normal flow continues."""
        self._calculated_result(mock_calculate)

        response = self.client.get(self._render_url("not_valid_json"))

        assert response.status_code == 200
        # QueryCache should not be constructed since cache_keys parsing failed
        mock_query_cache_cls.assert_not_called()
        mock_calculate.assert_called_once()

    @parameterized.expand(
        [
            ("shared", "/shared/{token}"),
            ("embedded", "/embedded/{token}"),
        ]
    )
    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @patch("products.product_analytics.backend.presentation.insight.QueryCache")
    @mock_exporter_template
    def test_public_share_link_cannot_name_the_cache_key_to_read(
        self, _name: str, path: str, mock_query_cache_cls, mock_calculate
    ):
        self._cached_entry(mock_query_cache_cls, "someone-elses-cached-rows")
        self._calculated_result(mock_calculate)

        cache_keys_param = quote(json.dumps({str(self.insight.id): self._own_team_cache_key()}))
        url = path.format(token=self.sharing_config.access_token)

        response = self.client.get(f"{url}?cache_keys={cache_keys_param}")

        assert response.status_code == 200
        assert b"someone-elses-cached-rows" not in response.content
        mock_query_cache_cls.assert_not_called()
        mock_calculate.assert_called_once()

    @patch("posthog.caching.calculate_results.calculate_for_query_based_insight")
    @patch("products.product_analytics.backend.presentation.insight.QueryCache")
    @mock_exporter_template
    def test_cache_key_from_another_team_is_not_served(self, mock_query_cache_cls, mock_calculate):
        self._cached_entry(mock_query_cache_cls, "another-teams-cached-rows")
        self._calculated_result(mock_calculate)

        foreign_key = f"cache_{self.team.pk + 1}_abc123"
        cache_keys_param = quote(json.dumps({str(self.insight.id): foreign_key}))

        response = self.client.get(self._render_url(cache_keys_param))

        assert response.status_code == 200
        assert b"another-teams-cached-rows" not in response.content
        mock_query_cache_cls.assert_not_called()
        mock_calculate.assert_called_once()


class TestSharedAdhocQueryExport(APIBaseTest):
    """The /exporter page for an insight-less PNG asset (export_context.source) must inline the
    pre-computed query result — the anonymous page can't authenticate against the query API."""

    _SOURCE_QUERY = {"kind": "DataTableNode", "source": {"kind": "EventsQuery", "select": ["*"]}}

    def _create_asset(self) -> ExportedAsset:
        return ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.PNG,
            created_by=self.user,
            export_context={"source": self._SOURCE_QUERY, "title": "Weekly signups"},
        )

    @patch("posthog.api.sharing.process_query_dict")
    @patch("posthog.api.sharing.render_template")
    def test_exporter_page_inlines_query_and_results(self, mock_render_template, mock_process_query):
        mock_render_template.return_value = HttpResponse("<html></html>")
        mock_process_query.return_value = {"results": [{"count": 42}], "cache_key": "abc"}
        asset = self._create_asset()

        response = self.client.get(f"/exporter?token={get_render_access_token(asset)}")
        assert response.status_code == 200

        exported_data = json.loads(mock_render_template.call_args[1]["context"]["exported_data"])
        assert exported_data["query"] == self._SOURCE_QUERY
        assert exported_data["query_results"] == {"results": [{"count": 42}], "cache_key": "abc"}
        assert exported_data["query_title"] == "Weekly signups"
        # The read must be attributed to the export owner so warehouse access control resolves.
        assert mock_process_query.call_args[1]["user"] == self.user

    @parameterized.expand(
        [
            ("query_raises", Exception("boom"), None),
            ("query_returns_error", None, {"error": "boom"}),
        ]
    )
    @patch("posthog.api.sharing.process_query_dict")
    def test_exporter_page_404s_when_query_cannot_be_calculated(
        self, _name, side_effect, return_value, mock_process_query
    ):
        mock_process_query.side_effect = side_effect
        mock_process_query.return_value = return_value
        asset = self._create_asset()

        response = self.client.get(f"/exporter?token={get_render_access_token(asset)}")
        assert response.status_code == 404


class TestExportRendererTokenFlow(APIBaseTest):
    @parameterized.expand(
        [
            ("exact", "https://example.com", "url_exact", "https://example.com"),
            (
                "query_string_stays_exact",
                "https://example.com/p?a=1+2&b=(x)",
                "url_exact",
                "https://example.com/p?a=1+2&b=(x)",
            ),
            (
                "wildcard_escapes_the_rest",
                "https://example.com/users/*?tab=1",
                "url_pattern",
                "https\\:\\/\\/example\\.com\\/users\\/*\\?tab\\=1",
            ),
        ]
    )
    @mock_exporter_template
    def test_exporter_page_mints_token_that_only_serves_its_heatmap_query(
        self, _name: str, heatmap_data_url: str, url_param: str, url_value: str
    ) -> None:
        self.team.app_urls = ["https://example.com"]
        self.team.save()
        export_context = {
            "heatmap_url": "https://example.com",
            "heatmap_data_url": heatmap_data_url,
            "heatmap_type": "click",
            "width": 1400,
            "common_filters": {"date_from": "-7d"},
            "heatmap_filters": {"type": "click", "aggregation": "total_count", "viewportAccuracy": 0.9},
        }
        asset = ExportedAsset.objects.create(
            team=self.team,
            created_by=self.user,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context=export_context,
        )

        with patch("products.exports.backend.url_security.is_url_allowed", return_value=(True, None)):
            response = self.client.get(f"/exporter?token={get_render_access_token(asset)}")

        assert response.status_code == status.HTTP_200_OK
        renderer_token = _exported_data(response)["exportToken"]
        claims = decode_jwt(renderer_token, PosthogJwtAudience.EXPORT_RENDERER)
        assert claims["id"] == self.user.id
        assert claims["team_id"] == self.team.id
        assert claims["exported_asset_id"] == asset.id
        assert claims["scopes"] == ["heatmap:read"]

        heatmap_response = APIClient().get(
            f"/api/environments/{self.team.id}/heatmaps",
            {
                "type": "click",
                "date_from": "-7d",
                url_param: url_value,
                "viewport_width_min": "1260",
                "viewport_width_max": "1540",
                "aggregation": "total_count",
                "limit": "0",
            },
            headers={"authorization": f"Bearer {renderer_token}"},
        )
        assert heatmap_response.status_code == status.HTTP_200_OK

    def test_exporter_page_rejects_stored_heatmap_asset_outside_authorized_urls(self) -> None:
        self.team.app_urls = ["https://example.com"]
        self.team.save()
        asset = ExportedAsset.objects.create(
            team=self.team,
            created_by=self.user,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context={
                "heatmap_url": "https://example.org/page",
                "heatmap_data_url": "https://example.org/page",
                "heatmap_type": "click",
            },
        )

        with patch("products.exports.backend.url_security.is_url_allowed", return_value=(True, None)):
            response = self.client.get(f"/exporter?token={get_render_access_token(asset)}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_exporter_page_rejects_stored_cross_origin_screenshot_asset(self) -> None:
        asset = ExportedAsset.objects.create(
            team=self.team,
            created_by=self.user,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context={
                "heatmap_url": "https://example.com/collect",
                "heatmap_data_url": "https://example.com/page",
                "heatmap_type": "screenshot",
            },
        )

        response = self.client.get(f"/exporter?token={get_render_access_token(asset)}")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestSharedCohortInlining(APIBaseTest):
    @mock_exporter_template
    def test_shared_insight_inlines_referenced_cohort_names(self):
        from products.cohorts.backend.models.cohort import Cohort

        cohort = Cohort.objects.create(team=self.team, name="Power users")
        other_cohort = Cohort.objects.create(team=self.team, name="Churned users")  # not referenced

        insight = Insight.objects.create(
            team=self.team,
            name="Insight by cohort",
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "EventsQuery",
                    "select": ["*"],
                    "properties": [{"type": "cohort", "key": "id", "value": cohort.id}],
                },
            },
        )
        config = SharingConfiguration.objects.create(team=self.team, insight=insight, enabled=True)

        response = self.client.get(f"/shared/{config.access_token}")
        assert response.status_code == 200

        exported_cohorts = self._parse_exported_cohorts(response.content.decode())
        assert exported_cohorts == [{"id": cohort.id, "name": "Power users"}]
        assert other_cohort.id not in {c["id"] for c in exported_cohorts}

    @mock_exporter_template
    def test_shared_insight_without_cohort_references_returns_empty_list(self):
        insight = Insight.objects.create(
            team=self.team,
            name="No cohorts",
            query={"kind": "DataTableNode", "source": {"kind": "EventsQuery", "select": ["*"]}},
        )
        config = SharingConfiguration.objects.create(team=self.team, insight=insight, enabled=True)

        response = self.client.get(f"/shared/{config.access_token}")
        assert response.status_code == 200
        assert self._parse_exported_cohorts(response.content.decode()) == []

    @mock_exporter_template
    def test_shared_dashboard_collects_cohorts_across_tiles(self):
        from products.cohorts.backend.models.cohort import Cohort
        from products.dashboards.backend.models.dashboard_tile import DashboardTile

        cohort_a = Cohort.objects.create(team=self.team, name="Cohort A")
        cohort_b = Cohort.objects.create(team=self.team, name="Cohort B")

        dashboard = Dashboard.objects.create(team=self.team, name="dash", created_by=self.user)
        insight_a = Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataTableNode",
                "source": {
                    "kind": "EventsQuery",
                    "select": ["*"],
                    "properties": [{"type": "cohort", "key": "id", "value": cohort_a.id}],
                },
            },
        )
        insight_b = Insight.objects.create(
            team=self.team,
            filters={
                "events": [{"id": "$pageview"}],
                "properties": [{"key": "id", "value": cohort_b.id, "type": "cohort"}],
            },
        )
        DashboardTile.objects.create(dashboard=dashboard, insight=insight_a)
        DashboardTile.objects.create(dashboard=dashboard, insight=insight_b)

        config = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        response = self.client.get(f"/shared/{config.access_token}")
        assert response.status_code == 200

        exported_cohorts = self._parse_exported_cohorts(response.content.decode())
        assert sorted(exported_cohorts, key=lambda c: c["id"]) == sorted(
            [{"id": cohort_a.id, "name": "Cohort A"}, {"id": cohort_b.id, "name": "Cohort B"}],
            key=lambda c: c["id"],
        )

    @staticmethod
    def _parse_exported_data(html: str) -> dict:
        # mock_exporter_template embeds the exported_data JSON inside this <script> tag.
        start_marker = '<script id="posthog-exported-data" type="application/json">'
        start = html.index(start_marker) + len(start_marker)
        end = html.index("</script>", start)
        outer = json.loads(html[start:end])
        inner = json.loads(outer) if isinstance(outer, str) else outer
        return inner

    @staticmethod
    def _parse_exported_cohorts(html: str) -> list[dict]:
        return TestSharedCohortInlining._parse_exported_data(html).get("cohorts", [])

    @mock_exporter_template
    def test_shared_dashboard_includes_widget_metadata_only(self):
        dashboard = Dashboard.objects.create(team=self.team, name="dash", created_by=self.user)
        widget = DashboardWidget.all_teams.create(
            team_id=self.team.id,
            widget_type="error_tracking_list",
            name="Top errors",
            config={"limit": 10},
            created_by=self.user,
            last_modified_by=self.user,
        )
        DashboardTile.objects.create(
            dashboard=dashboard,
            team_id=self.team.id,
            widget=widget,
            layouts={"sm": {"x": 0, "y": 0, "w": 6, "h": 5}},
        )

        config = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        response = self.client.get(f"/shared/{config.access_token}")
        assert response.status_code == 200

        exported = self._parse_exported_data(response.content.decode())
        widget_tiles = [tile for tile in exported["dashboard"]["tiles"] if tile.get("widget")]
        assert len(widget_tiles) == 1

        widget_data = widget_tiles[0]["widget"]
        assert set(widget_data.keys()) == {"id", "widget_type", "name", "description", "config"}
        assert widget_data["widget_type"] == "error_tracking_list"
        assert widget_data["config"]["limit"] == 10
        assert "created_by" not in widget_data

    @mock_exporter_template
    def test_shared_dashboard_omits_authorship_of_dashboard_and_tiles(self):
        dashboard = Dashboard.objects.create(team=self.team, name="dash", created_by=self.user)
        insight = Insight.objects.create(
            team=self.team,
            name="Event count",
            # Alerts only render for an alertable insight kind, so the empty-alerts assertion
            # below needs one — otherwise it holds for the wrong reason.
            query={
                "kind": "DataVisualizationNode",
                "source": {"kind": "HogQLQuery", "query": "select count() from events"},
            },
            created_by=self.user,
            last_modified_by=self.user,
        )
        AlertConfiguration.objects.create(
            team=self.team, insight=insight, name="High event count", enabled=True, created_by=self.user
        )
        DashboardTile.objects.create(dashboard=dashboard, team_id=self.team.id, insight=insight)
        text = Text.objects.create(
            team=self.team,
            body="Read me",
            agent_context="Private agent context",
            created_by=self.user,
            last_modified_by=self.user,
        )
        DashboardTile.objects.create(dashboard=dashboard, team_id=self.team.id, text=text)
        button = ButtonTile.objects.create(
            team=self.team,
            url="https://example.com",
            text="Open docs",
            created_by=self.user,
            last_modified_by=self.user,
        )
        DashboardTile.objects.create(dashboard=dashboard, team_id=self.team.id, button_tile=button)
        DataColorTheme.objects.create(team=self.team, name="Brand", colors=["#000000"], created_by=self.user)

        config = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        response = self.client.get(f"/shared/{config.access_token}")
        assert response.status_code == 200

        body = response.content.decode()
        assert self.user.email not in body
        assert "Private agent context" not in body

        exported = self._parse_exported_data(body)
        exported_dashboard = exported["dashboard"]
        assert "created_by" not in exported_dashboard
        for tile in exported_dashboard["tiles"]:
            for tile_content in (tile.get("insight"), tile.get("text"), tile.get("button_tile")):
                if tile_content is not None:
                    assert "created_by" not in tile_content
                    assert "last_modified_by" not in tile_content
            if tile.get("text") is not None:
                assert "agent_context" not in tile["text"]
            if tile.get("insight") is not None:
                assert tile["insight"]["alerts"] == []
        for theme in exported["themes"]:
            assert "created_by" not in theme


class TestSharingResourceEditChecks(APIBaseTest):
    def test_every_shareable_resource_has_an_edit_check(self):
        assert set(SHARING_RESOURCE_ACCESS_CHECKS) == SharingConfiguration.shareable_resource_fields()

    @parameterized.expand(
        [
            ("a shareable resource has no registered edit check", "recording", None),
            ("the registry references a non-existent field", None, "made_up_resource"),
        ]
    )
    def test_assertion_rejects_a_registry_out_of_sync_with_the_model(self, _name, drop_key, add_key):
        mutated = dict(SHARING_RESOURCE_ACCESS_CHECKS)
        if drop_key:
            mutated.pop(drop_key)
        if add_key:
            mutated[add_key] = None

        with patch.dict("posthog.api.sharing.SHARING_RESOURCE_ACCESS_CHECKS", mutated, clear=True):
            with self.assertRaises(ImproperlyConfigured):
                _assert_every_shareable_resource_is_gated()

    @patch("posthog.api.sharing.UserAccessControl")
    def test_gate_fails_closed_for_a_resource_with_no_edit_check(self, _mock_user_access_control):
        sharing = Mock(spec=SharingConfiguration)
        for field_name in SharingConfiguration.shareable_resource_fields():
            setattr(sharing, f"{field_name}_id", None)
        sharing.interviewee_context_id = 1
        sharing.team = self.team

        request = Mock(method="PATCH", data={})
        request.user = self.user
        view = Mock(team=self.team)

        with self.assertRaises(PermissionDenied) as caught:
            check_can_access_sharing_configuration(view, request, sharing)

        assert "cannot be shared through this endpoint" in str(caught.exception)


class TestDashboardPublishGate(APIBaseTest):
    def test_repeated_checks_against_one_dashboard_row_load_its_team_once(self) -> None:
        destination = Dashboard.objects.get(pk=Dashboard.objects.create(team=self.team, name="Destination").pk)
        query = {"kind": "HogQLQuery", "query": "select 1"}
        check_can_add_insight_to_dashboard(self.user, destination, query)

        with self.assertNumQueries(0):
            check_can_add_insight_to_dashboard(self.user, destination, query)


class TestSharingConfigurationReadAccess(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        owner = User.objects.create_and_join(self.organization, "owner@posthog.com", None)
        self.dashboard = Dashboard.objects.create(team=self.team, name="Private board", created_by=owner)
        self.insight = Insight.objects.create(team=self.team, name="Private insight", created_by=owner)
        SharingConfiguration.objects.create(
            team=self.team, dashboard=self.dashboard, enabled=True, access_token="dashboard_share_secret"
        )
        SharingConfiguration.objects.create(
            team=self.team, insight=self.insight, enabled=True, access_token="insight_share_secret"
        )

    @parameterized.expand(
        [
            ("dashboard_no_rule", "dashboard", None, status.HTTP_200_OK),
            ("dashboard_viewer", "dashboard", "viewer", status.HTTP_200_OK),
            ("dashboard_none", "dashboard", "none", status.HTTP_403_FORBIDDEN),
            ("insight_no_rule", "insight", None, status.HTTP_200_OK),
            ("insight_viewer", "insight", "viewer", status.HTTP_200_OK),
            ("insight_none", "insight", "none", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_reading_a_share_token_requires_access_to_the_shared_resource(
        self, _name: str, resource: str, access_level: str | None, expected_status: int
    ) -> None:
        target = self.dashboard if resource == "dashboard" else self.insight
        if access_level:
            AccessControl.objects.create(
                team=self.team,
                resource=resource,
                resource_id=str(target.id),
                access_level=access_level,
                organization_member=self.organization_membership,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/{resource}s/{target.id}/sharing")

        assert response.status_code == expected_status, response.json()
        assert (f"{resource}_share_secret" in response.content.decode()) == (expected_status == status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("another_project", "other_project", False, status.HTTP_404_NOT_FOUND),
            ("soft_deleted", "root", True, status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_sharing_config_is_not_found_for_a_dashboard_outside_the_project(
        self, _name: str, stored_on: str, deleted: bool, expected_status: int
    ) -> None:
        owner = Team.objects.create(organization=self.organization) if stored_on == "other_project" else self.team
        dashboard = Dashboard.objects.create(team=owner, name="Board", deleted=deleted)
        SharingConfiguration.objects.create(
            team=self.team, dashboard=dashboard, enabled=True, access_token="project_board_secret"
        )

        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing")

        assert response.status_code == expected_status, response.json()
        assert ("project_board_secret" in response.content.decode()) == (expected_status == status.HTTP_200_OK)


def _warehouse_ac_flag(key: str, *args, **kwargs) -> bool:
    return key == "hogql-warehouse-access-control"


@patch("posthoganalytics.feature_enabled", new=Mock(side_effect=_warehouse_ac_flag))
class TestSharedLinkWarehouseExecution(APIBaseTest):
    def setUp(self):
        super().setUp()
        from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="governed_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        self.insight = Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataTableNode",
                "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
            },
            created_by=self.user,
        )
        self.client.logout()

    def test_shared_insight_over_warehouse_executes_via_token_api(self):
        config = SharingConfiguration.objects.create(team=self.team, insight=self.insight, enabled=True)

        response = self.client.get(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/"
            f"?sharing_access_token={config.access_token}&refresh=blocking"
        )

        # Warehouse-backed shared insight executes (AC bypassed) instead of failing closed userless.
        assert response.status_code == status.HTTP_200_OK, response.content
        assert not response.json().get("result_error")

    def test_shared_dashboard_page_refresh_computes_warehouse_tile(self):
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
        config = SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)

        # The /shared/ page normally serves cached results and refreshes them async; refresh=blocking
        # is the only flow that executes the query during this request. That execution runs as the
        # shared-link user from the page context - if that wiring breaks, it runs userless and fails closed.
        response = self.client.get(f"/shared/{config.access_token}.json?refresh=blocking")

        assert response.status_code == status.HTTP_200_OK, response.content
        tiles = response.json()["dashboard"]["tiles"]
        assert len(tiles) == 1
        assert tiles[0]["insight"]["result"], tiles[0]["insight"].get("result_error")

    def test_shared_notebook_inline_warehouse_query_executes(self):
        notebook = Notebook.objects.create(
            team=self.team,
            created_by=self.user,
            content={
                "type": "doc",
                "content": [
                    {
                        "type": "ph-query",
                        "attrs": {
                            "nodeId": "wh",
                            "query": {
                                "kind": "DataTableNode",
                                "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
                            },
                        },
                    }
                ],
            },
        )
        config = SharingConfiguration.objects.create(team=self.team, notebook=notebook, enabled=True)

        response = self.client.get(f"/shared/{config.access_token}.json")

        assert response.status_code == status.HTTP_200_OK, response.content
        results = response.json().get("inline_query_results", {})
        assert "wh" in results
        assert not results["wh"].get("error")


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestSharingPublishGate(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="governed_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        self.insight = Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataTableNode",
                "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
            },
            created_by=self.user,
        )

    def _deny_warehouse(self) -> None:
        AccessControl.objects.create(team=self.team, resource="warehouse_objects", access_level="none")

    def _enable_sharing(self, kind: str):
        if kind == "insight":
            url = f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing"
        elif kind == "dashboard":
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
            DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
            url = f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing"
        else:
            notebook = Notebook.objects.create(
                team=self.team,
                created_by=self.user,
                content={
                    "type": "doc",
                    "content": [
                        {
                            "type": "ph-query",
                            "attrs": {
                                "nodeId": "wh",
                                "query": {
                                    "kind": "DataTableNode",
                                    "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
                                },
                            },
                        }
                    ],
                },
            )
            url = f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/sharing"
        return self.client.patch(url, {"enabled": True})

    @parameterized.expand([("insight",), ("dashboard",), ("notebook",)])
    def test_denied_publisher_cannot_enable_sharing(self, kind: str):
        self._deny_warehouse()

        response = self._enable_sharing(kind)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "Can't enable sharing" in str(response.json())
        assert "governed_view" in str(response.json())
        assert not SharingConfiguration.objects.filter(team=self.team, enabled=True).exists()

    @patch("posthog.api.sharing.export_asset_for_opengraph")
    @patch("posthog.models.sharing_configuration.SharingConfiguration.lock_resource")
    @patch("posthog.api.sharing.denied_resources_in_share")
    def test_publish_validation_runs_before_resource_lock(self, check: Mock, lock: Mock, _export: Mock) -> None:
        def validate(*args: Any) -> list[str]:
            lock.assert_not_called()
            return []

        check.side_effect = validate
        response = self._enable_sharing("dashboard")

        assert response.status_code == status.HTTP_200_OK, response.content
        check.assert_called_once()
        lock.assert_called_once()

    @patch("posthog.api.sharing.denied_resources_in_share")
    def test_enable_checks_current_state_after_concurrent_disable(self, check: Mock) -> None:
        configuration = SharingConfiguration.objects.create(team=self.team, insight=self.insight, enabled=True)

        def validate(*args: Any) -> list[str]:
            SharingConfiguration.objects.filter(team=self.team, pk=configuration.pk).update(enabled=False)
            return ["governed_view"]

        check.side_effect = validate
        response = self._enable_sharing("insight")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        configuration.refresh_from_db()
        assert not configuration.enabled

    def test_publisher_with_access_can_enable_sharing(self):
        response = self._enable_sharing("dashboard")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["enabled"] is True

    @parameterized.expand(
        [
            (
                "warehouse_person_chain",
                "data_warehouse_person_property",
                "allowed_join.denied_join.id",
                "`person`.`allowed_join`.`denied_join`.`id`",
            ),
            ("warehouse_chain", "data_warehouse", "stripe.charges.amount", "`stripe`.`charges`.`amount`"),
            ("keyword_chain", "data_warehouse_person_property", "null.id", "`person`.`null`.`id`"),
            ("percent_chain", "data_warehouse", "discount%", "`discount%`"),
            ("escaped_chain", "data_warehouse", "odd`name.amount", "`odd``name`.`amount`"),
            ("event_metadata", "event_metadata", "(SELECT 1 FROM t)", "(SELECT 1 FROM t)"),
            ("person_property", "person", "email", None),
        ]
    )
    def test_breakdown_reads_the_chain_trends_resolves(
        self, _name: str, breakdown_type: str, key: str, expected: str | None
    ):
        leaves = dashboard_filter_leaves({"breakdown_filter": {"breakdown_type": breakdown_type, "breakdown": key}})

        assert leaves == ([{"type": "hogql", "key": expected}] if expected else [])

    @parameterized.expand([("digit_string", "123", [123]), ("int", 123, [123]), ("all", "all", [])])
    def test_cohort_breakdown_reads_each_named_cohort(self, _name: str, key: str | int, expected_ids: list[int]):
        leaves = dashboard_filter_leaves({"breakdown_filter": {"breakdown_type": "cohort", "breakdown": key}})

        assert leaves == [{"type": "cohort", "key": "id", "value": cohort_id} for cohort_id in expected_ids]

    @parameterized.expand(
        [
            ("off", {"filterTestAccounts": False}, False),
            ("absent", {}, False),
            ("on", {"filterTestAccounts": True}, True),
            ("string_true", {"filterTestAccounts": "true"}, True),
            ("one", {"filterTestAccounts": 1}, True),
            ("string_false", {"filterTestAccounts": "false"}, False),
        ]
    )
    def test_test_account_filters_are_leaves_only_when_the_set_turns_them_on(
        self, _name: str, filters: dict[str, Any], expected_included: bool
    ):
        test_account_leaf = {"type": "cohort", "key": "id", "value": 1}

        leaves = dashboard_filter_leaves(filters, [test_account_leaf])

        assert leaves == ([test_account_leaf] if expected_included else [])

    @parameterized.expand(
        [
            ("and_group", lambda leaf: {"type": "AND", "values": [leaf]}),
            ("nested_and_group_in_list", lambda leaf: [{"type": "AND", "values": [leaf]}]),
            ("or_group", lambda leaf: {"type": "OR", "values": [{"type": "AND", "values": [leaf]}]}),
        ]
    )
    def test_grouped_property_filters_are_leaves(self, _name: str, group):
        leaf = {"type": "cohort", "key": "id", "value": 1}

        leaves = dashboard_filter_leaves({"properties": group(leaf)})

        assert [{key: found.get(key) for key in leaf} for found in leaves] == [leaf]

    @parameterized.expand([("dashboard_filters",), ("tile_overrides",)])
    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_denied_dashboard_filters_saved_before_sharing_block_enabling(self, target: str, _flag):
        # Saved while unshared, so the save-time check did not run. Enabling the share must catch them.
        denied_filter = deny_warehouse_table_to_member(self.organization, self.team, self.user)
        filters = {"properties": [denied_filter]}
        dashboard = Dashboard.objects.create(
            team=self.team, created_by=self.user, filters=filters if target == "dashboard_filters" else {}
        )
        DashboardTile.objects.create(
            dashboard=dashboard,
            insight=Insight.objects.create(team=self.team, created_by=self.user),
            filters_overrides=filters if target == "tile_overrides" else {},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing", {"enabled": True}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "denied_warehouse_table" in str(response.json())
        assert not SharingConfiguration.objects.filter(team=self.team, enabled=True).exists()

    @parameterized.expand(
        [
            ("system_table_denied", "dashboard", "none", "SELECT id FROM system.dashboards", "system.dashboards"),
            ("logs_denied", "logs", "none", "SELECT body FROM logs", "logs"),
            ("logs_allowed", "logs", "viewer", "SELECT body FROM logs", None),
            ("tracing_denied", "tracing", "none", "SELECT name FROM posthog.trace_spans", "posthog.trace_spans"),
            ("tracing_allowed", "tracing", "viewer", "SELECT name FROM posthog.trace_spans", None),
            ("metrics_denied", "metrics", "none", "SELECT * FROM posthog.metric_samples", "posthog.metric_samples"),
            ("metrics_allowed", "metrics", "viewer", "SELECT * FROM posthog.metric_samples", None),
        ]
    )
    def test_table_access_denial_blocks_publishing(
        self, _name: str, resource: str, access_level: str, sql: str, denied_table: str | None
    ):
        AccessControl.objects.create(team=self.team, resource=resource, access_level=access_level)
        self.insight.query = {"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": sql}}
        self.insight.save()

        response = self._enable_sharing("insight")

        if denied_table is None:
            assert response.status_code == status.HTTP_200_OK, response.content
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert denied_table in str(response.json())
            assert not SharingConfiguration.objects.filter(team=self.team, enabled=True).exists()

    @parameterized.expand([("denied",), ("allowed",)])
    def test_runner_level_resource_access_gates_publishing(self, case: str):
        # AccountsQuery enforces access in validate_query_runner_access (resource level),
        # not per-table - the compile check alone is blind to it.
        self.insight.query = {"kind": "AccountsQuery"}
        self.insight.save()
        if case == "denied":
            AccessControl.objects.create(team=self.team, resource="customer_analytics", access_level="none")

        response = self._enable_sharing("insight")

        if case == "denied":
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "customer_analytics" in str(response.json())
            assert not SharingConfiguration.objects.filter(team=self.team, enabled=True).exists()
        else:
            assert response.status_code == status.HTTP_200_OK, response.content

    def test_already_enabled_share_is_not_regated(self):
        config = SharingConfiguration.objects.create(team=self.team, insight=self.insight, enabled=True)
        self._deny_warehouse()

        # Not an enable transition: settings edits on an already-published share stay possible
        # even if the editor has since lost access to the underlying tables.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/sharing",
            {"enabled": True, "settings": {"whitelabel": True}},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        config.refresh_from_db()
        assert config.enabled is True

    @parameterized.expand([("non_materialized",), ("materialized",)])
    def test_granted_view_over_denied_table_gates_unless_materialized(self, case: str):
        inner = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="restricted_inner",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        outer = DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="safe_view",
            query={"kind": "HogQLQuery", "query": "SELECT id FROM restricted_inner"},
            columns={"id": "String"},
        )
        AccessControl.objects.create(
            team=self.team, resource="warehouse_view", resource_id=str(inner.id), access_level="none"
        )
        self.insight.query = {
            "kind": "DataTableNode",
            "source": {"kind": "HogQLQuery", "query": "SELECT id FROM safe_view"},
        }
        self.insight.save()
        if case == "materialized":
            from products.warehouse_sources.backend.facade.models import DataWarehouseCredential, DataWarehouseTable

            credential = DataWarehouseCredential.objects.create(access_key="k", access_secret="s", team=self.team)
            backing = DataWarehouseTable.objects.create(
                name=outer.name,
                format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
                team=self.team,
                credential=credential,
                url_pattern=outer.url_pattern,
                columns={"id": "String"},
            )
            outer.table = backing
            outer.is_materialized = True
            outer.save(update_fields=["table", "is_materialized"])

        response = self._enable_sharing("insight")

        if case == "materialized":
            # A granted materialized view resolves to its backing table - the recommended
            # "grant safe views" setup stays publishable.
            assert response.status_code == status.HTTP_200_OK, response.content
        else:
            # A non-materialized view re-resolves through its underlying tables, exactly like
            # the publisher's own in-app run - so it can't be published either. This is the
            # compile-vs-name-level distinction: a name-level check would let this through.
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "restricted_inner" in str(response.json())

    def test_unparseable_query_does_not_block_publishing(self):
        self._deny_warehouse()
        self.insight.query = {
            "kind": "DataTableNode",
            "source": {"kind": "HogQLQuery", "query": "SELECT FROM WHERE ((("},
        }
        self.insight.save()

        # A broken query errors for everyone at view time - that's not an access problem,
        # so it must not block publishing.
        response = self._enable_sharing("insight")

        assert response.status_code == status.HTTP_200_OK, response.content


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestSaveTimeAccessBlock(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.MEMBER
        membership.save()

        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="governed_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        self.insight = Insight.objects.create(
            team=self.team,
            query={"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "SELECT 1 AS one"}},
            created_by=self.user,
        )

    def _deny_editor(self) -> None:
        AccessControl.objects.create(team=self.team, resource="warehouse_objects", access_level="none")

    _DENIED_QUERY = {"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"}}

    def _patch_insight_query(self):
        return self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/", {"query": self._DENIED_QUERY}
        )

    def test_query_update_blocked_when_a_modifier_reads_the_denied_view(self):
        # A warehouse events mapping parses id_field as an expression, so a saved query can reach a
        # denied view through its modifiers without naming it in the SQL.
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="open_view",
            query={"kind": "HogQLQuery", "query": "SELECT 2 AS id"},
            columns={"id": "String"},
        )
        governed_view = DataWarehouseSavedQuery.objects.get(team=self.team, name="governed_view")
        AccessControl.objects.create(
            team=self.team, resource="warehouse_view", resource_id=str(governed_view.id), access_level="none"
        )
        SharingConfiguration.objects.create(team=self.team, insight=self.insight, enabled=True)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/",
            {
                "query": {
                    "kind": "DataTableNode",
                    "source": {
                        "kind": "HogQLQuery",
                        "query": "SELECT id FROM open_view",
                        "modifiers": {
                            "dataWarehouseEventsModifiers": [
                                {
                                    "table_name": "open_view",
                                    "id_field": "(SELECT id FROM governed_view LIMIT 1)",
                                    "distinct_id_field": "id",
                                    "timestamp_field": "id",
                                }
                            ]
                        },
                    },
                }
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "governed_view" in str(response.json())

    @parameterized.expand(
        [
            ("direct", "this insight is publicly shared"),
            ("dashboard", "this insight is publicly shared"),
            ("notebook", "this insight is publicly shared"),
            ("subscription", "delivered by a subscription"),
            ("dashboard_subscription", "delivered by a subscription"),
            # Restoring the dashboard resumes delivery without a subscription write.
            ("deleted_dashboard_subscription", "delivered by a subscription"),
            # A selection whose insights are all deleted delivers every live tile.
            ("dashboard_subscription_with_deleted_selection", "delivered by a subscription"),
            # Deleting the dashboard hides its tiles; restoring it brings them back without a gate.
            ("dashboard_subscription_with_hidden_tile", "delivered by a subscription"),
        ]
    )
    def test_query_update_blocked_when_insight_is_shared_or_delivered(self, coverage: str, expected_reason: str):
        self._deny_editor()
        if coverage == "direct":
            SharingConfiguration.objects.create(team=self.team, insight=self.insight, enabled=True)
        elif coverage == "dashboard":
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
            DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
            SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        elif coverage == "subscription":
            create_subscription(team_id=self.team.id, insight_id=self.insight.id)
        elif coverage in ("dashboard_subscription", "deleted_dashboard_subscription"):
            dashboard = Dashboard.objects.create(
                team=self.team, created_by=self.user, deleted=coverage == "deleted_dashboard_subscription"
            )
            DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
            create_subscription(team_id=self.team.id, dashboard_id=dashboard.id)
        elif coverage == "dashboard_subscription_with_hidden_tile":
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
            DashboardTile.objects.create(dashboard=dashboard, insight=self.insight, deleted=True)
            create_subscription(team_id=self.team.id, dashboard_id=dashboard.id)
        elif coverage == "dashboard_subscription_with_deleted_selection":
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
            DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
            deleted_insight = Insight.objects.create(team=self.team, created_by=self.user, deleted=True)
            create_subscription(
                team_id=self.team.id, dashboard_id=dashboard.id, dashboard_export_insight_ids=[deleted_insight.id]
            )
        else:
            notebook = Notebook.objects.create(
                team=self.team,
                created_by=self.user,
                content={
                    "type": "doc",
                    "content": [
                        {
                            "type": "ph-query",
                            "attrs": {
                                "nodeId": "e1",
                                "query": {"kind": "SavedInsightNode", "shortId": self.insight.short_id},
                            },
                        }
                    ],
                },
            )
            SharingConfiguration.objects.create(team=self.team, notebook=notebook, enabled=True)

        response = self._patch_insight_query()

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected_reason in str(response.json())
        self.insight.refresh_from_db()
        assert self.insight.query == {
            "kind": "DataTableNode",
            "source": {"kind": "HogQLQuery", "query": "SELECT 1 AS one"},
        }

    @parameterized.expand(
        [
            ("no_share", {}),
            ("deleted_tile", {}),
            ("disabled_subscription", {"enabled": False}),
            ("deleted_subscription", {"deleted": True}),
        ]
    )
    def test_query_update_allowed_when_not_shared(self, coverage: str, subscription_fields: dict):
        self._deny_editor()
        if subscription_fields:
            create_subscription(team_id=self.team.id, insight_id=self.insight.id, **subscription_fields)
        if coverage == "deleted_tile":
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
            # The shared dashboard also carries a live tile for another insight. A share lookup
            # that matched the deleted tile and the live tile as two separate rows would report
            # this insight as shared.
            other_insight = Insight.objects.create(
                team=self.team,
                query={"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "SELECT 2 AS two"}},
                created_by=self.user,
            )
            DashboardTile.objects.create(dashboard=dashboard, insight=other_insight)
            DashboardTile.objects.create(dashboard=dashboard, insight=self.insight, deleted=True)
            SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)

        response = self._patch_insight_query()

        assert response.status_code == status.HTTP_200_OK, response.content

    def test_restoring_shared_dashboard_blocked_when_a_hidden_insight_changed(self):
        self._deny_editor()
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
        SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        dashboard_url = f"/api/projects/{self.team.id}/dashboards/{dashboard.id}"
        assert self.client.patch(dashboard_url, {"deleted": True}).status_code == status.HTTP_200_OK

        # The tiles are hidden with the dashboard, so the insight is not shared at this moment.
        assert self._patch_insight_query().status_code == status.HTTP_200_OK

        response = self.client.patch(dashboard_url, {"deleted": False})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "publicly shared" in str(response.json())
        dashboard.refresh_from_db()
        assert dashboard.deleted is True
        assert not DashboardTile.objects.filter(dashboard=dashboard, insight=self.insight).exists()

    @parameterized.expand([("stored_query",), ("query_in_same_patch",), ("dashboard_add_insight",)])
    def test_adding_insight_to_shared_dashboard_blocked(self, coverage: str):
        self._deny_editor()
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        payload: dict = {"dashboards": [dashboard.id]}
        if coverage == "query_in_same_patch":
            # The insight isn't shared yet, so only the dashboard gate runs. It must see the
            # incoming query, not the stored one that is about to be overwritten.
            payload["query"] = self._DENIED_QUERY
        else:
            self.insight.query = self._DENIED_QUERY
            self.insight.save()

        if coverage == "dashboard_add_insight":
            response = self.client.post(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/add_insight/", {"insight_id": self.insight.id}
            )
        else:
            response = self.client.patch(f"/api/projects/{self.team.id}/insights/{self.insight.id}/", payload)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "publicly shared" in str(response.json())
        assert not DashboardTile.objects.filter(dashboard=dashboard, insight=self.insight).exists()
        if coverage == "query_in_same_patch":
            self.insight.refresh_from_db()
            assert self.insight.query == {
                "kind": "DataTableNode",
                "source": {"kind": "HogQLQuery", "query": "SELECT 1 AS one"},
            }

    def test_adding_insight_already_on_shared_dashboard_returns_its_tile(self):
        self._deny_editor()
        self.insight.query = self._DENIED_QUERY
        self.insight.save()
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
        SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)

        response = self.client.post(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/add_insight/", {"insight_id": self.insight.id}
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["id"] == tile.id

    @parameterized.expand(
        [
            ("whole_dashboard", status.HTTP_400_BAD_REQUEST),
            ("insight_selection", status.HTTP_200_OK),
        ]
    )
    def test_adding_insight_to_dashboard_with_subscription(self, coverage: str, expected_status: int):
        self._deny_editor()
        self.insight.query = self._DENIED_QUERY
        self.insight.save()
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        selected_insight_ids: list[int] = []
        if coverage == "insight_selection":
            selected_insight = Insight.objects.create(
                team=self.team,
                query={"kind": "DataTableNode", "source": {"kind": "HogQLQuery", "query": "SELECT 2 AS two"}},
                created_by=self.user,
            )
            DashboardTile.objects.create(dashboard=dashboard, insight=selected_insight)
            selected_insight_ids.append(selected_insight.id)
        create_subscription(
            team_id=self.team.id, dashboard_id=dashboard.id, dashboard_export_insight_ids=selected_insight_ids
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/", {"dashboards": [dashboard.id]}
        )

        assert response.status_code == expected_status, response.content
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert "delivered by a subscription" in str(response.json())
        assert DashboardTile.objects.filter(dashboard=dashboard, insight=self.insight).exists() == (
            expected_status == status.HTTP_200_OK
        )

    def test_adding_insight_to_unshared_dashboard_allowed(self):
        self._deny_editor()
        self.insight.query = self._DENIED_QUERY
        self.insight.save()
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{self.insight.id}/", {"dashboards": [dashboard.id]}
        )

        assert response.status_code == status.HTTP_200_OK, response.content

    def _shared_notebook(self, content: dict) -> Notebook:
        notebook = Notebook.objects.create(team=self.team, created_by=self.user, content=content, version=1)
        SharingConfiguration.objects.create(team=self.team, notebook=notebook, enabled=True)
        return notebook

    def _patch_notebook_content(self, notebook: Notebook, content: dict):
        return self.client.patch(
            f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/",
            {"content": content, "version": notebook.version},
        )

    @parameterized.expand(
        [
            ("inline_query", {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"}),
            ("incomplete_query", {"kind": "HogQLQuery", "query": "SELECT FROM WHERE ((("}),
        ]
    )
    def test_notebook_edit_adding_inline_query(self, case: str, source: dict):
        self._deny_editor()
        notebook = self._shared_notebook({"type": "doc", "content": []})
        new_content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-query",
                    "attrs": {"nodeId": "n1", "query": {"kind": "DataTableNode", "source": source}},
                }
            ],
        }

        response = self._patch_notebook_content(notebook, new_content)

        if case == "inline_query":
            # A publicly shared notebook must not accept queries the editor can't run.
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "publicly shared" in str(response.json())
        else:
            # Broken mid-typing content isn't an access problem - autosave keeps flowing.
            assert response.status_code == status.HTTP_200_OK, response.content

    def test_notebook_edit_untouched_denied_query_does_not_gate(self):
        self._deny_editor()
        denied_node = {
            "type": "ph-query",
            "attrs": {
                "nodeId": "n1",
                "query": {
                    "kind": "DataTableNode",
                    "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
                },
            },
        }
        notebook = self._shared_notebook({"type": "doc", "content": [denied_node]})
        # Only the edit's delta is checked - pre-existing content never re-gates an autosave.
        new_content = {"type": "doc", "content": [denied_node, {"type": "paragraph"}]}

        response = self._patch_notebook_content(notebook, new_content)

        assert response.status_code == status.HTTP_200_OK, response.content

    def test_notebook_collab_save_blocked_for_denied_query(self):
        # Collab saves write content directly (not through NotebookSerializer.update), so the
        # guard must exist on that path too - otherwise collab-enabled notebooks bypass the gate.
        self._deny_editor()
        notebook = self._shared_notebook({"type": "doc", "content": []})
        new_content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-query",
                    "attrs": {
                        "nodeId": "n1",
                        "query": {
                            "kind": "DataTableNode",
                            "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
                        },
                    },
                }
            ],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/collab/save/",
            data={"client_id": "c1", "version": notebook.version, "steps": [], "content": new_content},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "publicly shared" in str(response.json())
        notebook.refresh_from_db()
        assert notebook.content == {"type": "doc", "content": []}

    def test_notebook_markdown_save_blocked_for_denied_query(self):
        # The markdown editor autosaves through collab/markdown_save, a third write path that also
        # persists content directly - without the guard here, markdown notebooks bypass the gate.
        self._deny_editor()
        notebook = self._shared_notebook({"type": "doc", "content": []})
        denied_query = {
            "kind": "DataTableNode",
            "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
        }
        new_content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-markdown-notebook",
                    "attrs": {
                        "nodeId": "markdown-notebook-v2",
                        "markdown": '<Query nodeId="q1" query={' + json.dumps(denied_query) + "} />",
                    },
                }
            ],
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks/{notebook.short_id}/collab/markdown_save/",
            data={"client_id": "c1", "version": notebook.version, "content": new_content, "text_content": ""},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "publicly shared" in str(response.json())
        notebook.refresh_from_db()
        assert notebook.content == {"type": "doc", "content": []}

    def test_notebook_embedding_denied_insight_blocked(self):
        self._deny_editor()
        self.insight.query = self._DENIED_QUERY
        self.insight.save()
        notebook = self._shared_notebook({"type": "doc", "content": []})
        new_content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-query",
                    "attrs": {
                        "nodeId": "e1",
                        "query": {"kind": "SavedInsightNode", "shortId": self.insight.short_id},
                    },
                }
            ],
        }

        response = self._patch_notebook_content(notebook, new_content)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "publicly shared" in str(response.json())

    @parameterized.expand(
        [
            ("dashboard_filters", "shared", status.HTTP_400_BAD_REQUEST),
            ("tile_overrides", "shared", status.HTTP_400_BAD_REQUEST),
            ("dashboard_filters", "subscription", status.HTTP_400_BAD_REQUEST),
            ("grouped_dashboard_filters", "shared", status.HTTP_400_BAD_REQUEST),
            ("grouped_tile_overrides", "shared", status.HTTP_400_BAD_REQUEST),
            ("null_dashboard_filters", "shared", status.HTTP_200_OK),
            ("breakdown_dashboard_filters", "shared", status.HTTP_400_BAD_REQUEST),
            ("metadata_breakdown_dashboard_filters", "shared", status.HTTP_400_BAD_REQUEST),
            ("list_breakdown_dashboard_filters", "shared", status.HTTP_400_BAD_REQUEST),
            ("untyped_dashboard_filters", "shared", status.HTTP_200_OK),
            ("untyped_breakdown_dashboard_filters", "shared", status.HTTP_200_OK),
            ("dashboard_filters", "none", status.HTTP_200_OK),
        ]
    )
    @patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True)
    def test_filters_through_denied_table_on_delivered_dashboard(
        self, target: str, exposure: str, expected: int, _flag
    ):
        denied_filter = deny_warehouse_table_to_member(self.organization, self.team, self.user)
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=self.insight)
        if exposure == "shared":
            SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
        elif exposure == "subscription":
            create_subscription(team_id=self.team.id, dashboard_id=dashboard.id)
        filters = {"properties": [denied_filter]}
        sent_filters: dict[str, Any] = filters
        if target.startswith("grouped"):
            sent_filters = {"properties": [{"type": "AND", "values": [denied_filter]}]}
        elif target.startswith("null"):
            sent_filters = {"properties": None}
        elif target.startswith("breakdown"):
            sent_filters = {
                "breakdown_filter": {"breakdown_type": "data_warehouse_person_property", "breakdown": "denied_join.id"}
            }
        elif target.startswith("metadata_breakdown"):
            sent_filters = {
                "breakdown_filter": {
                    "breakdown_type": "event_metadata",
                    "breakdown": "(SELECT any(id) FROM denied_warehouse_table)",
                }
            }
        elif target.startswith("list_breakdown"):
            sent_filters = {
                "breakdown_filter": {
                    "breakdown_type": "hogql",
                    "breakdown": ["distinct_id", "(SELECT count() FROM denied_warehouse_table)"],
                }
            }
        elif target.startswith("untyped_breakdown"):
            sent_filters = {"breakdown_filter": {"breakdown_type": [], "breakdown": "denied_join.id"}}
        elif target.startswith("untyped"):
            sent_filters = {"properties": [{"type": [], "key": "x", "value": "y"}]}
        payload = (
            {"filters": sent_filters}
            if target.endswith("dashboard_filters")
            else {"tiles": [{"id": tile.id, "filters_overrides": sent_filters}]}
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}", {**payload, "name": "Renamed"}
        )

        assert response.status_code == expected, response.content
        dashboard.refresh_from_db()
        tile.refresh_from_db()
        if expected == status.HTTP_400_BAD_REQUEST:
            assert "denied_warehouse_table" in str(response.json())
            assert dashboard.name != "Renamed"
            assert dashboard.filters == {}
            assert not tile.filters_overrides
        else:
            assert dashboard.filters == sent_filters


def _hogql(sql: str, **modifiers: str) -> dict[str, Any]:
    return {"kind": "HogQLQuery", "query": sql, "modifiers": modifiers}


@patch("posthoganalytics.feature_enabled", new=Mock(return_value=True))
class TestCohortPublishGate(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        self.hidden = Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        self.visible = Cohort.objects.create(team=self.team, name="Visible", is_static=True)
        self.hidden_dynamic = Cohort.objects.create(
            team=self.team,
            name="Hidden dynamic",
            groups=[{"properties": [{"key": "name", "value": "x", "type": "person"}]}],
        )
        self.visible_dynamic = Cohort.objects.create(
            team=self.team,
            name="Visible dynamic",
            groups=[{"properties": [{"key": "name", "value": "x", "type": "person"}]}],
        )
        for cohort in (self.hidden, self.hidden_dynamic):
            AccessControl.objects.create(
                team=self.team, resource="cohort", resource_id=str(cohort.pk), access_level="none"
            )

    def _outer_cohort(self, nested: Cohort, reference_type: str = "cohort") -> Cohort:
        return Cohort.objects.create(
            team=self.team,
            name=f"Includes {nested.name}",
            groups=[{"properties": [{"key": "id", "value": nested.pk, "type": reference_type}]}],
        )

    def _read_through_membership_view(self) -> dict[str, Any]:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="membership_view",
            query={"kind": "HogQLQuery", "query": "SELECT person_id FROM static_cohort_people"},
            columns={"person_id": "String"},
        )
        return _hogql("SELECT person_id FROM membership_view")

    def _name_tied_with_readable(self) -> dict[str, Any]:
        Cohort.objects.create(team=self.team, name="Hidden", is_static=True)
        return _hogql("SELECT id FROM persons WHERE id IN COHORT 'Hidden'")

    def _slow_outer_cohort_query(self, nested: Cohort) -> dict[str, Any]:
        return self._slow_cohort_query(self._outer_cohort(nested))

    def _slow_cohort_with_event_filter(self, hogql: str) -> dict[str, Any]:
        outer = Cohort.objects.create(
            team=self.team,
            name="Performed a filtered pageview",
            groups=[
                {
                    "properties": [
                        {
                            "key": "$pageview",
                            "type": "behavioral",
                            "value": "performed_event",
                            "event_type": "events",
                            "time_value": 30,
                            "time_interval": "day",
                            "event_filters": [{"type": "hogql", "key": hogql}],
                        }
                    ]
                }
            ],
        )
        return self._slow_cohort_query(outer)

    def _value_under_a_stale_variable_id(self, cohort: Cohort) -> dict[str, Any]:
        InsightVariable.objects.create(team=self.team, name="Target", code_name="target", type="Number")
        stale_id = "00000000-0000-0000-0000-000000000000"
        return {
            "kind": "DataVisualizationNode",
            "source": {
                "kind": "HogQLQuery",
                "query": "SELECT id FROM persons WHERE id IN COHORT {variables.target}",
                "variables": {stale_id: {"variableId": stale_id, "code_name": "target", "value": cohort.pk}},
            },
        }

    def _action(self, step_properties: list[dict[str, Any]]) -> Any:
        return create_action(
            team=self.team, name="Filtered pageview", steps_json=[{"event": "$pageview", "properties": step_properties}]
        )

    def _slow_cohort_on_action(
        self,
        step_properties: list[dict[str, Any]],
        action_key: Callable[[int], Any] = lambda action_id: action_id,
        *,
        as_sequence_step: bool = False,
    ) -> dict[str, Any]:
        action = self._action(step_properties)
        behavioral_filter: dict[str, Any] = {
            "key": action_key(action.id),
            "type": "behavioral",
            "value": "performed_event",
            "event_type": "actions",
            "time_value": 30,
            "time_interval": "day",
        }
        if as_sequence_step:
            behavioral_filter.update(
                key="$pageview",
                event_type="events",
                value="performed_event_sequence",
                seq_event=action_key(action.id),
                seq_event_type="actions",
                seq_time_value=1,
                seq_time_interval="day",
            )
        outer = Cohort.objects.create(
            team=self.team, name="Performed the action", groups=[{"properties": [behavioral_filter]}]
        )
        return self._slow_cohort_query(outer)

    def _slow_cohort_with_hogql_filter(self, hogql: str) -> Cohort:
        return Cohort.objects.create(
            team=self.team, name="HogQL filter", groups=[{"properties": [{"type": "hogql", "key": hogql}]}]
        )

    def _slow_cohort_query(self, outer: Cohort) -> dict[str, Any]:
        patcher = patch("posthog.hogql.functions.cohort._is_cohort_fast_enough_to_inline", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        return _hogql(f"SELECT id FROM persons WHERE id IN COHORT {outer.pk}", inlineCohortCalculation="auto")

    def _membership_read_without_cohort_restrictions(self) -> dict[str, Any]:
        AccessControl.objects.filter(team=self.team, resource="cohort").delete()
        return _hogql("SELECT person_id FROM cohort_people")

    @parameterized.expand(
        [
            (f"{reference}_{via}", via, reference, expected)
            for via in ("subquery", "leftjoin", "leftjoin_conjoined")
            for reference, expected in (("hidden", ["cohort"]), ("visible", []), ("visible_dynamic", []))
        ]
    )
    def test_in_cohort_by_id_is_denied_only_for_a_hidden_cohort(self, _name, via, reference, expected):
        cohort = getattr(self, reference)
        query = _hogql(
            f"SELECT id FROM persons WHERE id IN COHORT {cohort.pk}", inCohortVia=via, inlineCohortCalculation="off"
        )

        assert denied_query_resources(self.user, self.team, [query]) == expected

    @parameterized.expand(
        [
            ("name_of_hidden", lambda t: _hogql("SELECT id FROM persons WHERE id IN COHORT 'Hidden'"), ["cohort"]),
            ("name_tied_with_readable", lambda t: t._name_tied_with_readable(), ["cohort"]),
            ("raw_cohort_people", lambda t: _hogql("SELECT person_id FROM raw_cohort_people"), ["cohort"]),
            ("static_cohort_people", lambda t: _hogql("SELECT person_id FROM static_cohort_people"), ["cohort"]),
            ("cohort_people", lambda t: _hogql("SELECT person_id FROM cohort_people"), ["cohort"]),
            ("view_reading_membership", lambda t: t._read_through_membership_view(), ["cohort"]),
            (
                "membership_without_cohort_restrictions",
                lambda t: t._membership_read_without_cohort_restrictions(),
                [],
            ),
            (
                "inlined_with_hidden_dynamic_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.hidden_dynamic).pk}",
                    inlineCohortCalculation="always",
                ),
                ["cohort"],
            ),
            (
                "inlined_with_hidden_static_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.hidden).pk}",
                    inlineCohortCalculation="always",
                ),
                ["cohort"],
            ),
            *[
                (
                    f"inlined_with_{nested}_nested_by_{reference_type}",
                    lambda t, nested=nested, reference_type=reference_type: _hogql(
                        f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(getattr(t, nested), reference_type).pk}",
                        inlineCohortCalculation="always",
                    ),
                    ["cohort"],
                )
                for nested, reference_type in (
                    ("hidden_dynamic", "precalculated-cohort"),
                    ("hidden_dynamic", "dynamic-cohort"),
                    ("hidden", "static-cohort"),
                )
            ],
            *[
                (
                    f"inlined_with_{nested}_two_levels_down_by_{reference_type}",
                    lambda t, nested=nested, reference_type=reference_type: _hogql(
                        f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t._outer_cohort(getattr(t, nested), reference_type)).pk}",
                        inlineCohortCalculation="always",
                    ),
                    ["cohort"],
                )
                for nested, reference_type in (("hidden_dynamic", "cohort"), ("hidden", "static-cohort"))
            ],
            (
                "inlined_with_hidden_behind_a_readable_precalculated_reference",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t._outer_cohort(t.hidden_dynamic), 'precalculated-cohort').pk}",
                    inlineCohortCalculation="always",
                ),
                [],
            ),
            (
                "inlined_with_readable_dynamic_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.visible_dynamic, 'dynamic-cohort').pk}",
                    inlineCohortCalculation="always",
                ),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter(f"person_id IN COHORT {t.hidden.pk}"),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_exclusion_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter(f"person_id NOT IN COHORT {t.hidden.pk}"),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_subquery_in_an_event_filter",
                lambda t: t._slow_cohort_with_event_filter("person_id IN (SELECT person_id FROM cohort_people)"),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_an_unparseable_event_filter_fails_closed",
                lambda t: t._slow_cohort_with_event_filter("person_id IN ("),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_readable_cohort_in_an_event_filter_fails_closed",
                lambda t: t._slow_cohort_with_event_filter(f"person_id IN COHORT {t.visible.pk}"),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_an_event_filter_that_reads_no_cohort",
                lambda t: t._slow_cohort_with_event_filter("properties.$browser = 'Chrome'"),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_a_top_level_hogql_filter",
                lambda t: t._slow_cohort_query(t._slow_cohort_with_hogql_filter(f"person_id IN COHORT {t.hidden.pk}")),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_a_nested_cohorts_hogql_filter",
                lambda t: t._slow_outer_cohort_query(
                    t._slow_cohort_with_hogql_filter(f"person_id IN COHORT {t.hidden.pk}")
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_an_action_step",
                lambda t: t._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": t.hidden.pk}]),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_a_sequence_action_step",
                lambda t: t._slow_cohort_on_action(
                    [{"type": "cohort", "key": "id", "value": t.hidden.pk}], as_sequence_step=True
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_read_in_an_action_step_hogql_filter",
                lambda t: t._slow_cohort_on_action([{"type": "hogql", "key": f"person_id IN COHORT {t.hidden.pk}"}]),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_hidden_cohort_in_an_action_step_by_a_signed_id",
                lambda t: t._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": f"+{t.hidden.pk}"}]),
                ["cohort"],
            ),
            *[
                (
                    f"too_slow_to_inline_with_an_action_step_{reference_type}_filter_on_a_dynamic_cohort_over_hidden",
                    lambda t, reference_type=reference_type: t._slow_cohort_on_action(
                        [{"type": reference_type, "key": "id", "value": t._outer_cohort(t.hidden).pk}]
                    ),
                    ["cohort"],
                )
                for reference_type in ("static-cohort", "precalculated-cohort")
            ],
            (
                "too_slow_to_inline_on_an_action_named_by_a_signed_id",
                lambda t: t._slow_cohort_on_action(
                    [{"type": "cohort", "key": "id", "value": t.hidden.pk}],
                    action_key=lambda action_id: f"+{action_id}",
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_an_action_call_in_an_event_filter_fails_closed",
                lambda t: t._slow_cohort_with_event_filter(
                    f"matchesAction({t._action([{'type': 'cohort', 'key': 'id', 'value': t.hidden.pk}]).id})"
                ),
                ["cohort"],
            ),
            (
                "too_slow_to_inline_with_a_readable_cohort_in_an_action_step",
                lambda t: t._slow_cohort_on_action([{"type": "cohort", "key": "id", "value": t.visible.pk}]),
                [],
            ),
            (
                "too_slow_to_inline_with_hidden_static_nested",
                lambda t: t._slow_outer_cohort_query(t.hidden),
                ["cohort"],
            ),
            (
                "hidden_value_under_a_stale_variable_id",
                lambda t: t._value_under_a_stale_variable_id(t.hidden),
                ["cohort"],
            ),
            (
                "readable_value_under_a_stale_variable_id",
                lambda t: t._value_under_a_stale_variable_id(t.visible),
                [],
            ),
            (
                "variable_that_is_not_an_object",
                lambda t: {
                    "kind": "DataVisualizationNode",
                    "source": _hogql("SELECT 1") | {"variables": {"target": None}},
                },
                [],
            ),
            (
                "inlined_with_readable_static_nested",
                lambda t: _hogql(
                    f"SELECT id FROM persons WHERE id IN COHORT {t._outer_cohort(t.visible).pk}",
                    inlineCohortCalculation="always",
                ),
                [],
            ),
        ]
    )
    def test_cohort_reads_are_denied_when_they_reach_a_hidden_cohort(self, _name, build_query, expected):
        query = build_query(self)

        assert denied_query_resources(self.user, self.team, [query]) == expected

    @parameterized.expand(
        [
            (f"{path}_{reference}", path, reference)
            for path in (
                "share",
                "variables_save",
                "variables_save_partial_subscription",
                "add_insight",
                "insight_edit",
                "insight_edit_unshared_dashboard",
                "restore",
                "share_stale_variable_id",
                "filters_save_naming_a_variable",
                "filters_and_variables_save",
                "tile_overrides_save_naming_a_variable",
                "tile_undelete_with_overrides_naming_a_variable",
                "tile_undelete_with_stored_overrides_naming_a_variable",
                "tile_copy_with_overrides_naming_a_variable",
                "tile_copy_group_with_overrides_naming_a_variable",
                "tile_move_with_overrides_naming_a_variable",
                "tile_readd_with_overrides_naming_a_variable",
                "share_insight_value_naming_the_cohort",
                "tile_override_cleared",
                "restore_with_variables",
                "restore_with_variables_partial_subscription",
                "subscription_create",
                "restore_partial_subscription",
                "restore_with_tile_override",
                "insight_edit_deleted_tile_partial_subscription",
                "insight_bulk_restore",
            )
            for reference in ("hidden", "visible")
        ]
    )
    def test_dashboard_variable_overrides_reading_a_hidden_cohort_block_publishing(
        self, _name: str, path: str, reference: str
    ):
        variable = InsightVariable.objects.create(team=self.team, name="Target", code_name="target", type="Number")
        variable_id = str(variable.id)
        saved_id = "00000000-0000-0000-0000-000000000000" if path == "share_stale_variable_id" else variable_id
        sql = (
            "SELECT event FROM events WHERE {filters}"
            if path in ("filters_save_naming_a_variable", "filters_and_variables_save", "restore_with_tile_override")
            or path.startswith("tile_")
            else "SELECT id FROM persons WHERE id IN COHORT {variables.target}"
        )
        filters_naming_a_variable = {"properties": [{"type": "hogql", "key": "person_id IN COHORT {variables.target}"}]}
        # The insight's own value is what the dashboard's sharing token serves through the insight API.
        insight_value = self.visible if path != "share_insight_value_naming_the_cohort" else getattr(self, reference)
        query = {
            "kind": "DataVisualizationNode",
            "source": {
                "kind": "HogQLQuery",
                "query": sql,
                "variables": {saved_id: {"variableId": saved_id, "code_name": "target", "value": insight_value.pk}},
            },
        }
        overrides = {
            variable_id: {"variableId": variable_id, "code_name": "target", "value": getattr(self, reference).pk}
        }
        visible_overrides = {variable_id: {"variableId": variable_id, "code_name": "target", "value": self.visible.pk}}
        insight = Insight.objects.create(
            team=self.team,
            query=None if path.startswith("insight_edit") else query,
            created_by=self.user,
            deleted=path == "insight_bulk_restore",
        )
        dashboard = Dashboard.objects.create(
            team=self.team,
            created_by=self.user,
            variables={}
            if path.startswith("variables_save")
            else visible_overrides
            if path in ("share_insight_value_naming_the_cohort", "filters_and_variables_save")
            or path.startswith("restore_with_variables")
            else overrides,
            filters=filters_naming_a_variable if path == "tile_override_cleared" else {},
            deleted=path.startswith("restore"),
        )
        if path in (
            "tile_copy_with_overrides_naming_a_variable",
            "tile_move_with_overrides_naming_a_variable",
            "tile_copy_group_with_overrides_naming_a_variable",
        ):
            source = Dashboard.objects.create(team=self.team, created_by=self.user)
            tile = DashboardTile.objects.create(
                dashboard=source, insight=insight, filters_overrides=filters_naming_a_variable, group_key="group"
            )
        elif path != "add_insight":
            tile = DashboardTile.objects.create(
                dashboard=dashboard,
                insight=insight,
                deleted=path.startswith("restore")
                or path
                in (
                    "tile_undelete_with_overrides_naming_a_variable",
                    "tile_undelete_with_stored_overrides_naming_a_variable",
                    "tile_readd_with_overrides_naming_a_variable",
                    "insight_edit_deleted_tile_partial_subscription",
                    "insight_bulk_restore",
                ),
                filters_overrides={"properties": [{"type": "hogql", "key": "1 = 1"}]}
                if path == "tile_override_cleared"
                else filters_naming_a_variable
                if path
                in (
                    "tile_readd_with_overrides_naming_a_variable",
                    "tile_undelete_with_stored_overrides_naming_a_variable",
                )
                else {},
            )
        if path == "insight_edit_unshared_dashboard":
            SharingConfiguration.objects.create(team=self.team, insight=insight, enabled=True)
        elif path in (
            "variables_save_partial_subscription",
            "restore_with_variables_partial_subscription",
            "restore_partial_subscription",
            "insight_edit_deleted_tile_partial_subscription",
        ):
            create_subscription(
                team_id=self.team.id, dashboard_id=dashboard.id, dashboard_export_insight_ids=[insight.id]
            )
        elif not path.startswith("share") and path != "subscription_create":
            SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)

        if path.startswith("share"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing", {"enabled": True}
            )
        elif path.startswith("variables_save"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}", {"variables": overrides}, format="json"
            )
        elif path in ("add_insight", "tile_readd_with_overrides_naming_a_variable"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/insights/{insight.id}", {"dashboards": [dashboard.id]}, format="json"
            )
        elif path == "subscription_create":
            with patch("products.subscriptions.backend.logic.subscription_writes.sync_connect"):
                response = self.client.post(
                    f"/api/projects/{self.team.id}/subscriptions",
                    {
                        "dashboard": dashboard.id,
                        "dashboard_export_insights": [insight.id],
                        "target_type": "email",
                        "target_value": "member@example.com",
                        "frequency": "weekly",
                        "interval": 1,
                        "start_date": "2022-01-01T00:00:00",
                    },
                    format="json",
                )
        elif path in ("restore", "restore_partial_subscription"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}", {"deleted": False}, format="json"
            )
        elif path == "restore_with_tile_override":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"deleted": False, "tiles": [{"id": tile.id, "filters_overrides": filters_naming_a_variable}]},
                format="json",
            )
        elif path.startswith("restore_with_variables"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"deleted": False, "variables": overrides},
                format="json",
            )
        elif path == "tile_override_cleared":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"tiles": [{"id": tile.id, "filters_overrides": {}}]},
                format="json",
            )
        elif path == "filters_save_naming_a_variable":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"filters": filters_naming_a_variable},
                format="json",
            )
        elif path == "filters_and_variables_save":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"filters": filters_naming_a_variable, "variables": overrides},
                format="json",
            )
        elif path == "tile_overrides_save_naming_a_variable":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"tiles": [{"id": tile.id, "filters_overrides": filters_naming_a_variable}]},
                format="json",
            )
        elif path == "tile_undelete_with_overrides_naming_a_variable":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"tiles": [{"id": tile.id, "deleted": False, "filters_overrides": filters_naming_a_variable}]},
                format="json",
            )
        elif path == "tile_undelete_with_stored_overrides_naming_a_variable":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"tiles": [{"id": tile.id, "deleted": False}]},
                format="json",
            )
        elif path == "tile_copy_group_with_overrides_naming_a_variable":
            response = self.client.post(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/copy_group",
                {"fromDashboardId": source.id, "groupKey": "group"},
                format="json",
            )
        elif path == "insight_bulk_restore":
            response = self.client.post(
                f"/api/projects/{self.team.id}/insights/bulk_restore", {"ids": [insight.id]}, format="json"
            )
        elif path == "tile_copy_with_overrides_naming_a_variable":
            response = self.client.post(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/copy_tile",
                {"fromDashboardId": source.id, "tileId": tile.id},
                format="json",
            )
        elif path == "tile_move_with_overrides_naming_a_variable":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{source.id}/move_tile",
                {"to_dashboard": dashboard.id, "tile": {"id": tile.id}},
                format="json",
            )
        else:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/insights/{insight.id}", {"query": query}, format="json"
            )

        if reference == "visible" or path == "insight_edit_unshared_dashboard":
            assert response.status_code in (status.HTTP_200_OK, status.HTTP_201_CREATED), response.content
        else:
            assert response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN), response.content
            assert "`cohort`" in str(response.json())
        if path.startswith("restore") or path == "insight_bulk_restore":
            tile.refresh_from_db()
            assert tile.deleted == (reference == "hidden")

    def test_a_tile_id_that_is_not_an_int_is_refused(self):
        variable = InsightVariable.objects.create(team=self.team, name="Target", code_name="target", type="Number")
        insight = Insight.objects.create(
            team=self.team,
            query={"kind": "DataVisualizationNode", "source": _hogql("SELECT event FROM events WHERE {filters}")},
            created_by=self.user,
        )
        dashboard = Dashboard.objects.create(
            team=self.team,
            created_by=self.user,
            variables={
                str(variable.id): {"variableId": str(variable.id), "code_name": "target", "value": self.hidden.pk}
            },
        )
        tile = DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
            {
                "tiles": [
                    {
                        "id": float(tile.id),
                        "filters_overrides": {
                            "properties": [{"type": "hogql", "key": "person_id IN COHORT {variables.target}"}]
                        },
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        tile.refresh_from_db()
        assert tile.filters_overrides == {}

    def test_a_cohort_filter_value_that_is_not_an_id_fails_closed(self):
        leaf = {"type": "cohort", "key": "id", "value": float(self.visible.pk)}

        assert table_blocking_property_filters(self.user, self.team, [leaf], check_cohorts=True) == "cohort"

    def test_sharing_an_insight_on_a_hidden_cohort_is_refused(self):
        insight = Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataTableNode",
                "source": _hogql(f"SELECT id FROM persons WHERE id IN COHORT {self.hidden.pk}"),
            },
            created_by=self.user,
        )

        response = self.client.patch(f"/api/projects/{self.team.id}/insights/{insight.id}/sharing", {"enabled": True})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "`cohort`" in str(response.json())
        assert not SharingConfiguration.objects.filter(team=self.team, enabled=True).exists()

    @parameterized.expand([("in_cohort_by_id",), ("membership_table",), ("dashboard_filter_save",)])
    def test_org_admin_is_not_gated_on_hidden_cohorts(self, path: str):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

        if path == "dashboard_filter_save":
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
            SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}",
                {"filters": self._cohort_filters("property", self.hidden)},
            )
            assert response.status_code == status.HTTP_200_OK, response.content
        else:
            sql = (
                f"SELECT id FROM persons WHERE id IN COHORT {self.hidden.pk}"
                if path == "in_cohort_by_id"
                else "SELECT person_id FROM cohort_people"
            )
            assert denied_query_resources(self.user, self.team, [_hogql(sql)]) == []

    def _cohort_filters(self, kind: str, cohort: Cohort) -> dict[str, Any]:
        if kind == "property":
            return {"properties": [{"type": "cohort", "key": "id", "value": cohort.pk}]}
        if kind == "property_float":
            return {"properties": [{"type": "cohort", "key": "id", "value": float(cohort.pk)}]}
        if kind == "breakdown_float":
            return {"breakdown_filter": {"breakdown_type": "cohort", "breakdown": [float(cohort.pk)]}}
        if kind == "test_accounts":
            self.team.test_account_filters = [{"type": "cohort", "key": "id", "value": cohort.pk}]
            self.team.save()
            return {"filterTestAccounts": True}
        return {"breakdown_filter": {"breakdown_type": "cohort", "breakdown": [cohort.pk, "all"]}}

    @parameterized.expand(
        [
            (f"{kind}_{reference}_{location}_{path}", kind, reference, location, path)
            for kind in ("property", "property_float", "breakdown", "breakdown_float", "test_accounts")
            for location in ("dashboard_filters", "tile_overrides")
            for path in ("save", "share")
            for reference in ("hidden", "visible")
            if reference == "hidden" or location == "dashboard_filters"
        ]
    )
    def test_dashboard_filters_reading_a_hidden_cohort_block_publishing(
        self, _name: str, kind: str, reference: str, location: str, path: str
    ):
        filters = self._cohort_filters(kind, getattr(self, reference))
        dashboard = Dashboard.objects.create(team=self.team, created_by=self.user)
        tile = DashboardTile.objects.create(
            dashboard=dashboard, insight=Insight.objects.create(team=self.team, created_by=self.user)
        )
        if path == "save":
            SharingConfiguration.objects.create(team=self.team, dashboard=dashboard, enabled=True)
            payload = (
                {"filters": filters}
                if location == "dashboard_filters"
                else {"tiles": [{"id": tile.id, "filters_overrides": filters}]}
            )
            response = self.client.patch(f"/api/projects/{self.team.id}/dashboards/{dashboard.id}", payload)
        else:
            if location == "dashboard_filters":
                Dashboard.objects.filter(pk=dashboard.pk).update(filters=filters)
            else:
                DashboardTile.objects.filter(pk=tile.pk).update(filters_overrides=filters)
            response = self.client.patch(
                f"/api/projects/{self.team.id}/dashboards/{dashboard.id}/sharing", {"enabled": True}
            )

        if reference == "visible":
            assert response.status_code == status.HTTP_200_OK, response.content
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "`cohort`" in str(response.json())
