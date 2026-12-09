import json
import time
import dataclasses
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from oauth2_provider.utils import jwk_from_pem
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework import status

from posthog.auth import WorkloadAccessTokenAuthentication
from posthog.models import Organization, OrganizationMembership, Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.user_integration import UserIntegration
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.models.workload_trust_policy import (
    CLAIM_NAME_MAX_LENGTH,
    CONDITION_VALUE_MAX_LENGTH,
    WorkloadTrustPolicy,
    WorkloadTrustPolicyRequest,
)
from posthog.redis import TEST_clear_clients
from posthog.security.json_documents import JSONDocumentFetchError, JSONDocumentRejectedError
from posthog.security.pinned_requests import SSRFBlockedError
from posthog.security.url_validation import UNRESOLVED_HOST_REASON
from posthog.settings.utils import generate_rsa_private_key_pem
from posthog.tasks.tasks import refresh_workload_custom_issuers
from posthog.test.authentication_checks import covers_authentication
from posthog.token_bucket import Budget, TEST_reset_scripts
from posthog.workload_identity import token_exchange
from posthog.workload_identity.custom_issuer import _cached_issuer, _issuer_cache_key
from posthog.workload_identity.grant_types import TOKEN_EXCHANGE_GRANT_TYPE
from posthog.workload_identity.test.fixtures import (
    FAKE_WORKLOAD_ISSUER,
    FAKE_WORKLOAD_PROVIDER,
    with_fake_workload_provider,
)
from posthog.workload_identity.token_exchange import (
    WorkloadExchangeBurstThrottle,
    WorkloadExchangeError,
    exchange_workload_token,
)

from products.annotations.backend.facade.api import get_annotation
from products.dashboards.backend.models.dashboard_templates import DashboardTemplate

# RSA key generation is slow, so the keys are made once per module.
_PROVIDER_KEY_PEM = generate_rsa_private_key_pem()
_OTHER_KEY_PEM = generate_rsa_private_key_pem()
_POSTHOG_KEY_PEM = generate_rsa_private_key_pem()
_PROVIDER_KEY_ID = "ci-key-1"
_SITE_URL = "https://posthog.test"


def _jwks() -> dict[str, Any]:
    public_jwk = json.loads(jwk_from_pem(_PROVIDER_KEY_PEM).export_public())
    return {"keys": [{**public_jwk, "kid": _PROVIDER_KEY_ID, "alg": "RS256", "use": "sig"}]}


def _oidc_token(*, signing_key: str = _PROVIDER_KEY_PEM, **overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": FAKE_WORKLOAD_ISSUER,
        "aud": _SITE_URL,
        "iat": now,
        "exp": now + 300,
        "repository": "acme/web",
        "repository_id": "1234",
        "ref": "refs/heads/main",
        "environment": "production",
        "workflow": "deploy.yml",
        "run_id": "987",
        "sha": "abc123",
        **overrides,
    }
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": _PROVIDER_KEY_ID})


