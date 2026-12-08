import socket
import datetime
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import pymysql
from pymysql.constants import CLIENT, FIELD_TYPE
from pymysql.protocol import MysqlPacket
from sshtunnel import BaseSSHTunnelForwarderError

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.models.ssh_tunnel import (
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE,
    SSHGatewayClosedBeforeBannerError,
)
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import SafeSQL, Table, TableStats
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.keyset import KeysetResumeState
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tests.resolver import addrinfo
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tls import CERTIFICATE_ERRORS
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mysql import MySQLSourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql import (
    _MAX_CONNECT_ATTEMPTS,
    _MYSQL_SAFE_CONVERSIONS,
    _PROXY_BACKEND_CONNECTION_REFUSED_ERROR,
    _SSH_HANDSHAKE_EOF_ERROR,
    CONNECT_TIMEOUT_SECONDS,
    HANDSHAKE_READ_TIMEOUT_SECONDS,
    METADATA_READ_TIMEOUT_SECONDS,
    STATEMENT_TIMEOUT_SECONDS,
    UNAVOIDABLE_FILESORT_LOST_CONNECTION_ERROR,
    WRITE_TIMEOUT_SECONDS,
    MySQLColumn,
    MySQLImplementation,
    MySQLUnavoidableFilesortError,
    _build_query,
    _FieldCharsetResult,
    _is_bad_plan_error,
    _is_transient_cant_create_thread,
    _is_transient_connect_broken_pipe,
    _is_transient_connect_dns_failure,
    _is_transient_connect_drop,
    _is_transient_connect_gone_away,
    _is_transient_connect_reset,
    _is_transient_connect_timeout,
    _is_transient_metadata_query_reset,
    _is_transient_no_available_tidb_instances,
    _is_transient_packet_sequence_error,
    _is_transient_tablet_unavailable,
    _is_transient_tiproxy_unavailable,
    _is_transient_too_many_connections,
    _is_transient_vitess_dial_timeout,
    _is_transient_vitess_no_endpoints,
    _is_transient_vitess_reparent,
    _pinned_addresses,
    _reconnect_pinned,
    _release_streaming_cursor,
    _retry_on_transient_tablet_unavailable,
    _safe_convert_date,
    _safe_convert_datetime,
    _sanitize_identifier,
    _SourceConnection,
    _TLSRequiredConnection,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source import (
    _CONNECTION_CLOSED_DURING_CONNECT_ERROR,
    _INVALID_CREDENTIALS_ERROR,
    _SSH_FORWARD_FAILED_ERROR,
    _SSH_FORWARD_FAILED_MESSAGE,
    MySQLSource,
)
from products.warehouse_sources.backend.types import IncrementalFieldType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(**overrides) -> MySQLSourceConfig:
    """Build a MySQLSourceConfig for tests that drive `build_pipeline`.

    The pymysql connection is mocked in every test that uses this, so the host/port
    never have to resolve. `ssh_tunnel` is left unset so the default `None`
    is preserved — the str-coercing `from_dict` turns explicit Nones into
    "None" strings otherwise.
    """
    defaults: dict = {
        "host": "localhost",
        "port": 3306,
        "database": "d",
        "user": "u",
        "password": "p",
        "schema": "mydb",
        "using_ssl": "false",
    }
    defaults.update(overrides)
    return MySQLSourceConfig.from_dict(defaults)


def _make_inputs(schema_name: str = "messages", **overrides) -> SourceInputs:
    defaults: dict = {
        "schema_name": schema_name,
        "schema_id": "schema-id",
        "source_id": "source-id",
        "team_id": 1,
        "should_use_incremental_field": False,
        "db_incremental_field_last_value": None,
        "db_incremental_field_earliest_value": None,
        "incremental_field": None,
        "incremental_field_type": None,
        "job_id": "job-id",
        "logger": MagicMock(),
        "reset_pipeline": False,
    }
    defaults.update(overrides)
    return SourceInputs(**defaults)


def _connection_for_cursor(cursor: MagicMock) -> MagicMock:
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor
    return conn


# ---------------------------------------------------------------------------
# Pure helper tests (unchanged — these are module-scope primitives)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "identifier,expected",
    [
        ("mydb", "`mydb`"),
        ("851", "`851`"),
        ("$col", "`$col`"),
        ("db@prod", "`db@prod`"),
    ],
)
def test_sanitize_identifier_valid(identifier, expected):
    assert _sanitize_identifier(identifier) == expected


@pytest.mark.parametrize(
    "identifier",
    [
        "bad;id",
        "$bad!",
    ],
)
def test_sanitize_identifier_invalid(identifier):
    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        _sanitize_identifier(identifier)


class TestSafeConvertDate:
    @pytest.mark.parametrize(
        "input_val,expected",
        [
            ("2024-03-15", datetime.date(2024, 3, 15)),
            ("1970-01-01", datetime.date(1970, 1, 1)),
            ("9999-12-31", datetime.date(9999, 12, 31)),
            (b"2024-03-15", datetime.date(2024, 3, 15)),
        ],
    )
    def test_valid_dates(self, input_val, expected):
        assert _safe_convert_date(input_val) == expected

    @pytest.mark.parametrize(
        "input_val",
        [
            "0000-00-00",
            b"0000-00-00",
            "invalid",
            "",
        ],
    )
    def test_invalid_dates_return_none(self, input_val):
        assert _safe_convert_date(input_val) is None


class TestSafeConvertDatetime:
    @pytest.mark.parametrize(
        "input_val,expected",
        [
            ("2024-03-15 10:30:45", datetime.datetime(2024, 3, 15, 10, 30, 45)),
            ("2024-03-15 10:30:45.123456", datetime.datetime(2024, 3, 15, 10, 30, 45, 123456)),
            ("1970-01-01 00:00:00", datetime.datetime(1970, 1, 1, 0, 0, 0)),
            (b"2024-03-15 10:30:45", datetime.datetime(2024, 3, 15, 10, 30, 45)),
        ],
    )
    def test_valid_datetimes(self, input_val, expected):
        assert _safe_convert_datetime(input_val) == expected

    @pytest.mark.parametrize(
        "input_val",
        [
            "0000-00-00 00:00:00",
            b"0000-00-00 00:00:00",
            "invalid",
            "",
        ],
    )
    def test_invalid_datetimes_return_none(self, input_val):
        assert _safe_convert_datetime(input_val) is None


class TestFieldCharsetResult:
    @pytest.mark.parametrize(
        "type_code,charset_id,raw,expected",
        [
            (FIELD_TYPE.ENUM, 8, "ao\u00fbt".encode("latin1"), "ao\u00fbt"),
            (FIELD_TYPE.SET, 255, "co\u00fbt".encode(), "co\u00fbt"),
            (FIELD_TYPE.ENUM, 255, "ao\u00fbt".encode("latin1"), "ao\ufffdt"),
            (FIELD_TYPE.VAR_STRING, 255, "ao\u00fbt".encode("latin1"), "ao\ufffdt"),
            (242, 63, b"\x00\xfb", b"\x00\xfb"),
            (FIELD_TYPE.LONG, 63, b"42", 42),
            (FIELD_TYPE.NEWDECIMAL, 63, b"1.50", Decimal("1.50")),
        ],
    )
    def test_decodes_column_by_its_wire_charset(self, type_code, charset_id, raw, expected):
        connection = MagicMock(use_unicode=True, encoding="utf8", decoders=_MYSQL_SAFE_CONVERSIONS)
        connection._read_packet.side_effect = [MagicMock(type_code=type_code, charsetnr=charset_id), MagicMock()]
        result = _FieldCharsetResult(connection)
        result.field_count = 1
        result._get_descriptions()

        row = result._read_row_from_packet(MysqlPacket(bytes([len(raw)]) + raw, "utf8"))

        assert row == (expected,)


class TestMySQLColumnDateNullability:
    @pytest.mark.parametrize(
        "data_type",
        [
            "date",
            "datetime",
            "timestamp",
        ],
    )
    def test_date_columns_always_nullable(self, data_type):
        column = MySQLColumn(
            name="test_col",
            data_type=data_type,
            column_type=data_type,
            nullable=False,
        )
        field = column.to_arrow_field()
        assert field.nullable is True

    def test_non_date_column_respects_nullable_flag(self):
        column = MySQLColumn(
            name="test_col",
            data_type="int",
            column_type="int",
            nullable=False,
        )
        field = column.to_arrow_field()
        assert field.nullable is False


class TestMySQLColumnToArrowField:
    def test_decimal_requires_precision(self):
        col = MySQLColumn(name="x", data_type="decimal", column_type="decimal", nullable=True)
        with pytest.raises(TypeError, match="numeric_precision"):
            col.to_arrow_field()

    def test_unsigned_int_widens(self):
        col = MySQLColumn(name="x", data_type="int", column_type="int(10) unsigned", nullable=False)
        field = col.to_arrow_field()
        # Unsigned integers widen to the next signed type that can hold their range.
        assert "uint" in str(field.type)


# ---------------------------------------------------------------------------
# Per-cursor metadata queries — test MySQLImplementation methods directly
# ---------------------------------------------------------------------------


@pytest.fixture
def impl() -> MySQLImplementation:
    return MySQLImplementation()


@pytest.fixture
def logger() -> MagicMock:
    return MagicMock()


@pytest.fixture
def cursor() -> MagicMock:
    c = MagicMock()
    c.fetchall.return_value = []
    c.fetchone.return_value = None
    c.description = None
    return c


class TestSchemaDiscovery:
    def test_get_columns_uses_plain_table_names_when_schema_configured(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("app", "users", "id", "int", "NO"),
            ("app", "users", "email", "varchar", "YES"),
        ]

        columns = impl.get_columns(_connection_for_cursor(cursor), _make_config(schema="app"), names=None)

        assert columns == {"users": [("id", "int", False), ("email", "varchar", True)]}
        sql, params = cursor.execute.call_args.args
        assert "table_schema = %(schema)s" in sql
        assert params["schema"] == "app"

    def test_get_columns_uses_qualified_table_names_when_schema_blank(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("app", "users", "id", "int", "NO"),
            ("billing", "users", "id", "bigint", "NO"),
            ("billing", "invoices", "amount", "decimal", "YES"),
        ]

        columns = impl.get_columns(_connection_for_cursor(cursor), _make_config(schema=""), names=None)

        assert columns == {
            "app.users": [("id", "int", False)],
            "billing.users": [("id", "bigint", False)],
            "billing.invoices": [("amount", "decimal", True)],
        }
        sql, params = cursor.execute.call_args.args
        assert "table_schema NOT IN %(system_schemas)s" in sql
        assert params["system_schemas"] == ("information_schema", "mysql", "performance_schema", "sys", "_vt")

    def test_get_columns_filters_qualified_names_when_schema_blank(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("app", "users", "id", "int", "NO"),
            ("billing", "users", "id", "bigint", "NO"),
        ]

        columns = impl.get_columns(
            _connection_for_cursor(cursor),
            _make_config(schema=""),
            names=["billing.users"],
        )

        assert columns == {"billing.users": [("id", "bigint", False)]}
        _, params = cursor.execute.call_args.args
        assert params["names"] == ("users",)

    def test_get_primary_keys_maps_duplicate_table_names_to_qualified_names(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("app", "users", "id"),
            ("billing", "users", "billing_id"),
        ]

        primary_keys = impl.get_primary_keys(
            _connection_for_cursor(cursor),
            _make_config(schema=""),
            ["app.users", "billing.users"],
        )

        assert primary_keys == {"app.users": ["id"], "billing.users": ["billing_id"]}

    def test_get_leading_index_columns_maps_duplicate_table_names_to_qualified_names(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("app", "users", "created_at"),
            ("billing", "users", "updated_at"),
        ]

        indexed_columns = impl.get_leading_index_columns(
            _connection_for_cursor(cursor),
            _make_config(schema=""),
            ["app.users", "billing.users"],
        )

        assert indexed_columns == {"app.users": {"created_at"}, "billing.users": {"updated_at"}}

    def test_get_source_metadata_records_source_location(self, impl):
        metadata = impl.get_source_metadata(MagicMock(), _make_config(schema=""), ["app.users", "billing.invoices"])

        assert metadata.schema_by_table == {"app.users": "app", "billing.invoices": "billing"}
        assert metadata.table_name_by_table == {"app.users": "users", "billing.invoices": "invoices"}


class TestGetPrimaryKeysForTable:
    def test_returns_none_when_no_rows(self, impl, cursor):
        cursor.fetchall.return_value = []
        assert impl.get_primary_keys_for_table(cursor, "db", "t") is None

    def test_returns_pk_column_names(self, impl, cursor):
        cursor.fetchall.return_value = [("id",), ("email",)]
        assert impl.get_primary_keys_for_table(cursor, "db", "t") == ["id", "email"]

    def test_uses_parameterized_query(self, impl, cursor):
        impl.get_primary_keys_for_table(cursor, "mydb", "mytable")
        # Must pass params as a dict, not inline the schema/table name.
        sql, params = cursor.execute.call_args.args
        assert "%(schema)s" in sql
        assert "%(table_name)s" in sql
        assert params == {"schema": "mydb", "table_name": "mytable"}
        assert "mydb" not in sql
        assert "mytable" not in sql


class TestGetTableMetadata:
    def test_builds_table_with_non_numeric_columns(self, impl, cursor):
        cursor.__iter__.return_value = iter(
            [
                ("id", "int", "int", True, None, None, ""),
                ("email", "varchar", "varchar(255)", False, None, None, ""),
            ]
        )
        table = impl.get_table_metadata(cursor, "mydb", "users")
        assert isinstance(table, Table)
        assert table.name == "users"
        assert table.parents == ("mydb",)
        assert len(table.columns) == 2
        assert all(isinstance(c, MySQLColumn) for c in table.columns)
        assert table.columns[0].numeric_precision is None

    def test_populates_numeric_precision_and_scale_for_decimals(self, impl, cursor):
        cursor.__iter__.return_value = iter(
            [
                ("amount", "decimal", "decimal(10,2)", False, 10, 2, ""),
            ]
        )
        table = impl.get_table_metadata(cursor, "mydb", "orders")
        assert table.columns[0].numeric_precision == 10
        assert table.columns[0].numeric_scale == 2

    def test_falls_back_to_defaults_when_decimal_missing_precision(self, impl, cursor):
        cursor.__iter__.return_value = iter(
            [
                ("amount", "decimal", "decimal", False, None, None, ""),
            ]
        )
        table = impl.get_table_metadata(cursor, "mydb", "orders")
        assert isinstance(table.columns[0].numeric_precision, int)
        assert isinstance(table.columns[0].numeric_scale, int)

    def test_flags_invisible_columns(self, impl, cursor):
        cursor.__iter__.return_value = iter(
            [
                ("my_row_id", "bigint", "bigint unsigned", False, None, None, "auto_increment INVISIBLE"),
                ("email", "varchar", "varchar(255)", True, None, None, ""),
            ]
        )
        table = impl.get_table_metadata(cursor, "mydb", "users")
        assert [column.invisible for column in table.columns] == [True, False]


