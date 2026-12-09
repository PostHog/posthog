import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone

from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from parameterized import parameterized
from rest_framework import status

from posthog.email import WORKFLOWS_TEMPLATE_ID_MAP
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.models.workload_trust_policy import WorkloadTrustPolicy, WorkloadTrustPolicyRequest
from posthog.security.json_documents import JSONDocumentFetchError, JSONDocumentRejectedError
from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import UNRESOLVED_HOST_REASON
from posthog.tasks.email import send_workload_trust_policy_changed
from posthog.tasks.tasks import refresh_workload_custom_issuer
from posthog.tasks.test.utils_email_tests import mock_email_messages
from posthog.workload_identity.custom_issuer import (
    _READ_LOCK_PREFIX,
    _SAVE_READ_SLOT_PREFIX,
    SAVE_READS_IN_FLIGHT_PER_ORGANIZATION,
    _cached_issuer,
    _PolicyOwnerLiveness,
    trusted_custom_issuers,
)
from posthog.workload_identity.providers import ConditionCompanions, WorkloadClaim
from posthog.workload_identity.subjects import (
    ResolvedWorkloadSubject,
    WorkloadSubjectLookupUnavailable,
    WorkloadSubjectNotFound,
)
from posthog.workload_identity.test.fixtures import (
    FAKE_WORKLOAD_ISSUER,
    FAKE_WORKLOAD_PROVIDER,
    with_fake_workload_provider,
)
from posthog.workload_identity.trust_policy import (
    DUPLICATE_POLICY_MESSAGE,
    PROVIDER_MISMATCH_MESSAGE,
    normalize_workload_conditions,
    workload_providers_data,
)

# A valid P-256 public key, so the JWKS a custom issuer publishes parses.
_EC_X = "WKn-ZIGevcwGIyyrzFoZNBdaq9_TsqzGl96oc0CWuis"
_EC_Y = "y77t-RvAHRKTsSGdIYUfweuOvwrvDD-Q3Hv5J0fSKbE"

REF_NEEDS_ENVIRONMENT = (ConditionCompanions(claims=("ref",), companions=("environment",), reason="Why."),)


def _payload(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Production deploys",
        "issuer": FAKE_WORKLOAD_ISSUER,
        "subject_name": "acme/web",
        "subject": "1234",
        "conditions": {"ref": "refs/heads/main"},
        "scopes": ["error_tracking:write", "annotation:write"],
        **overrides,
    }


def use_token(test: APIBaseTest, kind: str, oauth_scope: str) -> None:
    if kind == "personal_api_key":
        token = generate_random_token_personal()
        PersonalAPIKey.objects.create(user=test.user, label="ci", secure_value=hash_key_value(token), scopes=["*"])
    else:
        application = OAuthApplication.objects.create(
            name="Test app",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            organization=test.organization,
            user=test.user,
        )
        token = f"pha_workload_trust_test_{application.pk}"
        OAuthAccessToken.objects.create(
            user=test.user,
            application=application,
            token=token,
            expires=timezone.now() + timedelta(hours=1),
            scope=oauth_scope,
        )
    test.client.logout()
    test.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")


