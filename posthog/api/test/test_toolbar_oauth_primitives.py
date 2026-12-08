import json
import base64
import hashlib
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import Client, SimpleTestCase, override_settings
from django.utils import timezone

import requests
from oauth2_provider.settings import oauth2_settings
from parameterized import parameterized

from posthog.api.oauth.toolbar_service import (
    CALLBACK_PATH,
    ToolbarOAuthError,
    ToolbarOAuthState,
    _post_to_token_endpoint,
    build_authorization_url,
    build_toolbar_oauth_state,
    get_or_create_toolbar_oauth_application,
    new_state_nonce,
    normalize_and_validate_app_url,
    toolbar_oauth_state_cache,
)
from posthog.models import Organization, Team, User
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthGrant, OAuthRefreshToken

TOOLBAR_RESOURCE_SCOPES = [scope for scope in settings.TOOLBAR_OAUTH_SCOPES if ":" in scope]
SCREENSHOT_FOR_EVENT_SCOPES = {"event_definition:read", "event_definition:write"}
PKCE_CODE_VERIFIER = "toolbar-test-code-verifier-" + "x" * 40
PKCE_CODE_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(PKCE_CODE_VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


class TestToolbarOAuthPrimitives(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.app_urls = ["https://example.com"]
        self.team.save()

    def _signed_state(self) -> str:
        oauth_app = get_or_create_toolbar_oauth_application(user=self.user)
        signed_state, _ = build_toolbar_oauth_state(
            ToolbarOAuthState(
                nonce=new_state_nonce(),
                user_id=self.user.id,
                team_id=self.team.id,
                app_url=self.team.app_urls[0],
            )
        )
        auth_url = build_authorization_url(
            application=oauth_app,
            state=signed_state,
            code_challenge="test_challenge_value",
        )
        return parse_qs(urlparse(auth_url).query)["state"][0]

    def test_callback_anonymous_user_returns_401(self):
        self.client.logout()
        response = self.client.get("/toolbar_oauth/callback?code=c&state=s")
        assert response.status_code == 401

    def test_oauth_application_is_scoped_per_organization(self):
        first_app = get_or_create_toolbar_oauth_application(user=self.user)

        other_org = Organization.objects.create(name="Another org")
        other_user = User.objects.create_user(
            email="toolbar-oauth-another-org@example.com",
            first_name="Other",
            password="password",
        )
        other_org.members.add(other_user)
        second_app = get_or_create_toolbar_oauth_application(user=other_user)

        assert first_app.id != second_app.id
        assert first_app.organization == self.organization
        assert second_app.organization == other_org

    def test_oauth_application_uses_site_url_redirect_uri(self):
        app = get_or_create_toolbar_oauth_application(user=self.user)
        assert app.redirect_uris == f"{settings.SITE_URL}{CALLBACK_PATH}"

    def test_get_or_create_raises_for_user_without_organization(self):
        orphan = User.objects.create_user(
            email="toolbar-oauth-no-org@example.com",
            first_name="Orphan",
            password="password",
        )
        with self.assertRaises(ToolbarOAuthError) as cm:
            get_or_create_toolbar_oauth_application(user=orphan)
        assert cm.exception.code == "no_organization"

    def test_get_or_create_without_signing_key_raises_server_error_naming_the_setting(self):
        with patch.object(oauth2_settings, "OIDC_RSA_PRIVATE_KEY", ""):
            with self.assertRaises(ToolbarOAuthError) as cm:
                get_or_create_toolbar_oauth_application(user=self.user)
        assert cm.exception.code == "server_error"
        assert cm.exception.status_code == 500
        assert "OIDC_RSA_PRIVATE_KEY" in cm.exception.detail

    def test_callback_with_invalid_state_returns_error(self):
        response = self.client.get("/toolbar_oauth/callback?code=test_code&state=invalid_state")
        assert response.status_code == 302
        assert response["Location"] == "/toolbar_oauth/error"

    def test_callback_with_error_returns_plain_text(self):
        response = self.client.get(
            "/toolbar_oauth/callback?error=access_denied&error_description=user+cancelled&state=test_state"
        )
        assert response.status_code == 400
        assert b"user cancelled" in response.content

    def test_callback_rejects_post_method(self):
        response = self.client.post("/toolbar_oauth/callback")
        assert response.status_code == 405

    def test_get_or_create_is_idempotent_within_org(self):
        first = get_or_create_toolbar_oauth_application(user=self.user)
        second = get_or_create_toolbar_oauth_application(user=self.user)
        assert first.pk == second.pk
        assert first.client_id == second.client_id


class TestToolbarOAuthStateCache(SimpleTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_mark_pending_then_claim_succeeds(self):
        nonce = "test-nonce-claim-ok"
        toolbar_oauth_state_cache.mark_pending(nonce)
        toolbar_oauth_state_cache.claim_or_raise(nonce)

    def test_claim_without_pending_raises_state_not_found(self):
        with self.assertRaises(ToolbarOAuthError) as cm:
            toolbar_oauth_state_cache.claim_or_raise("nonce-never-pending")
        assert cm.exception.code == "state_not_found"
        assert cm.exception.status_code == 400

    def test_claim_twice_raises_state_replay_on_second(self):
        nonce = "test-nonce-replay"
        toolbar_oauth_state_cache.mark_pending(nonce)
        toolbar_oauth_state_cache.claim_or_raise(nonce)
        with self.assertRaises(ToolbarOAuthError) as cm:
            toolbar_oauth_state_cache.claim_or_raise(nonce)
        assert cm.exception.code == "state_replay"
        assert cm.exception.status_code == 400

    def test_different_nonces_do_not_interfere(self):
        toolbar_oauth_state_cache.mark_pending("nonce-a")
        toolbar_oauth_state_cache.mark_pending("nonce-b")
        toolbar_oauth_state_cache.claim_or_raise("nonce-a")
        toolbar_oauth_state_cache.claim_or_raise("nonce-b")
        with self.assertRaises(ToolbarOAuthError) as cm:
            toolbar_oauth_state_cache.claim_or_raise("nonce-a")
        assert cm.exception.code == "state_replay"


class TestToolbarOAuthRefresh(APIBaseTest):
    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_refresh_success(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            "access_token": "pha_new",
            "refresh_token": "phr_new",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "openid",
        }

        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["access_token"] == "pha_new"
        assert data["refresh_token"] == "phr_new"
        assert data["expires_in"] == 3600

    @parameterized.expand(
        [
            ("missing_refresh_token", {"client_id": "test_client_id"}),
            ("missing_client_id", {"refresh_token": "phr_old"}),
            ("missing_both", {}),
        ]
    )
    def test_refresh_rejects_missing_fields(self, _name, body):
        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps(body),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_request"

    def test_refresh_rejects_invalid_json(self):
        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data="{not-json",
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_json"

    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_refresh_surfaces_token_error(self, mock_post):
        mock_post.return_value.status_code = 400
        mock_post.return_value.json.return_value = {
            "error": "invalid_grant",
            "error_description": "Refresh token expired",
        }

        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_expired", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_grant"

    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_refresh_handles_non_json_response(self, mock_post):
        mock_post.return_value.status_code = 502
        mock_post.return_value.content = b"not json"
        mock_post.return_value.json.side_effect = ValueError("No JSON")

        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        assert response.status_code == 502
        assert response.json()["code"] == "token_refresh_failed"

    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_refresh_rejects_missing_access_token_in_response(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            "token_type": "Bearer",
            "expires_in": 3600,
        }

        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        assert response.status_code == 502
        assert response.json()["code"] == "token_refresh_failed"

    def test_refresh_does_not_require_session_auth(self):
        self.client.logout()
        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        # Should get 400 (bad client_id) or similar, NOT 401/403
        assert response.status_code not in [401, 403]

    def test_refresh_rejects_get_method(self):
        response = self.client.get("/api/user/toolbar_oauth_refresh/")
        assert response.status_code == 405

    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_refresh_handles_network_failure(self, mock_post):
        mock_post.side_effect = requests.RequestException("connection refused")

        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        assert response.status_code == 500
        assert response.json()["code"] == "token_refresh_failed"

    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_refresh_rate_limits_after_30_requests(self, mock_post):
        from django.core.cache import cache

        cache.clear()

        mock_post.return_value.status_code = 400
        mock_post.return_value.json.return_value = {"error": "invalid_grant", "error_description": "bad token"}

        for _ in range(30):
            self.client.post(
                "/api/user/toolbar_oauth_refresh/",
                data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
                content_type="application/json",
            )

        response = self.client.post(
            "/api/user/toolbar_oauth_refresh/",
            data=json.dumps({"refresh_token": "phr_old", "client_id": "test_client_id"}),
            content_type="application/json",
        )
        assert response.status_code == 429


class TestTokenEndpointStatusRemapping(SimpleTestCase):
    @parameterized.expand(
        [
            ("401_becomes_400", 401, 400),
            ("403_becomes_400", 403, 400),
            ("400_passes_through", 400, 400),
            ("500_passes_through", 500, 500),
            ("502_passes_through", 502, 502),
        ]
    )
    @patch("posthog.api.oauth.toolbar_service.requests.post")
    def test_internal_oauth_status_remapping(self, _name, internal_status, expected_status, mock_post):
        mock_post.return_value.status_code = internal_status
        mock_post.return_value.content = b'{"error": "test_error", "error_description": "test"}'
        mock_post.return_value.json.return_value = {"error": "test_error", "error_description": "test"}

        with self.assertRaises(ToolbarOAuthError) as cm:
            _post_to_token_endpoint({"grant_type": "refresh_token"}, error_code="token_refresh_failed")
        assert cm.exception.status_code == expected_status


class ToolbarOAuthAuthorizeMixin:
    # Mixin assumes the concrete TestCase subclass provides a Django test `client`.
    client: Any

    def _authorize(self, redirect_url: str = "https://example.com/page", code_challenge: str = "test_challenge_value"):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": redirect_url, "code_challenge": code_challenge},
        )
        assert response.status_code == 200, response.content
        return self.client.post("/toolbar_oauth/authorize/", {"nonce": response.context["nonce"]}, format="multipart")

    def _authorize_and_get_state(self, redirect_url: str = "https://example.com/page") -> str:
        response = self._authorize(redirect_url)
        assert response.status_code == 200, response.content

        auth_url = response.context["continue_url"]
        qs = parse_qs(urlparse(auth_url).query)
        return qs["state"][0]


class TestToolbarOAuthCallbackExchange(ToolbarOAuthAuthorizeMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.app_urls = ["https://example.com"]
        self.team.save()

    def test_callback_redirects_with_code_in_redirect_flow(self):
        state = self._authorize_and_get_state()
        response = self.client.get(f"/toolbar_oauth/callback?code=auth_code_123&state={state}")

        assert response.status_code == 302
        redirect_url = response["Location"]
        assert redirect_url.startswith("https://example.com/page#")
        assert "__posthog_toolbar=code:auth_code_123" in redirect_url
        assert "client_id:" in redirect_url
        assert redirect_url.endswith(f",team_id:{self.team.id},project_id:{self.team.project_id}")

    def test_callback_preserves_original_url_fragment(self):
        state = self._authorize_and_get_state(redirect_url="https://example.com/page#section1")
        response = self.client.get(f"/toolbar_oauth/callback?code=auth_code_123&state={state}")

        assert response.status_code == 302
        redirect_url = response["Location"]
        assert "#section1&__posthog_toolbar=code:auth_code_123" in redirect_url

    def test_callback_strips_posthog_hash_from_redirect(self):
        posthog_hash = "%7B%22action%22%3A%22ph_authorize%22%2C%22token%22%3A%22phc_test%22%7D"
        state = self._authorize_and_get_state(redirect_url=f"https://example.com/page#__posthog={posthog_hash}")
        response = self.client.get(f"/toolbar_oauth/callback?code=auth_code_123&state={state}")

        assert response.status_code == 302
        redirect_url = response["Location"]
        assert "__posthog=" not in redirect_url.split("__posthog_toolbar")[0]
        assert "__posthog_toolbar=code:auth_code_123" in redirect_url

    def test_callback_strips_posthog_toolbar_hash_from_redirect(self):
        state = self._authorize_and_get_state(
            redirect_url="https://example.com/page#__posthog_toolbar=code:old,client_id:old"
        )
        response = self.client.get(f"/toolbar_oauth/callback?code=auth_code_123&state={state}")

        assert response.status_code == 302
        redirect_url = response["Location"]
        assert "code:old" not in redirect_url
        assert "__posthog_toolbar=code:auth_code_123" in redirect_url

    def test_callback_with_invalid_state_returns_error(self):
        response = self.client.get("/toolbar_oauth/callback?code=test_code&state=invalid_state")
        assert response.status_code == 302
        assert response["Location"] == "/toolbar_oauth/error"

    def test_callback_with_error_returns_plain_text(self):
        response = self.client.get("/toolbar_oauth/callback?error=access_denied&error_description=user+cancelled")

        assert response.status_code == 400
        assert b"user cancelled" in response.content

    def test_callback_state_validation_error_returns_http_error(self):
        state = self._authorize_and_get_state()
        tampered_state = f"{state[:-1]}x"
        response = self.client.get(f"/toolbar_oauth/callback?code=auth_code&state={tampered_state}")

        assert response.status_code == 302
        assert response["Location"] == "/toolbar_oauth/error"

    def test_callback_escapes_html_in_error_description(self):
        xss_payload = "</script><script>alert(document.cookie)</script>"
        response = self.client.get(f"/toolbar_oauth/callback?error=test&error_description={xss_payload}")
        assert response.status_code == 400
        # django.utils.html.escape converts < and > to &lt; / &gt;
        assert b"<script>alert" not in response.content
        assert b"&lt;script&gt;" in response.content

    def test_authorize_requires_code_challenge(self):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": "https://example.com/page"},
        )
        assert response.status_code == 400

    def test_authorize_asks_for_confirmation_before_starting_the_flow(self):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": "https://example.com/page", "code_challenge": "test_challenge"},
        )
        assert response.status_code == 200
        assert "Location" not in response
        assert "/oauth/authorize" not in response.content.decode()

    @parameterized.expand(
        [
            ("wrong_nonce",),
            ("replayed_nonce",),
            ("project_switched",),
            ("expired",),
        ]
    )
    def test_authorize_confirm_needs_a_live_nonce_for_the_same_project(self, case):
        with time_machine.travel("2026-01-01T00:00:00Z", tick=False) as traveller:
            response = self.client.get(
                "/toolbar_oauth/authorize/",
                {"redirect": "https://example.com/page", "code_challenge": "test_challenge"},
            )
            nonce = response.context["nonce"]
            if case == "wrong_nonce":
                nonce = "not-the-nonce"
            elif case == "replayed_nonce":
                self.client.post("/toolbar_oauth/authorize/", {"nonce": nonce}, format="multipart")
            elif case == "project_switched":
                other_team = Team.objects.create(organization=self.organization, app_urls=["https://example.com"])
                self.user.current_team = other_team
                self.user.save(update_fields=["current_team"])
            else:
                traveller.shift(timedelta(minutes=11))
            response = self.client.post("/toolbar_oauth/authorize/", {"nonce": nonce}, format="multipart")
        assert response.status_code == 302
        assert response["Location"] == "/toolbar_oauth/error"

    def test_authorize_wrong_nonce_keeps_the_pending_confirmation(self):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": "https://example.com/page", "code_challenge": "test_challenge"},
        )
        nonce = response.context["nonce"]
        self.client.post("/toolbar_oauth/authorize/", {"nonce": "not-the-nonce"}, format="multipart")
        response = self.client.post("/toolbar_oauth/authorize/", {"nonce": nonce}, format="multipart")
        assert response.status_code == 200
        assert "/oauth/authorize" in response.context["continue_url"]

    def test_authorize_post_requires_csrf_token(self):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": "https://example.com/page", "code_challenge": "test_challenge"},
        )
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        response = client.post("/toolbar_oauth/authorize/", {"nonce": response.context["nonce"]})
        assert response.status_code == 403

    def test_authorize_rejects_other_methods(self):
        response = self.client.put("/toolbar_oauth/authorize/")
        assert response.status_code == 405

    def test_authorize_rejects_disallowed_redirect(self):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": "https://evil.com/page", "code_challenge": "test_challenge"},
        )
        assert response.status_code == 302
        assert response["Location"] == "/toolbar_oauth/error"

    def test_authorize_does_not_set_session_marker(self):
        self._authorize_and_get_state()
        assert self.client.session.get("toolbar_oauth_redirect_flow") is None

    def test_authorize_multiple_calls_produce_unique_states(self):
        state_a = self._authorize_and_get_state()
        state_b = self._authorize_and_get_state()
        assert state_a != state_b

    def test_authorize_preserves_redirect_url_with_query_params(self):
        redirect = "https://example.com/page?sort=date&page=2"
        state = self._authorize_and_get_state(redirect_url=redirect)
        response = self.client.get(f"/toolbar_oauth/callback?code=abc&state={state}")
        assert response.status_code == 302
        assert response["Location"].startswith("https://example.com/page?sort=date&page=2#")

    def test_callback_missing_code_returns_400(self):
        state = self._authorize_and_get_state()
        response = self.client.get(f"/toolbar_oauth/callback?state={state}")
        assert response.status_code == 400

    def test_callback_missing_state_returns_400(self):
        response = self.client.get("/toolbar_oauth/callback?code=abc")
        assert response.status_code == 400

    def test_callback_missing_both_returns_400(self):
        response = self.client.get("/toolbar_oauth/callback")
        assert response.status_code == 400

    def test_callback_user_without_team_returns_400(self):
        # Authorize first (user has a team), then simulate the team becoming unavailable
        # User.team has a fallback lookup so we must mock at the class level to simulate
        # a user with no resolvable team at callback time
        state = self._authorize_and_get_state()
        with patch("posthog.models.user.User.team", new_callable=property, fget=lambda self: None):
            response = self.client.get(f"/toolbar_oauth/callback?code=abc&state={state}")
        assert response.status_code == 400

    def test_callback_does_not_embed_redirect_uri_or_token_endpoint(self):
        state = self._authorize_and_get_state()
        response = self.client.get(f"/toolbar_oauth/callback?code=abc&state={state}")
        assert response.status_code == 302
        from urllib.parse import unquote

        location = unquote(response["Location"])
        assert "redirect_uri:" not in location
        assert "token_endpoint:" not in location

    def test_callback_state_of_another_user_returns_error_and_revokes_the_code(self):
        state = self._authorize_and_get_state()
        assert self.client.get(f"/toolbar_oauth/callback?code=owner_code&state={state}").status_code == 302
        other_user = User.objects.create_user(
            email="other-callback@example.com",
            first_name="Other",
            password="password",
            current_organization=self.organization,
            current_team=self.team,
        )
        self.organization.members.add(other_user)
        self.client.force_login(other_user)
        OAuthGrant.objects.create(
            user=other_user,
            application=get_or_create_toolbar_oauth_application(user=other_user),
            code="injected_code",
            expires=timezone.now() + timedelta(minutes=5),
            redirect_uri=f"{settings.SITE_URL}{CALLBACK_PATH}",
            scope="openid",
            code_challenge="test_challenge_value",
            code_challenge_method=OAuthGrant.CODE_CHALLENGE_S256,
        )

        response = self.client.get(f"/toolbar_oauth/callback?code=injected_code&state={state}")

        assert response.status_code >= 400
        assert not OAuthGrant.objects.filter(code="injected_code").exists()

    def test_callback_state_team_mismatch_returns_error(self):
        state = self._authorize_and_get_state()
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        self.user.current_team = other_team
        self.user.save(update_fields=["current_team"])
        response = self.client.get(f"/toolbar_oauth/callback?code=abc&state={state}")
        assert response.status_code >= 400

    def _create_toolbar_grant(self, code: str) -> None:
        OAuthGrant.objects.create(
            user=self.user,
            application=get_or_create_toolbar_oauth_application(user=self.user),
            code=code,
            expires=timezone.now() + timedelta(minutes=5),
            redirect_uri=f"{settings.SITE_URL}{CALLBACK_PATH}",
            scope="openid",
            code_challenge="test_challenge_value",
            code_challenge_method=OAuthGrant.CODE_CHALLENGE_S256,
        )

    def test_callback_state_replay_returns_error_and_keeps_only_the_handed_off_code(self):
        state = self._authorize_and_get_state()
        self._create_toolbar_grant("handed_off_code")
        self._create_toolbar_grant("never_handed_off_code")
        first = self.client.get(f"/toolbar_oauth/callback?code=handed_off_code&state={state}")
        assert first.status_code == 302

        for code in ["handed_off_code", "never_handed_off_code"]:
            replay = self.client.get(f"/toolbar_oauth/callback?code={code}&state={state}")
            assert replay.status_code == 302
            assert replay["Location"] == "/toolbar_oauth/error"

        assert OAuthGrant.objects.filter(code="handed_off_code").exists()
        assert not OAuthGrant.objects.filter(code="never_handed_off_code").exists()

    @override_settings(TOOLBAR_OAUTH_STATE_TTL_SECONDS=0)
    def test_callback_expired_state_shows_the_error_away_from_the_code_and_revokes_it(self):
        state = self._authorize_and_get_state()
        self._create_toolbar_grant("unredeemed_code")

        response = self.client.get(f"/toolbar_oauth/callback?code=unredeemed_code&state={state}", follow=True)

        assert response.redirect_chain == [("/toolbar_oauth/error", 302)]
        assert response.status_code == 400
        assert response.context["posthog_app_context"]["toolbar_oauth_error"] == {
            "title": "This toolbar sign-in expired",
            "message": "Open the toolbar from your site again to start a new sign-in.",
            "detail": None,
            "links_to_authorized_urls": False,
        }
        assert not OAuthGrant.objects.filter(code="unredeemed_code").exists()

    def test_error_page_without_a_refused_request_leaves_the_error_to_the_app(self):
        response = self.client.get("/toolbar_oauth/error")

        assert response.status_code == 200
        assert "toolbar_oauth_error" not in response.context["posthog_app_context"]

    def test_callback_app_url_root_domain(self):
        self.team.app_urls = ["https://example.com"]
        self.team.save()
        state = self._authorize_and_get_state(redirect_url="https://example.com")
        response = self.client.get(f"/toolbar_oauth/callback?code=abc&state={state}")
        assert response.status_code == 302
        assert response["Location"].startswith("https://example.com#__posthog_toolbar=")

    def test_callback_strips_both_posthog_and_toolbar_hash(self):
        posthog_hash = "%7B%22action%22%3A%22ph_authorize%22%7D"
        redirect_url = f"https://example.com/page#__posthog={posthog_hash}&__posthog_toolbar=code:old,client_id:old"
        state = self._authorize_and_get_state(redirect_url=redirect_url)
        response = self.client.get(f"/toolbar_oauth/callback?code=auth_code_123&state={state}")

        assert response.status_code == 302
        location = response["Location"]
        assert "__posthog=" not in location.split("__posthog_toolbar")[0]
        assert "code:old" not in location
        assert "__posthog_toolbar=code:auth_code_123" in location

    def test_callback_preserves_spa_hash_route(self):
        # SPA hash routes (fragment starts with `/`) must use `?` as the
        # separator so hash routers split route from auth params instead of
        # treating the whole substring as one path and 404ing.
        state = self._authorize_and_get_state(redirect_url="https://example.com/#/dashboard/settings")
        response = self.client.get(f"/toolbar_oauth/callback?code=abc&state={state}")

        assert response.status_code == 302
        location = response["Location"]
        assert "/dashboard/settings?__posthog_toolbar=code:abc" in location
        assert "/dashboard/settings&__posthog_toolbar" not in location

    def test_callback_preserves_fragment_params_after_stripping_toolbar(self):
        state = self._authorize_and_get_state(
            redirect_url="https://example.com/page#section1&__posthog_toolbar=code:old,client_id:old&other=value"
        )
        response = self.client.get(f"/toolbar_oauth/callback?code=new_code&state={state}")

        assert response.status_code == 302
        location = response["Location"]
        assert "code:old" not in location
        assert "section1" in location
        assert "other=value" in location
        assert "__posthog_toolbar=code:new_code" in location


