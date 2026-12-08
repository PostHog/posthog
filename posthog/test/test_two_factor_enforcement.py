import time
import datetime

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, TestCase

from django_otp.plugins.otp_totp.models import TOTPDevice
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APIRequestFactory

from posthog.accessible_teams import AccessibleTeams
from posthog.auth import (
    PersonalAPIKeyAuthentication,
    ProjectSecretAPIKeyAuthentication,
    ProjectSecretAPIKeyUser,
    SessionAuthentication,
)
from posthog.constants import AvailableFeature
from posthog.helpers.two_factor_session import (
    TWO_FACTOR_ENFORCEMENT_FROM_DATE,
    TWO_FACTOR_VERIFIED_SESSION_KEY,
    clear_two_factor_session_flags,
    is_two_factor_session_expired,
    is_two_factor_verified_in_session,
    set_two_factor_verified_in_session,
)
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.utils import hash_key_value
from posthog.personal_api_key_minting import mint_personal_api_key


class TestTwoFactorSessionUtils(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _create_request(self):
        request = self.factory.get("/test/")
        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)
        request.session.save()
        return request

    def test_set_two_factor_verified_true(self):
        request = self._create_request()
        set_two_factor_verified_in_session(request, verified=True)
        self.assertTrue(request.session.get("two_factor_verified"))

    def test_set_two_factor_verified_false(self):
        request = self._create_request()
        set_two_factor_verified_in_session(request, verified=False)
        self.assertFalse(request.session.get("two_factor_verified"))

    def test_is_two_factor_verified_in_session_with_valid_session(self):
        request = self._create_request()
        request.session["two_factor_verified"] = True
        request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time()
        self.assertTrue(is_two_factor_verified_in_session(request))

    def test_is_two_factor_verified_in_session_without_flag(self):
        request = self._create_request()
        after_date = time.mktime((TWO_FACTOR_ENFORCEMENT_FROM_DATE + datetime.timedelta(days=1)).timetuple())
        request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = after_date
        self.assertFalse(is_two_factor_verified_in_session(request))

    @patch("time.time")
    def test_is_two_factor_verified_in_session_with_expired_session(self, mock_time):
        request = self._create_request()
        request.session["two_factor_verified"] = True

        session_created_time = time.mktime((TWO_FACTOR_ENFORCEMENT_FROM_DATE + datetime.timedelta(days=1)).timetuple())
        mock_current_time = session_created_time + settings.SESSION_COOKIE_AGE + 1
        mock_time.return_value = mock_current_time

        request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = session_created_time
        self.assertFalse(is_two_factor_verified_in_session(request))

    def test_clear_two_factor_session_flags(self):
        request = self._create_request()
        request.session["two_factor_verified"] = True
        clear_two_factor_session_flags(request)
        self.assertFalse(request.session.get("two_factor_verified", False))

    def test_clear_two_factor_session_flags_when_empty(self):
        request = self._create_request()
        clear_two_factor_session_flags(request)
        self.assertFalse(request.session.get("two_factor_verified", False))

    def test_is_two_factor_session_expired_with_valid_session(self):
        request = self._create_request()
        request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time()
        self.assertFalse(is_two_factor_session_expired(request))

    def test_is_two_factor_session_expired_with_expired_session(self):
        request = self._create_request()
        request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time() - (15 * 24 * 60 * 60)
        self.assertTrue(is_two_factor_session_expired(request))

    def test_is_two_factor_session_expired_without_session_created_timestamp(self):
        request = self._create_request()
        self.assertTrue(is_two_factor_session_expired(request))


class TestSessionAuthenticationTwoFactor(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.auth = SessionAuthentication()
        # These are 2FA unit tests on mock users; domain enforcement runs next to 2FA in
        # SessionAuthentication and has its own coverage with real users.
        domain_enforcement_patcher = patch("posthog.auth.enforce_verified_domain")
        domain_enforcement_patcher.start()
        self.addCleanup(domain_enforcement_patcher.stop)

        self.user = Mock(spec=User)
        self.user.is_authenticated = True
        self.user.is_active = True
        self.organization = Mock(spec=Organization)
        self.organization.enforce_2fa = True

    def _create_drf_request(self, path="/test/", user=None):
        request_factory = RequestFactory()
        http_request = request_factory.get(path)
        http_request.user = user if user is not None else self.user

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(http_request)
        http_request.session.save()

        request = self.factory.get(path)
        request._request = http_request
        return request

    def _set_session_after_enforcement_date(self, request):
        after_date = time.mktime((TWO_FACTOR_ENFORCEMENT_FROM_DATE + datetime.timedelta(days=1)).timetuple())
        request._request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = after_date
        request._request.session.save()

    def _set_session_before_enforcement_date(self, request):
        before_date = time.mktime((TWO_FACTOR_ENFORCEMENT_FROM_DATE - datetime.timedelta(days=1)).timetuple())
        request._request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = before_date
        request._request.session.save()

    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_skips_impersonated_sessions(self, mock_is_impersonated, mock_default_device):
        mock_is_impersonated.return_value = True
        mock_default_device.return_value = Mock()
        request = self._create_drf_request()

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (self.user, None))

    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_allows_when_organization_not_enforce_2fa(self, mock_is_impersonated):
        mock_is_impersonated.return_value = False
        org_no_2fa = Mock(spec=Organization)
        org_no_2fa.enforce_2fa = False
        request = self._create_drf_request()

        with patch.object(self.user, "organization", org_no_2fa), patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (self.user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_raises_permission_denied_when_no_2fa_device(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False
        request = self._create_drf_request()
        self._set_session_after_enforcement_date(request)

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            with self.assertRaises(PermissionDenied) as cm:
                self.auth.authenticate(request)
            self.assertEqual(str(cm.exception.detail), "2FA setup required")

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    @patch("posthog.helpers.two_factor_session.is_two_factor_verified_in_session")
    def test_authentication_raises_permission_denied_when_session_not_verified(
        self, mock_is_two_factor_verified, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = Mock()
        mock_has_passkeys.return_value = False
        mock_is_two_factor_verified.return_value = False
        request = self._create_drf_request()
        self._set_session_after_enforcement_date(request)

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            with self.assertRaises(PermissionDenied) as cm:
                self.auth.authenticate(request)
            self.assertEqual(str(cm.exception.detail), "2FA verification required")

    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    @patch("posthog.helpers.two_factor_session.is_two_factor_verified_in_session")
    def test_authentication_succeeds_when_fully_verified(
        self, mock_is_two_factor_verified, mock_is_impersonated, mock_default_device
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = Mock()
        mock_is_two_factor_verified.return_value = True
        request = self._create_drf_request()

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (self.user, None))

    @patch("posthog.helpers.two_factor_session.is_domain_sso_enforced", return_value=True)
    @patch("posthog.helpers.two_factor_session.is_two_factor_enforcement_in_effect", return_value=True)
    def test_authentication_bypasses_two_factor_when_sso_enforced(self, _mock_enforcement, _mock_sso):
        request = self._create_drf_request()
        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (self.user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_skips_whitelisted_paths(self, mock_is_impersonated, mock_default_device, mock_has_passkeys):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False

        whitelisted_paths = [
            "/api/users/@me/two_factor_start_setup/",
            "/api/users/@me/two_factor_validate/",
            "/logout/",
            "/api/logout/",
            "/_health/",
            "/static/css/app.css",
            "/uploaded_media/file.png",
        ]

        for path in whitelisted_paths:
            request = self._create_drf_request(path=path)

            with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
                result = self.auth.authenticate(request)
                self.assertEqual(result, (self.user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_enforces_two_factor_on_non_whitelisted_paths(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False

        non_whitelisted_paths = [
            "/api/projects/1/insights/",
            "/dashboard/123",
            "/insights/abc123",
        ]

        for path in non_whitelisted_paths:
            request = self._create_drf_request(path=path)
            self._set_session_after_enforcement_date(request)

            with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
                with self.assertRaises(PermissionDenied) as cm:
                    self.auth.authenticate(request)
                self.assertEqual(str(cm.exception.detail), "2FA setup required")

    def test_authentication_returns_none_for_inactive_user(self):
        inactive_user = Mock(spec=User)
        inactive_user.is_authenticated = True
        inactive_user.is_active = False
        request = self._create_drf_request(user=inactive_user)

        result = self.auth.authenticate(request)
        self.assertIsNone(result)

    def test_authentication_returns_none_for_no_user(self):
        request = self.factory.get("/test/")
        http_request = Mock()
        http_request.user = None
        request._request = http_request

        result = self.auth.authenticate(request)
        self.assertIsNone(result)

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_bypasses_two_factor_for_sessions_before_enforcement_date(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False
        request = self._create_drf_request()
        self._set_session_before_enforcement_date(request)

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (self.user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_enforces_two_factor_for_sessions_after_enforcement_date(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False
        request = self._create_drf_request()
        self._set_session_after_enforcement_date(request)

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            with self.assertRaises(PermissionDenied) as cm:
                self.auth.authenticate(request)
            self.assertEqual(str(cm.exception.detail), "2FA setup required")

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_bypasses_two_factor_for_sessions_without_timestamp(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False
        request = self._create_drf_request()

        if settings.SESSION_COOKIE_CREATED_AT_KEY in request._request.session:
            del request._request.session[settings.SESSION_COOKIE_CREATED_AT_KEY]
        request._request.session.save()

        with patch.object(self.user, "organization", self.organization), patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (self.user, None))


class TestTwoFactorImpersonationIntegration(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.auth = SessionAuthentication()
        # These are 2FA unit tests on mock users; domain enforcement runs next to 2FA in
        # SessionAuthentication and has its own coverage with real users.
        domain_enforcement_patcher = patch("posthog.auth.enforce_verified_domain")
        domain_enforcement_patcher.start()
        self.addCleanup(domain_enforcement_patcher.stop)

    def _create_drf_request(self, path="/test/", user=None):
        request_factory = RequestFactory()
        http_request = request_factory.get(path)
        http_request.user = user if user is not None else Mock(is_authenticated=True, is_active=True)

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(http_request)
        http_request.session.save()

        request = self.factory.get(path)
        request._request = http_request
        return request

    def _set_session_after_enforcement_date(self, request):
        after_date = time.mktime((TWO_FACTOR_ENFORCEMENT_FROM_DATE + datetime.timedelta(days=1)).timetuple())
        request._request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = after_date
        request._request.session.save()

    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_session_authentication_bypasses_two_factor_for_impersonated_sessions(self, mock_is_impersonated):
        mock_is_impersonated.return_value = True
        user = Mock(is_authenticated=True, is_active=True)
        org = Mock(spec=Organization)
        org.enforce_2fa = True
        user.organization = org

        request = self._create_drf_request(user=user)
        self._set_session_after_enforcement_date(request)

        with patch.object(self.auth, "enforce_csrf"):
            result = self.auth.authenticate(request)
            self.assertEqual(result, (user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    @patch("posthog.helpers.two_factor_session.default_device")
    def test_session_authentication_enforces_two_factor_for_non_impersonated_sessions(
        self, mock_default_device, mock_is_impersonated, mock_has_passkeys
    ):
        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = False

        user = Mock(is_authenticated=True, is_active=True)
        org = Mock(spec=Organization)
        org.enforce_2fa = True
        user.organization = org

        request = self._create_drf_request(user=user)
        self._set_session_after_enforcement_date(request)

        with patch.object(self.auth, "enforce_csrf"):
            with self.assertRaises(PermissionDenied) as cm:
                self.auth.authenticate(request)
            self.assertEqual(str(cm.exception.detail), "2FA setup required")


class TestAPIAuthenticationTwoFactorBypass(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        # These are 2FA unit tests on mock users; domain enforcement runs next to 2FA in
        # SessionAuthentication and has its own coverage with real users.
        domain_enforcement_patcher = patch("posthog.auth.enforce_verified_domain")
        domain_enforcement_patcher.start()
        self.addCleanup(domain_enforcement_patcher.stop)

    def _set_session_after_enforcement_date(self, http_request):
        after_date = time.mktime((TWO_FACTOR_ENFORCEMENT_FROM_DATE + datetime.timedelta(days=1)).timetuple())
        http_request.session[settings.SESSION_COOKIE_CREATED_AT_KEY] = after_date
        http_request.session.save()

    def test_session_authentication_enforces_two_factor(self):
        auth = SessionAuthentication()

        request_factory = RequestFactory()
        http_request = request_factory.get("/api/organizations/")

        user = Mock(is_authenticated=True, is_active=True)
        org = Mock(spec=Organization)
        org.enforce_2fa = True
        user.organization = org
        http_request.user = user

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(http_request)
        http_request.session.save()
        self._set_session_after_enforcement_date(http_request)

        request = self.factory.get("/api/organizations/")
        request._request = http_request

        with (
            patch("posthog.helpers.two_factor_session.is_impersonated_session", return_value=False),
            patch("posthog.helpers.two_factor_session.default_device", return_value=None),
            patch("posthog.helpers.two_factor_session.has_passkeys", return_value=False),
            patch.object(auth, "enforce_csrf"),
        ):
            with self.assertRaises(PermissionDenied):
                auth.authenticate(request)

    def test_personal_api_key_authentication_bypasses_two_factor(self):
        auth = PersonalAPIKeyAuthentication()
        request = self.factory.get("/api/users/@me/")

        result = auth.authenticate(request)
        self.assertIsNone(result)

    def test_project_secret_api_key_authentication_bypasses_two_factor(self):
        org = Organization.objects.create(name="2fa-psak", enforce_2fa=True)
        team = Team.objects.create(organization=org, name="t")
        token = "phs_" + "p" * 35
        ProjectSecretAPIKey.objects.create(
            team=team, label="2fa", secure_value=hash_key_value(token), scopes=["endpoint:read"]
        )

        auth = ProjectSecretAPIKeyAuthentication()
        request = self.factory.get(
            f"/api/projects/{team.id}/endpoints/my_endpoint/run/", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        result = auth.authenticate(request)
        assert result is not None
        user, _ = result
        self.assertIsInstance(user, ProjectSecretAPIKeyUser)

    def test_sso_authentication_backend_bypasses_two_factor(self):
        """Integration test: SSO authentication backends should bypass 2FA enforcement"""
        auth = SessionAuthentication()

        request_factory = RequestFactory()
        http_request = request_factory.get("/api/organizations/")

        user = Mock(is_authenticated=True, is_active=True, email="test@example.com")
        org = Mock(spec=Organization)
        org.enforce_2fa = True
        user.organization = org
        http_request.user = user

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(http_request)
        self._set_session_after_enforcement_date(http_request)

        request = self.factory.get("/api/organizations/")
        request._request = http_request

        with (
            patch("posthog.helpers.two_factor_session.is_impersonated_session", return_value=False),
            patch("posthog.helpers.two_factor_session.default_device", return_value=None),
            patch("posthog.helpers.two_factor_session.has_passkeys", return_value=False),
            patch("posthog.helpers.two_factor_session.is_sso_authentication_backend", return_value=True),
            patch.object(auth, "enforce_csrf"),
        ):
            result = auth.authenticate(request)
            self.assertEqual(result, (user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_allows_when_user_has_passkeys_but_no_totp(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        """Test that users with passkeys (but no TOTP) can authenticate after 2FA verification"""
        auth = SessionAuthentication()

        request_factory = RequestFactory()
        http_request = request_factory.get("/api/organizations/")

        user = Mock(is_authenticated=True, is_active=True)
        org = Mock(spec=Organization)
        org.enforce_2fa = True
        user.organization = org
        http_request.user = user

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(http_request)
        http_request.session.save()
        self._set_session_after_enforcement_date(http_request)

        request = self.factory.get("/api/organizations/")
        request._request = http_request

        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = True

        with (
            patch("posthog.helpers.two_factor_session.is_two_factor_verified_in_session", return_value=True),
            patch.object(auth, "enforce_csrf"),
        ):
            result = auth.authenticate(request)
            self.assertEqual(result, (user, None))

    @patch("posthog.helpers.two_factor_session.has_passkeys")
    @patch("posthog.helpers.two_factor_session.default_device")
    @patch("posthog.helpers.two_factor_session.is_impersonated_session")
    def test_authentication_requires_verification_when_user_has_passkeys_but_not_verified(
        self, mock_is_impersonated, mock_default_device, mock_has_passkeys
    ):
        """Test that users with passkeys must verify 2FA before accessing protected resources"""
        auth = SessionAuthentication()

        request_factory = RequestFactory()
        http_request = request_factory.get("/api/organizations/")

        user = Mock(is_authenticated=True, is_active=True)
        org = Mock(spec=Organization)
        org.enforce_2fa = True
        user.organization = org
        http_request.user = user

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(http_request)
        http_request.session.save()
        self._set_session_after_enforcement_date(http_request)

        request = self.factory.get("/api/organizations/")
        request._request = http_request

        mock_is_impersonated.return_value = False
        mock_default_device.return_value = None
        mock_has_passkeys.return_value = True

        with (
            patch("posthog.helpers.two_factor_session.is_two_factor_verified_in_session", return_value=False),
            patch.object(auth, "enforce_csrf"),
        ):
            with self.assertRaises(PermissionDenied) as cm:
                auth.authenticate(request)
            self.assertEqual(str(cm.exception.detail), "2FA verification required")


class TestUserTwoFactorSessionIntegration(TestCase):
    database = ["default", "replica"]

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            email="test@example.com", password="testpassword", first_name="Test", last_name="User"
        )
        self.organization, _, self.team = Organization.objects.bootstrap(self.user)

        self.client = APIClient()
        self.client.force_login(self.user)

    @patch("posthog.api.user.TOTPDeviceForm")
    @patch("posthog.api.user.send_two_factor_auth_enabled_email")
    def test_two_factor_validate_sets_two_factor_session_flag(self, mock_send_email, mock_totp_form):
        mock_form_instance = mock_totp_form.return_value
        mock_form_instance.is_valid.return_value = True

        session = self.client.session
        session["django_two_factor-hex"] = "1234567890abcdef1234"
        session.save()

        factory = RequestFactory()
        request = factory.post("/api/users/@me/two_factor_validate/", {"token": "123456"})

        middleware = SessionMiddleware(lambda request: HttpResponse())
        middleware.process_request(request)

        self.assertFalse(is_two_factor_verified_in_session(request))

        response = self.client.post(f"/api/users/@me/two_factor_validate/", {"token": "123456"})
        self.assertEqual(response.status_code, 200)

        test_request = factory.get("/")
        middleware.process_request(test_request)
        test_request.session = self.client.session

        self.assertTrue(is_two_factor_verified_in_session(test_request))

        mock_totp_form.assert_called_once_with("1234567890abcdef1234", self.user, data={"token": "123456"})
        mock_form_instance.save.assert_called_once()
        mock_send_email.delay.assert_called_once_with(self.user.id)

    @pytest.mark.no_mock_two_factor_sso_enforcement_check
    def test_doesnt_break_swagger_schema(self):
        """Test that schema generation works without session middleware errors"""
        response = self.client.get("/api/schema/")
        self.assertEqual(response.status_code, 200)

    def test_two_factor_viewset_invalid_session_returns_error(self):
        from rest_framework.test import APIClient

        client = APIClient()
        response = client.post("/api/login/token/", {"token": "123456"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data.get("code"), "invalid_2fa_session")

    def test_two_factor_viewset_user_not_found_returns_error(self):
        from rest_framework.test import APIClient

        client = APIClient()
        session = client.session
        session["user_authenticated_but_no_2fa"] = 99999
        session["user_authenticated_time"] = time.time()
        session.save()

        response = client.post("/api/login/token/", {"token": "123456"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data.get("code"), "invalid_2fa_session")

    @patch("posthog.rate_limit.TwoFactorThrottle.rate", new="3/minute")
    def test_two_factor_viewset_rate_limiting(self):
        from django.core.cache import cache

        from rest_framework.test import APIClient

        cache.clear()

        client = APIClient()
        session = client.session
        session["user_authenticated_but_no_2fa"] = self.user.pk
        session["user_authenticated_time"] = time.time()
        session.save()

        for i in range(3):
            response = client.post("/api/login/token/", {"token": "123456"})
            self.assertEqual(response.status_code, 400, f"Request {i + 1} should not be throttled")

        response = client.post("/api/login/token/", {"token": "123456"})
        self.assertEqual(response.status_code, 429)

        response = client.post("/api/login/token/", {"token": "abcd2345"})
        self.assertEqual(response.status_code, 400, "Backup codes have their own rate limit")


class TestTwoFactorPolicyOfTheTargetOrganization(APIBaseTest):
    """The member has no 2FA, belongs to an organization that requires it, and keeps another one current."""

    def setUp(self):
        super().setUp()
        self.strict_organization, _, self.strict_team = Organization.objects.bootstrap(self.user, name="Strict")
        self.strict_organization.enforce_2fa = True
        self.strict_organization.save()
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()
        session = self.client.session
        session[settings.SESSION_COOKIE_CREATED_AT_KEY] = time.time()
        session.save()

    def _assert_two_factor_setup_required(self, response) -> None:
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.content)
        self.assertEqual(response.json()["code"], "two_factor_setup_required")

    def _mint_key(self, team: Team) -> str:
        return mint_personal_api_key(
            self.user,
            label="Key",
            scopes=["dashboard:read"],
            teams=AccessibleTeams.for_user(self.user, [team.id]),
        ).value

    @parameterized.expand(
        [
            ("project route", "/api/environments/{team}/dashboards/"),
            ("project object", "/api/environments/{team}/"),
            ("organization route", "/api/organizations/{organization}/members/"),
            ("organization object", "/api/organizations/{organization}/"),
            ("organization object action", "/api/organizations/{organization}/teams/data_freshness/"),
        ]
    )
    def test_session_request_follows_the_target_organization(self, _name: str, path: str) -> None:
        response = self.client.get(path.format(team=self.strict_team.id, organization=self.strict_organization.id))

        self._assert_two_factor_setup_required(response)

    def test_organization_object_write_follows_the_target_organization(self) -> None:
        response = self.client.post(f"/api/organizations/{self.strict_organization.id}/request_ai_access/")

        self._assert_two_factor_setup_required(response)

    def test_session_request_to_the_current_organization_is_allowed(self) -> None:
        response = self.client.get(f"/api/environments/{self.team.id}/dashboards/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def test_verified_session_reaches_the_target_organization(self) -> None:
        TOTPDevice.objects.create(user=self.user, name="default", confirmed=True)
        session = self.client.session
        session[TWO_FACTOR_VERIFIED_SESSION_KEY] = True
        session.save()

        response = self.client.get(f"/api/environments/{self.strict_team.id}/dashboards/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)

    def test_non_member_gets_the_same_response_whatever_the_organization_policy(self) -> None:
        responses = []
        for enforce_2fa in (True, False):
            organization = Organization.objects.create(name="Outside", enforce_2fa=enforce_2fa)
            response = self.client.get(f"/api/organizations/{organization.id}/projects/")
            responses.append((response.status_code, response.json()))

        self.assertEqual(responses[0], responses[1])

    @parameterized.expand(
        [
            ("minted after joining", "after", None, "GET", status.HTTP_200_OK),
            ("minted before joining", "before", None, "GET", status.HTTP_403_FORBIDDEN),
            ("rolled after joining", "before", "after", "GET", status.HTTP_200_OK),
            ("minted before joining, root write", "before", None, "POST", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_personal_api_key_request_follows_when_the_key_was_issued(
        self, _name: str, minted: str, rolled: str | None, method: str, expected_status: int
    ) -> None:
        minted_key = mint_personal_api_key(
            self.user,
            label="Key",
            scopes=["dashboard:read", "project:write"],
            teams=AccessibleTeams.all_for(self.user),
        )
        joined_at = minted_key.key.created_at + datetime.timedelta(minutes=1 if minted == "before" else -1)
        OrganizationMembership.objects.filter(user=self.user, organization=self.strict_organization).update(
            joined_at=joined_at
        )
        if rolled == "after":
            PersonalAPIKey.objects.filter(pk=minted_key.key.pk).update(
                last_rolled_at=joined_at + datetime.timedelta(minutes=1)
            )
        self.user.current_organization = self.strict_organization
        self.user.current_team = self.strict_team
        self.user.save()
        self.client.logout()

        if method == "POST":
            self.strict_organization.available_product_features = [
                {"key": AvailableFeature.ORGANIZATIONS_PROJECTS, "name": "Projects", "limit": None}
            ]
            self.strict_organization.save()
            response = self.client.post(
                "/api/projects/", {"name": "New"}, HTTP_AUTHORIZATION=f"Bearer {minted_key.value}"
            )
        else:
            response = self.client.get(
                f"/api/environments/{self.strict_team.id}/dashboards/",
                HTTP_AUTHORIZATION=f"Bearer {minted_key.value}",
            )

        self.assertEqual(response.status_code, expected_status, response.content)
        if expected_status == status.HTTP_403_FORBIDDEN:
            self.assertEqual(response.json()["code"], "personal_api_key_two_factor_required")

    @parameterized.expand(
        [
            ("/api/organizations/", "organization:read", "strict_organization"),
            ("/api/projects/", "project:read", "strict_team"),
        ]
    )
    def test_root_list_leaves_out_an_organization_the_key_predates(self, path: str, scope: str, target: str) -> None:
        minted_key = mint_personal_api_key(
            self.user, label="Key", scopes=[scope], teams=AccessibleTeams.all_for(self.user)
        )
        OrganizationMembership.objects.filter(user=self.user, organization=self.strict_organization).update(
            joined_at=minted_key.key.created_at + datetime.timedelta(minutes=1)
        )
        self.client.logout()

        response = self.client.get(path, HTTP_AUTHORIZATION=f"Bearer {minted_key.value}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        listed_ids = {str(item["id"]) for item in response.json()["results"]}
        self.assertNotIn(str(getattr(self, target).id), listed_ids)
        self.assertTrue(listed_ids)

    @parameterized.expand([("a project",), ("the organization",), ("every organization",)])
    def test_personal_api_key_creation_follows_the_target_organization(self, reach: str) -> None:
        response = self.client.post(
            "/api/personal_api_keys/",
            {
                "label": "Key",
                "scopes": ["dashboard:read"],
                "scoped_teams": [self.strict_team.id] if reach == "a project" else [],
                "scoped_organizations": [str(self.strict_organization.id)] if reach == "the organization" else [],
            },
        )

        self._assert_two_factor_setup_required(response)
        self.assertFalse(PersonalAPIKey.objects.filter(user=self.user).exists())

    def test_personal_api_key_creation_for_the_current_organization_is_allowed(self) -> None:
        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "Key", "scopes": ["dashboard:read"], "scoped_teams": [self.team.id], "scoped_organizations": []},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)

    def test_personal_api_key_creation_ignores_a_listed_organization_its_projects_exclude(self) -> None:
        # Each scope list limits the key on its own, so this key reaches only the current organization.
        response = self.client.post(
            "/api/personal_api_keys/",
            {
                "label": "Key",
                "scopes": ["dashboard:read"],
                "scoped_teams": [self.team.id],
                "scoped_organizations": [str(self.organization.id), str(self.strict_organization.id)],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)

    def test_personal_api_key_scope_change_follows_the_target_organization(self) -> None:
        self._mint_key(self.team)
        key = PersonalAPIKey.objects.get(user=self.user)

        response = self.client.patch(f"/api/personal_api_keys/{key.id}/", {"scoped_teams": [self.strict_team.id]})

        self._assert_two_factor_setup_required(response)
        key.refresh_from_db()
        self.assertEqual(key.scoped_teams, [self.team.id])

    def test_personal_api_key_roll_follows_the_target_organization(self) -> None:
        self._mint_key(self.strict_team)
        key = PersonalAPIKey.objects.get(user=self.user)

        response = self.client.post(f"/api/personal_api_keys/{key.id}/roll/")

        self._assert_two_factor_setup_required(response)
        self.assertEqual(PersonalAPIKey.objects.get(user=self.user).secure_value, key.secure_value)

    def test_cli_authorization_follows_the_target_organization(self) -> None:
        user_code = self.client.post("/api/cli-auth/device-code/").json()["user_code"]

        response = self.client.post(
            "/api/cli-auth/authorize/", {"user_code": user_code, "project_id": self.strict_team.id}
        )

        self._assert_two_factor_setup_required(response)
        self.assertFalse(PersonalAPIKey.objects.filter(user=self.user).exists())
