import os
import re
import json
import uuid
import base64
import smtplib
import datetime
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
import time_machine
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import redirect
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone

import jwt
import responses
import redis.exceptions as redis_exceptions
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from loginas import settings as la_settings
from onelogin.saml2.constants import OneLogin_Saml2_Constants
from onelogin.saml2.utils import OneLogin_Saml2_Utils
from parameterized import parameterized
from requests import Response, Timeout
from rest_framework import status
from rest_framework.test import APIClient
from social_core.exceptions import AuthConnectionError, AuthFailed, AuthMissingParameter, AuthTokenError
from social_django.models import Partial, UserSocialAuth
from social_django.utils import load_strategy
from structlog.testing import capture_logs

from posthog.api.authentication import (
    _identity_provider_identity,
    social_auth_refused_during_impersonation,
    social_identity_matches_session,
    social_require_idp_email_verification,
)
from posthog.api.oidc import MultitenantOIDCAuth
from posthog.api.saml_signature_screen import screen_saml_response
from posthog.api.sso import SAML_BROWSER_COOKIE, CustomGoogleOAuth2, MultitenantSAMLAuth
from posthog.api.test.test_code_based_verification import enable_code_sending, workflows_refuses_the_recipient
from posthog.constants import AvailableFeature
from posthog.helpers.impersonation import IMPERSONATION_BLOCKED_METRIC
from posthog.helpers.sso import (
    GITHUB_EMAIL_LOOKUP_ERROR,
    IDP_AUTHENTICATION_TTL_SECONDS,
    IMPERSONATED_SOCIAL_LINK_ERROR,
    UNVERIFIED_SOCIAL_EMAIL_ERROR,
)
from posthog.helpers.two_factor_session import CODE_BASED_VERIFICATION_SSO_SESSION_KEY
from posthog.models import Organization, OrganizationInvite, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.models.identity_provider_email_verification import IdentityProviderEmailVerification
from posthog.models.linked_identity_provider_config import LinkedIdentityProviderConfig
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.user import UserType
from posthog.redis import get_client
from posthog.session.activity import session_public_id
from posthog.tasks.email import login_from_new_device_notification

from products.access_control.backend.models.access_control import AccessControl

from ee.api.test.base import APILicensedTest
from ee.models.license import License

SAML_MOCK_SETTINGS = {
    "SOCIAL_AUTH_SAML_SECURITY_CONFIG": {
        "wantAttributeStatement": False,  # already present in settings
        "allowSingleLabelDomains": True,  # to allow `http://testserver` in tests
    },
    "SITE_URL": "http://localhost:8000",  # http://localhost:8010 is now the default, but fixtures use 8000
}
SAML_MOCK_SETTINGS["SOCIAL_AUTH_SAML_SP_ENTITY_ID"] = SAML_MOCK_SETTINGS["SITE_URL"]

GOOGLE_MOCK_SETTINGS = {
    "SOCIAL_AUTH_GOOGLE_OAUTH2_KEY": "google_key",
    "SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET": "google_secret",
}

GITHUB_MOCK_SETTINGS = {
    "SOCIAL_AUTH_GITHUB_KEY": "github_key",
    "SOCIAL_AUTH_GITHUB_SECRET": "github_secret",
}

CHATGPT_MOCK_SETTINGS = {
    "SOCIAL_AUTH_CHATGPT_KEY": "chatgpt_key",
    "SOCIAL_AUTH_CHATGPT_SECRET": "chatgpt_secret",
}
CHATGPT_ISSUER = "https://auth.openai.com"
CHATGPT_SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)

CURRENT_FOLDER = os.path.dirname(__file__)

SAML_XSLT_MARKER = "example-saml-xslt-stylesheet-ran"
SAML_XSLT_TRANSFORM = (
    '<ds:Transform Algorithm="http://www.w3.org/TR/1999/REC-xslt-19991116">'
    '<xsl:stylesheet version="1.0" xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
    f'<xsl:template match="/"><xsl:message terminate="yes">{SAML_XSLT_MARKER}</xsl:message></xsl:template>'
    "</xsl:stylesheet></ds:Transform>"
)


def _saml_fixture_xml(name: str = "saml_login_response") -> str:
    with open(os.path.join(CURRENT_FOLDER, "fixtures", name), encoding="utf_8") as f:
        return base64.b64decode(f.read()).decode()


def _forged_saml_response(forge: Callable[[str], str]) -> str:
    return base64.b64encode(forge(_saml_fixture_xml()).encode()).decode()


def _with_first_reference_transforms(transforms: str) -> Callable[[str], str]:
    def forge(xml: str) -> str:
        start = xml.index("<ds:Transforms>")
        end = xml.index("</ds:Transforms>") + len("</ds:Transforms>")
        return f"{xml[:start]}<ds:Transforms>{transforms}</ds:Transforms>{xml[end:]}"

    return forge


@contextmanager
def _captured_stderr_fd() -> Iterator[Callable[[], str]]:
    # libxslt writes xsl:message output to file descriptor 2, which sys.stderr capture does not see.
    with tempfile.TemporaryFile() as captured:
        saved = os.dup(2)
        os.dup2(captured.fileno(), 2)
        try:
            yield lambda: (captured.seek(0), captured.read().decode(errors="replace"))[1]
        finally:
            os.dup2(saved, 2)
            os.close(saved)


@pytest.mark.parametrize(
    "code, replay_code, provider_code",
    [
        (" AbC ", "abc", "AbC"),
        ("a\tb\u2003c", "abc", "a\tb\u2003c"),
        ("a-b_.+/c\u200b", "abc", "a-b_.+/c\u200b"),
        ("ＡＢⅢ", "abiii", "ＡＢⅢ"),
        ("Straße", "strasse", "Straße"),
        ("e\u0301x", "éx", "e\u0301x"),
        (" _-+/ ", "_-+/", "_-+/"),
        (" \t ", None, ""),
        (42, None, 42),
        (None, None, None),
    ],
)
def test_oidc_normalizes_authorization_code_for_replay_detection(
    code: str | int | None, replay_code: str | None, provider_code: str | int | None
) -> None:
    backend = MultitenantOIDCAuth(load_strategy())
    backend.data = {} if code is None else {"code": code}

    assert backend._normalized_authorization_code() == replay_code
    assert backend.data.get("code") == provider_code


