import dataclasses
from contextlib import contextmanager
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import pytest
from unittest.mock import Mock, patch

from django.contrib.auth import SESSION_KEY
from django.core.cache import caches
from django.test import override_settings

from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework import status

from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.integration import Integration
from posthog.models.organization_integration import OrganizationIntegration
from posthog.test.plain_data_redis import redis_default_and_plain_data_caches

from ee.api.vercel.crypto import USED_TOKEN_CACHE_PREFIX, mark_token_used
from ee.api.vercel.types import VercelUserClaims
from ee.vercel.client import SSOTokenResponse


class TestConstants:
    AUTH_CODE = "test_auth_code"
    STATE = "test_state"
    EMAIL = "sso@example.com"
    BASE_SSO_PARAMS = {"mode": "sso", "code": AUTH_CODE, "state": STATE}


class MockFactory:
    @staticmethod
    def successful_sso_flow(installation_id: str, user_id: str = "sso_user_123"):
        return {
            "_validate_client_credentials": Mock(return_value=("test_client_id", "test_client_secret")),
            "_exchange_sso_token": Mock(return_value=Mock(id_token="mock_id_token", error=None)),
        }

    @staticmethod
    def missing_id_token():
        return {
            "_validate_client_credentials": Mock(return_value=("test_client_id", "test_client_secret")),
            "_exchange_sso_token": Mock(return_value=Mock(id_token=None, error=None)),
        }

    @staticmethod
    def token_exchange_returns_none():
        return {
            "_validate_client_credentials": Mock(return_value=("test_client_id", "test_client_secret")),
            "_exchange_sso_token": Mock(return_value=None),
        }

    @staticmethod
    def missing_credentials():
        from rest_framework.exceptions import NotFound

        return {
            "_validate_client_credentials": Mock(side_effect=NotFound("Missing credentials")),
        }


@contextmanager
def mock_vercel_integration(**overrides):
    defaults = MockFactory.successful_sso_flow("default_installation_id")
    defaults.update(overrides)

    with patch.multiple("ee.vercel.integration.VercelIntegration", **defaults):
        yield


@contextmanager
def mock_jwt_validation(claims):
    with patch("ee.api.authentication.VercelAuthentication._validate_jwt_token") as mock_jwt:
        mock_jwt.return_value = claims
        yield mock_jwt


class SSOTestHelper:
    @staticmethod
    def make_sso_request(client, endpoint_url, **extra_params):
        params = {**TestConstants.BASE_SSO_PARAMS, **extra_params}
        return client.get(endpoint_url, params)

    @staticmethod
    def assert_successful_redirect(response, expected_url="/"):
        assert response.status_code == status.HTTP_302_FOUND
        assert response.url == expected_url

    @staticmethod
    def assert_login_redirect(response, expected_continuation_params):
        """Assert that the response redirects to login with proper continuation URL"""
        assert response.status_code == status.HTTP_302_FOUND
        # The login redirect includes email, message, and next params
        assert response.url.startswith("/login?")
        assert "next=" in response.url or "next%3D" in response.url
        for param, value in expected_continuation_params.items():
            assert f"{param}={value}" in response.url or f"{param}%3D{value}" in response.url

    @staticmethod
    def assert_user_mapping_created(installation, user_id, user_pk):
        installation.refresh_from_db()
        user_mappings = installation.config.get("user_mappings", {})
        assert user_id in user_mappings
        assert user_mappings[user_id] == user_pk


# Sentinel value to distinguish between default email and explicit None
_DEFAULT_EMAIL = object()


def create_user_claims(installation_id: str, user_id: str = "sso_user_123", email=_DEFAULT_EMAIL) -> VercelUserClaims:
    # Use TestConstants.EMAIL as default, but allow explicit None for testing missing email scenarios
    resolved_email = TestConstants.EMAIL if email is _DEFAULT_EMAIL else email
    return VercelUserClaims(
        iss="https://marketplace.vercel.com",
        sub="account:test:user:sso",
        aud="test_audience",
        account_id="test_account",
        installation_id=installation_id,
        user_id=user_id,
        user_role="USER",
        type=None,
        user_avatar_url=None,
        user_email=resolved_email,
        user_name="SSO User",
        user_email_verified=True,
    )


@pytest.fixture(autouse=True)
def clear_vercel_cache():
    """Clear the Vercel SSO claims cache before each test to ensure isolation."""
    from django.core.cache import cache

    from ee.vercel.integration import VercelIntegration

    # Clear any cached claims for the test auth code
    cache_key = VercelIntegration._get_cache_key(TestConstants.AUTH_CODE)
    cache.delete(cache_key)
    yield
    # Clean up after the test as well
    cache.delete(cache_key)


