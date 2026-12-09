import pytest

from products.warehouse_sources.sources.asana._config import AsanaSourceConfig
from products.warehouse_sources.sources.asana.source import AsanaSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, scripted_network


class TestAsanaSource:
    def setup_method(self) -> None:
        self.source = AsanaSource()
        self.team_id = 123
        self.config = AsanaSourceConfig(access_token="1/abc")

    @pytest.mark.parametrize(
        "mock_return, expected_valid, expected_message",
        [
            (True, True, None),
            (False, False, "Invalid Asana personal access token"),
        ],
    )
    def test_validate_credentials(self, mock_return: bool, expected_valid: bool, expected_message: str | None) -> None:
        with scripted_network([ScriptedResponse(status=200 if mock_return else 401)]) as network:
            is_valid, error_message = self.source.validate_credentials(self.config, self.team_id)

        assert is_valid is expected_valid
        assert error_message == expected_message
        assert len(network.requests_log) == 1
        assert network.requests_log[0].path == "/api/1.0/users/me"
        assert network.requests_log[0].headers["authorization"] == f"Bearer {self.config.access_token}"

    @pytest.mark.parametrize(
        "observed_error",
        [
            # Asana's documented response for a plan-gated endpoint (e.g. Goals on a non-premium
            # workspace), regardless of which endpoint or workspace triggered it.
            "402 Client Error: Payment Required for url: https://app.asana.com/api/1.0/goals?workspace=123&limit=100",
            "402 Client Error: Payment Required for url: https://app.asana.com/api/1.0/custom_fields",
        ],
    )
    def test_payment_required_is_non_retryable(self, observed_error: str) -> None:
        non_retryable = self.source.get_non_retryable_errors()
        assert any(key in observed_error for key in non_retryable)
