from typing import Any, Optional

from unittest.mock import MagicMock

from parameterized import parameterized

from products.warehouse_sources.sources.mux import source as source_module
from products.warehouse_sources.sources.mux._config import MuxSourceConfig
from products.warehouse_sources.sources.mux.source import MuxSource
from products.warehouse_sources.sources.sdk import SourceFieldInputConfig
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, always, scripted_network


def _config() -> MuxSourceConfig:
    return MuxSourceConfig(access_token_id="my-token-id", secret_key="my-secret")


class TestMuxSourceConfig:
    def test_secret_key_is_marked_secret(self) -> None:
        fields = {f.name: f for f in MuxSource().get_source_config.fields}
        secret_field, token_field = fields["secret_key"], fields["access_token_id"]
        # Narrow the FieldType union so `.secret` is statically visible.
        assert isinstance(secret_field, SourceFieldInputConfig)
        assert isinstance(token_field, SourceFieldInputConfig)
        assert secret_field.secret is True
        assert token_field.secret is False


class TestMuxValidateCredentials:
    @parameterized.expand(
        [
            ("ok_no_schema", 200, None, True),
            ("ok_with_schema", 200, "assets", True),
            ("unauthorized_no_schema", 401, None, False),
            ("unauthorized_with_schema", 401, "assets", False),
            # 403 at source-create is accepted (token genuine, scope intentionally narrow)...
            ("forbidden_source_create", 403, None, True),
            # ...but rejected when validating a specific schema the user picked.
            ("forbidden_with_schema", 403, "assets", False),
            ("transport_error", None, None, False),
        ]
    )
    def test_validate_credentials(
        self, _name: str, status: Optional[int], schema_name: Optional[str], expected_ok: bool
    ) -> None:
        script = always(ConnectionError("reset")) if status is None else [ScriptedResponse(status=status)]
        with scripted_network(script) as network:
            ok, _msg = MuxSource().validate_credentials(_config(), team_id=1, schema_name=schema_name)

        assert ok is expected_ok
        assert {request.path for request in network.requests_log} == {"/video/v1/assets"}
        assert {request.param("limit") for request in network.requests_log} == {"1"}

    @parameterized.expand(
        [
            ("delivery_usage", "/video/v1/delivery-usage"),
            ("metric_overall", "/data/v1/metrics/views/overall"),
            ("incidents", "/data/v1/incidents"),
        ]
    )
    def test_schema_probe_uses_a_path_without_placeholders(self, schema_name: str, expected_path: str) -> None:
        with scripted_network([ScriptedResponse(status=200)]) as network:
            ok, _msg = MuxSource().validate_credentials(_config(), team_id=1, schema_name=schema_name)

        assert ok is True
        assert [request.path for request in network.requests_log] == [expected_path]


class TestMuxNonRetryableErrors:
    @parameterized.expand(
        [
            # The REST engine appends the Mux error `type` to the raise_for_status text as
            # `code=invalid_timeframe` (see rest_client `_error_identity`). The window is fixed for the
            # run, so retrying replays the same 400. The sync must stop and show a clear message instead.
            (
                "invalid_timeframe",
                "400 Client Error: Bad Request for url: https://api.mux.com/data/v1/errors | api error: code=invalid_timeframe",
            ),
            (
                "max_request_latency_bad_request",
                "400 Client Error: Bad Request for url: https://api.mux.com/data/v1/metrics/max_request_latency/timeseries?timeframe%5B%5D=1784040390&timeframe%5B%5D=1791816390&group_by=day | api error: code=bad_request",
            ),
        ]
    )
    def test_deterministic_client_errors_are_non_retryable(self, _name: str, observed_error: str) -> None:
        non_retryable = MuxSource().get_non_retryable_errors()
        assert any(key in observed_error for key in non_retryable)

    @parameterized.expand(
        [
            # A transient 5xx/timeout for this same metric+endpoint carries no query string (see
            # `_safe_url` in rest_client), so it must not collide with the bad_request entry above.
            (
                "max_request_latency_server_error",
                "HTTP 500 for https://api.mux.com/data/v1/metrics/max_request_latency/timeseries",
            ),
        ]
    )
    def test_transient_errors_remain_retryable(self, _name: str, other_error: str) -> None:
        non_retryable = MuxSource().get_non_retryable_errors()
        assert not any(key in other_error for key in non_retryable)


class TestMuxResumableWiring:
    def test_source_for_pipeline_plumbs_config_and_schema(self, monkeypatch: Any) -> None:
        captured: dict[str, Any] = {}
        sentinel = MagicMock()

        def fake_mux_source(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return sentinel

        monkeypatch.setattr(source_module, "mux_source", fake_mux_source)

        inputs = MagicMock()
        inputs.schema_name = "video_views"
        inputs.should_use_incremental_field = True
        inputs.db_incremental_field_last_value = "2023-01-01T00:00:00Z"
        manager = MagicMock()
        result = MuxSource().source_for_pipeline(_config(), manager, inputs)

        assert result is sentinel
        assert captured["access_token_id"] == "my-token-id"
        assert captured["secret_key"] == "my-secret"
        assert captured["endpoint"] == "video_views"
        assert captured["resumable_source_manager"] is manager
        # Incremental context must reach the transport so it can build the `timeframe[]` lower bound.
        assert captured["should_use_incremental_field"] is True
        assert captured["db_incremental_field_last_value"] == "2023-01-01T00:00:00Z"