@pytest.fixture
def sso_setup(db, client):
    sso_user = User.objects.create_user(email=TestConstants.EMAIL, password="testpass", first_name="SSO User")
    sso_organization = Organization.objects.create(name="SSO Test Org")
    sso_user.join(organization=sso_organization, level=OrganizationMembership.Level.MEMBER)

    sso_installation_id = "icfg_sso123456789012345678"
    sso_installation = OrganizationIntegration.objects.create(
        organization=sso_organization,
        kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL,
        integration_id=sso_installation_id,
        config={"billing_plan_id": "free", "scopes": ["read"]},
        created_by=sso_user,
    )

    return {
        "user": sso_user,
        "organization": sso_organization,
        "installation": sso_installation,
        "installation_id": sso_installation_id,
        "client": client,
        "url": "/login/vercel",
    }


class BaseSSOMockTest:
    """Base class for SSO tests requiring common mock patterns."""

    @pytest.fixture(autouse=True)
    def setup_mocks(self, sso_setup):
        """Automatically set up successful SSO mocks for inheriting test classes."""
        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])) as mock_jwt,
        ):
            yield mock_jwt


@pytest.fixture
def mock_sso_success(sso_setup):
    with (
        mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
        mock_jwt_validation(create_user_claims(sso_setup["installation_id"])) as mock_jwt,
    ):
        yield mock_jwt


class TestSSORedirectSuccess(BaseSSOMockTest):
    def test_sso_redirect_basic_success(self, sso_setup):
        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
        SSOTestHelper.assert_successful_redirect(response)

    def test_sso_redirect_with_billing_path(self, sso_setup):
        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], path="billing")
        SSOTestHelper.assert_successful_redirect(response, "/organization/billing/overview")

    def test_sso_redirect_with_custom_url(self, sso_setup):
        custom_url = "https://eu.posthog.com/dashboard"
        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], url=custom_url)
        SSOTestHelper.assert_successful_redirect(response, custom_url)

    @pytest.mark.parametrize("resource_in_installation_org", [True, False])
    def test_sso_redirect_with_resource_switching(self, sso_setup, resource_in_installation_org):
        if resource_in_installation_org:
            organization = sso_setup["organization"]
        else:
            organization = Organization.objects.create(name="Other Org")
            sso_setup["user"].join(organization=organization, level=OrganizationMembership.Level.MEMBER)
        team = Team.objects.create(organization=organization, name="SSO Test Team")
        resource = Integration.objects.create(
            team=team,
            kind=Integration.IntegrationKind.VERCEL,
            integration_id=str(team.pk),
            config={"productId": "posthog", "name": "SSO Test Resource"},
            created_by=sso_setup["user"],
        )

        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], resource_id=str(resource.pk))

        sso_setup["user"].refresh_from_db()
        if resource_in_installation_org:
            SSOTestHelper.assert_successful_redirect(response)
            assert sso_setup["user"].current_team == team
        else:
            assert response.status_code == status.HTTP_401_UNAUTHORIZED
            assert sso_setup["user"].current_team != team

    def test_sso_redirect_with_experimentation_item(self, sso_setup):
        from products.feature_flags.backend.models.feature_flag import FeatureFlag

        team = Team.objects.create(organization=sso_setup["organization"], name="Test Team")
        flag = FeatureFlag.objects.create(
            team=team,
            name="Test Flag",
            key="test-flag",
            created_by=sso_setup["user"],
        )

        response = SSOTestHelper.make_sso_request(
            sso_setup["client"], sso_setup["url"], experimentation_item_id=f"flag_{flag.id}"
        )
        SSOTestHelper.assert_successful_redirect(response, f"/project/{team.pk}/feature-flags/{flag.pk}")


