from datetime import UTC, datetime, timedelta

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.schema import EventsQuery

from posthog.auth import PersonalAPIKeyAuthentication
from posthog.constants import AvailableFeature
from posthog.helpers.dev_api_key import get_local_dev_api_key_value
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthRefreshToken
from posthog.models.organization import Organization
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.personal_api_key import LEGACY_PERSONAL_API_KEY_SALT, PersonalAPIKey, max_personal_api_keys_for_user
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.models.utils import SHA256_HASH_PREFIX, generate_random_token_personal, hash_key_value, mask_key_value
from posthog.test.authentication_checks import covers_authentication

from products.product_analytics.backend.facade.models import Insight

ErrorTrackingIssue = apps.get_model("error_tracking", "ErrorTrackingIssue")


class TestPersonalAPIKeysAPI(APIBaseTest):
    def test_create_personal_api_key(self):
        label = "Test key uno"
        description = "Test description"
        response = self.client.post(
            "/api/personal_api_keys",
            {
                "label": label,
                "description": description,
                "scopes": ["insight:read"],
                "scoped_organizations": [],
                "scoped_teams": [],
            },
        )
        assert response.status_code == 201
        data = response.json()

        key = PersonalAPIKey.objects.get(id=data["id"])

        assert response.json() == {
            "id": key.id,
            "label": label,
            "description": description,
            "created_at": data["created_at"],
            "last_used_at": None,
            "last_rolled_at": None,
            "expires_at": None,
            "user_id": self.user.id,
            "is_legacy_hashing": False,
            "scopes": ["insight:read"],
            "scoped_organizations": [],
            "scoped_teams": [],
            "value": data["value"],
            "mask_value": data["mask_value"],
            "local_dev_value": None,
            "user_distinct_id": self.user.distinct_id,
            "current_organization_id": str(self.user.current_organization_id),
            "current_team_id": self.user.current_team_id,
        }
        assert data["value"].startswith("phx_")  # Personal API key prefix

    @parameterized.expand(
        [
            ("no_oauth_access", False, True),
            ("live_third_party_oauth_access", True, False),
        ]
    )
    def test_first_self_created_key_only_acknowledges_review_without_oauth_access(
        self, _name: str, with_oauth_access: bool, expected_reviewed: bool
    ):
        User.objects.filter(pk=self.user.pk).update(credentials_reviewed_at=None)
        if with_oauth_access:
            app = OAuthApplication.objects.create(
                name="Provisioning partner",
                client_id="test_pat_stamp_client_id",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                algorithm="RS256",
                organization=self.organization,
                user=self.user,
            )
            access_token = OAuthAccessToken.objects.create(
                user=self.user,
                application=app,
                token="test_pat_stamp_access_token",
                scope="openid",
                expires=timezone.now() - timedelta(hours=1),
            )
            OAuthRefreshToken.objects.create(
                user=self.user,
                application=app,
                token="test_pat_stamp_refresh_token",
                access_token=access_token,
            )

        response = self.client.post(
            "/api/personal_api_keys",
            {"label": "My own key", "scopes": ["insight:read"], "scoped_organizations": [], "scoped_teams": []},
        )

        assert response.status_code == 201
        assert (User.objects.get(pk=self.user.pk).credentials_reviewed_at is not None) is expected_reviewed

    def test_create_personal_api_key_normalizes_blank_description_to_null(self):
        response = self.client.post(
            "/api/personal_api_keys",
            {
                "label": "test",
                "description": "",
                "scopes": ["insight:read"],
                "scoped_organizations": [],
                "scoped_teams": [],
            },
        )
        assert response.status_code == 201
        assert response.json()["description"] is None

    @parameterized.expand([(None, 10), (12, 12)])
    def test_create_too_many_api_keys(self, entitlement_limit: int | None, expected_limit: int):
        if entitlement_limit is not None:
            self.organization.available_product_features = [
                {"key": AvailableFeature.PERSONAL_API_KEYS, "name": "Personal API keys", "limit": entitlement_limit}
            ]
            self.organization.save()
        for i in range(0, expected_limit):
            response = self.client.post(
                "/api/personal_api_keys",
                {"label": i, "scopes": ["insight:read"], "scoped_organizations": [], "scoped_teams": []},
            )
            assert response.status_code == 201, response.json()
        response = self.client.post(
            "/api/personal_api_keys",
            {"label": i, "scopes": ["insight:read"], "scoped_organizations": [], "scoped_teams": []},
        )
        assert response.status_code == 400
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": f"You can only have {expected_limit} personal API keys. Remove an existing key before creating a new one.",
            "attr": None,
        }

    def test_personal_api_key_limit_is_the_highest_entitlement_across_organizations(self):
        other_organization = Organization.objects.create(name="Other organization")
        other_organization.members.add(self.user)

        other_organization.available_product_features = [
            {"key": AvailableFeature.PERSONAL_API_KEYS, "name": "Personal API keys", "limit": 3}
        ]
        other_organization.save()
        assert max_personal_api_keys_for_user(self.user) == 10

        other_organization.available_product_features = [
            {"key": AvailableFeature.PERSONAL_API_KEYS, "name": "Personal API keys", "limit": 25}
        ]
        other_organization.save()
        assert max_personal_api_keys_for_user(self.user) == 25

    def test_create_personal_api_key_label_required(self):
        response = self.client.post("/api/personal_api_keys/", {"label": ""})
        assert response.status_code == 400
        assert response.json() == {
            "type": "validation_error",
            "code": "blank",
            "detail": "This field may not be blank.",
            "attr": "label",
        }

    def test_create_personal_api_key_scopes_required(self):
        response = self.client.post("/api/personal_api_keys/", {"label": "test"})
        assert response.status_code == 400
        assert response.json() == {
            "type": "validation_error",
            "code": "required",
            "detail": "This field is required.",
            "attr": "scopes",
        }

    def test_update_api_key(self):
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=[
                "insight:read",
            ],
        )
        response = self.client.patch(
            f"/api/personal_api_keys/{key.id}",
            {"label": "test-update", "scopes": ["insight:write"], "scoped_teams": [self.team.id, self.team.id]},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == key.id
        assert data["label"] == "test-update"
        assert data["scopes"] == ["insight:write"]
        assert data["scoped_teams"] == [self.team.id]
        key.refresh_from_db()
        assert key.scoped_teams == [self.team.id]

    @parameterized.expand(
        [
            ("drops a retired scope the key already holds", ["insight:read", "retired_product:read"], 200),
            ("rejects an unknown scope the key does not hold", ["insight:read", "never_existed:read"], 400),
        ]
    )
    def test_update_with_a_scope_that_no_longer_exists(self, _name, sent_scopes, expected_status):
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["insight:read", "retired_product:read"],
        )

        response = self.client.patch(f"/api/personal_api_keys/{key.id}", {"label": "renamed", "scopes": sent_scopes})

        assert response.status_code == expected_status
        key.refresh_from_db()
        if expected_status == 200:
            assert key.scopes == ["insight:read"]

    def test_allows_all_scope(self):
        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "test", "scopes": ["*"], "scoped_organizations": [], "scoped_teams": []},
        )
        assert response.status_code == 201
        assert response.json()["scopes"] == ["*"]

    def test_only_allows_valid_scopes(self):
        response = self.client.post("/api/personal_api_keys/", {"label": "test", "scopes": ["invalid"]})
        assert response.status_code == 400
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "Invalid scope: invalid",
            "attr": "scopes",
        }

        response = self.client.post("/api/personal_api_keys/", {"label": "test", "scopes": ["insight:invalid"]})
        assert response.status_code == 400

    def test_rejects_internal_scope_objects(self):
        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "test", "scopes": ["clickhouse_test_cluster_perf:read"]},
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid scope: clickhouse_test_cluster_perf:read"

    def test_delete_personal_api_key(self):
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["*"],
        )
        assert PersonalAPIKey.objects.count() == 1
        response = self.client.delete(f"/api/personal_api_keys/{key.id}/")
        assert response.status_code == 204
        assert PersonalAPIKey.objects.count() == 0

    @parameterized.expand(
        [
            ("pbkdf2_260000", "pbkdf2_sha256$260000$posthog_personal_api_key$somehashvalue=", True),
            ("pbkdf2_390000", "pbkdf2_sha256$390000$posthog_personal_api_key$otherhashvalue=", True),
            ("sha256", "sha256$" + "a" * 64, False),
        ]
    )
    def test_list_is_legacy_hashing(self, _, secure_value, expected):
        PersonalAPIKey.objects.create(
            label="Test key",
            user=self.user,
            secure_value=secure_value,
            scopes=["insight:read"],
        )
        response = self.client.get("/api/personal_api_keys")
        assert response.status_code == 200
        key_data = next(k for k in response.json() if k["label"] == "Test key")
        assert key_data["is_legacy_hashing"] is expected

    def test_roll_clears_legacy_hashing(self):
        key = PersonalAPIKey.objects.create(
            label="Legacy key",
            user=self.user,
            secure_value="pbkdf2_sha256$260000$posthog_personal_api_key$somehashvalue=",
            scopes=["insight:read"],
            scoped_organizations=[],
            scoped_teams=[],
        )
        response = self.client.post(f"/api/personal_api_keys/{key.id}/roll/")
        assert response.status_code == 200
        assert response.json()["is_legacy_hashing"] is False
        key.refresh_from_db()
        assert key.secure_value is not None and key.secure_value.startswith(SHA256_HASH_PREFIX)

    def test_list_only_user_personal_api_keys(self):
        my_label = "Test"
        my_key = PersonalAPIKey.objects.create(
            label=my_label,
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["*"],
        )
        other_user = self._create_user("abc@def.xyz")
        PersonalAPIKey.objects.create(
            label="Other test",
            user=other_user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["*"],
        )
        assert PersonalAPIKey.objects.count() == 2
        response = self.client.get("/api/personal_api_keys")
        assert response.status_code == 200
        response_data = response.json()
        assert len(response_data) == 1
        response_data[0].pop("created_at")
        assert response_data[0] == {
            "id": my_key.id,
            "label": my_label,
            "description": None,
            "last_used_at": None,
            "last_rolled_at": None,
            "expires_at": None,
            "user_id": self.user.id,
            "is_legacy_hashing": False,
            "scopes": ["*"],
            "scoped_organizations": None,
            "scoped_teams": None,
            "value": None,
            "mask_value": my_key.mask_value,
            "local_dev_value": None,
            "user_distinct_id": self.user.distinct_id,
            "current_organization_id": str(self.user.current_organization_id),
            "current_team_id": self.user.current_team_id,
        }

    def test_get_own_personal_api_key(self):
        my_label = "Test"
        my_key = PersonalAPIKey.objects.create(
            label=my_label,
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["*"],
        )
        response = self.client.get(f"/api/personal_api_keys/{my_key.id}/")
        assert response.status_code == 200
        assert response.json()["id"] == my_key.id

    def test_get_someone_elses_personal_api_key(self):
        other_user = self._create_user("abc@def.xyz")
        other_key = PersonalAPIKey.objects.create(
            label="Other test",
            user=other_user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["*"],
        )
        response = self.client.get(f"/api/personal_api_keys/{other_key.id}/")
        assert response.status_code == 404
        response_data = response.json()
        assert response_data, self.not_found_response()

    def test_organization_scoping(self):
        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "test", "scopes": ["*"], "scoped_organizations": [str(self.organization.id)], "scoped_teams": []},
        )
        assert response.status_code == 201, response.json()
        assert response.json()["scoped_organizations"] == [str(self.organization.id)]

    def test_organization_scoping_forbids_other(self):
        other_org = Organization.objects.create(name="other org")
        response = self.client.post(
            "/api/personal_api_keys/",
            {
                "label": "test",
                "scopes": ["*"],
                "scoped_organizations": [str(self.organization.id), str(other_org.id)],
                "scoped_teams": [],
            },
        )
        assert response.status_code == 400, response.json()
        assert response.json()["detail"] == "You must be a member of all organizations that you are scoping the key to."

    def test_team_scoping(self):
        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "test", "scopes": ["*"], "scoped_teams": [self.team.id], "scoped_organizations": []},
        )
        assert response.status_code == 201, response.json()
        assert response.json()["scoped_teams"] == [self.team.id]

    def test_team_scoping_forbids_other(self):
        other_org = Organization.objects.create(name="other org")
        other_team = Team.objects.create(organization=other_org, name="other team")
        response = self.client.post(
            "/api/personal_api_keys/",
            {
                "label": "test",
                "scopes": ["*"],
                "scoped_teams": [self.team.id, other_team.id],
                "scoped_organizations": [],
            },
        )
        assert response.status_code == 400, response.json()
        assert response.json()["detail"] == "You must be a member of all teams that you are scoping the key to."

    @parameterized.expand(
        [("no_policy",), ("unscoped",), ("team",), ("organization",), ("mixed",), ("allowed",), ("unrelated",)]
    )
    @override_settings(IS_BEHIND_PROXY=False, TRUST_ALL_PROXIES=False)
    def test_roll_api_key(self, policy):
        restricted_org, _, restricted_team = Organization.objects.bootstrap(self.user, name="Restricted organization")
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save(update_fields=["current_organization", "current_team"])
        if policy != "no_policy":
            OrganizationIPRestrictions.objects.create(
                organization=restricted_org, ip_restrictions=["203.0.113.0/24"], enabled=True
            )
        original_value = generate_random_token_personal()
        original_key = PersonalAPIKey.objects.create(
            label="Test roll",
            user=self.user,
            secure_value=hash_key_value(original_value),
            scopes=[
                "insight:read",
            ],
        )

        if policy in ("team", "mixed"):
            original_key.scoped_teams = [restricted_team.id]
        if policy == "organization":
            original_key.scoped_organizations = [str(restricted_org.id)]
        elif policy in ("mixed", "unrelated"):
            original_key.scoped_organizations = [str(self.organization.id)]
        original_key.save()
        original_hash = original_key.secure_value

        response = self.client.post(
            f"/api/personal_api_keys/{original_key.id}/roll",
            {},
            REMOTE_ADDR="203.0.113.7" if policy == "allowed" else "198.51.100.7",
        )
        if policy in ("unscoped", "team", "organization", "mixed"):
            assert response.status_code == 403
            original_key.refresh_from_db()
            assert original_key.secure_value == original_hash
            assert original_key.last_rolled_at is None
            assert "value" not in response.json()
            return
        assert response.status_code == 200
        data = response.json()

        # unchanged fields
        assert data["id"] == original_key.id
        assert data["label"] == original_key.label
        assert data["created_at"] == original_key.created_at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
        assert data["last_used_at"] is None
        assert data["scopes"] == original_key.scopes
        assert data["scoped_teams"] == original_key.scoped_teams
        assert data["scoped_organizations"] == original_key.scoped_organizations

        # changed fields
        assert data["value"] != original_value
        assert data["value"].startswith("phx_")  # Personal API key prefix
        assert data["last_rolled_at"] is not None
        assert data["mask_value"] != original_key.mask_value

    @parameterized.expand(
        [
            (operation, scope, selected_blocked, allowed_ip)
            for operation in ("create", "roll", "rescope", "partial_rescope", "expiry")
            for scope in ("organization", "team", "mixed", "unscoped", "unrelated", "legacy_unscoped", "narrow")
            for selected_blocked in (False, True)
            for allowed_ip in (False, True)
            if scope != "legacy_unscoped" or operation == "roll"
            if scope != "narrow" or (operation == "rescope" and not allowed_ip)
            if operation != "partial_rescope" or (scope == "organization" and not selected_blocked)
            if operation != "expiry" or (scope == "organization" and not selected_blocked)
        ]
    )
    @override_settings(IS_BEHIND_PROXY=False, TRUST_ALL_PROXIES=False)
    def test_key_mutations_check_reachable_organization_policies(
        self, operation: str, scope: str, selected_blocked: bool, allowed_ip: bool
    ) -> None:
        restricted_org, _, restricted_team = Organization.objects.bootstrap(self.user, name="Restricted organization")
        OrganizationIPRestrictions.objects.create(
            organization=restricted_org, enabled=True, ip_restrictions=["203.0.113.0/24"]
        )
        self.user.current_organization = restricted_org if selected_blocked else self.organization
        self.user.current_team = restricted_team if selected_blocked else self.team
        self.user.save(update_fields=["current_organization", "current_team"])
        organization_ids = (
            [str(restricted_org.id)]
            if scope == "organization"
            else [str(self.organization.id)]
            if scope in ("mixed", "unrelated", "narrow")
            else []
        )
        team_ids = [restricted_team.id] if scope in ("team", "mixed") else []
        value = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            user=self.user,
            label="Scoped credential test",
            secure_value=hash_key_value(value),
            mask_value=mask_key_value(value),
            scopes=["insight:read"],
            expires_at=timezone.now() - timedelta(hours=1) if operation == "expiry" else None,
            scoped_organizations=None
            if scope == "legacy_unscoped"
            else [str(restricted_org.id)]
            if operation in ("partial_rescope", "expiry") or scope == "narrow"
            else [str(self.organization.id)]
            if operation != "roll"
            else organization_ids,
            scoped_teams=None if scope == "legacy_unscoped" else [] if operation != "roll" else team_ids,
        )
        original_hash = key.secure_value
        original_expiry = key.expires_at
        original_organizations = key.scoped_organizations
        original_teams = key.scoped_teams
        original_count = PersonalAPIKey.objects.count()
        ip = "203.0.113.7" if allowed_ip else "198.51.100.7"
        payload: dict[str, object] = {"expires_at": None} if operation == "expiry" else {"scopes": ["insight:read"]}
        if operation not in ("partial_rescope", "expiry"):
            payload.update(scoped_organizations=organization_ids, scoped_teams=team_ids)
        if operation == "create":
            response = self.client.post(
                "/api/personal_api_keys/", {"label": "New scoped key", **payload}, format="json", REMOTE_ADDR=ip
            )
        elif operation == "roll":
            response = self.client.post(f"/api/personal_api_keys/{key.id}/roll/", REMOTE_ADDR=ip)
        else:
            response = self.client.patch(f"/api/personal_api_keys/{key.id}/", payload, format="json", REMOTE_ADDR=ip)

        denied = not allowed_ip and scope not in ("unrelated", "narrow")
        self.assertEqual(
            response.status_code, 403 if denied else 201 if operation == "create" else 200, response.content
        )
        key.refresh_from_db()
        if denied:
            self.assertEqual(response.json()["code"], "ip_not_allowed")
            self.assertNotIn("value", response.json())
            self.assertEqual(PersonalAPIKey.objects.count(), original_count)
            self.assertEqual(key.secure_value, original_hash)
            self.assertEqual(key.expires_at, original_expiry)
            self.assertIsNone(key.last_rolled_at)
            self.assertEqual(key.scoped_organizations, original_organizations)
            self.assertEqual(key.scoped_teams, original_teams)
        elif operation == "roll":
            self.assertNotEqual(key.secure_value, original_hash)
            self.assertEqual(key.secure_value, hash_key_value(response.json()["value"]))
        elif operation == "create":
            self.assertEqual(PersonalAPIKey.objects.count(), original_count + 1)
            self.assertTrue(response.json()["value"])
        else:
            self.assertEqual(key.scoped_organizations, organization_ids)
            self.assertEqual(key.scoped_teams, team_ids)
            if operation == "expiry":
                self.assertIsNone(key.expires_at)
                self.assertEqual(key.secure_value, original_hash)

    @parameterized.expand(
        [
            ("sets_chosen_expiry", {"expires_at": "2026-04-21T00:00:00Z"}, 200, datetime(2026, 4, 21, tzinfo=UTC)),
            ("omitted_keeps_expiry", {}, 200, datetime(2026, 1, 31, tzinfo=UTC)),
            ("null_removes_expiry", {"expires_at": None}, 200, None),
            ("past_is_rejected", {"expires_at": "2026-01-01T00:00:00Z"}, 400, datetime(2026, 1, 31, tzinfo=UTC)),
        ]
    )
    def test_roll_sets_expiry_from_request(self, _, body, expected_status, expected_expires_at):
        original_secure_value = hash_key_value(generate_random_token_personal())
        key = PersonalAPIKey.objects.create(
            label="Test roll expiry",
            user=self.user,
            secure_value=original_secure_value,
            scopes=["insight:read"],
            expires_at=datetime(2026, 1, 31, tzinfo=UTC),
        )

        with time_machine.travel("2026-01-21T00:00:00Z", tick=False):
            response = self.client.post(f"/api/personal_api_keys/{key.id}/roll", body, format="json")

        assert response.status_code == expected_status, response.json()
        key.refresh_from_db()
        assert key.expires_at == expected_expires_at
        assert (key.secure_value == original_secure_value) == (expected_status == 400)


