from datetime import timedelta
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache, caches
from django.core.signing import TimestampSigner
from django.test import override_settings
from django.utils import timezone

from django_redis.cache import RedisCache
from loginas import settings as loginas_settings
from parameterized import parameterized
from rest_framework import status

from posthog.api.cli_auth import (
    AUTHORIZED_RETRIEVAL_SECONDS,
    CLI_SCOPES,
    DEVICE_CODE_EXPIRY_SECONDS,
    get_device_cache_key,
    get_user_code_cache_key,
)
from posthog.constants import AvailableFeature
from posthog.models import PersonalAPIKey, Team, User
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.utils import hash_key_value
from posthog.settings.data_stores import with_plain_data_serializer
from posthog.test.lagging_redis_reader import unique_key_prefix

from products.access_control.backend.models.access_control import AccessControl

LOADED_CALLS: list[str] = []


def _record_load() -> None:
    LOADED_CALLS.append("loaded")


class _RunsCodeWhenLoaded:
    def __reduce__(self) -> tuple[Any, tuple[()]]:
        return (_record_load, ())


class TestCLIAuthDeviceCodeEndpoint(APIBaseTest):
    """
    Tests for the device code request endpoint (step 1 of OAuth device flow)
    """

    def setUp(self):
        super().setUp()
        cache.clear()  # Clear cache before each test

    def test_device_code_request_returns_correct_data(self):
        """Test that requesting a device code returns all required fields"""
        response = self.client.post("/api/cli-auth/device-code/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Check all required fields are present
        self.assertIn("device_code", data)
        self.assertIn("user_code", data)
        self.assertIn("verification_uri", data)
        self.assertIn("verification_uri_complete", data)
        self.assertIn("expires_in", data)
        self.assertIn("interval", data)

        # Check values are correct
        self.assertEqual(data["expires_in"], DEVICE_CODE_EXPIRY_SECONDS)
        self.assertIn("/cli/authorize", data["verification_uri"])
        self.assertIn(data["user_code"], data["verification_uri_complete"])

        # Verify user code format (XXXX-XXXX)
        user_code = data["user_code"]
        self.assertEqual(len(user_code), 9)
        self.assertEqual(user_code[4], "-")
        self.assertTrue(user_code[:4].isalpha())
        self.assertTrue(user_code[5:].isdigit())

    def test_device_code_is_stored_in_cache(self):
        """Test that device code and user code are properly stored in cache"""
        response = self.client.post("/api/cli-auth/device-code/")
        data = response.json()

        device_code = data["device_code"]
        user_code = data["user_code"]

        # Check device code is in cache
        device_cache_key = get_device_cache_key(device_code)
        device_data = cache.get(device_cache_key)
        self.assertIsNotNone(device_data)
        self.assertEqual(device_data["user_code"], user_code)
        self.assertEqual(device_data["status"], "pending")

        # Check user code reverse lookup is in cache
        user_code_cache_key = get_user_code_cache_key(user_code)
        cached_device_code = cache.get(user_code_cache_key)
        self.assertEqual(cached_device_code, device_code)

    def test_device_code_works_without_authentication(self):
        """Test that device code endpoint works for unauthenticated requests"""
        self.client.logout()
        response = self.client.post("/api/cli-auth/device-code/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class TestCLIAuthAuthorizeEndpoint(APIBaseTest):
    """
    Tests for the authorization endpoint (step 2 of OAuth device flow)
    """

    def setUp(self):
        super().setUp()
        cache.clear()

        # Create a device code for testing
        response = self.client.post("/api/cli-auth/device-code/")
        self.device_data = response.json()
        self.device_code = self.device_data["device_code"]
        self.user_code = self.device_data["user_code"]

    def test_successful_authorization_creates_api_key(self):
        """Test that successful authorization creates a Personal API Key"""
        initial_key_count = PersonalAPIKey.objects.filter(user=self.user).count()

        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertIn("label", data)
        self.assertIn("mask_value", data)

        # Check that API key was created
        new_key_count = PersonalAPIKey.objects.filter(user=self.user).count()
        self.assertEqual(new_key_count, initial_key_count + 1)

        # Check the created key has correct scopes
        api_key = PersonalAPIKey.objects.filter(user=self.user).order_by("-created_at").first()
        assert api_key is not None
        self.assertEqual(api_key.scopes, CLI_SCOPES)
        self.assertEqual(api_key.scoped_teams, [self.team.id])
        self.assertEqual(api_key.scoped_organizations, [])
        self.assertIn("CLI -", api_key.label)

    @parameterized.expand(
        [
            (
                "current_names",
                ["user:read", "project:read", "query:read", "insight:write"],
                ["user:read", "project:read", "query:read", "insight:write"],
            ),
            (
                "renamed_objects",
                ["user:read", "review_hog:read", "stamphog:write"],
                ["user:read", "code_review:read", "code_review_approval:write"],
            ),
        ]
    )
    def test_authorization_honors_submitted_scopes(
        self, _name: str, submitted_scopes: list[str], expected_scopes: list[str]
    ):
        # The browser consent screen derives scopes from the requested use cases
        # (e.g. the `agent` use case grants the MCP scope set) and submits them.
        # The endpoint must mint a key with exactly those scopes, not CLI_SCOPES.
        # An older CLI still asks for renamed scope objects by their old names.
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id, "scopes": submitted_scopes},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        api_key = PersonalAPIKey.objects.filter(user=self.user).order_by("-created_at").first()
        assert api_key is not None
        self.assertEqual(api_key.scopes, expected_scopes)
        self.assertEqual(api_key.scoped_teams, [self.team.id])

    @parameterized.expand(
        [
            ("wildcard", "*"),
            ("malformed", "query"),
            ("unknown_object", "not_a_scope:read"),
            ("unknown_action", "query:admin"),
            ("internal_object", "signal_scout_internal:write"),
        ]
    )
    def test_authorization_rejects_invalid_or_disallowed_scopes(self, _name: str, scope: str):
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id, "scopes": [scope]},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_scope")
        self.assertIn(scope, response.json()["error_description"])
        self.assertEqual(PersonalAPIKey.objects.filter(user=self.user).count(), 0)

        device_cache_key = get_device_cache_key(self.device_code)
        device_data = cache.get(device_cache_key)
        self.assertEqual(device_data["status"], "pending")

    @patch("posthog.api.personal_api_key.posthoganalytics.feature_enabled", return_value=True)
    def test_authorization_rejects_llm_gateway_scope(self, feature_enabled):
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id, "scopes": ["llm_gateway:read"]},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_scope")
        self.assertIn("llm_gateway:read", response.json()["error_description"])
        feature_enabled.assert_not_called()
        self.assertEqual(PersonalAPIKey.objects.filter(user=self.user).count(), 0)

    def test_authorization_requires_authentication(self):
        """Test that authorization endpoint requires user to be logged in"""
        self.client.logout()

        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_authorization_refuses_impersonated_session(self):
        staff = User.objects.create(email="staff@example.com", is_staff=True)
        session = self.client.session
        session[loginas_settings.USER_SESSION_FLAG] = TimestampSigner().sign(str(staff.pk))
        session.save()

        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertFalse(PersonalAPIKey.objects.filter(user=self.user).exists())
        poll = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})
        self.assertNotIn("personal_api_key", poll.json())

    def test_authorization_rejects_cross_site_post_without_csrf_token(self):
        from rest_framework.test import APIClient

        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)

        response = csrf_client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("CSRF", response.json()["detail"])

    def test_authorization_rejects_invalid_user_code(self):
        """Test that authorization fails with invalid user code"""
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": "XXXX-9999", "project_id": self.team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        data = response.json()
        self.assertIn("error", data)
        self.assertEqual(data["error"], "invalid_code")

    def test_authorization_rejects_expired_user_code(self):
        """Test that authorization fails with expired user code"""
        # Wait for the code to expire
        with time_machine.travel(timezone.now() + timedelta(seconds=DEVICE_CODE_EXPIRY_SECONDS + 1), tick=False):
            response = self.client.post(
                "/api/cli-auth/authorize/",
                {"user_code": self.user_code, "project_id": self.team.id},
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_code")

    def test_authorization_rejects_user_without_team_access(self):
        """Test that user cannot authorize for a team they don't have access to"""
        # Create another organization and team
        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": other_team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["error"], "access_denied")

        # Verify no API key was created
        api_keys = PersonalAPIKey.objects.filter(user=self.user).count()
        self.assertEqual(api_keys, 0)

    def test_authorization_rejects_member_without_access_to_restricted_project(self):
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

        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": restricted_team.id},
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertFalse(PersonalAPIKey.objects.filter(user=self.user).exists())

    def test_authorization_rejects_nonexistent_project(self):
        """Test that authorization fails with non-existent project ID"""
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": 99999},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_project")

    def test_authorization_updates_cache_with_api_key(self):
        """Test that authorization updates the cache with the API key"""
        submitted_scopes = ["error_tracking:write"]

        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id, "scopes": submitted_scopes},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check cache was updated
        device_cache_key = get_device_cache_key(self.device_code)
        device_data = cache.get(device_cache_key)

        self.assertEqual(device_data["status"], "authorized")
        self.assertIn("personal_api_key", device_data)
        self.assertEqual(device_data["project_id"], str(self.team.id))
        self.assertEqual(device_data["scopes"], submitted_scopes)
        self.assertEqual(device_data["user_id"], self.user.id)

    def test_multiple_users_can_authorize_different_codes(self):
        """Test that multiple users can authorize different device codes concurrently"""
        # Create another user
        other_user = User.objects.create_and_join(self.organization, "other@posthog.com", "password123")

        # Create device code for other user
        response2 = self.client.post("/api/cli-auth/device-code/")
        user_code2 = response2.json()["user_code"]

        # First user authorizes their code
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Switch to other user
        self.client.force_login(other_user)

        # Other user authorizes their code
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code2, "project_id": self.team.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Both users should have their own API keys
        self.assertEqual(PersonalAPIKey.objects.filter(user=self.user).count(), 1)
        self.assertEqual(PersonalAPIKey.objects.filter(user=other_user).count(), 1)

    def test_authorization_prevents_duplicate_api_keys_from_race_condition(self):
        """Test that attempting to authorize the same code twice does not create duplicate API keys"""
        initial_key_count = PersonalAPIKey.objects.filter(user=self.user).count()

        # First authorization succeeds
        response1 = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )
        self.assertEqual(response1.status_code, status.HTTP_200_OK)

        # Second authorization attempt should fail (code already authorized)
        response2 = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id},
        )
        self.assertEqual(response2.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response2.json()["error"], "already_authorized")

        # Verify only one API key was created
        final_key_count = PersonalAPIKey.objects.filter(user=self.user).count()
        self.assertEqual(final_key_count, initial_key_count + 1)


