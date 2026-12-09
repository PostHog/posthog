import json
import uuid
import ipaddress
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import ANY, MagicMock, patch

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY, get_user, load_backend
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.core.asgi import get_asgi_application
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.module_loading import import_string

import requests
from asgiref.sync import sync_to_async
from django_otp.oath import totp
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.util import random_hex
from httpx import ASGITransport, AsyncClient
from parameterized import parameterized
from rest_framework import authentication, status
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory
from social_django.models import UserSocialAuth
from two_factor.utils import totp_digits
from two_factor.views.core import REMEMBER_COOKIE_PREFIX

from posthog.api.authentication import (
    password_reset_token_generator,
    social_grant_staff_to_google_workspace_members,
    social_login_notification,
)
from posthog.api.email_verification import is_email_verification_disabled
from posthog.api.oauth.cimd import CIMDFetchError
from posthog.api.test.test_code_based_verification import workflows_refuses_the_recipient
from posthog.auth import (
    ExportRendererAuthentication,
    InternalAPIUser,
    JwtAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    ProjectSecretAPIKeyAuthentication,
    ProjectSecretAPIKeyUser,
    SessionAuthentication,
    WidgetAuthentication,
    _extract_phs_token,
    mint_export_renderer_token,
)
from posthog.clickhouse.query_tagging import AccessMethod, get_query_tags, tags_context
from posthog.helpers.dev_oauth_connectors import DEV_OAUTH_CONNECTOR_CIMD_URLS, seed_dev_oauth_connectors
from posthog.helpers.user_devices import (
    KNOWN_DEVICE_COOKIE,
    build_known_device_cookie_value,
    has_valid_known_device_cookie,
)
from posthog.inbox_providers import InboxProvider
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.middleware import KnownLoginDeviceCookieMiddleware
from posthog.models import User
from posthog.models.activity_logging.signal_handlers import post_login
from posthog.models.instance_setting import override_instance_config
from posthog.models.integration import Integration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.team.team import Team
from posthog.models.user import UserType
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.session.activity import session_public_id
from posthog.test.api_keys import create_project_secret_api_key
from posthog.test.authentication_checks import covers_authentication
from posthog.workos_radar import RadarAttempt, RadarVerdict
from posthog.workos_radar_signal_handlers import RADAR_LOGIN_ATTEMPT_CACHE_ALIAS

from products.exports.backend.models.exported_asset import ExportedAsset
from products.feature_flags.backend.models.feature_flag import FeatureFlag

VALID_TEST_PASSWORD = "mighty-strong-secure-1337!!"


def totp_str(key):
    return str(totp(key)).zfill(totp_digits())


