from datetime import timedelta
from urllib.parse import quote

from posthog.test.base import APIBaseTest

from django.test import Client
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status

from posthog.models.oauth import OAuthApplication, OAuthGrant, OAuthRefreshToken
from posthog.models.organization import Organization
from posthog.models.team import Team
from posthog.models.user import User

SETUP_TAB_URL = "/oauth/setup?client_id=setup_tab_client"


class TestOAuthSetupTabPage(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.application = OAuthApplication.objects.create(
            name="Example Agent",
            client_id="setup_tab_client",
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
            logo_uri="https://example.com/logo.png",
        )

    def _connect(self, user: User, record: str) -> None:
        now = timezone.now()
        if record in ("grant", "expired_grant"):
            OAuthGrant.objects.create(
                application=self.application,
                user=user,
                code=f"setup-tab-code-{user.pk}",
                code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                code_challenge_method="S256",
                expires=now + timedelta(minutes=-5 if record == "expired_grant" else 5),
                redirect_uri="https://example.com/callback",
                scope="openid",
            )
        else:
            OAuthRefreshToken.objects.create(
                user=user,
                application=self.application,
                token=f"refresh-{user.pk}",
                revoked=now if record == "revoked_refresh_token" else None,
            )

    @parameterized.expand(
        [
            ("grant_waiting_for_the_code_exchange", "self", "grant", True),
            ("connection_after_the_code_exchange", "self", "refresh_token", True),
            ("another_persons_connection", "other", "grant", False),
            ("grant_that_expired_unused", "self", "expired_grant", False),
            ("connection_the_person_revoked", "self", "revoked_refresh_token", False),
        ]
    )
    def test_setup_tab_names_only_an_app_the_person_connected(
        self, _name: str, owner: str, record: str, expect_name: bool
    ) -> None:
        user = (
            self.user if owner == "self" else User.objects.create_and_join(self.organization, "other@example.com", None)
        )
        self._connect(user, record)

        response = self.client.get(SETUP_TAB_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.context["posthog_app_context"].get("oauth_setup_tab_application"),
            {"name": "Example Agent", "client_id": "setup_tab_client", "logo_uri": "https://example.com/logo.png"}
            if expect_name
            else None,
        )

    @parameterized.expand([("own_project", "own", True), ("project_in_another_organization", "other", False)])
    def test_setup_tab_names_only_a_project_the_person_can_open(
        self, _name: str, project_owner: str, expect_project: bool
    ) -> None:
        project = (
            self.team
            if project_owner == "own"
            else Team.objects.create(organization=Organization.objects.create(name="Other org"), name="Other project")
        )

        response = self.client.get(f"{SETUP_TAB_URL}&project_id={project.id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.context["posthog_app_context"].get("oauth_setup_tab_project"),
            {"id": project.id, "name": project.name, "organization_name": self.organization.name}
            if expect_project
            else None,
        )

    def test_setup_tab_ignores_a_project_id_that_is_not_an_integer(self) -> None:
        response = self.client.get(f"{SETUP_TAB_URL}&project_id={quote('²')}")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.context["posthog_app_context"].get("oauth_setup_tab_project"))

    def test_setup_tab_requires_a_signed_in_person(self) -> None:
        response = Client().get(SETUP_TAB_URL)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/login", response["Location"])