class TestBuildPipelineProjection:
    def _sync_all_query(self, impl, mocker, columns, primary_keys):
        mocker.patch.object(impl, "connect", return_value=MagicMock())
        mocker.patch.object(impl, "get_primary_keys_for_table", return_value=primary_keys)
        mocker.patch.object(
            impl,
            "get_table_metadata",
            return_value=Table(name="messages", parents=("mydb",), columns=columns),
        )
        rows_to_sync = mocker.patch.object(impl, "get_rows_to_sync", return_value=0)
        mocker.patch.object(impl, "get_chunk_size", return_value=1000)

        impl.build_pipeline(_make_config(), _make_inputs())

        return rows_to_sync.call_args.args[1]

    def test_sync_all_skips_invisible_columns(self, impl, mocker):
        query = self._sync_all_query(
            impl,
            mocker,
            [
                MySQLColumn(name="id", data_type="int", column_type="int", nullable=False),
                MySQLColumn(name="email", data_type="varchar", column_type="varchar(255)", nullable=True),
                MySQLColumn(
                    name="notes", data_type="varchar", column_type="varchar(255)", nullable=True, invisible=True
                ),
            ],
            ["id"],
        )
        assert query.startswith("SELECT `id`, `email` FROM")

    def test_sync_all_falls_back_to_star_for_unquotable_column_names(self, impl, mocker):
        # A catalog name the backtick allowlist rejects, e.g. the `:` in `Ach:CompanyId`. Naming it
        # would raise at setup, so the table keeps reading the way it always has.
        query = self._sync_all_query(
            impl,
            mocker,
            [
                MySQLColumn(name="id", data_type="int", column_type="int", nullable=False),
                MySQLColumn(name="Ach:CompanyId", data_type="varchar", column_type="varchar(50)", nullable=True),
            ],
            ["id"],
        )
        assert query.startswith("SELECT * FROM")

    def test_sync_all_keeps_invisible_primary_key(self, impl, mocker):
        query = self._sync_all_query(
            impl,
            mocker,
            [
                MySQLColumn(
                    name="my_row_id",
                    data_type="bigint",
                    column_type="bigint unsigned",
                    nullable=False,
                    invisible=True,
                ),
                MySQLColumn(name="email", data_type="varchar", column_type="varchar(255)", nullable=True),
            ],
            ["my_row_id"],
        )
        assert query.startswith("SELECT `email`, `my_row_id` FROM")


class TestGetRowsToSync:
    def test_returns_count_from_row(self, impl, cursor, logger):
        cursor.fetchone.return_value = (123,)
        result = impl.get_rows_to_sync(cursor, "SELECT * FROM t", {}, logger)
        assert result == 123

    def test_returns_zero_on_none_row(self, impl, cursor, logger):
        cursor.fetchone.return_value = None
        assert impl.get_rows_to_sync(cursor, "SELECT * FROM t", {}, logger) == 0

    def test_returns_zero_on_exception(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("boom")
        # Swallows the error rather than propagating — matches pre-refactor behavior.
        assert impl.get_rows_to_sync(cursor, "SELECT * FROM t", {}, logger) == 0

    @pytest.mark.parametrize(
        "error",
        [
            pymysql.err.OperationalError(1054, "Unknown column 'favoritor_id' in 'where clause'"),
            pymysql.err.OperationalError(
                3024, "Query execution was interrupted, maximum statement execution time exceeded"
            ),
            RuntimeError("boom"),
        ],
    )
    def test_does_not_capture_handled_probe_failures(self, impl, cursor, logger, error, mocker):
        # The COUNT(*) probe is best-effort: it falls back to 0 and must not flood error
        # tracking with handled failures (e.g. a bad incremental field or the MAX_EXECUTION_TIME
        # timeout). Genuine problems resurface in the real streaming query and are classified there.
        cursor.execute.side_effect = error
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.capture_exception"
        )

        assert impl.get_rows_to_sync(cursor, "SELECT * FROM t", {}, logger) == 0
        capture.assert_not_called()

    def test_wraps_inner_query_as_subselect(self, impl, cursor, logger):
        cursor.fetchone.return_value = (5,)
        impl.get_rows_to_sync(cursor, "SELECT x FROM y WHERE a = %(a)s", {"a": 1}, logger)
        sql, params = cursor.execute.call_args.args
        assert "SELECT x FROM y WHERE a = %(a)s" in sql
        assert "COUNT(*)" in sql
        assert params == {"a": 1}


class TestFetchTableStats:
    def test_returns_none_when_no_row(self, impl, cursor, logger):
        cursor.fetchone.return_value = None
        assert impl.fetch_table_stats(cursor, "db", "t", logger) is None

    def test_returns_none_when_either_value_is_none(self, impl, cursor, logger):
        cursor.fetchone.return_value = (None, 100)
        assert impl.fetch_table_stats(cursor, "db", "t", logger) is None
        cursor.fetchone.return_value = (100, None)
        assert impl.fetch_table_stats(cursor, "db", "t", logger) is None

    def test_returns_table_stats_dataclass(self, impl, cursor, logger):
        cursor.fetchone.return_value = (1024, 42)
        stats = impl.fetch_table_stats(cursor, "db", "t", logger)
        assert stats == TableStats(table_size_bytes=1024, row_count=42)

    def test_uses_parameterized_query(self, impl, cursor, logger):
        cursor.fetchone.return_value = (1, 1)
        impl.fetch_table_stats(cursor, "mydb", "mytable", logger)
        sql, params = cursor.execute.call_args.args
        assert params == {"schema": "mydb", "table_name": "mytable"}
        assert "mydb" not in sql
        assert "mytable" not in sql


class TestFetchAverageRowSize:
    def test_returns_none_when_no_columns(self, impl, cursor, logger):
        cursor.fetchall.return_value = []
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger)
        assert result is None

    def test_returns_none_when_sample_empty(self, impl, cursor, logger):
        cursor.fetchall.return_value = [("id",), ("email",)]
        cursor.fetchone.return_value = None
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger)
        assert result is None

    def test_returns_row_size_bytes(self, impl, cursor, logger):
        cursor.fetchall.return_value = [("id",), ("email",)]
        cursor.fetchone.return_value = (256.4,)
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger)
        assert result == 256

    def test_clamps_to_at_least_one(self, impl, cursor, logger):
        cursor.fetchall.return_value = [("id",)]
        cursor.fetchone.return_value = (0,)
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger)
        assert result == 1

    def test_quotes_column_names_in_length_sum(self, impl, cursor, logger):
        cursor.fetchall.return_value = [("id",), ("email",)]
        cursor.fetchone.return_value = (100,)
        impl.fetch_average_row_size(cursor, "db", "t", "SELECT * FROM x", {}, logger)
        # The second execute call is the size query — inspect it.
        second_call = cursor.execute.call_args_list[1]
        sql = second_call.args[0]
        assert "`id`" in sql
        assert "`email`" in sql
        assert "LENGTH(COALESCE(`id`" in sql

    def test_returns_none_when_no_columns_are_quotable(self, impl, cursor, logger):
        # A column name we can't safely quote is never spliced into SQL. When
        # it's the only column there's nothing left to estimate from, so we
        # return None rather than raising.
        cursor.fetchall.return_value = [("bad;col",)]
        cursor.fetchone.return_value = (1,)
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger)
        assert result is None

    def test_skips_unquotable_columns_and_estimates_from_rest(self, impl, cursor, logger):
        # Real MySQL columns can contain characters the identifier allowlist
        # rejects (e.g. `:` in `Ach:CompanyId`). Row-size estimation is
        # best-effort: skip the columns we can't quote and estimate from the
        # rest instead of abandoning the whole query.
        cursor.fetchall.return_value = [("id",), ("Ach:CompanyId",), ("email",)]
        cursor.fetchone.return_value = (100,)
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT * FROM x", {}, logger)
        assert result == 100
        second_call = cursor.execute.call_args_list[1]
        sql = second_call.args[0]
        assert "`id`" in sql
        assert "`email`" in sql
        # The unquotable column is neither quoted nor spliced in raw.
        assert "Ach:CompanyId" not in sql

    def test_returns_none_on_exception(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("boom")
        result = impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger)
        assert result is None

    def test_does_not_capture_handled_probe_failures(self, impl, cursor, logger, mocker):
        # Row-size sampling is best-effort: on failure the caller falls back to the default chunk
        # size, so handled failures must not flood error tracking. pymysql raises InterfaceError(0, "")
        # when the connection socket was already closed (a transient drop). Mirrors the get_rows_to_sync
        # and explain_query probe guards.
        cursor.execute.side_effect = pymysql.err.InterfaceError(0, "")
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.capture_exception"
        )

        assert impl.fetch_average_row_size(cursor, "db", "t", "SELECT 1", {}, logger) is None
        capture.assert_not_called()


def _show_index_rows(*triples: tuple[str, str, int]) -> list[tuple]:
    """Build fake SHOW INDEX rows from (key_name, column_name, seq_in_index) triples."""
    return [
        (
            "message",  # Table
            1,  # Non_unique
            key_name,  # Key_name
            seq,  # Seq_in_index
            column,  # Column_name
            "A",  # Collation
            1000,  # Cardinality
            None,  # Sub_part
            None,  # Packed
            "",  # Null
            "BTREE",  # Index_type
            "",  # Comment
            "",  # Index_comment
            "YES",  # Visible
            None,  # Expression
        )
        for key_name, column, seq in triples
    ]


_SHOW_INDEX_COLUMNS = [
    ("Table",),
    ("Non_unique",),
    ("Key_name",),
    ("Seq_in_index",),
    ("Column_name",),
    ("Collation",),
    ("Cardinality",),
    ("Sub_part",),
    ("Packed",),
    ("Null",),
    ("Index_type",),
    ("Comment",),
    ("Index_comment",),
    ("Visible",),
    ("Expression",),
]


class TestFindIndexForCursor:
    def _make_cursor(self, rows):
        c = MagicMock()
        c.description = _SHOW_INDEX_COLUMNS
        c.fetchall.return_value = rows
        return c

    def test_returns_index_name_when_cursor_is_leading_column(self, impl, logger):
        c = self._make_cursor(_show_index_rows(("idx_created_at", "created_at", 1)))
        assert impl.find_index_for_cursor(c, "mydb", "message", "created_at", logger) == "idx_created_at"

    def test_returns_none_when_cursor_is_not_leading_column(self, impl, logger):
        # Composite index (user_id, created_at) — can't use for WHERE on created_at alone
        c = self._make_cursor(
            _show_index_rows(
                ("idx_composite", "user_id", 1),
                ("idx_composite", "created_at", 2),
            )
        )
        assert impl.find_index_for_cursor(c, "mydb", "message", "created_at", logger) is None

    def test_returns_none_when_no_index_mentions_cursor(self, impl, logger):
        c = self._make_cursor(_show_index_rows(("PRIMARY", "id", 1)))
        assert impl.find_index_for_cursor(c, "mydb", "message", "created_at", logger) is None

    def test_returns_first_matching_index_among_several(self, impl, logger):
        c = self._make_cursor(
            _show_index_rows(
                ("idx_a", "created_at", 1),
                ("idx_b", "created_at", 1),
            )
        )
        assert impl.find_index_for_cursor(c, "mydb", "message", "created_at", logger) == "idx_a"

    def test_returns_none_on_query_failure(self, impl, logger):
        c = MagicMock()
        c.execute.side_effect = Exception("SHOW INDEX failed")
        assert impl.find_index_for_cursor(c, "mydb", "message", "created_at", logger) is None

    def test_returns_none_on_unexpected_columns(self, impl, cursor, logger):
        cursor.description = [("foo",), ("bar",)]
        cursor.fetchall.return_value = []
        assert impl.find_index_for_cursor(cursor, "db", "t", "x", logger) is None

    def test_rejects_malformed_schema_or_table(self, impl, cursor, logger):
        # `SHOW INDEX FROM ...` has no parameterized form, so we MUST reject
        # malformed names before building the query.
        assert impl.find_index_for_cursor(cursor, "bad;schema", "t", "x", logger) is None


class TestExplainQuery:
    def test_prefixes_with_explain(self, impl, cursor, logger):
        cursor.fetchall.return_value = []
        cursor.description = []
        impl.explain_query(cursor, "SELECT 1", {}, logger)
        sql, _ = cursor.execute.call_args.args
        assert sql.startswith("EXPLAIN ")

    def test_swallows_exceptions(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("boom")
        # Must not raise — diagnostic-only.
        impl.explain_query(cursor, "SELECT 1", {}, logger)

    def test_does_not_capture_exceptions(self, impl, cursor, logger, mocker):
        # EXPLAIN is best-effort diagnostics — a failure (e.g. MySQL 1345 when
        # EXPLAINing a view whose underlying tables the user can't SHOW VIEW on)
        # never affects the sync, so it must not be reported to error tracking.
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.capture_exception"
        )
        cursor.execute.side_effect = pymysql.err.OperationalError(
            1345, "EXPLAIN/SHOW can not be issued; lacking privileges for underlying table"
        )
        impl.explain_query(cursor, "SELECT 1", {}, logger)
        capture.assert_not_called()


class TestCheckKeysetPagePlan:
    @staticmethod
    def _explain(cursor, **plan):
        row = {"key": None, "type": "ALL", "rows": 1, "Extra": "", **plan}
        cursor.description = [(name,) for name in row]
        cursor.fetchall.return_value = [tuple(row.values())]

    @pytest.mark.parametrize(
        "plan,warns",
        [
            ({"key": "PRIMARY", "type": "range", "Extra": "Using where"}, False),
            ({"key": "PRIMARY", "type": "range", "Extra": ""}, False),
            # A row filter pulled the optimizer onto a secondary index, so the page can't read in
            # key order and sorts the whole matched set — per page.
            ({"key": "idx_status", "type": "ref", "Extra": "Using where; Using filesort"}, True),
            # Right index, but still sorting: the ORDER BY isn't being served by the scan.
            ({"key": "PRIMARY", "type": "range", "Extra": "Using filesort"}, True),
            ({"key": "PRIMARY", "type": "range", "Extra": "Using temporary"}, True),
            ({"key": None, "type": "ALL", "Extra": ""}, True),
        ],
    )
    def test_warns_only_when_the_page_is_not_a_primary_key_scan(self, impl, cursor, logger, plan, warns):
        self._explain(cursor, **plan)

        impl.check_keyset_page_plan(cursor, SafeSQL(sql="SELECT 1", params={}), logger)

        assert logger.warning.called is warns

    def test_swallows_explain_failure(self, impl, cursor, logger):
        # Diagnostics must never fail the page that follows.
        cursor.execute.side_effect = pymysql.err.OperationalError(1345, "lacking privileges")

        impl.check_keyset_page_plan(cursor, SafeSQL(sql="SELECT 1", params={}), logger)

        assert logger.warning.called is False


class TestSafetyContract:
    """Verifies that driver-specific metadata queries never splice untrusted identifiers into SQL."""

    def test_quoter_rejects_bad_identifiers(self):
        # _sanitize_identifier wraps InvalidIdentifierError → ValueError for
        # back-compat with semgrep rules keyed on the legacy message shape.
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            _sanitize_identifier("bad;id")

    @pytest.mark.parametrize("ident", ["users", "my_table", "$col", "851", "db@prod"])
    def test_quoter_accepts_common_identifier_shapes(self, ident):
        assert _sanitize_identifier(ident).startswith("`")


# ---------------------------------------------------------------------------
# End-to-end build_pipeline — wired through MySQLImplementation
# ---------------------------------------------------------------------------