class TestOIDCAuthentication(APILicensedTest):
    def setUp(self):
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.OIDC, "name": "OIDC"},
            {"key": AvailableFeature.SSO_ENFORCEMENT, "name": "SSO enforcement"},
        ]
        self.organization.save()
        self.domain = OrganizationDomain.objects.create(
            organization=self.organization, domain="example.com", verified_at=timezone.now()
        )
        self.config = IdentityProviderConfig.objects.create(
            organization=self.organization,
            config_scope="oidc",
            domain_scope="all",
            oidc_issuer_url="https://idp.example.com",
            oidc_client_id="example-client",
            oidc_credentials={"client_secret": "example-secret"},
        )
        request = RequestFactory().get("/login/oidc/", {"email": "member@example.com"})
        request.session = self.client.session
        request.session["oidc_config_id"] = str(self.config.id)
        request.session["oidc_email"] = "member@example.com"
        request.session["oidc_organization_id"] = self.organization.id
        self.backend = MultitenantOIDCAuth(load_strategy(request), "https://app.example.com/complete/oidc/")

    @parameterized.expand(
        [
            ("malformed", b"not-json", "provider_json_invalid"),
            ("non_object", b"[]", "provider_json_not_object"),
        ]
    )
    def test_oidc_rejects_invalid_discovery_json(self, _name: str, content: bytes, reason: str) -> None:
        response = Response()
        response.status_code = 200
        response._content = content
        with patch.object(self.backend, "request", return_value=response), capture_logs() as logs:
            with self.assertRaises(AuthFailed):
                self.backend.get_json("https://idp.example.com/.well-known/openid-configuration")
        self.assertEqual([log["reason"] for log in logs if log["event"] == "oidc_validation_failed"], [reason])

    @parameterized.expand([("missing_keys", {}), ("non_list_keys", {"keys": {}}), ("non_object_key", {"keys": [None]})])
    def test_oidc_rejects_invalid_jwks_document(self, _name, document):
        response = Response()
        response.status_code = 200
        response._content = json.dumps(document).encode()
        with (
            patch.object(self.backend, "jwks_uri", return_value="https://idp.example.com/keys"),
            patch.object(self.backend, "request", return_value=response),
        ):
            with self.assertRaises(AuthFailed):
                self.backend.get_remote_jwks_keys()

    def test_oidc_rejects_malformed_id_token_header(self):
        with self.assertRaises(AuthTokenError):
            self.backend.find_valid_key("not-a-jwt")

    @parameterized.expand(
        [
            ("valid", None),
            ("issuer", {"iss": "https://other.example.com"}),
            ("audience", {"aud": "other-client"}),
            ("expired", {"exp": 1}),
            ("nonce", {"nonce": "wrong-nonce"}),
            ("authorized_party", {"azp": "other-client"}),
            ("multiple_audiences", {"aud": ["example-client", "other-client"]}),
        ]
    )
    def test_oidc_validates_signed_id_token(self, _name, overrides):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key())), "kid": "example-key"}
        discovery = {
            "issuer": self.config.oidc_issuer_url,
            "authorization_endpoint": "https://idp.example.com/authorize",
            "token_endpoint": "https://idp.example.com/token",
            "jwks_uri": "https://idp.example.com/keys",
        }
        with patch.object(self.backend, "get_json", return_value=discovery):
            nonce = parse_qs(urlparse(self.backend.auth_url()).query)["nonce"][0]
        claims = {
            "iss": self.config.oidc_issuer_url,
            "aud": "example-client",
            "sub": "example-user",
            "iat": int(timezone.now().timestamp()),
            "exp": int(timezone.now().timestamp()) + 60,
            "nonce": nonce,
            **(overrides or {}),
        }
        token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "example-key"})
        with patch.object(self.backend, "get_jwks_keys", return_value=[public_key]):
            if overrides:
                with self.assertRaises(AuthTokenError):
                    self.backend.validate_and_return_id_token(token, "example-access-token")
            else:
                self.assertEqual(self.backend.validate_and_return_id_token(token, "example-access-token"), claims)
                with self.assertRaises(AuthTokenError):
                    self.backend.validate_and_return_id_token(token, "example-access-token")

    def _complete_oidc_login(
        self,
        email: str,
        *,
        sub: str = "example-user",
        name: str = "Example User",
        email_verified: bool | None = True,
        reauth: bool = False,
        invite_id: str | None = None,
        code: str | None = None,
        callback_delay_seconds: int = 0,
        initiation_parameters: dict[str, str] | None = None,
        issuer_supported: bool = False,
    ) -> HttpResponse:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key())), "kid": "example-key"}
        token_response: dict[str, Any] = {}
        callback_code = code or uuid.uuid4().hex

        def oidc_response(url, method="GET", *args, **kwargs):
            response = Response()
            response.status_code = 200
            data: dict[str, Any]
            if url.endswith("/.well-known/openid-configuration"):
                data = {
                    "issuer": self.config.oidc_issuer_url,
                    "authorization_endpoint": "https://idp.example.com/authorize",
                    "token_endpoint": "https://idp.example.com/token",
                    "userinfo_endpoint": "https://idp.example.com/userinfo",
                    "jwks_uri": "https://idp.example.com/keys",
                    **({"authorization_response_iss_parameter_supported": True} if issuer_supported else {}),
                }
            elif url.endswith("/keys"):
                data = {"keys": [public_key]}
            elif url.endswith("/userinfo"):
                self.assertEqual(method, "GET")
                self.assertEqual(kwargs["headers"], {"Authorization": "Bearer example-access-token"})
                data = {
                    "sub": sub,
                    "email": email,
                    "name": name,
                }
                if email_verified is not None:
                    data["email_verified"] = email_verified
            else:
                self.assertEqual(url, "https://idp.example.com/token")
                self.assertEqual(method, "POST")
                self.assertIn("code_verifier", kwargs["data"])
                self.assertEqual(kwargs["data"]["code"], callback_code.strip())
                data = token_response
            response._content = json.dumps(data).encode()
            return response

        callback_clock = time_machine.travel(timezone.now(), tick=False) if callback_delay_seconds else nullcontext()
        with patch.object(MultitenantOIDCAuth, "request", side_effect=oidc_response), callback_clock as clock:
            response = self.client.get(
                "/login/oidc/",
                {
                    **(initiation_parameters if initiation_parameters is not None else {"email": email}),
                    **({"reauth": "true"} if reauth else {}),
                    **({"invite_id": invite_id} if invite_id else {}),
                },
            )
            self.assertEqual(response.status_code, 302)
            if clock is not None:
                clock.shift(datetime.timedelta(seconds=callback_delay_seconds))
            params = parse_qs(urlparse(response["Location"]).query)
            if initiation_parameters is not None:
                self.assertEqual(params.get("client_id"), ["example-client"])
                if "login_hint" in initiation_parameters:
                    self.assertEqual(params.get("login_hint"), [initiation_parameters["login_hint"]])
            claims = {
                "iss": self.config.oidc_issuer_url,
                "aud": "example-client",
                "sub": sub,
                "name": name,
                "iat": int(timezone.now().timestamp()),
                "exp": int(timezone.now().timestamp()) + 60,
                "nonce": params["nonce"][0],
            }
            token_response.update(
                {
                    "access_token": "example-access-token",
                    "refresh_token": "example-refresh-token",
                    "token_type": "Bearer",
                    "id_token": jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "example-key"}),
                }
            )
            callback = {"state": params["state"][0], "code": callback_code}
            if issuer_supported:
                callback["iss"] = self.config.oidc_issuer_url
            return self.client.get("/complete/oidc/", callback)

    @parameterized.expand(
        [
            ("verified", True),
            ("unverified", False),
            ("missing", None),
            ("response_issuer", True, False, None, True),
            ("issuer_initiated", True, True),
            ("issuer_initiated_with_response_issuer", True, True, None, True),
            ("issuer_initiated_with_hint", True, True, "employee+alias"),
        ]
    )
    def test_oidc_login_completes_without_storing_tokens(
        self,
        _name: str,
        email_verified: bool | None,
        issuer_initiated: bool = False,
        login_hint: str | None = None,
        issuer_supported: bool = False,
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()

        initiation_parameters = None
        if issuer_initiated:
            self.config.oidc_issuer_url = "https://idp.example.com/oauth2/default/"
            self.config.save(update_fields=["oidc_issuer_url"])
            initiation_parameters = {"iss": self.config.oidc_issuer_url.rstrip("/")}
            if login_hint is not None:
                initiation_parameters["login_hint"] = login_hint
        response = self._complete_oidc_login(
            "member@example.com",
            email_verified=email_verified,
            initiation_parameters=initiation_parameters,
            issuer_supported=issuer_supported,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        self.assertEqual(response.cookies["ph_last_login_method"].value, "oidc")
        social_auth = UserSocialAuth.objects.get(user=self.user, provider="oidc")
        self.assertEqual(social_auth.uid, f"{self.config.oidc_issuer_url.rstrip('/')}:example-user")
        self.assertEqual(social_auth.extra_data, {})

    @parameterized.expand(
        [
            ("unknown", {"iss": "https://unknown.example.com"}),
            ("repeated", {"iss": ["https://idp.example.com", "https://idp.example.com"]}),
            ("repeated_hint", {"iss": "https://idp.example.com", "login_hint": ["first", "second"]}),
            ("control_in_hint", {"iss": "https://idp.example.com", "login_hint": "employee\n"}),
        ]
    )
    def test_oidc_issuer_initiation_rejects_invalid_parameters(
        self, _name: str, parameters: dict[str, str | list[str]]
    ) -> None:
        with patch.object(MultitenantOIDCAuth, "request", side_effect=AssertionError("Unexpected request to an IdP")):
            response = self.client.get("/login/oidc/", {**parameters, "email": "member@example.com"})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response["Location"]).path, "/login")
        self.assertEqual(parse_qs(urlparse(response["Location"]).query)["error_code"], ["improperly_configured_sso"])

    @parameterized.expand([("shared", 1, True), ("over_budget", 20, False)])
    def test_oidc_shared_issuer_returns_to_email_sign_in(self, _name: str, count: int, entitled: bool) -> None:
        other_organization = Organization.objects.create(
            name="Other organization",
            available_product_features=self.organization.available_product_features,
        )
        if not entitled:
            Organization.objects.filter(pk=other_organization.pk).update(available_product_features=[])
        OrganizationDomain.objects.create(
            organization=other_organization, domain="other.example", verified_at=timezone.now()
        )
        IdentityProviderConfig.objects.bulk_create(
            [
                IdentityProviderConfig(
                    organization=other_organization,
                    config_scope="oidc",
                    domain_scope="all",
                    oidc_issuer_url=self.config.oidc_issuer_url.rstrip("/") + "/",
                    oidc_client_id=f"other-client-{index}",
                    oidc_credentials={"client_secret": "other-secret"},
                )
                for index in range(count)
            ]
        )

        with patch.object(MultitenantOIDCAuth, "request", side_effect=AssertionError("Unexpected request to an IdP")):
            response = self.client.get("/login/oidc/", {"iss": self.config.oidc_issuer_url})

        self.assertRedirects(response, "/login", fetch_redirect_response=False)

    def test_oidc_issuer_initiation_rejects_email_outside_verified_domains(self) -> None:
        self.user.email = "member@other.example"
        self.user.save()
        self.client.logout()

        response = self._complete_oidc_login(
            self.user.email, initiation_parameters={"iss": self.config.oidc_issuer_url}
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response["Location"]).path, "/login")
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand(
        [
            ("identical_legacy", False, str),
            ("trailing_space_legacy", False, lambda code: f"{code} "),
            ("case_legacy", False, str.upper),
            ("whitespace_punctuation_and_unicode_legacy", False, lambda code: code.replace("Ab-C_", "Ａb\tC.")),
            ("case_with_issuer", True, str.upper),
        ]
    )
    def test_a_replayed_authorization_code_is_rejected(
        self, _name: str, issuer_supported: bool, replay_code: Callable[[str], str]
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()

        code = f"Ab-C_{uuid.uuid4().hex}"
        first = self._complete_oidc_login("member@example.com", code=code, issuer_supported=issuer_supported)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

        self.client = APIClient()
        replayed = self._complete_oidc_login(
            "member@example.com", code=replay_code(code), issuer_supported=issuer_supported
        )
        self.assertEqual(replayed.status_code, 302)
        query = parse_qs(urlparse(replayed["Location"]).query)
        self.assertEqual(query["error_code"], ["social_login_failure"])
        self.assertIn("already been used", query["error_detail"][0])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_oidc_login_rejects_a_redirect_older_than_the_timeout(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()

        response = self._complete_oidc_login("member@example.com", callback_delay_seconds=30 * 60 + 1)

        self.assertEqual(response.status_code, 302)
        self.assertIn("social_login_failure", response["Location"])
        self.assertIn("took+too+long", response["Location"])
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user).exists())

    def test_oidc_login_accepts_a_redirect_inside_the_timeout(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()

        response = self._complete_oidc_login("member@example.com", callback_delay_seconds=30 * 60 - 1)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @parameterized.expand([("first_callback", False), ("restart", True)])
    @pytest.mark.disable_mock_code_based_verifier
    def test_first_login_with_oidc_requires_the_code_emailed_to_the_asserted_address(
        self, _name: str, restart: bool
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login("member@example.com")

            self.assertEqual(response.status_code, 302)
            location = urlparse(response["Location"])
            self.assertEqual(location.path, "/login")
            query = parse_qs(location.query)
            self.assertEqual(query["code_verification_pending"], ["1"])
            self.assertEqual(query["email"], ["member@example.com"])
            self.assertNotIn("_auth_user_id", self.client.session)
            # The identity is linked only once the code is accepted.
            self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider="oidc").exists())

            partial = Partial.objects.get(token=self.client.session["partial_pipeline_token"])
            self.assertFalse({"access_token", "id_token", "refresh_token"} & partial.data["kwargs"]["response"].keys())

            code = mock_send.call_args[0][1]
            if restart:
                self.client = APIClient()
                response = self._complete_oidc_login("member@example.com")
                self.assertIn("code_verification_pending=1", response["Location"])
                self.assertEqual(mock_send.call_count, 1)
            response = self.client.post("/api/login/code-based-verification/", {"code": code, "email": ""})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        # The session must stay on the provider's backend, or the SSO-only exemptions stop applying.
        self.assertEqual(self.client.session["_auth_user_backend"], "posthog.api.oidc.MultitenantOIDCAuth")
        login_activity = ActivityLog.objects.filter(
            organization_id=self.organization.id, user=self.user, scope="User", activity="logged_in"
        ).latest("created_at")
        assert login_activity.detail is not None
        self.assertEqual(login_activity.detail["context"]["identity_provider_config_id"], str(self.config.id))
        self.assertEqual(login_activity.detail["context"]["issuer_url"], self.config.oidc_issuer_url)
        self.assertTrue(
            IdentityProviderEmailVerification.objects.filter(
                user=self.user,
                provider="oidc",
                issuer=self.config.oidc_issuer_url,
                subject="example-user",
                email="member@example.com",
            ).exists()
        )
        self.assertEqual(
            UserSocialAuth.objects.get(user=self.user, provider="oidc").uid,
            f"{self.config.oidc_issuer_url}:example-user",
        )

        self.client.logout()
        with enable_code_sending() as mock_send:
            self._complete_oidc_login("member@example.com")
            self.assertFalse(mock_send.called)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @pytest.mark.disable_mock_code_based_verifier
    def test_a_second_identity_at_the_same_issuer_needs_its_own_code(self) -> None:
        # Proving the mailbox for one identity must not enroll every identity at that provider, or a
        # second account asserting the same address would skip the check.
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        IdentityProviderEmailVerification.objects.create(
            user=self.user,
            provider="oidc",
            issuer=self.config.oidc_issuer_url,
            subject="example-user",
            email="member@example.com",
            target_email=self.user.email.strip().lower(),
        )

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login("member@example.com", sub="another-identity")

        self.assertIn("code_verification_pending=1", response["Location"])
        self.assertTrue(mock_send.called)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider="oidc").exists())

    @pytest.mark.disable_mock_code_based_verifier
    def test_the_proof_is_scoped_to_the_issuer(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        IdentityProviderEmailVerification.objects.create(
            user=self.user,
            provider="oidc",
            issuer="https://other-idp.example.com",
            subject="example-user",
            email="member@example.com",
            target_email=self.user.email.strip().lower(),
        )

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login("member@example.com")

        self.assertIn("code_verification_pending=1", response["Location"])
        self.assertTrue(mock_send.called)
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand(
        [("asserted_address", True, False), ("account_mailbox", False, False), ("mailbox_case", False, True)]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_a_changed_address_needs_a_new_code(self, _name: str, asserted_address: bool, mailbox_case: bool) -> None:
        self.user.email = "Member@example.com" if mailbox_case else "member@example.com"
        self.user.save()
        self.client.logout()
        IdentityProviderEmailVerification.objects.create(
            user=self.user,
            provider="oidc",
            issuer=self.config.oidc_issuer_url,
            subject="example-user",
            email="previously-asserted@example.com" if asserted_address else self.user.email,
            target_email=self.user.email
            if asserted_address
            else ("member@example.com" if mailbox_case else "previous-account@example.com"),
        )

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login("member@example.com")

        self.assertIn("code_verification_pending=1", response["Location"])
        self.assertEqual(mock_send.call_args.kwargs["to_email"], self.user.email)
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand([("lowercase", "owner@example.net"), ("legacy_mixed_case", "Owner@Example.NET")])
    @pytest.mark.disable_mock_code_based_verifier
    def test_a_linked_identity_requires_the_account_mailbox_when_its_assertion_differs(
        self, _name: str, mailbox: str
    ) -> None:
        UserSocialAuth.objects.create(
            user=self.user, provider="oidc", uid=f"{self.config.oidc_issuer_url}:example-user"
        )
        self.user.email = mailbox
        self.user.is_email_verified = False
        self.user.save()
        self.client.logout()

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login("member@example.com")
            self.assertEqual(mock_send.call_args.kwargs["to_email"], mailbox)
            self.assertIn(urlencode({"email": mailbox}), response["Location"])
            code = mock_send.call_args[0][1]
            response = self.client.post("/api/login/code-based-verification/", {"code": code})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        self.assertEqual(
            IdentityProviderEmailVerification.objects.get(user=self.user, provider="oidc").email,
            "member@example.com",
        )
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_email_verified)
        self.assertEqual(IdentityProviderEmailVerification.objects.get(user=self.user).target_email, mailbox)

    @pytest.mark.disable_mock_code_based_verifier
    def test_a_gated_login_leaves_the_account_alone_until_the_code_is_accepted(self) -> None:
        self.user.email = "member@example.com"
        self.user.is_email_verified = None
        self.user.save()
        self.assertTrue(self.user.has_usable_password())
        self.client.logout()

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login("member@example.com", sub="new-identity")

            self.assertIn("code_verification_pending=1", response["Location"])
            self.user.refresh_from_db()
            self.assertTrue(self.user.has_usable_password())
            self.assertIsNone(self.user.is_email_verified)
            self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider="oidc").exists())

            code = mock_send.call_args[0][1]
            response = self.client.post("/api/login/code-based-verification/", {"code": code})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())
        self.assertTrue(self.user.is_email_verified)

    @pytest.mark.disable_mock_code_based_verifier
    def test_login_stops_when_the_asserted_address_refuses_mail(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()

        with workflows_refuses_the_recipient():
            response = self._complete_oidc_login("member@example.com")

        self.assertEqual(response.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider="oidc").exists())
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=self.user).exists())

    @pytest.mark.disable_mock_code_based_verifier
    def test_password_login_discards_an_abandoned_idp_challenge(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        password_user = User.objects.create_user(
            email="password@example.net", first_name="Member", password="example-password", is_email_verified=True
        )

        with enable_code_sending() as sent:
            self._complete_oidc_login("member@example.com")
            self.assertIn(CODE_BASED_VERIFICATION_SSO_SESSION_KEY, self.client.session)
            response = self.client.post("/api/login/", {"email": password_user.email, "password": "example-password"})
            self.assertEqual(response.status_code, 401)
            self.assertNotIn(CODE_BASED_VERIFICATION_SSO_SESSION_KEY, self.client.session)
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session["_auth_user_id"], str(password_user.pk))
        self.assertEqual(self.client.session["_auth_user_backend"], "django.contrib.auth.backends.ModelBackend")
        self.assertFalse(UserSocialAuth.objects.filter(user=password_user).exists())
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=password_user).exists())

    @parameterized.expand(
        [
            ("accepted", None),
            ("zero_accepted", 0),
            ("connection_lost", smtplib.SMTPServerDisconnected("example relay disconnected")),
            ("authentication_failed", smtplib.SMTPAuthenticationError(535, b"example credentials rejected")),
        ]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_login_delivers_a_code_over_smtp_despite_password_exemptions(
        self, _name: str, failure: int | Exception | None
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with (
            override_settings(
                EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", POSTHOG_HOST="http://localhost"
            ),
            override_settings(EMAIL_HOST="localhost"),
            patch("posthog.helpers.two_factor_session.is_dev_mode", return_value=True),
            patch("posthog.helpers.two_factor_session.is_email_code_exempt", return_value=True),
            patch("posthog.email.is_http_email_service_available", return_value=False),
            time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock,
        ):
            if failure is not None:
                with patch(
                    "django.core.mail.backends.locmem.EmailBackend.send_messages",
                    **({"side_effect": failure} if isinstance(failure, Exception) else {"return_value": failure}),
                ):
                    response = self._complete_oidc_login("member@example.com")
                self.assertEqual(
                    parse_qs(urlparse(response["Location"]).query)["error_code"], ["sso_verification_email_failed"]
                )
                self.assertNotIn("code_based_verification_pending_user_id", self.client.session)
                self.assertEqual(len(mail.outbox), 0)
                clock.shift(datetime.timedelta(seconds=61))
                self.client = APIClient()
            response = self._complete_oidc_login("member@example.com")
            self.assertIn("code_verification_pending=1", response["Location"])
            self.assertNotIn("_auth_user_id", self.client.session)
            self.assertEqual(mail.outbox[-1].to, ["member@example.com"])
            self.assertIn("Your PostHog login code", mail.outbox[-1].subject)
            message = mail.outbox[-1]
            assert isinstance(message, mail.EmailMultiAlternatives)
            html_body = message.alternatives[0][0]
            assert isinstance(html_body, str)
            code = re.search(r">(\d{6})</p>", html_body)
            assert code is not None
            response = self.client.post("/api/login/code-based-verification/", {"code": code.group(1), "email": ""})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @pytest.mark.disable_mock_code_based_verifier
    def test_linked_idp_session_can_reauthenticate_without_a_mailbox_proof_row(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        UserSocialAuth.objects.create(
            user=self.user, provider="oidc", uid=f"{self.config.oidc_issuer_url}:example-user"
        )
        self.client.force_login(self.user, backend="posthog.api.oidc.MultitenantOIDCAuth")
        response = self._complete_oidc_login("member@example.com", reauth=True)
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("error_code", response["Location"])
        self.assertNotIn(CODE_BASED_VERIFICATION_SSO_SESSION_KEY, self.client.session)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=self.user).exists())
        login_activity = ActivityLog.objects.get(
            organization_id=self.organization.id,
            user=self.user,
            scope="User",
            activity="logged_in",
            detail__context__reauth=True,
        )
        assert login_activity.detail is not None
        self.assertEqual(login_activity.detail["context"]["identity_provider_config_id"], str(self.config.id))
        self.assertEqual(login_activity.detail["context"]["issuer_url"], self.config.oidc_issuer_url)

    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_email_timeout_does_not_queue_an_unusable_code(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        queued: list[dict[str, Any]] = []
        delivered_codes: list[str] = []
        failing = True

        def send_email(url: str, **kwargs: Any) -> Response:
            if failing:
                raise Timeout("example email API timeout")
            delivered_codes.append(kwargs["json"]["message_data"]["code"])
            response = Response()
            response.status_code = 202
            response._content = b'{"message_id":"example-message"}'
            return response

        with (
            override_settings(POSTHOG_TRANSACTIONAL_EMAIL_API_KEY="phs_example", POSTHOG_HOST="https://example.com"),
            override_settings(EMAIL_HOST="localhost"),
            patch.dict("posthog.email.WORKFLOWS_TEMPLATE_ID_MAP", {"code_based_verification": "example-template"}),
            patch("posthog.email.requests.post", side_effect=send_email),
            patch("posthog.email._send_email.apply_async", side_effect=lambda **kwargs: queued.append(kwargs)),
            time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock,
        ):
            response = self._complete_oidc_login(self.user.email)
            self.assertIn("sso_verification_email_failed", response["Location"])
            self.assertEqual(queued, [])
            self.assertNotIn("code_based_verification_pending_user_id", self.client.session)
            failing = False
            clock.shift(datetime.timedelta(seconds=61))
            self.client = APIClient()
            response = self._complete_oidc_login(self.user.email)
            self.assertIn("code_verification_pending=1", response["Location"])
            response = self.client.post("/api/login/code-based-verification/", {"code": delivered_codes[-1]})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @pytest.mark.disable_mock_code_based_verifier
    def test_oidc_partial_cannot_use_a_different_issuers_mailbox_proof(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with enable_code_sending():
            self._complete_oidc_login(self.user.email)
            self.config.oidc_issuer_url = "https://other-idp.example.com"
            self.config.save(update_fields=["oidc_issuer_url"])
            IdentityProviderEmailVerification.objects.create(
                user=self.user,
                provider="oidc",
                issuer=self.config.oidc_issuer_url,
                subject="example-user",
                email=self.user.email,
                target_email=self.user.email,
            )
            response = self.client.get("/complete/oidc/")
        self.assertIn("oauth_state_invalid", response["Location"])
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user).exists())

    @parameterized.expand(
        [
            ("user", "user_id", -1),
            ("email", "email", "other@example.com"),
            ("target", "target_email", "other@example.com"),
            ("issuance", "issued_at", 1),
        ]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_code_rejects_mismatched_pending_state(self, _name: str, field: str, value: Any) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with enable_code_sending() as sent:
            self._complete_oidc_login("member@example.com")
            session = self.client.session
            session[CODE_BASED_VERIFICATION_SSO_SESSION_KEY][field] = value
            session.save()
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user).exists())
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=self.user).exists())

    @parameterized.expand(
        [("current_frontend", False, False), ("legacy_frontend", True, False), ("password_login", True, True)]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_signup_confirms_the_mailbox_before_starting_a_session(
        self, _name: str, legacy_frontend: bool, password_login: bool
    ) -> None:
        self.client.logout()
        with (
            override_settings(DEBUG=True),
            override_settings(EMAIL_HOST="localhost"),
            enable_code_sending() as sent,
        ):
            response = self._complete_oidc_login("signup@example.com", sub="signup-user")
            self.assertEqual(urlparse(response["Location"]).path, "/organization/confirm-creation")
            partial = Partial.objects.get(token=self.client.session["partial_pipeline_token"])
            self.assertFalse({"access_token", "id_token", "refresh_token"} & partial.data["kwargs"]["response"].keys())
            response = self.client.post("/api/social_signup/", {"organization_name": "Example", "first_name": "Member"})
            self.assertEqual(response.status_code, 201, response.content)
            user = User.objects.get(email="signup@example.com")
            self.assertFalse(user.is_email_verified)
            self.assertNotIn("_auth_user_id", self.client.session)
            continue_url = response.json()["continue_url"]
            if password_login:
                self.user.is_email_verified = True
                self.user.save(update_fields=["is_email_verified"])
                response = self.client.post(
                    "/api/login/", {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD}
                )
                self.assertEqual(response.status_code, 401, response.content)
                self.assertRedirects(self.client.get("/"), "/login", fetch_redirect_response=False)
                response = self.client.post(
                    "/api/login/code-based-verification/", {"code": sent.call_args.args[1], "email": ""}
                )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
                self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=user).exists())
                return
            if legacy_frontend:
                response = self.client.get("/")
                self.assertRedirects(response, continue_url, fetch_redirect_response=False)
            response = self.client.get(continue_url)
            self.assertIn("code_verification_pending=1", response["Location"])
            self.assertEqual(self.client.get(response["Location"]).status_code, 200)
            response = self.client.post(
                "/api/login/code-based-verification/", {"code": sent.call_args.args[1], "email": ""}
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        user.refresh_from_db()
        self.assertTrue(user.is_email_verified)

    @parameterized.expand([("resend", False), ("fresh_partial", True)])
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2026-01-10T12:00:00Z", tick=False)
    def test_paused_idp_callbacks_reuse_the_code_and_share_the_resend_cooldown(
        self, _name: str, fresh_partial: bool
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with enable_code_sending() as sent, time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock:
            self._complete_oidc_login(self.user.email)
            code = sent.call_args.args[1]
            issued_at = self.client.session["code_based_verification_issued_at"]
            if fresh_partial:
                self.client = APIClient()
                continuation = self._complete_oidc_login(self.user.email)
                self.assertIn("code_verification_pending=1", continuation["Location"])
                self.assertEqual(self.client.session["code_based_verification_issued_at"], issued_at)
                self.assertEqual(sent.call_count, 1)
            wrong = "000000" if code != "000000" else "111111"
            for _ in range(2):
                self.assertEqual(
                    self.client.post("/api/login/code-based-verification/", {"code": wrong}).status_code, 400
                )
            for _ in range(3):
                response = self.client.get("/complete/oidc/")
                self.assertIn("code_verification_pending=1", response["Location"])
            self.assertEqual(sent.call_count, 1)
            self.assertEqual(self.client.session["code_based_verification_issued_at"], issued_at)
            self.assertEqual(self.client.post("/api/login/code-based-verification/resend/").status_code, 400)
            self.assertEqual(sent.call_count, 1)
            clock.shift(datetime.timedelta(seconds=61))
            if fresh_partial:
                self.client = APIClient()
                continuation = self._complete_oidc_login(self.user.email)
                self.assertIn("code_verification_pending=1", continuation["Location"])
            else:
                self.assertEqual(self.client.post("/api/login/code-based-verification/resend/").status_code, 200)
            self.assertEqual(sent.call_count, 1 if fresh_partial else 2)
            code = sent.call_args.args[1]
            wrong = "000000" if code != "000000" else "111111"
            for _ in range(3):
                self.assertEqual(
                    self.client.post("/api/login/code-based-verification/", {"code": wrong}).status_code, 400
                )
            response = self.client.post("/api/login/code-based-verification/", {"code": code})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "too_many_attempts")
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand(
        [(f"{kind}_{attempts}", kind == "idp", attempts) for kind in ("idp", "password") for attempts in (5, 6)]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_an_unproven_identity_cannot_spend_another_logins_code_budget(
        self, _name: str, idp: bool, attempts: int
    ) -> None:
        self.user.email = "member@example.com"
        self.user.is_email_verified = True
        self.user.set_password("example-password")
        self.user.save()
        self.client.logout()
        with enable_code_sending() as sent, time_machine.travel("2026-01-10T12:00:00Z", tick=False):
            if idp:
                self._complete_oidc_login(self.user.email, sub="owner-identity")
            else:
                response = self.client.post("/api/login/", {"email": self.user.email, "password": "example-password"})
                self.assertEqual(response.status_code, 401, response.content)
            owner_code = sent.call_args.args[1]
            owner_client = self.client
            try:
                self.client = APIClient()
                continuation = self._complete_oidc_login(self.user.email, sub="unproven-identity")
                self.assertIn("code_verification_pending=1", continuation["Location"])
                self.assertEqual(sent.call_count, 2)
                bad_code = "000000" if sent.call_args.args[1] != "000000" else "111111"
                for _ in range(attempts):
                    self.client.post("/api/login/code-based-verification/", {"code": bad_code})
            finally:
                self.client = owner_client
            response = self.client.post("/api/login/code-based-verification/", {"code": owner_code})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @parameterized.expand(
        [
            ("mailbox", "email", False),
            ("password", "password", False),
            ("login", "last_login", False),
            ("assertion", "asserted_email", False),
            ("same_session_mailbox", "email", True),
            ("same_session_password", "password", True),
            ("same_session_login", "last_login", True),
        ]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_restarted_idp_login_does_not_reuse_a_code_after_context_changes(
        self, _name: str, field: str, same_session: bool
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        UserSocialAuth.objects.create(
            user=self.user, provider="oidc", uid=f"{self.config.oidc_issuer_url}:example-user"
        )
        self.client.logout()
        with enable_code_sending() as sent, time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock:
            self._complete_oidc_login("member@example.com")
            asserted_email = "member@example.com"
            if field == "asserted_email":
                asserted_email = "other@example.com"
            elif field == "email":
                self.user.email = "changed@example.net"
            elif field == "password":
                self.user.set_password("changed-example-password")
            else:
                self.user.last_login = timezone.now()
            if field != "asserted_email":
                self.user.save(update_fields=[field])
            response: HttpResponse
            if same_session:
                response = self.client.get("/complete/oidc/")
            else:
                self.client = APIClient()
                response = self._complete_oidc_login(asserted_email)
            self.assertEqual(
                parse_qs(urlparse(response["Location"]).query)["error_code"], ["sso_verification_email_failed"]
            )
            self.assertNotIn("code_based_verification_pending_user_id", self.client.session)
            self.assertEqual(sent.call_count, 1)
            clock.shift(datetime.timedelta(seconds=61))
            if same_session:
                response = self.client.get("/complete/oidc/")
            else:
                self.client = APIClient()
                response = self._complete_oidc_login(asserted_email)
            self.assertIn("code_verification_pending=1", response["Location"])
            self.assertEqual(sent.call_args.kwargs["to_email"], self.user.email)
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @parameterized.expand([("new_challenges", 0, False), ("resend_contention", 4, False), ("legacy_linked", 0, True)])
    @pytest.mark.disable_mock_code_based_verifier
    def test_the_account_identity_ceiling_preserves_existing_challenges(
        self, _name: str, resend_rounds: int, linked_owner: bool
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        if linked_owner:
            UserSocialAuth.objects.create(
                user=self.user, provider="oidc", uid=f"{self.config.oidc_issuer_url}:owner-identity"
            )
        with enable_code_sending() as sent, time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock:
            if not linked_owner:
                self._complete_oidc_login(self.user.email, sub="owner-identity")
            owner_client = self.client
            other_clients = {}
            try:
                subjects = ["repeated-identity"] * 2 + ["second-identity", "third-identity", "fourth-identity"]
                if linked_owner:
                    subjects.append("fifth-identity")
                for subject in subjects:
                    clock.shift(datetime.timedelta(seconds=61))
                    self.client = APIClient()
                    response = self._complete_oidc_login(self.user.email, sub=subject)
                    self.assertIn("code_verification_pending=1", response["Location"])
                    other_clients[subject] = self.client
                for _ in range(resend_rounds):
                    clock.shift(datetime.timedelta(seconds=61))
                    for client in other_clients.values():
                        client.post("/api/login/code-based-verification/resend/")
                count = sent.call_count
                self.client = APIClient()
                response = self._complete_oidc_login(self.user.email, sub="over-budget-identity")
                self.assertNotIn("code_verification_pending=1", response["Location"])
                self.assertEqual(sent.call_count, count)
            finally:
                self.client = owner_client
            if linked_owner:
                response = self._complete_oidc_login(self.user.email, sub="owner-identity")
                self.assertIn("code_verification_pending=1", response["Location"])
                clock.shift(datetime.timedelta(seconds=61))
            response = self.client.post("/api/login/code-based-verification/resend/")
            self.assertEqual(response.status_code, 200, response.content)
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @pytest.mark.disable_mock_code_based_verifier
    def test_an_unlinked_subject_cannot_renew_its_budget_by_targeting_another_account(self) -> None:
        self.user.email = "first@example.com"
        self.user.save()
        other = User.objects.create_and_join(
            organization=self.organization, email="second@example.com", first_name="Second", password=None
        )
        self.client.logout()
        with enable_code_sending() as sent, time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock:
            self._complete_oidc_login(self.user.email, sub="moving-subject")
            wrong = "000000" if sent.call_args.args[1] != "000000" else "111111"
            for _ in range(5):
                self.assertEqual(
                    self.client.post("/api/login/code-based-verification/", {"code": wrong}).status_code, 400
                )
            self.client = APIClient()
            clock.shift(datetime.timedelta(seconds=61))
            response = self._complete_oidc_login(other.email, sub="moving-subject")
            self.assertNotIn("code_verification_pending=1", response["Location"])
            self.assertEqual(sent.call_count, 1)
            clock.shift(datetime.timedelta(seconds=IDP_AUTHENTICATION_TTL_SECONDS))
            self.client = APIClient()
            response = self._complete_oidc_login(other.email, sub="moving-subject")
            self.assertIn("code_verification_pending=1", response["Location"])
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=other).exists())

    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_verification_leaves_the_new_device_alert_to_the_queued_worker(self) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with (
            enable_code_sending() as sent,
            patch("posthog.api.authentication.login_from_new_device_notification.delay") as queued,
        ):
            self._complete_oidc_login(self.user.email)
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
        self.assertEqual(response.status_code, 200, response.content)
        with (
            override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"),
            override_settings(EMAIL_HOST="localhost"),
        ):
            login_from_new_device_notification(*queued.call_args.args)
        self.assertTrue(any(message.subject == "A new device logged into your account" for message in mail.outbox))

    @parameterized.expand([("google", "google-oauth2"), ("github_connect", "github")])
    @pytest.mark.disable_mock_code_based_verifier
    def test_starting_another_login_discards_an_unproven_idp_signup(self, _name: str, backend: str) -> None:
        self.client.logout()
        with override_settings(DEBUG=True):
            response = self._complete_oidc_login("signup@example.com", sub="signup-user")
            self.assertEqual(urlparse(response["Location"]).path, "/organization/confirm-creation")
            if backend == "google-oauth2":
                with (
                    self.settings(**GOOGLE_MOCK_SETTINGS),
                    patch("social_core.backends.base.BaseAuth.request") as provider,
                ):
                    self.client.get("/login/google-oauth2/?invite_id=00000000-0000-0000-0000-000000000000")
                    state = self.client.session["google-oauth2_state"]
                    provider.return_value.json.return_value = {
                        "access_token": "example-token",
                        "email": "other@example.net",
                        "sub": "example-google-subject",
                        "email_verified": True,
                    }
                    response = self.client.get(f"/complete/google-oauth2/?code=example-code&state={state}")
            else:
                with self.settings(**GITHUB_MOCK_SETTINGS), responses.RequestsMock() as provider:
                    provider.add(
                        responses.POST,
                        "https://github.com/login/oauth/access_token",
                        json={"access_token": "example-token"},
                    )
                    provider.add(
                        responses.GET,
                        "https://api.github.com/user",
                        json={
                            "id": 4242,
                            "login": "example-member",
                            "name": "Example Member",
                            "email": "other@example.net",
                        },
                    )
                    provider.add(
                        responses.GET,
                        "https://api.github.com/user/emails",
                        json=[{"email": "other@example.net", "primary": True, "verified": True}],
                    )
                    self.client.get(
                        "/login/github/?connect_from=posthog_code&invite_id=00000000-0000-0000-0000-000000000000"
                    )
                    state = self.client.session["github_state"]
                    response = self.client.get(f"/complete/github/?code=example-code&state={state}")
            self.assertIn("invalid_invite", response["Location"])
            response = self.client.post("/api/social_signup/", {"organization_name": "Example", "first_name": "Member"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(User.objects.filter(email="signup@example.com").exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand([("existing_account", True), ("organization_signup", False)])
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2026-01-10T12:00:00Z", tick=False)
    def test_oidc_cannot_resume_another_browsers_partial(self, _name: str, existing: bool) -> None:
        email = "member@example.com" if existing else "new@example.com"
        if existing:
            self.user.email = email
            self.user.save()
        self.client.logout()
        with (
            override_settings(DEBUG=True),
            enable_code_sending() as sent,
            time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock,
        ):
            self._complete_oidc_login(email)
            original_token = self.client.session["partial_pipeline_token"]
            original_client = self.client
            try:
                self.client = APIClient()
                self._complete_oidc_login(email, sub="other-user")
                foreign_token = self.client.session["partial_pipeline_token"]
            finally:
                self.client = original_client
            clock.shift(datetime.timedelta(seconds=61))
            sent_count = sent.call_count
            response = self.client.get("/complete/oidc/", {"partial_token": foreign_token})
            self.assertEqual(sent.call_count, sent_count)
        self.assertIn("oauth_state_invalid", response["Location"])
        self.assertEqual(self.client.session["partial_pipeline_token"], original_token)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(
            UserSocialAuth.objects.filter(provider="oidc", uid=f"{self.config.oidc_issuer_url}:other-user").exists()
        )

    @parameterized.expand([("callback", "callback"), ("resend", "resend"), ("verify", "verify")])
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2026-01-10T12:00:00Z", tick=False)
    def test_idp_authentication_deadline_cannot_be_renewed_by_a_code(self, _name: str, action: str) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with enable_code_sending() as sent, time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock:
            self._complete_oidc_login(self.user.email)
            clock.shift(datetime.timedelta(seconds=IDP_AUTHENTICATION_TTL_SECONDS - 60))
            response = self.client.get("/complete/oidc/")
            self.assertIn("code_verification_pending=1", response["Location"])
            response = self.client.post("/api/login/code-based-verification/resend/")
            self.assertEqual(response.status_code, 200)
            code = sent.call_args.args[1]
            clock.shift(datetime.timedelta(seconds=61))
            if action == "callback":
                response = self.client.get("/complete/oidc/")
                self.assertIn("oauth_state_invalid", response["Location"])
            elif action == "resend":
                response = self.client.post("/api/login/code-based-verification/resend/")
                self.assertEqual(response.status_code, 400)
            else:
                response = self.client.post("/api/login/code-based-verification/", {"code": code})
                self.assertEqual(response.status_code, 400)
            self.assertEqual(sent.call_count, 2)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider="oidc").exists())
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=self.user).exists())

    @parameterized.expand([("expired", False), ("legacy_partial", True)])
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2026-01-10T12:00:00Z", tick=False)
    def test_expired_idp_signup_requires_fresh_authentication(self, _name: str, legacy: bool) -> None:
        self.client.logout()
        with (
            override_settings(DEBUG=True),
            override_settings(EMAIL_HOST="localhost"),
            time_machine.travel("2026-01-10T12:00:00Z", tick=False) as clock,
        ):
            self._complete_oidc_login("new@example.com")
            if legacy:
                partial = Partial.objects.get(token=self.client.session["partial_pipeline_token"])
                partial.data["kwargs"].pop("idp_authenticated_at", None)
                partial.save(update_fields=["data"])
            else:
                clock.shift(datetime.timedelta(seconds=IDP_AUTHENTICATION_TTL_SECONDS + 1))
            response = self.client.post("/api/social_signup/", {"organization_name": "Example", "first_name": "Member"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(email="new@example.com").exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand([("query", True), ("body", False)])
    @pytest.mark.disable_mock_code_based_verifier
    def test_code_verification_resumes_its_bound_partial_despite_request_parameters(
        self, _name: str, query: bool
    ) -> None:
        self.user.email = "member@example.com"
        self.user.save()
        self.client.logout()
        with enable_code_sending() as sent:
            self._complete_oidc_login(self.user.email)
            code = sent.call_args.args[1]
            original_client = self.client
            other = User.objects.create_user(
                email="other@example.com", first_name="Other", password=None, is_email_verified=True
            )
            try:
                self.client = APIClient()
                self._complete_oidc_login(other.email, sub="other-user")
                other_token = self.client.session["partial_pipeline_token"]
            finally:
                self.client = original_client
            IdentityProviderEmailVerification.objects.create(
                user=other,
                provider="oidc",
                issuer=self.config.oidc_issuer_url,
                subject="other-user",
                email=other.email,
                target_email=other.email.strip().lower(),
            )
            url = "/api/login/code-based-verification/" + (f"?partial_token={other_token}" if query else "")
            data = {"code": code, **({"partial_token": other_token} if not query else {})}
            response = self.client.post(url, data, format="multipart")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        self.assertTrue(
            UserSocialAuth.objects.filter(
                user=self.user, provider="oidc", uid=f"{self.config.oidc_issuer_url}:example-user"
            ).exists()
        )

    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_signup_without_email_delivery_does_not_create_an_account(self) -> None:
        self.client.logout()
        with override_settings(DEBUG=True), patch("posthog.api.signup.is_email_available", return_value=False):
            self._complete_oidc_login("signup@example.com", sub="signup-user")
            response = self.client.post("/api/social_signup/", {"organization_name": "Example", "first_name": "Member"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(email="signup@example.com").exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand([("organization_invite", False), ("legacy_team_invite", True)])
    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_invite_is_consumed_only_after_mailbox_verification(self, _name: str, legacy: bool) -> None:
        self.client.logout()
        invite = OrganizationInvite.objects.create(
            organization=self.organization, target_email="invited@example.com", created_by=self.user
        )
        if legacy:
            invite.delete()
            self.team.signup_token = "example-legacy-signup-token"
            self.team.save(update_fields=["signup_token"])
        invite_id = self.team.signup_token if legacy else str(invite.pk)
        with enable_code_sending() as sent:
            response = self._complete_oidc_login("invited@example.com", sub="invited-user", invite_id=invite_id)
            self.assertIn("code_verification_pending=1", response["Location"])
            user = User.objects.get(email="invited@example.com")
            if not legacy:
                self.assertTrue(OrganizationInvite.objects.filter(pk=invite.pk).exists())
            self.assertFalse(user.organization_memberships.exists())
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
        self.assertEqual(response.status_code, 200, response.content)
        if not legacy:
            self.assertFalse(OrganizationInvite.objects.filter(pk=invite.pk).exists())
        self.assertTrue(user.organization_memberships.filter(organization=self.organization).exists())

    @parameterized.expand([("mailbox", None), ("password_pivot", "password"), ("signed_in_pivot", "session")])
    @pytest.mark.disable_mock_code_based_verifier
    def test_idp_jit_accepts_the_pending_invite_with_its_role_and_project_access(
        self, _name: str, pivot: str | None
    ) -> None:
        self.client.logout()
        self.domain.jit_provisioning_enabled = True
        self.domain.save()
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.ACCESS_CONTROL, "name": "Access control"},
        ]
        self.organization.save()
        project = Team.objects.create(name="Example private project", organization=self.organization)
        AccessControl.objects.create(team=project, resource="project", resource_id=str(project.pk), access_level="none")
        invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="invited@example.com",
            created_by=self.user,
            level=OrganizationMembership.Level.ADMIN,
            private_project_access=[{"id": project.pk, "level": "admin"}],
        )
        with enable_code_sending() as sent:
            response = self._complete_oidc_login("invited@example.com", sub="invited-user")
            self.assertIn("code_verification_pending=1", response["Location"])
            user = User.objects.get(email="invited@example.com")
            self.assertTrue(OrganizationInvite.objects.filter(pk=invite.pk).exists())
            self.assertFalse(user.organization_memberships.exists())
            if pivot:
                attacker = User.objects.create_user(
                    email="other@example.com", first_name="Other", password="example-password", is_email_verified=True
                )
                if pivot == "password":
                    response = self.client.post(
                        "/api/login/", {"email": attacker.email, "password": "example-password"}
                    )
                    if response.status_code == 401:
                        response = self.client.post(
                            "/api/login/code-based-verification/", {"code": sent.call_args.args[1]}
                        )
                    self.assertEqual(response.status_code, 200, response.content)
                else:
                    self.client.force_login(attacker)
                self.client.get("/complete/oidc/")
                if CODE_BASED_VERIFICATION_SSO_SESSION_KEY in self.client.session:
                    self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
                self.assertTrue(OrganizationInvite.objects.filter(pk=invite.pk).exists())
                self.assertFalse(attacker.organization_memberships.filter(organization=self.organization).exists())
                self.assertFalse(
                    AccessControl.objects.filter(team=project, organization_member__user=attacker).exists()
                )
                self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=attacker).exists())
                self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=user).exists())
                return
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(OrganizationInvite.objects.filter(pk=invite.pk).exists())
        membership = user.organization_memberships.get(organization=self.organization)
        self.assertEqual(membership.level, OrganizationMembership.Level.ADMIN)
        self.assertEqual(AccessControl.objects.get(team=project, organization_member=membership).access_level, "admin")

    @parameterized.expand([("verified", True), ("unverified", False), ("missing", None)])
    @pytest.mark.disable_mock_code_based_verifier
    def test_oidc_jit_provisioning_creates_user_on_verified_domain(
        self, _name: str, email_verified: bool | None
    ) -> None:
        self.domain.jit_provisioning_enabled = True
        self.domain.save()
        self.client.logout()
        user_count = User.objects.count()

        with enable_code_sending() as mock_send:
            response = self._complete_oidc_login(
                "newmember@example.com", sub="new-user", name="New Member", email_verified=email_verified
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn("code_verification_pending=1", response["Location"])
        self.assertEqual(User.objects.count(), user_count + 1)
        user = cast(User, User.objects.get(email="newmember@example.com"))
        self.assertEqual(user.first_name, "New Member")
        self.assertFalse(user.organization_memberships.exists())
        self.assertFalse(user.is_email_verified)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=user, provider="oidc").exists())

        response = self.client.post("/api/login/code-based-verification/", {"code": mock_send.call_args.args[1]})
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_email_verified)
        self.assertEqual(user.organization, self.organization)
        self.assertEqual(user.team, self.team)
        self.assertEqual(user.organization_memberships.get().level, OrganizationMembership.Level.MEMBER)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))
        social_auth = UserSocialAuth.objects.get(user=user, provider="oidc")
        self.assertEqual(social_auth.uid, f"{self.config.oidc_issuer_url}:new-user")

        self.client.logout()
        with enable_code_sending() as mock_send:
            self._complete_oidc_login(
                "newmember@example.com", sub="new-user", name="New Member", email_verified=email_verified
            )
        mock_send.assert_not_called()
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

    @parameterized.expand([("verified", True), ("unverified", False), ("missing", None)])
    def test_oidc_jit_provisioning_disabled_does_not_provision_user(
        self, _name: str, email_verified: bool | None
    ) -> None:
        self.assertFalse(self.domain.jit_provisioning_enabled)
        self.client.logout()
        user_count = User.objects.count()

        response = self._complete_oidc_login(
            "newmember@example.com", sub="new-user", name="New Member", email_verified=email_verified
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(User.objects.count(), user_count)
        self.assertFalse(User.objects.filter(email="newmember@example.com").exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_oidc_redirect_uses_pkce_and_tenant_client(self):
        with patch.object(
            self.backend,
            "get_json",
            return_value={
                "issuer": self.config.oidc_issuer_url,
                "authorization_endpoint": "https://idp.example.com/authorize",
                "token_endpoint": "https://idp.example.com/token",
                "jwks_uri": "https://idp.example.com/keys",
            },
        ):
            params = parse_qs(urlparse(self.backend.auth_url()).query)
        self.assertEqual(params["client_id"], ["example-client"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["scope"], ["openid profile email"])
        self.assertTrue(params["state"])
        self.assertTrue(params["nonce"])

    @parameterized.expand(
        [
            (f"{name}_{phase}", email, phase)
            for name, email in [("unrelated", "member@other.example"), ("idna", "owner@vıctim.example")]
            for phase in ("userinfo", "login", "configuration")
        ]
        + [("idna_deviation_userinfo", "owner@straße.example", "userinfo")]
    )
    def test_oidc_rejects_another_domain(self, _name: str, email: str, phase: str):
        OrganizationDomain.objects.create(
            organization=self.organization, domain="victim.example", verified_at=timezone.now()
        )
        OrganizationDomain.objects.create(
            organization=self.organization, domain="strasse.example", verified_at=timezone.now()
        )
        if phase == "login":
            self.backend.data["email"] = email
            with self.assertRaises(AuthFailed):
                self.backend.auth_url()
            return
        if phase == "configuration":
            self.backend.strategy.session_set("oidc_email", email)
            with self.assertRaises(AuthFailed):
                _ = self.backend.identity_provider_config
            return
        self.backend.id_token = cast(Any, {"sub": "example-user"})
        with patch(
            "posthog.api.oidc.OpenIdConnectAuth.user_data",
            return_value={
                "sub": "example-user",
                "email": email,
                "email_verified": True,
            },
        ):
            with self.assertRaises(AuthFailed):
                self.backend.user_data("example-access-token")

    @pytest.mark.disable_mock_code_based_verifier
    def test_email_association_requires_the_resolved_accounts_mailbox(self) -> None:
        for domain in ("victim.example", "xn--vctim-n4a.example"):
            OrganizationDomain.objects.create(organization=self.organization, domain=domain, verified_at=timezone.now())
        self.user.email = "owner@victim.example"
        self.user.is_email_verified = False
        self.user.save()
        self.client.logout()

        with enable_code_sending() as sent:
            response = self._complete_oidc_login("owner@vıctim.example")
            self.assertIn("code_verification_pending=1", response["Location"])
            self.assertEqual(sent.call_args.kwargs["to_email"], self.user.email)
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    @parameterized.expand([("missing", None), ("non_string", 123)])
    def test_oidc_requires_email_from_userinfo(self, _name: str, email: object) -> None:
        self.backend.id_token = cast(Any, {"sub": "example-user"})
        userinfo: dict[str, Any] = {"sub": "example-user", "email_verified": True}
        if email is not None:
            userinfo["email"] = email
        with patch("posthog.api.oidc.OpenIdConnectAuth.user_data", return_value=userinfo):
            with self.assertRaises(AuthFailed):
                self.backend.user_data("example-access-token")

    @parameterized.expand([("missing", None), ("false", False), ("string", "true"), ("true", True)])
    def test_oidc_accepts_email_regardless_of_verified_claim(self, _name: str, email_verified: object) -> None:
        self.backend.id_token = cast(Any, {"sub": "example-user"})
        userinfo: dict[str, Any] = {"sub": "example-user", "email": "member@example.com"}
        if email_verified is not None:
            userinfo["email_verified"] = email_verified
        with patch("posthog.api.oidc.OpenIdConnectAuth.user_data", return_value=userinfo):
            response = self.backend.user_data("example-access-token")
        self.assertEqual(response, userinfo)
        self.assertEqual(self.backend.get_user_id({}, response), f"{self.config.oidc_issuer_url}:example-user")
        self.assertEqual(self.backend.extra_data(None, "uid", response, {}), {})

    def test_oidc_get_user_id_normalizes_issuer_url(self):
        self.backend.identity_provider_config = self.config
        self.config.oidc_issuer_url = "https://idp.example.com/"

        self.assertEqual(self.backend.get_user_id({}, {"sub": "example-user"}), "https://idp.example.com:example-user")

    def test_oidc_get_user_id_rejects_identifiers_longer_than_255_characters(self):
        self.backend.identity_provider_config = self.config
        issuer = self.config.oidc_issuer_url.rstrip("/")
        subject = "s" * (256 - len(f"{issuer}:"))

        with self.assertRaises(AuthFailed):
            self.backend.get_user_id({}, {"sub": subject})

    def test_oidc_rejects_userinfo_for_another_subject(self):
        self.backend.id_token = cast(Any, {"sub": "example-user"})
        userinfo = {
            "sub": "other-user",
            "email": "member@example.com",
            "email_verified": True,
        }
        with patch("posthog.api.oidc.OpenIdConnectAuth.user_data", return_value=userinfo):
            with self.assertRaises(AuthFailed):
                self.backend.user_data("example-access-token")

    def test_oidc_rejects_removed_entitlement(self):
        self.organization.available_product_features = []
        self.organization.save()
        with self.assertRaises(AuthFailed):
            self.backend.get_key_and_secret()

    def test_oidc_rejects_unverified_domain(self):
        self.domain.verified_at = None
        self.domain.save()
        with self.assertRaises(AuthFailed):
            self.backend.auth_url()

    def test_oidc_rejects_overlapping_configurations(self):
        self.config.pk = uuid.uuid4()
        self.config.saml_relay_state = str(uuid.uuid4())
        self.config.scim_slug = str(uuid.uuid4())
        self.config.save()
        with self.assertRaises(AuthFailed):
            self.backend.auth_url()

    @parameterized.expand(
        [
            ("mismatch", "https://idp.example.com", "https://other.example.com", False),
            ("configured_trailing_slash", "https://idp.example.com/", "https://idp.example.com", True),
            ("discovered_trailing_slash", "https://idp.example.com", "https://idp.example.com/", True),
            ("uppercase_https_scheme", "HTTPS://idp.example.com", "HTTPS://idp.example.com", True),
            ("mixed_case_https_scheme", "Https://idp.example.com", "Https://idp.example.com", True),
        ]
    )
    def test_oidc_checks_discovery_issuer(
        self, _name: str, configured_issuer: str, discovered_issuer: str, accepted: bool
    ) -> None:
        self.config.oidc_issuer_url = configured_issuer
        self.config.save()

        with patch.object(
            self.backend,
            "get_json",
            return_value={
                "issuer": discovered_issuer,
                "authorization_endpoint": "https://idp.example.com/authorize",
                "token_endpoint": "https://idp.example.com/token",
                "jwks_uri": "https://idp.example.com/keys",
            },
        ):
            if accepted:
                self.assertEqual(self.backend.oidc_config()["issuer"], discovered_issuer)
            else:
                with self.assertRaises(AuthFailed), capture_logs() as logs:
                    self.backend.oidc_config()
                self.assertEqual(
                    [log["reason"] for log in logs if log["event"] == "oidc_validation_failed"],
                    ["discovery_issuer_mismatch"],
                )

    @parameterized.expand(
        [
            ("missing_required_issuer", True, (), False, "social_login_failure"),
            ("support_removed_during_login", True, (), False, "social_login_failure", True),
            ("different_issuer", True, ("https://other-idp.example.com",), False, "social_login_failure"),
            ("different_unadvertised_issuer", False, ("https://other-idp.example.com",), False, "social_login_failure"),
            ("trailing_slash_differs", True, ("https://idp.example.com/",), False, "social_login_failure"),
            (
                "duplicate_issuer",
                True,
                ("https://idp.example.com", "https://idp.example.com"),
                False,
                "social_login_failure",
            ),
            ("error_from_different_issuer", True, ("https://other-idp.example.com",), True, "social_login_failure"),
            ("error_from_expected_issuer", True, ("https://idp.example.com",), True, "oauth_cancelled"),
            ("error_with_unadvertised_issuer", False, ("https://idp.example.com",), True, "oauth_cancelled"),
            ("legacy_error_without_issuer", False, (), True, "oauth_cancelled"),
        ]
    )
    def test_oidc_callback_validates_the_issuer_before_exchange(
        self,
        _name: str,
        issuer_supported: bool,
        issuers: tuple[str, ...],
        provider_error: bool,
        error_code: str,
        remove_support_before_callback: bool = False,
    ) -> None:
        issuer = self.config.oidc_issuer_url
        metadata = {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "jwks_uri": f"{issuer}/keys",
            **({"authorization_response_iss_parameter_supported": True} if issuer_supported else {}),
        }

        def discovery_only(url: str, *args: Any, **kwargs: Any) -> Response:
            self.assertEqual(url, f"{issuer}/.well-known/openid-configuration")
            response = Response()
            response.status_code = 200
            response._content = json.dumps(metadata).encode()
            return response

        with patch.object(MultitenantOIDCAuth, "request", side_effect=discovery_only):
            start = self.client.get("/login/oidc/", {"email": "member@example.com"})
            state = parse_qs(urlparse(start["Location"]).query)["state"][0]
            if remove_support_before_callback:
                metadata.pop("authorization_response_iss_parameter_supported")
            callback = {"state": state, "iss": issuers}
            if provider_error:
                callback["error"] = "access_denied"
            else:
                callback["code"] = uuid.uuid4().hex
            response = self.client.get("/complete/oidc/", callback)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlparse(response["Location"]).query)["error_code"], [error_code])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_oidc_does_not_share_discovery_between_tenants(self):
        other_backend = MultitenantOIDCAuth(self.backend.strategy, self.backend.redirect_uri)
        other_config = MagicMock(oidc_issuer_url="https://other.example.com")
        other_backend.identity_provider_config = other_config
        for backend, issuer in [
            (self.backend, self.config.oidc_issuer_url),
            (other_backend, other_config.oidc_issuer_url),
        ]:
            with patch.object(
                backend,
                "get_json",
                return_value={
                    "issuer": issuer,
                    "authorization_endpoint": f"{issuer}/authorize",
                    "token_endpoint": f"{issuer}/token",
                    "jwks_uri": f"{issuer}/keys",
                },
            ) as get_json:
                self.assertEqual(backend.oidc_config()["issuer"], issuer)
                get_json.assert_called_once_with(f"{issuer}/.well-known/openid-configuration")

    def test_oidc_enforcement_checks_entitlement(self):
        self.domain.sso_enforcement = "oidc"
        self.domain.save()
        self.assertEqual(OrganizationDomain.objects.get_sso_enforcement_for_email_address("member@example.com"), "oidc")
        self.organization.available_product_features = [{"key": AvailableFeature.SSO_ENFORCEMENT}]
        self.organization.save()
        self.assertIsNone(OrganizationDomain.objects.get_sso_enforcement_for_email_address("member@example.com"))

    def test_oidc_precheck_requires_configured_and_licensed_provider(self):
        self.domain.sso_enforcement = "oidc"
        self.domain.save()

        response = self.client.post("/api/login/precheck", {"email": "member@example.com"})
        self.assertEqual(response.json()["sso_enforcement"], "oidc")
        self.assertTrue(response.json()["oidc_available"])

        self.config.oidc_credentials = {}
        self.config.save()

        response = self.client.post("/api/login/precheck", {"email": "member@example.com"})
        self.assertIsNone(response.json()["sso_enforcement"])
        self.assertFalse(response.json().get("oidc_available", False))


class TestEELoginPrecheckAPI(APILicensedTest):
    CONFIG_AUTO_LOGIN = False

    def test_login_precheck_with_enforced_sso(self):
        OrganizationDomain.objects.create(
            domain="witw.app",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )
        User.objects.create_and_join(self.organization, "spain@witw.app", self.CONFIG_PASSWORD)

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post("/api/login/precheck", {"email": "spain@witw.app"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": "google-oauth2",
                "saml_available": False,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": True,
                "password_login_available": True,
                "social_providers": [],
            },
        )

    def test_login_precheck_with_unverified_domain(self):
        OrganizationDomain.objects.create(
            domain="witw.app",
            organization=self.organization,
            verified_at=None,  # note domain is not verified
            sso_enforcement="google-oauth2",
        )

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post(
                "/api/login/precheck", {"email": "i_do_not_exist@witw.app"}
            )  # Note we didn't create a user that matches, only domain is matched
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

    def test_login_precheck_with_inexistent_account(self):
        OrganizationDomain.objects.create(
            domain="anotherdomain.com",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="github",
        )
        User.objects.create_and_join(self.organization, "i_do_not_exist@anotherdomain.com", self.CONFIG_PASSWORD)

        with self.settings(**GITHUB_MOCK_SETTINGS):
            response = self.client.post("/api/login/precheck", {"email": "i_do_not_exist@anotherdomain.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": "github",
                "saml_available": False,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": True,
                "password_login_available": True,
                "social_providers": [],
            },
        )

    def test_login_precheck_with_enforced_sso_but_improperly_configured_sso(self):
        OrganizationDomain.objects.create(
            domain="witw.app",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )
        User.objects.create_and_join(self.organization, "spain@witw.app", self.CONFIG_PASSWORD)

        response = self.client.post(
            "/api/login/precheck", {"email": "spain@witw.app"}
        )  # Note Google OAuth is not configured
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


class TestEEAuthenticationAPI(APILicensedTest):
    CONFIG_EMAIL = "user7@posthog.com"

    def create_enforced_domain(self, **kwargs) -> OrganizationDomain:
        return OrganizationDomain.objects.create(
            **{
                "domain": "posthog.com",
                "organization": self.organization,
                "verified_at": timezone.now(),
                "sso_enforcement": "google-oauth2",
                **kwargs,
            }
        )

    def test_can_enforce_sso(self):
        self.client.logout()

        # Can log in with password with SSO configured but not enforced
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Forcing SSO disables regular API password login
        self.create_enforced_domain()
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "sso_enforced",
                "detail": "You can only login with SSO for this account (google-oauth2).",
                "attr": None,
            },
        )

    def test_can_enforce_sso_on_cloud_enviroment(self):
        self.client.logout()
        License.objects.filter(pk=-1).delete()  # No instance licenses
        self.create_enforced_domain()
        self.organization.available_product_features = [{"key": "sso_enforcement", "name": "sso_enforcement"}]
        self.organization.save()

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "sso_enforced",
                "detail": "You can only login with SSO for this account (google-oauth2).",
                "attr": None,
            },
        )

    def test_cannot_reset_password_with_enforced_sso(self):
        self.create_enforced_domain()
        with self.settings(
            **GOOGLE_MOCK_SETTINGS,
            EMAIL_HOST="localhost",
            SITE_URL="https://my.posthog.net",
        ):
            response = self.client.post("/api/reset/", {"email": "i_dont_exist@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "sso_enforced",
                "detail": "Password reset is disabled because SSO login is enforced for this domain.",
                "attr": None,
            },
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_sso_enforcement_follows_the_account_the_typed_address_resolves_to(self):
        self.client.logout()
        member = User.objects.create_and_join(self.organization, "member@victim.example", self.CONFIG_PASSWORD)
        member.is_email_verified = True
        member.save(update_fields=["is_email_verified"])
        self.create_enforced_domain(domain="victim.example")

        # Postgres lowercases `İ` (U+0130) to `i`, so the second address resolves to the member's account
        # while its typed domain does not match the enforced one.
        for typed_email in ("member@victim.example", "member@vİctim.example"):
            with self.subTest(email=typed_email), self.settings(**GOOGLE_MOCK_SETTINGS):
                precheck = self.client.post("/api/login/precheck", {"email": typed_email})
                response = self.client.post("/api/login", {"email": typed_email, "password": self.CONFIG_PASSWORD})

                self.assertEqual(precheck.json()["sso_enforcement"], "google-oauth2")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
                self.assertEqual(response.json()["code"], "sso_enforced")
                self.assertNotIn("_auth_user_id", self.client.session)

    def test_cannot_reset_password_through_a_typed_domain_that_resolves_to_an_enforced_account(self):
        User.objects.create_and_join(self.organization, "member@victim.example", self.CONFIG_PASSWORD)
        self.create_enforced_domain(domain="victim.example")

        with self.settings(**GOOGLE_MOCK_SETTINGS, EMAIL_HOST="localhost", SITE_URL="https://my.posthog.net"):
            response = self.client.post("/api/reset/", {"email": "member@vİctim.example"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "sso_enforced")
        self.assertEqual(len(mail.outbox), 0)

    @patch("posthog.models.organization_domain.logger.warning")
    def test_cannot_enforce_sso_without_a_license(self, mock_warning):
        self.client.logout()
        self.license.valid_until = timezone.now() - datetime.timedelta(days=1)
        self.license.save()

        self.create_enforced_domain()

        # Enforcement is ignored
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Attempting to use SAML fails
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.get("/login/google-oauth2/")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/login?error_code=improperly_configured_sso", response.headers["Location"])

        # Ensure warning is properly logged for debugging
        mock_warning.assert_called_with(
            "🤑🚪 SSO is enforced for domain posthog.com but the organization does not have the proper license.",
            domain="posthog.com",
            organization=str(self.organization.id),
        )

    def test_login_with_sso_resets_session(self):
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            first_key = self.client.session.session_key
            self.client.post("/login/google-oauth2/", {})
            second_key = self.client.session.session_key
            self.assertNotEqual(first_key, second_key)

    def test_sso_login_is_throttled_per_ip(self):
        cache.delete("throttle_sso_login_192.0.2.1")
        self.addCleanup(cache.delete, "throttle_sso_login_192.0.2.1")

        for _ in range(10):
            response = self.client.get("/login/unknown-provider/", HTTP_X_FORWARDED_FOR="192.0.2.1")
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        response = self.client.get("/login/unknown-provider/", HTTP_X_FORWARDED_FOR="192.0.2.1")

        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(response["Retry-After"], "60")

    @patch("social_core.backends.base.BaseAuth.request")
    def test_google_login_returns_to_saved_insight(self, mock_request):
        UserSocialAuth.objects.create(user=self.user, provider="google-oauth2", uid="google-sub-123")
        insight_url = "/project/1/insights/test-insight"

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.get(f"/login/google-oauth2/?{urlencode({'next': insight_url})}")
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)
            state = self.client.session["google-oauth2_state"]

            mock_request.return_value.json.return_value = {
                "access_token": "123",
                "email": self.user.email,
                "sub": "google-sub-123",
            }
            response = self.client.get(f"/complete/google-oauth2/?code=2&state={state}")

        self.assertRedirects(response, insight_url, fetch_redirect_response=False)
        self.assertEqual(self.client.session.get("_auth_user_id"), str(self.user.pk))

    @parameterized.expand(
        [
            ("auth_failed", AuthFailed(cast(Any, "google-oauth2"), "bad")),
            ("missing_parameter", AuthMissingParameter(cast(Any, "google-oauth2"), "code")),
            ("connection_error", AuthConnectionError(cast(Any, "google-oauth2"), "cert verify failed")),
        ]
    )
    def test_unreachable_or_misconfigured_sso_provider_redirects(self, _name, exception):
        # An unreachable IdP or one whose TLS cert fails during OIDC discovery raises AuthConnectionError,
        # a sibling of AuthFailed - it must redirect gracefully rather than surface as an unhandled 500.
        self.client.logout()
        with self.settings(**GOOGLE_MOCK_SETTINGS), patch("posthog.api.authentication.auth", side_effect=exception):
            response = self.client.get("/login/google-oauth2/")
        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

    def test_misconfigured_provider_does_not_sign_out_the_current_session(self):
        # Google isn't configured here, so the provider check fails. It has to run before the session
        # is touched, otherwise a misconfigured provider signs people out.
        response = self.client.get("/login/google-oauth2/")

        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)
        self.assertTrue(self.client.session.get("_auth_user_id"))

    def test_sso_reauth_keeps_the_session(self):
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            session_key_before = self.client.session.session_key
            response = self.client.get("/login/google-oauth2/?reauth=true&next=/settings/user")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("accounts.google.com", response.headers["Location"])
        self.assertEqual(self.client.session.session_key, session_key_before)

    @patch("posthog.api.authentication.auth", return_value=redirect("/"))
    def test_connect_from_oidc_flushes_the_authenticated_session(self, _mock_auth):
        response = self.client.get("/login/oidc/?connect_from=posthog_code")

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand([("oidc",), ("github",)])
    def test_authenticated_session_cannot_attach_a_different_social_identity(self, backend_name):
        request = RequestFactory().get("/complete/oidc/")
        request.session = self.client.session
        request.user = self.user
        strategy = load_strategy(request)

        with self.assertRaises(AuthFailed):
            social_identity_matches_session(
                strategy,
                backend=SimpleNamespace(name=backend_name),
                details={"email": "someone-else@example.com"},
                user=None,
            )

    def test_github_account_link_allows_a_different_identity_email(self):
        session = self.client.session
        session["next"] = "/account-connected/github-login?provider=github&connect_from=posthog_code"
        session.save()

        request = RequestFactory().get("/complete/github/")
        request.session = session
        request.user = self.user
        strategy = load_strategy(request)

        social_identity_matches_session(
            strategy,
            backend=SimpleNamespace(name="github"),
            details={"email": "github@example.com"},
            user=self.user,
        )

    def test_social_auth_is_refused_during_impersonation_before_any_identity_write(self):
        session = self.client.session
        session["next"] = "/account-connected/github-login?provider=github&connect_from=posthog_code"
        session[la_settings.USER_SESSION_FLAG] = "signed-staff-pk"
        session.save()

        request = RequestFactory().get("/complete/github/")
        request.session = session
        request.user = self.user
        strategy = load_strategy(request)

        metrics_client = MagicMock()
        with (
            patch("posthog.helpers.impersonation.posthoganalytics.default_client", metrics_client),
            self.assertRaisesMessage(AuthFailed, IMPERSONATED_SOCIAL_LINK_ERROR),
        ):
            social_auth_refused_during_impersonation(strategy, backend=SimpleNamespace(name="github"))

        metrics_client.metrics.count.assert_called_once_with(
            IMPERSONATION_BLOCKED_METRIC, 1, attributes={"target": "social_link"}
        )
        pipeline = list(settings.SOCIAL_AUTH_PIPELINE)
        check = "posthog.api.authentication.social_auth_refused_during_impersonation"
        assert pipeline.index(check) < pipeline.index("social_core.pipeline.social_auth.social_uid")
        assert pipeline[pipeline.index("posthog.api.signup.social_create_user") - 1] == check

    @parameterized.expand(
        [
            ("plain_path", "/settings/user", "/settings/user?error_code=improperly_configured_sso"),
            (
                "path_with_query",
                "/settings/user?tab=danger",
                "/settings/user?tab=danger&error_code=improperly_configured_sso",
            ),
            # The error code has to stay ahead of the fragment, or the browser reads it as fragment text
            # and the modal never learns the re-auth failed.
            (
                "path_with_fragment",
                "/settings/user#danger-zone",
                "/settings/user?error_code=improperly_configured_sso#danger-zone",
            ),
            # An unusable `next` still must not land a signed-in user on /login, which drops the error code
            ("offsite_next", "https://evil.example.com/steal", "/?error_code=improperly_configured_sso"),
        ]
    )
    def test_failed_sso_reauth_returns_to_the_page_that_asked_for_it(self, _name, next_url, expected_location):
        query = urlencode({"reauth": "true", "next": next_url})

        with (
            self.settings(**GOOGLE_MOCK_SETTINGS),
            patch(
                "posthog.api.authentication.auth",
                side_effect=AuthConnectionError(cast(Any, "google-oauth2"), "unreachable"),
            ),
        ):
            response = self.client.get(f"/login/google-oauth2/?{query}")

        self.assertRedirects(response, expected_location, fetch_redirect_response=False)
        self.assertTrue(self.client.session.get("_auth_user_id"))

    def _begin_google_reauth(self, next_url: str = "/settings/user") -> str:
        query = urlencode({"reauth": "true", "next": next_url, "email": self.user.email})
        response = self.client.get(f"/login/google-oauth2/?{query}")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        return self.client.session["google-oauth2_state"]

    @parameterized.expand(
        [
            ("same_identity", "google-sub-123", None),
            ("different_identity", "unassociated-sub", "reauth_user_mismatch"),
        ]
    )
    @patch("social_core.backends.base.BaseAuth.request")
    def test_popup_sso_reauth_reports_the_outcome_to_the_opener(self, _name, sub, expected_error_code, mock_request):
        UserSocialAuth.objects.create(user=self.user, provider="google-oauth2", uid="google-sub-123")

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            state = self._begin_google_reauth(next_url="/reauth/complete?attempt=a1")
            mock_request.return_value.json.return_value = {
                "access_token": "123",
                "email": self.user.email if expected_error_code is None else "someone-else@posthog.com",
                "sub": sub,
            }
            response = self.client.get(f"/complete/google-oauth2/?code=2&state={state}")

        expected_location = "/reauth/complete?attempt=a1" + (
            f"&error_code={expected_error_code}" if expected_error_code else ""
        )
        self.assertRedirects(response, expected_location, fetch_redirect_response=False)

        page = self.client.get(expected_location)
        self.assertEqual(page.status_code, status.HTTP_200_OK)
        self.assertContains(page, "posthog-sso-reauth")
        result = {"channel": "posthog-sso-reauth", "attempt": "a1", "error_code": expected_error_code}
        self.assertContains(
            page, f'<script id="sso-reauth-result" type="application/json">{json.dumps(result)}</script>'
        )

    def test_popup_completion_page_does_not_run_an_injected_error_code(self):
        response = self.client.get("/reauth/complete", {"error_code": "</script><script>alert(1)</script>"})

        self.assertNotContains(response, "<script>alert(1)</script>")

    @patch("social_core.backends.base.BaseAuth.request")
    def test_sso_reauth_refreshes_the_sensitive_action_window(self, mock_request):
        UserSocialAuth.objects.create(user=self.user, provider="google-oauth2", uid="google-sub-123")
        session = self.client.session
        session[settings.SESSION_STEP_UP_REQUIRED_KEY] = True
        session.save()
        last_reauth_at_before = session[settings.SESSION_LAST_REAUTH_AT_KEY]
        session_key_before = session.session_key

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            state = self._begin_google_reauth()
            mock_request.return_value.json.return_value = {
                "access_token": "123",
                "email": self.user.email,
                "sub": "google-sub-123",
            }
            response = self.client.get(f"/complete/google-oauth2/?code=2&state={state}")

        self.assertRedirects(response, "/settings/user", fetch_redirect_response=False)
        self.assertEqual(self.client.session.get("_auth_user_id"), str(self.user.pk))
        self.assertGreater(self.client.session[settings.SESSION_LAST_REAUTH_AT_KEY], last_reauth_at_before)
        self.assertIsNone(self.client.session.get(settings.SESSION_STEP_UP_REQUIRED_KEY))

        login_activity = ActivityLog.objects.filter(scope="User", activity="logged_in").latest("created_at")
        login_context = cast(dict, login_activity.detail)["context"]
        self.assertEqual(login_context["reauth"], True)
        self.assertEqual(login_context["login_method"], "Google OAuth")
        # The row has to name the session the rotation created, not the one it retired.
        self.assertEqual(login_activity.credential_type, "session")
        self.assertEqual(
            login_activity.credential_id, str(session_public_id(cast(str, self.client.session.session_key)))
        )

        # Opening the sensitive-action window has to retire the session id that existed before it,
        # so a cookie copied earlier can't ride the window the victim just opened.
        self.assertNotEqual(self.client.session.session_key, session_key_before)
        self.client.cookies[settings.SESSION_COOKIE_NAME] = cast(str, session_key_before)
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_401_UNAUTHORIZED)

    @patch("social_core.backends.base.BaseAuth.request")
    def test_sso_reauth_refused_later_in_the_pipeline_grants_nothing(self, mock_request):
        # A pipeline step that returns a response aborts the flow - domain enforcement in
        # `social_create_user` does this for a member no organization admits any more. The step-up
        # must not already have been granted by then.
        UserSocialAuth.objects.create(user=self.user, provider="google-oauth2", uid="google-sub-123")
        session = self.client.session
        session[settings.SESSION_STEP_UP_REQUIRED_KEY] = True
        session.save()
        last_reauth_at_before = session[settings.SESSION_LAST_REAUTH_AT_KEY]
        session_key_before = session.session_key
        activity_count_before = ActivityLog.objects.filter(scope="User", activity="logged_in").count()

        with (
            self.settings(**GOOGLE_MOCK_SETTINGS),
            patch(
                "posthog.api.signup.social_create_user",
                return_value=redirect("/login?error_code=verified_domain_required"),
            ),
        ):
            state = self._begin_google_reauth()
            mock_request.return_value.json.return_value = {
                "access_token": "123",
                "email": self.user.email,
                "sub": "google-sub-123",
            }
            response = self.client.get(f"/complete/google-oauth2/?code=2&state={state}")

        self.assertRedirects(response, "/login?error_code=verified_domain_required", fetch_redirect_response=False)
        self.assertEqual(self.client.session[settings.SESSION_LAST_REAUTH_AT_KEY], last_reauth_at_before)
        self.assertTrue(self.client.session.get(settings.SESSION_STEP_UP_REQUIRED_KEY))
        self.assertEqual(self.client.session.session_key, session_key_before)
        self.assertEqual(ActivityLog.objects.filter(scope="User", activity="logged_in").count(), activity_count_before)

    @patch("social_core.backends.base.BaseAuth.request")
    def test_sso_reauth_with_a_different_identity_is_rejected_without_signing_out(self, mock_request):
        last_reauth_at_before = self.client.session[settings.SESSION_LAST_REAUTH_AT_KEY]

        with self.settings(**GOOGLE_MOCK_SETTINGS):
            state = self._begin_google_reauth()
            mock_request.return_value.json.return_value = {
                "access_token": "123",
                "email": "someone-else@posthog.com",
                "sub": "unassociated-sub",
            }
            response = self.client.get(f"/complete/google-oauth2/?code=2&state={state}")

        self.assertRedirects(response, "/settings/user?error_code=reauth_user_mismatch", fetch_redirect_response=False)
        self.assertEqual(self.client.session.get("_auth_user_id"), str(self.user.pk))
        self.assertEqual(self.client.session[settings.SESSION_LAST_REAUTH_AT_KEY], last_reauth_at_before)
        # The stranger's identity must not have been linked to the signed-in account
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user).exists())

    def _complete_github_login(
        self,
        github_id: int,
        emails: list[dict[str, Any]],
        emails_status: int = 200,
        profile_email: str | None = None,
        login_query: str = "",
    ) -> HttpResponse:
        with (
            self.settings(**GITHUB_MOCK_SETTINGS),
            responses.RequestsMock(assert_all_requests_are_fired=False) as mock_github,
        ):
            mock_github.add(responses.POST, "https://github.com/login/oauth/access_token", json={"access_token": "gh"})
            mock_github.add(
                responses.GET,
                "https://api.github.com/user",
                json={"id": github_id, "login": "octo", "name": "Octo Cat", "email": profile_email},
            )
            mock_github.add(responses.GET, "https://api.github.com/user/emails", json=emails, status=emails_status)
            self.client.get(f"/login/github/?{login_query}")
            state = self.client.session["github_state"]
            response = self.client.get(f"/complete/github/?code=2&state={state}")
        return response

    def _complete_google_login(self, email: str, email_verified: bool | None, login_query: str = "") -> HttpResponse:
        with (
            self.settings(**GOOGLE_MOCK_SETTINGS),
            patch("social_core.backends.base.BaseAuth.request") as mock_request,
        ):
            self.client.get(f"/login/google-oauth2/?{login_query}")
            state = self.client.session["google-oauth2_state"]
            userinfo: dict[str, Any] = {"access_token": "123", "email": email, "sub": "google-sub-new"}
            if email_verified is not None:
                userinfo["email_verified"] = email_verified
            mock_request.return_value.json.return_value = userinfo
            return self.client.get(f"/complete/google-oauth2/?code=2&state={state}")

    @parameterized.expand([("email_match", False), ("linked_identity", True)])
    def test_google_login_refuses_service_account(self, _name: str, linked: bool) -> None:
        self.client.logout()
        User.objects.filter(pk=self.user.pk).update(type=UserType.SERVICE_ACCOUNT, is_email_verified=False)
        if linked:
            UserSocialAuth.objects.create(user=self.user, provider="google-oauth2", uid="google-sub-new")
        original_password = self.user.password
        original_login = self.user.last_login
        original_memberships = list(self.user.organization_memberships.values_list("pk", flat=True))

        response = self._complete_google_login(self.user.email, True)

        self.assertTrue(response["Location"].startswith("/login?error_code=social_login_failure"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(UserSocialAuth.objects.filter(user=self.user).count(), int(linked))
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, original_password)
        self.assertEqual(self.user.last_login, original_login)
        self.assertFalse(self.user.is_email_verified)
        self.assertEqual(list(self.user.organization_memberships.values_list("pk", flat=True)), original_memberships)

    def _complete_chatgpt_login(self, email: str, email_verified: bool | None, login_query: str = "") -> HttpResponse:
        def provider_response(url: str, *args: Any, **kwargs: Any) -> MagicMock:
            if url.endswith("/.well-known/openid-configuration"):
                document: dict[str, Any] = {
                    "issuer": CHATGPT_ISSUER,
                    "authorization_endpoint": f"{CHATGPT_ISSUER}/api/accounts/authorize",
                    "token_endpoint": f"{CHATGPT_ISSUER}/api/accounts/oauth/token",
                    "jwks_uri": f"{CHATGPT_ISSUER}/.well-known/jwks.json",
                }
            elif url.endswith("/.well-known/jwks.json"):
                jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(CHATGPT_SIGNING_KEY.public_key()))
                document = {"keys": [{**jwk, "kid": "chatgpt-test-key", "alg": "RS256", "use": "sig"}]}
            else:
                document = {"access_token": "123", "id_token": id_token}
            return MagicMock(json=MagicMock(return_value=document), text=json.dumps(document))

        with (
            self.settings(**CHATGPT_MOCK_SETTINGS),
            patch("social_core.backends.base.BaseAuth.request", side_effect=provider_response),
        ):
            authorize_query = parse_qs(urlparse(self.client.get(f"/login/chatgpt/?{login_query}")["Location"]).query)
            now = int(timezone.now().timestamp())
            claims: dict[str, Any] = {
                "iss": CHATGPT_ISSUER,
                "aud": "chatgpt_key",
                "sub": "chatgpt-sub-new",
                "iat": now,
                "exp": now + 300,
                "nonce": authorize_query["nonce"][0],
                "email": email,
                "name": "New Person",
            }
            if email_verified is not None:
                claims["email_verified"] = email_verified
            id_token = jwt.encode(claims, CHATGPT_SIGNING_KEY, algorithm="RS256", headers={"kid": "chatgpt-test-key"})
            return self.client.get(f"/complete/chatgpt/?code=2&state={authorize_query['state'][0]}")

    @parameterized.expand(
        [
            ("github_unverified_primary", "github", False),
            ("google_unverified", "google-oauth2", False),
            ("chatgpt_unverified", "chatgpt", False),
            ("github_verified_primary", "github", True),
            ("google_verified", "google-oauth2", True),
            ("chatgpt_verified", "chatgpt", True),
        ]
    )
    def test_social_login_links_an_existing_account_only_by_a_provider_verified_email(
        self, _name: str, provider: str, provider_verified: bool
    ) -> None:
        self.client.logout()
        self.user.is_email_verified = False
        self.user.save(update_fields=["is_email_verified"])

        if provider == "github":
            response = self._complete_github_login(
                github_id=4242,
                emails=[{"email": self.user.email, "primary": True, "verified": provider_verified}],
            )
        elif provider == "chatgpt":
            response = self._complete_chatgpt_login(email=self.user.email, email_verified=provider_verified)
        else:
            response = self._complete_google_login(email=self.user.email, email_verified=provider_verified)

        self.user.refresh_from_db()
        is_linked = UserSocialAuth.objects.filter(user=self.user, provider=provider).exists()
        if provider_verified:
            self.assertEqual(self.client.session.get("_auth_user_id"), str(self.user.pk))
            self.assertTrue(is_linked)
        else:
            self.assertTrue(response["Location"].startswith("/login?error_code=social_login_failure"))
            self.assertNotIn("_auth_user_id", self.client.session)
            self.assertFalse(is_linked)
            self.assertTrue(self.user.check_password(cast(str, self.CONFIG_PASSWORD)))
            self.assertFalse(self.user.is_email_verified)

    @parameterized.expand(
        [
            ("github_unverified", "github", False, False, 200, UNVERIFIED_SOCIAL_EMAIL_ERROR),
            ("github_public_email_lookup_fails", "github", False, True, 502, GITHUB_EMAIL_LOOKUP_ERROR),
            ("google_unverified", "google-oauth2", False, False, 200, UNVERIFIED_SOCIAL_EMAIL_ERROR),
            ("google_claim_missing", "google-oauth2", None, False, 200, UNVERIFIED_SOCIAL_EMAIL_ERROR),
            ("chatgpt_unverified", "chatgpt", False, False, 200, UNVERIFIED_SOCIAL_EMAIL_ERROR),
            ("chatgpt_claim_missing", "chatgpt", None, False, 200, UNVERIFIED_SOCIAL_EMAIL_ERROR),
        ]
    )
    def test_social_signup_refuses_an_email_the_provider_has_not_verified(
        self,
        _name: str,
        provider: str,
        email_verified: bool | None,
        has_public_email: bool,
        emails_status: int,
        expected_error: str,
    ) -> None:
        self.client.logout()
        email = "new-person@example.com"

        if provider == "github":
            response = self._complete_github_login(
                github_id=5151,
                emails=[{"email": email, "primary": True, "verified": email_verified}],
                emails_status=emails_status,
                profile_email=email if has_public_email else None,
            )
        elif provider == "chatgpt":
            response = self._complete_chatgpt_login(email=email, email_verified=email_verified)
        else:
            response = self._complete_google_login(email=email, email_verified=email_verified)

        location = urlparse(response["Location"])
        self.assertEqual(location.path, "/login")
        self.assertEqual(parse_qs(location.query)["error_detail"], [expected_error])
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(User.objects.filter(email=email).exists())
        self.assertFalse(UserSocialAuth.objects.filter(provider=provider).exists())

    def test_chatgpt_signup_paused_by_a_partial_step_stores_no_openai_token(self) -> None:
        self.client.logout()

        self._complete_chatgpt_login(email="new-person@example.com", email_verified=True)

        stored = json.dumps(Partial.objects.get(backend="chatgpt").data)
        self.assertIn("new-person@example.com", stored)
        self.assertNotIn("access_token", stored)
        self.assertNotIn("id_token", stored)

    def test_chatgpt_login_is_refused_in_demo_mode(self) -> None:
        self.client.logout()

        with self.settings(**CHATGPT_MOCK_SETTINGS, DEMO=True):
            response = self.client.get("/login/chatgpt/")

        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

    @parameterized.expand(
        [
            ("github", "github", "/settings/user"),
            ("github_account_connect_next", "github", "/account-connected/github-login?provider=github"),
            ("google", "google-oauth2", "/settings/user"),
        ]
    )
    def test_sso_reauth_with_an_unlinked_unverified_identity_grants_nothing(
        self, _name: str, provider: str, next_url: str
    ) -> None:
        last_reauth_at_before = self.client.session[settings.SESSION_LAST_REAUTH_AT_KEY]
        login_query = urlencode({"reauth": "true", "next": next_url, "email": self.user.email})

        if provider == "github":
            response = self._complete_github_login(
                github_id=6161,
                emails=[{"email": self.user.email, "primary": True, "verified": False}],
                login_query=login_query,
            )
        else:
            response = self._complete_google_login(email=self.user.email, email_verified=False, login_query=login_query)

        self.assertIn("error_code=social_login_failure", response["Location"])
        self.assertEqual(self.client.session[settings.SESSION_LAST_REAUTH_AT_KEY], last_reauth_at_before)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider=provider).exists())

    def test_account_connect_path_does_not_skip_verification_when_signed_out(self) -> None:
        self.client.logout()
        session = self.client.session
        session["next"] = "/account-connected/github-login?provider=github"
        session.save()

        self._complete_github_login(
            github_id=7171, emails=[{"email": self.user.email, "primary": True, "verified": False}]
        )

        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=self.user, provider="github").exists())

    def test_already_linked_github_identity_logs_in_without_a_verified_email(self) -> None:
        self.client.logout()
        UserSocialAuth.objects.create(user=self.user, provider="github", uid="4242")

        self._complete_github_login(
            github_id=4242, emails=[{"email": "unverified@example.com", "primary": True, "verified": False}]
        )

        self.assertEqual(self.client.session.get("_auth_user_id"), str(self.user.pk))

    def test_existing_session_remains_valid_when_sso_enforced(self):
        """Test that existing password-authenticated sessions remain valid after SSO is enforced"""
        self.client.logout()

        # Step 1: User logs in with password (no SSO enforcement yet)
        response = self.client.post(
            "/api/login",
            {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Step 2: Verify user can access protected endpoints
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.CONFIG_EMAIL)

        # Step 3: Admin enforces SSO for the domain
        self.create_enforced_domain()

        # Step 4: User's existing session should still work
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], self.CONFIG_EMAIL)

        # Step 5: User logs out
        self.client.logout()

        # Step 6: User can no longer log in with password
        with self.settings(**GOOGLE_MOCK_SETTINGS):
            response = self.client.post(
                "/api/login",
                {"email": self.CONFIG_EMAIL, "password": self.CONFIG_PASSWORD},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "sso_enforced",
                "detail": "You can only login with SSO for this account (google-oauth2).",
                "attr": None,
            },
        )