class TestSSORedirectValidation:
    @pytest.mark.parametrize("missing_param", ["mode", "code", "state"])
    def test_sso_redirect_missing_required_params(self, sso_setup, missing_param):
        params = TestConstants.BASE_SSO_PARAMS.copy()
        del params[missing_param]
        response = sso_setup["client"].get(sso_setup["url"], params)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_sso_redirect_invalid_mode(self, sso_setup):
        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], mode="invalid")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_sso_redirect_rejects_invalid_path(self, sso_setup):
        """Invalid path values should be rejected with 400."""
        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], path="invalid_path")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize("path_value", ["billing", "usage", "support", "secrets", "onboarding"])
    def test_sso_redirect_accepts_valid_paths(self, path_value, sso_setup):
        """Valid path values should be accepted and redirect successfully."""
        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], path=path_value)
            assert response.status_code == status.HTTP_302_FOUND

    @pytest.mark.parametrize(
        "url_value",
        [
            "http://malicious.com/evil",
            "https://malicious.com/evil",
            "ftp://posthog.com/dashboard",
            "javascript:alert('xss')",
        ],
    )
    def test_sso_redirect_rejects_malicious_urls(self, url_value, sso_setup):
        response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], url=url_value)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_sso_redirect_with_empty_optional_params_returns_401(self, sso_setup):
        response = SSOTestHelper.make_sso_request(
            sso_setup["client"], sso_setup["url"], path="", url="", resource_id="", experimentation_item_id=""
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestSSORedirectFailures:
    def test_sso_redirect_when_credentials_missing(self, sso_setup):
        with mock_vercel_integration(**MockFactory.missing_credentials()):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_sso_redirect_when_token_exchange_fails(self, sso_setup):
        with (
            patch(
                "ee.vercel.integration.VercelIntegration._validate_client_credentials",
                return_value=("test_client_id", "test_client_secret"),
            ),
            patch(
                "ee.vercel.integration.VercelAPIClient.sso_token_exchange",
                return_value=SSOTokenResponse(access_token="", token_type="", error="invalid_code"),
            ),
            patch("ee.api.vercel.utils.requests.get") as jwks_fetch,
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            assert response.status_code == status.HTTP_401_UNAUTHORIZED
            jwks_fetch.assert_not_called()

    def test_sso_redirect_when_token_exchange_returns_none(self, sso_setup):
        with mock_vercel_integration(**MockFactory.token_exchange_returns_none()):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_sso_redirect_when_id_token_missing(self, sso_setup):
        with mock_vercel_integration(**MockFactory.missing_id_token()):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_sso_redirect_when_jwt_validation_fails(self, sso_setup):
        from jwt import InvalidTokenError

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            patch("ee.api.authentication.VercelAuthentication._validate_jwt_token") as mock_jwt,
        ):
            mock_jwt.side_effect = InvalidTokenError("Invalid token")

            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_sso_redirect_when_user_email_missing_from_claims(self, sso_setup):
        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"], email=None)),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestSSOUserMapping:
    @pytest.mark.parametrize(
        ("email_verified", "email"), [(True, "sso@example.com"), (False, "sso@example.com"), (True, "SSO@EXAMPLE.COM")]
    )
    def test_sso_redirect_links_existing_user_only_with_verified_email(
        self, sso_setup, email_verified: bool, email: str
    ) -> None:
        sso_setup["user"].set_unusable_password()
        sso_setup["user"].save()
        claims = create_user_claims(sso_setup["installation_id"], "new_sso_user_456", email=email)
        claims.user_email_verified = email_verified

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(claims),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])

        if email_verified:
            SSOTestHelper.assert_successful_redirect(response)
            assert sso_setup["client"].session[SESSION_KEY] == str(sso_setup["user"].pk)
            SSOTestHelper.assert_user_mapping_created(
                sso_setup["installation"], "new_sso_user_456", sso_setup["user"].pk
            )
        else:
            SSOTestHelper.assert_login_redirect(
                response, {"mode": "sso", "code": "test_auth_code", "state": "test_state"}
            )
            assert SESSION_KEY not in sso_setup["client"].session
            sso_setup["installation"].refresh_from_db()
            user_mappings = sso_setup["installation"].config.get("user_mappings", {})
            assert "new_sso_user_456" not in user_mappings

    def test_sso_redirect_reuses_existing_user_mapping(self, sso_setup):
        """
        When a user with an existing mapping authenticates via SSO, the system should:
        1. Find the existing user mapping
        2. Reuse the existing association
        3. Successfully authenticate the user
        """
        sso_setup["installation"].config["user_mappings"] = {"existing_user_123": sso_setup["user"].pk}
        sso_setup["installation"].save()

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"], "existing_user_123")),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            SSOTestHelper.assert_successful_redirect(response)
            SSOTestHelper.assert_user_mapping_created(
                sso_setup["installation"], "existing_user_123", sso_setup["user"].pk
            )

    def test_sso_redirect_sends_a_blocked_account_to_login_without_a_session(self, sso_setup):
        sso_setup["installation"].config["user_mappings"] = {"existing_user_123": sso_setup["user"].pk}
        sso_setup["installation"].save()

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"], "existing_user_123")),
            patch("ee.vercel.integration.account_refused", return_value=True),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])

        SSOTestHelper.assert_successful_redirect(response, "/login?error_code=access_blocked")
        assert "_auth_user_id" not in sso_setup["client"].session

    def test_sso_redirect_sends_a_mapped_user_with_another_email_to_login_without_an_email(self, sso_setup):
        sso_setup["installation"].config["user_mappings"] = {"existing_user_123": sso_setup["user"].pk}
        sso_setup["installation"].save()
        claims = create_user_claims(sso_setup["installation_id"], "existing_user_123", email="vercel-only@example.com")

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(claims),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])

        SSOTestHelper.assert_login_redirect(response, {"mode": "sso", "code": "test_auth_code", "state": "test_state"})
        assert "email" not in parse_qs(urlparse(response.url).query)

    @pytest.mark.parametrize("requires_login", [False, True])
    def test_sso_redirect_cleans_up_stale_user_mapping(self, sso_setup, requires_login: bool) -> None:
        if requires_login:
            TOTPDevice.objects.create(user=sso_setup["user"], name="default", confirmed=True)
        deleted_user_pk = 99999
        sso_setup["installation"].config["user_mappings"] = {"stale_user_123": deleted_user_pk}
        sso_setup["installation"].save()

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"], "stale_user_123")),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
        if requires_login:
            SSOTestHelper.assert_login_redirect(response, {"code": TestConstants.AUTH_CODE})
            sso_setup["client"].force_login(sso_setup["user"])
            response = sso_setup["client"].get("/login/vercel/continue", TestConstants.BASE_SSO_PARAMS)

        SSOTestHelper.assert_successful_redirect(response)
        SSOTestHelper.assert_user_mapping_created(sso_setup["installation"], "stale_user_123", sso_setup["user"].pk)