@pytest.fixture
def build_pipeline_mocks(mocker):
    """Patch the pymysql connection + per-cursor metadata methods on MySQLImplementation
    so `build_pipeline` can run end-to-end without a real MySQL server.

    A connection is opened twice: once for the metadata pass inside
    `build_pipeline`, and once inside `get_rows()` for the streaming
    connection we care about testing.
    """
    fake_table = Table(
        name="messages",
        parents=("mydb",),
        columns=[MySQLColumn(name="id", data_type="int", column_type="int", nullable=False)],
    )
    mocker.patch.object(MySQLImplementation, "get_table_metadata", return_value=fake_table)
    mocker.patch.object(MySQLImplementation, "get_primary_keys_for_table", return_value=["id"])
    mocker.patch.object(MySQLImplementation, "get_rows_to_sync", return_value=0)
    mocker.patch.object(MySQLImplementation, "get_chunk_size", return_value=1000)
    mocker.patch.object(MySQLImplementation, "get_partition_settings", return_value=None)
    mocker.patch.object(MySQLImplementation, "explain_query")

    setup_cursor = MagicMock()
    setup_cursor.__enter__.return_value = setup_cursor

    ss_cursor = MagicMock()
    ss_cursor.__enter__.return_value = ss_cursor
    ss_cursor.description = [("id",)]
    ss_cursor.fetchmany.return_value = []

    metadata_cursor = MagicMock()
    metadata_cursor.__enter__.return_value = metadata_cursor

    # connection.cursor() is called 3 times total: once for metadata (no args),
    # once for the SET SESSION setup on the streaming connection (no args),
    # and once with SSCursor for the streaming query.
    state = {"metadata_done": False}

    def cursor_factory(*args, **kwargs):
        if args or kwargs:
            return ss_cursor
        if not state["metadata_done"]:
            state["metadata_done"] = True
            return metadata_cursor
        return setup_cursor

    mock_connection = MagicMock()
    mock_connection.__enter__.return_value = mock_connection
    mock_connection.cursor.side_effect = cursor_factory

    mock_connect = mocker.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
        return_value=mock_connection,
    )
    return mock_connect, setup_cursor, ss_cursor


def _drain_source():
    source = MySQLImplementation().build_pipeline(_make_config(), _make_inputs())
    list(source.items())  # type: ignore[arg-type]  # MySQL source is always sync


class TestKeysetReadPath:
    @pytest.fixture
    def keyset_mocks(self, mocker):
        """Drive the keyset branch of `build_pipeline` without a real MySQL server."""
        fake_table = Table(
            name="messages",
            parents=("mydb",),
            columns=[MySQLColumn(name="id", data_type="int", column_type="int", nullable=False)],
        )
        mocker.patch.object(MySQLImplementation, "get_table_metadata", return_value=fake_table)
        mocker.patch.object(MySQLImplementation, "get_primary_keys_for_table", return_value=["id"])
        mocker.patch.object(MySQLImplementation, "get_rows_to_sync", return_value=0)
        mocker.patch.object(MySQLImplementation, "get_chunk_size", return_value=2)
        mocker.patch.object(MySQLImplementation, "get_partition_settings", return_value=None)
        mocker.patch.object(MySQLImplementation, "explain_query")
        plan_check = mocker.patch.object(MySQLImplementation, "check_keyset_page_plan")

        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.description = [("id",)]
        # A full page, then a short one that ends the walk.
        cursor.fetchall.side_effect = [[(1,), (2,)], [(3,)]]

        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.cursor.return_value = cursor

        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            return_value=connection,
        )
        return mock_connect, cursor, plan_check

    @staticmethod
    def _keyset_source(manager, **inputs):
        source = MySQLImplementation().build_pipeline(
            _make_config(), _make_inputs(**inputs), resumable_source_manager=manager
        )
        assert source.supports_resume is True
        return source

    @classmethod
    def _drain_keyset(cls, manager):
        # The keyset MySQL source always yields a sync generator of Arrow tables.
        return list(cast(Generator, cls._keyset_source(manager).items()))

    @staticmethod
    def _fake_manager():
        manager = MagicMock()
        manager.can_resume.return_value = False
        return manager

    def test_pages_read_with_autocommit(self, keyset_mocks):
        # Without autocommit every page shares one read view, so the load holds undo history and a
        # metadata lock on the source for its whole duration — the thing keyset paging exists to avoid.
        mock_connect, _, _ = keyset_mocks

        self._drain_keyset(self._fake_manager())

        read_connects = [call for call in mock_connect.call_args_list if call.kwargs.get("autocommit")]
        assert len(read_connects) == 1

    def test_plan_is_checked_on_the_first_seeking_page(self, keyset_mocks):
        # Page 1 has no `pk >` predicate, so its plan says nothing about how the walk behaves.
        _, _, plan_check = keyset_mocks

        self._drain_keyset(self._fake_manager())

        assert plan_check.call_count == 1
        checked_sql = plan_check.call_args.args[1]
        assert "keyset_value" in checked_sql.params

    def test_checkpoints_each_page_and_clears_once_the_table_is_walked(self, keyset_mocks):
        manager = self._fake_manager()

        self._drain_keyset(manager)

        assert [call.args[0].last_key for call in manager.save_state.call_args_list] == [2, 3]
        # The walk finished, so the next scheduled sync must start from the top, not mid-table.
        manager.clear_state.assert_called_once()

    def test_abandoned_walk_keeps_its_checkpoint(self, keyset_mocks):
        # A draining worker stops consuming mid-table: the checkpoint has to survive so the next pod
        # resumes from it instead of restarting the load from row 0.
        manager = self._fake_manager()
        items = cast(Generator, self._keyset_source(manager).items())

        next(items)
        next(items)
        items.close()

        assert manager.save_state.call_count == 1
        manager.clear_state.assert_not_called()

    def test_a_worker_death_halves_the_pages(self, keyset_mocks):
        _, cursor, _ = keyset_mocks
        cursor.fetchall.side_effect = [[(1,)], []]

        list(cast(Generator, self._keyset_source(self._fake_manager(), worker_deaths=1).items()))

        assert "LIMIT 1" in cursor.execute.call_args_list[0].args[0]

    def test_resumes_from_the_persisted_checkpoint(self, keyset_mocks):
        manager = self._fake_manager()
        manager.can_resume.return_value = True
        manager.load_state.return_value = KeysetResumeState(last_key=7)

        self._drain_keyset(manager)

        _, cursor, _ = keyset_mocks
        first_page_params = cursor.execute.call_args_list[0].args[1]
        assert first_page_params["keyset_value"] == 7

    def test_inferred_id_key_stays_on_the_streaming_path(self, keyset_mocks, mocker):
        """A keyless table falls back to whatever `id` column it has, which may be nullable.

        `WHERE id > :last` can't advance past a NULL — the next page would drop the predicate and
        re-read the same rows — so an undeclared key keeps the streaming cursor and reports itself
        non-resumable instead.
        """
        mocker.patch.object(MySQLImplementation, "get_primary_keys_for_table", return_value=None)

        source = MySQLImplementation().build_pipeline(
            _make_config(), _make_inputs(), resumable_source_manager=self._fake_manager()
        )

        assert source.supports_resume is False

    @pytest.mark.parametrize(
        "incremental,has_manager,expected_ascending,expected_resume",
        [
            pytest.param(True, False, True, False, id="incremental_streaming"),
            pytest.param(True, True, True, False, id="incremental_streaming_with_manager"),
            pytest.param(False, False, False, False, id="full_refresh_streaming"),
            pytest.param(False, True, False, True, id="full_refresh_keyset"),
        ],
    )
    def test_only_the_incremental_streaming_read_claims_ascending_order(
        self, keyset_mocks, incremental: bool, has_manager: bool, expected_ascending: bool, expected_resume: bool
    ):
        inputs = _make_inputs(
            should_use_incremental_field=incremental,
            incremental_field="id" if incremental else None,
            incremental_field_type=IncrementalFieldType.Integer if incremental else None,
        )

        source = MySQLImplementation().build_pipeline(
            _make_config(), inputs, resumable_source_manager=self._fake_manager() if has_manager else None
        )

        assert (source.sort_mode, source.supports_resume) == (
            "asc" if expected_ascending else None,
            expected_resume,
        )


class TestBuildPipelineSourceLocation:
    def test_uses_schema_metadata_when_schema_is_blank(self, build_pipeline_mocks):
        source = MySQLImplementation().build_pipeline(
            _make_config(schema=""),
            _make_inputs(
                schema_name="analytics.users",
                schema_metadata={"source_schema": "analytics", "source_table_name": "users"},
            ),
        )

        assert source.name == "analytics_users"
        assert cast(MagicMock, MySQLImplementation.get_primary_keys_for_table).call_args.args[-2:] == (
            "analytics",
            "users",
        )
        assert cast(MagicMock, MySQLImplementation.get_table_metadata).call_args.args[-2:] == ("analytics", "users")


