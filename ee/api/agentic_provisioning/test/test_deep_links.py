from urllib.parse import parse_qs, urlparse

from unittest.mock import patch

from django.db import router
from django.test import override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.caching.signed_provisioning_records import ProvisioningRecordType, set_signed_record
from posthog.models.oauth import OAuthAccessToken, OAuthRefreshToken, live_oauth_access_tokens, revoke_oauth_session
from posthog.test.normal_login import GOOGLE_SSO_SETTINGS, NormalLoginRequirement, require_normal_login

from ee.api.agentic_provisioning.constants import DEEP_LINK_CACHE_KEYS, DEEP_LINK_CACHE_PREFIX, provisioning_cache
from ee.api.agentic_provisioning.test.base import ProvisioningTestBase, UnreachableCache


class TestDeepLinks(ProvisioningTestBase):
    def test_deep_link_returns_url(self):
        token = self._get_bearer_token()
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"purpose": "dashboard"},
            token=token,
        )
        assert res.status_code == 200
        data = res.json()
        assert data["purpose"] == "dashboard"
        assert "url" in data
        assert "expires_at" in data
        link_token = parse_qs(urlparse(data["url"]).query)["token"][0]
        assert provisioning_cache.get(DEEP_LINK_CACHE_KEYS.for_token(link_token)) is not None
        assert provisioning_cache.get(DEEP_LINK_CACHE_KEYS.legacy_key(link_token)) is None

    def test_deep_link_refused_when_an_access_rule_blocks_the_account(self):
        token = self._get_bearer_token()
        with patch("ee.api.agentic_provisioning.authentication.account_refused", return_value=True):
            res = self._post_with_bearer(
                "/api/agentic/provisioning/deep_links", data={"purpose": "dashboard"}, token=token
            )
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "access_blocked"

    def test_deep_link_url_contains_team_id(self):
        token = self._get_bearer_token()
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"purpose": "dashboard"},
            token=token,
        )
        url = res.json()["url"]
        assert f"team_id={self.team.id}" in url

    @patch("ee.api.agentic_provisioning.views.deep_links.capture_provisioning_event")
    def test_deep_link_capture_attributes_client(self, mock_capture_event):
        token = self._get_bearer_token()
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"purpose": "dashboard"},
            token=token,
        )
        assert res.status_code == 200

        success_calls = [
            call for call in mock_capture_event.call_args_list if call.args[:2] == ("deep_link_created", "success")
        ]
        assert len(success_calls) == 1
        partner = success_calls[0].kwargs["partner"]
        assert partner is not None
        assert partner.name == "Test Provisioning Partner"

    def test_bearer_without_a_live_connection_mints_no_link(self):
        token = self._get_bearer_token()
        OAuthRefreshToken.objects.filter(user=self.user, application=self.partner).update(revoked=timezone.now())
        res = self._post_with_bearer("/api/agentic/provisioning/deep_links", data={"purpose": "dashboard"}, token=token)
        assert res.status_code == 401

    def test_deep_link_missing_bearer_returns_401(self):
        res = self._post_api("/api/agentic/provisioning/deep_links", data={"purpose": "dashboard"})
        assert res.status_code == 401

    def test_deep_link_denied_when_partner_not_allowed(self):
        token = self._get_bearer_token()
        self.partner.update_provisioning(can_issue_deep_links=False)
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"purpose": "dashboard"},
            token=token,
        )
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "deep_links_not_enabled"

    def test_outstanding_token_of_unflagged_partner_rejected(self):
        token = self._get_bearer_token()
        self.partner.is_provisioning_partner = False
        self.partner.save(update_fields=["is_provisioning_partner"])
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"purpose": "dashboard"},
            token=token,
        )
        assert res.status_code == 401

    def test_deep_link_with_path_redirects_there(self):
        token = self._get_bearer_token()
        target = f"/project/{self.team.id}/replay/019e6d10-c3b0-7000-8000-000000000000"
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"path": target},
            token=token,
        )
        assert res.status_code == 200

        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])

        login_token = res.json()["url"].split("token=")[1].split("&")[0]
        login_res = self.client.get(f"/agentic/login?token={login_token}")
        assert login_res.status_code == 302
        assert login_res["Location"] == target

    @parameterized.expand(
        [
            ("protocol_relative", "//evil.com"),
            ("absolute_url", "https://evil.com/steal"),
            ("backslash_host", "/\\evil.com"),
            ("javascript_scheme", "javascript:alert(1)"),
            ("not_rooted", "project/123/insights"),
            ("crlf_header_injection", "/project/1\r\nLocation: https://evil.com"),
            ("newline", "/project/1\nreplay"),
            ("tab", "/project/1\treplay"),
            ("space", "/project/1 replay"),
            ("null_byte", "/project/1\x00"),
        ]
    )
    def test_deep_link_rejects_unsafe_path(self, _name: str, path: str):
        token = self._get_bearer_token()
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links",
            data={"path": path},
            token=token,
        )
        assert res.status_code == 400
        assert res.json()["error"]["code"] == "invalid_path"


