import json
import uuid
import importlib.util
from itertools import product
from pathlib import Path

from posthog.test.base import APIBaseTest

from django.conf import settings
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import URLResolver, resolve
from django.urls.resolvers import RegexPattern

from parameterized import parameterized
from rest_framework import status

from posthog import urls
from posthog.api.playwright_setup import delete_events
from posthog.frontend_views import (
    home,
    home_with_region_redirect,
    public_page_metadata_context,
    region_host_from_current_instance,
)
from posthog.models.instance_setting import override_instance_config
from posthog.models.user import User, UserType
from posthog.temporal.codec_server import decode_payloads
from posthog.views import handler500, metrics_view

from products.ai_observability.backend.api.personal_spend import PersonalSpendEUProxyViewSet


class TestUrls(APIBaseTest):
    @override_settings(AUTO_LOGIN=True)
    def test_auto_login_skips_service_accounts(self) -> None:
        self.client.logout()
        User.objects.all().update(type=UserType.SERVICE_ACCOUNT)

        response = self.client.get("/")

        self.assertRedirects(response, "/login", fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_logged_out_user_is_redirected_to_login(self):
        self.client.logout()

        # Root path should redirect to /login without ?next=/ since "/" is the default destination
        response = self.client.get("/")
        self.assertRedirects(response, "/login")

        response = self.client.get("/events")
        self.assertRedirects(response, "/login?next=/events")

        # Complex URL
        response = self.client.get(
            '/insights/new?interval=day&display=ActionsLineGraph&events=[{"id":"$pageview","name":"$pageview","type":"events","order":0}]&properties=[]'
        )

        # Test that the URL is properly encoded to redirect the user to the final destination
        self.assertRedirects(
            response,
            "/login?next=/insights/new%3Finterval%3Dday%26display%3DActionsLineGraph%26events%3D%5B%257B%2522id%2522%3A%2522%24pageview%2522%2C%2522name%2522%3A%2522%24pageview%2522%2C%2522type%2522%3A%2522events%2522%2C%2522order%2522%3A0%257D%5D%26properties%3D%5B%5D",
            fetch_redirect_response=False,
        )

    @parameterized.expand(
        [
            ("eu", "https://eu.posthog.com", "https://eu.posthog.com/organization/billing"),
            ("us", "https://us.posthog.com", "https://us.posthog.com/organization/billing"),
        ]
    )
    def test_app_host_deep_link_redirects_to_logged_in_region(self, _name, cookie_value, expected_location):
        # /organization/billing is behind login_required; the region redirect must fire first,
        # so a logged-out EU user reaches EU instead of the US login page.
        self.client.logout()
        self.client.cookies["ph_current_instance"] = cookie_value
        response = self.client.get("/organization/billing", HTTP_HOST="app.posthog.com", follow=False)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], expected_location)

    def test_app_host_deep_link_without_region_cookie_falls_through_to_login(self):
        self.client.logout()
        self.client.cookies.pop("ph_current_instance", None)
        response = self.client.get("/organization/billing", HTTP_HOST="app.posthog.com", follow=False)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/login", response["Location"])

    def test_app_host_deep_link_without_region_cookie_falls_back_to_us_when_redirect_app_to_us(self):
        # With no region cookie, REDIRECT_APP_TO_US routes app.posthog.com to US before the auth gate.
        self.client.logout()
        self.client.cookies.pop("ph_current_instance", None)
        with override_instance_config("REDIRECT_APP_TO_US", True):
            response = self.client.get("/organization/billing", HTTP_HOST="app.posthog.com", follow=False)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], "https://us.posthog.com/organization/billing")

    @parameterized.expand([("slack",), ("mcp",)])
    def test_integration_connect_redirect_authenticated(self, connect_from: str):
        response = self.client.get(
            f"/integrations/connect/github/?project_id={self.team.id}&connect_from={connect_from}", follow=False
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        location = response["Location"]
        self.assertIn(f"/api/projects/{self.team.id}/integrations/authorize/", location)
        self.assertIn("kind=github", location)
        self.assertIn("account-connected", location)
        self.assertIn(f"connect_from%3D{connect_from}", location)

    def test_integration_connect_redirect_requires_login(self):
        self.client.logout()
        response = self.client.get("/integrations/connect/github/?project_id=1&connect_from=slack", follow=False)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/login", response["Location"])

    def test_integration_connect_redirect_rejects_bad_kind(self):
        response = self.client.get(f"/integrations/connect/notreal/?project_id={self.team.id}&connect_from=slack")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_integration_connect_redirect_rejects_bad_connect_from(self):
        response = self.client.get(f"/integrations/connect/github/?project_id={self.team.id}&connect_from=evil")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unauthenticated_routes_get_loaded_on_the_frontend(self):
        self.client.logout()

        response = self.client.get("/signup")
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # no redirect

        response = self.client.get(f"/signup/{uuid.uuid4()}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(f"/preflight")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(f"/login")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("share_link", "/workflows/advent", "US", "/login?next=/workflows/advent", True),
            (
                "project_share_link",
                "/project/{team_id}/workflows/advent",
                "EU",
                "/login?next=/project/{team_id}/workflows/advent",
                True,
            ),
            ("other_page", "/project/{team_id}/insights", "US", "/login?next=/project/{team_id}/insights", False),
            ("login_with_other_next", "/login?next=/insights", "US", None, False),
            ("signup_with_calendar_next", "/signup?next=/workflows/advent", "US", None, False),
            ("self_hosted_share_link", "/workflows/advent", None, "/login?next=/workflows/advent", False),
        ]
    )
    def test_signed_out_link_preview_shows_the_calendar_only_for_its_share_link(
        self, _name, path, cloud_deployment, redirect_path, previews_the_calendar
    ):
        self.client.logout()
        source_page_templates = [
            {
                **settings.TEMPLATES[0],
                "DIRS": [Path(settings.BASE_DIR) / "frontend/src", Path(settings.BASE_DIR) / "posthog/templates"],
            }
        ]

        with override_settings(
            SITE_URL="https://app.example.com", CLOUD_DEPLOYMENT=cloud_deployment, TEMPLATES=source_page_templates
        ):
            response = self.client.get(path.format(team_id=self.team.id), follow=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [location for location, _status in response.redirect_chain],
            [redirect_path.format(team_id=self.team.id)] if redirect_path else [],
        )
        html = response.content.decode()
        self.assertIn('<meta property="og:title" content="', html)
        for tag in [
            '<meta property="og:title" content="A very merry PostHog">',
            '<meta property="og:url" content="https://app.posthog.com/workflows/advent">',
            '<meta property="og:image" content="https://app.example.com/static/workflows/advent-link-preview.png">',
        ]:
            self.assertEqual(tag in html, previews_the_calendar)

    @parameterized.expand(
        [
            ("app_route_redirect", "/project/1/settings", status.HTTP_302_FOUND, "noindex"),
            ("admin_redirect", "/admin/", status.HTTP_302_FOUND, "noindex"),
            ("invite_signup", f"/signup/{uuid.uuid4()}", status.HTTP_200_OK, "noindex"),
            ("login", "/login?next=/project/1/settings", status.HTTP_200_OK, None),
            ("signup", "/signup/", status.HTTP_200_OK, None),
        ]
    )
    @override_settings(ADMIN_PORTAL_ENABLED=True)
    def test_only_login_and_signup_are_indexable(self, _name, request_path, expected_status, expected_robots_tag):
        self.client.logout()

        response = self.client.get(request_path, follow=False)

        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response.headers.get("X-Robots-Tag"), expected_robots_tag)

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_https_redirect_of_an_app_route_is_not_indexable(self):
        self.client.logout()

        response = self.client.get("/project/1/settings", follow=False)

        self.assertEqual(response.status_code, status.HTTP_301_MOVED_PERMANENTLY)
        self.assertEqual(response["Location"], "https://testserver/project/1/settings")
        self.assertEqual(response.headers.get("X-Robots-Tag"), "noindex")

    @parameterized.expand(
        [
            ("no_slash_no_qs", "/sign-up", "/signup"),
            ("trailing_slash_no_qs", "/sign-up/", "/signup"),
            ("no_slash_with_qs", "/sign-up?email=foo%40bar.com", "/signup?email=foo%40bar.com"),
            ("trailing_slash_with_qs", "/sign-up/?email=foo%40bar.com", "/signup?email=foo%40bar.com"),
        ]
    )
    def test_sign_up_redirects_to_signup(self, _name, request_path, expected_location):
        self.client.logout()
        response = self.client.get(request_path, follow=False)
        self.assertEqual(response.status_code, status.HTTP_301_MOVED_PERMANENTLY)
        self.assertEqual(response["Location"], expected_location)

    @parameterized.expand(
        [
            ("no_query_string", "/admin", "/admin/"),
            ("with_query_string", "/admin?foo=bar&baz=qux", "/admin/?foo=bar&baz=qux"),
        ]
    )
    @override_settings(ADMIN_PORTAL_ENABLED=True)
    def test_admin_without_trailing_slash_redirects(self, _name, request_path, expected_location):
        # APPEND_SLASH is disabled globally, so /admin needs an explicit redirect
        response = self.client.get(request_path, follow=False)
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response["Location"], expected_location)

    def test_authorize_and_redirect_domain(self):
        self.team.app_urls = ["https://domain.com", "https://not.com"]
        self.team.save()

        response = self.client.get(
            "/authorize_and_redirect/?redirect=https://not-permitted.com",
            headers={"referer": "https://not-permitted.com"},
            follow=True,
        )
        self.assertEqual(response.redirect_chain, [("/toolbar_oauth/error", 302)])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.context["posthog_app_context"]["toolbar_oauth_error"],
            {
                "title": "Domain not authorized",
                "message": "The toolbar cannot authenticate on this domain because it is not in your project's authorized URLs.",
                "detail": (
                    "The hostname not-permitted.com needs to be added to your project's "
                    "authorized URLs before the toolbar can be used on this site."
                ),
                "links_to_authorized_urls": True,
            },
        )

        response = self.client.get(
            "/authorize_and_redirect/?redirect=https://domain.com", headers={"referer": "https://not.com"}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue("Can only redirect to the same domain as the referer: not.com" in str(response.content))

        response = self.client.get(
            "/authorize_and_redirect/?redirect=http://domain.com", headers={"referer": "https://domain.com"}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue("Can only redirect to the same scheme as the referer: https" in str(response.content))

        response = self.client.get(
            "/authorize_and_redirect/?redirect=https://domain.com:555", headers={"referer": "https://domain.com:443"}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue("Can only redirect to the same port as the referer: 443" in str(response.content))

        response = self.client.get(
            "/authorize_and_redirect/?redirect=https://domain.com:555",
            headers={"referer": "https://domain.com/no-port"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue("Can only redirect to the same port as the referer: no port in URL" in str(response.content))

        response = self.client.get(
            "/authorize_and_redirect/?redirect=https://domain.com/sdf", headers={"referer": "https://domain.com/asd"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # TODO: build frontend before backend tests, or find a way to mock the template
        # self.assertContains(
        #     response,
        #     "Do you want to give the PostHog Toolbar on <strong>https://domain.com/sdf</strong> access to your PostHog data?",
        # )


class TestStockTwoFactorViewsAreNotMounted(SimpleTestCase):
    @parameterized.expand(
        [
            ("login", "/account/login/"),
            ("setup", "/account/two_factor/setup/"),
            ("setup_complete", "/account/two_factor/setup/complete/"),
            ("backup_tokens", "/account/two_factor/backup/tokens/"),
            ("profile", "/account/two_factor/"),
            ("disable", "/account/two_factor/disable/"),
        ]
    )
    def test_path_does_not_resolve_to_a_stock_two_factor_view(self, _name: str, path: str) -> None:
        view = resolve(path).func
        view_module = getattr(view, "view_class", view).__module__

        self.assertFalse(view_module.startswith("two_factor."), f"{path} resolves to {view_module}")


class TestAccountLoginPath(APIBaseTest):
    def test_account_login_path_does_not_start_a_session(self) -> None:
        self.client.logout()

        self.client.post(
            "/account/login/",
            {
                "login_view-current_step": "auth",
                "auth-username": self.CONFIG_EMAIL,
                "auth-password": self.CONFIG_PASSWORD,
            },
            format="multipart",
        )

        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.client.get("/api/users/@me/").status_code, status.HTTP_401_UNAUTHORIZED)


class TestRegionHostFromCurrentInstance(SimpleTestCase):
    @parameterized.expand(
        [
            ("eu", "https://eu.posthog.com", "eu.posthog.com"),
            ("us", "https://us.posthog.com", "us.posthog.com"),
            ("with_port", "https://eu.posthog.com:8123", "eu.posthog.com"),
            ("wrapping_quotes", '"https://eu.posthog.com"', "eu.posthog.com"),
            ("app_is_not_a_region", "https://app.posthog.com", None),
            ("unknown_host_is_rejected", "https://evil.example.com", None),
            ("none", None, None),
            ("empty", "", None),
            ("not_a_url", "yo ho ho", None),
        ]
    )
    def test_region_host_from_current_instance(self, _name, cookie_value, expected):
        self.assertEqual(region_host_from_current_instance(cookie_value), expected)


class TestPublicPageMetadata(SimpleTestCase):
    @parameterized.expand(
        [
            ("login_with_next", "/login?next=/insights", "Log in • PostHog", "/login"),
            ("signup_with_email", "/signup/?email=someone%40example.com", "Sign up • PostHog", "/signup"),
            ("preflight", "/preflight", "PostHog", None),
            ("invite_signup", "/signup/0b8e1f2a-1111-4c2d-9e3f-123456789abc", "PostHog", None),
        ]
    )
    @override_settings(SITE_URL="https://us.example.com", CLOUD_DEPLOYMENT="US")
    def test_head_renders_search_metadata(self, _name, request_path, expected_title, expected_canonical_path):
        request = RequestFactory().get(request_path)
        html = render_to_string("head.html", public_page_metadata_context(request))

        self.assertIn(f"<title>{expected_title}</title>", html)
        if expected_canonical_path is None:
            self.assertNotIn('rel="canonical"', html)
            self.assertNotIn('name="description"', html)
            self.assertNotIn("application/ld+json", html)
        else:
            canonical_url = f"https://us.example.com{expected_canonical_path}"
            self.assertIn(f'<link rel="canonical" href="{canonical_url}">', html)
            self.assertIn(f'<meta property="og:url" content="{canonical_url}">', html)
            self.assertIn('<meta name="description" content="', html)
            self.assertIn('<meta property="og:image" content="https://posthog.com/images/og/default.png">', html)
            self.assertIn('<meta name="twitter:site" content="@PostHog">', html)
            structured_data = json.loads(html.split('<script type="application/ld+json">')[1].split("</script>")[0])
            self.assertEqual(structured_data["@type"], "WebPage")
            self.assertEqual(structured_data["url"], canonical_url)
            self.assertEqual(structured_data["name"], expected_title)

    @parameterized.expand(
        [
            ("share_link", "/login?next=/workflows/advent"),
            ("trailing_slash", "/login?next=/workflows/advent/"),
            ("project", "/login?next=/project/123/workflows/advent"),
            ("project_trailing_slash", "/login?next=%2Fproject%2F123%2Fworkflows%2Fadvent%2F"),
        ]
    )
    @override_settings(SITE_URL="https://us.example.com", CLOUD_DEPLOYMENT="US")
    def test_login_for_the_advent_calendar_previews_the_calendar(self, _name, request_path):
        request = RequestFactory().get(request_path)
        html = render_to_string("head.html", public_page_metadata_context(request))

        for tag in [
            '<meta property="og:title" content="A very merry PostHog">',
            '<meta property="og:description" content="The Workflows advent calendar. Open each door on its day',
            '<meta property="og:url" content="https://app.posthog.com/workflows/advent">',
            '<meta property="og:image" content="https://us.example.com/static/workflows/advent-link-preview.png">',
            '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">',
            '<meta property="og:image:alt" content="The closed doors of the Workflows advent calendar',
            '<meta name="twitter:card" content="summary_large_image">',
            "<title>Log in • PostHog</title>",
            '<link rel="canonical" href="https://us.example.com/login">',
            '<meta name="description" content="Log in to PostHog, the single platform',
        ]:
            self.assertIn(tag, html)
        structured_data = json.loads(html.split('<script type="application/ld+json">')[1].split("</script>")[0])
        self.assertEqual(structured_data["name"], "Log in • PostHog")

    @parameterized.expand(
        [
            ("other_next", "/login?next=/insights", "/login"),
            ("extra_path", "/login?next=/workflows/advent/2", "/login"),
            ("extra_query", "/login?next=%2Fworkflows%2Fadvent%3Fday%3D1", "/login"),
            ("trailing_newline", "/login?next=%2Fworkflows%2Fadvent%0A", "/login"),
            ("non_numeric_project", "/login?next=/project/abc/workflows/advent", "/login"),
            ("project_extra_path", "/login?next=/project/123/workflows/advent/2", "/login"),
            ("project_extra_query", "/login?next=%2Fproject%2F123%2Fworkflows%2Fadvent%3Fday%3D1", "/login"),
            ("prefix", "/login?next=/foo/workflows/advent", "/login"),
            ("signup", "/signup?next=/workflows/advent", "/signup"),
        ]
    )
    @override_settings(SITE_URL="https://us.example.com", CLOUD_DEPLOYMENT="US")
    def test_head_keeps_the_page_card_for_any_other_next(self, _name, request_path, plain_path):
        html = render_to_string("head.html", public_page_metadata_context(RequestFactory().get(request_path)))
        plain_html = render_to_string("head.html", public_page_metadata_context(RequestFactory().get(plain_path)))

        self.assertEqual(html, plain_html)
        self.assertNotIn("A very merry PostHog", html)

    @parameterized.expand(
        [
            ("login", "/login?next=/insights"),
            ("signup", "/signup/"),
            ("login_for_the_advent_calendar", "/login?next=/workflows/advent"),
        ]
    )
    @override_settings(SITE_URL="https://hobby.example.com", CLOUD_DEPLOYMENT=None)
    def test_head_on_self_hosted_has_no_preview_image_or_posthog_marketing_metadata(self, _name, request_path):
        request = RequestFactory().get(request_path)
        html = render_to_string("head.html", public_page_metadata_context(request))

        self.assertNotIn("og:image", html)
        self.assertIn('<meta name="twitter:card" content="summary">', html)
        self.assertNotIn("posthog.com", html)
        self.assertNotIn("twitter:site", html)
        self.assertNotIn("application/ld+json", html)
        self.assertNotIn("free tier", html)
        self.assertNotIn("advent", html)


class TestLegacyDuckgresAdminUrls(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "changelist_with_query",
                "/admin/posthog/duckgresserver/?q=warehouse&page=2",
                "/admin/managed_warehouse/duckgresserver/?q=warehouse&page=2",
            ),
            ("add", "/admin/posthog/duckgresserver/add/", "/admin/managed_warehouse/duckgresserver/add/"),
            (
                "change",
                "/admin/posthog/duckgresserver/server-id/change/",
                "/admin/managed_warehouse/duckgresserver/server-id/change/",
            ),
            (
                "delete",
                "/admin/posthog/duckgresserver/server-id/delete/",
                "/admin/managed_warehouse/duckgresserver/server-id/delete/",
            ),
            (
                "history",
                "/admin/posthog/duckgresserver/server-id/history/",
                "/admin/managed_warehouse/duckgresserver/server-id/history/",
            ),
            (
                "provision",
                "/admin/posthog/duckgresserver/provision/",
                "/admin/managed_warehouse/duckgresserver/provision/",
            ),
            (
                "enable_backfill",
                "/admin/posthog/duckgresserver/server-id/enable-backfill/?source=bookmark",
                "/admin/managed_warehouse/duckgresserver/server-id/enable-backfill/?source=bookmark",
            ),
            (
                "deprovision",
                "/admin/posthog/duckgresserver/server-id/deprovision/",
                "/admin/managed_warehouse/duckgresserver/server-id/deprovision/",
            ),
        ]
    )
    def test_redirects_to_managed_warehouse_admin(self, _name: str, request_path: str, expected_location: str) -> None:
        request = RequestFactory().get(request_path)
        match = resolve(request.path)

        response = match.func(request, *match.args, **match.kwargs)

        assert response.status_code == 302
        assert response["Location"] == expected_location


class TestAgentDiscoveryFiles(SimpleTestCase):
    @parameterized.expand(
        [
            ("llms_txt_on_cloud", "/llms.txt", "US", 200),
            ("llms_txt_on_local_dev", "/llms.txt", "LOCAL", 200),
            ("llms_txt_on_hobby", "/llms.txt", None, 404),
            ("ai_catalog", "/ai-catalog.json", "US", 404),
            ("well_known_ai_catalog", "/.well-known/ai-catalog.json", "US", 404),
        ]
    )
    def test_agent_discovery_files_do_not_fall_through_to_the_app(
        self, _name: str, request_path: str, region: str | None, expected_status: int
    ) -> None:
        request = RequestFactory().get(request_path)
        match = resolve(request.path)

        with override_settings(CLOUD_DEPLOYMENT=region, SITE_URL="https://us.example.com"):
            response = match.func(request, *match.args, **match.kwargs)

        assert response.status_code == expected_status
        if expected_status == 200:
            body = response.content.decode()
            assert body.startswith("# ")
            assert "](https://mcp.posthog.com/mcp)" in body
            assert "](https://us.example.com/settings/user-api-keys)" in body

    @parameterized.expand([("no_slash", "/.well-known/security.txt"), ("trailing_slash", "/.well-known/security.txt/")])
    def test_security_txt_redirects_to_the_posthog_com_copy(self, _name: str, request_path: str) -> None:
        request = RequestFactory().get(request_path)
        match = resolve(request.path)

        response = match.func(request, *match.args, **match.kwargs)

        assert response.status_code == 301
        assert response["Location"] == "https://posthog.com/.well-known/security.txt"


class TestConditionalRoutes(SimpleTestCase):
    @parameterized.expand(list(product([False, True], [False, True], ["US", "EU"])))
    def test_route_gates_and_precedence(self, debug: bool, test: bool, region: str) -> None:
        with override_settings(DEBUG=debug, TEST=test, CLOUD_DEPLOYMENT=region):
            spec = importlib.util.spec_from_file_location("posthog._test_urls", Path(urls.__file__))
            assert spec is not None and spec.loader is not None
            urlconf = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(urlconf)
        patterns = urlconf.urlpatterns
        resolver = URLResolver(RegexPattern(r"^/"), patterns)
        self.assertIs(resolver.resolve("/_metrics").func, metrics_view if debug else home_with_region_redirect)
        self.assertIs(resolver.resolve("/delete_events/").func, delete_events if test else home_with_region_redirect)
        self.assertIs(resolver.resolve("/decode").func, decode_payloads if debug or test else home_with_region_redirect)
        self.assertEqual(
            sum(pattern.name == "temporal_decode" for pattern in patterns if hasattr(pattern, "name")),
            int(debug or test),
        )
        spend = resolver.resolve("/api/llm_analytics/@me/spend/")
        self.assertEqual(getattr(spend.func, "cls", None) is PersonalSpendEUProxyViewSet, region == "EU")
        self.assertIs(resolver.resolve("/login").func, home)
        self.assertIs(resolver.resolve("/events").func, home_with_region_redirect)
        self.assertIs(urlconf.handler500, handler500)
