from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlparse

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events
from unittest.mock import MagicMock, patch

from django.conf import settings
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

if TYPE_CHECKING:
    from rest_framework.response import _MonkeyPatchedResponse

FORM = "application/x-www-form-urlencoded"


class AgentRegistrationTestCase(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.agent = APIClient()

    def post_registration(self, remote_addr: str = "127.0.0.1", **fields: Any) -> "_MonkeyPatchedResponse":
        body = {"type": "anonymous", "terms_accepted": True, **fields}
        return self.agent.post("/oauth/token/", body, format="json", REMOTE_ADDR=remote_addr)

    def register(self, remote_addr: str = "127.0.0.1", **fields: Any) -> dict:
        response = self.post_registration(remote_addr, **fields)
        assert response.status_code == status.HTTP_201_CREATED, response.content
        return response.json()

    def exchange(self, assertion: str) -> "_MonkeyPatchedResponse":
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

    def poll(self, registered: dict) -> "_MonkeyPatchedResponse":
        return self.agent.post(
            "/oauth/token/",
            urlencode({"grant_type": tokens.CLAIM_GRANT_TYPE, "claim_token": registered["claim_token"]}),
            content_type=FORM,
        )

    def submit_claim_page(self, attempt: dict, user_code: str, terms_accepted: bool = True) -> "_MonkeyPatchedResponse":
        attempt_token = urlparse(attempt["verification_uri"]).query.removeprefix("claim_attempt_token=")
        form = {"claim_attempt_token": attempt_token, "user_code": user_code}
        if terms_accepted:
            form["terms_accepted"] = "on"
        return self.client.post("/agent/claim", urlencode(form), content_type=FORM)


@override_settings(AGENT_ANONYMOUS_REGISTRATION_ENABLED=True)
class TestAnonymousAgentRegistration(AgentRegistrationTestCase):
    def test_registration_creates_an_ownerless_capped_private_project(self) -> None:
        registered = self.register(products="product_analytics error_tracking session_replay")

        registration = AgentRegistration.objects.unscoped().get(id=registered["registration_id"].removeprefix("reg_"))
        team = Team.objects.get(pk=registration.team_id)
        self.assertEqual(registered["project"]["api_token"], team.api_token)
        self.assertEqual(registered["pre_claim_scopes"], list(PRE_CLAIM_SCOPES))
        self.assertNotEqual(registration.claim_token_hash, registered["claim_token"])
        self.assertIsNotNone(registration.operator_terms_accepted_at)
        self.assertFalse(OrganizationMembership.objects.filter(organization_id=registration.organization_id).exists())
        usage = Organization.objects.get(pk=registration.organization_id).usage or {}
        self.assertEqual(usage["events"]["limit"], UNCLAIMED_DAILY_LIMITS["events"])
        self.assertTrue(team.anonymize_ips)
        self.assertTrue(team.autocapture_exceptions_opt_in)
        self.assertFalse(team.session_recording_opt_in)
        self.assertEqual(
            {result["product"]: result["status"] for result in registered["products"]},
            {
                "product_analytics": "intent_recorded",
                "error_tracking": "enabled",
                "session_replay": "capability_requires_claim",
            },
        )
        self.assertEqual(
            set(ProductIntent.objects.filter(team=team).values_list("product_type", flat=True)),
            {"product_analytics", "error_tracking"},
        )

    @parameterized.expand(
        [
            ("terms_not_accepted", {"terms_accepted": False}, "terms_not_accepted"),
            ("another_region", {"region": "eu"}, "region_mismatch"),
            ("unknown_product", {"products": "not_a_product"}, "invalid_request"),
        ]
    )
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_registration_refuses(self, _name: str, fields: dict[str, Any], error: str) -> None:
        response = self.post_registration(**fields)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.content)
        self.assertEqual(response.json()["error"], error)
        self.assertFalse(AgentRegistration.objects.unscoped().exists())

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
        token_auth = f"Bearer {access_token.token}"
        self.assertEqual(token_client.get(f"/api/projects/{team.id}/", HTTP_AUTHORIZATION=token_auth).status_code, 200)
        self.assertEqual(
            token_client.get(f"/api/projects/{self.team.id}/", HTTP_AUTHORIZATION=token_auth).status_code, 403
        )
        self.assertEqual(token_client.get("/api/users/@me/", HTTP_AUTHORIZATION=token_auth).status_code, 403)

        revoked = self.agent.get("/api/agent_registration/status/", HTTP_AUTHORIZATION=f"Bearer {pre_claim_token}")
        self.assertEqual(revoked.status_code, status.HTTP_401_UNAUTHORIZED)

        post_claim_exchange = self.exchange(claimed.json()["identity_assertion"])
        self.assertEqual(post_claim_exchange.status_code, status.HTTP_200_OK, post_claim_exchange.content)
        self.assertEqual(OAuthAccessToken.objects.get(token=post_claim_exchange.json()["access_token"]).user, self.user)

    @parameterized.expand(
        [
            ("too_many_wrong_codes", None, True, "Too many wrong codes"),
            ("another_person_named", "someone-else@example.com", True, "Log in with that account"),
            ("terms_not_accepted", None, False, "Accept the terms"),
        ]
    )
    def test_claim_page_refuses(self, name: str, email: str | None, terms_accepted: bool, message: str) -> None:
        registered = self.register()
        attempt = self.start_claim(registered, email=email)
        wrong_code = f"{(int(attempt['user_code']) + 1) % 10**tokens.USER_CODE_DIGITS:06d}"
        if name == "too_many_wrong_codes":
            for _ in range(5):
                self.submit_claim_page(attempt, wrong_code)

        response = self.submit_claim_page(attempt, attempt["user_code"], terms_accepted=terms_accepted)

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
            ("per_ip", "1/hour", 100, 100, "127.0.0.1", "rate_limited"),
            ("per_ip_other_address", "1/hour", 100, 100, "10.0.0.2", None),
            ("global", "100/hour", 1, 100, "10.0.0.2", "rate_limited"),
            ("unclaimed_per_ip", "100/hour", 100, 1, "127.0.0.1", "too_many_unclaimed_projects"),
            ("unclaimed_other_address", "100/hour", 100, 1, "10.0.0.2", None),
        ]
    )
    def test_registration_is_limited(
        self,
        _name: str,
        ip_rate: str,
        global_limit: int,
        max_unclaimed: int,
        second_address: str,
        error: str | None,
    ) -> None:
        with (
            patch.object(AgentRegistrationIPThrottle, "rate", ip_rate),
            override_settings(
                AGENT_REGISTRATION_GLOBAL_HOURLY_LIMIT=global_limit,
                AGENT_REGISTRATION_MAX_UNCLAIMED_PER_IP=max_unclaimed,
            ),
        ):
            self.register()
            response = self.post_registration(remote_addr=second_address)

        if error is None:
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        else:
            self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS, response.content)
            self.assertEqual(response.json()["error"], error)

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