class TestCLIAuthPollEndpoint(APIBaseTest):
    """
    Tests for the poll endpoint (step 3 of OAuth device flow)
    """

    def setUp(self):
        super().setUp()
        cache.clear()

        # Create and authorize a device code
        response = self.client.post("/api/cli-auth/device-code/")
        self.device_data = response.json()
        self.device_code = self.device_data["device_code"]
        self.user_code = self.device_data["user_code"]

    def test_poll_returns_pending_before_authorization(self):
        """Test that polling returns pending status before user authorizes"""
        response = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        data = response.json()
        self.assertEqual(data["status"], "pending")

    def test_poll_returns_api_key_after_authorization(self):
        """Test that polling returns API key after user authorizes"""
        submitted_scopes = ["error_tracking:write"]

        # Authorize the code
        self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": self.user_code, "project_id": self.team.id, "scopes": submitted_scopes},
        )

        # Poll for the result
        response = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["status"], "authorized")
        self.assertIn("personal_api_key", data)
        self.assertIn("label", data)
        self.assertEqual(data["project_id"], str(self.team.id))
        self.assertEqual(data["scopes"], submitted_scopes)

        # Verify the API key is valid
        api_key = data["personal_api_key"]
        self.assertTrue(api_key.startswith("phx_"))

    def test_poll_returns_expired_for_old_code(self):
        """Test that polling returns expired for old device codes"""
        with time_machine.travel(timezone.now() + timedelta(seconds=DEVICE_CODE_EXPIRY_SECONDS + 1), tick=False):
            response = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        data = response.json()
        self.assertEqual(data["status"], "expired")

    def test_poll_refuses_a_cached_value_that_would_run_code(self) -> None:
        LOADED_CALLS.clear()
        redis_cache = {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": settings.REDIS_URL,
            "KEY_PREFIX": unique_key_prefix("cli-auth"),
        }
        with override_settings(
            CACHES={**settings.CACHES, "default": redis_cache, "plain_data": with_plain_data_serializer(redis_cache)}
        ):
            default_cache = caches["default"]
            assert isinstance(default_cache, RedisCache)
            planted_key = get_device_cache_key("planted")
            default_cache.set(planted_key, _RunsCodeWhenLoaded())
            self.client.logout()
            self.client.raise_request_exception = False
            try:
                response = self.client.post("/api/cli-auth/poll/", {"device_code": "planted"})
                loaded_by_the_poll = list(LOADED_CALLS)
                default_cache.get(planted_key)
            finally:
                default_cache.delete_pattern("*")

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(loaded_by_the_poll, [])
        self.assertEqual(LOADED_CALLS, ["loaded"])

    def test_poll_returns_expired_for_nonexistent_code(self):
        """Test that polling returns expired for non-existent device codes"""
        response = self.client.post("/api/cli-auth/poll/", {"device_code": "nonexistent_code"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        data = response.json()
        self.assertEqual(data["status"], "expired")

    def test_poll_can_be_called_multiple_times_before_authorization(self):
        """Test that poll can be called multiple times while pending"""
        # Poll multiple times
        for _ in range(3):
            response = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})
            self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
            self.assertEqual(response.json()["status"], "pending")

    def test_poll_works_without_authentication(self):
        """Test that poll endpoint works for unauthenticated requests"""
        self.client.logout()
        response = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

    def test_poll_returns_the_key_again_until_the_retrieval_window_closes(self):
        self.client.post("/api/cli-auth/authorize/", {"user_code": self.user_code, "project_id": self.team.id})

        first = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})
        second = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.json()["personal_api_key"], first.json()["personal_api_key"])
        self.assertIsNone(cache.get(get_user_code_cache_key(self.user_code)))
        with time_machine.travel(timezone.now() + timedelta(seconds=AUTHORIZED_RETRIEVAL_SECONDS + 1), tick=False):
            late = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})
        self.assertEqual(late.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(late.json()["status"], "expired")

    @parameterized.expand(
        [
            ("long after approval", 300, status.HTTP_200_OK),
            ("after the code expires", DEVICE_CODE_EXPIRY_SECONDS + 1, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_an_approved_key_waits_for_the_first_poll_until_the_code_expires(
        self, _name: str, seconds_later: int, expected_status: int
    ):
        self.client.post("/api/cli-auth/authorize/", {"user_code": self.user_code, "project_id": self.team.id})

        with time_machine.travel(timezone.now() + timedelta(seconds=seconds_later), tick=False):
            response = self.client.post("/api/cli-auth/poll/", {"device_code": self.device_code})

        self.assertEqual(response.status_code, expected_status)


class TestCLIAuthEndToEnd(APIBaseTest):
    """
    End-to-end tests for the complete CLI authentication flow
    """

    def setUp(self):
        super().setUp()
        cache.clear()

    def test_complete_authentication_flow(self):
        """Test the complete device flow from start to finish"""
        # Step 1: Request device code (CLI)
        response = self.client.post("/api/cli-auth/device-code/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        device_data = response.json()
        device_code = device_data["device_code"]
        user_code = device_data["user_code"]

        # Step 2: User opens browser and authorizes
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code, "project_id": self.team.id},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Step 3: CLI polls and gets API key
        response = self.client.post("/api/cli-auth/poll/", {"device_code": device_code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        api_key = response.json()["personal_api_key"]

        # Step 4: Verify the API key works
        self.client.logout()
        response = self.client.get(
            f"/api/projects/{self.team.pk}/event_definitions/", headers={"authorization": f"Bearer {api_key}"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_api_key_has_correct_scopes(self):
        """Test that created API key has only the CLI scopes"""
        # Complete the flow
        response = self.client.post("/api/cli-auth/device-code/")
        device_code = response.json()["device_code"]
        user_code = response.json()["user_code"]

        self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code, "project_id": self.team.id},
        )

        response = self.client.post("/api/cli-auth/poll/", {"device_code": device_code})
        api_key_value = response.json()["personal_api_key"]

        # Get the API key from database
        api_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(api_key_value))

        # Verify scopes
        self.assertEqual(api_key.scopes, CLI_SCOPES)
        self.assertIn("event_definition:read", api_key.scopes)
        self.assertIn("property_definition:read", api_key.scopes)
        self.assertIn("error_tracking:write", api_key.scopes)

    def test_api_key_is_scoped_to_authorized_project(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")

        response = self.client.post("/api/cli-auth/device-code/")
        device_code = response.json()["device_code"]
        user_code = response.json()["user_code"]

        self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code, "project_id": self.team.id},
        )

        response = self.client.post("/api/cli-auth/poll/", {"device_code": device_code})
        api_key_value = response.json()["personal_api_key"]

        api_key = PersonalAPIKey.objects.get(secure_value=hash_key_value(api_key_value))
        self.assertEqual(api_key.scoped_teams, [self.team.id])
        self.assertEqual(api_key.scoped_organizations, [])

        self.client.logout()
        authorized_response = self.client.get(
            f"/api/projects/{self.team.pk}/event_definitions/", headers={"authorization": f"Bearer {api_key_value}"}
        )
        self.assertEqual(authorized_response.status_code, status.HTTP_200_OK)

        other_project_response = self.client.get(
            f"/api/projects/{other_team.pk}/event_definitions/", headers={"authorization": f"Bearer {api_key_value}"}
        )
        self.assertEqual(other_project_response.status_code, status.HTTP_403_FORBIDDEN)

    def test_cross_team_access_is_prevented(self):
        """Test that user cannot authorize CLI for a team in a different organization"""
        # Create a new organization that the user is NOT a member of
        other_org = Organization.objects.create(name="Other Organization")
        other_team = Team.objects.create(organization=other_org, name="Other Team")

        # Complete device code request
        response = self.client.post("/api/cli-auth/device-code/")
        user_code = response.json()["user_code"]

        # Try to authorize for the other team
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code, "project_id": other_team.id},
        )

        # Should be rejected
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["error"], "access_denied")

        # Verify no API key was created
        self.assertEqual(PersonalAPIKey.objects.filter(user=self.user).count(), 0)

    def test_user_can_authorize_for_multiple_teams_in_same_org(self):
        """Test that user can authorize CLI for multiple teams in the same organization"""
        # Create another team in the same organization
        team2 = Team.objects.create(organization=self.organization, name="Team 2")

        # Authorize for first team
        response1 = self.client.post("/api/cli-auth/device-code/")
        user_code1 = response1.json()["user_code"]
        self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code1, "project_id": self.team.id},
        )

        # Authorize for second team
        response2 = self.client.post("/api/cli-auth/device-code/")
        user_code2 = response2.json()["user_code"]
        response = self.client.post(
            "/api/cli-auth/authorize/",
            {"user_code": user_code2, "project_id": team2.id},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Both API keys should be created
        self.assertEqual(PersonalAPIKey.objects.filter(user=self.user).count(), 2)
