import io
import json
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any, Literal, Optional
from urllib.parse import urlencode

import pytest
import time_machine
from posthog.test.base import APIBaseTest, _create_event, flush_persons_and_events
from unittest.mock import ANY, AsyncMock, patch

from django.http import HttpResponse
from django.utils.timezone import now

import redis.exceptions
import requests.exceptions
from boto3 import resource
from botocore.client import Config
from parameterized import parameterized
from PIL import Image
from prometheus_client import CollectorRegistry, Counter
from rest_framework import status

from posthog.hogql.errors import QueryError

from posthog.exceptions import ClickHouseAtCapacity
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.rate_limit import (
    ExportCreateBurstRateThrottle,
    ExportImageReadCreateBurstRateThrottle,
    ExportImageReadCreateProjectBurstRateThrottle,
)
from posthog.settings import (
    HOGQL_INCREASED_MAX_EXECUTION_TIME,
    OBJECT_STORAGE_ACCESS_KEY_ID,
    OBJECT_STORAGE_BUCKET,
    OBJECT_STORAGE_ENDPOINT,
    OBJECT_STORAGE_SECRET_ACCESS_KEY,
)
from posthog.tasks import exporter
from posthog.test.anti_ssrf import mock_anti_ssrf_dns_lookup
from posthog.test.insight_queries import browser_filtered_pageview_query

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.exports.backend.api.exports import BLOCKING_EXPORTS_PER_TEAM, _blocking_exports_limiter
from products.exports.backend.facade import exporters as export_handlers
from products.exports.backend.facade.api import EXPORT_WORKFLOW_TIMEOUT
from products.exports.backend.facade.exporters import get_asset_renderer
from products.exports.backend.models.exported_asset import DATASET_EXPORT_KIND, ExportedAsset
from products.exports.backend.source_authentication import ExportTarget, required_scopes_for_export_target
from products.exports.backend.tasks.failure_handler import FAILURE_TYPE_SYSTEM, FAILURE_TYPE_USER
from products.exports.backend.tasks.image_exporter import export_image
from products.product_analytics.backend.facade.models import Insight
from products.product_analytics.backend.presentation.insight import InsightSerializer

# The renderer session replay registers for video exports bounds how long one may take.
_video_renderer = get_asset_renderer("video/mp4")
assert _video_renderer is not None
RASTERIZE_WORKFLOW_TIMEOUT = _video_renderer.timeout

TEST_ROOT_BUCKET = "test_exports"

HOGQL_EXPORT_SOURCE = {"kind": "HogQLQuery", "query": "select 1"}
LOGS_EXPORT_SOURCE = {
    "kind": "LogsQuery",
    "dateRange": {"date_from": "-1h"},
    "filterGroup": {"type": "AND", "values": []},
    "severityLevels": [],
    "serviceNames": [],
}


def get_counter_value(counter: Counter, labels: dict) -> float:
    """Get counter value using the _metrics dict directly (works across threads)."""
    label_values = tuple(str(labels.get(label, "")) for label in counter._labelnames)
    metric = counter._metrics.get(label_values)
    if metric is None:
        return 0.0
    value_container = getattr(metric, "_value", None)
    return value_container.get() if value_container else 0.0


