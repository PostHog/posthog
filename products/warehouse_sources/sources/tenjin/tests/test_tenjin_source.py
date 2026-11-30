import pytest
from unittest import mock

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.sdk.testing import (
    ScriptedResponse,
    always,
    error_message_matches,
    scripted_network,
)
from products.warehouse_sources.sources.tenjin._config import TenjinSourceConfig
from products.warehouse_sources.sources.tenjin.source import TenjinSource
from products.warehouse_sources.sources.tenjin.tenjin import TenjinCredentialsError, TenjinRetryableError

_SOURCE_MODULE = "products.warehouse_sources.sources.tenjin.source"


class TestTenjinSource:
    def setup_method(self) -> None:
        self.source = TenjinSource()
        self.team_id = 123
        self.config = TenjinSourceConfig(api_key="tenjin-token")

    def test_lists_tables_without_credentials(self) -> None:
        # get_schemas iterates a static report catalog with no I/O — safe for public docs.
        assert self.source.lists_tables_without_credentials is True

    @mock.patch(f"{_SOURCE_MODULE}.validate_tenjin_credentials")
    def test_validate_credentials_success(self, mock_validate: mock.MagicMock) -> None:
        mock_validate.return_value = True

        assert self.source.validate_credentials(self.config, self.team_id) == (True, None)
        mock_validate.assert_called_once_with("tenjin-token")

    @mock.patch(f"{_SOURCE_MODULE}.validate_tenjin_credentials")
    def test_validate_credentials_surfaces_the_specific_rejection(self, mock_validate: mock.MagicMock) -> None:
        mock_validate.side_effect = TenjinCredentialsError("Tenjin rejected the access token.")

        is_valid, message = self.source.validate_credentials(self.config, self.team_id)

        assert is_valid is False
        assert message == "Tenjin rejected the access token."

    @pytest.mark.parametrize(
        "raised",
        [TenjinRetryableError("status=503"), requests.ReadTimeout("slow")],
    )
    @mock.patch(f"{_SOURCE_MODULE}.validate_tenjin_credentials")
    def test_transient_failures_are_not_reported_as_bad_credentials(
        self, mock_validate: mock.MagicMock, raised: Exception
    ) -> None:
        mock_validate.side_effect = raised

        is_valid, message = self.source.validate_credentials(self.config, self.team_id)

        assert is_valid is False
        assert message is not None
        assert "temporary rate-limit or network issue" in message

    @mock.patch(f"{_SOURCE_MODULE}.tenjin_source")
    def test_source_for_pipeline_drops_watermark_when_not_incremental(self, mock_source: mock.MagicMock) -> None:
        inputs = mock.MagicMock()
        inputs.schema_name = "app_report"
        inputs.should_use_incremental_field = False
        inputs.db_incremental_field_last_value = "2026-06-01"

        self.source.source_for_pipeline(self.config, mock.MagicMock(), inputs)

        # A full refresh must not inherit a stale watermark and silently skip history.
        assert mock_source.call_args.kwargs["db_incremental_field_last_value"] is None

    @parameterized.expand(
        [
            ("missing_permission", 403, "Campaign Management API permission"),
            ("granted", 200, None),
            # A throttle or an odd status is not a missing permission, so the table must stay selectable.
            ("throttled", 429, None),
            ("unexpected_status", 404, None),
        ]
    )
    def test_endpoint_permissions_probe_campaigns_only(self, _name: str, status: int, reason: str | None) -> None:
        with scripted_network(always(ScriptedResponse(status=status, json={"data": []}))) as network:
            permissions = self.source.get_endpoint_permissions(self.config, self.team_id, ["app_report", "campaigns"])

        assert permissions["app_report"] is None
        if reason is None:
            assert permissions["campaigns"] is None
        else:
            assert reason in (permissions["campaigns"] or "")
        assert {request.path for request in network.requests_log} == {"/v2/campaigns"}

    def test_endpoint_permissions_skip_the_probe_without_campaigns(self) -> None:
        with scripted_network(always(ScriptedResponse(status=403, json={}))) as network:
            permissions = self.source.get_endpoint_permissions(self.config, self.team_id, ["app_report"])

        assert permissions == {"app_report": None}
        assert network.requests_log == []

    def test_campaigns_schema_check_probes_the_campaigns_permission(self) -> None:
        with scripted_network([ScriptedResponse(status=403, json={"error": "Forbidden"})]) as network:
            is_valid, message = self.source.validate_credentials(self.config, self.team_id, schema_name="campaigns")

        assert is_valid is False
        assert message is not None
        assert "Campaign Management API permission" in message
        assert network.requests_log[0].path == "/v2/campaigns"

    @parameterized.expand(
        [
            (
                "campaigns",
                "401 Client Error: Unauthorized for url: https://api.tenjin.com/v2/campaigns?per_page=1000",
                "Campaign Management API permission",
            ),
            (
                "report",
                "401 Client Error: Unauthorized for url: https://api.tenjin.com/v2/reports/spend?group_by=app",
                "Generate a new token",
            ),
        ]
    )
    def test_unauthorized_sync_error_names_the_right_fix(self, _name: str, error: str, expected: str) -> None:
        # The pipeline shows the message of the first key that matches the error.
        message = next(
            message
            for pattern, message in self.source.get_non_retryable_errors().items()
            if message is not None and error_message_matches(error, [pattern])
        )

        assert expected in message
