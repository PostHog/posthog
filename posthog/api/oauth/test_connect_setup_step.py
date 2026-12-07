from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from posthog.api.oauth.connect_setup_step import (
    SetupTabPlacement,
    is_setup_step_candidate,
    redirects_to_web,
    setup_tab_placement,
)
from posthog.models.user import OnboardingSkippedReason

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SIGNUP_ORGANIZATION_ID = uuid4()
CLIENT_ID = "https://app.example.com/oauth/client-metadata.json"
PROXY_CALLBACK = "https://oauth-proxy.example.com/oauth/callback/"


class TestSetupStepCandidate(SimpleTestCase):
    @parameterized.expand(
        [
            ("new_connector_signup", {}, True),
            ("signed_up_at_the_window_edge", {"date_joined": NOW - timedelta(hours=24)}, True),
            ("signed_up_before_the_window", {"date_joined": NOW - timedelta(hours=24, seconds=1)}, False),
            ("connecting_something_other_than_the_mcp_server", {"connects_posthog_mcp": False}, False),
            ("connecting_a_client_that_redirects_to_a_loopback_or_app_url", {"redirects_to_web": False}, False),
            ("staff_impersonating_the_person", {"impersonated": True}, False),
            ("no_pending_connection", {"pending_connection_client_id": None}, False),
            (
                "signed_up_through_another_client",
                {"pending_connection_client_id": "https://other.example.com/oauth/client-metadata.json"},
                False,
            ),
            ("signed_up_on_the_web", {"onboarding_skipped_reason": None}, False),
            (
                "signed_up_through_a_device_login",
                {"onboarding_skipped_reason": OnboardingSkippedReason.DEVICE_LOGIN},
                False,
            ),
            ("skipped_onboarding_in_the_app", {"onboarding_skipped_reason": OnboardingSkippedReason.LATER}, False),
            ("moved_to_another_organization", {"current_organization_id": uuid4()}, False),
            ("signup_organization_unknown", {"signup_organization_id": None, "current_organization_id": None}, False),
        ]
    )
    def test_is_setup_step_candidate(self, _name: str, overrides: dict[str, Any], expected: bool) -> None:
        values: dict[str, Any] = {
            "connects_posthog_mcp": True,
            "redirects_to_web": True,
            "impersonated": False,
            "client_id": CLIENT_ID,
            "pending_connection_client_id": CLIENT_ID,
            "onboarding_skipped_reason": OnboardingSkippedReason.CONNECTOR,
            "signup_organization_id": SIGNUP_ORGANIZATION_ID,
            "current_organization_id": SIGNUP_ORGANIZATION_ID,
            "date_joined": NOW - timedelta(minutes=5),
            "now": NOW,
            **overrides,
        }
        self.assertEqual(is_setup_step_candidate(**values), expected)

    @parameterized.expand(
        [
            ("web_callback", "https://app.example.com/oauth/callback", True),
            ("loopback_cli", "http://localhost:33418/callback", False),
            ("loopback_ip", "http://127.0.0.1:33418/callback", False),
            ("loopback_over_https", "https://localhost/callback", False),
            ("custom_app_scheme", "exampleapp://oauth/callback", False),
            ("missing", None, False),
        ]
    )
    def test_redirects_to_web(self, _name: str, redirect_uri: str | None, expected: bool) -> None:
        self.assertEqual(redirects_to_web(redirect_uri), expected)

    @parameterized.expand(
        [
            (
                "web_redirect_from_an_app_that_also_registers_its_own_scheme",
                "https://app.example.com/oauth/callback",
                ["https://app.example.com/oauth/callback", "exampleapp://oauth/callback"],
                SetupTabPlacement.NEW_TAB,
            ),
            (
                "proxied_app_that_registers_its_own_scheme",
                PROXY_CALLBACK,
                [PROXY_CALLBACK, "exampleapp://oauth/callback"],
                SetupTabPlacement.SAME_TAB,
            ),
            (
                "editor_page_that_passes_the_code_to_the_editor_scheme",
                "https://vscode.dev/redirect",
                ["https://vscode.dev/redirect", "http://127.0.0.1:33418"],
                SetupTabPlacement.SAME_TAB,
            ),
            (
                "proxied_app_with_web_and_loopback_callbacks",
                f"{PROXY_CALLBACK}app_a/",
                [PROXY_CALLBACK, "https://app.example.com/oauth/callback", "http://localhost:33418/callback"],
                SetupTabPlacement.NEW_TAB,
            ),
        ]
    )
    @override_settings(OAUTH_PROXY_CALLBACK_URLS=[PROXY_CALLBACK])
    def test_setup_tab_placement(
        self, _name: str, redirect_uri: str, registered_redirect_uris: list[str], expected: SetupTabPlacement
    ) -> None:
        self.assertEqual(setup_tab_placement(redirect_uri, registered_redirect_uris), expected)
