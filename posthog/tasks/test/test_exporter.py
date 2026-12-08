import base64
from pathlib import Path

import pytest
from posthog.test.base import APIBaseTest
from unittest import TestCase
from unittest.mock import MagicMock, patch

from django.test import override_settings

from parameterized import parameterized
from playwright.sync_api import (
    BrowserType,
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)

from posthog.hogql.errors import QueryError

from posthog.constants import AvailableFeature
from posthog.errors import CHQueryErrorS3FileChangedDuringRead
from posthog.event_usage import EventSource
from posthog.exceptions import ClickHouseAtCapacity
from posthog.models import OrganizationMembership, User
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.query_creator_access import CreatorLeftOrganizationError
from posthog.tasks import exporter

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile, Text
from products.exports.backend.facade import exporters as export_handlers
from products.exports.backend.models.exported_asset import DATASET_EXPORT_KIND, ExportedAsset
from products.exports.backend.tasks.failure_handler import (
    FAILURE_TYPE_SYSTEM,
    FAILURE_TYPE_USER,
    RetryableExportError,
    is_user_query_error_type,
)


class TestIsUserQueryErrorType(TestCase):
    @parameterized.expand(
        [
            # User query errors - should return True
            ("QueryError", True),
            ("SyntaxError", True),
            ("CHQueryErrorIllegalAggregation", True),
            ("CHQueryErrorIllegalTypeOfArgument", True),
            ("CHQueryErrorNoCommonType", True),
            ("CHQueryErrorNotAnAggregate", True),
            ("CHQueryErrorTypeMismatch", True),
            ("CHQueryErrorUnknownFunction", True),
            ("ClickHouseQueryTimeOut", True),
            ("ClickHouseQueryMemoryLimitExceeded", True),
            # Non-user errors - should return False
            ("TimeoutError", False),
            ("ValueError", False),
            ("CHQueryErrorS3Error", False),
            ("ClickHouseAtCapacity", False),
            ("ConcurrencyLimitExceeded", False),
            (None, False),
            ("", False),
        ]
    )
    def test_is_user_query_error_type(self, exception_type: str | None, expected: bool) -> None:
        assert is_user_query_error_type(exception_type) == expected