@with_fake_workload_provider()
class TestWorkloadTrustPolicyAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.url = f"/api/projects/{self.team.id}/workload_trust_policies/"

    def _set_level(self, level: OrganizationMembership.Level) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()

    def _create_policy(self, team: Team | None = None, **overrides: Any) -> WorkloadTrustPolicy:
        fields = {**_payload(), "provider": FAKE_WORKLOAD_PROVIDER.key, **overrides}
        return WorkloadTrustPolicy.objects.for_team((team or self.team).id).create(team=team or self.team, **fields)

    def _use_token(self, kind: str) -> None:
        use_token(self, kind, "workload_trust_policy:read workload_trust_policy:write")

    @parameterized.expand(
        [
            ("member", OrganizationMembership.Level.MEMBER, status.HTTP_403_FORBIDDEN),
            ("admin", OrganizationMembership.Level.ADMIN, status.HTTP_201_CREATED),
            ("owner", OrganizationMembership.Level.OWNER, status.HTTP_201_CREATED),
        ]
    )
    def test_only_organization_admins_and_owners_can_create(
        self, _name: str, level: OrganizationMembership.Level, expected_status: int
    ) -> None:
        self._set_level(level)

        response = self.client.post(self.url, _payload(), format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            assert response.json()["provider"] == FAKE_WORKLOAD_PROVIDER.key
            assert WorkloadTrustPolicy.objects.for_team(self.team.id).get().provider == FAKE_WORKLOAD_PROVIDER.key

    def test_risky_scopes_are_grantable_and_come_with_a_warning(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)

        created = self.client.post(self.url, _payload(scopes=["organization_member:write"]), format="json")
        providers = self.client.get(f"{self.url}providers/").json()

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert "organization_member:write" in providers["risky_scopes"]
        assert "task:write" not in providers["grantable_scopes"]
        assert [claim["label"] for claim in providers["supported"][0]["condition_claims"]] == [
            "Branch or tag",
            "Environment",
        ]

    @parameterized.expand(
        [
            ("cloud", "https://eu.posthog.com", True),
            ("self_hosted", "https://posthog.example.com", False),
        ]
    )
    def test_job_settings_put_only_a_cloud_host_in_posthog_json(
        self, _name: str, site_url: str, host_in_file: bool
    ) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)

        with override_settings(SITE_URL=f"{site_url}/"):
            settings = self.client.get(f"{self.url}providers/").json()["job_settings"]

        assert settings == {"host": site_url, "project_id": self.team.project_id, "host_in_posthog_json": host_in_file}

    def test_members_can_neither_read_nor_change_policies(self) -> None:
        policy = self._create_policy()

        list_response = self.client.get(self.url)
        retrieve_response = self.client.get(f"{self.url}{policy.id}/")
        providers_response = self.client.get(f"{self.url}providers/")
        patch_response = self.client.patch(f"{self.url}{policy.id}/", {"enabled": False}, format="json")
        delete_response = self.client.delete(f"{self.url}{policy.id}/")

        assert list_response.status_code == status.HTTP_403_FORBIDDEN
        assert retrieve_response.status_code == status.HTTP_403_FORBIDDEN
        assert providers_response.status_code == status.HTTP_403_FORBIDDEN
        assert patch_response.status_code == status.HTTP_403_FORBIDDEN
        assert delete_response.status_code == status.HTTP_403_FORBIDDEN
        policy.refresh_from_db()
        assert policy.enabled is True

    @parameterized.expand([("personal_api_key",), ("oauth_token",)])
    def test_tokens_can_read_but_never_write_even_for_an_owner(self, kind: str) -> None:
        self._set_level(OrganizationMembership.Level.OWNER)
        policy = self._create_policy()
        self._use_token(kind)

        list_response = self.client.get(self.url)
        create_response = self.client.post(self.url, _payload(conditions={"ref": "refs/heads/other"}), format="json")
        patch_response = self.client.patch(f"{self.url}{policy.id}/", {"enabled": False}, format="json")
        delete_response = self.client.delete(f"{self.url}{policy.id}/")

        assert list_response.status_code == status.HTTP_200_OK, list_response.json()
        assert create_response.status_code == status.HTTP_403_FORBIDDEN
        assert patch_response.status_code == status.HTTP_403_FORBIDDEN
        assert delete_response.status_code == status.HTTP_403_FORBIDDEN
        assert WorkloadTrustPolicy.objects.for_team(self.team.id).count() == 1

    @parameterized.expand(
        [
            ("unsupported_issuer", {"issuer": "https://token.actions.example.org"}, "issuer"),
            ("wildcard_subject_name", {"subject_name": "acme/*"}, "subject_name"),
            ("empty_subject", {"subject": ""}, "subject"),
            ("no_conditions", {"conditions": {}}, "conditions"),
            ("only_empty_conditions", {"conditions": {"ref": "", "environment": ""}}, "conditions"),
            ("conditions_not_an_object", {"conditions": ["ref"]}, "conditions"),
            ("condition_claim_the_provider_does_not_allow", {"conditions": {"sha": "abc123"}}, "conditions"),
            ("non_string_condition_value", {"conditions": {"ref": 1}}, "conditions"),
            ("null_condition_value", {"conditions": {"ref": None}}, "conditions"),
            ("wildcard_condition_value", {"conditions": {"ref": "refs/heads/*"}}, "conditions"),
            ("padded_condition_value", {"conditions": {"ref": " refs/heads/main"}}, "conditions"),
            ("null_character_in_condition_value", {"conditions": {"ref": "refs/heads/main\x00"}}, "conditions"),
            ("overlong_condition_value", {"conditions": {"ref": "r" * 201}}, "conditions"),
            ("no_scopes", {"scopes": []}, "scopes"),
            ("unknown_scope", {"scopes": ["not_a_thing:read"]}, "scopes"),
            ("privileged_scope", {"scopes": ["llm_gateway:read"]}, "scopes"),
            ("credential_scope", {"scopes": ["project:write"]}, "scopes"),
            ("own_policy_scope", {"scopes": ["workload_trust_policy:read"]}, "scopes"),
            ("agent_run_scope", {"scopes": ["task:write"]}, "scopes"),
            ("training_run_scope", {"scopes": ["autoresearch:write"]}, "scopes"),
            ("workflow_task_scope", {"scopes": ["hog_flow:write"]}, "scopes"),
            ("owner_account_scope", {"scopes": ["user:write"]}, "scopes"),
            ("app_token_scope", {"scopes": ["streamlit_app:read"]}, "scopes"),
            ("webhook_feed_scope", {"scopes": ["webhook:write"]}, "scopes"),
            ("batch_export_feed_scope", {"scopes": ["batch_export:write"]}, "scopes"),
            ("subscription_feed_scope", {"scopes": ["subscription:write"]}, "scopes"),
            ("sharing_link_scope", {"scopes": ["sharing_configuration:write"]}, "scopes"),
            ("sharing_link_read_scope", {"scopes": ["sharing_configuration:read"]}, "scopes"),
            ("owner_ai_chat_scope", {"scopes": ["conversation:read"]}, "scopes"),
            ("owner_task_scope", {"scopes": ["task:read"]}, "scopes"),
        ]
    )
    def test_rejects_invalid_policies(self, _name: str, overrides: dict[str, Any], field: str) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)

        response = self.client.post(self.url, _payload(**overrides), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == field
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("missing_required_claim", {"ref": "refs/heads/main"}, status.HTTP_400_BAD_REQUEST),
            ("required_claim_set", {"ref": "refs/heads/main", "environment": "production"}, status.HTTP_201_CREATED),
            ("only_account_claims", {"environment": "production", "owner_id": "42"}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_a_provider_can_require_condition_claims(
        self, _name: str, conditions: dict[str, str], expected_status: int
    ) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        provider = dataclasses.replace(
            FAKE_WORKLOAD_PROVIDER,
            condition_claims=(*FAKE_WORKLOAD_PROVIDER.condition_claims, WorkloadClaim(name="owner_id", label="Owner")),
            required_condition_claims=("environment",),
            account_condition_claims=("owner_id",),
        )

        with patch("posthog.workload_identity.providers.SUPPORTED_WORKLOAD_PROVIDERS", (provider,)):
            response = self.client.post(self.url, _payload(conditions=conditions), format="json")

        assert response.status_code == expected_status, response.json()

    def test_impersonated_sessions_can_read_but_not_change_policies(self) -> None:
        self._set_level(OrganizationMembership.Level.OWNER)
        policy = self._create_policy()

        with patch("posthog.workload_identity.trust_policy.is_impersonated", return_value=True):
            list_response = self.client.get(self.url)
            create_response = self.client.post(
                self.url, _payload(conditions={"ref": "refs/heads/other"}), format="json"
            )
            patch_response = self.client.patch(f"{self.url}{policy.id}/", {"enabled": False}, format="json")
            delete_response = self.client.delete(f"{self.url}{policy.id}/")

        assert list_response.status_code == status.HTTP_200_OK
        assert create_response.status_code == status.HTTP_403_FORBIDDEN
        assert patch_response.status_code == status.HTTP_403_FORBIDDEN
        assert delete_response.status_code == status.HTTP_403_FORBIDDEN
        assert WorkloadTrustPolicy.objects.for_team(self.team.id).count() == 1

    def test_an_update_that_leaves_a_claim_without_its_companion_is_refused(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        policy = self._create_policy(conditions={"ref": "refs/heads/main", "environment": "production"})
        provider = dataclasses.replace(FAKE_WORKLOAD_PROVIDER, condition_companions=REF_NEEDS_ENVIRONMENT)

        with patch("posthog.workload_identity.providers.SUPPORTED_WORKLOAD_PROVIDERS", (provider,)):
            response = self.client.patch(
                f"{self.url}{policy.id}/", {"conditions": {"ref": "refs/heads/main"}}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        policy.refresh_from_db()
        assert policy.conditions == {"ref": "refs/heads/main", "environment": "production"}

    @parameterized.expand(
        [
            ("condition_change", {"conditions": {"ref": "refs/heads/release"}}, status.HTTP_400_BAD_REQUEST),
            ("disable", {"enabled": False}, status.HTTP_200_OK),
        ]
    )
    def test_a_policy_whose_provider_does_not_own_its_issuer_can_only_be_disabled_or_renamed(
        self, _name: str, change: dict[str, Any], expected_status: int
    ) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        policy = self._create_policy(provider="retired_ci")

        response = self.client.patch(f"{self.url}{policy.id}/", change, format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["detail"] == PROVIDER_MISMATCH_MESSAGE
        policy.refresh_from_db()
        assert policy.provider == "retired_ci"

    @parameterized.expand([("policy", WorkloadTrustPolicy), ("request", WorkloadTrustPolicyRequest)])
    def test_the_database_refuses_a_row_without_a_provider(
        self, _name: str, model: type[WorkloadTrustPolicy] | type[WorkloadTrustPolicyRequest]
    ) -> None:
        with self.assertRaises(IntegrityError), transaction.atomic():
            model.objects.for_team(self.team.id).create(team=self.team, **_payload())

    def test_rejects_a_second_policy_whose_conditions_differ_only_by_an_empty_value(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        self._create_policy()

        response = self.client.post(
            self.url,
            _payload(name="Duplicate", conditions={"environment": "", "ref": "refs/heads/main"}),
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == DUPLICATE_POLICY_MESSAGE

    @parameterized.expand(
        [
            (
                "key_order",
                {"ref": "refs/heads/main", "environment": "production"},
                {"environment": "production", "ref": "refs/heads/main"},
                False,
            ),
            ("empty_valued_key", {"ref": "refs/heads/main"}, {"ref": "refs/heads/main", "environment": ""}, False),
            ("different_value", {"ref": "refs/heads/main"}, {"ref": "refs/heads/release"}, True),
            (
                "extra_condition",
                {"ref": "refs/heads/main"},
                {"ref": "refs/heads/main", "environment": "production"},
                True,
            ),
        ]
    )
    def test_unique_constraint_compares_conditions_by_content(
        self, _name: str, stored: dict[str, str], second: dict[str, str], allowed: bool
    ) -> None:
        self._create_policy(conditions=stored)
        normalized = normalize_workload_conditions(second, FAKE_WORKLOAD_PROVIDER)

        if allowed:
            self._create_policy(name="Second", conditions=normalized)
        else:
            with self.assertRaises(IntegrityError), transaction.atomic():
                self._create_policy(name="Second", conditions=normalized)

        assert "" not in normalized.values()
        assert WorkloadTrustPolicy.objects.for_team(self.team.id).count() == (2 if allowed else 1)

    def test_policies_of_other_projects_are_not_listed(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        self._create_policy(team=other_team)
        self._set_level(OrganizationMembership.Level.ADMIN)

        response = self.client.get(self.url)

        assert response.json()["results"] == []

    @patch("posthog.workload_identity.trust_policy.send_workload_trust_policy_changed")
    def test_every_change_is_logged_and_emailed_to_admins(self, mock_send: MagicMock) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)

        with self.captureOnCommitCallbacks(execute=True):
            policy_id = self.client.post(self.url, _payload(), format="json").json()["id"]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(f"{self.url}{policy_id}/", {"scopes": ["annotation:write"]}, format="json")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.delete(f"{self.url}{policy_id}/")

        activities = list(
            ActivityLog.objects.filter(scope="WorkloadTrustPolicy", item_id=policy_id)
            .order_by("created_at")
            .values_list("activity", flat=True)
        )
        assert activities == ["created", "updated", "deleted"]
        assert [call.args[3] for call in mock_send.delay.call_args_list] == ["created", "updated", "deleted"]
        assert {call.args[4] for call in mock_send.delay.call_args_list} == {self.user.id}


class TestSendWorkloadTrustPolicyChangedEmail(APIBaseTest):
    @patch("posthog.tasks.email.EmailMessage")
    def test_emails_every_active_admin_and_owner(self, MockEmailMessage: MagicMock) -> None:
        self.enterContext(override_settings(EMAIL_HOST="fake_host", EMAIL_ENABLED=True))
        sent = mock_email_messages(MockEmailMessage)
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        admin = User.objects.create_and_join(self.organization, "admin@example.com", None)
        OrganizationMembership.objects.filter(user=admin).update(level=OrganizationMembership.Level.ADMIN)
        User.objects.create_and_join(self.organization, "member@example.com", None)
        inactive_admin = User.objects.create_and_join(self.organization, "inactive@example.com", None)
        OrganizationMembership.objects.filter(user=inactive_admin).update(level=OrganizationMembership.Level.ADMIN)
        inactive_admin.is_active = False
        inactive_admin.save()
        other_org = Organization.objects.create(name="Other")
        User.objects.create_and_join(other_org, "outsider@example.com", None, level=OrganizationMembership.Level.OWNER)

        send_workload_trust_policy_changed(self.team.id, "policy-id", "Production deploys", "created", self.user.id)

        assert len(sent) == 1
        assert sorted(recipient["raw_email"] for recipient in sent[0].to) == sorted(
            [self.user.email, "admin@example.com"]
        )
        assert "Production deploys" in sent[0].html_body
        assert sent[0].use_http is True
        assert sent[0].template_name in WORKFLOWS_TEMPLATE_ID_MAP


@with_fake_workload_provider()
class TestWorkloadTrustPolicyRequestAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.url = f"/api/projects/{self.team.id}/workload_trust_policy_requests/"

    def _set_level(self, level: OrganizationMembership.Level) -> None:
        self.organization_membership.level = level
        self.organization_membership.save()

    def _create_request(self, **overrides: Any) -> WorkloadTrustPolicyRequest:
        return WorkloadTrustPolicyRequest.objects.for_team(self.team.id).create(
            team=self.team,
            requested_by=self.user,
            **{**_payload(), "provider": FAKE_WORKLOAD_PROVIDER.key, **overrides},
        )

    @parameterized.expand(
        [
            ("unverified_app", False, False, False),
            ("verified_app", True, False, True),
            ("first_party_app", False, True, True),
        ]
    )
    def test_member_asks_for_a_policy_with_an_oauth_token(
        self, _name: str, is_verified: bool, is_first_party: bool, expected_verified: bool
    ) -> None:
        owner = User.objects.create_and_join(
            self.organization, "owner@example.com", None, first_name="Olive", level=OrganizationMembership.Level.OWNER
        )
        owner.last_name = "Owner"
        owner.save()
        use_token(self, "oauth_token", "workload_trust_policy_request:write")
        OAuthApplication.objects.filter(name="Test app").update(is_verified=is_verified, is_first_party=is_first_party)

        response = self.client.post(self.url, _payload(), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert body["status"] == "pending"
        assert (body["provider"], body["provider_name"]) == (FAKE_WORKLOAD_PROVIDER.key, "Fake CI")
        assert body["can_approve"] is False
        assert body["approvers"] == ["Olive Owner"]
        assert body["requested_via"] == "Test app"
        assert body["requested_via_verified"] is expected_verified
        assert body["approval_url"].endswith(f"/project/{self.team.id}/workload-trust-policy-requests/{body['id']}")
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

        OAuthApplication.objects.filter(name="Test app").update(
            name="Renamed app", is_verified=False, is_first_party=False
        )
        shown = self.client.get(f"{self.url}{body['id']}/").json()

        assert (shown["requested_via"], shown["requested_via_verified"]) == ("Renamed app", False)

    @parameterized.expand([("visible", None, ["Olive Owner"]), ("hidden_member_list", set(), [])])
    def test_member_sees_only_the_approvers_the_members_list_shows_them(
        self, _name: str, visible_membership_ids: set[str] | None, expected_approvers: list[str]
    ) -> None:
        owner = User.objects.create_and_join(
            self.organization, "owner@example.com", None, first_name="Olive", level=OrganizationMembership.Level.OWNER
        )
        owner.last_name = "Owner"
        owner.save()
        policy_request = self._create_request()

        with patch(
            "posthog.workload_identity.trust_policy.restricted_visible_membership_ids",
            return_value=visible_membership_ids,
        ):
            body = self.client.get(f"{self.url}{policy_request.id}/").json()

        assert body["approvers"] == expected_approvers

    def test_admin_sees_they_can_approve_and_the_risky_scopes(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        policy_request = self._create_request(scopes=["organization_member:write", "annotation:write"])

        body = self.client.get(f"{self.url}{policy_request.id}/").json()

        assert body["can_approve"] is True
        assert body["approvers"] == []
        assert list(body["risky_scopes"]) == ["organization_member:write"]

    def test_a_token_minted_while_impersonating_cannot_ask_for_a_policy(self) -> None:
        staff = User.objects.create_user(email="staff@example.com", password=None, first_name="Staff", is_staff=True)
        use_token(self, "oauth_token", "workload_trust_policy_request:write")
        OAuthAccessToken.objects.filter(user=self.user).update(impersonated_by=staff)

        response = self.client.post(self.url, _payload(), format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not WorkloadTrustPolicyRequest.objects.for_team(self.team.id).exists()

    def test_creating_a_request_needs_the_request_scope(self) -> None:
        use_token(self, "oauth_token", "workload_trust_policy:read")

        response = self.client.post(self.url, _payload(), format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_requests_cannot_be_edited(self) -> None:
        policy_request = self._create_request()

        response = self.client.patch(f"{self.url}{policy_request.id}/", {"scopes": ["insight:write"]}, format="json")

        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    @parameterized.expand(
        [
            ("member_session", OrganizationMembership.Level.MEMBER, None),
            ("owner_personal_api_key", OrganizationMembership.Level.OWNER, "personal_api_key"),
            ("owner_oauth_token", OrganizationMembership.Level.OWNER, "oauth_token"),
        ]
    )
    def test_only_an_admin_browser_session_can_approve(
        self, _name: str, level: OrganizationMembership.Level, token_kind: str | None
    ) -> None:
        self._set_level(level)
        policy_request = self._create_request()
        if token_kind:
            use_token(self, token_kind, "workload_trust_policy_request:write")

        response = self.client.post(f"{self.url}{policy_request.id}/approve/")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        policy_request.refresh_from_db()
        assert policy_request.status == WorkloadTrustPolicyRequest.Status.PENDING
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @parameterized.expand([("approve",), ("reject",)])
    def test_impersonated_sessions_cannot_resolve_requests(self, resolution: str) -> None:
        self._set_level(OrganizationMembership.Level.OWNER)
        policy_request = self._create_request()

        with patch("posthog.workload_identity.trust_policy.is_impersonated", return_value=True):
            read_response = self.client.get(f"{self.url}{policy_request.id}/")
            response = self.client.post(f"{self.url}{policy_request.id}/{resolution}/")

        assert read_response.status_code == status.HTTP_200_OK
        assert response.status_code == status.HTTP_403_FORBIDDEN
        policy_request.refresh_from_db()
        assert policy_request.status == WorkloadTrustPolicyRequest.Status.PENDING

    def test_a_request_without_a_companion_is_refused_and_an_old_one_cannot_be_approved(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        provider = dataclasses.replace(FAKE_WORKLOAD_PROVIDER, condition_companions=REF_NEEDS_ENVIRONMENT)
        filed_before_the_rule = self._create_request(conditions={"ref": "refs/heads/main"})

        with patch("posthog.workload_identity.providers.SUPPORTED_WORKLOAD_PROVIDERS", (provider,)):
            created = self.client.post(self.url, _payload(conditions={"ref": "refs/heads/main"}), format="json")
            approved = self.client.post(f"{self.url}{filed_before_the_rule.id}/approve/")

        assert created.status_code == status.HTTP_400_BAD_REQUEST, created.json()
        assert approved.status_code == status.HTTP_400_BAD_REQUEST, approved.json()
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @patch("posthog.workload_identity.trust_policy.send_workload_trust_policy_changed")
    def test_admin_approves_their_own_request_which_creates_the_policy(self, mock_send: MagicMock) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        created = self.client.post(
            self.url, _payload(conditions={"environment": "", "ref": "refs/heads/main"}), format="json"
        )
        policy_request = WorkloadTrustPolicyRequest.objects.for_team(self.team.id).get(pk=created.json()["id"])

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{self.url}{policy_request.id}/approve/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        policy = WorkloadTrustPolicy.objects.for_team(self.team.id).get()
        assert response.json()["status"] == "approved"
        assert response.json()["policy_id"] == str(policy.id)
        assert policy_request.conditions == {"ref": "refs/heads/main"}
        assert (policy.provider, policy.subject, policy.conditions, sorted(policy.scopes), policy.created_by_id) == (
            FAKE_WORKLOAD_PROVIDER.key,
            "1234",
            {"ref": "refs/heads/main"},
            ["annotation:write", "error_tracking:write"],
            self.user.id,
        )
        assert [call.args[3] for call in mock_send.delay.call_args_list] == ["created"]
        assert list(
            ActivityLog.objects.filter(scope="WorkloadTrustPolicyRequest", item_id=str(policy_request.id))
            .order_by("created_at")
            .values_list("activity", flat=True)
        ) == ["created", "approved"]

    def test_a_request_whose_provider_does_not_own_its_issuer_cannot_be_approved(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        policy_request = self._create_request(provider="retired_ci")

        response = self.client.post(f"{self.url}{policy_request.id}/approve/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == PROVIDER_MISMATCH_MESSAGE
        policy_request.refresh_from_db()
        assert policy_request.status == WorkloadTrustPolicyRequest.Status.PENDING
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("request_read_scope", "workload_trust_policy_request:read", status.HTTP_200_OK),
            ("policy_read_scope", "workload_trust_policy:read", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_a_member_reads_the_providers_with_the_request_scope(
        self, _name: str, oauth_scope: str, expected_status: int
    ) -> None:
        use_token(self, "oauth_token", oauth_scope)

        response = self.client.get(f"{self.url}providers/")

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_200_OK:
            assert response.json() == workload_providers_data(self.team.project_id)
            assert [provider["key"] for provider in response.json()["supported"]] == [FAKE_WORKLOAD_PROVIDER.key]

    def test_admin_rejects_a_request(self) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        policy_request = self._create_request()

        response = self.client.post(f"{self.url}{policy_request.id}/reject/")

        assert response.json()["status"] == "rejected"
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @parameterized.expand([("expired",), ("already_rejected",)])
    def test_a_request_that_is_not_pending_cannot_be_approved(self, case: str) -> None:
        self._set_level(OrganizationMembership.Level.ADMIN)
        if case == "expired":
            policy_request = self._create_request(expires_at=datetime(2020, 1, 1, tzinfo=UTC))
        else:
            policy_request = self._create_request()
            self.client.post(f"{self.url}{policy_request.id}/reject/")

        response = self.client.post(f"{self.url}{policy_request.id}/approve/")
        status_shown = self.client.get(f"{self.url}{policy_request.id}/").json()["status"]

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert status_shown == ("expired" if case == "expired" else "rejected")
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            ("found", "found", status.HTTP_200_OK, (), True),
            ("not_found", "not_found", status.HTTP_404_NOT_FOUND, (), True),
            ("provider_unavailable", "unavailable", status.HTTP_503_SERVICE_UNAVAILABLE, (), True),
            ("provider_without_lookup", None, status.HTTP_404_NOT_FOUND, (), False),
            ("lookup_conditions_met", "found", status.HTTP_200_OK, ("environment=production",), True),
            (
                "lookup_conditions_joined",
                "found",
                status.HTTP_200_OK,
                ("ref=refs/heads/main,environment=production",),
                True,
            ),
            ("lookup_conditions_unmet", "found", status.HTTP_404_NOT_FOUND, ("environment=staging",), False),
            ("lookup_conditions_missing", "found", status.HTTP_404_NOT_FOUND, None, False),
        ]
    )
    def test_member_looks_up_a_workload_subject_by_name(
        self,
        _name: str,
        outcome: str | None,
        expected_status: int,
        conditions: tuple[str, ...] | None,
        looked_up: bool,
    ) -> None:
        calls: list[tuple[int, str]] = []

        def resolve(team_id: int, name: str) -> ResolvedWorkloadSubject:
            calls.append((team_id, name))
            if outcome == "not_found":
                raise WorkloadSubjectNotFound("No repository acme/web that PostHog can see.")
            if outcome == "unavailable":
                raise WorkloadSubjectLookupUnavailable("Fake CI didn't answer.")
            return ResolvedWorkloadSubject(subject="1234", subject_name="Acme/Web", found_via="Fake CI")

        resolver: Callable[[int, str], ResolvedWorkloadSubject] | None = resolve if outcome else None
        provider = dataclasses.replace(
            FAKE_WORKLOAD_PROVIDER,
            resolve_subject=resolver,
            subject_lookup_conditions=(("environment", "production"),) if conditions != () else (),
        )
        use_token(self, "oauth_token", "workload_trust_policy_request:write")

        with patch("posthog.workload_identity.providers.SUPPORTED_WORKLOAD_PROVIDERS", (provider,)):
            response = self.client.get(
                f"{self.url}resolve_subject/",
                {"issuer": FAKE_WORKLOAD_ISSUER, "subject_name": "acme/web", "condition": list(conditions or ())},
            )

        assert response.status_code == expected_status, response.json()
        assert calls == ([(self.team.id, "acme/web")] if looked_up else [])
        if expected_status == status.HTTP_200_OK:
            assert response.json() == {"subject": "1234", "subject_name": "Acme/Web", "found_via": "Fake CI"}

    def test_requests_are_rate_limited_per_user_and_project(self) -> None:
        for _ in range(10):
            assert self.client.post(self.url, _payload(), format="json").status_code == status.HTTP_201_CREATED

        throttled = self.client.post(self.url, _payload(), format="json")
        other_member = User.objects.create_and_join(self.organization, "other@example.com", None)
        self.client.force_login(other_member)
        other_member_response = self.client.post(self.url, _payload(), format="json")

        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert other_member_response.status_code == status.HTTP_201_CREATED


_CUSTOM_ISSUER = "https://idp.acme.example.com/workloads"


_SHORT_RSA_JWK = {
    **RSAAlgorithm.to_jwk(rsa.generate_private_key(public_exponent=65537, key_size=1024).public_key(), as_dict=True),
    "kid": "short",
}


def _custom_payload(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Billing sync",
        "provider": "custom_oidc",
        "issuer": _CUSTOM_ISSUER,
        "subject": "app:billing-sync",
        "conditions": {"https://acme.example.com/env": "production"},
        "scopes": ["annotation:write"],
        **overrides,
    }


@with_fake_workload_provider()
class TestCustomIssuerPolicyAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.url = f"/api/projects/{self.team.id}/workload_trust_policies/"
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        self.organization.available_product_features = [{"key": "custom_oidc_issuers", "name": "Custom OIDC issuers"}]
        self.organization.save()
        self.discovery_document: dict[str, Any] = {"issuer": _CUSTOM_ISSUER, "jwks_uri": f"{_CUSTOM_ISSUER}/keys"}
        self.keys_document: dict[str, Any] = {
            "keys": [{"kty": "EC", "crv": "P-256", "x": _EC_X, "y": _EC_Y, "kid": "k1"}]
        }
        self.flag_enabled = True
        patchers = [
            patch(
                "posthog.workload_identity.custom_issuer.fetch_json_document",
                side_effect=lambda *args, **kwargs: (self.discovery_document, None),
            ),
            patch(
                "posthog.api.oauth.client_assertion.fetch_json_document",
                side_effect=lambda *args, **kwargs: (self.keys_document, None),
            ),
            patch(
                "posthog.workload_identity.custom_issuer.posthog_feature_flag_enabled",
                side_effect=lambda *args, **kwargs: self.flag_enabled,
            ),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_activity_log_names_the_changed_fields_without_their_values(self) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        tenant_issuer = f"{_CUSTOM_ISSUER}/tenant-42"
        self.discovery_document["issuer"] = tenant_issuer
        change = {
            "issuer": tenant_issuer,
            "subject": "deploy-bot@acme.example.com",
            "conditions": {"https://acme.example.com/env": "staging", "email": "deploy-bot@acme.example.com"},
        }

        with self.captureOnCommitCallbacks(execute=True):
            self.client.patch(f"{self.url}{created['id']}/", change, format="json")

        update = ActivityLog.objects.get(scope="WorkloadTrustPolicy", item_id=created["id"], activity="updated")
        assert update.detail is not None
        logged = {entry["field"]: (entry["before"], entry["after"]) for entry in update.detail["changes"]}
        assert logged["conditions"] == (
            {"https://acme.example.com/env": "masked"},
            {"email": "changed", "https://acme.example.com/env": "changed"},
        )
        assert logged["issuer"] == logged["subject"] == logged["subject_name"] == ("masked", "masked")

    def test_admin_trusts_their_own_issuer_by_its_subject(self) -> None:
        response = self.client.post(self.url, _custom_payload(issuer=f"{_CUSTOM_ISSUER}/"), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        body = response.json()
        assert (body["provider"], body["issuer"]) == ("custom_oidc", _CUSTOM_ISSUER)
        assert body["subject_name"] == body["subject"] == "app:billing-sync"
        assert body["conditions"] == {"https://acme.example.com/env": "production"}

    @parameterized.expand(
        [
            ("plan_without_custom_issuers", {}, {"plan": []}, "provider"),
            ("rollout_flag_off", {}, {"flag": False}, "provider"),
            ("plain_http_issuer", {"issuer": "http://idp.acme.example.com"}, {}, "issuer"),
            ("ip_address_issuer", {"issuer": "https://203.0.113.7"}, {}, "issuer"),
            ("issuer_with_a_query", {"issuer": f"{_CUSTOM_ISSUER}?tenant=1"}, {}, "issuer"),
            (
                "issuer_with_an_empty_query",
                {"issuer": f"{_CUSTOM_ISSUER}?"},
                {"discovery_issuer": f"{_CUSTOM_ISSUER}?"},
                "issuer",
            ),
            (
                "issuer_with_an_empty_fragment",
                {"issuer": f"{_CUSTOM_ISSUER}#"},
                {"discovery_issuer": f"{_CUSTOM_ISSUER}#"},
                "issuer",
            ),
            (
                "registry_providers_issuer",
                {"issuer": FAKE_WORKLOAD_ISSUER},
                {"discovery_issuer": FAKE_WORKLOAD_ISSUER},
                "issuer",
            ),
            ("discovery_names_another_issuer", {}, {"discovery_issuer": "https://idp.other.example.com"}, "issuer"),
            ("condition_on_a_verified_claim", {"conditions": {"aud": "https://posthog.test"}}, {}, "conditions"),
            ("claim_name_with_a_space", {"conditions": {"env name": "production"}}, {}, "conditions"),
            ("claim_named_proto", {"conditions": {"__proto__": "production"}}, {}, "conditions"),
            (
                "issuer_on_a_tunnel_host",
                {"issuer": "https://acme-idp.ngrok-free.app"},
                {"discovery_issuer": "https://acme-idp.ngrok-free.app"},
                "issuer",
            ),
            (
                "github_path_subject_without_a_repository_id",
                {"subject": "repo:acme/deploy:ref:refs/heads/main"},
                {},
                "conditions",
            ),
            (
                "github_path_after_another_claim_without_a_repository_id",
                {"subject": "repository_owner_id:42:repo:acme/deploy:ref:refs/heads/main"},
                {},
                "conditions",
            ),
            ("no_conditions", {"conditions": {}}, {}, "conditions"),
            (
                "gitlab_path_subject_without_a_project_id",
                {"subject": "project_path:acme/deploy:ref_type:branch:ref:main"},
                {},
                "conditions",
            ),
            (
                "gitlab_path_subject_without_the_job_project",
                {
                    "subject": "project_path:acme/deploy:ref_type:branch:ref:main",
                    "conditions": {"project_id": "42"},
                },
                {},
                "conditions",
            ),
            (
                "gitlab_path_subject_with_another_job_project",
                {
                    "subject": "project_path:acme/deploy:ref_type:branch:ref:main",
                    "conditions": {"project_id": "42", "job_project_id": "43"},
                },
                {},
                "conditions",
            ),
            (
                "github_path_subject_with_no_run_condition",
                {"subject": "repo:acme/deploy", "conditions": {"repository_id": "7"}},
                {},
                "conditions",
            ),
            (
                "github_path_subject_with_a_branch_but_no_event_or_environment",
                {
                    "subject": "repo:acme/deploy:ref:refs/heads/main",
                    "conditions": {"repository_id": "7", "ref": "refs/heads/main"},
                },
                {},
                "conditions",
            ),
            (
                "github_subject_with_a_value_that_reads_like_a_claim_name",
                {
                    "subject": "repo:acme/deploy:workflow:event_name:ref:refs/heads/main",
                    "conditions": {"repository_id": "7"},
                },
                {},
                "conditions",
            ),
            (
                "gitlab_job_project_subject_without_the_source_project",
                {
                    "subject": "job_project_path:acme/deploy:ref_type:branch:ref:main",
                    "conditions": {"job_project_id": "42"},
                },
                {},
                "conditions",
            ),
            ("issuer_publishes_a_short_rsa_key", {}, {"keys": [_SHORT_RSA_JWK]}, "issuer"),
            (
                "issuer_publishes_only_an_encryption_key",
                {},
                {"keys": [{"kty": "EC", "crv": "P-256", "x": _EC_X, "y": _EC_Y, "kid": "k1", "use": "enc"}]},
                "issuer",
            ),
            ("issuer_publishes_no_keys", {}, {"keys": []}, "issuer"),
        ]
    )
    def test_refuses_a_custom_issuer_policy(
        self, _name: str, overrides: dict[str, Any], setup: dict[str, Any], field: str
    ) -> None:
        if "plan" in setup:
            self.organization.available_product_features = setup["plan"]
            self.organization.save()
        self.flag_enabled = setup.get("flag", True)
        if "discovery_issuer" in setup:
            self.discovery_document["issuer"] = setup["discovery_issuer"]
        if "keys" in setup:
            self.keys_document = {"keys": setup["keys"]}

        response = self.client.post(self.url, _custom_payload(**overrides), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == field
        assert not WorkloadTrustPolicy.objects.for_team(self.team.id).exists()

    @parameterized.expand(
        [
            (
                "gitlab",
                "project_path:acme/deploy:ref_type:branch:ref:main",
                {"project_id": "42", "job_project_id": "42", "ref": "main", "ref_type": "branch"},
            ),
            (
                "github",
                "repo:acme/deploy:ref:refs/heads/main",
                {"repository_id": "7", "ref": "refs/heads/main", "event_name": "push"},
            ),
            (
                "gitlab_branch_pinned_by_the_subject",
                "project_path:acme/deploy:ref_type:branch:ref:main",
                {"project_id": "42", "job_project_id": "42"},
            ),
        ]
    )
    def test_accepts_a_path_subject_policy_that_pins_what_the_built_in_provider_pins(
        self, _name: str, subject: str, conditions: dict[str, str]
    ) -> None:
        response = self.client.post(self.url, _custom_payload(subject=subject, conditions=conditions), format="json")

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(
        [
            ("disable", {"enabled": False}, status.HTTP_200_OK),
            ("rename", {"name": "Old billing sync"}, status.HTTP_200_OK),
            (
                "rename_with_the_unchanged_fields_the_form_sends",
                {**_custom_payload(), "name": "Old billing sync"},
                status.HTTP_200_OK,
            ),
            (
                "condition_change",
                {"conditions": {"https://acme.example.com/env": "staging"}},
                status.HTTP_400_BAD_REQUEST,
            ),
            ("provider_change", {"provider": FAKE_WORKLOAD_PROVIDER.key}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_after_a_downgrade_a_custom_policy_can_only_be_disabled_or_renamed(
        self, _name: str, change: dict[str, Any], expected_status: int
    ) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        self.organization.available_product_features = []
        self.organization.save()

        response = self.client.patch(f"{self.url}{created['id']}/", change, format="json")

        assert response.status_code == expected_status, response.json()
        policy = WorkloadTrustPolicy.objects.for_team(self.team.id).get(pk=created["id"])
        assert (policy.provider, policy.conditions) == ("custom_oidc", {"https://acme.example.com/env": "production"})

    @parameterized.expand(
        [
            ("subject", {"subject": "app:invoices"}, "app:invoices"),
            ("subject_name_alone", {"subject_name": "app:invoices"}, "app:billing-sync"),
        ]
    )
    def test_the_subject_name_follows_the_subject(
        self, _name: str, change: dict[str, Any], expected_subject: str
    ) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()

        response = self.client.patch(f"{self.url}{created['id']}/", change, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (response.json()["subject"], response.json()["subject_name"]) == (expected_subject, expected_subject)

    def test_the_cache_holds_only_keys_a_save_accepts(self) -> None:
        self.client.post(self.url, _custom_payload(), format="json")
        signing_key = self.keys_document["keys"][0]
        encryption_key = {**signing_key, "kid": "enc", "use": "enc"}
        self.keys_document = {"keys": [signing_key, encryption_key, _SHORT_RSA_JWK]}

        refused = self.client.post(self.url, _custom_payload(subject="app:invoices"), format="json")

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert (_cached_issuer(_CUSTOM_ISSUER) or {}).get("jwks") == {"keys": [signing_key]}

    def test_a_host_that_doesnt_resolve_and_one_that_isnt_public_get_the_same_answer(self) -> None:
        answers = []
        for reason, public_reason in (
            (UNRESOLVED_HOST_REASON, "host name does not resolve"),
            ("Disallowed target IP: 10.0.0.1", "host is not a public internet address"),
        ):
            refusal = JSONDocumentRejectedError(f"The issuer's discovery document {public_reason}")
            refusal.__cause__ = SSRFBlockedError(reason)
            with patch("posthog.workload_identity.custom_issuer.fetch_json_document", side_effect=refusal):
                answers.append(self.client.post(self.url, _custom_payload(), format="json").json())

        assert answers[0] == answers[1]
        assert answers[0]["attr"] == "issuer"

    @parameterized.expand(
        [
            ("issuer_refuses_its_own_discovery_document", {"issuer": "https://idp.other.example.com"}, None, False),
            ("issuers_key_url_unreachable", {}, None, True),
            ("issuers_key_url_has_a_server_error", {}, 503, True),
            ("issuers_key_url_not_found", {}, 404, False),
            ("issuers_key_url_redirects", {}, 302, False),
            ("issuer_moved_its_keys_to_an_unreachable_url", {"jwks_uri": f"{_CUSTOM_ISSUER}/new-keys"}, None, False),
        ]
    )
    def test_a_failed_save_keeps_the_cached_keys_only_when_a_retry_can_succeed(
        self, _name: str, change: dict[str, str], key_status: int | None, keeps_keys: bool
    ) -> None:
        self.client.post(self.url, _custom_payload(), format="json")
        cached = _cached_issuer(_CUSTOM_ISSUER)
        self.discovery_document.update(change)

        with patch(
            "posthog.api.oauth.client_assertion.fetch_json_document",
            side_effect=JSONDocumentFetchError("The JWKS endpoint did not return HTTP 200", status_code=key_status),
        ):
            response = self.client.post(self.url, _custom_payload(subject="app:invoices"), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        expected = (cached or {})["jwks"] if keeps_keys else {"keys": []}
        assert (_cached_issuer(_CUSTOM_ISSUER) or {}).get("jwks") == expected

    @parameterized.expand(
        [
            (
                "organization_reads_in_flight",
                lambda organization_id: [
                    f"{_SAVE_READ_SLOT_PREFIX}{organization_id}:{slot}"
                    for slot in range(SAVE_READS_IN_FLIGHT_PER_ORGANIZATION)
                ],
                "Your organization is already checking other issuers. Wait a moment, then save again.",
            ),
        ]
    )
    def test_a_save_while_other_reads_run_asks_to_retry_until_they_end(
        self, _name: str, held_keys: Callable[[str], list[str]], message: str
    ) -> None:
        keys = held_keys(str(self.organization.id))
        for key in keys:
            cache.add(key, True)

        refused = self.client.post(self.url, _custom_payload(), format="json")
        cache.delete_many(keys)
        retried = self.client.post(self.url, _custom_payload(), format="json")

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert refused.json()["detail"] == message
        assert retried.status_code == status.HTTP_201_CREATED, retried.json()

    @parameterized.expand([("read_ends", 1, status.HTTP_201_CREATED), ("read_outlasts_its_deadlines", None, 400)])
    def test_a_save_waits_for_a_read_of_the_issuer_someone_else_started(
        self, _name: str, release_after_waits: int | None, expected_status: int
    ) -> None:
        lock = f"{_READ_LOCK_PREFIX}{_CUSTOM_ISSUER}"
        cache.add(lock, True)
        waits: list[float] = []

        def wait(seconds: float) -> None:
            waits.append(seconds)
            if len(waits) == release_after_waits:
                cache.delete(lock)

        with patch("posthog.workload_identity.custom_issuer.time.sleep", side_effect=wait):
            response = self.client.post(self.url, _custom_payload(), format="json")

        assert response.status_code == expected_status, response.json()
        assert "reading this issuer" not in str(response.json())

    @patch("posthog.workload_identity.custom_issuer.SAVE_READS_PER_MINUTE", 1)
    def test_saves_refused_for_a_busy_organization_leave_the_shared_budget_alone(self) -> None:
        slots = [
            f"{_SAVE_READ_SLOT_PREFIX}{self.organization.id}:{slot}"
            for slot in range(SAVE_READS_IN_FLIGHT_PER_ORGANIZATION)
        ]
        for slot in slots:
            cache.add(slot, True)

        refused = [self.client.post(self.url, _custom_payload(), format="json") for _ in range(3)]
        cache.delete_many(slots)
        saved = self.client.post(self.url, _custom_payload(), format="json")

        assert [response.status_code for response in refused] == [status.HTTP_400_BAD_REQUEST] * 3
        assert saved.status_code == status.HTTP_201_CREATED, saved.json()

    @patch("posthog.workload_identity.custom_issuer.SAVE_READS_PER_ORGANIZATION_PER_MINUTE", 1)
    def test_saves_that_read_issuers_are_limited_per_organization_failed_ones_included(self) -> None:
        self.discovery_document["issuer"] = "https://idp.other.example.com"
        failed = self.client.post(self.url, _custom_payload(), format="json")
        self.discovery_document["issuer"] = _CUSTOM_ISSUER

        refused = self.client.post(self.url, _custom_payload(), format="json")

        assert failed.status_code == status.HTTP_400_BAD_REQUEST, failed.json()
        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert refused.json()["detail"] == (
            "Your organization checked too many issuers in the last minute. Wait a minute, then save again."
        )

    def test_enabling_without_the_plan_makes_no_request_to_the_issuer(self) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        self.client.patch(f"{self.url}{created['id']}/", {"enabled": False}, format="json")
        self.organization.available_product_features = []
        self.organization.save()

        with patch("posthog.workload_identity.custom_issuer.fetch_json_document") as discovery:
            response = self.client.patch(f"{self.url}{created['id']}/", {"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        discovery.assert_not_called()

    @parameterized.expand(
        [
            ("removing_a_scope", ["annotation:write"], status.HTTP_200_OK),
            ("adding_a_scope", ["annotation:write", "dashboard:read", "insight:read"], status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_while_the_issuer_is_down_scopes_can_be_removed_but_not_added(
        self, _name: str, scopes: list[str], expected_status: int
    ) -> None:
        created = self.client.post(
            self.url, _custom_payload(scopes=["annotation:write", "dashboard:read"]), format="json"
        ).json()

        with patch(
            "posthog.workload_identity.custom_issuer.fetch_json_document",
            side_effect=JSONDocumentFetchError("The issuer did not answer"),
        ):
            response = self.client.patch(f"{self.url}{created['id']}/", {"scopes": scopes}, format="json")

        assert response.status_code == expected_status, response.json()

    def test_enabling_reads_the_issuer_when_the_rollout_reaches_the_author_but_not_the_editor(self) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        self.client.patch(f"{self.url}{created['id']}/", {"enabled": False}, format="json")
        author = str(self.user.distinct_id)
        editor = User.objects.create_and_join(self.organization, "editor@example.com", None)
        OrganizationMembership.objects.filter(user=editor).update(level=OrganizationMembership.Level.ADMIN)
        self.client.force_login(editor)

        with (
            patch(
                "posthog.workload_identity.custom_issuer.posthog_feature_flag_enabled",
                side_effect=lambda _flag, distinct_id, **kwargs: distinct_id == author,
            ),
            patch(
                "posthog.workload_identity.custom_issuer.fetch_json_document",
                side_effect=lambda *args, **kwargs: (self.discovery_document, None),
            ) as discovery,
        ):
            response = self.client.patch(f"{self.url}{created['id']}/", {"enabled": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        discovery.assert_called_once()

    @parameterized.expand([("no_enabled_policy_trusts_it",), ("its_host_became_a_throwaway_host",)])
    def test_a_queued_refresh_skips_an_issuer_that_no_longer_qualifies(self, case: str) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        if case == "no_enabled_policy_trusts_it":
            self.client.patch(f"{self.url}{created['id']}/", {"enabled": False}, format="json")

        with (
            patch("posthog.api.oauth.cimd.is_throwaway_host", return_value=case == "its_host_became_a_throwaway_host"),
            patch("posthog.workload_identity.custom_issuer.fetch_json_document") as discovery,
        ):
            refresh_workload_custom_issuer(_CUSTOM_ISSUER)

        discovery.assert_not_called()

    def test_a_refusal_names_the_key_url_without_its_query_string(self) -> None:
        self.discovery_document["jwks_uri"] = f"{_CUSTOM_ISSUER}/keys?signature=not-a-real-signature"
        self.keys_document = {"keys": []}

        response = self.client.post(self.url, _custom_payload(), format="json")

        assert response.json()["detail"].startswith(
            f"The issuer publishes no signing keys at {_CUSTOM_ISSUER}/keys."
        ), response.json()

    def test_a_save_refuses_to_undo_a_disable_that_landed_while_it_read_the_issuer(self) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        policies = WorkloadTrustPolicy.objects.for_team(self.team.id).filter(pk=created["id"])

        with patch(
            "posthog.workload_identity.trust_policy.check_custom_issuer",
            side_effect=lambda *args, **kwargs: policies.update(enabled=False),
        ):
            response = self.client.patch(f"{self.url}{created['id']}/", {"subject": "app:invoices"}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"].startswith("Someone else changed this policy"), response.json()
        assert (policies.get().enabled, policies.get().subject) == (False, "app:billing-sync")

    @patch("posthog.workload_identity.custom_issuer.MAX_ISSUERS_PER_ORGANIZATION", 1)
    def test_the_issuer_limit_is_checked_again_when_the_policy_is_written(self) -> None:
        self.client.post(self.url, _custom_payload(), format="json")
        other_issuer = "https://idp.other.example.com"
        self.discovery_document.update(issuer=other_issuer, jwks_uri=f"{other_issuer}/keys")

        # As if a concurrent save wrote the first policy after this one's read passed the limit.
        with patch("posthog.workload_identity.trust_policy.check_custom_issuer"):
            refused = self.client.post(self.url, _custom_payload(issuer=other_issuer), format="json")

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert refused.json()["detail"].startswith("Your organization already trusts 1 issuers"), refused.json()

    @patch("posthog.workload_identity.trust_policy.MAX_CUSTOM_POLICIES_PER_SUBJECT", 1)
    def test_a_subject_has_a_limited_number_of_enabled_policies_re_enabling_included(self) -> None:
        first = self.client.post(self.url, _custom_payload(), format="json").json()
        staging = _custom_payload(conditions={"https://acme.example.com/env": "staging"})

        refused = self.client.post(self.url, staging, format="json")
        self.client.patch(f"{self.url}{first['id']}/", {"enabled": False}, format="json")
        second = self.client.post(self.url, staging, format="json")
        re_enabled = self.client.patch(f"{self.url}{first['id']}/", {"enabled": True}, format="json")

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert refused.json()["attr"] == "subject"
        assert second.status_code == status.HTTP_201_CREATED, second.json()
        assert re_enabled.status_code == status.HTTP_400_BAD_REQUEST, re_enabled.json()
        assert re_enabled.json()["attr"] == "subject"

    def test_a_project_deleted_during_the_sweep_counts_as_not_live(self) -> None:
        deleted_project_id = Team.objects.create(organization=self.organization, name="Deleted").id
        Team.objects.filter(pk=deleted_project_id).delete()

        assert _PolicyOwnerLiveness()(deleted_project_id, self.user.id) is False

    def test_the_refresh_checks_the_rollout_once_per_author_however_many_policies_they_made(self) -> None:
        for number in range(5):
            WorkloadTrustPolicy.objects.for_team(self.team.id).create(
                team=self.team,
                name=f"Service {number}",
                provider="custom_oidc",
                issuer=_CUSTOM_ISSUER,
                subject=f"app:service-{number}",
                subject_name=f"app:service-{number}",
                conditions={"https://acme.example.com/env": "production"},
                scopes=["annotation:write"],
                created_by=self.user,
            )

        with patch(
            "posthog.workload_identity.custom_issuer.posthog_feature_flag_enabled", return_value=False
        ) as rollout:
            listed = trusted_custom_issuers()

        assert (listed, rollout.call_count) == ([], 1)

    @parameterized.expand(
        [
            ("plan_removed", {"plan": []}),
            ("rollout_off", {"flag": False}),
            ("organization_deactivated", {"active": False}),
        ]
    )
    def test_the_refresh_skips_issuers_of_organizations_that_lost_access(self, _name: str, change: dict) -> None:
        self.client.post(self.url, _custom_payload(), format="json")
        listed_before = trusted_custom_issuers()
        if "plan" in change:
            self.organization.available_product_features = change["plan"]
        self.organization.is_active = change.get("active", True)
        self.organization.save()
        self.flag_enabled = change.get("flag", True)

        assert (listed_before, trusted_custom_issuers()) == ([_CUSTOM_ISSUER], [])

    @patch("posthog.workload_identity.custom_issuer.MAX_ISSUERS_PER_ORGANIZATION", 1)
    def test_an_organization_trusts_a_limited_number_of_issuers(self) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        other_issuer = "https://idp.other.example.com"
        self.discovery_document.update(issuer=other_issuer, jwks_uri=f"{other_issuer}/keys")

        refused = self.client.post(self.url, _custom_payload(issuer=other_issuer), format="json")
        moved = self.client.patch(f"{self.url}{created['id']}/", {"issuer": other_issuer}, format="json")

        assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.json()
        assert refused.json()["detail"].startswith("Your organization already trusts 1 issuers"), refused.json()
        assert moved.status_code == status.HTTP_200_OK, moved.json()

    @parameterized.expand(
        [
            ("enable", {"enabled": True}),
            ("subject_change", {"subject": "app:invoices"}),
            ("condition_change", {"conditions": {"https://acme.example.com/env": "staging"}}),
            ("scope_change", {"scopes": ["annotation:read"]}),
        ]
    )
    def test_a_save_that_changes_what_a_policy_trusts_drops_keys_the_issuer_removed(
        self, _name: str, change: dict[str, Any]
    ) -> None:
        created = self.client.post(self.url, _custom_payload(), format="json").json()
        if change.get("enabled"):
            self.client.patch(f"{self.url}{created['id']}/", {"enabled": False}, format="json")
        rotated = {"keys": [{"kty": "EC", "crv": "P-256", "x": _EC_X, "y": _EC_Y, "kid": "k2"}]}

        with patch("posthog.api.oauth.client_assertion.fetch_json_document", return_value=(rotated, None)):
            response = self.client.patch(f"{self.url}{created['id']}/", change, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (_cached_issuer(_CUSTOM_ISSUER) or {}).get("jwks") == rotated

    def test_a_registry_policy_cannot_become_a_custom_issuer_policy(self) -> None:
        policy = WorkloadTrustPolicy.objects.for_team(self.team.id).create(
            team=self.team, provider=FAKE_WORKLOAD_PROVIDER.key, **_payload()
        )

        response = self.client.patch(
            f"{self.url}{policy.id}/", {"provider": "custom_oidc", "issuer": _CUSTOM_ISSUER}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "provider"

    def test_a_request_cannot_ask_for_a_custom_issuer(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/workload_trust_policy_requests/",
            {**_custom_payload(), "subject_name": "app:billing-sync"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "issuer"
