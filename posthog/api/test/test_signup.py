import uuid
import hashlib
from datetime import datetime, timedelta
from typing import Optional, cast
from zoneinfo import ZoneInfo

import pytest
import unittest
import time_machine
from posthog.test.base import APIBaseTest
from unittest import mock
from unittest.mock import ANY, patch

from django.contrib.sessions.backends.base import SessionBase, UpdateError
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError
from django.test import override_settings
from django.urls.base import reverse
from django.utils import timezone

import requests
from parameterized import parameterized
from rest_framework import status
from social_core.exceptions import AuthFailed
from social_django.models import Partial

from posthog.api.email_verification import EmailVerificationCodeUndeliverable
from posthog.api.signup import _save_session_with_recovery, lookup_invite_for_saml, process_social_invite_signup
from posthog.cloud_utils import TEST_clear_instance_license_cache
from posthog.constants import AvailableFeature
from posthog.helpers.ai_signup_attribution import AI_SIGNUP_CLIENT_PROPERTY, AI_SIGNUP_SOURCE_PROPERTY
from posthog.helpers.oauth_pending_connection import (
    PENDING_OAUTH_CONNECTION_COOKIE,
    PendingOAuthConnection,
    PendingOAuthFlow,
)
from posthog.inbox_providers import InboxProvider
from posthog.models import Organization, Team, User
from posthog.models.identity_provider_config import IdentityProviderConfig
from posthog.models.linked_identity_provider_config import LinkedIdentityProviderConfig
from posthog.models.organization import OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_invite import INVITE_DAYS_VALIDITY, OrganizationInvite
from posthog.models.webauthn_credential import WebauthnCredential
from posthog.utils import get_instance_realm

from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard

MOCK_GITLAB_SSO_RESPONSE = {
    "access_token": "123",
    "email": "testemail@posthog.com",
    "name": "John Doe",
}

VALID_TEST_PASSWORD = "mighty-strong-secure-1337!!"
AI_REFERRING_DOMAIN = "chatgpt.com"


def _store_social_signup_partial(session: SessionBase) -> None:
    partial = Partial.objects.create(
        token=uuid.uuid4().hex,
        backend=session["backend"],
        data={"kwargs": {"details": {"email": session["email"]}}},
    )
    session["partial_pipeline_token"] = partial.token