class TestPersonalAPIKeysAPIValidation(APIBaseTest):
    @parameterized.expand([("past", timedelta(days=-1), 400), ("future", timedelta(days=7), 201)])
    def test_create_key_with_expiry(self, _, offset, expected_status):
        expires_at = timezone.now() + offset
        response = self.client.post(
            "/api/personal_api_keys/",
            {
                "label": "expiring",
                "scopes": ["insight:read"],
                "scoped_organizations": [],
                "scoped_teams": [],
                "expires_at": expires_at.isoformat(),
            },
        )
        assert response.status_code == expected_status, response.json()
        if expected_status == 201:
            assert PersonalAPIKey.objects.get(id=response.json()["id"]).expires_at == expires_at

    @parameterized.expand(
        [
            ("project_scoped", True, [], 400),
            ("organization_scoped", False, ["org"], 201),
            ("unscoped", False, [], 201),
        ]
    )
    def test_create_key_with_organization_wide_scope(self, _, scope_to_team, scoped_organizations, expected_status):
        response = self.client.post(
            "/api/personal_api_keys/",
            {
                "label": "org wide",
                "scopes": ["organization:read", "insight:read"],
                "scoped_organizations": [str(self.organization.id)] if scoped_organizations else [],
                "scoped_teams": [self.team.id] if scope_to_team else [],
            },
        )
        assert response.status_code == expected_status, response.json()
        if expected_status == 400:
            assert response.json()["attr"] == "scopes"
            assert "organization:read" in response.json()["detail"]
            assert not PersonalAPIKey.objects.filter(label="org wide").exists()

    @parameterized.expand(
        [
            ("limit_to_project_keeping_scopes", None, {"scoped_teams": "team"}),
            ("add_scope_to_project_key", "team", {"scopes": ["organization:read"]}),
            ("both_at_once", None, {"scoped_teams": "team", "scopes": ["organization_member:write"]}),
        ]
    )
    def test_cannot_update_key_into_project_scoped_key_with_organization_wide_scope(self, _, initial_teams, patch):
        initial_scopes = ["organization:read"] if initial_teams is None else ["insight:read"]
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=initial_scopes,
            scoped_teams=[self.team.id] if initial_teams else [],
        )
        body = {name: [self.team.id] if value == "team" else value for name, value in patch.items()}

        response = self.client.patch(f"/api/personal_api_keys/{key.id}", body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "scopes"
        key.refresh_from_db()
        assert key.scopes == initial_scopes
        assert key.scoped_teams == ([self.team.id] if initial_teams else [])

    def test_can_rename_existing_project_key_that_already_holds_organization_wide_scope(self):
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["organization:read"],
            scoped_teams=[self.team.id],
        )
        response = self.client.patch(f"/api/personal_api_keys/{key.id}", {"label": "Renamed"})
        assert response.status_code == status.HTTP_200_OK, response.json()
        key.refresh_from_db()
        assert key.label == "Renamed"

    def test_can_limit_key_to_project_after_dropping_organization_wide_scope(self):
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["organization:read", "error_tracking:write"],
        )
        response = self.client.patch(
            f"/api/personal_api_keys/{key.id}", {"scoped_teams": [self.team.id], "scopes": ["error_tracking:write"]}
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        key.refresh_from_db()
        assert key.scopes == ["error_tracking:write"]
        assert key.scoped_teams == [self.team.id]

    def test_cannot_create_key_with_empty_scopes(self):
        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "empty", "scopes": [], "scoped_organizations": [], "scoped_teams": []},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_cannot_update_key_to_empty_scopes(self):
        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["insight:read"],
        )
        response = self.client.patch(f"/api/personal_api_keys/{key.id}", {"scopes": []})
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class PersonalAPIKeysBaseTest(APIBaseTest):
    CONFIG_AUTO_LOGIN = False

    value: str
    key: PersonalAPIKey

    def _do_request(self, url: str):
        return self.client.get(url, headers={"authorization": f"Bearer {self.value}"})

    def setUp(self):
        other_organization, _, other_team = Organization.objects.bootstrap(self.user)
        self.other_organization = other_organization
        self.other_team = other_team

        self.value = generate_random_token_personal()
        self.key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(self.value),
            scopes=["*"],
            scoped_teams=[],
            scoped_organizations=[],
        )
        return super().setUp()


