import pytest

from products.warehouse_sources.sources.uptimerobot._config import UptimerobotSourceConfig
from products.warehouse_sources.sources.uptimerobot.source import UptimerobotSource


class TestUptimerobotSource:
    def setup_method(self):
        self.source = UptimerobotSource()
        self.team_id = 123
        self.config = UptimerobotSourceConfig(api_key="ur123-key")

    @pytest.mark.parametrize(
        "error_message",
        [
            "UptimeRobot API error (retryable): status=429, method=getMonitors",
            "UptimeRobot API error (retryable): status=500, method=getMonitors",
            "UptimeRobot API error (retryable): status=503, method=getAlertContacts",
        ],
    )
    def test_retryable_errors_match_exhausted_backoff(self, error_message):
        # _post already retries 429/5xx internally with backoff; once those attempts are
        # exhausted, this must stay classified as retryable so it doesn't get tracked as noise.
        retryable_errors = self.source.get_retryable_errors()
        assert any(pattern in error_message for pattern in retryable_errors)

    @pytest.mark.parametrize(
        "error_message",
        [
            # v2's in-body form of a monitor-scoped key hitting an account-wide endpoint.
            "UptimeRobot API error (not_authorized): You are not allowed to perform this request",
            "403 Client Error: Forbidden for url: https://api.uptimerobot.com/v3/tags",
        ],
    )
    def test_non_retryable_errors_match_permission_failures(self, error_message):
        non_retryable_errors = self.source.get_non_retryable_errors()
        assert any(pattern in error_message for pattern in non_retryable_errors)