class TestAnonymousAgentRegistrationDisabled(AgentRegistrationTestCase):
    def test_token_endpoint_ignores_registrations_while_the_flag_is_off(self) -> None:
        response = self.post_registration()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(AgentRegistration.objects.unscoped().exists())


@override_settings(AGENT_ANONYMOUS_REGISTRATION_ENABLED=True)
class TestAgentRegistrationStatus(ClickhouseTestMixin, AgentRegistrationTestCase):
    @covers_authentication(AgentRegistrationAuthentication)
    def test_status_reports_the_registered_projects_events_and_claim_state(self) -> None:
        registered = self.register()
        team = Team.objects.get(api_token=registered["project"]["api_token"])
        _create_event(team=team, event="$pageview", distinct_id="visitor")
        _create_event(team=team, event="signup_completed", distinct_id="visitor")
        _create_event(team=self.team, event="another_projects_event", distinct_id="visitor")
        flush_persons_and_events()
        auth = f"Bearer {self.pre_claim_token(registered)}"

        before_claim = self.agent.get("/api/agent_registration/status/", HTTP_AUTHORIZATION=auth)
        self.start_claim(registered)
        during_claim = self.agent.get("/api/agent_registration/status/", HTTP_AUTHORIZATION=auth)

        self.assertEqual(before_claim.status_code, status.HTTP_200_OK, before_claim.content)
        self.assertEqual(before_claim.json()["project"]["api_token"], team.api_token)
        self.assertEqual(before_claim.json()["events"]["count"], 2)
        self.assertEqual(before_claim.json()["events"]["recent_event_names"], ["$pageview", "signup_completed"])
        self.assertEqual(before_claim.json()["claim_state"], "none")
        self.assertEqual(during_claim.json()["claim_state"], "pending")
        self.assertEqual(
            self.agent.get(f"/api/projects/{team.id}/", HTTP_AUTHORIZATION=auth).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