class TestLoginPrecheckAPI(APIBaseTest):
    """
    Tests the login precheck API.
    Please note additional login tests are included in ee/api/test/test_authentication.py
    """

    CONFIG_AUTO_LOGIN = False

    def test_login_precheck_with_unenforced_sso(self):
        OrganizationDomain.objects.create(
            domain="witw.app",
            organization=self.organization,
            verified_at=timezone.now(),
        )

        response = self.client.post("/api/login/precheck", {"email": "any_user_name_here@witw.app"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": None,
                "saml_available": False,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": False,
                "password_login_available": True,
                "social_providers": [],
            },
        )

    def test_login_precheck_with_sso_enforced_with_invalid_license(self):
        # Note no Enterprise license can be found
        OrganizationDomain.objects.create(
            domain="witw.app",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )
        User.objects.create_and_join(self.organization, "spain@witw.app", self.CONFIG_PASSWORD)

        response = self.client.post("/api/login/precheck", {"email": "spain@witw.app"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": None,
                "saml_available": False,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": True,
                "password_login_available": True,
                "social_providers": [],
            },
        )

    def test_login_precheck_returns_webauthn_credentials_for_user_with_verified_passkey(self):
        from posthog.models.webauthn_credential import WebauthnCredential

        user = User.objects.create_and_join(self.organization, "passkey_user@posthog.com", self.CONFIG_PASSWORD)
        WebauthnCredential.objects.create(
            user=user,
            credential_id=b"test-credential-id-123",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal", "hybrid"],
            verified=True,
        )

        response = self.client.post("/api/login/precheck", {"email": "passkey_user@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        self.assertEqual(response_data["sso_enforcement"], None)
        self.assertEqual(response_data["saml_available"], False)
        self.assertEqual(len(response_data["webauthn_credentials"]), 1)
        self.assertEqual(response_data["webauthn_credentials"][0]["type"], "public-key")
        self.assertEqual(response_data["webauthn_credentials"][0]["transports"], ["internal", "hybrid"])

    def test_login_precheck_offers_only_the_resolved_accounts_passkeys(self):
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        abandoned = User.objects.create_and_join(self.organization, "twin@posthog.com", None)
        in_use = User.objects.create_and_join(self.organization, "twin-alt@posthog.com", self.CONFIG_PASSWORD)
        User.objects.filter(pk=in_use.pk).update(email="Twin@posthog.com", last_login=timezone.now())
        for owner, credential_id in ((abandoned, b"abandoned-credential"), (in_use, b"in-use-credential")):
            WebauthnCredential.objects.create(
                user=owner,
                credential_id=credential_id,
                label="Passkey",
                public_key=b"test-public-key",
                algorithm=-7,
                counter=0,
                transports=["internal"],
                verified=True,
            )

        response = self.client.post("/api/login/precheck", {"email": "twin@posthog.com"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [credential["id"] for credential in response.json()["webauthn_credentials"]],
            [bytes_to_base64url(b"in-use-credential")],
        )

    def test_login_precheck_does_not_return_unverified_webauthn_credentials(self):
        from posthog.models.webauthn_credential import WebauthnCredential

        user = User.objects.create_and_join(self.organization, "unverified_passkey@posthog.com", self.CONFIG_PASSWORD)
        WebauthnCredential.objects.create(
            user=user,
            credential_id=b"unverified-credential-id",
            label="Unverified Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=False,
        )

        response = self.client.post("/api/login/precheck", {"email": "unverified_passkey@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        self.assertEqual(response_data["webauthn_credentials"], [])

    def test_login_precheck_returns_empty_webauthn_credentials_for_unknown_user(self):
        response = self.client.post("/api/login/precheck", {"email": "nonexistent@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        self.assertEqual(response_data["webauthn_credentials"], [])

    def test_login_precheck_returns_multiple_webauthn_credentials(self):
        from posthog.models.webauthn_credential import WebauthnCredential

        user = User.objects.create_and_join(self.organization, "multi_passkey@posthog.com", self.CONFIG_PASSWORD)
        WebauthnCredential.objects.create(
            user=user,
            credential_id=b"credential-1",
            label="Passkey 1",
            public_key=b"public-key-1",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        WebauthnCredential.objects.create(
            user=user,
            credential_id=b"credential-2",
            label="Passkey 2",
            public_key=b"public-key-2",
            algorithm=-7,
            counter=0,
            transports=["usb"],
            verified=True,
        )

        response = self.client.post("/api/login/precheck", {"email": "multi_passkey@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_data = response.json()

        self.assertEqual(len(response_data["webauthn_credentials"]), 2)

    def test_login_precheck_reports_password_login_available_for_user_with_password(self):
        User.objects.create_and_join(self.organization, "with_password@posthog.com", self.CONFIG_PASSWORD)

        response = self.client.post("/api/login/precheck", {"email": "with_password@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["password_login_available"], True)

    def test_login_precheck_reports_password_login_unavailable_for_passwordless_user(self):
        User.objects.create_and_join(self.organization, "no_password@posthog.com", None)

        response = self.client.post("/api/login/precheck", {"email": "no_password@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": None,
                "saml_available": False,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": True,
                "password_login_available": False,
                "social_providers": [],
            },
        )

    def test_login_precheck_reports_password_login_unavailable_for_blank_password(self):
        # `has_usable_password()` is True for an empty password, so this exercises the `bool(...)` half
        # of the check — a blank password is not something anyone can log in with.
        user = User.objects.create_and_join(self.organization, "blank_password@posthog.com", None)
        User.objects.filter(pk=user.pk).update(password="")

        response = self.client.post("/api/login/precheck", {"email": "blank_password@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["password_login_available"], False)

    def test_login_precheck_returns_linked_social_provider_configured_on_instance(self):
        user = User.objects.create_and_join(self.organization, "github_user@posthog.com", None)
        UserSocialAuth.objects.create(user=user, provider="github", uid="12345")

        with self.settings(SOCIAL_AUTH_GITHUB_KEY="key", SOCIAL_AUTH_GITHUB_SECRET="secret"):
            response = self.client.post("/api/login/precheck", {"email": "github_user@posthog.com"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["password_login_available"], False)
        self.assertEqual(response.json()["social_providers"], ["github"])

    def test_login_precheck_omits_linked_social_provider_not_configured_on_instance(self):
        # Offering this provider would render a button that can't work.
        user = User.objects.create_and_join(self.organization, "github_user@posthog.com", None)
        UserSocialAuth.objects.create(user=user, provider="github", uid="12345")

        with self.settings(SOCIAL_AUTH_GITHUB_KEY=None, SOCIAL_AUTH_GITHUB_SECRET=None):
            response = self.client.post("/api/login/precheck", {"email": "github_user@posthog.com"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["social_providers"], [])

    @parameterized.expand(
        [
            ("active", True, True),
            ("deactivated", False, True),
            ("unknown", None, False),
        ]
    )
    def test_login_precheck_reports_whether_an_account_exists(
        self, _name: str, user_is_active: bool | None, expected_account_exists: bool
    ) -> None:
        # The auth page sends `account_exists: false` to the signup step. Signup cannot reuse a
        # deactivated account's email, so that account must route to the login step instead.
        email = "routed@posthog.com"
        if user_is_active is not None:
            user = User.objects.create_and_join(self.organization, email, None)
            user.is_active = user_is_active
            user.save()

        response = self.client.post("/api/login/precheck", {"email": email.upper()})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["account_exists"], expected_account_exists)
        if not expected_account_exists:
            self.assertEqual(response.json()["password_login_available"], True)
            self.assertEqual(response.json()["social_providers"], [])

    def test_login_precheck_is_rate_limited_by_ip(self):
        cache.clear()
        # Don't leave 30 throttle entries behind for whatever test runs next.
        self.addCleanup(cache.clear)
        with self.settings(E2E_TESTING=False):
            for i in range(30):
                response = self.client.post("/api/login/precheck", {"email": f"enumerate-{i}@posthog.com"})
                self.assertEqual(response.status_code, status.HTTP_200_OK, f"request {i} was throttled early")

            response = self.client.post("/api/login/precheck", {"email": "enumerate-30@posthog.com"})
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_login_precheck_is_not_rate_limited_for_the_callers_own_email(self):
        # The time-sensitive re-auth modal prechecks the logged-in user's own email on a timer, and it
        # tells them nothing they don't already have.
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(self.user)

        with self.settings(E2E_TESTING=False):
            for i in range(35):
                response = self.client.post("/api/login/precheck", {"email": self.user.email.upper()})
                self.assertEqual(response.status_code, status.HTTP_200_OK, f"request {i} was throttled")

    def test_login_precheck_is_rate_limited_for_an_authenticated_caller_probing_other_emails(self):
        # Being signed in with any account must not buy unlimited enumeration of other people's
        # sign-in methods — the endpoint is `AllowAny` and has no ownership check.
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(self.user)

        with self.settings(E2E_TESTING=False):
            for i in range(30):
                response = self.client.post("/api/login/precheck", {"email": f"victim-{i}@posthog.com"})
                self.assertEqual(response.status_code, status.HTTP_200_OK, f"request {i} was throttled early")

            response = self.client.post("/api/login/precheck", {"email": "victim-30@posthog.com"})
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_login_precheck_describes_the_account_login_would_authenticate(self):
        # `User.email` is only unique case-*sensitively*, so variations can coexist. Precheck must
        # describe the same account login would authenticate: the one still in use, whichever case
        # the person types.
        User.objects.create_and_join(self.organization, "casey@posthog.com", None)
        with_password = User.objects.create_and_join(self.organization, "casey-alt@posthog.com", self.CONFIG_PASSWORD)
        # `create_user` normalizes the address to lowercase, so write the variation in directly — the
        # accounts this guards against predate that normalization.
        User.objects.filter(pk=with_password.pk).update(email="Casey@posthog.com", last_login=timezone.now())

        for typed_email in ("Casey@posthog.com", "casey@posthog.com"):
            with self.subTest(email=typed_email):
                response = self.client.post("/api/login/precheck", {"email": typed_email})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.json()["password_login_available"], True)


class TestLoginAPI(APIBaseTest):
    """
    Tests the general password login API.
    Please note additional login tests are included in ee/api/test/test_authentication.py (e.g. testing SSO enforcement)
    """

    CONFIG_AUTO_LOGIN = False

    def test_login_resolves_the_email_through_the_indexed_lower_fold(self):
        self.user.is_email_verified = True
        self.user.save()

        with CaptureQueriesContext(connection) as queries:
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # `posthog_user` has an expression index on `LOWER(email)` only, so an `UPPER` comparison
        # from `email__iexact` falls back to a sequential scan on every login attempt.
        user_lookups = [q["sql"] for q in queries.captured_queries if 'FROM "posthog_user"' in q["sql"]]
        self.assertTrue(user_lookups)
        self.assertFalse([sql for sql in user_lookups if "UPPER(" in sql])

    @patch("posthoganalytics.capture")
    def test_user_logs_in_with_email_and_password(self, mock_capture):
        self.user.is_email_verified = True
        self.user.save()
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Test that we're actually logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.user.email)

        # Assert the event was captured.
        session_key = self.client.session.session_key
        assert session_key
        mock_capture.assert_any_call(
            distinct_id=self.user.distinct_id,
            event="user logged in",
            properties={
                "social_provider": "",
                "$ip": "127.0.0.1",
                "session_public_id": str(session_public_id(session_key)),
            },
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )

    def test_login_refused_for_blocked_member_when_org_requires_verified_domain(self):
        # A blocked member has no recovery action a session would enable, so they get a clear
        # refusal instead of a fully gated app.
        self.user.is_email_verified = True
        self.user.save()
        self.organization.enforce_verified_domains = True
        self.organization.save()
        OrganizationDomain.objects.create(
            domain="hogflix.com", organization=self.organization, verified_at=timezone.now()
        )

        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "verified_domain_required")
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_401_UNAUTHORIZED)

    def test_blocked_admin_can_log_in_gated_and_recover_via_the_escape_hatch(self):
        # The full recovery loop: a blocked admin whose session expired logs back in (gated to the
        # whitelist), disables the setting through the escape hatch, and regains full access.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.user.is_email_verified = True
        self.user.save()
        self.organization.enforce_verified_domains = True
        self.organization.save()
        OrganizationDomain.objects.create(
            domain="hogflix.com", organization=self.organization, verified_at=timezone.now()
        )

        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_200_OK)  # whitelisted
        gated = self.client.get(f"/api/projects/{self.team.id}/")
        self.assertEqual(gated.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(gated.json()["code"], "verified_domain_required")

        response = self.client.patch(f"/api/organizations/{self.organization.id}/", {"enforce_verified_domains": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(f"/api/projects/{self.team.id}/").status_code, status.HTTP_200_OK)

    def test_login_moves_user_to_an_organization_that_admits_them(self):
        # A contractor in several orgs must not be locked out of all of them because one turned the
        # setting on — they land in an org that still admits them instead of being refused.
        self.user.is_email_verified = True
        self.user.save()
        permitted_org = Organization.objects.create(name="Permitted org")
        Team.objects.create(organization=permitted_org, name="Permitted project")
        OrganizationMembership.objects.create(organization=permitted_org, user=self.user)
        self.organization.enforce_verified_domains = True
        self.organization.save()
        OrganizationDomain.objects.create(
            domain="hogflix.com", organization=self.organization, verified_at=timezone.now()
        )

        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.current_organization, permitted_org)

    def test_live_session_is_cut_off_when_domain_enforcement_is_enabled(self):
        # Enforcement is re-checked per request, like 2FA, so flipping the setting on takes effect for
        # members who are already logged in and can't be walked around by switching organization.
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"/api/projects/{self.team.id}/").status_code, status.HTTP_200_OK)

        self.organization.enforce_verified_domains = True
        self.organization.save()
        OrganizationDomain.objects.create(
            domain="hogflix.com", organization=self.organization, verified_at=timezone.now()
        )

        response = self.client.get(f"/api/projects/{self.team.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "verified_domain_required")

    def _second_org_with_team(self) -> tuple[Organization, Team]:
        org = Organization.objects.create(name="Permitted org")
        team = Team.objects.create(organization=org, name="Permitted project")
        OrganizationMembership.objects.create(organization=org, user=self.user)
        return org, team

    def _enforce_current_test_org(self) -> None:
        self.organization.enforce_verified_domains = True
        self.organization.save()
        OrganizationDomain.objects.create(
            domain="hogflix.com", organization=self.organization, verified_at=timezone.now()
        )

    def test_cross_org_member_cannot_reach_enforced_org_via_direct_api_access(self):
        # The current organization is a UI preference routing never validates, so enforcement must
        # hold against the URL-resolved organization — otherwise a member of a permitted org keeps
        # full API access to the enforcing one by simply not making it current.
        permitted_org, permitted_team = self._second_org_with_team()
        self.user.current_organization = permitted_org
        self.user.current_team = permitted_team
        self.user.save()
        self._enforce_current_test_org()
        self.client.force_login(self.user)

        response = self.client.get(f"/api/projects/{self.team.id}/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "verified_domain_required")

        response = self.client.get(f"/api/projects/{permitted_team.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_personal_api_key_cannot_reach_enforced_org(self):
        # Personal API keys never pass through session authentication, so this exercises the
        # permission-layer gate: the same key works against a permitted org and not the enforcing one.
        _, permitted_team = self._second_org_with_team()
        self._enforce_current_test_org()
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test key", user=self.user, secure_value=hash_key_value(key_value), scopes=["*"]
        )

        response = self.client.get(f"/api/projects/{self.team.id}/", HTTP_AUTHORIZATION=f"Bearer {key_value}")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "verified_domain_required")

        response = self.client.get(f"/api/projects/{permitted_team.id}/", HTTP_AUTHORIZATION=f"Bearer {key_value}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_service_account_key_reaches_enforced_org(self):
        self._enforce_current_test_org()
        service_account = User.objects.create_and_join(
            self.organization, "deploys@hedgebox.net", None, type=UserType.SERVICE_ACCOUNT
        )
        key_value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="Test key", user=service_account, secure_value=hash_key_value(key_value), scopes=["*"]
        )

        response = self.client.get(f"/api/projects/{self.team.id}/", HTTP_AUTHORIZATION=f"Bearer {key_value}")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def _blocked_admin_parked_in_permitted_org(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        permitted_org, permitted_team = self._second_org_with_team()
        self.user.current_organization = permitted_org
        self.user.current_team = permitted_team
        self.user.save()
        self._enforce_current_test_org()
        self.client.force_login(self.user)

    def test_cross_org_admin_permission_chain_enforced_except_the_escape_hatch(self):
        # OrganizationViewSet's update chain comes from dangerously_get_permissions, which must not
        # skip domain enforcement — but the escape hatch (disabling the setting) must work through
        # it, or a blocked admin could never recover the organization.
        self._blocked_admin_parked_in_permitted_org()

        response = self.client.patch(f"/api/organizations/{self.organization.id}/", {"name": "New name"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "verified_domain_required")

        response = self.client.patch(f"/api/organizations/{self.organization.id}/", {"enforce_verified_domains": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.organization.refresh_from_db()
        self.assertFalse(self.organization.enforce_verified_domains)

    def test_cross_org_admin_cannot_create_invites_for_enforcing_org(self):
        # Invite creation also runs on a custom permission chain; a member the org no longer admits
        # must not be able to act in it, even when inviting a verified-domain email.
        self._blocked_admin_parked_in_permitted_org()

        response = self.client.post(
            f"/api/organizations/{self.organization.id}/invites/", {"target_email": "new@hogflix.com"}
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["code"], "verified_domain_required")

    @patch("posthog.api.authentication.is_email_available", return_value=True)
    @patch("posthog.api.email_verification.send_email_verification_code")
    def test_email_unverified_login_returns_verify_email_pending_with_uuid(
        self, mock_send_code, mock_is_email_available
    ):
        # The signup code flow blocks login with the user uuid in `detail`, so the frontend can
        # route to /verify_email/<uuid> where the code entry form lives.
        self.user.is_email_verified = False
        self.user.save()
        with patch.dict("posthog.inbox_providers._INBOX_PROVIDERS_BY_DOMAIN", {"posthog.com": InboxProvider.GMAIL}):
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "verify_email_pending")
        self.assertEqual(response.json()["detail"], str(self.user.uuid))
        self.assertEqual(response.json()["extra"]["inbox_provider"], "gmail")
        mock_send_code.assert_called_once()

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("posthog.ph_client.posthoganalytics.get_feature_flag", side_effect=RuntimeError("flags down"))
    @patch("posthog.ph_client.posthoganalytics.feature_enabled", side_effect=RuntimeError("flags down"))
    def test_verification_flag_failure_reads_as_verification_required(self, _mock_enabled, _mock_get):
        assert is_email_verification_disabled(self.user) is False

    @patch("posthog.api.authentication.is_email_available", return_value=True)
    @patch("posthog.api.authentication.email_verification_code_verifier.send_code")
    @patch("posthog.api.authentication.is_email_verification_disabled", return_value=True)
    def test_email_unverified_user_can_log_in_if_email_available_but_verification_disabled_flag_is_true(
        self, mock_is_verification_disabled, mock_send_email_verification, mock_is_email_available
    ):
        self.user.is_email_verified = False
        self.user.save()
        self.assertEqual(self.user.is_email_verified, False)
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Test that we're actually logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.user.email)

        mock_is_verification_disabled.assert_called_once()
        mock_is_email_available.assert_called_once()
        mock_send_email_verification.assert_not_called()

    @patch("posthog.api.authentication.is_email_available", return_value=True)
    @patch("posthog.api.authentication.email_verification_code_verifier.send_code")
    def test_email_unverified_null_user_can_log_in_if_email_available(
        self, mock_send_email_verification, mock_is_email_available
    ):
        """When email verification was added, existing users were set to is_email_verified=null.
        If someone is null they should still be allowed to log in until we explicitly decide to lock them out."""
        self.assertEqual(self.user.is_email_verified, None)
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Test that we are logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_is_email_available.assert_called_once()
        # Assert the email was sent.
        mock_send_email_verification.assert_called_once_with(self.user)

    def test_service_account_cant_login_with_a_correct_password(self):
        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)

        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json(), self.ERROR_INVALID_CREDENTIALS)
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_401_UNAUTHORIZED)

    def test_session_of_a_service_account_resolves_to_no_user(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_200_OK)

        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)

        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_401_UNAUTHORIZED)

    def test_email_unverified_null_user_still_logs_in_when_the_code_email_is_refused(self):
        with workflows_refuses_the_recipient():
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_200_OK)

    def test_email_unverified_login_reports_a_refused_code_email(self):
        self.user.is_email_verified = False
        self.user.save()

        with workflows_refuses_the_recipient():
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(response.json()["code"], "email_verification_code_undeliverable")
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("posthoganalytics.capture")
    def test_user_cant_login_with_incorrect_password(self, mock_capture):
        invalid_passwords = ["1234", "abcdefgh", "testpassword1234", "😈😈😈"]

        for password in invalid_passwords:
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": password})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json(), self.ERROR_INVALID_CREDENTIALS)

            # Assert user is not logged in
            response = self.client.get("/api/users/@me/")
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertNotIn("email", response.json())

        # Events never get reported
        mock_capture.assert_not_called()

    @patch("posthoganalytics.capture")
    def test_user_cant_login_with_incorrect_email(self, mock_capture):
        response = self.client.post(
            "/api/login",
            {"email": "user2@posthog.com", "password": self.CONFIG_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json(), self.ERROR_INVALID_CREDENTIALS)

        # Assert user is not logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn("email", response.json())

        # Events never get reported
        mock_capture.assert_not_called()

    def test_cant_login_without_required_attributes(self):
        required_attributes = ["email", "password"]

        for attribute in required_attributes:
            body = {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}
            body.pop(attribute)

            response = self.client.post("/api/login/", body)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "required",
                    "detail": "This field is required.",
                    "attr": attribute,
                },
            )

            # Assert user is not logged in
            response = self.client.get("/api/users/@me/")
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_login_endpoint_is_protected_against_brute_force_attempts(self):
        User.objects.create(email="new_user@posthog.com", password="87654321")

        # Fill the attempt limit
        with self.settings(AXES_ENABLED=True, AXES_FAILURE_LIMIT=3):
            for _ in range(0, 2):
                response = self.client.post(
                    "/api/login",
                    {"email": "new_user@posthog.com", "password": "invalid"},
                )
                self.assertIn(response.status_code, [status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN])
                self.assertEqual(response.json(), self.ERROR_INVALID_CREDENTIALS)

                # Assert user is not logged in
                response = self.client.get("/api/users/@me/")
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

            response = self.client.post("/api/login", {"email": "new_user@posthog.com", "password": "invalid"})
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                response.json(),
                {
                    "type": "authentication_error",
                    "code": "too_many_failed_attempts",
                    "detail": "Too many failed login attempts. Please try again in 10 minutes.",
                    "attr": None,
                },
            )

    def test_login_lockout_is_ip_based(self):
        """Verify brute force lockout applies per-IP, not globally"""
        User.objects.create(email="locktest@posthog.com", password="87654321")

        with self.settings(AXES_ENABLED=True, AXES_FAILURE_LIMIT=3):
            # Lock out IP 1.1.1.1 with 3 failed attempts
            for _ in range(3):
                self.client.post(
                    "/api/login",
                    {"email": "locktest@posthog.com", "password": "invalid"},
                    REMOTE_ADDR="1.1.1.1",
                )

            # Verify IP 1.1.1.1 is locked (403 even with correct credentials)
            response = self.client.post(
                "/api/login",
                {"email": "locktest@posthog.com", "password": "87654321"},
                REMOTE_ADDR="1.1.1.1",
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(response.json()["code"], "too_many_failed_attempts")

            # Verify different IP 2.2.2.2 can still attempt login (not locked)
            response = self.client.post(
                "/api/login",
                {"email": "locktest@posthog.com", "password": "87654321"},
                REMOTE_ADDR="2.2.2.2",
            )
            # Second IP is not locked, so can attempt login
            self.assertNotEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@override_settings(WORKOS_RADAR_ENABLED=True, WORKOS_RADAR_API_KEY="test_key", WORKOS_RADAR_CLIENT_ID="client_123")
class TestLoginRadar(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    def setUp(self):
        super().setUp()
        self.user.is_email_verified = True
        self.user.save()

    @patch("posthog.workos_radar._call_radar_api", return_value=RadarAttempt(verdict=RadarVerdict.BLOCK))
    def test_enforced_block_refuses_the_login_with_the_browser_signals(self, mock_call_api):
        with override_instance_config("WORKOS_RADAR_LOGIN_MODE", "enforce"):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD, "radar_signals_id": "signals_abc"},
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["code"] == "suspicious_attempt_blocked"
        assert mock_call_api.call_args[1]["signals_id"] == "signals_abc"
        assert self.client.get("/api/users/@me/").status_code == status.HTTP_401_UNAUTHORIZED

    @patch("posthog.workos_radar._call_radar_api", return_value=RadarAttempt(verdict=RadarVerdict.BLOCK))
    def test_enforced_blocks_count_toward_the_lockout(self, mock_call_api):
        credentials = {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}

        with (
            self.settings(AXES_ENABLED=True, AXES_FAILURE_LIMIT=2),
            override_instance_config("WORKOS_RADAR_LOGIN_MODE", "enforce"),
        ):
            codes = [
                self.client.post("/api/login", credentials, REMOTE_ADDR="3.3.3.3").json()["code"] for _ in range(3)
            ]

        # The attempt that reaches the limit gets the lockout response, as a wrong password does
        assert codes == ["suspicious_attempt_blocked", "too_many_failed_attempts", "too_many_failed_attempts"]
        assert mock_call_api.call_count == 2

    @override_settings(CLOUDFLARE_TURNSTILE_SITE_KEY="site_key_123")
    @patch("posthog.turnstile.OPEN_CHALLENGE_LIMIT", 2)
    @patch("posthog.workos_radar._call_radar_api", return_value=RadarAttempt(verdict=RadarVerdict.CHALLENGE))
    def test_unsolved_challenges_block_the_address_without_counting_toward_the_lockout(self, _mock_call_api):
        credentials = {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}
        # A fresh IP, because the open challenge count lives in the shared Redis for the whole window
        ip = str(ipaddress.IPv6Address(uuid.uuid4().int))

        with (
            self.settings(AXES_ENABLED=True, AXES_FAILURE_LIMIT=2),
            override_instance_config("WORKOS_RADAR_LOGIN_MODE", "enforce"),
        ):
            codes = [self.client.post("/api/login", credentials, REMOTE_ADDR=ip).json()["code"] for _ in range(3)]
            other_address_code = self.client.post(
                "/api/login", {**credentials, "email": "colleague@example.com"}, REMOTE_ADDR=ip
            ).json()["code"]

        assert codes == ["challenge_required", "challenge_required", "suspicious_attempt_blocked"]
        assert other_address_code == "challenge_required"

    @override_settings(CLOUDFLARE_TURNSTILE_SITE_KEY="site_key_123")
    @patch("posthog.workos_radar.workos_radar_check")
    def test_a_turnstile_token_in_shadow_mode_does_not_skip_radar(self, mock_check):
        mock_check.return_value.status_code = 200
        mock_check.return_value.json.return_value = {"verdict": "allow", "attempt_id": "radar_att_01ABC"}

        with override_instance_config("WORKOS_RADAR_LOGIN_MODE", "shadow"):
            response = self.client.post(
                "/api/login",
                {
                    "email": self.CONFIG_EMAIL,
                    "password": self.CONFIG_PASSWORD,
                    "turnstile_token": "turnstile_abc",
                    "challenge_nonce": "challenge:abc:uuid",
                },
            )

        assert response.status_code == status.HTTP_200_OK
        assert mock_check.call_count == 1

    @override_settings(CLOUDFLARE_TURNSTILE_SITE_KEY="site_key_123")
    @patch("posthog.workos_radar.verify_turnstile_token", return_value=True)
    @patch("posthog.workos_radar.workos_radar_report")
    @patch(
        "posthog.workos_radar._call_radar_api",
        return_value=RadarAttempt(verdict=RadarVerdict.CHALLENGE, attempt_id="radar_att_01ABC"),
    )
    def test_an_enforced_challenge_signs_in_once_turnstile_is_solved(
        self, mock_call_api, mock_put, mock_verify_turnstile
    ):
        mock_put.return_value.status_code = 200
        credentials = {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}

        with (
            override_instance_config("WORKOS_RADAR_LOGIN_MODE", "enforce"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            challenged = self.client.post("/api/login", credentials)
            assert self.client.get("/api/users/@me/").status_code == status.HTTP_401_UNAUTHORIZED
            solved = self.client.post(
                "/api/login",
                {
                    **credentials,
                    "turnstile_token": "turnstile_abc",
                    "challenge_nonce": challenged.json()["extra"]["challenge_nonce"],
                },
            )

        assert challenged.status_code == status.HTTP_428_PRECONDITION_REQUIRED
        assert challenged.json()["extra"]["turnstile_site_key"] == "site_key_123"
        assert solved.status_code == status.HTTP_200_OK
        assert self.client.get("/api/users/@me/").status_code == status.HTTP_200_OK
        assert mock_call_api.call_count == 1
        assert mock_verify_turnstile.call_args[0][0] == "turnstile_abc"
        assert [(c[0][0], c[1]["json"]) for c in mock_put.call_args_list] == [
            (self.RADAR_ATTEMPT_ID, {"attempt_status": "success", "challenge_status": "success"})
        ]

    @parameterized.expand([("shadow", "shadow", "site_key_123"), ("enforce_without_a_site_key", "enforce", "")])
    @patch(
        "posthog.workos_radar._call_radar_api",
        return_value=RadarAttempt(verdict=RadarVerdict.CHALLENGE, attempt_id="radar_att_01ABC"),
    )
    def test_a_challenge_verdict_signs_in_when_the_login_cannot_show_it(self, _name, mode, site_key, _mock_call_api):
        with (
            override_settings(CLOUDFLARE_TURNSTILE_SITE_KEY=site_key),
            override_instance_config("WORKOS_RADAR_LOGIN_MODE", mode),
        ):
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        assert response.status_code == status.HTTP_200_OK

    @patch("posthog.workos_radar._call_radar_api", return_value=RadarAttempt(verdict=RadarVerdict.ALLOW))
    def test_radar_gets_the_stored_address_when_the_typed_one_is_a_variant(self, mock_call_api):
        with override_instance_config("WORKOS_RADAR_LOGIN_MODE", "shadow"):
            response = self.client.post(
                "/api/login", {"email": self.user.email.upper(), "password": self.CONFIG_PASSWORD}
            )

        assert response.status_code == status.HTTP_200_OK
        assert mock_call_api.call_args[1]["email"] == self.user.email

    RADAR_ATTEMPT_ID = "radar_att_01ABC"

    def _password_login(self, password: str | None) -> Any:
        with override_instance_config("WORKOS_RADAR_LOGIN_MODE", "shadow"), self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/api/login", {"email": self.user.email, "password": password})

    def _totp_login(self, device: Any) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/api/login/token", {"token": totp_str(device.bin_key)})

    @parameterized.expand([("correct_password", True, 1), ("wrong_password", False, 0)])
    @patch("posthog.workos_radar.workos_radar_report")
    @patch(
        "posthog.workos_radar._call_radar_api",
        return_value=RadarAttempt(verdict=RadarVerdict.ALLOW, attempt_id="radar_att_01ABC"),
    )
    def test_a_login_reports_its_radar_attempt_only_when_it_signs_in(
        self, _name, correct_password, expected_reports, _mock_call_api, mock_put
    ):
        mock_put.return_value.status_code = 200

        self._password_login(self.CONFIG_PASSWORD if correct_password else "not-the-password")

        assert mock_put.call_count == expected_reports
        if expected_reports:
            assert mock_put.call_args[0][0] == self.RADAR_ATTEMPT_ID
            assert mock_put.call_args[1]["json"] == {"attempt_status": "success"}

    @parameterized.expand(
        [
            ("without_2fa", False, False, 1),
            ("with_2fa", True, False, 1),
            ("without_2fa_while_the_cache_is_down", False, True, 1),
            ("with_2fa_while_the_cache_is_down_signs_in_without_a_report", True, True, 0),
        ]
    )
    @patch("posthog.workos_radar.workos_radar_report")
    @patch(
        "posthog.workos_radar._call_radar_api",
        return_value=RadarAttempt(verdict=RadarVerdict.ALLOW, attempt_id="radar_att_01ABC"),
    )
    def test_a_login_reports_its_radar_attempt_after_the_second_factor(
        self, _name, two_factor, cache_down, expected_reports, _mock_call_api, mock_put
    ):
        mock_put.return_value.status_code = 200
        device = self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6) if two_factor else None  # type: ignore
        # Signing in to another account first makes login() flush the session that holds the attempt
        other = User.objects.create_and_join(self.organization, "other@posthog.com", "a-password-for-other")
        self.client.force_login(other)
        broken_cache = MagicMock(
            **{f"{op}.side_effect": ConnectionError("cache down") for op in ("get", "set", "delete")}
        )

        broken_caches = {RADAR_LOGIN_ATTEMPT_CACHE_ALIAS: broken_cache}

        with patch("posthog.workos_radar_signal_handlers.caches", broken_caches) if cache_down else nullcontext():
            first = self._password_login(self.CONFIG_PASSWORD)
            if device:
                assert first.json()["code"] == "2fa_required"
                mock_put.assert_not_called()
                assert self._totp_login(device).status_code == 200
            else:
                assert first.status_code == 200

        assert [c[0][0] for c in mock_put.call_args_list] == [self.RADAR_ATTEMPT_ID] * expected_reports

    @parameterized.expand([("without_a_resend", None, 20), ("after_a_resend", 25, 50)])
    @pytest.mark.disable_mock_code_based_verifier
    @patch("posthog.workos_radar.workos_radar_report")
    @patch(
        "posthog.workos_radar._call_radar_api",
        return_value=RadarAttempt(verdict=RadarVerdict.ALLOW, attempt_id="radar_att_01ABC"),
    )
    def test_an_emailed_code_login_reports_its_radar_attempt_while_the_code_is_valid(
        self, _name, resend_after_minutes, verify_after_minutes, _mock_call_api, mock_put
    ):
        mock_put.return_value.status_code = 200

        with (
            patch("posthog.helpers.two_factor_session.is_email_available", return_value=True),
            patch("posthog.helpers.two_factor_session.is_http_email_service_available", return_value=True),
            patch("posthog.tasks.email.send_code_based_verification") as mock_send,
        ):
            assert self._password_login(self.CONFIG_PASSWORD).json()["code"] == "code_based_verification_required"
            if resend_after_minutes is not None:
                with time_machine.travel(timedelta(minutes=resend_after_minutes)):
                    assert self.client.post("/api/login/code-based-verification/resend/").status_code == 200
            with (
                time_machine.travel(timedelta(minutes=verify_after_minutes)),
                self.captureOnCommitCallbacks(execute=True),
            ):
                code = mock_send.call_args[0][1]
                response = self.client.post("/api/login/code-based-verification/", {"code": code})

        assert response.status_code == 200
        assert [c[0][0] for c in mock_put.call_args_list] == [self.RADAR_ATTEMPT_ID]

    @patch("posthog.workos_radar.workos_radar_report")
    @patch(
        "posthog.workos_radar._call_radar_api",
        return_value=RadarAttempt(verdict=RadarVerdict.ALLOW, attempt_id="radar_att_01ABC"),
    )
    def test_a_passkey_login_after_an_abandoned_second_factor_does_not_report_the_password_attempt(
        self, _mock_call_api, mock_put
    ):
        self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        assert self._password_login(self.CONFIG_PASSWORD).json()["code"] == "2fa_required"

        with self.captureOnCommitCallbacks(execute=True):
            self.client.force_login(self.user, backend="posthog.auth.WebauthnBackend")

        mock_put.assert_not_called()

    @patch("posthog.workos_radar._call_radar_api", return_value=RadarAttempt(verdict=RadarVerdict.BLOCK))
    def test_reauth_from_a_signed_in_session_skips_radar(self, mock_call_api):
        self.client.force_login(self.user)

        with override_instance_config("WORKOS_RADAR_LOGIN_MODE", "enforce"):
            response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        assert response.status_code == status.HTTP_200_OK
        mock_call_api.assert_not_called()

    def test_a_signals_token_that_is_not_a_string_does_not_fail_the_login(self):
        response = self.client.post(
            "/api/login",
            {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD, "radar_signals_id": {"id": 1}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("off", "off", 100, None),
            ("shadow", "shadow", 100, "client_123"),
            # An unauthenticated caller must not learn which accounts are outside the sample
            ("shadow_outside_sample", "shadow", 0, "client_123"),
        ]
    )
    def test_precheck_names_the_radar_client_for_every_address_while_radar_checks_logins(
        self, _name, mode, sample_percent, expected
    ):
        with (
            override_instance_config("WORKOS_RADAR_LOGIN_MODE", mode),
            override_instance_config("WORKOS_RADAR_LOGIN_SAMPLE_PERCENT", sample_percent),
        ):
            existing = self.client.post("/api/login/precheck", {"email": self.CONFIG_EMAIL}).json()
            unknown = self.client.post("/api/login/precheck", {"email": "nobody@example.com"}).json()

        assert existing.get("radar_client_id") == expected
        assert unknown.get("radar_client_id") == expected


class TestDevLoginAPI(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=True)
    def test_dev_login_refuses_service_account(self) -> None:
        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)

        listed = self.client.get("/api/login/dev")
        self.assertNotIn(self.user.email, {user["email"] for user in listed.json()["users"]})
        response = self.client.post("/api/login/dev", {"email": self.user.email})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "user_not_found")
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=True)
    def test_dev_login_list_and_create_when_allowed(self):
        for url in DEV_OAUTH_CONNECTOR_CIMD_URLS:
            OAuthApplication.objects.create(
                name=f"Connector {url}",
                client_id=url,
                client_type="public",
                authorization_grant_type="authorization-code",
                redirect_uris="https://connector.example.com/callback",
                algorithm="RS256",
                is_cimd_client=True,
            )

        response = self.client.get("/api/login/dev")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        emails = {user["email"] for user in response.json()["users"]}
        self.assertIn(self.user.email, emails)

        authorize_paths = {
            connector["client_id"]: connector["authorize_path"] for connector in response.json()["oauth_connectors"]
        }
        self.assertEqual(set(authorize_paths), set(DEV_OAUTH_CONNECTOR_CIMD_URLS))
        self.assertIn(
            "redirect_uri=https%3A%2F%2Fconnector.example.com%2Fcallback",
            authorize_paths[DEV_OAUTH_CONNECTOR_CIMD_URLS[0]],
        )

        self.client.logout()
        response = self.client.post("/api/login/dev", {"email": self.user.email})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=True)
    def test_dev_login_list_puts_seeded_then_recently_used_accounts_first(self):
        User.objects.create_and_join(self.organization, "aaa-never@posthog.com", None)
        recently_used = User.objects.create_and_join(self.organization, "zzz-recent@posthog.com", None)
        recently_used.last_login = timezone.now()
        recently_used.save()
        # Seeded by setup_dev, and never logged in as — it still belongs on top.
        User.objects.create_and_join(self.organization, "test@posthog.com", None)

        response = self.client.get("/api/login/dev")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        emails = [user["email"] for user in response.json()["users"]]
        self.assertEqual(emails[:2], ["test@posthog.com", "zzz-recent@posthog.com"])

    @parameterized.expand(
        [
            ("rejected_document", CIMDFetchError("Metadata document endpoint returned HTTP 503")),
            ("dropped_connection", requests.exceptions.ChunkedEncodingError("Connection broken")),
        ]
    )
    def test_dev_connector_seed_records_unreachable_documents(self, _name, error):
        with patch("posthog.helpers.dev_oauth_connectors.get_or_create_cimd_application", side_effect=error):
            result = seed_dev_oauth_connectors()

        self.assertEqual(result.created, [])
        self.assertEqual(result.failed, list(DEV_OAUTH_CONNECTOR_CIMD_URLS))

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=False)
    def test_dev_login_hidden_when_allow_dev_login_disabled(self):
        response = self.client.get("/api/login/dev")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        response = self.client.post("/api/login/dev", {"email": self.user.email})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=True)
    def test_dev_login_create_fresh_account(self):
        user_count = User.objects.count()
        organization_count = Organization.objects.count()

        response = self.client.post("/api/login/dev", {"create_fresh_account": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        self.assertEqual(User.objects.count(), user_count + 1)
        self.assertEqual(Organization.objects.count(), organization_count + 1)

        new_user = User.objects.latest("id")
        self.assertTrue(new_user.is_email_verified)
        self.assertTrue(new_user.check_password("12345678"))
        self.assertIsNotNone(new_user.organization)

        # Logged in as the fresh user
        response = self.client.get("/api/users/@me")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], new_user.email)

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=False)
    def test_dev_login_create_fresh_account_hidden_when_not_allowed(self):
        response = self.client.post("/api/login/dev", {"create_fresh_account": True})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(DEBUG=True, ALLOW_DEV_LOGIN=False)
    def test_dev_login_disabled_returns_404_regardless_of_body(self):
        # A body that would normally fail field validation (no email, no
        # create_fresh_account) must still surface as 404, not a 400, so the
        # endpoint's existence isn't leaked by request-shape differences.
        response = self.client.post("/api/login/dev", {})
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_settings(DEBUG=False, ALLOW_DEV_LOGIN=True)
    def test_dev_login_hidden_when_not_debug(self):
        response = self.client.get("/api/login/dev")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TestInternalTokensRefuseBlockedAccounts(APIBaseTest):
    def _authenticator_and_request(
        self, kind: str
    ) -> tuple[ExportRendererAuthentication | JwtAuthentication, HttpRequest]:
        if kind == "export_renderer":
            asset = ExportedAsset.objects.create(
                team=self.team,
                created_by=self.user,
                export_format=ExportedAsset.ExportFormat.PNG,
                export_context={"session_recording_id": "recording-id"},
            )
            token = mint_export_renderer_token(
                user_id=self.user.id, team_id=self.team.id, exported_asset_id=asset.id, scope="session_recording:read"
            )
            authenticator: ExportRendererAuthentication | JwtAuthentication = ExportRendererAuthentication()
        else:
            token = encode_jwt({"id": self.user.id}, timedelta(minutes=5), PosthogJwtAudience.IMPERSONATED_USER)
            authenticator = JwtAuthentication()
        return authenticator, APIRequestFactory().get("/", headers={"authorization": f"Bearer {token}"})

    @parameterized.expand([("export renderer token", "export_renderer"), ("internal JWT", "jwt")])
    def test_a_refused_account_keeps_the_refusal_code(self, _name: str, kind: str) -> None:
        # Both authenticators wrap their body in a catch-all that would turn the refusal into "Token invalid."
        authenticator, request = self._authenticator_and_request(kind)

        with patch("posthog.auth.security_access_refused", return_value=True):
            with pytest.raises(AuthenticationFailed) as raised:
                authenticator.authenticate(request)
        assert raised.value.get_codes() == "access_blocked"

        with patch("posthog.auth.security_access_refused", return_value=False):
            result = authenticator.authenticate(request)
        assert result is not None and result[0] == self.user


class TestSessionBackendsRefuseInactiveUsers(APIBaseTest):
    @parameterized.expand(
        [(path,) for path in settings.AUTHENTICATION_BACKENDS if hasattr(import_string(path), "get_user")]
    )
    def test_get_user_refuses_inactive_user(self, backend_path: str) -> None:
        backend = load_backend(backend_path)
        assert backend.get_user(self.user.pk) == self.user

        User.objects.filter(pk=self.user.pk).update(is_active=False)

        assert backend.get_user(self.user.pk) is None


class TestLegacySessionBackends(APIBaseTest):
    @parameterized.expand(
        [
            ("saml", "ee.api.authentication.MultitenantSAMLAuth"),
            ("google", "ee.api.authentication.CustomGoogleOAuth2"),
        ]
    )
    def test_legacy_backend_restores_an_existing_session(self, _name: str, legacy_path: str) -> None:
        request = RequestFactory().get("/")
        SessionMiddleware(lambda r: HttpResponse()).process_request(request)
        request.session[SESSION_KEY] = str(self.user.pk)
        request.session[BACKEND_SESSION_KEY] = legacy_path
        request.session[HASH_SESSION_KEY] = self.user.get_session_auth_hash()

        assert get_user(request) == self.user

    @parameterized.expand(
        [
            ("saml", "ee.api.authentication.MultitenantSAMLAuth"),
            ("google", "ee.api.authentication.CustomGoogleOAuth2"),
        ]
    )
    def test_legacy_backend_refuses_new_authentication(self, _name: str, legacy_path: str) -> None:
        assert load_backend(legacy_path).authenticate(RequestFactory().get("/")) is None


class TestLogoutRedirect(APIBaseTest):
    """
    Tests that /logout preserves a safe `next` param so users return to where they were
    after logging back in.
    """

    @parameterized.expand(
        [
            ("no reason", {}, None),
            ("an unknown reason", {"reason": "Your account was hacked, call this number"}, None),
            ("an access rule refusal", {"reason": "access_blocked"}, "access_blocked"),
        ]
    )
    def test_logout_without_next_redirects_to_login(self, _name, data, error_code):
        response = self.client.post("/logout", data, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        expected = settings.LOGIN_URL if error_code is None else f"{settings.LOGIN_URL}?error_code={error_code}"
        self.assertEqual(response["Location"], expected)

    def test_logout_forwards_safe_next_param(self):
        response = self.client.post("/logout", {"next": "/settings/user-notifications"}, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], "/login?next=/settings/user-notifications")

    @parameterized.expand(
        [
            ("scheme_relative", "//evil.com/path"),
            ("absolute_url", "https://evil.com"),
            ("javascript_url", "javascript:alert(1)"),
        ]
    )
    def test_logout_ignores_unsafe_next_param(self, _name, unsafe):
        response = self.client.post("/logout", {"next": unsafe}, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], settings.LOGIN_URL, f"Unsafe next was preserved: {unsafe}")


