import uuid
import threading
from collections.abc import Callable
from datetime import timedelta

import time_machine
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.accessible_teams import AccessibleTeams
from posthog.models import Organization, PersonalAPIKey, User
from posthog.models.oauth import (
    UNNORMALIZABLE_CIMD_URL,
    OAuthAccessToken,
    OAuthApplication,
    OAuthGrant,
    OAuthRefreshToken,
    has_live_claude_chat_connector_oauth_access,
    lock_oauth_connection,
    login_with_live_oauth_connection,
    normalize_cimd_url,
    oauth_connection_family,
    revoke_application_sessions,
    revoke_oauth_session,
    revoke_oauth_token_session,
)
from posthog.models.oauth_provisioning import UNLIMITED_OVERRIDE, ProvisioningConfig
from posthog.personal_api_key_minting import mint_personal_api_key
from posthog.session.backend import SessionStore
from posthog.test.waiting import wait_until


class TestOAuthModels(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Test Org")
        self.user = User.objects.create(email="test@example.com")

    def _mint_key(self, owner: User, provisioned_by: OAuthApplication | None = None) -> PersonalAPIKey:
        return mint_personal_api_key(
            owner,
            label="Partner key",
            scopes=["query:read"],
            teams=AccessibleTeams.all_for(owner),
            provisioned_by=provisioned_by,
        ).key

    def _make_app(self, name: str, client_id: str, **overrides) -> OAuthApplication:
        return OAuthApplication.objects.create(
            name=name,
            client_id=client_id,
            client_secret=f"{client_id}_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
            **overrides,
        )

    @parameterized.expand(
        [
            ("claude_app", "https://claude.ai/oauth/mcp-oauth-client-metadata", False, True),
            (
                "claude_app_confidential",
                "https://claude.ai/oauth/mcp-oauth-client-metadata/confidential_client",
                False,
                True,
            ),
            ("chatgpt_app_shared_with_codex", "https://chatgpt.com/oauth/kxnWncnkxM6t/client.json", False, False),
            ("claude_code", "https://claude.ai/oauth/claude-code-client-metadata", False, False),
            ("revoked_claude_app", "https://claude.ai/oauth/mcp-oauth-client-metadata", True, False),
        ]
    )
    def test_has_live_claude_chat_connector_oauth_access(
        self, name: str, client_id: str, revoked: bool, expected: bool
    ):
        app = self._make_app(f"Connector {name}", client_id)
        OAuthRefreshToken.objects.create(
            application=app,
            user=self.user,
            token=f"connector_refresh_{name}",
            revoked=timezone.now() if revoked else None,
        )

        self.assertEqual(has_live_claude_chat_connector_oauth_access(self.user), expected)

    def test_oauth_application_scopes_defaults_to_empty_list(self):
        app = self._make_app("Scopes Default", "scopes_default_client")
        self.assertEqual(app.scopes, [])
        app.refresh_from_db()
        self.assertEqual(app.scopes, [])

    @parameterized.expand(
        [
            ("whole_token", "openid  llm_gateway:read query:read", True, True),
            ("substring", "openid llm_gateway:reader query:read", True, False),
            ("different_case", "openid LLM_GATEWAY:READ query:read", True, False),
            ("no_application", "llm_gateway:read", False, False),
        ]
    )
    def test_access_tokens_with_scope(
        self, name: str, stored_scopes: str, application_bound: bool, expected: bool
    ) -> None:
        app = self._make_app(f"Scope lookup {name}", f"scope_lookup_{name}")
        access_token = OAuthAccessToken.objects.create(
            application=app if application_bound else None,
            user=self.user,
            token=f"scope_lookup_token_{name}",
            expires=timezone.now() + timedelta(minutes=5),
            scope=stored_scopes,
        )

        self.assertEqual(OAuthAccessToken.with_scope("llm_gateway:read").filter(pk=access_token.pk).exists(), expected)

    @parameterized.expand(
        [
            ("empty_scopes_broad", [], [], [], []),
            ("explicit_no_optional_all_required", ["insight:read"], [], ["insight:read"], ["insight:read"]),
            ("split", ["insight:read"], ["dashboard:read"], ["insight:read", "dashboard:read"], ["insight:read"]),
            (
                "overlap_deduped",
                ["insight:read", "dashboard:write"],
                ["dashboard:write", "experiment:read"],
                ["insight:read", "dashboard:write", "experiment:read"],
                ["insight:read", "dashboard:write"],
            ),
            # A ceiling stored before the code review rename reads under the new names.
            (
                "renamed_scopes_translated",
                ["stamphog:read", "code_review_approval:read"],
                ["review_hog:write"],
                ["code_review_approval:read", "code_review:write"],
                ["code_review_approval:read"],
            ),
        ]
    )
    def test_ceiling_and_required_scope_properties(self, _name, scopes, optional, expected_ceiling, expected_required):
        app = self._make_app(f"Split {_name}", f"split_{_name}_client", scopes=scopes, optional_scopes=optional)
        self.assertEqual(app.ceiling_scopes, expected_ceiling)
        self.assertEqual(app.required_scopes, expected_required)

    @parameterized.expand(
        [
            ("optional_without_required", [], ["dashboard:read"], "optional_scopes"),
            ("wildcard_in_required", ["*"], ["dashboard:read"], "scopes"),
            ("identity_scope_in_required", ["openid", "insight:read"], ["dashboard:read"], "scopes"),
            ("identity_scope_in_optional", ["insight:read"], ["openid"], "optional_scopes"),
        ]
    )
    def test_scope_split_validation_rejects_invalid_configs(self, _name, scopes, optional, error_field):
        with self.assertRaises(ValidationError) as ctx:
            self._make_app(f"Invalid {_name}", f"invalid_{_name}_client", scopes=scopes, optional_scopes=optional)
        self.assertIn(error_field, ctx.exception.message_dict)

    def test_cimd_application_can_declare_optional_scopes(self):
        # CIMD partners declare the required/optional split in their metadata; both fields are
        # refreshed together, so the split is a first-class CIMD feature, not a forbidden one.
        app = self._make_app(
            "CIMD Split",
            "cimd_split_client",
            is_cimd_client=True,
            scopes=["insight:read"],
            optional_scopes=["dashboard:read"],
        )
        self.assertEqual(app.required_scopes, ["insight:read"])
        self.assertEqual(app.ceiling_scopes, ["insight:read", "dashboard:read"])

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_create_oauth_application_with_skip_authorization_fails(self):
        # Test that creating an application with skip_authorization=True raises an error
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Invalid App",
                client_id="invalid_client_id",
                client_secret="invalid_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                algorithm="RS256",
                skip_authorization=True,  # This should trigger the constraint
            )

    @override_settings(DEBUG=False)
    def test_cannot_create_application_with_http_redirect_url_when_debug_is_false(self):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Invalid App",
                client_id="invalid_client_id",
                client_secret="invalid_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="http://example.com/callback",
                organization=self.organization,
                algorithm="RS256",
            )

    @override_settings(DEBUG=True)
    def test_can_create_application_with_http_redirect_url_when_debug_is_true(self):
        OAuthApplication.objects.create(
            name="Valid App",
            client_id="valid_client_id",
            client_secret="valid_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="http://localhost:8000/callback",
            organization=self.organization,
            algorithm="RS256",
        )

    valid_loopback_uris = [
        ("localhost", "http://localhost:3000/callback"),
        ("127.0.0.1", "http://127.0.0.1:3000/callback"),
        ("127.0.0.2", "http://127.0.0.2:8000/callback"),
        ("127.0.1.1", "http://127.0.1.1:8000/callback"),
        ("127.255.255.255", "http://127.255.255.255:8000/callback"),
        ("localhost with https", "https://localhost:3000/callback"),
    ]

    @parameterized.expand(valid_loopback_uris)
    @override_settings(DEBUG=False)
    def test_can_create_application_with_loopback_address_in_production(self, _name, redirect_uri):
        app = OAuthApplication.objects.create(
            name=f"Loopback App {_name}",
            client_id=f"loopback_client_id_{_name}",
            client_secret=f"loopback_client_secret_{_name}",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=redirect_uri,
            organization=self.organization,
            algorithm="RS256",
        )
        self.assertEqual(app.redirect_uris, redirect_uri)

    malicious_localhost_domains = [
        ("subdomain of evil.com", "http://localhost.evil.com/callback"),
        ("127.0.0.1 subdomain of evil.com", "http://127.0.0.1.evil.com/callback"),
        ("fake localhost domain", "http://fake-localhost.com/callback"),
        ("127.0.0.1 subdomain of attacker.com", "http://127.0.0.1.attacker.com/callback"),
        ("mylocalhost domain", "http://mylocalhost.com/callback"),
    ]

    @parameterized.expand(malicious_localhost_domains)
    @override_settings(DEBUG=False)
    def test_cannot_create_application_with_malicious_localhost_domain_in_production(self, _name, malicious_uri):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Malicious App",
                client_id=f"malicious_client_id_{_name}",
                client_secret="malicious_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris=malicious_uri,
                organization=self.organization,
                algorithm="RS256",
            )

    @override_settings(DEBUG=False)
    def test_multiple_redirect_uris_with_mixed_localhost_and_production(self):
        app = OAuthApplication.objects.create(
            name="Mixed App",
            client_id="mixed_client_id",
            client_secret="mixed_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback http://localhost:3000/callback http://127.0.0.1:3000/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        self.assertIn("localhost", app.redirect_uris)
        self.assertIn("example.com", app.redirect_uris)

    def test_unique_client_id_constraint(self):
        OAuthApplication.objects.create(
            name="App One",
            client_id="unique_client_id",
            client_secret="client_secret_one",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="App Two",
                client_id="unique_client_id",  # Duplicate client ID
                client_secret="client_secret_two",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                algorithm="RS256",
            )

    def test_invalid_redirect_uri_scheme_http_non_loopback(self):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Invalid Redirect App",
                client_id="invalid_redirect_client_id",
                client_secret="invalid_redirect_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="http://example.com/callback",
                organization=self.organization,
                algorithm="RS256",
            )

    valid_custom_scheme_uris = [
        ("simple custom scheme", "posthog-code://callback"),
        ("custom scheme with path", "myapp://oauth/callback"),
        ("reverse domain style", "com.posthog.code://oauth"),
        ("cursor scheme", "cursor://oauth"),
        ("vscode scheme", "vscode://oauth"),
        ("authority-less native scheme", "com.example.app:/oauth"),
    ]

    @parameterized.expand(valid_custom_scheme_uris)
    @override_settings(DEBUG=False)
    def test_can_create_application_with_custom_scheme_for_native_apps(self, _name, redirect_uri):
        app = OAuthApplication.objects.create(
            name=f"Native App {_name}",
            client_id=f"native_client_id_{_name}",
            client_secret=f"native_client_secret_{_name}",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=redirect_uri,
            organization=self.organization,
            algorithm="RS256",
        )
        self.assertEqual(app.redirect_uris, redirect_uri)

    @parameterized.expand(
        [
            ("authority form", "myapp://callback#fragment"),
            ("authority-less native", "com.example.app:/oauth#fragment"),
        ]
    )
    def test_custom_scheme_with_fragment_still_rejected(self, _name, redirect_uri):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Invalid Custom Scheme App",
                client_id="invalid_custom_scheme_client_id",
                client_secret="invalid_custom_scheme_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris=redirect_uri,
                organization=self.organization,
                algorithm="RS256",
            )

    blocked_scheme_uris = [
        ("javascript", "javascript:alert(1)"),
        ("data", "data:text/html,<script>alert(1)</script>"),
        ("file", "file:///etc/passwd"),
        ("blob", "blob:http://example.com/1234"),
        ("vbscript", "vbscript:msgbox(1)"),
    ]

    @parameterized.expand(blocked_scheme_uris)
    def test_blocked_schemes_rejected(self, _name, malicious_uri):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Blocked Scheme App",
                client_id=f"blocked_scheme_client_id_{_name}",
                client_secret="blocked_scheme_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris=malicious_uri,
                organization=self.organization,
                algorithm="RS256",
            )

    @override_settings(DEBUG=False)
    def test_mixed_custom_scheme_and_https_redirect_uris(self):
        app = OAuthApplication.objects.create(
            name="Mixed Scheme App",
            client_id="mixed_scheme_client_id",
            client_secret="mixed_scheme_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback posthog-code://oauth http://localhost:3000/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        self.assertIn("posthog-code://", app.redirect_uris)
        self.assertIn("https://example.com", app.redirect_uris)
        self.assertIn("localhost", app.redirect_uris)

    def test_invalid_redirect_uri_fragment(self):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Invalid Redirect App",
                client_id="invalid_redirect_client_id",
                client_secret="invalid_redirect_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback#fragment",
                organization=self.organization,
                algorithm="RS256",
            )

    def test_code_grant_application_requires_redirect_uri(self):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="No Redirect App",
                client_id="no_redirect_client_id",
                client_secret="no_redirect_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="",
                organization=self.organization,
                algorithm="RS256",
            )

    def test_valid_allowed_origins_accepted(self):
        app = self._make_app(
            "Allowed Origins App",
            "allowed_origins_client",
            allowed_origins="https://app.example.com https://www.example.com",
        )
        self.assertIn("app.example.com", app.allowed_origins)

    @parameterized.expand(
        [
            ("non-https scheme", "http://app.example.com"),
            ("origin with path", "https://app.example.com/callback"),
        ]
    )
    def test_invalid_allowed_origins_rejected(self, _name, allowed_origins):
        with self.assertRaises(ValidationError):
            self._make_app("Bad Origin App", "bad_origin_client", allowed_origins=allowed_origins)

    def test_rs256_without_private_key_rejected(self):
        with override_settings(OAUTH2_PROVIDER={**settings.OAUTH2_PROVIDER, "OIDC_RSA_PRIVATE_KEY": ""}):
            with self.assertRaises(ValidationError):
                self._make_app("No Key App", "no_key_client")

    def test_invalid_redirect_uri_no_host(self):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Invalid Redirect App",
                client_id="invalid_redirect_client_id",
                client_secret="invalid_redirect_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://:8000/callback",
                organization=self.organization,
                algorithm="RS256",
            )

    def test_unsupported_grant_type(self):
        with self.assertRaises(ValidationError):
            OAuthApplication.objects.create(
                name="Unsupported Grant Type",
                client_id="unsupported_grant_type_client_id",
                client_secret="unsupported_grant_type_client_secret",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_IMPLICIT,
                redirect_uris="https://example.com/callback",
                organization=self.organization,
                algorithm="RS256",
            )

    def test_get_allowed_schemes_extracts_schemes_from_redirect_uris(self):
        app = OAuthApplication.objects.create(
            name="Multi Scheme App",
            client_id="multi_scheme_client_id",
            client_secret="multi_scheme_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback posthog-code://oauth http://localhost:3000/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        schemes = app.get_allowed_schemes()
        self.assertIn("https", schemes)
        self.assertIn("posthog-code", schemes)
        self.assertIn("http", schemes)
        self.assertEqual(len(schemes), 3)

    def test_get_allowed_schemes_filters_out_blocked_schemes(self):
        app = OAuthApplication.objects.create(
            name="Filtered Scheme App",
            client_id="filtered_scheme_client_id",
            client_secret="filtered_scheme_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        # Manually set redirect_uris to include blocked schemes
        # to test filtering (bypassing validation for test purposes)
        app.redirect_uris = "https://example.com/callback javascript:alert(1)"
        schemes = app.get_allowed_schemes()
        self.assertEqual(schemes, ["https"])
        self.assertNotIn("javascript", schemes)

    def test_get_allowed_schemes_returns_https_fallback_when_no_valid_schemes(self):
        app = OAuthApplication.objects.create(
            name="Fallback Scheme App",
            client_id="fallback_scheme_client_id",
            client_secret="fallback_scheme_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        # Manually set redirect_uris to empty to test fallback
        app.redirect_uris = ""
        schemes = app.get_allowed_schemes()
        self.assertEqual(schemes, ["https"])

    def test_revoke_oauth_session_revokes_all_tokens_for_user_and_application(self):
        app = OAuthApplication.objects.create(
            name="Revoke Test App",
            client_id="revoke_test_client_id",
            client_secret="revoke_test_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        access_token = OAuthAccessToken.objects.create(
            application=app,
            user=self.user,
            token="access_token_1",
            expires=timezone.now() + timedelta(minutes=5),
        )
        OAuthAccessToken.objects.create(
            application=app,
            user=self.user,
            token="access_token_2",
            expires=timezone.now() + timedelta(minutes=5),
        )
        refresh_token = OAuthRefreshToken.objects.create(
            application=app,
            user=self.user,
            token="refresh_token_1",
        )
        OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="grant_code",
            code_challenge="challenge",
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=5),
        )
        provisioned_key = self._mint_key(self.user, provisioned_by=app)
        own_key = self._mint_key(self.user)
        other_user_provisioned_key = self._mint_key(User.objects.create(email="other@example.com"), provisioned_by=app)

        revoke_oauth_session(access_token=access_token)

        self.assertEqual(OAuthAccessToken.objects.filter(user=self.user, application=app).count(), 0)
        self.assertEqual(OAuthGrant.objects.filter(user=self.user, application=app).count(), 0)
        self.assertFalse(OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists())
        self.assertFalse(PersonalAPIKey.objects.filter(id=provisioned_key.id).exists())
        self.assertTrue(PersonalAPIKey.objects.filter(id=own_key.id).exists())
        self.assertTrue(PersonalAPIKey.objects.filter(id=other_user_provisioned_key.id).exists())

    def test_revoke_oauth_session_with_null_user_still_revokes_specific_token(self):
        app = OAuthApplication.objects.create(
            name="Null User Test App",
            client_id="null_user_client_id",
            client_secret="null_user_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        access_token = OAuthAccessToken.objects.create(
            application=app,
            user=None,
            token="null_user_access_token",
            expires=timezone.now() + timedelta(minutes=5),
        )
        token_id = access_token.id

        revoke_oauth_session(access_token=access_token)

        self.assertFalse(OAuthAccessToken.objects.filter(id=token_id).exists())

    def test_revoke_oauth_token_session_revokes_only_the_paired_tokens(self):
        app = OAuthApplication.objects.create(
            name="Narrow Revoke Test App",
            client_id="narrow_revoke_test_client_id",
            client_secret="narrow_revoke_test_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        refresh_token = OAuthRefreshToken.objects.create(application=app, user=self.user, token="narrow_refresh_1")
        access_token = OAuthAccessToken.objects.create(
            application=app,
            user=self.user,
            token="narrow_access_1",
            expires=timezone.now() + timedelta(minutes=5),
            source_refresh_token=refresh_token,
        )
        # A second, unrelated session for the same user+application - must survive.
        other_access_token = OAuthAccessToken.objects.create(
            application=app,
            user=self.user,
            token="narrow_access_2",
            expires=timezone.now() + timedelta(minutes=5),
        )
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="narrow_grant_code",
            code_challenge="challenge",
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=5),
        )

        revoke_oauth_token_session(access_token=access_token)

        self.assertFalse(OAuthAccessToken.objects.filter(id=access_token.id).exists())
        refresh_token.refresh_from_db()
        self.assertIsNotNone(refresh_token.revoked)

        self.assertTrue(OAuthAccessToken.objects.filter(id=other_access_token.id).exists())
        self.assertTrue(OAuthGrant.objects.filter(id=grant.id).exists())

    def test_revoke_oauth_token_session_sweeps_all_access_tokens_for_non_rotating_refresh(self):
        # DCR/CIMD clients get non-rotating refreshes: _save_bearer_token inserts a new,
        # unlinked OAuthAccessToken row per refresh instead of updating one in place, so
        # source_refresh_token stays None on every one of them and there's no queryable
        # link back to the refresh token that minted them. A per-token revoke can't find
        # tokens it has no link to, so this must fall back to the full sweep instead.
        app = OAuthApplication.objects.create(
            name="DCR Non-Rotating Test App",
            client_id="dcr_non_rotating_client_id",
            client_secret="dcr_non_rotating_client_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
            is_dcr_client=True,
        )
        refresh_token = OAuthRefreshToken.objects.create(application=app, user=self.user, token="dcr_refresh_1")
        first_access_token = OAuthAccessToken.objects.create(
            application=app, user=self.user, token="dcr_access_1", expires=timezone.now() + timedelta(minutes=5)
        )
        second_access_token = OAuthAccessToken.objects.create(
            application=app, user=self.user, token="dcr_access_2", expires=timezone.now() + timedelta(minutes=5)
        )
        grant = OAuthGrant.objects.create(
            application=app,
            user=self.user,
            code="dcr_grant_code",
            code_challenge="challenge",
            code_challenge_method="S256",
            expires=timezone.now() + timedelta(minutes=5),
        )

        revoke_oauth_token_session(refresh_token=refresh_token)

        self.assertFalse(OAuthAccessToken.objects.filter(id=first_access_token.id).exists())
        self.assertFalse(OAuthAccessToken.objects.filter(id=second_access_token.id).exists())
        self.assertFalse(OAuthGrant.objects.filter(id=grant.id).exists())
        self.assertFalse(OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists())

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_revoke_application_sessions_revokes_across_all_users_and_leaves_other_apps(self):
        app = self._make_app("Narrowed App", "narrowed_client_id")
        other_app = self._make_app("Other App", "other_client_id")
        other_user = User.objects.create(email="other@example.com")

        for owner, suffix in [(self.user, "a"), (other_user, "b")]:
            access_token = OAuthAccessToken.objects.create(
                application=app, user=owner, token=f"at_{suffix}", expires=timezone.now() + timedelta(minutes=5)
            )
            OAuthRefreshToken.objects.create(
                application=app, user=owner, token=f"rt_{suffix}", access_token=access_token
            )
            OAuthGrant.objects.create(
                application=app,
                user=owner,
                code=f"grant_{suffix}",
                code_challenge="challenge",
                code_challenge_method="S256",
                expires=timezone.now() + timedelta(minutes=5),
            )

        survivor = OAuthAccessToken.objects.create(
            application=other_app, user=self.user, token="at_survivor", expires=timezone.now() + timedelta(minutes=5)
        )
        provisioned_key_ids = [self._mint_key(owner, provisioned_by=app).id for owner in (self.user, other_user)]
        surviving_key_ids = [self._mint_key(self.user).id, self._mint_key(self.user, provisioned_by=other_app).id]

        revoke_application_sessions(app)

        self.assertEqual(OAuthAccessToken.objects.filter(application=app).count(), 0)
        self.assertEqual(OAuthGrant.objects.filter(application=app).count(), 0)
        self.assertEqual(OAuthRefreshToken.objects.filter(application=app, revoked__isnull=True).count(), 0)
        self.assertTrue(OAuthAccessToken.objects.filter(id=survivor.id).exists())
        self.assertFalse(PersonalAPIKey.objects.filter(id__in=provisioned_key_ids).exists())
        self.assertEqual(PersonalAPIKey.objects.filter(id__in=surviving_key_ids).count(), len(surviving_key_ids))

    @time_machine.travel("2026-01-01 00:00:00", tick=False)
    def test_revoke_application_sessions_stamps_sessions_revoked_at(self):
        app = self._make_app("Stamped App", "stamped_client_id")
        other_app = self._make_app("Untouched App", "untouched_client_id")

        revoke_application_sessions(app)

        app.refresh_from_db()
        other_app.refresh_from_db()
        self.assertEqual(app.sessions_revoked_at, timezone.now())
        self.assertIsNone(other_app.sessions_revoked_at)

    @parameterized.expand(
        [
            ("partner_switched_off", True, {"is_provisioning_partner": False}, None, True),
            (
                "partner_switched_off_with_update_fields",
                True,
                {"is_provisioning_partner": False},
                ["is_provisioning_partner", "_provisioning_config"],
                True,
            ),
            ("partner_switched_on", False, {"is_provisioning_partner": True}, None, False),
            ("partner_renamed", True, {"name": "Renamed Partner"}, None, False),
            ("non_partner_renamed", False, {"name": "Renamed App"}, None, False),
            (
                "flag_cleared_but_not_saved",
                True,
                {"is_provisioning_partner": False, "name": "Renamed"},
                ["name"],
                False,
            ),
        ]
    )
    def test_switching_a_partner_off_revokes_its_sessions(
        self,
        _name: str,
        was_partner: bool,
        changes: dict,
        update_fields: list[str] | None,
        expects_revoke: bool,
    ) -> None:
        app = self._make_app("Partner", "partner_client_id", is_provisioning_partner=was_partner)
        access_token = OAuthAccessToken.objects.create(
            application=app, user=self.user, token="partner_access", expires=timezone.now() + timedelta(minutes=5)
        )
        refresh_token = OAuthRefreshToken.objects.create(
            application=app, user=self.user, token="partner_refresh", access_token=access_token
        )

        for field, value in changes.items():
            setattr(app, field, value)
        app.save(update_fields=update_fields)

        refresh_token.refresh_from_db()
        app.refresh_from_db()
        self.assertEqual(OAuthAccessToken.objects.filter(pk=access_token.pk).exists(), not expects_revoke)
        self.assertEqual(refresh_token.revoked is not None, expects_revoke)
        self.assertEqual(app.sessions_revoked_at is not None, expects_revoke)

    def test_a_stale_full_save_revokes_a_partner_switched_on_since_it_loaded(self) -> None:
        app = self._make_app("Partner", "partner_client_id", is_provisioning_partner=False)
        refresh_token = OAuthRefreshToken.objects.create(application=app, user=self.user, token="partner_refresh")
        OAuthApplication.objects.filter(pk=app.pk).update(is_provisioning_partner=True)

        app.name = "Renamed Partner"
        app.save()

        app.refresh_from_db()
        refresh_token.refresh_from_db()
        self.assertFalse(app.is_provisioning_partner)
        self.assertIsNotNone(refresh_token.revoked)

    def test_a_failed_revoke_keeps_the_partner_switched_on(self) -> None:
        app = self._make_app("Partner", "partner_client_id", is_provisioning_partner=True)
        refresh_token = OAuthRefreshToken.objects.create(application=app, user=self.user, token="partner_refresh")

        app.is_provisioning_partner = False
        with (
            patch("posthog.models.oauth.revoke_application_sessions", side_effect=DatabaseError("statement timeout")),
            self.assertRaises(DatabaseError),
        ):
            app.save(update_fields=["is_provisioning_partner"])

        app.refresh_from_db()
        refresh_token.refresh_from_db()
        self.assertTrue(app.is_provisioning_partner)
        self.assertIsNone(refresh_token.revoked)


