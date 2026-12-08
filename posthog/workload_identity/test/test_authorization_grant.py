import time
import uuid
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import override_settings

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from parameterized import parameterized
from rest_framework import status

from posthog.models import OrganizationMembership
from posthog.models.workload_trust_policy import WorkloadTrustPolicy
from posthog.redis import TEST_clear_clients
from posthog.service_accounts import operations as service_account_operations
from posthog.settings.utils import generate_rsa_private_key_pem
from posthog.token_bucket import Budget, TEST_reset_scripts

from products.annotations.backend.facade.api import get_annotation

_SITE_URL = "https://posthog.test"
_PROXY_URL = "https://oauth.posthog.test"
_MCP_URL = "https://mcp.posthog.test/mcp"
_TENANT = "iss_abc123"
_ISSUER = f"https://identity.anthropic.com/issuers/{_TENANT}"
_KEY_ID = "key-1"
_POSTHOG_KEY_PEM = generate_rsa_private_key_pem()
_PLATFORM_KEY = ec.generate_private_key(ec.SECP256R1())
_OTHER_KEY = ec.generate_private_key(ec.SECP256R1())
JWT_BEARER_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"


def _pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _jwks() -> dict[str, Any]:
    public_jwk = jwt.algorithms.ECAlgorithm.to_jwk(_PLATFORM_KEY.public_key(), as_dict=True)
    return {"keys": [{**public_jwk, "kid": _KEY_ID, "alg": "ES256", "use": "sig"}]}


@override_settings(
    SITE_URL=_SITE_URL,
    OIDC_RSA_PRIVATE_KEY=_POSTHOG_KEY_PEM,
    ID_JAG_ALLOWED_AUDIENCES=[_PROXY_URL],
    ID_JAG_ALLOWED_RESOURCES=[_MCP_URL],
)
class TestWorkloadAuthorizationGrant(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        TEST_clear_clients()
        TEST_reset_scripts()
        jwks_patcher = patch(
            "posthog.api.oauth.client_assertion.fetch_client_json_document", return_value=(_jwks(), None)
        )
        self.jwks_fetch: MagicMock = jwks_patcher.start()
        self.addCleanup(jwks_patcher.stop)
        self.service_account = service_account_operations.create_service_account(self.organization, name="Agents").user
        self.policy = WorkloadTrustPolicy.objects.for_team(self.team.id).create(
            team=self.team,
            name="Triage agents",
            provider="claude_managed_agents",
            issuer="https://identity.anthropic.com/issuers",
            subject=_TENANT,
            subject_name=_TENANT,
            conditions={"workspace": "wrkspc_01abc"},
            scopes=["annotation:write"],
            service_account=self.service_account,
        )

    def _grant(
        self, *, signing_key: ec.EllipticCurvePrivateKey = _PLATFORM_KEY, typ: str = "oauth-wag+jwt", **overrides: Any
    ) -> str:
        now = int(time.time())
        claims = {
            "iss": _ISSUER,
            "sub": f"wimse://identity.anthropic.com/issuers/{_TENANT}/agent/agent_01abc",
            "tenant": _TENANT,
            "aud": [_PROXY_URL],
            "iat": now,
            "exp": now + 45,
            "jti": str(uuid.uuid4()),
            "agent_id": "agent_01abc",
            "platform": "managed_agents",
            "workspace": "wrkspc_01abc",
            "aud_tenant": f"{_SITE_URL}/project/{self.team.id}",
            **overrides,
        }
        claims = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(claims, _pem(signing_key), algorithm="ES256", headers={"kid": _KEY_ID, "typ": typ})

    def _exchange(self, assertion: str | None = None, **params: str) -> Any:
        self.client.logout()
        data = {"grant_type": JWT_BEARER_GRANT_TYPE, "assertion": assertion or self._grant(), **params}
        return self.client.post("/oauth/token/", data)

    def _create_annotation(self, token: str) -> Any:
        return self.client.post(
            f"/api/projects/{self.team.id}/annotations/",
            {"content": "Agent was here", "date_marker": "2026-12-01T00:00:00Z"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def test_grant_mints_a_token_that_acts_as_the_service_account(self) -> None:
        response = self._exchange(resource=_MCP_URL)

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert "refresh_token" not in body
        assert body["scope"] == "annotation:write"
        created = self._create_annotation(body["access_token"])
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        annotation = get_annotation(
            team_id=self.team.id, organization_id=self.team.organization_id, annotation_id=created.json()["id"]
        )
        assert annotation.created_by_id == self.service_account.pk

    @parameterized.expand(
        [
            (
                "project_of_another_deployment",
                {"aud_tenant": "https://eu.posthog.com/project/1"},
                {},
                "workload_aud_tenant_invalid",
            ),
            ("no_aud_tenant", {"aud_tenant": None}, {}, "workload_aud_tenant_invalid"),
            ("another_workspace", {"workspace": "wrkspc_other"}, {}, "workload_no_matching_policy"),
            ("tenant_claim_disagrees_with_issuer", {"tenant": "iss_other"}, {}, "workload_no_matching_policy"),
            (
                "project_id_too_long_to_be_one",
                {"aud_tenant": f"{_SITE_URL}/project/{'1' * 5000}"},
                {},
                "workload_aud_tenant_invalid",
            ),
            ("another_audience", {"aud": ["https://as.example.com"]}, {}, "workload_audience_mismatch"),
            ("lives_too_long", {"exp": int(time.time()) + 3600}, {}, "workload_token_invalid"),
            ("another_resource", {}, {"resource": "https://api.example.com"}, "workload_invalid_request"),
        ]
    )
    def test_grant_refuses(self, _name: str, claims: dict[str, Any], params: dict[str, str], error_code: str) -> None:
        response = self._exchange(self._grant(**claims), **params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["error_code"] == error_code

    def test_a_forged_grant_is_refused_like_a_grant_no_policy_trusts(self) -> None:
        forged = self._exchange(self._grant(signing_key=_OTHER_KEY))
        untrusted = self._exchange(
            self._grant(iss="https://identity.anthropic.com/issuers/iss_unknown", tenant="iss_unknown")
        )

        assert forged.status_code == untrusted.status_code == status.HTTP_400_BAD_REQUEST
        assert forged.json() == untrusted.json()
        assert forged.json()["error_code"] == "workload_no_matching_policy"

    @parameterized.expand(
        [
            ("grant_names_read", {"scope": "annotation:read"}, {}, "annotation:read"),
            ("request_names_read", {}, {"scope": "annotation:read"}, "annotation:read"),
            ("both_name_write", {"scope": "annotation:write"}, {"scope": "annotation:write"}, "annotation:write"),
            ("request_cannot_widen_the_grant", {"scope": "annotation:read"}, {"scope": "annotation:write"}, None),
        ]
    )
    def test_the_grant_and_the_request_can_narrow_the_policy_scopes(
        self, _name: str, claims: dict[str, Any], params: dict[str, str], expected_scope: str | None
    ) -> None:
        response = self._exchange(self._grant(**claims), **params)

        if expected_scope is None:
            assert response.json()["error_code"] == "workload_no_usable_scopes"
        else:
            assert response.json()["scope"] == expected_scope, response.json()

    def test_a_grant_refused_for_the_rate_limit_can_be_retried(self) -> None:
        # Imported here, because importing the exchange before the OAuth views is a circular import.
        from posthog.workload_identity.token_exchange import (  # noqa: PLC0415
            WorkloadExchangeError,
            WorkloadExchangeErrorCode,
        )

        assertion = self._grant()
        rate_limited = WorkloadExchangeError(
            WorkloadExchangeErrorCode.RATE_LIMITED,
            "This workload exchanged too many tokens.",
            oauth_error="temporarily_unavailable",
            http_status=status.HTTP_429_TOO_MANY_REQUESTS,
            retry_after=1,
        )

        with patch("posthog.workload_identity.token_exchange._charge_exchange", side_effect=[rate_limited, None]):
            limited, retried = self._exchange(assertion), self._exchange(assertion)

        assert limited.json()["error_code"] == "workload_rate_limited"
        assert retried.status_code == status.HTTP_200_OK, retried.json()

    def test_grants_are_rate_limited_per_project_and_issuer_whether_or_not_a_policy_trusts_it(self) -> None:
        untrusted: dict[str, Any] = {
            "iss": "https://identity.anthropic.com/issuers/iss_unknown",
            "tenant": "iss_unknown",
        }

        with patch(
            "posthog.workload_identity.token_exchange.WORKLOAD_GRANT_ATTEMPT_BUDGET", Budget(burst=1, per_hour=60)
        ):
            responses = [self._exchange(self._grant(**claims)) for claims in ({}, {}, untrusted, untrusted)]

        assert [response.json().get("error_code") for response in responses] == [
            None,
            "workload_rate_limited",
            "workload_no_matching_policy",
            "workload_rate_limited",
        ]

    def test_grant_can_be_used_once(self) -> None:
        assertion = self._grant()

        first, second = self._exchange(assertion), self._exchange(assertion)

        assert first.status_code == status.HTTP_200_OK, first.json()
        assert second.json()["error_code"] == "workload_token_invalid"

    @parameterized.expand(
        [
            (
                "issuer_without_a_policy",
                {"iss": "https://identity.anthropic.com/issuers/iss_unknown", "tenant": "iss_unknown"},
            ),
            ("project_without_a_policy", {"aud_tenant": f"{_SITE_URL}/project/999999"}),
        ]
    )
    def test_grant_without_a_policy_is_refused_before_any_key_is_fetched(
        self, _name: str, claims: dict[str, Any]
    ) -> None:
        response = self._exchange(self._grant(**claims))

        assert response.json()["error_code"] == "workload_no_matching_policy"
        self.jwks_fetch.assert_not_called()

    def test_a_human_owner_cannot_be_the_identity_behind_a_claude_policy(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.OWNER
        self.organization_membership.save()
        WorkloadTrustPolicy.objects.for_team(self.team.id).filter(pk=self.policy.pk).update(service_account=self.user)

        response = self._exchange()

        assert response.json()["error_code"] == "workload_service_account_unavailable"

    @parameterized.expand(
        [
            ("ci_exchange_refuses_a_grant", TOKEN_EXCHANGE_GRANT_TYPE, "oauth-wag+jwt", "workload_issuer_not_allowed"),
            ("id_jag_typed_token_goes_to_id_jag", JWT_BEARER_GRANT_TYPE, "oauth-id-jag+jwt", "invalid_client"),
        ]
    )
    def test_each_grant_takes_only_its_own_tokens(self, _name: str, grant_type: str, typ: str, expected: str) -> None:
        self.client.logout()
        token = self._grant(typ=typ)

        response = self.client.post(
            "/oauth/token/",
            {
                "grant_type": grant_type,
                "assertion": token,
                "subject_token": token,
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "resource": f"{_SITE_URL}/api/projects/{self.team.id}",
            },
        )

        assert expected in (response.json().get("error_code"), response.json().get("error")), response.json()

    @parameterized.expand([("self", True), ("another_token", False)])
    def test_mcp_server_reads_the_token_project_through_self_introspection(self, _name: str, is_self: bool) -> None:
        token = self._exchange().json()["access_token"]
        other = self._exchange().json()["access_token"]

        response = self.client.post(
            "/oauth/introspect/", {"token": token if is_self else other}, HTTP_AUTHORIZATION=f"Bearer {token}"
        )

        if not is_self:
            assert response.status_code == status.HTTP_403_FORBIDDEN
            return
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert {key: body[key] for key in ("active", "scope", "scoped_teams", "scoped_organizations")} == {
            "active": True,
            "scope": "annotation:write",
            "scoped_teams": [self.team.id],
            "scoped_organizations": [str(self.organization.id)],
        }
        assert (body["user_distinct_id"], body["current_team_id"]) == (self.service_account.distinct_id, self.team.id)

    def test_me_shows_the_service_account_pinned_to_the_token_project(self) -> None:
        WorkloadTrustPolicy.objects.for_team(self.team.id).filter(pk=self.policy.pk).update(
            scopes=["annotation:write", "user:read"]
        )
        token = self._exchange().json()["access_token"]

        response = self.client.get("/api/users/@me/", HTTP_AUTHORIZATION=f"Bearer {token}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (response.json()["uuid"], response.json()["team"]["id"]) == (
            str(self.service_account.uuid),
            self.team.id,
        )