class TestPersonalAPIKeysAPIAuthentication(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.value_390000 = generate_random_token_personal()
        self.key_390000 = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(self.value_390000, "pbkdf2", LEGACY_PERSONAL_API_KEY_SALT, iterations=390000),
            scopes=["*"],
        )
        self.value_hardcoded = "phx_0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p"
        self.key_hardcoded = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value="pbkdf2_sha256$260000$posthog_personal_api_key$dUOOjl6bYdigHd+QfhYzN6P2vM01ZbFROS8dm9KRK7Y=",
            scopes=["*"],
        )

    @parameterized.expand(
        [
            ("sha256", None, None, "sha256$45af89b510a3279a817f851de5d3f95b73485d58ec2672a39e52d8aeeb014059"),
            (
                "pbkdf2",
                LEGACY_PERSONAL_API_KEY_SALT,
                1,
                "pbkdf2_sha256$1$posthog_personal_api_key$vzzA4fHFTiUipScUeDJ4+NjuXwAWWu2AFRbk/JUs6Ck=",
            ),
            (
                "pbkdf2",
                LEGACY_PERSONAL_API_KEY_SALT,
                260000,
                "pbkdf2_sha256$260000$posthog_personal_api_key$eeRy21dbVoEzYND0NVLfjXxgNeO67SeBRrwQr6bbhK4=",
            ),
        ]
    )
    def test_hash_key_values(self, algorithm, salt, iterations, expected_hash):
        result = hash_key_value("test_key_12345", algorithm, legacy_salt=salt, iterations=iterations)
        assert result == expected_hash

    def test_no_key(self):
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/")
        assert response.status_code == 401
        assert response.json() == {
            "attr": None,
            "code": "not_authenticated",
            "detail": "Authentication credentials were not provided.",
            "type": "authentication_error",
        }

    def test_header_resilient(self):
        key_before = PersonalAPIKey.objects.get(id=self.key.id).secure_value
        assert key_before is not None
        self.assertTrue(key_before.startswith("sha256$"))

        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/", headers={"authorization": f"Bearer  {self.value}  "}
        )
        assert response.status_code == 200

        # Retrieve key from db to check that no update was made
        key_after = PersonalAPIKey.objects.get(id=self.key.id).secure_value
        self.assertEqual(key_after, key_before)

    def test_header_alternative_iteration_count(self):
        key_before = PersonalAPIKey.objects.get(id=self.key_390000.id).secure_value
        assert key_before is not None
        self.assertTrue(key_before.startswith("pbkdf2_sha256$390000$"))

        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/", headers={"authorization": f"Bearer {self.value_390000}"}
        )
        assert response.status_code == 200

        # Retrieve key from db to check if hash was updated to latest mode
        key_after = PersonalAPIKey.objects.get(id=self.key_390000.id).secure_value
        self.assertEqual(key_after, hash_key_value(self.value_390000))
        self.assertNotEqual(key_after, key_before)

    def test_header_hardcoded(self):
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/", headers={"authorization": f"Bearer {self.value_hardcoded}"}
        )
        assert response.status_code == 200

    def test_query_string(self):
        response = self.client.get(f"/api/projects/{self.team.id}/dashboards/?personal_api_key={self.value}")
        assert response.status_code == 200

    def test_body(self):
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/",
            {"personal_api_key": self.value},
        )
        assert response.status_code == 200

    @parameterized.expand([("expired", timedelta(minutes=-1), 401), ("not_yet_expired", timedelta(days=1), 200)])
    def test_key_expiry(self, _, offset, expected_status):
        self.key.expires_at = timezone.now() + offset
        self.key.save()
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/", headers={"authorization": f"Bearer {self.value}"}
        )
        assert response.status_code == expected_status
        if expected_status == 401:
            assert response.json()["detail"] == "Personal API key found in request Authorization header has expired."

    def test_user_not_active(self):
        self.user.is_active = False
        self.user.save()
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards", headers={"authorization": f"Bearer {self.value}"}
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @covers_authentication(PersonalAPIKeyAuthentication)
    def test_user_endpoint(self):
        # NOTE: This is not actually supported currently by new scopes but needs to work for pre-scoped api keys
        response = self.client.get("/api/users/@me/", headers={"authorization": f"Bearer {self.value}"})
        assert response.status_code == status.HTTP_200_OK

    def test_does_not_interfere_with_other_auth_methods(self):
        from django.utils import timezone

        from posthog.models.oauth import OAuthAccessToken, OAuthApplication

        self.client.logout()

        # Personal API key works
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/", headers={"authorization": f"Bearer {self.value}"}
        )
        assert response.status_code == status.HTTP_200_OK

        # JWT auth works
        impersonated_access_token = encode_jwt(
            {"id": self.user.id},
            timedelta(minutes=15),
            PosthogJwtAudience.IMPERSONATED_USER,
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/",
            headers={"authorization": f"Bearer {impersonated_access_token}"},
        )
        assert response.status_code == status.HTTP_200_OK

        # OAuth token works
        oauth_app = OAuthApplication.objects.create(
            name="Test App",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=self.organization,
            user=self.user,
        )
        oauth_token = OAuthAccessToken.objects.create(
            user=self.user,
            application=oauth_app,
            token="pha_test_oauth_token",
            expires=timezone.now() + timedelta(hours=1),
            scope="*",
        )
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/",
            headers={"authorization": f"Bearer {oauth_token.token}"},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_cannot_create_other_keys(self):
        response = self.client.post(
            "/api/personal_api_keys",
            {"label": "test", "scopes": ["insight:read"], "scoped_organizations": [], "scoped_teams": []},
            headers={"authorization": f"Bearer {self.value}"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_cannot_edit_self(self):
        response = self.client.post(
            f"/api/personal_api_keys/{self.key.id}/",
            {"scopes": ["*"]},
            headers={"authorization": f"Bearer {self.value}"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_update_last_used_at_field(self):
        value = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="Test last_updated_at",
            user=self.user,
            secure_value=hash_key_value(value),
            scopes=["*"],
        )
        assert key.last_used_at is None

        # use key
        response = self.client.get(
            f"/api/projects/{self.team.id}/dashboards/", headers={"authorization": f"Bearer {value}"}
        )
        assert response.status_code == status.HTTP_200_OK

        # re-fetch from db
        updated_key = PersonalAPIKey.objects.get(id=key.id)
        assert updated_key.last_used_at is not None


# NOTE: These tests use feature flags as an example of a scope, but the actual feature flag functionality is not relevant
# It is however a good example of a range of cases
class TestPersonalAPIKeysWithScopeAPIAuthentication(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.key.scopes = ["feature_flag:read"]
        self.key.save()

    def test_rejects_empty_scopes_list_as_no_access(self):
        self.key.scopes = []
        self.key.save()
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_forbids_scoped_access_for_unsupported_endpoint(self):
        # Even * scope isn't allowed for unsupported endpoints
        self.key.scopes = ["*"]
        self.key.save()
        response = self._do_request(f"/api/projects/{self.team.id}/search")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "This action does not support personal API key access"

    def test_special_handling_for_teams_still_forbids(self):
        response = self._do_request(f"/api/projects/{self.team.id}/")
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_allows_derived_scope_for_read(self):
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags/")
        assert response.status_code == status.HTTP_200_OK

    def test_denies_derived_scope_for_write(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/feature_flags/", data={}, headers={"authorization": f"Bearer {self.value}"}
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'feature_flag:write'"

    def test_allows_action_with_required_scopes(self):
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags/my_flags")
        assert response.status_code == status.HTTP_200_OK

    def test_feature_flag_list_with_no_current_team(self):
        # LegacyFeatureFlagViewSet resolves the project from the token when the user
        # has no current_team (param_derived_from_user_current_team), so the list route
        # must still work in that case.
        original_team = self.user.current_team
        try:
            self.user.current_team = None
            self.user.save()
            response = self._do_request(f"/api/feature_flag/?token={self.team.api_token}")
            assert response.status_code == status.HTTP_200_OK
        finally:
            self.user.current_team = original_team
            self.user.save()

    def test_allows_custom_error_tracking_read_action(self):
        self.key.scopes = ["error_tracking:read"]
        self.key.save()
        ErrorTrackingIssue.objects.create(team=self.team, name="TypeError")

        response = self.client.get(
            f"/api/environments/{self.team.id}/error_tracking/issues/values?key=name&value=Type",
            headers={"authorization": f"Bearer {self.value}"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"results": [{"name": "TypeError"}], "refreshing": False}

    def test_allows_custom_error_tracking_write_action(self):
        self.key.scopes = ["error_tracking:write"]
        self.key.save()
        target_issue = ErrorTrackingIssue.objects.create(team=self.team)
        source_issue = ErrorTrackingIssue.objects.create(team=self.team)

        response = self.client.post(
            f"/api/environments/{self.team.id}/error_tracking/issues/{target_issue.id}/merge",
            {"ids": [str(source_issue.id)]},
            format="json",
            headers={"authorization": f"Bearer {self.value}"},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"success": True}
        assert ErrorTrackingIssue.objects.filter(team=self.team).count() == 1

    def test_errors_for_action_without_required_scopes(self):
        response = self._do_request(f"/api/projects/{self.team.id}/insights/my_last_viewed")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "This action does not support personal API key access"

    def test_forbids_action_with_other_scope(self):
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags/activity")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'activity_log:read'"

    def test_denies_action_with_other_scope_with_updated_scope(self):
        self.key.scopes = ["feature_flag:write", "activity_log:read"]
        self.key.save()
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags/activity")
        assert response.status_code == status.HTTP_200_OK

    def test_allows_overriding_write_scopes(self):
        self.key.scopes = ["query:read"]
        self.key.save()

        query = EventsQuery(select=["event", "distinct_id"])
        response = self.client.post(
            f"/api/projects/{self.team.id}/query/",
            {"query": query.dict()},
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_works_with_routes_missing_action(self):
        insight = Insight.objects.create(team=self.team, name="XYZ", created_by=self.user)

        self.key.scopes = ["sharing_configuration:read"]
        self.key.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{insight.id}/sharing?personal_api_key={self.value}"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

        self.key.scopes = ["sharing_configuration:write"]
        self.key.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{insight.id}/sharing?personal_api_key={self.value}"
        )
        assert response.status_code == status.HTTP_200_OK

    def test_sharing_refresh_with_personal_api_key(self):
        insight = Insight.objects.create(team=self.team, name="XYZ", created_by=self.user)

        # First enable sharing
        self.key.scopes = ["sharing_configuration:write"]
        self.key.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/insights/{insight.id}/sharing",
            {"enabled": True},
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_200_OK
        initial_token = response.json()["access_token"]

        # Test refresh with read scope should fail
        self.key.scopes = ["sharing_configuration:read"]
        self.key.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/insights/{insight.id}/sharing/refresh/",
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'sharing_configuration:write'"

        # Test refresh with write scope should succeed
        self.key.scopes = ["sharing_configuration:write"]
        self.key.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/insights/{insight.id}/sharing/refresh/",
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_200_OK
        new_token = response.json()["access_token"]
        assert new_token != initial_token


class TestPersonalAPIKeysWithCommentScope(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.key.scopes = ["comment:read"]
        self.key.save()

    def test_allows_list_with_read_scope(self):
        response = self._do_request(f"/api/projects/{self.team.id}/comments/")
        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(["thread", "count"])
    def test_allows_custom_actions_with_read_scope(self, action):
        # thread is a detail action — create a comment to reference; count is list-level
        if action == "thread":
            from posthog.models.comment import Comment

            comment = Comment.objects.create(team=self.team, content="x", scope="Notebook")
            url = f"/api/projects/{self.team.id}/comments/{comment.id}/thread/"
        else:
            url = f"/api/projects/{self.team.id}/comments/count/"
        response = self._do_request(url)
        assert response.status_code == status.HTTP_200_OK

    def test_denies_create_without_write_scope(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/comments/",
            data={"content": "hi", "scope": "Notebook"},
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'comment:write'"

    def test_allows_create_with_write_scope(self):
        self.key.scopes = ["comment:write"]
        self.key.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/comments/",
            data={"content": "hi", "scope": "Notebook"},
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_201_CREATED

    def test_denies_access_with_unrelated_scope(self):
        self.key.scopes = ["feature_flag:read"]
        self.key.save()
        response = self._do_request(f"/api/projects/{self.team.id}/comments/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'comment:read'"


class TestPersonalAPIKeysWithPersonScope(PersonalAPIKeysBaseTest):
    # Regression: batch_by_distinct_ids and batch_by_uuids shipped without
    # `required_scopes`, so APIScopePermission rejected every personal API key —
    # even one scoped `*` — with "This action does not support personal API key
    # access". Both are reads, so they must accept `person:read`.

    @parameterized.expand(["batch_by_distinct_ids", "batch_by_uuids"])
    def test_allows_batch_endpoint_with_person_read_scope(self, action):
        self.key.scopes = ["person:read"]
        self.key.save()
        body: dict[str, list[str]] = {"distinct_ids": []} if action == "batch_by_distinct_ids" else {"uuids": []}
        response = self.client.post(
            f"/api/projects/{self.team.id}/persons/{action}/",
            body,
            format="json",
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"results": {}}

    @parameterized.expand(["batch_by_distinct_ids", "batch_by_uuids"])
    def test_denies_batch_endpoint_without_person_scope(self, action):
        self.key.scopes = ["feature_flag:read"]
        self.key.save()
        body: dict[str, list[str]] = {"distinct_ids": []} if action == "batch_by_distinct_ids" else {"uuids": []}
        response = self.client.post(
            f"/api/projects/{self.team.id}/persons/{action}/",
            body,
            format="json",
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'person:read'"


class TestPersonalAPIKeysWithOrganizationScope(PersonalAPIKeysBaseTest):
    # `teams/data_freshness` is a custom action, so it only accepts a personal API key while it
    # declares `required_scopes`. Drop that and APIScopePermission rejects every key, including
    # one scoped `*`, with "This action does not support personal API key access".

    @parameterized.expand(
        [
            ("organization:read", status.HTTP_200_OK, None),
            ("feature_flag:read", status.HTTP_403_FORBIDDEN, "API key missing required scope 'organization:read'"),
        ]
    )
    @patch("posthog.api.organization.get_organization_data_freshness")
    def test_data_freshness_requires_organization_read_scope(
        self, scope, expected_status, expected_detail, mock_freshness
    ):
        mock_freshness.return_value = []
        self.key.scopes = [scope]
        self.key.save()

        response = self._do_request(f"/api/organizations/{self.organization.id}/teams/data_freshness")

        assert response.status_code == expected_status, response.content
        # Asserting the reason, not just the 403: an unscoped action also rejects this key, but for
        # the wrong reason, and that is the regression being guarded.
        if expected_detail:
            assert response.json()["detail"] == expected_detail


class TestPersonalAPIKeysWithApprovalsScope(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.organization_membership.level = 8  # Admin, required for approval_policies write
        self.organization_membership.save()
        # Grant APPROVALS feature so the paywall doesn't interfere with scope assertions
        self.organization.available_product_features = [
            {"key": AvailableFeature.APPROVALS, "name": AvailableFeature.APPROVALS}
        ]
        self.organization.save()
        self.key.scopes = ["approvals:read"]
        self.key.save()

    @parameterized.expand(["change_requests", "approval_policies"])
    def test_read_scope_allows_list(self, endpoint):
        response = self._do_request(f"/api/environments/{self.team.id}/{endpoint}/")
        assert response.status_code == status.HTTP_200_OK

    def test_read_scope_forbids_change_request_approve(self):
        cr = self._create_change_request()
        response = self.client.post(
            f"/api/environments/{self.team.id}/change_requests/{cr.id}/approve/",
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'approvals:write'"

    def test_read_scope_forbids_approval_policy_create(self):
        response = self.client.post(
            f"/api/environments/{self.team.id}/approval_policies/",
            data={"action_key": "feature_flag.enable", "approver_config": {"quorum": 1, "users": [self.user.id]}},
            headers={"authorization": f"Bearer {self.value}"},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'approvals:write'"

    def test_denies_access_with_unrelated_scope(self):
        self.key.scopes = ["feature_flag:read"]
        self.key.save()
        response = self._do_request(f"/api/environments/{self.team.id}/change_requests/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'approvals:read'"

    def _create_change_request(self):
        from products.approvals.backend.models import ChangeRequest, ChangeRequestState

        return ChangeRequest.objects.create(
            team=self.team,
            organization=self.organization,
            created_by=self.user,
            action_key="feature_flag.enable",
            resource_type="feature_flag",
            resource_id="123",
            state=ChangeRequestState.PENDING,
            intent={"gated_changes": {"active": True}},
            intent_display={"description": "Enable feature flag"},
            policy_snapshot={"quorum": 1, "users": [self.user.id], "allow_self_approve": True},
            expires_at=timezone.now() + timedelta(days=7),
        )


class TestPersonalAPIKeysWithActivityLogCustomActions(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.key.scopes = ["activity_log:read"]
        self.key.save()

    def test_allows_available_filters_with_read_scope(self):
        response = self._do_request(f"/api/projects/{self.team.id}/advanced_activity_logs/available_filters/")
        assert response.status_code == status.HTTP_200_OK

    def test_allows_export_with_write_scope(self):
        self.key.scopes = ["activity_log:write"]
        self.key.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/advanced_activity_logs/export/",
            data={"format": "csv"},
            headers={"authorization": f"Bearer {self.value}"},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_202_ACCEPTED

    def test_denies_available_filters_with_unrelated_scope(self):
        self.key.scopes = ["feature_flag:read"]
        self.key.save()
        response = self._do_request(f"/api/projects/{self.team.id}/advanced_activity_logs/available_filters/")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "API key missing required scope 'activity_log:read'"


class TestPersonalAPIKeysWithOrganizationScopeAPIAuthentication(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.key.scopes = ["*"]
        self.key.scoped_organizations = [str(self.organization.id)]
        self.key.scoped_teams = []
        self.key.save()

    def test_allows_access_to_scoped_org(self):
        response = self._do_request(f"/api/organizations/{self.organization.id}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        response = self._do_request(f"/api/organizations/{self.organization.id}/projects")
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_allows_access_to_scoped_org_teams(self):
        response = self._do_request(f"/api/organizations/{self.organization.id}/projects/{self.team.id}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags")
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_denies_access_to_non_scoped_org_and_team(self):
        response = self._do_request(f"/api/organizations/{self.other_organization.id}")
        # In the organizations endpoint this is a 404s, as we filter out at the queryset level
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        response = self._do_request(f"/api/projects/{self.other_team.id}/feature_flags")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_cant_list_all_projecs_for_current_org(self):
        self.user.current_organization = self.organization
        self.user.save()

        response = self._do_request(f"/api/projects")
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_allows_user_me_read_access(self):
        # The /users/@me/ endpoint is not team-based, but it's useful as a way of checking whether the key works
        # (e.g. in our Zapier integration), hence it's exempt from org/team scoping
        response = self._do_request(f"/api/users/@me/")
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_allows_access_when_user_current_organization_differs_from_scoped_org(self):
        # When user's current_organization_id differs from the API key's scoped org,
        # the request should still succeed for projects in the scoped org
        self.user.current_organization = self.other_organization
        self.user.save()

        response = self._do_request(f"/api/projects/{self.team.id}/insights/")
        assert response.status_code == status.HTTP_200_OK, response.json()

        response = self._do_request(f"/api/projects/{self.team.id}/events/")
        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand([("/api/projects/@current/",), ("/api/environments/@current/",)])
    def test_denies_current_lookup_when_current_project_is_outside_the_scoped_org(self, url: str):
        # A project transfer between organizations leaves `current_team` pointing at the moved
        # project while `current_organization` still names the old one. The `@current` lookup must
        # still scope to the key's organizations, not to that stale pair.
        self.user.current_team = self.other_team
        self.user.current_organization = self.organization
        self.user.save()

        response = self._do_request(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()


class TestPersonalAPIKeysWithTeamScopeAPIAuthentication(PersonalAPIKeysBaseTest):
    def setUp(self):
        super().setUp()
        self.key.scopes = ["*"]
        self.key.scoped_organizations = []
        self.key.scoped_teams = [self.team.id]
        self.key.save()

    def test_allows_access_to_team_resources(self):
        response = self._do_request(f"/api/organizations/{self.organization.id}/projects/{self.team.id}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        response = self._do_request(f"/api/projects/{self.team.id}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        response = self._do_request(f"/api/projects/{self.team.id}/feature_flags")
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_cant_list_all_projecs(self):
        response = self._do_request(f"/api/projects")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_denies_access_to_org_resources(self):
        response = self._do_request(f"/api/organizations/{self.organization.id}/projects")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        response = self._do_request(f"/api/organizations/{self.organization.id}")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_denies_access_to_non_scoped_org_and_team(self):
        response = self._do_request(f"/api/organizations/{self.other_organization.id}")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        response = self._do_request(f"/api/projects/{self.other_team.id}/feature_flags")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        response = self._do_request(f"/api/projects/{self.other_team.id}")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    @parameterized.expand(
        [
            ("organization", "/api/organizations/{organization_id}/"),
            ("organization_members", "/api/organizations/{organization_id}/members/"),
        ]
    )
    def test_denies_access_to_org_resources_with_project_token_param(self, _name: str, url: str):
        url = url.format(organization_id=self.organization.id)

        response = self._do_request(f"{url}?token={self.team.api_token}")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_allows_user_me_read_access(self):
        # The /users/@me/ endpoint is not team-based, but it's useful as a way of checking whether the key works
        # (e.g. in our Zapier integration), hence it's exempt from org/team scoping
        response = self._do_request(f"/api/users/@me/")
        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_data_management_activity_ignores_the_users_current_project(self):
        # The viewset is INTERNAL, so the `*` wildcard does not reach it — the action names its own scope
        self.key.scopes = ["activity_log:read"]
        self.key.save()
        self.user.current_team = self.other_team
        self.user.current_organization = self.other_organization
        self.user.save()
        ActivityLog.objects.create(
            team_id=self.team.id,
            organization_id=self.organization.id,
            scope="EventDefinition",
            activity="created",
            item_id="in-scope",
        )
        ActivityLog.objects.create(
            team_id=self.other_team.id,
            organization_id=self.other_organization.id,
            scope="EventDefinition",
            activity="created",
            item_id="out-of-scope",
        )

        response = self._do_request(f"/api/projects/{self.team.id}/data_management/activity")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [row["item_id"] for row in response.json()["results"]] == ["in-scope"]


class TestPersonalAPIKeyAPIAccess(APIBaseTest):
    def setUp(self):
        super().setUp()

        response = self.client.post(
            "/api/personal_api_keys/",
            {"label": "Test key", "scopes": ["*"], "scoped_organizations": [], "scoped_teams": []},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.personal_api_key = PersonalAPIKey.objects.get(id=response.json()["id"])
        self.api_key_value = response.json()["value"]

    def _get_auth_headers(self, key: str):
        return {"HTTP_AUTHORIZATION": f"Bearer {key}"}

    def test_list_personal_api_keys_with_bearer_auth(self):
        # Should not be allowed to list with API key
        response = self.client.get(f"/api/personal_api_keys/", **self._get_auth_headers(self.api_key_value))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["detail"], "This action does not support personal API key access")

    def test_retrieve_personal_api_key_with_bearer_auth(self):
        # Should be allowed to get current key
        response = self.client.get(f"/api/personal_api_keys/@current/", **self._get_auth_headers(self.api_key_value))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["label"], "Test key")
        self.assertEqual(response.json()["user_distinct_id"], self.user.distinct_id)
        self.assertEqual(response.json()["current_organization_id"], str(self.user.current_organization_id))
        self.assertEqual(response.json()["current_team_id"], self.user.current_team_id)

        # Should not be allowed to get by ID
        response = self.client.get(
            f"/api/personal_api_keys/{self.personal_api_key.id}/", **self._get_auth_headers(self.api_key_value)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["label"], "Test key")

    def test_create_personal_api_key_with_bearer_auth(self):
        response = self.client.post(
            f"/api/personal_api_keys/", {"label": "New key"}, **self._get_auth_headers(self.api_key_value)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["detail"], "This action does not support personal API key access")

    def test_update_personal_api_key_with_bearer_auth(self):
        response = self.client.patch(
            f"/api/personal_api_keys/@current/", {"label": "Updated key"}, **self._get_auth_headers(self.api_key_value)
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["detail"], "This action does not support personal API key access")

    def test_delete_personal_api_key_with_bearer_auth(self):
        response = self.client.delete(f"/api/personal_api_keys/@current/", **self._get_auth_headers(self.api_key_value))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.json()["detail"], "This action does not support personal API key access")

    def test_invalid_bearer_token(self):
        response = self.client.get(f"/api/personal_api_keys/@current/", **self._get_auth_headers("invalid_key"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class TestPersonalAPIKeyLLMGatewayFeatureFlag(APIBaseTest):
    @patch("posthog.api.personal_api_key.posthoganalytics.feature_enabled")
    def test_create_llm_gateway_scope_blocked_when_flag_disabled(self, mock_feature_enabled):
        mock_feature_enabled.return_value = False

        response = self.client.post(
            "/api/personal_api_keys",
            {"label": "test key", "scopes": ["llm_gateway:read"], "scoped_organizations": [], "scoped_teams": []},
        )
        assert response.status_code == 400
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "LLM gateway scope is not available. Contact support to enable this feature.",
            "attr": "scopes",
        }
        mock_feature_enabled.assert_called_once()

    @patch("posthog.api.personal_api_key.posthoganalytics.feature_enabled")
    def test_create_llm_gateway_scope_allowed_when_flag_enabled(self, mock_feature_enabled):
        mock_feature_enabled.return_value = True

        response = self.client.post(
            "/api/personal_api_keys",
            {"label": "test key", "scopes": ["llm_gateway:read"], "scoped_organizations": [], "scoped_teams": []},
        )
        assert response.status_code == 201
        assert response.json()["scopes"] == ["llm_gateway:read"]
        mock_feature_enabled.assert_called_once()

    @patch("posthog.api.personal_api_key.posthoganalytics.feature_enabled")
    def test_update_existing_key_with_llm_gateway_scope_allowed_when_flag_disabled(self, mock_feature_enabled):
        mock_feature_enabled.return_value = False

        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["llm_gateway:read"],
        )

        response = self.client.patch(
            f"/api/personal_api_keys/{key.id}",
            {"label": "updated label", "scopes": ["llm_gateway:read"]},
        )
        assert response.status_code == 200
        assert response.json()["label"] == "updated label"
        assert response.json()["scopes"] == ["llm_gateway:read"]
        mock_feature_enabled.assert_not_called()

    @patch("posthog.api.personal_api_key.posthoganalytics.feature_enabled")
    def test_update_adding_llm_gateway_scope_blocked_when_flag_disabled(self, mock_feature_enabled):
        mock_feature_enabled.return_value = False

        key = PersonalAPIKey.objects.create(
            label="Test",
            user=self.user,
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["insight:read"],
        )

        response = self.client.patch(
            f"/api/personal_api_keys/{key.id}",
            {"scopes": ["insight:read", "llm_gateway:read"]},
        )
        assert response.status_code == 400
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "LLM gateway scope is not available. Contact support to enable this feature.",
            "attr": "scopes",
        }
        mock_feature_enabled.assert_called_once()

    @patch("posthog.api.personal_api_key.posthoganalytics.feature_enabled")
    def test_create_other_scopes_unaffected_by_flag(self, mock_feature_enabled):
        response = self.client.post(
            "/api/personal_api_keys",
            {"label": "test key", "scopes": ["insight:read"], "scoped_organizations": [], "scoped_teams": []},
        )
        assert response.status_code == 201
        assert response.json()["scopes"] == ["insight:read"]
        mock_feature_enabled.assert_not_called()


DEV_KEY_UNDER_TEST = "phx_dev_local_key_for_reveal_tests_1234"
REVEAL_GATES_OPEN = {
    "DEBUG": True,
    "ALLOW_DEV_API_KEY_REVEAL": True,
    "CLOUD_DEPLOYMENT": None,
    "DEV_API_KEY": DEV_KEY_UNDER_TEST,
}


class TestLocalDevAPIKeyReveal(APIBaseTest):
    def _dev_key(self) -> PersonalAPIKey:
        # Unsaved instance: the reveal check only reads secure_value, so no DB round trip is needed.
        return PersonalAPIKey(secure_value=hash_key_value(DEV_KEY_UNDER_TEST))

    @override_settings(**REVEAL_GATES_OPEN)
    def test_reveals_the_seeded_dev_key(self):
        assert get_local_dev_api_key_value(self._dev_key()) == DEV_KEY_UNDER_TEST

    @parameterized.expand(
        [
            ("flag_off", {"ALLOW_DEV_API_KEY_REVEAL": False}),
            ("not_debug", {"DEBUG": False}),
            ("cloud_deployment", {"CLOUD_DEPLOYMENT": "E2E"}),
        ]
    )
    def test_does_not_reveal_when_a_gate_is_closed(self, _, closed_gate):
        with override_settings(**{**REVEAL_GATES_OPEN, **closed_gate}):
            assert get_local_dev_api_key_value(self._dev_key()) is None

    @override_settings(**REVEAL_GATES_OPEN)
    def test_does_not_reveal_a_key_other_than_the_dev_key(self):
        other_key = PersonalAPIKey(secure_value=hash_key_value(generate_random_token_personal()))
        assert get_local_dev_api_key_value(other_key) is None

    @override_settings(**REVEAL_GATES_OPEN)
    def test_tolerates_dev_api_key_being_undefined(self):
        # DEV_API_KEY ships with the EE settings, so it is absent entirely in OSS builds.
        del settings.DEV_API_KEY
        assert get_local_dev_api_key_value(self._dev_key()) is None

    def test_resolves_the_dev_key_per_call_rather_than_once_at_import(self):
        rotated_key = "phx_dev_local_rotated_key_for_reveal_5678"
        with override_settings(**REVEAL_GATES_OPEN):
            assert get_local_dev_api_key_value(self._dev_key()) == DEV_KEY_UNDER_TEST
        with override_settings(**{**REVEAL_GATES_OPEN, "DEV_API_KEY": rotated_key}):
            assert get_local_dev_api_key_value(self._dev_key()) is None
            rotated = PersonalAPIKey(secure_value=hash_key_value(rotated_key))
            assert get_local_dev_api_key_value(rotated) == rotated_key

    @override_settings(**REVEAL_GATES_OPEN)
    def test_api_returns_the_revealed_value_while_leaving_value_unset(self):
        key = PersonalAPIKey.objects.create(
            user=self.user,
            label="Local Development Key",
            secure_value=hash_key_value(DEV_KEY_UNDER_TEST),
            mask_value=mask_key_value(DEV_KEY_UNDER_TEST),
            scopes=["*"],
        )

        other_key = PersonalAPIKey.objects.create(
            user=self.user,
            label="Some other key",
            secure_value=hash_key_value(generate_random_token_personal()),
            scopes=["*"],
        )

        response = self.client.get("/api/personal_api_keys")

        assert response.status_code == 200
        by_id = {k["id"]: k for k in response.json()}
        assert by_id[key.id]["local_dev_value"] == DEV_KEY_UNDER_TEST
        # Resolving the value once per serializer rather than per instance would hand the dev
        # plaintext to every key in the list.
        assert by_id[other_key.id]["local_dev_value"] is None
        # `value` stays the create/roll-only channel that pops the one-time dialog in the UI.
        assert by_id[key.id]["value"] is None
        assert by_id[key.id]["mask_value"] == mask_key_value(DEV_KEY_UNDER_TEST)