class TestCarriesProvisioningConfig(SimpleTestCase):
    @parameterized.expand(
        [
            # The backfill writes a config to every row, so an ordinary OAuth app ends up with a
            # populated blob. Owing a partner quota has to key on what the config says, or every
            # OAuth app's refresh starts consuming the partner token-exchange bucket.
            ("all_default_config", {"is_provisioning_partner": False, "config": ProvisioningConfig()}, False),
            ("partner_flag", {"is_provisioning_partner": True, "config": ProvisioningConfig()}, True),
            # An admin disabling a partner clears the flag, and its outstanding tokens must stay
            # throttled rather than being exempted by the same action.
            (
                "disabled_partner",
                {"is_provisioning_partner": False, "config": ProvisioningConfig(disabled=True)},
                True,
            ),
            (
                "quota_recorded",
                {"is_provisioning_partner": False, "config": ProvisioningConfig(rate_limits={"account_requests": 5})},
                True,
            ),
        ]
    )
    def test_carries_provisioning_config(self, _name: str, fields: dict, expected: bool) -> None:
        app = OAuthApplication(
            is_provisioning_partner=fields["is_provisioning_partner"],
            _provisioning_config=fields["config"].model_dump(mode="json"),
        )
        assert app.carries_provisioning_config is expected


class TestNormalizeRateLimits(SimpleTestCase):
    @parameterized.expand(
        [
            # The old fixed-field shape stored these two for "no override" and "unlimited".
            ("null_is_no_override", {"account_requests": None}, {}),
            ("zero_becomes_unlimited", {"account_requests": 0}, {"account_requests": UNLIMITED_OVERRIDE}),
            ("negative_stays_unlimited", {"account_requests": -1}, {"account_requests": UNLIMITED_OVERRIDE}),
            ("value_is_kept", {"account_requests": 5}, {"account_requests": 5}),
            # The config is re-parsed on every read, so a value the validator cannot coerce has
            # to drop out rather than raise and fail every request for that partner.
            ("unreadable_value_is_dropped", {"account_requests": {}}, {}),
            ("unreadable_text_is_dropped", {"account_requests": "many"}, {}),
            ("readable_value_survives_an_unreadable_sibling", {"a": [], "b": 5}, {"b": 5}),
        ]
    )
    def test_normalize_rate_limits(self, _name: str, stored: dict, expected: dict) -> None:
        assert ProvisioningConfig(rate_limits=stored).rate_limits == expected