class TestToolbarOAuthScopeCeiling(ToolbarOAuthAuthorizeMixin, APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.app_urls = ["https://example.com"]
        self.team.save()

    def _create_app_without_ceiling(
        self, scopes: list[str], optional_scopes: list[str], is_first_party: bool = True
    ) -> OAuthApplication:
        return OAuthApplication.objects.create(
            name=settings.TOOLBAR_OAUTH_APPLICATION_NAME,
            user=self.user,
            organization=self.organization,
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=f"{settings.SITE_URL}{CALLBACK_PATH}",
            algorithm="RS256",
            is_first_party=is_first_party,
            scopes=scopes,
            optional_scopes=optional_scopes,
        )

    def _create_token_pair(self, application: OAuthApplication, scope: str) -> OAuthRefreshToken:
        access_token = OAuthAccessToken.objects.create(
            application=application,
            user=self.user,
            token="pha_toolbar_ceiling_access",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
            scoped_teams=[self.team.id],
        )
        return OAuthRefreshToken.objects.create(
            application=application,
            user=self.user,
            token="phr_toolbar_ceiling_refresh",
            access_token=access_token,
            scoped_teams=[self.team.id],
        )

    def _post_token(self, body: dict[str, str]):
        return self.client.post("/oauth/token/", data=urlencode(body), content_type="application/x-www-form-urlencoded")

    def _refresh(self, application: OAuthApplication, refresh_token: OAuthRefreshToken):
        return self._post_token(
            {"grant_type": "refresh_token", "client_id": application.client_id, "refresh_token": refresh_token.token}
        )

    def _refresh_through_toolbar(self, application: OAuthApplication, refresh_token: OAuthRefreshToken):
        def post_to_test_client(url: str, data: dict[str, str], timeout: int) -> requests.Response:
            django_response = self._post_token(data)
            response = requests.Response()
            response.status_code = django_response.status_code
            response._content = django_response.content
            return response

        with patch("posthog.api.oauth.toolbar_service.requests.post", side_effect=post_to_test_client):
            return self.client.post(
                "/api/user/toolbar_oauth_refresh/",
                data=json.dumps({"refresh_token": refresh_token.token, "client_id": application.client_id}),
                content_type="application/json",
            )

    @parameterized.expand(
        [
            ("new_app", None, []),
            ("reused_app_without_ceiling", [], []),
            ("reused_app_with_stale_ceiling", ["user:read", "user:write"], ["feature_flag:write"]),
        ]
    )
    def test_application_gets_the_toolbar_scope_ceiling(self, _name, existing_scopes, existing_optional_scopes):
        if existing_scopes is not None:
            existing = self._create_app_without_ceiling(existing_scopes, existing_optional_scopes)

        app = get_or_create_toolbar_oauth_application(user=self.user)

        app.refresh_from_db()
        if existing_scopes is not None:
            assert app.pk == existing.pk
        assert app.scopes == TOOLBAR_RESOURCE_SCOPES
        assert SCREENSHOT_FOR_EVENT_SCOPES <= set(app.scopes)
        assert app.optional_scopes == []

    @parameterized.expand(
        [
            ("toolbar_scopes", None),
            ("wildcard", "*"),
        ]
    )
    def test_authorization_code_flow_grants_only_toolbar_scopes(self, _name, scope_override):
        response = self._authorize(code_challenge=PKCE_CODE_CHALLENGE)
        assert response.status_code == 200, response.content

        authorize_url = urlparse(response.context["continue_url"])
        authorize_params = {key: values[0] for key, values in parse_qs(authorize_url.query).items()}
        if scope_override is not None:
            authorize_params["scope"] = scope_override
        response = self.client.get(authorize_url.path, authorize_params)
        assert response.status_code == 302, response.content

        code = parse_qs(urlparse(response["Location"]).query)["code"][0]
        response = self._post_token(
            {
                "grant_type": "authorization_code",
                "client_id": authorize_params["client_id"],
                "code": code,
                "redirect_uri": authorize_params["redirect_uri"],
                "code_verifier": PKCE_CODE_VERIFIER,
            }
        )
        assert response.status_code == 200, response.content

        granted_scopes = set(response.json()["scope"].split())
        assert granted_scopes <= set(settings.TOOLBAR_OAUTH_SCOPES)
        assert granted_scopes - {"openid"} == set(TOOLBAR_RESOURCE_SCOPES)
        assert SCREENSHOT_FOR_EVENT_SCOPES <= granted_scopes

    def test_refresh_narrows_a_toolbar_token_minted_before_the_ceiling(self):
        app = self._create_app_without_ceiling([], [])
        refresh_token = self._create_token_pair(app, "openid user:read user:write")

        get_or_create_toolbar_oauth_application(user=self.user)
        response = self._refresh(app, refresh_token)

        assert response.status_code == 200, response.content
        assert set(response.json()["scope"].split()) == {"openid", "user:read"}

    @parameterized.expand(
        [
            ("app_without_ceiling", []),
            ("app_with_ceiling_already_set", TOOLBAR_RESOURCE_SCOPES),
        ]
    )
    def test_wildcard_token_cannot_refresh_after_the_ceiling_is_synced(self, _name, existing_scopes):
        app = self._create_app_without_ceiling(existing_scopes, [])
        refresh_token = self._create_token_pair(app, "*")

        get_or_create_toolbar_oauth_application(user=self.user)
        response = self._refresh(app, refresh_token)

        assert response.status_code == 400, response.content
        assert response.json()["error"] == "invalid_grant"
        assert not OAuthAccessToken.objects.filter(token="pha_toolbar_ceiling_access").exists()

    @parameterized.expand(
        [
            (
                f"{case}_{entry}",
                token_scope,
                is_first_party,
                expected_app_scopes,
                expected_status,
                expected_scopes,
                entry,
            )
            for case, token_scope, is_first_party, expected_app_scopes, expected_status, expected_scopes in [
                ("wildcard_token_is_revoked", "*", True, TOOLBAR_RESOURCE_SCOPES, 400, None),
                (
                    "over_scoped_token_is_narrowed",
                    "openid user:read user:write",
                    True,
                    TOOLBAR_RESOURCE_SCOPES,
                    200,
                    {"openid", "user:read"},
                ),
                (
                    "look_alike_app_keeps_its_scopes",
                    "openid user:read user:write",
                    False,
                    [],
                    200,
                    {"openid", "user:read", "user:write"},
                ),
            ]
            for entry in ("toolbar_endpoint", "token_endpoint")
        ]
    )
    def test_refresh_applies_the_toolbar_ceiling_without_a_launch(
        self, _name, token_scope, is_first_party, expected_app_scopes, expected_status, expected_scopes, entry
    ):
        app = self._create_app_without_ceiling([], [], is_first_party=is_first_party)
        refresh_token = self._create_token_pair(app, token_scope)

        if entry == "toolbar_endpoint":
            response = self._refresh_through_toolbar(app, refresh_token)
        else:
            response = self._refresh(app, refresh_token)

        app.refresh_from_db()
        assert app.scopes == expected_app_scopes
        assert response.status_code == expected_status, response.content
        if expected_scopes is None:
            assert not OAuthAccessToken.objects.filter(application=app, scope="*").exists()
        else:
            refreshed = OAuthAccessToken.objects.get(token=response.json()["access_token"])
            assert set(refreshed.scope.split()) == expected_scopes

    def test_wildcard_grant_cannot_be_exchanged_after_the_ceiling_is_synced(self):
        app = self._create_app_without_ceiling([], [])
        redirect_uri = f"{settings.SITE_URL}{CALLBACK_PATH}"
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="toolbar_wildcard_code",
            code_challenge=PKCE_CODE_CHALLENGE,
            code_challenge_method="S256",
            redirect_uri=redirect_uri,
            scope="*",
            scoped_teams=[self.team.id],
            expires=timezone.now() + timedelta(minutes=5),
        )

        get_or_create_toolbar_oauth_application(user=self.user)
        response = self._post_token(
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "code": grant.code,
                "redirect_uri": redirect_uri,
                "code_verifier": PKCE_CODE_VERIFIER,
            }
        )

        assert response.status_code == 400, response.content
        assert response.json()["error"] == "invalid_grant"


class TestNormalizeAndValidateAppUrl(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.app_urls = ["https://example.com"]
        self.team.save()

    @parameterized.expand(
        [
            (
                "strips __posthog param",
                "https://example.com/page#__posthog=%7B%7D",
                "https://example.com/page",
            ),
            (
                "strips __posthog_toolbar param",
                "https://example.com/page#__posthog_toolbar=code:old,client_id:old",
                "https://example.com/page",
            ),
            (
                "strips both params",
                "https://example.com/page#__posthog=%7B%7D&__posthog_toolbar=code:old,client_id:old",
                "https://example.com/page",
            ),
            (
                "strips both params reversed order",
                "https://example.com/page#__posthog_toolbar=code:old,client_id:old&__posthog=%7B%7D",
                "https://example.com/page",
            ),
            (
                "preserves SPA hash route",
                "https://example.com/#/login&__posthog_toolbar=code:old,client_id:old",
                "https://example.com/#/login",
            ),
            (
                "preserves other fragment params",
                "https://example.com/page#section1&__posthog_toolbar=code:old,client_id:old&other=value",
                "https://example.com/page#section1&other=value",
            ),
            (
                "preserves fragment with only non-posthog params",
                "https://example.com/page#section1&__posthog=%7B%7D&tab=2",
                "https://example.com/page#section1&tab=2",
            ),
        ]
    )
    def test_stripping(self, _name, app_url, expected):
        assert normalize_and_validate_app_url(self.team, app_url) == expected

    @parameterized.expand(
        [
            ("no fragment", "https://example.com/page"),
            ("plain fragment", "https://example.com/page#section1"),
            ("spa route fragment", "https://example.com/#/dashboard"),
            ("fragment with unrelated params", "https://example.com/page#tab=2&view=grid"),
            ("url with query string and fragment", "https://example.com/page?q=search#section1"),
        ]
    )
    def test_passthrough(self, _name, app_url):
        assert normalize_and_validate_app_url(self.team, app_url) == app_url

    def test_rejects_disallowed_domain(self):
        with self.assertRaises(ToolbarOAuthError) as cm:
            normalize_and_validate_app_url(self.team, "https://evil.com/page")
        assert cm.exception.code == "forbidden_app_url"

    def test_rejects_non_https_for_non_loopback(self):
        with self.assertRaises(ToolbarOAuthError) as cm:
            normalize_and_validate_app_url(self.team, "http://example.com/page")
        assert cm.exception.code == "invalid_app_url"

    def test_rejects_missing_scheme(self):
        with self.assertRaises(ToolbarOAuthError) as cm:
            normalize_and_validate_app_url(self.team, "example.com/page")
        assert cm.exception.code == "invalid_app_url"

    @parameterized.expand(
        [
            ("unterminated_ipv6_literal", "https://[::1"),
            ("nfkc_unstable_host", "https://exa℀mple.com/"),
        ]
    )
    def test_rejects_unparseable_app_url(self, _name, app_url):
        with self.assertRaises(ToolbarOAuthError) as cm:
            normalize_and_validate_app_url(self.team, app_url)
        assert cm.exception.code == "invalid_app_url"
        assert cm.exception.status_code == 400

    @parameterized.expand(
        [
            # urlparse sees hostname='example.com' (the allowed domain), but a browser
            # following the redirect treats `\` as a path separator and routes to
            # attacker.example, leaking the toolbar OAuth code.
            ("raw_backslash", "https://attacker.example\\@example.com/page"),
            ("percent_encoded_backslash", "https://attacker.example%5C@example.com/page"),
            # Percent-encoded authority terminators: decoded, the authority ends before
            # the `@`, so the browser lands on attacker.example with the OAuth code.
            ("percent_encoded_slash", "https://example.com%2F@attacker.example/page"),
            ("percent_encoded_question_mark", "https://example.com%3F@attacker.example/page"),
            ("percent_encoded_hash", "https://example.com%23@attacker.example/page"),
        ]
    )
    def test_rejects_ambiguous_authority(self, _name, app_url):
        with self.assertRaises(ToolbarOAuthError) as cm:
            normalize_and_validate_app_url(self.team, app_url)
        assert cm.exception.code == "forbidden_app_url"

    def test_strips_userinfo_from_returned_app_url(self):
        assert (
            normalize_and_validate_app_url(self.team, "https://someone@example.com/page") == "https://example.com/page"
        )
