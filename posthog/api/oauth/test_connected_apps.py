import uuid
from datetime import timedelta
from typing import Literal

import time_machine
from posthog.test.base import APIBaseTest

from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.test import APIClient

from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthGrant, OAuthRefreshToken
from posthog.models.organization import Organization
from posthog.models.organization_provisioning import OrganizationProvisioning
from posthog.models.user import User


@time_machine.travel("2024-06-15T12:00:00Z", tick=False)
class TestConnectedAppsViewSet(APIBaseTest):
    def _create_app(self, name: str = "Test App", **kwargs) -> OAuthApplication:
        return OAuthApplication.objects.create(
            name=name,
            redirect_uris="https://example.com/callback",
            organization=self.organization,
            user=self.user,
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            algorithm="RS256",
            **kwargs,
        )

    def _create_token(
        self,
        app: OAuthApplication,
        user: User | None = None,
        scope: str = "read write",
        expires_hours: int = 1,
    ) -> OAuthAccessToken:
        return OAuthAccessToken.objects.create(
            user=user or self.user,
            application=app,
            token=f"test-token-{OAuthAccessToken.objects.count()}",
            scope=scope,
            expires=timezone.now() + timedelta(hours=expires_hours),
        )

    def _create_refresh_token(
        self,
        app: OAuthApplication,
        access_token: OAuthAccessToken | None = None,
        revoked: bool = False,
    ) -> OAuthRefreshToken:
        return OAuthRefreshToken.objects.create(
            user=self.user,
            application=app,
            token=f"test-refresh-token-{OAuthRefreshToken.objects.count()}",
            access_token=access_token,
            revoked=timezone.now() if revoked else None,
        )

    def test_list_returns_apps_with_active_tokens(self):
        app = self._create_app("Claude Code", logo_uri="https://example.com/logo.png")
        self._create_token(app)

        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 1
        data = response.json()[0]
        assert data["id"] == str(app.id)
        assert data["name"] == "Claude Code"
        assert data["logo_uri"] == "https://example.com/logo.png"
        assert set(data["scopes"]) == {"read", "write"}
        assert "authorized_at" in data

    def test_list_excludes_expired_tokens(self):
        app = self._create_app()
        self._create_token(app, expires_hours=-1)

        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 0

    @parameterized.expand(
        [
            ("live_refresh_token", False, True),
            ("revoked_refresh_token", True, False),
        ]
    )
    def test_list_keys_on_live_refresh_tokens_not_only_access_tokens(
        self, _name: str, revoked: bool, expected_listed: bool
    ):
        app = self._create_app()
        access_token = self._create_token(app, scope="read write", expires_hours=-1)
        self._create_refresh_token(app, access_token=access_token, revoked=revoked)

        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        if not expected_listed:
            assert response.json() == []
            return
        assert len(response.json()) == 1
        assert response.json()[0]["id"] == str(app.id)
        assert set(response.json()[0]["scopes"]) == {"read", "write"}

    def test_list_excludes_other_users_tokens(self):
        other_user = User.objects.create_and_join(self.organization, "other@example.com", "password")
        app = self._create_app()
        self._create_token(app, user=other_user)

        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 0

    def test_list_groups_multiple_tokens_per_app(self):
        app = self._create_app()
        self._create_token(app, scope="read")
        self._create_token(app, scope="write")

        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 1
        assert set(response.json()[0]["scopes"]) == {"read", "write"}

    def test_list_returns_multiple_apps(self):
        app1 = self._create_app("App One")
        app2 = self._create_app("App Two")
        self._create_token(app1)
        self._create_token(app2)

        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == 2

    @parameterized.expand(
        [
            (
                "unverified_partner_that_set_up_the_users_org",
                {"is_provisioning_partner": True},
                "own",
                {"is_verified": False, "is_first_party": False, "requires_access_confirmation": True},
            ),
            (
                "verified_partner",
                {"is_provisioning_partner": True, "is_verified": True},
                "own",
                {"is_verified": True, "is_first_party": False, "requires_access_confirmation": False},
            ),
            (
                "first_party_partner",
                {"is_provisioning_partner": True, "is_first_party": True},
                "own",
                {"is_verified": False, "is_first_party": True, "requires_access_confirmation": False},
            ),
            (
                "partner_switched_off_after_setting_up_the_users_org",
                {"is_provisioning_partner": False},
                "own",
                {"requires_access_confirmation": True},
            ),
            (
                "partner_the_user_authorized_directly",
                {"is_provisioning_partner": True, "provisioning": {"can_create_accounts": True}},
                None,
                {"requires_access_confirmation": False},
            ),
            (
                "partner_that_set_up_another_org",
                {"is_provisioning_partner": True},
                "other",
                {"requires_access_confirmation": False},
            ),
        ]
    )
    def test_list_shows_trust_flags(
        self,
        _name: str,
        app_kwargs: dict,
        provisioned_org: Literal["own", "other"] | None,
        expected_flags: dict[str, bool],
    ):
        app = self._create_app(**app_kwargs)
        self._create_token(app)
        if provisioned_org is not None:
            OrganizationProvisioning.objects.create(
                organization=self.organization
                if provisioned_org == "own"
                else Organization.objects.create(name="Someone else's org"),
                partner=OrganizationProvisioning.Partner.PROVISIONING_API,
                application=app,
            )

        response = self.client.get("/api/oauth/connected-apps/")

        data = response.json()[0]
        assert {flag: data[flag] for flag in expected_flags} == expected_flags

    @parameterized.expand(
        [
            ("dynamic_client_registration", {"is_dcr_client": True}, True),
            ("client_id_metadata_document", {"client_id": "https://agent.example.com/oauth/client.json"}, True),
            ("registered_by_posthog", {}, False),
        ]
    )
    def test_list_shows_verified_first_party_and_self_registered_flags(
        self, _name: str, app_kwargs: dict, is_self_registered: bool
    ):
        app = self._create_app(is_verified=True, is_first_party=True, **app_kwargs)
        self._create_token(app)

        response = self.client.get("/api/oauth/connected-apps/")

        data = response.json()[0]
        assert data["is_verified"] is True
        assert data["is_first_party"] is True
        assert data["is_self_registered"] is is_self_registered

    def test_revoke_deletes_all_tokens_for_app(self):
        app = self._create_app()
        self._create_token(app)
        self._create_token(app, scope="admin")

        response = self.client.post(f"/api/oauth/connected-apps/{app.id}/revoke/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert OAuthAccessToken.objects.filter(user=self.user, application=app).count() == 0

    def test_revoke_also_revokes_refresh_tokens(self):
        app = self._create_app()
        access_token = self._create_token(app)
        OAuthRefreshToken.objects.create(
            user=self.user,
            application=app,
            token="refresh-token-1",
            access_token=access_token,
        )

        self.client.post(f"/api/oauth/connected-apps/{app.id}/revoke/")

        assert OAuthRefreshToken.objects.filter(user=self.user, application=app, revoked__isnull=True).count() == 0

    def test_revoke_also_deletes_grants(self):
        app = self._create_app()
        self._create_token(app)
        OAuthGrant.objects.create(
            user=self.user,
            application=app,
            redirect_uri="https://example.com/callback",
            expires=timezone.now() + timedelta(hours=1),
            scope="read",
            code_challenge="test_challenge",
            code_challenge_method="S256",
        )

        self.client.post(f"/api/oauth/connected-apps/{app.id}/revoke/")

        assert OAuthGrant.objects.filter(user=self.user, application=app).count() == 0

    def test_pending_provisioning_connection(self):
        app = self._create_app()
        other_app = self._create_app("Other")
        for application, code, lifetime in [
            (app, "provisioning:pending", 300),
            (other_app, "provisioning:expired", -1),
            (other_app, "ordinary-code", 300),
        ]:
            OAuthGrant.objects.create(
                user=self.user,
                application=application,
                code=code,
                expires=timezone.now() + timedelta(seconds=lifetime),
                scope="project:read",
                code_challenge_method="S256",
            )

        response = self.client.get("/api/oauth/connected-apps/")
        assert [(row["id"], row["scopes"]) for row in response.json()] == [(str(app.pk), ["project:read"])]

        response = self.client.post(f"/api/oauth/connected-apps/{app.pk}/revoke/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not OAuthGrant.objects.filter(application=app).exists()
        assert OAuthGrant.objects.filter(application=other_app).count() == 2

    def test_revoke_succeeds_when_only_a_refresh_token_is_live(self):
        app = self._create_app()
        access_token = self._create_token(app, expires_hours=-1)
        refresh_token = self._create_refresh_token(app, access_token=access_token)

        response = self.client.post(f"/api/oauth/connected-apps/{app.id}/revoke/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists()

    def test_revoke_does_not_affect_other_users_tokens(self):
        other_user = User.objects.create_and_join(self.organization, "other@example.com", "password")
        app = self._create_app()
        self._create_token(app)
        self._create_token(app, user=other_user)

        self.client.post(f"/api/oauth/connected-apps/{app.id}/revoke/")

        assert OAuthAccessToken.objects.filter(user=other_user, application=app).count() == 1

    def test_revoke_nonexistent_app_returns_404(self):
        response = self.client.post(f"/api/oauth/connected-apps/{uuid.uuid4()}/revoke/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_revoke_app_with_no_active_tokens_returns_404(self):
        app = self._create_app()
        self._create_token(app, expires_hours=-1)

        response = self.client.post(f"/api/oauth/connected-apps/{app.id}/revoke/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_unauthenticated_request_is_rejected(self):
        unauthenticated_client = APIClient()
        response = unauthenticated_client.get("/api/oauth/connected-apps/")

        assert response.status_code in [status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN]

    def test_list_returns_empty_when_no_connected_apps(self):
        response = self.client.get("/api/oauth/connected-apps/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == []
