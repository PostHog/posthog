from typing import Any

from unittest import mock

from parameterized import parameterized

from products.warehouse_sources.sources.framer._config import FramerSourceConfig
from products.warehouse_sources.sources.framer.source import (
    FRAMER_BUSY_MESSAGE,
    FRAMER_NOT_ANSWERING_MESSAGE,
    FramerSource,
)
from products.warehouse_sources.sources.sdk.testing import error_message_matches


def _config() -> FramerSourceConfig:
    return FramerSourceConfig(project_url="https://framer.com/projects/My-Site--" + "a" * 20, api_key="key")


def _inputs(schema_name: str, api_version: str | None = None) -> Any:
    inputs = mock.MagicMock()
    inputs.schema_name = schema_name
    inputs.api_version = api_version
    return inputs


class TestFramerSource:
    @parameterized.expand(
        [
            (None, "5.1.0"),  # no pin falls back to default_version
            ("0.1.29", "0.1.29"),
            ("9.9.9", "9.9.9"),  # a stored pin is honored verbatim
        ]
    )
    def test_source_for_pipeline_plumbs_config(self, api_version: str | None, expected_version: str) -> None:
        source = FramerSource()
        sentinel = mock.MagicMock()
        inputs = _inputs("CollectionItems", api_version=api_version)
        with mock.patch(
            "products.warehouse_sources.sources.framer.source.framer_source",
            return_value=sentinel,
        ) as factory:
            assert source.source_for_pipeline(_config(), inputs) is sentinel
        factory.assert_called_once_with(
            project=_config().project_url,
            api_key="key",
            endpoint="CollectionItems",
            protocol_version=expected_version,
            logger=inputs.logger,
        )

    @parameterized.expand(
        [
            ("Framer API error POOL_EXHAUSTED: busy", FRAMER_BUSY_MESSAGE),
            (
                "Framer API error SERVER_BUSY: Framer is very busy right now. Please try again in a few minutes.",
                FRAMER_BUSY_MESSAGE,
            ),
            ("Framer API error TIMEOUT: Timed out waiting for a response", FRAMER_NOT_ANSWERING_MESSAGE),
            ("Framer API error CONNECTION_CLOSED: Connection closed", FRAMER_NOT_ANSWERING_MESSAGE),
            ("Framer API error INTERNAL: Navigation failed: connection", FRAMER_NOT_ANSWERING_MESSAGE),
            ("Framer API error INTERNAL: Navigation failed: network", FRAMER_NOT_ANSWERING_MESSAGE),
        ]
    )
    def test_transient_channel_errors_stay_retryable(self, observed_error: str, exhausted_message: str) -> None:
        source = FramerSource()
        assert not error_message_matches(observed_error, source.get_non_retryable_errors().keys())
        assert error_message_matches(observed_error, source.get_retryable_errors())
        first_match = next(
            message
            for pattern, message in source.get_retry_exhausted_errors().items()
            if error_message_matches(observed_error, [pattern])
        )
        assert first_match == exhausted_message