class TestStreamingConnectionTimeouts:
    def test_read_timeout_is_passed_to_streaming_connection(self, build_pipeline_mocks):
        mock_connect, _, _ = build_pipeline_mocks
        _drain_source()
        streaming_kwargs = mock_connect.call_args_list[1].kwargs
        assert streaming_kwargs["read_timeout"] == STATEMENT_TIMEOUT_SECONDS

    def test_metadata_connection_has_a_read_timeout(self, build_pipeline_mocks):
        mock_connect, _, _ = build_pipeline_mocks
        _drain_source()
        assert mock_connect.call_args_list[0].kwargs["read_timeout"] == METADATA_READ_TIMEOUT_SECONDS

    def test_every_connection_limits_the_connect_and_the_write(self, build_pipeline_mocks):
        mock_connect, _, _ = build_pipeline_mocks
        _drain_source()
        for call in mock_connect.call_args_list:
            assert call.kwargs["connect_timeout"] == CONNECT_TIMEOUT_SECONDS
            assert call.kwargs["write_timeout"] == WRITE_TIMEOUT_SECONDS

    @pytest.mark.parametrize(
        "read_timeout, handshake_read_timeout",
        [(STATEMENT_TIMEOUT_SECONDS, HANDSHAKE_READ_TIMEOUT_SECONDS), (20, 20)],
        ids=["slow_query_limit_is_not_used_for_the_login", "a_shorter_limit_is_kept"],
    )
    def test_handshake_has_its_own_read_timeout(self, mocker, read_timeout, handshake_read_timeout):
        # A server that accepts the socket and never sends its greeting is retried as a transient
        # drop, so with the query limit each of those attempts waited 10 minutes.
        during_handshake: list[float] = []

        def fake_connect(self, sock=None):
            during_handshake.append(self._read_timeout)
            self._sock = sock

        mocker.patch.object(pymysql.Connection, "connect", fake_connect)
        sock = MagicMock()
        connection = _SourceConnection(defer_connect=True, read_timeout=read_timeout)

        connection.connect(sock)

        assert during_handshake == [handshake_read_timeout]
        assert connection._read_timeout == read_timeout  # type: ignore[attr-defined]
        sock.setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    def test_connection_setup_queries_use_the_configured_read_timeout(self, mocker):
        # pymysql sends SET NAMES, `init_command` and the autocommit setup inside `connect`, after the login.
        seen: dict[str, float] = {}

        def fake_get_server_information(self):
            seen["greeting"] = self._read_timeout

        def fake_request_authentication(self):
            seen["login"] = self._read_timeout

        def fake_connect(self, sock=None):
            self._sock = sock
            self._get_server_information()
            self._request_authentication()
            seen["setup_queries"] = self._read_timeout

        mocker.patch.object(pymysql.Connection, "connect", fake_connect)
        mocker.patch.object(pymysql.Connection, "_get_server_information", fake_get_server_information)
        mocker.patch.object(pymysql.Connection, "_request_authentication", fake_request_authentication)
        connection = _SourceConnection(defer_connect=True, read_timeout=STATEMENT_TIMEOUT_SECONDS)

        connection.connect(MagicMock())

        assert seen == {
            "greeting": HANDSHAKE_READ_TIMEOUT_SECONDS,
            "login": HANDSHAKE_READ_TIMEOUT_SECONDS,
            "setup_queries": STATEMENT_TIMEOUT_SECONDS,
        }

    @pytest.mark.parametrize(
        "error, kept_out_of_error_tracking",
        [
            # pymysql's wording when a socket read reaches `read_timeout`.
            (pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query (timed out)"), True),
            # pymysql's wording when a socket write reaches `write_timeout`.
            (pymysql.err.OperationalError(2006, "MySQL server has gone away (TimeoutError('timed out'))"), False),
        ],
        ids=["read_timeout", "write_timeout"],
    )
    def test_driver_timeout_is_retryable(self, error, kept_out_of_error_tracking):
        source = MySQLSource()
        assert error_message_matches(str(error), source.get_retryable_errors()) is kept_out_of_error_tracking
        assert not error_message_matches(str(error), {**Any_Source_Errors, **source.get_non_retryable_errors()})

    def test_set_session_timeouts_are_executed(self, build_pipeline_mocks):
        _, setup_cursor, _ = build_pipeline_mocks
        _drain_source()
        executed = [c.args[0] for c in setup_cursor.execute.call_args_list if c.args]
        set_session = next((sql for sql in executed if "SET SESSION" in sql), None)
        assert set_session is not None
        assert f"net_write_timeout = {STATEMENT_TIMEOUT_SECONDS}" in set_session
        assert f"net_read_timeout = {STATEMENT_TIMEOUT_SECONDS}" in set_session

    def test_sync_continues_when_set_session_raises(self, build_pipeline_mocks):
        _, setup_cursor, ss_cursor = build_pipeline_mocks
        setup_cursor.execute.side_effect = Exception("SET SESSION denied")

        _drain_source()

        assert ss_cursor.execute.called


class TestReleaseStreamingCursor:
    def test_detaches_cursor_without_closing(self):
        cursor = MagicMock()
        _release_streaming_cursor(cursor)
        assert cursor.connection is None
        cursor.close.assert_not_called()


class TestStreamingCursorTeardown:
    """The streaming SSCursor must be torn down without draining its unbuffered
    result set, so an early exit can't resurface a lost-connection error over
    the real reason iteration stopped."""

    def test_early_close_does_not_drain_or_raise(self, build_pipeline_mocks):
        _, _, ss_cursor = build_pipeline_mocks
        # Every fetch returns a row, so the generator stays suspended at a yield
        # until we close it — mimicking a sync cancelled mid-stream.
        ss_cursor.fetchmany.return_value = [(1,)]
        ss_cursor.close.side_effect = pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")

        source = MySQLImplementation().build_pipeline(_make_config(), _make_inputs())
        # MySQL source is always sync, so items() yields a plain generator.
        rows = cast(Generator, source.items())
        next(rows)  # pull the first batch, suspend at the yield

        # A cancelled activity closes the generator early — this must not raise.
        rows.close()

        ss_cursor.close.assert_not_called()
        assert ss_cursor.connection is None

    def test_midstream_error_propagates_without_draining(self, build_pipeline_mocks):
        _, _, ss_cursor = build_pipeline_mocks
        # First fetch yields a batch, the second loses the connection mid-stream.
        ss_cursor.fetchmany.side_effect = [
            [(1,)],
            pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"),
        ]
        ss_cursor.close.side_effect = AssertionError("cursor must not be drained on teardown")

        source = MySQLImplementation().build_pipeline(_make_config(), _make_inputs())
        with pytest.raises(pymysql.err.OperationalError):
            list(source.items())  # type: ignore[arg-type]  # MySQL source is always sync

        ss_cursor.close.assert_not_called()
        assert ss_cursor.connection is None


class TestStreamingReopensDroppedConnection:
    """A transient drop during the best-effort pre-stream setup (SET SESSION / EXPLAIN)
    force-closes the socket. The streaming query must reopen it, otherwise the execute
    runs on a dead socket and surfaces pymysql's opaque, unactionable
    `InterfaceError(0, '')` instead of recovering from the blip."""

    def test_reopens_when_preamble_dropped_the_connection(self, build_pipeline_mocks):
        mock_connect, _, ss_cursor = build_pipeline_mocks
        mock_connection = mock_connect.return_value
        mock_connection.open = False

        _drain_source()

        mock_connection.connect.assert_called_once()
        assert ss_cursor.execute.called

    def test_does_not_reopen_a_live_connection(self, build_pipeline_mocks):
        mock_connect, _, ss_cursor = build_pipeline_mocks
        mock_connection = mock_connect.return_value
        mock_connection.open = True

        _drain_source()

        mock_connection.connect.assert_not_called()
        assert ss_cursor.execute.called


class TestUnavoidableFilesortFallback:
    """A bad-plan 2013 that the FORCE INDEX fallback can't dodge — no usable index on the
    incremental field — is deterministic, so it must fail non-retryably instead of looping."""

    def test_lost_connection_with_no_usable_index_is_non_retryable(self, build_pipeline_mocks, mocker):
        _, _, ss_cursor = build_pipeline_mocks
        # The streaming query dies with a bad-plan 2013 before any row streams...
        ss_cursor.execute.side_effect = pymysql.err.OperationalError(
            2013, "Lost connection to MySQL server during query"
        )
        # ...and the incremental field has no index to force, so the sort can't be avoided.
        mocker.patch.object(MySQLImplementation, "find_index_for_cursor", return_value=None)

        source = MySQLImplementation().build_pipeline(
            _make_config(),
            _make_inputs(
                should_use_incremental_field=True,
                incremental_field="created_at",
                incremental_field_type=IncrementalFieldType.DateTime,
            ),
        )
        with pytest.raises(MySQLUnavoidableFilesortError):
            list(source.items())  # type: ignore[arg-type]  # MySQL source is always sync

        # The raised marker is classified non-retryable, so the schema is paused, not looped.
        non_retryable = MySQLSource().get_non_retryable_errors()
        assert any(pattern in UNAVOIDABLE_FILESORT_LOST_CONNECTION_ERROR for pattern in non_retryable.keys())


class TestStreamingSchemaDrift:
    """Schema discovery can find columns the streaming read no longer returns — a column
    dropped at the source, or the table recreated narrower, between discovery and the read.
    The batch must still build against the columns the query actually returned, instead of
    raising pyarrow's `from_pydict` KeyError ("The passed mapping doesn't contain ... field(s)")."""

    def test_read_returning_a_subset_of_discovered_columns_builds(self, build_pipeline_mocks, mocker):
        _, _, ss_cursor = build_pipeline_mocks
        # Discovery finds three columns...
        wide_table = Table(
            name="messages",
            parents=("mydb",),
            columns=[
                MySQLColumn(name="id", data_type="int", column_type="int", nullable=False),
                MySQLColumn(name="text", data_type="text", column_type="text", nullable=True),
                MySQLColumn(name="provider", data_type="varchar", column_type="varchar", nullable=True),
            ],
        )
        mocker.patch.object(MySQLImplementation, "get_table_metadata", return_value=wide_table)
        # ...but the streaming read only returns `id`.
        ss_cursor.description = [("id",)]
        ss_cursor.fetchmany.side_effect = [[(1,)], []]

        source = MySQLImplementation().build_pipeline(_make_config(), _make_inputs())
        batches = list(cast(Generator, source.items()))

        assert len(batches) == 1
        assert batches[0].column_names == ["id"]


class TestIsBadPlanError:
    def test_matches_error_2013(self):
        assert _is_bad_plan_error(pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"))

    def test_matches_error_1038_out_of_sort_memory(self):
        # Out of sort memory is the same bad plan (filesort over the incremental
        # field) seen from the other side — the FORCE INDEX fallback resolves it.
        assert _is_bad_plan_error(
            pymysql.err.OperationalError(1038, "Out of sort memory, consider increasing server sort buffer size")
        )

    def test_matches_error_3024_query_execution_time_exceeded(self):
        # The server's own max_execution_time cap killing the query is a third
        # symptom of the same full-scan-and-filesort plan — the FORCE INDEX
        # fallback resolves it too.
        assert _is_bad_plan_error(
            pymysql.err.OperationalError(
                3024, "Query execution was interrupted, maximum statement execution time exceeded"
            )
        )

    def test_matches_error_1969_max_statement_time_exceeded(self):
        # MariaDB's max_statement_time cap killing the query is a fourth symptom
        # of the same full-scan-and-filesort plan — the FORCE INDEX fallback
        # resolves it too.
        assert _is_bad_plan_error(
            pymysql.err.OperationalError(1969, "Query execution was interrupted (max_statement_time exceeded)")
        )

    @pytest.mark.parametrize(
        "code,message",
        [
            (2003, "Can't connect to MySQL server"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_bad_plan_error(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_bad_plan_error(pymysql.err.OperationalError())


class TestIsTransientConnectDrop:
    @pytest.mark.parametrize(
        "message",
        [
            "Lost connection to MySQL server during query",
            "Lost connection to MySQL server during query ([Errno 104] Connection reset by peer)",
        ],
    )
    def test_matches_lost_connection(self, message):
        assert _is_transient_connect_drop(pymysql.err.OperationalError(2013, message))

    def test_does_not_match_ssl_version_mismatch(self):
        # SSL wrong-version arrives wrapped in 2013 but is a deterministic config error
        # (already non-retryable) — retrying just delays the friendly message.
        assert not _is_transient_connect_drop(
            pymysql.err.OperationalError(
                2013,
                "Lost connection to MySQL server during query "
                "([SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:2657))",
            )
        )

    def test_does_not_match_proxy_backend_connection_refused(self):
        # A proxy (e.g. ProxySQL) relays its own ECONNREFUSED reaching its backend as a genuine
        # 2013 error packet. It's a deterministic config error (the backend is down or
        # misconfigured), not a self-healing mid-handshake drop, so retrying it in-process just
        # delays the friendly non-retryable message.
        assert not _is_transient_connect_drop(
            pymysql.err.OperationalError(2013, _PROXY_BACKEND_CONNECTION_REFUSED_ERROR)
        )

    @pytest.mark.parametrize(
        "message",
        [
            # The peer aborted the TLS handshake with an unexpected read EOF.
            "Can't connect to MySQL server on 'db.example.com' "
            "([SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1032))",
            # The `SSLZeroReturnError` rendering of the same peer-closed-the-TLS-connection drop.
            "Can't connect to MySQL server on 'db.example.com' (TLS/SSL connection has been closed (EOF) (_ssl.c:1032))",
            # A raw socket close (TCP RST/FIN) mid-handshake, with unread bytes still buffered.
            "Can't connect to MySQL server on 'db.example.com' "
            "(Closed before TLS handshake with data in recv buffer. (_ssl.c:1032))",
        ],
    )
    def test_matches_ssl_peer_close_on_connect(self, message):
        # pymysql wraps an SSL peer-close mid-handshake as the 2003 connect failure. A transient
        # drop (overloaded server, proxy idle cull, failover) — the in-process retry must catch it
        # instead of letting the first blip surface as the non-retryable "Can't connect" config error.
        assert _is_transient_connect_drop(pymysql.err.OperationalError(2003, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            # The generic 2003 (wrong host/port, firewall) is a deterministic config error and
            # stays non-retryable — only the SSL unexpected-EOF flavour above is transient.
            (2003, "Can't connect to MySQL server on 'db.example.com'"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_transient_connect_drop(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_connect_drop(pymysql.err.OperationalError())


class TestIsTransientConnectGoneAway:
    @pytest.mark.parametrize(
        "message",
        [
            "MySQL server has gone away (ConnectionResetError(104, 'Connection reset by peer'))",
            "MySQL server has gone away (BrokenPipeError(32, 'Broken pipe'))",
        ],
    )
    def test_matches_server_gone_away(self, message):
        # The server reset the socket mid-handshake — the write-side sibling of the 2013 read-side
        # drop, transient, so the in-process retry must catch it instead of surfacing it as noise.
        assert _is_transient_connect_gone_away(pymysql.err.OperationalError(2006, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            (2013, "Lost connection to MySQL server during query"),
            (2003, "Can't connect to MySQL server on 'db.example.com'"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_transient_connect_gone_away(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_connect_gone_away(pymysql.err.OperationalError())


class TestIsTransientConnectTimeout:
    @pytest.mark.parametrize(
        "message",
        [
            "Can't connect to MySQL server on 'gcp.connect.psdb.cloud' (timed out)",
            "Can't connect to MySQL server on 'db.example.com' ([Errno 110] Connection timed out)",
        ],
    )
    def test_matches_connect_timeout(self, message):
        assert _is_transient_connect_timeout(pymysql.err.OperationalError(2003, message))

    @pytest.mark.parametrize(
        "message",
        [
            # Refused connection and failed DNS lookup are also 2003 but deterministic
            # host/port misconfig — they must stay non-retryable, not be absorbed here.
            "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)",
            "Can't connect to MySQL server on 'nope.example.com' ([Errno -2] Name or service not known)",
        ],
    )
    def test_does_not_match_non_timeout_connect_errors(self, message):
        assert not _is_transient_connect_timeout(pymysql.err.OperationalError(2003, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            (2013, "Lost connection to MySQL server during query"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_transient_connect_timeout(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_connect_timeout(pymysql.err.OperationalError())


class TestIsTransientConnectDnsFailure:
    def test_matches_temporary_name_resolution_failure(self):
        # glibc EAI_AGAIN — a transient resolver blip that a fresh attempt recovers from, so it must
        # be retried in-process rather than surfacing as the non-retryable "Can't connect" config error.
        assert _is_transient_connect_dns_failure(
            pymysql.err.OperationalError(
                2003,
                "Can't connect to MySQL server on 'db.example.com' ([Errno -3] Temporary failure in name resolution)",
            )
        )

    @pytest.mark.parametrize(
        "message",
        [
            # EAI_NONAME — the host genuinely doesn't resolve; a deterministic config error that must
            # stay non-retryable rather than being absorbed as a transient blip here.
            "Can't connect to MySQL server on 'nope.example.com' ([Errno -2] Name or service not known)",
            "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)",
        ],
    )
    def test_does_not_match_permanent_connect_errors(self, message):
        assert not _is_transient_connect_dns_failure(pymysql.err.OperationalError(2003, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            (2013, "Lost connection to MySQL server during query"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_transient_connect_dns_failure(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_connect_dns_failure(pymysql.err.OperationalError())


class TestIsTransientConnectReset:
    def test_matches_connection_reset_on_connect(self):
        # ECONNRESET at connect time — the peer sent a RST mid-connect (an overloaded server, or a
        # TCP proxy that accepts then resets while its backend is down). A transient blip that must
        # be retried in-process rather than surfacing as the non-retryable "Can't connect" config error.
        assert _is_transient_connect_reset(
            pymysql.err.OperationalError(
                2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 104] Connection reset by peer)"
            )
        )

    @pytest.mark.parametrize(
        "message",
        [
            # Refused connection and failed DNS lookup are also 2003 but deterministic host/port
            # misconfig — they must stay non-retryable, not be absorbed here.
            "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)",
            "Can't connect to MySQL server on 'nope.example.com' ([Errno -2] Name or service not known)",
        ],
    )
    def test_does_not_match_permanent_connect_errors(self, message):
        assert not _is_transient_connect_reset(pymysql.err.OperationalError(2003, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            (2013, "Lost connection to MySQL server during query"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_transient_connect_reset(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_connect_reset(pymysql.err.OperationalError())


class TestIsTransientConnectBrokenPipe:
    def test_matches_broken_pipe_on_connect(self):
        # EPIPE at connect time — a write to an already-closed socket (e.g. sending the auth
        # packet through a proxy that cycled its backend). A transient blip that must be retried
        # in-process rather than surfacing as the non-retryable "Can't connect" config error.
        assert _is_transient_connect_broken_pipe(
            pymysql.err.OperationalError(
                2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 32] Broken pipe)"
            )
        )

    @pytest.mark.parametrize(
        "message",
        [
            # Refused connection and failed DNS lookup are also 2003 but deterministic host/port
            # misconfig — they must stay non-retryable, not be absorbed here.
            "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)",
            "Can't connect to MySQL server on 'nope.example.com' ([Errno -2] Name or service not known)",
        ],
    )
    def test_does_not_match_permanent_connect_errors(self, message):
        assert not _is_transient_connect_broken_pipe(pymysql.err.OperationalError(2003, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            (2013, "Lost connection to MySQL server during query"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_error_codes(self, code, message):
        assert not _is_transient_connect_broken_pipe(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_connect_broken_pipe(pymysql.err.OperationalError())


class TestIsTransientPacketSequenceError:
    @pytest.mark.parametrize(
        "message",
        [
            "Packet sequence number wrong - got 2 expected 3",
            "Packet sequence number wrong - got 0 expected 1",
        ],
    )
    def test_matches_packet_sequence_error(self, message):
        assert _is_transient_packet_sequence_error(pymysql.err.InternalError(message))

    def test_does_not_match_other_internal_error(self):
        assert not _is_transient_packet_sequence_error(pymysql.err.InternalError("some other internal error"))

    def test_does_not_match_operational_error(self):
        # The packet-sequence error is an `InternalError`; a 2013 drop is an `OperationalError`
        # handled by `_is_transient_connect_drop`, so this predicate must not also claim it.
        assert not _is_transient_packet_sequence_error(
            pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")
        )

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_packet_sequence_error(pymysql.err.InternalError())


class TestIsTransientVitessDialTimeout:
    @pytest.mark.parametrize(
        "message",
        [
            # The shape a Vitess/PlanetScale vtgate surfaces at connect time when it can't dial the
            # backend tablet in time — the tablet address, attempt count, and reqid all vary, the
            # Go `dial tcp ... connection timed out` signature is the stable signal.
            "internal connection error: dial tcp 10.0.0.1:8083: connect: connection timed out, "
            "after 1 attempts, reqid=csYTzBMNB2hB8111yzcg4A",
            "internal connection error: dial tcp 192.0.2.5:3306: connect: connection timed out",
        ],
    )
    def test_matches_dial_timeout(self, message):
        assert _is_transient_vitess_dial_timeout(pymysql.err.OperationalError(1815, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            # A refused dial returns immediately and is more often a persistent config problem, so
            # it must not be absorbed here — only the timeout flavour above is treated as transient.
            (1815, "internal connection error: dial tcp 10.0.0.1:8083: connect: connection refused"),
            # Config/credential errors stay untouched, even when they mention a timeout.
            (2003, "Can't connect to MySQL server on 'db.example.com' (timed out)"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_non_dial_timeout_errors(self, code, message):
        assert not _is_transient_vitess_dial_timeout(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_vitess_dial_timeout(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_vitess_dial_timeout(ValueError("dial tcp 10.0.0.1: connection timed out"))


class TestIsTransientVitessNoEndpoints:
    @pytest.mark.parametrize(
        "message",
        [
            # The shape a Vitess/PlanetScale vtgate surfaces when it has zero serving tablet
            # endpoints for the target — the attempt count and reqid both vary, the stable signal
            # is the "vtgate connection error: no endpoints" phrase.
            "unavailable: vtgate connection error: no endpoints, after 1 attempts, reqid=csYTzBMNB2hB8111yzcg4A",
            "unavailable: vtgate connection error: no endpoints",
        ],
    )
    def test_matches_no_endpoints(self, message):
        assert _is_transient_vitess_no_endpoints(pymysql.err.OperationalError(1105, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            # A different 1105 payload must not be absorbed by this predicate.
            (1105, "unknown: target: keyspace.-.primary: code = Unavailable"),
            (2003, "Can't connect to MySQL server on 'db.example.com' (timed out)"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_errors(self, code, message):
        assert not _is_transient_vitess_no_endpoints(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_vitess_no_endpoints(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_vitess_no_endpoints(ValueError("vtgate connection error: no endpoints"))


class TestIsTransientTooManyConnections:
    def test_matches_too_many_connections(self):
        assert _is_transient_too_many_connections(pymysql.err.OperationalError(1040, "Too many connections"))

    @pytest.mark.parametrize(
        "code,message",
        [
            (2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_codes(self, code, message):
        assert not _is_transient_too_many_connections(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_too_many_connections(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_too_many_connections(pymysql.err.InternalError(1040, "Too many connections"))


class TestIsTransientCantCreateThread:
    def test_matches_cant_create_thread(self):
        assert _is_transient_cant_create_thread(
            pymysql.err.OperationalError(
                1135, 'Can\'t create a new thread (errno 11 "Resource temporarily unavailable")'
            )
        )

    @pytest.mark.parametrize(
        "code,message",
        [
            (2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)"),
            (1040, "Too many connections"),
        ],
    )
    def test_does_not_match_other_codes(self, code, message):
        assert not _is_transient_cant_create_thread(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_cant_create_thread(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_cant_create_thread(
            pymysql.err.InternalError(1135, 'Can\'t create a new thread (errno 11 "Resource temporarily unavailable")')
        )


class TestConnectTransientRetry:
    @pytest.mark.parametrize(
        "fail_count,expected_sleeps",
        [
            # A single blip recovers on the second attempt.
            (1, [2]),
            # A drop that recovers on the 4th attempt — past the old 3-attempt window — must still
            # be absorbed in-process rather than surfacing as error-tracking noise.
            (3, [2, 4, 6]),
        ],
    )
    def test_retries_transient_drop_then_succeeds(self, mocker, fail_count, expected_sleeps):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        drop = pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[drop] * fail_count + [conn],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == fail_count + 1
        assert [c.args[0] for c in sleep.call_args_list] == expected_sleeps

    def test_retries_ssl_unexpected_eof_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        drop = pymysql.err.OperationalError(
            2003,
            "Can't connect to MySQL server on 'db.example.com' "
            "([SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1032))",
        )
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[drop, conn],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_connection_reset_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(
                    2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 104] Connection reset by peer)"
                ),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_server_gone_away_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(
                    2006, "MySQL server has gone away (ConnectionResetError(104, 'Connection reset by peer'))"
                ),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_connect_timeout_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(2003, "Can't connect to MySQL server on 'host' (timed out)"),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_dns_temporary_failure_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(
                    2003,
                    "Can't connect to MySQL server on 'db.example.com' "
                    "([Errno -3] Temporary failure in name resolution)",
                ),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_vitess_dial_timeout_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(
                    1815,
                    "internal connection error: dial tcp 10.0.0.1:8083: connect: connection timed out, "
                    "after 1 attempts, reqid=csYTzBMNB2hB8111yzcg4A",
                ),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_too_many_connections_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[pymysql.err.OperationalError(1040, "Too many connections"), conn],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_cant_create_thread_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(
                    1135, 'Can\'t create a new thread (errno 11 "Resource temporarily unavailable")'
                ),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_packet_sequence_error_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.InternalError("Packet sequence number wrong - got 2 expected 3"),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_tiproxy_unavailable_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(
                    1105, "TiProxy fails to connect to TiDB, please make sure TiDB is available"
                ),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_retries_no_available_tidb_instances_then_succeeds(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        conn = MagicMock()
        conn.__enter__.return_value = conn
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=[
                pymysql.err.OperationalError(1105, "No available TiDB instances, please make sure TiDB is available"),
                conn,
            ],
        )

        with MySQLImplementation().connect(_make_config()) as yielded:
            assert yielded is conn

        assert mock_connect.call_count == 2
        sleep.assert_called_once_with(2)

    def test_does_not_retry_connection_refused(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=pymysql.err.OperationalError(
                2003, "Can't connect to MySQL server on 'host' ([Errno 111] Connection refused)"
            ),
        )

        with pytest.raises(pymysql.err.OperationalError):
            with MySQLImplementation().connect(_make_config()):
                pass

        assert mock_connect.call_count == 1
        sleep.assert_not_called()

    def test_does_not_retry_non_transient_internal_error(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=pymysql.err.InternalError("some other internal error"),
        )

        with pytest.raises(pymysql.err.InternalError):
            with MySQLImplementation().connect(_make_config()):
                pass

        assert mock_connect.call_count == 1
        sleep.assert_not_called()

    def test_gives_up_after_max_attempts(self, mocker):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"),
        )

        with pytest.raises(pymysql.err.OperationalError):
            with MySQLImplementation().connect(_make_config()):
                pass

        assert mock_connect.call_count == _MAX_CONNECT_ATTEMPTS

    def test_does_not_retry_ssl_version_mismatch(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            side_effect=pymysql.err.OperationalError(
                2013,
                "Lost connection to MySQL server during query "
                "([SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:2657))",
            ),
        )

        with pytest.raises(pymysql.err.OperationalError):
            with MySQLImplementation().connect(_make_config()):
                pass

        assert mock_connect.call_count == 1
        sleep.assert_not_called()


class TestIsTransientTabletUnavailable:
    @pytest.mark.parametrize(
        "message",
        [
            # The shape Vitess/PlanetScale vtgate surfaces when a backend tablet is briefly
            # unreachable (failover/restart) — the target keyspace, host, and port vary, the
            # `code = Unavailable` gRPC token is the stable signal.
            "unknown: target: keyspace.-.primary: vttablet: rpc error: code = Unavailable "
            'desc = connection error: desc = "transport: Error while dialing: dial tcp '
            '0.0.0.0:0: connect: connection refused"',
            "vttablet: rpc error: code = Unavailable desc = node is shutting down",
        ],
    )
    def test_matches_grpc_unavailable(self, message):
        assert _is_transient_tablet_unavailable(pymysql.err.OperationalError(1105, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            # Other gRPC statuses ride the same 1105 ER_UNKNOWN_ERROR catch-all but are not the
            # transient "tablet briefly down" class, so they must not be absorbed here.
            (1105, "vttablet: rpc error: code = InvalidArgument desc = some bad request"),
            (1105, "vttablet: rpc error: code = ResourceExhausted desc = grpc: trying to send too large"),
            # Config/credential errors stay untouched.
            (1045, "Access denied for user"),
            (2003, "Can't connect to MySQL server on 'db.example.com'"),
        ],
    )
    def test_does_not_match_non_unavailable_errors(self, code, message):
        assert not _is_transient_tablet_unavailable(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_tablet_unavailable(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_tablet_unavailable(ValueError("code = Unavailable"))


class TestIsTransientVitessReparent:
    @pytest.mark.parametrize(
        "message",
        [
            # The shape Vitess/PlanetScale surfaces while a shard is mid-failover — the target
            # keyspace/shard prefix varies, the `reparent operation in progress` phrase is stable.
            "unknown: target: keyspace.-.primary: primary is not serving, "
            "there may be a reparent operation in progress",
            # Older Vitess used "master" wording; the tail phrase we match is unchanged.
            "target: keyspace.0.master: master is not serving, there may be a reparent operation in progress",
        ],
    )
    def test_matches_reparent(self, message):
        assert _is_transient_vitess_reparent(pymysql.err.OperationalError(1105, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            # Other 1105 payloads and the tablet-unavailable sibling are not this class.
            (1105, "vttablet: rpc error: code = Unavailable desc = node is shutting down"),
            (1105, "vttablet: rpc error: code = InvalidArgument desc = some bad request"),
            (1045, "Access denied for user"),
        ],
    )
    def test_does_not_match_other_errors(self, code, message):
        assert not _is_transient_vitess_reparent(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_vitess_reparent(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_vitess_reparent(ValueError("reparent operation in progress"))


class TestIsTransientTiproxyUnavailable:
    def test_matches_tiproxy_unavailable(self):
        assert _is_transient_tiproxy_unavailable(
            pymysql.err.OperationalError(1105, "TiProxy fails to connect to TiDB, please make sure TiDB is available")
        )

    @pytest.mark.parametrize(
        "code,message",
        [
            # Other 1105 payloads (Vitess cases, unrelated TiDB errors) are not this class.
            (1105, "vttablet: rpc error: code = Unavailable desc = node is shutting down"),
            (1105, "vttablet: rpc error: code = InvalidArgument desc = some bad request"),
            (1045, "Access denied for user"),
            (2003, "Can't connect to MySQL server on 'db.example.com'"),
        ],
    )
    def test_does_not_match_other_errors(self, code, message):
        assert not _is_transient_tiproxy_unavailable(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_tiproxy_unavailable(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_tiproxy_unavailable(ValueError("TiProxy fails to connect to TiDB"))


class TestIsTransientNoAvailableTidbInstances:
    def test_matches_no_available_tidb_instances(self):
        assert _is_transient_no_available_tidb_instances(
            pymysql.err.OperationalError(1105, "No available TiDB instances, please make sure TiDB is available")
        )

    @pytest.mark.parametrize(
        "code,message",
        [
            # Other 1105 payloads (Vitess cases, TiProxy's own wording) are not this class.
            (1105, "TiProxy fails to connect to TiDB, please make sure TiDB is available"),
            (1105, "vttablet: rpc error: code = Unavailable desc = node is shutting down"),
            (1045, "Access denied for user"),
            (2003, "Can't connect to MySQL server on 'db.example.com'"),
        ],
    )
    def test_does_not_match_other_errors(self, code, message):
        assert not _is_transient_no_available_tidb_instances(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_no_available_tidb_instances(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_no_available_tidb_instances(
            ValueError("No available TiDB instances, please make sure TiDB is available")
        )


class TestIsTransientMetadataQueryReset:
    @pytest.mark.parametrize(
        "message",
        [
            # A peer reset landing on an already-open connection while a metadata query (e.g.
            # `get_table_metadata`'s information_schema lookup) was in flight — an overloaded
            # server or a proxy/load-balancer cycling its backend, not a bad query plan.
            "Lost connection to MySQL server during query ([Errno 104] Connection reset by peer)",
            # A proxy whose backend timed out relays that handshake failure.
            "Lost connection to server at 'handshake: reading initial communication packet', system error: 110",
        ],
        ids=["connection_reset", "proxy_backend_handshake_timeout"],
    )
    def test_matches_transient_mid_query_drop(self, message):
        assert _is_transient_metadata_query_reset(pymysql.err.OperationalError(2013, message))

    @pytest.mark.parametrize(
        "code,message",
        [
            # Same code without the peer-reset signature is the bad-plan/filesort-timeout
            # symptom `_is_bad_plan_error` handles instead — must not be absorbed here.
            (2013, "Lost connection to MySQL server during query"),
            (1045, "Access denied for user"),
            # A proxy whose backend refused the connection is non-retryable, so no in-process retry.
            (2013, _PROXY_BACKEND_CONNECTION_REFUSED_ERROR),
        ],
    )
    def test_does_not_match_other_errors(self, code, message):
        assert not _is_transient_metadata_query_reset(pymysql.err.OperationalError(code, message))

    def test_does_not_match_error_without_args(self):
        assert not _is_transient_metadata_query_reset(pymysql.err.OperationalError())

    def test_does_not_match_non_operational_error(self):
        assert not _is_transient_metadata_query_reset(ConnectionResetError("[Errno 104] Connection reset by peer"))


class TestRetryOnTransientTabletUnavailable:
    @staticmethod
    def _unavailable() -> pymysql.err.OperationalError:
        return pymysql.err.OperationalError(
            1105,
            "unknown: target: keyspace.-.primary: vttablet: rpc error: code = Unavailable "
            'desc = connection error: desc = "transport: Error while dialing: connect: connection refused"',
        )

    @pytest.mark.parametrize(
        "fail_count,expected_sleeps",
        [
            (1, [2]),
            (3, [2, 4, 6]),
        ],
    )
    def test_retries_then_succeeds(self, mocker, fail_count, expected_sleeps):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        operation = MagicMock(side_effect=[self._unavailable()] * fail_count + ["ok"])

        assert _retry_on_transient_tablet_unavailable(operation, MagicMock()) == "ok"

        assert operation.call_count == fail_count + 1
        assert [c.args[0] for c in sleep.call_args_list] == expected_sleeps

    def test_retries_vitess_reparent_then_succeeds(self, mocker):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        reparent = pymysql.err.OperationalError(
            1105,
            "unknown: target: keyspace.-.primary: primary is not serving, "
            "there may be a reparent operation in progress",
        )
        operation = MagicMock(side_effect=[reparent, "ok"])

        assert _retry_on_transient_tablet_unavailable(operation, MagicMock()) == "ok"

        assert operation.call_count == 2

    @pytest.mark.parametrize(
        "message",
        [
            "Lost connection to MySQL server during query ([Errno 104] Connection reset by peer)",
            "Lost connection to server at 'handshake: reading initial communication packet', system error: 110",
        ],
        ids=["connection_reset", "proxy_backend_handshake_timeout"],
    )
    def test_retries_metadata_query_connection_drop_then_succeeds(self, mocker, message):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        operation = MagicMock(side_effect=[pymysql.err.OperationalError(2013, message), "ok"])

        assert _retry_on_transient_tablet_unavailable(operation, MagicMock()) == "ok"

        assert operation.call_count == 2

    def test_retries_vitess_dial_timeout_then_succeeds(self, mocker):
        # A vtgate dial timeout to a backend tablet (error 1815) can land on a metadata query
        # against an already-open connection, not just at connect time — `connect()` succeeding
        # doesn't retry it, so this wrapper must.
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        dial_timeout = pymysql.err.OperationalError(
            1815,
            "internal connection error: dial tcp 10.0.0.1:8083: connect: connection timed out, "
            "after 1 attempts, reqid=csYTzBMNB2hB8111yzcg4A",
        )
        operation = MagicMock(side_effect=[dial_timeout, "ok"])

        assert _retry_on_transient_tablet_unavailable(operation, MagicMock()) == "ok"

        assert operation.call_count == 2

    def test_gives_up_after_max_attempts(self, mocker):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        operation = MagicMock(side_effect=self._unavailable())

        with pytest.raises(pymysql.err.OperationalError):
            _retry_on_transient_tablet_unavailable(operation, MagicMock())

        assert operation.call_count == _MAX_CONNECT_ATTEMPTS

    def test_does_not_retry_non_transient_error(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.time.sleep")
        operation = MagicMock(side_effect=pymysql.err.OperationalError(1045, "Access denied for user"))

        with pytest.raises(pymysql.err.OperationalError):
            _retry_on_transient_tablet_unavailable(operation, MagicMock())

        assert operation.call_count == 1
        sleep.assert_not_called()


class TestBuildQueryForceIndex:
    def test_force_index_hint_omitted_by_default(self):
        query, _ = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=True,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value="2025-01-01",
        )
        assert "FORCE INDEX" not in query
        assert query.endswith("ORDER BY `created_at` ASC")

    def test_force_index_hint_added_when_provided(self):
        query, _ = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=True,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value="2025-01-01",
            force_index_name="idx_created_at",
        )
        assert "FORCE INDEX (`idx_created_at`)" in query
        # Hint goes between the table and the WHERE clause
        assert query.index("FORCE INDEX") < query.index("WHERE")
        assert query.endswith("ORDER BY `created_at` ASC")

    def test_force_index_hint_applied_for_non_incremental_query_too(self):
        # Full refresh mode — the hint still attaches so callers can force a
        # specific scan order if they choose (no ORDER BY, but hint is still valid).
        query, _ = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            force_index_name="PRIMARY",
        )
        assert "FORCE INDEX (`PRIMARY`)" in query

    def test_force_index_identifier_is_sanitized(self):
        # Rejects invalid SQL identifiers to prevent injection via index name.
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            _build_query(
                schema="mydb",
                table_name="message",
                should_use_incremental_field=True,
                incremental_field="created_at",
                incremental_field_type=IncrementalFieldType.DateTime,
                db_incremental_field_last_value="2025-01-01",
                force_index_name="bad;injection",
            )


class TestBuildQueryEnabledColumns:
    @pytest.mark.parametrize(
        "enabled_columns,primary_keys,expected_prefix",
        [
            (None, ["id"], "SELECT * FROM"),
            (["email"], ["id"], "SELECT `email`, `id` FROM"),
            ([], None, "SELECT * FROM"),
            ([], ["id"], "SELECT `id` FROM"),
        ],
    )
    def test_full_refresh_projection(
        self,
        enabled_columns: list[str] | None,
        primary_keys: list[str] | None,
        expected_prefix: str,
    ):
        query, _ = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            enabled_columns=enabled_columns,
            primary_keys=primary_keys,
        )
        assert query.startswith(expected_prefix)

    def test_incremental_projection_retains_incremental_field(self):
        query, _ = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=True,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value="2025-01-01",
            enabled_columns=["email"],
            primary_keys=["id"],
        )
        assert query.startswith("SELECT `email`, `id`, `created_at` FROM")
        assert "WHERE `created_at` > %(incremental_value)s" in query


class TestBuildQueryRowFilters:
    def test_full_refresh_row_filter(self):
        query, params = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        assert "WHERE `age` > %(row_filter_0)s" in query
        assert params == {"row_filter_0": 21}

    def test_in_filter_expands_to_named_placeholders(self):
        query, params = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(column="age", operator="IN", value=[21, 30], category=ColumnTypeCategory.INTEGER)
            ],
        )
        assert "WHERE `age` IN (%(row_filter_0_0)s, %(row_filter_0_1)s)" in query
        assert params == {"row_filter_0_0": 21, "row_filter_0_1": 30}

    def test_row_filters_compose_with_incremental(self):
        query, params = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=True,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value="2025-01-01",
            row_filters=[ValidatedRowFilter(column="age", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
        )
        assert "WHERE `created_at` > %(incremental_value)s AND `age` > %(row_filter_0)s" in query
        assert params == {"incremental_value": "2025-01-01", "row_filter_0": 21}

    def test_value_never_interpolated(self):
        query, params = _build_query(
            schema="mydb",
            table_name="message",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(
                    column="name", operator="=", value="x'; DROP TABLE y; --", category=ColumnTypeCategory.STRING
                )
            ],
        )
        assert "DROP TABLE" not in query
        assert params == {"row_filter_0": "x'; DROP TABLE y; --"}


class TestMySQLSourceNonRetryableErrors:
    @pytest.fixture
    def source(self):
        return MySQLSource()

    @pytest.mark.parametrize(
        "error_msg, stops_the_sync",
        [
            ("(2003, \"Can't connect to MySQL server on 'db.example.com' (timed out)\")", False),
            ("(2003, \"Can't connect to MySQL server on 'db.example.com' ([Errno 110] Connection timed out)\")", False),
            (
                "(2003, \"Can't connect to MySQL server on 'db.example.com' ([Errno 104] Connection reset by peer)\")",
                False,
            ),
            ("(2003, \"Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)\")", True),
            ("(2003, \"Can't connect to MySQL server on 'db.example.com' ([Errno 113] No route to host)\")", True),
            (
                "(2003, \"Can't connect to MySQL server on 'nope.example.com' ([Errno -2] Name or service not known)\")",
                True,
            ),
        ],
    )
    def test_cannot_connect_surfaces_actionable_message(self, source, error_msg, stops_the_sync):
        # A refused port or an unknown host stays wrong on every attempt, so it stops the sync. A
        # timeout or reset often clears by the next run, so it stays retryable. Both must replace
        # pymysql's raw (2003, ...) tuple, which repeats the customer's host.
        non_retryable = {**Any_Source_Errors, **source.get_non_retryable_errors()}
        assert error_message_matches(error_msg, non_retryable) is stops_the_sync
        if stops_the_sync:
            messages = source.get_non_retryable_errors()
        else:
            assert error_message_matches(error_msg, source.get_retryable_errors())
            messages = source.get_retry_exhausted_errors()
        friendly = next(
            (message for pattern, message in messages.items() if error_message_matches(error_msg, [pattern])),
            None,
        )
        assert friendly is not None, f"Connect failure should surface a friendly message: {error_msg}"
        assert "SSH tunnel" in friendly
        assert "example.com" not in friendly

    def test_proxy_backend_connection_refused_is_non_retryable(self, source):
        # A proxy (e.g. ProxySQL) can relay its own ECONNREFUSED reaching its backend as a 2013
        # error, distinct from the 2003 "Can't connect" shape the cases above match — without its
        # own entry this surfaces as uncaught error-tracking noise instead of stopping the sync.
        error_msg = f'(2013, "{_PROXY_BACKEND_CONNECTION_REFUSED_ERROR}")'
        non_retryable = source.get_non_retryable_errors()
        friendly = next(
            (message for pattern, message in non_retryable.items() if pattern in error_msg),
            None,
        )
        assert friendly is not None, f"Proxy-relayed connection-refused error should be non-retryable: {error_msg}"
        assert "connection refused" in friendly.lower()

    def test_tidb_cloud_access_denied_surfaces_actionable_message(self, source):
        # TiDB Cloud's ER_ACCESS_DENIED_ERROR wording doesn't contain the standard MySQL
        # "Access denied for user" phrase, so without its own entry this credentials failure
        # would retry forever instead of surfacing the cluster-tier username prefix guidance.
        error_msg = (
            "(1105, 'Access denied. Please check your user name and password. See "
            "https://docs.pingcap.com/tidbcloud/select-cluster-tier#user-name-prefix')"
        )
        non_retryable = source.get_non_retryable_errors()
        friendly = next(
            (message for pattern, message in non_retryable.items() if pattern in error_msg),
            None,
        )
        assert friendly is not None, f"TiDB Cloud access-denied error should be non-retryable: {error_msg}"
        assert "TiDB Cloud" in friendly

    @pytest.mark.parametrize(
        "error_msg",
        [
            "(4151, 'Access denied, this account is locked')",
            "OperationalError: (4151, 'Access denied, this account is locked')",
        ],
    )
    def test_locked_account_is_non_retryable(self, source, error_msg):
        # A locked account only a DB admin can unlock — retrying authenticates as the same
        # account and fails identically forever.
        non_retryable = source.get_non_retryable_errors()
        friendly = next(
            (message for pattern, message in non_retryable.items() if pattern in error_msg),
            None,
        )
        assert friendly is not None, f"Locked account error should be non-retryable: {error_msg}"
        assert "locked" in friendly

    @pytest.mark.parametrize(
        "error_msg",
        [
            "(3032, 'The server is currently in offline mode')",
            "OperationalError: (3032, 'The server is currently in offline mode')",
            "(6400, 'The server is currently in offline mode since 2026-11-03 14:27:19.007589, reason: (HM) low disk space')",
        ],
    )
    def test_server_offline_mode_is_non_retryable(self, source, error_msg):
        # A DB admin (3032) or the server's own health monitor (6400) put the server into offline
        # mode — only an admin or a resolved resource problem turns it back off, and every retry
        # reconnects to the same offline server and fails identically until then.
        non_retryable = source.get_non_retryable_errors()
        friendly = next(
            (message for pattern, message in non_retryable.items() if pattern in error_msg),
            None,
        )
        assert friendly is not None, f"Server offline mode error should be non-retryable: {error_msg}"
        assert "offline mode" in friendly

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Source column type changed",
            "SchemaColumnTypeChangedException: Source column type changed: 'id' has values that no longer fit",
        ],
    )
    def test_widened_integer_column_errors_are_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Widened integer column error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:2657)",
            # The signature also arrives wrapped in pymysql's OperationalError(2013) — we must
            # still catch it without making the bare 2013/"Lost connection" text non-retryable.
            "OperationalError: (2013, 'Lost connection to MySQL server during query "
            "([SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:2657))')",
        ],
    )
    def test_ssl_wrong_version_number_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"SSL version mismatch should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "(1105, 'Client requested TLS/SSL, but Doris FE MySQL SSL is disabled')",
            "OperationalError: (1105, 'Client requested TLS/SSL, but Doris FE MySQL SSL is disabled')",
        ],
    )
    def test_doris_ssl_disabled_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Doris FE SSL-disabled error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "(3159, 'Connections using insecure transport are prohibited while --require_secure_transport=ON.')",
            "OperationalError: (3159, 'Connections using insecure transport are prohibited while "
            "--require_secure_transport=ON.')",
        ],
    )
    def test_secure_transport_required_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Secure-transport-required error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "is blocked because of many connection errors",
            # MariaDB phrasing (suggests mariadb-admin) — what we actually observed in the wild.
            "OperationalError: (1129, \"Host '172.31.4.130' is blocked because of many connection "
            "errors; unblock with 'mariadb-admin flush-hosts'\")",
            # MySQL phrasing (suggests mysqladmin) — same root cause, different unblock hint.
            "OperationalError: (1129, \"Host '10.0.1.5' is blocked because of many connection "
            "errors; unblock with 'mysqladmin flush-hosts'\")",
        ],
    )
    def test_host_blocked_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Host-blocked error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Could not establish session to SSH gateway",
            # Temporal-wrapped form carrying the sshtunnel exception class name.
            "BaseSSHTunnelForwarderError: Could not establish session to SSH gateway",
        ],
    )
    def test_ssh_gateway_failure_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"SSH gateway failure should be non-retryable: {error_msg}"

    def test_ssh_handshake_eof_is_non_retryable(self, source):
        # `connect` translates paramiko's bare handshake EOFError into this message.
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in _SSH_HANDSHAKE_EOF_ERROR for pattern in non_retryable.keys())
        assert is_non_retryable, f"SSH handshake EOF should be non-retryable: {_SSH_HANDSHAKE_EOF_ERROR}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # DNS resolution failure for the configured SSH tunnel host (`_pinned_ssh_host` in
            # common/mixins.py).
            "SSH tunnel host not allowed: Couldn't resolve the host 'bastion.example.com'. Check "
            "that it's spelled correctly and reachable from the public internet.",
            # Temporal-wrapped form carrying the exception class name.
            "Exception: SSH tunnel host not allowed: Couldn't resolve the host 'bastion.example.com'. "
            "Check that it's spelled correctly and reachable from the public internet.",
            # The other rejection `_pinned_ssh_host` can raise: the host resolves to a private/internal address.
            "SSH tunnel host not allowed: This host points to an internal or private IP address, "
            "which PostHog can't reach. Use a host that's reachable from the public internet.",
        ],
    )
    def test_ssh_tunnel_host_not_allowed_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        assert "SSH tunnel host not allowed" in non_retryable
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"SSH tunnel host rejection should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form (classified in `_handle_import_error`).
            str(pymysql.err.OperationalError(1054, "Unknown column 'favoritor_id' in 'where clause'")),
            # Temporal-wrapped str(e.cause) form (classified in external_data_job).
            "OperationalError: (1054, \"Unknown column 'favoritor_id' in 'where clause'\")",
            # Other clause variants share the same 1054 code and "Unknown column" prefix.
            "OperationalError: (1054, \"Unknown column 'deleted_at' in 'order clause'\")",
            # Vitess/PlanetScale's vtgate re-wraps the same 1054 error with its own gRPC preamble,
            # so "Unknown column" sits well after `(1054, ` and behind a single quote rather than
            # pymysql's own double quote — this shape doesn't share a contiguous `(1054, "` prefix
            # with the raw pymysql form above.
            str(
                pymysql.err.OperationalError(
                    1054,
                    "unknown: target: ks.-.primary: vttablet: rpc error: code = NotFound desc = "
                    "Unknown column 'team_id' in 'field list' (errno 1054) (sqlstate 42S22)",
                )
            ),
        ],
    )
    def test_unknown_column_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unknown-column error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form the import/sync path classifies (`_handle_import_error`
            # matches `str(error)`, which has no class-name prefix).
            str(pymysql.err.ProgrammingError(1146, "Table 'defaultdb.wealth_insights' doesn't exist")),
            # Temporal-wrapped / refresh-schemas form that prepends the exception class name.
            "ProgrammingError: (1146, \"Table 'defaultdb.wealth_insights' doesn't exist\")",
        ],
    )
    def test_table_not_found_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Table-not-found error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form the import/sync path classifies (`_handle_import_error`
            # matches `str(error)`, which has no class-name prefix).
            str(pymysql.err.OperationalError(1049, "Unknown database 'wealth_insights'")),
            # Temporal-wrapped / refresh-schemas form that prepends the exception class name.
            "OperationalError: (1049, \"Unknown database 'wealth_insights'\")",
        ],
    )
    def test_unknown_database_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unknown-database error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form the import/sync path classifies (`_handle_import_error`
            # matches `str(error)`, which has no class-name prefix).
            str(
                pymysql.err.OperationalError(
                    1356, "View 'defaultdb.wealth_view' references invalid table(s) or column(s)"
                )
            ),
            # Temporal-wrapped / refresh-schemas form that prepends the exception class name.
            "OperationalError: (1356, \"View 'defaultdb.wealth_view' references invalid table(s) or column(s)\")",
        ],
    )
    def test_invalid_view_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Invalid-view error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form.
            str(
                pymysql.err.OperationalError(
                    1130,
                    "Host 'ec2-52-4-194-122.compute-1.amazonaws.com' is not allowed to connect to this MySQL server",
                )
            ),
            # Temporal-wrapped str(e.cause) form — different host, same stable phrase.
            "OperationalError: (1130, \"Host '10.0.1.5' is not allowed to connect to this MySQL server\")",
            # MariaDB renders the same error naming itself, not "MySQL server".
            str(
                pymysql.err.OperationalError(
                    1130,
                    "Host 'ec2-203-0-113-42.compute-1.amazonaws.com' is not allowed to connect to this MariaDB server",
                )
            ),
        ],
    )
    def test_host_not_privileged_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Host-not-privileged error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form.
            str(
                pymysql.err.OperationalError(
                    1226,
                    "User 'app_user' has exceeded the 'max_connections_per_hour' resource (current value: 10)",
                )
            ),
            # Temporal-wrapped str(e.cause) form — different user/quota, same stable code.
            "OperationalError: (1226, \"User 'reader'@'10.0.1.5' has exceeded the 'max_connections_per_hour' resource (current value: 5)\")",
        ],
    )
    def test_max_connections_per_hour_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Max-connections-per-hour error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form the import/sync path classifies (`_handle_import_error`
            # matches `str(error)`, which has no class-name prefix).
            str(
                pymysql.err.OperationalError(
                    1142, "SELECT command denied to user 'reader'@'10.0.1.5' for table 'orders'"
                )
            ),
            # Temporal-wrapped str(e.cause) form — different user/host/table, same stable code.
            "OperationalError: (1142, \"SELECT command denied to user 'ro'@'10.0.1.5' for table 'events'\")",
        ],
    )
    def test_table_access_denied_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Table-access-denied error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form (single-quoted tuple repr).
            str(pymysql.err.OperationalError(1038, "Out of sort memory, consider increasing server sort buffer size")),
            # Temporal-wrapped form (double-quoted).
            'OperationalError: (1038, "Out of sort memory, consider increasing server sort buffer size")',
        ],
    )
    def test_out_of_sort_memory_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Out-of-sort-memory error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form (single-quoted tuple repr).
            str(
                pymysql.err.OperationalError(
                    3024, "Query execution was interrupted, maximum statement execution time exceeded"
                )
            ),
            # Temporal-wrapped form (double-quoted).
            'OperationalError: (3024, "Query execution was interrupted, maximum statement execution time exceeded")',
        ],
    )
    def test_query_execution_time_exceeded_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Query-execution-time-exceeded error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form (single-quoted tuple repr).
            str(pymysql.err.OperationalError(1969, "Query execution was interrupted (max_statement_time exceeded)")),
            # Temporal-wrapped form (double-quoted).
            'OperationalError: (1969, "Query execution was interrupted (max_statement_time exceeded)")',
        ],
    )
    def test_max_statement_time_exceeded_is_non_retryable(self, source, error_msg):
        # MariaDB's variant of query-execution-time-exceeded (error 1969, rather than MySQL's 3024).
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Max-statement-time-exceeded error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form (single-quoted tuple repr).
            str(
                pymysql.err.OperationalError(
                    1041,
                    "Out of memory; check if mysqld or some other process uses all available memory; if not, "
                    "you may have to use 'ulimit' to allow mysqld to use more memory or you can add more swap space",
                )
            ),
            # Temporal-wrapped form (double-quoted).
            'OperationalError: (1041, "Out of memory; check if mysqld or some other process uses all available '
            "memory; if not, you may have to use 'ulimit' to allow mysqld to use more memory or you can add more "
            'swap space")',
        ],
    )
    def test_out_of_memory_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Out-of-memory error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # MariaDB / RDS rendering seen in the wild (error 3, EE_WRITE).
            str(
                pymysql.err.InternalError(
                    3, "Error writing file '/rdsdbdata/tmp/MYfd=260' (OS errno 28 - No space left on device)"
                )
            ),
            # Temporal-wrapped form of the above.
            "InternalError: (3, \"Error writing file '/rdsdbdata/tmp/MYfd=99' (OS errno 28 - No space left on device)\")",
            # Classic MySQL storage-engine rendering (`Errcode:`, strerror quoted).
            '(3, "Error writing file \'/tmp/MYXXXXXX\' (Errcode: 28 \\"No space left on device\\")")',
            # A non-English OS locale translates the trailing strerror(28) text (French shown here),
            # but the `OS errno 28 -` marker MySQL/MariaDB itself emits is not translated — this must
            # still match, or the sync retries forever on exactly the servers this entry targets.
            "(3, \"Error writing file '/rdsdbdata/tmp/MYfd=42' (OS errno 28 - Aucun espace disponible sur le périphérique)\")",
        ],
    )
    def test_out_of_disk_space_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Out-of-disk-space error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A full disk on our *own* worker surfaces as a Python OSError, whose `[Errno 28]`
            # rendering must NOT be swallowed by the MySQL-server disk-full match — it's a transient
            # infra problem that should keep retrying (a fresh worker may have space).
            str(OSError(28, "No space left on device")),
            "[Errno 28] No space left on device: '/tmp/pipeline/part-0.parquet'",
        ],
    )
    def test_worker_disk_full_stays_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Worker-side disk-full error should remain retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # str(exc) form the sync path classifies — a zero-width space pasted into a field.
            str(UnicodeEncodeError("latin-1", "\u200b", 0, 1, "ordinal not in range(256)")),
            # `" ".join(str(arg) for arg in exc.args)` form validate_credentials builds, where the
            # formatted "codec can't encode character" text is absent but the reason arg remains.
            " ".join(str(a) for a in UnicodeEncodeError("latin-1", "\u200b", 0, 1, "ordinal not in range(256)").args),
            # A different offending character and position stays matched.
            str(UnicodeEncodeError("latin-1", "\u3042", 4, 5, "ordinal not in range(256)")),
        ],
    )
    def test_non_latin1_connection_field_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Non-latin-1 connection field error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Raw pymysql str(error) form the import/sync path classifies.
            str(pymysql.err.OperationalError(1105, "not_found: branch is missing or sleeping: aaaaaaaaaaaa")),
            # Temporal-wrapped str(e.cause) form — different branch id, same stable phrase.
            "OperationalError: (1105, 'not_found: branch is missing or sleeping: bbbbbbbbbbbb')",
        ],
    )
    def test_planetscale_branch_sleeping_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"PlanetScale sleeping/missing branch error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # A genuine transient connection drop (no SSL signature) must stay retryable.
            "OperationalError: (2013, 'Lost connection to MySQL server during query')",
            "Lost connection to MySQL server during query",
            # A proxy relays its own failed backend handshake (ETIMEDOUT) as a 2013.
            "OperationalError: (2013, \"Lost connection to server at 'handshake: reading initial "
            "communication packet', system error: 110\")",
        ],
    )
    def test_transient_lost_connection_stays_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Transient lost-connection error should remain retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "OperationalError: (2013, 'Lost connection to MySQL server during query')",
            "Lost connection to MySQL server during query",
            # A proxy relays its own failed backend handshake (ETIMEDOUT) as a 2013.
            "OperationalError: (2013, \"Lost connection to server at 'handshake: reading initial "
            "communication packet', system error: 110\")",
        ],
    )
    def test_transient_lost_connection_is_classified_retryable(self, source, error_msg):
        # Already retried in-process (connect-time and streaming-query FORCE INDEX fallback); once
        # exhausted it re-raises for Temporal to retry the whole activity. Without this
        # classification `_handle_import_error` logs it at `exception` on every occurrence,
        # flooding error tracking with a self-recovering failure.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Transient lost-connection error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # MySQL error 1135: the server reached the connection but couldn't spawn an OS thread
            # to service it (errno 11 EAGAIN). This is a transient, server-side resource exhaustion
            # — it clears as concurrent connections close — so it must keep retrying, just like
            # Postgres's "too many connections" / "max clients reached" capacity errors.
            "OperationalError: (1135, 'Can't create a new thread (errno 11 \"Resource temporarily "
            'unavailable"); if you are not out of available memory, you can consult the manual for '
            "a possible OS-dependent bug')",
            'Can\'t create a new thread (errno 11 "Resource temporarily unavailable")',
        ],
    )
    def test_cant_create_new_thread_stays_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Transient thread-exhaustion error should remain retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "OperationalError: (1135, 'Can't create a new thread (errno 11 \"Resource temporarily "
            'unavailable"); if you are not out of available memory, you can consult the manual for '
            "a possible OS-dependent bug')",
            'Can\'t create a new thread (errno 11 "Resource temporarily unavailable")',
        ],
    )
    def test_cant_create_new_thread_is_classified_retryable(self, source, error_msg):
        # Already retried in-process at connect time (`_is_transient_cant_create_thread`); once
        # exhausted it re-raises for Temporal to retry the whole activity. Without this
        # classification `_handle_import_error` logs it at `exception` on every occurrence,
        # flooding error tracking with a self-recovering host-capacity condition.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Transient thread-exhaustion error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "OperationalError: (1040, 'Too many connections')",
            "Too many connections",
        ],
    )
    def test_too_many_connections_is_classified_retryable(self, source, error_msg):
        # Already retried in-process at connect time (`_is_transient_too_many_connections`); once
        # exhausted it re-raises for Temporal to retry the whole activity. Without this
        # classification `_handle_import_error` logs it at `exception` on every occurrence,
        # flooding error tracking with a self-recovering capacity condition.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Too-many-connections error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "(1105, 'unknown: target: keyspace.-.primary: primary is not serving, "
            "there may be a reparent operation in progress')",
            "reparent operation in progress",
        ],
    )
    def test_vitess_reparent_is_classified_retryable(self, source, error_msg):
        # `_retry_on_transient_tablet_unavailable` already retries this in-process during metadata
        # discovery, but a reparent can outlast that bounded budget; once exhausted it re-raises for
        # Temporal to retry the whole activity. Without this classification `_handle_import_error`
        # logs it at `exception` on every occurrence, flooding error tracking with a self-recovering
        # Vitess/PlanetScale failover.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Vitess reparent error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "OperationalError: (1105, 'No available TiDB instances, please make sure TiDB is available')",
            "No available TiDB instances, please make sure TiDB is available",
        ],
    )
    def test_no_available_tidb_instances_is_classified_retryable(self, source, error_msg):
        # `_connect_with_transient_retry` already retries this in-process at connect time (see
        # `_is_transient_no_available_tidb_instances` in mysql.py); once exhausted it re-raises for
        # Temporal to retry the whole activity. Without this classification `_handle_import_error`
        # logs it at `exception` on every occurrence, flooding error tracking with a self-recovering
        # gateway condition.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"No-available-TiDB-instances error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "OperationalError: (1105, 'unavailable: vtgate connection error: no endpoints, "
            "after 1 attempts, reqid=csYTzBMNB2hB8111yzcg4A')",
            "vtgate connection error: no endpoints",
        ],
    )
    def test_vitess_no_endpoints_is_classified_retryable(self, source, error_msg):
        # Both `_connect_with_transient_retry` and `_retry_on_transient_tablet_unavailable`
        # already retry this in-process (see `_is_transient_vitess_no_endpoints` in mysql.py);
        # once exhausted it re-raises for Temporal to retry the whole activity. Without this
        # classification `_handle_import_error` logs it at `exception` on every occurrence,
        # flooding error tracking with a self-recovering Vitess/PlanetScale failover.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Vitess no-endpoints error should be classified retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "(1105, 'unknown: target: v2.-.replica: vttablet: rpc error: code = Canceled "
            "desc = grpc: the client connection is closing')",
            "grpc: the client connection is closing",
        ],
    )
    def test_vitess_grpc_client_connection_closing_is_classified_retryable(self, source, error_msg):
        # Hits mid-stream, when vtgate's gRPC client to the backend vttablet was already closing
        # (a tablet swap during a failover, reparent, or pool recycle) as the query's RPC was
        # submitted. Unlike the other Vitess 1105 cases, no in-process retry wraps the streaming
        # query, so without this classification `_handle_import_error` logs it at `exception` on
        # every occurrence, flooding error tracking with a self-recovering failover blip.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Vitess gRPC client-connection-closing error should be classified retryable: {error_msg}"

    def test_ssh_forward_failed_stays_retryable(self, source):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in _SSH_FORWARD_FAILED_ERROR for pattern in non_retryable.keys())
        assert not is_non_retryable, f"SSH tunnel-forward error should remain retryable: {_SSH_FORWARD_FAILED_ERROR}"

    def test_ssh_forward_failed_is_classified_retryable(self, source):
        # `_connected_ssh_tunnel`'s own ~14 second retry already covers the shortest gateway-side
        # blips; once that's exhausted it re-raises for Temporal to retry the whole activity. Without
        # this classification `_handle_import_error` logs it at `exception` on every occurrence,
        # flooding error tracking with a self-recovering failure to reach the database behind the
        # bastion (mirrors the Postgres source's handling of the same sshtunnel error).
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in _SSH_FORWARD_FAILED_ERROR for pattern in retryable)
        assert is_retryable, f"SSH tunnel-forward error should be classified retryable: {_SSH_FORWARD_FAILED_ERROR}"


