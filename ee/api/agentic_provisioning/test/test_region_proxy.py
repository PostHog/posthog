import hashlib

from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.http import JsonResponse
from django.test import SimpleTestCase, override_settings

from parameterized import parameterized
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from ee.api.agentic_provisioning.constants import AUTH_CODE_CACHE_KEYS, AUTH_CODE_CACHE_PREFIX
from ee.api.agentic_provisioning.region_proxy import (
    BEARER_EXISTS_CACHE_PREFIX,
    _proxy_to_region,
    _should_proxy_bearer_lookup,
    _should_proxy_body_region,
    _should_proxy_token_lookup,
)
from ee.api.agentic_provisioning.test.base import (
    ProvisioningTestBase,
    RunsCodeWhenLoaded,
    UnreachableCache,
    planted_redis_value,
)
from ee.api.agentic_provisioning.throttling import RegionProxyThrottle, process_forwarding_budget

factory = APIRequestFactory()


def _make_drf_request(data=None):
    raw = factory.post("/", data=data or {}, format="json")
    return Request(raw, parsers=[JSONParser()])


class TestShouldProxyBodyRegion(SimpleTestCase):
    def test_proxies_on_region_mismatch(self):
        request = _make_drf_request({"configuration": {"region": "EU"}})
        assert _should_proxy_body_region(request, "US") is True

    def test_skips_on_region_match(self):
        request = _make_drf_request({"configuration": {"region": "US"}})
        assert _should_proxy_body_region(request, "US") is False

    def test_defaults_to_us_when_no_region(self):
        request = _make_drf_request({"configuration": {}})
        assert _should_proxy_body_region(request, "US") is False
        request2 = _make_drf_request({"configuration": {}})
        assert _should_proxy_body_region(request2, "EU") is True

    def test_defaults_to_us_when_no_configuration(self):
        request = _make_drf_request({})
        assert _should_proxy_body_region(request, "US") is False

    def test_case_insensitive(self):
        request = _make_drf_request({"configuration": {"region": "eu"}})
        assert _should_proxy_body_region(request, "US") is True

        request2 = _make_drf_request({"configuration": {"region": "us"}})
        assert _should_proxy_body_region(request2, "US") is False


