from datetime import timedelta
from urllib.parse import urlencode, urlparse

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.http import HttpResponse
from django.test import override_settings
from django.utils import timezone

import jwt
from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient

from posthog.agent_registration import tokens
from posthog.agent_registration.authentication import AgentRegistrationAuthentication
from posthog.agent_registration.capabilities import PRE_CLAIM_SCOPES, UNCLAIMED_DAILY_LIMITS
from posthog.api.agent_registration import AgentRegistrationIPThrottle
from posthog.api.id_jag import JWT_BEARER_GRANT_TYPE
from posthog.models import Organization, OrganizationMembership, Team
from posthog.models.agent_registration import AgentRegistration
from posthog.models.oauth import OAuthAccessToken
from posthog.models.product_intent.product_intent import ProductIntent
from posthog.tasks.agent_registration import delete_expired_agent_registrations
from posthog.test.authentication_checks import covers_authentication

FORM = "application/x-www-form-urlencoded"


class AgentRegistrationFlowMixin:
    client: APIClient
    agent: APIClient

    def register(self, remote_addr: str = "127.0.0.1") -> dict:
        response = self.agent.post("/oauth/token/", {"type": "anonymous"}, format="json", REMOTE_ADDR=remote_addr)
        assert response.status_code == status.HTTP_201_CREATED, response.content
        return response.json()

    def exchange(self, assertion: str) -> HttpResponse:
        return self.agent.post(
            "/oauth/token/",
            urlencode({"grant_type": JWT_BEARER_GRANT_TYPE, "assertion": assertion}),
            content_type=FORM,
        )

    def pre_claim_token(self, registered: dict) -> str:
        response = self.exchange(registered["identity_assertion"])
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["access_token"]

    def start_claim(self, registered: dict, email: str | None = None) -> dict:
        body = {"claim_token": registered["claim_token"], **({"email": email} if email else {})}
        response = self.agent.post("/oauth/agent-claim/", body, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["claim_attempt"]

    def poll(self, registered: dict) -> HttpResponse:
        return self.agent.post(
            "/oauth/token/",
            urlencode({"grant_type": tokens.CLAIM_GRANT_TYPE, "claim_token": registered["claim_token"]}),
            content_type=FORM,
        )

    def submit_claim_page(self, attempt: dict, user_code: str) -> HttpResponse:
        query = urlparse(attempt["verification_uri"]).query
        attempt_token = query.removeprefix("claim_attempt_token=")
        return self.client.post(
            "/agent/claim",
            urlencode({"claim_attempt_token": attempt_token, "user_code": user_code}),
            content_type=FORM,
        )


@override_settings(AGENT_ANONYMOUS_REGISTRATION_ENABLED=True)
class TestAnonymousAgentRegistration(AgentRegistrationFlowMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.agent = APIClient()

    def test_registration_creates_an_ownerless_project_with_unclaimed_limits(self) -> None:
        registered = self.register()

        registration = AgentRegistration.objects.unscoped().get(id=registered["registration_id"].removeprefix("reg_"))
        team = Team.objects.get(pk=registration.team_id)
        self.assertEqual(registered["project"]["api_token"], team.api_token)
        self.assertTrue(registered["claim_token"].startswith("clm_"))
        self.assertEqual(registered["pre_claim_scopes"], list(PRE_CLAIM_SCOPES))
        self.assertFalse(OrganizationMembership.objects.filter(organization_id=registration.organization_id).exists())
        usage = Organization.objects.get(pk=registration.organization_id).usage or {}
        self.assertEqual(usage["events"]["limit"], UNCLAIMED_DAILY_LIMITS["events"])
        self.assertNotEqual(registration.claim_token_hash, registered["claim_token"])

    @covers_authentication(AgentRegistrationAuthentication)
    def test_pre_claim_token_reads_its_project_and_turns_on_free_products_only(self) -> None:
        registered = self.register()
        exchanged = self.exchange(registered["identity_assertion"])
        self.assertEqual(exchanged.status_code, status.HTTP_200_OK, exchanged.content)
        self.assertNotIn("refresh_token", exchanged.json())
        headers = {"HTTP_AUTHORIZATION": f"Bearer {exchanged.json()['access_token']}"}
        team = Team.objects.get(api_token=registered["project"]["api_token"])

        project = self.agent.get("/api/agent_registration/project/", **headers)
        self.assertEqual(project.status_code, status.HTTP_200_OK, project.content)
        self.assertEqual(project.json()["project"]["api_token"], team.api_token)

        enabled = self.agent.post(
            "/api/agent_registration/products/",
            {"products": ["session_replay", "product_analytics"]},
            format="json",
            **headers,
        )
        self.assertEqual(enabled.status_code, status.HTTP_200_OK, enabled.content)
        team.refresh_from_db()
        self.assertTrue(team.session_recording_opt_in)
        self.assertEqual(
            set(ProductIntent.objects.filter(team=team).values_list("product_type", flat=True)),
            {"session_replay", "product_analytics"},
        )

        blocked = self.agent.post(
            "/api/agent_registration/products/",
            {"products": ["error_tracking", "data_warehouse"]},
            format="json",
            **headers,
        )
        self.assertEqual(blocked.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(blocked.json()["error"], "capability_requires_claim")
        team.refresh_from_db()
        self.assertFalse(team.autocapture_exceptions_opt_in)

        general_api = self.agent.get(f"/api/projects/{team.id}/", **headers)
        self.assertEqual(general_api.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_claim_makes_the_person_owner_and_replaces_the_agent_credentials(self) -> None:
        registered = self.register()
        pre_claim_token = self.pre_claim_token(registered)
        attempt = self.start_claim(registered)
        self.assertEqual(self.poll(registered).json()["error"], "authorization_pending")

        page = self.submit_claim_page(attempt, attempt["user_code"])
        self.assertEqual(page.status_code, status.HTTP_200_OK, page.content)
        self.assertEqual(self.exchange(registered["identity_assertion"]).json()["error"], "invalid_grant")

        team = Team.objects.get(api_token=registered["project"]["api_token"])
        self.assertEqual(
            OrganizationMembership.objects.get(organization_id=team.organization_id, user=self.user).level,
            OrganizationMembership.Level.OWNER,
        )
        self.assertIsNone(Organization.objects.get(pk=team.organization_id).usage)

        claimed = self.poll(registered)
        self.assertEqual(claimed.status_code, status.HTTP_200_OK, claimed.content)
        access_token = OAuthAccessToken.objects.get(token=claimed.json()["access_token"])
        self.assertEqual(access_token.user, self.user)
        self.assertEqual(access_token.scoped_teams, [team.id])

        token_client = APIClient()
        token_headers = {"HTTP_AUTHORIZATION": f"Bearer {access_token.token}"}
        self.assertEqual(token_client.get(f"/api/projects/{team.id}/", **token_headers).status_code, 200)
        self.assertEqual(token_client.get(f"/api/projects/{self.team.id}/", **token_headers).status_code, 403)

        revoked = self.agent.get("/api/agent_registration/project/", HTTP_AUTHORIZATION=f"Bearer {pre_claim_token}")
        self.assertEqual(revoked.status_code, status.HTTP_401_UNAUTHORIZED)

        post_claim_exchange = self.exchange(claimed.json()["identity_assertion"])
        self.assertEqual(post_claim_exchange.status_code, status.HTTP_200_OK, post_claim_exchange.content)
        self.assertEqual(OAuthAccessToken.objects.get(token=post_claim_exchange.json()["access_token"]).user, self.user)

    @parameterized.expand(
        [
            ("too_many_wrong_codes", None, "Too many wrong codes"),
            ("another_person_named", "someone-else@example.com", "Log in with that account"),
        ]
    )
    def test_claim_page_refuses(self, _name: str, email: str | None, message: str) -> None:
        registered = self.register()
        attempt = self.start_claim(registered, email=email)
        wrong_code = f"{(int(attempt['user_code']) + 1) % 10**tokens.USER_CODE_DIGITS:06d}"
        if email is None:
            for _ in range(5):
                self.submit_claim_page(attempt, wrong_code)

        response = self.submit_claim_page(attempt, attempt["user_code"])

        self.assertContains(response, message, status_code=response.status_code)
        team = Team.objects.get(api_token=registered["project"]["api_token"])
        self.assertFalse(OrganizationMembership.objects.filter(organization_id=team.organization_id).exists())

    @parameterized.expand(
        [
            ("signed_with_another_key", "another-key", 0),
            ("expired", settings.AGENT_REGISTRATION_SIGNING_KEYS[0], settings.AGENT_REGISTRATION_TTL_SECONDS + 60),
        ]
    )
    def test_exchange_refuses_an_assertion_it_cannot_trust(self, _name: str, key: str, age_seconds: int) -> None:
        registered = self.register()
        claims = jwt.decode(registered["identity_assertion"], options={"verify_signature": False})
        forged = jwt.encode(claims, key, algorithm="HS256", headers={"typ": tokens.IDENTITY_ASSERTION_TOKEN_TYPE})

        with time_machine.travel(timezone.now() + timedelta(seconds=age_seconds)):
            response = self.exchange(forged)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_assertion_from_another_issuer_still_goes_to_the_id_jag_grant(self) -> None:
        foreign = jwt.encode(
            {"iss": "https://idp.example.com", "sub": "someone", "aud": settings.SITE_URL},
            "idp-key",
            algorithm="HS256",
            headers={"typ": tokens.IDENTITY_ASSERTION_TOKEN_TYPE},
        )

        response = self.exchange(foreign)

        self.assertEqual(response.json()["error"], "invalid_client")

    @parameterized.expand(
        [
            ("per_ip", "1/hour", 100, "127.0.0.1", status.HTTP_429_TOO_MANY_REQUESTS),
            ("per_ip_other_address", "1/hour", 100, "10.0.0.2", status.HTTP_201_CREATED),
            ("global", "100/hour", 1, "10.0.0.2", status.HTTP_429_TOO_MANY_REQUESTS),
        ]
    )
    def test_registration_is_rate_limited(
        self, _name: str, ip_rate: str, global_limit: int, second_address: str, expected_status: int
    ) -> None:
        with (
            patch.object(AgentRegistrationIPThrottle, "rate", ip_rate),
            override_settings(AGENT_REGISTRATION_GLOBAL_HOURLY_LIMIT=global_limit),
        ):
            self.register()
            response = self.agent.post(
                "/oauth/token/", {"type": "anonymous"}, format="json", REMOTE_ADDR=second_address
            )

        self.assertEqual(response.status_code, expected_status, response.content)

    @patch("posthog.tasks.agent_registration.start_delete_organization_workflow")
    def test_expiry_deletes_only_expired_unclaimed_projects(self, start_deletion: MagicMock) -> None:
        expired = self.register()
        claimed = self.register()
        attempt = self.start_claim(claimed)
        self.submit_claim_page(attempt, attempt["user_code"])

        with time_machine.travel(timezone.now() + timedelta(seconds=settings.AGENT_REGISTRATION_TTL_SECONDS + 60)):
            live = self.register()
            delete_expired_agent_registrations()

        organization_ids = {
            name: Team.objects.get(api_token=registered["project"]["api_token"]).organization_id
            for name, registered in (("expired", expired), ("claimed", claimed), ("live", live))
        }
        self.assertEqual(
            [call.kwargs["organization_id"] for call in start_deletion.call_args_list],
            [str(organization_ids["expired"])],
        )
        self.assertTrue(Organization.objects.get(pk=organization_ids["expired"]).is_pending_deletion)


class TestAnonymousAgentRegistrationDisabled(AgentRegistrationFlowMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.agent = APIClient()

    def test_token_endpoint_ignores_registrations_while_the_flag_is_off(self) -> None:
        response = self.agent.post("/oauth/token/", {"type": "anonymous"}, format="json")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AgentRegistration.objects.unscoped().exists())


@override_settings(AGENT_ANONYMOUS_REGISTRATION_ENABLED=True)
class TestAgentRegistrationEvents(AgentRegistrationFlowMixin, ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.agent = APIClient()

    def test_events_counts_only_the_registered_project(self) -> None:
        registered = self.register()
        team = Team.objects.get(api_token=registered["project"]["api_token"])
        _create_event(team=team, event="$pageview", distinct_id="visitor")
        _create_event(team=team, event="$pageview", distinct_id="visitor")
        _create_event(team=self.team, event="$pageview", distinct_id="visitor")
        flush_persons_and_events()

        response = self.agent.get(
            "/api/agent_registration/events/", HTTP_AUTHORIZATION=f"Bearer {self.pre_claim_token(registered)}"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.assertEqual(response.json()["count"], 2)