class TestSSOOrganizationHandling:
    @pytest.mark.parametrize("email_verified", [True, False])
    def test_sso_redirect_adds_new_user_to_organization(self, sso_setup, email_verified: bool) -> None:
        new_user_email = "newuser@example.com"
        claims = create_user_claims(sso_setup["installation_id"], "brand_new_user", new_user_email)
        claims.user_email_verified = email_verified

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(claims),
            patch("posthog.api.email_verification.send_email_verification_code") as mock_send_email,
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])

        new_user = User.objects.get(email=new_user_email)
        assert OrganizationMembership.objects.filter(user=new_user, organization=sso_setup["organization"]).exists()
        SSOTestHelper.assert_user_mapping_created(sso_setup["installation"], "brand_new_user", new_user.pk)
        if email_verified:
            SSOTestHelper.assert_successful_redirect(response)
            assert sso_setup["client"].session[SESSION_KEY] == str(new_user.pk)
        else:
            SSOTestHelper.assert_successful_redirect(
                response, f"/verify_email/{new_user.uuid}?reason=vercel_sso&next=%2F"
            )
            assert SESSION_KEY not in sso_setup["client"].session
            assert mock_send_email.call_args.args[0] == new_user.pk

    def test_sso_redirect_handles_user_with_multiple_organizations(self, sso_setup):
        """
        When a user belonging to multiple organizations authenticates via SSO, the system should:
        1. Use the organization associated with the current installation
        2. Maintain existing memberships in other organizations
        3. Successfully authenticate the user
        """
        other_org = Organization.objects.create(name="Other Org")
        other_installation = OrganizationIntegration.objects.create(
            organization=other_org,
            kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL,
            integration_id="icfg_other123456789012345678",
            config={"billing_plan_id": "pro", "scopes": ["read", "write"]},
            created_by=sso_setup["user"],
        )
        sso_setup["user"].join(organization=other_org, level=OrganizationMembership.Level.ADMIN)

        assert other_installation.integration_id is not None
        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(other_installation.integration_id)),
            mock_jwt_validation(create_user_claims(other_installation.integration_id)),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
            SSOTestHelper.assert_successful_redirect(response)
            assert OrganizationMembership.objects.filter(
                user=sso_setup["user"], organization=sso_setup["organization"]
            ).exists()
            sso_setup["user"].refresh_from_db()
            assert sso_setup["user"].current_organization == other_org

    def test_sso_redirect_denies_access_for_user_without_organization_membership(self, sso_setup):
        sso_setup["installation"].config["user_mappings"] = {"mapped_user_123": sso_setup["user"].pk}
        sso_setup["installation"].save()

        OrganizationMembership.objects.filter(user=sso_setup["user"], organization=sso_setup["organization"]).delete()

        with (
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"], "mapped_user_123")),
        ):
            for _ in range(2):
                response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
                assert response.status_code == status.HTTP_401_UNAUTHORIZED

            sso_setup["installation"].refresh_from_db()
            user_mappings = sso_setup["installation"].config.get("user_mappings", {})
            assert user_mappings["mapped_user_123"] == sso_setup["user"].pk
            assert not OrganizationMembership.objects.filter(
                user=sso_setup["user"], organization=sso_setup["organization"]
            ).exists()

    def test_sso_redirect_allows_access_for_user_with_valid_membership_levels(self, sso_setup):
        from posthog.models.organization import OrganizationMembership

        levels_to_test = [
            OrganizationMembership.Level.MEMBER,
            OrganizationMembership.Level.ADMIN,
            OrganizationMembership.Level.OWNER,
        ]

        for i, level in enumerate(levels_to_test):
            user_id = f"mapped_user_{level.value}_{i}"
            sso_setup["installation"].config["user_mappings"] = {user_id: sso_setup["user"].pk}
            sso_setup["installation"].save()

            membership = OrganizationMembership.objects.get(
                user=sso_setup["user"], organization=sso_setup["organization"]
            )
            membership.level = level
            membership.save()

            with (
                mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
                mock_jwt_validation(create_user_claims(sso_setup["installation_id"], user_id)),
            ):
                response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])
                assert response.status_code == status.HTTP_302_FOUND, f"Failed for level {level}"

                sso_setup["installation"].refresh_from_db()
                user_mappings = sso_setup["installation"].config.get("user_mappings", {})
                assert user_id in user_mappings, f"Mapping removed for level {level}"


