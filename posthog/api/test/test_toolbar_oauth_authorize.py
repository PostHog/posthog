from urllib.parse import parse_qs, urlparse

from posthog.test.base import APIBaseTest
from unittest.mock import patch


class TestToolbarOAuthAuthorize(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.team.app_urls = ["https://mysite.com"]
        self.team.save()
        self.user.current_team = self.team
        self.user.save(update_fields=["current_team"])
        self.client.force_login(self.user)

    def _get_authorize(
        self, redirect_url: str = "https://mysite.com/page", code_challenge: str = "test_challenge_abc123"
    ):
        response = self.client.get(
            "/toolbar_oauth/authorize/", {"redirect": redirect_url, "code_challenge": code_challenge}
        )
        if response.status_code != 200:
            return response
        return self.client.post("/toolbar_oauth/authorize/", {"nonce": response.context["nonce"]}, format="multipart")

    def _assert_authorize_redirects(self, response):
        assert response.status_code == 200 and response.context.get("continue_url"), (
            f"Expected the continue page from toolbar_oauth/authorize, got {response.status_code}. Body: {response.content[:500]!r}"
        )

    def _get_authorization_url(self, response) -> str:
        return response.context["continue_url"]

    def test_redirects_to_oauth_authorize_url(self):
        response = self._get_authorize()
        self._assert_authorize_redirects(response)
        auth_url = self._get_authorization_url(response)
        assert "/oauth/authorize" in auth_url
        assert "code_challenge" in auth_url

    def test_rejects_missing_redirect(self):
        response = self.client.get("/toolbar_oauth/authorize/")
        assert response.status_code == 400

    def test_disallowed_domain_returns_error_page_with_hostname(self):
        response = self.client.get(
            "/toolbar_oauth/authorize/",
            {"redirect": "https://evil.com/page", "code_challenge": "test_challenge"},
            follow=True,
        )
        assert response.redirect_chain == [("/toolbar_oauth/error", 302)]
        assert response.status_code == 403
        assert response.context["posthog_app_context"]["toolbar_oauth_error"] == {
            "title": "Domain not authorized",
            "message": "The toolbar cannot authenticate on this domain because it is not in your project's authorized URLs.",
            "detail": (
                "The hostname evil.com needs to be added to your project's "
                "authorized URLs before the toolbar can be used on this site."
            ),
            "links_to_authorized_urls": True,
        }

    def test_requires_authentication(self):
        self.client.logout()
        response = self._get_authorize()
        assert response.status_code == 302

    def test_oauth_url_contains_state_and_pkce_params(self):
        response = self._get_authorize()
        self._assert_authorize_redirects(response)
        auth_url = self._get_authorization_url(response)
        qs = parse_qs(urlparse(auth_url).query)
        assert "state" in qs
        assert "code_challenge" in qs
        assert qs.get("code_challenge_method") == ["S256"]

    def test_oauth_url_contains_correct_redirect_uri(self):
        response = self._get_authorize()
        self._assert_authorize_redirects(response)
        auth_url = self._get_authorization_url(response)
        qs = parse_qs(urlparse(auth_url).query)
        assert "redirect_uri" in qs
        redirect_uri = qs["redirect_uri"][0]
        assert "toolbar_oauth" in redirect_uri
        assert "callback" in redirect_uri

    def test_authorize_redirects_to_oauth_with_state_and_pkce(self):
        response = self._get_authorize()
        self._assert_authorize_redirects(response)

        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(self._get_authorization_url(response)).query)
        assert "state" in qs
        assert "code_challenge" in qs

    def test_authorize_does_not_set_session_marker(self):
        response = self._get_authorize()
        self._assert_authorize_redirects(response)
        assert self.client.session.get("toolbar_oauth_redirect_flow") is None

    def test_authorize_multiple_calls_produce_unique_states(self):
        r1 = self._get_authorize()
        r2 = self._get_authorize()
        self._assert_authorize_redirects(r1)
        self._assert_authorize_redirects(r2)
        qs1 = parse_qs(urlparse(self._get_authorization_url(r1)).query)
        qs2 = parse_qs(urlparse(self._get_authorization_url(r2)).query)
        assert qs1["state"][0] != qs2["state"][0]

    def test_authorize_redirect_with_query_params_is_preserved_in_state(self):
        redirect = "https://mysite.com/page?sort=date&page=2"
        response = self._get_authorize(redirect_url=redirect, code_challenge="abc")
        self._assert_authorize_redirects(response)
        # State is opaque here; full round-trip is tested in test_toolbar_oauth_primitives.py

    def test_authorize_user_without_team_returns_400(self):
        # User.team has a fallback lookup so we must mock at the class level to simulate
        # a user with no resolvable team
        with patch("posthog.models.user.User.team", new_callable=property, fget=lambda self: None):
            response = self._get_authorize()
        assert response.status_code == 400