@patch("products.exports.backend.tasks.image_exporter.uuid")
@override_settings(BROWSERLESS_CDP_URL="wss://chrome.browserless.example")
class TestExporterTask(APIBaseTest):
    exported_asset: ExportedAsset = None  # type: ignore
    example_png: bytes

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        dashboard = Dashboard.objects.create(team=cls.team, name="example dashboard", created_by=cls.user)
        DashboardTile.objects.create(dashboard=dashboard, text=Text.objects.create(team=cls.team, body="example"))
        cls.exported_asset = ExportedAsset.objects.create(
            team=cls.team, dashboard_id=dashboard.id, export_format="image/png"
        )

        example_png = b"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"

        cls.example_png = base64.decodebytes(example_png)

    @parameterized.expand([(None,), (EventSource.SUBSCRIPTION,)])
    @patch("posthog.tasks.exporter.posthoganalytics.capture")
    @patch("products.exports.backend.tasks.image_exporter._screenshot_asset_browserless")
    def test_exporter_runs(
        self, source: EventSource | None, mock_screenshot: MagicMock, mock_capture: MagicMock, mock_uuid: MagicMock
    ) -> None:
        mock_uuid.uuid4.return_value = "posthog_test_exporter"
        with open("/tmp/posthog_test_exporter.png", "wb") as fh:
            fh.write(self.example_png)
        self.exported_asset.created_by = self.user
        self.exported_asset.save(update_fields=["created_by"])

        assert self.exported_asset.content is None
        assert self.exported_asset.content_location is None

        exporter.export_asset_direct(self.exported_asset, source=source)
        exported_asset = ExportedAsset.objects.get(pk=self.exported_asset.pk)

        assert exported_asset.content is None
        assert exported_asset.content_location is not None
        assert [call.kwargs["event"] for call in mock_capture.call_args_list] == ["export started", "export succeeded"]
        for call in mock_capture.call_args_list:
            assert call.kwargs["distinct_id"] == self.user.distinct_id
            if source == EventSource.SUBSCRIPTION:
                assert call.kwargs["properties"]["$update_person_last_seen_at"] is False
            else:
                assert "$update_person_last_seen_at" not in call.kwargs["properties"]

    @patch("posthog.tasks.exporter.posthoganalytics.capture")
    @patch("products.exports.backend.tasks.image_exporter.sync_playwright")
    def test_batched_export_renders_in_one_session_after_every_asset_is_prepared(
        self, mock_sync_playwright: MagicMock, mock_capture: MagicMock, mock_uuid: MagicMock
    ) -> None:
        mock_uuid.uuid4.side_effect = ["batched_first", "batched_timeout", "batched_last"]
        assets = [
            ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.exported_asset.dashboard_id,
                export_format="image/png",
                created_by=self.user,
            )
            for _ in range(3)
        ]
        rendered_page = MagicMock()
        rendered_page.screenshot.side_effect = lambda path: Path(path).write_bytes(self.example_png)
        timed_out_page = MagicMock()
        timed_out_page.goto.side_effect = PlaywrightTimeoutError("Timeout 40000ms exceeded")
        connect = mock_sync_playwright.return_value.__enter__.return_value.chromium.connect_over_cdp
        browser = connect.return_value
        browser.new_context.return_value.new_page.side_effect = [rendered_page, timed_out_page, rendered_page]
        events_before_connecting: list[str] = []

        def connect_after_recording_events(*args: object, **kwargs: object) -> MagicMock:
            events_before_connecting.extend(call.kwargs["event"] for call in mock_capture.call_args_list)
            return browser

        connect.side_effect = connect_after_recording_events

        failures = exporter.export_image_assets_batched(
            assets, source=EventSource.SUBSCRIPTION, should_stop=lambda: False
        )

        assert connect.call_count == 1
        assert events_before_connecting == ["export started"] * 3
        assert {asset_id: type(error).__name__ for asset_id, error in failures.items()} == {
            assets[1].id: "TimeoutError"
        }
        stored = [ExportedAsset.objects.get(pk=asset.pk) for asset in assets]
        assert [asset.content_location is not None for asset in stored] == [True, False, True]
        assert stored[1].exception_type == "TimeoutError"
        finished = [
            (call.kwargs["properties"]["asset_id"], call.kwargs["event"])
            for call in mock_capture.call_args_list
            if call.kwargs["event"] != "export started"
        ]
        assert finished == [
            (assets[0].id, "export succeeded"),
            (assets[1].id, "export failed"),
            (assets[2].id, "export succeeded"),
        ]
        assert all(call.kwargs["properties"]["render_mode"] == "batched" for call in mock_capture.call_args_list)

    @patch("posthog.tasks.exporter.posthoganalytics.capture")
    @patch("products.exports.backend.tasks.image_exporter.sync_playwright")
    def test_batched_export_stops_rendering_once_asked_to_stop(
        self, mock_sync_playwright: MagicMock, mock_capture: MagicMock, mock_uuid: MagicMock
    ) -> None:
        mock_uuid.uuid4.side_effect = ["stopped_first", "stopped_second"]
        assets = [
            ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.exported_asset.dashboard_id,
                export_format="image/png",
                created_by=self.user,
            )
            for _ in range(2)
        ]
        page = MagicMock()
        page.screenshot.side_effect = lambda path: Path(path).write_bytes(self.example_png)
        browser = mock_sync_playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value
        browser.new_context.return_value.new_page.return_value = page
        stop_after_first_render = MagicMock(side_effect=[False, False, False, True])

        failures = exporter.export_image_assets_batched(
            assets, source=EventSource.SUBSCRIPTION, should_stop=stop_after_first_render
        )

        assert {asset_id: type(error) for asset_id, error in failures.items()} == {assets[1].id: RetryableExportError}
        stored = [ExportedAsset.objects.get(pk=asset.pk) for asset in assets]
        assert [asset.content_location is not None for asset in stored] == [True, False]
        assert [call.kwargs["event"] for call in mock_capture.call_args_list] == [
            "export started",
            "export started",
            "export succeeded",
        ]

    @patch("posthog.tasks.exporter.posthoganalytics.capture")
    @patch("products.exports.backend.tasks.image_exporter.sync_playwright")
    def test_batched_export_hands_back_the_rest_once_the_session_gives_up_on_browserless(
        self, mock_sync_playwright: MagicMock, mock_capture: MagicMock, mock_uuid: MagicMock
    ) -> None:
        mock_uuid.uuid4.side_effect = ["refused_first", "refused_second", "handed_back"]
        assets = [
            ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.exported_asset.dashboard_id,
                export_format="image/png",
                created_by=self.user,
            )
            for _ in range(3)
        ]
        connect = mock_sync_playwright.return_value.__enter__.return_value.chromium.connect_over_cdp
        connect.side_effect = PlaywrightError("connect ECONNREFUSED")

        failures = exporter.export_image_assets_batched(
            assets, source=EventSource.SUBSCRIPTION, should_stop=lambda: False
        )

        assert {asset_id: type(error).__name__ for asset_id, error in failures.items()} == {
            assets[0].id: "BrowserlessUnavailable",
            assets[1].id: "BrowserlessUnavailable",
            assets[2].id: "RetryableExportError",
        }
        assert ExportedAsset.objects.get(pk=assets[2].pk).exception_type is None
        failed = [
            call.kwargs["properties"]["asset_id"]
            for call in mock_capture.call_args_list
            if call.kwargs["event"] == "export failed"
        ]
        assert failed == [assets[0].id, assets[1].id]

    def test_batched_export_saves_every_chart_under_a_real_playwright_session(self, mock_uuid: MagicMock) -> None:
        mock_uuid.uuid4.side_effect = ["real_playwright_first", "real_playwright_second"]
        assets = [
            ExportedAsset.objects.create(
                team=self.team,
                dashboard_id=self.exported_asset.dashboard_id,
                export_format="image/png",
                created_by=self.user,
            )
            for _ in range(2)
        ]
        page = MagicMock()
        page.evaluate.return_value = 600
        page.screenshot.side_effect = lambda path: Path(path).write_bytes(self.example_png)
        browser = MagicMock()
        browser.new_context.return_value.new_page.return_value = page

        with patch.object(BrowserType, "connect_over_cdp", return_value=browser):
            failures = exporter.export_image_assets_batched(
                assets, source=EventSource.SUBSCRIPTION, should_stop=lambda: False
            )

        assert failures == {}
        stored = [ExportedAsset.objects.get(pk=asset.pk) for asset in assets]
        assert [asset.content_location is not None for asset in stored] == [True, True]

    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_exporter_rechecks_typed_export_scopes(self, mock_export: MagicMock, mock_uuid: MagicMock) -> None:
        personal_api_key = PersonalAPIKey.objects.create(
            user=self.user,
            label="typed export key",
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["export:write"],
            scoped_teams=[self.team.id],
        )
        asset = ExportedAsset.objects.create(
            team=self.team,
            dashboard=self.exported_asset.dashboard,
            export_format=ExportedAsset.ExportFormat.PNG,
            created_by=self.user,
            source_authentication=ExportedAsset.SourceAuthentication.PERSONAL_API_KEY,
            source_credential_id=personal_api_key.id,
        )

        exporter.export_asset(asset.id)

        mock_export.assert_not_called()
        asset.refresh_from_db()
        assert (
            asset.exception
            == "This export could not verify its original authorization. Create a new export and try again."
        )

    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_export_stores_exception_type_on_failure(self, mock_export: MagicMock, mock_uuid: MagicMock) -> None:
        mock_export.side_effect = QueryError("Unknown table 'foo'")

        asset = ExportedAsset.objects.create(team=self.team, dashboard=None, export_format="image/png")
        exporter.export_asset(asset.id)

        asset.refresh_from_db()
        assert asset.exception == "Unknown table 'foo'"
        assert asset.exception_type == "QueryError"
        assert asset.failure_type == FAILURE_TYPE_USER

    @parameterized.expand(
        [
            ("owner_left_the_organization", False, "CreatorLeftOrganizationError"),
            ("owner_cannot_view_the_dashboard", True, "UserAccessControlError"),
        ]
    )
    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_export_does_not_run_when_its_owner_cannot(
        self,
        _label: str,
        owner_is_member: bool,
        expected_exception_type: str,
        mock_export: MagicMock,
        mock_uuid: MagicMock,
    ) -> None:
        if owner_is_member:
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            owner = User.objects.create_and_join(
                self.organization, "member@example.com", None, level=OrganizationMembership.Level.MEMBER
            )
            AccessControl.objects.create(
                team=self.team,
                resource="dashboard",
                resource_id=str(self.exported_asset.dashboard_id),
                access_level="none",
            )
        else:
            owner = User.objects.create_user(email="former-member@example.com", first_name="", password=None)
        asset = ExportedAsset.objects.create(
            team=self.team, dashboard=self.exported_asset.dashboard, export_format="image/png", created_by=owner
        )

        exporter.export_asset(asset.id)

        mock_export.assert_not_called()
        asset.refresh_from_db()
        assert asset.exception_type == expected_exception_type
        assert asset.failure_type == FAILURE_TYPE_USER

    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_subscription_export_without_an_owner_means_the_owner_was_deleted(
        self, mock_export: MagicMock, mock_uuid: MagicMock
    ) -> None:
        # The subscription copied a null owner onto the asset, which only a deleted account produces.
        asset = ExportedAsset.objects.create(
            team=self.team, dashboard=self.exported_asset.dashboard, export_format="image/png", created_by=None
        )

        # The direct call re-raises after recording, so the delivery workflow sees the failure.
        with pytest.raises(CreatorLeftOrganizationError):
            exporter.export_asset_direct(asset, source=EventSource.SUBSCRIPTION)

        mock_export.assert_not_called()
        asset.refresh_from_db()
        assert asset.exception_type == "CreatorLeftOrganizationError"
        assert asset.failure_type == FAILURE_TYPE_USER

    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_routes_a_registered_format_and_kind_to_its_handler(
        self, mock_export_image: MagicMock, mock_uuid: MagicMock
    ) -> None:
        handler = MagicMock()
        with patch.dict(export_handlers._export_format_handlers):
            export_handlers.register_export_format_handler(
                export_format="application/json",
                kind="test_kind",
                handler=handler,
                content_path=lambda *, team_id, asset_id, export_context: None,
            )
            asset = ExportedAsset.objects.create(
                team=self.team,
                export_format=ExportedAsset.ExportFormat.JSON,
                export_context={"kind": "test_kind"},
            )

            exporter.export_asset(asset.id)

        handler.assert_called_once_with(asset)
        mock_export_image.assert_not_called()
        asset.refresh_from_db()
        assert asset.exception is None