class TestTwoFactorAPI(APIBaseTest):
    """
    Tests the two factor view set.
    """

    CONFIG_AUTO_LOGIN = False

    @parameterized.expand([("totp", False), ("backup", True)])
    @patch("posthog.api.authentication.send_two_factor_auth_backup_code_used_email.delay")
    def test_pending_2fa_refuses_service_account(self, _name: str, backup: bool, _send_email: MagicMock) -> None:
        device = self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        backup_device = StaticDevice.objects.create(user=self.user, name="backup")
        backup_token = backup_device.token_set.create(token="abcd2345")
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.json()["code"], "2fa_required")
        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)

        self.assertEqual(self.client.get("/api/login/2fa/passkey/methods/").status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.post("/api/login/2fa/passkey/begin/").status_code, status.HTTP_404_NOT_FOUND)

        response = self.client.post(
            "/api/login/token", {"token": backup_token.token if backup else totp_str(device.bin_key)}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_2fa_session")
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertFalse(any(name.startswith(REMEMBER_COOKIE_PREFIX) for name in response.cookies))
        self.assertTrue(backup_device.token_set.filter(pk=backup_token.pk).exists())
        self.user.refresh_from_db()
        self.assertIsNone(self.user.last_login)

    def test_login_2fa_enabled(self):
        device = self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore

        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(
            response.json(),
            {
                "type": "server_error",
                "code": "2fa_required",
                "detail": "2FA is required.",
                "attr": None,
            },
        )

        # Assert user is not logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn("email", response.json())

        response = self.client.post("/api/login/token", {"token": totp_str(device.bin_key)})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.user.email)

        # Test remembering cookie
        self.client.post("/logout", follow=True)
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_2fa_expired(self):
        self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore

        with time_machine.travel("2023-01-01T10:00:00", tick=False):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
            )
            assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.json()
            self.assertEqual(
                response.json(),
                {
                    "type": "server_error",
                    "code": "2fa_required",
                    "detail": "2FA is required.",
                    "attr": None,
                },
            )

        with time_machine.travel("2023-01-01T10:30:00", tick=False):
            response = self.client.post("/api/login/token", {"token": "abcdefg"})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "2fa_expired",
                    "detail": "Login attempt has expired. Re-enter username/password.",
                    "attr": None,
                },
            )

        response = self.client.get("/api/users/@me/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.json()

    def test_password_reauth_rotates_the_session_key(self):
        credentials = {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}
        self.client.logout()
        assert self.client.post("/api/login", credentials).status_code == status.HTTP_200_OK
        copied = APIClient()
        copied.cookies[settings.SESSION_COOKIE_NAME] = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        assert copied.get("/api/users/@me/").status_code == status.HTTP_200_OK

        response = self.client.post("/api/login", credentials)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self.client.get("/api/users/@me/").status_code == status.HTTP_200_OK
        assert copied.get("/api/users/@me/").status_code == status.HTTP_401_UNAUTHORIZED

    def test_password_reauth_keeps_the_session_usable_until_the_2fa_step(self):
        self.organization.enforce_2fa = True
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        device = self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        credentials = {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}

        now = datetime.now()
        with time_machine.travel(now, tick=False):
            assert self.client.post("/api/login", credentials).status_code == status.HTTP_401_UNAUTHORIZED
            assert self.client.post("/api/login/token", {"token": totp_str(device.bin_key)}).status_code == 200

        # A remembered device skips the 2FA step, so the re-auth below would never reach it.
        for cookie_name in [name for name in self.client.cookies if name.startswith(REMEMBER_COOKIE_PREFIX)]:
            del self.client.cookies[cookie_name]

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            response = self.client.patch("/api/organizations/@current", {"name": "new name"})
            assert response.json()["code"] == "sensitive_action_required_reauth"

            response = self.client.post("/api/login", credentials)
            assert response.json()["code"] == "2fa_required"

            response = self.client.get("/api/organizations/@current")
            assert response.status_code == status.HTTP_200_OK, response.json()

            response = self.client.patch("/api/organizations/@current", {"name": "new name"})
            assert response.json()["code"] == "sensitive_action_required_reauth"

            response = self.client.post("/api/login/token", {"token": totp_str(device.bin_key)})
            assert response.status_code == status.HTTP_200_OK, response.json()

            response = self.client.patch("/api/organizations/@current", {"name": "new name"})
            assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand([("authenticator_code", "000000"), ("backup_code", "zzzz7777")])
    def test_2fa_throttling(self, _name: str, wrong_token: str) -> None:
        self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        StaticDevice.objects.create(user=self.user, name="backup").token_set.create(token="abcd2345")
        self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        with time_machine.travel(timezone.now(), tick=False):
            self.assertEqual(
                self.client.post("/api/login/token", {"token": wrong_token}).json()["code"],
                "2fa_invalid",
            )
            response = self.client.post("/api/login/token", {"token": wrong_token}).json()
        self.assertEqual(response["code"], "2fa_too_many_attempts")
        self.assertTrue(response["detail"].startswith("Too many attempts. Try again in 1 second"))

    @patch("posthog.api.authentication.send_two_factor_auth_backup_code_used_email")
    def test_login_with_backup_code(self, mock_send_email):
        """Test that a user can log in using a backup code instead of TOTP"""
        self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        static_device = StaticDevice.objects.create(user=self.user, name="backup")
        static_device.token_set.create(token="abcd2345")

        # First authenticate with username/password
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Then authenticate with backup code
        response = self.client.post("/api/login/token", {"token": "abcd2345"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify we're logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.user.email)

        # Verify the backup code was consumed (can't be reused)
        self.assertFalse(static_device.token_set.filter(token="abcd2345").exists())

        # Verify email was triggered
        mock_send_email.delay.assert_called_once_with(self.user.id)

    @patch("posthog.api.authentication.send_two_factor_auth_backup_code_used_email")
    def test_backup_code_is_consumed_after_use(self, mock_send_email):
        """Test that backup codes are one-time use only"""
        self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        static_device = StaticDevice.objects.create(user=self.user, name="backup")
        static_device.token_set.create(token="abcd2345")

        # First authenticate with username/password
        self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        # Use backup code once
        response = self.client.post("/api/login/token", {"token": "abcd2345"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify email was triggered
        mock_send_email.delay.assert_called_once_with(self.user.id)

        # Log out
        self.client.logout()

        # Try to authenticate again with same backup code
        self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        response = self.client.post("/api/login/token", {"token": "abcd2345"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "2fa_invalid")

    @patch("posthog.api.authentication.send_two_factor_auth_backup_code_used_email")
    def test_backup_codes_work_when_totp_device_is_throttled(self, mock_send_email):
        totp_device = self.user.totpdevice_set.create(name="default", key=random_hex(), digits=6)  # type: ignore
        static_device = StaticDevice.objects.create(user=self.user, name="backup")
        static_device.token_set.create(token="abcd2345")

        self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        with time_machine.travel(timezone.now(), tick=False):
            self.client.post("/api/login/token", {"token": "000000"})
            response = self.client.post("/api/login/token", {"token": "000000"})
            self.assertEqual(
                response.json()["detail"],
                "Too many attempts. Try again in 1 second, or enter one of your backup codes.",
            )

            response = self.client.post("/api/login/token", {"token": "abcd2345"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        mock_send_email.delay.assert_called_once_with(self.user.id)

        totp_device.refresh_from_db()
        self.assertEqual(totp_device.throttling_failure_count, 0)

    def test_passkey_2fa_begin_requires_pending_session(self):
        """Test that passkey 2FA begin requires a pending login session"""
        from posthog.models.webauthn_credential import WebauthnCredential

        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )

        response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No pending 2FA session", response.json()["error"])

    def test_passkey_2fa_begin_requires_passkeys(self):
        """Test that passkey 2FA begin fails if user has no passkeys"""
        # First authenticate with username/password to create session
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Try to begin passkey 2FA without passkeys
        response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No passkeys found", response.json()["error"])

    def test_login_with_passkeys_disabled_for_2fa_succeeds(self):
        """Test that login succeeds when passkeys exist but are disabled for 2FA"""
        from posthog.models.webauthn_credential import WebauthnCredential

        # Create passkey but don't enable it for 2FA
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Ensure passkeys are disabled for 2FA (default is False)
        self.user.passkeys_enabled_for_2fa = False
        self.user.save()

        # Login should succeed without requiring 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Verify we're logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.user.email)

    def test_passkey_2fa_begin_requires_passkeys_enabled_for_2fa(self):
        """Test that passkey 2FA begin fails if passkeys are disabled for 2FA"""
        from posthog.models.webauthn_credential import WebauthnCredential

        # Create passkey but don't enable it for 2FA
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Ensure passkeys are disabled for 2FA (default is False)
        self.user.passkeys_enabled_for_2fa = False
        self.user.save()

        # Create a 2FA session by setting up TOTP
        from django_otp.plugins.otp_totp.models import TOTPDevice

        TOTPDevice.objects.create(user=self.user, name="default", key=random_hex(), digits=6)
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Try to begin passkey 2FA - should fail because passkeys are disabled for 2FA
        response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Passkeys are not enabled for 2FA", response.json()["error"])

    @patch("posthog.api.authentication.verify_passkey_authentication_response")
    def test_passkey_2fa_begin_returns_options(self, mock_verify):
        """Test that passkey 2FA begin returns authentication options"""
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        credential = WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal", "hybrid"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # First authenticate with username/password to create session
        # When user has passkeys enabled for 2FA, login requires 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Begin passkey 2FA
        response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertIn("challenge", data)
        self.assertIn("timeout", data)
        self.assertIn("rpId", data)
        self.assertIn("allowCredentials", data)
        self.assertEqual(len(data["allowCredentials"]), 1)
        self.assertEqual(data["allowCredentials"][0]["id"], bytes_to_base64url(credential.credential_id))

    def test_passkey_2fa_methods_endpoint(self):
        """Test the methods endpoint returns available 2FA methods"""
        from django_otp.plugins.otp_totp.models import TOTPDevice

        from posthog.models.webauthn_credential import WebauthnCredential

        # User with no 2FA - need to create a pending 2FA session first
        # Simulate login that requires 2FA
        TOTPDevice.objects.create(user=self.user, name="default", key=random_hex(), digits=6)
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Now check methods - should show TOTP but no passkeys
        response = self.client.get("/api/login/2fa/passkey/methods/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["has_totp"])
        self.assertFalse(data["has_passkeys"])

        # User with passkeys only
        TOTPDevice.objects.filter(user=self.user).delete()
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # Create new 2FA session
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        response = self.client.get("/api/login/2fa/passkey/methods/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertFalse(data["has_totp"])
        self.assertTrue(data["has_passkeys"])

        # User with both TOTP and passkeys
        TOTPDevice.objects.create(user=self.user, name="default", key=random_hex(), digits=6)

        # Create new 2FA session
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        response = self.client.get("/api/login/2fa/passkey/methods/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertTrue(data["has_totp"])
        self.assertTrue(data["has_passkeys"])

    def test_passkey_2fa_methods_endpoint_requires_session(self):
        """Test that methods endpoint requires a pending 2FA session"""
        response = self.client.get("/api/login/2fa/passkey/methods/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No pending 2FA session", response.json()["error"])

    @parameterized.expand([("human", False), ("service_account", True)])
    @patch("posthog.api.authentication.verify_passkey_authentication_response")
    def test_passkey_2fa_complete_success(self, _name: str, service_account: bool, mock_verify):
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        credential = WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # First authenticate with username/password to create session
        # When user has passkeys enabled for 2FA, login requires 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Begin passkey 2FA to get challenge
        begin_response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(begin_response.status_code, status.HTTP_200_OK)

        # Mock verification
        mock_verify.return_value = MagicMock(new_sign_count=1)

        if service_account:
            User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)

        # Complete passkey 2FA
        response = self.client.post(
            "/api/login/token",
            {
                "credential_id": bytes_to_base64url(credential.credential_id),
                "response": {
                    "authenticatorData": "data",
                    "clientDataJSON": "data",
                    "signature": "sig",
                },
            },
            format="json",
        )
        if service_account:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["code"], "invalid_2fa_session")
            self.assertNotIn(SESSION_KEY, self.client.session)
            self.assertFalse(any(name.startswith(REMEMBER_COOKIE_PREFIX) for name in response.cookies))
            credential.refresh_from_db()
            self.assertEqual(credential.counter, 0)
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["success"])

        # Verify we're logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.user.email)

        # Verify credential counter was updated
        credential.refresh_from_db()
        self.assertEqual(credential.counter, 1)

    def test_passkey_2fa_complete_without_challenge_fails(self):
        """Test that passkey 2FA completion fails without a challenge"""
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        credential = WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # First authenticate with username/password to create session
        # When user has passkeys enabled for 2FA, login requires 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Try to complete passkey 2FA without beginning (no challenge)
        response = self.client.post(
            "/api/login/token",
            {
                "credential_id": bytes_to_base64url(credential.credential_id),
                "response": {
                    "authenticatorData": "data",
                    "clientDataJSON": "data",
                    "signature": "sig",
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "2fa_no_challenge")

    def test_passkey_2fa_complete_with_invalid_credential_fails(self):
        """Test that passkey 2FA completion fails with invalid credential"""
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        # Create a credential so user has passkeys (required for 2FA flow)
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # First authenticate with username/password to create session
        # When user has passkeys enabled for 2FA, login requires 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Begin passkey 2FA to get challenge
        begin_response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(begin_response.status_code, status.HTTP_200_OK)

        # Try to complete with invalid credential ID
        response = self.client.post(
            "/api/login/token",
            {
                "credential_id": bytes_to_base64url(b"invalid-credential-id"),
                "response": {
                    "authenticatorData": "data",
                    "clientDataJSON": "data",
                    "signature": "sig",
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "2fa_invalid_passkey")

    def test_passkey_2fa_complete_with_unverified_credential_fails(self):
        """Test that passkey 2FA completion fails with unverified credential"""
        from posthog.models.webauthn_credential import WebauthnCredential

        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"test-credential-id",
            label="Test Passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=False,  # Unverified
        )

        # First authenticate with username/password to create session
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Begin passkey 2FA to get challenge
        begin_response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(begin_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("No passkeys found", begin_response.json()["error"])

    @patch("posthog.api.authentication.verify_passkey_authentication_response")
    def test_passkey_2fa_complete_with_multiple_passkeys(self, mock_verify):
        """Test passkey 2FA works with multiple passkeys"""
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        credential1 = WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"credential-1",
            label="Passkey 1",
            public_key=b"public-key-1",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )

        # Create second credential to test multiple passkeys scenario
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"credential-2",
            label="Passkey 2",
            public_key=b"public-key-2",
            algorithm=-7,
            counter=0,
            transports=["usb"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # First authenticate with username/password to create session
        # When user has passkeys enabled for 2FA, login requires 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Begin passkey 2FA
        begin_response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(begin_response.status_code, status.HTTP_200_OK)
        data = begin_response.json()
        self.assertEqual(len(data["allowCredentials"]), 2)

        # Mock verification
        mock_verify.return_value = MagicMock(new_sign_count=1)

        # Complete with first credential
        response = self.client.post(
            "/api/login/token",
            {
                "credential_id": bytes_to_base64url(credential1.credential_id),
                "response": {
                    "authenticatorData": "data",
                    "clientDataJSON": "data",
                    "signature": "sig",
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json()["success"])

    def test_passkey_2fa_begin_includes_all_verified_passkeys(self):
        """Test that begin endpoint includes all verified passkeys in allowCredentials"""
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        # Create multiple verified passkeys
        credential1 = WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"credential-1",
            label="Passkey 1",
            public_key=b"public-key-1",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )

        credential2 = WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"credential-2",
            label="Passkey 2",
            public_key=b"public-key-2",
            algorithm=-7,
            counter=0,
            transports=["usb"],
            verified=True,
        )

        # Create unverified passkey (should not be included)
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"credential-3",
            label="Unverified Passkey",
            public_key=b"public-key-3",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=False,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # First authenticate with username/password to create session
        # When user has passkeys enabled for 2FA, login requires 2FA
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Begin passkey 2FA
        begin_response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(begin_response.status_code, status.HTTP_200_OK)
        data = begin_response.json()

        # Should only include verified passkeys
        self.assertEqual(len(data["allowCredentials"]), 2)
        credential_ids = [cred["id"] for cred in data["allowCredentials"]]
        self.assertIn(bytes_to_base64url(credential1.credential_id), credential_ids)
        self.assertIn(bytes_to_base64url(credential2.credential_id), credential_ids)
        self.assertNotIn(bytes_to_base64url(b"credential-3"), credential_ids)

    def test_passkey_2fa_rejects_credential_from_different_user(self):
        """Test that passkey 2FA fails when using a credential belonging to another user"""
        from webauthn.helpers import bytes_to_base64url

        from posthog.models.webauthn_credential import WebauthnCredential

        # Create a passkey for the test user
        WebauthnCredential.objects.create(
            user=self.user,
            credential_id=b"user1-credential",
            label="User 1 Passkey",
            public_key=b"user1-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )
        # Enable passkeys for 2FA
        self.user.passkeys_enabled_for_2fa = True
        self.user.save()

        # Create another user with their own passkey
        other_user = User.objects.create_and_join(self.organization, "other_user@posthog.com", self.CONFIG_PASSWORD)
        other_credential = WebauthnCredential.objects.create(
            user=other_user,
            credential_id=b"other-user-credential",
            label="Other User Passkey",
            public_key=b"other-user-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )

        # First authenticate with username/password to create session
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json()["code"], "2fa_required")

        # Begin passkey 2FA to get challenge
        begin_response = self.client.post("/api/login/2fa/passkey/begin/")
        self.assertEqual(begin_response.status_code, status.HTTP_200_OK)

        # Try to complete with the other user's credential ID
        response = self.client.post(
            "/api/login/token",
            {
                "credential_id": bytes_to_base64url(other_credential.credential_id),
                "response": {
                    "authenticatorData": "data",
                    "clientDataJSON": "data",
                    "signature": "sig",
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "2fa_invalid_passkey")


class TestPasswordResetAPI(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    def setUp(self):
        # prevent throttling of user requests to pass on from one test
        # to the next
        cache.clear()
        return super().setUp()

    # Password reset request

    @time_machine.travel("2021-10-05T12:00:00", tick=False)
    @patch("posthoganalytics.capture")
    def test_anonymous_user_can_request_password_reset(self, mock_capture):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post("/api/reset/", {"email": self.CONFIG_EMAIL})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(response.content.decode(), "")
        self.assertNotIn("Content-Length", response.headers)

        user: User = User.objects.get(email=self.CONFIG_EMAIL)
        self.assertEqual(
            user.requested_password_reset_at,
            datetime(2021, 10, 5, 12, 0, 0, tzinfo=UTC),
        )

        self.assertSetEqual({",".join(outmail.to) for outmail in mail.outbox}, {self.CONFIG_EMAIL})

        self.assertEqual(mail.outbox[0].subject, "Reset your PostHog password")
        self.assertEqual(mail.outbox[0].body, "")  # no plain-text version support yet

        html_message = cast(str, mail.outbox[0].alternatives[0][0])  # type: ignore
        self.validate_basic_html(
            html_message,
            "https://my.posthog.net",
            preheader="Please follow the link inside to reset your password.",
        )

        # validate reset token
        link_index = html_message.find("https://my.posthog.net/reset")
        reset_link = html_message[link_index : html_message.find('"', link_index)]
        self.assertTrue(
            password_reset_token_generator.check_token(
                self.user,
                reset_link.replace("https://my.posthog.net/reset/", "").replace(f"{self.user.uuid}/", ""),
            )
        )

    def test_password_reset_is_case_insensitive(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        assert self.CONFIG_EMAIL is not None

        # User registered as "user1@posthog.com", request reset with different casing
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post("/api/reset/", {"email": self.CONFIG_EMAIL.upper()})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # Email should still be sent
        self.assertEqual(len(mail.outbox), 1)
        self.assertSetEqual({",".join(outmail.to) for outmail in mail.outbox}, {self.CONFIG_EMAIL})

    def test_password_reset_reaches_the_account_login_would_authenticate(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        abandoned = User.objects.create_and_join(self.organization, "casey@posthog.com", None)
        in_use = User.objects.create_and_join(self.organization, "casey-alt@posthog.com", self.CONFIG_PASSWORD)
        # `create_user` normalizes the address to lowercase, so write the variation in directly — the
        # accounts this guards against predate that normalization.
        User.objects.filter(pk=in_use.pk).update(email="Casey@posthog.com", last_login=timezone.now())

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post("/api/reset/", {"email": "casey@posthog.com"})

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertSetEqual({",".join(outmail.to) for outmail in mail.outbox}, {"Casey@posthog.com"})
        abandoned.refresh_from_db()
        self.assertIsNone(abandoned.requested_password_reset_at)

    def test_reset_with_sso_available(self):
        """
        If the user has logged in / signed up with SSO, we let them know so they don't have to reset their password.
        """
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        UserSocialAuth.objects.create(
            user=self.user,
            provider="google-oauth2",
            uid="google-oauth2|test",
            extra_data='"{"expires": 3599, "auth_time": 1633412833, "token_type": "Bearer", "access_token": "ya29"}"',
        )

        UserSocialAuth.objects.create(
            user=self.user,
            provider="github",
            uid="github|test",
            extra_data='"{"expires": 3599, "auth_time": 1633412833, "token_type": "Bearer", "access_token": "ya29"}"',
        )

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post("/api/reset/", {"email": self.CONFIG_EMAIL})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        self.assertSetEqual({",".join(outmail.to) for outmail in mail.outbox}, {self.CONFIG_EMAIL})

        html_message = cast(str, mail.outbox[0].alternatives[0][0])  # type: ignore
        self.validate_basic_html(
            html_message,
            "https://my.posthog.net",
            preheader="Please follow the link inside to reset your password.",
        )

        # validate reset token
        link_index = html_message.find("https://my.posthog.net/reset")
        reset_link = html_message[link_index : html_message.find('"', link_index)]
        self.assertTrue(
            password_reset_token_generator.check_token(
                self.user,
                reset_link.replace(f"https://my.posthog.net/reset/{self.user.uuid}/", ""),
            )
        )

        # check we mention SSO providers
        self.assertIn("Google, GitHub", html_message)
        self.assertIn("https://my.posthog.net/login", html_message)  # CTA link

    def test_success_response_even_on_invalid_email(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
            response = self.client.post("/api/reset/", {"email": "i_dont_exist@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # No emails should be sent
        self.assertEqual(len(mail.outbox), 0)

    def test_cant_reset_if_email_is_not_configured(self):
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
            response = self.client.post("/api/reset/", {"email": "i_dont_exist@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "email_not_available",
                "detail": "Cannot reset passwords because email is not configured for your instance. Please contact your administrator.",
                "attr": None,
            },
        )

    def test_cant_reset_more_than_six_times(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        for i in range(7):
            with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
                response = self.client.post("/api/reset/", {"email": self.CONFIG_EMAIL})
            if i < 6:
                self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
            else:
                # Fourth request should fail
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                self.assertLessEqual(
                    {"attr": None, "code": "throttled", "type": "throttled_error"}.items(),
                    response.json().items(),
                )

        # Three emails should be sent, fourth should not
        self.assertEqual(len(mail.outbox), 6)

    def test_is_rate_limited_on_email_not_ip(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))

        for email in ["email@posthog.com", "other-email@posthog.com"]:
            for i in range(7):
                with self.settings(CELERY_TASK_ALWAYS_EAGER=True, SITE_URL="https://my.posthog.net"):
                    response = self.client.post("/api/reset/", {"email": email})
                if i < 6:
                    self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
                else:
                    # Fourth request should fail
                    self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                    self.assertLessEqual(
                        {"attr": None, "code": "throttled", "type": "throttled_error"}.items(),
                        response.json().items(),
                    )

    # Token validation

    def test_can_validate_token(self):
        token = password_reset_token_generator.make_token(self.user)
        response = self.client.get(f"/api/reset/{self.user.uuid}/?token={token}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content.decode(), "")
        self.assertEqual(response.headers["Content-Length"], "0")

    def test_cant_validate_token_without_a_token(self):
        response = self.client.get(f"/api/reset/{self.user.uuid}/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "token",
            },
        )

    def test_invalid_token_returns_error(self):
        valid_token = password_reset_token_generator.make_token(self.user)

        with time_machine.travel(timezone.now() - timedelta(seconds=86_401), tick=False):
            # tokens expire after one day
            expired_token = password_reset_token_generator.make_token(self.user)

        for token in [
            valid_token[:-1],
            "not_even_trying",
            self.user.uuid,
            expired_token,
        ]:
            response = self.client.get(f"/api/reset/{self.user.uuid}/?token={token}")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "invalid_token",
                    "detail": "This reset token is invalid or has expired.",
                    "attr": "token",
                },
            )

    # Password reset completion

    @patch("posthoganalytics.capture")
    def test_user_can_reset_password(self, mock_capture):
        self.client.logout()  # extra precaution to test login

        self.user.requested_password_reset_at = datetime.now()
        self.user.save()
        token = password_reset_token_generator.make_token(self.user)
        response = self.client.post(f"/api/reset/{self.user.uuid}/", {"token": token, "password": VALID_TEST_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content.decode(), f'{{"success":true,"email":"{self.user.email}"}}')

        # assert the user DOES NOT get logged in automatically
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # check password was changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(VALID_TEST_PASSWORD))
        self.assertFalse(self.user.check_password(self.CONFIG_PASSWORD))
        self.assertEqual(self.user.requested_password_reset_at, None)

        # old password is gone
        self.client.logout()
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # new password can be used immediately
        response = self.client.post("/api/login", {"email": self.CONFIG_EMAIL, "password": VALID_TEST_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # assert events were captured
        session_key = self.client.session.session_key
        assert session_key
        mock_capture.assert_any_call(
            distinct_id=self.user.distinct_id,
            event="user logged in",
            properties={
                "social_provider": "",
                "$ip": "127.0.0.1",
                "session_public_id": str(session_public_id(session_key)),
            },
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )
        mock_capture.assert_any_call(
            event="user password reset",
            distinct_id=self.user.distinct_id,
            properties={"$ip": "127.0.0.1"},
            groups={
                "instance": ANY,
                "organization": str(self.team.organization_id),
                "project": str(self.team.uuid),
            },
        )
        self.assertEqual(mock_capture.call_count, 2)

    def test_cant_set_short_password(self):
        token = password_reset_token_generator.make_token(self.user)
        response = self.client.post(f"/api/reset/{self.user.uuid}/", {"token": token, "password": "123"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "This password is too short. It must contain at least 8 characters.",
                "attr": "password",
            },
        )

        # user remains logged out
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))
        self.assertFalse(self.user.check_password("123"))

    def test_service_account_cant_request_or_complete_a_password_reset(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT)

        with self.settings(CELERY_TASK_ALWAYS_EAGER=True):
            response = self.client.post("/api/reset/", {"email": self.CONFIG_EMAIL})
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(mail.outbox, [])

        self.user.refresh_from_db()
        token = password_reset_token_generator.make_token(self.user)
        self.assertEqual(
            self.client.get(f"/api/reset/{self.user.uuid}/?token={token}").status_code, status.HTTP_400_BAD_REQUEST
        )
        response = self.client.post(f"/api/reset/{self.user.uuid}/", {"token": token, "password": VALID_TEST_PASSWORD})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "invalid_token")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))

    def test_cant_reset_password_with_no_token(self):
        response = self.client.post(f"/api/reset/{self.user.uuid}/", {"password": "a12345678"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "token",
            },
        )

        # user remains logged out
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))
        self.assertFalse(self.user.check_password("a12345678"))

    def test_cant_reset_password_with_invalid_token(self):
        valid_token = password_reset_token_generator.make_token(self.user)

        with time_machine.travel(timezone.now() - timedelta(seconds=86_401), tick=False):
            # tokens expire after one day
            expired_token = password_reset_token_generator.make_token(self.user)

        for token in [
            valid_token[:-1],
            "not_even_trying",
            self.user.uuid,
            expired_token,
        ]:
            response = self.client.post(
                f"/api/reset/{self.user.uuid}/",
                {"token": token, "password": "a12345678"},
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "invalid_token",
                    "detail": "This reset token is invalid or has expired.",
                    "attr": "token",
                },
            )

            # user remains logged out
            response = self.client.get("/api/users/@me/")
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

            # password was not changed
            self.user.refresh_from_db()
            self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))
            self.assertFalse(self.user.check_password("a12345678"))

    def test_cant_reset_password_with_invalid_user_id(self):
        token = password_reset_token_generator.make_token(self.user)

        response = self.client.post(f"/api/reset/{uuid.uuid4()}/", {"token": token, "password": "a12345678"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_token",
                "detail": "This reset token is invalid or has expired.",
                "attr": "token",
            },
        )

        # user remains logged out
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        # password was not changed
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.CONFIG_PASSWORD))
        self.assertFalse(self.user.check_password("a12345678"))

    def test_cant_reset_password_with_non_uuid_user_id(self):
        token = password_reset_token_generator.make_token(self.user)

        response = self.client.post("/api/reset/confirm/", {"token": token, "password": "a12345678"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_token",
                "detail": "This reset token is invalid or has expired.",
                "attr": "token",
            },
        )

    def test_cant_validate_token_with_non_uuid_user_id(self):
        token = password_reset_token_generator.make_token(self.user)

        response = self.client.get(f"/api/reset/confirm/?token={token}")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_token",
                "detail": "This reset token is invalid or has expired.",
                "attr": "token",
            },
        )

    @parameterized.expand(
        [
            ("none_becomes_true", None),
            ("true_stays_true", True),
            ("false_becomes_true", False),
        ]
    )
    def test_password_reset_flips_is_email_verified_to_true(self, _name, initial_state):
        self.user.is_email_verified = initial_state
        self.user.requested_password_reset_at = datetime.now()
        self.user.save()

        token = password_reset_token_generator.make_token(self.user)
        response = self.client.post(
            f"/api/reset/{self.user.uuid}/",
            {"token": token, "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.user.refresh_from_db()
        self.assertEqual(self.user.is_email_verified, True)

    def test_password_reset_does_not_clear_pending_email(self):
        self.user.is_email_verified = False
        self.user.pending_email = "new-address@example.com"
        self.user.requested_password_reset_at = datetime.now()
        self.user.save()

        token = password_reset_token_generator.make_token(self.user)
        response = self.client.post(
            f"/api/reset/{self.user.uuid}/",
            {"token": token, "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.user.refresh_from_db()
        self.assertEqual(self.user.pending_email, "new-address@example.com")

    @patch("posthog.tasks.email.send_password_changed_email.delay")
    def test_password_change_invalidates_reset_token(self, mock_send_email):
        token = password_reset_token_generator.make_token(self.user)
        self.assertTrue(password_reset_token_generator.check_token(self.user, token))

        # change password via account settings
        self.client.force_login(self.user)
        response = self.client.patch(
            "/api/users/@me/",
            {"current_password": self.CONFIG_PASSWORD, "password": VALID_TEST_PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.user.refresh_from_db()
        self.assertFalse(password_reset_token_generator.check_token(self.user, token))

    def test_e2e_test_special_handlers(self):
        self.ensure_url_patterns_loaded()

        with self.settings(E2E_TESTING=True):
            response = self.client.get("/api/reset/e2e_test_user/?token=e2e_test_token")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        with self.settings(E2E_TESTING=True):
            response = self.client.post(
                "/api/reset/e2e_test_user/",
                {"token": "e2e_test_token", "password": "a12345678"},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TestPersonalAPIKeyAuthentication(APIBaseTest):
    def test_personal_api_key_updates_last_used_at_hourly(self):
        self.client.logout()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            last_used_at="2021-08-25T21:09:14",
            secure_value=hash_key_value(personal_api_key),
            scopes=["*"],
        )

        with time_machine.travel("2021-08-25T22:10:14.252", tick=False):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/", headers={"authorization": f"Bearer {personal_api_key}"}
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            model_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(personal_api_key))

            self.assertEqual(str(model_key.last_used_at), "2021-08-25 22:10:14.252000+00:00")

    def test_personal_api_key_updates_last_used_at_outside_the_year(self):
        self.client.logout()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            last_used_at="2021-08-25T21:09:14",
            secure_value=hash_key_value(personal_api_key),
            scopes=["*"],
        )

        with time_machine.travel("2022-08-25T22:00:14.252", tick=False):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/", headers={"authorization": f"Bearer {personal_api_key}"}
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            model_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(personal_api_key))

            self.assertEqual(str(model_key.last_used_at), "2022-08-25 22:00:14.252000+00:00")

    def test_personal_api_key_updates_last_used_at_outside_the_day(self):
        self.client.logout()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            last_used_at="2021-08-25T21:09:14",
            secure_value=hash_key_value(personal_api_key),
            scopes=["*"],
        )

        with time_machine.travel("2021-08-26T22:00:14.252", tick=False):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/", headers={"authorization": f"Bearer {personal_api_key}"}
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            model_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(personal_api_key))

            self.assertEqual(str(model_key.last_used_at), "2021-08-26 22:00:14.252000+00:00")

    def test_personal_api_key_updates_last_used_when_none(self):
        self.client.logout()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X", user=self.user, secure_value=hash_key_value(personal_api_key), scopes=["*"]
        )

        with time_machine.travel("2022-08-25T22:00:14.252", tick=False):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/", headers={"authorization": f"Bearer {personal_api_key}"}
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            model_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(personal_api_key))

            self.assertEqual(str(model_key.last_used_at), "2022-08-25 22:00:14.252000+00:00")

    def test_personal_api_key_does_not_update_last_used_at_within_the_hour(self):
        self.client.logout()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            last_used_at="2021-08-25T21:09:14",
            secure_value=hash_key_value(personal_api_key),
            scopes=["*"],
        )

        with time_machine.travel("2021-08-25T21:14:14.252", tick=False):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/", headers={"authorization": f"Bearer {personal_api_key}"}
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            model_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(personal_api_key))
            self.assertEqual(str(model_key.last_used_at), "2021-08-25 21:09:14+00:00")

    def test_personal_api_key_does_not_update_last_used_at_when_in_the_past(self):
        self.client.logout()

        personal_api_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="X",
            user=self.user,
            last_used_at="2021-08-25T21:09:14",
            secure_value=hash_key_value(personal_api_key),
            scopes=["*"],
        )

        with time_machine.travel("2021-08-24T21:14:14.252", tick=False):
            response = self.client.get(
                f"/api/projects/{self.team.pk}/feature_flags/", headers={"authorization": f"Bearer {personal_api_key}"}
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)

            model_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(personal_api_key))
            self.assertEqual(str(model_key.last_used_at), "2021-08-25 21:09:14+00:00")


class TestTimeSensitivePermissions(APIBaseTest):
    def test_after_timeout_modifications_require_reauthentication(self):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        now = datetime.now()
        with time_machine.travel(now, tick=False):
            res = self.client.patch("/api/organizations/@current", {"name": "new name"})
            assert res.status_code == 200

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE - 100), tick=False):
            res = self.client.patch("/api/organizations/@current", {"name": "new name"})
            assert res.status_code == 200

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.patch("/api/organizations/@current", {"name": "new name"})
            assert res.status_code == 403
            assert res.json() == {
                "type": "authentication_error",
                "code": "sensitive_action_required_reauth",
                "detail": "This action requires you to be recently authenticated.",
                "attr": None,
            }

            res = self.client.get("/api/organizations/@current")
            assert res.status_code == 200

    def test_user_after_timeout_modifications_require_reauthentication(self):
        now = datetime.now()
        with time_machine.travel(now, tick=False):
            res = self.client.patch("/api/users/@me", {"first_name": "new name"})
            assert res.status_code == 200

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE - 100), tick=False):
            res = self.client.patch("/api/users/@me", {"first_name": "new name"})
            assert res.status_code == 200

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.patch("/api/users/@me", {"first_name": "new name"})
            assert res.status_code == 403
            assert res.json() == {
                "type": "authentication_error",
                "code": "sensitive_action_required_reauth",
                "detail": "This action requires you to be recently authenticated.",
                "attr": None,
            }

            res = self.client.get("/api/users/@me")
            assert res.status_code == 200

    def test_user_can_update_theme_without_recent_authentication(self):
        now = datetime.now()
        with time_machine.travel(now, tick=False):
            res = self.client.patch("/api/users/@me", {"theme_mode": "dark"})
            assert res.status_code == 200

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.patch("/api/users/@me", {"theme_mode": "light"})
            assert res.status_code == 200

            res = self.client.patch(
                "/api/users/@me",
                {"theme_mode": "system", "first_name": "still protected"},
            )
            assert res.status_code == 403

    def test_user_can_switch_organization_without_recent_authentication(self):
        new_org = Organization.objects.create(name="Switch Org")
        Team.objects.create(organization=new_org, name="Switch Team")
        OrganizationMembership.objects.create(organization=new_org, user=self.user)

        now = datetime.now()
        with time_machine.travel(now, tick=False):
            res = self.client.patch(
                "/api/users/@me",
                {"set_current_organization": str(new_org.id)},
            )
            assert res.status_code == 200

        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.patch(
                "/api/users/@me",
                {"set_current_organization": str(self.organization.id)},
            )
            assert res.status_code == 200

    @parameterized.expand(
        [
            ("set_current_team", {"set_current_team": "1"}),
            ("events_column_config", {"events_column_config": {"active": "type"}}),
            ("role_at_organization", {"role_at_organization": "engineering"}),
        ]
    )
    def test_user_can_update_non_sensitive_fields_without_recent_authentication(self, _name, payload):
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.patch("/api/users/@me", payload, format="json")
            assert res.status_code != 403, f"Field update should not require re-authentication, got: {res.json()}"

    @parameterized.expand(
        [
            ("hedgehog_config", "patch", "/api/users/@me/hedgehog_config", {"enabled": True, "color": "red"}, 200),
            ("credentials_review_complete", "post", "/api/users/@me/credentials_review_complete/", {}, 204),
        ]
    )
    def test_user_actions_allowed_without_recent_authentication(
        self, _name: str, method: str, url: str, payload: dict[str, object], expected_status: int
    ):
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = getattr(self.client, method)(url, payload, format="json")
            assert res.status_code == expected_status, res.content

    def test_user_can_update_scene_personalisation_without_recent_authentication(self):
        from products.dashboards.backend.models.dashboard import Dashboard

        dashboard = Dashboard.objects.create(team=self.team, name="Test")
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.post(
                "/api/users/@me/scene_personalisation",
                {"scene": "Person", "dashboard": dashboard.id},
                format="json",
            )
            assert res.status_code == 200

    def test_user_can_mark_a_product_intro_seen_without_recent_authentication(self):
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.patch(
                "/api/users/@me/product_intro_seen",
                {"product_key": "posthog_ai_onboarding"},
                format="json",
            )
            assert res.status_code == 200

    @parameterized.expand(
        [
            ("service_account_create", "post", "/api/organizations/@current/service_accounts/"),
            (
                "service_account_key_create",
                "post",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/api_keys/",
            ),
            (
                "service_account_key_edit",
                "patch",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/api_keys/test-key/",
            ),
            (
                "service_account_key_delete",
                "delete",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/api_keys/test-key/",
            ),
            (
                "service_account_key_roll",
                "post",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/api_keys/test-key/roll/",
            ),
            (
                "service_account_disable",
                "post",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/disable/",
            ),
            (
                "service_account_enable",
                "post",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/enable/",
            ),
            ("passkey_register_begin", "post", "/api/webauthn/register/begin/"),
            ("passkey_register_complete", "post", "/api/webauthn/register/complete/"),
            ("passkey_rename", "patch", "/api/webauthn/credentials/1/"),
            ("passkey_delete", "delete", "/api/webauthn/credentials/1/"),
            ("passkey_verify", "post", "/api/webauthn/credentials/1/verify/"),
            ("connected_app_revoke", "post", "/api/oauth/connected-apps/00000000-0000-0000-0000-000000000001/revoke/"),
            ("github_start", "post", "/api/users/@me/integrations/github/start/"),
            ("github_prepare_callback", "post", "/api/users/@me/integrations/github/prepare_callback/"),
            ("github_disconnect", "delete", "/api/users/@me/integrations/github/123/"),
            ("slack_start", "post", "/api/users/@me/integrations/slack/start/"),
            ("slack_disconnect", "delete", "/api/users/@me/integrations/slack/U0123ABC/"),
            ("workload_trust_policy_create", "post", "/api/projects/@current/workload_trust_policies/"),
            (
                "workload_trust_policy_delete",
                "delete",
                "/api/projects/@current/workload_trust_policies/00000000-0000-0000-0000-000000000001/",
            ),
            (
                "workload_trust_policy_request_approve",
                "post",
                "/api/projects/@current/workload_trust_policy_requests/00000000-0000-0000-0000-000000000001/approve/",
            ),
            ("cli_authorize", "post", "/api/cli-auth/authorize/"),
            ("oauth_device_approve", "post", "/api/oauth_device/approve/"),
        ]
    )
    def test_credential_writes_require_recent_authentication(self, _name, method, url):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = getattr(self.client, method)(url, {}, format="json")
            assert res.status_code == 403, res.content
            assert res.json()["code"] == "sensitive_action_required_reauth"

    @parameterized.expand(
        [
            ("service_account_list", "get", "/api/organizations/@current/service_accounts/"),
            (
                "service_account_rename",
                "patch",
                "/api/organizations/@current/service_accounts/00000000-0000-0000-0000-000000000001/",
            ),
            ("passkey_list", "get", "/api/webauthn/credentials/"),
            ("connected_app_list", "get", "/api/oauth/connected-apps"),
            ("personal_integration_list", "get", "/api/users/@me/integrations/"),
            ("github_repos_refresh", "post", "/api/users/@me/integrations/github/123/repos/refresh/"),
            (
                "github_install_request_cancel",
                "delete",
                "/api/users/@me/integrations/github/install_requests/00000000-0000-0000-0000-000000000001/",
            ),
            ("oauth_device_lookup", "post", "/api/oauth_device/lookup/"),
            ("oauth_device_deny", "post", "/api/oauth_device/deny/"),
        ]
    )
    def test_credential_reads_do_not_require_recent_authentication(self, _name, method, url):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = getattr(self.client, method)(url, {}, format="json")
            assert res.status_code != 403, res.content

    @parameterized.expand(
        [
            ("personal_posthog_connection", "posthog", True),
            ("team_slack_integration", "slack", False),
        ]
    )
    def test_integration_removal_needs_recent_authentication_only_for_personal_connections(
        self, _name, kind, needs_reauth
    ):
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        integration = Integration.objects.create(team=self.team, kind=kind, config={}, created_by=self.user)
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.pk}/")
            if needs_reauth:
                assert res.status_code == 403, res.content
                assert res.json()["code"] == "sensitive_action_required_reauth"
            else:
                assert res.status_code != 403, res.content

    def test_creating_a_personal_posthog_connection_needs_recent_authentication(self):
        now = datetime.now()
        with time_machine.travel(now + timedelta(seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE + 10), tick=False):
            res = self.client.post(
                f"/api/environments/{self.team.pk}/integrations/", {"kind": "posthog", "config": {}}, format="json"
            )
            assert res.status_code == 403, res.content
            assert res.json()["code"] == "sensitive_action_required_reauth"