class TestSignupAPI(APIBaseTest):
    @classmethod
    def setUpTestData(cls):
        # Do not set up any test data
        TEST_clear_instance_license_cache()

    @pytest.mark.skip_on_multitenancy
    @patch("posthoganalytics.capture")
    def test_api_sign_up(self, mock_capture):
        # Ensure the internal system metrics org doesn't prevent org-creation
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "last_name": "Doe",
                "email": "hedgehog@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Hedgehogs United, LLC",
                "role_at_organization": "product",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = cast(User, User.objects.order_by("-pk")[0])
        team = cast(Team, user.team)
        organization = cast(Organization, user.organization)

        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "first_name": "John",
                "last_name": "Doe",
                "email": "hedgehog@posthog.com",
                "redirect_url": "/",
                "is_email_verified": False,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "product",
                "inbox_provider": None,
            },
        )

        # Assert that the user was properly created
        self.assertEqual(user.first_name, "John")
        self.assertEqual(user.last_name, "Doe")
        self.assertEqual(user.email, "hedgehog@posthog.com")
        self.assertEqual(user.role_at_organization, "product")
        self.assertTrue(user.is_staff)  # True because this is the first user in the instance
        self.assertFalse(user.is_email_verified)

        # Assert that the team was properly created
        self.assertEqual(team.name, "Default project")

        # Assert that the org was properly created
        self.assertEqual(organization.name, "Hedgehogs United, LLC")

        # Assert that the sign up event & identify calls were sent to PostHog analytics
        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        self.assertEqual(len(signup_calls), 1)
        signup_call = signup_calls[0]
        self.assertEqual(user.distinct_id, signup_call.kwargs["distinct_id"])
        # Assert that key properties were set properly
        event_props = signup_call.kwargs["properties"]
        self.assertEqual(event_props["is_first_user"], True)
        self.assertEqual(event_props["is_organization_first_user"], True)
        self.assertEqual(event_props["new_onboarding_enabled"], False)
        self.assertEqual(event_props["signup_backend_processor"], "OrganizationSignupSerializer")
        self.assertEqual(event_props["signup_social_provider"], "")
        self.assertEqual(event_props["realm"], get_instance_realm())

        # Assert that the user is logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], "hedgehog@posthog.com")

        # Assert that the password was correctly saved
        self.assertTrue(user.check_password(VALID_TEST_PASSWORD))

    @pytest.mark.skip_on_multitenancy
    @patch("posthoganalytics.capture")
    def test_api_sign_up_with_referral_source_follow_up_answers(self, mock_capture):
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "hedgehog2@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Hedgehogs United, LLC",
                "role_at_organization": "product",
                "referral_source": "ChatGPT recommended it",
                "referral_source_ai_prompt": "What is the best product analytics tool?",
                "referral_source_influencer": "The Hedgehog Dev channel",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        self.assertEqual(len(signup_calls), 1)
        event_props = signup_calls[0].kwargs["properties"]
        self.assertEqual(event_props["referral_source"], "ChatGPT recommended it")
        self.assertEqual(event_props["referral_source_ai_prompt"], "What is the best product analytics tool?")
        self.assertEqual(event_props["referral_source_influencer"], "The Hedgehog Dev channel")
        self.assertEqual(event_props["$set"]["referral_source"], "ChatGPT recommended it")
        self.assertEqual(event_props["$set"]["referral_source_ai_prompt"], "What is the best product analytics tool?")
        self.assertEqual(event_props["$set"]["referral_source_influencer"], "The Hedgehog Dev channel")

    @parameterized.expand([("code_sent", None), ("address_refused", EmailVerificationCodeUndeliverable())])
    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.api.signup.email_verification_code_verifier.send_code")
    @patch.dict("posthog.inbox_providers._INBOX_PROVIDERS_BY_DOMAIN", {"posthog.com": InboxProvider.GMAIL})
    def test_api_sign_up_requires_verification(self, _name, send_error, mock_email_verifier, mock_is_email_available):
        mock_email_verifier.side_effect = send_error
        # Ensure the internal system metrics org doesn't prevent org-creation
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "last_name": "Doe",
                "email": "hedgehog@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Hedgehogs United, LLC",
                "role_at_organization": "product",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = cast(User, User.objects.order_by("-pk")[0])

        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "first_name": "John",
                "last_name": "Doe",
                "email": "hedgehog@posthog.com",
                "redirect_url": f"/verify_email/{user.uuid}",
                "is_email_verified": False,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "product",
                "inbox_provider": "gmail",
            },
        )

        # Assert that the user is logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

        mock_is_email_available.assert_called()
        # Assert the email was sent.
        mock_email_verifier.assert_called_once_with(user)

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.api.signup.email_verification_code_verifier.send_code")
    @patch("posthog.api.signup.is_email_verification_disabled", return_value=True)
    def test_api_sign_up_doesnt_require_verification_if_disabled(
        self,
        mock_verification_disabled,
        mock_email_verifier,
        mock_is_email_available,
    ):
        # Ensure the internal system metrics org doesn't prevent org-creation
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "last_name": "Doe",
                "email": "hedgehog@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Hedgehogs United, LLC",
                "role_at_organization": "product",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = cast(User, User.objects.order_by("-pk")[0])

        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "first_name": "John",
                "last_name": "Doe",
                "email": "hedgehog@posthog.com",
                "redirect_url": "/",
                "is_email_verified": False,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "product",
                "inbox_provider": None,
            },
        )
        mock_is_email_available.assert_called()
        mock_verification_disabled.assert_called()
        mock_email_verifier.assert_not_called()

        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @pytest.mark.skip_on_multitenancy
    def test_signup_disallowed_on_email_collision(self):
        # Create a user with the same email
        User.objects.create(email="fake@posthog.com", first_name="Jane")

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "fake@posthog.com",
                "password": VALID_TEST_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            self.validation_error_response(
                "There is already an account with this email address.",
                code="unique",
                attr="email",
            ),
        )
        self.assertEqual(User.objects.count(), 1)

    @pytest.mark.skip_on_multitenancy
    def test_signup_disallowed_on_case_insensitive_email_collision(self):
        """Test that signup is prevented when a user exists with a case variation of the email."""
        base_email = f"test.collision.{uuid.uuid4().hex[:8]}@example.com"
        existing_user = User.objects.create(email=base_email.upper(), first_name="Hoggy")

        test_email_variations = [
            base_email.lower(),
            base_email.title(),
            base_email.upper(),
            base_email.swapcase(),
        ]

        initial_user_count = User.objects.count()

        for email_variation in test_email_variations:
            with self.subTest(email=email_variation):
                response = self.client.post(
                    "/api/signup/",
                    {
                        "first_name": "John",
                        "email": email_variation,
                        "password": VALID_TEST_PASSWORD,
                    },
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(
                    response.json(),
                    self.validation_error_response(
                        "There is already an account with this email address.",
                        code="unique",
                        attr="email",
                    ),
                )

        self.assertEqual(User.objects.count(), initial_user_count)
        existing_user.refresh_from_db()
        self.assertEqual(existing_user.first_name, "Hoggy")

    @parameterized.expand(
        [
            (
                "plus_addressed",
                "john+alias@posthog.com",
                "Email addresses with a '+' aren't supported. Please use your primary email address.",
                "plus_addressing_not_allowed",
            ),
            (
                "lookalike_dot",
                "john@ph\u3002posthog.com",
                "Enter an email address using standard dots and no hidden characters.",
                "lookalike_characters_not_allowed",
            ),
            (
                "zero_width_space",
                "john@posthog\u200b.com",
                "Enter an email address using standard dots and no hidden characters.",
                "lookalike_characters_not_allowed",
            ),
        ]
    )
    @pytest.mark.skip_on_multitenancy
    def test_signup_disallowed_with_unsupported_email(self, _name, email, message, code):
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": email,
                "password": VALID_TEST_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            self.validation_error_response(message, code=code, attr="email"),
        )
        self.assertEqual(User.objects.count(), 0)

    @pytest.mark.skip_on_multitenancy
    def test_signup_allowed_with_internationalized_domain(self):
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "john@ex\u00e4mple.com",
                "password": VALID_TEST_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.assertEqual(User.objects.get().email, "john@ex\u00e4mple.com")

    @pytest.mark.skip_on_multitenancy
    def test_signup_disallowed_on_stripped_alias_collision(self):
        User.objects.create(email="jane+old@posthog.com", first_name="Jane")

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "jane@posthog.com",
                "password": VALID_TEST_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            self.validation_error_response(
                "There is already an account with this email address.",
                code="unique",
                attr="email",
            ),
        )
        self.assertEqual(User.objects.count(), 1)

    @pytest.mark.skip_on_multitenancy
    def test_signup_disallowed_on_gmail_dot_collision(self) -> None:
        User.objects.create(email="jane@gmail.com", first_name="Jane")

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "j.a.n.e@gmail.com",
                "password": VALID_TEST_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            self.validation_error_response(
                "There is already an account with this email address.",
                code="unique",
                attr="email",
            ),
        )
        self.assertEqual(User.objects.count(), 1)

    @pytest.mark.skip_on_multitenancy
    def test_social_signup_allows_plus_addressed_email(self):
        # Social signup is deliberately out of scope for the plus-addressing rules.
        session = self.client.session
        session["backend"] = "google-oauth2"
        session["email"] = "social+alias@posthog.com"
        session["user_name"] = "Social User"
        _store_social_signup_partial(session)
        session.save()

        response = self.client.post(
            "/api/social_signup/",
            {
                "first_name": "Social",
                "organization_name": "Social Org",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(User.objects.filter(email="social+alias@posthog.com").exists())

    @pytest.mark.skip_on_multitenancy
    @patch("posthoganalytics.capture")
    def test_social_signup_passes_referral_fields_through(self, mock_capture):
        session = self.client.session
        session["backend"] = "google-oauth2"
        session["email"] = "social.referral@posthog.com"
        session["user_name"] = "Social User"
        _store_social_signup_partial(session)
        session.save()

        response = self.client.post(
            "/api/social_signup/",
            {
                "first_name": "Social",
                "organization_name": "Social Org",
                "referral_source": "a TikTok influencer",
                "referral_source_influencer": "The Hedgehog Dev channel",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        self.assertEqual(len(signup_calls), 1)
        event_props = signup_calls[0].kwargs["properties"]
        self.assertEqual(event_props["referral_source"], "a TikTok influencer")
        self.assertEqual(event_props["referral_source_influencer"], "The Hedgehog Dev channel")

    @pytest.mark.skip_on_multitenancy
    def test_signup_normalizes_email_to_lowercase(self):
        """Test that new signups normalize email addresses to lowercase."""
        unique_id = uuid.uuid4().hex[:8]
        input_email = f"Test.{unique_id}@Example.COM"
        expected_email = input_email.lower()

        initial_user_count = User.objects.count()

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Test",
                "last_name": "User",
                "email": input_email,
                "password": VALID_TEST_PASSWORD,
                "organization_name": f"Test Organization {unique_id}",
                "role_at_organization": "product",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(User.objects.count(), initial_user_count + 1)

        user = User.objects.get(email=expected_email)
        self.assertEqual(user.email, expected_email)
        self.assertEqual(user.first_name, "Test")
        self.assertEqual(user.last_name, "User")

        response_data = response.json()
        self.assertEqual(response_data["email"], expected_email)

    @pytest.mark.skip_on_multitenancy
    def test_signup_disallowed_on_self_hosted_by_default(self):
        with self.is_cloud(False), self.settings(DEBUG=False):
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": "Jane",
                    "email": "hedgehog2@posthog.com",
                    "password": VALID_TEST_PASSWORD,
                },
            )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            # Use a different email to ensure we're testing permission denial,
            # not email uniqueness validation
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": "Jane",
                    "email": "hedgehog3@posthog.com",
                    "password": VALID_TEST_PASSWORD,
                },
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(
                response.json(),
                {
                    "attr": None,
                    "code": "permission_denied",
                    "detail": "New organizations cannot be created in this instance. Contact your administrator if you"
                    " think this is a mistake.",
                    "type": "authentication_error",
                },
            )

    @pytest.mark.ee
    def test_signup_allowed_on_self_hosted_with_env_var(self):
        try:
            from ee.models.license import License, LicenseManager
        except ImportError:
            pass
        else:
            super(LicenseManager, cast(LicenseManager, License.objects)).create(
                key="key_123",
                plan="enterprise",
                valid_until=datetime(2038, 1, 19, 3, 14, 7),
            )

            Organization.objects.create(name="name")
            User.objects.create(first_name="name", email="email@posthog.com")
            count = Organization.objects.count()
            with self.is_cloud(False):
                with self.settings(MULTI_ORG_ENABLED=True):
                    response = self.client.post(
                        "/api/signup/",
                        {
                            "first_name": "Jane",
                            "email": "hedgehog4@posthog.com",
                            "password": VALID_TEST_PASSWORD,
                        },
                    )
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(response.json()["email"], "hedgehog4@posthog.com")
            self.assertEqual(Organization.objects.count(), count + 1)

    @pytest.mark.skip_on_multitenancy
    @patch("posthoganalytics.capture")
    def test_signup_minimum_attrs(self, mock_capture):
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Jane",
                "email": "hedgehog2@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "role_at_organization": "product",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = cast(User, User.objects.order_by("-pk").get())
        organization = cast(Organization, user.organization)
        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "last_name": "",
                "first_name": "Jane",
                "email": "hedgehog2@posthog.com",
                "redirect_url": "/",
                "is_email_verified": False,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "product",
                "inbox_provider": None,
            },
        )

        # Assert that the user & org were properly created
        self.assertEqual(user.first_name, "Jane")
        self.assertEqual(user.email, "hedgehog2@posthog.com")
        self.assertEqual(organization.name, f"{user.first_name}'s Organization")
        self.assertEqual(user.role_at_organization, "product")
        self.assertTrue(user.is_staff)  # True because this is the first user in the instance

        # Assert that the sign up event & identify calls were sent to PostHog analytics
        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        self.assertEqual(len(signup_calls), 1)
        signup_call = signup_calls[0]
        self.assertEqual(user.distinct_id, signup_call.kwargs["distinct_id"])
        # Assert that key properties were set properly
        event_props = signup_call.kwargs["properties"]
        self.assertEqual(event_props["is_first_user"], True)
        self.assertEqual(event_props["is_organization_first_user"], True)
        self.assertEqual(event_props["new_onboarding_enabled"], False)
        self.assertEqual(event_props["signup_backend_processor"], "OrganizationSignupSerializer")
        self.assertEqual(event_props["signup_social_provider"], "")
        self.assertEqual(event_props["realm"], get_instance_realm())

        # Assert that the user is logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], "hedgehog2@posthog.com")

        # Assert that the password was correctly saved
        self.assertTrue(user.check_password(VALID_TEST_PASSWORD))

    def test_cant_sign_up_without_required_attributes(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        required_attributes = ["first_name", "email", "password"]

        for attribute in required_attributes:
            body = {
                "first_name": "Jane",
                "email": "invalid@posthog.com",
                "password": VALID_TEST_PASSWORD,
            }
            body.pop(attribute)

            # Make sure the endpoint works with and without the trailing slash
            response = self.client.post("/api/signup", body)
            self.assertEqual(
                response.status_code,
                status.HTTP_400_BAD_REQUEST,
                f"{attribute} is required",
            )
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "required",
                    "detail": "This field is required.",
                    "attr": attribute,
                },
                f"{attribute} is required",
            )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def test_cant_sign_up_with_required_attributes_null(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        required_attributes = ["first_name", "email"]

        for attribute in required_attributes:
            body: dict[str, Optional[str]] = {
                "first_name": "Jane",
                "email": "invalid@posthog.com",
                "password": VALID_TEST_PASSWORD,
            }
            body[attribute] = None

            response = self.client.post("/api/signup/", body)
            self.assertEqual(
                response.status_code,
                status.HTTP_400_BAD_REQUEST,
                f"{attribute} may not be null",
            )
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "null",
                    "detail": "This field may not be null.",
                    "attr": attribute,
                },
                f"{attribute} may not be null",
            )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def test_cant_sign_up_with_blank_first_name(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        for first_name in ["", "   "]:
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": first_name,
                    "email": "invalid@posthog.com",
                    "password": VALID_TEST_PASSWORD,
                },
            )
            self.assertEqual(
                response.status_code,
                status.HTTP_400_BAD_REQUEST,
                f"first_name {first_name!r} may not be blank",
            )
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "blank",
                    "detail": "This field may not be blank.",
                    "attr": "first_name",
                },
                f"first_name {first_name!r} may not be blank",
            )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def test_cant_sign_up_with_short_password(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()

        response = self.client.post(
            "/api/signup/",
            {"first_name": "Jane", "email": "failed@posthog.com", "password": "123"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "password_too_short",
                "detail": "This password is too short. It must contain at least 8 characters.",
                "attr": "password",
            },
        )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)

    def test_cant_sign_up_with_too_long_password(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()

        response = self.client.post(
            "/api/signup/",
            {"first_name": "Jane", "email": "failed@posthog.com", "password": "a" * 73},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "max_length",
                "detail": "Ensure this field has no more than 72 characters.",
                "attr": "password",
            },
        )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)

    def test_cant_sign_up_with_weak_passwords(self):
        next_step = "Try a longer password that isn't a common word or pattern."
        cases = [
            ["password", f"This is a top-10 common password. {next_step}"],
            [
                "test test test",
                f'Repeats like "abcabcabc" are only slightly harder to guess than "abc". {next_step}',
            ],
            ["12345678", f"This is a top-10 common password. {next_step}"],
            ["correcthorse", f"This password is too easy to guess. {next_step}"],
        ]

        for password, detail in cases:
            res = self.client.post(
                "/api/signup/",
                {"first_name": "Jane", "email": "failed@posthog.com", "password": password},
            )
            assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
            assert res.json() == {
                "type": "validation_error",
                "code": "password_too_weak",
                "detail": detail,
                "attr": "password",
            }, [password, res.json()]

    @override_settings(PWNED_PASSWORDS_CHECK_ENABLED=True)
    def test_cant_sign_up_with_breached_password(self):
        password = "vX9#qLm2$rTp-unique"
        breached = requests.Response()
        breached.status_code = 200
        breached._content = f"{hashlib.sha1(password.encode()).hexdigest().upper()[5:]}:3".encode()
        count = User.objects.count()

        with patch("requests.request", return_value=breached):
            res = self.client.post(
                "/api/signup/",
                {"first_name": "Jane", "email": "failed@posthog.com", "password": password},
            )

        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json() == {
            "type": "validation_error",
            "code": "password_compromised",
            "detail": "This password appeared in a known data breach. Choose a different password.",
            "attr": "password",
        }
        assert User.objects.count() == count

    def test_default_dashboard_is_created_on_signup(self):
        """
        Tests that the default web app dashboard is created on signup.
        """

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Jane",
                "email": "hedgehog75@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "role_at_organization": "product",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user: User = User.objects.order_by("-pk").get()

        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "last_name": "",
                "first_name": "Jane",
                "email": "hedgehog75@posthog.com",
                "redirect_url": "/",
                "is_email_verified": False,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "product",
                "inbox_provider": None,
            },
        )

        dashboard: Dashboard = Dashboard.objects.first()  # type: ignore
        self.assertEqual(dashboard.team, user.team)
        self.assertEqual(dashboard.tiles.count(), 17)
        self.assertEqual(dashboard.name, "Your starter dashboard")
        self.assertEqual(dashboard.description, "An overview of how people use your app.")
        self.assertEqual(Dashboard.objects.filter(team=user.team).count(), 1)

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @pytest.mark.ee
    def test_api_can_use_social_login_to_create_organization_if_enabled(self, mock_request):
        Organization.objects.create(name="Test org")

        try:
            from ee.models.license import License, LicenseManager
        except ImportError:
            pass
        else:
            super(LicenseManager, cast(LicenseManager, License.objects)).create(
                key="key_123",
                plan="enterprise",
                valid_until=datetime(2038, 1, 19, 3, 14, 7),
            )

            with self.settings(
                SOCIAL_AUTH_GITLAB_KEY="gitlab_123",
                SOCIAL_AUTH_GITLAB_SECRET="gitlab_secret",
            ):
                response = self.client.get(reverse("social:begin", kwargs={"backend": "gitlab"}))
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)

            url = reverse("social:complete", kwargs={"backend": "gitlab"})
            url += f"?code=2&state={response.client.session['gitlab_state']}"
            mock_request.return_value.json.return_value = MOCK_GITLAB_SSO_RESPONSE

            with self.settings(MULTI_ORG_ENABLED=True):
                response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
            self.assertRedirects(
                response,
                "/organization/confirm-creation?organization_name=&first_name=John%20Doe&email=testemail%40posthog.com",
            )  # page where user will create a new org

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @pytest.mark.ee
    @pytest.mark.skip_on_multitenancy
    def test_api_cannot_use_social_login_to_create_organization_if_disabled(self, mock_request):
        Organization.objects.create(name="Test org")
        # Even with a valid license, because `MULTI_ORG_ENABLED` is not enabled, no new organizations will be allowed.
        try:
            from ee.models.license import License, LicenseManager
        except ImportError:
            pass
        else:
            super(LicenseManager, cast(LicenseManager, License.objects)).create(
                key="key_123",
                plan="enterprise",
                valid_until=datetime(2038, 1, 19, 3, 14, 7),
            )

            with self.settings(
                SOCIAL_AUTH_GITLAB_KEY="gitlab_123",
                SOCIAL_AUTH_GITLAB_SECRET="gitlab_secret",
            ):
                response = self.client.get(reverse("social:begin", kwargs={"backend": "gitlab"}))
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)

            url = reverse("social:complete", kwargs={"backend": "gitlab"})
            url += f"?code=2&state={response.client.session['gitlab_state']}"
            mock_request.return_value.json.return_value = MOCK_GITLAB_SSO_RESPONSE

            response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
            self.assertRedirects(
                response, "/login?error_code=no_new_organizations"
            )  # show the user an error; operation not permitted

    @parameterized.expand(
        [
            (
                "without_next",
                {},
                "/organization/confirm-creation?organization_name=HogFlix&first_name=John%20Doe&email=testemail%40posthog.com",
                "same-origin",
            ),
            (
                "with_vercel_connect_next",
                {"next": "/connect/vercel/link?session=abc"},
                "/organization/confirm-creation?organization_name=HogFlix&first_name=John%20Doe&email=testemail%40posthog.com&next=%2Fconnect%2Fvercel%2Flink%3Fsession%3Dabc",
                "unsafe-none",
            ),
            (
                "with_next_to_another_project",
                {"next": "/project/12345/dashboard/1"},
                "/organization/confirm-creation?organization_name=HogFlix&first_name=John%20Doe&email=testemail%40posthog.com",
                "same-origin",
            ),
        ]
    )
    @mock.patch("social_core.backends.base.BaseAuth.request")
    @pytest.mark.ee
    def test_api_social_login_to_create_organization(
        self,
        _name: str,
        begin_params: dict[str, str],
        expected_location: str,
        expected_coop: str,
        mock_request: mock.MagicMock,
    ) -> None:
        with self.settings(
            SOCIAL_AUTH_GITHUB_KEY="github_123",
            SOCIAL_AUTH_GITHUB_SECRET="github_secret",
        ):
            response = self.client.get(reverse("social:begin", kwargs={"backend": "github"}), begin_params)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        session = self.client.session
        session.update({"organization_name": "HogFlix"})
        session.save()

        url = reverse("social:complete", kwargs={"backend": "github"})
        url += f"?code=2&state={response.client.session['github_state']}"
        github_emails = [{"email": MOCK_GITLAB_SSO_RESPONSE["email"], "primary": True, "verified": True}]
        mock_request.side_effect = lambda url, *args, **kwargs: mock.Mock(
            json=mock.Mock(return_value=github_emails if url.endswith("/user/emails") else MOCK_GITLAB_SSO_RESPONSE)
        )

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(response, expected_location)  # page where user will create a new org
        self.assertEqual(response["Cross-Origin-Opener-Policy"], expected_coop)

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.skip_on_multitenancy
    def test_api_social_login_cannot_create_second_organization(self, mock_sso_providers, mock_request):
        mock_sso_providers.return_value = {"gitlab": True}
        Organization.objects.create(name="Test org")
        response = self.client.get(reverse("social:begin", kwargs={"backend": "gitlab"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertNotIn("/login?error_code", response.headers["Location"])

        url = reverse("social:complete", kwargs={"backend": "gitlab"})
        url += f"?code=2&state={response.client.session['gitlab_state']}"
        mock_request.return_value.json.return_value = MOCK_GITLAB_SSO_RESPONSE

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(
            response, "/login?error_code=no_new_organizations"
        )  # show the user an error; operation not permitted

    def run_test_for_allowed_domain(
        self,
        mock_sso_providers,
        mock_request,
        mock_capture,
        use_invite: bool = False,
        expired_invite: bool = False,
        asserted_email: str = "jane@hogflix.posthog.com",
        newer_member_invite: bool = False,
    ):
        expected_level = (
            OrganizationMembership.Level.ADMIN if newer_member_invite else OrganizationMembership.Level.MEMBER
        )
        # Make sure Google Auth is valid for this test instance
        mock_sso_providers.return_value = {"google-oauth2": True}

        new_org = Organization.objects.create(name="Hogflix Movies")
        OrganizationDomain.objects.create(
            domain="hogflix.posthog.com",
            verified_at=timezone.now(),
            jit_provisioning_enabled=True,
            organization=new_org,
        )
        new_project = Team.objects.create(organization=new_org, name="My First Project")

        if use_invite:
            private_project: Team = Team.objects.create(organization=new_org, name="Private Project")
            invite = OrganizationInvite.objects.create(
                target_email="jane@hogflix.posthog.com",
                organization=new_org,
                first_name="Jane",
                level=expected_level,
                private_project_access=[{"id": private_project.id, "level": "admin"}],
            )
            if newer_member_invite:
                OrganizationInvite.objects.create(
                    target_email="jane@hogflix.posthog.com",
                    organization=new_org,
                    level=OrganizationMembership.Level.MEMBER,
                )
            if expired_invite:
                invite.created_at = timezone.now() - timedelta(days=30)  # Set invite to 30 days old
                invite.save()

        user_count = User.objects.count()
        response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
        url += f"?code=2&state={response.client.session['google-oauth2_state']}"
        mock_request.return_value.json.return_value = {
            "email_verified": True,
            "access_token": "123",
            "email": asserted_email,
            "sub": "123",
        }

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(response, "/")

        self.assertEqual(User.objects.count(), user_count + 1)
        user = cast(User, User.objects.last())
        self.assertEqual(user.email, "jane@hogflix.posthog.com")
        self.assertFalse(user.is_staff)  # Not first user in the instance
        self.assertEqual(user.organization, new_org)
        self.assertEqual(user.team, new_project)
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(
            cast(OrganizationMembership, user.organization_memberships.first()).level,
            expected_level,
        )
        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        assert signup_calls, "expected a 'user signed up' capture call"
        self.assertFalse(signup_calls[-1].kwargs["properties"]["is_organization_first_user"])

        if use_invite and not expired_invite:
            # make sure the org invite no longer exists
            self.assertEqual(
                OrganizationInvite.objects.filter(
                    organization=new_org, target_email="jane@hogflix.posthog.com"
                ).count(),
                0,
            )
            teams = user.teams.all()
            # make sure user has access to the private project specified in the invite
            self.assertTrue(teams.filter(pk=private_project.pk).exists())
            org_membership = OrganizationMembership.objects.get(organization=new_org, user=user)
            # Check access control instead of explicit team membership
            access_control_exists = AccessControl.objects.filter(
                team=private_project,
                resource="project",
                resource_id=str(private_project.id),
                organization_member=org_membership,
                access_level="admin",
            ).exists()
            assert access_control_exists

        if expired_invite:
            # Check that the user was still created and added to the organization
            self.assertEqual(user.organization, new_org)

    @patch("posthoganalytics.capture")
    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_social_signup_with_allowed_domain_on_self_hosted(self, mock_sso_providers, mock_request, mock_capture):
        self.run_test_for_allowed_domain(mock_sso_providers, mock_request, mock_capture)

    @parameterized.expand(
        [
            ("jane@hogflix.posthog.com", False),
            ("Jane@Hogflix.posthog.com", False),
            ("jane@hogflix.posthog.com", True),
        ]
    )
    @patch("posthoganalytics.capture")
    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_social_signup_with_allowed_domain_uses_invite(
        self, asserted_email, newer_member_invite, mock_sso_providers, mock_request, mock_capture
    ):
        self.run_test_for_allowed_domain(
            mock_sso_providers,
            mock_request,
            mock_capture,
            use_invite=True,
            asserted_email=asserted_email,
            newer_member_invite=newer_member_invite,
        )

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_social_signup_with_allowed_domain_on_cloud_reverse(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            # user already exists
            User.objects.create(email="jane@hogflix.posthog.com", distinct_id=str(uuid.uuid4()))

            # Make sure Google Auth is valid for this test instance
            mock_sso_providers.return_value = {"google-oauth2": True}

            new_org = Organization.objects.create(name="Hogflix Movies")
            OrganizationDomain.objects.create(
                domain="hogflix.posthog.com",
                verified_at=timezone.now(),
                jit_provisioning_enabled=True,
                organization=new_org,
            )
            new_project = Team.objects.create(organization=new_org, name="My First Project")
            user_count = User.objects.count()
            response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)

            url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
            url += f"?code=2&state={response.client.session['google-oauth2_state']}"
            mock_request.return_value.json.return_value = {
                "email_verified": True,
                "access_token": "123",
                "email": "jane@hogflix.posthog.com",
                "sub": "123",
            }

            response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
            self.assertRedirects(response, "/")

            self.assertEqual(User.objects.count(), user_count)  # should remain the same
            user = cast(User, User.objects.last())
            self.assertEqual(user.email, "jane@hogflix.posthog.com")
            self.assertFalse(user.is_staff)  # Not first user in the instance
            self.assertEqual(user.organization, new_org)
            self.assertEqual(user.team, new_project)
            self.assertEqual(user.organization_memberships.count(), 1)
            self.assertEqual(
                cast(OrganizationMembership, user.organization_memberships.first()).level,
                OrganizationMembership.Level.MEMBER,
            )

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_cannot_social_signup_with_allowed_but_jit_provisioning_disabled(self, mock_sso_providers, mock_request):
        mock_sso_providers.return_value = {"google-oauth2": True}
        new_org = Organization.objects.create(name="Test org")
        OrganizationDomain.objects.create(
            domain="posthog.net",
            verified_at=timezone.now(),
            jit_provisioning_enabled=False,
            organization=new_org,
        )  # note `jit_provisioning_enabled=False`

        response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
        url += f"?code=2&state={response.client.session['google-oauth2_state']}"
        mock_request.return_value.json.return_value = {
            "email_verified": True,
            "access_token": "123",
            "email": "alice@posthog.net",
            "sub": "123",
        }

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(
            response, "/login?error_code=jit_not_enabled"
        )  # show the user an error; operation not permitted

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_jit_and_scim_both_enabled_allows_new_users(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            mock_sso_providers.return_value = {"google-oauth2": True}
            new_org = Organization.objects.create(name="Test org")
            domain = OrganizationDomain.objects.create(
                domain="posthog.net",
                verified_at=timezone.now(),
                jit_provisioning_enabled=True,
                organization=new_org,
            )
            config = IdentityProviderConfig.objects.create(organization=new_org, scim_enabled=True)
            LinkedIdentityProviderConfig.objects.create(organization_domain=domain, identity_provider_config=config)
            Team.objects.create(organization=new_org, name="Test Project")

            response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)

            url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
            url += f"?code=2&state={response.client.session['google-oauth2_state']}"
            mock_request.return_value.json.return_value = {
                "email_verified": True,
                "access_token": "123",
                "email": "alice@posthog.net",
                "sub": "123",
            }

            response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertRedirects(response, "/")

            # JIT creates user with default MEMBER level
            # SCIM updates roles later from IdP groups
            user = User.objects.get(email="alice@posthog.net")
            self.assertEqual(user.organization_memberships.count(), 1)
            membership = user.organization_memberships.first()
            assert membership is not None
            self.assertEqual(membership.organization, new_org)
            self.assertEqual(membership.level, OrganizationMembership.Level.MEMBER)

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_jit_and_scim_both_enabled_allows_existing_users(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            # User exists but is not part of the target org
            existing_user = User.objects.create(email="bob@posthog.net", distinct_id=str(uuid.uuid4()))

            mock_sso_providers.return_value = {"google-oauth2": True}
            new_org = Organization.objects.create(name="Test org")
            domain = OrganizationDomain.objects.create(
                domain="posthog.net",
                verified_at=timezone.now(),
                jit_provisioning_enabled=True,
                organization=new_org,
            )
            config = IdentityProviderConfig.objects.create(organization=new_org, scim_enabled=True)
            LinkedIdentityProviderConfig.objects.create(organization_domain=domain, identity_provider_config=config)
            Team.objects.create(organization=new_org, name="Test Project")

            response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
            self.assertEqual(response.status_code, status.HTTP_302_FOUND)

            url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
            url += f"?code=2&state={response.client.session['google-oauth2_state']}"
            mock_request.return_value.json.return_value = {
                "email_verified": True,
                "access_token": "123",
                "email": "bob@posthog.net",
                "sub": "123",
            }

            response = self.client.get(url, follow=True)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertRedirects(response, "/")

            # JIT allows existing users to join (controlled by jit_provisioning_enabled)
            # To block access, admin must disable jit provisioning for SCIM-only provisioning
            existing_user.refresh_from_db()
            self.assertEqual(existing_user.organization_memberships.count(), 1)
            self.assertEqual(existing_user.organization, new_org)

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_jit_skips_the_join_for_a_member_of_an_exclusive_organization(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            email = "bob@posthog.net"
            exclusive_org = Organization.objects.create(name="Exclusive org", enforce_exclusive_membership=True)
            exclusive_org.available_product_features = [
                {"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}
            ]
            exclusive_org.save()
            existing_user = User.objects.create_and_join(exclusive_org, email, None)
            jit_org = self._setup_jit_domain_for_email(email)

            response = self._complete_sso_for_email(mock_request, mock_sso_providers, email)

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertRedirects(response, "/")
            self.assertFalse(existing_user.organizations.filter(pk=jit_org.pk).exists())
            self.assertEqual(int(self.client.session["_auth_user_id"]), existing_user.pk)

    def _setup_jit_domain_for_email(self, email: str) -> Organization:
        org = Organization.objects.create(name="Test org")
        OrganizationDomain.objects.create(
            domain=email.split("@")[1],
            verified_at=timezone.now(),
            jit_provisioning_enabled=True,
            organization=org,
        )
        Team.objects.create(organization=org, name="Test Project")
        return org

    def _complete_sso_for_email(self, mock_request, mock_sso_providers, email: str):
        mock_sso_providers.return_value = {"google-oauth2": True}
        response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
        url += f"?code=2&state={response.client.session['google-oauth2_state']}"
        mock_request.return_value.json.return_value = {
            "access_token": "123",
            "email": email,
            "email_verified": True,
            "sub": "123",
        }
        return self.client.get(url, follow=True)

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_merge_into_unverified_passkey_account_clears_passkey(self, mock_sso_providers, mock_request):
        # An attacker pre-registered the email with a passkey-only signup. SSO must wipe
        # the dangling passkey before merging the SSO identity into the existing row.
        with self.is_cloud(True):
            email = "victim@posthog.net"
            squatter = User.objects.create(email=email, distinct_id=str(uuid.uuid4()))
            squatter.set_unusable_password()
            squatter.is_email_verified = False
            squatter.passkeys_enabled_for_2fa = True
            squatter.save()
            WebauthnCredential.objects.create(
                user=squatter,
                credential_id=b"squatter-credential",
                label="Squatter passkey",
                public_key=b"squatter-public-key",
                algorithm=-7,
                verified=True,
            )
            self._setup_jit_domain_for_email(email)

            response = self._complete_sso_for_email(mock_request, mock_sso_providers, email)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

            squatter.refresh_from_db()
            self.assertTrue(squatter.is_email_verified)
            self.assertFalse(squatter.passkeys_enabled_for_2fa)
            self.assertFalse(WebauthnCredential.objects.filter(user=squatter).exists())

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_merge_into_unverified_password_account_clears_password(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            email = "victim@posthog.net"
            squatter = User.objects.create(email=email, distinct_id=str(uuid.uuid4()))
            squatter.set_password(VALID_TEST_PASSWORD)
            squatter.is_email_verified = False
            squatter.save()
            self._setup_jit_domain_for_email(email)

            response = self._complete_sso_for_email(mock_request, mock_sso_providers, email)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

            squatter.refresh_from_db()
            self.assertTrue(squatter.is_email_verified)
            self.assertFalse(squatter.has_usable_password())

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_merge_into_verified_account_preserves_credentials(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            email = "legit@posthog.net"
            existing = User.objects.create(email=email, distinct_id=str(uuid.uuid4()))
            existing.set_password(VALID_TEST_PASSWORD)
            existing.is_email_verified = True
            existing.save()
            WebauthnCredential.objects.create(
                user=existing,
                credential_id=b"legit-credential",
                label="Legit passkey",
                public_key=b"legit-public-key",
                algorithm=-7,
                verified=True,
            )
            self._setup_jit_domain_for_email(email)

            response = self._complete_sso_for_email(mock_request, mock_sso_providers, email)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

            existing.refresh_from_db()
            self.assertTrue(existing.has_usable_password())
            self.assertTrue(WebauthnCredential.objects.filter(user=existing).exists())

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_cannot_social_signup_with_allowed_but_unverified_domain(self, mock_sso_providers, mock_request):
        mock_sso_providers.return_value = {"google-oauth2": True}
        new_org = Organization.objects.create(name="Test org")
        OrganizationDomain.objects.create(
            domain="posthog.net",
            verified_at=None,
            jit_provisioning_enabled=True,
            organization=new_org,
        )  # note `verified_at=None`

        response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
        url += f"?code=2&state={response.client.session['google-oauth2_state']}"
        mock_request.return_value.json.return_value = {
            "email_verified": True,
            "access_token": "123",
            "email": "alice@posthog.net",
            "sub": "123",
        }

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(
            response, "/login?error_code=no_new_organizations"
        )  # show the user an error; operation not permitted

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_api_cannot_use_allow_list_for_different_domain(self, mock_sso_providers, mock_request):
        mock_sso_providers.return_value = {"google-oauth2": True}
        new_org = Organization.objects.create(name="Test org")
        OrganizationDomain.objects.create(
            domain="good.com",
            verified_at=timezone.now(),
            jit_provisioning_enabled=True,
            organization=new_org,
        )

        response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
        url += f"?code=2&state={response.client.session['google-oauth2_state']}"
        mock_request.return_value.json.return_value = {
            "email_verified": True,
            "access_token": "123",
            "email": "alice@evil.com",
            "sub": "123",
        }  # note evil.com

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(
            response, "/login?error_code=no_new_organizations"
        )  # show the user an error; operation not permitted

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_social_signup_to_existing_org_without_allowed_domain_on_cloud(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            mock_sso_providers.return_value = {"google-oauth2": True}
            Organization.objects.create(name="Hogflix Movies")
            user_count = User.objects.count()
            org_count = Organization.objects.count()
            response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
            self.assertEqual(response.status_code, 302)

            url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
            url += f"?code=2&state={response.client.session['google-oauth2_state']}"
            mock_request.return_value.json.return_value = {
                "email_verified": True,
                "access_token": "123",
                "email": "jane@hogflix.posthog.com",
                "sub": "123",
            }
            response = self.client.get(url, follow=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)  # because `follow=True`
        self.assertRedirects(
            response,
            "/organization/confirm-creation?organization_name=&first_name=jane&email=jane%40hogflix.posthog.com",
        )  # page where user will create a new org

        # User and org are not created
        self.assertEqual(User.objects.count(), user_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def _org_enforcing_verified_domain(self) -> Organization:
        org = Organization.objects.create(name="Enforced org", enforce_verified_domains=True)
        OrganizationDomain.objects.create(
            domain="hogflix.posthog.com",
            verified_at=timezone.now(),
            organization=org,
        )
        Team.objects.create(organization=org, name="Enforced project")
        return org

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_login_refused_for_blocked_member_but_gated_for_blocked_admin(self, mock_sso_providers, mock_request):
        # A blocked member is refused outright; a blocked admin still completes the SSO login and
        # lands in a gated session so they can reach the enforcement escape hatch.
        with self.is_cloud(True):
            org = self._org_enforcing_verified_domain()
            member = User.objects.create_and_join(
                organization=org, email="outsider@gmail.com", password=None, first_name="Outsider"
            )

            response = self._complete_sso_for_email(mock_request, mock_sso_providers, "outsider@gmail.com")
            self.assertRedirects(response, "/login?error_code=verified_domain_required")
            self.assertNotIn("_auth_user_id", self.client.session)
            self.assertEqual(member.organization_memberships.count(), 1)

            member.organization_memberships.update(level=OrganizationMembership.Level.ADMIN)
            response = self._complete_sso_for_email(mock_request, mock_sso_providers, "outsider@gmail.com")
            self.assertRedirects(response, "/")
            self.assertIn("_auth_user_id", self.client.session)
            team = org.teams.first()
            assert team is not None
            gated = self.client.get(f"/api/projects/{team.id}/")
            self.assertEqual(gated.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(gated.json()["code"], "verified_domain_required")

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_login_allowed_for_member_on_verified_domain(self, mock_sso_providers, mock_request):
        with self.is_cloud(True):
            org = self._org_enforcing_verified_domain()
            User.objects.create_and_join(
                organization=org, email="insider@hogflix.posthog.com", password=None, first_name="Insider"
            )

            response = self._complete_sso_for_email(mock_request, mock_sso_providers, "insider@hogflix.posthog.com")

        self.assertRedirects(response, "/")
        self.assertIn("_auth_user_id", self.client.session)

    def _complete_sso_with_invite_id(self, mock_request, invite_id: str, email: str):
        begin = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(begin.status_code, status.HTTP_302_FOUND)
        state = self.client.session["google-oauth2_state"]
        session = self.client.session
        session["invite_id"] = invite_id
        session.save()
        url = reverse("social:complete", kwargs={"backend": "google-oauth2"}) + f"?code=2&state={state}"
        mock_request.return_value.json.return_value = {
            "access_token": "123",
            "email": email,
            "email_verified": True,
            "sub": "123",
        }
        return self.client.get(url, follow=True)

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_legacy_team_signup_token_respects_domain_enforcement(self, mock_sso_providers, mock_request):
        # TeamInviteSurrogate joins with no email binding and no expiry, so the surrogate branch runs
        # the domain gate itself — otherwise an old signup link silently voids the setting.
        mock_sso_providers.return_value = {"google-oauth2": True}
        with self.is_cloud(True):
            org = self._org_enforcing_verified_domain()
            team = org.teams.first()
            assert team is not None
            team.signup_token = "legacy-signup-token"
            team.save()

            response = self._complete_sso_with_invite_id(mock_request, "legacy-signup-token", "outsider@gmail.com")
            self.assertRedirects(response, "/login?error_code=invalid_invite")
            self.assertFalse(User.objects.filter(email="outsider@gmail.com").exists())

            # Without enforcement the legacy token keeps working — the gate must not kill it wholesale.
            org.enforce_verified_domains = False
            org.save()
            self._complete_sso_with_invite_id(mock_request, "legacy-signup-token", "outsider2@gmail.com")
            joined = User.objects.get(email="outsider2@gmail.com")
            self.assertTrue(joined.organizations.filter(pk=org.pk).exists())

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_invite_acceptance_blocked_for_unverified_domain(self, mock_sso_providers, mock_request):
        # Accepting an invite is a new join, so an outside-domain invitee into an enforcing org is
        # refused — this catches invites created before the restriction shipped.
        mock_sso_providers.return_value = {"google-oauth2": True}
        with self.is_cloud(True):
            org = self._org_enforcing_verified_domain()
            invite = OrganizationInvite.objects.create(organization=org, target_email="outsider@gmail.com")

            begin = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
            self.assertEqual(begin.status_code, status.HTTP_302_FOUND)
            state = self.client.session["google-oauth2_state"]
            session = self.client.session
            session["invite_id"] = str(invite.id)
            session.save()

            url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
            url += f"?code=2&state={state}"
            mock_request.return_value.json.return_value = {
                "email_verified": True,
                "access_token": "123",
                "email": "outsider@gmail.com",
                "sub": "123",
            }
            response = self.client.get(url, follow=True)

        self.assertRedirects(response, "/login?error_code=verified_domain_required")
        # The invite is left unconsumed and no account is created.
        self.assertTrue(OrganizationInvite.objects.filter(id=invite.id).exists())
        self.assertFalse(User.objects.filter(email="outsider@gmail.com").exists())

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_sso_invite_for_another_email_redirects_to_login(self, mock_sso_providers, mock_request):
        mock_sso_providers.return_value = {"google-oauth2": True}
        org = Organization.objects.create(name="Test org")
        invite = OrganizationInvite.objects.create(organization=org, target_email="invited@example.com")

        response = self._complete_sso_with_invite_id(mock_request, str(invite.id), "someone-else@example.com")

        self.assertRedirects(response, "/login?error_code=invite_email_mismatch")
        self.assertTrue(OrganizationInvite.objects.filter(id=invite.id).exists())
        self.assertFalse(User.objects.filter(email="someone-else@example.com").exists())

    @mock.patch("social_core.backends.base.BaseAuth.request")
    @mock.patch("posthog.api.authentication.get_instance_available_sso_providers")
    @pytest.mark.ee
    def test_first_time_sso_login_clears_password_and_passkeys_on_unverified_account(
        self, mock_sso_providers, mock_request
    ):
        mock_sso_providers.return_value = {"google-oauth2": True}

        new_org = Organization.objects.create(name="Hogflix Movies")
        OrganizationDomain.objects.create(
            domain="hogflix.posthog.com",
            verified_at=timezone.now(),
            jit_provisioning_enabled=True,
            organization=new_org,
        )
        Team.objects.create(organization=new_org, name="My First Project")

        existing_user = User.objects.create_and_join(
            organization=new_org,
            email="jane@hogflix.posthog.com",
            password=VALID_TEST_PASSWORD,
            first_name="Jane",
        )
        existing_user.is_email_verified = False
        existing_user.save()
        self.assertTrue(existing_user.has_usable_password())

        WebauthnCredential.objects.create(
            user=existing_user,
            credential_id=b"test-credential-id",
            label="Test passkey",
            public_key=b"test-public-key",
            algorithm=-7,
            counter=0,
            transports=["internal"],
            verified=True,
        )

        response = self.client.get(reverse("social:begin", kwargs={"backend": "google-oauth2"}))
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        url = reverse("social:complete", kwargs={"backend": "google-oauth2"})
        url += f"?code=2&state={response.client.session['google-oauth2_state']}"
        mock_request.return_value.json.return_value = {
            "email_verified": True,
            "access_token": "123",
            "email": "jane@hogflix.posthog.com",
            "sub": "123",
        }

        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertRedirects(response, "/")

        existing_user.refresh_from_db()
        self.assertTrue(existing_user.is_email_verified)
        self.assertFalse(existing_user.has_usable_password())
        self.assertFalse(WebauthnCredential.objects.filter(user=existing_user).exists())

    @parameterized.expand(
        [
            ("plain_path", "/next_path", "?next=%2Fnext_path"),
            ("another_project_by_id", "/project/{team_id}/dashboard/1", ""),
            ("another_project_by_token", "/project/{team_token}/surveys", ""),
        ]
    )
    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.api.signup.email_verification_code_verifier.send_code")
    def test_api_sign_up_next_param(
        self, _name, next_url, expected_query, mock_email_verifier, mock_is_email_available
    ):
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)
        other_team = Team.objects.create(organization=Organization.objects.create(name="Someone else's org"))

        with self.is_cloud(True):
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": "John",
                    "email": "hedgehog@posthog.com",
                    "password": VALID_TEST_PASSWORD,
                    "organization_name": "Hedgehogs United, LLC",
                    "role_at_organization": "product",
                    "next_url": next_url.format(team_id=other_team.pk, team_token=other_team.api_token),
                },
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = cast(User, User.objects.order_by("-pk")[0])
        response_data = response.json()

        self.assertEqual(
            response_data["redirect_url"],
            f"/verify_email/{user.uuid}{expected_query}",
        )
        mock_email_verifier.assert_called_once_with(user)

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.api.signup.email_verification_code_verifier.send_code")
    def test_api_sign_up_preserves_oauth_next_param_with_query_string(
        self, mock_email_verifier, mock_is_email_available
    ):
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)

        oauth_url = "/oauth/authorize?client_id=test123&redirect_uri=http://localhost:3000/callback&response_type=code"
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Jane",
                "email": "oauth-hedgehog@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "OAuth Hedgehogs, LLC",
                "role_at_organization": "product",
                "next_url": oauth_url,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = cast(User, User.objects.order_by("-pk")[0])
        response_data = response.json()

        expected_encoded = "%2Foauth%2Fauthorize%3Fclient_id%3Dtest123%26redirect_uri%3Dhttp%3A%2F%2Flocalhost%3A3000%2Fcallback%26response_type%3Dcode"
        self.assertEqual(
            response_data["redirect_url"],
            f"/verify_email/{user.uuid}?next={expected_encoded}",
        )
        mock_email_verifier.assert_called_once_with(user)

    @parameterized.expand(
        [
            ("plain_signup", "plain", PendingOAuthFlow.AUTHORIZE, "connector", True, "connector"),
            ("device_login_signup", "plain", PendingOAuthFlow.DEVICE, "device_login", True, "device_login"),
            ("social_signup", "social", PendingOAuthFlow.AUTHORIZE, "connector", True, "connector"),
            ("invite_signup", "invite", PendingOAuthFlow.AUTHORIZE, "connector", False, None),
            ("delegated_invite_signup", "delegated_invite", PendingOAuthFlow.AUTHORIZE, None, False, None),
        ]
    )
    @patch("posthoganalytics.group_identify")
    @patch("posthoganalytics.capture")
    def test_api_sign_up_reports_the_pending_oauth_connection(
        self,
        _name: str,
        signup_path: str,
        flow: PendingOAuthFlow,
        expected_skip_reason: str | None,
        expect_project_marked: bool,
        expected_ai_signup_source: str | None,
        mock_capture,
        mock_group_identify,
    ):
        email = "oauth-signup@posthog.com"
        self.client.cookies[PENDING_OAUTH_CONNECTION_COOKIE] = PendingOAuthConnection(
            client_name="Claude", client_id="https://claude.example.com/.well-known/oauth-client", flow=flow
        ).to_cookie_value()

        invite_organization: Optional[Organization] = None
        if signup_path == "plain":
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": "Jane",
                    "email": email,
                    "password": VALID_TEST_PASSWORD,
                    "role_at_organization": "product",
                    # The form prefills the client name, and the referrer is weaker evidence, so neither wins
                    "referral_source": "Claude",
                    "initial_referring_domain": AI_REFERRING_DOMAIN,
                },
            )
        elif signup_path == "social":
            session = self.client.session
            session["backend"] = "google-oauth2"
            session["email"] = email
            _store_social_signup_partial(session)
            session.save()
            response = self.client.post(
                "/api/social_signup/", {"first_name": "Jane", "organization_name": "Jane's Org"}
            )
        else:
            invite_organization = Organization.objects.create(name="Invited Org")
            Team.objects.create(organization=invite_organization)
            invite = OrganizationInvite.objects.create(
                target_email=email,
                organization=invite_organization,
                is_setup_delegation=signup_path == "delegated_invite",
            )
            response = self.client.post(
                f"/api/signup/{invite.id}/", {"first_name": "Jane", "password": VALID_TEST_PASSWORD}
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        properties = signup_calls[0].kwargs["properties"]
        self.assertEqual(properties["signup_oauth_client_name"], "Claude")
        self.assertEqual(properties["signup_oauth_client_id"], "https://claude.example.com/.well-known/oauth-client")
        self.assertEqual(properties["$set"]["signup_oauth_client_name"], "Claude")

        user = User.objects.get(email=email)
        if expected_skip_reason is not None:
            self.assertIsNotNone(user.onboarding_skipped_at)
            self.assertEqual(user.onboarding_skipped_reason, expected_skip_reason)
            expected_organization = invite_organization or user.organization
            assert expected_organization is not None
            self.assertEqual(user.onboarding_skipped_organization_id, expected_organization.id)
        else:
            self.assertIsNone(user.onboarding_skipped_at)
            self.assertIsNone(user.onboarding_skipped_reason)

        project_calls = [c for c in mock_group_identify.call_args_list if c.args[0] == "project"]
        if expect_project_marked:
            assert user.team is not None
            self.assertEqual(
                project_calls,
                [
                    mock.call(
                        "project",
                        str(user.team.uuid),
                        properties={
                            "created_via_oauth_client": "Claude",
                            "created_via_oauth_client_id": "https://claude.example.com/.well-known/oauth-client",
                        },
                    )
                ],
            )
        else:
            self.assertEqual(project_calls, [])

        ai_organization_calls = [
            c
            for c in mock_group_identify.call_args_list
            if c.args[0] == "organization" and AI_SIGNUP_SOURCE_PROPERTY in c.kwargs["properties"]
        ]
        if expected_ai_signup_source is not None:
            assert user.organization is not None
            expected_ai_properties = {
                AI_SIGNUP_SOURCE_PROPERTY: expected_ai_signup_source,
                AI_SIGNUP_CLIENT_PROPERTY: "Claude",
            }
            self.assertEqual(
                ai_organization_calls,
                [mock.call("organization", str(user.organization.id), properties=expected_ai_properties)],
            )
            self.assertLessEqual(expected_ai_properties.items(), properties.items())
        else:
            self.assertEqual(ai_organization_calls, [])
            self.assertNotIn(AI_SIGNUP_SOURCE_PROPERTY, properties)

    @parameterized.expand(
        [
            (
                "said_ai",
                "plain",
                {"referral_source": "ChatGPT recommended it"},
                {AI_SIGNUP_SOURCE_PROPERTY: "said_ai", AI_SIGNUP_CLIENT_PROPERTY: "chatgpt"},
            ),
            (
                "ai_referring_domain",
                "plain",
                {"initial_referring_domain": AI_REFERRING_DOMAIN, "initial_utm_source": "newsletter"},
                {AI_SIGNUP_SOURCE_PROPERTY: "ai_referrer", AI_SIGNUP_CLIENT_PROPERTY: AI_REFERRING_DOMAIN},
            ),
            (
                "ai_utm_source_on_social_signup",
                "social",
                {"initial_referring_domain": "$direct", "initial_utm_source": "perplexity.ai"},
                {AI_SIGNUP_SOURCE_PROPERTY: "ai_referrer", AI_SIGNUP_CLIENT_PROPERTY: "perplexity.ai"},
            ),
            (
                "said_ai_beats_ai_referrer",
                "plain",
                {"referral_source": "Gemini", "initial_referring_domain": AI_REFERRING_DOMAIN},
                {AI_SIGNUP_SOURCE_PROPERTY: "said_ai", AI_SIGNUP_CLIENT_PROPERTY: "gemini"},
            ),
            (
                "non_ai_answer",
                "plain",
                {"referral_source": "a colleague", "initial_referring_domain": "www.google.com"},
                None,
            ),
            ("no_signal", "social", {}, None),
        ]
    )
    @patch("posthoganalytics.group_identify")
    @patch("posthoganalytics.capture")
    def test_api_sign_up_marks_organizations_ai_sent(
        self,
        _name: str,
        signup_path: str,
        signal_fields: dict[str, str],
        expected_ai_properties: dict[str, str] | None,
        mock_capture,
        mock_group_identify,
    ):
        email = "ai-signup@example.com"

        if signup_path == "plain":
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": "Jane",
                    "email": email,
                    "password": VALID_TEST_PASSWORD,
                    "role_at_organization": "product",
                    **signal_fields,
                },
            )
        else:
            session = self.client.session
            session["backend"] = "google-oauth2"
            session["email"] = email
            _store_social_signup_partial(session)
            session.save()
            response = self.client.post(
                "/api/social_signup/", {"first_name": "Jane", "organization_name": "Jane's Org", **signal_fields}
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email=email)
        signup_calls = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "user signed up"]
        event_properties = signup_calls[0].kwargs["properties"]
        organization_calls = [c for c in mock_group_identify.call_args_list if c.args[0] == "organization"]
        if expected_ai_properties is None:
            self.assertNotIn(AI_SIGNUP_SOURCE_PROPERTY, event_properties)
            self.assertEqual(organization_calls, [])
        else:
            assert user.organization is not None
            self.assertLessEqual(expected_ai_properties.items(), event_properties.items())
            self.assertEqual(
                organization_calls,
                [mock.call("organization", str(user.organization.id), properties=expected_ai_properties)],
            )

    @pytest.mark.skip_on_multitenancy
    @patch("posthog.utils.get_ip_address", return_value="192.168.1.100")
    def test_signup_rate_limit_by_ip(self, mock_get_ip):
        # Ensure the internal system metrics org doesn't prevent org-creation
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)
        cache.clear()

        for i in range(3):
            failed = self.client.post("/api/signup/", {"first_name": "Failed", "email": f"failed{i}@example.com"})
            self.assertEqual(failed.status_code, status.HTTP_400_BAD_REQUEST)

        for i in range(6):
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": f"User{i}",
                    "email": f"user{i}@example.com",
                    "password": VALID_TEST_PASSWORD,
                    "organization_name": f"Org{i}",
                },
            )

            if i < 5:
                self.assertEqual(response.status_code, status.HTTP_201_CREATED, f"Request {i + 1} should succeed")
                # Clean up the created org and user to allow next signup
                Organization.objects.filter(for_internal_metrics=False).delete()
                User.objects.filter(email=f"user{i}@example.com").delete()
            else:
                self.assertEqual(
                    response.status_code, status.HTTP_429_TOO_MANY_REQUESTS, "6th signup should be rate limited"
                )
                self.assertIn("Retry-After", response.headers)

    @pytest.mark.skip_on_multitenancy
    @patch("posthog.utils.get_ip_address", return_value="192.168.1.100")
    def test_signup_rate_limits_failed_attempts_by_ip(self, mock_get_ip):
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)
        cache.clear()

        def signup(i: int):
            return self.client.post(
                "/api/signup/",
                {
                    "first_name": f"User{i}",
                    "email": f"user{i}@example.com",
                    "password": VALID_TEST_PASSWORD,
                    "organization_name": f"Org{i}",
                },
            )

        with time_machine.travel(datetime(2026, 1, 1, 12, 0, 0), tick=False) as traveller:
            for i in range(10):
                failed = self.client.post("/api/signup/", {"first_name": "Failed", "email": f"failed{i}@example.com"})
                self.assertEqual(failed.status_code, status.HTTP_400_BAD_REQUEST)

            self.assertEqual(signup(0).status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            traveller.shift(timedelta(hours=2))

            for i in range(5):
                self.assertEqual(signup(i).status_code, status.HTTP_201_CREATED, f"Signup {i + 1} should succeed")
                Organization.objects.filter(for_internal_metrics=False).delete()
                User.objects.filter(email=f"user{i}@example.com").delete()

    @pytest.mark.skip_on_multitenancy
    def test_signup_rate_limit_different_ips(self):
        """Test that different IPs can signup independently"""
        # Ensure the internal system metrics org doesn't prevent org-creation
        Organization.objects.create(name="PostHog Internal Metrics", for_internal_metrics=True)

        # Clear any existing rate limit cache
        cache.clear()

        # Test that different IPs can each make 5 signups
        for ip_suffix in range(2):
            ip = f"192.168.1.{100 + ip_suffix}"
            with patch("posthog.utils.get_ip_address", return_value=ip):
                for i in range(5):
                    response = self.client.post(
                        "/api/signup/",
                        {
                            "first_name": f"User{ip_suffix}_{i}",
                            "email": f"user{ip_suffix}_{i}@example.com",
                            "password": VALID_TEST_PASSWORD,
                            "organization_name": f"Org{ip_suffix}_{i}",
                        },
                    )
                    self.assertEqual(
                        response.status_code, status.HTTP_201_CREATED, f"Request from IP {ip} should succeed"
                    )
                    # Clean up the created org and user to allow next signup
                    Organization.objects.filter(for_internal_metrics=False).delete()
                    User.objects.filter(email=f"user{ip_suffix}_{i}@example.com").delete()


class TestSignupChallengeAPI(APIBaseTest):
    @classmethod
    def setUpTestData(cls):
        TEST_clear_instance_license_cache()

    @pytest.mark.skip_on_multitenancy
    @patch("posthog.workos_radar.create_challenge_nonce", return_value="challenge:abc123:uuid")
    @patch("posthog.workos_radar._log_radar_event")
    @patch("posthog.workos_radar._call_radar_api")
    @override_settings(
        WORKOS_RADAR_ENABLED=True,
        WORKOS_RADAR_API_KEY="test_key",
        CLOUDFLARE_TURNSTILE_SITE_KEY="site_key_123",
    )
    def test_signup_challenge_returns_428_with_nonce_and_site_key(
        self, mock_call_api, mock_log_event, mock_create_nonce
    ):
        from posthog.workos_radar import RadarAttempt, RadarVerdict

        mock_call_api.return_value = RadarAttempt(verdict=RadarVerdict.CHALLENGE)

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "challenge@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Test Org",
            },
        )

        self.assertEqual(response.status_code, 428)
        data = response.json()
        self.assertEqual(data["code"], "challenge_required")
        self.assertEqual(data["extra"]["challenge_nonce"], "challenge:abc123:uuid")
        self.assertEqual(data["extra"]["turnstile_site_key"], "site_key_123")

    @pytest.mark.skip_on_multitenancy
    @patch("posthog.workos_radar.workos_radar_report")
    @patch("posthog.workos_radar.verify_turnstile_token", return_value=True)
    @patch("posthog.workos_radar.consume_challenge_nonce", return_value="radar_att_01ABC")
    @patch("posthog.workos_radar._log_radar_event")
    @patch("posthog.workos_radar._call_radar_api")
    @patch("posthoganalytics.capture")
    @override_settings(WORKOS_RADAR_ENABLED=True, WORKOS_RADAR_API_KEY="test_key")
    def test_signup_challenge_resubmit_with_valid_token_succeeds(
        self, mock_capture, mock_call_api, mock_log_event, mock_consume_nonce, mock_verify_token, mock_put
    ):
        mock_put.return_value.status_code = 200

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/api/signup/",
                {
                    "first_name": "John",
                    "email": "challenge@posthog.com",
                    "password": VALID_TEST_PASSWORD,
                    "organization_name": "Test Org",
                    "turnstile_token": "valid_token",
                    "challenge_nonce": "challenge:abc123:uuid",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get(email="challenge@posthog.com")
        self.assertEqual(user.first_name, "John")
        mock_call_api.assert_not_called()
        mock_put.assert_called_once()
        assert mock_put.call_args[0][0] == "radar_att_01ABC"
        assert mock_put.call_args[1]["json"] == {"attempt_status": "success", "challenge_status": "success"}

    @parameterized.expand(
        [("string", "signals_abc", "signals_abc"), ("not_a_string", {"id": 1}, ""), ("null", None, "")]
    )
    @pytest.mark.skip_on_multitenancy
    @patch("posthog.workos_radar._call_radar_api")
    @override_settings(WORKOS_RADAR_ENABLED=True, WORKOS_RADAR_API_KEY="test_key")
    def test_signup_sends_the_browser_signals_token_to_radar(self, _name, token, expected, mock_call_api):
        from posthog.workos_radar import RadarAttempt, RadarVerdict

        mock_call_api.return_value = RadarAttempt(verdict=RadarVerdict.ALLOW)

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "John",
                "email": "signals@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Test Org",
                "radar_signals_id": token,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        assert mock_call_api.call_args[1]["signals_id"] == expected

    @pytest.mark.skip_on_multitenancy
    @patch("posthog.workos_radar._call_radar_api")
    @patch("posthoganalytics.capture")
    @override_settings(
        WORKOS_RADAR_ENABLED=True,
        WORKOS_RADAR_API_KEY="test_key",
        CLOUDFLARE_TURNSTILE_SITE_KEY="site_key_123",
    )
    def test_social_signup_skips_radar_evaluation(self, mock_capture, mock_call_api):
        session = self.client.session
        session["backend"] = "google-oauth2"
        session["email"] = "social@posthog.com"
        session["user_name"] = "Social User"
        _store_social_signup_partial(session)
        session.save()

        response = self.client.post(
            "/api/social_signup/",
            {
                "first_name": "Social",
                "organization_name": "Social Org",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        mock_call_api.assert_not_called()


class TestInviteSignupChallengeAPI(APIBaseTest):
    CONFIG_EMAIL = None

    @patch("posthog.workos_radar.create_challenge_nonce", return_value="challenge:invite123:uuid")
    @patch("posthog.workos_radar._log_radar_event")
    @patch("posthog.workos_radar._call_radar_api")
    @override_settings(
        WORKOS_RADAR_ENABLED=True,
        WORKOS_RADAR_API_KEY="test_key",
        CLOUDFLARE_TURNSTILE_SITE_KEY="site_key_123",
    )
    def test_invite_signup_challenge_returns_428_with_nonce_and_site_key(
        self, mock_call_api, mock_log_event, mock_create_nonce
    ):
        from posthog.workos_radar import RadarAttempt, RadarVerdict

        mock_call_api.return_value = RadarAttempt(verdict=RadarVerdict.CHALLENGE)

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="invite+challenge@posthog.com", organization=self.organization
        )

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {
                "first_name": "Jane",
                "password": VALID_TEST_PASSWORD,
            },
        )

        self.assertEqual(response.status_code, 428)
        data = response.json()
        self.assertEqual(data["code"], "challenge_required")
        self.assertEqual(data["extra"]["challenge_nonce"], "challenge:invite123:uuid")
        self.assertEqual(data["extra"]["turnstile_site_key"], "site_key_123")

    @parameterized.expand([("set_up", True, "client_123"), ("not_set_up", False, None)])
    def test_signup_pages_name_the_radar_client_while_radar_is_set_up(self, _name, enabled, expected):
        invite = OrganizationInvite.objects.create(target_email="invitee@posthog.com", organization=self.organization)

        with override_settings(
            WORKOS_RADAR_ENABLED=enabled, WORKOS_RADAR_API_KEY="test_key", WORKOS_RADAR_CLIENT_ID="client_123"
        ):
            precheck = self.client.post("/api/signup/precheck", {"email": "new@posthog.com"}).json()
            invite_page = self.client.get(f"/api/signup/{invite.id}/").json()

        assert precheck.get("radar_client_id") == expected
        assert invite_page.get("radar_client_id") == expected

    @override_settings(WORKOS_RADAR_ENABLED=True, WORKOS_RADAR_API_KEY="test_key", WORKOS_RADAR_CLIENT_ID="client_123")
    def test_the_invite_page_names_no_radar_client_to_a_signed_in_invitee(self):
        invite = OrganizationInvite.objects.create(target_email="invitee@posthog.com", organization=self.organization)
        self.client.force_login(User.objects.create_user("invitee@posthog.com", VALID_TEST_PASSWORD, "Invitee"))

        response = self.client.get(f"/api/signup/{invite.id}/")

        assert response.status_code == 200
        assert "radar_client_id" not in response.json()

    @patch("posthog.workos_radar._call_radar_api")
    @override_settings(WORKOS_RADAR_ENABLED=True, WORKOS_RADAR_API_KEY="test_key")
    def test_invite_signup_sends_the_browser_signals_token_to_radar(self, mock_call_api):
        from posthog.workos_radar import RadarAttempt, RadarVerdict

        mock_call_api.return_value = RadarAttempt(verdict=RadarVerdict.ALLOW)
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="invite+signals@posthog.com", organization=self.organization
        )

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Jane", "password": VALID_TEST_PASSWORD, "radar_signals_id": "signals_abc"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        assert mock_call_api.call_args[1]["signals_id"] == "signals_abc"