class TestAgenticLogin(ProvisioningTestBase):
    def setUp(self):
        super().setUp()
        # Default test user is is_email_verified=None; happy-path tests in this class
        # assume a verified user. Unverified scenarios opt in explicitly.
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])
        self._get_bearer_token()

    def _link_record(self, **fields: object) -> dict[str, object]:
        connection = OAuthRefreshToken.objects.get(user=self.user, application=self.partner, revoked__isnull=True)
        return {
            "application_id": str(self.partner.id),
            "token_family": str(connection.token_family),
            "user_id": self.user.id,
            "team_id": self.team.id,
            **fields,
        }

    def _mint_link(self, access_token: str) -> str:
        res = self._post_with_bearer(
            "/api/agentic/provisioning/deep_links", data={"purpose": "dashboard"}, token=access_token
        )
        self.client.logout()
        return parse_qs(urlparse(res.json()["url"]).query)["token"][0]

    def _create_deep_link_token(self, hashed_key: bool = False) -> str:
        token = "test_deep_link_token"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            DEEP_LINK_CACHE_KEYS.for_token(token) if hashed_key else f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(),
            timeout=600,
        )
        return token

    @parameterized.expand(
        [("without_slash", "/agentic/login"), ("with_slash", "/agentic/login/"), ("extra_slashes", "/agentic//login//")]
    )
    def test_valid_token_logs_in_and_redirects_to_project(self, _name: str, login_path: str) -> None:
        token = self._create_deep_link_token()
        res = self.client.get(f"{login_path}?token={token}")
        assert res.status_code == 302
        assert res["Location"] == f"/project/{self.team.id}"

    @parameterized.expand([("HEAD",), ("OPTIONS",)])
    def test_request_that_is_not_a_get_leaves_the_link_unspent(self, method: str) -> None:
        token = self._create_deep_link_token()
        self.client.generic(method, f"/agentic/login/?token={token}")
        res = self.client.get(f"/agentic/login?token={token}")
        assert res["Location"] == f"/project/{self.team.id}"

    def test_link_from_a_disconnected_app_is_refused(self):
        token = self._create_deep_link_token()
        revoke_oauth_session(access_token=live_oauth_access_tokens(self.user).filter(application=self.partner).first())
        res = self.client.get(f"/agentic/login?token={token}")
        assert res["Location"] == "/?error=expired_or_invalid_token"
        assert "_auth_user_id" not in self.client.session

    @parameterized.expand([("reconnect", False), ("refresh", True)])
    def test_link_logs_in_only_while_the_connection_that_minted_it_lives(self, change: str, logs_in: bool) -> None:
        tokens = self._request_bearer_token().json()
        link_token = self._mint_link(tokens["access_token"])
        if change == "reconnect":
            revoke_oauth_session(
                access_token=live_oauth_access_tokens(self.user).filter(application=self.partner).first()
            )
            self._get_bearer_token()
        else:
            refresh = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], **self._client_auth()}
            assert self._post_api("/api/agentic/oauth/token", refresh).status_code == 200

        res = self.client.get(f"/agentic/login?token={link_token}")

        assert res["Location"] == (f"/project/{self.team.id}" if logs_in else "/?error=expired_or_invalid_token")
        assert ("_auth_user_id" in self.client.session) is logs_in

    def test_connection_without_a_token_family_mints_a_working_link(self):
        OAuthRefreshToken.objects.filter(user=self.user, application=self.partner).update(token_family=None)
        link_token = self._mint_link(live_oauth_access_tokens(self.user).get(application=self.partner).token)

        res = self.client.get(f"/agentic/login?token={link_token}")

        assert res["Location"] == f"/project/{self.team.id}"

    def test_connection_check_reads_the_writer_when_token_reads_go_to_a_replica(self):
        token = self._create_deep_link_token()
        normal_read = router.db_for_read

        def read_tokens_from_replica(model: type, **hints: object) -> str:
            if model in {OAuthAccessToken, OAuthRefreshToken}:
                return "unavailable_replica"
            return normal_read(model, **hints)

        with patch.object(router, "db_for_read", side_effect=read_tokens_from_replica):
            res = self.client.get(f"/agentic/login?token={token}")

        assert res["Location"] == f"/project/{self.team.id}"

    def test_disconnect_after_the_link_checks_still_stops_the_login(self):
        token = self._create_deep_link_token()

        def disconnect_the_app(*_args: object, **_kwargs: object) -> bool:
            app_token = live_oauth_access_tokens(self.user).filter(application=self.partner).first()
            revoke_oauth_session(access_token=app_token)
            return False

        with patch("ee.api.agentic_provisioning.views.deep_links.account_refused", side_effect=disconnect_the_app):
            res = self.client.get(f"/agentic/login?token={token}")
        assert res["Location"] == "/?error=expired_or_invalid_token"
        assert "_auth_user_id" not in self.client.session

    def test_malformed_token_is_rejected_without_a_cache_read(self):
        with patch("ee.api.agentic_provisioning.views.deep_links.provisioning_cache", UnreachableCache()):
            res = self.client.get(f"/agentic/login?token={'a' * 129}")
        assert res["Location"] == "/?error=expired_or_invalid_token"

    def test_failed_link_read_keeps_the_token_out_of_the_error_report(self):
        with (
            patch("ee.api.agentic_provisioning.views.deep_links.provisioning_cache", UnreachableCache()),
            patch("ee.api.agentic_provisioning.views.deep_links.capture_exception") as capture,
        ):
            res = self.client.get("/agentic/login?token=unspent_login_token")
        assert res["Location"] == "/?error=service_unavailable"
        capture.assert_called_once()
        assert "unspent_login_token" not in str(capture.call_args)

    def test_valid_token_creates_session(self):
        token = self._create_deep_link_token()
        self.client.get(f"/agentic/login?token={token}")
        res = self.client.get("/api/users/@me/")
        assert res.status_code == 200
        assert res.json()["email"] == self.user.email

    @parameterized.expand([("hashed_key", True), ("legacy_key", False)])
    def test_token_is_single_use(self, _name: str, hashed_key: bool) -> None:
        token = self._create_deep_link_token(hashed_key=hashed_key)
        res1 = self.client.get(f"/agentic/login?token={token}")
        assert res1.status_code == 302
        assert "/project/" in res1["Location"]
        res2 = self.client.get(f"/agentic/login?token={token}")
        assert res2.status_code == 302
        assert "expired_or_invalid_token" in res2["Location"]

    @parameterized.expand(
        [
            ("missing_token", "", "missing_token"),
            ("invalid_token", "bogus", "expired_or_invalid_token"),
        ]
    )
    def test_error_redirect(self, _name: str, token_value: str, expected_error: str):
        url = "/agentic/login" if not token_value else f"/agentic/login?token={token_value}"
        res = self.client.get(url)
        assert res.status_code == 302
        assert expected_error in res["Location"]

    def test_without_team_id_redirects_to_root(self):
        token = "test_no_team_token"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(team_id=None),
            timeout=600,
        )
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == "/"

    def test_expired_token_redirects_with_error(self):
        token = "test_expired_token"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(),
            timeout=0,
        )
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == "/?error=expired_or_invalid_token"

    def test_link_whose_cached_record_was_rewritten_logs_nobody_in(self):
        token = self._create_deep_link_token()
        key = f"{DEEP_LINK_CACHE_PREFIX}{token}"
        provisioning_cache.set(key, {**provisioning_cache.get(key), "path": "/settings/user"}, timeout=600)

        res = self.client.get(f"/agentic/login?token={token}")

        assert res["Location"] == "/?error=expired_or_invalid_token"
        assert "_auth_user_id" not in self.client.session

    def test_deleted_user_redirects_with_error(self):
        token = "test_deleted_user_token"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(user_id=999999),
            timeout=600,
        )
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == "/?error=user_not_found"

    def test_redirects_are_relative(self):
        token = self._create_deep_link_token()
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert not res["Location"].startswith("http")

    @parameterized.expand(
        [
            ("false", False),
            ("null_legacy", None),
        ]
    )
    @patch("ee.api.agentic_provisioning.views.deep_links.email_verification_code_verifier.send_code")
    def test_unverified_user_redirects_to_verify_email(self, _name, verified_value, _mock_send_code):
        # Both False (new partner account) and None (legacy NULL passthrough) must be
        # blocked - deep-link login has no password challenge.
        self.user.is_email_verified = verified_value
        self.user.save(update_fields=["is_email_verified"])
        token = self._create_deep_link_token()
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == f"/verify_email/{self.user.uuid}?reason=partner_deep_link"

    @patch(
        "ee.api.agentic_provisioning.views.deep_links.email_verification_code_verifier.send_code",
        side_effect=Exception("smtp down"),
    )
    def test_failed_verification_email_is_flagged_to_the_page(self, _mock_send_code):
        self.user.is_email_verified = False
        self.user.save(update_fields=["is_email_verified"])
        token = self._create_deep_link_token()
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == f"/verify_email/{self.user.uuid}?reason=partner_deep_link&email_sent=false"

    def test_unverified_user_does_not_create_session(self):
        self.user.is_email_verified = False
        self.user.save(update_fields=["is_email_verified"])
        token = self._create_deep_link_token()
        self.client.get(f"/agentic/login?token={token}")
        res = self.client.get("/api/users/@me/")
        assert res.status_code == 401

    def test_blocked_account_lands_on_login_without_a_session(self):
        token = self._create_deep_link_token()
        with patch("ee.api.agentic_provisioning.views.deep_links.account_refused", return_value=True):
            res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == "/login?error_code=access_blocked"
        assert self.client.get("/api/users/@me/").status_code == 401

    @parameterized.expand([(requirement,) for requirement in NormalLoginRequirement])
    @override_settings(**GOOGLE_SSO_SETTINGS)
    def test_user_who_needs_normal_login_lands_on_login_without_a_session(self, requirement: NormalLoginRequirement):
        require_normal_login(self.user, self.organization, requirement)
        token = self._create_deep_link_token()

        res = self.client.get(f"/agentic/login?token={token}")

        assert res.status_code == 302
        assert res["Location"] == f"/login?next=%2Fproject%2F{self.team.id}"
        assert "_auth_user_id" not in self.client.session
        assert self.client.get("/api/users/@me/").status_code == 401

    def test_user_who_needs_normal_login_keeps_the_destination_fragment(self):
        require_normal_login(self.user, self.organization, NormalLoginRequirement.TOTP)
        token = "test_fragment_path_token"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(path=f"/project/{self.team.id}/replay#id=abc123"),
            timeout=600,
        )

        res = self.client.get(f"/agentic/login?token={token}")

        assert res.status_code == 302
        assert res["Location"] == f"/login?next=%2Fproject%2F{self.team.id}%2Freplay#id=abc123"

    def test_path_token_redirects_to_path(self):
        token = "test_path_token"
        target = f"/project/{self.team.id}/replay/abc123-DEF"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(path=target),
            timeout=600,
        )
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == target

    def test_unsafe_path_in_cache_falls_back_to_project(self):
        token = "test_unsafe_path_token"
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.AGENTIC_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            self._link_record(path="//evil.com"),
            timeout=600,
        )
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == f"/project/{self.team.id}"

    def test_verified_user_logs_in(self):
        token = self._create_deep_link_token()
        res = self.client.get(f"/agentic/login?token={token}")
        assert res.status_code == 302
        assert res["Location"] == f"/project/{self.team.id}"