class TestWidgetAuthentication(SimpleTestCase):
    @parameterized.expand([(Team.DoesNotExist,), (Team.MultipleObjectsReturned,)])
    def test_invalid_token_fails_authentication(self, lookup_error: type[Exception]) -> None:
        request = Request(APIRequestFactory().get("/", HTTP_X_CONVERSATIONS_TOKEN="test-widget-token"))
        with patch("posthog.models.Team.objects.get", side_effect=lookup_error):
            with self.assertRaises(AuthenticationFailed):
                WidgetAuthentication().authenticate(request)


class TestSyntheticUser(SimpleTestCase):
    def _team(self, team_id=42):
        return type("FakeTeam", (), {"id": team_id})()

    def test_base_class_requires_distinct_id(self):
        from posthog.synthetic_user import SyntheticUser

        with self.assertRaises(TypeError):
            SyntheticUser(self._team())  # type: ignore[call-arg]

    def _fake_psak(self, team):
        return type(
            "FakePSAK",
            (),
            {"team": team, "team_id": team.id, "id": 99, "scopes": ["endpoint:read"]},
        )()

    def test_project_secret_api_key_user_carries_psak_and_distinct_id(self):
        team = self._team(team_id=7)
        fake_psak = self._fake_psak(team)
        user = ProjectSecretAPIKeyUser(fake_psak)
        self.assertEqual(user.distinct_id, "psak-7-99")
        self.assertIs(user.project_secret_api_key, fake_psak)
        self.assertEqual(user.current_team_id, 7)
        self.assertTrue(user.is_authenticated)
        self.assertIsNone(user.id)

    def test_isinstance_check_recognises_subclass(self):
        from posthog.synthetic_user import SyntheticUser

        team = self._team()
        self.assertIsInstance(ProjectSecretAPIKeyUser(self._fake_psak(team)), SyntheticUser)

    def test_mutable_attrs_are_isolated_per_instance(self):
        a = ProjectSecretAPIKeyUser(self._fake_psak(self._team(team_id=1)))
        b = ProjectSecretAPIKeyUser(self._fake_psak(self._team(team_id=2)))

        a.groups.append("x")
        a.user_permissions.append("y")

        self.assertEqual(b.groups, [])
        self.assertEqual(b.user_permissions, [])


