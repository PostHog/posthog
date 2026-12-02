import pytest
from unittest import mock

from products.warehouse_sources.sources.sdk.testing import RecordedRequest, ScriptedResponse, scripted_network
from products.warehouse_sources.sources.wordpress._config import WordpressSourceConfig
from products.warehouse_sources.sources.wordpress.source import WordpressSource
from products.warehouse_sources.sources.wordpress.wordpress import CANNOT_EDIT_ERROR, CREDENTIALS_REQUIRED_ERROR


class TestWordpressSource:
    def setup_method(self):
        self.source = WordpressSource()
        self.team_id = 123
        self.config = mock.MagicMock()
        self.config.site_url = "https://example.com"
        self.config.username = "admin"
        self.config.application_password = "app pass word"

    @pytest.mark.parametrize(
        "username, application_password, edit_status, expected_reasons, expected_requests",
        [
            (
                None,
                None,
                200,
                dict.fromkeys(["blocks", "block_revisions", "post_revisions"], CREDENTIALS_REQUIRED_ERROR),
                0,
            ),
            ("admin", "app pass word", 200, {}, 1),
            # A user below Contributor gets an empty view-context list, but a 403 under context=edit.
            ("admin", "app pass word", 403, dict.fromkeys(["blocks", "block_revisions"], CANNOT_EDIT_ERROR), 1),
        ],
    )
    def test_endpoint_permissions(
        self, username, application_password, edit_status, expected_reasons, expected_requests
    ):
        config = WordpressSourceConfig(
            site_url="https://example.com", username=username, application_password=application_password
        )
        endpoints = ["posts", "statuses", "blocks", "block_revisions", "post_revisions"]

        def fake_wordpress(request: RecordedRequest) -> ScriptedResponse:
            assert request.path == "/wp-json/wp/v2/blocks"
            if request.param("context") == "edit":
                return ScriptedResponse(
                    status=edit_status, json=[] if edit_status == 200 else {"code": "rest_forbidden_context"}
                )
            return ScriptedResponse(status=200, json=[])

        with scripted_network(fake_wordpress) as network:
            permissions = self.source.get_endpoint_permissions(config, self.team_id, endpoints)

        assert permissions == {endpoint: expected_reasons.get(endpoint) for endpoint in endpoints}
        assert network.requests == expected_requests
        # Auto-enabling new tables on an existing source reads should_sync_default only.
        schemas = self.source.get_schemas(config, self.team_id, names=endpoints)
        assert {schema.name for schema in schemas if not schema.should_sync_default} == {
            endpoint for endpoint, reason in expected_reasons.items() if reason == CREDENTIALS_REQUIRED_ERROR
        }

    def test_connection_host_fields(self):
        assert self.source.connection_host_fields == ["site_url"]

    @pytest.mark.parametrize("status_code", [429, 503])
    def test_exhausted_retryable_error_message_matches_retryable_error(self, status_code):
        # get_rows()'s fetch_page raises this once its own tenacity retry budget for a 429/5xx
        # response is exhausted. The status code and URL that follow are variable, so the
        # classifier must match on the stable prefix alone to keep this out of error tracking.
        raised = (
            f"WordPress API error (retryable): status={status_code}, url=https://example.com/wp-json/wp/v2/categories"
        )
        assert any(pattern.lower() in raised.lower() for pattern in self.source.get_retryable_errors())

    def test_tls_certificate_verify_failure_matches_non_retryable_error(self):
        # requests/urllib3's own message for a site whose TLS certificate fails chain-of-trust
        # verification (self-signed, expired, untrusted CA). get_rows()'s retry on
        # requests.exceptions.ConnectionError (SSLError's base class) exhausts without ever
        # succeeding, since the site's certificate doesn't change between attempts. The host and
        # path that follow are variable, so the classifier must match on the stable OpenSSL error
        # code alone to keep this out of error tracking.
        raised = (
            "HTTPSConnectionPool(host='example.com', port=443): Max retries exceeded with "
            "url: /wp-json/wp/v2/tags?per_page=100&orderby=id&order=asc (Caused by "
            "SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate "
            "verify failed: self-signed certificate (_ssl.c:1082)')))"
        )
        assert any(pattern.lower() in raised.lower() for pattern in self.source.get_non_retryable_errors())
