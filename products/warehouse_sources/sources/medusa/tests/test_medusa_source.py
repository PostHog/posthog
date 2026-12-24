import threading
from collections.abc import Iterator
from typing import Any

import pytest
from unittest import mock

from requests import Response

from products.warehouse_sources.sources.medusa._config import MedusaSourceConfig
from products.warehouse_sources.sources.medusa.medusa import _read_capped
from products.warehouse_sources.sources.medusa.source import HTTPS_REQUIRED_MESSAGE, INVALID_URL_MESSAGE, MedusaSource
from products.warehouse_sources.sources.sdk import SourceInputs
from products.warehouse_sources.sources.sdk.testing import error_message_matches

SOURCE_MODULE = "products.warehouse_sources.sources.medusa.source"
MEDUSA_MODULE = "products.warehouse_sources.sources.medusa.medusa"


def _make_inputs(**overrides: Any) -> SourceInputs:
    defaults: dict[str, Any] = {
        "schema_name": "Orders",
        "schema_id": "schema-1",
        "source_id": "source-1",
        "team_id": 123,
        "should_use_incremental_field": False,
        "db_incremental_field_last_value": None,
        "db_incremental_field_earliest_value": None,
        "incremental_field": None,
        "incremental_field_type": None,
        "job_id": "job-1",
        "logger": mock.MagicMock(),
        "reset_pipeline": False,
    }
    defaults.update(overrides)
    return SourceInputs(**defaults)


class TestMedusaSource:
    def setup_method(self) -> None:
        self.source = MedusaSource()
        self.team_id = 123
        self.config = MedusaSourceConfig(base_url="https://store.example.com", api_key="sk_test")

    def test_base_url_is_a_connection_host_field(self) -> None:
        # Changing base_url must force the API key to be re-entered, so the stored key is
        # never sent to a freshly-specified host.
        assert self.source.connection_host_fields == ["base_url"]

    @pytest.mark.parametrize(
        ("base_url", "expected_message"),
        [
            ("", INVALID_URL_MESSAGE),
            ("http://store.example.com", HTTPS_REQUIRED_MESSAGE),
            ("https://user:pass@store.example.com", INVALID_URL_MESSAGE),
        ],
    )
    def test_validate_credentials_rejects_unsafe_urls_before_probing(
        self, base_url: str, expected_message: str
    ) -> None:
        config = MedusaSourceConfig(base_url=base_url, api_key="sk_test")
        with mock.patch(f"{SOURCE_MODULE}.validate_medusa_credentials") as mock_probe:
            is_valid, message = self.source.validate_credentials(config, self.team_id)

        assert (is_valid, message) == (False, expected_message)
        mock_probe.assert_not_called()

    def test_validate_credentials_rejects_disallowed_hosts_before_probing(self) -> None:
        with (
            mock.patch.object(MedusaSource, "is_database_host_valid", return_value=(False, "Host is not allowed")),
            mock.patch(f"{SOURCE_MODULE}.validate_medusa_credentials") as mock_probe,
        ):
            is_valid, message = self.source.validate_credentials(self.config, self.team_id)

        assert (is_valid, message) == (False, "Host is not allowed")
        mock_probe.assert_not_called()

    @pytest.mark.parametrize(
        ("probe_result", "expected_valid", "expected_message_part"),
        [
            ((False, None), False, "Couldn't connect"),
        ],
    )
    def test_validate_credentials_maps_probe_results(
        self,
        probe_result: tuple[bool, int | None],
        expected_valid: bool,
        expected_message_part: str | None,
    ) -> None:
        with (
            mock.patch.object(MedusaSource, "is_database_host_valid", return_value=(True, None)),
            mock.patch(f"{SOURCE_MODULE}.validate_medusa_credentials", return_value=probe_result),
        ):
            is_valid, message = self.source.validate_credentials(self.config, self.team_id)

        assert is_valid is expected_valid
        if expected_message_part is None:
            assert message is None
        else:
            assert message is not None and expected_message_part in message

    def test_source_for_pipeline_rejects_unknown_schema(self) -> None:
        manager = mock.MagicMock()
        with pytest.raises(ValueError, match="Unknown Medusa schema"):
            self.source.source_for_pipeline(self.config, manager, _make_inputs(schema_name="Fulfillments"))

    def test_slow_response_body_is_retryable_not_reported(self) -> None:
        release = threading.Event()

        def stalled_stream(*_args: Any, **_kwargs: Any) -> Iterator[bytes]:
            release.wait()
            yield b"{}"

        response = Response()
        response.status_code = 200
        response.raw = mock.MagicMock()
        response.raw.stream.side_effect = stalled_stream

        try:
            with mock.patch(f"{MEDUSA_MODULE}.READ_DEADLINE_SECONDS", 0.01):
                with pytest.raises(ValueError) as exc_info:
                    _read_capped(response)
        finally:
            release.set()

        error_msg = str(exc_info.value)
        assert error_message_matches(error_msg, self.source.get_retryable_errors())
        assert not error_message_matches(error_msg, self.source.get_non_retryable_errors())
