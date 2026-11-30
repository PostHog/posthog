from collections.abc import Iterator
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import botocore.exceptions
from aiobotocore.response import AioReadTimeoutError
from aiohttp import ClientPayloadError
from fsspec.implementations.memory import MemoryFileSystem
from parameterized import parameterized

from posthog.temporal.common.errors import NonReportableError

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.errors import (
    TransientObjectStoreError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import reader

_READER = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3.reader"


@pytest.fixture(autouse=True)
def _fresh_shared_client() -> Iterator[None]:
    reader._shared_s3 = None
    yield
    reader._shared_s3 = None


@pytest.fixture(autouse=True)
def _no_retry_delay() -> Iterator[None]:
    with patch(f"{_READER}._TRANSIENT_READ_RETRY_DELAY_SECONDS", 0):
        yield


_ENDPOINT = "https://bucket.s3.amazonaws.com/a.parquet"
_TRANSIENT_READS: list[tuple[str, Exception]] = [
    (
        "aiohttp_payload",
        ClientPayloadError(
            "Response payload is not completed: <ContentLengthError: 400, "
            "message='Not enough data to satisfy content length header.'>"
        ),
    ),
    ("botocore_streaming", botocore.exceptions.ResponseStreamingError(error="Connection broken")),
    ("botocore_incomplete", botocore.exceptions.IncompleteReadError(actual_bytes=10, expected_bytes=20)),
    ("body_read_timeout", AioReadTimeoutError(endpoint_url=_ENDPOINT, error=TimeoutError())),
    ("connection_closed", botocore.exceptions.ConnectionClosedError(endpoint_url=_ENDPOINT)),
]


def _client(open_error: Exception | None = None) -> MagicMock:
    s3 = MagicMock()
    if open_error is not None:
        s3.open.side_effect = open_error
    return s3


class TestReadParquetClientReuse:
    # Building an S3 client is an aiobotocore session plus credential resolution, which the loader
    # used to pay on every batch because the fsspec instance cache was cleared per message.

    @patch(f"{_READER}.pq.read_table", return_value=pa.table({"id": [1]}))
    @patch(f"{_READER}.get_s3_client")
    def test_consecutive_reads_share_one_client(self, mock_get_client: MagicMock, _read: MagicMock) -> None:
        mock_get_client.return_value = _client()

        reader.read_parquet("s3://bucket/a.parquet")
        reader.read_parquet("s3://bucket/b.parquet")
        reader.list_parquet_files("s3://bucket/folder")

        mock_get_client.assert_called_once_with(skip_instance_cache=True)

    @parameterized.expand([("loop_closed", RuntimeError("Event loop is closed")), *_TRANSIENT_READS])
    @patch(f"{_READER}.pq.read_table", return_value=pa.table({"id": [1]}))
    @patch(f"{_READER}.get_s3_client")
    def test_a_failed_read_is_retried_once_on_a_new_client(
        self, _name: str, error: Exception, mock_get_client: MagicMock, _read: MagicMock
    ) -> None:
        dead, live = _client(error), _client()
        mock_get_client.side_effect = [dead, live]

        table = reader.read_parquet("s3://bucket/a.parquet")

        assert table.num_rows == 1
        assert mock_get_client.call_count == 2
        live.open.assert_called_once_with("bucket/a.parquet", "rb")

    @parameterized.expand(_TRANSIENT_READS)
    @patch(f"{_READER}.get_s3_client")
    def test_a_read_that_fails_twice_raises_a_transient_object_store_error(
        self, _name: str, error: Exception, mock_get_client: MagicMock
    ) -> None:
        mock_get_client.side_effect = [_client(error), _client(error)]

        with pytest.raises(TransientObjectStoreError) as exc_info:
            reader.read_parquet("s3://bucket/a.parquet")

        assert isinstance(exc_info.value, NonReportableError)
        assert exc_info.value.__cause__ is error
        assert mock_get_client.call_count == 2

    @parameterized.expand(
        [
            ("other_runtime_error", RuntimeError("parquet footer is corrupt")),
            ("missing_object", FileNotFoundError("bucket/a.parquet")),
            ("permission", PermissionError("denied")),
            ("ssl", botocore.exceptions.SSLError(endpoint_url=_ENDPOINT, error="certificate verify failed")),
        ]
    )
    @patch(f"{_READER}.get_s3_client")
    def test_other_read_failures_keep_the_client_and_propagate(
        self, _name: str, error: Any, mock_get_client: MagicMock
    ) -> None:
        # A missing or forbidden object is not a client fault; rebuilding would only hide it and cost a
        # session per failing batch.
        mock_get_client.return_value = _client(error)

        with pytest.raises(type(error)):
            reader.read_parquet("s3://bucket/a.parquet")

        mock_get_client.assert_called_once()
        assert reader._shared_s3 is mock_get_client.return_value


def _hogql_types(table: pa.Table) -> dict[str, str]:
    schema = HogQLSchema()
    schema.add_pyarrow_table(table)
    return schema.to_hogql_types()


class TestReadParquetFirstValues:
    # A redelivered final batch types its string columns from this read. A column typed as a plain
    # string where the full batch gives JSON changes how every later query reads that column.

    @parameterized.expand(
        [
            ("json_in_the_first_row", ['{"a": 1}', "x", "y", "z"], "StringJSONDatabaseField"),
            ("json_array", ["[1, 2]", None, None, None], "StringJSONDatabaseField"),
            ("plain_string_before_json", ["plain", '{"a": 1}', None, None], "StringDatabaseField"),
            ("json_after_nulls_in_a_later_row_group", [None, None, None, '{"a": 1}'], "StringJSONDatabaseField"),
            ("json_after_a_null_in_the_same_row_group", [None, '{"a": 1}', "x", "y"], "StringJSONDatabaseField"),
            ("all_null", [None, None, None, None], "StringDatabaseField"),
            ("no_rows", [], "StringDatabaseField"),
            ("invalid_utf8_before_json", [None, b"\x90\x01", '{"a": 1}', None], "StringDatabaseField"),
            ("json_with_invalid_utf8", [None, None, b'{"a": "\x90"}', "x"], "StringJSONDatabaseField"),
        ]
    )
    @patch(f"{_READER}.get_s3_client")
    def test_types_each_column_as_the_full_batch_does(
        self, _name: str, payload: list[str | bytes | None], expected_payload_type: str, mock_get_client: MagicMock
    ) -> None:
        rows = len(payload)
        # Parquet reads skip UTF-8 validation, so a string column can carry raw bytes from the source.
        raw_payload = [value.encode() if isinstance(value, str) else value for value in payload]
        table = pa.table(
            {
                "id": pa.array(range(rows), pa.int64()),
                "payload": pa.array(raw_payload, pa.binary()).view(pa.string()),
                "other": pa.array(["plain"] * rows, pa.string()),
                "raw": pa.array([b"{"] * rows, pa.binary()),
                "seen_at": pa.array([None] * rows, pa.timestamp("us")),
                "tags": pa.array([["{"]] * rows, pa.list_(pa.string())),
                "a.b": pa.array(['{"a": 1}'] * rows, pa.string()),
                "a": pa.array([{"b": None}] * rows, pa.struct([("b", pa.string())])),
            }
        )
        store = MemoryFileSystem()
        with store.open("bucket/first-values.parquet", "wb") as f:
            pq.write_table(table, f, row_group_size=2)
        mock_get_client.return_value = store

        first_values = reader.read_parquet_first_values("s3://bucket/first-values.parquet")

        assert first_values.num_rows == 1
        assert first_values.schema.equals(table.schema)
        assert _hogql_types(first_values) == _hogql_types(table)
        assert _hogql_types(first_values)["payload"] == expected_payload_type
