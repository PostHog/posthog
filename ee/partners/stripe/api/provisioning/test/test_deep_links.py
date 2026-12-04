from urllib.parse import parse_qs, urlparse

from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.caching.signed_provisioning_records import ProvisioningRecordType, set_signed_record
from posthog.models.oauth import OAuthRefreshToken, live_oauth_access_tokens, revoke_oauth_session
from posthog.test.normal_login import GOOGLE_SSO_SETTINGS, NormalLoginRequirement, require_normal_login

from ee.api.agentic_provisioning.test.base import UnreachableCache
from ee.partners.stripe.api.provisioning import DEEP_LINK_CACHE_KEYS, DEEP_LINK_CACHE_PREFIX
from ee.partners.stripe.api.provisioning.constants import provisioning_cache
from ee.partners.stripe.api.provisioning.test.base import BASE_PATH, StripeProvisioningTestBase

DEEP_LINKS_URL = f"{BASE_PATH}/provisioning/deep_links"
LOGIN_URL = f"{BASE_PATH}/login"


class TestDeepLinks(StripeProvisioningTestBase):
    def _cache_deep_link_token(self, token: str, *, hashed_key: bool = False) -> None:
        self._get_bearer_token()
        connection = OAuthRefreshToken.objects.get(user=self.user, application=self.stripe_app, revoked__isnull=True)
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.STRIPE_DEEP_LINK,
            DEEP_LINK_CACHE_KEYS.for_token(token) if hashed_key else f"{DEEP_LINK_CACHE_PREFIX}{token}",
            {
                "application_id": str(self.stripe_app.id),
                "token_family": str(connection.token_family),
                "user_id": self.user.id,
                "team_id": self.team.id,
            },
            timeout=600,
        )

    def test_bearer_without_a_live_connection_mints_no_link(self):
        token = self._get_bearer_token()
        OAuthRefreshToken.objects.filter(user=self.user, application=self.stripe_app).update(revoked=timezone.now())
        res = self._post_signed_with_bearer(DEEP_LINKS_URL, data={"purpose": "dashboard"}, token=token)
        assert res.status_code == 401

    @parameterized.expand([("reconnect", False), ("refresh", True)])
    def test_link_logs_in_only_while_the_connection_that_minted_it_lives(self, change: str, logs_in: bool) -> None:
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        tokens = self._request_bearer_token().json()
        minted = self._post_signed_with_bearer(
            DEEP_LINKS_URL, data={"purpose": "dashboard"}, token=tokens["access_token"]
        )
        link_token = parse_qs(urlparse(minted.json()["url"]).query)["token"][0]
        if change == "reconnect":
            revoke_oauth_session(
                access_token=live_oauth_access_tokens(self.user).filter(application=self.stripe_app).first()
            )
            self._get_bearer_token()
        else:
            refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
            res = self._post_signed(
                f"{BASE_PATH}/oauth/token", refresh, content_type="application/x-www-form-urlencoded"
            )
            assert res.status_code == 200
        self.client.logout()

        res = self.client.get(f"{LOGIN_URL}?token={link_token}")

        assert res["Location"] == (f"/project/{self.team.id}" if logs_in else "/?error=expired_or_invalid_token")
        assert ("_auth_user_id" in self.client.session) is logs_in

    def test_malformed_token_is_rejected_without_a_cache_read(self):
        with patch("ee.partners.stripe.api.provisioning.login.provisioning_cache", UnreachableCache()):
            res = self.client.get(f"{LOGIN_URL}?token={'a' * 129}")
        assert res["Location"] == "/?error=expired_or_invalid_token"

    @parameterized.expand(
        [
            ("without_slash", LOGIN_URL, False),
            ("with_slash", f"{LOGIN_URL}/", False),
            ("extra_slashes", f"{BASE_PATH}//login//", False),
            ("hashed_key", LOGIN_URL, True),
        ]
    )
    def test_login_link_spends_the_token(self, _name: str, login_url: str, hashed_key: bool) -> None:
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_login_token", hashed_key=hashed_key)
        res = self.client.get(f"{login_url}?token=stripe_login_token")
        assert res.status_code == 302
        assert res["Location"].startswith(f"/project/{self.team.id}")
        assert all(cache.get(key) is None for key in DEEP_LINK_CACHE_KEYS.lookups("stripe_login_token"))

    @parameterized.expand([("HEAD",), ("OPTIONS",)])
    def test_request_that_is_not_a_get_leaves_the_link_unspent(self, method: str) -> None:
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_prefetched_token")
        self.client.generic(method, f"{LOGIN_URL}/?token=stripe_prefetched_token")
        res = self.client.get(f"{LOGIN_URL}?token=stripe_prefetched_token")
        assert res["Location"] == f"/project/{self.team.id}"

    def test_link_from_a_disconnected_app_is_refused(self):
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_disconnected_token")
        revoke_oauth_session(
            access_token=live_oauth_access_tokens(self.user).filter(application=self.stripe_app).first()
        )
        res = self.client.get(f"{LOGIN_URL}?token=stripe_disconnected_token")
        assert res["Location"] == "/?error=expired_or_invalid_token"
        assert "_auth_user_id" not in self.client.session

    def test_link_whose_cached_record_was_rewritten_logs_nobody_in(self):
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_rewritten_token")
        key = f"{DEEP_LINK_CACHE_PREFIX}stripe_rewritten_token"
        provisioning_cache.set(key, {**provisioning_cache.get(key), "path": "/settings/user"}, timeout=600)

        res = self.client.get(f"{LOGIN_URL}?token=stripe_rewritten_token")

        assert res["Location"] == "/?error=expired_or_invalid_token"
        assert "_auth_user_id" not in self.client.session

    def test_disconnect_after_the_link_checks_still_stops_the_login(self):
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_racing_disconnect_token")

        def disconnect_the_app(*_args: object, **_kwargs: object) -> bool:
            app_token = live_oauth_access_tokens(self.user).filter(application=self.stripe_app).first()
            revoke_oauth_session(access_token=app_token)
            return False

        with patch("ee.partners.stripe.api.provisioning.login.account_refused", side_effect=disconnect_the_app):
            res = self.client.get(f"{LOGIN_URL}?token=stripe_racing_disconnect_token")
        assert res["Location"] == "/?error=expired_or_invalid_token"
        assert "_auth_user_id" not in self.client.session

    def test_failed_link_read_keeps_the_token_out_of_the_error_report(self):
        with (
            patch("ee.partners.stripe.api.provisioning.login.provisioning_cache", UnreachableCache()),
            patch("ee.partners.stripe.api.provisioning.login.capture_exception") as capture,
        ):
            res = self.client.get(f"{LOGIN_URL}?token=unspent_login_token")
        assert res["Location"] == "/?error=service_unavailable"
        capture.assert_called_once()
        assert "unspent_login_token" not in str(capture.call_args)

    def test_deep_link_logs_the_user_in_via_agentic_login(self):
        token = self._get_bearer_token()
        res = self._post_signed_with_bearer(
            DEEP_LINKS_URL, data={"purpose": "dashboard", "path": f"/project/{self.team.id}/insights"}, token=token
        )
        assert res.status_code == 200
        body = res.json()
        assert body["purpose"] == "dashboard"
        assert body["expires_at"]
        assert f"team_id={self.team.id}" in body["url"]
        assert "/api/partners/stripe/login?token=" in body["url"]

        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self.client.logout()

        deep_link_token = parse_qs(urlparse(body["url"]).query)["token"][0]
        assert provisioning_cache.get(DEEP_LINK_CACHE_KEYS.legacy_key(deep_link_token)) is None
        login = self.client.get(f"/api/partners/stripe/login?token={deep_link_token}")
        assert login.status_code == 302
        assert login["Location"] == f"/project/{self.team.id}/insights"

        me = self.client.get("/api/users/@me/")
        assert me.status_code == 200
        assert me.json()["email"] == self.user.email

    @parameterized.expand(
        [
            ("false", False),
            ("null_legacy", None),
        ]
    )
    @patch("ee.partners.stripe.api.provisioning.login.email_verification_code_verifier.send_code")
    def test_unverified_user_lands_on_verify_email_with_a_reason(self, _name, verified_value, _mock_send_code):
        self.user.is_email_verified = verified_value
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_unverified_token")

        res = self.client.get(f"{LOGIN_URL}?token=stripe_unverified_token")

        assert res.status_code == 302
        assert res["Location"] == f"/verify_email/{self.user.uuid}?reason=stripe_deep_link"

    @patch(
        "ee.partners.stripe.api.provisioning.login.email_verification_code_verifier.send_code",
        side_effect=Exception("smtp down"),
    )
    def test_failed_verification_email_is_flagged_to_the_page(self, _mock_send_code):
        self.user.is_email_verified = False
        self.user.save(update_fields=["is_email_verified"])
        self._cache_deep_link_token("stripe_send_failure_token")

        res = self.client.get(f"{LOGIN_URL}?token=stripe_send_failure_token")

        assert res.status_code == 302
        assert res["Location"] == f"/verify_email/{self.user.uuid}?reason=stripe_deep_link&email_sent=false"

    def test_blocked_account_lands_on_login_without_a_session(self):
        self.client.logout()
        self._cache_deep_link_token("stripe_blocked_token")
        with patch("ee.partners.stripe.api.provisioning.login.account_refused", return_value=True):
            res = self.client.get(f"{LOGIN_URL}?token=stripe_blocked_token")
        assert res.status_code == 302
        assert res["Location"] == "/login?error_code=access_blocked"
        assert self.client.get("/api/users/@me/").status_code == 401

    @parameterized.expand([(requirement,) for requirement in NormalLoginRequirement])
    @override_settings(**GOOGLE_SSO_SETTINGS)
    def test_user_who_needs_normal_login_lands_on_login_without_a_session(self, requirement: NormalLoginRequirement):
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        require_normal_login(self.user, self.organization, requirement)
        self.client.logout()
        self._cache_deep_link_token("stripe_normal_login_token")

        res = self.client.get(f"{LOGIN_URL}?token=stripe_normal_login_token")

        assert res.status_code == 302
        assert res["Location"] == f"/login?next=%2Fproject%2F{self.team.id}"
        assert "_auth_user_id" not in self.client.session
        assert self.client.get("/api/users/@me/").status_code == 401

    def test_deep_link_refused_when_an_access_rule_blocks_the_account(self):
        token = self._get_bearer_token()
        with patch("ee.partners.stripe.api.provisioning.authentication.account_refused", return_value=True):
            res = self._post_signed_with_bearer(DEEP_LINKS_URL, data={"purpose": "dashboard"}, token=token)
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "forbidden"
        assert "access_blocked" in res.json()["error"]["message"]

    def test_deep_link_refused_when_the_application_cannot_issue_them(self):
        self.stripe_app.update_provisioning(can_issue_deep_links=False)
        token = self._get_bearer_token()

        res = self._post_signed_with_bearer(DEEP_LINKS_URL, data={"purpose": "dashboard"}, token=token)

        assert res.status_code == 403
        assert res.json()["error"]["code"] == "deep_links_not_enabled"

    @parameterized.expand(
        [
            ("absolute_url", "https://evil.example.com/phish"),
            ("protocol_relative", "//evil.example.com"),
            ("backslash_host", "/\\evil.example.com"),
        ]
    )
    def test_unsafe_paths_rejected(self, _name, path):
        token = self._get_bearer_token()
        res = self._post_signed_with_bearer(DEEP_LINKS_URL, data={"path": path}, token=token)
        assert res.status_code == 400
        assert res.json()["error"] == {
            "code": "invalid_path",
            "message": "path must be a relative in-app path beginning with a single '/'",
        }