def _two_color_png(width: int, height: int) -> bytes:
    image = Image.new("RGB", (width, height), (255, 0, 0))
    image.paste((0, 0, 255), (0, height // 2, width, height))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class TestExports(APIBaseTest):
    exported_asset: ExportedAsset
    dashboard: Dashboard
    insight: Insight
    tile: DashboardTile

    def teardown_method(self, method) -> None:
        s3 = resource(
            "s3",
            endpoint_url=OBJECT_STORAGE_ENDPOINT,
            aws_access_key_id=OBJECT_STORAGE_ACCESS_KEY_ID,
            aws_secret_access_key=OBJECT_STORAGE_SECRET_ACCESS_KEY,
            config=Config(signature_version="s3v4"),
            region_name="us-east-1",
        )
        bucket = s3.Bucket(OBJECT_STORAGE_BUCKET)
        bucket.objects.filter(Prefix=TEST_ROOT_BUCKET).delete()

    def test_heatmap_export_requires_heatmap_scope(self) -> None:
        assert required_scopes_for_export_target(
            ExportTarget(
                export_format=ExportedAsset.ExportFormat.PNG,
                has_insight=False,
                has_dashboard=False,
                export_context={"heatmap_url": "https://example.com/page"},
            )
        ) == ["export:write", "heatmap:read"]

    @parameterized.expand(
        [
            (
                "us_same_origin",
                "https://us.posthog.com",
                "https://us.posthog.com/api/environments/1/heatmap_screenshots/2/content/",
                201,
            ),
            (
                "eu_same_origin",
                "https://eu.posthog.com",
                "https://eu.posthog.com/api/environments/1/heatmap_screenshots/2/content/",
                201,
            ),
            ("cross_origin", "https://us.posthog.com", "https://example.com/collect", 400),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_screenshot_heatmap_export_requires_same_origin_url(
        self, _name: str, site_url: str, heatmap_url: str, expected_status: int, mock_exporter_task
    ) -> None:
        with self.settings(SITE_URL=site_url), mock_anti_ssrf_dns_lookup():
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports/",
                {
                    "export_format": ExportedAsset.ExportFormat.PNG,
                    "export_context": {
                        "heatmap_url": heatmap_url,
                        "heatmap_data_url": "https://example.com/page",
                        "heatmap_type": "screenshot",
                    },
                },
            )

        assert response.status_code == expected_status
        if expected_status == status.HTTP_201_CREATED:
            mock_exporter_task.assert_called_once()
        else:
            mock_exporter_task.assert_not_called()

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.dashboard = Dashboard.objects.create(team=cls.team, name="example dashboard", created_by=cls.user)
        cls.insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=cls.team,
            created_by=cls.user,
            name="example insight",
        )
        cls.tile = DashboardTile.objects.create(dashboard=cls.dashboard, insight=cls.insight)
        cls.exported_asset = ExportedAsset.objects.create(
            team=cls.team, dashboard_id=cls.dashboard.id, export_format="image/png", created_by=cls.user
        )

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_api_path_export_rejects_mutating_requests(self, mock_exporter_task) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports/",
            {
                "export_format": "text/csv",
                "export_context": {
                    "path": f"/api/organizations/{self.organization.id}/invites/",
                    "method": "POST",
                    "body": {"target_email": "security-test@example.com", "level": 8},
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_exporter_task.assert_not_called()

    @parameterized.expand(
        [
            ("form_missing_query_scope", HOGQL_EXPORT_SOURCE, ["export:write"], status.HTTP_403_FORBIDDEN, "multipart"),
            (
                "form_logs_missing_scope",
                LOGS_EXPORT_SOURCE,
                ["export:write", "query:read"],
                status.HTTP_403_FORBIDDEN,
                "multipart",
            ),
            (
                "form_logs_scope",
                LOGS_EXPORT_SOURCE,
                ["export:write", "query:read", "logs:read"],
                status.HTTP_201_CREATED,
                "multipart",
            ),
            (
                "urlencoded_missing_scope",
                LOGS_EXPORT_SOURCE,
                ["export:write", "query:read"],
                status.HTTP_403_FORBIDDEN,
                "urlencoded",
            ),
            (
                "urlencoded_logs_scope",
                LOGS_EXPORT_SOURCE,
                ["export:write", "query:read", "logs:read"],
                status.HTTP_201_CREATED,
                "urlencoded",
            ),
            ("missing_query_scope", HOGQL_EXPORT_SOURCE, ["export:write"], status.HTTP_403_FORBIDDEN, "json"),
            ("query_scope", HOGQL_EXPORT_SOURCE, ["export:write", "query:read"], status.HTTP_201_CREATED, "json"),
            (
                "logs_missing_logs_scope",
                LOGS_EXPORT_SOURCE,
                ["export:write", "query:read"],
                status.HTTP_403_FORBIDDEN,
                "json",
            ),
            (
                "logs_scope",
                LOGS_EXPORT_SOURCE,
                ["export:write", "query:read", "logs:read"],
                status.HTTP_201_CREATED,
                "json",
            ),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_query_export_requires_query_scope(
        self, _name: str, source: dict, scopes: list[str], expected_status: int, request_format: str, mock_exporter_task
    ) -> None:
        token = generate_random_token_personal()
        personal_api_key = PersonalAPIKey.objects.create(
            user=self.user,
            label="query export key",
            secure_value=hash_key_value(token),
            scopes=scopes,
            scoped_teams=[self.team.id],
        )

        payload = {
            "export_format": "text/csv",
            "export_context": {"source": source} if request_format == "json" else json.dumps({"source": source}),
        }
        if request_format == "urlencoded":
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports/",
                urlencode(payload),
                content_type="application/x-www-form-urlencoded",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        else:
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports/",
                payload,
                format=request_format,
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )

        assert response.status_code == expected_status
        if expected_status == status.HTTP_201_CREATED:
            exported_asset = ExportedAsset.objects.get(id=response.json()["id"])
            assert exported_asset.source_authentication == ExportedAsset.SourceAuthentication.PERSONAL_API_KEY
            assert exported_asset.source_credential_id == personal_api_key.id
            mock_exporter_task.assert_called_once()
        else:
            mock_exporter_task.assert_not_called()

    @parameterized.expand(
        [
            ("allowed", ["export:read", "logs:read"], "viewer", 200),
            ("missing_scope", ["export:read"], "viewer", 403),
            ("revoked_access", None, "none", 404),
        ]
    )
    def test_logs_export_content_requires_current_access(
        self, _name: str, scopes: list[str] | None, access_level: str, expected_status: int
    ) -> None:
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        AccessControl.objects.create(resource="logs", team=self.team, access_level=access_level)
        member = User.objects.create_and_join(self.organization, "export-member@example.com", "password")
        asset = ExportedAsset.objects.create(
            team=self.team,
            created_by=member,
            export_format="text/csv",
            export_context={"source": {"kind": "DataTableNode", "source": LOGS_EXPORT_SOURCE}},
            content=b"message\nexample\n",
        )
        headers: dict[str, Any] = {}
        if scopes is None:
            self.client.force_login(member)
        else:
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=member,
                label="export read",
                secure_value=hash_key_value(token),
                scopes=scopes,
                scoped_teams=[self.team.id],
            )
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        response = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}/content/", **headers)
        assert response.status_code == expected_status
        if expected_status == 200:
            assert response.content == b"message\nexample\n"

    @parameterized.expand(
        [
            ("insight_missing_scope", "insight", ["export:write"], None, None, status.HTTP_403_FORBIDDEN),
            ("insight_read_scope", "insight", ["export:write", "insight:read"], None, None, status.HTTP_201_CREATED),
            ("insight_image_insight_read_only", "insight", ["insight:read"], None, None, status.HTTP_201_CREATED),
            ("insight_image_dashboard_read_only", "insight", ["dashboard:read"], None, None, status.HTTP_403_FORBIDDEN),
            ("dashboard_missing_scope", "dashboard", ["export:write"], None, None, status.HTTP_403_FORBIDDEN),
            (
                "dashboard_read_scope",
                "dashboard",
                ["export:write", "dashboard:read"],
                None,
                None,
                status.HTTP_201_CREATED,
            ),
            (
                "dashboard_image_dashboard_read_only",
                "dashboard",
                ["dashboard:read"],
                None,
                {"image_size": {"width": 1568}},
                status.HTTP_201_CREATED,
            ),
            ("dashboard_image_insight_read_only", "dashboard", ["insight:read"], None, None, status.HTTP_403_FORBIDDEN),
            (
                "dashboard_csv_dashboard_read_only",
                "dashboard",
                ["dashboard:read"],
                ExportedAsset.ExportFormat.CSV,
                None,
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "dashboard_image_with_source_dashboard_read_only",
                "dashboard",
                ["dashboard:read"],
                None,
                {"source": HOGQL_EXPORT_SOURCE},
                status.HTTP_403_FORBIDDEN,
            ),
            ("recording_missing_scope", "recording", ["export:write"], None, None, status.HTTP_403_FORBIDDEN),
            (
                "recording_read_scope",
                "recording",
                ["export:write", "session_recording:read"],
                None,
                None,
                status.HTTP_201_CREATED,
            ),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_typed_export_requires_resource_read_scope(
        self,
        _name: str,
        target: Literal["insight", "dashboard", "recording"],
        scopes: list[str],
        export_format: str | None,
        export_context: dict | None,
        expected_status: int,
        mock_exporter_task,
    ) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="typed export key",
            secure_value=hash_key_value(token),
            scopes=scopes,
            scoped_teams=[self.team.id],
        )
        payload: dict[str, object] = {"export_format": export_format or ExportedAsset.ExportFormat.PNG}
        if target == "insight":
            payload["insight"] = self.insight.id
        elif target == "dashboard":
            payload["dashboard"] = self.dashboard.id
        else:
            payload["export_context"] = {"session_recording_id": "typed-export-recording"}
        if export_context is not None:
            payload["export_context"] = export_context

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports/",
            payload,
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == expected_status
        if expected_status == status.HTTP_201_CREATED:
            mock_exporter_task.assert_called_once()
        else:
            mock_exporter_task.assert_not_called()

    @parameterized.expand(
        [
            (
                "dashboard_image_dashboard_read",
                "dashboard",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["dashboard:read"],
                200,
                True,
            ),
            (
                "dashboard_image_dashboard_write",
                "dashboard",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["dashboard:write"],
                200,
                True,
            ),
            (
                "insight_image_insight_read",
                "insight",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["insight:read"],
                200,
                True,
            ),
            (
                "insight_image_dashboard_read",
                "insight",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["dashboard:read"],
                404,
                True,
            ),
            (
                "dashboard_image_export_read",
                "dashboard",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["export:read"],
                200,
                True,
            ),
            (
                "insight_image_export_write",
                "insight",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["export:write"],
                200,
                True,
            ),
            (
                "dashboard_image_neither_scope",
                "dashboard",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["query:read"],
                403,
                True,
            ),
            (
                "dashboard_csv_dashboard_read",
                "dashboard",
                ExportedAsset.ExportFormat.CSV,
                None,
                ["dashboard:read"],
                404,
                True,
            ),
            (
                "dashboard_csv_export_read",
                "dashboard",
                ExportedAsset.ExportFormat.CSV,
                None,
                ["export:read"],
                200,
                True,
            ),
            (
                "dashboard_image_with_source_dashboard_read",
                "dashboard",
                ExportedAsset.ExportFormat.PNG,
                {"source": HOGQL_EXPORT_SOURCE},
                ["dashboard:read"],
                404,
                True,
            ),
            (
                "dashboard_image_rendered_by_another_credential",
                "dashboard",
                ExportedAsset.ExportFormat.PNG,
                None,
                ["dashboard:read"],
                404,
                False,
            ),
        ]
    )
    def test_reading_an_export_requires_its_target_read_scope(
        self,
        _name: str,
        target: Literal["insight", "dashboard"],
        export_format: str,
        export_context: dict | None,
        scopes: list[str],
        expected_status: int,
        rendered_by_this_key: bool,
    ) -> None:
        content = _two_color_png(4, 4)
        token = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            user=self.user,
            label="export read key",
            secure_value=hash_key_value(token),
            scopes=scopes,
            scoped_teams=[self.team.id],
        )
        asset = ExportedAsset.objects.create(
            team=self.team,
            created_by=self.user,
            export_format=export_format,
            export_context=export_context,
            content=content,
            source_authentication=ExportedAsset.SourceAuthentication.PERSONAL_API_KEY,
            source_credential_id=key.id if rendered_by_this_key else "another-key",
            **({"insight": self.insight} if target == "insight" else {"dashboard": self.dashboard}),
        )
        authorization = f"Bearer {token}"

        retrieve = self.client.get(
            f"/api/projects/{self.team.id}/exports/{asset.id}/", HTTP_AUTHORIZATION=authorization
        )
        fetched = self.client.get(
            f"/api/projects/{self.team.id}/exports/{asset.id}/content/?direct=true", HTTP_AUTHORIZATION=authorization
        )

        assert retrieve.status_code == expected_status
        assert fetched.status_code == expected_status
        if expected_status == 200:
            assert retrieve.json()["has_content"] is True
            assert fetched.content == content

        malformed = self.client.get(f"/api/projects/{self.team.id}/exports/²/", HTTP_AUTHORIZATION=authorization)
        assert malformed.status_code == (403 if expected_status == 403 else 404)

    @parameterized.expand([("dashboard_read", ["dashboard:read"], 403), ("export_read", ["export:read"], 200)])
    def test_listing_exports_requires_export_read(self, _name: str, scopes: list[str], expected_status: int) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user,
            label="export list key",
            secure_value=hash_key_value(token),
            scopes=scopes,
            scoped_teams=[self.team.id],
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports/", HTTP_AUTHORIZATION=f"Bearer {token}")

        assert response.status_code == expected_status

    @parameterized.expand(
        [
            ("export_viewer_session", "viewer", None, status.HTTP_403_FORBIDDEN),
            ("export_viewer_dashboard_read_key", "viewer", ["dashboard:read"], status.HTTP_403_FORBIDDEN),
            ("export_editor_dashboard_read_key", "editor", ["dashboard:read"], status.HTTP_201_CREATED),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_creating_a_dashboard_image_requires_export_editor_access(
        self, _name: str, export_access_level: str, scopes: list[str] | None, expected_status: int, _mock_exporter_task
    ) -> None:
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        AccessControl.objects.create(resource="export", team=self.team, access_level=export_access_level)
        member = User.objects.create_and_join(self.organization, "export-image-member@example.com", "password")
        headers: dict[str, Any] = {}
        if scopes is None:
            self.client.force_login(member)
        else:
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=member,
                label="dashboard image key",
                secure_value=hash_key_value(token),
                scopes=scopes,
                scoped_teams=[self.team.id],
            )
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports/",
            {"export_format": ExportedAsset.ExportFormat.PNG, "dashboard": self.dashboard.id},
            format="json",
            **headers,
        )

        assert response.status_code == expected_status

    @parameterized.expand([("dashboard", "dashboard:read"), ("insight", "insight:read")])
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_an_empty_target_does_not_create_an_image_on_a_read_scope(
        self, target: str, scope: str, mock_exporter_task
    ) -> None:
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="read key", secure_value=hash_key_value(token), scopes=[scope]
        )
        assets_before = ExportedAsset.objects.filter(team=self.team).count()

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports/",
            {
                "export_format": ExportedAsset.ExportFormat.PNG,
                target: "",
                "export_context": {"image_size": {"width": 800}},
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert ExportedAsset.objects.filter(team=self.team).count() == assets_before
        mock_exporter_task.assert_not_called()

    @parameterized.expand([("automatic", None), ("custom", {"image_size": {"width": 1200, "height": 630}})])
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_can_create_new_valid_export_dashboard(self, _name, export_context, mock_exporter_task) -> None:
        # add filter to dashboard
        self.dashboard.filters = {"properties": [{"key": "$browser_version", "value": "1.0"}]}
        self.dashboard.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "dashboard": self.dashboard.id, "export_context": export_context},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        created_date = datetime.fromisoformat(data["created_at"]).strftime("%Y-%m-%d-%H%M%S")
        assert data == {
            "id": data["id"],
            "created_at": data["created_at"],
            "dashboard": self.dashboard.id,
            "exception": None,
            "export_format": "image/png",
            "filename": f"export-example-dashboard-{created_date}.png",
            "has_content": False,
            "insight": None,
            "export_context": export_context,
            # PNG format gets 180 days (6 months) expiry
            "expires_after": (now() + timedelta(days=180) + timedelta(days=1))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "user_access_level": "manager",
        }

        mock_exporter_task.assert_called_once()
        assert mock_exporter_task.call_args[0][0].id == data["id"]

    @parameterized.expand(
        [
            ("an hour ahead", "image/png", timedelta(hours=1), 201, "2021-08-26T00:00:00Z"),
            ("the default for its format", "text/csv", timedelta(days=7), 201, "2021-09-02T00:00:00Z"),
            ("in the past", "image/png", timedelta(minutes=-1), 400, None),
            ("past the default for its format", "text/csv", timedelta(days=7, minutes=1), 400, None),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    @time_machine.travel("2021-08-25T22:09:14Z", tick=False)
    def test_create_with_expires_after(
        self,
        _name: str,
        export_format: str,
        offset: timedelta,
        expected_status: int,
        expected_expiry: str | None,
        mock_exporter_task,
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": export_format,
                "dashboard": self.dashboard.id,
                "expires_after": (now() + offset).isoformat(),
            },
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            assert expected_expiry is not None
            assert response.json()["expires_after"] == expected_expiry
            stored = ExportedAsset.objects.get(pk=response.json()["id"])
            assert stored.expires_after == datetime.fromisoformat(expected_expiry)
        else:
            assert response.json()["attr"] == "expires_after"
            mock_exporter_task.assert_not_called()

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_accepts_legacy_insight_api_path_export(self, mock_exporter_task) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "text/csv",
                "export_context": {
                    "path": f"api/projects/{self.team.id}/insights/trend/?insight=TRENDS&events=%5B%7B%22id%22%3A%22search%20filtered%22%2C%22name%22%3A%22search%20filtered%22%2C%22type%22%3A%22events%22%2C%22order%22%3A0%7D%5D&actions=%5B%5D&display=ActionsTable&interval=day&breakdown=filters&new_entity=%5B%5D&properties=%5B%5D&breakdown_type=event&filter_test_accounts=false&date_from=-14d"
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_exporter_task.assert_called_once()

    @patch("products.exports.backend.tasks.image_exporter._export_rendered_asset")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_can_create_new_valid_export_insight(self, mock_exporter_task, mock_export_rendered_asset) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "insight": self.insight.id},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        self.assertEqual(
            data,
            {
                "id": data["id"],
                "created_at": data["created_at"],
                "insight": self.insight.id,
                "export_format": "image/png",
                "filename": "export-example-insight-2021-08-25-220914.png",
                "has_content": False,
                "dashboard": None,
                "exception": None,
                "export_context": None,
                # PNG format gets 180 days (6 months) expiry
                "expires_after": (now() + timedelta(days=180) + timedelta(days=1))
                .replace(hour=0, minute=0, second=0, microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "user_access_level": "manager",
            },
        )

        self._assert_logs_the_activity(
            insight_id=self.insight.id,
            expected=[
                {
                    "user": {
                        "first_name": self.user.first_name,
                        "email": self.user.email,
                    },
                    "activity": "exported",
                    "created_at": "2021-08-25T22:09:14.252000Z",
                    "scope": "Insight",
                    "item_id": str(self.insight.id),
                    "detail": {
                        "changes": [
                            {
                                "action": "exported",
                                "after": "image/png",
                                "before": None,
                                "field": "export_format",
                                "type": "Insight",
                            }
                        ],
                        "trigger": None,
                        "type": None,
                        "name": self.insight.name,
                        "short_id": self.insight.short_id,
                    },
                }
            ],
        )

        mock_exporter_task.assert_called_once()
        assert mock_exporter_task.call_args[0][0].id == data["id"]

        # look at the page the screenshot will be taken of
        exported_asset = ExportedAsset.objects.get(pk=data["id"])

        with patch("products.exports.backend.tasks.image_exporter.calculate_for_query_based_insight") as mock_calculate:
            # Request does not calculate the result and cache is not warmed up
            context = {"is_shared": True}
            InsightSerializer(self.insight, many=False, context=context)

            mock_calculate.assert_not_called()

            # Should warm up the cache
            export_image(exported_asset)
            mock_export_rendered_asset.assert_called_once_with(
                exported_asset, max_height_pixels=None, insight_cache_keys=ANY, session=None
            )

            mock_calculate.assert_called_once()

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_logs_exported_asset_activity_for_sql_export(self, _mock_exporter_task) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "text/csv",
                "export_context": {"source": {"kind": "HogQLQuery", "query": "select 1"}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        asset_id = response.json()["id"]

        logs = ActivityLog.objects.filter(scope="ExportedAsset", item_id=str(asset_id))
        self.assertEqual(logs.count(), 1)
        log = logs.first()
        assert log is not None
        assert log.detail is not None
        self.assertEqual(log.activity, "exported")
        self.assertEqual(log.team_id, self.team.id)
        self.assertEqual(log.user_id, self.user.id)
        self.assertEqual(log.detail["name"], "SQL query results")
        self.assertEqual(log.detail["changes"][0]["after"], "text/csv")

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_logs_exported_asset_activity_for_dashboard_export(self, _mock_exporter_task) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "dashboard": self.dashboard.id},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        asset_id = response.json()["id"]

        logs = ActivityLog.objects.filter(scope="ExportedAsset", item_id=str(asset_id))
        self.assertEqual(logs.count(), 1)
        log = logs.first()
        assert log is not None
        assert log.detail is not None
        self.assertEqual(log.detail["name"], self.dashboard.name)

    @patch("products.exports.backend.tasks.image_exporter._export_rendered_asset")
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_insight_export_does_not_create_duplicate_exported_asset_activity(
        self, _mock_exporter_task, _mock_export_rendered_asset
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "insight": self.insight.id},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        asset_id = response.json()["id"]

        # Insight exports are recorded once under the Insight scope, never duplicated under ExportedAsset.
        self.assertFalse(ActivityLog.objects.filter(scope="ExportedAsset", item_id=str(asset_id)).exists())
        self.assertTrue(
            ActivityLog.objects.filter(scope="Insight", item_id=str(self.insight.id), activity="exported").exists()
        )

    @parameterized.expand(
        [
            ("too_wide", {"width": 4001}),
            ("too_tall", {"height": 5001}),
            ("negative", {"width": -1}),
            ("fraction", {"height": 200.5}),
            ("not_a_size", "1200x630"),
        ]
    )
    def test_rejects_invalid_image_size(self, _name, size) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "dashboard": self.dashboard.id, "export_context": {"image_size": size}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "image_size" in response.json()["attr"]

    def test_errors_if_missing_related_instance(self) -> None:
        response = self.client.post(f"/api/projects/{self.team.id}/exports", {"export_format": "image/png"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "attr": None,
                "code": "invalid_input",
                "detail": "Either dashboard, insight or export_context is required for an export.",
                "type": "validation_error",
            },
        )

    @parameterized.expand([("limit_context", "posthog_ai"), ("execution_mode", "blocking"), ("kind", "dataset")])
    def test_errors_if_the_request_picks_an_internal_export_setting(self, key: str, value: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "image/png",
                "export_context": {
                    "source": {"kind": "HogQLQuery", "query": "SELECT 1"},
                    key: value,
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["attr"], "export_context")
        self.assertEqual(response.json()["detail"], f"{key} is not supported for exports.")

    @parameterized.expand(["not/allowed", ExportedAsset.ExportFormat.JSONL])
    def test_errors_if_bad_format(self, export_format: str) -> None:
        response = self.client.post(f"/api/projects/{self.team.id}/exports", {"export_format": export_format})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "attr": "export_format",
                "code": "invalid_choice",
                "detail": f'"{export_format}" is not a valid choice.',
                "type": "validation_error",
            },
        )

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_will_error_if_export_unsupported(self, mock_exporter_task) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/jpeg", "insight": self.insight.id},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "attr": "export_format",
                "code": "invalid_choice",
                "detail": '"image/jpeg" is not a valid choice.',
                "type": "validation_error",
            },
        )

    @parameterized.expand(
        [
            ("missing_dashboard", "dashboard", "missing", None, "image/png"),
            ("other_team_dashboard", "dashboard", "other_team", None, "image/png"),
            ("other_team_insight", "insight", "other_team", None, "image/png"),
            ("other_team_dashboard_with_read_scope_key", "dashboard", "other_team", ["dashboard:read"], "image/png"),
            ("denied_dashboard_with_read_scope_key", "dashboard", "denied", ["dashboard:read"], "image/png"),
            ("denied_insight", "insight", "denied", None, "image/png"),
            ("missing_dashboard_with_an_invalid_format", "dashboard", "missing", None, "image/jpeg"),
            ("denied_dashboard_with_an_invalid_format", "dashboard", "denied", None, "image/jpeg"),
        ]
    )
    def test_export_target_the_user_cannot_see_reads_as_missing(
        self,
        _name: str,
        target: Literal["dashboard", "insight"],
        placement: Literal["missing", "other_team", "denied"],
        key_scopes: list[str] | None,
        export_format: str,
    ) -> None:
        target_id = 54321
        if placement != "missing":
            team = self.team
            if placement == "other_team":
                team = Team.objects.create(organization=self.organization, api_token=self.CONFIG_API_TOKEN + "2")
            owner = User.objects.create_and_join(self.organization, "target-owner@posthog.com", "password")
            if target == "dashboard":
                target_id = Dashboard.objects.create(team=team, name="other dashboard", created_by=owner).id
            else:
                target_id = Insight.objects.create(
                    query=browser_filtered_pageview_query(), team=team, created_by=owner
                ).id
            if placement == "denied":
                self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
                self.organization.save()
                self.organization_membership.level = OrganizationMembership.Level.MEMBER
                self.organization_membership.save()
                AccessControl.objects.create(
                    resource=target, resource_id=str(target_id), team=team, access_level="none"
                )
        headers: dict[str, Any] = {}
        if key_scopes is not None:
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=self.user,
                label="target key",
                secure_value=hash_key_value(token),
                scopes=key_scopes,
                scoped_teams=[self.team.id],
            )
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": export_format, target: f"0{target_id}"},
            format="json",
            **headers,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "attr": target,
                "code": "does_not_exist",
                "detail": f'Invalid pk "0{target_id}" - object does not exist.',
                "type": "validation_error",
            },
        )

    @patch("products.exports.backend.tasks.csv_exporter.requests.request")
    def test_can_download_a_csv(self, patched_request) -> None:
        with self.settings(SITE_URL="http://testserver", OBJECT_STORAGE_ENABLED=False):
            _create_event(
                event="event_name",
                team=self.team,
                distinct_id="2",
                properties={"$browser": "Chrome"},
            )
            expected_event_id = _create_event(
                event="event_name",
                team=self.team,
                distinct_id="2",
                properties={"$browser": "Safari"},
            )
            second_expected_event_id = _create_event(
                event="event_name",
                team=self.team,
                distinct_id="2",
                properties={"$browser": "Safari"},
            )
            third_expected_event_id = _create_event(
                event="event_name",
                team=self.team,
                distinct_id="2",
                properties={"$browser": "Safari"},
            )
            flush_persons_and_events()

            after = (datetime.now() - timedelta(minutes=10)).isoformat()

            def requests_side_effect(*args, **kwargs):
                response = self.client.get(kwargs["url"], kwargs["json"], **kwargs["headers"])

                def raise_for_status():
                    if 400 <= response.status_code < 600:
                        raise requests.exceptions.HTTPError(response=response)  # type: ignore[arg-type]

                response.raise_for_status = raise_for_status  # type: ignore[attr-defined]
                return response

            patched_request.side_effect = requests_side_effect

            path = "&".join(
                [
                    f"/api/projects/{self.team.id}/events?orderBy=%5B%22-timestamp%22%5D",
                    "properties=%5B%7B%22key%22%3A%22%24browser%22%2C%22value%22%3A%5B%22Safari%22%5D%2C%22operator%22%3A%22exact%22%2C%22type%22%3A%22event%22%7D%5D",
                    f"after={after}",
                ]
            )
            instance = ExportedAsset.objects.create(
                team=self.team,
                created_by=self.user,
                export_format=ExportedAsset.ExportFormat.CSV,
                export_context={"path": path},
                source_authentication=ExportedAsset.SourceAuthentication.SESSION,
            )

            # limit the query to force it to page against the API
            exporter.export_asset(instance.id, limit=1)

            download_response: Optional[HttpResponse] = None
            attempt_count = 0
            while attempt_count < 10 and not download_response:
                download_response = self.client.get(
                    f"/api/projects/{self.team.id}/exports/{instance.id}/content?download=true"
                )
                attempt_count += 1

            if not download_response:
                self.fail("must have a response by this point")  # hi mypy

            self.assertEqual(download_response.status_code, status.HTTP_200_OK)
            self.assertIsNotNone(download_response.content)
            file_content = download_response.content.decode("utf-8")
            file_lines = file_content.split("\n")
            # has a header row and at least two other rows
            # don't care if the DB hasn't been reset before the test
            self.assertTrue(len(file_lines) > 3)
            self.assertIn(expected_event_id, file_content)
            self.assertIn(second_expected_event_id, file_content)
            self.assertIn(third_expected_event_id, file_content)
            for line in file_lines[1:]:  # every result has to match the filter though
                if line != "":  # skip the final empty line of the file
                    self.assertIn("Safari", line)

    def _get_insight_activity(self, insight_id: int, expected_status: int = status.HTTP_200_OK):
        url = f"/api/projects/{self.team.id}/insights/{insight_id}/activity"
        activity = self.client.get(url)
        self.assertEqual(activity.status_code, expected_status)
        return activity.json()

    def _assert_logs_the_activity(self, insight_id: int, expected: list[dict]) -> None:
        activity_response = self._get_insight_activity(insight_id)

        activity: list[dict] = activity_response["results"]
        for item in activity:
            item.pop("id", None)
            for envelope_key in ("is_system", "was_impersonated", "client"):
                item.pop(envelope_key, None)

        self.maxDiff = None
        self.assertEqual(activity, expected)

    def test_can_list_exports(self) -> None:
        response = self.client.get(f"/api/projects/{self.team.id}/exports")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 1)

        ExportedAsset.objects.create(
            team=self.team, dashboard_id=self.dashboard.id, export_format="image/png", created_by=self.user
        )

        # Also crete an unrelated export in the db
        ExportedAsset.objects.create(
            team=self.team, dashboard_id=self.dashboard.id, export_format="image/png", created_by=None
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()["results"]), 2)

    def test_dataset_exports_are_visible_to_their_creator_in_the_export_list(self) -> None:
        dataset_export = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.JSONL,
            export_context={
                "kind": DATASET_EXPORT_KIND,
                "dataset_id": "302b0ee8-18a2-45d1-91a9-1a347853f6e5",
                "dataset_revision": 1,
            },
            created_by=self.user,
        )
        other_user = User.objects.create_and_join(self.organization, "dataset-export-peer@posthog.com", "password")
        other_dataset_export = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.JSONL,
            export_context={
                "kind": DATASET_EXPORT_KIND,
                "dataset_id": "c5a78135-2418-42ab-b721-e493a6743d3b",
                "dataset_revision": 1,
            },
            created_by=other_user,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results_by_id = {result["id"]: result for result in response.json()["results"]}
        self.assertEqual(results_by_id[dataset_export.id]["export_format"], ExportedAsset.ExportFormat.JSONL)
        self.assertNotIn(other_dataset_export.id, results_by_id)

    def test_dataset_exports_are_hidden_from_generic_retrieve(self) -> None:
        dataset_export = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.JSONL,
            export_context={
                "kind": DATASET_EXPORT_KIND,
                "dataset_id": "302b0ee8-18a2-45d1-91a9-1a347853f6e5",
                "dataset_revision": 1,
            },
            created_by=self.user,
            content=b"{}\n",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports/{dataset_export.id}")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_dataset_export_content_redirects_to_dataset_endpoint(self) -> None:
        dataset_id = "302b0ee8-18a2-45d1-91a9-1a347853f6e5"
        dataset_export = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.JSONL,
            export_context={
                "kind": DATASET_EXPORT_KIND,
                "dataset_id": dataset_id,
                "dataset_revision": 1,
            },
            created_by=self.user,
            content=b"{}\n",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports/{dataset_export.id}/content")

        self.assertRedirects(
            response,
            f"/api/projects/{self.team.id}/datasets/{dataset_id}/exports/{dataset_export.id}/content",
            fetch_redirect_response=False,
        )

    @parameterized.expand(
        [
            ("an owner path", "/api/owner/content", "download=true", 302, "/api/owner/content?download=true"),
            ("no owner path", None, "download=true", 404, None),
            ("a crop", "/api/owner/content", "crop_top=0&crop_height=100", 400, None),
        ]
    )
    def test_registered_exports_are_hidden_and_their_content_goes_to_the_owner(
        self, _name: str, owner_path: str | None, query: str, content_status: int, location: str | None
    ) -> None:
        with patch.dict(export_handlers._export_format_handlers):
            export_handlers.register_export_format_handler(
                export_format="application/json",
                kind="test_kind",
                handler=lambda asset: None,
                content_path=lambda *, team_id, asset_id, export_context: owner_path,
            )
            asset = ExportedAsset.objects.create(
                team=self.team,
                export_format=ExportedAsset.ExportFormat.JSON,
                export_context={"kind": "test_kind"},
                created_by=self.user,
                content=b"{}",
            )

            retrieve = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}")
            content = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}/content?{query}")

        self.assertEqual(retrieve.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual((content.status_code, content.get("Location")), (content_status, location))

    @parameterized.expand(
        [
            ("a band inside the image", 100, 100, 100, [(255, 0, 0), (0, 0, 255)], False),
            ("a band past the bottom", 250, 100, 50, [(0, 0, 255), (0, 0, 255)], False),
            ("a downloaded band", 100, 100, 100, [(255, 0, 0), (0, 0, 255)], True),
        ]
    )
    def test_content_crop_returns_a_band_of_a_png(
        self,
        _name: str,
        crop_top: int,
        crop_height: int,
        expected_height: int,
        expected_first_and_last_rows: list[tuple[int, int, int]],
        download: bool,
    ) -> None:
        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            export_format=ExportedAsset.ExportFormat.PNG,
            created_by=self.user,
            content=_two_color_png(width=40, height=300),
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/exports/{asset.id}/content/?crop_top={crop_top}&crop_height={crop_height}"
            + ("&download=true" if download else "")
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.get("Content-Disposition") == (f'attachment; filename="{asset.filename}"' if download else None)
        assert (response["Content-Type"], response["X-PostHog-Image-Width"], response["X-PostHog-Image-Height"]) == (
            "image/png",
            "40",
            "300",
        )
        with Image.open(io.BytesIO(response.content)) as band:
            rgb = band.convert("RGB")
            assert rgb.size == (40, expected_height)
            assert [rgb.getpixel((0, 0)), rgb.getpixel((0, expected_height - 1))] == expected_first_and_last_rows

    @parameterized.expand(
        [
            ("a non-PNG export", ExportedAsset.ExportFormat.CSV, "crop_top=0&crop_height=100", "crop_top"),
            (
                "a crop starting below the image",
                ExportedAsset.ExportFormat.PNG,
                "crop_top=300&crop_height=100",
                "crop_top",
            ),
            (
                "a band shorter than the minimum",
                ExportedAsset.ExportFormat.PNG,
                "crop_top=0&crop_height=99",
                "crop_height",
            ),
            (
                "a band taller than the maximum",
                ExportedAsset.ExportFormat.PNG,
                "crop_top=0&crop_height=5001",
                "crop_height",
            ),
            ("crop_top without crop_height", ExportedAsset.ExportFormat.PNG, "crop_top=0", None),
        ]
    )
    def test_content_crop_rejects_invalid_requests(
        self, _name: str, export_format: str, query: str, expected_attr: str | None
    ) -> None:
        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=self.dashboard,
            export_format=export_format,
            created_by=self.user,
            content=_two_color_png(width=40, height=300),
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}/content/?{query}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == expected_attr

    def test_dataset_id_metadata_does_not_hide_an_ordinary_export(self) -> None:
        ordinary_export = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.PNG,
            export_context={"dataset_id": "caller-metadata"},
            created_by=self.user,
            content=b"png",
        )

        retrieve_response = self.client.get(f"/api/projects/{self.team.id}/exports/{ordinary_export.id}")
        list_response = self.client.get(f"/api/projects/{self.team.id}/exports")

        self.assertEqual(retrieve_response.status_code, status.HTTP_200_OK)
        self.assertIn(ordinary_export.id, {result["id"] for result in list_response.json()["results"]})

    def test_list_shows_stuck_exports_as_failed_in_response(self) -> None:
        with time_machine.travel(now() - timedelta(seconds=2 * HOGQL_INCREASED_MAX_EXECUTION_TIME), tick=False):
            # Create an export that's older than HOGQL_INCREASED_MAX_EXECUTION_TIME
            stuck_export = ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.dashboard.id,
                export_format="image/png",
                created_by=self.user,
                content=None,
                content_location=None,
                exception=None,
            )

            # Create an export that already has content - should not be marked as failed
            completed_export = ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.dashboard.id,
                export_format="image/png",
                created_by=self.user,
                created_at=now() - timedelta(seconds=HOGQL_INCREASED_MAX_EXECUTION_TIME + 100),
                content=b"some content",
                exception=None,
            )

            # Create an export that has an exception - should not be overridden
            errored_export = ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.dashboard.id,
                export_format="image/png",
                created_by=self.user,
                created_at=now() - timedelta(seconds=HOGQL_INCREASED_MAX_EXECUTION_TIME + 100),
                content=None,
                exception="exception",
            )

        # Create a recent export that should not be marked as failed
        recent_export = ExportedAsset.objects.create(
            team=self.team,
            dashboard_id=self.dashboard.id,
            export_format="image/png",
            created_by=self.user,
            content=None,
            content_location=None,
            exception=None,
        )

        response = self.client.get(f"/api/projects/{self.team.id}/exports")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        results = response.json()["results"]
        results_by_id = {result["id"]: result for result in results}

        stuck_result = results_by_id[stuck_export.id]
        self.assertIsNotNone(stuck_result["exception"])
        self.assertIn(f"Export failed without throwing an exception", stuck_result["exception"])

        recent_result = results_by_id[recent_export.id]
        self.assertIsNone(recent_result["exception"])

        completed_result = results_by_id[completed_export.id]
        self.assertIsNone(completed_result["exception"])

        completed_result = results_by_id[errored_export.id]
        self.assertEqual("exception", completed_result["exception"])

        # Verify that the database wasn't actually modified
        stuck_export.refresh_from_db()
        recent_export.refresh_from_db()
        completed_export.refresh_from_db()
        self.assertIsNone(stuck_export.exception)
        self.assertIsNone(recent_export.exception)
        self.assertIsNone(completed_export.exception)

    DATASET_EXPORT_CONTEXT = {
        "kind": DATASET_EXPORT_KIND,
        "dataset_id": "302b0ee8-18a2-45d1-91a9-1a347853f6e5",
        "dataset_revision": 1,
    }
    VIDEO_EXPORT_CONTEXT = {"session_recording_id": "01890a0e-0000-0000-0000-000000000000"}

    @parameterized.expand(
        [
            # A png still answers to the HogQL query timeout it inherits from the Celery exporter.
            (
                "png_past_query_timeout",
                ExportedAsset.ExportFormat.PNG,
                None,
                timedelta(seconds=HOGQL_INCREASED_MAX_EXECUTION_TIME + 31),
                True,
            ),
            (
                "dataset_within_workflow_timeout",
                ExportedAsset.ExportFormat.JSONL,
                DATASET_EXPORT_CONTEXT,
                timedelta(seconds=HOGQL_INCREASED_MAX_EXECUTION_TIME + 31),
                False,
            ),
            (
                "dataset_past_workflow_timeout",
                ExportedAsset.ExportFormat.JSONL,
                DATASET_EXPORT_CONTEXT,
                EXPORT_WORKFLOW_TIMEOUT + timedelta(seconds=31),
                True,
            ),
            # A video render legitimately runs well past the query timeout, so measuring it against
            # that timeout reports long recordings as failed while they are still rendering.
            (
                "video_within_workflow_timeout",
                ExportedAsset.ExportFormat.MP4,
                VIDEO_EXPORT_CONTEXT,
                timedelta(seconds=HOGQL_INCREASED_MAX_EXECUTION_TIME + 31),
                False,
            ),
            (
                "video_past_workflow_timeout",
                ExportedAsset.ExportFormat.MP4,
                VIDEO_EXPORT_CONTEXT,
                RASTERIZE_WORKFLOW_TIMEOUT + timedelta(seconds=31),
                True,
            ),
        ]
    )
    def test_stuck_threshold_matches_the_rendering_pipeline(
        self,
        _name,
        export_format: str,
        export_context: Optional[dict],
        age: timedelta,
        expected_failed: bool,
    ) -> None:
        with time_machine.travel(now() - age, tick=False):
            export = ExportedAsset.objects.create(
                team=self.team,
                export_format=export_format,
                export_context=export_context,
                created_by=self.user,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/exports")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results_by_id = {result["id"]: result for result in response.json()["results"]}
        self.assertEqual(results_by_id[export.id]["exception"] is not None, expected_failed)

    def test_listing_stuck_exports_emits_no_analytics_events(self) -> None:
        """Reporting stuck exports is a read path, so polling the list must not emit events.

        An event emitted while serializing fires once per asset per request for as long as the row
        stays incomplete, so the count reflects how often clients poll rather than how many exports
        failed.
        """
        with time_machine.travel(now() - RASTERIZE_WORKFLOW_TIMEOUT - timedelta(minutes=1), tick=False):
            ExportedAsset.objects.create(
                team=self.team,
                export_format=ExportedAsset.ExportFormat.MP4,
                export_context=self.VIDEO_EXPORT_CONTEXT,
                created_by=self.user,
            )

        with patch("posthoganalytics.capture") as mock_capture:
            response = self.client.get(f"/api/projects/{self.team.id}/exports")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([call for call in mock_capture.call_args_list if "export" in str(call)], [])

    def test_retrieve_shows_stuck_export_as_failed_in_response(self) -> None:
        with time_machine.travel(now() - timedelta(seconds=2 * HOGQL_INCREASED_MAX_EXECUTION_TIME), tick=False):
            # Create an export that's older than HOGQL_INCREASED_MAX_EXECUTION_TIME
            stuck_export = ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.dashboard.id,
                export_format="image/png",
                created_by=self.user,
                created_at=now() - timedelta(seconds=HOGQL_INCREASED_MAX_EXECUTION_TIME + 100),
                content=None,
                content_location=None,
                exception=None,
            )

        response = self.client.get(f"/api/projects/{self.team.id}/exports/{stuck_export.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        result = response.json()

        # Check that the stuck export appears to have an exception in the response
        self.assertIsNotNone(result["exception"])
        self.assertIn(f"Export failed without throwing an exception", result["exception"])

        # Verify that the database wasn't actually modified
        stuck_export.refresh_from_db()
        self.assertIsNone(stuck_export.exception)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_teammate_blocked_from_other_users_non_session_recording_export(self, _name, url_template) -> None:
        export = ExportedAsset.objects.create(
            team=self.team,
            dashboard_id=self.dashboard.id,
            export_format="image/png",
            created_by=self.user,
            content=b"fakepng-bytes-for-content",
        )

        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password")
        self.client.force_login(other_user)

        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_teammate_can_access_session_recording_png_export_by_other_user(self, _name, url_template) -> None:
        from products.session_replay.backend.models.session_recording import SessionRecording

        owner = self.user
        teammate = User.objects.create_and_join(self.organization, "session-png-peer@posthog.com", "password")
        SessionRecording.objects.create(team=self.team, session_id="sess-png-shared")

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="image/png",
            export_context={"session_recording_id": "sess-png-shared"},
            created_by=owner,
            content=b"png-bytes",
        )

        self.client.force_login(teammate)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if "/content" in url_template:
            self.assertEqual(response.content, b"png-bytes")

    @parameterized.expand(
        [
            ("traversal", "../../2/recordings/other-session"),
            ("slash", "abc/def"),
            ("backslash", "abc\\def"),
            ("percent_encoded", "%2e%2e%2f2"),
            ("not_a_string", 12345),
            ("dot_segment", ".."),
            ("trailing_newline", "abc\n"),
        ]
    )
    def test_cannot_create_export_with_unsafe_session_recording_id(self, _name, session_recording_id) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "image/png",
                "export_context": {"session_recording_id": session_recording_id},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("session_recording_id", str(response.json()))

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_cannot_access_export_pairing_allowed_dashboard_with_denied_insight(self, _name, url_template) -> None:
        other_user = User.objects.create_and_join(self.organization, "rbac-pairing@posthog.com", "password")

        export = ExportedAsset.objects.create(
            team=self.team,
            dashboard_id=self.dashboard.id,
            insight_id=self.insight.id,
            export_format="image/png",
            created_by=other_user,
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        # The dashboard stays reachable, so only checking it would authorize the private insight.
        AccessControl.objects.create(
            resource="insight",
            resource_id=str(self.insight.id),
            team=self.team,
            access_level="none",
        )

        self.client.force_login(other_user)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_cannot_access_export_pairing_allowed_dashboard_with_denied_recording(self, _name, url_template) -> None:
        from products.session_replay.backend.models.session_recording import SessionRecording

        other_user = User.objects.create_and_join(self.organization, "rbac-mixed@posthog.com", "password")
        recording = SessionRecording.objects.create(team=self.team, session_id="mixed-asset-recording")

        export = ExportedAsset.objects.create(
            team=self.team,
            dashboard_id=self.dashboard.id,
            export_format="image/png",
            export_context={"session_recording_id": recording.session_id},
            created_by=other_user,
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource="session_recording",
            resource_id=str(recording.id),
            team=self.team,
            access_level="none",
        )

        self.client.force_login(other_user)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            (
                "session_recording",
                {"export_format": "image/png", "export_context": {"session_recording_id": "some-session-id"}},
            ),
            ("logs", {"export_format": "text/csv", "export_context": {"source": LOGS_EXPORT_SOURCE}}),
        ]
    )
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_cannot_create_export_without_resource_access(
        self, resource: str, payload: dict, mock_exporter_task
    ) -> None:
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource=resource,
            team=self.team,
            access_level="none",
        )

        member = User.objects.create_and_join(self.organization, f"rbac-no-{resource}@posthog.com", "password")
        self.client.force_login(member)

        response = self.client.post(f"/api/projects/{self.team.id}/exports", payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_exporter_task.assert_not_called()

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_cannot_access_export_after_losing_resource_access(self, _name, url_template) -> None:
        other_user = User.objects.create_and_join(self.organization, "rbac-test@posthog.com", "password")

        export = ExportedAsset.objects.create(
            team=self.team,
            dashboard_id=self.dashboard.id,
            export_format="image/png",
            created_by=other_user,
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource="dashboard",
            resource_id=str(self.dashboard.id),
            team=self.team,
            access_level="none",
        )

        self.client.force_login(other_user)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_cannot_access_session_recording_export_after_losing_access(self, _name, url_template) -> None:
        from products.session_replay.backend.models.session_recording import SessionRecording

        other_user = User.objects.create_and_join(self.organization, "rbac-recording@posthog.com", "password")
        recording = SessionRecording.objects.create(team=self.team, session_id="test-session-123")

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "test-session-123"},
            created_by=other_user,
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource="session_recording",
            resource_id=str(recording.id),
            team=self.team,
            access_level="none",
        )

        self.client.force_login(other_user)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_teammate_can_access_system_session_video_export(self, _name, url_template) -> None:
        from products.session_replay.backend.models.session_recording import SessionRecording

        owner = self.user
        teammate = User.objects.create_and_join(self.organization, "signal-session-viewer@posthog.com", "password")
        SessionRecording.objects.create(team=self.team, session_id="signal-sess-shared")

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "signal-sess-shared"},
            created_by=owner,
            is_system=True,
            content=b"videobytes",
        )

        self.client.force_login(teammate)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if "/content" in url_template:
            self.assertEqual(response.content, b"videobytes")

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_teammate_blocked_from_system_video_export_when_no_session_access(self, _name, url_template) -> None:
        """Session recording RBAC still gates system (signals pipeline) video exports."""
        from products.session_replay.backend.models.session_recording import SessionRecording

        owner = self.user
        teammate = User.objects.create_and_join(self.organization, "signal-session-blocked@posthog.com", "password")
        recording = SessionRecording.objects.create(team=self.team, session_id="signal-sess-private")

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "signal-sess-private"},
            created_by=owner,
            is_system=True,
            content=b"videobytes",
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource="session_recording",
            resource_id=str(recording.id),
            team=self.team,
            access_level="none",
        )

        self.client.force_login(teammate)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_cannot_access_session_video_export_when_session_recording_row_missing_and_resource_denied(
        self, _name, url_template
    ) -> None:
        """
        Without a SessionRecording row, object-level RBAC cannot run; resource-level session_recording
        access must still apply so exports are not fail-open for all project members.
        """
        from posthog.models.organization import OrganizationMembership

        owner = self.user
        teammate = User.objects.create_and_join(self.organization, "ghost-session-blocked@posthog.com", "password")
        membership = OrganizationMembership.objects.get(user=teammate, organization=self.organization)

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "no-session-recording-row"},
            created_by=owner,
            is_system=True,
            content=b"videobytes",
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource="session_recording",
            resource_id=None,
            team=self.team,
            access_level="none",
            organization_member=membership,
        )

        self.client.force_login(teammate)
        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_creator_can_access_own_session_recording_export_when_row_missing_and_resource_denied(
        self, _name, url_template
    ) -> None:
        """
        The user who created a session recording export must always be able to retrieve it — retrieval
        cannot be stricter than creation. Otherwise the create call succeeds (firing an "Export complete!"
        toast) and the immediate content fetch 404s, rendering as a blank page. This is the mirror of the
        teammate case above: same denied resource default, but the creator is allowed through.
        """
        from posthog.models.organization import OrganizationMembership

        owner = self.user
        membership = OrganizationMembership.objects.get(user=owner, organization=self.organization)

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="image/png",
            export_context={"session_recording_id": "no-session-recording-row"},
            created_by=owner,
            content=b"png-bytes",
        )

        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()

        AccessControl.objects.create(
            resource="session_recording",
            resource_id=None,
            team=self.team,
            access_level="none",
            organization_member=membership,
        )

        response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if "/content" in url_template:
            self.assertEqual(response.content, b"png-bytes")

    @parameterized.expand(
        [
            ("retrieve", "/api/projects/{team_id}/exports/{export_id}"),
            ("content", "/api/projects/{team_id}/exports/{export_id}/content"),
        ]
    )
    def test_recording_export_is_denied_when_no_product_checks_recording_access(self, _name, url_template) -> None:
        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="image/png",
            export_context={"session_recording_id": "no-session-recording-row"},
            created_by=self.user,
            content=b"png-bytes",
        )

        with patch.dict("products.exports.backend.source_access._export_source_access", clear=True):
            response = self.client.get(url_template.format(team_id=self.team.id, export_id=export.id))

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_list_exports_with_session_recording_only_shows_own_matching_exports(self) -> None:
        from products.session_replay.backend.models.session_recording import SessionRecording

        owner = self.user
        teammate = User.objects.create_and_join(self.organization, "signal-session-lister@posthog.com", "password")
        SessionRecording.objects.create(team=self.team, session_id="lookup-sess-filter")

        export = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "lookup-sess-filter"},
            created_by=owner,
            is_system=True,
            content=b"x",
        )

        self.client.force_login(teammate)
        url = f"/api/projects/{self.team.id}/exports/?session_recording_id=lookup-sess-filter&export_format=video/mp4"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {r["id"] for r in response.json().get("results", [])}
        self.assertNotIn(export.id, ids)

    def test_list_exports_without_session_filter_hides_others_system_exports(self) -> None:
        owner = self.user
        teammate = User.objects.create_and_join(self.organization, "solo-exports@posthog.com", "password")
        system_export = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "nosy-sess"},
            created_by=owner,
            is_system=True,
        )

        self.client.force_login(teammate)
        response = self.client.get(f"/api/projects/{self.team.id}/exports/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = {r["id"] for r in response.json().get("results", [])}
        self.assertNotIn(system_export.id, ids)

    @parameterized.expand(
        [
            ("image/png", 2, "png_export"),  # PNG format with 2 expected results
            ("text/csv", 1, "csv_export"),  # CSV format with 1 expected result
            ("image/jpeg", 3, None),  # Unsupported format returns all (3)
            (None, 3, None),  # No filter returns all (3)
        ]
    )
    def test_can_filter_exports_by_format(self, export_format, expected_count, expected_export_var):
        png_export = ExportedAsset.objects.create(
            team=self.team, dashboard_id=self.dashboard.id, export_format="image/png", created_by=self.user
        )
        csv_export = ExportedAsset.objects.create(
            team=self.team, insight_id=self.insight.id, export_format="text/csv", created_by=self.user
        )

        url = f"/api/projects/{self.team.id}/exports"
        if export_format:
            url += f"?export_format={export_format}"

        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.json()["results"]

        assert len(results) == expected_count

        if expected_export_var == "png_export":
            # Should return PNG exports only (including the one from setUpTestData)
            png_export_ids = {png_export.id, self.exported_asset.id}
            returned_ids = {result["id"] for result in results}
            assert returned_ids == png_export_ids
            for result in results:
                assert result["export_format"] == "image/png"
        elif expected_export_var == "csv_export":
            # Should return CSV export only
            assert results[0]["id"] == csv_export.id
            assert results[0]["export_format"] == "text/csv"

    @parameterized.expand(
        [
            ("image/png", timedelta(days=180)),
            ("text/csv", timedelta(days=7)),
            ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", timedelta(days=7)),
            ("video/mp4", timedelta(days=30)),
            ("video/webm", timedelta(days=30)),
            ("image/gif", timedelta(days=30)),
            ("application/pdf", timedelta(days=180)),
        ]
    )
    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    def test_export_expiry_varies_by_format(
        self, export_format, expected_delta, mock_async_connect, mock_async_to_sync
    ) -> None:
        is_video_format = export_format in ("video/mp4", "video/webm", "image/gif")

        if is_video_format:
            payload = {
                "export_format": export_format,
                "export_context": {
                    "session_recording_id": "test_session_123",
                    "timestamp": 100,
                    "duration": 5,
                },
            }
        else:
            payload = {"export_format": export_format, "dashboard": self.dashboard.id}

        response = self.client.post(f"/api/projects/{self.team.id}/exports", payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()

        expected_expiry = (
            (now() + expected_delta + timedelta(days=1))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

        self.assertEqual(data["expires_after"], expected_expiry)

    @parameterized.expand(["video/mp4", "video/webm", "image/gif"])
    @patch("products.session_replay.backend.facade.temporal_client.async_connect", new_callable=AsyncMock)
    def test_video_export_is_fire_and_forget(self, export_format, mock_async_connect) -> None:
        mock_client = AsyncMock()
        mock_async_connect.return_value = mock_client

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": export_format,
                "export_context": {"session_recording_id": "session_abc"},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.json()["has_content"])
        mock_client.start_workflow.assert_awaited_once()
        mock_client.execute_workflow.assert_not_awaited()

    @patch("products.exports.backend.api.exports.get_asset_renderer", return_value=None)
    def test_video_export_without_a_renderer_is_rejected_before_the_asset_exists(self, _renderer) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "video/mp4", "export_context": {"session_recording_id": "session_abc"}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(ExportedAsset.objects.filter(team=self.team, export_format="video/mp4").exists())

    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    def test_video_export_monthly_limit(self, mock_async_connect, mock_async_to_sync) -> None:
        """Test that video exports are limited to 25 per calendar month on the free plan"""
        # Create 24 video exports this month (we're at the limit - 1)
        for i in range(24):
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/mp4",
                export_context={"session_recording_id": f"session_{i}"},
                created_by=self.user,
            )

        # The 25th video export should succeed
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {
                    "session_recording_id": "session_25",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # The 26th video export should fail with limit exceeded error
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {
                    "session_recording_id": "session_26",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_data = response.json()
        self.assertEqual(error_data["type"], "validation_error")
        self.assertEqual(error_data["attr"], "export_limit_exceeded")
        self.assertIn("reached the limit of 25 full video exports this month", error_data["detail"])

    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    def test_video_export_limit_applies_to_all_video_formats(self, mock_async_connect, mock_async_to_sync) -> None:
        """Test that the limit applies to both MP4 and WebM session recording exports"""
        # Create 12 MP4 and 12 WebM exports this month
        for i in range(12):
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/mp4",
                export_context={"session_recording_id": f"session_mp4_{i}"},
                created_by=self.user,
            )
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/webm",
                export_context={"session_recording_id": f"session_webm_{i}"},
                created_by=self.user,
            )

        ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "session_mp4_final"},
            created_by=self.user,
        )

        # MP4 video export should fail
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {
                    "session_recording_id": "session_over_limit",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # WebM video export should also fail (shared limit)
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/webm",
                "export_context": {
                    "session_recording_id": "session_webm_over_limit",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    @time_machine.travel("2024-01-15T12:00:00Z", tick=False)
    def test_video_export_limit_resets_monthly(self, mock_async_connect, mock_async_to_sync) -> None:
        """Test that the video export limit resets at the beginning of each month"""

        # Create 25 video exports in January (at the limit)
        for i in range(25):
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/mp4",
                export_context={"session_recording_id": f"session_jan_{i}"},
                created_by=self.user,
            )

        # Should fail in January
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {
                    "session_recording_id": "session_jan_fail",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Move to February 1st
        with time_machine.travel("2024-02-01T12:00:00Z", tick=False):
            # Should succeed in February (limit reset)
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports",
                {
                    "export_format": "video/mp4",
                    "export_context": {
                        "session_recording_id": "session_feb_success",
                    },
                },
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @parameterized.expand(
        [
            # name, available_product_features, expected_limit
            ("free", [], 25),
            (
                "paid",
                [{"key": "recordings_file_export", "name": "Recordings file export"}],
                50,
            ),
            (
                "enterprise_via_role_based_access",
                [
                    {"key": "recordings_file_export", "name": "Recordings file export"},
                    {"key": "role_based_access", "name": "Role based access"},
                ],
                100,
            ),
            (
                "enterprise_via_saml",
                [
                    {"key": "recordings_file_export", "name": "Recordings file export"},
                    {"key": "saml", "name": "SAML"},
                ],
                100,
            ),
            (
                "enterprise_via_saml_only",
                [{"key": "saml", "name": "SAML"}],
                100,
            ),
        ]
    )
    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    def test_video_export_limit_varies_by_plan_tier(
        self,
        _name: str,
        available_product_features: list[dict],
        expected_limit: int,
        mock_async_connect,
        mock_async_to_sync,
    ) -> None:
        """The monthly video export limit scales with the organization's plan tier."""
        self.organization.available_product_features = available_product_features
        self.organization.save()

        for i in range(expected_limit):
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/mp4",
                export_context={"session_recording_id": f"session_{i}"},
                created_by=self.user,
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {
                    "session_recording_id": "session_over_limit",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        error_data = response.json()
        self.assertEqual(error_data["attr"], "export_limit_exceeded")
        self.assertIn(f"reached the limit of {expected_limit} full video exports this month", error_data["detail"])

    @parameterized.expand(
        [
            # (name, available_product_features, override, effective_limit)
            # Override bumps above tier → effective limit is the override.
            (
                "paid_override_above_tier_wins",
                [{"key": "recordings_file_export", "name": "Recordings file export"}],
                60,
                60,
            ),
            # Override below tier default is a no-op — tier default wins, so legacy
            # flat-10 overrides can't silently downgrade enterprise orgs post-deploy.
            (
                "enterprise_override_below_tier_is_floored",
                [
                    {"key": "recordings_file_export", "name": "Recordings file export"},
                    {"key": "saml", "name": "SAML"},
                ],
                10,
                100,
            ),
            # Free tier with an override-bump also works.
            ("free_override_above_tier_wins", [], 30, 30),
        ]
    )
    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    def test_video_export_extra_settings_override_acts_as_floor_above_plan_tier(
        self,
        _name: str,
        available_product_features: list[dict],
        override: int,
        effective_limit: int,
        mock_async_connect,
        mock_async_to_sync,
    ) -> None:
        """The per-team override bumps the limit *above* the tier default but never below it.

        Preserves the "support bump" purpose without silently downgrading orgs whose tier
        default is now higher than a legacy override set during the flat-10 era.
        """
        self.organization.available_product_features = available_product_features
        self.organization.save()
        self.team.extra_settings = {"full_video_exports_limit": override}
        self.team.save()

        for i in range(effective_limit):
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/mp4",
                export_context={"session_recording_id": f"session_{i}"},
                created_by=self.user,
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {
                    "session_recording_id": "session_over_limit",
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            f"reached the limit of {effective_limit} full video exports this month", response.json()["detail"]
        )

    @parameterized.expand(
        [
            # (name, is_system, should_succeed)
            ("system_assets_dont_count", True, True),
            ("user_assets_count", False, False),
        ]
    )
    @patch("products.exports.backend.api.exports.async_to_sync")
    @patch("products.exports.backend.api.exports.async_connect")
    def test_video_export_limit_excludes_system_assets(
        self,
        _name: str,
        is_system: bool,
        should_succeed: bool,
        mock_async_connect,
        mock_async_to_sync,
    ) -> None:
        for i in range(50):
            ExportedAsset.objects.create(
                team=self.team,
                export_format="video/webm",
                export_context={"session_recording_id": f"session_{i}"},
                created_by=self.user,
                is_system=is_system,
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "video/mp4",
                "export_context": {"session_recording_id": "new_user_export"},
            },
        )

        if should_succeed:
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["attr"], "export_limit_exceeded")

    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_export_records_failure_on_query_error(self, mock_export_direct) -> None:
        """Test that export_asset records failure info on the asset when a QueryError occurs.

        The actual export now runs inside a Temporal workflow (tested in
        test_export_workflow.py). This test verifies the underlying exporter
        still records structured failure metadata on the ExportedAsset model.
        """
        from posthog.hogql.errors import QueryError

        mock_export_direct.side_effect = QueryError("Unknown table 'nonexistent_table'")

        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format="image/png",
            insight=self.insight,
            created_by=self.user,
        )
        exporter.export_asset(asset.id)

        asset.refresh_from_db()
        self.assertEqual(asset.exception, "Unknown table 'nonexistent_table'")
        self.assertEqual(asset.exception_type, "QueryError")
        self.assertEqual(asset.failure_type, "user")

    def _mock_export_workflow_handle(self, mock_async_connect) -> AsyncMock:
        mock_handle = AsyncMock()
        mock_client = AsyncMock()
        mock_client.start_workflow.return_value = mock_handle
        mock_async_connect.return_value = mock_client
        return mock_handle

    @patch("products.exports.backend.api.exports.async_connect")
    def test_workflow_failure_returns_201_with_failed_asset(self, mock_async_connect) -> None:
        mock_handle = self._mock_export_workflow_handle(mock_async_connect)
        mock_handle.result.side_effect = Exception("workflow failed")

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "text/csv", "insight": self.insight.id},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.json()["has_content"])

    @patch("products.exports.backend.api.exports.BLOCKING_EXPORT_WAIT_TIMEOUT", timedelta(milliseconds=10))
    @patch("products.exports.backend.api.exports.async_connect")
    def test_export_wait_timeout_returns_201_and_leaves_workflow_running(self, mock_async_connect) -> None:
        async def never_finishes() -> None:
            await asyncio.Event().wait()

        mock_handle = self._mock_export_workflow_handle(mock_async_connect)
        mock_handle.result.side_effect = never_finishes

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "text/csv", "insight": self.insight.id},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertFalse(response.json()["has_content"])
        mock_handle.result.assert_awaited_once()
        mock_handle.cancel.assert_not_awaited()
        mock_handle.terminate.assert_not_awaited()
        slots_key = f"exports:blocking:per-team:{self.team.id}"
        self.assertEqual(_blocking_exports_limiter.redis_client.zcard(slots_key), 0)

    @patch("products.exports.backend.api.exports.async_connect")
    def test_export_over_team_wait_limit_starts_without_waiting(self, mock_async_connect) -> None:
        for i in range(BLOCKING_EXPORTS_PER_TEAM):
            slot = _blocking_exports_limiter.use(team_id=self.team.id, task_id=f"held-{i}")
            assert slot is not None
            self.addCleanup(_blocking_exports_limiter.release, slot)
        mock_handle = self._mock_export_workflow_handle(mock_async_connect)

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "text/csv", "insight": self.insight.id},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_async_connect.return_value.start_workflow.assert_awaited_once()
        mock_handle.result.assert_not_awaited()

    @patch.object(_blocking_exports_limiter, "use", side_effect=redis.exceptions.ConnectionError("unavailable"))
    @patch("products.exports.backend.api.exports.async_connect")
    def test_export_starts_without_waiting_when_wait_limiter_fails(self, mock_async_connect, _mock_use) -> None:
        mock_handle = self._mock_export_workflow_handle(mock_async_connect)

        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "text/csv", "insight": self.insight.id},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_async_connect.return_value.start_workflow.assert_awaited_once()
        mock_handle.result.assert_not_awaited()

    @parameterized.expand(
        [
            ("session", None, status.HTTP_429_TOO_MANY_REQUESTS),
            ("read_scope_key_has_its_own_bucket", ["dashboard:read"], status.HTTP_201_CREATED),
            ("read_scope_key_project_bucket", ["dashboard:read"], status.HTTP_201_CREATED),
        ]
    )
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_export_create_is_throttled_and_list_is_not(
        self, _name: str, key_scopes: list[str] | None, next_session_create_status: int, _mock_start, _enabled
    ) -> None:
        headers: dict[str, Any] = {}
        if key_scopes is not None:
            token = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                user=self.user,
                label="throttle key",
                secure_value=hash_key_value(token),
                scopes=key_scopes,
                scoped_teams=[self.team.id],
            )
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        payload = {"export_format": ExportedAsset.ExportFormat.PNG, "dashboard": self.dashboard.id}

        with (
            time_machine.travel("2026-01-01T00:00:00Z", tick=False),
            patch.object(ExportCreateBurstRateThrottle, "rate", "2/minute"),
            patch.object(
                ExportImageReadCreateBurstRateThrottle, "rate", "9/minute" if "project" in _name else "2/minute"
            ),
            patch.object(ExportImageReadCreateProjectBurstRateThrottle, "rate", "2/minute"),
        ):
            responses = [
                self.client.post(f"/api/projects/{self.team.id}/exports", payload, format="json", **headers)
                for _ in range(3)
            ]
            next_session_create = self.client.post(f"/api/projects/{self.team.id}/exports", payload, format="json")
            list_response = self.client.get(f"/api/projects/{self.team.id}/exports")

        self.assertEqual(
            [response.status_code for response in responses],
            [status.HTTP_201_CREATED, status.HTTP_201_CREATED, status.HTTP_429_TOO_MANY_REQUESTS],
        )
        self.assertEqual(next_session_create.status_code, next_session_create_status)
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)


