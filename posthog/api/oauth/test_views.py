import os
import json
import time
import base64
import hashlib
import importlib
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Optional, cast
from urllib.parse import parse_qs, quote, urlencode, urlparse, urlunparse
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest, FuzzyInt
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from oauth2_provider.utils import jwk_from_pem
from parameterized import parameterized
from redis.exceptions import RedisError
from rest_framework import status

from posthog.api.oauth import OAuthAuthorizationSerializer
from posthog.api.oauth.cimd import CIMD_SUPPORTED_AUTH_METHODS, refresh_cimd_metadata_task
from posthog.api.oauth.client_assertion import CLIENT_ASSERTION_TYPE_JWT_BEARER
from posthog.api.oauth.metadata import authorization_server_metadata, openid_provider_metadata
from posthog.api.oauth.views import OAuthTokenView, OAuthValidator, _token_error_code
from posthog.constants import AvailableFeature
from posthog.helpers.oauth_pending_connection import (
    PENDING_OAUTH_CONNECTION_COOKIE,
    PENDING_OAUTH_CONNECTION_MAX_AGE_SECONDS,
    PendingOAuthConnection,
)
from posthog.llm.wizard_blocklist import WIZARD_BLOCKED_DETAIL
from posthog.models.oauth import (
    OAuthAccessToken,
    OAuthApplication,
    OAuthApplicationAccessLevel,
    OAuthGrant,
    OAuthRefreshToken,
    revoke_application_sessions,
    revoke_oauth_session,
)
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.team.team import Team
from posthog.models.user import OnboardingSkippedReason, User
from posthog.scopes.ceilings import MIN_SCOPES_BEFORE_TRUNCATION
from posthog.scopes.exposure import ALL_SCOPES, UNPRIVILEGED_SCOPES
from posthog.scopes.oauth import ALWAYS_ALLOWED_SCOPES, EMA_ISSUER_MANAGE_SCOPE
from posthog.settings.utils import generate_rsa_private_key_pem
from posthog.utils import absolute_uri

from products.access_control.backend.models.access_control import AccessControl
from products.security.backend.facade.enums import Surface as SecuritySurface

# A cut-off `scope` parameter only reads as truncated once enough real scopes come through
# before the fragment, so a fixture standing in for one has to be that long.
TRUNCATED_SCOPE_REQUEST = " ".join([*sorted(ALL_SCOPES)[:MIN_SCOPES_BEFORE_TRUNCATION], "can"])


def jwks_entry_to_public_key(key_data: dict):
    # Rebuild an RSA public key from a JWKS entry's modulus (n) and exponent (e).
    public_numbers = rsa.RSAPublicNumbers(
        e=int.from_bytes(base64.urlsafe_b64decode(key_data["e"] + "=="), "big"),
        n=int.from_bytes(base64.urlsafe_b64decode(key_data["n"] + "=="), "big"),
    )
    return public_numbers.public_key()


