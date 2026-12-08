from datetime import date

import pytest
from unittest import mock

import requests

from products.warehouse_sources.sources.langfuse._config import LangfuseSourceConfig
from products.warehouse_sources.sources.langfuse.settings import ENDPOINTS, endpoints_for_version
from products.warehouse_sources.sources.langfuse.source import LangfuseSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver


class TestLangfuseSource:
    def setup_method(self):
        self.source = LangfuseSource()
        self.team_id = 123
        self.config = mock.MagicMock()
        self.config.host = "https://cloud.langfuse.com"
        self.config.public_key = "pk-lf-key"
        self.config.secret_key = "sk-lf-key"

    def test_legacy_versions_carry_the_vendor_sunset_and_default_is_v3(self):
        assert self.source.default_version == "v3"
        assert self.source.supported_versions == ("v1", "v2", "v3")

        for legacy in ("v1", "v2"):
            deprecation = self.source.get_version_deprecation(legacy)
            assert deprecation is not None
            assert deprecation.sunset_at == date(2026, 11, 16)
        assert self.source.get_version_deprecation("v3") is None

    def test_endpoints_for_version_rejects_an_unknown_pin(self):
        with pytest.raises(ValueError, match="Unsupported Langfuse API version"):
            endpoints_for_version("v4")

    def test_exhausted_connection_pool_error_is_classified_retryable(self):
        # Matches the message urllib3 raises once `get_rows`'s tenacity retry (which covers read
        # timeouts and connection failures, not just 429/422/5xx) exhausts its budget — keeps this
        # transient, self-recovering failure out of error tracking instead of reaching
        # `logger.aexception`.
        observed_error = (
            "HTTPSConnectionPool(host='us.cloud.langfuse.com', port=443): Max retries exceeded with "
            "url: /api/public/traces?limit=50&orderBy=timestamp.asc&page=5339 (Caused by "
            "ReadTimeoutError(\"HTTPSConnectionPool(host='us.cloud.langfuse.com', port=443): "
            'Read timed out. (read timeout=60)"))'
        )
        assert any(pattern in observed_error for pattern in self.source.get_retryable_errors())

    @pytest.mark.parametrize(
        "observed_error",
        ["Connection broken: IncompleteRead(20474 bytes read, 12278 more expected)", "Response ended prematurely"],
    )
    def test_exhausted_chunked_transfer_error_is_classified_retryable(self, observed_error):
        # Matches the message requests raises when a chunked body breaks mid-transfer and
        # get_rows's tenacity retry exhausts its budget — keeps this transient, self-recovering
        # failure out of error tracking instead of reaching `logger.aexception`.
        assert any(pattern in observed_error for pattern in self.source.get_retryable_errors())

    @pytest.mark.parametrize(
        "api_version, expected",
        [
            ("v1", set(ENDPOINTS)),
            ("v2", set(ENDPOINTS)),
            ("v3", set(ENDPOINTS) - {"traces", "sessions"}),
            (None, set(ENDPOINTS) - {"traces", "sessions"}),
        ],
    )
    def test_get_schemas_discovers_the_pinned_version_catalog(self, api_version, expected):
        schemas = self.source.get_schemas(self.config, self.team_id, api_version=api_version)
        assert {s.name for s in schemas} == expected

    @pytest.mark.parametrize(
        "api_version, endpoint",
        [("v1", "traces"), ("v2", "sessions"), ("v3", "observations")],
    )
    def test_source_for_pipeline_reads_tables_served_by_the_pin(self, api_version, endpoint):
        driver = SourceDriver(
            self.source,
            LangfuseSourceConfig(host="https://cloud.langfuse.com", public_key="pk-lf-key", secret_key="sk-lf-key"),
        )
        result = driver.run(
            endpoint, [ScriptedResponse(json={"data": [], "meta": {"totalPages": 1}})], api_version=api_version
        )
        assert result.raised is None
        assert result.response is not None
        assert result.response.name == endpoint

    @pytest.mark.parametrize("endpoint", ["traces", "sessions"])
    def test_v3_refuses_retired_tables_with_a_non_retryable_error(self, endpoint):
        driver = SourceDriver(
            self.source,
            LangfuseSourceConfig(host="https://cloud.langfuse.com", public_key="pk-lf-key", secret_key="sk-lf-key"),
        )
        result = driver.run(endpoint, [], api_version="v3")
        assert isinstance(result.raised, ValueError)
        assert result.requests == []
        assert any(pattern in str(result.raised) for pattern in self.source.get_non_retryable_errors())

    @pytest.mark.parametrize("api_version, endpoint", [("v1", "traces"), ("v2", "sessions")])
    def test_legacy_endpoint_sunset_is_classified_non_retryable(self, api_version, endpoint):
        # A source still pinned to v1/v2 reaches the live API instead of the config-time check
        # above, and gets this 410 on every attempt once Langfuse Cloud retires the route.
        driver = SourceDriver(
            self.source,
            LangfuseSourceConfig(host="https://cloud.langfuse.com", public_key="pk-lf-key", secret_key="sk-lf-key"),
        )
        result = driver.run(endpoint, [ScriptedResponse(status=410)], api_version=api_version)
        assert isinstance(result.raised, requests.HTTPError)
        assert any(pattern in str(result.raised) for pattern in self.source.get_non_retryable_errors())