@pytest.mark.skip_on_multitenancy
@override_settings(**SAML_MOCK_SETTINGS)
class TestEESAMLAuthenticationAPI(APILicensedTest):
    CONFIG_AUTO_LOGIN = False
    organization_domain: OrganizationDomain = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.organization_domain = OrganizationDomain.objects.create(
            domain="posthog.com",
            verified_at=timezone.now(),
            organization=cls.organization,
            jit_provisioning_enabled=True,
        )
        config = IdentityProviderConfig.objects.create(
            organization=cls.organization,
            saml_entity_id="http://www.okta.com/exk1ijlhixJxpyEBZ5d7",
            saml_acs_url="https://idp.hogflix.io/saml",
            saml_x509_cert="""MIIDqDCCApCgAwIBAgIGAXtoc3o9MA0GCSqGSIb3DQEBCwUAMIGUMQswCQYDVQQGEwJVUzETMBEG
    A1UECAwKQ2FsaWZvcm5pYTEWMBQGA1UEBwwNU2FuIEZyYW5jaXNjbzENMAsGA1UECgwET2t0YTEU
    MBIGA1UECwwLU1NPUHJvdmlkZXIxFTATBgNVBAMMDGRldi0xMzU1NDU1NDEcMBoGCSqGSIb3DQEJ
    ARYNaW5mb0Bva3RhLmNvbTAeFw0yMTA4MjExMTIyMjNaFw0zMTA4MjExMTIzMjNaMIGUMQswCQYD
    VQQGEwJVUzETMBEGA1UECAwKQ2FsaWZvcm5pYTEWMBQGA1UEBwwNU2FuIEZyYW5jaXNjbzENMAsG
    A1UECgwET2t0YTEUMBIGA1UECwwLU1NPUHJvdmlkZXIxFTATBgNVBAMMDGRldi0xMzU1NDU1NDEc
    MBoGCSqGSIb3DQEJARYNaW5mb0Bva3RhLmNvbTCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoC
    ggEBAMb1IcGzor7mGsGR0AsyzQaT0O9S1SVvdkG3z2duEU/I/a4fvaECm9xvVH7TY+RwwXcnkMst
    +ZZJVkTtnUGLn0oSbcwJ1iJwWNOctaNlaJtPDLvJTJpFB857D2tU01/zPn8UpBebX8tJSIcvnvyO
    Iblums97f9tlsI9GHqX5N1e1TxRg6FB2ba46mgb0EdzLtPxdYDVf8b5+V0EWp0fu5nbu5T4T+1Tq
    IVj2F1xwFTdsHnzh7FP92ohRRl8WQuC1BjAJTagGmgtfxQk2MW0Ti7Dl0Ejcwcjp7ezbyOgWLBmA
    fJ/Sg/MyEX11+4H+VQ8bGwIYtTM2Hc+W6gnhg4IdIfcCAwEAATANBgkqhkiG9w0BAQsFAAOCAQEA
    Ef8AeVm+rbrDqil8GwZz/6mTeSHeJgsYZhJqCsaVkRPe03+NO93fRt28vlDQoz9alzA1I1ikjmfB
    W/+x2dFPThR1/G4zGfF5pwU13gW1fse0/bO564f6LrmWYawL8SzwGbtelc9DxPN1X5g8Qk+j4DNm
    jSjV4Oxsv3ogajnnGYGv22iBgS1qccK/cg41YkpgfP36HbiwA10xjUMv5zs97Ljep4ejp6yoKrGL
    dcKmj4EG6bfcI3KY6wK46JoogXZdHDaFP+WOJNj/pJ165hYsYLcqkJktj/rEgGQmqAXWPOXHmFJb
    5FPleoJTchctnzUw+QfmSsLWQ838/lUQsN7FsQ==""",
        )
        LinkedIdentityProviderConfig.objects.create(
            organization_domain=cls.organization_domain, identity_provider_config=config
        )

    def _assert_saml_login_social_failure_redirect(self, response, error_detail_substring: str) -> None:
        """SocialAuthExceptionMiddleware catches AuthFailed and redirects instead of propagating."""
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        parsed = urlparse(response["Location"])
        self.assertEqual(parsed.path, "/login")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs.get("error_code"), ["social_login_failure"])
        self.assertIn(error_detail_substring, qs.get("error_detail", [""])[0])

    # SAML Metadata

    def test_can_get_saml_metadata(self):
        self.client.force_login(self.user)

        OrganizationMembership.objects.filter(organization=self.organization, user=self.user).update(
            level=OrganizationMembership.Level.ADMIN
        )

        response = self.client.get("/api/saml/metadata/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue("/complete/saml/" in response.content.decode())

    def test_need_to_be_authenticated_to_get_saml_metadata(self):
        response = self.client.get("/api/saml/metadata/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.json(), self.unauthenticated_response())

    def test_only_admins_can_get_saml_metadata(self):
        self.client.force_login(self.user)
        response = self.client.get("/api/saml/metadata/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.json(),
            self.permission_denied_response("You need to be an administrator or owner to access this resource."),
        )

    # Login precheck

    def test_login_precheck_with_available_but_unenforced_saml(self):
        response = self.client.post(
            "/api/login/precheck", {"email": "helloworld@posthog.com"}
        )  # Note Google OAuth is not configured
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": None,
                "saml_available": True,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": False,
                "password_login_available": True,
                "social_providers": [],
            },
        )

    # Initiate SAML flow

    def _grant_saml(self) -> None:
        if self.organization.is_feature_available(AvailableFeature.SAML):
            return
        self.organization.available_product_features = [
            *(self.organization.available_product_features or []),
            {"key": AvailableFeature.SAML, "name": AvailableFeature.SAML},
        ]
        self.organization.save()

    def test_saml_config_can_back_multiple_verified_domains(self):
        self._grant_saml()

        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        config.refresh_from_db()
        second_domain = OrganizationDomain.objects.create(
            domain="posthog.co.uk",
            verified_at=timezone.now(),
            organization=self.organization,
        )
        LinkedIdentityProviderConfig.objects.create(organization_domain=second_domain, identity_provider_config=config)

        auth = object.__new__(MultitenantSAMLAuth)
        idp = auth.get_idp(config.saml_relay_state)

        self.assertEqual(idp.name, config.saml_relay_state)

    def test_relay_state_minted_before_the_move_to_configs_still_resolves(self):
        self._grant_saml()
        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        config.saml_relay_state = str(self.organization_domain.id)
        config.save(update_fields=["saml_relay_state"])

        auth = object.__new__(MultitenantSAMLAuth)
        idp = auth.get_idp(str(self.organization_domain.id))

        self.assertEqual(idp.entity_id, config.saml_entity_id)

    def test_saml_assertion_accepts_any_verified_domain_on_the_config(self):
        # An assertion carries the config's identifier, not a domain, so it is valid for every domain
        # the config backs. Checking the email against a single one of them locks out everyone on the
        # others.
        self._grant_saml()
        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        config.refresh_from_db()
        second_domain = OrganizationDomain.objects.create(
            domain="posthog.co.uk",
            verified_at=timezone.now(),
            organization=self.organization,
        )
        LinkedIdentityProviderConfig.objects.create(organization_domain=second_domain, identity_provider_config=config)

        auth = object.__new__(MultitenantSAMLAuth)
        details = auth.get_user_details(
            {
                "idp_name": config.saml_relay_state,
                "attributes": {"email": ["engineering@posthog.co.uk"]},
            }
        )

        self.assertEqual(details["email"], "engineering@posthog.co.uk")

    @parameterized.expand([("email_only", False), ("login_button", True)])
    def test_can_initiate_saml_flow(self, _name: str, login_button: bool):
        query = {"email": "hellohello@posthog.com"}
        if login_button:
            query["idp"] = "posthog_custom"
        response = self.client.get("/login/saml/", query)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        # Assert user is redirected to the IdP's login page
        location = response.headers["Location"]
        self.assertIn("https://idp.hogflix.io/saml?SAMLRequest=", location)

    @parameterized.expand(
        [
            ("ambiguous", None, "member@posthog.com", False),
            ("selected", "configured", "member@posthog.com", True),
            ("invalid", "not-a-uuid", "member@posthog.com", False),
            ("other_domain", "configured", "member@other.example", False),
        ]
    )
    def test_saml_configuration_selection_remains_scoped_to_the_email(
        self, _name: str, selection: str | None, email: str, allowed: bool
    ):
        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        duplicate_config = IdentityProviderConfig.objects.create(
            organization=self.organization,
            saml_entity_id=config.saml_entity_id,
            saml_acs_url=config.saml_acs_url,
            saml_x509_cert=config.saml_x509_cert,
        )
        LinkedIdentityProviderConfig.objects.create(
            organization_domain=self.organization_domain, identity_provider_config=duplicate_config
        )

        query = {"email": email, "idp": "posthog_custom"}
        if selection:
            query["idp_config"] = str(config.saml_relay_state) if selection == "configured" else selection
        response = self.client.get("/login/saml/", query)
        if allowed:
            self.assertIn("https://idp.hogflix.io/saml?SAMLRequest=", response["Location"])
        else:
            self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

    def test_saml_flow_carries_next_url_in_relay_state(self):
        # The session cookie is SameSite=Lax, so it's dropped on the IdP's cross-site POST
        # back to /complete/saml/. The `next` redirect must therefore travel alongside RelayState
        # rather than in the session, or re-auth lands the user on `/`.
        next_url = "/oauth/authorize?" + "&".join(f"param_{i}=value_{i}" for i in range(20))
        response = self.client.get("/login/saml/", {"email": "hellohello@posthog.com", "next": next_url})
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        config.refresh_from_db()
        relay_state = parse_qs(urlparse(response.headers["Location"]).query)["RelayState"][0]
        # OASIS SAML bindings cap RelayState at 80 bytes, so a long `next` cannot travel in it.
        self.assertLessEqual(len(relay_state), 80)
        cached = get_client().get(f"saml_relay_state:{relay_state}")
        assert cached is not None
        # The identifier comes off the IdP config. It currently equals the domain's id, so asserting
        # against the domain would pass just as well if this regressed to reading the domain.
        state = json.loads(cached)
        self.assertEqual(state["idp"], config.saml_relay_state)
        self.assertEqual(state["next"], next_url)
        self.assertEqual(state["browser"], sha256(response.cookies[SAML_BROWSER_COOKIE].value.encode()).hexdigest())
        self.assertTrue(response.cookies[SAML_BROWSER_COOKIE]["secure"])
        self.assertTrue(response.cookies[SAML_BROWSER_COOKIE]["httponly"])
        self.assertEqual(response.cookies[SAML_BROWSER_COOKIE]["samesite"], "None")

    def test_cannot_initiate_saml_flow_without_target_email_address(self):
        """
        We need the email address to know how to route the SAML request.
        """
        response = self.client.get("/login/saml/")
        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

    def test_cannot_initiate_saml_flow_for_unconfigured_domain(self):
        """
        SAML settings have not been configured for the domain.
        """
        response = self.client.get("/login/saml/?email=hellohello@gmail.com")
        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

    def test_cannot_initiate_saml_flow_for_unverified_domain(self):
        """
        Domain is unverified.
        """

        self.organization_domain.verified_at = None
        self.organization_domain.save()

        response = self.client.get("/login/saml/?email=hellohello@gmail.com")
        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

    # Finish SAML flow (i.e. actual log in)

    @parameterized.expand(
        [("human", False, False), ("service_account", True, False), ("linked_service_account", True, True)]
    )
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)  # Ensures the SAML timestamp validation passes
    def test_can_login_with_saml(self, _name: str, service_account: bool, linked: bool) -> None:
        user = User.objects.create(
            email="engineering@posthog.com",
            distinct_id=str(uuid.uuid4()),
            type=UserType.SERVICE_ACCOUNT if service_account else UserType.HUMAN,
        )
        if linked:
            config = self.organization_domain.saml_identity_provider_configs.get()
            UserSocialAuth.objects.create(
                user=user, provider="saml", uid=f"{config.saml_relay_state}:engineering@posthog.com"
            )

        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(self.organization_domain.id),
            },
            follow=True,
            format="multipart",
        )

        if service_account:
            self.assertTrue(response.redirect_chain[0][0].startswith("/login?error_code=social_login_failure"))
            self.assertNotIn("_auth_user_id", self.client.session)
            self.assertEqual(UserSocialAuth.objects.filter(user=user).count(), int(linked))
            self.assertFalse(user.organization_memberships.exists())
            user.refresh_from_db()
            self.assertIsNone(user.last_login)
            return
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(response, "/")  # redirect to the home page

        # Ensure proper user was assigned
        _session = self.client.session
        self.assertEqual(_session.get("_auth_user_id"), str(user.pk))

        # Test logged in request
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("new_identity", False, False, False),
            ("legacy_identity", True, False, False),
            ("cross_site_post", False, True, False),
            ("retry_cross_site", False, True, True),
        ]
    )
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)  # Ensures the SAML timestamp validation passes
    def test_first_login_with_saml_requires_the_emailed_code(
        self, _name: str, legacy_identity: bool, drop_session: bool, restart: bool
    ) -> None:
        user = User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))
        config = cast(IdentityProviderConfig, self.organization_domain.saml_identity_provider_configs.first())
        if legacy_identity:
            user.email = "owner@example.net"
            user.save()
            UserSocialAuth.objects.create(
                user=user, provider="saml", uid=f"{config.saml_relay_state}:engineering@posthog.com"
            )

        begin = self.client.get("/login/saml/?email=engineering@posthog.com&idp=posthog_custom")
        relay_state = parse_qs(urlparse(begin["Location"]).query)["RelayState"][0]
        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()
        post_data = {"SAMLResponse": saml_response, "RelayState": relay_state}
        if drop_session:
            del self.client.cookies[settings.SESSION_COOKIE_NAME]

        with enable_code_sending() as mock_send:
            response = self.client.post("/complete/saml/", post_data, format="multipart")

            self.assertEqual(response.status_code, 302)
            self.assertIn("code_verification_pending=1", response["Location"])
            self.assertNotIn("_auth_user_id", self.client.session)
            self.assertEqual(UserSocialAuth.objects.filter(user=user, provider="saml").exists(), legacy_identity)

            config = cast(IdentityProviderConfig, self.organization_domain.saml_identity_provider_configs.first())
            self.assertEqual(mock_send.call_args.kwargs["to_email"], user.email)
            self.assertIn(urlencode({"email": user.email}), response["Location"])
            code = mock_send.call_args[0][1]
            if restart:
                issued_at = self.client.session["code_based_verification_issued_at"]
                begin = self.client.get("/login/saml/?email=engineering@posthog.com&idp=posthog_custom")
                post_data["RelayState"] = parse_qs(urlparse(begin["Location"]).query)["RelayState"][0]
                del self.client.cookies[settings.SESSION_COOKIE_NAME]
                response = self.client.post("/complete/saml/", post_data, format="multipart")
                self.assertIn("code_verification_pending=1", response["Location"])
                self.assertEqual(self.client.session["code_based_verification_issued_at"], issued_at)
                self.assertEqual(mock_send.call_count, 1)
            response = self.client.post("/api/login/code-based-verification/", {"code": code, "email": ""})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

        self.assertEqual(self.client.session["_auth_user_backend"], "posthog.api.sso.MultitenantSAMLAuth")
        self.assertTrue(
            IdentityProviderEmailVerification.objects.filter(
                user=user,
                provider="saml",
                subject="engineering@posthog.com",
                email="engineering@posthog.com",
            ).exists()
        )
        self.assertTrue(IdentityProviderEmailVerification.objects.get(user=user).issuer.startswith("saml-v1:"))
        self.assertEqual(
            UserSocialAuth.objects.get(user=user, provider="saml").uid,
            f"{config.saml_relay_state}:engineering@posthog.com",
        )

        self.client.logout()
        with enable_code_sending() as mock_send:
            self.client.post("/complete/saml/", post_data, follow=True, format="multipart")
            self.assertFalse(mock_send.called)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

    @parameterized.expand(
        [("domain_only", "posthog.com"), ("missing_local_part", "@posthog.com"), ("multiple_at", "member@@posthog.com")]
    )
    @pytest.mark.disable_mock_code_based_verifier
    def test_saml_rejects_malformed_email_before_jit_provisioning(self, _name: str, email: str) -> None:
        from posthog.api.signup import social_create_user

        self._grant_saml()
        request = RequestFactory().get("/complete/saml/")
        request.session = self.client.session
        strategy = load_strategy(request)
        backend = MultitenantSAMLAuth(strategy, "/complete/saml/")
        config = self.organization_domain.saml_identity_provider_configs.get()
        with self.assertRaises(AuthFailed):
            backend.get_user_details({"idp_name": str(config.saml_relay_state), "attributes": {"email": [email]}})
        with self.assertRaises(AuthFailed):
            social_create_user(
                strategy=strategy,
                backend=backend,
                pipeline_index=0,
                request=request,
                details={"email": email, "fullname": "Example Member"},
                uid="example-subject",
            )
        self.assertFalse(User.objects.filter(email=email).exists())
        self.assertFalse(UserSocialAuth.objects.filter(uid="example-subject").exists())
        self.assertNotIn("_auth_user_id", request.session)

    @parameterized.expand([("missing_cookie", False), ("other_browser", True)])
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_first_saml_mailbox_proof_restarts_in_another_browser(self, _name: str, other_browser: bool) -> None:
        user = User.objects.create_user(email="engineering@posthog.com", first_name="Member", password=None)
        begin = self.client.get(
            "/login/saml/", {"email": "engineering@posthog.com", "next": "/settings/organization/authentication"}
        )
        relay_state = parse_qs(urlparse(begin["Location"]).query)["RelayState"][0]
        if other_browser:
            self.client.get("/login/saml/?email=engineering@posthog.com")
        else:
            del self.client.cookies[SAML_BROWSER_COOKIE]
        with open(os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"), encoding="utf_8") as fixture:
            saml_response = fixture.read()
        with enable_code_sending() as sent:
            response = self.client.post(
                "/complete/saml/", {"SAMLResponse": saml_response, "RelayState": relay_state}, format="multipart"
            )
        self.assertNotIn("code_verification_pending", response["Location"])
        self.assertEqual(urlparse(response["Location"]).path, "/login/saml/")
        self.assertEqual(
            parse_qs(urlparse(response["Location"]).query)["next"], ["/settings/organization/authentication"]
        )
        self.assertFalse(sent.called)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=user).exists())
        self.assertFalse(IdentityProviderEmailVerification.objects.filter(user=user).exists())

    @parameterized.expand([("other_browser",), ("expired",), ("certificate",), ("issuer",)])
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_saml_rejects_a_foreign_or_expired_partial(self, reason: str) -> None:
        user = User.objects.create_user(email="engineering@posthog.com", first_name="Member", password=None)
        with open(os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"), encoding="utf_8") as fixture:
            saml_response = fixture.read()
        with enable_code_sending(), time_machine.travel("2021-08-25T22:09:14.252Z", tick=False) as clock:
            other_client = APIClient()
            clients = [self.client, other_client] if reason == "other_browser" else [self.client]
            for client in clients:
                begin = client.get("/login/saml/?email=engineering@posthog.com")
                relay_state = parse_qs(urlparse(begin["Location"]).query)["RelayState"][0]
                client.post(
                    "/complete/saml/", {"SAMLResponse": saml_response, "RelayState": relay_state}, format="multipart"
                )
            if reason == "expired":
                clock.shift(datetime.timedelta(seconds=IDP_AUTHENTICATION_TTL_SECONDS + 1))
            if reason in ("certificate", "issuer"):
                config = self.organization_domain.saml_identity_provider_configs.get()
                field = "saml_x509_cert" if reason == "certificate" else "saml_entity_id"
                setattr(config, field, "example-replacement")
                config.save(update_fields=[field])
                partial = Partial.objects.get(token=self.client.session["partial_pipeline_token"])
                request = RequestFactory().get("/complete/saml/")
                request.session = self.client.session
                identity = _identity_provider_identity(
                    MultitenantSAMLAuth(load_strategy(request), "/complete/saml/"),
                    partial.data["kwargs"]["details"],
                    partial.data["kwargs"]["response"],
                )
                assert identity is not None
                IdentityProviderEmailVerification.objects.create(
                    user=user,
                    provider="saml",
                    issuer=identity.issuer,
                    subject=identity.subject,
                    email=user.email,
                    target_email=user.email,
                )
            token = (
                other_client.session["partial_pipeline_token"]
                if reason == "other_browser"
                else self.client.session["partial_pipeline_token"]
            )
            response = self.client.get("/complete/saml/", {"partial_token": token})
        self.assertIn("oauth_state_invalid", response["Location"])
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(provider="saml").exists())

    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_saml_relay_state_cannot_restore_another_browsers_session(self) -> None:
        User.objects.create_user(email="engineering@posthog.com", first_name="Member", password=None)
        self.client.logout()
        other_client = APIClient()
        with open(os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"), encoding="utf_8") as fixture:
            saml_response = fixture.read()
        with enable_code_sending():
            begin = other_client.get("/login/saml/?email=engineering@posthog.com")
            relay_state = parse_qs(urlparse(begin["Location"]).query)["RelayState"][0]
            other_client.post(
                "/complete/saml/", {"SAMLResponse": saml_response, "RelayState": relay_state}, format="multipart"
            )
            foreign_session = other_client.session.session_key
            config = self.organization_domain.saml_identity_provider_configs.get()
            response = self.client.post(
                "/complete/saml/",
                {
                    "SAMLResponse": saml_response,
                    "RelayState": json.dumps({"idp": str(config.saml_relay_state), "psa_session_id": foreign_session}),
                },
                format="multipart",
            )
        self.assertEqual(urlparse(response["Location"]).path, "/login/saml/")
        self.assertNotEqual(self.client.session.session_key, foreign_session)
        self.assertNotIn(CODE_BASED_VERIFICATION_SSO_SESSION_KEY, self.client.session)
        self.assertNotIn("_auth_user_id", self.client.session)

    @parameterized.expand([("short_entity_id", False), ("maximum_entity_id", True)])
    @pytest.mark.disable_mock_code_based_verifier
    def test_saml_certificate_change_requires_a_new_mailbox_proof(self, _name: str, maximum_entity_id: bool) -> None:
        user = User.objects.create_user(email="owner@example.net", first_name="Member", password=None)
        config = self.organization_domain.saml_identity_provider_configs.get()
        if maximum_entity_id:
            config.saml_entity_id = "urn:" + "x" * 508
            config.save(update_fields=["saml_entity_id"])
        asserted_email = "engineering@posthog.com"
        UserSocialAuth.objects.create(user=user, provider="saml", uid=f"{config.saml_relay_state}:{asserted_email}")
        request = RequestFactory().get("/complete/saml/")
        request.session = self.client.session
        strategy = load_strategy(request)
        backend = MultitenantSAMLAuth(strategy, "/complete/saml/")
        response = {"idp_name": str(config.saml_relay_state), "attributes": {"name_id": [asserted_email]}}
        identity = _identity_provider_identity(backend, {"email": asserted_email}, response)
        assert identity is not None
        IdentityProviderEmailVerification.objects.create(
            user=user,
            provider=identity.provider,
            issuer=identity.issuer,
            subject=identity.subject,
            email=asserted_email,
            target_email=user.email.strip().lower(),
        )
        arguments = {
            "strategy": strategy,
            "backend": backend,
            "uid": f"{config.saml_relay_state}:{asserted_email}",
            "user": user,
            "details": {"email": asserted_email},
            "response": response,
            "current_partial": SimpleNamespace(token="example-partial"),
            "idp_authenticated_at": int(timezone.now().timestamp()),
            "saml_browser_verified": True,
        }
        self.assertIsNone(social_require_idp_email_verification(**arguments))
        backend.get_idp(config)
        config.saml_x509_cert = "another-signing-certificate"
        config.save(update_fields=["saml_x509_cert"])
        self.assertEqual(_identity_provider_identity(backend, {"email": asserted_email}, response), identity)
        arguments["backend"] = MultitenantSAMLAuth(strategy, "/complete/saml/")
        with enable_code_sending() as sent:
            result = social_require_idp_email_verification(**arguments)
        assert result is not None
        self.assertIn("code_verification_pending=1", result["Location"])
        self.assertEqual(sent.call_args.kwargs["to_email"], user.email)
        self.assertIn(urlencode({"email": user.email}), result["Location"])
        self.assertNotEqual(request.session[CODE_BASED_VERIFICATION_SSO_SESSION_KEY]["issuer"], identity.issuer)

    @parameterized.expand(
        [
            # Azure AD / Entra omits RelayState entirely for IdP-initiated SSO.
            ("no_relay_state", None, False, False),
            # Other IdPs send their own RelayState (e.g. an app launch URL) that isn't our UUID.
            ("url_relay_state", "https://idp.hogflix.io/saml/launch", False, False),
            ("linked_account_mailbox", None, True, False),
            ("overlapping_domains", None, False, True),
        ]
    )
    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)  # Ensures the SAML timestamp validation passes
    def test_can_login_with_idp_initiated_saml(
        self, _name: str, relay_state: str | None, linked_account: bool, overlapping_domains: bool
    ) -> None:
        # IdP-initiated assertions don't carry the OrganizationDomain UUID in RelayState, so we
        # route to the tenant via the assertion's <Issuer> instead of rejecting it as "Invalid
        # RelayState". The fixture's Issuer matches the linked IdP config's saml_entity_id.
        user = User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))
        if overlapping_domains:
            config = self.organization_domain.saml_identity_provider_configs.get()
            IdentityProviderConfig.objects.create(
                organization=self.organization,
                config_scope="saml",
                domain_scope="all",
                saml_entity_id="https://other-idp.example.com",
                saml_acs_url=config.saml_acs_url,
                saml_x509_cert=config.saml_x509_cert,
            )
        if linked_account:
            config = self.organization_domain.saml_identity_provider_configs.get()
            user.email = "owner@example.net"
            user.save()
            UserSocialAuth.objects.create(
                user=user, provider="saml", uid=f"{config.saml_relay_state}:engineering@posthog.com"
            )

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        # No SP-initiated request preceded this, so there is no PostHog-issued RelayState and no
        # saml_state in the session — exactly the IdP-initiated case.
        post_data = {"SAMLResponse": saml_response}
        if relay_state is not None:
            post_data["RelayState"] = relay_state

        with enable_code_sending() as sent:
            response = self.client.post("/complete/saml/", post_data, format="multipart")
            self.assertEqual(urlparse(response["Location"]).path, "/login/saml/")
            self.assertEqual(parse_qs(urlparse(response["Location"]).query)["email"], ["engineering@posthog.com"])
            self.assertFalse(sent.called)
            self.assertNotIn("_auth_user_id", self.client.session)
            initiate = self.client.get(response["Location"])
            self.assertIn("SAMLRequest=", initiate["Location"])
            bound_state = parse_qs(urlparse(initiate["Location"]).query)["RelayState"][0]
            self.assertIn(SAML_BROWSER_COOKIE, initiate.cookies)
            response = self.client.post("/complete/saml/", {**post_data, "RelayState": bound_state}, format="multipart")
            self.assertIn("code_verification_pending=1", response["Location"])
            self.assertEqual(sent.call_args.kwargs["to_email"], user.email)
            response = self.client.post("/api/login/code-based-verification/", {"code": sent.call_args.args[1]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

        self.client.logout()
        with enable_code_sending() as sent:
            response = self.client.post("/complete/saml/", post_data, format="multipart")
        self.assertEqual(response["Location"], "/")
        self.assertFalse(sent.called)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)  # Ensures the SAML timestamp validation passes
    def test_saml_login_redirects_to_next_url_from_relay_state(self):
        # End-to-end counterpart to test_saml_flow_carries_next_url_in_relay_state: the opaque
        # RelayState the IdP echoes back must resolve to the state stored before the redirect and
        # land the user on `next` rather than `/`, since the SameSite=Lax session cookie is dropped
        # on this cross-site POST.
        User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))

        initiate = self.client.get(
            "/login/saml/?email=engineering@posthog.com&next=/settings/organization/authentication"
        )
        relay_state = parse_qs(urlparse(initiate.headers["Location"]).query)["RelayState"][0]
        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"), encoding="utf_8") as f:
            saml_response = f.read()

        response = self.client.post(
            "/complete/saml/",
            {"SAMLResponse": saml_response, "RelayState": relay_state},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response.headers["Location"], "/settings/organization/authentication")

    def test_relay_state_parses_when_redis_is_unavailable(self):
        # A Redis outage must not turn a SAML callback into a 500: the legacy payload needs no cache,
        # and a value that misses the cache keeps routing through the base parser.
        auth = object.__new__(MultitenantSAMLAuth)
        legacy = {"idp": str(self.organization_domain.id), "next": "/settings/organization/authentication"}

        with patch("posthog.api.sso.get_client", side_effect=redis_exceptions.ConnectionError("down")):
            self.assertEqual(auth.parse_relay_state(json.dumps(legacy)), legacy)
            self.assertEqual(
                auth.parse_relay_state("https://idp.hogflix.io/launch"), {"idp": "https://idp.hogflix.io/launch"}
            )

    def test_relay_state_parses_when_the_cached_value_is_not_json(self):
        # A relay state outlives its cache entry and arrives back as a bare UUID, which is not JSON.
        # Anything unreadable there must fall through to the base parser instead of raising.
        auth = object.__new__(MultitenantSAMLAuth)
        key = "0b5f9c4e-2f1f-4b1d-9d3e-6f1c2a4b5c6d"
        get_client().setex(f"saml_relay_state:{key}", 60, "not json")
        self.assertEqual(auth.parse_relay_state(key), {"idp": key})

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)  # Ensures the SAML timestamp validation passes
    def test_saml_login_accepts_a_json_relay_state_from_a_login_started_before_a_deploy(self):
        # A login started on the previous release comes back with the JSON RelayState that release
        # sent, so a deploy mid-flight must not strand the user.
        User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))

        self.client.get("/login/saml/?email=engineering@posthog.com&next=/settings/organization/authentication")
        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"), encoding="utf_8") as f:
            saml_response = f.read()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": json.dumps(
                    {"idp": str(self.organization_domain.id), "next": "/settings/organization/authentication"}
                ),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response.headers["Location"], "/settings/organization/authentication")

    @pytest.mark.disable_mock_code_based_verifier
    @time_machine.travel("2021-08-25T23:37:55.345Z", tick=False)
    def test_saml_jit_provisioning_and_assertion_with_different_attribute_names(self):
        """
        Tests JIT provisioning for creating a user account on the fly.
        In addition, tests that the user can log in when the SAML response contains attribute names in one of their alternative forms.
        For example in this case we receive the user's first name at `urn:oid:2.5.4.42` instead of `first_name`.
        """

        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        relay_state = parse_qs(urlparse(response["Location"]).query)["RelayState"][0]

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response_alt_attribute_names"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        user_count = User.objects.count()

        with enable_code_sending() as mock_send:
            response = self.client.post(
                "/complete/saml/",
                {
                    "SAMLResponse": saml_response,
                    "RelayState": relay_state,
                },
                format="multipart",
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn("code_verification_pending=1", response["Location"])

        # User is created
        self.assertEqual(User.objects.count(), user_count + 1)
        user = cast(User, User.objects.last())
        self.assertEqual(user.first_name, "PostHog Engineering")
        self.assertEqual(user.email, "engineering@posthog.com")
        self.assertFalse(user.organization_memberships.exists())

        self.assertFalse(user.is_email_verified)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(UserSocialAuth.objects.filter(user=user, provider="saml").exists())

        response = self.client.post("/api/login/code-based-verification/", {"code": mock_send.call_args.args[1]})
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_email_verified)
        self.assertEqual(user.first_name, "PostHog")
        self.assertEqual(user.organization, self.organization)
        self.assertEqual(user.team, self.team)
        self.assertEqual(user.organization_memberships.get().level, OrganizationMembership.Level.MEMBER)
        self.assertEqual(self.client.session["_auth_user_id"], str(user.pk))

    @time_machine.travel("2021-08-25T23:37:55.345Z", tick=False)
    def test_saml_jit_provisioning_with_case_insensitive_domain(self):
        """
        Tests that JIT provisioning works with case-insensitive domain matching.
        This verifies that users with email domains that differ only in case from
        the verified domain in the system can still be provisioned automatically.
        """

        # Create a new domain with uppercase characters
        original_domain = self.organization_domain.domain
        uppercase_email = f"engineering@{original_domain.upper()}"

        response = self.client.get(f"/login/saml/?email={uppercase_email}")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response_alt_attribute_names"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        user_count = User.objects.count()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(self.organization_domain.id),
            },
            format="multipart",
            follow=True,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(response, "/")  # redirect to the home page

        # User is created despite the case difference in domain
        self.assertEqual(User.objects.count(), user_count + 1)
        user = cast(User, User.objects.last())
        self.assertEqual(user.email, uppercase_email.lower())  # The SSO middleware will make this lowercase
        self.assertEqual(user.organization, self.organization)
        self.assertEqual(user.team, self.team)
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(
            cast(OrganizationMembership, user.organization_memberships.first()).level,
            OrganizationMembership.Level.MEMBER,
        )

        _session = self.client.session
        self.assertEqual(_session.get("_auth_user_id"), str(user.pk))

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_cannot_login_with_improperly_signed_payload(self):
        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        config.saml_x509_cert = """MIIDPjCCAiYCCQC864/0fftWQTANBgkqhkiG9w0BAQsFADBhMQswCQYDVQQGEwJV
UzELMAkGA1UECAwCVVMxCzAJBgNVBAcMAlVTMQswCQYDVQQKDAJVUzELMAkGA1UE
CwwCVVMxCzAJBgNVBAMMAlVTMREwDwYJKoZIhvcNAQkBFgJVUzAeFw0yMTA4MjYw
MDAxMzNaFw0zMTA4MjYwMDAxMzNaMGExCzAJBgNVBAYTAlVTMQswCQYDVQQIDAJV
UzELMAkGA1UEBwwCVVMxCzAJBgNVBAoMAlVTMQswCQYDVQQLDAJVUzELMAkGA1UE
AwwCVVMxETAPBgkqhkiG9w0BCQEWAlVTMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A
MIIBCgKCAQEA25s1++GpP9vcXKJ+SN/xdlvPYLir3yMZd/bRfolygQ4BbuzCbqKv
04AGzKfwV11HXxjtQAU/KDtXuVRa+3vZroWcK01GL1C1aH/x0Q2Wy4XZ8Ooi7NlF
MME6vbCIBmXuo4TNouE/VFTz6ntwDNopIdlGDq4M60tFeoT99eDD4OhoCSaIo0aH
2s14CzF0sec3W742yuMHCVyTDrxFzkjMel/CdoNzysvwrqvkGYtLYJn2GSUIoCpG
y6N5CaVkNpAinNSeHKP9qN/z9hSsDNgz0QuTwZ2BxfDWtwJmRJzdQ3Oeq6RlniNY
BBI71zpuQhPeAlyoBg0wG+2ikiCllGug7wIDAQABMA0GCSqGSIb3DQEBCwUAA4IB
AQB8ytXAmU4oYjANiEJVVO5LZUCx3OrY/P1OX73eoXi624yj7xvhaa7whlk1SSL/
2ks8NZNLBFJbUwShdpzR2X+7AlvsLHmodAMq2Oj5x8O+mFB/6DBl0r40NAAsuzVw
2shE4kRi4RXVB0KiyBuExry5YSVTUu8spG4/oTQYJNZFZoSfsHS2mTyprBqqca1j
yh4jGarFborxwACgg6fCiMbHVq8qlcSkRvSW03u89s3Y4mxhMX3F4AZb56ddyfMk
LERK8jfXCMVmWPTy830CtQaZX2AJyBwHG4ElP2BOZNbFAvGzrKaBmK2Ym/OJxkhx
YotAcSbU3p5bzd11wpyebYHB"""
        config.save()

        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        user_count = User.objects.count()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(self.organization_domain.id),
            },
            format="multipart",
            follow=False,
        )

        self._assert_saml_login_social_failure_redirect(response, "Signature validation failed. SAML Response rejected")

        self.assertEqual(User.objects.count(), user_count)

        # Test logged in request fails
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_cannot_signup_with_saml_if_jit_provisioning_is_disabled(self):
        self.organization_domain.jit_provisioning_enabled = False
        self.organization_domain.save()

        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        user_count = User.objects.count()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(self.organization_domain.id),
            },
            format="multipart",
            follow=True,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(response, "/login?error_code=jit_not_enabled")  # show the appropriate login error

        # User is created
        self.assertEqual(User.objects.count(), user_count)

        # Test logged in request fails
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @time_machine.travel("2021-08-25T23:53:51.000Z", tick=False)
    def test_cannot_create_account_without_first_name_in_payload(self):
        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response_no_first_name"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        user_count = User.objects.count()

        with self.assertRaises(ValidationError) as e:
            response = self.client.post(
                "/complete/saml/",
                {
                    "SAMLResponse": saml_response,
                    "RelayState": str(self.organization_domain.id),
                },
                format="multipart",
                follow=True,
            )

        self.assertEqual(
            str(e.exception),
            "{'name': ['This field is required and was not provided by the IdP.']}",
        )

        self.assertEqual(User.objects.count(), user_count)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_cannot_login_with_saml_on_unverified_domain(self):
        User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))

        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        # Note we "unverify" the domain after the initial request because we want to test the actual login process (not SAML initiation)
        self.organization_domain.verified_at = None
        self.organization_domain.save()

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(self.organization_domain.id),
            },
            follow=False,
            format="multipart",
        )

        self._assert_saml_login_social_failure_redirect(
            response,
            "Authentication request is invalid. Invalid RelayState.",
        )

        # Assert user is not logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_saml_can_be_enforced(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.SAML, "name": AvailableFeature.SAML},
            {"key": AvailableFeature.SSO_ENFORCEMENT, "name": AvailableFeature.SSO_ENFORCEMENT},
        ]
        self.organization.save()
        User.objects.create_and_join(
            organization=self.organization,
            email="engineering@posthog.com",
            password=self.CONFIG_PASSWORD,
        )

        # Can log in regularly with SAML configured
        response = self.client.post(
            "/api/login",
            {"email": "engineering@posthog.com", "password": self.CONFIG_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"success": True})

        # Forcing only SAML disables regular API password login
        self.organization_domain.sso_enforcement = "saml"
        self.organization_domain.save()
        response = self.client.post(
            "/api/login",
            {"email": "engineering@posthog.com", "password": self.CONFIG_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "sso_enforced",
                "detail": "You can only login with SSO for this account (saml).",
                "attr": None,
            },
        )

        # Login precheck returns SAML info
        response = self.client.post("/api/login/precheck", {"email": "engineering@posthog.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "sso_enforcement": "saml",
                "saml_available": True,
                "oidc_available": False,
                "webauthn_credentials": [],
                "account_exists": True,
                "password_login_available": True,
                "social_providers": [],
            },
        )

        config = self.organization_domain.saml_identity_provider_configs.first()
        assert config is not None
        config.saml_x509_cert = ""
        config.save()

        response = self.client.post("/api/login/precheck", {"email": "engineering@posthog.com"})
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

    def test_cannot_use_saml_without_enterprise_license(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.SSO_ENFORCEMENT, "name": AvailableFeature.SSO_ENFORCEMENT}
        ]
        self.organization.save()

        # Enforcement is ignored
        self.organization_domain.sso_enforcement = "saml"
        self.organization_domain.save()
        response = self.client.post("/api/login/precheck", {"email": self.CONFIG_EMAIL})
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

        # Cannot start SAML flow - sso_login catches AuthFailed and redirects
        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertRedirects(response, "/login?error_code=improperly_configured_sso", fetch_redirect_response=False)

        # Attempting to use SAML fails
        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(self.organization_domain.id),
            },
            follow=False,
            format="multipart",
        )

        self._assert_saml_login_social_failure_redirect(
            response,
            "Your organization does not have the required license to use SAML.",
        )

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_saml_login_rejects_email_domain_not_matching_organization_domain(self):
        from posthog.models import Organization

        User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))

        other_org = Organization.objects.create(name="Other Org")
        other_org.available_product_features = [{"key": AvailableFeature.SAML, "name": AvailableFeature.SAML}]
        other_org.save()

        other_domain = OrganizationDomain.objects.create(
            domain="other.com",
            verified_at=timezone.now(),
            organization=other_org,
            jit_provisioning_enabled=True,
        )
        my_config = self.organization_domain.saml_identity_provider_configs.first()
        assert my_config is not None
        other_config = IdentityProviderConfig.objects.create(
            organization=other_org,
            saml_entity_id=my_config.saml_entity_id,
            saml_acs_url=my_config.saml_acs_url,
            saml_x509_cert=my_config.saml_x509_cert,
        )
        LinkedIdentityProviderConfig.objects.create(
            organization_domain=other_domain, identity_provider_config=other_config
        )

        response = self.client.get("/login/saml/?email=engineering@posthog.com")
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(other_config.saml_relay_state),
            },
            follow=False,
            format="multipart",
        )

        self._assert_saml_login_social_failure_redirect(response, "does not match the configured domain")

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @time_machine.travel("2021-08-25T22:09:14.252Z", tick=False)
    def test_saml_login_rejects_a_response_with_an_xslt_transform(self):
        User.objects.create(email="engineering@posthog.com", distinct_id=str(uuid.uuid4()))
        config = self.organization_domain.saml_identity_provider_configs.get()

        with _captured_stderr_fd() as stderr:
            response = self.client.post(
                "/complete/saml/",
                {
                    "SAMLResponse": _forged_saml_response(_with_first_reference_transforms(SAML_XSLT_TRANSFORM)),
                    "RelayState": str(config.saml_relay_state),
                },
                format="multipart",
            )
            self.assertNotIn(SAML_XSLT_MARKER, stderr())

        self._assert_saml_login_social_failure_redirect(response, "SAML response is invalid.")
        self.assertNotIn("_auth_user_id", self.client.session)

    # Remove after we figure out saml / xmlsec issues
    # Test login with SAML on dev prod before removing
    def test_xmlsec_and_lxml(self):
        import lxml
        import xmlsec

        assert "1.3.18" == cast(str, getattr(xmlsec, "__version__", None))
        assert "6.0.2" == lxml.__version__