def public_pem(public_key) -> str:
    return public_key.public_bytes(
        encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("utf-8")


def private_pem_to_public_pem(private_key_pem: str) -> str:
    private_key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    return public_pem(private_key.public_key())


MCP_RESOURCE_PARAM = "&resource=https%3A%2F%2Fmcp.posthog.com%2Fmcp"


class TestOAuthAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        # Celery runs the stale-cache CIMD refresh inline, and it would fetch the partner URL over the network.
        self.enterContext(patch.object(refresh_cimd_metadata_task, "delay"))

        self.confidential_application = OAuthApplication.objects.create(
            name="Test Confidential App",
            client_id="test_confidential_client_id",
            client_secret="test_confidential_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )

        self.public_application = OAuthApplication.objects.create(
            name="Test Public App",
            client_id="test_public_client_id",
            client_secret="test_public_client_secret",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )

        self.code_verifier = "test_challenge"

        self.client.force_login(self.user)

    @property
    def code_challenge(self) -> str:
        """
        Given a PKCE code_verifier, return the URL-safe base64-encoded
        SHA256 digest (the code_challenge), without padding.

        This is the job of a oauth2 client library, but we use it in the tests to generate the code_challenge
        """
        digest = hashlib.sha256(self.code_verifier.encode("utf-8")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).decode("utf-8").replace("=", "")
        return code_challenge

    @property
    def base_authorization_url(self) -> str:
        return f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

    @property
    def base_authorization_post_body(self) -> dict:
        return {
            "client_id": "test_confidential_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

    @property
    def base_token_body(self) -> dict:
        return {
            "grant_type": "authorization_code",
            "client_id": "test_confidential_client_id",
            "client_secret": "test_confidential_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

    @property
    def private_key(self) -> str:
        return str(settings.OAUTH2_PROVIDER["OIDC_RSA_PRIVATE_KEY"])

    @property
    def public_key(self) -> str:
        private_key_pem = self.private_key

        private_key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)

        public_key = private_key.public_key()

        public_key_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
        )

        return public_key_pem.decode("utf-8")

    def post(self, url: str, body: dict, headers: dict | None = None):
        return self.client.post(
            url, data=urlencode(body), content_type="application/x-www-form-urlencoded", headers=headers
        )

    def replace_param_in_url(self, url: str, param: str, value: Optional[str] = None) -> str:
        """
        Return `url` with the query parameter `param` replaced by `value`.
        If `value` is None, the parameter is removed entirely.
        """
        parts = urlparse(url)
        qs = parse_qs(parts.query, keep_blank_values=True)

        if value is None:
            qs.pop(param, None)
        else:
            qs[param] = [value]

        new_query = urlencode(qs, doseq=True)
        return urlunparse(parts._replace(query=new_query))

    def get_basic_auth_header(self, client_id: str, client_secret: str) -> str:
        return f"Basic {base64.b64encode(f'{client_id}:{client_secret}'.encode()).decode()}"

    @parameterized.expand(
        [
            ("without_prompt", "", None),
            ("select_account_alone", "&prompt=select_account", None),
            ("select_account_with_consent", "&prompt=select_account+consent", "consent"),
        ]
    )
    def test_authorize_redirects_to_login_if_not_authenticated(self, _name, prompt_param, expected_prompt):
        self.client.logout()

        response = self.client.get(self.base_authorization_url + prompt_param)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn(f"/login?next=/oauth/authorize/", response["Location"])
        next_url = urlparse(parse_qs(urlparse(response["Location"]).query)["next"][0])
        next_params = parse_qs(next_url.query)
        self.assertEqual(next_params.pop("prompt", None), [expected_prompt] if expected_prompt else None)
        self.assertEqual(next_params, parse_qs(urlparse(self.base_authorization_url).query))

        cookie = response.cookies[PENDING_OAUTH_CONNECTION_COOKIE]
        self.assertEqual(cookie["max-age"], PENDING_OAUTH_CONNECTION_MAX_AGE_SECONDS)
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertFalse(cookie["httponly"])
        self.assertEqual(
            PendingOAuthConnection.from_cookie_value(cookie.value),
            PendingOAuthConnection(
                client_name="Test Confidential App",
                client_id="test_confidential_client_id",
                redirect_host="example.com",
            ),
        )

    @parameterized.expand(
        [
            ("unregistered_client_id", "no_such_client", None),
            (
                "unregistered_cimd_client_id",
                "https://client.example.com/.well-known/oauth-client",
                "client.example.com",
            ),
        ]
    )
    def test_authorize_login_redirect_cookie_for_unknown_client(self, _name, client_id, expected_client_name):
        self.client.logout()
        url = self.replace_param_in_url(self.base_authorization_url, "client_id", client_id)

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        cookie = response.cookies.get(PENDING_OAUTH_CONNECTION_COOKIE)
        if expected_client_name is None:
            self.assertIsNone(cookie)
            return
        assert cookie is not None
        connection = PendingOAuthConnection.from_cookie_value(cookie.value)
        assert connection is not None
        self.assertEqual(connection.client_name, expected_client_name)
        # The redirect_uri in the query is unverified without an application row.
        self.assertIsNone(connection.redirect_host)

    @parameterized.expand([("granted", True), ("denied", False)])
    def test_authorize_decision_clears_pending_connection_cookie(self, _name, allow):
        self.client.cookies[PENDING_OAUTH_CONNECTION_COOKIE] = "stale"

        response = self.client.post("/oauth/authorize/", {**self.base_authorization_post_body, "allow": allow})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.cookies[PENDING_OAUTH_CONNECTION_COOKIE]["max-age"], 0)

    @parameterized.expand(
        [
            ("stale_session_allows", "stale", True, status.HTTP_403_FORBIDDEN),
            ("step_up_session_allows", "step_up", True, status.HTTP_403_FORBIDDEN),
            ("stale_session_declines", "stale", False, status.HTTP_200_OK),
        ]
    )
    def test_consent_needs_a_recent_sign_in_only_to_allow(self, _name, session_state, allow, expected_status):
        if session_state == "step_up":
            session = self.client.session
            session[settings.SESSION_STEP_UP_REQUIRED_KEY] = True
            session.save()
        age = settings.SESSION_SENSITIVE_ACTIONS_AGE + 10 if session_state == "stale" else 0

        with time_machine.travel(timezone.now() + timedelta(seconds=age), tick=False):
            response = self.client.post(
                "/oauth/authorize/", {**self.base_authorization_post_body, "allow": allow}, format="json"
            )

        self.assertEqual(response.status_code, expected_status, response.json())
        if expected_status == status.HTTP_403_FORBIDDEN:
            self.assertEqual(response.json()["code"], "sensitive_action_required_reauth")
            self.assertFalse(OAuthGrant.objects.filter(application=self.confidential_application).exists())

    def test_authorize_successful_with_required_params(self):
        response = self.client.get(self.base_authorization_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("posthog.api.oauth.views.render_template")
    @patch("posthog.api.oauth.mcp_resource_scopes.mcp_advertised_scopes")
    def test_authorize_injects_mcp_scopes_when_resource_omits_scope(self, mock_scopes, mock_render):
        mock_scopes.return_value = ["openid", "notebook:read", "notebook:write", "query:read"]
        mock_render.return_value = HttpResponse(status=status.HTTP_200_OK)

        auth_url = f"{self.base_authorization_url}&resource=https%3A%2F%2Fmcp.posthog.com%2Fmcp"
        response = self.client.get(auth_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_render.assert_called_once()
        template_context = mock_render.call_args.kwargs["context"]
        self.assertEqual(
            template_context["oauth_mcp_consent"],
            {
                "is_mcp_resource": True,
                "scopes": ["openid", "notebook:read", "notebook:write", "query:read"],
            },
        )

    @parameterized.expand(
        [
            ("truncated", TRUNCATED_SCOPE_REQUEST, ["canvas:read", "insight:read", "notebook:read"], True),
            ("complete", "insight:read canvas:read", ["canvas:read", "insight:read"], False),
            ("short_request_with_a_fragment_tail", "insight:read can", ["insight:read"], False),
            (
                "every_resource_token_unknown",
                "...(full scope list)...",
                ["canvas:read", "insight:read", "notebook:read"],
                True,
            ),
            ("identity_scope_only", "openid", ["openid"], False),
        ]
    )
    @patch("posthog.api.oauth.views.render_template")
    def test_authorize_resolves_scopes_for_the_consent_screen(
        self, _name, requested_scope, expected_resource_scopes, expected_was_defaulted, mock_render
    ):
        mock_render.return_value = HttpResponse(status=status.HTTP_200_OK)
        self.confidential_application.scopes = ["insight:read", "canvas:read", "notebook:read"]
        self.confidential_application.save()

        response = self.client.get(f"{self.base_authorization_url}&scope={quote(requested_scope)}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        template_context = mock_render.call_args.kwargs["context"]
        self.assertEqual(
            template_context["oauth_scope_resolution"],
            {
                "scopes": sorted(set(expected_resource_scopes) | ALWAYS_ALLOWED_SCOPES)
                if expected_was_defaulted
                else expected_resource_scopes,
                "was_defaulted": expected_was_defaulted,
            },
        )

    def test_authorize_bootstraps_the_resolved_scopes_into_the_app_context(self):
        self.confidential_application.scopes = ["insight:read", "canvas:read"]
        self.confidential_application.save()

        response = self.client.get(f"{self.base_authorization_url}&scope={quote(TRUNCATED_SCOPE_REQUEST)}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The serialized bootstrap, not the view's own template context: `_build_template_context`
        # forwards only an allowlist of caller-provided keys, and a key it omits never reaches the
        # frontend.
        resolution = response.context["posthog_app_context"]["oauth_scope_resolution"]
        self.assertEqual(resolution["scopes"], sorted({"insight:read", "canvas:read"} | ALWAYS_ALLOWED_SCOPES))
        self.assertTrue(resolution["was_defaulted"])

    @parameterized.expand(
        [
            (
                "step_up_first_connection",
                True,
                "openid insight:write batch_export:write comment:write",
                ["batch_export:read", "insight:write", "openid"],
            ),
            (
                "no_step_up",
                False,
                "openid insight:write batch_export:write comment:write",
                ["batch_export:write", "comment:write", "insight:write", "openid"],
            ),
            ("step_up_nothing_in_default_set", True, "openid comment:write", ["comment:write", "openid"]),
        ]
    )
    def test_mcp_authorize_narrows_the_first_connection_of_a_step_up_app(
        self, _name, supports_step_up, requested, expected
    ):
        self.confidential_application.supports_step_up = supports_step_up
        self.confidential_application.save()

        response = self.client.get(
            f"{self.base_authorization_url}&scope={quote(requested)}&resource=https%3A%2F%2Fmcp.posthog.com%2Fmcp"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        resolution = response.context["posthog_app_context"]["oauth_scope_resolution"]
        self.assertEqual(sorted(resolution["scopes"]), expected)

    @parameterized.expand(
        [
            (
                "step_up",
                True,
                MCP_RESOURCE_PARAM,
                "comment:write insight:write openid",
                ["comment:write", "insight:write", "openid"],
                ["insight:write", "openid"],
                {"openid", "insight:write", "comment:write"},
            ),
            ("no_step_up", False, MCP_RESOURCE_PARAM, "comment:write", ["comment:write"], None, {"comment:write"}),
            ("step_up_outside_mcp", True, "", "comment:write", ["comment:write"], None, {"comment:write"}),
            # A tampered form still gets nothing outside the app's ceiling.
            (
                "step_up_tampered_form",
                True,
                MCP_RESOURCE_PARAM,
                "comment:write insight:write openid llm_gateway:read",
                ["comment:write", "insight:write", "openid"],
                ["insight:write", "openid"],
                {"openid", "insight:write", "comment:write"},
            ),
        ]
    )
    @time_machine.travel("2026-03-01 12:00:00", tick=False)
    def test_mcp_reauthorize_keeps_prior_scopes_and_preselects_the_prior_projects_for_a_step_up_app(
        self,
        _name,
        supports_step_up,
        resource_param,
        submitted_scope,
        expected_consent,
        expected_already_granted,
        expected_token_scopes,
    ):
        self.confidential_application.supports_step_up = supports_step_up
        self.confidential_application.save()
        expired_access_token = OAuthAccessToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token="pha_prior_grant",
            expires=timezone.now() - timedelta(hours=1),
            # `llm_gateway:read` sits outside the app's ceiling, as after the ceiling shrank.
            scope="openid insight:write llm_gateway:read",
            scoped_teams=[self.team.id],
        )
        OAuthRefreshToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token="prior_refresh_token",
            access_token=expired_access_token,
        )

        consent = self.client.get(f"{self.base_authorization_url}&scope={quote('comment:write')}{resource_param}")
        authorize = self.client.post(
            "/oauth/authorize/",
            {
                **self.base_authorization_post_body,
                "scope": submitted_scope,
                "access_level": OAuthApplicationAccessLevel.TEAM.value,
                "scoped_teams": [self.team.id],
            },
        )
        code = authorize.json()["redirect_to"].split("code=")[1].split("&")[0]
        token = self.post("/oauth/token/", {**self.base_token_body, "code": code}).json()

        resolution = consent.context["posthog_app_context"]["oauth_scope_resolution"]
        self.assertEqual(resolution["scopes"], expected_consent)
        self.assertEqual(resolution.get("already_granted_scopes"), expected_already_granted)
        self.assertEqual(
            resolution.get("earlier_access"),
            {"scoped_teams": [self.team.id], "scoped_organizations": []} if expected_already_granted else None,
        )
        self.assertEqual(set(token["scope"].split()), expected_token_scopes)

    @time_machine.travel("2026-03-01 12:00:00", tick=False)
    def test_mcp_reauthorize_counts_as_already_granted_only_the_scopes_granted_for_the_preselected_projects(self):
        self.confidential_application.supports_step_up = True
        self.confidential_application.save()
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        for token, scope, team, created in [
            ("pha_other_project_grant", "openid feature_flag:write", other_team, timezone.now() - timedelta(hours=2)),
            ("pha_newest_grant", "openid insight:write", self.team, timezone.now() - timedelta(hours=1)),
        ]:
            access_token = OAuthAccessToken.objects.create(
                application=self.confidential_application,
                user=self.user,
                token=token,
                expires=timezone.now() + timedelta(hours=1),
                scope=scope,
                scoped_teams=[team.id],
            )
            OAuthAccessToken.objects.filter(pk=access_token.pk).update(created=created)

        consent = self.client.get(f"{self.base_authorization_url}&scope={quote('comment:write')}{MCP_RESOURCE_PARAM}")

        resolution = consent.context["posthog_app_context"]["oauth_scope_resolution"]
        self.assertEqual(resolution["scopes"], ["comment:write", "feature_flag:write", "insight:write", "openid"])
        self.assertEqual(resolution["already_granted_scopes"], ["insight:write", "openid"])
        self.assertEqual(resolution["earlier_access"], {"scoped_teams": [self.team.id], "scoped_organizations": []})

    @patch("posthog.api.oauth.views.render_template")
    def test_authorize_omits_mcp_consent_for_untrusted_resource(self, mock_render):
        mock_render.return_value = HttpResponse(status=status.HTTP_200_OK)

        auth_url = f"{self.base_authorization_url}&resource=https%3A%2F%2Fevil.example.com%2Fmcp"
        response = self.client.get(auth_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        template_context = mock_render.call_args.kwargs["context"]
        self.assertNotIn("oauth_mcp_consent", template_context)

    def _new_connector_signup_consent_url(self, overrides: dict[str, Any]) -> str:
        case: dict[str, Any] = {
            "skipped_reason": OnboardingSkippedReason.CONNECTOR,
            "signup_organization_id": self.organization.id,
            "ingested_event": False,
            "resource": "https://mcp.posthog.com/mcp",
            "redirect_uri": "https://example.com/callback",
            "pending_connection_client_id": self.confidential_application.client_id,
            "member_connected_app_is_first_party": None,
            "member_holds_bare_access_token": False,
            **overrides,
        }
        self.user.onboarding_skipped_reason = case["skipped_reason"]
        self.user.onboarding_skipped_organization_id = case["signup_organization_id"]
        self.user.date_joined = timezone.now()
        self.user.save()
        self.team.ingested_event = case["ingested_event"]
        self.team.save()
        self.confidential_application.redirect_uris = "https://example.com/callback http://localhost:8237/callback"
        self.confidential_application.save()
        if case["pending_connection_client_id"] is not None:
            self.client.cookies[PENDING_OAUTH_CONNECTION_COOKIE] = PendingOAuthConnection(
                client_name="Signup App", client_id=case["pending_connection_client_id"]
            ).to_cookie_value()
        member = User.objects.create_and_join(self.organization, "member@example.com", None)
        if case["member_connected_app_is_first_party"] is not None:
            self.public_application.is_first_party = case["member_connected_app_is_first_party"]
            self.public_application.save()
            OAuthRefreshToken.objects.create(
                user=member, application=self.public_application, token="member_refresh_token"
            )
        if case["member_holds_bare_access_token"]:
            OAuthAccessToken.objects.create(
                user=member,
                application=self.confidential_application,
                token="member_access_token",
                expires=timezone.now() + timedelta(hours=1),
                scope="openid",
            )
        url = self.replace_param_in_url(self.base_authorization_url, "redirect_uri", case["redirect_uri"])
        return f"{url}&{urlencode({'resource': case['resource']})}"

    @parameterized.expand(
        [
            ("test_arm", {}, "test", True, True),
            ("control_arm", {}, "control", None, True),
            ("web_signup", {"skipped_reason": None}, "test", None, False),
            ("organization_already_sends_events", {"ingested_event": True}, "test", None, False),
            ("signed_up_into_another_organization", {"signup_organization_id": uuid4()}, "test", None, False),
            ("untrusted_resource", {"resource": "https://evil.example.com/mcp"}, "test", None, False),
            ("loopback_redirect", {"redirect_uri": "http://localhost:8237/callback"}, "test", None, False),
            ("no_pending_connection", {"pending_connection_client_id": None}, "test", None, False),
            (
                "pending_connection_for_another_client",
                {"pending_connection_client_id": "test_public_client_id"},
                "test",
                None,
                False,
            ),
            (
                "organization_already_connected_an_app",
                {"member_connected_app_is_first_party": False},
                "test",
                None,
                False,
            ),
            (
                "organization_holds_only_first_party_and_directly_minted_tokens",
                {"member_connected_app_is_first_party": True, "member_holds_bare_access_token": True},
                "test",
                True,
                True,
            ),
        ]
    )
    @time_machine.travel("2026-03-01 12:00:00", tick=False)
    @patch("posthoganalytics.get_feature_flag")
    def test_authorize_offers_the_setup_step_only_to_new_connector_signups(
        self,
        _name: str,
        overrides: dict[str, Any],
        flag_variant: str,
        expected_step: bool | None,
        expect_exposure: bool,
        mock_get_feature_flag: MagicMock,
    ) -> None:
        mock_get_feature_flag.return_value = flag_variant

        response = self.client.get(self._new_connector_signup_consent_url(overrides))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.context["posthog_app_context"].get("oauth_connect_setup_step"), expected_step)
        flag_calls = [
            call for call in mock_get_feature_flag.call_args_list if call.args[0] == "oauth-connect-setup-step"
        ]
        self.assertEqual(len(flag_calls), 1 if expect_exposure else 0)
        if expect_exposure:
            self.assertEqual(flag_calls[0].kwargs["groups"]["organization"], str(self.organization.id))
            self.assertIs(flag_calls[0].kwargs["send_feature_flag_events"], True)
            self.assertIs(flag_calls[0].kwargs["only_evaluate_locally"], True)

    @parameterized.expand(
        [
            (
                "organization_query_fails",
                "posthog.api.oauth.connect_setup_step.OAuthRefreshToken",
                {"objects.filter.side_effect": OperationalError("server closed the connection unexpectedly")},
            ),
            (
                "flag_evaluation_fails",
                "posthog.api.oauth.connect_setup_step.flag_identity",
                {"side_effect": RuntimeError("flag identity unavailable")},
            ),
        ]
    )
    @time_machine.travel("2026-03-01 12:00:00", tick=False)
    def test_authorize_renders_consent_without_the_setup_step_when_the_check_fails(
        self, _name: str, failing_target: str, failure: dict[str, Any]
    ) -> None:
        url = self._new_connector_signup_consent_url({})

        with (
            patch(failing_target, **failure),
            patch("posthog.api.oauth.connect_setup_step.capture_exception") as mock_capture_exception,
        ):
            response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("oauth_connect_setup_step", response.context["posthog_app_context"])
        mock_capture_exception.assert_called_once()

    def test_authorize_reports_whether_access_controls_apply(self):
        def applies() -> bool:
            response = self.client.get(self.base_authorization_url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return response.context["posthog_app_context"]["oauth_consent_access_controls_apply"]

        access_control_feature = [{"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}]
        self.assertFalse(applies())

        self.organization.available_product_features = access_control_feature
        self.organization.save()
        # The feature alone changes nothing a person can reach; a rule does.
        self.assertFalse(applies())

        AccessControl.objects.create(team=self.team, resource="feature_flag", access_level="viewer")
        self.assertTrue(applies())

        # The grant can reach any organization the user belongs to, not only the current one.
        self.organization.available_product_features = []
        self.organization.save()
        self.assertFalse(applies())
        other_org, _, other_team = Organization.objects.bootstrap(self.user, name="Other Organization")
        other_org.available_product_features = access_control_feature
        other_org.save()
        AccessControl.objects.create(team=other_team, resource="insight", access_level="none")
        self.assertTrue(applies())

    def test_first_party_app_auto_approves_with_org_scoped_grant(self):
        first_party_app = OAuthApplication.objects.create(
            name="First Party App",
            client_id="first_party_client_id",
            client_secret="first_party_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
            is_first_party=True,
        )

        url = self.replace_param_in_url(self.base_authorization_url, "client_id", first_party_app.client_id)
        self.client.cookies[PENDING_OAUTH_CONNECTION_COOKIE] = "stale"

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        location = response["Location"]
        self.assertIn("code=", location)
        self.assertEqual(response.cookies[PENDING_OAUTH_CONNECTION_COOKIE]["max-age"], 0)

        code = parse_qs(urlparse(location).query)["code"][0]
        grant = OAuthGrant.objects.get(code=code)

        self.assertEqual(grant.scoped_teams, [])
        self.assertIn(str(self.organization.id), grant.scoped_organizations)

    def test_authorize_missing_client_id(self):
        url = self.base_authorization_url

        url_without_client_id = self.replace_param_in_url(url, "client_id", None)

        response = self.client.get(url_without_client_id)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Missing client_id parameter.")

    @parameterized.expand(["client_id", "response_type", "redirect_uri", "scope", "state"])
    def test_authorize_rejects_duplicate_param(self, param):
        # Duplicate OAuth params (HTTP parameter pollution) must be rejected as fatal errors,
        # so a proxy/parser reading first-vs-last can't route a victim's code elsewhere.
        url = f"{self.base_authorization_url}&{param}=dup_one&{param}=dup_two"

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], f"Duplicate {param} parameter.")

    @parameterized.expand(
        [
            ("self_hosted", None, None),
            ("us_cloud", "US", "https://eu.posthog.com"),
            ("eu_cloud", "EU", "https://us.posthog.com"),
        ]
    )
    def test_authorize_invalid_client_id(self, _name, cloud_deployment, other_region_host):
        url = self.base_authorization_url

        url_with_unknown_client_id = self.replace_param_in_url(url, "client_id", "invalid_id")

        with override_settings(CLOUD_DEPLOYMENT=cloud_deployment):
            response = self.client.get(url_with_unknown_client_id)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        description = response.json()["error_description"]
        if other_region_host is None:
            self.assertNotIn("region", description)
        else:
            # An app created in the other region is the case oauthlib's flat "Invalid client_id
            # parameter value." hides, so the description has to name both regions.
            self.assertIn(f"in the {cloud_deployment} region", description)
            self.assertIn(other_region_host, description)

    def test_authorize_missing_redirect_uri(self):
        # According to the spec, if the client has a single redirect URI, the authorization server does not require an
        # explicit redirect_uri parameter and can use the one provided by the application.
        url = self.base_authorization_url

        url_without_redirect_uri = self.replace_param_in_url(url, "redirect_uri", None)

        response = self.client.get(url_without_redirect_uri)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_authorize_rejects_if_missing_redirect_uri_and_multiple_redirect_uris(self):
        # According to the spec, if the client has multiple redirect URIs, the authorization server MUST require an
        # explicit redirect_uri parameter.
        url = self.base_authorization_url

        application = OAuthApplication.objects.create(
            name="Test Confidential App With Multiple Redirect URIs",
            client_id="test_confidential_client_id_multiple_redirect_uris",
            client_secret="test_confidential_client_secret_multiple_redirect_uris",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback https://example.com/callback2",
            algorithm="RS256",
        )

        url_without_redirect_uri = self.replace_param_in_url(url, "redirect_uri", None)

        url_with_client_id = self.replace_param_in_url(url_without_redirect_uri, "client_id", application.client_id)

        response = self.client.get(url_with_client_id)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Missing redirect URI.")

    def test_authorize_invalid_redirect_uri(self):
        url = self.base_authorization_url

        url_without_redirect_uri = self.replace_param_in_url(url, "redirect_uri", "http://invalid.com/callback")

        response = self.client.get(url_without_redirect_uri)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_authorize_fails_without_pkce(self):
        url = self.base_authorization_url

        url_without_code_challenge = self.replace_param_in_url(url, "code_challenge", None)

        response = self.client.get(url_without_code_challenge)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        location = response["Location"]

        self.assertIn("error=invalid_request", location)
        self.assertIn("error_description=Code+challenge+required", location)

    def test_authorize_post_fails_if_not_authenticated(self):
        self.client.logout()

        response = self.post(
            "/oauth/authorize/",
            self.base_authorization_post_body,
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_authorize_post_authorization_granted(self):
        response = self.client.post(
            "/oauth/authorize/",
            self.base_authorization_post_body,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertIn("code=", redirect_to)

        code = redirect_to.split("code=")[1].split("&")[0]

        grant = OAuthGrant.objects.get(code=code)

        self.assertEqual(grant.application, self.confidential_application)
        self.assertEqual(grant.user, self.user)
        self.assertEqual(grant.code, code)
        self.assertEqual(grant.code_challenge, self.code_challenge)
        self.assertEqual(grant.code_challenge_method, "S256")

        expiration_seconds = cast(int, settings.OAUTH2_PROVIDER["AUTHORIZATION_CODE_EXPIRE_SECONDS"])
        expiration_minutes = expiration_seconds / 60
        expected_expiration = timezone.now() + timedelta(minutes=expiration_minutes)
        self.assertEqual(grant.expires, expected_expiration)

    @parameterized.expand(
        [
            ("organization_blocked", "organization", "203.0.113.1", True, True, 403),
            ("organization_allowed", "organization", "192.0.2.1", True, True, 200),
            ("team_blocked", "team", "203.0.113.1", True, True, 403),
            ("team_allowed", "team", "192.0.2.1", True, True, 200),
            ("all_blocked", "all", "203.0.113.1", True, True, 403),
            ("all_allowed", "all", "192.0.2.1", True, True, 200),
            ("unrelated_policy", "organization", "203.0.113.1", False, True, 200),
            ("declined", "organization", "203.0.113.1", True, False, 200),
            ("auto_org_blocked", "organization", "203.0.113.1", True, True, 403, "auto"),
            ("auto_org_allowed", "organization", "192.0.2.1", True, True, 302, "auto"),
            ("auto_team_blocked", "team", "203.0.113.1", True, True, 403, "auto"),
            ("auto_team_allowed", "team", "192.0.2.1", True, True, 302, "auto"),
            ("auto_all_blocked", "all", "203.0.113.1", True, True, 403, "auto"),
            ("auto_all_allowed", "all", "192.0.2.1", True, True, 302, "auto"),
            ("auto_unrelated", "organization", "203.0.113.1", False, True, 302, "auto"),
            ("auto_mixed_blocked", "mixed", "203.0.113.1", True, True, 403, "auto"),
            ("first_party_blocked", "organization", "203.0.113.1", True, True, 403, "first_party"),
            ("first_party_allowed", "organization", "192.0.2.1", True, True, 302, "first_party"),
        ]
    )
    @override_settings(IS_BEHIND_PROXY=False)
    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_authorize_checks_grant_ip_policy(
        self,
        _name: str,
        access_level: str,
        client_ip: str,
        target_restricted: bool,
        allow: bool,
        expected_status: int,
        approval_path: str = "consent",
    ) -> None:
        restricted_org, _, restricted_team = Organization.objects.bootstrap(self.user, name="Restricted organization")
        OrganizationIPRestrictions.objects.create(
            organization=restricted_org, enabled=True, ip_restrictions=["192.0.2.0/24"]
        )
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()
        target_org = restricted_org if target_restricted else self.organization
        target_team = restricted_team if target_restricted else self.team
        body = {
            **self.base_authorization_post_body,
            "allow": allow,
            "access_level": access_level,
            "scoped_organizations": [str(target_org.id)] if access_level == "organization" else [],
            "scoped_teams": [target_team.id] if access_level == "team" else [],
        }
        grants_before = OAuthGrant.objects.count()

        if approval_path == "consent":
            response = self.client.post("/oauth/authorize/", body, REMOTE_ADDR=client_ip)
        else:
            if approval_path == "first_party":
                self.confidential_application.is_first_party = True
                self.confidential_application.save()
                body["scoped_organizations"] = [
                    str(org_id) for org_id in self.user.organizations.values_list("id", flat=True)
                ]
            else:
                if access_level == "mixed":
                    body["scoped_organizations"] = [str(restricted_org.id)]
                    body["scoped_teams"] = [self.team.id]
                elif access_level == "organization":
                    body["scoped_teams"] = None
                elif access_level == "team":
                    body["scoped_organizations"] = None
                OAuthAccessToken.objects.create(
                    application=self.confidential_application,
                    user=self.user,
                    token="existing_ip_policy_token",
                    expires=timezone.now() + timedelta(hours=1),
                    scope="openid",
                    scoped_organizations=body["scoped_organizations"],
                    scoped_teams=body["scoped_teams"],
                )
            response = self.client.get(
                self.base_authorization_url + "&scope=openid&approval_prompt=auto", REMOTE_ADDR=client_ip
            )

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 403:
            self.assertContains(response, "ip_not_allowed", status_code=403)
            self.assertEqual(OAuthGrant.objects.count(), grants_before)
        elif allow:
            redirect_to = response.json()["redirect_to"] if approval_path == "consent" else response["Location"]
            grant = OAuthGrant.objects.get(code=parse_qs(urlparse(redirect_to).query)["code"][0])
            self.assertEqual(grant.scoped_organizations, body["scoped_organizations"])
            self.assertEqual(grant.scoped_teams, body["scoped_teams"])
        else:
            self.assertIn("error=access_denied", response.json()["redirect_to"])
            self.assertEqual(OAuthGrant.objects.count(), grants_before)

    @parameterized.expand(
        [
            ("organization", "organization", True, 403),
            ("team", "team", True, 403),
            ("all", "all", True, 403),
            ("current_organization", "team", False, 200),
            ("auto_organization", "organization", True, 200, "auto"),
            ("auto_team", "team", True, 200, "auto"),
            ("auto_current_organization", "team", False, 302, "auto"),
            ("first_party", "organization", True, 403, "first_party"),
        ]
    )
    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_authorize_checks_grant_two_factor_policy(
        self,
        _name: str,
        access_level: str,
        target_strict: bool,
        expected_status: int,
        approval_path: str = "consent",
    ) -> None:
        # The user has no 2FA and keeps a lax organization current, so session auth alone lets them through.
        strict_org, _, strict_team = Organization.objects.bootstrap(self.user, name="Strict organization")
        strict_org.enforce_2fa = True
        strict_org.save()
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()
        session = self.client.session
        session[settings.SESSION_COOKIE_CREATED_AT_KEY] = timezone.now().timestamp()
        session.save()
        target_org = strict_org if target_strict else self.organization
        target_team = strict_team if target_strict else self.team
        body = {
            **self.base_authorization_post_body,
            "access_level": access_level,
            "scoped_organizations": [str(target_org.id)] if access_level == "organization" else [],
            "scoped_teams": [target_team.id] if access_level == "team" else [],
        }
        grants_before = OAuthGrant.objects.count()

        if approval_path == "consent":
            response = self.client.post("/oauth/authorize/", body)
        else:
            if approval_path == "first_party":
                self.confidential_application.is_first_party = True
                self.confidential_application.save()
            else:
                OAuthAccessToken.objects.create(
                    application=self.confidential_application,
                    user=self.user,
                    token="existing_two_factor_policy_token",
                    expires=timezone.now() + timedelta(hours=1),
                    scope="openid",
                    scoped_organizations=body["scoped_organizations"] if access_level == "organization" else None,
                    scoped_teams=body["scoped_teams"] if access_level == "team" else None,
                )
            response = self.client.get(self.base_authorization_url + "&scope=openid&approval_prompt=auto")

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == 403:
            self.assertContains(response, "two_factor_setup_required", status_code=403)
            self.assertEqual(OAuthGrant.objects.count(), grants_before)
        elif approval_path == "auto" and target_strict:
            # Auto-approval falls back to the consent screen, whose POST gets the 2FA denial the app prompts on.
            self.assertIn("oauth_scope_resolution", response.context["posthog_app_context"])
            self.assertEqual(OAuthGrant.objects.count(), grants_before)
        else:
            self.assertEqual(OAuthGrant.objects.count(), grants_before + 1)

    @parameterized.expand(
        [
            ("organization_without_a_selection", OAuthApplicationAccessLevel.ORGANIZATION.value),
            ("team_without_a_selection", OAuthApplicationAccessLevel.TEAM.value),
        ]
    )
    def test_authorize_post_denial_ignores_the_scoping_controls(self, _name, access_level):
        response = self.client.post(
            "/oauth/authorize/",
            {
                **self.base_authorization_post_body,
                "allow": False,
                "access_level": access_level,
                "scoped_organizations": [],
                "scoped_teams": [],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["redirect_to"], "https://example.com/callback?error=access_denied")

    def test_authorize_post_denial_accepts_a_blank_scope(self):
        response = self.client.post(
            "/oauth/authorize/",
            {**self.base_authorization_post_body, "allow": False, "scope": ""},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["redirect_to"], "https://example.com/callback?error=access_denied")

    def test_authorize_post_grant_still_rejects_a_blank_scope(self):
        response = self.client.post(
            "/oauth/authorize/",
            {**self.base_authorization_post_body, "scope": ""},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("scope", response.json())

    def test_authorize_post_grant_still_requires_a_scoped_organization(self):
        response = self.client.post(
            "/oauth/authorize/",
            {
                **self.base_authorization_post_body,
                "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
                "scoped_organizations": [],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("scoped_organizations", response.json())

    def test_authorize_post_denied_authorization(self):
        response = self.client.post(
            "/oauth/authorize/",
            {
                **self.base_authorization_post_body,
                "allow": False,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertEqual(redirect_to, "https://example.com/callback?error=access_denied")

    @parameterized.expand(
        [
            ("none_alone", "none", "login_required"),
            ("none_with_select_account", "none select_account", "invalid_request"),
        ]
    )
    def test_authorize_with_prompt_none_openid_is_rejected_not_500(self, _name, prompt, expected_error):
        # PostHog does not support OIDC silent authentication: `prompt=none` is always rejected
        # with a spec-compliant error, never a token and never a 500. On the GET validate path
        # oauthlib hasn't attached the user yet, so it rejects at the first gate with
        # `login_required` (a missing validate_silent_login override used to crash here instead).
        url = f"{self.base_authorization_url}&scope=openid&{urlencode({'prompt': prompt})}"

        response = self.client.get(url)

        self.assertLess(response.status_code, 500)
        self.assertIn(f"error={expected_error}", response.headers["Location"])

    @parameterized.expand(
        [
            ("select_account_alone", "select_account", None),
            ("select_account_with_consent", "consent select_account", "consent"),
        ]
    )
    def test_select_account_shows_the_chooser_and_its_continue_path_authorizes_once(
        self, _name, prompt, expected_prompt
    ):
        first_party_app = OAuthApplication.objects.create(
            name="First Party App",
            client_id="first_party_client_id",
            client_secret="first_party_client_secret",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
            is_first_party=True,
        )
        params = {
            "client_id": first_party_app.client_id,
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "scope": "openid email",
            "state": '{"flow":"a+b c/d"}',
            "nonce": "n-0S6_WzA2Mj",
        }

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            chooser = self.client.get(f"/oauth/authorize/?{urlencode({**params, 'prompt': prompt})}")

        self.assertEqual(chooser.status_code, status.HTTP_200_OK)
        self.assertFalse(OAuthGrant.objects.filter(application=first_party_app).exists())
        chooser_events = [call.kwargs.get("event") for call in mock_capture.call_args_list]
        self.assertEqual(chooser_events.count("oauth_account_selection_shown"), 1)
        self.assertNotIn("oauth_authorization_requested", chooser_events)
        connection = PendingOAuthConnection.from_cookie_value(chooser.cookies[PENDING_OAUTH_CONNECTION_COOKIE].value)
        assert connection is not None
        self.assertEqual(connection.client_id, first_party_app.client_id)
        continue_path = chooser.context["posthog_app_context"]["oauth_account_selection"]["continue_path"]
        continue_url = urlparse(continue_path)
        self.assertEqual(continue_url.path, "/oauth/authorize/")
        expected_params = {**params, **({"prompt": expected_prompt} if expected_prompt else {})}
        self.assertEqual(parse_qs(continue_url.query), {key: [value] for key, value in expected_params.items()})

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            granted = self.client.get(continue_path)

        self.assertEqual(granted.status_code, status.HTTP_302_FOUND)
        redirect_params = parse_qs(urlparse(granted["Location"]).query)
        self.assertEqual(redirect_params["state"], [params["state"]])
        grant = OAuthGrant.objects.get(code=redirect_params["code"][0])
        self.assertEqual((grant.code_challenge, grant.nonce), (self.code_challenge, params["nonce"]))
        continue_events = [call.kwargs.get("event") for call in mock_capture.call_args_list]
        self.assertEqual(continue_events.count("oauth_authorization_requested"), 1)
        self.assertNotIn("oauth_account_selection_shown", continue_events)

    @parameterized.expand(
        [
            ("none_beside_it", "none select_account"),
            ("a_longer_value", "select_accounts"),
        ]
    )
    def test_prompt_without_a_usable_select_account_keeps_the_consent_screen(self, _name, prompt):
        response = self.client.get(f"{self.base_authorization_url}&{urlencode({'prompt': prompt})}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        app_context = response.context["posthog_app_context"]
        self.assertNotIn("oauth_account_selection", app_context)
        self.assertIn("oauth_scope_resolution", app_context)

    @parameterized.expand([("login_alone", "login"), ("login_beside_select_account", "login select_account")])
    def test_prompt_login_asks_for_a_new_login(self, _name, prompt):
        response = self.client.get(f"{self.base_authorization_url}&{urlencode({'prompt': prompt})}")

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json(), {"error": "login_required"})

    # The @login_required decorator on OAuthAuthorizationView intercepts unauthenticated
    # requests before validate_silent_login runs, so the validator's False branch can't
    # be exercised through the HTTP flow — call it directly instead.
    @parameterized.expand(
        [
            ("authenticated_user", lambda self: SimpleNamespace(user=self.user), True),
            ("unauthenticated_user", lambda self: SimpleNamespace(user=SimpleNamespace(is_authenticated=False)), False),
            ("no_user_attr", lambda self: SimpleNamespace(), False),
            ("none_user", lambda self: SimpleNamespace(user=None), False),
        ]
    )
    def test_validate_silent_login(self, _name, make_request, expected):
        self.assertEqual(OAuthValidator().validate_silent_login(make_request(self)), expected)

    def test_validate_silent_authorization_always_false(self):
        # PostHog never authorizes silently; prompt=none must fall back to interactive consent.
        self.assertFalse(OAuthValidator().validate_silent_authorization(SimpleNamespace(user=self.user)))

    def test_authorize_post_allow_with_prompt_none_returns_consent_required(self):
        # The authorization-completion path (unlike the GET validate path) attaches the
        # authenticated user, so oauthlib runs validate_silent_authorization here. We reject
        # silent authorization with a spec-compliant consent_required error rather than a 500.
        response = self.client.post(
            "/oauth/authorize/?scope=openid&prompt=none",
            {**self.base_authorization_post_body, "allow": True},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("error=consent_required", response.json()["redirect_to"])

    def test_cannot_get_token_with_invalid_code(self):
        data = {
            "grant_type": "authorization_code",
            "code": "invalid_code",
            "client_id": "test_confidential_client_id",
            "client_secret": "test_confidential_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.post("/oauth/token/", data)

        # Assert the response
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_cannot_get_token_with_expired_code(self):
        expired_grant = OAuthGrant.objects.create(
            application=self.confidential_application,
            user=self.user,
            code="expired_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            expires=timezone.now() - timedelta(minutes=1),
        )

        data = {
            "grant_type": "authorization_code",
            "code": expired_grant.code,
            "client_id": "test_confidential_client_id",
            "client_secret": "test_confidential_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.post("/oauth/token/", data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_token_endpoint_missing_grant_type(self):
        response = self.post("/oauth/token/", {})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "unsupported_grant_type")

    def test_token_endpoint_invalid_grant(self):
        data = {
            "grant_type": "authorization_code",
            "code": "invalid_code",
            "client_id": "test_confidential_client_id",
            "client_secret": "test_confidential_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.post("/oauth/token/", data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_full_oauth_flow(self):
        # 1. Get authorization request
        response = self.client.get(self.base_authorization_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # 2. Post authorization approval
        response = self.client.post(
            "/oauth/authorize/",
            self.base_authorization_post_body,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Extract authorization code from redirect URL
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        data = {
            **self.base_token_body,
            "code": code,
        }

        response = self.post("/oauth/token/", data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        self.assertIn("access_token", data)
        self.assertIn("token_type", data)
        self.assertIn("expires_in", data)
        self.assertIn("refresh_token", data)
        self.assertIn("scope", data)
        self.assertIn("scoped_organizations", data)
        self.assertIn("scoped_teams", data)

        access_token = data["access_token"]
        refresh_token = data["refresh_token"]

        data = {"grant_type": "refresh_token", "refresh_token": refresh_token}

        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.post("/oauth/token/", data, headers={"Authorization": authorization_header})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        self.assertIn("access_token", data)
        self.assertIn("refresh_token", data)

        self.assertNotEqual(data["access_token"], access_token)
        self.assertNotEqual(data["refresh_token"], refresh_token)

    def _create_cimd_app_and_grant(
        self,
        *,
        slug: str,
        cimd_url: str,
        name: str,
    ) -> tuple[OAuthApplication, OAuthGrant]:
        app = OAuthApplication.objects.create(
            name=name,
            client_id=cimd_url,
            client_secret="",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="http://localhost:8239/callback",
            user=self.user,
            algorithm="RS256",
            is_cimd_client=True,
        )
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code=f"cimd-code-{slug}",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=1),
            redirect_uri="http://localhost:8239/callback",
            scope="openid",
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[],
        )
        return app, grant

    def _exchange_code_for_token(self, app: OAuthApplication, grant: OAuthGrant):
        return self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "redirect_uri": "http://localhost:8239/callback",
                "code_verifier": self.code_verifier,
                "code": grant.code,
            },
        )

    @parameterized.expand(
        [
            ("us", "https://us.posthog.com/api/oauth/wizard/client-metadata"),
            ("eu", "https://eu.posthog.com/api/oauth/wizard/client-metadata"),
        ]
    )
    def test_wizard_cimd_client_does_not_issue_refresh_token(self, region: str, wizard_cimd_url: str):
        wizard_app, grant = self._create_cimd_app_and_grant(
            slug=f"wizard-{region}",
            cimd_url=wizard_cimd_url,
            name="PostHog Wizard",
        )

        response = self._exchange_code_for_token(wizard_app, grant)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()

        self.assertIn("access_token", body)
        self.assertNotIn("refresh_token", body)
        self.assertFalse(OAuthRefreshToken.objects.filter(application=wizard_app).exists())

    def test_non_wizard_cimd_client_still_issues_refresh_token(self):
        # Ensures the allowlist is targeted: CIMD clients that aren't the wizard
        # keep the default refresh-token behavior.
        other_app, grant = self._create_cimd_app_and_grant(
            slug="other-cimd",
            cimd_url="https://example.com/oauth/client-metadata",
            name="Third-Party CIMD Client",
        )

        response = self._exchange_code_for_token(other_app, grant)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        body = response.json()

        self.assertIn("access_token", body)
        self.assertIn("refresh_token", body)
        self.assertTrue(OAuthRefreshToken.objects.filter(application=other_app).exists())

    def _create_private_key_jwt_app_and_grant(
        self,
        is_cimd_client: bool = True,
        client_type: str = OAuthApplication.CLIENT_CONFIDENTIAL,
    ) -> tuple[OAuthApplication, OAuthGrant, rsa.RSAPrivateKey]:
        cimd_url = "https://partner.example.com/oauth/client-metadata"
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        app = OAuthApplication.objects.create(
            name="Private Key JWT CIMD Client",
            client_id=cimd_url if is_cimd_client else "pkjwt-non-cimd-client-id",
            client_secret="",
            client_type=client_type,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://partner.example.com/callback",
            user=self.user,
            algorithm="RS256",
            is_cimd_client=is_cimd_client,
            jwks_uri="https://partner.example.com/.well-known/jwks.json",
        )
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="pkjwt-code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=1),
            redirect_uri="https://partner.example.com/callback",
            scope="openid",
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[],
        )
        return app, grant, private_key

    def _signed_assertion_and_jwks(
        self,
        app: OAuthApplication,
        private_key: rsa.RSAPrivateKey,
        audience: str = "https://us.posthog.com/oauth/token/",
    ) -> tuple[str, dict]:
        now = int(timezone.now().timestamp())
        assertion = jwt.encode(
            {
                "iss": app.client_id,
                "sub": app.client_id,
                "aud": audience,
                "jti": "pkjwt-assertion-1",
                "iat": now,
                "exp": now + 60,
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "partner-key-1"},
        )
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
        jwk.update({"kid": "partner-key-1", "use": "sig", "alg": "RS256"})
        return assertion, {"keys": [jwk]}

    def _post_assertion_exchange(self, app: OAuthApplication, grant: OAuthGrant, assertion: str):
        return self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "redirect_uri": "https://partner.example.com/callback",
                "code_verifier": self.code_verifier,
                "code": grant.code,
                "client_assertion_type": CLIENT_ASSERTION_TYPE_JWT_BEARER,
                "client_assertion": assertion,
            },
        )

    @parameterized.expand(
        [
            ("regional_token_endpoint", "https://us.posthog.com/oauth/token/"),
            # Clients that discover the OAuth proxy address its issuer or token endpoint, and
            # the proxy forwards the assertion to the region unchanged.
            ("proxy_issuer", "https://oauth.posthog.com"),
            ("proxy_token_endpoint", "https://oauth.posthog.com/oauth/token/"),
        ]
    )
    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(SITE_URL="https://us.posthog.com", ID_JAG_ALLOWED_AUDIENCES=["https://oauth.posthog.com"])
    def test_private_key_jwt_cimd_client_completes_token_exchange(self, _name, audience):
        # A private_key_jwt CIMD client is confidential but holds no secret, so the secret
        # paths can never authenticate it and only the assertion path can finish an install.
        app, grant, private_key = self._create_private_key_jwt_app_and_grant()
        assertion, jwks = self._signed_assertion_and_jwks(app, private_key, audience=audience)

        with (
            patch(
                "posthog.api.oauth.client_assertion.fetch_client_json_document",
                return_value=(jwks, None),
            ),
            patch("posthog.api.oauth.views.enqueue_cimd_refresh_if_stale") as refresh,
        ):
            response = self._post_assertion_exchange(app, grant, assertion)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIn("access_token", response.json())
        # Token exchanges are the only traffic a refresh-grant-only client sends, so the
        # assertion path has to be what keeps its CIMD registration fresh.
        refresh.assert_called_once_with(app.client_id)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_private_key_jwt_exchange_survives_refresh_enqueue_failure(self):
        # Metadata freshness is best-effort: a broker outage must not fail a valid exchange.
        app, grant, private_key = self._create_private_key_jwt_app_and_grant()
        assertion, jwks = self._signed_assertion_and_jwks(app, private_key)

        with (
            patch(
                "posthog.api.oauth.client_assertion.fetch_client_json_document",
                return_value=(jwks, None),
            ),
            patch(
                "posthog.api.oauth.views.enqueue_cimd_refresh_if_stale",
                side_effect=Exception("broker down"),
            ),
        ):
            response = self._post_assertion_exchange(app, grant, assertion)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_private_key_jwt_exchange_maps_redis_failure_to_retryable(self):
        # The assertion path reads Redis for the JWKS and jti caches, so an outage must
        # produce the retryable temporarily_unavailable response, not an unhandled 500.
        app, grant, private_key = self._create_private_key_jwt_app_and_grant()
        assertion, _ = self._signed_assertion_and_jwks(app, private_key)

        with patch("posthog.api.oauth.client_assertion.cache") as mock_cache:
            mock_cache.get.side_effect = RedisError("connection refused")
            response = self._post_assertion_exchange(app, grant, assertion)

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE, response.content)
        self.assertEqual(response.json()["error"], "temporarily_unavailable")

    @override_settings(SITE_URL="https://us.posthog.com")
    def test_credentialless_cimd_private_key_jwt_client_completes_pkce_exchange(self):
        # A CIMD client's private_key_jwt declaration is partner metadata; a partner whose
        # runtime still authenticates with `none` (ChatGPT declares the method but never
        # sends assertions) must be able to complete a PKCE exchange rather than being
        # locked out of every code and refresh grant.
        app, grant, _ = self._create_private_key_jwt_app_and_grant()
        with (
            patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture,
            patch("posthog.api.oauth.views.enqueue_cimd_refresh_if_stale") as mock_refresh,
        ):
            response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "authorization_code",
                    "client_id": app.client_id,
                    "redirect_uri": "https://partner.example.com/callback",
                    "code_verifier": self.code_verifier,
                    "code": grant.code,
                },
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIn("access_token", response.json())
        issued = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_token_issued"]
        self.assertEqual(len(issued), 1)
        # The stamp is what tells "partner still on none" apart from "partner switched to
        # assertions" in analytics, which is the signal for retiring the fallback.
        self.assertEqual(issued[0].kwargs["properties"]["client_auth_method"], "none")
        # Fallback exchanges are the only requests a client living on `none` sends, so
        # they must keep the CIMD document fresh the same way the assertion path does.
        mock_refresh.assert_called_once_with(app.client_id)

    @override_settings(SITE_URL="https://us.posthog.com")
    def test_non_cimd_confidential_client_rejected_without_assertion(self):
        # The credential-less fallback is scoped to CIMD registrations: a manually
        # registered confidential client with a key set still fails closed when it
        # presents no credential at all.
        app, grant, _ = self._create_private_key_jwt_app_and_grant(is_cimd_client=False)
        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "redirect_uri": "https://partner.example.com/callback",
                "code_verifier": self.code_verifier,
                "code": grant.code,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.content)

    @override_settings(SITE_URL="https://us.posthog.com")
    def test_provisioning_partner_rejected_without_assertion(self):
        # A provisioning partner registers through CIMD and declares private_key_jwt too, so
        # it matches the fallback shape without needing it: partners do send assertions, and
        # the key is the credential their registration is built on. Letting them omit it
        # would hand every partner a way to downgrade itself by sending nothing.
        app, grant, _ = self._create_private_key_jwt_app_and_grant()
        app.is_provisioning_partner = True
        app.save(update_fields=["is_provisioning_partner"])
        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "redirect_uri": "https://partner.example.com/callback",
                "code_verifier": self.code_verifier,
                "code": grant.code,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.content)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_public_cimd_client_with_stored_jwks_completes_assertion_exchange(self):
        # A public CIMD client (never partner-registered) can start signing at any time — a
        # runtime change on the client's side PostHog doesn't control — and must be verified
        # and accepted rather than rejected for presenting more proof than required.
        app, grant, private_key = self._create_private_key_jwt_app_and_grant(client_type=OAuthApplication.CLIENT_PUBLIC)
        assertion, jwks = self._signed_assertion_and_jwks(app, private_key)

        with patch(
            "posthog.api.oauth.client_assertion.fetch_client_json_document",
            return_value=(jwks, None),
        ):
            response = self._post_assertion_exchange(app, grant, assertion)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIn("access_token", response.json())

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_public_cimd_client_with_forged_assertion_is_rejected(self):
        # The menu-semantics widening must not weaken verification: a public client's forged
        # signature still 401s instead of silently downgrading to the PKCE it could have used
        # by presenting nothing at all.
        app, grant, private_key = self._create_private_key_jwt_app_and_grant(client_type=OAuthApplication.CLIENT_PUBLIC)
        _, jwks = self._signed_assertion_and_jwks(app, private_key)
        attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged_assertion, _attacker_jwks = self._signed_assertion_and_jwks(app, attacker_key)

        with patch(
            "posthog.api.oauth.client_assertion.fetch_client_json_document",
            return_value=(jwks, None),
        ):
            response = self._post_assertion_exchange(app, grant, forged_assertion)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.content)

    @override_settings(SITE_URL="https://us.posthog.com")
    def test_public_cimd_client_with_stored_jwks_still_completes_plain_pkce(self):
        # A stored jwks_uri must not, by itself, force authentication: a public CIMD client
        # presenting no credential at all still completes the ordinary PKCE exchange.
        app, grant, _ = self._create_private_key_jwt_app_and_grant(client_type=OAuthApplication.CLIENT_PUBLIC)
        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "redirect_uri": "https://partner.example.com/callback",
                "code_verifier": self.code_verifier,
                "code": grant.code,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertIn("access_token", response.json())

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_invalid_assertion_is_not_downgraded_to_the_credentialless_fallback(self):
        # A presented assertion must be verified, never ignored: an assertion signed by a
        # key the client never published has to fail the exchange even though the same
        # client could have succeeded by sending no credential at all.
        app, grant, private_key = self._create_private_key_jwt_app_and_grant()
        _, jwks = self._signed_assertion_and_jwks(app, private_key)
        attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged_assertion, _attacker_jwks = self._signed_assertion_and_jwks(app, attacker_key)

        with patch(
            "posthog.api.oauth.client_assertion.fetch_client_json_document",
            return_value=(jwks, None),
        ):
            response = self._post_assertion_exchange(app, grant, forged_assertion)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.content)

    @parameterized.expand(
        [
            ("type_omitted", {}),
            ("type_wrong", {"client_assertion_type": "urn:ietf:params:oauth:grant-type:jwt-bearer"}),
        ]
    )
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_assertion_with_bad_type_is_rejected_not_downgraded(self, _name, type_fields):
        # A request carrying `client_assertion` with a missing or wrong assertion type must
        # fail closed, not ride the credential-less fallback: keying the fallback on
        # successful assertion resolution instead of raw field presence would let it
        # through unverified while stamping the funnel as assertion adoption.
        app, grant, _ = self._create_private_key_jwt_app_and_grant()
        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "client_id": app.client_id,
                "redirect_uri": "https://partner.example.com/callback",
                "code_verifier": self.code_verifier,
                "code": grant.code,
                "client_assertion": "not-a-resolvable-assertion",
                **type_fields,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.content)

    @override_settings(SITE_URL="https://us.posthog.com")
    def test_credentialless_cimd_private_key_jwt_client_cannot_revoke(self):
        # The validator is shared with /oauth/revoke/, which carries no grant_type, so the
        # fallback's grant-type gate is what keeps revocation on the declared method.
        app, _, _ = self._create_private_key_jwt_app_and_grant()
        response = self.post(
            "/oauth/revoke/",
            {
                "client_id": app.client_id,
                "token": "any-token-value",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.content)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_token_endpoint_invalid_client_credentials(self):
        grant = OAuthGrant.objects.create(
            application=self.confidential_application,
            user=self.user,
            code="test_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=1),
        )

        data = {
            "grant_type": "client_credentials",
            "client_id": "test_confidential_client_id",
            "client_secret": "wrong_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
            "code": grant.code,
        }

        response = self.post("/oauth/token/", data)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_invalid_scoped_organizations_with_all_access_level(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": ["org1"],
            "scoped_teams": [1],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})

        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_organizations", serializer.errors)
        self.assertEqual(
            serializer.errors["scoped_organizations"][0], "scoped_organizations is not allowed when access_level is all"
        )

    def test_invalid_scoped_teams_with_organization_access_level(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
            "scoped_organizations": ["org1"],
            "scoped_teams": [1],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})
        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_teams", serializer.errors)
        self.assertEqual(
            serializer.errors["scoped_teams"][0], "scoped_teams is not allowed when access_level is organization"
        )

    def test_missing_scoped_organizations_with_organization_access_level(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
            "scoped_organizations": [],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})
        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_organizations", serializer.errors)
        self.assertEqual(
            serializer.errors["scoped_organizations"][0],
            "scoped_organizations is required when access_level is organization",
        )

    def test_missing_scoped_teams_with_team_access_level(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_teams": [],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})
        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_teams", serializer.errors)
        self.assertEqual(serializer.errors["scoped_teams"][0], "scoped_teams is required when access_level is team")

    def test_full_oauth_flow_preserves_scoped_teams(self):
        scoped_teams = [self.team.id]

        authorization_data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_teams": scoped_teams,
        }

        response = self.client.post(
            "/oauth/authorize/",
            authorization_data,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertIn("code=", redirect_to)
        code = redirect_to.split("code=")[1].split("&")[0]

        self.assertIsNotNone(code)

        grant = OAuthGrant.objects.get(code=code)

        self.assertEqual(grant.scoped_teams, scoped_teams)

        token_data = {
            **self.base_token_body,
            "code": code,
        }

        token_response = self.post(
            "/oauth/token/",
            token_data,
        )

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        token_response_data = token_response.json()

        self.assertIn("access_token", token_response_data)
        self.assertIn("refresh_token", token_response_data)
        self.assertEqual(token_response_data["scoped_teams"], scoped_teams)

        access_token = OAuthAccessToken.objects.get(token=token_response_data["access_token"])

        self.assertEqual(access_token.scoped_teams, scoped_teams)

        refresh_token = OAuthRefreshToken.objects.get(token=token_response_data["refresh_token"])

        self.assertEqual(refresh_token.scoped_teams, scoped_teams)

        # refresh the access token
        refresh_token_data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        refresh_token_response = self.post("/oauth/token/", refresh_token_data)

        self.assertEqual(refresh_token_response.status_code, status.HTTP_200_OK)
        refresh_token_response_data = refresh_token_response.json()

        self.assertIn("access_token", refresh_token_response_data)
        self.assertIn("refresh_token", refresh_token_response_data)
        self.assertEqual(refresh_token_response_data["scoped_teams"], scoped_teams)

        access_token = OAuthAccessToken.objects.get(token=refresh_token_response_data["access_token"])

        self.assertEqual(access_token.scoped_teams, scoped_teams)

        refresh_token = OAuthRefreshToken.objects.get(token=refresh_token_response_data["refresh_token"])

        self.assertEqual(refresh_token.scoped_teams, scoped_teams)

    def test_full_oauth_flow_preserves_scoped_organizations(self):
        scoped_organizations = [str(self.organization.id)]

        authorization_data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
            "scoped_organizations": scoped_organizations,
        }

        response = self.client.post(
            "/oauth/authorize/",
            authorization_data,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertIn("code=", redirect_to)
        code = redirect_to.split("code=")[1].split("&")[0]

        self.assertIsNotNone(code)

        grant = OAuthGrant.objects.get(code=code)

        self.assertEqual(grant.scoped_organizations, scoped_organizations)

        token_data = {
            **self.base_token_body,
            "code": code,
        }

        token_response = self.post(
            "/oauth/token/",
            token_data,
        )

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        token_response_data = token_response.json()

        self.assertIn("scoped_organizations", token_response_data)
        self.assertEqual(token_response_data["scoped_organizations"], scoped_organizations)

        access_token = OAuthAccessToken.objects.get(token=token_response_data["access_token"])

        self.assertEqual(access_token.scoped_organizations, scoped_organizations)

        refresh_token = OAuthRefreshToken.objects.get(token=token_response_data["refresh_token"])

        self.assertEqual(refresh_token.scoped_organizations, scoped_organizations)

        refresh_token_data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        refresh_token_response = self.post("/oauth/token/", refresh_token_data)

        self.assertEqual(refresh_token_response.status_code, status.HTTP_200_OK)
        refresh_token_response_data = refresh_token_response.json()

        self.assertIn("access_token", refresh_token_response_data)
        self.assertIn("refresh_token", refresh_token_response_data)
        self.assertIn("scoped_organizations", refresh_token_response_data)
        self.assertEqual(refresh_token_response_data["scoped_organizations"], scoped_organizations)

        access_token = OAuthAccessToken.objects.get(token=refresh_token_response_data["access_token"])

        self.assertEqual(access_token.scoped_organizations, scoped_organizations)

        refresh_token = OAuthRefreshToken.objects.get(token=refresh_token_response_data["refresh_token"])

        self.assertEqual(refresh_token.scoped_organizations, scoped_organizations)

    # OIDC tests

    def test_full_oidc_flow(self):
        data_with_openid = {
            **self.base_authorization_post_body,
            "scope": "openid email profile experiment:read",
        }

        response = self.client.post("/oauth/authorize/", data_with_openid)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json().get("redirect_to", "")
        self.assertIn("code=", redirect_to)

        code = redirect_to.split("code=")[1].split("&")[0]

        token_data = {
            **self.base_token_body,
            "code": code,
        }

        token_response = self.post("/oauth/token/", token_data)

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        token_response_data = token_response.json()

        self.assertIn("id_token", token_response_data)

        id_token = token_response_data["id_token"]

        decoded_token = jwt.decode(
            id_token, self.public_key, algorithms=["RS256"], audience=self.confidential_application.client_id
        )

        # Verify the claims
        self.assertEqual(decoded_token["sub"], str(self.user.uuid))
        self.assertEqual(decoded_token["email"], self.user.email)
        self.assertEqual(decoded_token["email_verified"], self.user.is_email_verified or False)
        self.assertEqual(decoded_token["given_name"], self.user.first_name)
        self.assertEqual(decoded_token["family_name"], self.user.last_name)

        # Fetch /oauth/userinfo
        userinfo_response = self.client.get(
            "/oauth/userinfo/", headers={"Authorization": f"Bearer {token_response_data['access_token']}"}
        )
        self.assertEqual(userinfo_response.status_code, status.HTTP_200_OK)
        userinfo_data = userinfo_response.json()

        # Verify the response matches the decoded token
        self.assertEqual(userinfo_data["sub"], str(self.user.uuid))
        self.assertEqual(userinfo_data["email"], self.user.email)
        self.assertEqual(userinfo_data["email_verified"], self.user.is_email_verified is True)
        self.assertEqual(userinfo_data["given_name"], self.user.first_name)
        self.assertEqual(userinfo_data["family_name"], self.user.last_name)

    def test_jwks_endpoint_returns_valid_jwks(self):
        response = self.client.get("/.well-known/jwks.json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        jwks = response.json()
        self.assertIn("keys", jwks)

        self.assertEqual(public_pem(jwks_entry_to_public_key(jwks["keys"][0])), self.public_key)

    def test_jwks_endpoint_publishes_active_and_inactive_keys(self):
        inactive_key_1 = generate_rsa_private_key_pem()
        inactive_key_2 = generate_rsa_private_key_pem()

        with override_settings(
            OAUTH2_PROVIDER={
                **settings.OAUTH2_PROVIDER,
                "OIDC_RSA_PRIVATE_KEYS_INACTIVE": [inactive_key_1, inactive_key_2],
            }
        ):
            response = self.client.get("/.well-known/jwks.json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        keys = response.json()["keys"]

        # Active key plus both inactive keys, each published under a distinct kid
        self.assertEqual(len(keys), 3)
        self.assertEqual(len({key["kid"] for key in keys}), 3)

        published_public_pems = {public_pem(jwks_entry_to_public_key(key)) for key in keys}
        expected_public_pems = {
            private_pem_to_public_pem(pem) for pem in (self.private_key, inactive_key_1, inactive_key_2)
        }
        self.assertEqual(published_public_pems, expected_public_pems)

    def test_jwks_endpoint_publishes_only_active_key_when_no_inactive_keys(self):
        with override_settings(OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER, "OIDC_RSA_PRIVATE_KEYS_INACTIVE": []}):
            response = self.client.get("/.well-known/jwks.json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        keys = response.json()["keys"]
        self.assertEqual(len(keys), 1)
        self.assertEqual(public_pem(jwks_entry_to_public_key(keys[0])), self.public_key)

    def test_token_signed_with_inactive_key_still_verifies_via_jwks(self):
        # Simulates a rotation: a token signed by the previous active key keeps verifying
        # because that key is still published as an inactive key in the JWKS.
        previous_key = generate_rsa_private_key_pem()
        previous_kid = jwk_from_pem(previous_key).thumbprint()

        token = jwt.encode(
            {"sub": "user-123", "aud": "test_confidential_client_id"},
            previous_key,
            algorithm="RS256",
            headers={"kid": previous_kid},
        )

        with override_settings(
            OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER, "OIDC_RSA_PRIVATE_KEYS_INACTIVE": [previous_key]}
        ):
            response = self.client.get("/.well-known/jwks.json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        matching_entry = next(key for key in response.json()["keys"] if key["kid"] == previous_kid)

        decoded = jwt.decode(
            token,
            jwks_entry_to_public_key(matching_entry),
            algorithms=["RS256"],
            audience="test_confidential_client_id",
        )
        self.assertEqual(decoded["sub"], "user-123")

    def test_jwks_endpoint_errors_when_an_inactive_key_is_empty(self):
        # An empty PEM raises in the JWKS view — this is why settings filters empties out
        # before they ever reach OIDC_RSA_PRIVATE_KEYS_INACTIVE.
        with override_settings(OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER, "OIDC_RSA_PRIVATE_KEYS_INACTIVE": [""]}):
            with self.assertRaises(ValueError):
                self.client.get("/.well-known/jwks.json")

    def test_configured_inactive_keys_never_contain_empty_strings(self):
        inactive_keys = cast(list[str], settings.OAUTH2_PROVIDER["OIDC_RSA_PRIVATE_KEYS_INACTIVE"])
        self.assertNotIn("", inactive_keys)

    def test_id_token_not_returned_without_openid_scope(self):
        data_without_openid = {
            **self.base_authorization_post_body,
            "scope": "experiment:read action:write",
        }

        response = self.client.post("/oauth/authorize/", data_without_openid)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json().get("redirect_to", "")
        self.assertIn("code=", redirect_to)

        code = redirect_to.split("code=")[1].split("&")[0]

        token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "test_confidential_client_id",
            "client_secret": "test_confidential_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        token_response = self.post("/oauth/token/", token_data)

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        token_response_data = token_response.json()

        self.assertIn("access_token", token_response_data)
        self.assertIn("refresh_token", token_response_data)

        self.assertNotIn("id_token", token_response_data)

    # Revoking tokens

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_revoke_refresh_token_for_application(self):
        token_value = f"test_refresh_token_to_revoke"

        refresh_token = OAuthRefreshToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token=token_value,
        )

        body = {
            "token": token_value,
            "token_type_hint": "refresh_token",
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        response = self.post("/oauth/revoke/", body)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        refresh_token.refresh_from_db()

        self.assertEqual(refresh_token.revoked, timezone.now())

    def test_revoke_refresh_token_for_confidential_application_without_client_secret_fails(self):
        token_value = f"test_refresh_token_to_revoke_without_client_secret"

        refresh_token = OAuthRefreshToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token=token_value,
        )

        body = {
            "token": token_value,
            "token_type_hint": "refresh_token",
            "client_id": self.confidential_application.client_id,
        }

        response = self.post("/oauth/revoke/", body)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        refresh_token.refresh_from_db()

        self.assertIsNone(refresh_token.revoked)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_revoke_refresh_token_for_public_application_without_client_secret(self):
        token_value = f"test_refresh_token_to_revoke_without_client_secret"

        refresh_token = OAuthRefreshToken.objects.create(
            application=self.public_application,
            user=self.user,
            token=token_value,
        )

        body = {
            "token": token_value,
            "token_type_hint": "refresh_token",
            "client_id": self.public_application.client_id,
        }

        response = self.post("/oauth/revoke/", body)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        refresh_token.refresh_from_db()

        self.assertEqual(refresh_token.revoked, timezone.now())

    def test_serializer_requires_user_in_context(self):
        data = {
            **self.base_authorization_post_body,
        }

        with self.assertRaises(ValueError) as cm:
            OAuthAuthorizationSerializer(data=data)
        self.assertEqual(str(cm.exception), "OAuthAuthorizationSerializer requires 'user' in context")

        with self.assertRaises(ValueError) as cm:
            OAuthAuthorizationSerializer(data=data, context={})
        self.assertEqual(str(cm.exception), "OAuthAuthorizationSerializer requires 'user' in context")

        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})
        self.assertTrue(serializer.is_valid())

    def test_cannot_scope_to_unauthorized_organization(self):
        from posthog.models import Organization

        other_org = Organization.objects.create(name="Other Organization")

        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
            "scoped_organizations": [str(other_org.id)],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})

        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_organizations", serializer.errors)
        self.assertIn(
            "Invalid organization specified or you do not have access",
            str(serializer.errors["scoped_organizations"][0]),
        )

    def test_cannot_scope_to_unauthorized_team(self):
        from posthog.models import Organization

        other_org = Organization.objects.create(name="Other Organization")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_teams": [other_team.id],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})

        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_teams", serializer.errors)
        self.assertIn("Invalid team specified or you do not have access", str(serializer.errors["scoped_teams"][0]))

    def test_malformed_organization_uuid_rejected(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
            "scoped_organizations": ["invalid-uuid", "not-a-uuid-at-all"],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})

        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_organizations", serializer.errors)
        self.assertIn("Invalid organization UUID", str(serializer.errors["scoped_organizations"][0]))

    def test_nonexistent_team_rejected(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_teams": [99999, 88888],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})

        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_teams", serializer.errors)
        self.assertIn("Invalid team specified or you do not have access", str(serializer.errors["scoped_teams"][0]))

    def test_authorization_code_reuse_prevented(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]
        token_data = {**self.base_token_body, "code": code}

        response1 = self.post("/oauth/token/", token_data)
        self.assertEqual(response1.status_code, status.HTTP_200_OK)

        response2 = self.post("/oauth/token/", token_data)
        self.assertEqual(response2.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response2.json()["error"], "invalid_grant")

    def test_token_endpoint_returns_invalid_grant_when_access_token_lookup_misses(self):
        token_data = {**self.base_token_body, "code": "does_not_matter"}

        with patch(
            "oauth2_provider.views.base.TokenView.post",
            side_effect=OAuthAccessToken.DoesNotExist,
        ):
            response = self.post("/oauth/token/", token_data)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        self.assertEqual(body["error"], "invalid_grant")
        self.assertIn("error_description", body)

    @parameterized.expand(
        [
            ("query_wait_timeout", "query_wait_timeout"),
            (
                "connection_reset",
                "server closed the connection unexpectedly\n\tThis probably means the server "
                "terminated abnormally before or while processing the request.",
            ),
            ("connection_failed", "connection failed"),
        ]
    )
    def test_token_endpoint_returns_temporarily_unavailable_on_transient_db_error(self, _name, error_message):
        token_data = {**self.base_token_body, "code": "does_not_matter"}

        with patch(
            "oauth2_provider.views.base.TokenView.post",
            side_effect=OperationalError(error_message),
        ):
            response = self.post("/oauth/token/", token_data)

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response["Retry-After"], "1")
        body = response.json()
        self.assertEqual(body["error"], "temporarily_unavailable")
        self.assertIn("error_description", body)

    def test_token_endpoint_does_not_swallow_unrelated_operational_errors(self):
        token_data = {**self.base_token_body, "code": "does_not_matter"}

        with patch(
            "oauth2_provider.views.base.TokenView.post",
            side_effect=OperationalError("something else broke"),
        ):
            with self.assertRaises(OperationalError):
                self.post("/oauth/token/", token_data)

    def test_pkce_code_verifier_validation(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data = {**self.base_token_body, "code": code, "code_verifier": "wrong_verifier"}

        response = self.post("/oauth/token/", token_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_redirect_uri_exact_match_required(self):
        malicious_data = {**self.base_authorization_post_body, "redirect_uri": "https://example.com/callback/malicious"}

        response = self.client.post("/oauth/authorize/", malicious_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_scope_persistence_through_refresh(self):
        scoped_data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_teams": [self.team.id],
        }

        response = self.client.post("/oauth/authorize/", scoped_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        refresh_token = token_response.json()["refresh_token"]

        for _ in range(3):
            refresh_data = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            }

            refresh_response = self.post("/oauth/token/", refresh_data)
            self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)

            new_access_token = refresh_response.json()["access_token"]
            db_token = OAuthAccessToken.objects.get(token=new_access_token)
            self.assertEqual(db_token.scoped_teams, [self.team.id])

            refresh_token = refresh_response.json()["refresh_token"]

    @parameterized.expand([("rotating", False), ("non_rotating", True)])
    def test_supports_step_up_is_copied_from_the_app_at_every_mint(self, _name, is_dcr_client):
        self.confidential_application.is_dcr_client = is_dcr_client
        self.confidential_application.supports_step_up = True
        self.confidential_application.save()

        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]
        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code}).json()

        self.assertTrue(OAuthAccessToken.objects.get(token=token_response["access_token"]).supports_step_up)

        self.confidential_application.supports_step_up = False
        self.confidential_application.save()
        refreshed = self._refresh(token_response["refresh_token"])

        self.assertFalse(OAuthAccessToken.objects.get(token=refreshed["access_token"]).supports_step_up)

    def _create_refreshable_token_pair(self, scope: str) -> OAuthRefreshToken:
        suffix = scope.replace(" ", "_").replace("*", "star").replace(":", "_")
        access_token = OAuthAccessToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token=f"at_{suffix}",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
            scoped_teams=[self.team.id],
            scoped_organizations=None,
        )
        return OAuthRefreshToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token=f"rt_{suffix}",
            access_token=access_token,
            scoped_teams=[self.team.id],
            scoped_organizations=None,
        )

    def _refresh(self, refresh_token: str) -> dict:
        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()

    def _refresh_and_get_scopes(self, refresh_token: OAuthRefreshToken) -> set[str]:
        new_access_token = OAuthAccessToken.objects.get(token=self._refresh(refresh_token.token)["access_token"])
        return set((new_access_token.scope or "").split())

    @parameterized.expand(
        [
            (
                "narrow_to_tightened_ceiling",
                ["experiment:read"],
                "openid experiment:read insight:read",
                {"openid", "experiment:read"},
            ),
            (
                "preserve_in_ceiling",
                ["experiment:read", "insight:read"],
                "experiment:read insight:read",
                {"experiment:read", "insight:read"},
            ),
            ("empty_ceiling_is_noop", [], "experiment:read insight:read", {"experiment:read", "insight:read"}),
        ]
    )
    def test_refresh_caps_scopes_at_app_ceiling(self, _name, ceiling, token_scope, expected):
        self.confidential_application.scopes = ceiling
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair(token_scope)

        self.assertEqual(self._refresh_and_get_scopes(refresh_token), expected)

    def test_refresh_accepts_an_explicit_scope_under_its_old_name(self):
        # Shipped desktop builds name scopes from before the code review rename. The subset check
        # against the token's scopes has to see the new name, or the refresh fails with invalid_scope.
        self.confidential_application.scopes = ["code_review_approval:read"]
        self.confidential_application.save()
        refresh_token = self._create_refreshable_token_pair("stamphog:read code_review_approval:read")

        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.token,
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
                "scope": "stamphog:read",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["scope"], "code_review_approval:read")

    def test_refresh_of_an_empty_grant_succeeds_instead_of_looping(self):
        # A request that clamps to nothing mints a scope-less token. Rejecting its
        # refresh would send the client back to /authorize, which now clamps rather
        # than failing and returns another empty grant, so the client would refresh,
        # be rejected, and re-authorize forever. It refreshes to an empty grant.
        self.confidential_application.scopes = ["experiment:read"]
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair("")

        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.token,
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json().get("scope", ""), "")

    def test_refresh_of_an_empty_grant_rejected_for_first_party_apps(self):
        self.confidential_application.is_first_party = True
        self.confidential_application.scopes = ["experiment:read"]
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair("")

        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.token,
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_refresh_rejected_when_token_scopes_outside_ceiling(self):
        self.confidential_application.scopes = ["experiment:read"]
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair("insight:read")

        response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.token,
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_refresh_racing_app_revoke_is_rejected(self):
        # A refresh validates its token in autocommit, before save_bearer_token takes the row
        # lock, so revoke_application_sessions can commit in between and the refresh would mint
        # tokens that escape the bulk revoke. The mint-time sessions_revoked_at check closes it,
        # including within the 120s refresh-token grace period that keeps a just-revoked token
        # valid through validate_refresh_token.
        refresh_token = self._create_refreshable_token_pair("openid")

        with time_machine.travel("2026-01-01 00:00:05", tick=False):
            revoke_application_sessions(self.confidential_application)

            response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token.token,
                    "client_id": self.confidential_application.client_id,
                    "client_secret": "test_confidential_client_secret",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertFalse(
            OAuthRefreshToken.objects.filter(application=self.confidential_application, revoked__isnull=True).exists()
        )

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_refresh_racing_user_session_revoke_is_rejected(self):
        # Same race as the app-wide case, on the per-connection revoke behind the connected-apps
        # UI and RFC 7009. revoke_oauth_session deletes the pair's refresh tokens, so a refresh
        # that validated before it committed cannot mint a replacement pair. Marking them revoked
        # was not enough: the 120s grace period keeps a revoked token valid through
        # validate_refresh_token, and RefreshToken.revoke() then returns silently on the
        # already-revoked row, so DOT went on to mint a fresh access and refresh token.
        refresh_token = self._create_refreshable_token_pair("openid")

        with time_machine.travel("2026-01-01 00:00:05", tick=False):
            revoke_oauth_session(refresh_token=refresh_token)

            response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token.token,
                    "client_id": self.confidential_application.client_id,
                    "client_secret": "test_confidential_client_secret",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self._assert_no_live_tokens()

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_refresh_whose_token_is_deleted_while_waiting_for_the_lock_is_rejected(self):
        # The reverse interleaving: the request passes validate_refresh_token in autocommit, then a
        # revoke commits while it waits for the connection lock. Deleting the row from inside the
        # lock call stands in for that commit, since the lock is where such a request waits. DOT
        # re-reads the row with an unguarded .get(), which would surface as a 500.
        refresh_token = self._create_refreshable_token_pair("openid")

        def delete_the_connection(**kwargs: object) -> None:
            OAuthRefreshToken.objects.filter(pk=refresh_token.pk).delete()

        with patch("posthog.api.oauth.views.lock_oauth_connection", side_effect=delete_the_connection):
            response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token.token,
                    "client_id": self.confidential_application.client_id,
                    "client_secret": "test_confidential_client_secret",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_refresh_succeeds_for_token_issued_after_revoke(self):
        # A token minted after the revoke stamp (i.e. the client re-authorized) refreshes normally.
        self.confidential_application.sessions_revoked_at = timezone.now()
        self.confidential_application.save()

        with time_machine.travel("2026-01-01 00:00:05", tick=False):
            refresh_token = self._create_refreshable_token_pair("openid")
            data = self._refresh(refresh_token.token)

        self.assertIn("access_token", data)

    def _authorize_and_get_code(self) -> str:
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()["redirect_to"].split("code=")[1].split("&")[0]

    def _exchange_code(self, code: str):
        return self.post("/oauth/token/", {**self.base_token_body, "code": code})

    def _assert_no_live_tokens(self) -> None:
        self.assertFalse(OAuthAccessToken.objects.filter(application=self.confidential_application).exists())
        self.assertFalse(
            OAuthRefreshToken.objects.filter(application=self.confidential_application, revoked__isnull=True).exists()
        )

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_code_exchange_racing_app_revoke_is_rejected(self):
        # The race leaves this committed state at mint time: sessions_revoked_at stamped, grant
        # predating it. Stamping without the full revoke (which also deletes the grant — covered
        # by the validate-then-revoke test below) exercises the timestamp branch.
        code = self._authorize_and_get_code()

        with time_machine.travel("2026-01-01 00:00:05", tick=False):
            self.confidential_application.sessions_revoked_at = timezone.now()
            self.confidential_application.save()

            response = self._exchange_code(code)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertEqual(response["Content-Type"], "application/json")
        self._assert_no_live_tokens()

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_code_exchange_validated_before_app_revoke_is_rejected(self):
        # oauthlib validates the grant in autocommit, before save_bearer_token's transaction, so
        # revoke_application_sessions can commit (deleting the grant and stamping) after
        # validation but before the mint. Inject the revoke right before save_bearer_token to
        # reproduce that interleaving deterministically; the mint-time check then sees the grant
        # missing with the stamp set.
        code = self._authorize_and_get_code()
        real_save_bearer_token = OAuthValidator.save_bearer_token

        def revoke_then_save(validator, token, oauth_request, *args, **kwargs):
            revoke_application_sessions(self.confidential_application)
            return real_save_bearer_token(validator, token, oauth_request, *args, **kwargs)

        with (
            time_machine.travel("2026-01-01 00:00:05", tick=False),
            patch.object(OAuthValidator, "save_bearer_token", revoke_then_save),
        ):
            response = self._exchange_code(code)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self._assert_no_live_tokens()

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_code_exchange_succeeds_for_grant_issued_after_revoke(self):
        # A grant created after the revoke stamp (i.e. the user re-authorized) exchanges normally.
        self.confidential_application.sessions_revoked_at = timezone.now()
        self.confidential_application.save()

        with time_machine.travel("2026-01-01 00:00:05", tick=False):
            code = self._authorize_and_get_code()
            response = self._exchange_code(code)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access_token", response.json())

    @parameterized.expand(
        [
            ("tightened_ceiling", ["experiment:read"], "*", {"*"}),
            ("empty_ceiling", [], "*", {"*"}),
            ("wildcard_with_oidc", ["experiment:read"], "* openid", {"*", "openid"}),
        ]
    )
    def test_refresh_leaves_wildcard_token_untouched(self, _name, ceiling, token_scope, expected):
        # Wildcard narrowing is deferred to #60342: a `*` token must refresh into the
        # exact same scope set, never narrowed down (an empty scope is rejected by
        # APIScopePermission and would break the long-lived `*` CLI/MCP sessions).
        self.confidential_application.scopes = ceiling
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair(token_scope)

        self.assertEqual(self._refresh_and_get_scopes(refresh_token), expected)

    @parameterized.expand(
        [
            ("dcr_empty_ceiling", "is_dcr_client", [], "*", set(UNPRIVILEGED_SCOPES)),
            ("cimd_empty_ceiling", "is_cimd_client", [], "*", set(UNPRIVILEGED_SCOPES)),
            ("dcr_seeded_ceiling", "is_dcr_client", ["experiment:read"], "* openid", {"experiment:read", "openid"}),
        ]
    )
    def test_refresh_resolves_wildcard_token_of_self_registered_client(
        self, _name, registration_field, ceiling, token_scope, expected
    ):
        setattr(self.confidential_application, registration_field, True)
        self.confidential_application.scopes = ceiling
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair(token_scope)

        self.assertEqual(self._refresh_and_get_scopes(refresh_token), expected)

    @parameterized.expand(
        [
            ("oidc_only_survives_nonoverlapping_ceiling", "openid", ["experiment:read"], {"openid"}),
            ("oidc_survives_while_resource_scope_drops", "openid insight:read", ["experiment:read"], {"openid"}),
        ]
    )
    def test_refresh_always_allowed_scopes_bypass_ceiling(self, _name, token_scope, ceiling, expected):
        # OIDC/introspection scopes are identity/token-management, not resource
        # permissions: they survive refresh even against a ceiling they don't overlap,
        # and they keep a token alive when every resource scope is narrowed away.
        self.confidential_application.scopes = ceiling
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair(token_scope)

        self.assertEqual(self._refresh_and_get_scopes(refresh_token), expected)

    def test_get_original_scopes_resolves_ceiling_from_token_when_client_missing(self):
        # oauthlib doesn't always populate `request.client` during the refresh grant,
        # so the override falls back to resolving the application (and its ceiling)
        # from the refresh-token row. Exercise that branch directly.
        self.confidential_application.scopes = ["experiment:read"]
        self.confidential_application.save()
        refresh_token = self._create_refreshable_token_pair("openid experiment:read insight:read")

        validator = OAuthValidator()
        request = SimpleNamespace(client=None)
        with patch(
            "oauth2_provider.oauth2_validators.OAuth2Validator.get_original_scopes",
            return_value="openid experiment:read insight:read",
        ):
            result = validator.get_original_scopes(refresh_token.token, request)

        self.assertEqual(set(result), {"openid", "experiment:read"})

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_narrowed_scopes_persist_across_multiple_refreshes(self):
        # After a narrowed refresh, the rotated token already carries the narrowed
        # set, so a second refresh must hold steady rather than re-broaden.
        self.confidential_application.scopes = ["experiment:read"]
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair("openid experiment:read insight:read")

        first = self._refresh(refresh_token.token)
        first_scopes = set(OAuthAccessToken.objects.get(token=first["access_token"]).scope.split())
        self.assertEqual(first_scopes, {"openid", "experiment:read"})

        second = self._refresh(first["refresh_token"])
        second_scopes = set(OAuthAccessToken.objects.get(token=second["access_token"]).scope.split())
        self.assertEqual(second_scopes, {"openid", "experiment:read"})

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_refresh_rejected_outside_ceiling_does_not_revoke_token(self):
        # The zero-overlap rejection bounces the single request without revoking the
        # token: re-widening the ceiling lets the very same refresh token work again.
        self.confidential_application.scopes = ["experiment:read"]
        self.confidential_application.save()

        refresh_token = self._create_refreshable_token_pair("insight:read")
        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token.token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        rejected = self.post("/oauth/token/", refresh_data)
        self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(rejected.json()["error"], "invalid_grant")

        refresh_token.refresh_from_db()
        self.assertIsNone(refresh_token.revoked)

        self.confidential_application.scopes = ["experiment:read", "insight:read"]
        self.confidential_application.save()
        retry = self.post("/oauth/token/", refresh_data)
        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        retry_scopes = set(OAuthAccessToken.objects.get(token=retry.json()["access_token"]).scope.split())
        self.assertEqual(retry_scopes, {"insight:read"})

    def test_refresh_with_injected_code_does_not_escalate_scopes(self):
        """A refresh request that includes a `code` parameter from a broader-scope
        grant must NOT override the scopes inherited from the refresh token."""
        # Step 1: authorize with team-scoped access
        team_scoped_data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_teams": [self.team.id],
        }
        response = self.client.post("/oauth/authorize/", team_scoped_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        refresh_token = token_response.json()["refresh_token"]

        # Step 2: create a separate "all" scoped grant (simulating a broader authorization)
        all_scoped_data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_teams": [],
        }
        response2 = self.client.post("/oauth/authorize/", all_scoped_data)
        broad_code = response2.json()["redirect_to"].split("code=")[1].split("&")[0]

        # Step 3: refresh the team-scoped token but inject the broad-scope code
        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
            "code": broad_code,
        }
        refresh_response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)

        new_access_token = refresh_response.json()["access_token"]
        db_token = OAuthAccessToken.objects.get(token=new_access_token)
        self.assertEqual(db_token.scoped_teams, [self.team.id])

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_refresh_succeeds_when_only_scoped_teams_is_set(self):
        """scoped_teams and scoped_organizations are both nullable ArrayFields. Historically
        they could be set independently — a token scoped to a team often had
        scoped_organizations=None. Refresh should still succeed: the downstream permission
        checks (posthog/permissions.py, team_access_cache.py, Rust flag service) already
        treat None and [] as equivalent, so we only raise when BOTH are missing."""
        access_token = OAuthAccessToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token="test_legacy_access_token",
            expires=timezone.now() + timedelta(hours=1),
            scope="openid",
            scoped_teams=[self.team.id],
            scoped_organizations=None,
        )
        OAuthRefreshToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token="test_legacy_refresh_token",
            access_token=access_token,
            scoped_teams=[self.team.id],
            scoped_organizations=None,
        )

        refresh_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": "test_legacy_refresh_token",
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            },
        )
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)

        new_access_token_value = refresh_response.json()["access_token"]
        new_access_token = OAuthAccessToken.objects.get(token=new_access_token_value)
        self.assertEqual(new_access_token.scoped_teams, [self.team.id])
        self.assertIsNone(new_access_token.scoped_organizations)

    def test_revoked_refresh_token_invalidates_access_tokens(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        access_token = token_response.json()["access_token"]
        refresh_token = token_response.json()["refresh_token"]

        userinfo_response = self.client.get("/oauth/userinfo/", headers={"Authorization": f"Bearer {access_token}"})
        self.assertEqual(userinfo_response.status_code, status.HTTP_200_OK)

        revoke_data = {
            "token": refresh_token,
            "token_type_hint": "refresh_token",
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        revoke_response = self.post("/oauth/revoke/", revoke_data)
        self.assertEqual(revoke_response.status_code, status.HTTP_200_OK)

        db_refresh_token = OAuthRefreshToken.objects.get(token=refresh_token)
        self.assertIsNotNone(db_refresh_token.revoked)

        userinfo_response_after_revoke = self.client.get(
            "/oauth/userinfo/", headers={"Authorization": f"Bearer {access_token}"}
        )
        self.assertEqual(userinfo_response_after_revoke.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_client_credentials_required_for_confidential_clients(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data_no_secret = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "test_confidential_client_id",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.post("/oauth/token/", token_data_no_secret)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_wrong_client_credentials_rejected(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data_wrong_secret = {
            **self.base_token_body,
            "code": code,
            "client_secret": "wrong_secret",
        }

        response = self.post("/oauth/token/", token_data_wrong_secret)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_cannot_use_authorization_code_with_different_client(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data_different_client = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "test_public_client_id",
            "client_secret": "test_public_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.post("/oauth/token/", token_data_different_client)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_refresh_token_rotation_invalidates_old_token(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        old_refresh_token = token_response.json()["refresh_token"]

        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": old_refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        refresh_response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)
        new_refresh_token = refresh_response.json()["refresh_token"]

        self.assertNotEqual(old_refresh_token, new_refresh_token)

        # Within grace period, old token should still work and return the same new tokens
        retry_old_token_within_grace = self.post("/oauth/token/", refresh_data)
        self.assertEqual(retry_old_token_within_grace.status_code, status.HTTP_200_OK)
        self.assertEqual(retry_old_token_within_grace.json()["refresh_token"], new_refresh_token)

        # After grace period, old token should be invalid
        with time_machine.travel("2025-01-01 00:03:00", tick=False):  # 3 minutes later, beyond grace period
            retry_old_token_after_grace = self.post("/oauth/token/", refresh_data)
            self.assertEqual(retry_old_token_after_grace.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(retry_old_token_after_grace.json()["error"], "invalid_grant")

    def test_mixed_scoped_access_levels_rejected(self):
        data = {
            **self.base_authorization_post_body,
            "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
            "scoped_organizations": [str(self.organization.id)],
            "scoped_teams": [self.team.id],
        }
        serializer = OAuthAuthorizationSerializer(data=data, context={"user": self.user})

        self.assertFalse(serializer.is_valid())
        self.assertIn("scoped_teams", serializer.errors)

    def test_application_isolation_different_users(self):
        from posthog.models import Organization, OrganizationMembership, User

        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_user(email="other@test.com", password="password", first_name="Other")
        OrganizationMembership.objects.create(user=other_user, organization=other_org)

        self.client.force_login(other_user)

        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]
        grant = OAuthGrant.objects.get(code=code)
        self.assertEqual(grant.user, other_user)
        self.assertNotEqual(grant.user, self.user)

    def test_authorization_code_expires_correctly(self):
        with time_machine.travel("2025-01-01 00:00:00", tick=False) as frozen_time:
            response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
            code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

            frozen_time.shift(timedelta(minutes=6))

            token_data = {**self.base_token_body, "code": code}
            response = self.post("/oauth/token/", token_data)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["error"], "invalid_grant")

    def test_public_client_pkce_enforcement(self):
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertIn("error=invalid_request", redirect_to)

    def test_invalid_grant_type_rejected(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data = {
            **self.base_token_body,
            "code": code,
            "grant_type": "password",
        }

        response = self.post("/oauth/token/", token_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")

    @parameterized.expand(
        [
            ("get_header_allowed", "get", "header", "192.0.2.1", True, False, 200),
            ("get_header_blocked", "get", "header", "203.0.113.1", True, False, 403),
            ("post_header_allowed", "post", "header", "192.0.2.1", True, False, 200),
            ("post_header_blocked", "post", "header", "203.0.113.1", True, False, 403),
            ("get_query_blocked", "get", "query", "203.0.113.1", True, False, 403),
            ("post_body_allowed", "post", "body", "192.0.2.1", True, False, 200),
            ("post_body_blocked", "post", "body", "203.0.113.1", True, False, 403),
            ("disabled_policy", "get", "header", "203.0.113.1", False, False, 200),
            ("staff_impersonation", "get", "header", "203.0.113.1", True, True, 200),
        ]
    )
    @override_settings(IS_BEHIND_PROXY=False)
    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_userinfo_checks_token_principal_ip_policy(
        self,
        _name: str,
        method: str,
        transport: str,
        client_ip: str,
        enabled: bool,
        impersonated: bool,
        expected_status: int,
    ) -> None:
        self.client.logout()
        OrganizationIPRestrictions.objects.create(
            organization=self.organization, enabled=enabled, ip_restrictions=["192.0.2.0/24"]
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=self.confidential_application,
            token="userinfo_policy_test_token",
            scope="openid profile email",
            expires=timezone.now() + timedelta(hours=1),
            impersonated_by=User.objects.create_user(
                email="userinfo-staff@example.com", first_name="Verifier", password=None, is_staff=True
            )
            if impersonated
            else None,
        )
        headers = {"Authorization": f"Bearer {token.token}"} if transport == "header" else {}
        data = {"access_token": token.token} if transport in ("query", "body") else {}
        if method == "post":
            response = self.client.post(
                "/oauth/userinfo/",
                data=urlencode(data),
                content_type="application/x-www-form-urlencoded",
                headers=headers,
                REMOTE_ADDR=client_ip,
            )
        else:
            response = self.client.get("/oauth/userinfo/", data, headers=headers, REMOTE_ADDR=client_ip)

        self.assertEqual(response.status_code, expected_status)
        if expected_status == 200:
            self.assertEqual(response.json()["sub"], str(self.user.uuid))
            self.assertEqual(response.json()["email"], self.user.email)
        else:
            self.assertEqual(response.json()["code"], "ip_not_allowed")
            self.assertNotIn("email", response.json())
            self.assertNotIn("sub", response.json())

    def test_userinfo_endpoint_requires_valid_token(self):
        response = self.client.get("/oauth/userinfo/", headers={"Authorization": "Bearer invalid_token"})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_userinfo_endpoint_with_expired_token(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        access_token = token_response.json()["access_token"]

        db_token = OAuthAccessToken.objects.get(token=access_token)
        db_token.expires = timezone.now() - timedelta(hours=1)
        db_token.save()

        response = self.client.get("/oauth/userinfo/", headers={"Authorization": f"Bearer {access_token}"})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_redirect_uri_with_query_params_handled_safely(self):
        auth_data = {
            **self.base_authorization_post_body,
            "redirect_uri": "https://example.com/callback?redirect=https://evil.com",
        }

        response = self.client.post("/oauth/authorize/", auth_data)

        response_data = response.json()
        redirect_to = response_data.get("redirect_to", "")

        self.assertTrue(redirect_to.startswith("https://example.com/callback"))
        self.assertNotIn("https://evil.com", redirect_to.split("?")[0])

    def test_authorization_code_cannot_be_used_across_different_applications(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data_wrong_app = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "test_public_client_id",
            "client_secret": "test_public_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.post("/oauth/token/", token_data_wrong_app)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_pkce_strictly_enforced_for_public_clients(self):
        public_auth_data_no_pkce = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data_no_pkce)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertIn("error=invalid_request", redirect_to)
        self.assertIn("Code+challenge+required", redirect_to)

    def test_public_client_full_oauth_flow(self):
        # Public client authorization with PKCE
        public_auth_url = f"/oauth/authorize/?client_id=test_public_client_id&redirect_uri=https://example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(public_auth_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Post authorization approval for public client
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        # Token exchange for public client (no client secret)
        public_token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        token_response = self.post("/oauth/token/", public_token_data)
        self.assertEqual(token_response.status_code, status.HTTP_200_OK)

        # Verify we get all expected tokens
        token_data = token_response.json()
        self.assertIn("access_token", token_data)
        self.assertIn("refresh_token", token_data)
        self.assertIn("token_type", token_data)
        self.assertIn("expires_in", token_data)

    def test_public_client_refresh_token_flow(self):
        # Complete initial OAuth flow for public client
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_public_client_id",
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        refresh_token = token_response.json()["refresh_token"]

        # Use refresh token (public client doesn't need client secret)
        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "test_public_client_id",
        }

        refresh_response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)

        refresh_response_data = refresh_response.json()
        self.assertIn("access_token", refresh_response_data)
        self.assertIn("refresh_token", refresh_response_data)

        # Verify token rotation occurred
        self.assertNotEqual(refresh_response_data["refresh_token"], refresh_token)

    def test_public_client_cannot_use_client_secret_authentication(self):
        # Complete initial OAuth flow for public client
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        # Try to use client secret with public client (should still work but secret is ignored)
        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_public_client_id",
                "client_secret": "test_public_client_secret",  # This should be ignored
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        # Public client should still work even with client_secret provided
        self.assertEqual(token_response.status_code, status.HTTP_200_OK)

    def test_public_client_pkce_code_verifier_validation(self):
        # Complete authorization for public client
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        # Try to exchange code with wrong code_verifier
        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_public_client_id",
                "redirect_uri": "https://example.com/callback",
                "code_verifier": "wrong_verifier",
            },
        )

        self.assertEqual(token_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(token_response.json()["error"], "invalid_grant")

    def test_public_client_missing_pkce_fails_token_exchange(self):
        # Complete authorization for public client
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        # Try to exchange code without code_verifier
        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_public_client_id",
                "redirect_uri": "https://example.com/callback",
            },
        )

        self.assertEqual(token_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(token_response.json()["error"], "invalid_request")

    def test_public_client_userinfo_access(self):
        # Complete OAuth flow and get access token
        public_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid profile email",
        }

        response = self.client.post("/oauth/authorize/", public_auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_public_client_id",
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        access_token = token_response.json()["access_token"]

        # Use access token to access userinfo endpoint
        userinfo_response = self.client.get("/oauth/userinfo/", headers={"Authorization": f"Bearer {access_token}"})

        self.assertEqual(userinfo_response.status_code, status.HTTP_200_OK)
        userinfo_data = userinfo_response.json()

        # Verify expected user claims
        self.assertEqual(userinfo_data["sub"], str(self.user.uuid))
        self.assertEqual(userinfo_data["email"], self.user.email)

    def test_public_client_scoped_access(self):
        # Test public client with team-scoped access
        scoped_auth_data = {
            "client_id": "test_public_client_id",
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.TEAM.value,
            "scoped_organizations": [],
            "scoped_teams": [self.team.id],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", scoped_auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_public_client_id",
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)

        # Verify scoped access is preserved in token
        access_token = token_response.json()["access_token"]
        from posthog.models.oauth import OAuthAccessToken

        db_token = OAuthAccessToken.objects.get(token=access_token)
        self.assertEqual(db_token.scoped_teams, [self.team.id])

    def test_redirect_uri_exact_match_required_authorization(self):
        malicious_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback/malicious&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(malicious_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_redirect_uri_subdomain_attack_prevention(self):
        subdomain_attack_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://evil.example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(subdomain_attack_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_redirect_uri_with_fragments_rejected(self):
        fragment_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback%23fragment&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(fragment_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")

    @pytest.mark.skip(
        reason="django-oauth-toolkit 3.1.0 introduced case-insensitive hostname matching (PR #1508), "
        "violating RFC 9700. Tracked upstream: https://github.com/django-oauth/django-oauth-toolkit/pull/1632"
    )
    def test_redirect_uri_case_sensitivity(self):
        case_different_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://EXAMPLE.COM/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(case_different_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_redirect_uri_path_traversal_attack_prevention(self):
        path_traversal_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback/../admin&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(path_traversal_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_redirect_uri_query_parameter_checks_value(self):
        OAuthApplication.objects.create(
            name="App with Query Params",
            client_id="test_query_params_client",
            client_secret="test_query_params_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback?foo=bar",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )

        # Should work because it matches exactly
        redirect_uri = "https://example.com/callback?foo=bar"
        exact_match_url = f"/oauth/authorize/?client_id=test_query_params_client&redirect_uri={quote(redirect_uri)}&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(exact_match_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should fail because it has a different query parameter value for session
        different_param_redirect_uri = "https://example.com/callback?foo=baz"
        different_query_param_url = f"/oauth/authorize/?client_id=test_query_params_client&redirect_uri={quote(different_param_redirect_uri)}&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(different_query_param_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_redirect_uri_port_manipulation_attack(self):
        # Test that port manipulation is prevented
        port_attack_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com:8080/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(port_attack_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")
        self.assertEqual(response.json()["error_description"], "Mismatching redirect URI.")

    def test_redirect_uri_consistency_authorization_to_token(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_data = {
            **self.base_token_body,
            "code": code,
            "redirect_uri": "https://different.com/callback",  # Different from authorization
        }

        token_response = self.post("/oauth/token/", token_data)
        self.assertEqual(token_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(token_response.json()["error"], "invalid_request")

    def test_state_parameter_csrf_protection(self):
        state_value = "secure_random_state_12345"

        auth_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256&state={state_value}"

        response = self.client.get(auth_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        auth_data = {
            **self.base_authorization_post_body,
            "state": state_value,
        }

        response = self.client.post("/oauth/authorize/", auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertIn(f"state={state_value}", redirect_to)

        self.assertIn("code=", redirect_to)

    def test_state_parameter_preserved_in_error_responses(self):
        state_value = "error_state_preservation_test"

        # Use invalid client_id to trigger error
        auth_url = f"/oauth/authorize/?client_id=invalid_client&redirect_uri=https://example.com/callback&response_type=code&state={state_value}"

        response = self.client.get(auth_url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_state_parameter_with_special_characters(self):
        # Test that state parameter handles special characters properly
        state_value = "state_with_!@#$%^&*()_+-={}[]|\\:;\"'<>,.?/"

        auth_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256&state={state_value}"

        response = self.client.get(auth_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        auth_data = {
            **self.base_authorization_post_body,
            "state": state_value,
        }

        response = self.client.post("/oauth/authorize/", auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        # URL encoding might occur, so we check for the presence rather than exact match
        self.assertIn("state=", redirect_to)

    def test_missing_state_parameter_handling(self):
        auth_url = f"/oauth/authorize/?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"

        response = self.client.get(auth_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Complete authorization without state
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertIn("code=", redirect_to)
        self.assertNotIn("state=", redirect_to)

    def test_state_parameter_reuse(self):
        state_value = "reusable_state_value"

        auth_data = {
            **self.base_authorization_post_body,
            "state": state_value,
        }

        response1 = self.client.post("/oauth/authorize/", auth_data)
        self.assertEqual(response1.status_code, status.HTTP_200_OK)
        redirect_to1 = response1.json()["redirect_to"]
        self.assertIn(f"state={state_value}", redirect_to1)

        response2 = self.client.post("/oauth/authorize/", auth_data)
        self.assertEqual(response2.status_code, status.HTTP_200_OK)
        redirect_to2 = response2.json()["redirect_to"]
        self.assertIn(f"state={state_value}", redirect_to2)

    def test_state_parameter_length_limits(self):
        state_value = "a" * 2048

        auth_data = {
            **self.base_authorization_post_body,
            "state": state_value,
        }

        response = self.client.post("/oauth/authorize/", auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertIn("state=", redirect_to)

    def test_denial_preserves_state_parameter(self):
        state_value = "denial_test_state"

        auth_data = {
            **self.base_authorization_post_body,
            "allow": False,
            "state": state_value,
        }

        response = self.client.post("/oauth/authorize/", auth_data)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        redirect_to = response.json()["redirect_to"]
        self.assertIn("error=access_denied", redirect_to)
        self.assertIn(f"state={state_value}", redirect_to)

    def test_nonce_uniqueness_validation(self):
        nonce_value = "test_nonce_12345"

        auth_data_with_nonce = {**self.base_authorization_post_body, "nonce": nonce_value, "scope": "openid"}

        response1 = self.client.post("/oauth/authorize/", auth_data_with_nonce)
        self.assertEqual(response1.status_code, status.HTTP_200_OK)

        code1 = response1.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response1 = self.post("/oauth/token/", {**self.base_token_body, "code": code1})
        self.assertEqual(token_response1.status_code, status.HTTP_200_OK)

        response2 = self.client.post("/oauth/authorize/", auth_data_with_nonce)
        self.assertEqual(response2.status_code, status.HTTP_200_OK)

        code2 = response2.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response2 = self.post("/oauth/token/", {**self.base_token_body, "code": code2})
        self.assertEqual(token_response2.status_code, status.HTTP_200_OK)

    def test_access_token_isolation_between_applications(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        access_token = token_response.json()["access_token"]

        other_app = OAuthApplication.objects.create(
            name="Other Test App",
            client_id="other_test_client_id",
            client_secret="other_test_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://other.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )

        db_token = OAuthAccessToken.objects.get(token=access_token)
        self.assertEqual(db_token.application, self.confidential_application)
        self.assertNotEqual(db_token.application, other_app)

    def test_token_leakage_in_error_responses(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        access_token = token_response.json()["access_token"]

        invalid_requests = [
            {"grant_type": "invalid_grant", "token": access_token},
            {"client_id": "invalid_client", "token": access_token},
        ]

        for invalid_request in invalid_requests:
            response = self.post("/oauth/token/", invalid_request)
            response_text = response.content.decode()
            self.assertNotIn(access_token, response_text)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_refresh_token_reuse_within_grace_period(self):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        old_refresh_token = token_response.json()["refresh_token"]

        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": old_refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        first_refresh_response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(first_refresh_response.status_code, status.HTTP_200_OK)
        new_refresh_token = first_refresh_response.json()["refresh_token"]
        new_access_token = first_refresh_response.json()["access_token"]

        # Reuse old refresh token within grace period (2 minutes by default)
        with time_machine.travel("2025-01-01 00:01:00", tick=False):
            reuse_response = self.post("/oauth/token/", refresh_data)
            self.assertEqual(reuse_response.status_code, status.HTTP_200_OK)

            self.assertEqual(reuse_response.json()["refresh_token"], new_refresh_token)
            self.assertEqual(reuse_response.json()["access_token"], new_access_token)

    @parameterized.expand([("by_its_client", True), ("by_another_client", False)])
    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_refresh_token_reuse_after_grace_period_revokes_token_family(self, _name: str, by_its_client: bool):
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        old_refresh_token = token_response.json()["refresh_token"]

        # Use refresh token for the first time
        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": old_refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        first_refresh_response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(first_refresh_response.status_code, status.HTTP_200_OK)
        new_refresh_token = first_refresh_response.json()["refresh_token"]

        presenting_client = (
            {}
            if by_its_client
            else {"client_id": self.public_application.client_id, "client_secret": "test_public_client_secret"}
        )

        # Try to reuse old refresh token after grace period (2 minutes by default)
        with time_machine.travel("2025-01-01 00:03:00", tick=False):
            reuse_response = self.post("/oauth/token/", {**refresh_data, **presenting_client})
            self.assertEqual(reuse_response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(reuse_response.json()["error"], "invalid_grant")

            new_token_db = OAuthRefreshToken.objects.get(token=new_refresh_token)
            self.assertEqual(new_token_db.revoked is not None, by_its_client)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_refresh_token_reuse_detection_query_count_is_constant_in_family_size(self):
        # A rotating client grows its token family by one row per refresh, so a long-lived
        # session can sit on a family of hundreds. Detecting reuse of a stale token must
        # revoke the family in a constant number of queries, not one loop per member.
        refresh_data = {
            "grant_type": "refresh_token",
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        for historical_members in (0, 5, 15):
            response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
            code = response.json()["redirect_to"].split("code=")[1].split("&")[0]
            token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
            stale_refresh_token = token_response.json()["refresh_token"]

            first_refresh_response = self.post("/oauth/token/", {**refresh_data, "refresh_token": stale_refresh_token})
            self.assertEqual(first_refresh_response.status_code, status.HTTP_200_OK)
            live_refresh_token = first_refresh_response.json()["refresh_token"]
            live_access_token = first_refresh_response.json()["access_token"]

            family = OAuthRefreshToken.objects.get(token=live_refresh_token).token_family
            for i in range(historical_members):
                OAuthRefreshToken.objects.create(
                    user=self.user,
                    application=self.confidential_application,
                    token=f"historical_rt_{family}_{i}",
                    token_family=family,
                    revoked=timezone.now(),
                )

            # Present the stale token after the grace period: reuse detection fires and
            # the whole family is revoked. The query count must not scale with family size.
            with time_machine.travel("2025-01-01 00:10:00", tick=False):
                with self.assertNumQueries(FuzzyInt(12, 16)):
                    reuse_response = self.post("/oauth/token/", {**refresh_data, "refresh_token": stale_refresh_token})
                self.assertEqual(reuse_response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(reuse_response.json()["error"], "invalid_grant")

                self.assertEqual(OAuthRefreshToken.objects.filter(token_family=family, revoked__isnull=True).count(), 0)
                self.assertFalse(OAuthAccessToken.objects.filter(token=live_access_token).exists())

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_multiple_refresh_token_rotations_preserve_token_family(self):
        # Get initial tokens
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        initial_refresh_token = token_response.json()["refresh_token"]

        # Get the token family UUID from the initial refresh token
        initial_token_db = OAuthRefreshToken.objects.get(token=initial_refresh_token)
        token_family = initial_token_db.token_family

        refresh_tokens = [initial_refresh_token]

        # Perform multiple refresh token rotations
        for _ in range(5):
            refresh_data = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_tokens[-1],
                "client_id": self.confidential_application.client_id,
                "client_secret": "test_confidential_client_secret",
            }

            refresh_response = self.post("/oauth/token/", refresh_data)
            self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)

            new_refresh_token = refresh_response.json()["refresh_token"]
            refresh_tokens.append(new_refresh_token)

            # Verify the new token has the same token family
            new_token_db = OAuthRefreshToken.objects.get(token=new_refresh_token)
            self.assertEqual(new_token_db.token_family, token_family)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_concurrent_refresh_token_requests_within_grace_period(self):
        # Get initial tokens
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        old_refresh_token = token_response.json()["refresh_token"]

        # Use refresh token for the first time
        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": old_refresh_token,
            "client_id": self.confidential_application.client_id,
            "client_secret": "test_confidential_client_secret",
        }

        first_refresh_response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(first_refresh_response.status_code, status.HTTP_200_OK)
        first_new_tokens = first_refresh_response.json()

        # Simulate concurrent request with the same old refresh token within grace period
        with time_machine.travel("2025-01-01 00:00:30", tick=False):  # 30 seconds later
            concurrent_response = self.post("/oauth/token/", refresh_data)
            self.assertEqual(concurrent_response.status_code, status.HTTP_200_OK)

            # Should return the same tokens as the first refresh
            self.assertEqual(concurrent_response.json()["refresh_token"], first_new_tokens["refresh_token"])
            self.assertEqual(concurrent_response.json()["access_token"], first_new_tokens["access_token"])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_refresh_token_reuse_with_different_client_fails(self):
        # Get initial tokens for first application
        response = self.client.post("/oauth/authorize/", self.base_authorization_post_body)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        refresh_token = token_response.json()["refresh_token"]

        # Try to use refresh token with a different client
        refresh_data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.public_application.client_id,
            "client_secret": "test_public_client_secret",
        }

        response = self.post("/oauth/token/", refresh_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    @parameterized.expand(
        [("with_trailing_slash", "/oauth/authorize/"), ("without_trailing_slash", "/oauth/authorize")]
    )
    @patch("posthog.api.oauth.views.render_template")
    def test_unknown_scope_renders_consent_instead_of_rejecting(self, _name: str, path: str, mock_render):
        # Both paths reach the same validator, and neither errors: an unknown scope is
        # dropped so the user still reaches consent rather than a redirect carrying
        # error=invalid_scope. Regression guard for the retired-scope breakage.
        mock_render.return_value = HttpResponse(status=status.HTTP_200_OK)
        url = f"{path}?client_id=test_confidential_client_id&redirect_uri=https://example.com/callback&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256&scope=invalid_scope_name"

        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_render.assert_called_once()

    # --- Per-application scope ceiling (OAuthApplication.scopes) ---

    def _set_ceiling(self, *scopes: str) -> None:
        self.confidential_application.scopes = list(scopes)
        self.confidential_application.save()

    def _authorize_post(self, scope: str):
        body = {**self.base_authorization_post_body, "scope": scope}
        return self.client.post("/oauth/authorize/", body)

    def test_authorize_drops_scope_outside_app_ceiling(self):
        # The consent-screen path, which first-party apps skip. Asserts on the minted
        # grant rather than the rendered ceiling: grantable_scopes is derived from the
        # app alone, so asserting on it would pass even if clamping stopped working.
        self._set_ceiling("experiment:read", "dashboard:read")
        self.confidential_application.optional_scopes = ["dashboard:read"]
        self.confidential_application.save()

        response = self._authorize_post("experiment:read dashboard:read insight:write")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        code = parse_qs(urlparse(response.json()["redirect_to"]).query)["code"][0]
        granted = set(OAuthGrant.objects.get(code=code).scope.split())
        self.assertNotIn("insight:write", granted)
        self.assertEqual(granted, {"experiment:read", "dashboard:read"})

    def test_token_response_reports_the_clamped_scope(self):
        # RFC 6749 section 3.3: when the granted scope differs from the request the token
        # response MUST report what was actually granted. Silent clamping is only safe
        # because a client can read the real set back here.
        self._set_ceiling("experiment:read")

        response = self._authorize_post("experiment:read insight:write")
        code = parse_qs(urlparse(response.json()["redirect_to"]).query)["code"][0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": "test_confidential_client_id",
                "client_secret": "test_confidential_client_secret",
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        self.assertNotIn("insight:write", token_response.json()["scope"].split())
        self.assertIn("experiment:read", token_response.json()["scope"].split())

    def test_authorize_accepts_full_grant_of_app_ceiling(self):
        # Without optional_scopes every ceiling scope is required, so a grant that
        # includes the whole ceiling succeeds.
        self._set_ceiling("experiment:read", "dashboard:read")
        response = self._authorize_post("experiment:read dashboard:read")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertNotIn("error=invalid_scope", redirect_to)
        self.assertIn("code=", redirect_to)

    def test_authorize_empty_ceiling_falls_back_to_unprivileged(self):
        # confidential_application.scopes defaults to [] -> broad default
        # (UNPRIVILEGED_SCOPES), so experiment:read passes.
        response = self._authorize_post("experiment:read")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertNotIn("error=invalid_scope", redirect_to)
        self.assertIn("code=", redirect_to)

    def test_authorize_oidc_and_introspection_bypass_app_ceiling(self):
        # OIDC + introspection are identity / token-management scopes, not
        # resource permissions; they pass regardless of the per-app ceiling.
        self._set_ceiling("experiment:read")
        response = self._authorize_post("openid profile email introspection experiment:read")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertNotIn("error=invalid_scope", redirect_to)
        self.assertIn("code=", redirect_to)

    def _create_first_party_app_with_ceiling(self, *scopes: str) -> OAuthApplication:
        return OAuthApplication.objects.create(
            name="First Party App",
            client_id="first_party_narrow_client_id",
            client_secret="first_party_narrow_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
            is_first_party=True,
            scopes=list(scopes),
        )

    def _first_party_authorize_grant(self, app: OAuthApplication, scope: str) -> OAuthGrant:
        url = self.replace_param_in_url(self.base_authorization_url, "client_id", app.client_id)
        response = self.client.get(f"{url}&scope={scope}")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        location = response["Location"]
        self.assertNotIn("error=invalid_scope", location)
        self.assertIn("code=", location)
        code = parse_qs(urlparse(location).query)["code"][0]
        return OAuthGrant.objects.get(code=code)

    @patch("posthog.api.oauth.views.security_access_refused", return_value=True)
    def test_authorize_still_grants_a_blocked_identity_scopes_without_the_gateway(self, mock_blocked):
        app = self._create_first_party_app_with_ceiling("insight:read")

        grant = self._first_party_authorize_grant(app, "insight:read")

        self.assertEqual(set(grant.scope.split()), {"insight:read"})
        mock_blocked.assert_not_called()

    @patch("posthog.api.oauth.views.security_access_refused", return_value=True)
    def test_authorize_post_refuses_a_blocked_identity_a_gateway_scope(self, mock_blocked):
        # The only caller passing scopes as a raw string, so it is what proves the
        # normalisation: a bare set() would intersect nothing.
        app = self._create_first_party_app_with_ceiling("insight:read", "llm_gateway:read")

        response = self.client.post(
            "/oauth/authorize/",
            {
                **self.base_authorization_post_body,
                "client_id": app.client_id,
                "scope": "insight:read llm_gateway:read",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertFalse(OAuthGrant.objects.filter(application=app).exists())

    @patch("posthog.api.oauth.views.security_access_refused", return_value=True)
    def test_authorize_post_refuses_a_blocked_identity_a_wildcard_scope(self, mock_blocked):
        # An app with no ceiling keeps `*` verbatim, the shape a self-registered
        # client has, and the legacy gateway authenticates it.
        app = self._create_first_party_app_with_ceiling()

        response = self.client.post(
            "/oauth/authorize/",
            {**self.base_authorization_post_body, "client_id": app.client_id, "scope": "*"},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        self.assertFalse(OAuthGrant.objects.filter(application=app).exists())

    @patch("posthog.api.oauth.views.security_access_refused", return_value=False)
    def test_authorize_asks_about_every_organization_the_grant_reaches(self, mock_blocked):
        # An unscoped first-party grant reaches every organization its user belongs
        # to, so a ban naming one of them has to be asked about.
        app = self._create_first_party_app_with_ceiling("llm_gateway:read")
        url = self.replace_param_in_url(self.base_authorization_url, "client_id", app.client_id)

        self.client.get(f"{url}&scope=llm_gateway:read")

        subject = mock_blocked.call_args.args[0]
        self.assertIn(str(self.organization.id), subject.organization_ids)
        self.assertEqual(subject.user_uuid, str(self.user.uuid))

    @patch("posthog.api.oauth.views.security_access_refused", return_value=False)
    def test_authorize_post_carries_the_grants_own_organization_scoping(self, mock_blocked):
        # Without this the grant's organizations never reach the access rules, so a ban
        # keyed on one silently matches nothing at issuance.
        app = self._create_first_party_app_with_ceiling("llm_gateway:read")

        self.client.post(
            "/oauth/authorize/",
            {
                **self.base_authorization_post_body,
                "client_id": app.client_id,
                "scope": "llm_gateway:read",
                "access_level": OAuthApplicationAccessLevel.ORGANIZATION.value,
                "scoped_organizations": [str(self.organization.id)],
            },
        )

        self.assertEqual(mock_blocked.call_args.args[0].organization_ids, (str(self.organization.id),))

    @patch("posthog.api.oauth.views.security_access_refused", return_value=True)
    def test_authorize_post_still_grants_scopes_without_a_gateway_scope(self, mock_blocked):
        app = self._create_first_party_app_with_ceiling("insight:read")

        response = self.client.post(
            "/oauth/authorize/",
            {**self.base_authorization_post_body, "client_id": app.client_id, "scope": "insight:read"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        mock_blocked.assert_not_called()

    @patch("posthog.api.oauth.views.security_access_refused", return_value=False)
    def test_authorize_asks_the_access_rules_for_the_gateway_scope(self, check: MagicMock) -> None:
        app = self._create_first_party_app_with_ceiling("insight:read", "llm_gateway:read")

        grant = self._first_party_authorize_grant(app, "insight:read llm_gateway:read")

        self.assertIn("llm_gateway:read", grant.scope.split())
        check.assert_called_once()
        subject, surface = check.call_args.args
        self.assertEqual(surface, SecuritySurface.AI_GATEWAY)
        self.assertEqual(subject.user_uuid, str(self.user.uuid))
        self.assertEqual(subject.email, self.user.email)
        self.assertEqual(check.call_args.kwargs, {"call_site": "oauth_authorize"})

    @patch("posthog.api.oauth.views.security_access_refused", return_value=True)
    def test_authorize_refuses_the_gateway_scope_when_an_access_rule_refuses(self, check: MagicMock) -> None:
        app = self._create_first_party_app_with_ceiling("insight:read", "llm_gateway:read")
        url = self.replace_param_in_url(self.base_authorization_url, "client_id", app.client_id)

        response = self.client.get(f"{url}&scope=insight:read llm_gateway:read")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        self.assertEqual(response.json()["error_description"], WIZARD_BLOCKED_DETAIL)
        self.assertFalse(OAuthGrant.objects.filter(application=app).exists())

    @patch("posthog.api.oauth.views.security_access_refused", side_effect=RuntimeError("boom"))
    def test_authorize_grants_the_gateway_scope_when_the_access_check_raises(self, shadow: MagicMock) -> None:
        app = self._create_first_party_app_with_ceiling("insight:read", "llm_gateway:read")

        grant = self._first_party_authorize_grant(app, "insight:read llm_gateway:read")

        self.assertIn("llm_gateway:read", grant.scope.split())
        shadow.assert_called_once()

    def test_authorize_wildcard_narrowed_to_seeded_ceiling(self):
        # A `*` request against a seeded ceiling is narrowed to the resolved ceiling
        # rather than rejected. First-party apps skip consent, so the grant is the
        # cleanest place to observe the narrowed scope set.
        app = self._create_first_party_app_with_ceiling("experiment:read", "dashboard:read")
        grant = self._first_party_authorize_grant(app, "*")
        self.assertEqual(set(grant.scope.split()), {"experiment:read", "dashboard:read"})
        self.assertNotIn("*", grant.scope.split())

    def test_authorize_wildcard_narrowed_ceiling_includes_privileged_scope(self):
        # A `@default` ceiling with a privileged extra: narrowing grants the extra too.
        app = self._create_first_party_app_with_ceiling("@default", "llm_gateway:read")
        grant = self._first_party_authorize_grant(app, "*")
        granted = set(grant.scope.split())
        self.assertIn("llm_gateway:read", granted)
        self.assertIn("insight:read", granted)
        self.assertNotIn("*", granted)
        self.assertNotIn("@default", granted)

    def test_authorize_wildcard_never_grants_star_listed_in_ceiling(self):
        # A ceiling that literally lists `*` must not grant `*` back on a `*` request:
        # `*` is never grantable under an explicit ceiling. Only the real scopes remain.
        app = self._create_first_party_app_with_ceiling("experiment:read", "*")
        grant = self._first_party_authorize_grant(app, "*")
        granted = set(grant.scope.split())
        self.assertNotIn("*", granted)
        self.assertEqual(granted, {"experiment:read"})

    @parameterized.expand(
        [
            # A scope retired from APIScopeObject stops being grantable under every ceiling
            # at once. Failing the whole request locked out clients that still send the old
            # list, which have no way to discover the narrower per-app set before asking.
            ("retired_scope_under_empty_ceiling", [], "experiment:read agents:read", {"experiment:read"}),
            (
                "scope_outside_seeded_ceiling",
                ["experiment:read", "dashboard:read"],
                "experiment:read insight:write",
                {"experiment:read"},
            ),
            ("hidden_scope_under_empty_ceiling", [], "experiment:read wizard_session:read", {"experiment:read"}),
        ]
    )
    def test_authorize_clamps_ungrantable_scopes(self, _name, ceiling, requested, expected):
        app = self._create_first_party_app_with_ceiling(*ceiling)
        grant = self._first_party_authorize_grant(app, requested)
        self.assertEqual(set(grant.scope.split()), expected)

    def test_authorize_clamping_captures_event_on_the_consent_grant(self):
        # The event fires where the grant is minted, so the consent path is covered.
        # Capturing on the GET instead would both miss a direct POST and count
        # authorizations the user went on to abandon.
        self._set_ceiling("experiment:read")
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self._authorize_post("experiment:read insight:write")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        clamped = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_scopes_clamped"]
        self.assertEqual(len(clamped), 1)
        props = clamped[0].kwargs["properties"]
        self.assertEqual(props["dropped_scopes"], ["insight:write"])
        self.assertEqual(props["granted_scope_count"], 1)
        self.assertEqual(props["app_id"], str(self.confidential_application.pk))
        self.assertEqual(props["client_name"], self.confidential_application.name)
        self.assertEqual(props["registration_type"], "manual")
        self.assertEqual(props["is_verified"], self.confidential_application.is_verified)
        self.assertEqual(props["is_first_party"], self.confidential_application.is_first_party)

    def test_authorize_rendering_consent_captures_no_clamping_event(self):
        # Rendering the consent screen grants nothing, so an authorization the user
        # never completes must not inflate the clamping numbers.
        self._set_ceiling("experiment:read")
        with patch("posthog.api.oauth.views.render_template", return_value=HttpResponse("")):
            with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
                response = self.client.get(f"{self.base_authorization_url}&scope=experiment:read insight:write")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        clamped = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_scopes_clamped"]
        self.assertEqual(clamped, [])

    def test_authorize_within_ceiling_captures_no_clamping_event(self):
        self._set_ceiling("experiment:read")
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self._authorize_post("experiment:read")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        clamped = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_scopes_clamped"]
        self.assertEqual(clamped, [])

    def test_read_only_consent_under_a_write_ceiling_grants_read(self):
        # The consent screen's read-only toggle downgrades `insight:write` to
        # `insight:read`. A ceiling naming only the write half must still admit it,
        # or the user is told they granted read access and the token carries nothing.
        # `insight:write` is optional here because a required scope cannot be
        # deselected at consent, so the toggle is only reachable for optional ones.
        self._set_ceiling("experiment:read")
        self.confidential_application.optional_scopes = ["insight:write"]
        self.confidential_application.save()

        response = self._authorize_post("experiment:read insight:read")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        code = parse_qs(urlparse(response.json()["redirect_to"]).query)["code"][0]
        self.assertEqual(set(OAuthGrant.objects.get(code=code).scope.split()), {"experiment:read", "insight:read"})

    def test_authorize_wildcard_narrowing_captures_event(self):
        self._set_ceiling("experiment:read")
        with patch("posthog.api.oauth.views.render_template", return_value=HttpResponse("")):
            with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
                response = self.client.get(f"{self.base_authorization_url}&scope=*")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        narrowed = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_wildcard_scopes_narrowed"]
        self.assertEqual(len(narrowed), 1)
        props = narrowed[0].kwargs["properties"]
        self.assertEqual(props["client_name"], self.confidential_application.name)
        self.assertEqual(props["is_first_party"], self.confidential_application.is_first_party)
        self.assertEqual(props["narrowed_scope_count"], 1)
        rejected = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_authorization_rejected"]
        self.assertEqual(rejected, [])

    def test_authorize_wildcard_empty_ceiling_does_not_narrow_or_capture(self):
        # Empty ceiling keeps the legacy `*` grandfathering: `*` is accepted verbatim
        # and no narrowing event fires. POST grants it directly.
        with patch("posthog.api.oauth.views.render_template", return_value=HttpResponse("")):
            with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
                get_response = self.client.get(f"{self.base_authorization_url}&scope=*")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK)
        narrowed = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_wildcard_scopes_narrowed"]
        self.assertEqual(narrowed, [])

        post_response = self._authorize_post("*")
        self.assertEqual(post_response.status_code, status.HTTP_200_OK)
        self.assertNotIn("error=invalid_scope", post_response.json()["redirect_to"])

    def test_authorize_get_passes_wildcard_read_scopes_to_consent_page(self):
        with patch("posthog.api.oauth.views.render_template", return_value=HttpResponse("")) as mock_render:
            response = self.client.get(f"{self.base_authorization_url}&scope=*")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        wildcard_reads = mock_render.call_args.kwargs["context"]["oauth_application"]["wildcard_read_scopes"]
        self.assertIn("insight:read", wildcard_reads)
        self.assertIn("batch_import:read", wildcard_reads)
        self.assertNotIn("llm_gateway:read", wildcard_reads)
        self.assertNotIn("wizard_session:read", wildcard_reads)
        self.assertIn("metrics:read", wildcard_reads)
        self.assertFalse(any(scope.endswith(":write") for scope in wildcard_reads))

    @parameterized.expand(
        [
            # Existing clients (the PostHog Desktop CLI today) still send scope=*
            # against apps that have no explicit ceiling. Until wildcard retirement
            # (#60342) lands, those broad-default apps keep accepting it.
            ("manual", None, {"*"}),
            ("dcr", "is_dcr_client", set(UNPRIVILEGED_SCOPES)),
            ("cimd", "is_cimd_client", set(UNPRIVILEGED_SCOPES)),
        ]
    )
    def test_authorize_wildcard_under_empty_app_ceiling(self, _name, registration_field, expected_scopes):
        if registration_field:
            setattr(self.confidential_application, registration_field, True)
            self.confidential_application.save()

        response = self._authorize_post("*")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        redirect_to = response.json()["redirect_to"]
        self.assertNotIn("error=invalid_scope", redirect_to)
        code = parse_qs(urlparse(redirect_to).query)["code"][0]

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})

        self.assertEqual(token_response.status_code, status.HTTP_200_OK, token_response.content)
        self.assertEqual(set(token_response.json()["scope"].split()), expected_scopes)

    # --- Required vs. optional scopes (OAuthApplication.optional_scopes) ---

    def _set_scope_split(self, required: list[str], optional: list[str]) -> None:
        self.confidential_application.scopes = required
        self.confidential_application.optional_scopes = optional
        self.confidential_application.save()

    @parameterized.expand(
        [
            ("grants_required_plus_optional", "experiment:read dashboard:read", status.HTTP_200_OK),
            ("allows_dropping_optional", "experiment:read", status.HTTP_200_OK),
            ("rejects_missing_required", "dashboard:read", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_authorize_post_with_scope_split(self, _name, granted_scope, expected_status):
        self._set_scope_split(["experiment:read"], ["dashboard:read"])
        response = self._authorize_post(granted_scope)
        self.assertEqual(response.status_code, expected_status)
        if expected_status == status.HTTP_200_OK:
            self.assertIn("code=", response.json()["redirect_to"])
        else:
            body = response.json()
            self.assertEqual(body["error"], "invalid_scope")
            self.assertIn("experiment:read", body["error_description"])

    def test_scopes_without_optional_are_all_required(self):
        # Every explicit ceiling scope is required and locked at consent; dropping one
        # 400s. The consent UI force-includes all required scopes, so only a raw
        # partial POST that bypasses it reaches this rejection.
        self._set_ceiling("experiment:read", "dashboard:read")
        self.assertEqual(self.confidential_application.required_scopes, ["experiment:read", "dashboard:read"])
        response = self._authorize_post("dashboard:read")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        body = response.json()
        self.assertEqual(body["error"], "invalid_scope")
        self.assertIn("experiment:read", body["error_description"])

    @parameterized.expand([("first_party",), ("auto_approval",)])
    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_skipped_consent_waits_for_a_recent_sign_in_then_completes_on_reload(self, grant_path):
        self.client.force_login(self.user)
        url = f"{self.base_authorization_url}&state=request-state-123"
        if grant_path == "first_party":
            self.confidential_application.is_first_party = True
            self.confidential_application.save()
        else:
            self._set_scope_split(["experiment:read"], [])
            OAuthAccessToken.objects.create(
                application=self.confidential_application,
                user=self.user,
                token="at_auto_approval_stale_session",
                expires=timezone.now() + timedelta(days=1),
                scope="experiment:read",
                scoped_teams=[self.team.id],
                scoped_organizations=None,
            )
            url += "&scope=experiment:read&approval_prompt=auto"

        with time_machine.travel(
            timezone.now() + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False
        ):
            stale_response = self.client.get(url)

            session = self.client.session
            session[settings.SESSION_LAST_REAUTH_AT_KEY] = time.time()
            session.save()
            reloaded_response = self.client.get(url)

        self.assertEqual(stale_response.status_code, status.HTTP_200_OK)
        self.assertIs(stale_response.context["posthog_app_context"]["oauth_reauthentication_required"], True)

        self.assertEqual(reloaded_response.status_code, status.HTTP_302_FOUND)
        query = parse_qs(urlparse(reloaded_response["Location"]).query)
        self.assertEqual(query["state"], ["request-state-123"])
        self.assertEqual(OAuthGrant.objects.get(code=query["code"][0]).code_challenge, self.code_challenge)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_auto_approval_skipped_when_request_omits_required_scope(self):
        # An existing token covering the (optional-only) request must not auto-approve
        # below the required floor; the consent screen handles granting the full set.
        self._set_scope_split(["experiment:read"], ["dashboard:read"])
        OAuthAccessToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token="at_auto_approval_optional_only",
            expires=timezone.now() + timedelta(hours=1),
            scope="dashboard:read",
            scoped_teams=[self.team.id],
            scoped_organizations=None,
        )
        with patch("posthog.api.oauth.views.render_template", return_value=HttpResponse("")) as mock_render:
            response = self.client.get(f"{self.base_authorization_url}&scope=dashboard:read&approval_prompt=auto")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_render.assert_called_once()

    @parameterized.expand(
        [
            ("team", None, None),
            ("team", "{ }", "{ }"),
            ("organization", "invalid", "invalid"),
        ]
    )
    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_auto_approval_inherits_token_access_instead_of_query_parameters(
        self, access_level: str, teams_param: str | None, orgs_param: str | None
    ) -> None:
        scoped_teams = [self.team.id] if access_level == "team" else []
        scoped_organizations = [str(self.organization.id)] if access_level == "organization" else []
        self._set_scope_split(["experiment:read"], [])
        OAuthAccessToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token=f"existing_{access_level}_token",
            expires=timezone.now() + timedelta(hours=1),
            scope="experiment:read",
            scoped_teams=scoped_teams,
            scoped_organizations=scoped_organizations,
        )

        url = f"{self.base_authorization_url}&scope=experiment:read&approval_prompt=auto"
        if teams_param is not None and orgs_param is not None:
            url += f"&scoped_teams={quote(teams_param)}&scoped_organizations={quote(orgs_param)}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        code = parse_qs(urlparse(response["Location"]).query)["code"][0]
        grant = OAuthGrant.objects.get(code=code)
        self.assertEqual(grant.scoped_teams, scoped_teams)
        self.assertEqual(grant.scoped_organizations, scoped_organizations)

        token_response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        token_data = token_response.json()
        self.assertEqual(token_data["scoped_teams"], scoped_teams)
        self.assertEqual(token_data["scoped_organizations"], scoped_organizations)

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_auto_approval_holds_for_required_scopes_stored_under_old_names(self) -> None:
        # The app's required scopes still name `stamphog:read`; the request and the existing token
        # use the new name. Comparing raw names would show the consent screen again.
        self._set_scope_split(["stamphog:read"], [])
        OAuthAccessToken.objects.create(
            application=self.confidential_application,
            user=self.user,
            token="existing_renamed_scope_token",
            expires=timezone.now() + timedelta(hours=1),
            scope="code_review_approval:read",
            scoped_teams=[self.team.id],
            scoped_organizations=[],
        )

        response = self.client.get(f"{self.base_authorization_url}&scope=stamphog:read&approval_prompt=auto")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        code = parse_qs(urlparse(response["Location"]).query)["code"][0]
        self.assertEqual(OAuthGrant.objects.get(code=code).scope, "code_review_approval:read")

    def test_authorize_get_passes_required_scopes_to_consent_page(self):
        self._set_scope_split(["experiment:read"], ["dashboard:read"])
        with patch("posthog.api.oauth.views.render_template", return_value=HttpResponse("")) as mock_render:
            response = self.client.get(f"{self.base_authorization_url}&scope=experiment:read%20dashboard:read")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        context = mock_render.call_args.kwargs["context"]
        self.assertEqual(context["oauth_application"]["required_scopes"], ["experiment:read"])

    def test_refresh_keeps_optional_scope_within_combined_ceiling(self):
        self._set_scope_split(["experiment:read"], ["dashboard:read"])
        refresh_token = self._create_refreshable_token_pair("experiment:read dashboard:read")
        self.assertEqual(self._refresh_and_get_scopes(refresh_token), {"experiment:read", "dashboard:read"})

    def test_authorize_never_rejects_on_scope_grounds(self):
        # `/authorize` no longer emits invalid_scope: the out-of-ceiling scope is dropped
        # and the grant proceeds with what survived, instead of failing the whole request.
        self._set_ceiling("experiment:read")
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self._authorize_post("experiment:read insight:write")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("error=invalid_scope", response.json()["redirect_to"])
        rejected = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "oauth_authorization_rejected"]
        self.assertEqual(rejected, [])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_token_endpoint_with_json_payload(self):
        grant = OAuthGrant.objects.create(
            application=self.confidential_application,
            user=self.user,
            code="test_json_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[],
            scoped_teams=[],
        )

        token_data = {
            "grant_type": "authorization_code",
            "code": grant.code,
            "client_id": "test_confidential_client_id",
            "client_secret": "test_confidential_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
        }

        response = self.client.post(
            "/oauth/token/",
            data=token_data,
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()
        self.assertIn("access_token", response_data)
        self.assertIn("refresh_token", response_data)
        self.assertIn("token_type", response_data)
        self.assertIn("scoped_organizations", response_data)
        self.assertIn("scoped_teams", response_data)
        self.assertEqual(response_data["token_type"], "Bearer")
        self.assertEqual(response_data["scoped_organizations"], [])
        self.assertEqual(response_data["scoped_teams"], [])

    def test_token_endpoint_with_invalid_json_payload(self):
        response = self.client.post(
            "/oauth/token/",
            data="invalid json{{{",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response_data = response.json()
        self.assertEqual(response_data["error"], "invalid_request")
        self.assertIn("Invalid JSON", response_data["error_description"])

    @parameterized.expand(
        [
            ("array", "[]"),
            ("null", "null"),
            ("string", '"authorization_code"'),
            ("number", "1"),
            ("non_string_value", '{"grant_type": "authorization_code", "client_id": {"nested": "object"}}'),
        ]
    )
    def test_token_endpoint_rejects_json_payloads_that_are_not_string_objects(self, _name: str, body: str):
        response = self.client.post("/oauth/token/", data=body, content_type="application/json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")

    def test_token_endpoint_rejects_deeply_nested_json_payload(self):
        # json.loads raises RecursionError, not JSONDecodeError, once nesting exceeds the
        # interpreter's recursion limit -- a second parser failure mode the shape guard above
        # must also turn into a 400 rather than an unhandled 500.
        body = '{"a":' + "[" * 10000 + "]" * 10000 + "}"
        response = self.client.post("/oauth/token/", data=body, content_type="application/json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_request")

    def _create_access_and_refresh_tokens(self, scopes: str = "openid") -> tuple[OAuthAccessToken, OAuthRefreshToken]:
        response = self.client.post(
            "/oauth/authorize/",
            {**self.base_authorization_post_body, "scope": scopes},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        response = self.post("/oauth/token/", {**self.base_token_body, "code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        access_token = OAuthAccessToken.objects.get(token=data["access_token"])
        refresh_token = OAuthRefreshToken.objects.get(token=data["refresh_token"])

        return access_token, refresh_token

    @parameterized.expand(["access_token", "refresh_token"])
    def test_introspection_with_http_basic_auth(self, token_type):
        access_token, refresh_token = self._create_access_and_refresh_tokens()
        token = access_token if token_type == "access_token" else refresh_token

        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.post(
            "/oauth/introspect/",
            {"token": token.token},
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["client_id"], "test_confidential_client_id")
        self.assertEqual(data["client_name"], "Test Confidential App")
        self.assertIn("scoped_organizations", data)
        self.assertIn("scoped_teams", data)

        if token_type == "access_token":
            self.assertEqual(data["token_type"], "access_token")
            self.assertEqual(data["scope"], "openid")
            self.assertIn("exp", data)
        else:
            self.assertEqual(data["token_type"], "refresh_token")
            self.assertNotIn("scope", data)
            self.assertNotIn("exp", data)

    @parameterized.expand(["access_token", "refresh_token"])
    def test_introspection_with_client_credentials_in_body(self, token_type):
        access_token, refresh_token = self._create_access_and_refresh_tokens()
        token = access_token if token_type == "access_token" else refresh_token

        response = self.post(
            "/oauth/introspect/",
            {
                "token": token.token,
                "client_id": "test_confidential_client_id",
                "client_secret": "test_confidential_client_secret",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["client_id"], "test_confidential_client_id")

        if token_type == "access_token":
            self.assertEqual(data["token_type"], "access_token")
            self.assertEqual(data["scope"], "openid")
        else:
            self.assertEqual(data["token_type"], "refresh_token")
            self.assertNotIn("scope", data)

    @parameterized.expand(["access_token", "refresh_token"])
    def test_introspection_with_client_credentials_rejects_a_different_clients_token(self, token_type):
        # Client credentials prove who is asking, not which token they may see. Being a
        # confidential client is cheap -- /oauth/register/ mints one to anyone -- so the
        # response must be bound to the authenticated client's own tokens.
        other_confidential_app = OAuthApplication.objects.create(
            name="Other Confidential App",
            client_id="other_confidential_client_id",
            client_secret="other_confidential_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://other.example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )

        access_token, refresh_token = self._create_access_and_refresh_tokens()
        token = access_token if token_type == "access_token" else refresh_token

        response = self.post(
            "/oauth/introspect/",
            {
                "token": token.token,
                "client_id": other_confidential_app.client_id,
                "client_secret": "other_confidential_client_secret",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])
        self.assertEqual(len(data), 1)

    @parameterized.expand(["access_token", "refresh_token"])
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_introspection_ignores_a_spoofed_basic_auth_header(self, token_type):
        # Assertion auth short-circuits before the Basic header is ever validated, so a caller
        # can authenticate as itself with a signed assertion while stapling a Basic header
        # naming another client. The ownership check must bind to the verified assertion
        # identity, not the unverified header, or the caller reads that other client's token.
        access_token, refresh_token = self._create_access_and_refresh_tokens()
        token = access_token if token_type == "access_token" else refresh_token

        app, _grant, private_key = self._create_private_key_jwt_app_and_grant()
        assertion, jwks = self._signed_assertion_and_jwks(app, private_key)

        with (
            patch(
                "posthog.api.oauth.client_assertion.fetch_client_json_document",
                return_value=(jwks, None),
            ),
            patch("posthog.api.oauth.views.enqueue_cimd_refresh_if_stale"),
        ):
            response = self.post(
                "/oauth/introspect/",
                {
                    "token": token.token,
                    "client_assertion_type": CLIENT_ASSERTION_TYPE_JWT_BEARER,
                    "client_assertion": assertion,
                },
                headers={"Authorization": self.get_basic_auth_header("test_confidential_client_id", "anything")},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])
        self.assertEqual(len(data), 1)

    def _create_token_pair_for_app(
        self, app: OAuthApplication, *, scope: str = "openid"
    ) -> tuple[OAuthAccessToken, OAuthRefreshToken]:
        access_token = OAuthAccessToken.objects.create(
            application=app,
            user=self.user,
            token=f"at_{app.id}",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
            scoped_teams=[],
            scoped_organizations=[str(self.organization.id)],
        )
        refresh_token = OAuthRefreshToken.objects.create(
            application=app,
            user=self.user,
            token=f"rt_{app.id}",
            access_token=access_token,
            scoped_teams=[],
            scoped_organizations=[str(self.organization.id)],
        )
        return access_token, refresh_token

    @parameterized.expand(["access_token", "refresh_token"])
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_introspection_with_client_assertion_rejects_a_different_clients_token(self, token_type):
        # A private_key_jwt CIMD client carries its identity in the assertion's `sub`, not in
        # HTTP Basic auth or a `client_id` form field. The ownership check must still bind to
        # that identity, or an assertion-authenticated caller can introspect any client's token.
        access_token, refresh_token = self._create_access_and_refresh_tokens()
        token = access_token if token_type == "access_token" else refresh_token

        app, _grant, private_key = self._create_private_key_jwt_app_and_grant()
        assertion, jwks = self._signed_assertion_and_jwks(app, private_key)

        with (
            patch(
                "posthog.api.oauth.client_assertion.fetch_client_json_document",
                return_value=(jwks, None),
            ),
            patch("posthog.api.oauth.views.enqueue_cimd_refresh_if_stale"),
        ):
            response = self.post(
                "/oauth/introspect/",
                {
                    "token": token.token,
                    "client_assertion_type": CLIENT_ASSERTION_TYPE_JWT_BEARER,
                    "client_assertion": assertion,
                },
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])
        self.assertEqual(len(data), 1)

    @parameterized.expand(["access_token", "refresh_token"])
    @override_settings(SITE_URL="https://us.posthog.com")
    def test_introspection_with_client_assertion_allows_own_token(self, token_type):
        app, _grant, private_key = self._create_private_key_jwt_app_and_grant()
        access_token, refresh_token = self._create_token_pair_for_app(app)
        token = access_token if token_type == "access_token" else refresh_token

        assertion, jwks = self._signed_assertion_and_jwks(app, private_key)

        with (
            patch(
                "posthog.api.oauth.client_assertion.fetch_client_json_document",
                return_value=(jwks, None),
            ),
            patch("posthog.api.oauth.views.enqueue_cimd_refresh_if_stale"),
        ):
            response = self.post(
                "/oauth/introspect/",
                {
                    "token": token.token,
                    "client_id": app.client_id,
                    "client_assertion_type": CLIENT_ASSERTION_TYPE_JWT_BEARER,
                    "client_assertion": assertion,
                },
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["client_id"], app.client_id)

    def test_introspection_with_bearer_token_requires_introspection_scope(self):
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid")
        token_to_introspect, _ = self._create_access_and_refresh_tokens()

        response = self.post(
            "/oauth/introspect/",
            {"token": token_to_introspect.token},
            headers={"Authorization": f"Bearer {access_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand(["access_token", "refresh_token"])
    def test_introspection_with_bearer_token_with_introspection_scope(self, token_type):
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid introspection")
        token_to_introspect_access, token_to_introspect_refresh = self._create_access_and_refresh_tokens()
        token_to_introspect = (
            token_to_introspect_access if token_type == "access_token" else token_to_introspect_refresh
        )

        response = self.post(
            "/oauth/introspect/",
            {"token": token_to_introspect.token},
            headers={"Authorization": f"Bearer {access_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])

        if token_type == "access_token":
            self.assertEqual(data["token_type"], "access_token")
            self.assertEqual(data["scope"], "openid")
        else:
            self.assertEqual(data["token_type"], "refresh_token")
            self.assertNotIn("scope", data)

    @parameterized.expand(["access_token", "refresh_token"])
    def test_introspection_with_bearer_token_rejects_a_different_applications_token(self, token_type):
        # The `introspection` scope says the caller may introspect, not whose tokens it may
        # read. Any self-registered client can obtain the scope, so without an ownership
        # check the bearer path reads back every other application's tokens.
        caller_token, _ = self._create_access_and_refresh_tokens(scopes="openid introspection")

        other_app = OAuthApplication.objects.create(
            name="Other Bearer App",
            client_id="other_bearer_client_id",
            client_secret="other_bearer_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://other.example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )
        other_access_token, other_refresh_token = self._create_token_pair_for_app(other_app)
        token = other_access_token if token_type == "access_token" else other_refresh_token

        response = self.post(
            "/oauth/introspect/",
            {"token": token.token},
            headers={"Authorization": f"Bearer {caller_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])
        self.assertEqual(len(data), 1)

    def test_introspection_with_invalid_token(self):
        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.post(
            "/oauth/introspect/",
            {"token": "invalid_token"},
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])
        self.assertEqual(len(data), 1)

    def test_introspection_self_check_with_deeply_nested_json_body_does_not_500(self):
        # _is_self_introspection parses the body before any token is validated, with the
        # same except clause the token endpoint's shape guard has -- and the same missing
        # RecursionError case.
        body = '{"a":' + "[" * 10000 + "]" * 10000 + "}"
        response = self.client.post(
            "/oauth/introspect/",
            data=body,
            content_type="application/json",
            headers={"Authorization": "Bearer whatever"},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_introspection_post_with_deeply_nested_json_body_does_not_500(self):
        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )
        body = '{"a":' + "[" * 10000 + "]" * 10000 + "}"

        response = self.client.post(
            "/oauth/introspect/",
            data=body,
            content_type="application/json",
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.json()["active"])

    def test_introspection_without_authentication_fails(self):
        access_token, _ = self._create_access_and_refresh_tokens()

        response = self.post("/oauth/introspect/", {"token": access_token.token})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @parameterized.expand(["request_body", "http_basic"])
    def test_introspection_rejects_a_public_client_claiming_the_device_code_grant(self, transport: str):
        # oauth2_provider's `_authenticate_basic_auth` and `_authenticate_request_body` each
        # return True for a public client presenting this grant type before either one reaches
        # `_check_secret`, so the blank-secret guard in `verify_client_secret` never sees it.
        access_token, _ = self._create_access_and_refresh_tokens()

        body = {
            "token": access_token.token,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        }
        headers = None

        if transport == "request_body":
            body["client_id"] = self.public_application.client_id
        else:
            headers = {"Authorization": self.get_basic_auth_header(self.public_application.client_id, "wrong-secret")}

        response = self.post("/oauth/introspect/", body, headers=headers)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_introspection_with_wrong_client_credentials_fails(self):
        access_token, _ = self._create_access_and_refresh_tokens()

        response = self.post(
            "/oauth/introspect/",
            {
                "token": access_token.token,
                "client_id": "test_confidential_client_id",
                "client_secret": "wrong_secret",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_introspection_with_expired_token(self):
        access_token, _ = self._create_access_and_refresh_tokens()

        access_token.expires = timezone.now() - timedelta(hours=1)
        access_token.save()

        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.post(
            "/oauth/introspect/",
            {"token": access_token.token},
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])

    def test_introspection_via_get_method(self):
        access_token, _ = self._create_access_and_refresh_tokens()

        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.client.get(
            f"/oauth/introspect/?token={access_token.token}",
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])

    @parameterized.expand(
        [
            ("current_names", "openid", "openid"),
            ("renamed_scope", "openid stamphog:read", "openid code_review_approval:read"),
        ]
    )
    def test_introspection_with_json_body(self, _name, stored_scope, introspected_scope):
        access_token, _ = self._create_access_and_refresh_tokens()
        access_token.scope = stored_scope
        access_token.save(update_fields=["scope"])

        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.client.post(
            "/oauth/introspect/",
            {"token": access_token.token},
            content_type="application/json",
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["scope"], introspected_scope)

    def test_introspection_with_missing_token_returns_inactive(self):
        authorization_header = self.get_basic_auth_header(
            "test_confidential_client_id", "test_confidential_client_secret"
        )

        response = self.post(
            "/oauth/introspect/",
            {},
            headers={"Authorization": authorization_header},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])

    @parameterized.expand([(True, False), (False, True)])
    def test_self_introspection_succeeds_without_introspection_scope(
        self, impersonated: bool, supports_step_up: bool
    ) -> None:
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid")
        access_token.impersonated_by = self.user if impersonated else None
        access_token.supports_step_up = supports_step_up
        access_token.save(update_fields=["impersonated_by", "supports_step_up"])

        response = self.post(
            "/oauth/introspect/",
            {"token": access_token.token},
            headers={"Authorization": f"Bearer {access_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["scope"], "openid")
        self.assertEqual(data["is_impersonated"], impersonated)
        self.assertEqual(data["supports_step_up"], supports_step_up)
        self.assertEqual(data["user_distinct_id"], self.user.distinct_id)
        self.assertEqual(data["current_organization_id"], str(self.user.current_organization_id))
        self.assertEqual(data["current_team_id"], self.user.current_team_id)

    def test_self_introspection_via_get_succeeds_without_introspection_scope(self):
        """Self-introspection also works via GET method."""
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid")

        response = self.client.get(
            f"/oauth/introspect/?token={access_token.token}",
            headers={"Authorization": f"Bearer {access_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])

    def test_self_introspection_with_json_body_succeeds(self):
        """Self-introspection works with JSON body."""
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid")

        response = self.client.post(
            "/oauth/introspect/",
            {"token": access_token.token},
            content_type="application/json",
            headers={"Authorization": f"Bearer {access_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_self_introspection_with_expired_token_returns_inactive(self):
        """An expired token can self-introspect and gets active: false per RFC 7662."""
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid")
        access_token.expires = timezone.now() - timedelta(hours=1)
        access_token.save()

        response = self.post(
            "/oauth/introspect/",
            {"token": access_token.token},
            headers={"Authorization": f"Bearer {access_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["active"])

    @parameterized.expand(
        [
            ("access_token_deactivated_user", "access_token", "deactivated", False),
            ("refresh_token_deactivated_user", "refresh_token", "deactivated", False),
            # Client-credentials grants have no resource owner, so a userless access
            # token must stay introspectable. OAuthRefreshToken.user is not nullable.
            ("access_token_without_user", "access_token", "userless", True),
        ]
    )
    def test_introspection_reflects_token_user_status(
        self, _name: str, token_type: str, user_state: str, expected_active: bool
    ):
        access_token, refresh_token = self._create_access_and_refresh_tokens()
        token = access_token if token_type == "access_token" else refresh_token

        if user_state == "deactivated":
            self.user.is_active = False
            self.user.save()
        else:
            access_token.user = None
            access_token.save()

        response = self.post(
            "/oauth/introspect/",
            {"token": token.token},
            headers={
                "Authorization": self.get_basic_auth_header(
                    "test_confidential_client_id", "test_confidential_client_secret"
                )
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["active"], expected_active)

    def test_self_introspection_with_revoked_token_fails(self):
        """A revoked (deleted) token cannot self-introspect."""
        access_token, _ = self._create_access_and_refresh_tokens(scopes="openid")
        token_value = access_token.token
        access_token.delete()

        response = self.post(
            "/oauth/introspect/",
            {"token": token_value},
            headers={"Authorization": f"Bearer {token_value}"},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_introspecting_different_token_still_requires_introspection_scope(self):
        """Introspecting a different token still requires the introspection scope."""
        bearer_token, _ = self._create_access_and_refresh_tokens(scopes="openid user:read")
        other_token, _ = self._create_access_and_refresh_tokens(scopes="openid")

        response = self.post(
            "/oauth/introspect/",
            {"token": other_token.token},
            headers={"Authorization": f"Bearer {bearer_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_introspecting_different_token_succeeds_with_introspection_scope(self):
        """Introspecting a different token succeeds when bearer has introspection scope."""
        bearer_token, _ = self._create_access_and_refresh_tokens(scopes="openid introspection")
        other_token, _ = self._create_access_and_refresh_tokens(scopes="openid user:read")

        response = self.post(
            "/oauth/introspect/",
            {"token": other_token.token},
            headers={"Authorization": f"Bearer {bearer_token.token}"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["active"])
        self.assertEqual(data["scope"], "openid user:read")
        self.assertNotIn("user_distinct_id", data)
        self.assertNotIn("current_organization_id", data)
        self.assertNotIn("current_team_id", data)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_dcr_client_gets_extended_token_expiry(self):
        self.public_application.is_dcr_client = True
        self.public_application.save()

        auth_data = {
            "client_id": self.public_application.client_id,
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        data = token_response.json()

        self.assertEqual(data["expires_in"], 60 * 60 * 24 * 7)

        access_token = OAuthAccessToken.objects.get(token=data["access_token"])
        expected_expiry = timezone.now() + timedelta(days=7)
        time_diff = abs((access_token.expires - expected_expiry).total_seconds())
        self.assertLess(time_diff, 60)

    def test_non_dcr_client_gets_default_token_expiry(self):
        self.public_application.is_dcr_client = False
        self.public_application.save()

        auth_data = {
            "client_id": self.public_application.client_id,
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self.code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
        }

        response = self.client.post("/oauth/authorize/", auth_data)
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )

        data = token_response.json()

        self.assertEqual(data["expires_in"], 60 * 60)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_dcr_client_refresh_token_is_not_rotated(self):
        self.public_application.is_dcr_client = True
        self.public_application.save()

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )
        original_refresh_token = token_response.json()["refresh_token"]
        original_access_token = token_response.json()["access_token"]

        # Refresh multiple times - should always get back the same refresh token
        for _i in range(3):
            refresh_response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": original_refresh_token,
                    "client_id": self.public_application.client_id,
                },
            )
            self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)
            data = refresh_response.json()
            self.assertEqual(data["refresh_token"], original_refresh_token)
            self.assertNotEqual(data["access_token"], original_access_token)
            self.assertEqual(data["expires_in"], 60 * 60 * 24 * 7)
            original_access_token = data["access_token"]

        # Verify the refresh token was never revoked
        db_refresh_token = OAuthRefreshToken.objects.get(token=original_refresh_token)
        self.assertIsNone(db_refresh_token.revoked)
        assert db_refresh_token.access_token is not None
        self.assertEqual(db_refresh_token.access_token.token, original_access_token)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_dcr_refresh_does_not_invalidate_previously_issued_access_tokens(self):
        # Each refresh on a non-rotating client must issue a NEW OAuthAccessToken row, not
        # overwrite the existing one. Overwriting causes a body/DB token mismatch under
        # concurrent refreshes: the upstream post-grant lookup at oauth2_provider/views/base.py:309
        # does objects.get(token_checksum=sha256(body_access_token)) and any concurrent writer's
        # body now contains a value that the row no longer has — DoesNotExist propagates as a 500.
        self.public_application.is_dcr_client = True
        self.public_application.save()

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )
        refresh_token = token_response.json()["refresh_token"]
        access_token_after_grant = token_response.json()["access_token"]

        first_refresh = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.public_application.client_id,
            },
        )
        self.assertEqual(first_refresh.status_code, status.HTTP_200_OK)
        access_token_after_first_refresh = first_refresh.json()["access_token"]
        self.assertNotEqual(access_token_after_first_refresh, access_token_after_grant)

        second_refresh = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.public_application.client_id,
            },
        )
        self.assertEqual(second_refresh.status_code, status.HTTP_200_OK)
        access_token_after_second_refresh = second_refresh.json()["access_token"]

        # Each refresh must return a distinct access_token; otherwise both existence
        # checks below would still pass against a single shared row.
        self.assertNotEqual(access_token_after_first_refresh, access_token_after_second_refresh)

        # Each access_token returned in a /oauth/token response must remain resolvable
        # in the database afterwards. Upstream's non-rotating UPDATE branch overwrites the
        # one row, so the first refresh's token disappears as soon as the second refresh runs.
        self.assertTrue(
            OAuthAccessToken.objects.filter(token=access_token_after_first_refresh).exists(),
            "access_token returned by the first refresh must still exist in the database "
            "after a subsequent refresh on the same non-rotating refresh_token",
        )
        self.assertTrue(
            OAuthAccessToken.objects.filter(token=access_token_after_second_refresh).exists(),
        )

        # The token_checksum lookup at oauth2_provider/views/base.py:309 must succeed for
        # every previously-issued token. Replicate that lookup to assert the bug is gone.
        first_checksum = hashlib.sha256(access_token_after_first_refresh.encode("utf-8")).hexdigest()
        self.assertTrue(
            OAuthAccessToken.objects.filter(token_checksum=first_checksum).exists(),
            "token_checksum for a previously-issued access_token must still resolve — "
            "the post-grant lookup at oauth2_provider/views/base.py:309 depends on it",
        )

    @parameterized.expand(
        [
            # RFC 7009 §4.1.2 makes token_type_hint optional; the sweep must fire in all three cases.
            ("with_refresh_token_hint", "refresh_token"),
            ("with_no_hint", None),
            ("with_wrong_access_token_hint", "access_token"),
        ]
    )
    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_dcr_refresh_token_revoke_sweeps_all_refresh_issued_access_tokens(self, _name, hint):
        # Revoking a non-rotating refresh token via /oauth/revoke/ must invalidate every
        # access_token issued from it, not just the original authorization_code-issued
        # row. Refresh-issued rows carry source_refresh_token=None, so the upstream
        # RefreshToken.revoke() path (which follows the OneToOne back-reference) would
        # leave them valid until expiry — up to 7 days for DCR/CIMD clients.
        self.public_application.is_dcr_client = True
        self.public_application.save()

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )
        refresh_token = token_response.json()["refresh_token"]
        original_access_token = token_response.json()["access_token"]

        refresh_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.public_application.client_id,
            },
        )
        refresh_issued_access_token = refresh_response.json()["access_token"]

        # Sanity check: both tokens exist before revoke, and they are distinct rows.
        self.assertTrue(OAuthAccessToken.objects.filter(token=original_access_token).exists())
        self.assertTrue(OAuthAccessToken.objects.filter(token=refresh_issued_access_token).exists())
        self.assertNotEqual(original_access_token, refresh_issued_access_token)

        revoke_body = {
            "token": refresh_token,
            "client_id": self.public_application.client_id,
        }
        if hint is not None:
            revoke_body["token_type_hint"] = hint
        revoke_response = self.post("/oauth/revoke/", revoke_body)
        self.assertEqual(revoke_response.status_code, status.HTTP_200_OK)

        self.assertFalse(OAuthAccessToken.objects.filter(token=original_access_token).exists())
        self.assertFalse(
            OAuthAccessToken.objects.filter(token=refresh_issued_access_token).exists(),
            "refresh-issued access tokens with source_refresh_token=None must also be "
            "swept when their refresh token is revoked",
        )

    @parameterized.expand([("refresh_token",), ("access_token",)])
    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_dcr_token_revoke_from_other_client_leaves_session_untouched(self, presented_token_type):
        self.public_application.is_dcr_client = True
        self.public_application.save()

        other_dynamic_application = OAuthApplication.objects.create(
            name="Other Dynamic App",
            client_id="other_dynamic_client_id",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
            is_dcr_client=True,
        )

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )
        refresh_token = token_response.json()["refresh_token"]
        unlinked_access_token = token_response.json()["access_token"]

        refresh_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self.public_application.client_id,
            },
        )
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)
        linked_access_token = refresh_response.json()["access_token"]
        presented_token = refresh_token if presented_token_type == "refresh_token" else linked_access_token

        revoke_response = self.post(
            "/oauth/revoke/",
            {
                "token": presented_token,
                "client_id": other_dynamic_application.client_id,
            },
        )
        self.assertEqual(revoke_response.status_code, status.HTTP_200_OK)

        self.assertIsNone(OAuthRefreshToken.objects.get(token=refresh_token).revoked)
        self.assertEqual(
            set(OAuthAccessToken.objects.filter(application=self.public_application).values_list("token", flat=True)),
            {unlinked_access_token, linked_access_token},
        )

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_dcr_non_rotating_refresh_racing_app_revoke_is_rejected(self):
        # The non-rotating (DCR) refresh path passes the presented token via
        # scope_source_refresh_token with source_refresh_token=None, so the mint-time revoke
        # guard must check that param too. Otherwise a non-rotating refresh that races
        # revoke_application_sessions slips past _reject_refresh_racing_revoke and mints a token
        # the bulk sweep already missed.
        self.public_application.is_dcr_client = True
        self.public_application.save()

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]
        refresh_token = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        ).json()["refresh_token"]

        with time_machine.travel("2026-01-01 00:00:05", tick=False):
            revoke_application_sessions(self.public_application)
            refresh_response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.public_application.client_id,
                },
            )

        self.assertEqual(refresh_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(refresh_response.json()["error"], "invalid_grant")
        self.assertFalse(
            OAuthRefreshToken.objects.filter(application=self.public_application, revoked__isnull=True).exists()
        )

    @parameterized.expand([("narrowed_to_one_team", True), ("emptied", False)])
    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_dcr_non_rotating_refresh_reads_teams_changed_while_waiting_for_the_lock(
        self, _name: str, keeps_a_team: bool
    ):
        # The request reads the refresh token in autocommit, then a resource removal narrows its
        # teams while the request waits for the connection lock. Narrowing the row from inside the
        # lock call stands in for that commit. The new access token must carry the narrowed teams.
        self.public_application.is_dcr_client = True
        self.public_application.save()
        other_team = Team.objects.create(organization=self.organization, name="Other team")

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]
        refresh_token = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        ).json()["refresh_token"]
        OAuthRefreshToken.objects.filter(token=refresh_token).update(scoped_teams=[self.team.id, other_team.id])

        remaining_teams = [other_team.id] if keeps_a_team else []

        def remove_the_team(**kwargs: object) -> None:
            OAuthRefreshToken.objects.filter(token=refresh_token).update(scoped_teams=remaining_teams)

        with patch("posthog.api.oauth.views.lock_oauth_connection", side_effect=remove_the_team):
            refresh_response = self.post(
                "/oauth/token/",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.public_application.client_id,
                },
            )

        if keeps_a_team:
            self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)
            new_access_token = OAuthAccessToken.objects.get(token=refresh_response.json()["access_token"])
            self.assertEqual(new_access_token.scoped_teams, [other_team.id])
        else:
            self.assertEqual(refresh_response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(refresh_response.json()["error"], "invalid_grant")

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_non_dcr_client_refresh_token_is_rotated(self):
        self.public_application.is_dcr_client = False
        self.public_application.save()

        response = self.client.post(
            "/oauth/authorize/",
            {
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "response_type": "code",
                "code_challenge": self.code_challenge,
                "code_challenge_method": "S256",
                "allow": True,
                "access_level": OAuthApplicationAccessLevel.ALL.value,
                "scoped_organizations": [],
                "scoped_teams": [],
                "scope": "openid",
            },
        )
        code = response.json()["redirect_to"].split("code=")[1].split("&")[0]

        token_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.public_application.client_id,
                "redirect_uri": "https://example.com/callback",
                "code_verifier": self.code_verifier,
            },
        )
        original_refresh_token = token_response.json()["refresh_token"]

        refresh_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": original_refresh_token,
                "client_id": self.public_application.client_id,
            },
        )
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)
        new_refresh_token = refresh_response.json()["refresh_token"]
        self.assertNotEqual(new_refresh_token, original_refresh_token)

        old_db_token = OAuthRefreshToken.objects.get(token=original_refresh_token)
        self.assertIsNotNone(old_db_token.revoked)

    @parameterized.expand(["vscode", "obsidian", "myapp"])
    def test_error_redirect_with_custom_scheme_does_not_500(self, scheme):
        custom_scheme_app = OAuthApplication.objects.create(
            name=f"{scheme} App",
            client_id=f"{scheme}_client_id",
            client_secret=f"{scheme}_client_secret",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=f"{scheme}://posthog/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )

        # An unsupported response_type triggers the error redirect. Scope is no longer
        # usable as the trigger: /authorize drops ungrantable scopes instead of failing.
        url = (
            f"/oauth/authorize/?client_id={custom_scheme_app.client_id}"
            f"&redirect_uri={scheme}://posthog/callback"
            f"&response_type=unsupported"
            f"&code_challenge={self.code_challenge}"
            f"&code_challenge_method=S256"
            f"&scope=query:read"
        )

        response = self.client.get(url)

        # Should redirect back to the client with the error, not 500
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertTrue(response["Location"].startswith(f"{scheme}://posthog/callback"))
        self.assertIn("error=unsupported_response_type", response["Location"])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(CLOUD_DEPLOYMENT="US", SITE_URL="https://us.posthog.com")
    def test_token_response_includes_region_for_us_cloud(self):
        grant = OAuthGrant.objects.create(
            application=self.confidential_application,
            user=self.user,
            code="test_region_us_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[],
            scoped_teams=[],
        )

        response = self.post("/oauth/token/", {**self.base_token_body, "code": grant.code})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["posthog_region"], "us")
        self.assertEqual(data["posthog_base_url"], "https://us.posthog.com")

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(CLOUD_DEPLOYMENT="EU", SITE_URL="https://eu.posthog.com")
    def test_token_response_includes_region_for_eu_cloud(self):
        grant = OAuthGrant.objects.create(
            application=self.confidential_application,
            user=self.user,
            code="test_region_eu_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[],
            scoped_teams=[],
        )

        response = self.post("/oauth/token/", {**self.base_token_body, "code": grant.code})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["posthog_region"], "eu")
        self.assertEqual(data["posthog_base_url"], "https://eu.posthog.com")

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    @override_settings(CLOUD_DEPLOYMENT=None)
    def test_token_response_excludes_region_for_self_hosted(self):
        grant = OAuthGrant.objects.create(
            application=self.confidential_application,
            user=self.user,
            code="test_region_none_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[],
            scoped_teams=[],
        )

        response = self.post("/oauth/token/", {**self.base_token_body, "code": grant.code})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertNotIn("posthog_region", data)
        self.assertNotIn("posthog_base_url", data)

    def _create_first_party_app(self, *, slug: str, is_first_party: bool = True) -> OAuthApplication:
        return OAuthApplication.objects.create(
            name=f"First Party App {slug}",
            client_id=f"first_party_{slug}_client_id",
            client_secret=f"first_party_{slug}_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
            is_first_party=is_first_party,
        )

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_token_response_derives_scoped_teams_for_first_party_app(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        restricted_team = Team.objects.create(organization=self.organization, name="Restricted Team")
        AccessControl.objects.create(
            team=restricted_team, resource="project", resource_id=str(restricted_team.id), access_level="none"
        )
        app = self._create_first_party_app(slug="first-party-derive")
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="first_party_derive_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[],
        )

        response = self.post(
            "/oauth/token/",
            {
                **self.base_token_body,
                "client_id": app.client_id,
                "client_secret": "first_party_first-party-derive_client_secret",
                "code": grant.code,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["scoped_organizations"], [str(self.organization.id)])
        self.assertIn(self.team.pk, data["scoped_teams"])
        self.assertNotIn(restricted_team.pk, data["scoped_teams"])

        access_token = OAuthAccessToken.objects.get(token=data["access_token"])
        self.assertEqual(access_token.scoped_teams, [])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_token_response_does_not_derive_scoped_teams_for_third_party_app(self):
        app = self._create_first_party_app(slug="third-party-no-derive", is_first_party=False)
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="third_party_no_derive_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[],
        )

        response = self.post(
            "/oauth/token/",
            {
                **self.base_token_body,
                "client_id": app.client_id,
                "client_secret": "first_party_third-party-no-derive_client_secret",
                "code": grant.code,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["scoped_organizations"], [str(self.organization.id)])
        self.assertEqual(data["scoped_teams"], [])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_token_response_preserves_stored_scoped_teams_for_first_party_app(self):
        app = self._create_first_party_app(slug="first-party-preserve")
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="first_party_preserve_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[self.team.pk],
        )

        response = self.post(
            "/oauth/token/",
            {
                **self.base_token_body,
                "client_id": app.client_id,
                "client_secret": "first_party_first-party-preserve_client_secret",
                "code": grant.code,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["scoped_organizations"], [str(self.organization.id)])
        self.assertEqual(data["scoped_teams"], [self.team.pk])

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_first_party_app_gets_extended_token_expiry(self):
        app = self._create_first_party_app(slug="first-party-ttl")
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="first_party_ttl_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[],
        )

        response = self.post(
            "/oauth/token/",
            {
                **self.base_token_body,
                "client_id": app.client_id,
                "client_secret": "first_party_first-party-ttl_client_secret",
                "code": grant.code,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["expires_in"], 60 * 60 * 24 * 7)

        access_token = OAuthAccessToken.objects.get(token=data["access_token"])
        expected_expiry = timezone.now() + timedelta(days=7)
        self.assertLess(abs((access_token.expires - expected_expiry).total_seconds()), 60)

    @time_machine.travel("2025-01-01 00:00:00", tick=False)
    def test_first_party_app_refreshed_token_keeps_extended_expiry_and_rotates(self):
        app = self._create_first_party_app(slug="first-party-refresh-ttl")
        client_secret = "first_party_first-party-refresh-ttl_client_secret"
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="first_party_refresh_ttl_code",
            code_challenge=self.code_challenge,
            code_challenge_method="S256",
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(minutes=5),
            scope="openid experiment:read",
            scoped_organizations=[str(self.organization.id)],
            scoped_teams=[],
        )

        token_response = self.post(
            "/oauth/token/",
            {
                **self.base_token_body,
                "client_id": app.client_id,
                "client_secret": client_secret,
                "code": grant.code,
            },
        )
        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        original = token_response.json()

        refresh_response = self.post(
            "/oauth/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": original["refresh_token"],
                "client_id": app.client_id,
                "client_secret": client_secret,
            },
        )

        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK)
        refreshed = refresh_response.json()
        self.assertNotEqual(refreshed["refresh_token"], original["refresh_token"])
        self.assertEqual(refreshed["expires_in"], 60 * 60 * 24 * 7)

        refreshed_access_token = OAuthAccessToken.objects.get(token=refreshed["access_token"])
        expected_expiry = timezone.now() + timedelta(days=7)
        self.assertLess(abs((refreshed_access_token.expires - expected_expiry).total_seconds()), 60)


class TestOAuthFunnelInstrumentation(APIBaseTest):
    """The authorization funnel has to stay observable end to end: an authorization that
    completes but never becomes a token is the failure shape support cannot otherwise see,
    so every step reports and each event names the client the same way."""

    def setUp(self):
        super().setUp()
        self.code_verifier = "a" * 64
        self.application = OAuthApplication.objects.create(
            name="Funnel Test App",
            client_id="funnel_test_client_id",
            client_secret="funnel_test_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm=OAuthApplication.RS256_ALGORITHM,
            organization=self.organization,
            user=self.user,
        )

    @property
    def _code_challenge(self) -> str:
        digest = hashlib.sha256(self.code_verifier.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(digest).decode("utf-8").replace("=", "")

    def _post_body(self, **overrides) -> dict:
        return {
            "client_id": self.application.client_id,
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "code_challenge": self._code_challenge,
            "code_challenge_method": "S256",
            "allow": True,
            "access_level": OAuthApplicationAccessLevel.ALL.value,
            "scoped_organizations": [],
            "scoped_teams": [],
            "scope": "openid",
            **overrides,
        }

    def _authorize_url(self, **extra) -> str:
        params = {
            "client_id": self.application.client_id,
            "redirect_uri": "https://example.com/callback",
            "response_type": "code",
            "scope": "openid",
            "code_challenge": self._code_challenge,
            "code_challenge_method": "S256",
            **extra,
        }
        return f"/oauth/authorize/?{urlencode(params)}"

    @staticmethod
    def _events(mock_capture, event: str) -> list:
        return [c for c in mock_capture.call_args_list if c.kwargs.get("event") == event]

    def test_consent_grant_captures_authorization_granted(self):
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.post("/oauth/authorize/", self._post_body())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("code=", response.json()["redirect_to"])

        granted = self._events(mock_capture, "oauth_authorization_granted")
        self.assertEqual(len(granted), 1)
        props = granted[0].kwargs["properties"]
        self.assertEqual(props["grant_path"], "consent")
        self.assertEqual(props["client_name"], self.application.name)
        self.assertEqual(props["registration_type"], "manual")
        self.assertEqual(props["granted_scopes"], "openid")
        self.assertEqual(props["granted_scope_count"], 1)
        self.assertFalse(props["has_scoped_organizations"])
        self.assertEqual(granted[0].kwargs["groups"], {"organization": str(self.organization.id)})
        self.assertEqual(self._events(mock_capture, "oauth_authorization_denied"), [])

    def test_declining_consent_captures_denied_not_granted(self):
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.post("/oauth/authorize/", self._post_body(allow=False))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._events(mock_capture, "oauth_authorization_granted"), [])
        self.assertEqual(len(self._events(mock_capture, "oauth_authorization_denied")), 1)

    def test_consent_missing_required_scope_captures_rejection_with_reason(self):
        # `required_scopes` is derived from `scopes`, so seeding the ceiling is what makes
        # `insight:read` a locked row the grant below is missing.
        self.application.scopes = ["insight:read"]
        self.application.save()

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.post("/oauth/authorize/", self._post_body(scope="openid"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        rejected = self._events(mock_capture, "oauth_authorization_rejected")
        self.assertEqual(len(rejected), 1)
        props = rejected[0].kwargs["properties"]
        self.assertEqual(props["reason"], "missing_required_scopes")
        self.assertEqual(props["missing_scopes"], ["insight:read"])
        # `rejected_scopes` means "outside the ceiling" on the invalid_scope event; reusing
        # it here would make the two reasons indistinguishable in a breakdown.
        self.assertNotIn("rejected_scopes", props)
        self.assertEqual(self._events(mock_capture, "oauth_authorization_granted"), [])

    def test_token_exchange_captures_token_issued_for_the_authorizing_user(self):
        authorize_response = self.client.post("/oauth/authorize/", self._post_body())
        code = authorize_response.json()["redirect_to"].split("code=")[1].split("&")[0]

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            token_response = self.client.post(
                "/oauth/token/",
                {
                    "grant_type": "authorization_code",
                    "client_id": self.application.client_id,
                    "client_secret": "funnel_test_client_secret",
                    "redirect_uri": "https://example.com/callback",
                    "code_verifier": self.code_verifier,
                    "code": code,
                },
            )

        self.assertEqual(token_response.status_code, status.HTTP_200_OK)
        issued = self._events(mock_capture, "oauth_token_issued")
        self.assertEqual(len(issued), 1)
        self.assertEqual(issued[0].kwargs["distinct_id"], str(self.user.distinct_id))
        self.assertEqual(issued[0].kwargs["groups"], {"organization": str(self.organization.id)})
        props = issued[0].kwargs["properties"]
        self.assertEqual(props["grant_type"], "authorization_code")
        self.assertEqual(props["client_name"], self.application.name)
        self.assertEqual(props["granted_scopes"], "openid")
        self.assertEqual(self._events(mock_capture, "oauth_token_rejected"), [])

    def test_reusing_a_code_captures_token_rejected_with_the_oauth_error(self):
        authorize_response = self.client.post("/oauth/authorize/", self._post_body())
        code = authorize_response.json()["redirect_to"].split("code=")[1].split("&")[0]
        token_body = {
            "grant_type": "authorization_code",
            "client_id": self.application.client_id,
            "client_secret": "funnel_test_client_secret",
            "redirect_uri": "https://example.com/callback",
            "code_verifier": self.code_verifier,
            "code": code,
        }
        self.client.post("/oauth/token/", token_body)

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            replay = self.client.post("/oauth/token/", token_body)

        self.assertEqual(replay.status_code, status.HTTP_400_BAD_REQUEST)
        rejected = self._events(mock_capture, "oauth_token_rejected")
        self.assertEqual(len(rejected), 1)
        props = rejected[0].kwargs["properties"]
        self.assertEqual(props["error"], "invalid_grant")
        self.assertEqual(props["grant_type"], "authorization_code")
        self.assertEqual(props["client_name"], self.application.name)
        self.assertIs(props["$process_person_profile"], False)
        self.assertEqual(self._events(mock_capture, "oauth_token_issued"), [])

    def test_consent_wildcard_grant_reports_the_narrowed_scopes(self):
        self.application.scopes = ["insight:read"]
        self.application.save()

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.post("/oauth/authorize/", self._post_body(scope="* insight:read"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        granted = self._events(mock_capture, "oauth_authorization_granted")
        self.assertEqual(len(granted), 1)
        props = granted[0].kwargs["properties"]
        self.assertEqual(props["granted_scopes"], "insight:read")
        self.assertEqual(props["granted_scope_count"], 1)

    def test_first_party_grant_reports_the_scoped_organizations_it_mints(self):
        self.application.is_first_party = True
        self.application.save()

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.get(self._authorize_url())

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        granted = self._events(mock_capture, "oauth_authorization_granted")
        self.assertEqual(len(granted), 1)
        props = granted[0].kwargs["properties"]
        self.assertEqual(props["grant_path"], "first_party")
        self.assertTrue(props["has_scoped_organizations"])
        self.assertFalse(props["has_scoped_teams"])

    def test_malformed_json_token_request_captures_token_rejected(self):
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.post("/oauth/token/", data="{not json", content_type="application/json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        rejected = self._events(mock_capture, "oauth_token_rejected")
        self.assertEqual(len(rejected), 1)
        props = rejected[0].kwargs["properties"]
        self.assertEqual(props["error"], "invalid_request")
        self.assertEqual(props["grant_type"], "unknown")

    def test_jwt_bearer_without_assertion_captures_token_rejected(self):
        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            response = self.client.post(
                "/oauth/token/",
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "client_id": self.application.client_id,
                },
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        rejected = self._events(mock_capture, "oauth_token_rejected")
        self.assertEqual(len(rejected), 1)
        props = rejected[0].kwargs["properties"]
        self.assertEqual(props["error"], "invalid_request")
        self.assertEqual(props["grant_type"], "urn:ietf:params:oauth:grant-type:jwt-bearer")
        self.assertEqual(props["client_name"], self.application.name)

    def test_transient_db_failure_keeps_the_503_when_the_event_lookup_also_fails(self):
        with (
            patch(
                "oauth2_provider.views.base.TokenView.post",
                side_effect=OperationalError("query_wait_timeout"),
            ),
            patch(
                "posthog.api.oauth.views.OAuthApplication.objects.get",
                side_effect=OperationalError("connection failed"),
            ),
            patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture,
        ):
            response = self.client.post(
                "/oauth/token/",
                {
                    "grant_type": "authorization_code",
                    "client_id": self.application.client_id,
                    "code": "irrelevant",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        rejected = self._events(mock_capture, "oauth_token_rejected")
        self.assertEqual(len(rejected), 1)
        props = rejected[0].kwargs["properties"]
        self.assertEqual(props["error"], "temporarily_unavailable")
        self.assertNotIn("client_name", props)

    def test_token_issued_without_a_resource_owner_stays_personless(self):
        access_token = OAuthAccessToken(application=self.application, user=None, scope="openid")

        with patch("posthog.api.oauth.views.posthoganalytics.capture") as mock_capture:
            OAuthTokenView._capture_token_issued(access_token, "client_credentials", [], [])

        issued = self._events(mock_capture, "oauth_token_issued")
        self.assertEqual(len(issued), 1)
        self.assertEqual(issued[0].kwargs["distinct_id"], self.application.client_id)
        self.assertIs(issued[0].kwargs["properties"]["$process_person_profile"], False)


class TestTokenErrorCode(SimpleTestCase):
    @parameterized.expand(
        [
            ("json_error", 400, b'{"error": "invalid_grant"}', "invalid_grant"),
            ("html_body", 400, b"<html>nope</html>", "http_400"),
            ("json_without_error_key", 400, b'{"detail": "nope"}', "http_400"),
            ("json_error_not_a_string", 400, b'{"error": {"code": 1}}', "http_400"),
            ("empty_body", 503, b"", "http_503"),
        ]
    )
    def test_reads_the_rfc_error_code_or_falls_back_to_the_status(
        self, _name: str, status_code: int, content: bytes, expected: str
    ):
        self.assertEqual(_token_error_code(HttpResponse(content, status=status_code)), expected)


class TestLocalhostLoopbackRedirectUri(APIBaseTest):
    """
    Tests for RFC 8252 Section 7.3 — loopback redirect URIs must allow any port.

    Django OAuth Toolkit handles 127.0.0.1 and ::1 but not 'localhost'.
    Our OAuthValidator.validate_redirect_uri extends this to localhost.
    """

    def setUp(self):
        super().setUp()
        self.localhost_app = OAuthApplication.objects.create(
            name="Localhost App",
            client_id="test_localhost_client_id",
            client_secret="test_localhost_client_secret",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="http://localhost/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )
        self.code_verifier = "test_challenge"
        self.client.force_login(self.user)

    @property
    def code_challenge(self) -> str:
        digest = hashlib.sha256(self.code_verifier.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(digest).decode("utf-8").replace("=", "")

    def test_localhost_with_ephemeral_port_accepted(self):
        """http://localhost:50470/callback should match registered http://localhost/callback."""
        auth_url = (
            f"/oauth/authorize/?client_id=test_localhost_client_id"
            f"&redirect_uri=http://localhost:50470/callback"
            f"&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"
        )
        response = self.client.get(auth_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_localhost_without_port_still_works(self):
        """http://localhost/callback should still match exactly."""
        auth_url = (
            f"/oauth/authorize/?client_id=test_localhost_client_id"
            f"&redirect_uri=http://localhost/callback"
            f"&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"
        )
        response = self.client.get(auth_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_localhost_wrong_path_rejected(self):
        """http://localhost:50470/evil should NOT match http://localhost/callback."""
        auth_url = (
            f"/oauth/authorize/?client_id=test_localhost_client_id"
            f"&redirect_uri=http://localhost:50470/evil"
            f"&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"
        )
        response = self.client.get(auth_url)
        # DOT returns a redirect with error params or an error response
        self.assertNotEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [
            # urlparse sees hostname='localhost' so the portless reconstruction matches the
            # registered URI, but the browser following the redirect interprets the backslash
            # as a path separator and delivers the authorization code to evil.example.
            ("raw_backslash", "http://evil.example\\@localhost:50470/callback"),
            # Same trick with the percent-encoded form `%5c`.
            ("percent_encoded_backslash", "http://evil.example%5C@localhost:50470/callback"),
        ]
    )
    def test_backslash_authority_bypass_in_localhost_redirect_rejected(self, _name, redirect_uri):
        auth_url = (
            f"/oauth/authorize/?client_id=test_localhost_client_id"
            f"&redirect_uri={redirect_uri}"
            f"&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"
        )
        response = self.client.get(auth_url)
        self.assertNotEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("percent_encoded_slash", "http://evil.example%2F@localhost:50470/callback"),
            ("percent_encoded_question_mark", "http://evil.example%3F@localhost:50470/callback"),
            ("percent_encoded_hash", "http://evil.example%23@localhost:50470/callback"),
            ("percent_encoded_at", "http://evil.example%40@localhost:50470/callback"),
        ]
    )
    def test_encoded_authority_terminator_in_localhost_redirect_rejected(self, _name, redirect_uri):
        # urlparse reads hostname='localhost', so the portless reconstruction matches the
        # registered URI and the port-flexibility branch approves the request. A client that
        # decodes before splitting the authority delivers the code to evil.example instead.
        # Asserted against the validator rather than the /authorize response because an
        # unbuilt frontend also produces a non-200 there.
        request = SimpleNamespace(client=self.localhost_app)
        assert OAuthValidator().validate_redirect_uri("test_localhost_client_id", redirect_uri, request) is False

    def test_non_localhost_port_mismatch_still_rejected(self):
        """Port flexibility only applies to loopback addresses, not arbitrary hosts."""
        https_app = OAuthApplication.objects.create(
            name="HTTPS App",
            client_id="test_https_client_id",
            client_secret="test_https_secret",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            user=self.user,
            hash_client_secret=True,
            algorithm="RS256",
        )
        auth_url = (
            f"/oauth/authorize/?client_id={https_app.client_id}"
            f"&redirect_uri=https://example.com:8080/callback"
            f"&response_type=code&code_challenge={self.code_challenge}&code_challenge_method=S256"
        )
        response = self.client.get(auth_url)
        self.assertNotEqual(response.status_code, status.HTTP_200_OK)


@override_settings(OAUTH_PROXY_CALLBACK_URLS=["https://proxy.example/oauth/callback/"])
class TestOAuthProxyClientCallbackRedirectUri(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "own_client_route",
                "https://proxy.example/oauth/callback/",
                "https://proxy.example/oauth/callback/app_a/",
                True,
            ),
            ("shared_route", "https://proxy.example/oauth/callback/", "https://proxy.example/oauth/callback/", True),
            (
                "other_client_route",
                "https://proxy.example/oauth/callback/",
                "https://proxy.example/oauth/callback/app_b/",
                False,
            ),
            (
                "shared_route_not_registered",
                "https://app.example/cb",
                "https://proxy.example/oauth/callback/app_a/",
                False,
            ),
            (
                "other_client_route_registered_explicitly",
                "https://proxy.example/oauth/callback/ https://proxy.example/oauth/callback/app_b/",
                "https://proxy.example/oauth/callback/app_b/",
                False,
            ),
            (
                "shared_route_with_extra_query",
                "https://proxy.example/oauth/callback/",
                "https://proxy.example/oauth/callback/?client=app_a",
                False,
            ),
            (
                "callback_of_unlisted_host",
                "https://other.example/oauth/callback/",
                "https://other.example/oauth/callback/app_a/",
                False,
            ),
            (
                "other_client_route_registered_with_default_port",
                "https://proxy.example:443/oauth/callback/app_b/",
                "https://proxy.example:443/oauth/callback/app_b/",
                False,
            ),
            (
                "other_client_route_registered_with_encoded_host",
                "https://proxy%2Eexample/oauth/callback/app_b/",
                "https://proxy%2Eexample/oauth/callback/app_b/",
                False,
            ),
            (
                "other_client_route_registered_with_ideographic_dot",
                "https://proxy\u3002example/oauth/callback/app_b/",
                "https://proxy\u3002example/oauth/callback/app_b/",
                False,
            ),
            (
                "shared_route_with_userinfo_and_query",
                "https://proxy.example/oauth/callback/",
                "https://x@proxy.example/oauth/callback/?client=app_b",
                False,
            ),
            (
                "shared_route_with_path_param",
                "https://proxy.example/oauth/callback/",
                "https://x@proxy.example/oauth/callback/;app_b",
                False,
            ),
            (
                "own_client_route_of_a_client_id_with_dot_segments",
                "https://proxy.example/oauth/callback/",
                "https://proxy.example/oauth/callback/https://attacker.example/t/../../../../app_b/",
                False,
                "https://attacker.example/t/../../../../app_b",
            ),
        ]
    )
    def test_proxy_callback_is_bound_to_the_requesting_client(
        self, _name: str, registered: str, requested: str, allowed: bool, client_id: str = "app_a"
    ) -> None:
        app = OAuthApplication(client_id=client_id, redirect_uris=registered)

        result = OAuthValidator().validate_redirect_uri(client_id, requested, SimpleNamespace(client=app))

        assert result is allowed

    @parameterized.expand(
        [
            ("shared_route", "https://proxy.example/oauth/callback/", True),
            ("unrelated_host", "https://app.example/oauth/callback/app_b/", True),
            ("client_route", "https://proxy.example/oauth/callback/app_b/", False),
            ("client_route_other_case", "HTTPS://PROXY.EXAMPLE/oauth/callback/app_b/", False),
            ("client_route_with_default_port", "https://proxy.example:443/oauth/callback/app_b/", False),
            ("client_route_with_dot_segment", "https://proxy.example/oauth/x/../callback/app_b/", False),
            ("other_path_on_proxy_host", "https://proxy.example/somewhere/", False),
        ]
    )
    def test_only_the_shared_proxy_callback_can_be_registered(self, _name: str, redirect_uri: str, valid: bool) -> None:
        app = OAuthApplication(
            client_id="app_a",
            redirect_uris=redirect_uri,
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
        )

        try:
            app.clean()
            error = None
        except ValidationError as e:
            error = str(e)

        assert error is None if valid else "reserved for the PostHog OAuth proxy" in str(error)


class TestOAuthAuthorizationServerMetadata(APIBaseTest):
    """Tests for OAuth 2.0 Authorization Server Metadata (RFC 8414)."""

    def test_returns_valid_metadata(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        metadata = response.json()

        # Required fields per RFC 8414
        self.assertIn("issuer", metadata)
        self.assertIn("authorization_endpoint", metadata)
        self.assertIn("token_endpoint", metadata)

    def test_metadata_endpoints_are_valid_urls(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()

        endpoint_fields = [
            "issuer",
            "authorization_endpoint",
            "token_endpoint",
            "device_authorization_endpoint",
            "revocation_endpoint",
            "introspection_endpoint",
            "userinfo_endpoint",
            "jwks_uri",
        ]

        for field in endpoint_fields:
            self.assertIn(field, metadata)
            self.assertTrue(
                metadata[field].startswith("http://") or metadata[field].startswith("https://"),
                f"{field} should be a valid URL, got: {metadata[field]}",
            )

    def test_metadata_includes_supported_features(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()

        self.assertEqual(metadata["response_types_supported"], ["code"])
        self.assertEqual(
            metadata["grant_types_supported"],
            [
                "authorization_code",
                "refresh_token",
                "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "urn:ietf:params:oauth:grant-type:token-exchange",
                "urn:ietf:params:oauth:grant-type:device_code",
            ],
        )
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertIn("none", metadata["token_endpoint_auth_methods_supported"])

    def test_metadata_advertises_every_method_cimd_registers_under(self):
        # Guards the drift that broke CIMD installs: a client registers under a method the
        # discovery document does not advertise, picks a method we reject, and fails the
        # token exchange. Every method CIMD accepts must appear here.
        response = self.client.get("/.well-known/oauth-authorization-server")
        advertised = set(response.json()["token_endpoint_auth_methods_supported"])
        self.assertTrue(CIMD_SUPPORTED_AUTH_METHODS <= advertised)

    def test_metadata_advertises_id_jag_grant_profile(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()

        self.assertEqual(
            metadata["authorization_grant_profiles_supported"],
            ["urn:ietf:params:oauth:grant-profile:id-jag"],
        )

    def test_metadata_includes_scopes(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()

        scopes = metadata["scopes_supported"]

        # OIDC scopes
        self.assertIn("openid", scopes)
        self.assertIn("profile", scopes)
        self.assertIn("email", scopes)

        # Resource scopes (from get_scope_descriptions) are in format "resource:action"
        resource_scopes = [s for s in scopes if ":" in s]
        self.assertGreater(len(resource_scopes), 0, "Should have resource scopes like 'event_definition:read'")

    def test_metadata_excludes_internal_scope_objects(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()
        scopes = metadata["scopes_supported"]
        for scope in scopes:
            assert not scope.startswith("clickhouse_test_cluster_perf:"), (
                f"Internal scope {scope} must not be advertised in OAuth metadata"
            )

    def test_metadata_accessible_without_authentication(self):
        self.client.logout()

        response = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["client_id_metadata_document_supported"])

    @override_settings(CLOUD_DEPLOYMENT="US", SITE_URL="https://us.posthog.com")
    def test_metadata_includes_region_for_cloud(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()
        self.assertEqual(metadata["posthog_region"], "us")

    @override_settings(CLOUD_DEPLOYMENT=None)
    def test_metadata_excludes_region_for_self_hosted(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()
        self.assertNotIn("posthog_region", metadata)

    def test_metadata_advertises_agent_auth_identity_assertion(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        agent_auth = response.json()["agent_auth"]

        self.assertEqual(agent_auth["skill"], "https://posthog.com/auth.md")
        self.assertTrue(agent_auth["identity_endpoint"].endswith("/oauth/token/"))
        self.assertEqual(agent_auth["identity_types_supported"], ["identity_assertion"])
        self.assertEqual(
            agent_auth["identity_assertion"]["assertion_types_supported"],
            ["urn:ietf:params:oauth:token-type:id-jag"],
        )

    def test_metadata_does_not_advertise_unbuilt_agent_flows(self):
        response = self.client.get("/.well-known/oauth-authorization-server")
        metadata = response.json()

        # The device-claim and revocation-receiver endpoints do not exist yet.
        self.assertNotIn("claim_endpoint", metadata["agent_auth"])
        self.assertNotIn("events_endpoint", metadata["agent_auth"])


class TestOpenIDProviderMetadata(SimpleTestCase):
    """Tests for the OpenID Provider Metadata document (OIDC Discovery 1.0)."""

    def test_advertises_the_claims_the_userinfo_endpoint_returns(self):
        # Adding a request argument back to `get_additional_claims` silently narrows this to `sub`.
        metadata = openid_provider_metadata("https://us.posthog.com")

        self.assertEqual(metadata["claims_supported"], ["email", "email_verified", "family_name", "given_name", "sub"])

    def test_does_not_advertise_scopes_an_oauth_client_cannot_obtain(self):
        scopes = openid_provider_metadata("https://us.posthog.com")["scopes_supported"]
        assert isinstance(scopes, list)

        self.assertNotIn("*", scopes)
        self.assertNotIn("llm_gateway:read", scopes)
        self.assertIn("openid", scopes)
        self.assertIn("email", scopes)

    def test_advertises_only_the_flows_the_server_accepts(self):
        # Advertising an alternative sends a client into a flow the DB constraints reject.
        metadata = openid_provider_metadata("https://us.posthog.com")

        self.assertEqual(metadata["response_types_supported"], ["code"])
        self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(metadata["id_token_signing_alg_values_supported"], ["RS256"])
        self.assertEqual(metadata["prompt_values_supported"], ["select_account"])

    def test_agrees_with_the_authorization_server_document(self):
        oidc = openid_provider_metadata("https://us.posthog.com")
        authorization_server = authorization_server_metadata("https://us.posthog.com")

        shared = set(oidc) & set(authorization_server)
        self.assertIn("scopes_supported", shared)
        for field in shared - {"scopes_supported"}:
            self.assertEqual(oidc[field], authorization_server[field], f"{field} differs between the two documents")
        self.assertEqual(
            [
                scope
                for scope in cast(list[str], authorization_server["scopes_supported"])
                if scope != EMA_ISSUER_MANAGE_SCOPE
            ],
            oidc["scopes_supported"],
        )


class TestOpenIDProviderMetadataEndpoint(APIBaseTest):
    def test_discovery_document_is_served_without_authentication(self):
        self.client.logout()

        response = self.client.get("/.well-known/openid-configuration")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["issuer"], openid_provider_metadata(absolute_uri().rstrip("/"))["issuer"])
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")


class TestOAuthClientManifest(APIBaseTest):
    def test_service_root_manifest_redirects_to_the_shared_copy(self):
        self.client.logout()

        response = self.client.get("/auth.md")

        self.assertEqual(response.status_code, status.HTTP_301_MOVED_PERMANENTLY)
        self.assertEqual(response["Location"], "https://posthog.com/auth.md")


class TestOAuthProtectedResourceMetadata(APIBaseTest):
    """Tests for OAuth 2.0 Protected Resource Metadata (RFC 9728)."""

    def test_returns_valid_metadata(self):
        response = self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        metadata = response.json()

        self.assertIn("resource", metadata)
        self.assertEqual(metadata["authorization_servers"], [metadata["resource"]])
        self.assertEqual(metadata["bearer_methods_supported"], ["header"])

    def test_resource_is_a_valid_url(self):
        metadata = self.client.get("/.well-known/oauth-protected-resource").json()
        self.assertRegex(metadata["resource"], r"^https?://")

    def test_authorization_server_is_a_valid_url(self):
        metadata = self.client.get("/.well-known/oauth-protected-resource").json()
        self.assertRegex(metadata["authorization_servers"][0], r"^https?://")

    def test_metadata_includes_scopes(self):
        response = self.client.get("/.well-known/oauth-protected-resource")
        metadata = response.json()

        scopes = metadata["scopes_supported"]
        resource_scopes = [s for s in scopes if ":" in s]
        self.assertGreater(len(resource_scopes), 0, "Should advertise resource scopes like 'event_definition:read'")

    def test_authorization_server_matches_metadata_endpoint(self):
        response = self.client.get("/.well-known/oauth-protected-resource")
        auth_server = response.json()["authorization_servers"][0]

        as_metadata = self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(as_metadata.json()["issuer"], auth_server)

    def test_metadata_accessible_without_authentication(self):
        self.client.logout()

        response = self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TestOIDCInactiveKeysSetting(SimpleTestCase):
    """OIDC_RSA_PRIVATE_KEYS_INACTIVE is assembled from two env vars so multi-line PEMs
    don't need delimiter parsing. Only keys that are actually set may be included — an
    empty entry would break the JWKS endpoint (see test_jwks_endpoint_errors_when_an_inactive_key_is_empty).

    Reloading posthog.settings.web only rebinds names in that module; django.conf.settings
    is populated from the posthog.settings package and is unaffected, so this stays isolated.
    """

    @parameterized.expand(
        [
            ("both_unset", None, None, []),
            ("both_blank", "", "", []),
            ("only_first_set", "key-1", None, ["key-1"]),
            ("only_second_set", None, "key-2", ["key-2"]),
            ("first_blank_second_set", "", "key-2", ["key-2"]),
            ("both_set", "key-1", "key-2", ["key-1", "key-2"]),
        ]
    )
    def test_inactive_keys_built_from_env_vars(self, _name, env_1, env_2, expected):
        env_vars = {
            "OIDC_RSA_PRIVATE_KEY_INACTIVE_1": env_1,
            "OIDC_RSA_PRIVATE_KEY_INACTIVE_2": env_2,
        }
        overrides = {var: value for var, value in env_vars.items() if value is not None}

        web_settings = importlib.import_module("posthog.settings.web")
        try:
            with patch.dict(os.environ, overrides, clear=False):
                for var, value in env_vars.items():
                    if value is None:
                        os.environ.pop(var, None)
                importlib.reload(web_settings)
                self.assertEqual(web_settings.OIDC_RSA_PRIVATE_KEYS_INACTIVE, expected)
                self.assertNotIn("", web_settings.OIDC_RSA_PRIVATE_KEYS_INACTIVE)
        finally:
            # Restore module attributes to the real environment (patch.dict has already
            # restored os.environ by this point, so this reload sees the original vars).
            importlib.reload(web_settings)

    def test_generates_ephemeral_key_when_env_key_missing(self):
        # Internal CI injects OIDC_RSA_PRIVATE_KEY, so the TEST-mode fallback in web.py
        # only ever runs where the env key is absent (fork PRs, bare local runs). Pin it
        # here so a settings refactor can't silently drop the fallback or reorder it
        # below the OAUTH2_PROVIDER dict that must inherit the generated key.
        web_settings = importlib.import_module("posthog.settings.web")
        try:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OIDC_RSA_PRIVATE_KEY", None)
                importlib.reload(web_settings)
                self.assertIn("-----BEGIN RSA PRIVATE KEY-----", web_settings.OIDC_RSA_PRIVATE_KEY)
                self.assertEqual(
                    web_settings.OAUTH2_PROVIDER["OIDC_RSA_PRIVATE_KEY"], web_settings.OIDC_RSA_PRIVATE_KEY
                )
        finally:
            importlib.reload(web_settings)