class TestShouldProxyTokenLookup(SimpleTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_proxies_when_auth_code_not_in_cache(self):
        request = _make_drf_request({"grant_type": "authorization_code", "code": "unknown_code"})
        assert _should_proxy_token_lookup(request, "US") is True

    def test_proxies_when_the_auth_code_cache_is_unreachable(self):
        request = _make_drf_request({"grant_type": "authorization_code", "code": "unknown_code"})
        with patch("ee.api.agentic_provisioning.region_proxy.provisioning_cache", UnreachableCache()):
            assert _should_proxy_token_lookup(request, "US") is True

    @parameterized.expand(
        [
            ("hashed_key", AUTH_CODE_CACHE_KEYS.for_token("known_code")),
            ("legacy_key", f"{AUTH_CODE_CACHE_PREFIX}known_code"),
        ]
    )
    def test_skips_when_auth_code_in_cache(self, _name: str, cache_key: str) -> None:
        cache.set(cache_key, {"user_id": 1}, timeout=300)
        request = _make_drf_request({"grant_type": "authorization_code", "code": "known_code"})
        assert _should_proxy_token_lookup(request, "US") is False

    def test_skips_when_empty_code(self):
        request = _make_drf_request({"grant_type": "authorization_code", "code": ""})
        assert _should_proxy_token_lookup(request, "US") is False

    @patch("ee.api.agentic_provisioning.region_proxy.find_oauth_refresh_token", return_value=None)
    def test_proxies_when_refresh_token_not_in_db(self, mock_find):
        request = _make_drf_request({"grant_type": "refresh_token", "refresh_token": "unknown_token"})
        assert _should_proxy_token_lookup(request, "US") is True

    @patch("ee.api.agentic_provisioning.region_proxy.find_oauth_refresh_token")
    def test_skips_when_refresh_token_in_db(self, mock_find):
        mock_find.return_value = MagicMock()
        request = _make_drf_request({"grant_type": "refresh_token", "refresh_token": "known_token"})
        assert _should_proxy_token_lookup(request, "US") is False

    def test_skips_unsupported_grant_type(self):
        request = _make_drf_request({"grant_type": "client_credentials"})
        assert _should_proxy_token_lookup(request, "US") is False


class TestShouldProxyBearerLookup(SimpleTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def _make_request_with_bearer(self, token: str | None):
        kwargs = {}
        if token is not None:
            kwargs["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        raw = factory.post("/", data={}, format="json", **kwargs)
        return Request(raw, parsers=[JSONParser()])

    @patch("ee.api.agentic_provisioning.region_proxy.find_oauth_access_token", return_value=None)
    def test_proxies_when_token_not_in_db(self, mock_find):
        request = self._make_request_with_bearer("unknown_token")
        assert _should_proxy_bearer_lookup(request, "US") is True
        mock_find.assert_called_once_with("unknown_token")

    @patch("ee.api.agentic_provisioning.region_proxy.find_oauth_access_token")
    def test_skips_when_token_in_db(self, mock_find):
        mock_find.return_value = MagicMock()
        request = self._make_request_with_bearer("known_token")
        assert _should_proxy_bearer_lookup(request, "US") is False

    def test_skips_when_no_authorization_header(self):
        request = self._make_request_with_bearer(None)
        assert _should_proxy_bearer_lookup(request, "US") is False

    def test_skips_when_non_bearer_scheme(self):
        raw = factory.post("/", data={}, format="json", HTTP_AUTHORIZATION="Basic abc123")
        request = Request(raw, parsers=[JSONParser()])
        assert _should_proxy_bearer_lookup(request, "US") is False

    def test_skips_when_empty_bearer(self):
        request = self._make_request_with_bearer("")
        assert _should_proxy_bearer_lookup(request, "US") is False

    @patch("ee.api.agentic_provisioning.region_proxy.find_oauth_access_token")
    def test_caches_existence_result(self, mock_find):
        mock_find.return_value = MagicMock()
        request = self._make_request_with_bearer("cacheable_token")

        assert _should_proxy_bearer_lookup(request, "US") is False
        assert _should_proxy_bearer_lookup(request, "US") is False

        mock_find.assert_called_once()

    @patch("ee.api.agentic_provisioning.region_proxy.find_oauth_access_token")
    def test_caches_non_existence_result(self, mock_find):
        mock_find.return_value = None
        request = self._make_request_with_bearer("unknown_cacheable_token")

        assert _should_proxy_bearer_lookup(request, "US") is True
        assert _should_proxy_bearer_lookup(request, "US") is True

        mock_find.assert_called_once()

    def test_different_tokens_have_independent_cache(self):
        with patch("ee.api.agentic_provisioning.region_proxy.find_oauth_access_token") as mock_find:
            mock_find.side_effect = [MagicMock(), None]
            req_known = self._make_request_with_bearer("token_a")
            req_unknown = self._make_request_with_bearer("token_b")
            assert _should_proxy_bearer_lookup(req_known, "US") is False
            assert _should_proxy_bearer_lookup(req_unknown, "US") is True


class TestProxyHeaderAllowlist(SimpleTestCase):
    @patch("ee.api.agentic_provisioning.region_proxy.requests")
    def test_strips_cookies_and_carries_the_caller_address(self, mock_requests):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.content = b'{"status": "ok"}'
        mock_response.json.return_value = {"status": "ok"}
        mock_requests.request.return_value = mock_response

        raw = factory.post(
            "/api/agentic/provisioning/account_requests",
            data={},
            format="json",
            HTTP_COOKIE="sessionid=secret123",
            HTTP_X_FORWARDED_FOR="203.0.113.7, 10.0.0.1",
            HTTP_STRIPE_SIGNATURE="t=123,v1=abc",
            HTTP_AUTHORIZATION="Bearer pha_test",
        )
        request = Request(raw, parsers=[JSONParser()])

        _proxy_to_region(request, "eu.posthog.com")

        call_kwargs = mock_requests.request.call_args
        forwarded_headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers", {})
        header_keys_lower = {k.lower() for k in forwarded_headers}

        assert "cookie" not in header_keys_lower
        assert "stripe-signature" not in header_keys_lower
        # Carried through, so the other region's per-IP limits key on the caller
        # rather than on this region's egress address.
        assert forwarded_headers["X-Forwarded-For"] == "203.0.113.7, 10.0.0.1"
        assert "authorization" in header_keys_lower
        assert "host" in header_keys_lower
        assert forwarded_headers["Host"] == "eu.posthog.com"


class TestDecoratorIntegration(ProvisioningTestBase):
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_unauthenticated_request_returns_401_without_proxying(self):
        res = self._post_api("/api/agentic/provisioning/account_requests", data={"email": "test@example.com"})
        assert res.status_code == 401

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_proxy_success_returns_proxied_response(self, mock_proxy):
        mock_proxy.return_value = JsonResponse({"type": "oauth", "oauth": {"code": "abc"}})
        payload = {"email": "test@example.com", "configuration": {"region": "EU"}}
        res = self._post_api("/api/agentic/provisioning/account_requests", data=payload)
        assert mock_proxy.called
        assert res.status_code == 200

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_body_region_proxy_failure_returns_502(self, mock_proxy):
        import requests

        mock_proxy.side_effect = requests.exceptions.ConnectionError("connection refused")
        payload = {"email": "test@example.com", "configuration": {"region": "EU"}}
        res = self._post_api("/api/agentic/provisioning/account_requests", data=payload)
        assert res.status_code == 502
        assert res.json()["error"]["code"] == "proxy_failed"

    @override_settings(CLOUD_DEPLOYMENT=None)
    def test_dev_skips_proxy_entirely(self):
        payload = {
            "email": "devuser@example.com",
            "configuration": {"region": "EU"},
            "scopes": ["query:read"],
        }
        res = self._post_as_partner("/api/agentic/provisioning/account_requests", data=payload)
        assert res.status_code == 200
        assert res.json()["type"] == "oauth"

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_matching_region_no_proxy(self):
        payload = {
            "email": "ususer@example.com",
            "configuration": {"region": "US"},
            "scopes": ["query:read"],
        }
        res = self._post_as_partner("/api/agentic/provisioning/account_requests", data=payload)
        assert res.status_code == 200
        assert res.json()["type"] == "oauth"


class TestBearerLookupDecoratorCoverage(ProvisioningTestBase):
    """Confirms every bearer-auth agentic endpoint proxies unknown tokens to the other region
    and handles known tokens locally."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self._local_token = self._get_bearer_token()

    def _resource_endpoints(self) -> list[tuple[str, str]]:
        return [
            ("POST", "/api/agentic/provisioning/resources"),
            ("GET", f"/api/agentic/provisioning/resources/{self.team.id}"),
            ("POST", f"/api/agentic/provisioning/resources/{self.team.id}/rotate_credentials"),
            ("POST", f"/api/agentic/provisioning/resources/{self.team.id}/remove"),
            ("POST", "/api/agentic/provisioning/deep_links"),
        ]

    def _call(self, method: str, url: str, token: str):
        data = {}
        if "deep_links" in url:
            data = {"purpose": "dashboard"}

        if method == "GET":
            return self._get_with_bearer(url, token=token)
        return self._post_with_bearer(url, data=data, token=token)

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_unknown_bearer_token_is_proxied_on_every_endpoint(self, mock_proxy):
        mock_proxy.return_value = JsonResponse({"status": "ok"}, status=200)

        for method, url in self._resource_endpoints():
            mock_proxy.reset_mock()
            cache.clear()
            self._call(method, url, "totally_unknown_token")
            assert mock_proxy.called, f"{method} {url} should have proxied unknown bearer to other region"

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_planted_bearer_memo_does_not_run_code(self, mock_proxy):
        mock_proxy.return_value = JsonResponse({"error": "invalid_token"}, status=401)
        token = "planted_bearer_token"
        memo_key = f"{BEARER_EXISTS_CACHE_PREFIX}{hashlib.sha256(token.encode()).hexdigest()}"
        with planted_redis_value(memo_key, RunsCodeWhenLoaded()) as runs:
            self._get_with_bearer(f"/api/agentic/provisioning/resources/{self.team.id}", token=token)
        assert runs == []

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_memo_outage_falls_back_to_the_db_for_a_local_bearer(self, mock_proxy):
        with patch("ee.api.agentic_provisioning.region_proxy.provisioning_memo_cache", UnreachableCache()):
            res = self._get_with_bearer(f"/api/agentic/provisioning/resources/{self.team.id}", token=self._local_token)
        assert res.status_code == 200
        assert not mock_proxy.called

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_known_bearer_token_is_not_proxied(self, mock_proxy):
        for method, url in self._resource_endpoints():
            mock_proxy.reset_mock()
            cache.clear()
            # A fresh token per iteration — the /remove handler revokes the token
            # when scope becomes empty, so one call can invalidate the next.
            token = self._get_bearer_token()
            self._call(method, url, token)
            assert not mock_proxy.called, f"{method} {url} should not proxy for a locally valid bearer token"


class TestRegionProxyThrottle(ProvisioningTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()
        process_forwarding_budget().clear()

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch.object(RegionProxyThrottle, "rate", "2/minute")
    @patch.object(RegionProxyThrottle, "outage_rate", "1/minute")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_redis_outage_still_forwards_codes_under_the_cap(self, mock_proxy):
        mock_proxy.return_value = JsonResponse({"access_token": "pha_from_the_other_region"})
        exchange = {"grant_type": "authorization_code", "code": "code_minted_in_the_other_region"}

        with (
            patch("ee.api.agentic_provisioning.region_proxy.provisioning_cache", UnreachableCache()),
            patch.object(RegionProxyThrottle, "cache", UnreachableCache()),
        ):
            forwarded = self._post_api("/api/agentic/oauth/token", data=exchange, HTTP_X_FORWARDED_FOR="198.51.100.1")
            mock_proxy.reset_mock()
            capped = self._post_api("/api/agentic/oauth/token", data=exchange, HTTP_X_FORWARDED_FOR="198.51.100.2")
            capped_reached_the_other_region = mock_proxy.called
            other_caller = self._post_api("/api/agentic/oauth/token", data=exchange, REMOTE_ADDR="203.0.113.7")

        assert forwarded.json()["access_token"] == "pha_from_the_other_region"
        assert capped.status_code == 429
        assert not capped_reached_the_other_region
        assert other_caller.json()["access_token"] == "pha_from_the_other_region"

    @parameterized.expand(
        [
            (
                "typed_envelope",
                "/api/agentic/provisioning/account_requests",
                {"email": "throttled@example.com", "configuration": {"region": "EU"}},
                "type",
            ),
            # Any resource id works: bearer_lookup proxies before the handler reads it.
            ("status_envelope", "/api/agentic/provisioning/resources/1", None, "status"),
        ]
    )
    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch.object(RegionProxyThrottle, "rate", "1/minute")
    @patch("ee.api.agentic_provisioning.region_proxy._proxy_to_region")
    def test_forwarding_is_capped_per_ip(self, _name, url, data, envelope_key, mock_proxy):
        mock_proxy.return_value = JsonResponse({"status": "ok"})

        def call(forwarded_for: str):
            if data is None:
                return self._get_with_bearer(
                    url, token="unknown_token_from_the_other_region", HTTP_X_FORWARDED_FOR=forwarded_for
                )
            return self._post_api(url, data=data, HTTP_X_FORWARDED_FOR=forwarded_for)

        assert call("198.51.100.1").status_code == 200
        assert mock_proxy.called

        mock_proxy.reset_mock()
        rejected = call("198.51.100.2")

        assert not mock_proxy.called, "over-budget requests must not reach the other region"
        assert rejected.status_code == 429
        assert rejected["Retry-After"]
        body = rejected.json()
        assert body[envelope_key] == "error"
        assert body["error"]["code"] == "rate_limited"


class TestRegionProxyCoverageContract(SimpleTestCase):
    """Catches forgotten ``region_proxy_strategy`` on bearer-auth endpoints.

    If you add a new endpoint that accepts a bearer access token, either declare
    ``region_proxy_strategy = "bearer_lookup"`` on it (or build on
    BearerResourceAPIView, which carries it) or add it to the allowlist here
    with a written reason."""

    REGION_AWARE_ENDPOINTS = {
        "ResourcesCreateView": "bearer_lookup",
        "ResourceDetailView": "bearer_lookup",
        "RotateCredentialsView": "bearer_lookup",
        "ResourceRemoveView": "bearer_lookup",
        "DeepLinksView": "bearer_lookup",
        "LimitsView": "bearer_lookup",
        "AccountRequestsView": "body_region",
        "OAuthTokenView": "token_lookup",
    }

    def test_all_region_aware_endpoints_declare_proxy_strategy(self):
        from ee.api.agentic_provisioning import views

        for view_name, expected_strategy in self.REGION_AWARE_ENDPOINTS.items():
            assert hasattr(views, view_name), f"View {view_name} is missing from the views package"
            declared_strategy = getattr(getattr(views, view_name), "region_proxy_strategy", None)
            assert declared_strategy == expected_strategy, (
                f"{view_name} must declare region_proxy_strategy = {expected_strategy!r} (found: {declared_strategy!r})"
            )


class TestCrossRegionLoopback(ProvisioningTestBase):
    """In-process E2E: mock the outbound HTTPS call inside _proxy_to_region so it re-enters
    this Django process with CLOUD_DEPLOYMENT flipped. Proves path, body, headers, and the
    response all round-trip correctly through a real US → EU → US loop."""

    def _loopback_other_region(self, other_region: str):
        """Build a mock side_effect that re-dispatches the proxied request via the Django
        test client with CLOUD_DEPLOYMENT set to `other_region`."""
        from urllib.parse import urlparse

        from django.test import Client

        captured: dict = {}

        def side_effect(method, url, headers=None, data=None, timeout=None):
            parsed = urlparse(url)
            path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            wsgi_headers = {}
            for key, value in (headers or {}).items():
                if key.lower() == "host":
                    continue
                wsgi_headers[f"HTTP_{key.upper().replace('-', '_')}"] = value

            captured["path"] = path
            captured["host"] = (headers or {}).get("Host")
            captured["body_bytes"] = data
            captured["method"] = method

            client = Client()
            with override_settings(CLOUD_DEPLOYMENT=other_region):
                response = client.generic(
                    method,
                    path,
                    data=data or b"",
                    content_type=(headers or {}).get("Content-Type", "application/json"),
                    **wsgi_headers,
                )

            fake = MagicMock()
            fake.status_code = response.status_code
            fake.content = response.content
            fake.headers = {"content-type": response.get("Content-Type", "application/json")}
            try:
                fake.json.return_value = response.json() if response.content else {}
            except ValueError:
                fake.json.side_effect = ValueError("no json")
            return fake

        return side_effect, captured

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy.requests.request")
    def test_account_request_loops_us_to_eu_and_back(self, mock_request):
        """account_requests with region=EU on the US instance should:
        1. Hit US's account_requests handler
        2. Trigger body_region proxy to EU
        3. EU creates the user and returns an oauth code
        4. US relays the EU response verbatim to the caller"""
        side_effect, captured = self._loopback_other_region("EU")
        mock_request.side_effect = side_effect

        payload = {
            "email": "loopback-eu-user@example.com",
            "configuration": {"region": "EU"},
            "scopes": ["query:read"],
        }

        res = self._post_as_partner("/api/agentic/provisioning/account_requests", data=payload)

        assert mock_request.called, "US instance should have proxied to EU"
        assert captured["host"] == "eu.posthog.com"
        assert captured["path"] == "/api/agentic/provisioning/account_requests"
        assert captured["method"] == "POST"
        assert b"loopback-eu-user@example.com" in captured["body_bytes"], (
            "body should be forwarded intact so EU sees the email"
        )

        assert res.status_code == 200
        body = res.json()
        assert body["type"] == "oauth"
        assert body["oauth"]["code"], "EU-issued auth code should surface back through US"

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy.requests.request")
    def test_bearer_request_loops_us_to_eu_when_token_unknown_locally(self, mock_request):
        """A bearer-auth resource call with a token that doesn't exist in US's DB should
        be proxied to EU, which may or may not know the token. We assert the proxy fired
        with the bearer preserved and the downstream status is relayed."""
        side_effect, captured = self._loopback_other_region("EU")
        mock_request.side_effect = side_effect

        unknown_token = "pha_totally_bogus_token_not_in_db"
        res = self._get_with_bearer(
            f"/api/agentic/provisioning/resources/{self.team.id}",
            token=unknown_token,
        )

        assert mock_request.called, "US should proxy bearer-auth resource call for unknown token"
        assert captured["host"] == "eu.posthog.com"
        assert captured["path"] == f"/api/agentic/provisioning/resources/{self.team.id}"
        forwarded_auth = [
            v for k, v in mock_request.call_args.kwargs["headers"].items() if k.lower() == "authorization"
        ]
        assert forwarded_auth == [f"Bearer {unknown_token}"], "bearer header must round-trip unchanged"

        assert res.status_code in (401, 403), "EU also doesn't know this token, should reject"

    @override_settings(CLOUD_DEPLOYMENT="US")
    @patch("ee.api.agentic_provisioning.region_proxy.requests.request")
    def test_proxy_loop_header_prevents_infinite_recursion(self, mock_request):
        """If EU ever sends a request back to US with the loop header, US must process
        locally instead of re-proxying."""
        from urllib.parse import urlparse

        from django.test import Client

        call_count = {"n": 0}

        def side_effect(method, url, headers=None, data=None, timeout=None):
            call_count["n"] += 1
            parsed = urlparse(url)
            wsgi_headers = {}
            for key, value in (headers or {}).items():
                if key.lower() == "host":
                    continue
                wsgi_headers[f"HTTP_{key.upper().replace('-', '_')}"] = value
            client = Client()
            with override_settings(CLOUD_DEPLOYMENT="EU"):
                response = client.generic(
                    method,
                    parsed.path,
                    data=data or b"",
                    content_type=(headers or {}).get("Content-Type", "application/json"),
                    **wsgi_headers,
                )
            fake = MagicMock()
            fake.status_code = response.status_code
            fake.content = response.content
            fake.headers = {"content-type": response.get("Content-Type", "application/json")}
            fake.json.return_value = response.json() if response.content else {}
            return fake

        mock_request.side_effect = side_effect

        payload = {
            "email": "loop-guard@example.com",
            "configuration": {"region": "EU"},
            "scopes": ["query:read"],
        }
        self._post_as_partner("/api/agentic/provisioning/account_requests", data=payload)

        assert call_count["n"] == 1, (
            f"proxy should fire exactly once (US→EU); got {call_count['n']} — loop header not respected"
        )