class TestMySQLSourceValidateCredentials:
    @pytest.fixture
    def source(self, mocker):
        source = MySQLSource()
        mocker.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None))
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        return source

    @pytest.mark.parametrize(
        "raised,expected_error",
        [
            # pymysql collapses every connect-level failure into OperationalError(2003)
            # wrapping an OSError; the OS detail is matched to give a specific, actionable
            # message instead of the generic "check connection details" fallback.
            (
                pymysql.err.OperationalError(
                    2003, "Can't connect to MySQL server on 'db.example.com' ([Errno -2] Name or service not known)"
                ),
                "Host could not be resolved. Check the host is spelled correctly and reachable from PostHog.",
            ),
            (
                pymysql.err.OperationalError(
                    2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 111] Connection refused)"
                ),
                "Could not connect to the host on the port given. Check the host and port are correct and the MySQL server is accepting connections.",
            ),
            (
                pymysql.err.OperationalError(2003, "Can't connect to MySQL server on 'db.example.com' (timed out)"),
                "Connection timed out. Check that your database is reachable from the public internet and that PostHog's egress IP addresses are allowed through your firewall (see the docs). For a database that can't be exposed publicly, use the SSH tunnel option.",
            ),
            (
                pymysql.err.OperationalError(
                    2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 113] No route to host)"
                ),
                "Could not reach the host. Check the host is correct and that PostHog's IP addresses are allowed through your firewall.",
            ),
            (
                pymysql.err.OperationalError(
                    2003, "Can't connect to MySQL server on 'db.example.com' ([Errno 101] Network is unreachable)"
                ),
                "Could not reach the host. Check the host is correct and that PostHog's IP addresses are allowed through your firewall.",
            ),
            # pymysql wraps the TLS failure in the generic 2003 error, so it must not get the firewall advice.
            (
                pymysql.err.OperationalError(
                    2003,
                    "Can't connect to MySQL server on 'db.example.com' ([SSL: CERTIFICATE_VERIFY_FAILED] "
                    "certificate verify failed: unable to get local issuer certificate (_ssl.c:1032))",
                ),
                CERTIFICATE_ERRORS["certificate verify failed"],
            ),
            # Server error 1049: the host/port/credentials are fine but the named database
            # doesn't exist. Previously fell through to capture as an unexpected error.
            (
                pymysql.err.OperationalError(1049, "Unknown database 'nope'"),
                "Database does not exist. Check the database name is correct.",
            ),
            # An auth failure (error 1045) must name the credentials, not the generic message
            # that sends the user to inspect the host/port instead. Mirrors Postgres.
            (
                pymysql.err.OperationalError(1045, "Access denied for user 'u'@'1.2.3.4' (using password: YES)"),
                _INVALID_CREDENTIALS_ERROR,
            ),
            # Transient connect failures that outlast the in-process connect retry. None of them
            # match a non-retryable pattern, because a sync retries them.
            (
                pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"),
                _CONNECTION_CLOSED_DURING_CONNECT_ERROR,
            ),
            (
                pymysql.err.InternalError("Packet sequence number wrong - got 1 expected 2"),
                _CONNECTION_CLOSED_DURING_CONNECT_ERROR,
            ),
            (
                pymysql.err.OperationalError(1040, "Too many connections"),
                "Could not connect to MySQL. Please check all connection details are valid.",
            ),
        ],
    )
    def test_known_connection_errors_are_not_captured(self, source, mocker, raised, expected_error):
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source.capture_exception"
        )
        mocker.patch.object(source, "get_schemas", side_effect=raised)

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error == expected_error
        capture.assert_not_called()

    @pytest.mark.parametrize(
        "host",
        [
            "https://db.example.com/",
            "mysql://root:secret@db.example.com:3306/mydb",
            # No scheme, so the guard has to match on the path and userinfo separators instead.
            "db.example.com/mydb",
            "root:secret@db.example.com",
        ],
    )
    def test_url_in_host_field_rejected_without_echoing_input(self, source, mocker, host):
        # If the guard is dropped, the raw host reaches host validation / DNS and the
        # message would echo it (leaking a pasted password), so assert it is never reached.
        mocker.patch.object(source, "is_database_host_valid", side_effect=AssertionError("should not resolve"))
        mocker.patch.object(source, "get_schemas", side_effect=AssertionError("should not connect"))

        valid, error = source.validate_credentials(_make_config(host=host), team_id=1)

        assert valid is False
        assert host not in (error or "")
        assert "hostname" in (error or "")

    def test_unexpected_errors_are_still_captured(self, source, mocker):
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source.capture_exception"
        )
        mocker.patch.object(source, "get_schemas", side_effect=RuntimeError("something genuinely unexpected"))

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error is not None
        capture.assert_called_once()

    def test_ssh_tunnel_error_is_mapped_not_leaked(self, source, mocker):
        # sshtunnel's raw "Could not establish session to SSH gateway" must be replaced with the
        # friendly guidance, not surfaced verbatim to the wizard.
        raw = "Could not establish session to SSH gateway"
        mocker.patch.object(source, "get_schemas", side_effect=BaseSSHTunnelForwarderError(raw))

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error != raw
        assert error == source.get_non_retryable_errors()[raw]

    def test_ssh_gateway_closed_before_banner_is_mapped_not_leaked(self, source, mocker):
        # Its message matches no non-retryable pattern, so the loop below would fall through to the
        # generic SSH tunnel text without the type check.
        mocker.patch.object(source, "get_schemas", side_effect=SSHGatewayClosedBeforeBannerError())

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error == SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE

    def test_ssh_forward_failed_error_is_mapped_not_leaked(self, source, mocker):
        # `_SSH_FORWARD_FAILED_ERROR` is kept out of `get_non_retryable_errors` (it stays
        # retryable during sync), so without its own check here the loop that maps the other
        # SSH errors would skip it and fall through to the generic wizard message.
        mocker.patch.object(source, "get_schemas", side_effect=BaseSSHTunnelForwarderError(_SSH_FORWARD_FAILED_ERROR))

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error != _SSH_FORWARD_FAILED_ERROR
        assert error == _SSH_FORWARD_FAILED_MESSAGE