class TestExportAssetFailureRecording(APIBaseTest):
    @parameterized.expand(
        [
            (
                "missing_dataset_kind",
                {"dataset_id": "caller-metadata"},
                "This export can't be generated. Contact support if this keeps happening.",
            ),
            (
                "invalid_dataset_context",
                {"kind": DATASET_EXPORT_KIND},
                "The dataset export configuration is invalid.",
            ),
        ]
    )
    def test_invalid_jsonl_context_is_a_user_error(
        self, _name: str, export_context: dict[str, str], expected_exception: str
    ) -> None:
        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.JSONL,
            export_context=export_context,
        )

        exporter.export_asset(asset.id)

        asset.refresh_from_db()
        assert asset.exception == expected_exception
        assert asset.failure_type == FAILURE_TYPE_USER

    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_non_retriable_error_records_failure_and_does_not_raise(self, mock_export_direct: MagicMock) -> None:
        mock_export_direct.side_effect = QueryError("Invalid query syntax")

        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.PNG,
        )
        # Should NOT raise - non-retriable errors are swallowed
        exporter.export_asset(asset.id)

        asset.refresh_from_db()
        assert asset.exception == "Invalid query syntax"
        assert asset.exception_type == "QueryError"
        assert asset.failure_type == "user"

    @parameterized.expand(
        [
            (ClickHouseAtCapacity(),),
            (CHQueryErrorS3FileChangedDuringRead("A warehouse file changed during the read.", code=499),),
        ]
    )
    @patch("posthog.tasks.exporter.posthoganalytics.capture")
    @patch("products.exports.backend.tasks.image_exporter.export_image")
    def test_transient_error_records_failure_without_retry(
        self, error: Exception, mock_export_direct: MagicMock, mock_capture: MagicMock
    ) -> None:
        mock_export_direct.side_effect = error

        asset = ExportedAsset.objects.create(
            team=self.team,
            export_format=ExportedAsset.ExportFormat.PNG,
        )

        exporter.export_asset(asset.id)

        # No in-process retries — Temporal handles retries at the activity level
        assert mock_export_direct.call_count == 1

        asset.refresh_from_db()
        assert asset.exception == str(error)
        assert asset.exception_type == type(error).__name__
        assert asset.failure_type == FAILURE_TYPE_SYSTEM
        failed_event = next(c for c in mock_capture.call_args_list if c.kwargs["event"] == "export failed")
        assert failed_event.kwargs["properties"]["is_user_error"] is False