class TestExportHeatmapSSRFValidation(APIBaseTest):
    @parameterized.expand(
        [
            ("metadata_endpoint", "http://169.254.169.254/latest/meta-data/"),
            ("localhost", "http://localhost/admin"),
            ("loopback_ip", "http://127.0.0.1:8080/secret"),
            ("private_ip_10", "http://10.0.0.1/internal"),
            ("private_ip_192", "http://192.168.1.1/internal"),
            ("internal_domain", "http://service.cluster.local/api"),
            ("file_scheme", "file:///etc/passwd"),
            ("protocol_relative", "//evil.com/steal-data"),
            ("relative_api_path", "/api/environments/1/heatmap_screenshots/42/content/?width=1400"),
        ]
    )
    def test_rejects_ssrf_heatmap_url(self, _name: str, url: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {
                "export_format": "image/png",
                "export_context": {
                    "heatmap_url": url,
                },
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @parameterized.expand(
        [
            ("external_url", "https://example.com/page", None),
            (
                "screenshot_api_url",
                "https://us.posthog.com/api/environments/1/heatmap_screenshots/42/content/?width=1400",
                "screenshot",
            ),
        ]
    )
    def test_accepts_valid_heatmap_url(self, _name: str, url: str, heatmap_type: str | None) -> None:
        self.team.app_urls = ["https://example.com"]
        self.team.save()
        export_context: dict[str, str] = {"heatmap_url": url}
        if heatmap_type:
            export_context["heatmap_type"] = heatmap_type
        with (
            self.settings(SITE_URL="https://us.posthog.com"),
            mock_anti_ssrf_dns_lookup(),
            patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow"),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports",
                {
                    "export_format": "image/png",
                    "export_context": export_context,
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @parameterized.expand(
        [
            ("other_domain", ["https://example.com"]),
            ("no_authorized_urls", []),
        ]
    )
    def test_rejects_heatmap_url_outside_authorized_urls(self, _name: str, app_urls: list[str]) -> None:
        self.team.app_urls = app_urls
        self.team.save()
        with (
            mock_anti_ssrf_dns_lookup(),
            patch(
                "products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow"
            ) as mock_start_export,
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports",
                {
                    "export_format": "image/png",
                    "export_context": {"heatmap_url": "https://example.org/page", "heatmap_type": "click"},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "authorized URLs" in str(response.json())
        mock_start_export.assert_not_called()

    @parameterized.expand(
        [
            ("http", "http://app.example.com:80", "http://app.example.com/heatmap"),
            ("https", "https://app.example.com:443", "https://app.example.com/heatmap"),
        ]
    )
    def test_accepts_screenshot_url_with_default_site_port(self, _name: str, site_url: str, heatmap_url: str) -> None:
        with (
            self.settings(SITE_URL=site_url),
            mock_anti_ssrf_dns_lookup(),
            patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow"),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/exports",
                {
                    "export_format": "image/png",
                    "export_context": {"heatmap_url": heatmap_url, "heatmap_type": "screenshot"},
                },
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


class TestExportMixin(APIBaseTest):
    def _get_export_output(self, path: str) -> list[str]:
        """
        Use this function to test the CSV output of exports in other tests
        """
        path = "/" + path.lstrip("/")
        with self.settings(SITE_URL="http://testserver", OBJECT_STORAGE_ENABLED=False):
            with patch("products.exports.backend.tasks.csv_exporter.requests.request") as patched_request:

                def requests_side_effect(*args, **kwargs):
                    response = self.client.get(kwargs["url"], kwargs["json"], **kwargs["headers"])

                    def raise_for_status():
                        if 400 <= response.status_code < 600:
                            raise requests.exceptions.HTTPError(response=response)  # type: ignore[arg-type]

                    response.raise_for_status = raise_for_status  # type: ignore[attr-defined]
                    return response

                patched_request.side_effect = requests_side_effect

                asset = ExportedAsset.objects.create(
                    team=self.team,
                    created_by=self.user,
                    export_context={"path": path},
                    export_format=ExportedAsset.ExportFormat.CSV,
                    source_authentication=ExportedAsset.SourceAuthentication.SESSION,
                )
                exporter.export_asset(asset.id)

                download_response = self.client.get(
                    f"/api/projects/{self.team.id}/exports/{asset.id}/content?download=true"
                )
                return [str(x) for x in download_response.content.splitlines()]


class TestExportAssetCounters(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.registry = CollectorRegistry()
        self.success_counter = Counter("test_success", "Test", labelnames=["type"], registry=self.registry)
        self.failed_counter = Counter(
            "test_failed", "Test", labelnames=["type", "failure_type"], registry=self.registry
        )
        self.asset = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.PNG,
        )

    @parameterized.expand(
        [
            # (error, failure_type, expected_success, expected_failure, expects_exception)
            # Success case
            (None, FAILURE_TYPE_USER, 1.0, 0.0, False),
            # User error: recorded but not raised
            (QueryError("Invalid query"), FAILURE_TYPE_USER, 0.0, 1.0, False),
            # System error: retried by tenacity, then recorded (not raised, swallowed by export_asset)
            (ClickHouseAtCapacity(), FAILURE_TYPE_SYSTEM, 0.0, 1.0, False),
        ],
        name_func=lambda func, num, params: f"{func.__name__}_{['success', 'user_error', 'system_error'][int(num)]}",
    )
    def test_export_counter_behavior(
        self,
        error: Exception | None,
        failure_type: str,
        expected_success: float,
        expected_failure: float,
        expects_exception: bool,
    ) -> None:
        exception_context = pytest.raises(type(error)) if expects_exception and error else nullcontext()

        with (
            patch("products.exports.backend.tasks.image_exporter.export_image", side_effect=error),
            patch.object(exporter, "EXPORT_SUCCEEDED_COUNTER", self.success_counter),
            patch.object(exporter, "EXPORT_FAILED_COUNTER", self.failed_counter),
            patch("time.sleep"),  # Avoid real tenacity backoff waits
            exception_context,
        ):
            exporter.export_asset(self.asset.id)

        assert get_counter_value(self.success_counter, {"type": ExportedAsset.ExportFormat.PNG}) == expected_success
        assert (
            get_counter_value(
                self.failed_counter, {"type": ExportedAsset.ExportFormat.PNG, "failure_type": failure_type}
            )
            == expected_failure
        )


class TestExportsResourceAccessControl(APIBaseTest):
    """Resource- and object-level access control for the exports feature."""

    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [{"key": "access_control", "name": "Access control"}]
        self.organization.save()
        self.member = User.objects.create_and_join(self.organization, "export-member@posthog.com", "password")
        self.dashboard = Dashboard.objects.create(team=self.team, name="example dashboard", created_by=self.user)
        self.client.force_login(self.member)

    def _set_export_resource_level(self, access_level: str) -> None:
        AccessControl.objects.create(resource="export", team=self.team, access_level=access_level)

    def test_member_with_none_resource_access_cannot_list_exports(self) -> None:
        self._set_export_resource_level("none")
        response = self.client.get(f"/api/projects/{self.team.id}/exports")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_member_with_viewer_resource_access_can_list_but_not_create(self) -> None:
        self._set_export_resource_level("viewer")

        list_response = self.client.get(f"/api/projects/{self.team.id}/exports")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)

        create_response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "dashboard": self.dashboard.id},
        )
        self.assertEqual(create_response.status_code, status.HTTP_403_FORBIDDEN)

    @patch("products.exports.backend.api.exports.ExportedAssetSerializer._start_export_workflow")
    def test_member_with_editor_resource_access_can_create(self, _mock_workflow) -> None:
        self._set_export_resource_level("editor")
        response = self.client.post(
            f"/api/projects/{self.team.id}/exports",
            {"export_format": "image/png", "dashboard": self.dashboard.id},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_creator_sees_highest_user_access_level(self) -> None:
        self._set_export_resource_level("editor")
        asset = ExportedAsset.objects.create(
            team=self.team, dashboard_id=self.dashboard.id, export_format="image/png", created_by=self.member
        )
        response = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The member created this export, so they have the highest level for it.
        self.assertEqual(response.json()["user_access_level"], "manager")

    def test_non_creator_sees_resource_level_user_access_level(self) -> None:
        # Session-recording exports are retrievable by non-creators, so this exercises the
        # non-creator branch of the serializer field (which resolves to the resource level).
        from products.session_replay.backend.models.session_recording import SessionRecording

        SessionRecording.objects.create(team=self.team, session_id="export-rbac-session")
        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "export-rbac-session"},
            created_by=self.user,
        )
        self._set_export_resource_level("viewer")
        response = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["user_access_level"], "viewer")

    def test_access_controls_endpoint_route_exists(self) -> None:
        asset = ExportedAsset.objects.create(
            team=self.team, dashboard_id=self.dashboard.id, export_format="image/png", created_by=self.user
        )
        self.client.force_login(self.user)
        response = self.client.get(f"/api/projects/{self.team.id}/exports/{asset.id}/access_controls")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_non_manager_member_cannot_modify_object_access_controls(self) -> None:
        # A session-recording export the member can retrieve (non-creator path), with the member
        # granted editor (so the request passes resource-level write checks) but not manager.
        from products.session_replay.backend.models.session_recording import SessionRecording

        SessionRecording.objects.create(team=self.team, session_id="export-acl-session")
        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format="video/mp4",
            export_context={"session_recording_id": "export-acl-session"},
            created_by=self.user,
        )
        self._set_export_resource_level("editor")
        response = self.client.put(
            f"/api/projects/{self.team.id}/exports/{asset.id}/access_controls",
            {"access_level": "viewer"},
        )
        # Modifying an object's access controls requires manager access to that object.
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