class TestSAMLSignatureScreen(SimpleTestCase):
    @staticmethod
    def _example_idp_key_and_cert() -> tuple[str, str]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.example.com")])
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256())
        )
        key_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()

    @parameterized.expand(
        [
            ("xslt", _with_first_reference_transforms(SAML_XSLT_TRANSFORM)),
            (
                "xpath",
                _with_first_reference_transforms(
                    '<ds:Transform Algorithm="http://www.w3.org/TR/1999/REC-xpath-19991116">'
                    "<ds:XPath>count(//node()) &gt; 0</ds:XPath></ds:Transform>"
                ),
            ),
            ("file_reference", lambda xml: xml.replace('URI="#', 'URI="file:///etc/hostname#', 1)),
            (
                "retrieval_method",
                lambda xml: xml.replace("<ds:KeyInfo>", '<ds:KeyInfo><ds:RetrievalMethod URI="#example"/>', 1),
            ),
            (
                "second_reference_with_xpointer",
                lambda xml: xml.replace(
                    "</ds:Reference>",
                    '</ds:Reference><ds:Reference URI="#xpointer(//*)">'
                    '<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>'
                    "<ds:DigestValue>AAAA</ds:DigestValue></ds:Reference>",
                    1,
                ),
            ),
            ("xpointer_reference", lambda xml: xml.replace('URI="#', 'URI="#xpointer(//*)#', 1)),
            ("barename_with_quote", lambda xml: xml.replace('URI="#', "URI=\"#x')|//*|id('", 1)),
            (
                "namespaced_reference_uri",
                lambda xml: xml.replace('URI="#', 'xmlns:x="urn:x" x:URI="#xpointer(//*)" URI="#', 1),
            ),
            (
                "namespaced_transform_algorithm",
                lambda xml: xml.replace(
                    "<ds:Transform Algorithm=",
                    '<ds:Transform xmlns:x="urn:x" x:Algorithm="http://www.w3.org/TR/1999/REC-xslt-19991116" Algorithm=',
                    1,
                ),
            ),
            ("namespaced_id", lambda xml: xml.replace(' ID="', ' xmlns:x="urn:x" x:ID="_other" ID="', 1)),
            ("xml_id", lambda xml: xml.replace("<ds:Signature ", '<ds:Signature xml:id="_planted" ', 1)),
            (
                "oversized_response",
                lambda xml: xml.replace("</saml2p:Response>", f"<!--{'x' * 2_000_000}--></saml2p:Response>"),
            ),
        ]
    )
    def test_screen_rejects_forged_signatures(self, _name: str, forge: Callable[[str], str]) -> None:
        self.assertIsNotNone(screen_saml_response(_forged_saml_response(forge)))

    @parameterized.expand(
        [("saml_login_response",), ("saml_login_response_alt_attribute_names",), ("saml_login_response_no_first_name",)]
    )
    def test_screen_accepts_idp_responses(self, fixture: str) -> None:
        self.assertIsNone(screen_saml_response(base64.b64encode(_saml_fixture_xml(fixture).encode()).decode()))

    @parameterized.expand(
        [
            ("rsa_sha1", OneLogin_Saml2_Constants.RSA_SHA1, OneLogin_Saml2_Constants.SHA1, "_example_response"),
            ("rsa_sha256", OneLogin_Saml2_Constants.RSA_SHA256, OneLogin_Saml2_Constants.SHA256, "_example_response"),
            ("rsa_sha512", OneLogin_Saml2_Constants.RSA_SHA512, OneLogin_Saml2_Constants.SHA512, "_example_response"),
            ("non_ascii_id", OneLogin_Saml2_Constants.RSA_SHA256, OneLogin_Saml2_Constants.SHA256, "édition·1"),
        ]
    )
    def test_python3_saml_signed_response_passes_screen_and_xmlsec(
        self, _name: str, sign_algorithm: str, digest_algorithm: str, response_id: str
    ) -> None:
        key_pem, cert_pem = self._example_idp_key_and_cert()
        unsigned = (
            f'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" ID="{response_id}" Version="2.0">'
            '<saml:Issuer xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion">https://idp.example.com</saml:Issuer>'
            "</samlp:Response>"
        )
        signed = OneLogin_Saml2_Utils.add_sign(
            unsigned, key_pem, cert_pem, sign_algorithm=sign_algorithm, digest_algorithm=digest_algorithm
        )

        self.assertIsNone(screen_saml_response(base64.b64encode(signed).decode()))
        self.assertTrue(OneLogin_Saml2_Utils.validate_sign(signed, cert_pem, raise_exceptions=True))

    def test_xmlsec_refuses_an_xslt_transform_without_running_it(self) -> None:
        forged = _with_first_reference_transforms(SAML_XSLT_TRANSFORM)(_saml_fixture_xml())
        cert = re.search(r"<ds:X509Certificate>(.*?)</ds:X509Certificate>", forged, re.DOTALL)
        assert cert is not None

        with _captured_stderr_fd() as stderr:
            valid = OneLogin_Saml2_Utils.validate_sign(forged, OneLogin_Saml2_Utils.format_cert(cert.group(1)))
            self.assertNotIn(SAML_XSLT_MARKER, stderr())
        self.assertFalse(valid)


class TestCustomGoogleOAuth2(APILicensedTest):
    def setUp(self):
        super().setUp()
        self.google_oauth = CustomGoogleOAuth2()
        self.details = {"email": "test@posthog.com"}
        self.sub = "google-oauth2|123456789"

    def _mock_strategy(self, get_params: dict[str, str]) -> object:
        mock_strategy = type("MockStrategy", (), {})()
        mock_strategy.request_get = lambda: get_params
        mock_strategy.setting = lambda name, default=None, backend=None: default
        return mock_strategy

    def test_auth_extra_arguments_without_email(self):
        """Test that auth_extra_arguments returns base arguments when no email is provided."""
        self.google_oauth.strategy = self._mock_strategy({})  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        extra_args = self.google_oauth.auth_extra_arguments()

        self.assertEqual(extra_args["prompt"], "select_account")
        # Should only contain base arguments from parent class, no login_hint
        self.assertNotIn("login_hint", extra_args)

    def test_auth_extra_arguments_with_email(self):
        """Test that auth_extra_arguments adds login_hint when email is provided."""
        self.google_oauth.strategy = self._mock_strategy({"email": "test@posthog.com"})  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        extra_args = self.google_oauth.auth_extra_arguments()

        self.assertEqual(extra_args["login_hint"], "test@posthog.com")
        self.assertEqual(extra_args["prompt"], "select_account")

    def test_auth_extra_arguments_reauth_does_not_force_select_account(self):
        """Test that reauth flow does not force account picker prompt."""
        self.google_oauth.strategy = self._mock_strategy({"reauth": "true"})  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        extra_args = self.google_oauth.auth_extra_arguments()

        self.assertNotIn("prompt", extra_args)

    def test_auth_extra_arguments_preserves_existing_prompt(self):
        """Test that auth_extra_arguments appends select_account to existing prompt values."""
        self.google_oauth.strategy = self._mock_strategy({})  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

        with patch("posthog.api.sso.GoogleOAuth2.auth_extra_arguments", return_value={"prompt": "consent"}):
            extra_args = self.google_oauth.auth_extra_arguments()

        self.assertEqual(extra_args["prompt"], "consent select_account")

    def test_get_user_id_existing_user_with_sub(self):
        """Test that a user with sub as uid continues using that sub."""
        # Create user with sub as uid
        UserSocialAuth.objects.create(provider="google-oauth2", uid=self.sub, user=self.user)

        response = {"email": "test@posthog.com", "sub": self.sub}

        uid = self.google_oauth.get_user_id(self.details, response)

        self.assertEqual(uid, self.sub)
        # Verify no migration occurred (count should be 1)
        self.assertEqual(UserSocialAuth.objects.filter(provider="google-oauth2").count(), 1)
        # Verify uid is still sub
        self.assertEqual(UserSocialAuth.objects.get(provider="google-oauth2").uid, self.sub)

    def test_get_user_id_migrates_email_to_sub(self):
        """Test that a user with email as uid gets migrated to using sub."""
        # Create user with email as uid (legacy format)
        social_auth = UserSocialAuth.objects.create(provider="google-oauth2", uid="test@posthog.com", user=self.user)

        response = {"email": "test@posthog.com", "email_verified": True, "sub": self.sub}

        uid = self.google_oauth.get_user_id(self.details, response)

        self.assertEqual(uid, self.sub)
        # Verify the uid was updated
        social_auth.refresh_from_db()
        self.assertEqual(social_auth.uid, self.sub)

    @parameterized.expand([("unverified", False), ("claim_missing", None)])
    def test_get_user_id_does_not_migrate_legacy_uid_for_an_unverified_email(
        self, _name: str, email_verified: bool | None
    ) -> None:
        social_auth = UserSocialAuth.objects.create(provider="google-oauth2", uid="test@posthog.com", user=self.user)
        response: dict[str, Any] = {"email": "test@posthog.com", "sub": self.sub}
        if email_verified is not None:
            response["email_verified"] = email_verified

        with self.assertRaises(AuthFailed):
            self.google_oauth.get_user_id(self.details, response)

        social_auth.refresh_from_db()
        self.assertEqual(social_auth.uid, "test@posthog.com")

    def test_get_user_id_new_user_uses_sub(self):
        """Test that a new user gets sub as uid."""
        response = {"email": "test@posthog.com", "sub": self.sub}

        uid = self.google_oauth.get_user_id(self.details, response)

        self.assertEqual(uid, self.sub)
        # Verify no UserSocialAuth objects were created
        self.assertEqual(UserSocialAuth.objects.filter(provider="google-oauth2").count(), 0)

    def test_get_user_id_missing_sub_raises_error(self):
        """Test that missing sub in response raises ValueError."""
        response = {
            "email": "test@posthog.com",
            # no sub provided
        }

        with self.assertRaises(ValueError) as e:
            self.google_oauth.get_user_id(self.details, response)

        self.assertEqual(str(e.exception), "Google OAuth response missing 'sub' claim")