class TestPasskeySignupAPI(APIBaseTest):
    """
    Tests passkey signup flow, specifically that the temporary UUID generated during
    passkey registration becomes the user's actual UUID after signup.
    """

    @classmethod
    def setUpTestData(cls):
        TEST_clear_instance_license_cache()

    @pytest.mark.skip_on_multitenancy
    def test_passkey_signup_assigns_temporary_uuid_to_user(self):
        """
        When a user signs up with a passkey, the UUID generated during passkey registration
        should become the user's actual UUID.
        """
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        # Generate a UUID that would be created during passkey registration
        expected_uuid = uuid.uuid4()

        # Create a session and set the passkey data
        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "passkey_user@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(expected_uuid)
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"test-credential-id-12345"),
            "public_key": bytes_to_base64url(b"test-public-key-bytes"),
            "algorithm": -7,  # ES256
            "sign_count": 0,
            "transports": ["internal", "hybrid"],
        }
        session.create()

        # Set the session cookie on the client
        self.client.cookies["sessionid"] = session.session_key or ""

        # Complete signup (without password since using passkey)
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Passkey",
                "last_name": "User",
                "email": "passkey_user@posthog.com",
                "organization_name": "Passkey Org",
                "role_at_organization": "engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the user was created with the expected UUID
        user = User.objects.get(email="passkey_user@posthog.com")
        self.assertEqual(user.uuid, expected_uuid)

        # Verify the passkey credential was created and linked to the user
        from posthog.models.webauthn_credential import WebauthnCredential

        credential = WebauthnCredential.objects.get(user=user)
        self.assertEqual(credential.credential_id, b"test-credential-id-12345")
        self.assertTrue(credential.verified)

        # The user handle used during registration (user.uuid.bytes) matches the user's UUID
        self.assertEqual(user.uuid.bytes, expected_uuid.bytes)

    @pytest.mark.skip_on_multitenancy
    def test_passkey_signup_clears_session_data(self):
        """
        After successful passkey signup, the session data should be cleared.
        """
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        expected_uuid = uuid.uuid4()

        # Create a session and set the passkey data
        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "passkey_cleanup@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(expected_uuid)
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"test-credential-cleanup"),
            "public_key": bytes_to_base64url(b"test-public-key"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": [],
        }
        session.create()
        session_key = session.session_key

        # Set the session cookie on the client
        self.client.cookies["sessionid"] = session_key or ""

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Cleanup",
                "last_name": "Test",
                "email": "passkey_cleanup@posthog.com",
                "organization_name": "Cleanup Org",
                "role_at_organization": "engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Reload the session and verify data was cleared
        session = SessionStore(session_key=session_key)
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_EMAIL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_USER_UUID_KEY))

    @pytest.mark.skip_on_multitenancy
    def test_passkey_signup_marks_credentials_reviewed(self):
        # Self-created passkeys count as already-acknowledged: otherwise the user lands
        # on the credential review interstitial after signup and could revoke their only
        # login credential.
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "reviewed_passkey@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"reviewed-credential-id"),
            "public_key": bytes_to_base64url(b"reviewed-public-key"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.create()
        self.client.cookies["sessionid"] = session.session_key or ""

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Reviewed",
                "last_name": "Passkey",
                "email": "reviewed_passkey@posthog.com",
                "organization_name": "Reviewed Passkey Org",
                "role_at_organization": "engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email="reviewed_passkey@posthog.com")
        self.assertIsNotNone(user.credentials_reviewed_at)

        me_response = self.client.get("/api/users/@me/")
        self.assertEqual(me_response.status_code, status.HTTP_200_OK)
        self.assertFalse(me_response.json()["requires_credential_review"])

    @pytest.mark.skip_on_multitenancy
    def test_password_signup_generates_random_uuid(self):
        """
        When a user signs up with a password (not passkey), a random UUID should be generated
        (not using any session data).
        """
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Password",
                "last_name": "User",
                "email": "password_user@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Password Org",
                "role_at_organization": "engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email="password_user@posthog.com")

        # User should have a UUID (randomly generated)
        self.assertIsNotNone(user.uuid)

        # User should have a usable password
        self.assertTrue(user.has_usable_password())

        # No passkey credential should exist
        from posthog.models.webauthn_credential import WebauthnCredential

        self.assertEqual(WebauthnCredential.objects.filter(user=user).count(), 0)

    def test_password_required_without_passkey_credential(self):
        """
        When signing up without a passkey credential in the session, password is required.
        """
        count = User.objects.count()

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "No",
                "last_name": "Password",
                "email": "nopassword@posthog.com",
                "organization_name": "Test Org",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "password",
            },
        )
        self.assertEqual(User.objects.count(), count)

    def test_non_empty_password_required_without_passkey_credential(self):
        """
        When signing up without a passkey credential in the session, non-empty password is required.
        """
        count = User.objects.count()

        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "No",
                "last_name": "Password",
                "email": "nopassword@posthog.com",
                "password": "",
                "organization_name": "Test Org",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "password",
            },
        )
        self.assertEqual(User.objects.count(), count)

    @pytest.mark.skip_on_multitenancy
    def test_password_signup_with_passkey_in_session(self):
        """
        When a password is provided, password signup should work even if passkey data exists in session.
        This handles the case where a user registers a passkey but then reloads the page and tries to signup with a password.
        """
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        # Create a session and set passkey data (simulating a user who registered a passkey but reloaded)
        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "passkey_user@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"test-credential-id-12345"),
            "public_key": bytes_to_base64url(b"test-public-key-bytes"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.create()
        session_key = session.session_key

        # Set the session cookie on the client
        self.client.cookies["sessionid"] = session_key or ""

        # Sign up with a password (using a different email)
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Password",
                "last_name": "User",
                "email": "password_fallback@posthog.com",
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Password Fallback Org",
                "role_at_organization": "engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email="password_fallback@posthog.com")
        self.assertTrue(user.has_usable_password())

        # No passkey credential should exist for this user
        from posthog.models.webauthn_credential import WebauthnCredential

        self.assertEqual(WebauthnCredential.objects.filter(user=user).count(), 0)

        # Verify the passkey session data was cleared
        session = SessionStore(session_key=session_key)
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_EMAIL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_USER_UUID_KEY))

    @pytest.mark.skip_on_multitenancy
    def test_password_signup_with_passkey_in_session_same_email(self):
        """
        When a password is provided, password signup should work even if passkey data exists in session,
        even when using the same email that was used for passkey registration.
        """
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        passkey_email = "same_email@posthog.com"

        # Create a session and set passkey data
        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = passkey_email
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"test-credential-id-67890"),
            "public_key": bytes_to_base64url(b"test-public-key-bytes-67890"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.create()
        session_key = session.session_key

        # Set the session cookie on the client
        self.client.cookies["sessionid"] = session_key or ""

        # Sign up with a password using the same email
        response = self.client.post(
            "/api/signup/",
            {
                "first_name": "Password",
                "last_name": "SameEmail",
                "email": passkey_email,
                "password": VALID_TEST_PASSWORD,
                "organization_name": "Same Email Org",
                "role_at_organization": "engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email=passkey_email)
        self.assertTrue(user.has_usable_password())

        # No passkey credential should exist for this user
        from posthog.models.webauthn_credential import WebauthnCredential

        self.assertEqual(WebauthnCredential.objects.filter(user=user).count(), 0)

        # Verify the passkey session data was cleared
        session = SessionStore(session_key=session_key)
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_EMAIL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_USER_UUID_KEY))


class TestSignupSessionSaveRecovery(unittest.TestCase):
    def test_save_session_with_recovery_uses_save_when_row_exists(self):
        session = mock.Mock()

        _save_session_with_recovery(session)

        session.save.assert_called_once_with()
        session.create.assert_not_called()

    def test_save_session_with_recovery_recreates_session_on_update_error(self):
        session = mock.Mock()
        session.save.side_effect = UpdateError

        _save_session_with_recovery(session)

        session.save.assert_called_once_with()
        session.create.assert_called_once_with()


class TestInviteSignupAPI(APIBaseTest):
    """
    Tests the sign up process for users with an invite (i.e. existing organization).
    """

    CONFIG_EMAIL = None

    # Invite pre-validation

    def test_api_invite_sign_up_prevalidate(self):
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+19@posthog.com", organization=self.organization
        )

        response = self.client.get(f"/api/signup/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "id": str(invite.id),
                "target_email": "test+19@posthog.com",
                "first_name": "",
                "organization_name": self.CONFIG_ORGANIZATION_NAME,
            },
        )

    def test_api_invite_sign_up_with_first_name_prevalidate(self):
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+58@posthog.com",
            organization=self.organization,
            first_name="Jane",
        )

        response = self.client.get(f"/api/signup/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "id": str(invite.id),
                "target_email": "test+58@posthog.com",
                "first_name": "Jane",
                "organization_name": self.CONFIG_ORGANIZATION_NAME,
            },
        )

    def test_api_invite_sign_up_prevalidate_for_existing_user(self):
        user = self._create_user("test+29@posthog.com", VALID_TEST_PASSWORD)
        new_org = Organization.objects.create(name="Test, Inc")
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+29@posthog.com", organization=new_org
        )

        self.client.force_login(user)
        response = self.client.get(f"/api/signup/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            {
                "id": str(invite.id),
                "target_email": "test+29@posthog.com",
                "first_name": "",
                "organization_name": "Test, Inc",
            },
        )

    @parameterized.expand(
        [
            ("inviting_organization_is_exclusive", "inviting", False, "exclusive_membership", False),
            ("current_organization_is_exclusive", "current", False, "exclusive_membership", True),
            ("already_a_member_of_the_exclusive_organization", "inviting", True, "user_already_member", None),
        ]
    )
    def test_api_invite_sign_up_prevalidate_with_exclusive_membership(
        self, _name, exclusive, already_member, expected_code, detail_names_exclusive_org
    ):
        user = self._create_user("test+30@posthog.com", VALID_TEST_PASSWORD)
        inviting_org = Organization.objects.create(name="Test, Inc")
        if already_member:
            user.join(organization=inviting_org)
        exclusive_org = inviting_org if exclusive == "inviting" else self.organization
        exclusive_org.available_product_features = [
            {"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}
        ]
        exclusive_org.enforce_exclusive_membership = True
        exclusive_org.save()
        invite = OrganizationInvite.objects.create(target_email="test+30@posthog.com", organization=inviting_org)

        self.client.force_login(user)
        response = self.client.get(f"/api/signup/{invite.id}/")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], expected_code)
        if detail_names_exclusive_org is True:
            self.assertIn(exclusive_org.name, response.json()["detail"])
        elif detail_names_exclusive_org is False:
            self.assertNotIn(exclusive_org.name, response.json()["detail"])

    def test_api_invite_sign_up_prevalidate_invalid_invite(self):
        for invalid_invite in [uuid.uuid4(), "abc", "1234"]:
            response = self.client.get(f"/api/signup/{invalid_invite}/")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                response.json(),
                {
                    "type": "validation_error",
                    "code": "invalid_input",
                    "detail": "The provided invite ID is not valid.",
                    "attr": None,
                },
            )

    @patch("posthog.utils.get_ip_address", return_value="192.168.1.100")
    def test_invite_signup_attempts_are_limited_by_ip_but_page_loads_are_not(self, _mock_get_ip):
        cache.clear()
        invite_url = f"/api/signup/{uuid.uuid4()}/"
        attempt = {"first_name": "Bob", "password": VALID_TEST_PASSWORD}

        for _ in range(10):
            assert self.client.post(invite_url, attempt).status_code == status.HTTP_400_BAD_REQUEST

        assert self.client.post(invite_url, attempt).status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert self.client.get(invite_url).status_code == status.HTTP_400_BAD_REQUEST

    def test_existing_user_cant_claim_invite_if_it_doesnt_match_target_email(self):
        user = self._create_user("test+39@posthog.com", VALID_TEST_PASSWORD)
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+49@posthog.com", organization=self.organization
        )

        self.client.force_login(user)
        response = self.client.get(f"/api/signup/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_recipient",
                "detail": "This invite is intended for another email address.",
                "attr": None,
            },
        )

    def test_api_invite_sign_up_prevalidate_expired_invite(self):
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+59@posthog.com", organization=self.organization
        )
        invite.created_at = datetime(2020, 12, 1, tzinfo=ZoneInfo("UTC"))
        invite.save()

        response = self.client.get(f"/api/signup/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "expired",
                "detail": "This invite has expired. Please ask your admin for a new one.",
                "attr": None,
            },
        )

    # Signup (using invite)

    def test_api_invite_sign_up_preserves_next_param(self):
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+next@posthog.com", organization=self.organization
        )

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {
                "first_name": "Alice",
                "password": VALID_TEST_PASSWORD,
                "role_at_organization": "Engineering",
                "next_url": "/oauth/authorize?client_id=test123",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.json()["redirect_url"], "/oauth/authorize?client_id=test123")

    @patch("posthoganalytics.capture")
    def test_api_invite_sign_up(self, mock_capture):
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+99@posthog.com", organization=self.organization
        )

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {
                "first_name": "Alice",
                "password": VALID_TEST_PASSWORD,
                "email_opt_in": True,
                "role_at_organization": "Engineering",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = cast(User, User.objects.order_by("-pk")[0])
        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "last_name": "",
                "first_name": "Alice",
                "email": "test+99@posthog.com",
                "redirect_url": "/",
                "is_email_verified": False,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "Engineering",
            },
        )

        # User is now a member of the organization
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(
            user.organization_memberships.first().organization,  # type: ignore
            self.organization,
        )

        # Defaults are set correctly
        self.assertEqual(user.organization, self.organization)
        self.assertEqual(user.team, self.team)

        # Assert that the user was properly created
        self.assertEqual(user.first_name, "Alice")
        self.assertEqual(user.email, "test+99@posthog.com")
        self.assertEqual(user.role_at_organization, "Engineering")

        # Assert that the sign up event & identify calls were sent to PostHog analytics
        mock_capture.assert_called_once()
        self.assertEqual(user.distinct_id, mock_capture.call_args.kwargs["distinct_id"])
        self.assertEqual("user signed up", mock_capture.call_args.kwargs["event"])
        self.assertEqual(
            "Engineering",
            mock_capture.call_args[1]["properties"]["role_at_organization"],
        )
        # Assert that key properties were set properly
        event_props = mock_capture.call_args.kwargs["properties"]
        self.assertEqual(event_props["is_first_user"], False)
        self.assertEqual(event_props["is_organization_first_user"], False)
        self.assertEqual(event_props["new_onboarding_enabled"], False)
        self.assertEqual(
            event_props["signup_backend_processor"],
            "OrganizationInviteSignupSerializer",
        )
        self.assertEqual(event_props["signup_social_provider"], "")
        self.assertEqual(event_props["realm"], get_instance_realm())

        # Assert that the user is logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["email"], "test+99@posthog.com")

        # Assert that the password was correctly saved
        self.assertTrue(user.check_password(VALID_TEST_PASSWORD))

    @pytest.mark.ee
    def test_api_invite_sign_up_where_there_are_no_default_non_private_projects(self):
        self.client.logout()
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+private@posthog.com", organization=self.organization
        )

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()

        AccessControl.objects.create(
            team=self.team,
            access_level="none",
            resource="project",
            resource_id=str(self.team.id),
        )

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Alice", "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = cast(User, User.objects.order_by("-pk")[0])
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(user.organization, self.organization)
        # here
        self.assertEqual(
            user.current_team, None
        )  # User is not assigned to a project, as there are no non-private projects
        self.assertEqual(user.team, None)

    def test_api_invite_sign_up_where_default_project_is_private(self):
        self.client.logout()

        # Create a separate organization with advanced permissions enabled
        organization = Organization.objects.create(name="Test Organization")
        organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        organization.save()

        # Create private team (restricted)
        private_team = Team.objects.create(name="Default project", organization=organization)
        AccessControl.objects.create(
            team=private_team,
            access_level="none",
            resource="project",
            resource_id=str(private_team.id),
        )
        # Create unrestricted team (no access control = default member access)
        team_2 = Team.objects.create(name="Public project", organization=organization)
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+privatepublic@posthog.com",
            organization=organization,
        )
        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Charlie", "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = cast(User, User.objects.order_by("-pk")[0])
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(user.organization, organization)
        self.assertEqual(user.current_team, team_2)
        self.assertEqual(user.team, team_2)

    def test_api_invite_signup_invite_has_private_project_access(self):
        self.client.logout()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        private_project = Team.objects.create(name="Private project", organization=self.organization)
        AccessControl.objects.create(
            team=private_project,
            access_level="none",
            resource="project",
            resource_id=str(private_project.id),
        )
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+privatepublic@posthog.com",
            level=OrganizationMembership.Level.MEMBER,
            organization=self.organization,
            private_project_access=[{"id": private_project.id, "level": "admin"}],
        )
        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Charlie", "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = cast(User, User.objects.order_by("-pk")[0])
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(user.organization, self.organization)
        teams = user.teams.filter(organization=self.organization)
        # user should have access to the private project
        self.assertTrue(teams.filter(pk=private_project.pk).exists())
        org_membership = OrganizationMembership.objects.get(organization=self.organization, user=user)
        access_control = AccessControl.objects.get(
            team=private_project,
            resource="project",
            resource_id=str(private_project.id),
            organization_member=org_membership,
        )
        assert access_control.access_level == "admin"
        self.assertEqual(teams.count(), 2)

    def test_api_invite_signup_private_project_access_team_no_longer_exists(self):
        self.client.logout()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        private_project = Team.objects.create(name="Private project", organization=self.organization)
        AccessControl.objects.create(
            team=private_project,
            access_level="none",
            resource="project",
            resource_id=str(private_project.id),
        )
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+privatepublic@posthog.com",
            level=OrganizationMembership.Level.MEMBER,
            organization=self.organization,
            private_project_access=[{"id": private_project.id, "level": "admin"}],
        )
        private_project.delete()
        assert not Team.objects.filter(pk=private_project.pk).exists()

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Charlie", "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = cast(User, User.objects.order_by("-pk")[0])
        self.assertEqual(user.organization_memberships.count(), 1)
        self.assertEqual(user.organization, self.organization)
        teams = user.teams.filter(organization=self.organization)
        self.assertEqual(teams.count(), 1)

    def test_api_invite_sign_up_member_joined_email_is_not_sent_for_initial_member(self):
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+100@posthog.com", organization=self.organization
        )

        with override_settings(EMAIL_HOST="localhost"):
            with self.settings(
                EMAIL_ENABLED=True,
                SITE_URL="http://test.posthog.com",
            ):
                response = self.client.post(
                    f"/api/signup/{invite.id}/",
                    {
                        "first_name": "Alice",
                        "password": VALID_TEST_PASSWORD,
                    },
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        member_join_emails = [m for m in mail.outbox if "joined you on PostHog" in m.subject]
        self.assertEqual(len(member_join_emails), 0)
        # Verify invite signup still sends verification email to the new user.
        self.assertEqual(len(mail.outbox), 1)
        self.assertListEqual(mail.outbox[0].to, ['"Alice" <test+100@posthog.com>'])

    def test_api_invite_sign_up_member_joined_email_is_sent_for_next_members(self):
        with override_settings(EMAIL_HOST="localhost"):
            initial_user = User.objects.create_and_join(self.organization, "test+420@posthog.com", None)

            invite: OrganizationInvite = OrganizationInvite.objects.create(
                target_email="test+100@posthog.com", organization=self.organization
            )

            with self.settings(EMAIL_ENABLED=True, SITE_URL="http://test.posthog.com"):
                response = self.client.post(
                    f"/api/signup/{invite.id}/",
                    {
                        "first_name": "Alice",
                        "password": VALID_TEST_PASSWORD,
                    },
                )

            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

            self.assertEqual(len(mail.outbox), 2)
            # Someone joined email is sent to the initial user
            self.assertListEqual(mail.outbox[0].to, [initial_user.email])
            # Verify email is sent to the new user (formatted with name)
            self.assertListEqual(mail.outbox[1].to, ['"Alice" <test+100@posthog.com>'])

    def test_api_invite_sign_up_member_joined_email_is_not_sent_if_disabled(self):
        initial_user = User.objects.create_and_join(self.organization, "test+420@posthog.com", None)
        initial_user.partial_notification_settings = {
            "organization_member_join_email_disabled": {str(self.organization.id): True}
        }
        initial_user.save()

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+100@posthog.com", organization=self.organization
        )

        with override_settings(EMAIL_HOST="localhost"):
            with self.settings(
                EMAIL_ENABLED=True,
                SITE_URL="http://test.posthog.com",
            ):
                response = self.client.post(
                    f"/api/signup/{invite.id}/",
                    {
                        "first_name": "Alice",
                        "password": VALID_TEST_PASSWORD,
                    },
                )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        member_join_emails = [m for m in mail.outbox if "joined you on PostHog" in m.subject]
        self.assertEqual(len(member_join_emails), 0)

    @patch("posthoganalytics.capture")
    @patch("posthog.tasks.sync_billing.sync_members_to_billing.delay")
    def test_existing_user_can_sign_up_to_a_new_organization(self, mock_sync_delay, mock_capture):
        user = self._create_user("test+159@posthog.com", VALID_TEST_PASSWORD, role_at_organization="product")
        new_org = Organization.objects.create(name="TestCo")
        new_team = Team.objects.create(organization=new_org)
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+159@posthog.com", organization=new_org
        )

        self.client.force_login(user)

        count = User.objects.count()

        try:
            from ee.models.license import License, LicenseManager
        except ImportError:
            pass
        else:
            super(LicenseManager, cast(LicenseManager, License.objects)).create(
                key="key_123",
                plan="enterprise",
                valid_until=datetime(2038, 1, 19, 3, 14, 7),
            )

        mock_sync_delay.reset_mock()
        with self.is_cloud(True), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/api/signup/{invite.id}/")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "last_name": "",
                "first_name": "",
                "email": "test+159@posthog.com",
                "redirect_url": "/",
                "is_email_verified": None,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": "product",
            },
        )

        # No new user is created
        self.assertEqual(User.objects.count(), count)

        # User is now a member of the organization
        user.refresh_from_db()
        self.assertEqual(user.organization_memberships.count(), 2)
        self.assertTrue(user.organization_memberships.filter(organization=new_org).exists())

        # User is now changed to the new organization
        self.assertEqual(user.organization, new_org)
        self.assertEqual(user.team, new_team)

        # User is not changed
        self.assertEqual(user.first_name, "")
        self.assertEqual(user.email, "test+159@posthog.com")
        self.assertFalse(user.is_staff)  # Not first user in the instance
        self.assertEqual(user.role_at_organization, "product")

        # Assert that the sign up event & identify calls were sent to PostHog analytics
        mock_capture.assert_called_once_with(
            event="user joined organization",
            distinct_id=user.distinct_id,
            properties={
                "organization_id": str(new_org.id),
                "user_number_of_org_membership": 2,
                "org_current_invite_count": 0,
                "org_current_project_count": 1,
                "org_current_members_count": 1,
                "$set": ANY,
            },
            groups={"instance": ANY, "organization": str(new_org.id)},
        )

        # Assert that the user remains logged in
        response = self.client.get("/api/users/@me/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Assert that the billing sync was enqueued for the newly joined organization
        mock_sync_delay.assert_called_once_with(str(new_org.id))

    @patch("posthoganalytics.capture")
    def test_cannot_use_claim_invite_endpoint_to_update_user(self, mock_capture):
        """
        Tests that a user cannot use the claim invite endpoint to change their name or password
        (as this endpoint does not do any checks that might be required).
        """
        new_org = Organization.objects.create(name="TestCo")
        user = self._create_user("test+189@posthog.com", VALID_TEST_PASSWORD)
        user2 = self._create_user("test+949@posthog.com")
        user2.join(organization=new_org)

        Team.objects.create(organization=new_org)
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+189@posthog.com", organization=new_org
        )

        self.client.force_login(user)

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Bob", "password": VALID_TEST_PASSWORD + "_new"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.json(),
            {
                "id": user.pk,
                "uuid": str(user.uuid),
                "distinct_id": user.distinct_id,
                "last_name": "",
                "first_name": "",
                "email": "test+189@posthog.com",
                "redirect_url": "/",
                "is_email_verified": None,
                "hedgehog_config": None,
                "type": "human",
                "role_at_organization": None,
            },  # note the unchanged attributes
        )

        # User is subscribed to the new organization
        user.refresh_from_db()
        self.assertTrue(user.organization_memberships.filter(organization=new_org).exists())

        # User is not changed
        self.assertEqual(user.first_name, "")
        self.assertFalse(user.check_password(VALID_TEST_PASSWORD + "_new"))  # Password is not updated

        # Assert that the sign up event & identify calls were sent to PostHog analytics
        mock_capture.assert_called_once_with(
            event="user joined organization",
            distinct_id=user.distinct_id,
            properties={
                "organization_id": str(new_org.id),
                "user_number_of_org_membership": 2,
                "org_current_invite_count": 0,
                "org_current_project_count": 1,
                "org_current_members_count": 2,
                "$set": ANY,
            },
            groups={"instance": ANY, "organization": str(new_org.id)},
        )

    def test_cant_claim_sign_up_invite_without_required_attributes(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        required_attributes = ["first_name", "password"]

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+799@posthog.com", organization=self.organization
        )

        for attribute in required_attributes:
            body = {"first_name": "Charlie", "password": VALID_TEST_PASSWORD}
            body.pop(attribute)

            response = self.client.post(f"/api/signup/{invite.id}/", body)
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

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def test_cant_claim_invite_sign_up_with_short_password(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+799@posthog.com", organization=self.organization
        )

        response = self.client.post(f"/api/signup/{invite.id}/", {"first_name": "Charlie", "password": "123"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "password_too_short",
                "detail": "This password is too short. It must contain at least 8 characters.",
                "attr": "password",
            },
        )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    @parameterized.expand([("unknown_uuid", str(uuid.uuid4())), ("malformed", "not-a-uuid")])
    def test_cant_claim_invalid_invite(self, _name, invite_id):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        response = self.client.post(
            f"/api/signup/{invite_id}/",
            {"first_name": "Charlie", "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "The provided invite ID is not valid.",
                "attr": None,
            },
        )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def test_cant_claim_expired_invite(self):
        count: int = User.objects.count()
        team_count: int = Team.objects.count()
        org_count: int = Organization.objects.count()

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+799@posthog.com", organization=self.organization
        )
        invite.created_at = datetime(2020, 3, 3, tzinfo=ZoneInfo("UTC"))
        invite.save()

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Charlie", "password": VALID_TEST_PASSWORD},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "expired",
                "detail": "This invite has expired. Please ask your admin for a new one.",
                "attr": None,
            },
        )

        self.assertEqual(User.objects.count(), count)
        self.assertEqual(Team.objects.count(), team_count)
        self.assertEqual(Organization.objects.count(), org_count)

    def test_api_signup_with_sso_enforced_fails(self):
        """Test that users cannot sign up with email/password when SSO is enforced."""

        organization = Organization.objects.create(name="Test Org")
        organization.available_product_features = [
            {"key": AvailableFeature.SSO_ENFORCEMENT, "name": AvailableFeature.SSO_ENFORCEMENT},
            {"key": AvailableFeature.SAML, "name": AvailableFeature.SAML},
        ]
        organization.save()
        domain = OrganizationDomain.objects.create(
            domain="posthog_sss_test.com", organization=organization, sso_enforcement="saml", verified_at=timezone.now()
        )
        config = IdentityProviderConfig.objects.create(
            organization=organization,
            config_scope="saml",
            domain_scope="all",
            saml_entity_id="https://idp.example.com",
            saml_acs_url="https://idp.example.com/saml",
            saml_x509_cert="test-certificate",
        )
        LinkedIdentityProviderConfig.objects.create(organization_domain=domain, identity_provider_config=config)

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="test+sso@posthog_sss_test.com", organization=organization
        )

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {
                "first_name": "Alice",
                "password": VALID_TEST_PASSWORD,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "sso_enforced",
                "detail": "Sign up with a password is disabled because SSO login is enforced for this domain. Please log in with your SSO credentials.",
                "attr": None,
            },
        )

        # Verify no user was created and invite was not used
        self.assertFalse(User.objects.filter(email="test+sso@posthog.com").exists())
        self.assertFalse(OrganizationInvite.objects.filter(target_email="test+sso@posthog.com").exists())

    def test_api_signup_with_domain_enforcement_blocks_unverified_domain_invite(self):
        # A pre-existing invite to an outside domain must not be acceptable with a password once the
        # org requires a verified email domain — otherwise it's a bypass of the boundary.
        organization = Organization.objects.create(name="Test Org", enforce_verified_domains=True)
        OrganizationDomain.objects.create(domain="hogflix.com", organization=organization, verified_at=timezone.now())
        invite = OrganizationInvite.objects.create(target_email="outsider@gmail.com", organization=organization)

        response = self.client.post(
            f"/api/signup/{invite.id}/", {"first_name": "Alice", "password": VALID_TEST_PASSWORD}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "verified_domain_required")
        self.assertFalse(User.objects.filter(email="outsider@gmail.com").exists())

    # Social signup (use invite)

    def test_api_social_invite_sign_up(self):
        Organization.objects.all().delete()  # Can only create organizations in fresh instances
        # Simulate SSO process started
        session = self.client.session
        session.update(
            {
                "backend": "google-oauth2",
                "email": "test_api_social_invite_sign_up@posthog.com",
            }
        )
        _store_social_signup_partial(session)
        session.save()

        response = self.client.post(
            "/api/social_signup",
            {
                "organization_name": "Org test_api_social_invite_sign_up",
                "first_name": "Max",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(response.json(), {"continue_url": "/complete/google-oauth2/"})

        # Check the organization and user were created
        self.assertEqual(
            User.objects.filter(
                email="test_api_social_invite_sign_up@posthog.com",
                first_name="Max",
                is_email_verified=True,
            ).count(),
            1,
        )
        self.assertEqual(
            Organization.objects.filter(name="Org test_api_social_invite_sign_up").count(),
            1,
        )

    def test_api_social_sign_up_accepts_a_blank_role(self):
        Organization.objects.all().delete()  # Can only create organizations in fresh instances
        session = self.client.session
        session.update({"backend": "google-oauth2", "email": "blank_role@posthog.com"})
        _store_social_signup_partial(session)
        session.save()

        response = self.client.post(
            "/api/social_signup",
            {
                "organization_name": "Org blank role",
                "first_name": "Max",
                "role_at_organization": "",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.api.signup.email_verification_code_verifier.send_code")
    def test_api_social_invite_sign_up_if_email_verification_on(self, email_mock, email_available_mock):
        """Test to make sure that social signups skip email verification"""
        Organization.objects.all().delete()  # Can only create organizations in fresh instances
        # Simulate SSO process started
        session = self.client.session
        session.update(
            {
                "backend": "google-oauth2",
                "email": "test_api_social_invite_sign_up_with_verification@posthog.com",
            }
        )
        _store_social_signup_partial(session)
        session.save()

        response = self.client.post(
            "/api/social_signup",
            {
                "organization_name": "Org test_api_social_invite_sign_up_with_verification",
                "first_name": "Max",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(response.json(), {"continue_url": "/complete/google-oauth2/"})

        # Check the organization and user were created
        self.assertEqual(
            User.objects.filter(
                email="test_api_social_invite_sign_up_with_verification@posthog.com",
                first_name="Max",
            ).count(),
            1,
        )
        self.assertEqual(
            Organization.objects.filter(name="Org test_api_social_invite_sign_up_with_verification").count(),
            1,
        )
        me_response = self.client.get("/api/users/@me/")
        self.assertEqual(me_response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [("missing_partial", "missing"), ("different_backend", "backend"), ("different_email", "email")]
    )
    def test_social_signup_rejects_session_fields_from_another_flow(self, _name: str, mismatch: str):
        Organization.objects.all().delete()
        session = self.client.session
        session.update({"backend": "google-oauth2", "email": "member@example.com"})
        _store_social_signup_partial(session)
        if mismatch == "missing":
            session.pop("partial_pipeline_token")
        elif mismatch == "backend":
            session["backend"] = "github"
        else:
            session["email"] = "other@example.com"
        session.save()
        response = self.client.post("/api/social_signup/", {"organization_name": "Example", "first_name": "Member"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(email__in=["member@example.com", "other@example.com"]).exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_cannot_use_social_invite_sign_up_if_social_session_is_not_active(self):
        Organization.objects.all().delete()  # Can only create organizations in fresh instances

        response = self.client.post(
            "/api/social_signup",
            {"organization_name": "Tech R Us", "first_name": "Max"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": "Inactive social login session. Go to /login and log in before continuing.",
                "attr": None,
            },
        )
        self.assertEqual(len(self.client.session.keys()), 0)  # Nothing is saved in the session

    def test_cannot_use_social_invite_sign_up_without_required_attributes(self):
        Organization.objects.all().delete()  # Can only create organizations in fresh instances

        response = self.client.post("/api/social_signup", {})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "type": "validation_error",
                "code": "required",
                "detail": "This field is required.",
                "attr": "organization_name",
            },
        )
        self.assertEqual(len(self.client.session.keys()), 0)  # Nothing is saved in the session

    def test_invite_an_already_existing_user(self):
        # Given an existing user
        user = self._create_user("test+29@posthog.com", VALID_TEST_PASSWORD)

        # IF an invitation is sent to that particular user
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email=user.email, organization=self.organization
        )

        # AND if the user is trying to accept the invite.
        response = self.client.get(f"/api/signup/{invite.id}/")

        # THEN the request should fail
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # AND then
        self.assertEqual(response.json()["code"], "account_exists")

        # AND then
        self.assertEqual(response.json()["detail"], f"/login?next=/signup/{invite.id}")

    @patch("posthog.workos_radar.workos_radar_report")
    @patch("posthog.workos_radar.verify_turnstile_token", return_value=True)
    @patch("posthog.workos_radar.consume_challenge_nonce", return_value="radar_att_02DEF")
    @patch("posthog.workos_radar._log_radar_event")
    @patch("posthog.workos_radar._call_radar_api")
    @patch("posthoganalytics.capture")
    @override_settings(WORKOS_RADAR_ENABLED=True, WORKOS_RADAR_API_KEY="test_key")
    def test_invite_signup_challenge_resubmit_with_turnstile_token_succeeds(
        self, mock_capture, mock_call_api, mock_log_event, mock_consume_nonce, mock_verify_token, mock_put
    ):
        mock_put.return_value.status_code = 200
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="challenge+test@posthog.com", organization=self.organization
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/signup/{invite.id}/",
                {
                    "first_name": "Challenged",
                    "password": VALID_TEST_PASSWORD,
                    "turnstile_token": "valid_token_from_cf",
                    "challenge_nonce": "challenge:abc123:uuid",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        assert [c[0][0] for c in mock_put.call_args_list] == ["radar_att_02DEF"]
        user = User.objects.get(email="challenge+test@posthog.com")
        self.assertEqual(user.first_name, "Challenged")
        mock_consume_nonce.assert_called_once()
        mock_verify_token.assert_called_once()

    def test_process_social_invite_signup_returns_none_for_nonexistent_invite(self):
        nonexistent_id = str(uuid.uuid4())
        result = process_social_invite_signup(
            mock.MagicMock(), nonexistent_id, "test@example.com", "Test User", backend=mock.MagicMock()
        )
        self.assertIsNone(result)

    @parameterized.expand([("organization_invite", False), ("legacy_team_signup_token", True)])
    def test_process_social_invite_signup_skips_a_join_that_exclusive_membership_refuses(self, _name, legacy_token):
        # The login goes on without the join, the same as a refused domain auto-join.
        other_organization = Organization.objects.create(name="Other org")
        other_organization.available_product_features = [
            {"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}
        ]
        other_organization.enforce_exclusive_membership = True
        other_organization.save()
        user = User.objects.create_and_join(organization=other_organization, email="joiner@example.com", password=None)
        invite = OrganizationInvite.objects.create(target_email=user.email, organization=self.organization)
        invite_id = str(invite.id)
        if legacy_token:
            invite_id = self.team.signup_token = "legacy-signup-token"
            self.team.save()

        result = process_social_invite_signup(
            mock.MagicMock(),
            invite_id,
            user.email,
            "Joiner",
            user,
            backend=mock.MagicMock(),
        )

        self.assertEqual(result, user)
        self.assertFalse(user.organizations.filter(pk=self.organization.pk).exists())
        self.assertTrue(OrganizationInvite.objects.filter(pk=invite.pk).exists())

    def test_process_social_invite_signup_raises_auth_failed_when_account_creation_fails(self):
        # SocialAuthExceptionMiddleware redirects only AuthException and DRF errors to the login page, anything else is a 500
        invite = OrganizationInvite.objects.create(target_email="collision@example.com", organization=self.organization)
        strategy = mock.MagicMock()
        strategy.create_user.side_effect = IntegrityError("duplicate key value violates unique constraint")

        with self.assertRaises(AuthFailed) as ctx:
            process_social_invite_signup(
                strategy, str(invite.id), "collision@example.com", "Collision", backend=mock.MagicMock()
            )

        self.assertIn("Account unable to be created", str(ctx.exception))

    @pytest.mark.skip_on_multitenancy
    def test_password_invite_signup_with_passkey_in_session(self):
        """
        When a password is provided for invite signup, it should work even if passkey data exists in session.
        This handles the case where a user registers a passkey but then reloads the page and tries to signup with a password.
        """
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        # Create an invite
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="password_invite_user@posthog.com", organization=self.organization
        )

        # Create a session and set passkey data (simulating a user who registered a passkey but reloaded)
        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "passkey_user@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"test-credential-id-invite"),
            "public_key": bytes_to_base64url(b"test-public-key-invite"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.create()
        session_key = session.session_key

        # Set the session cookie on the client
        self.client.cookies["sessionid"] = session_key or ""

        # Sign up with a password using the invite
        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {
                "first_name": "Password",
                "last_name": "Invite",
                "password": VALID_TEST_PASSWORD,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email="password_invite_user@posthog.com")
        self.assertTrue(user.has_usable_password())

        # No passkey credential should exist for this user
        from posthog.models.webauthn_credential import WebauthnCredential

        self.assertEqual(WebauthnCredential.objects.filter(user=user).count(), 0)

        # Verify the passkey session data was cleared
        session = SessionStore(session_key=session_key)
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_EMAIL_KEY))
        self.assertIsNone(session.get(WEBAUTHN_SIGNUP_USER_UUID_KEY))

    @parameterized.expand(
        [
            ("org_enforces_2fa", True, True),
            ("org_does_not_enforce_2fa", False, False),
        ]
    )
    def test_passkey_invite_signup_passkeys_enabled_for_2fa(
        self, _name: str, org_enforce_2fa: bool, expected_passkeys_enabled_for_2fa: bool
    ):
        """
        Passkey signups into orgs that enforce 2FA must auto-enable the passkey as the 2FA factor.
        Otherwise the user lands behind the undismissable 2FA setup modal that only offers TOTP —
        which platform passkeys (macOS/iOS) cannot accept.
        """
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        suffix = "enforced" if org_enforce_2fa else "unenforced"
        target_email = f"passkey_invite_{suffix}@posthog.com"
        self.organization.enforce_2fa = org_enforce_2fa
        self.organization.save(update_fields=["enforce_2fa"])

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email=target_email, organization=self.organization
        )

        # APIBaseTest leaves self.client authenticated as self.user, which would push the flow
        # down the "already authenticated" branch and skip new-user creation entirely.
        self.client.logout()

        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = target_email
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(f"cred-{suffix}".encode()),
            "public_key": bytes_to_base64url(f"pk-{suffix}".encode()),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.create()
        self.client.cookies["sessionid"] = session.session_key or ""

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {"first_name": "Passkey", "last_name": "Invite"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email=target_email)
        self.assertEqual(WebauthnCredential.objects.filter(user=user, verified=True).count(), 1)
        self.assertEqual(user.passkeys_enabled_for_2fa, expected_passkeys_enabled_for_2fa)

    def test_passkey_invite_signup_marks_credentials_reviewed(self):
        # Self-created passkeys via invite signup count as already-acknowledged: otherwise
        # the user lands on the credential review interstitial after signup and could revoke
        # their only login credential.
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )
        from posthog.session.backend import SessionStore

        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="reviewed_invite_passkey@posthog.com", organization=self.organization
        )

        # APIBaseTest leaves self.client authenticated as self.user, which would push the flow
        # down the "already authenticated" branch and skip new-user creation entirely.
        self.client.logout()

        session = SessionStore()
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "reviewed_invite_passkey@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"reviewed-invite-credential-id"),
            "public_key": bytes_to_base64url(b"reviewed-invite-public-key"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.create()
        self.client.cookies["sessionid"] = session.session_key or ""

        response = self.client.post(
            f"/api/signup/{invite.id}/",
            {
                "first_name": "Reviewed",
                "last_name": "InvitePasskey",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        user = User.objects.get(email="reviewed_invite_passkey@posthog.com")
        self.assertIsNotNone(user.credentials_reviewed_at)
        # Confirm a passkey credential was actually minted — otherwise this test would pass
        # vacuously if the passkey branch silently skipped credential creation.
        self.assertEqual(WebauthnCredential.objects.filter(user=user).count(), 1)

        me_response = self.client.get("/api/users/@me/")
        self.assertEqual(me_response.status_code, status.HTTP_200_OK)
        self.assertFalse(me_response.json()["requires_credential_review"])

    def test_signed_in_user_accepting_invite_does_not_get_the_staged_passkey(self):
        from webauthn.helpers import bytes_to_base64url

        from posthog.api.webauthn import (
            WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
            WEBAUTHN_SIGNUP_EMAIL_KEY,
            WEBAUTHN_SIGNUP_USER_UUID_KEY,
        )

        user = self._create_user("signed_in_invitee@posthog.com", VALID_TEST_PASSWORD)
        invite: OrganizationInvite = OrganizationInvite.objects.create(
            target_email="signed_in_invitee@posthog.com", organization=Organization.objects.create(name="Other")
        )
        self.client.force_login(user)
        session = self.client.session
        session[WEBAUTHN_SIGNUP_EMAIL_KEY] = "someone_else@posthog.com"
        session[WEBAUTHN_SIGNUP_USER_UUID_KEY] = str(uuid.uuid4())
        session[WEBAUTHN_SIGNUP_CREDENTIAL_KEY] = {
            "credential_id": bytes_to_base64url(b"staged-credential-id"),
            "public_key": bytes_to_base64url(b"staged-public-key"),
            "algorithm": -7,
            "sign_count": 0,
            "transports": ["internal"],
        }
        session.save()

        response = self.client.post(f"/api/signup/{invite.id}/")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(user.organization_memberships.filter(organization=invite.organization).exists())
        self.assertFalse(WebauthnCredential.objects.filter(user=user).exists())
        self.assertIsNone(self.client.session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY))


class TestSignupPrecheckPendingInvite(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.client.logout()

    def _create_invite(self, email: str, *, days_old: int = 0) -> OrganizationInvite:
        invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email=email,
            created_by=self.user,
        )
        if days_old:
            invite.created_at = timezone.now() - timedelta(days=days_old)
            invite.save(update_fields=["created_at"])
        return invite

    @parameterized.expand(
        [
            ("active_invite", "alice@acme.com", 0, "alice@acme.com", True),
            ("expired_invite", "alice@acme.com", INVITE_DAYS_VALIDITY + 5, "alice@acme.com", False),
            ("case_insensitive_match", "alice@acme.com", 0, "Alice@Acme.COM", True),
            ("no_invite_for_email", "alice@acme.com", 0, "stranger@nowhere.com", False),
        ]
    )
    def test_precheck_pending_invite_lookup(self, _name, invite_email, days_old, lookup_email, should_match):
        self._create_invite(invite_email, days_old=days_old)
        response = self.client.post("/api/signup/precheck", {"email": lookup_email})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        if should_match:
            self.assertEqual(
                response.json()["pending_invite"],
                {"organization_name": self.organization.name},
            )
        else:
            self.assertIsNone(response.json()["pending_invite"])

    def test_precheck_response_does_not_expose_invite_id_or_token(self):
        self._create_invite("alice@acme.com")
        response = self.client.post("/api/signup/precheck", {"email": "alice@acme.com"})
        payload = response.json()["pending_invite"]
        self.assertNotIn("id", payload)
        self.assertNotIn("token", payload)

    def test_precheck_skips_expired_invite_in_favor_of_older_valid_one(self):
        # `is_expired` is the authoritative check; if it returns True for the newest row, we
        # fall through to the next valid invite. With the current time-based implementation
        # the inversion is impossible to set up with real timestamps, so we mock `is_expired`
        # to simulate a future expiry signal (e.g. a revocation flag).
        self._create_invite("alice@acme.com", days_old=2)
        newer = self._create_invite("alice@acme.com")

        original_is_expired = OrganizationInvite.is_expired

        def fake_is_expired(self) -> bool:
            return self.id == newer.id

        with mock.patch.object(OrganizationInvite, "is_expired", fake_is_expired):
            response = self.client.post("/api/signup/precheck", {"email": "alice@acme.com"})

        # Sanity check: real method is restored.
        self.assertIs(OrganizationInvite.is_expired, original_is_expired)
        # Older valid invite is the one surfaced.
        self.assertEqual(
            response.json()["pending_invite"],
            {"organization_name": self.organization.name},
        )

    def test_precheck_does_not_return_pending_invite_when_account_exists(self):
        self._create_invite(self.user.email)
        response = self.client.post("/api/signup/precheck", {"email": self.user.email})
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertNotIn("pending_invite", response.json())

    def test_precheck_rejects_plus_addressed_email(self):
        response = self.client.post("/api/signup/precheck", {"email": "newperson+alias@acme.com"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["code"], "plus_addressing_not_allowed")

    @parameterized.expand(
        [
            ("aliased_account", "dupe+old@acme.com", "dupe@acme.com", True),
            ("dotted_gmail_account", "dupe@gmail.com", "d.u.p.e@gmail.com", True),
            ("deactivated_account", "dupe@acme.com", "Dupe@acme.com", False),
        ]
    )
    def test_precheck_reports_collision_with_the_same_mailbox(
        self, _name: str, stored_email: str, looked_up_email: str, is_active: bool
    ) -> None:
        User.objects.create_user(email=stored_email, password=None, first_name="Dupe", is_active=is_active)
        response = self.client.post("/api/signup/precheck", {"email": looked_up_email})
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(response.json()["email_exists"])


class TestSignupResendInvite(APIBaseTest):
    def setUp(self):
        cache.clear()
        super().setUp()
        self.client.logout()

    def _create_invite(self, email: str, *, days_old: int = 0) -> OrganizationInvite:
        invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email=email,
            created_by=self.user,
        )
        if days_old:
            invite.created_at = timezone.now() - timedelta(days=days_old)
            invite.save(update_fields=["created_at"])
        return invite

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_invite.apply_async")
    def test_resend_invite_dispatches_when_active_invite_exists(self, mock_send, _mock_email_available):
        invite = self._create_invite("alice@acme.com")
        response = self.client.post("/api/signup/resend-invite", {"email": "alice@acme.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"sent": True})
        mock_send.assert_called_once_with(kwargs={"invite_id": str(invite.id)})

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_invite.apply_async")
    def test_resend_invite_no_op_when_no_active_invite(self, mock_send, _mock_email_available):
        response = self.client.post("/api/signup/resend-invite", {"email": "stranger@nowhere.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"sent": False})
        mock_send.assert_not_called()

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_invite.apply_async")
    def test_resend_invite_ignores_expired_invite(self, mock_send, _mock_email_available):
        self._create_invite("alice@acme.com", days_old=INVITE_DAYS_VALIDITY + 5)
        response = self.client.post("/api/signup/resend-invite", {"email": "alice@acme.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"sent": False})
        mock_send.assert_not_called()

    @patch("posthog.api.signup.is_email_available", return_value=False)
    @patch("posthog.tasks.email.send_invite.apply_async")
    def test_resend_invite_skips_dispatch_when_email_disabled(self, mock_send, _mock_email_available):
        self._create_invite("alice@acme.com")
        response = self.client.post("/api/signup/resend-invite", {"email": "alice@acme.com"})
        # Status reflects that an invite exists, but no email goes out.
        self.assertEqual(response.json(), {"sent": True})
        mock_send.assert_not_called()

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_invite.apply_async")
    def test_resend_invite_throttles_per_email_after_five_requests(self, _mock_send, _mock_email_available):
        self._create_invite("alice@acme.com")
        for i in range(6):
            response = self.client.post("/api/signup/resend-invite", {"email": "alice@acme.com"})
            if i < 5:
                self.assertEqual(response.status_code, status.HTTP_200_OK)
            else:
                self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
                self.assertLessEqual(
                    {"attr": None, "code": "throttled", "type": "throttled_error"}.items(),
                    response.json().items(),
                )

    @patch("posthog.api.signup.is_email_available", return_value=True)
    @patch("posthog.tasks.email.send_invite.apply_async")
    def test_resend_invite_throttle_is_per_email_not_global(self, _mock_send, _mock_email_available):
        self._create_invite("alice@acme.com")
        self._create_invite("bob@acme.com")
        # Exhaust alice's bucket
        for _ in range(5):
            self.client.post("/api/signup/resend-invite", {"email": "alice@acme.com"})
        alice_blocked = self.client.post("/api/signup/resend-invite", {"email": "alice@acme.com"})
        self.assertEqual(alice_blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        # Bob still has a fresh bucket
        bob_ok = self.client.post("/api/signup/resend-invite", {"email": "bob@acme.com"})
        self.assertEqual(bob_ok.status_code, status.HTTP_200_OK)


class TestSAMLInviteLookup(APIBaseTest):
    def _saml_identifier_for(self, *domains: str) -> str:
        config = IdentityProviderConfig.objects.create(
            organization=self.organization, saml_entity_id="e", saml_acs_url="a", saml_x509_cert="c"
        )
        for domain in domains:
            organization_domain = OrganizationDomain.objects.create(
                organization=self.organization,
                domain=domain,
                verified_at=timezone.now(),
            )
            LinkedIdentityProviderConfig.objects.create(
                organization_domain=organization_domain, identity_provider_config=config
            )
        config.refresh_from_db()
        assert config.saml_relay_state is not None
        return config.saml_relay_state

    @parameterized.expand(
        [
            ("joiner@saml-invite.example.com", False, False),
            ("Joiner@SAML-Invite.example.com", False, False),
            ("joiner@saml-invite.example.com", True, False),
            ("joiner@saml-invite.example.com", True, True),
        ]
    )
    def test_finds_the_invite_for_the_config_that_signed_the_assertion(
        self, asserted_email, newer_member_invite, admin_invite_expired
    ):
        identifier = self._saml_identifier_for("saml-invite.example.com")
        admin_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="joiner@saml-invite.example.com",
            level=OrganizationMembership.Level.ADMIN,
        )
        if admin_invite_expired:
            admin_invite.created_at = timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY + 5)
            admin_invite.save()
        member_invite = None
        if newer_member_invite:
            member_invite = OrganizationInvite.objects.create(
                organization=self.organization,
                target_email="joiner@saml-invite.example.com",
                level=OrganizationMembership.Level.MEMBER,
            )

        found = lookup_invite_for_saml(asserted_email, identifier)

        expected_invite = member_invite if admin_invite_expired else admin_invite
        assert found is not None
        assert expected_invite is not None
        assert found.id == expected_invite.id

    def test_finds_it_when_the_identifier_no_longer_matches_a_domain(self):
        # The identifier holds a domain id on configs created before it moved onto the config, and
        # that domain can be deleted while sibling domains keep the config in service. Resolving the
        # organization through the domain raises DoesNotExist here, which 500s the SSO signup.
        identifier = self._saml_identifier_for("first.example.com", "second.example.com")
        OrganizationDomain.objects.get(domain="first.example.com").delete()
        invite = OrganizationInvite.objects.create(
            organization=self.organization, target_email="joiner@second.example.com"
        )

        found = lookup_invite_for_saml("joiner@second.example.com", identifier)

        assert found is not None
        assert found.id == invite.id

    def test_unknown_identifier_returns_nothing(self):
        assert lookup_invite_for_saml("joiner@example.com", "not-an-identifier") is None

    @parameterized.expand([("expired", INVITE_DAYS_VALIDITY + 5), ("still_valid", 0)])
    def test_reports_no_invite_for_someone_who_is_already_a_member(self, _name, days_old):
        identifier = self._saml_identifier_for("member.example.com")
        member = User.objects.create_and_join(
            organization=self.organization, email="member@member.example.com", password=None
        )
        invite = OrganizationInvite.objects.create(organization=self.organization, target_email=member.email)
        if days_old:
            invite.created_at = timezone.now() - timedelta(days=days_old)
            invite.save(update_fields=["created_at"])

        assert lookup_invite_for_saml(member.email, identifier) is None

    @parameterized.expand([("inviting_organization_exclusive", True), ("current_organization_exclusive", False)])
    def test_reports_no_invite_when_exclusive_membership_refuses_the_join(self, _name, inviting_is_exclusive):
        # A refused invite would fail the SSO login, and the person could not log in to leave their other organization.
        identifier = self._saml_identifier_for("exclusive.example.com")
        other_organization = Organization.objects.create(name="Other org")
        user = User.objects.create_and_join(
            organization=other_organization, email="joiner@exclusive.example.com", password=None
        )
        exclusive_organization = self.organization if inviting_is_exclusive else other_organization
        exclusive_organization.available_product_features = [
            {"key": AvailableFeature.MEMBER_GOVERNANCE, "name": "Member governance"}
        ]
        exclusive_organization.enforce_exclusive_membership = True
        exclusive_organization.save()
        OrganizationInvite.objects.create(organization=self.organization, target_email=user.email)

        assert lookup_invite_for_saml(user.email, identifier) is None