class _RaisingTunnel:
    """Context manager whose `__enter__` raises, standing in for paramiko's handshake EOFError."""

    def __enter__(self):
        raise EOFError()

    def __exit__(self, *args):
        return False


class TestConnectSSHTunnel:
    def test_bare_handshake_eof_is_translated_and_non_retryable(self, mocker):
        mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql.open_ssh_tunnel",
            return_value=_RaisingTunnel(),
        )
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection"
        )

        with pytest.raises(Exception, match=_SSH_HANDSHAKE_EOF_ERROR) as exc_info:
            with MySQLImplementation().connect(_make_config()):
                pass

        # Cause preserved, the database connection is never attempted, and the translated
        # message is classified non-retryable so the sync stops instead of retrying forever.
        assert isinstance(exc_info.value.__cause__, EOFError)
        mock_connect.assert_not_called()
        non_retryable = MySQLSource().get_non_retryable_errors()
        assert any(pattern in str(exc_info.value) for pattern in non_retryable.keys())


class TestConnectPortCoercion:
    def test_string_port_is_coerced_to_int(self, mocker):
        # A config built directly (not through the int-coercing `from_dict`) can carry a string
        # port, which pymysql rejects with `ValueError: port should be of type int`.
        config = MySQLSourceConfig(
            host="localhost",
            port="3306",  # type: ignore[arg-type]
            database="d",
            user="u",
            password="p",
            schema="mydb",
            using_ssl=False,
            ssh_tunnel=None,
        )
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql._SourceConnection",
            return_value=MagicMock(),
        )

        with MySQLImplementation().connect(config):
            pass

        passed_port = mock_connect.call_args.kwargs["port"]
        assert passed_port == 3306
        assert isinstance(passed_port, int)


