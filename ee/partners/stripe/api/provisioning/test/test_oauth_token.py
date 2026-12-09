import time
import base64
import hashlib
import secrets
from contextlib import AbstractContextManager, nullcontext
from urllib.parse import urlencode

from unittest.mock import patch

from django.utils import timezone

from django_otp.plugins.otp_totp.models import TOTPDevice
from parameterized import parameterized

from posthog.constants import AvailableFeature
from posthog.models.oauth import OAuthAccessToken, OAuthGrant, OAuthRefreshToken, revoke_oauth_session
from posthog.models.organization import OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.team.team_provisioning_config import TeamProvisioningConfig
from posthog.models.user import User
from posthog.models.utils import generate_random_oauth_refresh_token

from products.access_control.backend.models.access_control import AccessControl

from ee.api.agentic_provisioning.test.base import ConcurrentRedeemAfterRead, UnreachableCache
from ee.partners.stripe.api.provisioning.test.base import (
    BASE_PATH,
    HMAC_SECRET,
    StripeProvisioningTestBase,
    compute_signature,
)

TOKEN_URL = f"{BASE_PATH}/oauth/token"
VIEWS = "ee.partners.stripe.api.provisioning.views"


class TestOAuthToken(StripeProvisioningTestBase):
    def _post_token(self, params: dict, signed: bool = True):
        body = urlencode(params).encode()
        headers = {"api-version": "0.1d"}
        if signed:
            ts = int(time.time())
            headers["stripe-signature"] = f"t={ts},v1={compute_signature(HMAC_SECRET, ts, body)}"
        return self.client.post(TOKEN_URL, data=body, content_type="application/x-www-form-urlencoded", headers=headers)

    def test_authorization_code_exchange(self):
        code_data = self._seed_auth_code("code_happy")
        res = self._post_token({"grant_type": "authorization_code", "code": "code_happy"})
        assert res.status_code == 200
        assert not OAuthGrant.objects.filter(pk=code_data["grant_id"]).exists()
        data = res.json()
        assert data["token_type"] == "bearer"
        assert data["access_token"].startswith("pha_")
        assert data["refresh_token"].startswith("phr_")
        assert data["expires_in"] == 365 * 24 * 3600
        assert data["account"]["id"] == str(self.organization.id)
        assert data["account"]["payment_credentials"] == "orchestrator"
        assert any(team["id"] == self.team.id for team in data["account"]["available_teams"])

    def test_auth_code_is_single_use(self):
        self._seed_auth_code("code_once")
        assert self._post_token({"grant_type": "authorization_code", "code": "code_once"}).status_code == 200
        res = self._post_token({"grant_type": "authorization_code", "code": "code_once"})
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_grant"

    @parameterized.expand([("oversized", "a" * 129), ("not_url_safe", "abc$def")])
    def test_malformed_code_is_rejected_without_a_cache_read(self, _name, code):
        region_proxy = "ee.partners.stripe.api.provisioning.region_proxy"
        with (
            patch(f"{region_proxy}.get_instance_region", return_value="US"),
            patch(f"{region_proxy}.provisioning_cache", UnreachableCache()),
            patch(f"{region_proxy}.requests.request", side_effect=AssertionError("forwarded to the other region")),
            patch("ee.partners.stripe.api.provisioning.views.provisioning_cache", UnreachableCache()),
        ):
            res = self._post_token({"grant_type": "authorization_code", "code": code})
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_grant"

    def test_auth_code_redeemed_by_a_concurrent_request_mints_nothing(self):
        self._seed_auth_code("code_raced")
        tokens_before = OAuthAccessToken.objects.count()
        with patch("ee.partners.stripe.api.provisioning.views.provisioning_cache", ConcurrentRedeemAfterRead()):
            res = self._post_token({"grant_type": "authorization_code", "code": "code_raced"})
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_grant"
        assert OAuthAccessToken.objects.count() == tokens_before

    def test_pkce_code_redeemable_with_verifier_and_no_signature(self):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
        self._seed_auth_code("code_pkce", code_challenge=challenge, code_challenge_method="S256")
        res = self._post_token(
            {"grant_type": "authorization_code", "code": "code_pkce", "code_verifier": verifier}, signed=False
        )
        assert res.status_code == 200
        assert res.json()["access_token"].startswith("pha_")

    @parameterized.expand(
        [
            ("unsupported_grant", {"grant_type": "password"}, True, 400, "unsupported_grant_type"),
            ("missing_code", {"grant_type": "authorization_code"}, True, 400, "invalid_request"),
            ("unknown_code", {"grant_type": "authorization_code", "code": "nope"}, True, 400, "invalid_grant"),
            ("missing_refresh_token", {"grant_type": "refresh_token"}, True, 400, "invalid_request"),
            (
                "unknown_refresh_token",
                {"grant_type": "refresh_token", "refresh_token": "phr_x"},
                True,
                400,
                "invalid_grant",
            ),
        ]
    )
    def test_rejected_grants(self, _name, params, signed, status, error):
        res = self._post_token(params, signed=signed)
        assert res.status_code == status
        assert res.json()["error"] == error

    def test_unsigned_non_pkce_code_requires_authentication(self):
        self._seed_auth_code("code_unsigned")
        res = self._post_token({"grant_type": "authorization_code", "code": "code_unsigned"}, signed=False)
        assert res.status_code == 401
        assert res.json() == {"error": "invalid_request", "error_description": "Authentication required"}

    def test_pkce_code_requires_verifier(self):
        self._seed_auth_code("code_pkce_only", code_challenge="a" * 43, code_challenge_method="S256")
        res = self._post_token({"grant_type": "authorization_code", "code": "code_pkce_only"}, signed=False)
        assert res.status_code == 401
        assert res.json()["error_description"] == "code_verifier is required for PKCE"

    def test_requested_scopes_are_granted_without_ceiling(self):
        # No scope ceiling in this namespace: whatever the code requests is granted.
        self._seed_auth_code("code_wide", scopes=["query:read", "project:read"])
        res = self._post_token({"grant_type": "authorization_code", "code": "code_wide"})
        assert res.status_code == 200
        token = OAuthAccessToken.objects.get(token=res.json()["access_token"])
        assert set(token.scope.split()) == {"query:read", "project:read"}

    def test_sessions_revoked_fails_closed_for_codes_without_issued_at(self):
        self.stripe_app.sessions_revoked_at = timezone.now()
        self.stripe_app.save(update_fields=["sessions_revoked_at"])
        self._seed_auth_code("code_revoked", issued_at=None)
        res = self._post_token({"grant_type": "authorization_code", "code": "code_revoked"})
        assert res.status_code == 400
        assert res.json() == {
            "error": "invalid_grant",
            "error_description": "Application sessions were revoked; re-authorize.",
        }

    @parameterized.expand(
        [
            ("code_before_disconnect", 400),
            ("code_after_disconnect", 200),
            ("disconnect_during_lock_wait", 400),
            ("different_application", 200),
            ("different_user", 200),
        ]
    )
    def test_code_exchange_against_user_disconnect(self, order: str, expected_status: int) -> None:
        refresh = OAuthRefreshToken.objects.get(token=self._request_bearer_token().json()["refresh_token"])
        if order == "code_after_disconnect":
            revoke_oauth_session(refresh_token=refresh)
        self._seed_auth_code("code_pending")
        lock_wait: AbstractContextManager[object] = nullcontext()
        if order == "disconnect_during_lock_wait":
            lock_wait = patch(
                f"{VIEWS}.lock_oauth_connection", side_effect=lambda **_: revoke_oauth_session(refresh_token=refresh)
            )
        elif order == "different_application":
            refresh.application = self._create_other_partner_app()
            refresh.save(update_fields=["application"])
            revoke_oauth_session(refresh_token=refresh)
        elif order == "different_user":
            refresh.user = User.objects.create_and_join(self.organization, "other-user@example.com", None)
            refresh.save(update_fields=["user"])
            revoke_oauth_session(refresh_token=refresh)
        elif order == "code_before_disconnect":
            revoke_oauth_session(refresh_token=refresh)
        with lock_wait:
            res = self._post_token({"grant_type": "authorization_code", "code": "code_pending"})
        assert res.status_code == expected_status, res.content
        if expected_status == 400:
            assert res.json() == {
                "error": "invalid_grant",
                "error_description": "The connection was revoked; re-authorize.",
            }

    def test_refresh_token_rotation(self):
        first = self._request_bearer_token().json()
        res = self._post_token({"grant_type": "refresh_token", "refresh_token": first["refresh_token"]})
        assert res.status_code == 200
        rotated = res.json()
        assert rotated["access_token"] != first["access_token"]
        assert rotated["refresh_token"] != first["refresh_token"]
        assert rotated["access_token"].startswith("pha_")

        # The rotated-out refresh token is revoked, and the old access token is gone.
        replay = self._post_token({"grant_type": "refresh_token", "refresh_token": first["refresh_token"]})
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"
        detail = self._get_signed_with_bearer(
            f"{BASE_PATH}/provisioning/resources/{self.team.id}", token=first["access_token"]
        )
        assert detail.status_code == 401

    @parameterized.expand([("issued", False), ("stored_in_id_order", True)])
    def test_consented_team_stays_first_across_refreshes_when_a_lower_id_team_is_provisioned(
        self, _name: str, stored_in_id_order: bool
    ) -> None:
        TeamProvisioningConfig.objects.update_or_create(
            team=self.team, defaults={"stripe_project_id": "proj_earlier", "application": self.stripe_app}
        )
        consented = Team.objects.create_with_data(
            initiating_user=self.user, organization=self.organization, name="Consented"
        )
        self._seed_auth_code("code_consented", team_id=consented.id)

        tokens = self._post_token({"grant_type": "authorization_code", "code": "code_consented"}).json()
        if stored_in_id_order:
            OAuthRefreshToken.objects.filter(token=tokens["refresh_token"]).update(
                scoped_teams=[self.team.id, consented.id]
            )
        for _ in range(2):
            res = self._post_token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})
            assert res.status_code == 200, res.content
            tokens = res.json()

        access_token = OAuthAccessToken.objects.get(token=tokens["access_token"])
        assert access_token.scoped_teams == [consented.id, self.team.id]
        res = self._post_signed_with_bearer(f"{BASE_PATH}/provisioning/resources", token=tokens["access_token"])
        assert res.status_code == 200, res.content
        assert res.json()["id"] == str(consented.id)

    def test_available_teams_exclude_acl_restricted_teams(self):
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        restricted_team = Team.objects.create_with_data(
            initiating_user=self.user, organization=self.organization, name="Restricted team"
        )
        AccessControl.objects.create(
            team=restricted_team,
            access_level="none",
            resource="project",
            resource_id=str(restricted_team.id),
        )

        data = self._request_bearer_token().json()
        team_ids = [team["id"] for team in data["account"]["available_teams"]]
        assert self.team.id in team_ids
        assert restricted_team.id not in team_ids

    def test_code_bound_to_non_stripe_app_not_redeemable(self):
        other_app = self._create_other_partner_app()
        self._seed_auth_code("code_other_partner", partner_id=str(other_app.id))

        res = self._post_token({"grant_type": "authorization_code", "code": "code_other_partner"})
        assert res.status_code == 400
        assert res.json() == {
            "error": "invalid_grant",
            "error_description": "Authorization code was not issued for the Stripe Projects app",
        }

    def test_code_not_exchanged_once_the_account_enrolls_2fa(self):
        TOTPDevice.objects.create(user=self.user, name="default", confirmed=True)

        res = self._request_bearer_token()

        assert res.status_code == 400
        assert res.json()["error"] == "invalid_grant"
        assert not OAuthAccessToken.objects.filter(user=self.user).exists()

    @parameterized.expand([("deactivated",), ("enrolled_totp_after_linking",)])
    def test_refresh_rejected_when_user_can_no_longer_get_a_token(self, change: str):
        first = self._request_bearer_token().json()

        if change == "deactivated":
            self.user.is_active = False
            self.user.save()
        else:
            TOTPDevice.objects.create(user=self.user, name="default", confirmed=True)

        res = self._post_token({"grant_type": "refresh_token", "refresh_token": first["refresh_token"]})
        assert res.status_code == 400
        assert res.json()["error"] == "invalid_grant"

    def test_refresh_token_from_non_stripe_app_not_rotatable(self):
        other_app = self._create_other_partner_app()
        refresh_value = generate_random_oauth_refresh_token(None)
        OAuthRefreshToken.objects.create(
            application=other_app, token=refresh_value, user=self.user, scoped_teams=[self.team.id]
        )

        res = self._post_token({"grant_type": "refresh_token", "refresh_token": refresh_value})
        assert res.status_code == 400
        assert res.json() == {
            "error": "invalid_grant",
            "error_description": "Refresh token was not issued for the Stripe Projects app",
        }
        # Rejected before any mutation: the token survives unrevoked.
        assert OAuthRefreshToken.objects.get(token=refresh_value).revoked is None

    def test_refresh_is_possession_only(self):
        first = self._request_bearer_token().json()
        res = self._post_token({"grant_type": "refresh_token", "refresh_token": first["refresh_token"]}, signed=False)
        assert res.status_code == 200