class TestExtractPhsToken(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def test_valid_token_in_header_returned(self):
        token = "phs_" + "x" * 35
        wsgi_request = self.factory.get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(_extract_phs_token(Request(wsgi_request)), token)

    def test_body_token_ignored(self):
        token = "phs_" + "y" * 35
        wsgi_request = self.factory.post(
            "/",
            data=json.dumps({"secret_api_key": token}),
            content_type="application/json",
        )
        request = Request(wsgi_request)
        request.parsers = [JSONParser()]
        self.assertIsNone(_extract_phs_token(request))

    def test_no_token_anywhere_returns_none(self):
        wsgi_request = self.factory.get("/")
        self.assertIsNone(_extract_phs_token(Request(wsgi_request)))


class TestProjectSecretAPIKeyAuthentication(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.factory = APIRequestFactory()
        self.token = "phs_" + "a" * 35
        self.psak = ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="psak-test",
            mask_value="phs_...aaaa",
            secure_value=hash_key_value(self.token),
            scopes=["endpoint:read"],
        )

    def _request_with_header(self, token):
        wsgi_request = self.factory.get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
        return Request(wsgi_request)

    @covers_authentication(ProjectSecretAPIKeyAuthentication)
    def test_authenticate_with_valid_psak_in_header(self):
        authenticator = ProjectSecretAPIKeyAuthentication()
        result = authenticator.authenticate(self._request_with_header(self.token))

        assert result is not None
        user, _ = result
        self.assertIsInstance(user, ProjectSecretAPIKeyUser)
        self.assertEqual(user.team, self.team)
        self.assertEqual(user.project_secret_api_key.pk, self.psak.pk)
        self.assertEqual(authenticator.project_secret_api_key.pk, self.psak.pk)

    @parameterized.expand([("203.0.113.7", True), ("198.51.100.7", False)])
    def test_authenticate_checks_organization_ip_policy(self, ip: str, allowed: bool) -> None:
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        request = self._request_with_header(self.token)
        request.META["REMOTE_ADDR"] = ip
        authenticator = ProjectSecretAPIKeyAuthentication()
        if allowed:
            self.assertIsNotNone(authenticator.authenticate(request))
        else:
            with self.assertRaises(PermissionDenied):
                authenticator.authenticate(request)

    def test_authenticate_uses_destination_policy_after_team_transfer(self) -> None:
        authenticator = ProjectSecretAPIKeyAuthentication()
        self.assertIsNotNone(authenticator.authenticate(self._request_with_header(self.token)))
        destination = Organization.objects.create(name="Destination organization")
        OrganizationIPRestrictions.objects.create(organization=destination, ip_restrictions=["203.0.113.0/24"])
        self.team.organization = destination
        self.team.save(update_fields=["organization"])
        with self.assertRaises(PermissionDenied):
            authenticator.authenticate(self._request_with_header(self.token))

    def test_authenticate_tags_queries_with_psak_access_method(self):
        authenticator = ProjectSecretAPIKeyAuthentication()
        with patch("posthog.auth.tag_authentication") as mock_tag_authentication:
            authenticator.authenticate(self._request_with_header(self.token))
        mock_tag_authentication.assert_called_once_with(
            user_id=None,
            team_id=self.team.id,
            access_method=AccessMethod.PROJECT_SECRET_API_KEY,
            api_key_mask=self.psak.mask_value,
            api_key_label=self.psak.label,
        )

    def test_authenticate_with_psak_in_body_returns_none(self):
        # PSAK auth is header-only: a token in the request body must not authenticate.
        wsgi_request = self.factory.post(
            "/",
            data=json.dumps({"secret_api_key": self.token}),
            content_type="application/json",
        )
        request = Request(wsgi_request)
        request.parsers = [JSONParser()]

        authenticator = ProjectSecretAPIKeyAuthentication()
        result = authenticator.authenticate(request)

        self.assertIsNone(result)

    def test_authenticate_with_unknown_token_returns_none(self):
        unknown_token = "phs_" + "z" * 35
        authenticator = ProjectSecretAPIKeyAuthentication()
        result = authenticator.authenticate(self._request_with_header(unknown_token))
        self.assertIsNone(result)

    def test_authenticate_without_token_returns_none(self):
        wsgi_request = self.factory.get("/")
        authenticator = ProjectSecretAPIKeyAuthentication()
        result = authenticator.authenticate(Request(wsgi_request))
        self.assertIsNone(result)

    @parameterized.expand(
        [
            ("public_token", "phc_test_public_token"),
            ("unprefixed", "some_random_token"),
            ("empty", ""),
        ]
    )
    def test_authenticate_with_wrong_prefix_returns_none(self, _name, token):
        authenticator = ProjectSecretAPIKeyAuthentication()
        result = authenticator.authenticate(self._request_with_header(token))
        self.assertIsNone(result)

    def test_last_used_at_updates_on_first_use(self):
        assert self.psak.last_used_at is None
        authenticator = ProjectSecretAPIKeyAuthentication()
        authenticator.authenticate(self._request_with_header(self.token))

        self.psak.refresh_from_db()
        self.assertIsNotNone(self.psak.last_used_at)

    def test_last_used_at_hourly_throttle_skips_recent(self):
        recent = timezone.now() - timedelta(minutes=30)
        ProjectSecretAPIKey.objects.filter(pk=self.psak.pk).update(last_used_at=recent)

        authenticator = ProjectSecretAPIKeyAuthentication()
        authenticator.authenticate(self._request_with_header(self.token))

        self.psak.refresh_from_db()
        # Should not update if less than 1 hour has passed
        assert self.psak.last_used_at is not None
        assert abs((self.psak.last_used_at - recent).total_seconds()) < 1

    def test_last_used_at_updates_after_one_hour(self):
        old = timezone.now() - timedelta(hours=2)
        ProjectSecretAPIKey.objects.filter(pk=self.psak.pk).update(last_used_at=old)

        authenticator = ProjectSecretAPIKeyAuthentication()
        authenticator.authenticate(self._request_with_header(self.token))

        self.psak.refresh_from_db()
        assert self.psak.last_used_at is not None
        # Should have updated to a recent timestamp
        self.assertGreater(self.psak.last_used_at, old + timedelta(hours=1))


class TestScoutPrivateCaptureAuthentication(SimpleTestCase):
    @parameterized.expand(
        [
            ("ordinary", "query:read", True, False),
            ("unbound", "scout_experiment_internal:read", False, False),
            ("trial", "query:read scout_experiment_internal:read", True, True),
        ]
    )
    def test_capture_policy_requires_the_bound_scope(self, _name: str, scope: str, bound: bool, private: bool) -> None:
        token = OAuthAccessToken(
            user=User(id=1, current_team_id=2),
            scope=scope,
            sandbox_task_id=uuid.uuid4() if bound else None,
        )
        request = Request(
            APIRequestFactory().get(
                "/?is_scout_experiment=true",
                HTTP_AUTHORIZATION="Bearer pha_synthetic",
                HTTP_X_POSTHOG_SUPPRESS_ANALYTICS="true",
            )
        )
        with (
            tags_context(is_scout_experiment=False),
            patch.object(OAuthAccessTokenAuthentication, "_validate_token", return_value=token),
            patch("posthog.auth.activity_storage.is_request_scoped", return_value=False),
            # The authenticator enforces IP restrictions after resolving the principal. This case
            # tests query tagging on a synthetic user, so the database-backed check is stubbed out.
            patch("posthog.auth.enforce_ip_restrictions"),
        ):
            self.assertIsNotNone(OAuthAccessTokenAuthentication().authenticate(request))
            self.assertEqual(get_query_tags().is_scout_experiment, private)


class TestOAuthAccessTokenAuthentication(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.factory = APIRequestFactory()

        self.oauth_app = OAuthApplication.objects.create(
            name="Test App",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            skip_authorization=False,
            organization=self.organization,
            user=self.user,
        )

        self.access_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=self.oauth_app,
            token="pha_test_access_token_123",
            expires=timezone.now() + timedelta(hours=1),
            scope="openid profile",
        )

    @parameterized.expand([(False,), (True,)])
    def test_authenticate_checks_organization_ip_policy(self, impersonated: bool) -> None:
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        if impersonated:
            self.access_token.impersonated_by = self.user
            self.access_token.save()
        request = Request(
            self.factory.get("/", HTTP_AUTHORIZATION=f"Bearer {self.access_token.token}", REMOTE_ADDR="198.51.100.7")
        )
        if impersonated:
            self.assertIsNotNone(OAuthAccessTokenAuthentication().authenticate(request))
        else:
            with self.assertRaises(PermissionDenied):
                OAuthAccessTokenAuthentication().authenticate(request)

    @covers_authentication(OAuthAccessTokenAuthentication)
    def test_authenticate_with_valid_oauth_token(self):
        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": f"Bearer {self.access_token.token}"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()
        result = authenticator.authenticate(request)

        self.assertIsNotNone(result)
        user, _ = cast(tuple[User, None], result)

        self.assertEqual(user, self.user)
        self.assertIsNone(_)

    def test_authenticate_with_invalid_oauth_token(self):
        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": "Bearer pha_invalid_token_123"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()

        with self.assertRaises(AuthenticationFailed) as context:
            authenticator.authenticate(request)

        self.assertEqual(str(context.exception.detail), "Invalid access token.")

    def test_authenticate_with_expired_oauth_token(self):
        expired_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=self.oauth_app,
            token="pha_expired_token_123",
            expires=timezone.now() - timedelta(hours=1),
            scope="openid profile",
        )

        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": f"Bearer {expired_token.token}"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()

        with self.assertRaises(AuthenticationFailed) as context:
            authenticator.authenticate(request)

        self.assertIn("Access token has expired", str(context.exception))

    def test_authenticate_with_inactive_user(self):
        self.user.is_active = False
        self.user.save()

        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": f"Bearer {self.access_token.token}"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()

        with self.assertRaises(AuthenticationFailed) as context:
            authenticator.authenticate(request)

        self.assertIn("User associated with access token is disabled", str(context.exception))

    def test_authenticate_without_bearer_token(self):
        wsgi_request = self.factory.get("/")
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()
        result = authenticator.authenticate(request)

        self.assertIsNone(result)

    @patch("posthog.auth.tag_authentication")
    def test_authenticate_tags_queries_correctly(self, mock_tag_authentication):
        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": f"Bearer {self.access_token.token}"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()
        result = authenticator.authenticate(request)

        self.assertIsNotNone(result)

        mock_tag_authentication.assert_called_once_with(
            user_id=self.user.pk,
            team_id=self.team.pk,
            access_method="oauth",
        )

    def test_authenticate_header_returns_correct_value(self):
        wsgi_request = self.factory.get("/")
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()
        header = authenticator.authenticate_header(request)

        self.assertEqual(header, "Bearer")

    def test_authenticate_with_nonexistent_token_returns_none_for_next_auth_method(self):
        """Test that when a token doesn't exist in the database, the method returns None
        to allow the next authentication method to have a go."""
        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": "Bearer nonexistent_token_123"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()
        result = authenticator.authenticate(request)

        # Should return None, not raise an exception
        self.assertIsNone(result)

    def test_authenticate_with_token_validation_error_raises_exception(self):
        """Test that when there's an error during token validation (not just token not found),
        an AuthenticationFailed exception is raised."""
        # Create a token without an associated application
        invalid_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=None,  # This will cause a validation error
            token="pha_invalid_app_token_123",
            expires=timezone.now() + timedelta(hours=1),
            scope="openid profile",
        )

        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": f"Bearer {invalid_token.token}"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()

        with self.assertRaises(AuthenticationFailed) as context:
            authenticator.authenticate(request)

        self.assertIn("Access token is not associated with a valid application", str(context.exception))

    def test_authenticate_with_user_not_found_raises_exception(self):
        """Test that when the user associated with the token is not found,
        an AuthenticationFailed exception is raised."""
        # Create a token without a user
        token_without_user = OAuthAccessToken.objects.create(
            user=None,
            application=self.oauth_app,
            token="pha_no_user_token_123",
            expires=timezone.now() + timedelta(hours=1),
            scope="openid profile",
        )

        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": f"Bearer {token_without_user.token}"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()

        with self.assertRaises(AuthenticationFailed) as context:
            authenticator.authenticate(request)

        self.assertIn("User associated with access token not found", str(context.exception))

    def test_oauth_access_token_user_properties_are_accessible(self):
        """Test that user.id and user.current_team_id are accessible for tag_queries."""
        # Test that the user has the required properties
        self.assertIsNotNone(self.access_token.user.id)
        self.assertIsInstance(self.access_token.user.id, int)
        self.assertEqual(self.access_token.user.id, self.user.pk)

        # Test that current_team_id is accessible
        self.assertIsNotNone(self.access_token.user.current_team_id)
        self.assertIsInstance(self.access_token.user.current_team_id, int)
        self.assertEqual(self.access_token.user.current_team_id, self.team.pk)

    def test_oauth_access_token_calls_tag_queries_with_correct_parameters(self):
        """Test that tag_queries is called with the correct user_id and team_id."""
        with patch("posthog.auth.tag_authentication") as mock_tag_authentication:
            wsgi_request = self.factory.get(
                "/",
                headers={"AUTHORIZATION": f"Bearer {self.access_token.token}"},
            )
            request = Request(wsgi_request)

            authenticator = OAuthAccessTokenAuthentication()
            result = authenticator.authenticate(request)

            self.assertIsNotNone(result)
            self.assertIsInstance(self.user.pk, int)
            self.assertIsInstance(self.user.current_team_id, int)

            # Verify tag_queries was called with correct parameters
            mock_tag_authentication.assert_called_once_with(
                user_id=self.user.pk,
                team_id=self.user.current_team_id,
                access_method="oauth",
            )

    def test_authenticate_without_pha_prefix_returns_none(self):
        """Test that tokens without the pha_ prefix are skipped by OAuth authentication,
        allowing PersonalAPIKeyAuthentication to handle them."""
        wsgi_request = self.factory.get(
            "/",
            headers={"AUTHORIZATION": "Bearer random_token_without_prefix"},
        )
        request = Request(wsgi_request)

        authenticator = OAuthAccessTokenAuthentication()
        result = authenticator.authenticate(request)

        self.assertIsNone(result)


class TestAuthenticatorsRunOncePerRequest(APIBaseTest):
    def _personal_api_key_header(self) -> str:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="once per request",
            user=self.user,
            secure_value=hash_key_value(value),
            scopes=["dashboard:read"],
        )
        return f"Bearer {value}"

    def _oauth_access_token_header(self) -> str:
        application = OAuthApplication.objects.create(
            name="Once per request",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token="pha_once_per_request",
            expires=timezone.now() + timedelta(hours=1),
            scope="dashboard:read",
        )
        return f"Bearer {token.token}"

    @parameterized.expand(
        [
            ("session", SessionAuthentication, None),
            ("personal_api_key", PersonalAPIKeyAuthentication, _personal_api_key_header),
            ("oauth_access_token", OAuthAccessTokenAuthentication, _oauth_access_token_header),
        ]
    )
    def test_authenticate_runs_once_per_request(
        self,
        _name: str,
        authenticator_class: type[authentication.BaseAuthentication],
        authorization_header: Callable[..., str] | None,
    ) -> None:
        headers = {}
        if authorization_header is not None:
            self.client.logout()
            headers["authorization"] = authorization_header(self)

        with patch.object(
            authenticator_class,
            "authenticate",
            autospec=True,
            wraps=authenticator_class.authenticate,
        ) as authenticate:
            response = self.client.get(f"/api/projects/{self.team.pk}/dashboards/", headers=headers)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(authenticate.call_count, 1)