class TestSSOEnforcement(APILicensedTest):
    """Test SSO enforcement across different auth methods"""

    CONFIG_AUTO_LOGIN = False

    def setUp(self):
        super().setUp()
        # Create a user with the domain we'll be testing
        self.test_email = "test@testdomain.com"
        self.test_user = User.objects.create_and_join(self.organization, self.test_email, self.CONFIG_PASSWORD)

    @override_settings(**SAML_MOCK_SETTINGS, **GOOGLE_MOCK_SETTINGS)
    def test_cannot_use_social_auth_when_saml_is_required(self):
        """Test that Google OAuth2 fails when SAML is enforced"""
        from posthog.api.sso import social_auth_allowed

        # Create domain with SAML enforcement
        domain = OrganizationDomain.objects.create(
            domain="testdomain.com",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="saml",
        )
        config = IdentityProviderConfig.objects.create(
            organization=self.organization,
            config_scope="saml",
            domain_scope="all",
            saml_entity_id="https://idp.example.com",
            saml_acs_url="https://idp.example.com/saml",
            saml_x509_cert="test-certificate",
        )
        LinkedIdentityProviderConfig.objects.create(organization_domain=domain, identity_provider_config=config)

        # Test that Google OAuth2 is blocked
        with self.assertRaises(AuthFailed) as context:
            social_auth_allowed(
                backend=type("MockBackend", (), {"name": "google-oauth2"})(),
                details={"email": self.test_email},
                response={},
            )
        self.assertEqual(context.exception.args[0], "saml_sso_enforced")

        # Test that GitHub is also blocked
        with self.assertRaises(AuthFailed) as context:
            social_auth_allowed(
                backend=type("MockBackend", (), {"name": "github"})(), details={"email": self.test_email}, response={}
            )
        self.assertEqual(context.exception.args[0], "saml_sso_enforced")

    @override_settings(**SAML_MOCK_SETTINGS, **GOOGLE_MOCK_SETTINGS)
    def test_other_social_auth_blocked_with_google_enforcement(self):
        """Test other social auth methods are blocked, including saml, when Google is enforced"""
        from posthog.api.sso import social_auth_allowed

        OrganizationDomain.objects.create(
            domain="testdomain.com",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )

        # Test that GitHub auth is blocked
        with self.assertRaises(AuthFailed) as context:
            social_auth_allowed(
                backend=type("MockBackend", (), {"name": "github"})(), details={"email": self.test_email}, response={}
            )
        self.assertEqual(context.exception.args[0], "google_sso_enforced")

        # Test that SAML auth is blocked
        with self.assertRaises(AuthFailed) as context:
            social_auth_allowed(
                backend=type("MockBackend", (), {"name": "saml"})(),
                details={"email": self.test_email},
                response={},
            )
        self.assertEqual(context.exception.args[0], "google_sso_enforced")

        # Test that Google OAuth2 is allowed
        try:
            social_auth_allowed(
                backend=type("MockBackend", (), {"name": "google-oauth2"})(),
                details={"email": self.test_email},
                response={},
            )
        except AuthFailed:
            self.fail("Google OAuth2 should be allowed when Google OAuth2 is enforced")

    @time_machine.travel(
        "2021-08-25T22:09:14.252Z", tick=False
    )  # Same timestamp as other SAML tests using this fixture
    @override_settings(**SAML_MOCK_SETTINGS, **GOOGLE_MOCK_SETTINGS)
    def test_saml_auth_flow_blocked_when_google_oauth2_enforced(self):
        """Integration test: Verify SAML auth flow is blocked when Google OAuth2 is enforced"""

        org_domain_saml = OrganizationDomain.objects.create(
            domain="posthog.com",
            organization=self.organization,
            verified_at=timezone.now(),
            sso_enforcement="google-oauth2",
        )
        config = IdentityProviderConfig.objects.create(
            organization=self.organization,
            saml_entity_id="http://www.okta.com/exk1ijlhixJxpyEBZ5d7",
            saml_acs_url="https://my.posthog.app/complete/saml/",
            saml_x509_cert="""MIIDqDCCApCgAwIBAgIGAXtoc3o9MA0GCSqGSIb3DQEBCwUAMIGUMQswCQYDVQQGEwJVUzETMBEG
A1UECAwKQ2FsaWZvcm5pYTEWMBQGA1UEBwwNU2FuIEZyYW5jaXNjbzENMAsGA1UECgwET2t0YTEU
MBIGA1UECwwLU1NPUHJvdmlkZXIxFTATBgNVBAMMDGRldi0xMzU1NDU1NDEcMBoGCSqGSIb3DQEJ
ARYNaW5mb0Bva3RhLmNvbTAeFw0yMTA4MjExMTIyMjNaFw0zMTA4MjExMTIzMjNaMIGUMQswCQYD
VQQGEwJVUzETMBEGA1UECAwKQ2FsaWZvcm5pYTEWMBQGA1UEBwwNU2FuIEZyYW5jaXNjbzENMAsG
A1UECgwET2t0YTEUMBIGA1UECwwLU1NPUHJvdmlkZXIxFTATBgNVBAMMDGRldi0xMzU1NDU1NDEc
MBoGCSqGSIb3DQEJARYNaW5mb0Bva3RhLmNvbTCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoC
ggEBAMb1IcGzor7mGsGR0AsyzQaT0O9S1SVvdkG3z2duEU/I/a4fvaECm9xvVH7TY+RwwXcnkMst
+ZZJVkTtnUGLn0oSbcwJ1iJwWNOctaNlaJtPDLvJTJpFB857D2tU01/zPn8UpBebX8tJSIcvnvyO
Iblums97f9tlsI9GHqX5N1e1TxRg6FB2ba46mgb0EdzLtPxdYDVf8b5+V0EWp0fu5nbu5T4T+1Tq
IVj2F1xwFTdsHnzh7FP92ohRRl8WQuC1BjAJTagGmgtfxQk2MW0Ti7Dl0Ejcwcjp7ezbyOgWLBmA
fJ/Sg/MyEX11+4H+VQ8bGwIYtTM2Hc+W6gnhg4IdIfcCAwEAATANBgkqhkiG9w0BAQsFAAOCAQEA
Ef8AeVm+rbrDqil8GwZz/6mTeSHeJgsYZhJqCsaVkRPe03+NO93fRt28vlDQoz9alzA1I1ikjmfB
W/+x2dFPThR1/G4zGfF5pwU13gW1fse0/bO564f6LrmWYawL8SzwGbtelc9DxPN1X5g8Qk+j4DNm
jSjV4Oxsv3ogajnnGYGv22iBgS1qccK/cg41YkpgfP36HbiwA10xjUMv5zs97Ljep4ejp6yoKrGL
dcKmj4EG6bfcI3KY6wK46JoogXZdHDaFP+WOJNj/pJ165hYsYLcqkJktj/rEgGQmqAXWPOXHmFJb
5FPleoJTchctnzUw+QfmSsLWQ838/lUQsN7FsQ==""",
        )
        LinkedIdentityProviderConfig.objects.create(
            organization_domain=org_domain_saml, identity_provider_config=config
        )

        # Set the SAML state in session (required for SAML authentication)
        _session = self.client.session
        _session.update({"saml_state": "ONELOGIN_87856a50b5490e643b1ebef9cb5bf6e78225a3c6"})
        _session.save()

        with open(
            os.path.join(CURRENT_FOLDER, "fixtures/saml_login_response"),
            encoding="utf_8",
        ) as f:
            saml_response = f.read()

        # Attempt to complete SAML authentication
        # The SAML response contains test@posthog.com which has google-oauth2 enforcement
        response = self.client.post(
            "/complete/saml/",
            {
                "SAMLResponse": saml_response,
                "RelayState": str(org_domain_saml.id),
            },
            format="multipart",
            follow=False,  # Don't follow redirects so we can check the redirect URL
        )

        # Should be redirected to login with SSO enforcement error
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/login?error_code=google_sso_enforced", response.headers["Location"])
