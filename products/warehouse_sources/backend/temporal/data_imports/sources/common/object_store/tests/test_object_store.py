import io
import os
import re
import csv
import gzip
import json
import tempfile
import dataclasses
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, Literal, cast

import pytest
from unittest.mock import AsyncMock, MagicMock, call, patch

from django.test import override_settings

import boto3
import pyarrow as pa
import structlog
import pyarrow.fs as pa_fs
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from botocore.awsrequest import AWSResponse
from botocore.compat import HTTPHeaders
from botocore.exceptions import ClientError
from botocore.response import StreamingBody
from botocore.stub import Stubber
from deltalake import DeltaTable, write_deltalake
from deltalake.exceptions import DeltaError, TableNotFoundError
from fsspec.implementations.local import LocalFileSystem
from parameterized import parameterized
from urllib3.response import HTTPResponse

from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store import (
    delta,
    filesystem,
    formats,
    source_base,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.config import (
    CsvOptions,
    DiscoveryOptions,
    FileFormat,
    ObjectStoreConfig,
    ObjectStoreProvider,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.csv_types import CsvColumnType
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.delta import (
    ObjectStorageDeltaCursor,
    iter_delta_tables,
    plan_delta_read,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.discovery import (
    TableDefinition,
    explain_no_tables,
    group_tables,
    resolve_table_files,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.errors import (
    ACCESS_DENIED_ERROR,
    BLOCKED_LOCATION_ERROR,
    FILE_PARSE_ERROR,
    FILE_REMOVED_ERROR,
    INVALID_CONFIG_ERROR,
    NO_IMPORTABLE_FILES_ERROR,
    NO_SUCH_BUCKET_ERROR,
    NO_TABLE_FILES_ERROR,
    TOO_MANY_FILES_ERROR,
    WRONG_REGION_ERROR,
    ObjectStorageError,
    translate_storage_error,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.filesystem import (
    ObjectStore,
    S3ObjectStore,
    StoredObject,
    lookup_s3_bucket_region,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.formats import (
    iter_csv_tables,
    iter_file_tables,
    iter_jsonl_tables,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.incremental import (
    FileSelection,
    listing_digest,
    plan_mirror,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.settings import (
    JSONL_CHUNK_ROWS,
    MAX_TABLE_OBJECTS,
    MAX_TABLES,
    PARQUET_BATCH_ROWS,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.source_base import (
    iter_table,
    validate_store_location,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.tests.fake_source import (
    STORE_BUILDERS,
    FakeObjectStorageConfig,
    FakeObjectStorageSource,
    PrefixScopedS3Client,
    bucket_root_store,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import ReplaceScope

MODIFIED_AT = datetime(2024, 5, 1, 12, 0, tzinfo=UTC)
LOGGER = structlog.get_logger()


def stored(path: str) -> StoredObject:
    return StoredObject(path=path, size=10, modified_at=MODIFIED_AT)


class _FsspecLikeFile:
    """Like an fsspec file, `readline` takes no size."""

    def __init__(self, content: bytes) -> None:
        self._buffer = io.BytesIO(content)

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)

    def readline(self) -> bytes:
        return self._buffer.readline()


def local_store(root: Path) -> ObjectStore:
    return ObjectStore(fs=LocalFileSystem(), root=str(root.resolve()), delta_uri_prefix="", delta_storage_options={})


def summarize(tables: list[TableDefinition]) -> list[tuple[str, str, str | None, str, str, list[str]]]:
    return [
        (table.name, table.kind, table.scope, table.path, table.file_format, [f.path for f in table.files])
        for table in tables
    ]


def read_rows(store: ObjectStore, table: TableDefinition) -> list[dict]:
    return [row for batch in iter_table(store, table, LOGGER) for row in batch.to_pylist()]


class TestGroupTables:
    @parameterized.expand(
        [
            (
                "delta_folder_is_one_table_and_hides_its_files",
                [
                    "sales/_delta_log/00000000000000000000.json",
                    "sales/part-0.parquet",
                    "events/a.csv",
                ],
                DiscoveryOptions(),
                [
                    ("sales", "delta", None, "sales", "delta", []),
                    ("events", "files", "folder", "events", "csv", ["events/a.csv"]),
                ],
            ),
            (
                "root_files_are_one_table_each",
                ["orders.csv.gz", "users.jsonl", "notes.txt"],
                DiscoveryOptions(),
                [
                    ("orders", "files", "file", "orders.csv.gz", "csv", ["orders.csv.gz"]),
                    ("users", "files", "file", "users.jsonl", "jsonl", ["users.jsonl"]),
                ],
            ),
            (
                "hive_partitions_fold_into_the_table_above",
                ["events/year=2024/month=01/a.parquet", "events/year=2024/month=02/b.parquet"],
                DiscoveryOptions(),
                [
                    (
                        "events",
                        "files",
                        "folder",
                        "events",
                        "parquet",
                        ["events/year=2024/month=01/a.parquet", "events/year=2024/month=02/b.parquet"],
                    ),
                ],
            ),
            (
                "hive_partitions_under_the_root_name_the_table_after_the_root",
                ["year=2024/a.parquet"],
                DiscoveryOptions(),
                [("exports", "files", "folder", "", "parquet", ["year=2024/a.parquet"])],
            ),
            (
                "combine_puts_every_file_in_one_table_and_keeps_delta_tables",
                ["a.csv", "daily/b.csv", "sales/_delta_log/0.json"],
                DiscoveryOptions(combined_table_name="All Orders"),
                [
                    ("sales", "delta", None, "sales", "delta", []),
                    ("all_orders", "files", "all", "", "csv", ["a.csv", "daily/b.csv"]),
                ],
            ),
            (
                "combine_with_mixed_formats_reads_each_file_by_extension",
                ["a.csv", "b.parquet"],
                DiscoveryOptions(combined_table_name="mixed"),
                [("mixed", "files", "all", "", "infer", ["a.csv", "b.parquet"])],
            ),
            (
                "delta_format_offers_only_delta_tables",
                ["a.csv", "sales/_delta_log/0.json", "sales/p.parquet"],
                DiscoveryOptions(file_format="delta"),
                [("sales", "delta", None, "sales", "delta", [])],
            ),
            (
                "explicit_format_reads_any_extension_and_skips_delta_tables",
                ["exports/a.txt", "exports/b", "sales/_delta_log/0.json", "sales/p.parquet"],
                DiscoveryOptions(file_format="csv_no_header"),
                [("exports", "files", "folder", "exports", "csv_no_header", ["exports/a.txt", "exports/b"])],
            ),
            (
                "spark_bookkeeping_files_are_skipped",
                ["out/_SUCCESS", "out/.part-0.crc", "out/_temporary/x.csv", "out/part-0.csv"],
                DiscoveryOptions(),
                [("out", "files", "folder", "out", "csv", ["out/part-0.csv"])],
            ),
            (
                "a_hive_partition_folder_whose_key_starts_with_an_underscore_holds_data",
                ["orders/_ph_partition_key=2024-w10/part.parquet", "orders/_ph_partition_key=2024-w11/part.parquet"],
                DiscoveryOptions(),
                [
                    (
                        "orders",
                        "files",
                        "folder",
                        "orders",
                        "parquet",
                        [
                            "orders/_ph_partition_key=2024-w10/part.parquet",
                            "orders/_ph_partition_key=2024-w11/part.parquet",
                        ],
                    ),
                ],
            ),
            (
                "nested_underscore_hive_partitions_fold_into_the_table_above",
                ["orders/_a=1/_b=2/part.parquet", "orders/_a=1/_b=3/part.parquet"],
                DiscoveryOptions(),
                [
                    (
                        "orders",
                        "files",
                        "folder",
                        "orders",
                        "parquet",
                        ["orders/_a=1/_b=2/part.parquet", "orders/_a=1/_b=3/part.parquet"],
                    ),
                ],
            ),
            (
                "bookkeeping_stays_skipped_inside_an_underscore_partition",
                [
                    "orders/_ph_partition_key=2024-w10/_SUCCESS",
                    "orders/_ph_partition_key=2024-w10/_committed_123",
                    "orders/_ph_partition_key=2024-w10/.part.parquet.crc",
                    "orders/_ph_partition_key=2024-w10/_temporary/x.parquet",
                    "orders/_temporary/_a=1/x.parquet",
                    "orders/.hidden=1/x.parquet",
                    "orders/_ph_partition_key=2024-w10/part.parquet",
                ],
                DiscoveryOptions(),
                [
                    (
                        "orders",
                        "files",
                        "folder",
                        "orders",
                        "parquet",
                        ["orders/_ph_partition_key=2024-w10/part.parquet"],
                    ),
                ],
            ),
            (
                "a_delta_table_under_an_underscore_partition_folder_is_found",
                ["_region=eu/sales/_delta_log/0.json", "_temporary/sales/_delta_log/0.json"],
                DiscoveryOptions(),
                [("region_eu_sales", "delta", None, "_region=eu/sales", "delta", [])],
            ),
            (
                "a_folder_with_two_formats_names_a_table_per_format",
                ["data/a.csv", "data/b.parquet"],
                DiscoveryOptions(),
                [
                    ("data_csv", "files", "folder", "data", "csv", ["data/a.csv"]),
                    ("data_parquet", "files", "folder", "data", "parquet", ["data/b.parquet"]),
                ],
            ),
            (
                "names_that_sanitize_alike_get_a_suffix",
                ["a-b.csv", "a_b.csv"],
                DiscoveryOptions(),
                [
                    ("a_b", "files", "file", "a-b.csv", "csv", ["a-b.csv"]),
                    ("a_b_2", "files", "file", "a_b.csv", "csv", ["a_b.csv"]),
                ],
            ),
        ]
    )
    def test_group_tables(
        self,
        _name: str,
        paths: list[str],
        options: DiscoveryOptions,
        expected: list[tuple[str, str, str | None, str, str, list[str]]],
    ) -> None:
        tables = group_tables([stored(path) for path in paths], options, root_name="exports")

        assert summarize(tables) == expected

    @parameterized.expand(
        [
            (
                "star_stays_in_its_folder",
                ["a.csv", "daily/b.csv"],
                "*.csv",
                "",
                DiscoveryOptions(),
                [("a", "files", "file", "a.csv", "csv", ["a.csv"])],
            ),
            (
                "double_star_crosses_folders",
                ["a.csv", "daily/b.csv", "daily/c.json"],
                "**.csv",
                "",
                DiscoveryOptions(),
                [
                    ("a", "files", "file", "a.csv", "csv", ["a.csv"]),
                    ("daily", "files", "folder", "daily", "csv", ["daily/b.csv"]),
                ],
            ),
            (
                "underscore_hive_partitions_under_the_root_make_one_table",
                [
                    "_part_key=2024-w10/part-0.parquet",
                    "_part_key=2024-w11/part-0.parquet",
                    "_part_key=2024-w11/_SUCCESS",
                    "notes.txt",
                ],
                "**/*.parquet",
                "",
                DiscoveryOptions(),
                [
                    (
                        "orders",
                        "files",
                        "folder",
                        "",
                        "parquet",
                        ["_part_key=2024-w10/part-0.parquet", "_part_key=2024-w11/part-0.parquet"],
                    )
                ],
            ),
            (
                "a_delta_table_needs_the_pattern_to_match_one_of_its_files",
                ["sales/_delta_log/0.json", "sales/p.parquet", "refunds/_delta_log/0.json", "a.csv"],
                "**.parquet",
                "",
                DiscoveryOptions(),
                [("sales", "delta", None, "sales", "delta", [])],
            ),
        ]
    )
    def test_url_selection(
        self,
        _name: str,
        paths: list[str],
        pattern: str | None,
        listing_prefix: str,
        options: DiscoveryOptions,
        expected: list[tuple[str, str, str | None, str, str, list[str]]],
    ) -> None:
        tables = group_tables(
            [stored(path) for path in paths],
            options,
            root_name="orders",
            pattern=pattern,
            listing_prefix=listing_prefix,
        )

        assert summarize(tables) == expected

    def test_a_combined_table_lists_only_its_listing_prefix_at_sync(self, tmp_path: Path) -> None:
        for path in ("daily/a.csv", "daily/2024/b.csv", "daily-archive/c.csv", "other.csv"):
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text("id\n1\n")
        [table] = group_tables(
            [stored("daily/a.csv")],
            DiscoveryOptions(combined_table_name="daily"),
            root_name="r",
            listing_prefix="daily",
        )

        resolved = resolve_table_files(local_store(tmp_path), table)

        assert [f.path for f in resolved.files] == ["daily/2024/b.csv", "daily/a.csv"]

    def test_metadata_round_trip_rebuilds_the_same_table(self) -> None:
        options = DiscoveryOptions(file_format="csv_no_header", allow_double_quotes=False)
        [table] = group_tables([stored("exports/a.txt")], options, root_name="root", pattern="**.txt")

        rebuilt = TableDefinition.from_schema_metadata(table.name, table.schema_metadata())

        assert rebuilt is not None
        assert rebuilt.same_location(table)
        assert (rebuilt.csv, rebuilt.pattern, rebuilt.source_format) == (
            CsvOptions(has_header=False, allow_double_quotes=False),
            "**.txt",
            "csv_no_header",
        )

    @parameterized.expand(
        [
            ("missing", None),
            ("unknown_kind", {"kind": "folder", "path": "a", "format": "csv"}),
            ("files_without_scope", {"kind": "files", "path": "a", "format": "csv"}),
            ("unknown_format", {"kind": "files", "scope": "folder", "path": "a", "format": "xml"}),
        ]
    )
    def test_unusable_metadata_falls_back_to_discovery(self, _name: str, metadata: dict | None) -> None:
        assert TableDefinition.from_schema_metadata("a", metadata) is None


class TestTableLimit:
    def test_names_that_sanitize_alike_get_increasing_suffixes(self) -> None:
        objects = [stored(f"{name}.csv") for name in ("a-b", "a_b", "a b", "a.b")]

        names = [table.name for table in group_tables(objects, DiscoveryOptions(), root_name="root")]

        assert sorted(names) == ["a_b", "a_b_2", "a_b_3", "a_b_4"]

    def test_an_unknown_file_format_is_an_invalid_config(self) -> None:
        with pytest.raises(ObjectStorageError, match=INVALID_CONFIG_ERROR):
            DiscoveryOptions(file_format="avro")  # type: ignore[arg-type]

    def test_discovery_stops_at_the_table_limit_but_resolving_a_table_does_not(self) -> None:
        objects = [stored(f"file_{index:05d}.csv") for index in range(MAX_TABLES + 1)]

        assert len(group_tables(objects, DiscoveryOptions(), root_name="root")) == MAX_TABLES
        assert len(group_tables(objects, DiscoveryOptions(), root_name="root", max_tables=None)) == MAX_TABLES + 1


class TestExplainNoTables:
    @parameterized.expand(
        [
            ("empty_listing", [], "infer", None, "is empty or doesn't exist"),
            ("only_folder_markers", ["exports/", "exports/2024/"], "infer", None, "is empty or doesn't exist"),
            ("delta_without_a_log", ["exports/a.parquet"], "delta", None, "_delta_log"),
            (
                "delta_table_outside_the_glob",
                ["sales/_delta_log/0.json", "sales/p.parquet"],
                "delta",
                "*.parquet",
                "matches the wildcards",
            ),
            ("glob_matches_nothing", ["orders/a.csv"], "infer", "orders/*.parquet", "matches the wildcards"),
            ("unknown_extensions", ["notes.md", "data/rows.txt"], "infer", None, "ends in .csv, .tsv"),
            ("glob_matches_unknown_extensions", ["orders/a.txt", "x.csv"], "infer", "orders/*", "ends in .csv, .tsv"),
            ("only_hidden_files", ["_SUCCESS", ".keep"], "infer", None, "though PostHog can read the bucket"),
        ]
    )
    def test_names_why_discovery_found_no_table(
        self, _name: str, paths: list[str], file_format: str, pattern: str | None, expected: str
    ) -> None:
        objects = [stored(path) for path in paths]
        options = DiscoveryOptions(file_format=cast(Any, file_format))
        assert group_tables(objects, options, root_name="root", pattern=pattern) == []

        message = explain_no_tables(objects, options, pattern)

        assert message.startswith(NO_IMPORTABLE_FILES_ERROR)
        assert expected in message

    def test_the_wizard_shows_the_reason(self) -> None:
        store = MagicMock()
        store.list_objects.return_value = [stored("exports/notes.md")]

        valid, message = _source_with_store(store).validate_credentials(BUCKET_ROOT_CONFIG, 1)

        assert not valid
        assert message is not None and "ends in .csv" in message


class TestResolveTableFiles:
    def test_a_folder_table_leaves_out_subfolders_that_are_tables_of_their_own(self, tmp_path: Path) -> None:
        for path in ("events/a.csv", "events/year=2024/b.csv", "events/clicks/c.csv"):
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text("id\n1\n")
        store = local_store(tmp_path)
        table = TableDefinition.from_schema_metadata(
            "events",
            {"kind": "files", "scope": "folder", "path": "events", "format": "csv", "source_format": "infer"},
        )
        assert table is not None

        resolved = resolve_table_files(store, table)

        assert [f.path for f in resolved.files] == ["events/a.csv", "events/year=2024/b.csv"]


@pytest.mark.parametrize(
    "paths, max_objects, expected",
    [
        (["t/a.csv", "t/b.csv", "t/c.csv"], 2, TOO_MANY_FILES_ERROR),
        (["other/a.csv"], 10, NO_TABLE_FILES_ERROR),
    ],
)
def test_sync_refuses_a_partial_or_missing_table(
    tmp_path: Path, paths: list[str], max_objects: int, expected: str
) -> None:
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("id\n1\n")
    table = TableDefinition.from_schema_metadata(
        "t", {"kind": "files", "scope": "folder", "path": "t", "format": "csv", "source_format": "infer"}
    )
    assert table is not None

    with pytest.raises(ObjectStorageError, match=expected):
        resolve_table_files(local_store(tmp_path), table, max_objects=max_objects)


class TestCsv:
    @parameterized.expand(
        [
            (
                "header_with_quoted_delimiter",
                b'id,name\n1,"Smith, Jo"\n',
                CsvOptions(),
                [{"id": "1", "name": "Smith, Jo"}],
            ),
            (
                "no_header_uses_clickhouse_names",
                b"1,a\n2,b\n",
                CsvOptions(has_header=False),
                [
                    {"c1": "1", "c2": "a"},
                    {"c1": "2", "c2": "b"},
                ],
            ),
            (
                "double_quotes_off_keeps_quotes_as_text",
                b'id,name\n"1,2"\n',
                CsvOptions(allow_double_quotes=False),
                [{"id": '"1', "name": '2"'}],
            ),
            (
                "quoted_value_spans_lines",
                b'id,note\n1,"line one\nline two"\n',
                CsvOptions(),
                [{"id": "1", "note": "line one\nline two"}],
            ),
            (
                "empty_unquoted_is_null_and_empty_quoted_is_text",
                b'a,b\n,""\n',
                CsvOptions(),
                [{"a": None, "b": ""}],
            ),
            (
                "values_stay_text_when_later_rows_change_type",
                b"n\n1\nnot a number\n",
                CsvOptions(),
                [{"n": "1"}, {"n": "not a number"}],
            ),
            (
                "rows_with_the_wrong_field_count_are_skipped",
                b"a,b\n1,2\n1,2,3\n4,5\n",
                CsvOptions(),
                [{"a": "1", "b": "2"}, {"a": "4", "b": "5"}],
            ),
            (
                "byte_order_mark_and_duplicate_headers",
                b"\xef\xbb\xbfid,id,\n1,2,3\n",
                CsvOptions(),
                [{"id": "1", "id_2": "2", "c3": "3"}],
            ),
            ("empty_file", b"", CsvOptions(), []),
            (
                "headerless_quote_inside_an_unquoted_field_does_not_open_a_record",
                b'1,12" pipe,3\n4,5,6\n',
                CsvOptions(has_header=False),
                [{"c1": "1", "c2": '12" pipe', "c3": "3"}, {"c1": "4", "c2": "5", "c3": "6"}],
            ),
            (
                "repeated_headers_get_increasing_suffixes",
                b"a,a,a,a_2\n1,2,3,4\n",
                CsvOptions(),
                [{"a": "1", "a_2": "2", "a_3": "3", "a_2_2": "4"}],
            ),
            (
                "headerless_first_record_spans_lines",
                b'1,"line one\nline two",3\n4,5,6\n',
                CsvOptions(has_header=False),
                [{"c1": "1", "c2": "line one\nline two", "c3": "3"}, {"c1": "4", "c2": "5", "c3": "6"}],
            ),
        ]
    )
    def test_csv_rows(self, _name: str, content: bytes, options: CsvOptions, expected: list[dict]) -> None:
        rows = [row for table in iter_csv_tables(io.BytesIO(content), options) for row in table.to_pylist()]

        assert rows == expected

    def test_an_unterminated_quote_in_the_first_record_stays_within_the_record_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(formats, "MAX_FIRST_CSV_RECORD_BYTES", 64)
        content = b'1,"open\n' + b"line\n" * 100

        with pytest.raises(ObjectStorageError, match=FILE_PARSE_ERROR):
            list(iter_csv_tables(io.BytesIO(content), CsvOptions(has_header=False), file_path="x.csv"))

    def test_a_header_only_file_is_a_table_with_no_rows(self) -> None:
        tables = list(iter_csv_tables(io.BytesIO(b"id,name\n"), CsvOptions()))

        assert [(table.column_names, table.num_rows) for table in tables] == [(["id", "name"], 0)]

    def test_an_oversized_first_row_field_is_a_parse_error(self) -> None:
        # Other code in the process may have raised the csv module's global field limit.
        previous_limit = csv.field_size_limit(1024)
        try:
            with pytest.raises(ObjectStorageError, match=FILE_PARSE_ERROR):
                content = io.BytesIO(b"a," + b"x" * 2048 + b"\n")
                list(iter_csv_tables(content, CsvOptions(has_header=False), file_path="big.csv"))
        finally:
            csv.field_size_limit(previous_limit)


class TestJsonl:
    def test_a_line_holding_a_large_array_is_chunked_by_row_count(self) -> None:
        tables = list(iter_jsonl_tables(io.BytesIO(b"[" + b",".join(b"1" for _ in range(25)) + b"]\n"), max_rows=10))

        assert [table.num_rows for table in tables] == [10, 10, 5]

    def test_chunks_by_row_count_and_wraps_scalars(self) -> None:
        content = b'{"id": 1}\n\n{"id": 2}\n[{"id": 3}, 4]\n"five"\n'

        tables = list(iter_jsonl_tables(io.BytesIO(content), max_rows=2))

        assert [table.num_rows for table in tables] == [2, 2, 1]
        assert [row for table in tables for row in table.to_pylist()] == [
            {"id": 1},
            {"id": 2},
            {"id": 3, "value": None},
            {"id": None, "value": 4},
            {"value": "five"},
        ]

    @parameterized.expand(
        [
            (
                "date",
                CsvColumnType(name="d", kind="date"),
                [{"d": "2024-03-01"}, {"d": None}, {"d": "2024-03-02"}],
                [date(2024, 3, 1), None, date(2024, 3, 2)],
                0,
            ),
            (
                "datetime_in_utc",
                CsvColumnType(name="d", kind="datetime"),
                [{"d": "2024-03-01 10:30:00"}, {"d": "2024-03-01T10:30:00Z"}, {"d": None}],
                [datetime(2024, 3, 1, 10, 30, tzinfo=UTC)] * 2 + [None],
                0,
            ),
            (
                "datetime_in_a_time_zone",
                CsvColumnType(name="d", kind="datetime", timezone="America/New_York"),
                [{"d": "2024-07-01 10:30:00"}],
                [datetime(2024, 7, 1, 14, 30, tzinfo=UTC)],
                0,
            ),
            (
                "bad_values_become_null",
                CsvColumnType(name="d", kind="date"),
                [{"d": "2024-03-01"}, {"d": "not a date"}, {"d": "2024-13-45"}],
                [date(2024, 3, 1), None, None],
                2,
            ),
            (
                "column_with_only_nulls",
                CsvColumnType(name="d", kind="date"),
                [{"d": None}, {"d": None}],
                [None, None],
                0,
            ),
        ]
    )
    def test_stored_date_types_cast_json_text(
        self, _name: str, column_type: CsvColumnType, rows: list[dict], expected: list, nulled: int
    ) -> None:
        content = b"\n".join(json.dumps(row).encode() for row in rows) + b"\n"
        logger = MagicMock()

        [table] = iter_jsonl_tables(io.BytesIO(content), "x.jsonl", column_types=(column_type,), logger=logger)

        assert table.schema.field("d").type == column_type.arrow_type
        assert table.column("d").to_pylist() == expected
        assert logger.warning.called is bool(nulled)

    def test_columns_without_a_stored_type_stay_as_they_are(self) -> None:
        content = b'{"d": "2024-03-01", "n": 1}\n'

        [table] = iter_jsonl_tables(
            io.BytesIO(content), "x.jsonl", column_types=(CsvColumnType(name="n", kind="integer"),)
        )

        assert table.to_pylist() == [{"d": "2024-03-01", "n": 1}]

    def test_a_too_deeply_nested_record_is_a_parse_error(self) -> None:
        with pytest.raises(ObjectStorageError, match=FILE_PARSE_ERROR):
            list(iter_jsonl_tables(io.BytesIO(b"[" * 100_000 + b"]" * 100_000 + b"\n"), "deep.jsonl"))

    def test_invalid_line_names_the_file_and_line(self) -> None:
        with pytest.raises(ObjectStorageError, match=f"{FILE_PARSE_ERROR} 'x.jsonl' as JSON Lines: line 2"):
            list(iter_jsonl_tables(io.BytesIO(b'{"id": 1}\n{oops\n'), "x.jsonl"))

    def test_a_line_over_the_record_limit_is_a_parse_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(formats, "MAX_RECORD_BYTES", 16)

        with pytest.raises(ObjectStorageError, match=f"{FILE_PARSE_ERROR} 'x.jsonl' as JSON Lines"):
            list(iter_jsonl_tables(io.BytesIO(b'{"id": 1}\n{"id": "' + b"x" * 64 + b'"}\n'), "x.jsonl"))


class TestReadTable:
    def test_reads_each_format_and_tags_rows_with_their_file(self, tmp_path: Path) -> None:
        (tmp_path / "mixed").mkdir()
        (tmp_path / "mixed" / "a.csv.gz").write_bytes(gzip.compress(b"id\n1\n"))
        (tmp_path / "mixed" / "b.jsonl").write_bytes(b'{"id": "2"}\n')
        pq.write_table(pa.table({"id": ["3"]}), tmp_path / "mixed" / "c.parquet")
        store = local_store(tmp_path)
        [table] = group_tables(
            store.list_objects("", 100), DiscoveryOptions(combined_table_name="mixed"), root_name="root"
        )

        rows = read_rows(store, table)

        assert [(row["id"], row["_file_name"]) for row in rows] == [
            ("1", "mixed/a.csv.gz"),
            ("2", "mixed/b.jsonl"),
            ("3", "mixed/c.parquet"),
        ]
        assert all(row["_file_modified_at"].tzinfo is not None for row in rows)

    def test_gzipped_parquet_is_unpacked_before_it_is_read(self, tmp_path: Path) -> None:
        buffer = io.BytesIO()
        pq.write_table(pa.table({"id": ["1", "2"]}), buffer)
        (tmp_path / "orders.parquet.gz").write_bytes(gzip.compress(buffer.getvalue()))
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        assert [row["id"] for row in read_rows(store, table)] == ["1", "2"]

    def test_gzipped_parquet_over_the_unpacked_size_limit_is_a_parse_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(formats, "MAX_UNPACKED_PARQUET_BYTES", 16)
        (tmp_path / "big.parquet.gz").write_bytes(gzip.compress(b"x" * 1024))
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        with pytest.raises(ObjectStorageError, match=FILE_PARSE_ERROR):
            read_rows(store, table)

    def test_a_row_group_with_fewer_column_chunks_than_the_schema_is_a_parse_error(self) -> None:
        content = (Path(__file__).parent / "fixtures" / "row_group_missing_a_column_chunk.parquet").read_bytes()

        with pytest.raises(
            ObjectStorageError,
            match=f"{FILE_PARSE_ERROR} 'orders.parquet' as Parquet: The file only has 1 columns, requested metadata for column: 1",
        ):
            list(iter_file_tables(io.BytesIO(content), stored("orders.parquet"), "parquet", CsvOptions()))

    def test_a_corrupt_parquet_block_is_a_parse_error(self) -> None:
        buffer = io.BytesIO()
        pq.write_table(pa.table({"id": ["1", "2"]}), buffer)
        buffer.seek(0)
        # pyarrow's own decoder raises a bare OSError (not a subclass) for a page that fails its
        # internal validation, e.g. a corrupt block. Real file content can't be made to fail that
        # validation deterministically, so the decoder itself is the mocked boundary.
        with (
            patch.object(pq.ParquetFile, "iter_batches", side_effect=OSError("cannot have zero value per block")),
            pytest.raises(ObjectStorageError, match=f"{FILE_PARSE_ERROR} 'orders.parquet' as Parquet"),
        ):
            list(iter_file_tables(buffer, stored("orders.parquet"), "parquet", CsvOptions()))

    def test_a_transient_read_error_while_streaming_parquet_batches_is_not_a_parse_error(self) -> None:
        buffer = io.BytesIO()
        pq.write_table(pa.table({"id": ["1", "2"]}), buffer)
        buffer.seek(0)
        with (
            patch.object(pq.ParquetFile, "iter_batches", side_effect=ConnectionError("connection reset")),
            pytest.raises(ConnectionError),
        ):
            list(iter_file_tables(buffer, stored("orders.parquet"), "parquet", CsvOptions()))

    def test_a_parquet_file_with_no_rows_still_yields_its_schema(self, tmp_path: Path) -> None:
        pq.write_table(pa.table({"id": pa.array([], pa.string())}), tmp_path / "empty.parquet")
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        batches = list(iter_table(store, table, LOGGER))

        assert [(batch.column_names[0], batch.num_rows) for batch in batches] == [("id", 0)]

    def test_a_file_deleted_after_listing_is_a_translated_retryable_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "orders.csv").write_bytes(b"id\n1\n")
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        # `iter_table` lists the folder again right before opening its files. A real race needs the
        # delete to land in that exact window, which isn't reproducible with real timing, so the
        # delete happens inside the mocked `open` call instead: after the fresh listing that found
        # the file, right as `_iter_files` tries to read it.
        real_open = store.fs.open

        def deleted_right_before_open(path: str, *args: Any, **kwargs: Any) -> IO[bytes]:
            (tmp_path / "orders.csv").unlink()
            return cast(IO[bytes], real_open(path, *args, **kwargs))

        monkeypatch.setattr(store.fs, "open", deleted_right_before_open)

        with pytest.raises(ObjectStorageError, match=FILE_REMOVED_ERROR) as error:
            read_rows(store, table)

        # Self-heals on the next sync's fresh listing, so it must stay out of error tracking.
        assert error_message_matches(str(error.value), FakeObjectStorageSource().get_retryable_errors())

    def test_a_blob_deleted_during_the_read_is_a_translated_retryable_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "orders.csv").write_bytes(b"id\n1\n")
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        # adlfs only turns a deleted Azure blob into FileNotFoundError from the `open()` call
        # itself (which reads its size); a blob deleted during the first ranged read raises the
        # Azure SDK's own ResourceNotFoundError straight from `download_blob`, uncaught by adlfs.
        # Not reproducible with real timing or without live Azure credentials, so the read call
        # is the mocked boundary.
        class _DeletedDuringRead:
            def readable(self) -> bool:
                return True

            def read(self, size: int = -1) -> bytes:
                raise ResourceNotFoundError("The specified blob does not exist.")

            def readline(self) -> bytes:
                raise ResourceNotFoundError("The specified blob does not exist.")

            def __enter__(self) -> "_DeletedDuringRead":
                return self

            def __exit__(self, *args: Any) -> None:
                pass

        monkeypatch.setattr(store.fs, "open", lambda *args, **kwargs: _DeletedDuringRead())

        with pytest.raises(ObjectStorageError, match=FILE_REMOVED_ERROR) as error:
            read_rows(store, table)

        assert error_message_matches(str(error.value), FakeObjectStorageSource().get_retryable_errors())

    def test_an_authorization_failure_during_the_read_is_a_translated_non_retryable_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "orders.csv").write_bytes(b"id\n1\n")
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        # Unlike a listing call, which `AzureObjectStore._list` already translates, adlfs's content
        # read raises the Azure SDK's raw HttpResponseError straight from the download when the
        # credentials lack read access. Not reproducible without live Azure credentials, so the
        # read call is the mocked boundary.
        def _authorization_failure() -> HttpResponseError:
            error = HttpResponseError("This request is not authorized to perform this operation.")
            error.status_code = 403
            return error

        class _DeniedDuringRead:
            def readable(self) -> bool:
                return True

            def read(self, size: int = -1) -> bytes:
                raise _authorization_failure()

            def readline(self) -> bytes:
                raise _authorization_failure()

            def __enter__(self) -> "_DeniedDuringRead":
                return self

            def __exit__(self, *args: Any) -> None:
                pass

        monkeypatch.setattr(store.fs, "open", lambda *args, **kwargs: _DeniedDuringRead())

        with pytest.raises(ObjectStorageError, match=ACCESS_DENIED_ERROR) as error:
            read_rows(store, table)

        assert error_message_matches(str(error.value), FakeObjectStorageSource().get_non_retryable_errors().keys())

    def test_corrupt_gzip_is_a_parse_error(self, tmp_path: Path) -> None:
        (tmp_path / "bad.csv.gz").write_bytes(b"not gzip")
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 10), DiscoveryOptions(), root_name="root")

        with pytest.raises(ObjectStorageError, match=FILE_PARSE_ERROR):
            read_rows(store, table)

    def test_delta_read_stays_on_the_version_it_opened(self, tmp_path: Path) -> None:
        table_path = tmp_path / "sales"
        write_deltalake(str(table_path), pa.table({"id": [1]}))
        write_deltalake(str(table_path), pa.table({"id": [2]}), mode="append")
        store = local_store(tmp_path)
        [table] = group_tables(store.list_objects("", 100), DiscoveryOptions(), root_name="root")
        assert table.kind == "delta"

        batches = iter_delta_tables(store.delta_uri(table.path), {}, table.name, batch_rows=1)
        first = next(batches)
        write_deltalake(str(table_path), pa.table({"id": [7, 8, 9]}), mode="overwrite")
        rest = list(batches)

        assert sorted(row["id"] for batch in [first, *rest] for row in batch.to_pylist()) == [1, 2]

    def test_an_empty_delta_snapshot_still_yields_its_schema(self, tmp_path: Path) -> None:
        table_path = tmp_path / "sales"
        write_deltalake(str(table_path), pa.table({"id": [1]}))
        write_deltalake(str(table_path), pa.table({"id": pa.array([], pa.int64())}), mode="overwrite")
        store = local_store(tmp_path)

        tables = list(iter_delta_tables(store.delta_uri("sales"), {}, "sales"))

        assert [(table.column_names, table.num_rows) for table in tables] == [(["id"], 0)]

    @pytest.mark.parametrize(
        "_name, text_width, repeated, batch_rows, min_largest_batch, max_largest_batch",
        [
            ("narrow_rows_fill_the_row_cap", 10, False, 150, 150, 150),
            ("wide_rows_stay_under_the_byte_budget", 20_000, False, 150, 50, 100),
            # A repeated value is dictionary encoded, so the Parquet footer counts it once.
            ("a_repeated_wide_value_is_sized_by_its_decoded_width", 20_000, True, 150, 50, 100),
            ("a_small_row_cap_is_kept", 10, False, 10, 10, 10),
        ],
    )
    def test_delta_batches_are_sized_by_row_width(
        self,
        _name: str,
        text_width: int,
        repeated: bool,
        batch_rows: int,
        min_largest_batch: int,
        max_largest_batch: int,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(delta, "DELTA_BATCH_BYTES", 2_000_000)
        bodies = ["x" * text_width if repeated else f"{i:05d}" + "x" * text_width for i in range(400)]
        write_deltalake(str(tmp_path / "notes"), pa.table({"id": list(range(400)), "body": bodies}))
        store = local_store(tmp_path)

        tables = list(iter_delta_tables(store.delta_uri("notes"), {}, "notes", batch_rows=batch_rows))

        largest = max(table.num_rows for table in tables)
        assert min_largest_batch <= largest <= max_largest_batch
        row_ids: list[int] = [row["id"] for table in tables for row in table.to_pylist()]
        assert sorted(row_ids) == list(range(400))

    @pytest.mark.parametrize(
        "_name, repeated, wide_read_first",
        [
            ("unique_wide_rows_after_narrow_rows", False, False),
            # A repeated value is dictionary encoded, so the wide file's footer counts it once.
            ("repeated_wide_rows_after_narrow_rows", True, False),
            ("narrow_rows_after_wide_rows", False, True),
        ],
    )
    def test_each_delta_file_gets_a_batch_size_for_its_own_rows(
        self, _name: str, repeated: bool, wide_read_first: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(delta, "DELTA_BATCH_BYTES", 2_000_000)
        path = str(tmp_path / "notes")
        wide_ids = list(range(1000, 1400))
        wide = pa.table(
            {"id": wide_ids, "body": ["x" * 20_000 if repeated else f"{i:05d}" + "x" * 20_000 for i in wide_ids]}
        )
        narrow = pa.table({"id": list(range(400)), "body": [f"{i:05d}" for i in range(400)]})
        # Delta lists the newest file first, so the file written last is read first.
        first_written, last_written = (narrow, wide) if wide_read_first else (wide, narrow)
        write_deltalake(path, first_written)
        write_deltalake(path, last_written, mode="append")
        store = local_store(tmp_path)

        tables = list(iter_delta_tables(store.delta_uri("notes"), {}, "notes", batch_rows=150))

        narrow_batches = [table.num_rows for table in tables if table.column("id")[0].as_py() < 1000]
        wide_batches = [table.num_rows for table in tables if table.column("id")[0].as_py() >= 1000]
        assert narrow_batches == [150, 150, 100]
        assert sum(wide_batches) == 400
        assert 50 <= max(wide_batches) <= 100

    def test_a_column_outside_the_delta_schema_does_not_shrink_batches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(delta, "DELTA_BATCH_BYTES", 2_000_000)
        table_path = tmp_path / "notes"
        write_deltalake(str(table_path), pa.table({"id": list(range(400))}))
        [data_file] = list(table_path.glob("*.parquet"))
        pq.write_table(
            pa.table({"id": list(range(400)), "extra": [f"{i:05d}" + "x" * 20_000 for i in range(400)]}), data_file
        )
        # The log records each data file's size, and the reader finds the footer by it.
        log_file = table_path / "_delta_log" / "00000000000000000000.json"
        actions = [json.loads(line) for line in log_file.read_text().splitlines()]
        for action in actions:
            if "add" in action:
                action["add"]["size"] = data_file.stat().st_size
        log_file.write_text("\n".join(json.dumps(action) for action in actions) + "\n")
        store = local_store(tmp_path)

        tables = list(iter_delta_tables(store.delta_uri("notes"), {}, "notes", batch_rows=150))

        assert {tuple(table.column_names) for table in tables} == {("id",)}
        assert max(table.num_rows for table in tables) == 150

    @pytest.mark.parametrize(
        "_name, columns, min_rows, max_rows",
        [
            ("a_kept_wide_column", {"id": list(range(10)), "body": ["x" * 20_000] * 10}, 1, 10),
            # Parquet joins a nested field's path with dots, so a dotted top-level name looks nested.
            (
                "a_kept_wide_column_with_a_dotted_name",
                {"id": list(range(10)), "notes.body": ["x" * 20_000] * 10},
                1,
                10,
            ),
            (
                "an_unkept_struct_field_with_the_same_path_as_a_kept_column",
                {"id": list(range(10)), "notes.body": ["x"] * 10, "notes": [{"body": "x" * 20_000}] * 10},
                150,
                150,
            ),
        ],
    )
    def test_a_file_is_sized_by_the_columns_the_read_keeps(
        self,
        _name: str,
        columns: dict[str, list[Any]],
        min_rows: int,
        max_rows: int,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(delta, "DELTA_BATCH_BYTES", 200_000)
        path = tmp_path / "notes.parquet"
        pq.write_table(pa.table(columns), path, use_dictionary=False)
        fragment = next(iter(ds.dataset(str(path), format="parquet").get_fragments()))
        kept = frozenset(name for name in columns if name != "notes")

        rows = delta._file_batch_rows(fragment, kept, max_rows=150)

        assert min_rows <= rows <= max_rows

    def test_a_file_with_more_kept_columns_than_one_sample_pass_is_still_sampled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(delta, "DELTA_BATCH_BYTES", 1_000_000)
        monkeypatch.setattr(delta, "DELTA_SAMPLE_LEAVES_PER_PASS", 2)
        path = tmp_path / "notes.parquet"
        # Each column repeats one wide value, so it is dictionary encoded and its footer size counts the value once.
        columns = {f"body_{index}": [f"{index}" + "x" * 20_000] * 50 for index in range(5)}
        pq.write_table(pa.table(columns), path)
        fragment = next(iter(ds.dataset(str(path), format="parquet").get_fragments()))

        rows = delta._file_batch_rows(fragment, frozenset(columns), max_rows=150)

        assert rows <= 10

    def test_a_row_group_is_read_in_a_bounded_number_of_batches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A footer that reports huge rows would otherwise give one-row batches over the whole row group.
        monkeypatch.setattr(delta, "DELTA_BATCH_BYTES", 1)
        monkeypatch.setattr(delta, "DELTA_MAX_BATCHES_PER_ROW_GROUP", 4)
        write_deltalake(str(tmp_path / "notes"), pa.table({"id": list(range(400))}))
        store = local_store(tmp_path)

        tables = list(iter_delta_tables(store.delta_uri("notes"), {}, "notes"))

        assert len(tables) <= 4
        assert sum(table.num_rows for table in tables) == 400


def _append(path: str) -> None:
    write_deltalake(path, pa.table({"id": [3], "day": ["b"]}), mode="append")


def _overwrite(path: str) -> None:
    write_deltalake(path, pa.table({"id": [9], "day": ["c"]}), mode="overwrite")


def _delete(path: str) -> None:
    DeltaTable(path).delete("id = 1")


def _append_then_compact(path: str) -> None:
    _append(path)
    DeltaTable(path).optimize.compact()


def _update(path: str) -> None:
    DeltaTable(path).update(updates={"id": "10"}, predicate="id = 2")


def _merge(path: str) -> None:
    (
        DeltaTable(path)
        .merge(pa.table({"id": [2, 4], "day": ["b", "c"]}), predicate="t.id = s.id", source_alias="s", target_alias="t")
        .when_matched_update(updates={"id": "s.id + 20"})
        .when_not_matched_insert_all()
        .execute()
    )


def _files_and_ids(path: str, version: int | None = None) -> list[tuple[str, int]]:
    dataset = DeltaTable(path, version=version).to_pyarrow_dataset()
    return sorted(
        (fragment.path, row_id)
        for fragment in dataset.get_fragments()
        for row_id in fragment.to_table(columns=["id"]).column("id").to_pylist()
    )


class TestDeltaCursor:
    @parameterized.expand(
        [
            ("recovers", TableNotFoundError, 2, (5.0, 10.0), None, None),
            (
                "stays_missing",
                TableNotFoundError,
                4,
                (5.0, 10.0, 20.0),
                ObjectStorageError,
                "no longer at its folder",
            ),
            ("other_delta_error", DeltaError, 1, (), DeltaError, "other failure"),
        ]
    )
    def test_open_retries_only_when_the_delta_table_is_missing(
        self,
        _name: str,
        error_type: type[Exception],
        failed_opens: int,
        expected_delays: tuple[float, ...],
        expected_error: type[Exception] | None,
        expected_message: str | None,
    ) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "sales")
            write_deltalake(path, pa.table({"id": [1]}))
            real_table = DeltaTable(path)
            errors = [
                error_type("other failure" if error_type is DeltaError else "missing") for _ in range(failed_opens)
            ]
            logger = MagicMock()

            with (
                patch.object(delta, "DeltaTable", side_effect=[*errors, real_table]) as open_table,
                patch.object(delta.time, "sleep") as sleep,
            ):
                if expected_error is None:
                    read = plan_delta_read(path, {}, "sales", logger=logger)
                    assert [row for batch in read.iter_tables() for row in batch.to_pylist()] == [{"id": 1}]
                else:
                    with pytest.raises(expected_error, match=expected_message):
                        plan_delta_read(path, {}, "sales", logger=logger)

            assert open_table.call_count == failed_opens + (expected_error is None)
            assert sleep.call_args_list == [call(delay) for delay in expected_delays]
            retry_logs = [
                entry for entry in logger.info.call_args_list if entry.args[0] == "Delta table not found, retrying"
            ]
            assert retry_logs == [
                call("Delta table not found, retrying", table="sales", attempt=attempt)
                for attempt in range(1, len(expected_delays) + 1)
            ]

    @parameterized.expand(
        [
            ("no_cursor_reads_the_snapshot", None, [_append], False, False, [1, 2, 3], 1),
            ("appends_read_only_the_new_files", "same", [_append], False, False, [3], 1),
            ("an_unchanged_table_reads_nothing", "same", [], False, False, [], 0),
            ("an_overwrite_rebuilds", "same", [_overwrite], False, True, [9], 1),
            ("a_delete_rebuilds", "same", [_delete], False, True, [2], 1),
            # Compaction keeps the rows but moves them to a new file, which an append would read twice.
            ("a_compaction_rebuilds", "same", [_append_then_compact], False, True, [1, 2, 3], 2),
            ("a_recreated_table_rebuilds", "other", [_append], False, True, [1, 2, 3], 1),
            ("a_cursor_ahead_of_the_table_rebuilds", "ahead", [], False, True, [1, 2], 0),
            # By file, a commit that removes files only replaces the rows of the files it touched.
            ("by_file_an_append_reads_the_new_file", "same", [_append], True, False, [3], 1),
            ("by_file_an_unchanged_table_reads_nothing", "same", [], True, False, [], 0),
            ("by_file_a_delete_reads_nothing_and_drops_the_file", "same", [_delete], True, False, [], 1),
            ("by_file_an_update_reads_the_rewritten_file", "same", [_update], True, False, [10], 1),
            ("by_file_a_merge_reads_the_files_it_wrote", "same", [_merge], True, False, [4, 22], 1),
            ("by_file_an_overwrite_reads_the_new_file", "same", [_overwrite], True, False, [9], 1),
            ("by_file_a_compaction_reads_the_compacted_files", "same", [_append_then_compact], True, False, [2, 3], 2),
            ("by_file_a_recreated_table_rebuilds", "other", [_append], True, True, [1, 2, 3], 1),
            ("by_file_a_cursor_ahead_of_the_table_rebuilds", "ahead", [], True, True, [1, 2], 0),
            (
                "by_file_a_sync_that_named_no_files_rebuilds",
                "same_without_file_names",
                [_append],
                True,
                True,
                [1, 2, 3],
                1,
            ),
        ]
    )
    def test_plan(
        self,
        _name: str,
        stored_cursor: str | None,
        commits: list[Any],
        by_file: bool,
        expected_reset: bool,
        expected_ids: list[int],
        expected_version: int,
    ) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "sales")
            write_deltalake(path, pa.table({"id": [1, 2], "day": ["a", "b"]}), partition_by=["day"])
            table_id = str(DeltaTable(path).metadata().id)
            stored = {
                None: None,
                "same": ObjectStorageDeltaCursor(version=0, table_id=table_id, file_names=by_file),
                "same_without_file_names": ObjectStorageDeltaCursor(version=0, table_id=table_id),
                "other": ObjectStorageDeltaCursor(version=0, table_id="another-table", file_names=by_file),
                "ahead": ObjectStorageDeltaCursor(version=5, table_id=table_id, file_names=by_file),
            }[stored_cursor]
            for commit in commits:
                commit(path)

            read = plan_delta_read(path, {}, "sales", stored=stored, by_file=by_file)
            rows = [
                row
                for table in read.iter_tables(with_version=True, with_file_names=by_file)
                for row in table.to_pylist()
            ]
            if by_file and not expected_reset:
                # The destination after the load: the rows of the last sync, less the rows the scope
                # deletes, plus the rows read. It must match the table's current snapshot exactly.
                held = _files_and_ids(path, version=0)
                kept = [(file, row_id) for file, row_id in held if not self._deleted(read.replace_scope, file)]
                loaded = [(row["_file_name"], row["id"]) for row in rows]
                assert sorted(kept + loaded) == _files_and_ids(path)

        assert read.reset_required is expected_reset
        assert read.cursor == ObjectStorageDeltaCursor(version=expected_version, table_id=table_id, file_names=by_file)
        assert sorted(row["id"] for row in rows) == expected_ids
        # Rows read from a subset of the files keep the partition column and carry the version.
        assert all(set(row) == {"id", "day", "_delta_version", *(["_file_name"] if by_file else [])} for row in rows)
        assert {row["_delta_version"] for row in rows} <= {expected_version}
        assert (read.replace_scope is not None) == by_file

    @staticmethod
    def _deleted(scope: ReplaceScope | None, file: str) -> bool:
        return scope is not None and (file in scope.replaced or file not in scope.retained)

    def test_data_files_read_through_a_filesystem_plan_the_same_read(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "sales")
            write_deltalake(path, pa.table({"id": [1, 2], "day": ["a", "b"]}), partition_by=["day"])
            stored = ObjectStorageDeltaCursor(version=0, table_id=str(DeltaTable(path).metadata().id), file_names=True)
            _update(path)
            handler = pa_fs.FSSpecHandler(LocalFileSystem())  # type: ignore[abstract]
            data_filesystem = pa_fs.SubTreeFileSystem(path, pa_fs.PyFileSystem(handler))

            reads = [
                plan_delta_read(path, {}, "sales", stored=stored, by_file=True, data_filesystem=filesystem)
                for filesystem in (None, data_filesystem)
            ]
            rows = [
                sorted(map(str, (row for table in read.iter_tables(with_file_names=True) for row in table.to_pylist())))
                for read in reads
            ]

        assert reads[0].replace_scope == reads[1].replace_scope
        assert rows[0] == rows[1] and rows[0]

    @parameterized.expand([("append", False), ("by_file", True)])
    def test_a_cleaned_up_version_rebuilds(self, _name: str, by_file: bool) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "sales")
            write_deltalake(path, pa.table({"id": [1, 2], "day": ["a", "b"]}))
            table_id = str(DeltaTable(path).metadata().id)
            _append(path)
            DeltaTable(path).create_checkpoint()
            # Log cleanup removes the entries before the checkpoint, so version 0 can no longer be loaded.
            (Path(path) / "_delta_log" / f"{0:020d}.json").unlink()

            read = plan_delta_read(
                path,
                {},
                "sales",
                stored=ObjectStorageDeltaCursor(version=0, table_id=table_id, file_names=by_file),
                by_file=by_file,
            )

        assert read.reset_required is True

    def test_a_storage_failure_loading_the_stored_version_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = str(tmp_path / "sales")
        write_deltalake(path, pa.table({"id": [1, 2], "day": ["a", "b"]}))
        table_id = str(DeltaTable(path).metadata().id)
        _append(path)

        def flaky_table(uri: str, version: int | None = None, **kwargs: Any) -> DeltaTable:
            if version is not None:
                raise OSError("Generic S3 error: request timed out")
            return DeltaTable(uri, **kwargs)

        monkeypatch.setattr(delta, "DeltaTable", flaky_table)

        # A transient failure must be retried, not turned into a rebuild of the whole table.
        with pytest.raises(OSError, match="timed out"):
            plan_delta_read(path, {}, "sales", stored=ObjectStorageDeltaCursor(version=0, table_id=table_id))


class TestFileSelection:
    @parameterized.expand(
        [
            (
                "changed_files_include_the_watermark_and_come_oldest_first",
                "changed",
                1,
                10,
                ["b.csv", "c.csv", "a.csv"],
            ),
            ("new_files_exclude_the_watermark", "new", 1, 10, ["a.csv"]),
            ("a_first_append_reads_every_settled_file", "new", None, 10, ["d.csv", "b.csv", "c.csv", "a.csv"]),
            # The newest file is 30 seconds old, so another file could still get its timestamp.
            ("an_append_leaves_a_file_that_just_landed_for_the_next_sync", "new", 1, 2.5, []),
            ("a_changed_sync_reads_a_file_that_just_landed", "changed", 2, 2.5, ["a.csv"]),
        ]
    )
    def test_select(
        self, _name: str, mode: Any, watermark_minutes: int | None, now_minutes: float, expected: list[str]
    ) -> None:
        def at(minutes: float) -> datetime:
            return MODIFIED_AT + timedelta(minutes=minutes)

        files = [
            StoredObject(path="a.csv", size=1, modified_at=at(2)),
            StoredObject(path="c.csv", size=1, modified_at=at(1)),
            StoredObject(path="b.csv", size=1, modified_at=at(1)),
            StoredObject(path="d.csv", size=1, modified_at=at(0)),
        ]
        selection = FileSelection(mode=mode, watermark=None if watermark_minutes is None else at(watermark_minutes))

        assert [stored.path for stored in selection.select(files, now=at(now_minutes))] == expected

    def test_the_append_settle_window_counts_from_before_the_listing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        listing_started_at = MODIFIED_AT + timedelta(minutes=10)

        monkeypatch.setattr(source_base, "datetime", SimpleNamespace(now=lambda tz=None: listing_started_at))
        for name, age in (("settled.csv", timedelta(minutes=2)), ("fresh.csv", timedelta(seconds=30))):
            (tmp_path / name).write_bytes(b"id\n1\n")
            modified = (listing_started_at - age).timestamp()
            os.utime(tmp_path / name, (modified, modified))
        store = local_store(tmp_path)
        [table] = group_tables(
            store.list_objects("", 10), DiscoveryOptions(combined_table_name="orders"), root_name="root"
        )

        # The real clock is years past both files, so only a cutoff taken before listing leaves the fresh one out.
        rows = [
            row
            for batch in iter_table(store, table, LOGGER, FileSelection(mode="new", watermark=MODIFIED_AT))
            for row in batch.to_pylist()
        ]

        assert {row["_file_name"] for row in rows} == {"settled.csv"}

    @parameterized.expand(
        [
            ("an_unchanged_listing_reads_and_deletes_nothing", [("a.csv", 0, 10), ("b.csv", 1, 10)], None),
            (
                "a_deleted_file_loses_its_rows",
                [("b.csv", 1, 10)],
                (["b.csv"], {"b.csv"}, {"b.csv"}),
            ),
            (
                "a_shrunk_file_replaces_its_rows",
                [("a.csv", 0, 10), ("b.csv", 2, 4)],
                (["b.csv"], {"b.csv"}, {"a.csv", "b.csv"}),
            ),
            (
                "a_renamed_file_moves_its_rows",
                [("renamed.csv", 2, 10), ("b.csv", 1, 10)],
                (["b.csv", "renamed.csv"], {"b.csv", "renamed.csv"}, {"b.csv", "renamed.csv"}),
            ),
        ]
    )
    def test_a_mirrored_read_replaces_the_changed_files_and_drops_the_deleted_ones(
        self,
        _name: str,
        listing: list[tuple[str, int, int]],
        expected: tuple[list[str], set[str], set[str]] | None,
    ) -> None:
        def files(entries: list[tuple[str, int, int]]) -> list[StoredObject]:
            return [
                StoredObject(path=path, size=size, modified_at=MODIFIED_AT + timedelta(minutes=minutes))
                for path, minutes, size in entries
            ]

        last_sync = listing_digest(files([("a.csv", 0, 10), ("b.csv", 1, 10)]))
        selection = FileSelection(mode="changed", watermark=MODIFIED_AT + timedelta(minutes=1))

        plan = plan_mirror(files(listing), selection, last_sync)

        assert len(plan.digest) == 64
        if expected is None:
            assert (plan.files, plan.replace_scope) == ([], None)
            return
        read, replaced, retained = expected
        assert [stored.path for stored in plan.files] == read
        assert plan.replace_scope == ReplaceScope(
            column="_file_name", replaced=frozenset(replaced), retained=frozenset(retained)
        )

    def test_row_numbers_continue_across_the_chunks_of_one_file(self) -> None:
        rows = JSONL_CHUNK_ROWS + 3
        content = b"".join(b'{"n":%d}\n' % number for number in range(rows))

        tables = list(iter_file_tables(io.BytesIO(content), stored("big.jsonl"), "jsonl", CsvOptions()))

        assert len(tables) == 2
        assert [number for table in tables for number in table["_file_row_number"].to_pylist()] == list(range(rows))

    @parameterized.expand(
        [
            ("csv", "orders.csv", b"id,name\n1,a\n2,b\n", "csv"),
            ("jsonl", "orders.jsonl", b'{"id":1,"name":"a"}\n{"id":2,"name":"b"}\n', "jsonl"),
        ]
    )
    def test_reads_a_stream_whose_readline_takes_no_size(
        self, _name: str, path: str, content: bytes, file_format: Literal["csv", "jsonl"]
    ) -> None:
        stream = cast(IO[bytes], _FsspecLikeFile(content))

        tables = list(iter_file_tables(stream, stored(path), file_format, CsvOptions()))

        assert [str(value) for table in tables for value in table["id"].to_pylist()] == ["1", "2"]

    def test_row_numbers_continue_across_the_batches_of_a_gzipped_parquet_file(self) -> None:
        rows = PARQUET_BATCH_ROWS + 3
        buffer = io.BytesIO()
        pq.write_table(pa.table({"n": list(range(rows))}), buffer)
        content = gzip.compress(buffer.getvalue())

        tables = list(iter_file_tables(io.BytesIO(content), stored("big.parquet.gz"), "parquet", CsvOptions()))

        assert len(tables) == 2
        assert [number for table in tables for number in table["_file_row_number"].to_pylist()] == list(range(rows))


class TestLocationAndErrors:
    @parameterized.expand(
        [
            ("bucket_with_a_host", {"bucket": "evil.com/x"}, INVALID_CONFIG_ERROR),
            ("bucket_with_a_scheme", {"bucket": "s3://data"}, INVALID_CONFIG_ERROR),
            ("region_with_a_host", {"region": "us-east-1.evil.com"}, INVALID_CONFIG_ERROR),
            ("missing_secret", {"secret_access_key": " "}, INVALID_CONFIG_ERROR),
            ("parent_folder", {"prefix": "a/../b"}, INVALID_CONFIG_ERROR),
            ("jurisdiction_outside_r2", {"jurisdiction": "eu"}, INVALID_CONFIG_ERROR),
            (
                "r2_jurisdiction_with_a_host",
                {
                    "provider": ObjectStoreProvider.R2,
                    "region": "auto",
                    "account_id": "0123456789abcdef0123456789abcdef",
                    "jurisdiction": "eu.evil.com",
                },
                INVALID_CONFIG_ERROR,
            ),
        ]
    )
    def test_config_rejects_values_that_could_retarget_the_request(
        self, _name: str, overrides: dict, expected: str
    ) -> None:
        values = {
            "provider": ObjectStoreProvider.S3,
            "bucket": "customer-data",
            "region": "us-east-1",
            "access_key_id": "AKIAEXAMPLE",
            "secret_access_key": "secret",
            **overrides,
        }

        with pytest.raises(ObjectStorageError, match=expected):
            ObjectStoreConfig(**values)

    def test_posthog_owned_bucket_is_blocked(self) -> None:
        config = ObjectStoreConfig(
            provider=ObjectStoreProvider.S3,
            bucket="posthog-owned",
            region="us-east-1",
            access_key_id="AKIAEXAMPLE",
            secret_access_key="secret",
        )

        with override_settings(DATAWAREHOUSE_BUCKET="posthog-owned"):
            with pytest.raises(ObjectStorageError, match=BLOCKED_LOCATION_ERROR):
                validate_store_location(config)

    @parameterized.expand(
        [
            ("access_denied", PermissionError("Access Denied"), ACCESS_DENIED_ERROR),
            ("no_such_bucket", FileNotFoundError("The specified bucket does not exist"), NO_SUCH_BUCKET_ERROR),
            (
                "wrong_region",
                OSError("An error occurred (PermanentRedirect) when calling the ListObjectsV2 operation"),
                WRONG_REGION_ERROR,
            ),
            (
                "malformed_credential_length",
                OSError(22, "Credential access key has length 145, should be 32"),
                INVALID_CONFIG_ERROR,
            ),
        ]
    )
    def test_storage_errors_map_to_stable_prefixes(self, _name: str, error: Exception, expected: str) -> None:
        assert str(translate_storage_error(error, "customer-data")).startswith(expected)

    def test_unknown_storage_errors_stay_retryable(self) -> None:
        error = ConnectionResetError("reset by peer")

        assert translate_storage_error(error, "customer-data") is error


def _s3_store(client: Any) -> S3ObjectStore:
    return S3ObjectStore(
        fs=LocalFileSystem(),
        root="customer-data/exports",
        delta_uri_prefix="s3://",
        delta_storage_options={},
        client=client,
        bucket="customer-data",
        prefix="exports",
    )


def _listing(*keys: str, next_token: str | None = None) -> dict[str, Any]:
    response: dict[str, Any] = {
        "Contents": [{"Key": key, "Size": 5, "LastModified": MODIFIED_AT} for key in keys],
        "IsTruncated": next_token is not None,
    }
    if next_token is not None:
        response["NextContinuationToken"] = next_token
    return response


class TestS3Listing:
    @parameterized.expand(
        [
            (
                "pages_until_the_cap",
                "",
                3,
                [
                    ({"Prefix": "exports/"}, _listing("exports/a.csv", "exports/dir/", next_token="t1")),
                    (
                        {"Prefix": "exports/", "ContinuationToken": "t1"},
                        _listing("exports/b.csv", "exports/c.csv", "exports/d.csv"),
                    ),
                ],
                ["a.csv", "b.csv", "c.csv"],
            ),
            (
                "a_prefix_that_names_one_file",
                "orders.csv",
                10,
                [
                    ({"Prefix": "exports/orders.csv/"}, _listing()),
                    ({"Prefix": "exports/orders.csv", "MaxKeys": 1000}, _listing("exports/orders.csv")),
                ],
                ["orders.csv"],
            ),
        ]
    )
    def test_list_objects(
        self,
        _name: str,
        relative_prefix: str,
        max_objects: int,
        pages: list[tuple[dict[str, Any], dict[str, Any]]],
        expected: list[str],
    ) -> None:
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="AKIAEXAMPLE", aws_secret_access_key="secret"
        )
        with Stubber(client) as stubber:
            for params, response in pages:
                stubber.add_response(
                    "list_objects_v2", response, {"Bucket": "customer-data", "MaxKeys": 1000, **params}
                )

            listed = _s3_store(client).list_objects(relative_prefix, max_objects)

        assert [stored.path for stored in listed] == expected

    def test_a_prefix_of_folder_markers_fails_instead_of_walking_every_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.filesystem."
            "MAX_LISTED_KEYS",
            3,
        )
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="AKIAEXAMPLE", aws_secret_access_key="secret"
        )
        with Stubber(client) as stubber:
            stubber.add_response(
                "list_objects_v2",
                _listing("exports/a/", "exports/b/", "exports/c/", "exports/d/"),
                {"Bucket": "customer-data", "MaxKeys": 1000, "Prefix": "exports/"},
            )

            with pytest.raises(ObjectStorageError, match=TOO_MANY_FILES_ERROR):
                _s3_store(client).list_objects("", 10)

    @parameterized.expand(
        [
            ("bucket_root", "", "exports/orders-", "exports/orders-", 10),
            ("store_root", "root", "exports/orders-", "root/exports/orders-", 10),
            ("empty_key_prefix", "root", "", "root/", 10),
            ("empty_bucket_prefix", "", "", "", 10),
            ("matching_file_limit", "root", "exports/orders-", "root/exports/orders-", 1),
        ]
    )
    def test_list_key_prefix(
        self, _name: str, prefix: str, key_prefix: str, expected_prefix: str, max_objects: int
    ) -> None:
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="AKIAEXAMPLE", aws_secret_access_key="secret"
        )
        root_key = f"{prefix}/" if prefix else ""
        store = S3ObjectStore(
            fs=LocalFileSystem(),
            root=f"customer-data/{prefix}" if prefix else "customer-data",
            delta_uri_prefix="s3://",
            delta_storage_options={},
            client=client,
            bucket="customer-data",
            prefix=prefix,
        )
        with Stubber(client) as stubber:
            stubber.add_response(
                "list_objects_v2",
                _listing(
                    f"{expected_prefix}folder/",
                    f"{root_key}exports/orders-1.csv",
                    f"{root_key}exports/orders-2.csv",
                ),
                {"Bucket": "customer-data", "MaxKeys": 1000, "Prefix": expected_prefix},
            )

            listed = store.list_key_prefix(key_prefix, max_objects)

            stubber.assert_no_pending_responses()
        assert [stored.path for stored in listed] == ["exports/orders-1.csv", "exports/orders-2.csv"][:max_objects]

    def test_rejected_credentials_become_an_access_error(self) -> None:
        client = boto3.client(
            "s3", region_name="us-east-1", aws_access_key_id="AKIAEXAMPLE", aws_secret_access_key="secret"
        )
        with Stubber(client) as stubber:
            stubber.add_client_error("list_objects_v2", service_error_code="InvalidAccessKeyId", http_status_code=403)

            with pytest.raises(PermissionError):
                _s3_store(client).list_objects("", 10)


def _parquet_bytes(table: pa.Table) -> bytes:
    sink = io.BytesIO()
    pq.write_table(table, sink)
    return sink.getvalue()


class TestS3Open:
    @staticmethod
    def _store(client: Any) -> S3ObjectStore:
        fs = filesystem.build_s3_filesystem(
            ObjectStoreConfig(
                provider=ObjectStoreProvider.GCS,
                bucket="customer-data",
                region="auto",
                access_key_id="AKIAEXAMPLE",
                secret_access_key="secret",
            )
        )

        # Cloud Storage answers a HEAD for an object stored with `Content-Encoding: gzip` without its size.
        async def head_without_size(method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            assert method == "head_object"
            return {"ETag": '"etag"', "LastModified": MODIFIED_AT}

        fs._call_s3 = AsyncMock(side_effect=head_without_size)
        return S3ObjectStore(
            fs=fs,
            root="customer-data/exports",
            delta_uri_prefix="s3://",
            delta_storage_options={},
            client=client,
            bucket="customer-data",
            prefix="exports",
        )

    @staticmethod
    def _client() -> Any:
        return filesystem.build_s3_client(
            ObjectStoreConfig(
                provider=ObjectStoreProvider.GCS,
                bucket="customer-data",
                region="auto",
                access_key_id="AKIAEXAMPLE",
                secret_access_key="secret",
            )
        )

    @parameterized.expand(
        [
            ("csv", "orders.csv", "csv", b"id,name\n1,a\n2,b\n"),
            ("csv_gzip", "orders.csv.gz", "csv", b"id,name\n1,a\n2,b\n"),
            ("jsonl", "orders.jsonl", "jsonl", b'{"id": 1, "name": "a"}\n{"id": 2, "name": "b"}\n'),
            ("jsonl_gzip", "orders.jsonl.gz", "jsonl", b'{"id": 1, "name": "a"}\n{"id": 2, "name": "b"}\n'),
            ("parquet", "orders.parquet", "parquet", _parquet_bytes(pa.table({"id": [1, 2], "name": ["a", "b"]}))),
            (
                "parquet_gzip",
                "orders.parquet.gz",
                "parquet",
                _parquet_bytes(pa.table({"id": [1, 2], "name": ["a", "b"]})),
            ),
        ]
    )
    def test_an_object_without_a_size_is_read_with_one_plain_get(
        self, _name: str, path: str, file_format: FileFormat, content: bytes
    ) -> None:
        client = self._client()
        stored = StoredObject(path=path, size=len(content) // 2, modified_at=MODIFIED_AT)

        def send(request: Any) -> AWSResponse:
            assert request.method == "GET"
            assert request.url.endswith(f"/exports/{path}")
            assert "Range" not in request.headers
            payload = gzip.compress(content) if request.headers.get("Accept-Encoding") in ("gzip", b"gzip") else content
            headers = HTTPHeaders()
            headers["content-length"] = str(len(payload))
            return AWSResponse(
                request.url,
                200,
                headers,
                HTTPResponse(body=io.BytesIO(payload), preload_content=False),
            )

        with patch.object(client._endpoint.http_session, "send", side_effect=send):
            with self._store(client).open(path) as stream:
                tables = list(iter_file_tables(stream, stored, file_format, CsvOptions()))

        rows = pa.concat_tables(tables).select(["id", "name"]).to_pylist()
        assert [(int(row["id"]), row["name"]) for row in rows] == [(1, "a"), (2, "b")]

    def test_a_sized_object_uses_the_filesystem(self, tmp_path: Path) -> None:
        content = b"id,name\n1,a\n"
        (tmp_path / "orders.csv").write_bytes(content)
        store = dataclasses.replace(_s3_store(None), root=str(tmp_path))

        with store.open("orders.csv") as stream:
            assert stream.read() == content

    def test_an_object_without_a_size_past_the_cap_fails_with_a_parse_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(filesystem, "MAX_UNSIZED_OBJECT_BYTES", 4)
        client = self._client()
        with Stubber(client) as stubber:
            stubber.add_response(
                "get_object",
                {"Body": StreamingBody(io.BytesIO(b"id\n1\n2\n"), 7)},
                {"Bucket": "customer-data", "Key": "exports/orders.csv"},
            )

            with pytest.raises(ObjectStorageError, match=FILE_PARSE_ERROR):
                self._store(client).open("orders.csv")

    def test_a_refused_download_becomes_a_permission_error(self) -> None:
        client = self._client()
        with Stubber(client) as stubber:
            stubber.add_client_error("get_object", service_error_code="AccessDenied", http_status_code=403)

            with pytest.raises(PermissionError):
                self._store(client).open("orders.csv")


class TestS3BucketRegion:
    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> Any:
        lookup_s3_bucket_region.cache_clear()
        yield
        lookup_s3_bucket_region.cache_clear()

    def _stubbed_client(self, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Stubber]:
        client = boto3.client("s3", region_name="us-east-1")
        monkeypatch.setattr(filesystem.boto3, "client", lambda *_args, **_kwargs: client)
        return client, Stubber(client)

    def test_a_readable_bucket_names_its_region(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, stubber = self._stubbed_client(monkeypatch)
        stubber.add_response(
            "head_bucket",
            {"ResponseMetadata": {"HTTPStatusCode": 200, "HTTPHeaders": {"x-amz-bucket-region": "eu-central-1"}}},
            {"Bucket": "customer-data"},
        )

        with stubber:
            assert lookup_s3_bucket_region("customer-data") == "eu-central-1"

    @pytest.mark.parametrize(
        "status, headers, expected",
        [
            # A private bucket refuses the anonymous request but still names its region.
            (403, {"x-amz-bucket-region": "eu-central-1"}, "eu-central-1"),
            (301, {"x-amz-bucket-region": "ap-southeast-2"}, "ap-southeast-2"),
        ],
    )
    def test_an_error_answer_still_names_the_region(
        self, monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str], expected: str
    ) -> None:
        _, stubber = self._stubbed_client(monkeypatch)
        stubber.add_client_error(
            "head_bucket",
            service_error_code=str(status),
            http_status_code=status,
            response_meta={"HTTPHeaders": headers},
        )

        with stubber:
            assert lookup_s3_bucket_region("customer-data") == expected

    @pytest.mark.parametrize(
        "status, error, match",
        [
            (404, ObjectStorageError, NO_SUCH_BUCKET_ERROR),
            # An outage stays a retryable error, not a missing bucket.
            (500, ClientError, "500"),
        ],
    )
    def test_an_answer_without_a_region(
        self, monkeypatch: pytest.MonkeyPatch, status: int, error: type[Exception], match: str
    ) -> None:
        _, stubber = self._stubbed_client(monkeypatch)
        stubber.add_client_error("head_bucket", service_error_code=str(status), http_status_code=status)

        with stubber, pytest.raises(error, match=match):
            lookup_s3_bucket_region("customer-data")

    def test_an_invalid_bucket_sends_no_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("no client should be built")

        monkeypatch.setattr(filesystem.boto3, "client", refuse)

        with pytest.raises(ObjectStorageError, match=INVALID_CONFIG_ERROR):
            lookup_s3_bucket_region("Not_A_Bucket")


def _source_with_store(store: ObjectStore) -> FakeObjectStorageSource:
    source = FakeObjectStorageSource()
    source.open_store = MagicMock(return_value=store)  # type: ignore[method-assign]
    return source


def _forbidden_os_error() -> OSError:
    error = OSError("Forbidden")
    error.__cause__ = ClientError(
        cast(Any, {"Error": {"Code": "403", "Message": "Forbidden"}, "ResponseMetadata": {"HTTPStatusCode": 403}}),
        "ListObjectsV2",
    )
    return error


class TestAccessDeniedMessage:
    GENERIC_WIZARD_MESSAGE = f"{ACCESS_DENIED_ERROR} 'example-bucket'. Check that these credentials can list and read objects in this bucket."
    GENERIC_SYNC_MESSAGE = (
        "The storage provider rejected these credentials. Check that they can list and read the bucket, "
        "then reconnect the source."
    )
    PROVIDER_MESSAGE = "This provider denied access. Grant the role on the bucket, then reconnect."

    @pytest.mark.parametrize(
        "override, wizard_message, sync_message",
        [
            pytest.param(None, GENERIC_WIZARD_MESSAGE, GENERIC_SYNC_MESSAGE, id="default"),
            pytest.param(PROVIDER_MESSAGE, PROVIDER_MESSAGE, PROVIDER_MESSAGE, id="provider_override"),
        ],
    )
    @pytest.mark.parametrize(
        "denial",
        [
            pytest.param(PermissionError("Access Denied"), id="permission_error"),
            pytest.param(_forbidden_os_error(), id="bare_403"),
        ],
    )
    def test_a_provider_can_replace_the_access_denied_text(
        self,
        denial: Exception,
        override: str | None,
        wizard_message: str,
        sync_message: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store = MagicMock()
        store.list_objects.side_effect = denial
        source = _source_with_store(store)
        monkeypatch.setattr(FakeObjectStorageSource, "access_denied_message", override)

        valid, message = source.validate_credentials(BUCKET_ROOT_CONFIG, 1)

        assert not valid
        assert message == wizard_message
        assert source.get_non_retryable_errors()[ACCESS_DENIED_ERROR] == sync_message

    def test_other_errors_keep_their_text_when_a_provider_overrides_the_access_denied_text(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = MagicMock()
        store.list_objects.side_effect = FileNotFoundError("The specified bucket does not exist")
        source = _source_with_store(store)
        monkeypatch.setattr(FakeObjectStorageSource, "access_denied_message", self.PROVIDER_MESSAGE)

        valid, message = source.validate_credentials(BUCKET_ROOT_CONFIG, 1)

        assert not valid
        assert message is not None and message.startswith(NO_SUCH_BUCKET_ERROR)

    def test_a_sync_also_sees_a_bare_forbidden_error(self) -> None:
        store = MagicMock()
        store.list_objects.side_effect = _forbidden_os_error()
        source = _source_with_store(store)

        with pytest.raises(ObjectStorageError, match=ACCESS_DENIED_ERROR):
            source.get_schemas(BUCKET_ROOT_CONFIG, 1)


BUCKET_ROOT_CONFIG = FakeObjectStorageConfig(
    values={
        "url_pattern": "https://s3.us-east-1.amazonaws.com/example-bucket/",
        "access_key_id": "AKIAEXAMPLE",
        "secret_access_key": "c2VjcmV0",
    }
)
ORDERS_KEYS = ["tables/orders/2024-01.csv", "tables/orders/2024-02.csv", "tables/other/x.csv"]
MIGRATED_ORDERS = TableDefinition(
    name="orders",
    kind="files",
    path="tables/orders",
    scope="glob",
    file_format="csv",
    csv=CsvOptions(null_marker=True, delimiter=","),
    pattern="tables/orders/*.csv",
    source_format="csv",
)
DISCOVERED_ORDERS = TableDefinition(
    name="orders",
    kind="files",
    path="tables/orders",
    scope="folder",
    file_format="csv",
    csv=CsvOptions(),
    pattern=None,
    source_format="infer",
)


class TestDescribePinnedSchema:
    @parameterized.expand([("migrated_glob", MIGRATED_ORDERS), ("folder", DISCOVERED_ORDERS)])
    def test_a_key_scoped_to_the_table_prefix_reads_the_table_without_listing_the_bucket_root(
        self, _name: str, table: TableDefinition
    ) -> None:
        client = PrefixScopedS3Client(ORDERS_KEYS, allowed_prefix="tables/orders/")
        source = _source_with_store(bucket_root_store(client))

        schema = source.describe_pinned_schema(BUCKET_ROOT_CONFIG, 1, "orders", table.schema_metadata())

        assert schema is not None
        assert (schema.name, schema.schema_metadata) == ("orders", table.schema_metadata())
        assert client.listed_prefixes == ["tables/orders/"]
        # Discovery lists the bucket root, which the same key can't do.
        valid, message = source.validate_credentials(BUCKET_ROOT_CONFIG, 1)
        assert not valid and message is not None and message.startswith(ACCESS_DENIED_ERROR)

    @parameterized.expand(
        [
            ("denied", ORDERS_KEYS, "tables/other/", f"{ACCESS_DENIED_ERROR} 'example-bucket/tables/orders'"),
            ("no_files", ["tables/other/x.csv"], "tables/", f"{NO_TABLE_FILES_ERROR} 'orders'"),
        ]
    )
    def test_a_table_the_key_can_not_read_fails_with_the_sync_error(
        self, _name: str, keys: list[str], allowed_prefix: str, expected_start: str
    ) -> None:
        source = _source_with_store(bucket_root_store(PrefixScopedS3Client(keys, allowed_prefix)))

        with pytest.raises(ObjectStorageError) as error:
            source.describe_pinned_schema(BUCKET_ROOT_CONFIG, 1, "orders", MIGRATED_ORDERS.schema_metadata())

        assert str(error.value).startswith(expected_start)

    @parameterized.expand([("empty", {}), ("unknown_kind", {"kind": "iceberg", "path": "x"})])
    def test_metadata_without_a_table_definition_is_not_described(self, _name: str, metadata: dict) -> None:
        source = _source_with_store(MagicMock())

        assert source.describe_pinned_schema(BUCKET_ROOT_CONFIG, 1, "orders", metadata) is None
        source.open_store.assert_not_called()  # type: ignore[attr-defined]

    def test_a_delta_table_is_described_from_its_log(self, tmp_path: Path) -> None:
        write_deltalake(str(tmp_path / "tables" / "events"), pa.table({"id": [1]}))
        metadata: dict[str, Any] = {
            "kind": "delta",
            "path": "tables/events",
            "format": "delta",
            "pattern": None,
            "csv": {},
        }
        source = _source_with_store(local_store(tmp_path))

        schema = source.describe_pinned_schema(BUCKET_ROOT_CONFIG, 1, "events", metadata)

        assert schema is not None
        assert [field["field"] for field in schema.incremental_fields] == ["_delta_version"]

    @pytest.mark.parametrize(
        "raised, error_prefix",
        [
            pytest.param(None, NO_TABLE_FILES_ERROR, id="missing"),
            pytest.param(OSError("Generic S3 error: 403 Forbidden"), ACCESS_DENIED_ERROR, id="denied"),
        ],
    )
    def test_an_unreadable_delta_log_fails_with_the_sync_error(
        self, raised: Exception | None, error_prefix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if raised is not None:
            monkeypatch.setattr(delta, "DeltaTable", MagicMock(side_effect=raised))
        metadata: dict[str, Any] = {"kind": "delta", "path": "events", "format": "delta", "pattern": None, "csv": {}}
        source = _source_with_store(local_store(tmp_path))

        with pytest.raises(ObjectStorageError, match=f"^{error_prefix}"):
            source.describe_pinned_schema(BUCKET_ROOT_CONFIG, 1, "events", metadata)


EXPORTS_ROOT_CONFIG = FakeObjectStorageConfig(
    values={**BUCKET_ROOT_CONFIG.values, "url_pattern": "https://s3.us-east-1.amazonaws.com/example-bucket/exports/"}
)


def _write_files(root: Path, paths: list[str]) -> None:
    for path in paths:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("id\n1\n")


class TestDefineAddedTable:
    @pytest.mark.parametrize(
        "_name, location, file_format, paths, expected",
        [
            (
                "folder",
                "events/",
                "infer",
                ["events/a.csv", "events/2026/b.csv", "events-archive/c.csv", "other/d.csv"],
                ("files", "all", "events", None, "csv", ["events/2026/b.csv", "events/a.csv"]),
            ),
            (
                "single_file",
                "/other/d.csv",
                "infer",
                ["other/d.csv", "other/e.csv"],
                ("files", "all", "other/d.csv", None, "csv", ["other/d.csv"]),
            ),
            (
                "glob",
                "events/2026/*.parquet",
                "infer",
                ["events/2026/a.parquet", "events/2026/b.csv", "events/2026/x/c.parquet", "events/a.parquet"],
                ("files", "glob", "events/2026", "events/2026/*.parquet", "infer", ["events/2026/a.parquet"]),
            ),
            (
                "glob_ending_at_a_folder",
                "events/*/",
                "infer",
                ["events/2025/a.csv", "events/2026/x/b.csv", "events/c.csv"],
                ("files", "glob", "events", "events/*/**", "infer", ["events/2025/a.csv", "events/2026/x/b.csv"]),
            ),
            (
                "mixed_formats",
                "events",
                "infer",
                ["events/a.csv", "events/b.parquet", "events/notes.md"],
                ("files", "all", "events", None, "infer", ["events/a.csv", "events/b.parquet"]),
            ),
            (
                "chosen_format_reads_every_file",
                "events/",
                "jsonl",
                ["events/a.txt", "events/b.log"],
                ("files", "all", "events", None, "jsonl", ["events/a.txt", "events/b.log"]),
            ),
            (
                "full_url_into_the_source_folder",
                "https://example-bucket.s3.us-east-1.amazonaws.com/exports/events/",
                "infer",
                ["events/a.csv", "other/d.csv"],
                ("files", "all", "events", None, "csv", ["events/a.csv"]),
            ),
            (
                "full_url_with_another_region_for_the_same_bucket",
                "https://example-bucket.s3.eu-west-1.amazonaws.com/exports/events/*.csv",
                "infer",
                ["events/a.csv", "events/b.json"],
                ("files", "glob", "events", "events/*.csv", "infer", ["events/a.csv"]),
            ),
            (
                "empty_path_reads_the_whole_folder",
                "",
                "infer",
                ["a.csv", "events/b.csv"],
                ("files", "all", "", None, "csv", ["a.csv", "events/b.csv"]),
            ),
        ],
    )
    def test_defines_one_table_that_the_sync_finds_again(
        self,
        _name: str,
        location: str,
        file_format: str,
        paths: list[str],
        expected: tuple[str, str | None, str, str | None, str, list[str]],
        tmp_path: Path,
    ) -> None:
        _write_files(tmp_path, paths)
        store = local_store(tmp_path)

        table = _source_with_store(store).define_added_table(
            EXPORTS_ROOT_CONFIG, 1, "My_Events", location, cast(Any, file_format), allow_double_quotes=False
        )

        assert (
            table.kind,
            table.scope,
            table.path,
            table.pattern,
            table.file_format,
            [f.path for f in table.files],
        ) == expected
        assert table.name == "My_Events"
        assert table.csv.allow_double_quotes is False
        rebuilt = TableDefinition.from_schema_metadata(table.name, table.schema_metadata())
        assert rebuilt is not None
        resolved = resolve_table_files(store, rebuilt)
        assert (resolved.name, [f.path for f in resolved.files]) == ("My_Events", expected[5])

    @pytest.mark.parametrize(
        "_name, location, file_format", [("inferred", "events", "infer"), ("chosen", "events/", "delta")]
    )
    def test_a_delta_folder_is_a_delta_table(self, _name: str, location: str, file_format: str, tmp_path: Path) -> None:
        write_deltalake(str(tmp_path / "events"), pa.table({"id": [1]}))

        table = _source_with_store(local_store(tmp_path)).define_added_table(
            EXPORTS_ROOT_CONFIG, 1, "events", location, cast(Any, file_format), allow_double_quotes=True
        )

        assert (table.kind, table.path, table.pattern, table.file_format) == ("delta", "events", None, "delta")
        assert TableDefinition.from_schema_metadata(table.name, table.schema_metadata()) == dataclasses.replace(
            table, files=()
        )

    def test_an_inferred_delta_folder_is_found_without_listing_its_data_files(self, tmp_path: Path) -> None:
        write_deltalake(str(tmp_path / "events"), pa.table({"id": [1]}))
        store = local_store(tmp_path)
        listed: list[str] = []
        list_objects = type(store).list_objects

        def list_only_the_log(self: ObjectStore, prefix: str, max_objects: int) -> list[StoredObject]:
            listed.append(prefix)
            if not prefix.endswith("_delta_log"):
                return [stored(f"events/part-{index}.parquet") for index in range(MAX_TABLE_OBJECTS + 1)]
            return list_objects(self, prefix, max_objects)

        with patch.object(type(store), "list_objects", list_only_the_log):
            table = _source_with_store(store).define_added_table(
                EXPORTS_ROOT_CONFIG, 1, "events", "events/", "infer", allow_double_quotes=True
            )

        assert (table.kind, table.path, listed) == ("delta", "events", ["events/_delta_log"])

    def test_a_failed_delta_log_probe_that_is_not_a_denial_stops_before_listing_the_folder(self) -> None:
        store = MagicMock()
        store.list_objects.side_effect = TimeoutError("read timed out")

        with pytest.raises(Exception):
            _source_with_store(store).define_added_table(
                EXPORTS_ROOT_CONFIG, 1, "events", "events/", "infer", allow_double_quotes=True
            )

        assert [c.args[0] for c in store.list_objects.call_args_list] == ["events/_delta_log"]

    def test_a_folder_without_a_delta_log_is_not_a_delta_table(self, tmp_path: Path) -> None:
        _write_files(tmp_path, ["events/a.parquet"])

        with pytest.raises(ObjectStorageError, match="^No Delta table is at .*_delta_log"):
            _source_with_store(local_store(tmp_path)).define_added_table(
                EXPORTS_ROOT_CONFIG, 1, "events", "events", "delta", allow_double_quotes=True
            )

    @parameterized.expand(
        [
            (
                "another_bucket",
                "https://other-bucket.s3.us-east-1.amazonaws.com/exports/a.csv",
                "infer",
                "This path is in another bucket",
            ),
            ("another_provider", "gs://example-bucket/exports/a.csv", "infer", INVALID_CONFIG_ERROR),
            (
                "outside_the_source_folder",
                "https://example-bucket.s3.us-east-1.amazonaws.com/exports-old/a.csv",
                "infer",
                "This path is outside example-bucket/exports/. Change the source's files URL",
            ),
            (
                "glob_that_reaches_outside_the_source_folder",
                "https://example-bucket.s3.us-east-1.amazonaws.com/exp*/a.csv",
                "infer",
                "This path is outside example-bucket/exports",
            ),
            ("parent_folder", "events/../secrets/a.csv", "infer", "can't contain '.' or '..' folders"),
            ("encoded_parent_folder", "%2e%2e/finance/ledger", "delta", "can't contain '.' or '..' folders"),
            ("partly_encoded_parent_folder", "events/.%2E/ledger", "delta", "can't contain '.' or '..' folders"),
            ("encoded_current_folder", "%2E/events/a.csv", "infer", "can't contain '.' or '..' folders"),
            ("empty_folder", "events//a.csv", "infer", "can't contain an empty folder"),
            ("control_character", "events/\na.csv", "infer", "can't contain control characters"),
            ("delta_glob", "events/*", "delta", "can't contain wildcards"),
            ("unreadable_glob", "events/{a.csv", "infer", INVALID_CONFIG_ERROR),
        ]
    )
    def test_refuses_a_location_outside_the_source_without_reading_the_bucket(
        self, _name: str, location: str, file_format: str, expected: str
    ) -> None:
        store = MagicMock()

        with pytest.raises(ObjectStorageError, match=re.escape(expected)):
            _source_with_store(store).define_added_table(
                EXPORTS_ROOT_CONFIG, 1, "events", location, cast(Any, file_format), allow_double_quotes=True
            )

        store.list_objects.assert_not_called()

    @pytest.mark.parametrize(
        "_name, url, location, expected",
        [
            pytest.param(
                "folder_without_a_slash", "exports", "events/", ("exports/events", None), id="folder_relative"
            ),
            pytest.param(
                "folder_without_a_slash",
                "exports",
                "https://example-bucket.s3.us-east-1.amazonaws.com/exports/events/*.csv",
                ("exports/events", "exports/events/*.csv"),
                id="folder_full_url",
            ),
            pytest.param(
                "folder_without_a_slash",
                "exports",
                "https://example-bucket.s3.us-east-1.amazonaws.com/other/",
                None,
                id="url_outside_the_folder",
            ),
            pytest.param("one_file", "exports/orders.csv", "events/", None, id="file_url_source"),
            pytest.param("pattern", "exports/*.csv", "events/", None, id="pattern_url_source"),
        ],
    )
    def test_a_path_stays_inside_the_files_url(
        self, _name: str, url: str, location: str, expected: tuple[str, str | None] | None, tmp_path: Path
    ) -> None:
        _write_files(tmp_path, ["exports/events/a.csv", "other/b.csv"])
        config = FakeObjectStorageConfig(
            values={
                **BUCKET_ROOT_CONFIG.values,
                "url_pattern": f"https://s3.us-east-1.amazonaws.com/example-bucket/{url}",
            }
        )
        source = _source_with_store(local_store(tmp_path))

        if expected is None:
            with pytest.raises(ObjectStorageError, match="outside|can't be added to it"):
                source.define_added_table(config, 1, "events", location, "infer", allow_double_quotes=True)
            return
        table = source.define_added_table(config, 1, "events", location, "infer", allow_double_quotes=True)
        assert (table.path, table.pattern, [f.path for f in table.files]) == (*expected, ["exports/events/a.csv"])

    @pytest.mark.parametrize(
        "_name, location, paths, expected",
        [
            ("nothing_there", "events/", [], "is empty or doesn't exist"),
            ("glob_matches_nothing", "events/*.parquet", ["events/a.csv"], "matches the wildcards"),
            ("unknown_extensions", "events/", ["events/notes.md"], "ends in .csv"),
        ],
    )
    def test_a_location_without_importable_files_says_why(
        self, _name: str, location: str, paths: list[str], expected: str, tmp_path: Path
    ) -> None:
        _write_files(tmp_path, paths)

        with pytest.raises(ObjectStorageError, match=f"^{NO_IMPORTABLE_FILES_ERROR}.*{re.escape(expected)}"):
            _source_with_store(local_store(tmp_path)).define_added_table(
                EXPORTS_ROOT_CONFIG, 1, "events", location, "infer", allow_double_quotes=True
            )

    def test_a_location_with_more_files_than_a_sync_reads_is_refused(self) -> None:
        store = MagicMock()
        store.list_objects.side_effect = lambda prefix, _max: (
            []
            if prefix.endswith("_delta_log")
            else [stored(f"events/{index}.csv") for index in range(MAX_TABLE_OBJECTS + 1)]
        )

        with pytest.raises(ObjectStorageError, match=f"^{TOO_MANY_FILES_ERROR}"):
            _source_with_store(store).define_added_table(
                EXPORTS_ROOT_CONFIG, 1, "events", "events/", "infer", allow_double_quotes=True
            )

    @pytest.mark.parametrize(
        "location, allowed_prefix, exact",
        [
            pytest.param("tables/orders/", "tables/orders/", False, id="folder"),
            pytest.param("tables/orders/", "tables/orders/", True, id="folder_with_a_key_for_that_prefix_only"),
            pytest.param("tables/orders/2024-*.csv", "tables/orders/2024-", False, id="glob_with_a_key_prefix"),
        ],
    )
    def test_reads_only_the_location_with_a_key_scoped_to_it(
        self, location: str, allowed_prefix: str, exact: bool
    ) -> None:
        client = PrefixScopedS3Client(ORDERS_KEYS, allowed_prefix=allowed_prefix, exact=exact)
        store = bucket_root_store(client)

        table = _source_with_store(store).define_added_table(
            BUCKET_ROOT_CONFIG, 1, "orders", location, "infer", allow_double_quotes=True
        )
        rebuilt = TableDefinition.from_schema_metadata(table.name, table.schema_metadata())
        assert rebuilt is not None
        resolved = resolve_table_files(store, rebuilt)

        expected = ["tables/orders/2024-01.csv", "tables/orders/2024-02.csv"]
        assert ([f.path for f in table.files], [f.path for f in resolved.files]) == (expected, expected)
        assert all(prefix.startswith(allowed_prefix) for prefix in client.listed_prefixes)

    @pytest.mark.parametrize(
        "override, expected",
        [
            pytest.param(None, f"{ACCESS_DENIED_ERROR} 'example-bucket/tables/other'", id="default"),
            pytest.param("Grant the role on the bucket.", "Grant the role on the bucket.", id="provider_override"),
        ],
    )
    def test_a_location_the_key_can_not_read_fails_with_the_access_error(
        self, override: str | None, expected: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(FakeObjectStorageSource, "access_denied_message", override)
        client = PrefixScopedS3Client(ORDERS_KEYS, allowed_prefix="tables/orders/")

        with pytest.raises(ObjectStorageError) as error:
            _source_with_store(bucket_root_store(client)).define_added_table(
                BUCKET_ROOT_CONFIG, 1, "other", "tables/other/", "infer", allow_double_quotes=True
            )

        assert str(error.value).startswith(expected)

    @pytest.mark.parametrize(
        "provider, url, expected",
        [
            ("gcs", "gs://example-bucket/exports", "example-bucket/exports/"),
            ("gcs", "gs://example-bucket/exports/", "example-bucket/exports/"),
            ("gcs", "gs://example-bucket", "example-bucket/"),
            ("azure", "https://exampleaccount.blob.core.windows.net/exports/2026/orders.csv", None),
            ("r2", f"https://{'a' * 32}.r2.cloudflarestorage.com/example-bucket/exports/*.csv", None),
        ],
    )
    def test_the_table_root_is_where_relative_paths_start(self, provider: str, url: str, expected: str | None) -> None:
        source = FakeObjectStorageSource(STORE_BUILDERS[provider])
        config = FakeObjectStorageConfig(
            values={**BUCKET_ROOT_CONFIG.values, "url_pattern": url, "account_key": "a2V5"}
        )

        assert source.table_root(config, 1) == expected