class TestNormalizeCimdUrl(SimpleTestCase):
    # `CIMDVerificationToken.cimd_url` stores this function's output directly, and migration
    # 1296_backfill_cimd_verification_token_url keeps a frozen copy of the same logic. Changing
    # what any of these inputs normalize to silently unverifies every stored token bound to a
    # URL of that shape, with no test failure elsewhere — that's what this table pins.
    @parameterized.expand(
        [
            ("trailing_slash", "https://a.example.com/cimd.json/", "https://a.example.com/cimd.json"),
            ("multiple_trailing_slashes", "https://a.example.com/cimd.json///", "https://a.example.com/cimd.json"),
            ("uppercase_host", "https://A.Example.COM/cimd.json", "https://a.example.com/cimd.json"),
            ("uppercase_scheme", "HTTPS://a.example.com/cimd.json", "https://a.example.com/cimd.json"),
            ("default_port_443", "https://a.example.com:443/cimd.json", "https://a.example.com/cimd.json"),
            ("port_zero", "https://a.example.com:0/cimd.json", "https://a.example.com/cimd.json"),
            ("path_params_stripped", "https://a.example.com/cimd.json;evil", "https://a.example.com/cimd.json"),
            ("surrounding_space", "  https://a.example.com/cimd.json  ", "https://a.example.com/cimd.json"),
        ]
    )
    def test_equivalent_spellings_collapse(self, _name, raw, expected):
        self.assertEqual(normalize_cimd_url(raw), expected)

    @parameterized.expand(
        [
            ("non_default_port", "https://a.example.com:8443/cimd.json"),
            ("path_case_is_significant", "https://a.example.com/CIMD.json"),
            ("different_path", "https://a.example.com/other.json"),
        ]
    )
    def test_distinct_documents_stay_distinct(self, _name, other):
        self.assertNotEqual(normalize_cimd_url(other), normalize_cimd_url("https://a.example.com/cimd.json"))

    @parameterized.expand(
        [
            ("non_numeric_port", "https://a.example.com:abc/cimd.json"),
            ("out_of_range_port", "https://a.example.com:99999/cimd.json"),
            # urlparse() itself raises "Invalid IPv6 URL" here, not just the .port accessor —
            # the case that reached _token_is_bound_to_url as an uncaught 500 on /authorize.
            ("invalid_ipv6_literal", "https://[::1/x.json"),
        ]
    )
    def test_unparseable_url_returns_sentinel_instead_of_raising(self, _name, raw):
        self.assertEqual(normalize_cimd_url(raw), UNNORMALIZABLE_CIMD_URL)