_MYSQL_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql"
_MIXINS_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins"


@frozen
class _CloudConnect:
    getaddrinfo: MagicMock
    create_connection: MagicMock
    pymysql_connect: MagicMock


class TestMySQLConnectDialsOnlyValidatedAddresses:
    @contextmanager
    def _connect_on_cloud(self, *addresses: str, tunnel_host: str = "db.example.com") -> Iterator[_CloudConnect]:
        with (
            override_settings(CLOUD_DEPLOYMENT="US"),
            patch(f"{_MYSQL_MODULE}.open_ssh_tunnel") as tunnel_mock,
            patch(f"{_MIXINS_MODULE}.settings") as mock_settings,
            patch(
                "posthog.psycopg_helpers.socket.getaddrinfo", return_value=addrinfo(3306, *addresses)
            ) as getaddrinfo_mock,
            patch("posthog.psycopg_helpers.has_ipv6_route", return_value=True),
            patch(f"{_MYSQL_MODULE}.socket.create_connection") as create_connection_mock,
            patch(f"{_MYSQL_MODULE}._SourceConnection") as pymysql_connect_mock,
            patch(f"{_MYSQL_MODULE}.time.sleep"),
        ):
            tunnel_mock.return_value.__enter__.return_value = (tunnel_host, 3306)
            mock_settings.TEST = False
            mock_settings.DEBUG = False
            mock_settings.E2E_TESTING = False
            yield _CloudConnect(
                getaddrinfo=getaddrinfo_mock,
                create_connection=create_connection_mock,
                pymysql_connect=pymysql_connect_mock,
            )

    def test_dials_the_validated_address_and_keeps_the_hostname_for_tls(self) -> None:
        with self._connect_on_cloud("52.1.2.3") as cloud:
            with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                pass

        cloud.create_connection.assert_called_once_with(("52.1.2.3", 3306), 10)
        connect_kwargs = cloud.pymysql_connect.call_args.kwargs
        assert connect_kwargs["host"] == "db.example.com"
        assert connect_kwargs["defer_connect"] is True
        cloud.pymysql_connect.return_value.connect.assert_called_once_with(sock=cloud.create_connection.return_value)

    def test_an_internal_address_in_the_resolved_set_refuses_the_connect(self) -> None:
        with self._connect_on_cloud("52.1.2.3", "10.0.0.5") as cloud:
            with pytest.raises(Exception, match="Database host not allowed"):
                with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                    pass

        cloud.create_connection.assert_not_called()
        cloud.pymysql_connect.assert_not_called()

    def test_falls_over_to_the_next_validated_address(self) -> None:
        with self._connect_on_cloud("52.1.2.3", "52.1.2.4") as cloud:
            second_socket = MagicMock()
            cloud.create_connection.side_effect = [OSError(111, "Connection refused"), second_socket]
            with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                pass

        assert cloud.create_connection.call_args.args[0] == ("52.1.2.4", 3306)
        cloud.pymysql_connect.return_value.connect.assert_called_once_with(sock=second_socket)

    def test_every_address_failing_raises_the_error_pymysql_would_raise(self) -> None:
        with self._connect_on_cloud("52.1.2.3") as cloud:
            cloud.create_connection.side_effect = OSError(111, "Connection refused")
            with pytest.raises(pymysql.err.OperationalError) as exc_info:
                with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                    pass

        assert exc_info.value.args[0] == 2003
        assert "Can't connect to MySQL server on 'db.example.com'" in exc_info.value.args[1]

    def test_a_tunnel_loopback_literal_connects_by_name_without_a_lookup(self) -> None:
        with self._connect_on_cloud(tunnel_host="127.0.0.1") as cloud:
            with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                pass

        cloud.getaddrinfo.assert_not_called()
        cloud.create_connection.assert_not_called()
        cloud.pymysql_connect.return_value.connect.assert_not_called()
        assert cloud.pymysql_connect.call_args.kwargs["host"] == "127.0.0.1"

    def test_the_team_reaches_the_host_policy(self) -> None:
        with self._connect_on_cloud("10.0.0.5") as cloud:
            with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=2):
                pass

        cloud.create_connection.assert_called_once_with(("10.0.0.5", 3306), 10)

    def test_a_resolver_blip_is_retried_with_a_fresh_lookup(self) -> None:
        with self._connect_on_cloud() as cloud:
            cloud.getaddrinfo.side_effect = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
            with pytest.raises(pymysql.err.OperationalError) as exc_info:
                with MySQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                    pass

        assert exc_info.value.args[0] == 2003
        assert cloud.getaddrinfo.call_count == _MAX_CONNECT_ATTEMPTS
        cloud.create_connection.assert_not_called()

    def test_a_reconnect_dials_a_freshly_validated_address(self) -> None:
        with self._connect_on_cloud("52.1.2.3") as cloud:
            connection = MagicMock(host="db.example.com", port=3306, connect_timeout=10)
            _reconnect_pinned(connection, team_id=999)

        cloud.create_connection.assert_called_once_with(("52.1.2.3", 3306), 10)
        connection.connect.assert_called_once_with(sock=cloud.create_connection.return_value)

    def test_a_reconnect_refuses_a_record_that_now_answers_private(self) -> None:
        with self._connect_on_cloud("10.0.0.5") as cloud:
            connection = MagicMock(host="db.example.com", port=3306, connect_timeout=10)
            with pytest.raises(HostNotAllowedError):
                _reconnect_pinned(connection, team_id=999)

        cloud.create_connection.assert_not_called()
        connection.connect.assert_not_called()