US_SITE_URL = "https://us.posthog.com"
EU_SITE_URL = "https://eu.posthog.com"


class TestSSORegionRedirect:
    def test_us_region_redirects_to_eu_when_installation_not_found(self, sso_setup):
        eu_installation_id = "icfg_eu_only_123"
        with (
            self.settings(SITE_URL=US_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(eu_installation_id)),
            mock_jwt_validation(create_user_claims(eu_installation_id)),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], resource_id="99999")

        assert response.status_code == status.HTTP_302_FOUND
        parsed = urlparse(response.url)
        assert parsed.scheme == "https"
        assert parsed.netloc == "eu.posthog.com"
        assert parsed.path == "/login/vercel/"
        qs = parse_qs(parsed.query)
        assert qs["mode"] == ["sso"]
        assert qs["code"] == [TestConstants.AUTH_CODE]
        assert qs["state"] == [TestConstants.STATE]
        assert qs["resource_id"] == ["99999"]
        assert "_claims_token" in qs

    def test_us_region_processes_normally_when_resource_found(self, sso_setup):
        team = Team.objects.create(organization=sso_setup["organization"], name="Region Test Team")
        resource = Integration.objects.create(
            team=team,
            kind=Integration.IntegrationKind.VERCEL,
            integration_id=str(team.pk),
            config={"productId": "posthog", "name": "Region Test Resource"},
            created_by=sso_setup["user"],
        )

        with (
            self.settings(SITE_URL=US_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(
                sso_setup["client"], sso_setup["url"], resource_id=str(resource.pk)
            )

        assert response.status_code == status.HTTP_302_FOUND
        assert "eu.posthog.com" not in response.url

    def test_eu_region_processes_normally(self, sso_setup):
        with (
            self.settings(SITE_URL=EU_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], resource_id="99999")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert "Location" not in response

    def test_dev_env_processes_normally(self, sso_setup):
        with (
            self.settings(SITE_URL="http://localhost:8000", DEBUG=True),
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], resource_id="99999")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert "Location" not in response

    def test_no_resource_id_processes_normally(self, sso_setup):
        with (
            self.settings(SITE_URL=US_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])

        assert response.status_code == status.HTTP_302_FOUND
        assert "eu.posthog.com" not in response.url

    def test_redirect_preserves_all_query_params(self, sso_setup):
        eu_installation_id = "icfg_eu_only_123"
        with (
            self.settings(SITE_URL=US_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(eu_installation_id)),
            mock_jwt_validation(create_user_claims(eu_installation_id)),
        ):
            response = SSOTestHelper.make_sso_request(
                sso_setup["client"],
                sso_setup["url"],
                resource_id="99999",
                path="billing",
            )

        assert response.status_code == status.HTTP_302_FOUND
        parsed = urlparse(response.url)
        qs = parse_qs(parsed.query)
        assert qs["path"] == ["billing"]
        assert qs["resource_id"] == ["99999"]
        assert qs["mode"] == ["sso"]
        assert qs["code"] == [TestConstants.AUTH_CODE]
        assert qs["state"] == [TestConstants.STATE]

    def test_us_region_does_not_redirect_for_non_integer_resource_id(self, sso_setup):
        with (
            self.settings(SITE_URL=US_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], resource_id="not-a-number")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert "Location" not in response

    @staticmethod
    def settings(**kwargs):
        from django.test import override_settings

        return override_settings(**kwargs)


class TestSSOCrossRegionClaimsToken:
    @staticmethod
    def settings(**kwargs):
        from django.test import override_settings

        return override_settings(**kwargs)

    def test_us_no_resource_id_eu_installation_redirects_with_claims_token(self, sso_setup):
        eu_installation_id = "icfg_eu_only_123"
        claims = create_user_claims(eu_installation_id)

        with (
            self.settings(SITE_URL=US_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(eu_installation_id)),
            mock_jwt_validation(claims),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"])

        assert response.status_code == status.HTTP_302_FOUND
        parsed = urlparse(response.url)
        assert parsed.netloc == "eu.posthog.com"
        qs = parse_qs(parsed.query)
        assert "_claims_token" in qs

    def test_eu_receives_valid_claims_token_decrypts_and_caches(self, sso_setup):
        from ee.api.vercel.vercel_sso import _encrypt_claims

        eu_installation_id = sso_setup["installation_id"]
        sso_setup["installation"].config["user_mappings"] = {"sso_user_123": sso_setup["user"].pk}
        sso_setup["installation"].save()
        claims = create_user_claims(eu_installation_id)
        token = _encrypt_claims(claims)

        with (
            self.settings(SITE_URL=EU_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(eu_installation_id)),
            mock_jwt_validation(dataclasses.replace(claims, user_email_verified=None)),
        ):
            response = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], _claims_token=token)

        SSOTestHelper.assert_successful_redirect(response)

    def test_eu_receives_invalid_claims_token_falls_through(self, sso_setup):
        with (
            self.settings(SITE_URL=EU_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(sso_setup["installation_id"])),
            mock_jwt_validation(create_user_claims(sso_setup["installation_id"])),
        ):
            response = SSOTestHelper.make_sso_request(
                sso_setup["client"], sso_setup["url"], _claims_token="invalid_token_data"
            )

        assert response.status_code == status.HTTP_302_FOUND
        assert "eu.posthog.com" not in response.url

    def test_claims_token_replay_is_rejected(self, sso_setup):
        from ee.api.vercel.vercel_sso import _encrypt_claims

        eu_installation_id = sso_setup["installation_id"]
        claims = create_user_claims(eu_installation_id)
        token = _encrypt_claims(claims)

        mark_results = []
        original_mark = __import__("ee.api.vercel.crypto", fromlist=["mark_token_used"]).mark_token_used

        def tracking_mark(jti, ttl):
            result = original_mark(jti, ttl)
            mark_results.append(result)
            return result

        with (
            self.settings(SITE_URL=EU_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(eu_installation_id)),
            mock_jwt_validation(claims),
        ):
            response1 = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], _claims_token=token)

        assert response1.status_code == status.HTTP_302_FOUND

        with (
            self.settings(SITE_URL=EU_SITE_URL, DEBUG=False),
            mock_vercel_integration(**MockFactory.successful_sso_flow(eu_installation_id)),
            mock_jwt_validation(claims),
            patch("ee.api.vercel.vercel_sso.mark_token_used", side_effect=tracking_mark),
        ):
            response2 = SSOTestHelper.make_sso_request(sso_setup["client"], sso_setup["url"], _claims_token=token)

        assert response2.status_code == status.HTTP_302_FOUND
        assert mark_results == [False]


def test_an_unreadable_used_token_marker_still_blocks_reuse() -> None:
    with override_settings(CACHES=redis_default_and_plain_data_caches("vercel-used-token")):
        default_cache = caches["default"]
        try:
            default_cache.set(f"{USED_TOKEN_CACHE_PREFIX}used-jti", datetime(2026, 12, 8, tzinfo=UTC))

            assert mark_token_used("used-jti", ttl=60) is False
        finally:
            default_cache.delete_pattern("*")  # type: ignore[attr-defined]