class TestOAuthConnectionLocks(TransactionTestCase):
    def setUp(self) -> None:
        self.organization = Organization.objects.create(name="Lock Org")
        self.user = User.objects.create(email="locks@example.com")
        self.app = OAuthApplication.objects.create(
            name="Lock app",
            client_id="lock_app",
            client_secret="lock_app_secret",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            algorithm="RS256",
        )
        self.access_token = OAuthAccessToken.objects.create(
            application=self.app,
            user=self.user,
            token="pha_lock_test",
            expires=timezone.now() + timedelta(hours=1),
            scope="query:read",
        )
        self.refresh_token = OAuthRefreshToken.objects.create(
            application=self.app,
            user=self.user,
            token="phr_lock_test",
            access_token=self.access_token,
            token_family=uuid.uuid4(),
        )

    def _race(
        self, before: Callable[[], object], after: Callable[[object], None], contender: Callable[[], object]
    ) -> object:
        """Runs `contender` while another connection sits between `before` and `after` in one open transaction."""
        held, release = threading.Event(), threading.Event()
        contender_pid: list[int] = []
        results: list[object] = []
        errors: dict[str, BaseException] = {}

        def hold() -> None:
            try:
                with transaction.atomic():
                    state = before()
                    held.set()
                    release.wait(timeout=10)
                    after(state)
            except Exception as error:
                errors["holder"] = error
            finally:
                held.set()
                connection.close()

        def contend() -> None:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    contender_pid.append(cursor.fetchone()[0])
                results.append(contender())
            except Exception as error:
                errors["contender"] = error
            finally:
                connection.close()

        holder = threading.Thread(target=hold)
        holder.start()
        held.wait(timeout=10)
        racer = threading.Thread(target=contend)
        racer.start()
        wait_until(lambda: not racer.is_alive() or self._waits_on_a_lock(contender_pid))
        release.set()
        holder.join(timeout=10)
        racer.join(timeout=10)
        for side, error in errors.items():
            raise AssertionError(f"the {side} thread failed") from error
        return results[0]

    def _waits_on_a_lock(self, pids: list[int]) -> bool:
        if not pids:
            return False
        with connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted)", [pids[0]])
            return bool(cursor.fetchone()[0])

    def test_deep_link_login_waits_for_an_app_wide_revoke(self) -> None:
        request = RequestFactory().get("/")
        request.session = SessionStore()

        logged_in = self._race(
            before=lambda: revoke_application_sessions(self.app),
            after=lambda _state: None,
            contender=lambda: login_with_live_oauth_connection(
                request, self.user, self.app.id, self.refresh_token.token_family
            ),
        )

        assert logged_in is False

    def test_family_for_a_link_waits_for_a_refresh_in_flight(self) -> None:
        OAuthRefreshToken.objects.filter(pk=self.refresh_token.pk).update(token_family=None)

        def read_the_token_to_rotate() -> OAuthRefreshToken:
            lock_oauth_connection(user_id=self.user.id, application_id=self.app.id)
            return OAuthRefreshToken.objects.get(pk=self.refresh_token.pk)

        def rotate(old: object) -> None:
            assert isinstance(old, OAuthRefreshToken)
            OAuthRefreshToken.objects.filter(pk=old.pk).update(revoked=timezone.now(), access_token=None)
            OAuthAccessToken.objects.filter(pk=self.access_token.pk).delete()
            OAuthRefreshToken.objects.create(
                application=self.app, user=self.user, token="phr_rotated", token_family=old.token_family
            )

        family = self._race(
            before=read_the_token_to_rotate,
            after=rotate,
            contender=lambda: oauth_connection_family(self.access_token),
        )

        assert family is None or OAuthRefreshToken.objects.filter(token_family=family, revoked__isnull=True).exists()