@with_fake_workload_provider()
@override_settings(SITE_URL=_SITE_URL, OIDC_RSA_PRIVATE_KEY=_POSTHOG_KEY_PEM)
class TestWorkloadTokenExchange(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        TEST_clear_clients()
        TEST_reset_scripts()
        jwks_patcher = patch("posthog.api.oauth.client_assertion.fetch_json_document", return_value=(_jwks(), None))
        jwks_patcher.start()
        self.addCleanup(jwks_patcher.stop)
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        self.policy = self._create_policy()

    @parameterized.expand(
        [
            ("not_a_jwt", lambda: "not-a-jwt"),
            ("registry_token_signed_by_another_key", lambda: _oidc_token(signing_key=_OTHER_KEY_PEM)),
        ]
    )
    def test_a_token_that_proves_nothing_is_refused_before_any_database_read(
        self, _name: str, subject_token: Callable[[], str]
    ) -> None:
        token = subject_token()

        with self.assertNumQueries(0), self.assertRaises(WorkloadExchangeError) as raised:
            exchange_workload_token(
                subject_token=token,
                subject_token_type="urn:ietf:params:oauth:token-type:jwt",
                resource=f"{_SITE_URL}/api/projects/{self.team.id}",
            )

        assert raised.exception.code == "workload_token_invalid"

    def _create_policy(self, team: Team | None = None, **overrides: Any) -> WorkloadTrustPolicy:
        target = team or self.team
        fields: dict[str, Any] = {
            "name": "Production deploys",
            "provider": FAKE_WORKLOAD_PROVIDER.key,
            "issuer": FAKE_WORKLOAD_ISSUER,
            "subject_name": "acme/web",
            "subject": "1234",
            "conditions": {"ref": "refs/heads/main"},
            "scopes": ["annotation:write"],
            **overrides,
        }
        return WorkloadTrustPolicy.objects.for_team(target.id).create(team=target, **fields)

    def _exchange(
        self,
        subject_token: str | None = None,
        *,
        remote_addr: str = "127.0.0.1",
        forwarded_for: str | None = None,
        **overrides: str,
    ) -> Any:
        self.client.logout()
        data = {
            "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
            "subject_token": subject_token or _oidc_token(),
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "resource": f"{_SITE_URL}/api/projects/{self.team.id}",
            **overrides,
        }
        headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else None
        return self.client.post("/oauth/token/", data, REMOTE_ADDR=remote_addr, headers=headers)

    def _access_token(self) -> str:
        response = self._exchange()
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()["access_token"]

    def _call(self, method: str, path: str, token: str, data: dict[str, Any] | None = None) -> Any:
        self.client.logout()
        return getattr(self.client, method)(path, data or {}, format="json", HTTP_AUTHORIZATION=f"Bearer {token}")

    @covers_authentication(WorkloadAccessTokenAuthentication)
    def test_token_acts_as_the_oldest_owner_with_the_policy_ceiling(self) -> None:
        newer_owner = User.objects.create_and_join(
            self.organization, "newer-owner@example.com", None, level=OrganizationMembership.Level.OWNER
        )

        response = self._exchange()
        body = response.json()
        created = self._call(
            "post",
            f"/api/projects/{self.team.id}/annotations/",
            body["access_token"],
            {"content": "Deployed", "date_marker": "2026-01-01T00:00:00Z", "scope": "project"},
        )

        assert response.status_code == status.HTTP_200_OK, body
        assert (response["Cache-Control"], response["Pragma"]) == ("no-store", "no-cache")
        assert body["token_type"] == "Bearer"
        assert body["issued_token_type"] == "urn:ietf:params:oauth:token-type:access_token"
        assert body["scope"] == "annotation:write"
        assert 0 < body["expires_in"] <= 600
        assert "refresh_token" not in body
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        annotation = get_annotation(
            team_id=self.team.id, organization_id=self.team.organization_id, annotation_id=created.json()["id"]
        )
        assert annotation.created_by_id == self.user.id != newer_owner.id
        entry = ActivityLog.objects.filter(scope="Annotation", item_id=str(annotation.id)).get()
        assert (entry.credential_type, entry.credential_id) == ("oidc_workload", str(self.policy.pk))
        assert entry.client == "workload:acme/web"
        assert entry.detail is not None
        assert entry.detail["trigger"] == {
            "job_type": "workload",
            "job_id": str(self.policy.pk),
            "payload": {
                "provider": "fake_ci",
                "provider_name": "Fake CI",
                "actor_label": "acme/web · deploy.yml run 987",
                "subject_name": "acme/web",
                "claims": {
                    "repository": "acme/web",
                    "workflow": "deploy.yml",
                    "run_id": "987",
                    "sha": "abc123",
                    "ref": "refs/heads/main",
                    "environment": "production",
                },
                "claim_labels": {
                    "repository": "Repository",
                    "workflow": "Workflow",
                    "run_id": "Run",
                    "sha": "Commit",
                    "ref": "Branch or tag",
                    "environment": "Environment",
                },
                "run_url": "https://ci.example.com/acme/web/runs/987",
                "policy_id": str(self.policy.pk),
                "policy_name": "Production deploys",
            },
        }

    @parameterized.expand(
        [
            ("unknown_issuer", {"iss": "https://token.ci.example.org"}, {}, "workload_issuer_not_allowed"),
            ("wrong_audience", {"aud": "https://other.example.com"}, {}, "workload_audience_mismatch"),
            ("expired", {"exp": int(time.time()) - 120, "iat": int(time.time()) - 600}, {}, "workload_token_invalid"),
            ("recreated_repository", {"repository_id": "5678"}, {}, "workload_no_matching_policy"),
            ("renamed_repository", {"repository": "acme/other"}, {}, "workload_no_matching_policy"),
            ("other_ref", {"ref": "refs/heads/feature"}, {}, "workload_no_matching_policy"),
            ("missing_condition_claim", {"ref": None}, {}, "workload_no_matching_policy"),
            ("empty_condition_claim", {"ref": ""}, {}, "workload_no_matching_policy"),
            ("condition_claim_not_a_string", {"ref": ["refs/heads/main"]}, {}, "workload_no_matching_policy"),
            ("condition_claim_with_a_nul_character", {"ref": "refs/heads/main\x00"}, {}, "workload_no_matching_policy"),
            ("empty_subject", {"repository_id": ""}, {}, "workload_token_invalid"),
            ("missing_subject_name", {"repository": None}, {}, "workload_token_invalid"),
            (
                "unknown_project",
                {},
                {"resource": f"{_SITE_URL}/api/projects/999999999"},
                "workload_no_matching_policy",
            ),
            ("bad_resource", {}, {"resource": "https://evil.example.com/api/projects/1"}, "workload_invalid_request"),
            (
                "unsupported_token_type",
                {},
                {"subject_token_type": "urn:ietf:params:oauth:token-type:refresh_token"},
                "workload_invalid_request",
            ),
        ]
    )
    def test_exchange_refuses(
        self, _name: str, claim_overrides: dict[str, Any], request_overrides: dict[str, str], error_code: str
    ) -> None:
        response = self._exchange(_oidc_token(**claim_overrides), **request_overrides)

        assert response.status_code >= 400
        assert response.json()["error_code"] == error_code, response.json()
        assert response.json()["error_uri"].endswith(f"#{error_code}")

    def test_exchange_asks_for_a_retry_when_the_provider_keys_cannot_be_fetched(self) -> None:
        cache.clear()
        with patch(
            "posthog.api.oauth.client_assertion.fetch_json_document",
            side_effect=JSONDocumentFetchError("connection timed out"),
        ):
            response = self._exchange()

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.json()
        assert response.json()["error"] == "temporarily_unavailable"
        assert response.json()["error_code"] == "workload_provider_unavailable"

    def test_exchange_is_rate_limited_per_policy_once_a_policy_matches(self) -> None:
        with patch("posthog.workload_identity.token_exchange.WORKLOAD_EXCHANGE_BUDGET", Budget(burst=1, per_hour=60)):
            unverified = self._exchange(_oidc_token(signing_key=_OTHER_KEY_PEM))
            untrusted_branch = self._exchange(_oidc_token(ref="refs/heads/feature"))
            first = self._exchange()
            second = self._exchange()

        assert unverified.json()["error_code"] == "workload_token_invalid"
        assert untrusted_branch.json()["error_code"] == "workload_no_matching_policy"
        assert first.status_code == status.HTTP_200_OK, first.json()
        assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert second.json()["error_code"] == "workload_rate_limited"
        assert second["Retry-After"] == str(second.json()["retry_after"])

    def test_exchange_budget_is_separate_for_each_policy(self) -> None:
        self.policy.delete()
        for environment in ("production", "staging"):
            self._create_policy(conditions={"ref": "refs/heads/main", "environment": environment})

        with patch("posthog.workload_identity.token_exchange.WORKLOAD_EXCHANGE_BUDGET", Budget(burst=1, per_hour=60)):
            production = self._exchange(_oidc_token(environment="production"))
            staging = self._exchange(_oidc_token(environment="staging"))
            production_again = self._exchange(_oidc_token(environment="production"))

        assert production.status_code == status.HTTP_200_OK, production.json()
        assert staging.status_code == status.HTTP_200_OK, staging.json()
        assert production_again.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    @parameterized.expand([("more_than_a_client_may_register", 13, True), ("past_the_registry_cap", 32, False)])
    def test_exchange_takes_a_registry_provider_key_set_up_to_the_registry_cap(
        self, _name: str, extra_keys: int, accepted: bool
    ) -> None:
        other = json.loads(jwk_from_pem(_OTHER_KEY_PEM).export_public())
        keys = _jwks()["keys"] + [
            {**other, "kid": f"rotated-{i}", "alg": "RS256", "use": "sig"} for i in range(extra_keys)
        ]

        with patch("posthog.api.oauth.client_assertion.fetch_json_document", return_value=({"keys": keys}, None)):
            response = self._exchange()

        assert (response.status_code == status.HTTP_200_OK) is accepted, response.json()

    @parameterized.expand(
        [("same_project", "1234", True), ("another_project", "999", False), ("claim_missing", None, False)]
    )
    def test_exchange_refuses_a_job_that_runs_outside_the_subject(
        self, _name: str, job_repository_id: str | None, accepted: bool
    ) -> None:
        provider = dataclasses.replace(FAKE_WORKLOAD_PROVIDER, subject_also_in_claim="job_repository_id")

        with patch("posthog.workload_identity.providers.SUPPORTED_WORKLOAD_PROVIDERS", (provider,)):
            response = self._exchange(_oidc_token(job_repository_id=job_repository_id))

        assert (response.status_code == status.HTTP_200_OK) is accepted, response.json()

    def test_exchange_attempts_are_throttled_per_ip_before_the_token_is_verified(self) -> None:
        with (
            patch.object(WorkloadExchangeBurstThrottle, "rate", "1/minute"),
            patch.object(token_exchange, "_verify_subject_token", wraps=token_exchange._verify_subject_token) as verify,
        ):
            unverified = self._exchange(_oidc_token(signing_key=_OTHER_KEY_PEM))
            trusted = self._exchange()

        assert unverified.json()["error_code"] == "workload_token_invalid"
        assert trusted.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert trusted.json()["error_code"] == "workload_rate_limited"
        assert trusted["Retry-After"] == str(trusted.json()["retry_after"])
        assert verify.call_count == 1

    @parameterized.expand(
        [
            # Left-most forwarded addresses from a peer that isn't a trusted proxy say nothing about the caller.
            ("untrusted_peer", "203.0.113.9", status.HTTP_429_TOO_MANY_REQUESTS),
            ("trusted_proxy", "10.0.0.1", status.HTTP_200_OK),
        ]
    )
    def test_exchange_attempts_count_forwarded_addresses_only_through_trusted_proxies(
        self, _name: str, peer: str, second_status: int
    ) -> None:
        with (
            override_settings(USE_X_FORWARDED_HOST=True, TRUSTED_PROXIES="10.0.0.1", TRUST_ALL_PROXIES=False),
            patch.object(WorkloadExchangeBurstThrottle, "rate", "1/minute"),
        ):
            first = self._exchange(remote_addr=peer, forwarded_for="198.51.100.1")
            second = self._exchange(remote_addr=peer, forwarded_for="198.51.100.2")

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert second.status_code == second_status, second.json()

    def test_exchange_refuses_a_token_signed_by_another_key(self) -> None:
        response = self._exchange(_oidc_token(signing_key=_OTHER_KEY_PEM))

        assert response.json()["error_code"] == "workload_token_invalid"

    @parameterized.expand(
        [
            ("short_rsa_key", 1024, {"use": "sig"}, "at least 2048 bits"),
            ("encryption_key", 2048, {"use": "enc"}, "isn't published for signing"),
            ("key_ops_without_verify", 2048, {"key_ops": ["encrypt"]}, "isn't published for signing"),
            ("malformed_key_ops", 2048, {"key_ops": None}, "isn't published for signing"),
        ]
    )
    def test_exchange_refuses_an_unusable_signing_key(
        self, _name: str, key_size: int, jwk_fields: dict[str, Any], message: str
    ) -> None:
        key_pem = (
            _PROVIDER_KEY_PEM
            if key_size == 2048
            else rsa.generate_private_key(public_exponent=65537, key_size=key_size)
            .private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
            )
            .decode()
        )
        public_jwk = json.loads(jwk_from_pem(key_pem).export_public())
        keys = {"keys": [{**public_jwk, "kid": _PROVIDER_KEY_ID, "alg": "RS256", **jwk_fields}]}

        with patch("posthog.api.oauth.client_assertion.fetch_json_document", return_value=(keys, None)):
            response = self._exchange(_oidc_token(signing_key=key_pem))

        assert response.json()["error_code"] == "workload_token_invalid", response.json()
        assert message in response.json()["error_description"]

    def test_exchange_matches_only_policies_of_the_named_project(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        self.policy.delete()
        self._create_policy(team=other_team)

        response = self._exchange()

        assert response.json()["error_code"] == "workload_no_matching_policy"

    @parameterized.expand([("legacy_environment", False), ("child_environment", True)])
    def test_an_environment_id_reads_like_a_project_without_a_policy(self, _name: str, has_parent: bool) -> None:
        environment = Team.objects.create(
            organization=self.organization,
            project=self.project,
            parent_team=self.team if has_parent else None,
            name="Staging",
        )

        response = self._exchange(resource=f"{_SITE_URL}/api/projects/{environment.id}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error_code"] == "workload_no_matching_policy"

    def test_exchange_points_to_a_pending_request(self) -> None:
        self.policy.delete()
        pending = WorkloadTrustPolicyRequest.objects.for_team(self.team.id).create(
            team=self.team,
            name="Production deploys",
            provider=FAKE_WORKLOAD_PROVIDER.key,
            issuer=FAKE_WORKLOAD_ISSUER,
            subject_name="acme/web",
            subject="1234",
            conditions={"ref": "refs/heads/main"},
            scopes=["annotation:write"],
        )

        body = self._exchange().json()

        assert body["error_code"] == "workload_policy_request_pending"
        assert body["approval_url"] == f"{_SITE_URL}/project/{self.team.id}/workload-trust-policy-requests/{pending.pk}"

    @parameterized.expand(
        [
            (
                "more_conditions_win",
                {"environment": "production", "ref": "refs/heads/main"},
                {},
                "error_tracking:write",
            ),
            (
                "a_condition_the_token_fails_never_matches",
                {"environment": "staging", "ref": "refs/heads/main"},
                {},
                "annotation:write",
            ),
            (
                "a_condition_whose_claim_the_token_lacks_never_matches",
                {"environment": "production", "ref": "refs/heads/main"},
                {"environment": None},
                "annotation:write",
            ),
            (
                "a_stored_condition_the_provider_does_not_allow_never_matches",
                {"ref": "refs/heads/main", "sha": "abc123"},
                {},
                "annotation:write",
            ),
        ]
    )
    def test_the_most_specific_matching_policy_wins(
        self, _name: str, conditions: dict[str, str], claim_overrides: dict[str, Any], expected_scope: str
    ) -> None:
        self._create_policy(conditions=conditions, scopes=["error_tracking:write"])

        body = self._exchange(_oidc_token(**claim_overrides)).json()

        assert body["scope"] == expected_scope, body

    def test_a_policy_for_a_provider_outside_the_registry_never_matches(self) -> None:
        self.policy.provider = "retired_ci"
        self.policy.save()

        body = self._exchange().json()

        assert body["error_code"] == "workload_no_matching_policy", body

    def test_token_never_outlives_the_oidc_token(self) -> None:
        body = self._exchange(_oidc_token(exp=int(time.time()) + 90)).json()

        assert 0 < body["expires_in"] <= 90

    @parameterized.expand([("policy_disabled",), ("policy_narrowed",), ("policy_deleted",), ("owner_demoted",)])
    def test_token_stops_working(self, case: str) -> None:
        token = self._access_token()
        path = f"/api/projects/{self.team.id}/annotations/"
        assert self._call("get", path, token).status_code == status.HTTP_200_OK

        with self.captureOnCommitCallbacks(execute=True):
            if case == "policy_disabled":
                self.policy.enabled = False
                self.policy.save()
            elif case == "policy_narrowed":
                self.policy.conditions = {"ref": "refs/heads/release"}
                self.policy.save()
            elif case == "policy_deleted":
                self.policy.delete()
            else:
                self.organization_membership.level = OrganizationMembership.Level.ADMIN
                self.organization_membership.save()

        assert self._call("get", path, token).status_code == status.HTTP_401_UNAUTHORIZED

    @parameterized.expand([("expired",), ("signed_by_another_key",)])
    def test_api_refuses_an_expired_or_forged_token(self, case: str) -> None:
        token = self._access_token()
        path = f"/api/projects/{self.team.id}/annotations/"

        if case == "expired":
            with time_machine.travel(timezone.now() + timedelta(hours=1), tick=False):
                response = self._call("get", path, token)
        else:
            claims = jwt.decode(token, options={"verify_signature": False})
            forged = jwt.encode(
                claims, generate_rsa_private_key_pem(), algorithm="RS256", headers=jwt.get_unverified_header(token)
            )
            response = self._call("get", path, forged)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.json()

    def test_token_is_pinned_to_its_project(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_org = Organization.objects.create(name="Other org")
        foreign_team = Team.objects.create(organization=other_org, name="Foreign")
        OrganizationMembership.objects.create(
            organization=other_org, user=self.user, level=OrganizationMembership.Level.OWNER
        )
        token = self._access_token()

        same_org = self._call("get", f"/api/projects/{other_team.id}/annotations/", token)
        other_org_response = self._call("get", f"/api/projects/{foreign_team.id}/annotations/", token)
        organization_level = self._call("get", f"/api/organizations/{self.organization.id}/members/", token)
        self.user.is_staff = True
        self.user.save()
        with override_settings(CLOUD_DEPLOYMENT="US"):
            staff_bypass = self._call(
                "get",
                f"/api/organizations/{other_org.id}/legal_documents/00000000-0000-0000-0000-000000000000/download/",
                token,
            )

        assert same_org.status_code == status.HTTP_403_FORBIDDEN
        assert other_org_response.status_code == status.HTTP_403_FORBIDDEN
        assert organization_level.status_code == status.HTTP_403_FORBIDDEN
        assert staff_bypass.status_code == status.HTTP_403_FORBIDDEN

    def test_missing_scope_gets_the_insufficient_scope_challenge(self) -> None:
        token = self._access_token()

        response = self._call("get", f"/api/projects/{self.team.id}/insights/", token)

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response["WWW-Authenticate"] == 'Bearer error="insufficient_scope", scope="insight:read"'
        assert response.json()["extra"]["missing_scopes"] == ["insight:read"]

    @parameterized.expand(
        [
            ("list_policies", "get", "workload_trust_policies/"),
            ("list_providers", "get", "workload_trust_policies/providers/"),
            ("create_policy", "post", "workload_trust_policies/"),
            ("list_requests", "get", "workload_trust_policy_requests/"),
            ("create_request", "post", "workload_trust_policy_requests/"),
            ("approve_request", "post", "workload_trust_policy_requests/00000000-0000-0000-0000-000000000001/approve/"),
        ]
    )
    def test_workload_tokens_cannot_reach_trust_policy_endpoints(self, _name: str, method: str, path: str) -> None:
        token = self._access_token()

        response = self._call(method, f"/api/projects/{self.team.id}/{path}", token)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        assert "WWW-Authenticate" not in response

    @parameterized.expand(
        [
            ("mcp_server_installations", ["project:read"], "get", "mcp_server_installations/"),
            # The view's own personal API key authenticator rejects the token before the permission runs.
            (
                "posthog_connection_forward",
                ["integration:write", "project:read"],
                "post",
                "posthog_connections/1/forward/",
            ),
            ("github_link_existing", ["integration:write"], "post", "integrations/github/link_existing/"),
        ]
    )
    def test_workload_tokens_cannot_use_the_owners_own_connections(
        self, _name: str, scopes: list[str], method: str, path: str
    ) -> None:
        self.policy.scopes = scopes
        self.policy.save()
        token = self._access_token()

        response = self._call(method, f"/api/environments/{self.team.id}/{path}", token)

        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN), response.json()

    def test_workload_tokens_see_no_connection_state_in_the_canvas_connector_catalog(self) -> None:
        UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            integration_id="12345",
            config={"installation_id": "12345", "account": {"type": "User", "name": "octocat"}},
            sensitive_config={"access_token": "ghs_test", "user_access_token": "ghu_test"},
        )
        self.policy.scopes = ["canvas:read"]
        self.policy.save()
        token = self._access_token()

        with patch("products.canvas.backend.presentation.views.canvas_connectors_enabled", return_value=True):
            response = self._call("get", f"/api/projects/{self.team.id}/canvases/connectors/", token)

        assert response.status_code == status.HTTP_200_OK, response.json()
        github = next(entry for entry in response.json()["connectors"] if entry["provider"] == "github")
        assert github["connected"] is None

    def test_a_staff_owners_workload_token_cannot_change_global_dashboard_templates(self) -> None:
        self.user.is_staff = True
        self.user.save()
        self.policy.scopes = ["dashboard_template:write"]
        self.policy.save()
        template = DashboardTemplate.objects.create(template_name="Global", scope=DashboardTemplate.Scope.GLOBAL)
        token = self._access_token()

        response = self._call(
            "patch",
            f"/api/projects/{self.team.id}/dashboard_templates/{template.id}/",
            token,
            {"template_name": "Changed"},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
        template.refresh_from_db()
        assert template.template_name == "Global"

    def test_project_read_hides_secrets_from_workload_tokens_but_not_personal_api_keys(self) -> None:
        self.policy.scopes = ["project:read"]
        self.policy.save()
        token = self._access_token()
        personal_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            user=self.user, label="pat", secure_value=hash_key_value(personal_key), scopes=["*"]
        )

        workload_body = self._call("get", f"/api/projects/{self.team.id}/", token).json()
        pat_body = self._call("get", f"/api/projects/{self.team.id}/", personal_key).json()

        secret_fields = {
            "heatmaps_screenshot_secret",
            "live_events_token",
        }
        assert workload_body["api_token"] == self.team.api_token
        assert not secret_fields & set(workload_body)
        assert secret_fields <= set(pat_body)


