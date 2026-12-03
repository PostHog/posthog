from typing import Any

import pytest
from unittest import mock

from parameterized import parameterized

from products.warehouse_sources.sources.google_admob.google_admob import AdMobAuthError
from products.warehouse_sources.sources.google_admob.source import (
    RECONNECT_MESSAGE,
    AdMobTokenRefreshError,
    GoogleAdMobSource,
)
from products.warehouse_sources.sources.sdk import ERROR_TOKEN_REFRESH_FAILED, IntegrationAccountListingError
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, always, scripted_network

SOURCE_MODULE = "products.warehouse_sources.sources.google_admob.source"


def _integration(kind: str = "google-admob", **attributes: Any) -> mock.MagicMock:
    integration = mock.MagicMock(kind=kind, access_token="access-token", errors="", config={})
    for name, value in attributes.items():
        setattr(integration, name, value)
    return integration


class TestAccessToken:
    def test_rejects_an_integration_of_another_provider(self) -> None:
        with (
            mock.patch.object(GoogleAdMobSource, "get_oauth_integration", return_value=_integration(kind="slack")),
            mock.patch(f"{SOURCE_MODULE}.OauthIntegration") as oauth,
            pytest.raises(ValueError, match="Integration not found: 7"),
        ):
            GoogleAdMobSource().access_token(7, team_id=1)

        # The other provider's token is never refreshed through this source.
        oauth.assert_not_called()

    @parameterized.expand(
        [
            ("dead_grant_asks_to_reconnect", {"refresh_terminal": True}, False, AdMobAuthError, RECONNECT_MESSAGE),
            ("dead_grant_on_rejected_token", {"refresh_terminal": True}, True, AdMobAuthError, RECONNECT_MESSAGE),
            ("passing_failure_on_rejected_token_is_retried", {}, True, AdMobTokenRefreshError, "The sync will retry"),
        ]
    )
    def test_failed_refresh(
        self, _name: str, config: dict[str, Any], force_refresh: bool, error: type[Exception], message: str
    ) -> None:
        oauth = mock.MagicMock()
        oauth.access_token_expired.return_value = True
        oauth.refresh_access_token.return_value = _integration(errors=ERROR_TOKEN_REFRESH_FAILED, config=config)

        with (
            mock.patch.object(GoogleAdMobSource, "get_oauth_integration", return_value=_integration()),
            mock.patch(f"{SOURCE_MODULE}.OauthIntegration", return_value=oauth),
            pytest.raises(error, match=message),
        ):
            GoogleAdMobSource().access_token(1, team_id=1, force_refresh=force_refresh)

    @parameterized.expand([("token_not_yet_expired", False), ("token_already_expired", True)])
    def test_passing_failure_of_a_routine_refresh(self, _name: str, past_expiry: bool) -> None:
        oauth = mock.MagicMock()
        # Due for a refresh at half its life; past its expiry only when `past_expiry`.
        oauth.access_token_expired.side_effect = lambda time_threshold=None: time_threshold is None or past_expiry
        oauth.refresh_access_token.return_value = _integration(errors=ERROR_TOKEN_REFRESH_FAILED)

        with (
            mock.patch.object(GoogleAdMobSource, "get_oauth_integration", return_value=_integration()),
            mock.patch(f"{SOURCE_MODULE}.OauthIntegration", return_value=oauth),
        ):
            if past_expiry:
                with pytest.raises(AdMobTokenRefreshError):
                    GoogleAdMobSource().access_token(1, team_id=1)
            else:
                assert GoogleAdMobSource().access_token(1, team_id=1) == "access-token"


class TestOauthAccounts:
    def test_google_outage_gives_a_listing_error_rather_than_a_crash(self) -> None:
        with (
            mock.patch.object(GoogleAdMobSource, "access_token", return_value="access-token"),
            scripted_network(
                always(ScriptedResponse(status=503, json={"error": {"status": "UNAVAILABLE"}}))
            ) as network,
            pytest.raises(IntegrationAccountListingError, match="having trouble responding"),
        ):
            GoogleAdMobSource().get_oauth_accounts(1, team_id=1)

        assert len(network.requests_log) == 1