class TestOAuthLoginNotification(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    @staticmethod
    def _build_strategy(rf: RequestFactory, user_agent: str, ip: str, cookies: dict | None = None):
        req = rf.get("/", HTTP_USER_AGENT=user_agent, REMOTE_ADDR=ip)
        if cookies:
            req.COOKIES.update(cookies)

        class Strategy:
            def __init__(self, r):
                self.request = r

            def session_get(self, key, default=None):
                return None

        return Strategy(req)

    def test_notification_sent_on_new_device_login(self):
        user = User.objects.create(email="test@gmail.com", distinct_id=str(uuid.uuid4()))
        rf = RequestFactory()
        Backend = type("Backend", (), {"name": "google-oauth2"})
        ua1, ip1 = "BrowserA/99.0 (X11; Linux x86_64)", "1.1.1.1"

        # test SMTP email notification
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            social_login_notification(self._build_strategy(rf, ua1, ip1), Backend(), user)
            assert len(mail.outbox) == 1

    def test_notification_not_sent_on_same_device_second_login(self):
        user = User.objects.create(email="test@gmail.com", distinct_id=str(uuid.uuid4()))
        rf = RequestFactory()
        Backend = type("Backend", (), {"name": "google-oauth2"})
        ua1, ip1 = "BrowserA/99.0 (X11; Linux x86_64)", "1.1.1.1"

        # test SMTP email notification
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            social_login_notification(self._build_strategy(rf, ua1, ip1), Backend(), user)
            assert len(mail.outbox) == 1
            social_login_notification(self._build_strategy(rf, ua1, ip1), Backend(), user)
            assert len(mail.outbox) == 1

    def test_notification_sent_on_second_distinct_device_login(self):
        user = User.objects.create(email="test@gmail.com", distinct_id=str(uuid.uuid4()))
        rf = RequestFactory()
        Backend = type("Backend", (), {"name": "google-oauth2"})
        ua1, ip1 = "BrowserA/99.0 (X11; Linux x86_64)", "1.1.1.1"
        ua2, ip2 = "BrowserB/100.0 (Macintosh; Intel Mac OS X)", "2.2.2.2"

        # test SMTP email notification
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            social_login_notification(self._build_strategy(rf, ua1, ip1), Backend(), user)
            assert len(mail.outbox) == 1
            social_login_notification(self._build_strategy(rf, ua2, ip2), Backend(), user)
            assert len(mail.outbox) == 2

    def test_notification_skipped_when_known_device_cookie_present(self):
        user = User.objects.create(email="test@gmail.com", distinct_id=str(uuid.uuid4()))
        rf = RequestFactory()
        Backend = type("Backend", (), {"name": "google-oauth2"})
        ua1, ip1 = "BrowserA/99.0 (X11; Linux x86_64)", "1.1.1.1"
        ua2, ip2 = "BrowserB/100.0 (Macintosh; Intel Mac OS X)", "2.2.2.2"

        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            # First login from device 1 — notification sent
            social_login_notification(self._build_strategy(rf, ua1, ip1), Backend(), user)
            assert len(mail.outbox) == 1

            # Second login with different fingerprint BUT valid signed cookie — notification skipped
            signed_value = build_known_device_cookie_value(user)
            social_login_notification(
                self._build_strategy(rf, ua2, ip2, cookies={KNOWN_DEVICE_COOKIE.format(user_id=user.id): signed_value}),
                Backend(),
                user,
            )
            assert len(mail.outbox) == 1

    def test_notification_sent_when_cookie_value_is_forged(self):
        user = User.objects.create(email="test@gmail.com", distinct_id=str(uuid.uuid4()))
        rf = RequestFactory()
        Backend = type("Backend", (), {"name": "google-oauth2"})
        ua1, ip1 = "BrowserA/99.0 (X11; Linux x86_64)", "1.1.1.1"

        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            # Attacker-forged cookie without a valid signature should not suppress the notification
            social_login_notification(
                self._build_strategy(rf, ua1, ip1, cookies={KNOWN_DEVICE_COOKIE.format(user_id=user.id): "1"}),
                Backend(),
                user,
            )
            assert len(mail.outbox) == 1

    def test_signup_then_same_device_login_no_notification(self):
        user = User.objects.create(email="test@gmail.com", distinct_id=str(uuid.uuid4()))
        rf = RequestFactory()
        Backend = type("Backend", (), {"name": "google-oauth2"})
        ua1, ip1 = "BrowserA/99.0 (X11; Linux x86_64)", "1.1.1.1"

        # test SMTP email notification
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            # simulating signup with post_login signal
            req_signup = rf.get("/", HTTP_USER_AGENT=ua1, REMOTE_ADDR=ip1)
            middleware = SessionMiddleware(lambda r: r)
            middleware.process_request(req_signup)
            req_signup.session.save()
            post_login(None, user, req_signup)
            assert len(mail.outbox) == 0

            social_login_notification(self._build_strategy(rf, ua1, ip1), Backend(), user)
            assert len(mail.outbox) == 0


class TestSocialGrantStaffToGoogleWorkspaceMembers(TestCase):
    @parameterized.expand(
        [
            ("prod_us", "US", "google-oauth2", "jane@posthog.com", "posthog.com", False, False),
            ("workspace_member", "DEV", "google-oauth2", "jane@posthog.com", "posthog.com", False, True),
            ("no_workspace", "DEV", "google-oauth2", "jane@posthog.com", None, False, False),
            ("other_workspace", "DEV", "google-oauth2", "jane@posthog.com", "example.com", False, False),
            ("non_posthog_email", "DEV", "google-oauth2", "jane@example.com", "posthog.com", False, False),
            ("other_backend", "DEV", "github", "jane@posthog.com", "posthog.com", False, False),
            ("existing_staff_kept", "DEV", "google-oauth2", "jane@posthog.com", None, True, True),
        ]
    )
    def test_grant(self, _name, cloud_deployment, backend_name, email, hosted_domain, was_staff, expected_is_staff):
        user = User.objects.create(email=email, distinct_id=str(uuid.uuid4()), is_staff=was_staff)
        backend = type("Backend", (), {"name": backend_name})()

        with self.settings(CLOUD_DEPLOYMENT=cloud_deployment, ADMIN_AUTH_GOOGLE_ALLOWED_DOMAINS=["posthog.com"]):
            social_grant_staff_to_google_workspace_members(backend, {"hd": hosted_domain}, user)

        user.refresh_from_db()
        assert user.is_staff is expected_is_staff


class TestKnownLoginDeviceCookieMiddleware(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    def test_middleware_sets_signed_cookie_after_login(self):
        response = self.client.post("/api/login/", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
        cookie = response.cookies.get(KNOWN_DEVICE_COOKIE.format(user_id=self.user.id))
        assert cookie is not None
        assert cookie.value != "1"  # signed, not a plain flag
        assert cookie["httponly"] is True
        assert cookie["samesite"] == "Lax"

        # Pass cookie back into a request and confirm the verifier accepts the signature
        req = RequestFactory().get("/")
        req.COOKIES[KNOWN_DEVICE_COOKIE.format(user_id=self.user.id)] = cookie.value
        assert has_valid_known_device_cookie(req, self.user)

    def test_known_cookie_suppresses_notification(self):
        self.enterContext(override_settings(EMAIL_HOST="localhost"))
        new_device_subject = "A new device logged into your account"
        with self.settings(CELERY_TASK_ALWAYS_EAGER=True, POSTHOG_TRANSACTIONAL_EMAIL_API_KEY=""):
            # First login - sets cookie and sends new-device notification
            self.client.post("/api/login/", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
            initial_count = sum(1 for m in mail.outbox if m.subject == new_device_subject)

            # Second login - signed cookie is present, new-device notification must be skipped
            self.client.post("/api/login/", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})
            assert sum(1 for m in mail.outbox if m.subject == new_device_subject) == initial_count

    @patch("posthog.middleware.is_impersonated_session", return_value=True)
    def test_middleware_does_not_set_cookie_during_impersonation(self, _mock_is_impersonated):
        # Log in first so the client has an authenticated session
        self.client.post("/api/login/", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD})

        response = self.client.get("/api/users/@me/")
        assert response.status_code == 200
        assert KNOWN_DEVICE_COOKIE.format(user_id=self.user.id) not in response.cookies

    def test_does_not_set_known_device_cookie_for_internal_api_user(self):
        request = RequestFactory().get("/api/internal/hog_flows/process_due_schedules")
        SessionMiddleware(lambda r: HttpResponse()).process_request(request)
        # Simulate a session that *looks* logged-in to prove the synthetic-user guard wins on its own
        request.session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        request.__dict__["user"] = InternalAPIUser()

        response = KnownLoginDeviceCookieMiddleware(lambda r: HttpResponse())(request)

        assert response.status_code == 200
        assert not any(name.startswith("ph_device_") for name in response.cookies)

    def test_does_not_set_known_device_cookie_when_session_accessed_without_login(self):
        # Regression: under ASGI, posthoganalytics' middleware awaits `request.auser`, which reads
        # the session and sets `session.accessed=True` even on requests that never went through
        # `auth.login()`. The gate must rely on `BACKEND_SESSION_KEY`, not on `session.accessed`.
        request = RequestFactory().get("/api/some_endpoint")
        SessionMiddleware(lambda r: HttpResponse()).process_request(request)
        # Touch the session the way an upstream middleware would — flips `accessed` but does not log in
        request.session.get("anything")
        assert request.session.accessed is True
        assert BACKEND_SESSION_KEY not in request.session
        request.__dict__["user"] = self.user

        response = KnownLoginDeviceCookieMiddleware(lambda r: HttpResponse())(request)

        assert response.status_code == 200
        assert not any(name.startswith("ph_device_") for name in response.cookies)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_known_device_cookie_async_chain_with_project_secret_api_key():
    """Reproduces the production crash on the original (pre-fix) middleware: against the
    initial known-device cookie code (commit 177ab2ded11), this test fails with the exact
    prod stack trace —

        File "posthog/middleware.py", in __call__
            set_known_device_cookie(response, request.user)
        File "posthog/helpers/user_devices.py", in set_known_device_cookie
            KNOWN_DEVICE_COOKIE.format(user_id=user.id),
        AttributeError: 'ProjectSecretAPIKeyUser' object has no attribute 'id'

    Drives the real ASGI middleware chain via httpx + ASGITransport (patterned after
    posthog-python's integration_tests/django5). Sync `Client` skips the ASGI app and so
    cannot reproduce the failure — the chain depends on PosthogContextMiddleware.__acall__
    awaiting request.auser(), which goes through Django's separate `_acached_user` cache
    and re-reads the session that PostHogTokenCookieMiddleware reset mid-chain, flipping
    `accessed=True` and opening the gate against the non-User principal.
    """

    @sync_to_async
    def setup_team_and_flag():
        org = Organization.objects.create(name="Test Org")
        user = User.objects.create_user(
            email=f"test-{uuid.uuid4()}@example.com",
            first_name="Test",
            password=VALID_TEST_PASSWORD,
        )
        org.members.add(user)
        team = Team.objects.create(organization=org, name="Test Team")
        _, secret_token = create_project_secret_api_key(team)
        FeatureFlag.objects.create(
            team=team,
            key="rc-async-test",
            name="RC",
            active=True,
            filters={
                "groups": [{"properties": [], "rollout_percentage": 100}],
                "payloads": {"true": '{"x": 1}'},
            },
            is_remote_configuration=True,
        )
        return team, secret_token

    team, secret_token = await setup_team_and_flag()

    asgi_app = get_asgi_application()
    # httpx ASGITransport's `app` type spec is stricter than Django's ASGIHandler signature; the
    # protocols are compatible at runtime, just disagree on dict/MutableMapping in the typing.
    async with AsyncClient(transport=ASGITransport(app=asgi_app), base_url="http://testserver") as ac:  # type: ignore[arg-type]
        response = await ac.get(
            f"/api/projects/{team.id}/feature_flags/rc-async-test/remote_config",
            headers={"authorization": f"Bearer {secret_token}"},
        )

    assert response.status_code == status.HTTP_200_OK, response.text
    assert not any(name.startswith("ph_device_") for name in response.cookies)
