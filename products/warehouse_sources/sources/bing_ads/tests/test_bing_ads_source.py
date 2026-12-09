import pytest
from unittest import mock

from products.warehouse_sources.sources.bing_ads._config import BingAdsSourceConfig
from products.warehouse_sources.sources.bing_ads.source import (
    BING_ADS_CONNECTION_REJECTED_ERROR,
    BING_ADS_INTEGRATION_MISSING_ERROR,
    BING_ADS_TOKEN_MISSING_ERROR,
    BingAdsSource,
)
from products.warehouse_sources.sources.bing_ads.utils import BingAdsResumeConfig
from products.warehouse_sources.sources.sdk import (
    IncrementalFieldType,
    IntegrationAccount,
    IntegrationAccountListingError,
    ResumableSourceManager,
)
from products.warehouse_sources.sources.sdk.testing import SourceDriver, error_message_matches


class TestBingAdsSource:
    """Test suite for BingAdsSource configuration."""

    def setup_method(self):
        """Set up test fixtures."""
        self.source = BingAdsSource()
        self.team_id = 123
        self.valid_config = BingAdsSourceConfig(
            account_id="12345",
            bing_ads_integration_id=1,
        )

    @pytest.mark.parametrize(
        "account_id,integration_id,expected_error_fragment",
        [
            ("", 1, "Account ID and Bing Ads integration are required"),
            ("12345", 0, "Account ID and Bing Ads integration are required"),
            ("ABC123XYZ", 1, "looks like your Account Number"),
            ("X1234567", 1, "looks like your Account Number"),
            ("  X1234567  ", 1, "looks like your Account Number"),
            ("   ", 1, "looks like your Account Number"),
        ],
    )
    def test_validate_credentials_invalid_input(self, account_id, integration_id, expected_error_fragment):
        """Validation fails on bad input before ever touching the OAuth integration."""
        config = BingAdsSourceConfig(account_id=account_id, bing_ads_integration_id=integration_id)

        is_valid, error = self.source.validate_credentials(config, self.team_id)

        assert is_valid is False
        assert error is not None
        assert expected_error_fragment in error
        if account_id.strip():
            assert account_id.strip() not in error

    @pytest.mark.parametrize("account_id", ["12345", " 12345 ", "12345\n"])
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_validate_credentials_success(self, mock_get_oauth, account_id):
        mock_integration = mock.MagicMock()
        mock_get_oauth.return_value = mock_integration
        config = BingAdsSourceConfig(account_id=account_id, bing_ads_integration_id=1)

        is_valid, error = self.source.validate_credentials(config, self.team_id)

        assert is_valid is True
        assert error is None
        mock_get_oauth.assert_called_once_with(1, self.team_id)

    @pytest.mark.parametrize(
        "side_effect,expected_error_fragment,expect_capture_called",
        [
            # A deleted/disconnected integration is an expected user state — surface a clean
            # "reconnect" message and do NOT report it to error tracking.
            (ValueError("Integration not found: 162559"), BING_ADS_INTEGRATION_MISSING_ERROR, False),
            # Anything else is genuinely unexpected and must still be captured.
            (Exception("OAuth error"), "Failed to validate Bing Ads credentials", True),
        ],
    )
    @mock.patch("products.warehouse_sources.sources.bing_ads.source.capture_exception")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_validate_credentials_oauth_failures(
        self, mock_get_oauth, mock_capture, side_effect, expected_error_fragment, expect_capture_called
    ):
        """Validation distinguishes an expected missing integration from a genuine error."""
        mock_get_oauth.side_effect = side_effect

        is_valid, error = self.source.validate_credentials(self.valid_config, self.team_id)

        assert is_valid is False
        assert error is not None
        assert expected_error_fragment in error
        assert mock_capture.called is expect_capture_called

    @mock.patch("products.warehouse_sources.sources.bing_ads.source.bing_ads_source")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_source_for_pipeline_campaigns(self, mock_get_oauth, mock_bing_ads_source):
        mock_integration = mock.MagicMock()
        mock_integration.access_token = "test_access_token"
        mock_integration.refresh_token = "test_refresh_token"
        mock_get_oauth.return_value = mock_integration

        mock_source_response = mock.MagicMock()
        mock_bing_ads_source.return_value = mock_source_response

        inputs = mock.MagicMock()
        inputs.team_id = self.team_id
        inputs.job_id = "test-job-id"
        inputs.schema_name = "campaigns"
        inputs.should_use_incremental_field = False
        inputs.incremental_field = None
        inputs.incremental_field_type = None
        inputs.db_incremental_field_last_value = None

        resumable_manager = mock.MagicMock(spec=ResumableSourceManager)
        result = self.source.source_for_pipeline(self.valid_config, resumable_manager, inputs)

        assert result == mock_source_response
        mock_bing_ads_source.assert_called_once_with(
            account_id="12345",
            resource_name="campaigns",
            access_token="test_access_token",
            refresh_token="test_refresh_token",
            resumable_source_manager=resumable_manager,
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
        )

    @mock.patch("products.warehouse_sources.sources.bing_ads.source.bing_ads_source")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_source_for_pipeline_report_incremental(self, mock_get_oauth, mock_bing_ads_source):
        mock_integration = mock.MagicMock()
        mock_integration.access_token = "test_access_token"
        mock_integration.refresh_token = "test_refresh_token"
        mock_get_oauth.return_value = mock_integration

        mock_source_response = mock.MagicMock()
        mock_bing_ads_source.return_value = mock_source_response

        inputs = mock.MagicMock()
        inputs.team_id = self.team_id
        inputs.job_id = "test-job-id"
        inputs.schema_name = "campaign_performance_report"
        inputs.should_use_incremental_field = True
        inputs.incremental_field = "TimePeriod"
        inputs.incremental_field_type = IncrementalFieldType.Date
        inputs.db_incremental_field_last_value = "2024-01-01"

        resumable_manager = mock.MagicMock(spec=ResumableSourceManager)
        result = self.source.source_for_pipeline(self.valid_config, resumable_manager, inputs)

        assert result == mock_source_response
        mock_bing_ads_source.assert_called_once_with(
            account_id="12345",
            resource_name="campaign_performance_report",
            access_token="test_access_token",
            refresh_token="test_refresh_token",
            resumable_source_manager=resumable_manager,
            should_use_incremental_field=True,
            incremental_field="TimePeriod",
            incremental_field_type=IncrementalFieldType.Date,
            db_incremental_field_last_value="2024-01-01",
        )

    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_source_for_pipeline_missing_access_token(self, mock_get_oauth):
        mock_integration = mock.MagicMock()
        mock_integration.access_token = None
        mock_integration.refresh_token = "test_refresh_token"
        mock_get_oauth.return_value = mock_integration

        result = SourceDriver(self.source, self.valid_config).run(
            "campaigns", [], team_id=self.team_id, job_id="test-job-id"
        )

        assert isinstance(result.raised, ValueError)
        assert str(result.raised) == "Bing Ads access token not found for job test-job-id"
        assert result.requests == []

    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_source_for_pipeline_missing_refresh_token(self, mock_get_oauth):
        mock_integration = mock.MagicMock()
        mock_integration.access_token = "test_access_token"
        mock_integration.refresh_token = None
        mock_get_oauth.return_value = mock_integration

        result = SourceDriver(self.source, self.valid_config).run(
            "campaigns", [], team_id=self.team_id, job_id="test-job-id"
        )

        assert isinstance(result.raised, ValueError)
        assert str(result.raised) == "Bing Ads refresh token not found for job test-job-id"
        assert result.requests == []

    def test_aadsts7000215_is_internal_config_not_customer_actionable(self):
        # AADSTS7000215 means PostHog's own app secret is invalid/expired. The message also contains
        # "OAuthTokenRequestException" and "invalid_client", both of which map to the customer-facing
        # "reconnect your integration" toast — so AADSTS7000215 must precede them and resolve to None,
        # keeping the misleading toast off an error only a PostHog config change can fix.
        non_retryable_errors = self.source.get_non_retryable_errors()
        keys = list(non_retryable_errors.keys())

        aadsts_index = keys.index("AADSTS7000215")
        assert aadsts_index < keys.index("OAuthTokenRequestException")
        assert aadsts_index < keys.index("invalid_client")

        error_message = (
            "Failed to fetch customer ID: OAuthTokenRequestException: error_code: invalid_client, "
            "error_description: AADSTS7000215: Invalid client secret provided."
        )
        friendly_errors = [msg for pattern, msg in non_retryable_errors.items() if pattern in error_message]
        assert friendly_errors[0] is None

    def test_transient_bing_internal_error_fault_stays_retryable(self):
        # A generic Bing-side fault ("Internal Error") is transient and must keep retrying — it must not
        # be caught by the "Invalid client data" pattern.
        non_retryable_errors = self.source.get_non_retryable_errors()
        transient_message = "Server raised fault: 'Internal Error. TrackingId: abc-123.'"

        assert not any(pattern in transient_message for pattern in non_retryable_errors)

    @pytest.mark.parametrize(
        "error_message",
        [
            # A bare transport-level HTTP 400 on a Bing SOAP call (no coded WebFault) is a transient edge
            # rejection: it must be recognised as retryable (kept out of error tracking) and must NOT match
            # any non-retryable pattern, or a transient blip would disable the schema.
            "Failed to generate ad_performance_report report: Exception: (400, 'Bad Request')",
            # Bing did not finish building the report inside the SDK's polling window. The next attempt
            # submits a fresh report request, so this must stay retryable rather than disable the schema.
            "Failed to generate ad_group_performance_report report: ReportingDownloadException: "
            "Reporting file download tracking status timeout.",
            # A urllib transport failure against Bing's fixed SOAP endpoint. The endpoint is not
            # customer-configured, so a refused connection is a network blip the next attempt clears —
            # it must stay retryable rather than report as a bug or disable the schema.
            "Failed to fetch customer ID: URLError: <urlopen error [Errno 111] Connection refused>",
        ],
    )
    def test_transient_failures_are_retryable_not_disabling(self, error_message):
        # Assert through the same case-insensitive matcher production classification uses.
        assert error_message_matches(error_message, self.source.get_retryable_errors())
        assert not error_message_matches(error_message, self.source.get_non_retryable_errors())

    @pytest.mark.parametrize(
        "error_message,expected_fragment,unexpected_fragment",
        [
            (
                "Failed to fetch customer ID: Exception: Server raised fault: 'Invalid client data. "
                "Check the SOAP fault details for more information. TrackingId: abc-123.'",
                "cannot access a Microsoft Advertising account",
                "Account ID",
            ),
            (
                "Failed to fetch customer ID: Exception: Server raised fault: 'Invalid client data.' "
                "(AuthenticationTokenExpired: token expired)",
                BING_ADS_CONNECTION_REJECTED_ERROR,
                "Invalid client data",
            ),
            (
                "Failed to list Bing Ads accounts: OAuthTokenRequestException: invalid_grant The grant",
                BING_ADS_CONNECTION_REJECTED_ERROR,
                "invalid_grant",
            ),
        ],
    )
    @mock.patch(
        "products.warehouse_sources.sources.bing_ads.source.credentials_service.get_secrets",
        return_value={
            "BING_ADS_DEVELOPER_TOKEN": "dev-token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        },
    )
    @mock.patch("products.warehouse_sources.sources.bing_ads.source.BingAdsClient")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_get_oauth_accounts_listing_errors(
        self, mock_get_oauth, mock_client_cls, _mock_secret, error_message, expected_fragment, unexpected_fragment
    ):
        mock_client_cls.return_value.list_accounts.side_effect = ValueError(error_message)

        with pytest.raises(IntegrationAccountListingError) as exc_info:
            self.source.get_oauth_accounts(integration_id=1, team_id=self.team_id)

        assert expected_fragment in str(exc_info.value)
        assert unexpected_fragment not in str(exc_info.value)

    @mock.patch(
        "products.warehouse_sources.sources.bing_ads.source.credentials_service.get_secrets",
        return_value={
            "BING_ADS_DEVELOPER_TOKEN": "dev-token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        },
    )
    @mock.patch("products.warehouse_sources.sources.bing_ads.source.BingAdsClient")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_get_oauth_accounts_returns_the_listed_accounts(self, mock_get_oauth, mock_client_cls, _mock_secret):
        listed = [IntegrationAccount(value="123", display_name="Example Ads")]
        mock_client_cls.return_value.list_accounts.return_value = listed

        assert self.source.get_oauth_accounts(integration_id=1, team_id=self.team_id) == listed

    @mock.patch(
        "products.warehouse_sources.sources.bing_ads.source.credentials_service.get_secrets",
        return_value={
            "BING_ADS_DEVELOPER_TOKEN": "dev-token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        },
    )
    @mock.patch("products.warehouse_sources.sources.bing_ads.source.BingAdsClient")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_get_oauth_accounts_unknown_listing_failure_propagates(self, mock_get_oauth, mock_client_cls, _mock_secret):
        # A failure that is not a known auth or credential problem is a bug, not bad user input.
        mock_client_cls.return_value.list_accounts.side_effect = ValueError("schema parser exploded")

        with pytest.raises(ValueError, match="schema parser exploded"):
            self.source.get_oauth_accounts(integration_id=1, team_id=self.team_id)

    @mock.patch.object(BingAdsSource, "get_oauth_integration", side_effect=ValueError("Integration not found: 1"))
    def test_get_oauth_accounts_missing_integration_asks_to_reconnect(self, _mock_get_oauth):
        with pytest.raises(IntegrationAccountListingError) as exc_info:
            self.source.get_oauth_accounts(integration_id=1, team_id=self.team_id)

        assert str(exc_info.value) == BING_ADS_INTEGRATION_MISSING_ERROR

    @pytest.mark.parametrize(
        "access_token,refresh_token",
        [
            (None, "test_refresh_token"),
            ("test_access_token", None),
            (None, None),
        ],
    )
    @mock.patch(
        "products.warehouse_sources.sources.bing_ads.source.credentials_service.get_secrets",
        return_value={
            "BING_ADS_DEVELOPER_TOKEN": "dev-token",
            "BING_ADS_CLIENT_ID": "test_client_id",
            "BING_ADS_CLIENT_SECRET": "test_client_secret",
        },
    )
    @mock.patch("products.warehouse_sources.sources.bing_ads.source.BingAdsClient")
    @mock.patch.object(BingAdsSource, "get_oauth_integration")
    def test_get_oauth_accounts_missing_token_asks_to_reconnect(
        self, mock_get_oauth, mock_client_cls, _mock_secret, access_token, refresh_token
    ):
        mock_get_oauth.return_value = mock.MagicMock(access_token=access_token, refresh_token=refresh_token)

        with pytest.raises(IntegrationAccountListingError) as exc_info:
            self.source.get_oauth_accounts(integration_id=1, team_id=self.team_id)

        assert str(exc_info.value) == BING_ADS_TOKEN_MISSING_ERROR
        mock_client_cls.return_value.list_accounts.assert_not_called()

    def test_hourly_tables_start_unselected(self):
        schemas = self.source.get_schemas(self.valid_config, self.team_id)

        unselected = {schema.name for schema in schemas if not schema.should_sync_default}
        assert unselected == {"campaign_performance_report_hourly", "keyword_performance_report_hourly"}

    def test_get_resumable_source_manager(self):
        """Test that get_resumable_source_manager returns a manager that round-trips BingAdsResumeConfig."""
        original = BingAdsResumeConfig(next_start_date="2025-02-01", end_date="2025-06-30")
        integration = mock.MagicMock(access_token=None, refresh_token="test_refresh_token")
        with mock.patch.object(BingAdsSource, "get_oauth_integration", return_value=integration):
            result = SourceDriver(self.source, self.valid_config).run(
                "campaigns", [], team_id=self.team_id, job_id="test-job-id", resume_state=original
            )

        assert isinstance(result.raised, ValueError)
        assert isinstance(result.final_state, BingAdsResumeConfig)
        assert result.final_state == original