@contextmanager
def _loopback_tunnel() -> Iterator[tuple[str, int]]:
    yield "127.0.0.1", 13306


class TestConnectCertificateVerification:
    @staticmethod
    def _connect(mocker, *, using_ssl: str, verify: str, tunneled: bool) -> tuple[dict, bool]:
        connection = MagicMock()
        plain = mocker.patch(f"{_MYSQL_MODULE}._SourceConnection", return_value=connection)
        refusing = mocker.patch(f"{_MYSQL_MODULE}._TLSRequiredConnection", return_value=connection)
        overrides: dict = {"using_ssl": using_ssl, "verify_server_certificate": verify}
        if tunneled:
            overrides["ssh_tunnel"] = {"enabled": "true", "host": "bastion.example.com", "port": "22"}
            mocker.patch(f"{_MYSQL_MODULE}.open_ssh_tunnel", return_value=_loopback_tunnel())

        with MySQLImplementation().connect(_make_config(**overrides)):
            pass

        used = refusing if refusing.called else plain
        return used.call_args.kwargs, refusing.called

    @pytest.mark.parametrize(
        "using_ssl,verify,tunneled,expected_ca,expected_cert,expected_identity",
        [
            ("true", "false", False, True, None, None),
            ("false", "false", False, False, None, None),
            ("true", "true", False, True, True, True),
            ("true", "true", True, True, True, None),
            ("false", "true", False, True, True, True),
        ],
    )
    def test_verification_kwargs(
        self, mocker, using_ssl, verify, tunneled, expected_ca, expected_cert, expected_identity
    ):
        # pymysql resolves `ssl_ca` on its own to `verify_mode=CERT_NONE`, so a default that stopped
        # being None would start verifying every existing source. `ssl_verify_identity` through the
        # tunnel would check the certificate against the loopback address the forwarder binds.
        kwargs, refuses_plaintext = self._connect(mocker, using_ssl=using_ssl, verify=verify, tunneled=tunneled)

        assert (kwargs["ssl_ca"] is not None) is expected_ca
        assert kwargs["ssl_verify_cert"] is expected_cert
        assert kwargs["ssl_verify_identity"] is expected_identity
        assert refuses_plaintext is (expected_cert is True)

    def test_custom_authority_and_client_certificate_reach_pymysql(self, mocker):
        seen: dict[str, str] = {}

        def read_files(**kwargs):
            seen.update({name: Path(kwargs[name]).read_text() for name in ("ssl_ca", "ssl_cert", "ssl_key")})
            seen["verify"] = kwargs["ssl_verify_cert"]
            return MagicMock()

        mocker.patch(f"{_MYSQL_MODULE}._TLSRequiredConnection", side_effect=read_files)
        config = _make_config(
            using_ssl="false", ca_certificate="CA PEM", client_certificate="CERT PEM", client_key="KEY PEM"
        )

        with MySQLImplementation().connect(config):
            pass

        assert seen == {"ssl_ca": "CA PEM", "ssl_cert": "CERT PEM", "ssl_key": "KEY PEM", "verify": True}

    def test_client_certificate_without_verification_still_refuses_plaintext(self, mocker):
        plain = mocker.patch(f"{_MYSQL_MODULE}._SourceConnection", return_value=MagicMock())
        refusing = mocker.patch(f"{_MYSQL_MODULE}._TLSRequiredConnection", return_value=MagicMock())

        with MySQLImplementation().connect(_make_config(client_certificate="CERT PEM", client_key="KEY PEM")):
            pass

        assert refusing.called and not plain.called

    @pytest.mark.parametrize("capabilities,refused", [(0, True), (CLIENT.SSL, False)])
    def test_authentication_against_a_server_that_advertises_tls_or_not(self, mocker, capabilities, refused):
        # The credentials go out during `_request_authentication`, and every reconnect runs it
        # again, so refusing here is what keeps both off a plaintext connection.
        # `ssl_verify_cert` is what the connect path passes, and it sets `ssl` without reading a CA
        # file off disk, which no fixed path can promise across a developer machine and CI.
        connection = _TLSRequiredConnection(
            host="db.example.com", user="u", password="p", ssl_verify_cert=True, defer_connect=True
        )
        connection.server_capabilities = capabilities  # type: ignore[attr-defined]
        delegate = mocker.patch.object(pymysql.connections.Connection, "_request_authentication")

        if refused:
            with pytest.raises(pymysql.err.OperationalError, match="did not offer a TLS connection"):
                connection._request_authentication()
            delegate.assert_not_called()
        else:
            connection._request_authentication()
            delegate.assert_called_once()


class TestOOBDomainGuard:
    def test_the_pinned_path_refuses_before_it_resolves(self, mocker):
        mysql_module = "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.mysql"
        mixins_module = "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins"
        mocker.patch(f"{mixins_module}.is_cloud", return_value=True)
        mocker.patch(f"{mysql_module}.host_lookup_is_skipped", return_value=False)
        mocker.patch(
            f"{mysql_module}.resolve_psycopg_hostaddr_with_timeout",
            side_effect=AssertionError("resolved before the detection log"),
        )
        log_host_check = mocker.patch(f"{mixins_module}._log_host_check")

        with pytest.raises(HostNotAllowedError):
            _pinned_addresses("abc.oast.live", 3306, 5, 2)

        stages = [call.args[3] for call in log_host_check.call_args_list]
        assert "oob_domain" in stages