_CUSTOM_ISSUER = "https://idp.acme.example.com/workloads"
_CUSTOM_JWKS_URI = "https://idp.acme.example.com/workloads/keys"


def _discovery_document(issuer: str = _CUSTOM_ISSUER) -> dict[str, Any]:
    return {"issuer": issuer, "jwks_uri": _CUSTOM_JWKS_URI}


def _custom_token(*, key_pem: str = _PROVIDER_KEY_PEM, kid: str = _PROVIDER_KEY_ID, **overrides: Any) -> str:
    now = int(time.time())
    claims = {
        "iss": _CUSTOM_ISSUER,
        "aud": _SITE_URL,
        "iat": now,
        "exp": now + 300,
        "sub": "app:billing-sync",
        "https://acme.example.com/env": "production",
        **overrides,
    }
    return jwt.encode(claims, key_pem, algorithm="RS256", headers={"kid": kid})


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _blocked_host(*, host_not_found: bool) -> JSONDocumentRejectedError:
    """What the document fetcher raises when the SSRF check can't resolve the host."""
    error = JSONDocumentRejectedError("The issuer's discovery document host name does not resolve")
    error.__cause__ = SSRFBlockedError(UNRESOLVED_HOST_REASON, host_not_found=host_not_found)
    return error


@override_settings(SITE_URL=_SITE_URL, OIDC_RSA_PRIVATE_KEY=_POSTHOG_KEY_PEM)
class TestCustomIssuerTokenExchange(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        TEST_clear_clients()
        TEST_reset_scripts()
        jwks_patcher = patch("posthog.api.oauth.client_assertion.fetch_json_document", return_value=(_jwks(), None))
        self.keys_fetch = jwks_patcher.start()
        self.addCleanup(jwks_patcher.stop)
        self.flag_enabled = True
        flag_patcher = patch(
            "posthog.workload_identity.custom_issuer.posthog_feature_flag_enabled",
            side_effect=lambda *args, **kwargs: self.flag_enabled,
        )
        flag_patcher.start()
        self.addCleanup(flag_patcher.stop)
        discovery_patcher = patch(
            "posthog.workload_identity.custom_issuer.fetch_json_document", return_value=(_discovery_document(), None)
        )
        self.discovery = discovery_patcher.start()
        self.addCleanup(discovery_patcher.stop)
        self.organization.available_product_features = [{"key": "custom_oidc_issuers", "name": "Custom OIDC issuers"}]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        self.policy = self._create_policy()
        refresh_workload_custom_issuers()
        self.discovery.reset_mock()
        self.keys_fetch.reset_mock()

    def _create_policy(self, team: Team | None = None, **overrides: Any) -> WorkloadTrustPolicy:
        target = team or self.team
        fields: dict[str, Any] = {
            "name": "Billing sync",
            "provider": "custom_oidc",
            "issuer": _CUSTOM_ISSUER,
            "subject_name": "app:billing-sync",
            "subject": "app:billing-sync",
            "conditions": {"https://acme.example.com/env": "production"},
            "scopes": ["annotation:write"],
            **overrides,
        }
        return WorkloadTrustPolicy.objects.for_team(target.id).create(team=target, **fields)

    def _exchange(self, subject_token: str) -> Any:
        self.client.logout()
        return self.client.post(
            "/oauth/token/",
            {
                "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
                "subject_token": subject_token,
                "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
                "resource": f"{_SITE_URL}/api/projects/{self.team.id}",
            },
        )

    def test_a_trusted_custom_issuer_gets_a_token_whose_activity_names_the_policy_not_the_subject(self) -> None:
        response = self._exchange(_custom_token())
        token = response.json()["access_token"]
        self.client.logout()
        created = self.client.post(
            f"/api/projects/{self.team.id}/annotations/",
            {"content": "Synced", "date_marker": "2026-01-01T00:00:00Z", "scope": "project"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["scope"] == "annotation:write"
        self.discovery.assert_not_called()
        self.keys_fetch.assert_not_called()
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        entry = ActivityLog.objects.filter(scope="Annotation", item_id=str(created.json()["id"])).get()
        assert entry.client == "workload:Billing sync"
        assert entry.detail is not None
        trigger_payload = entry.detail["trigger"]["payload"]
        assert (trigger_payload["provider_name"], trigger_payload["actor_label"], trigger_payload["claims"]) == (
            "Custom OIDC issuer",
            "Billing sync",
            {},
        )
        assert "app:billing-sync" not in json.dumps(entry.detail)

    @parameterized.expand(
        [
            (
                "no_policy_names_the_issuer",
                {"issuer": "https://idp.other.example.com"},
                {},
                "workload_issuer_not_allowed",
            ),
            ("policy_disabled", {"enabled": False}, {}, "workload_issuer_not_allowed"),
            ("policy_in_another_project", {"team": "other"}, {}, "workload_issuer_not_allowed"),
            ("plan_without_custom_issuers", {"plan": []}, {}, "workload_issuer_not_allowed"),
            ("rollout_flag_off", {"flag": False}, {}, "workload_issuer_not_allowed"),
            ("token_longer_than_posthog_reads", {}, {"padding": "x" * 20_000}, "workload_invalid_request"),
            (
                "rollout_flag_off_and_no_policy_matches",
                {"flag": False},
                {"sub": "app:other"},
                "workload_issuer_not_allowed",
            ),
            ("issuer_with_a_nul", {}, {"iss": f"{_CUSTOM_ISSUER}/\x00"}, "workload_issuer_not_allowed"),
            ("subject_no_policy_names", {}, {"sub": "app:other"}, "workload_issuer_not_allowed"),
            ("condition_claim_differs", {}, {"https://acme.example.com/env": "staging"}, "workload_no_matching_policy"),
            (
                "lives_longer_than_an_hour",
                {},
                {"iat": int(time.time()), "exp": int(time.time()) + 3601},
                "workload_issuer_not_allowed",
            ),
            (
                "more_claims_than_posthog_reads",
                {},
                {f"https://acme.example.com/claim-{index}": "x" for index in range(100)},
                "workload_issuer_not_allowed",
            ),
            ("organization_deactivated", {"organization_active": False}, {}, "workload_issuer_not_allowed"),
            ("key_url_host_blocked_after_the_read", {"key_host_blocked": True}, {}, "workload_issuer_not_allowed"),
        ]
    )
    def test_exchange_refuses(
        self, _name: str, setup: dict[str, Any], claim_overrides: dict[str, Any], error_code: str
    ) -> None:
        if "plan" in setup:
            self.organization.available_product_features = setup["plan"]
            self.organization.save()
        elif "organization_active" in setup:
            self.organization.is_active = setup["organization_active"]
            self.organization.save()
        elif "key_host_blocked" in setup:
            entry = _cached_issuer(_CUSTOM_ISSUER)
            assert entry is not None
            cache.set(_issuer_cache_key(_CUSTOM_ISSUER), {**entry, "jwks_uri": "https://keys.blocked.example/keys"})
            blocked = patch("posthog.api.oauth.cimd.THROWAWAY_HOST_SUFFIXES", frozenset({"blocked.example"}))
            blocked.start()
            self.addCleanup(blocked.stop)
        elif "flag" in setup:
            self.flag_enabled = setup["flag"]
        elif setup.get("team") == "other":
            self.policy.delete()
            other_team = Team.objects.create(organization=self.organization, name="Other project")
            self._create_policy(team=other_team)
        elif setup:
            WorkloadTrustPolicy.objects.for_team(self.team.id).filter(pk=self.policy.pk).update(**setup)

        response = self._exchange(_custom_token(**claim_overrides))

        assert response.status_code >= 400
        assert response.json()["error_code"] == error_code, response.json()
        if error_code == "workload_issuer_not_allowed":
            self.discovery.assert_not_called()

    def test_a_key_a_save_withdrew_while_the_exchange_ran_cant_authorize_the_policy(self) -> None:
        match_policy = token_exchange.find_matching_policy

        def withdraw_keys_then_match(*args: Any) -> WorkloadTrustPolicy | None:
            self.keys_fetch.return_value = ({"keys": []}, None)
            refresh_workload_custom_issuers()
            return match_policy(*args)

        with patch.object(token_exchange, "find_matching_policy", side_effect=withdraw_keys_then_match):
            response = self._exchange(_custom_token())

        assert response.json()["error_code"] == "workload_issuer_not_allowed", response.json()

    def test_claims_too_long_to_match_a_condition_stay_out_of_the_policy_lookup(self) -> None:
        long_value = "v" * (CONDITION_VALUE_MAX_LENGTH + 1)
        long_name = "n" * (CLAIM_NAME_MAX_LENGTH + 1)
        token = _custom_token(**{"https://acme.example.com/blob": long_value, long_name: "x"})

        with CaptureQueriesContext(connection) as queries:
            response = self._exchange(token)

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert not any(long_value in query["sql"] or long_name in query["sql"] for query in queries)

    @parameterized.expand(
        [
            (
                "issuer_adds_the_tokens_key",
                "rotated-key",
                [{**_jwks()["keys"][0], "kid": "rotated-key"}],
                (False, True),
            ),
            ("issuer_withdraws_every_key", _PROVIDER_KEY_ID, [], (True, False)),
            (
                "issuer_publishes_a_refused_key_set",
                _PROVIDER_KEY_ID,
                [{**_jwks()["keys"][0], "d": "AQAB"}],
                (True, False),
            ),
        ]
    )
    def test_key_changes_take_effect_at_the_next_refresh_and_not_before(
        self, _name: str, kid: str, published_keys: list[dict[str, Any]], verifies: tuple[bool, bool]
    ) -> None:
        before = self._exchange(_custom_token(kid=kid))
        self.keys_fetch.return_value = ({"keys": published_keys}, None)

        refresh_workload_custom_issuers()
        after = self._exchange(_custom_token(kid=kid))

        assert self.keys_fetch.call_count == 1, "only the refresh may fetch, not the exchange"
        assert (before.status_code == status.HTTP_200_OK, after.status_code == status.HTTP_200_OK) == verifies, (
            before.json(),
            after.json(),
        )
        assert (after if verifies[0] else before).json()["error_code"] == "workload_issuer_not_allowed"

    @parameterized.expand(
        [
            ("discovery_not_json", "discovery", JSONDocumentRejectedError("not valid JSON"), False),
            ("key_set_not_json", "keys", JSONDocumentRejectedError("not valid JSON"), False),
            ("discovery_unreachable", "discovery", JSONDocumentFetchError("timed out"), True),
            ("key_set_unreachable", "keys", JSONDocumentFetchError("timed out"), True),
            ("discovery_dns_lookup_failed", "discovery", _blocked_host(host_not_found=False), True),
            ("discovery_host_does_not_exist", "discovery", _blocked_host(host_not_found=True), False),
            ("key_set_gone", "keys", JSONDocumentFetchError("gone", status_code=410), False),
        ]
    )
    def test_old_keys_outlive_a_failed_refresh_only_when_the_issuer_didnt_answer(
        self, _name: str, document: str, error: Exception, still_verifies: bool
    ) -> None:
        (self.discovery if document == "discovery" else self.keys_fetch).side_effect = error
        outcome = "no_answer" if still_verifies else "refused"
        refreshes_before = _sample("posthog_workload_custom_issuer_refresh_total", outcome=outcome)
        keyless_before = _sample("posthog_workload_custom_issuer_exchange_without_keys_total", reason="no_keys")

        refresh_workload_custom_issuers()
        response = self._exchange(_custom_token())

        assert (response.status_code == status.HTTP_200_OK) == still_verifies, response.json()
        assert _sample("posthog_workload_custom_issuer_refresh_total", outcome=outcome) == refreshes_before + 1
        keyless = _sample("posthog_workload_custom_issuer_exchange_without_keys_total", reason="no_keys")
        assert keyless == keyless_before + (0 if still_verifies else 1)

    def test_a_claim_name_postgres_cant_store_stays_out_of_the_policy_lookup(self) -> None:
        response = self._exchange(_custom_token(**{"note\x00": "x"}))

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            (
                "expired_named_subject",
                {"exp": int(time.time()) - 600, "iat": int(time.time()) - 1200},
                "workload_issuer_not_allowed",
            ),
            (
                "expired_unnamed_subject",
                {"sub": "app:other", "exp": int(time.time()) - 600, "iat": int(time.time()) - 1200},
                "workload_issuer_not_allowed",
            ),
            ("wrong_audience_named_subject", {"aud": "https://elsewhere.example.com"}, "workload_issuer_not_allowed"),
            (
                "wrong_audience_unnamed_subject",
                {"sub": "app:other", "aud": "https://elsewhere.example.com"},
                "workload_issuer_not_allowed",
            ),
        ]
    )
    def test_claim_errors_after_the_signature_read_like_an_untrusted_issuer_whatever_the_subject(
        self, _name: str, claim_overrides: dict[str, Any], error_code: str
    ) -> None:
        response = self._exchange(_custom_token(**claim_overrides))

        assert response.json()["error_code"] == error_code, response.json()

    def test_a_token_that_matches_no_policy_gets_none_of_its_free_claims_echoed(self) -> None:
        response = self._exchange(
            _custom_token(email="person@example.com", **{"https://acme.example.com/env": "staging"})
        )

        assert response.json()["error_code"] == "workload_no_matching_policy", response.json()
        assert response.json()["claims"]["conditions"] == {}

    def test_the_rollout_flag_is_checked_for_the_author_of_the_policy_that_matches(self) -> None:
        outsider = User.objects.create_and_join(self.organization, "outsider@example.com", None)
        region_claim = "https://acme.example.com/region"
        self._create_policy(
            name="Billing sync in the EU",
            conditions={"https://acme.example.com/env": "production", region_claim: "eu"},
            created_by=outsider,
        )

        with patch(
            "posthog.workload_identity.custom_issuer.posthog_feature_flag_enabled",
            side_effect=lambda _flag, distinct_id, **kwargs: distinct_id != str(outsider.distinct_id),
        ):
            response = self._exchange(_custom_token(**{region_claim: "eu"}))

        assert response.json()["error_code"] == "workload_issuer_not_allowed", response.json()

    @parameterized.expand(
        [
            ("keys_never_read", {"uncached": "yes"}),
            ("signed_by_another_key", {"key_pem": _POSTHOG_KEY_PEM}),
            ("unknown_key_id", {"kid": "not-a-published-key"}),
            ("issuer_with_a_trailing_slash", {"kid": "not-a-published-key", "iss": f"{_CUSTOM_ISSUER}/"}),
        ]
    )
    def test_before_its_signature_checks_out_a_token_reads_like_one_from_an_untrusted_issuer(
        self, _name: str, case: dict[str, str]
    ) -> None:
        if case.pop("uncached", None):
            cache.clear()
        token = _custom_token(**case)

        response = self._exchange(token)
        WorkloadTrustPolicy.objects.for_team(self.team.id).filter(pk=self.policy.pk).update(enabled=False)
        untrusted = self._exchange(token)

        assert (response.status_code, response.json()) == (untrusted.status_code, untrusted.json())
        assert response.json()["error_code"] == "workload_issuer_not_allowed"
