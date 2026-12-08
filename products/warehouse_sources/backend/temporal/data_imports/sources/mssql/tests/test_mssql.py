import socket
import datetime
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from decimal import Decimal

import pytest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import pytds
import pyarrow as pa
import OpenSSL.SSL
from parameterized import parameterized
from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.models.ssh_tunnel import (
    SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE,
    SSHGatewayClosedBeforeBannerError,
)
from products.warehouse_sources.backend.temporal.data_imports.discover_schemas_workflow import (
    DISCOVER_SCHEMAS_ACTIVITY_TIMEOUT,
)
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HostNotAllowedError,
    TemporaryHostResolutionError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import Table, TableStats
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.tests.resolver import addrinfo
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mssql import MSSQLSourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.connection import (
    MSSQL_CONNECT_TIMED_OUT_ERROR,
    MSSQL_SERVER_CONNECTION_FAILED_ERROR,
    MSSQL_SERVER_UNREACHABLE_ERROR,
    MSSQLRedirectError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql import (
    _SSH_HANDSHAKE_EOF_ERROR,
    MSSQL_LOGIN_TIMEOUT_SECONDS,
    MSSQL_METADATA_LOCK_TIMEOUT_MS,
    MSSQL_METADATA_SOCKET_TIMEOUT_SECONDS,
    MSSQL_ROW_COUNT_DEADLINE_SECONDS,
    MSSQL_ROW_READ_LOCK_TIMEOUT_MS,
    MSSQL_ROW_READ_SOCKET_TIMEOUT_SECONDS,
    MSSQL_SCHEMA_DISCOVERY_DEADLINE_SECONDS,
    MSSQL_SOCKET_TIMEOUT_MARGIN_SECONDS,
    MSSQLColumn,
    MSSQLImplementation,
    MSSQLMetadataTimeoutError,
    MSSQLRowReadTimeoutError,
    _build_query,
    filter_mssql_incremental_fields,
    retry_on_deadlock,
    retry_on_transient_connection_error,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source import (
    _CONNECTION_DROPPED_ERROR,
    _ENCRYPTION_NOT_SUPPORTED_MESSAGE,
    _FIREWALL_BLOCKED_ERROR,
    _LOCK_TIMEOUT_VALIDATION_ERROR,
    _NAMED_INSTANCE_MESSAGE,
    _SSH_GATEWAY_UNREACHABLE_ERROR,
    _SSH_TUNNEL_GENERIC_ERROR,
    MSSQLSource,
)
from products.warehouse_sources.backend.types import IncrementalFieldType

_MSSQL_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql"

_UNREACHABLE = f"{MSSQL_SERVER_UNREACHABLE_ERROR} (db.example.com:1433): [Errno 111] Connection refused"
_DEADLOCK_VICTIM = (
    "Transaction (Process ID 116) was deadlocked on lock resources with another process and has been "
    "chosen as the deadlock victim. Rerun the transaction."
)


def _make_config(**overrides) -> MSSQLSourceConfig:
    defaults: dict = {
        "host": "localhost",
        "port": 1433,
        "database": "d",
        "user": "u",
        "password": "p",
        "schema": "dbo",
    }
    defaults.update(overrides)
    return MSSQLSourceConfig.from_dict(defaults)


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


# ---------------------------------------------------------------------------
# Pure helper tests
# ---------------------------------------------------------------------------


class TestFilterMSSQLIncrementalFields:
    @pytest.mark.parametrize(
        "col_type,expected",
        [
            ("date", IncrementalFieldType.Date),
            ("datetime", IncrementalFieldType.DateTime),
            ("datetime2", IncrementalFieldType.DateTime),
            ("smalldatetime", IncrementalFieldType.DateTime),
            ("tinyint", IncrementalFieldType.Integer),
            ("smallint", IncrementalFieldType.Integer),
            ("int", IncrementalFieldType.Integer),
            ("bigint", IncrementalFieldType.Integer),
        ],
    )
    def test_recognized_types(self, col_type, expected):
        result = filter_mssql_incremental_fields([("col", col_type, True)])
        assert result == [("col", expected, True)]


class TestMSSQLColumnToArrowField:
    def test_decimal_requires_precision(self):
        col = MSSQLColumn(name="x", data_type="decimal", nullable=True)
        with pytest.raises(TypeError, match="numeric_precision"):
            col.to_arrow_field()

    @parameterized.expand(
        [
            ("tinyint", pa.uint8()),
            ("smallint", pa.int16()),
            ("int", pa.int32()),
            ("bigint", pa.int64()),
        ]
    )
    def test_integer_types_match_mssql_value_range(self, data_type, expected_arrow_type):
        # tinyint is 0-255 in MSSQL, unlike every signed integer type here; a signed arrow
        # type raises ArrowInvalid as soon as a row carries a value above 127.
        col = MSSQLColumn(name="x", data_type=data_type, nullable=True)
        assert col.to_arrow_field().type == expected_arrow_type


class TestBuildQuery:
    def test_in_filter_expands_to_named_placeholders(self):
        query, args = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(column="age", operator="IN", value=[21, 30], category=ColumnTypeCategory.INTEGER)
            ],
        )
        assert "WHERE [age] IN (%(row_filter_0_0)s, %(row_filter_0_1)s)" in query
        assert args == {"row_filter_0_0": 21, "row_filter_0_1": 30}

    def test_row_filter_value_never_interpolated(self):
        query, args = _build_query(
            schema="dbo",
            table_name="users",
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
        assert args == {"row_filter_0": "x'; DROP TABLE y; --"}

    @pytest.mark.parametrize(
        "cast_type, expected_condition",
        [
            # A `datetime` column holds steps of 1/300 second. Without the cast the server compares
            # it as `datetime2`, and the row the checkpoint came from matches `>` on every run.
            ("datetime", "[updated_at] > CAST(%(incremental_value)s AS datetime)"),
            (None, "[updated_at] > %(incremental_value)s"),
        ],
        ids=["column_type_known", "column_type_not_castable"],
    )
    def test_incremental_value_is_compared_in_the_type_of_the_column(self, cast_type, expected_condition):
        query, _ = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value=None,
            incremental_cast_type=cast_type,
        )
        assert f"WHERE {expected_condition}" in query

    def test_non_unicode_text_column_is_read_as_unicode(self):
        # The driver decodes `varchar` with its own table of collations, which is wrong for many.
        query, _ = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            enabled_columns=["id", "name"],
            text_columns={"name"},
        )
        assert query == "SELECT [id], CAST([name] AS nvarchar(max)) AS [name] FROM [dbo].[users]"

    @pytest.mark.parametrize(
        "column_type, value, expected, expected_condition",
        [
            ("decimal", 1.1, Decimal("1.1"), "[c] = %(row_filter_0)s"),
            ("float", Decimal("1e100"), 1e100, "[c] = %(row_filter_0)s"),
            # A `decimal` has at most 38 digits, and the validator accepts any exponent.
            ("decimal", Decimal("1E-40"), 1e-40, "[c] = %(row_filter_0)s"),
            ("decimal", 1e40, 1e40, "[c] = %(row_filter_0)s"),
            # A `real` column widened to the `float(53)` of the parameter no longer equals 0.1.
            ("real", 0.1, 0.1, "[c] = CAST(%(row_filter_0)s AS real)"),
            # pymssql wrote this value in exponent form, which SQL Server reads as `float(53)`.
            ("real", 1e-05, 1e-05, "[c] = %(row_filter_0)s"),
            # The same number entered as text is in decimal form, which SQL Server narrows to `real`.
            ("real", Decimal("0.00001"), 1e-05, "[c] = CAST(%(row_filter_0)s AS real)"),
            # pymssql wrote this value in exponent form too, for an exact column.
            ("decimal", 1e16, 1e16, "[c] = %(row_filter_0)s"),
            # Too many digits for a `decimal`, so pymssql wrote the exponent form. Narrowed, it overflows.
            ("real", Decimal("1E+39"), 1e39, "[c] = %(row_filter_0)s"),
        ],
        ids=[
            "float_value_for_an_exact_column",
            "decimal_value_for_a_float_column",
            "decimal_value_with_too_many_digits",
            "float_value_with_too_many_digits",
            "real_column",
            "real_column_exponent_form",
            "real_column_decimal_text",
            "exact_column_exponent_form",
            "real_column_too_many_digits",
        ],
    )
    def test_numeric_filter_value_is_bound_in_the_kind_of_number_the_column_holds(
        self, column_type, value, expected, expected_condition
    ):
        query, args = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(column="c", operator="=", value=value, category=ColumnTypeCategory.NUMERIC)
            ],
            column_types={"c": column_type},
        )
        assert args == {"row_filter_0": expected}
        assert type(args["row_filter_0"]) is type(expected)
        assert f"WHERE {expected_condition}" in query

    def test_incremental_field_named_in_another_case_keeps_its_cast(self, build_pipeline_mocks, mocker):
        # Without the cast a `datetime` watermark matches its own row again, and an append sync
        # copies that row on every run.
        _, streaming_cursor = build_pipeline_mocks
        mocker.patch.object(
            MSSQLImplementation,
            "get_table_metadata",
            return_value=Table(
                name="messages",
                parents=("dbo",),
                columns=[
                    MSSQLColumn(name="id", data_type="int", nullable=False),
                    MSSQLColumn(name="Updated_At", data_type="datetime", nullable=False),
                ],
            ),
        )
        source = MSSQLImplementation().build_pipeline(
            _make_config(),
            _make_inputs(
                should_use_incremental_field=True,
                incremental_field="updated_at",
                incremental_field_type=IncrementalFieldType.DateTime,
            ),
        )
        list(source.items())  # type: ignore[arg-type]

        read_query = streaming_cursor.execute.call_args_list[-1].args[0]
        assert "[updated_at] > CAST(%(incremental_value)s AS datetime)" in read_query

    def test_filter_column_named_in_another_case_still_gets_the_type_of_its_column(self):
        # A database with a case-insensitive collation resolves the saved name in any case. Without
        # the type, a `datetime` column is compared as `datetime2`, and an equality filter misses.
        query, _ = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(
                    column="updated_at",
                    operator="=",
                    value=datetime.datetime(2025, 1, 1),
                    category=ColumnTypeCategory.TIMESTAMP,
                )
            ],
            column_types={"Updated_At": "datetime"},
        )
        assert "WHERE [updated_at] = CAST(%(row_filter_0)s AS datetime)" in query

    @pytest.mark.parametrize(
        "values",
        [Decimal("1E+1000000"), [Decimal("1E+1000000")] * 51, Decimal("sNaN")],
        ids=["bound", "literal", "signaling_nan"],
    )
    def test_number_no_sql_server_type_holds_is_refused_as_a_filter_value(self, values):
        # Written out in full, the value would take a million characters.
        with pytest.raises(ValueError) as error:
            _build_query(
                schema="dbo",
                table_name="users",
                should_use_incremental_field=False,
                incremental_field=None,
                incremental_field_type=None,
                db_incremental_field_last_value=None,
                row_filters=[
                    ValidatedRowFilter(
                        column="c",
                        operator="IN" if isinstance(values, list) else "=",
                        value=values,
                        category=ColumnTypeCategory.NUMERIC,
                    )
                ],
                column_types={"c": "decimal"},
            )
        assert error_message_matches(str(error.value), MSSQLSource().get_non_retryable_errors())

    def test_sql_variant_column_with_values_of_several_types_builds_one_batch(self, build_pipeline_mocks, mocker):
        # The driver returns each value in its own Python type, and the column is a string in Arrow.
        _, streaming_cursor = build_pipeline_mocks
        mocker.patch.object(
            MSSQLImplementation,
            "get_table_metadata",
            return_value=Table(
                name="messages",
                parents=("dbo",),
                columns=[
                    MSSQLColumn(name="id", data_type="int", nullable=False),
                    MSSQLColumn(name="value", data_type="sql_variant", nullable=True),
                ],
            ),
        )
        streaming_cursor.description = [("id",), ("value",)]
        streaming_cursor.fetchmany.side_effect = [[(1, Decimal("4.25")), (2, "n/a"), (3, None), (4, b"\x01\x02")], []]

        source = MSSQLImplementation().build_pipeline(_make_config(), _make_inputs())
        (table,) = list(source.items())  # type: ignore[arg-type]

        assert table.column("value").to_pylist() == ["4.25", "n/a", None, "0102"]

    def test_masked_or_encrypted_text_column_is_read_as_stored(self, build_pipeline_mocks, mocker):
        # SQL Server refuses to convert an Always Encrypted column, which fails the whole read.
        _, streaming_cursor = build_pipeline_mocks
        mocker.patch.object(
            MSSQLImplementation,
            "get_table_metadata",
            return_value=Table(
                name="messages",
                parents=("dbo",),
                columns=[
                    MSSQLColumn(name="id", data_type="int", nullable=False),
                    MSSQLColumn(name="ssn", data_type="char", nullable=True),
                    MSSQLColumn(name="note", data_type="varchar", nullable=True),
                ],
            ),
        )
        mocker.patch(f"{_MSSQL_MODULE}._columns_read_as_stored", return_value=frozenset({"ssn"}))
        _drain_source()

        read_query = streaming_cursor.execute.call_args_list[-1].args[0]
        assert read_query == "SELECT [id], [ssn], CAST([note] AS nvarchar(max)) AS [note] FROM [dbo].[messages]"

    def test_text_column_named_in_another_case_is_still_read_as_unicode(self):
        # A database with a case-insensitive collation resolves the saved name in any case.
        query, _ = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            enabled_columns=["id", "description"],
            text_columns={"Description"},
            column_types={"id": "int", "Description": "varchar"},
        )
        assert query == "SELECT [id], CAST([description] AS nvarchar(max)) AS [description] FROM [dbo].[users]"

    def test_read_of_every_column_still_converts_text_to_unicode(self):
        # An empty projection means every column, and `SELECT *` cannot carry the conversion.
        query, _ = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            enabled_columns=[],
            text_columns={"name"},
            column_types={"id": "int", "name": "varchar"},
        )
        assert query == "SELECT [id], CAST([name] AS nvarchar(max)) AS [name] FROM [dbo].[users]"

    def test_long_in_filter_stays_under_the_parameter_limit_of_one_request(self):
        # SQL Server refuses a request with more than 2100 parameters.
        values = [f"it's {index}%" for index in range(1000)]
        query, args = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(column="name", operator="IN", value=values, category=ColumnTypeCategory.STRING),
                ValidatedRowFilter(column="age", operator="IN", value=[21, 30], category=ColumnTypeCategory.INTEGER),
            ],
        )
        assert args == {"row_filter_1_0": 21, "row_filter_1_1": 30}
        # A quote in a value must not end the literal.
        assert "[name] IN (N'it''s 0%', N'it''s 1%'," in query % dict.fromkeys(args, "@P")

    @pytest.mark.parametrize(
        "column_type, values, expected_condition, expected_args",
        [
            # A `datetime` column holds steps of 1/300 second. Compared as `datetime2`, a stored `.003`
            # is `.0033333`, and an equality filter for `.003` misses its row.
            (
                "datetime",
                datetime.datetime(2025, 1, 1, 12, 0, 0, 3000, tzinfo=datetime.UTC),
                "[at] = CAST(%(row_filter_0)s AS datetime)",
                {"row_filter_0": datetime.datetime(2025, 1, 1, 12, 0, 0, 3000)},
            ),
            # Only a `datetimeoffset` column has an offset to compare with.
            (
                "datetimeoffset",
                datetime.datetime(2025, 1, 1, 12, tzinfo=datetime.timezone(datetime.timedelta(hours=2))),
                "[at] = CAST(%(row_filter_0)s AS datetimeoffset)",
                {
                    "row_filter_0": datetime.datetime(
                        2025, 1, 1, 12, tzinfo=datetime.timezone(datetime.timedelta(hours=2))
                    )
                },
            ),
        ],
        ids=["datetime", "datetimeoffset"],
    )
    def test_datetime_filter_value_is_compared_in_the_type_of_the_column(
        self, column_type, values, expected_condition, expected_args
    ):
        query, args = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(column="at", operator="=", value=values, category=ColumnTypeCategory.TIMESTAMP)
            ],
            column_types={"at": column_type},
        )
        assert f"WHERE {expected_condition}" in query
        assert args == expected_args

    @pytest.mark.parametrize(
        "column_type, value, expected_literal",
        [
            # The exponent form of a decimal is a `float` literal to SQL Server, which loses digits.
            ("decimal", Decimal("1E+2"), "100"),
            ("decimal", Decimal("12345678901234567890.123456789"), "12345678901234567890.123456789"),
            (
                "datetimeoffset",
                datetime.datetime(2025, 1, 1, 12, 0, 0, 123456, tzinfo=datetime.timezone(datetime.timedelta(hours=2))),
                "CAST('2025-01-01T12:00:00.123456+02:00' AS datetimeoffset)",
            ),
            (
                "datetime",
                datetime.datetime(2025, 1, 1, 12, 0, 0, 123456, tzinfo=datetime.UTC),
                "CAST(CAST('2025-01-01T12:00:00.123456' AS datetime2) AS datetime)",
            ),
            # An exact column compared with a `float` matches values that differ past a float's precision.
            ("decimal", 1.1, "1.1"),
            # A `Decimal` this large is outside what the driver sends, and a `float` column holds it.
            ("float", Decimal("1e100"), "1e+100"),
            ("real", 0.1, "CAST(0.1 AS real)"),
        ],
        ids=[
            "decimal_exponent",
            "decimal_precision",
            "datetimeoffset",
            "datetime",
            "float_value",
            "float_column",
            "real_column",
        ],
    )
    def test_value_of_a_long_in_filter_keeps_its_meaning_as_a_literal(self, column_type, value, expected_literal):
        query, args = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                ValidatedRowFilter(
                    column="c",
                    operator="IN",
                    value=[value] * 51,
                    category=(
                        ColumnTypeCategory.TIMESTAMP
                        if isinstance(value, datetime.datetime)
                        else ColumnTypeCategory.NUMERIC
                    ),
                )
            ],
            column_types={"c": column_type},
        )
        assert args == {}
        assert f"[c] IN ({expected_literal}, " in query

    def test_incremental_requires_field(self):
        with pytest.raises(ValueError, match="incremental_field"):
            _build_query(
                schema="dbo",
                table_name="users",
                should_use_incremental_field=True,
                incremental_field=None,
                incremental_field_type=None,
                db_incremental_field_last_value=None,
            )

    @pytest.mark.parametrize(
        "schema,table_name,expected_from",
        [
            # Injection payloads are neutralised by bracket-quoting (a literal `]`
            # is doubled), so the whole payload stays inside one quoted identifier.
            ("dbo]; DROP TABLE foo; --", "users", "FROM [dbo]]; DROP TABLE foo; --].[users]"),
            ("dbo", "users]; DROP TABLE foo; --", "FROM [dbo].[users]]; DROP TABLE foo; --]"),
            # Legal SQL Server names the old allowlist wrongly rejected.
            ("dbo with space", "users", "FROM [dbo with space].[users]"),
            ("dbo", "users'name", "FROM [dbo].[users'name]"),
            ("dbo", "Orden#", "FROM [dbo].[Orden#]"),
        ],
    )
    def test_quotes_schema_or_table_safely(self, schema, table_name, expected_from):
        query, _ = _build_query(
            schema=schema,
            table_name=table_name,
            should_use_incremental_field=False,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
        )
        assert expected_from in query

    def test_rejects_control_char_in_table(self):
        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            _build_query(
                schema="dbo",
                table_name="users\nname",
                should_use_incremental_field=False,
                incremental_field=None,
                incremental_field_type=None,
                db_incremental_field_last_value=None,
            )

    def test_quotes_unsafe_incremental_field_safely(self):
        query, _ = _build_query(
            schema="dbo",
            table_name="users",
            should_use_incremental_field=True,
            incremental_field="created_at]; DROP TABLE foo; --",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value="2025-01-01",
        )
        assert "WHERE [created_at]]; DROP TABLE foo; --]" in query


# ---------------------------------------------------------------------------
# Per-cursor metadata queries
# ---------------------------------------------------------------------------


@pytest.fixture
def impl() -> MSSQLImplementation:
    return MSSQLImplementation()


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


class TestGetPrimaryKeysForTable:
    def test_returns_none_when_no_rows(self, impl, cursor):
        cursor.fetchall.return_value = []
        assert impl.get_primary_keys_for_table(cursor, "dbo", "t") is None

    def test_returns_pk_column_names(self, impl, cursor):
        cursor.fetchall.return_value = [("id",), ("email",)]
        assert impl.get_primary_keys_for_table(cursor, "dbo", "t") == ["id", "email"]


class TestGetTableMetadata:
    def test_builds_table_with_non_numeric_columns(self, impl, cursor):
        cursor.__iter__.return_value = iter(
            [
                ("id", "int", True, None, None),
                ("email", "varchar", False, None, None),
            ]
        )
        table = impl.get_table_metadata(cursor, "dbo", "users")
        assert isinstance(table, Table)
        assert table.name == "users"
        assert table.parents == ("dbo",)
        assert len(table.columns) == 2
        assert all(isinstance(c, MSSQLColumn) for c in table.columns)
        assert table.columns[0].numeric_precision is None

    def test_falls_back_to_defaults_when_decimal_missing_precision(self, impl, cursor):
        cursor.__iter__.return_value = iter(
            [
                ("amount", "decimal", False, None, None),
            ]
        )
        table = impl.get_table_metadata(cursor, "dbo", "orders")
        assert isinstance(table.columns[0].numeric_precision, int)
        assert isinstance(table.columns[0].numeric_scale, int)

    def test_smallmoney_column_gets_its_fixed_decimal_type(self, impl, cursor):
        # The driver returns 12.0000 as `Decimal("12")`. With no declared type, a first batch of
        # whole amounts fixes a scale that a later 12.34 does not fit, and the cents are rounded away.
        cursor.__iter__.return_value = iter([("price", "smallmoney", 1, 10, 4)])
        table = impl.get_table_metadata(cursor, "dbo", "orders")
        assert table.to_arrow_schema().field("price").type == pa.decimal128(10, 4)

    def test_raises_when_no_columns(self, impl, cursor):
        cursor.__iter__.return_value = iter([])
        with pytest.raises(ValueError, match="not found"):
            impl.get_table_metadata(cursor, "dbo", "missing")


class TestFetchTableStats:
    def test_returns_none_when_no_row(self, impl, cursor, logger):
        cursor.fetchone.return_value = None
        assert impl.fetch_table_stats(cursor, "dbo", "t", logger) is None

    def test_returns_table_stats_dataclass(self, impl, cursor, logger):
        # sp_spaceused result shape: name, rows, reserved, data, index_size, unused
        cursor.fetchone.return_value = ("t", "1000", "40 KB", "32 KB", "8 KB", "0 KB")
        stats = impl.fetch_table_stats(cursor, "dbo", "t", logger)
        assert stats == TableStats(table_size_bytes=32 * 1024, row_count=1000)

    def test_returns_none_on_unknown_unit(self, impl, cursor, logger):
        cursor.fetchone.return_value = ("t", "1000", "40 ZB", "32 ZB", "8 ZB", "0 ZB")
        assert impl.fetch_table_stats(cursor, "dbo", "t", logger) is None

    def test_returns_none_when_view_returns_null_stats(self, impl, cursor, logger, mocker):
        # sp_spaceused on a view returns NULL for rows/reserved/data. This must be a graceful
        # skip — not an int(None) crash routed through capture_exception (which floods error tracking).
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.capture_exception"
        )
        cursor.fetchone.return_value = ("vw_thing", None, None, None, "0 KB", "0 KB")
        assert impl.fetch_table_stats(cursor, "dbo", "vw_thing", logger) is None
        capture.assert_not_called()

    def test_returns_none_on_exception(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("boom")
        assert impl.fetch_table_stats(cursor, "dbo", "t", logger) is None

    def test_transient_connection_death_skips_retry_and_capture(self, impl, cursor, logger, mocker):
        # A dead connection must not retry sp_spaceused on the same dead cursor or get captured
        # as tracked noise — it's the same self-recovering error
        # `retry_on_transient_connection_error` already handles at the schema-discovery layer.
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.capture_exception"
        )
        cursor.execute.side_effect = pytds.ClosedConnectionError()
        assert impl.fetch_table_stats(cursor, "dbo", "t", logger) is None
        assert cursor.execute.call_count == 1
        capture.assert_not_called()

    def test_tempdb_log_full_skips_capture(self, impl, cursor, logger, mocker):
        # SQL Server 9002: another session's active transaction filled tempdb's log. This clears
        # once that transaction ends, so it's as self-recovering as the connection-death case above
        # and must not flood error tracking.
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.capture_exception"
        )
        cursor.execute.side_effect = pytds.OperationalError(
            "The transaction log for database 'tempdb' is full due to 'ACTIVE_TRANSACTION' and the holdup lsn "
            "is (1:2:3)."
        )
        assert impl.fetch_table_stats(cursor, "dbo", "t", logger) is None
        capture.assert_not_called()

    def test_no_resultset_skips_capture(self, impl, cursor, logger, mocker):
        # sp_spaceused can run without raising yet leave no result set to fetch for an object
        # type it can't report on (e.g. an external table) — python-tds's fetchone then raises this
        # instead of a sp_spaceused-side error. It recurs for that object every sync, so it must
        # not flood error tracking.
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.capture_exception"
        )
        cursor.fetchone.side_effect = pytds.ProgrammingError("Previous statement didn't produce any results")
        assert impl.fetch_table_stats(cursor, "dbo", "t", logger) is None
        capture.assert_not_called()


class TestFetchAverageRowSize:
    """MSSQL's `fetch_average_row_size` samples a separate `TOP 100` query
    rather than the live inner_query, so the `inner_query` / `inner_query_args`
    arguments are accepted for API parity but unused."""

    def test_returns_none_when_no_columns(self, impl, cursor, logger):
        cursor.fetchall.return_value = []
        result = impl.fetch_average_row_size(cursor, "dbo", "t", "SELECT 1", {}, logger)
        assert result is None

    def test_returns_none_when_sample_empty(self, impl, cursor, logger):
        cursor.fetchall.return_value = [("id",), ("email",)]
        cursor.fetchone.return_value = None
        result = impl.fetch_average_row_size(cursor, "dbo", "t", "SELECT 1", {}, logger)
        assert result is None

    def test_clamps_to_at_least_one(self, impl, cursor, logger):
        cursor.fetchall.return_value = [("id",)]
        cursor.fetchone.return_value = (0,)
        result = impl.fetch_average_row_size(cursor, "dbo", "t", "SELECT 1", {}, logger)
        assert result == 1

    def test_rejects_control_char_column_names(self, impl, cursor, logger):
        # A column name with a control character can't be made safe by
        # bracket-quoting, so the quoter rejects it; the method catches
        # and returns None.
        cursor.fetchall.return_value = [("bad\ncol",)]
        cursor.fetchone.return_value = (1,)
        result = impl.fetch_average_row_size(cursor, "dbo", "t", "SELECT 1", {}, logger)
        assert result is None


class TestGetRowsToSync:
    def _deadlock_victim(self) -> pytds.OperationalError:
        return pytds.OperationalError(_DEADLOCK_VICTIM)

    def test_retries_deadlock_and_recovers_count(self, impl, cursor, logger, mocker):
        # Runs before any rows stream, so a 1205 here is exactly as safe to rerun as the
        # main read query — this used to fall straight to 0 instead of retrying.
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.time.sleep")
        cursor.execute.side_effect = [self._deadlock_victim(), None]
        cursor.fetchone.return_value = (7,)
        assert impl.get_rows_to_sync(cursor, "SELECT id FROM t", {}, logger) == 7
        assert cursor.execute.call_count == 2

    @pytest.mark.parametrize("incremental", [False, True], ids=["nothing_to_bind", "value_to_bind"])
    def test_percent_in_a_column_name_reaches_the_server_as_written(self, impl, cursor, logger, incremental):
        # The driver formats a query with `%` when it binds params. A column name can hold a `%`.
        query, params = _build_query(
            schema="dbo",
            table_name="t",
            should_use_incremental_field=incremental,
            incremental_field="id" if incremental else None,
            incremental_field_type=IncrementalFieldType.Integer if incremental else None,
            db_incremental_field_last_value=5 if incremental else None,
            enabled_columns=["id", "Discount %"],
        )
        cursor.fetchone.return_value = (3,)
        assert impl.get_rows_to_sync(cursor, query, params, logger) == 3

        sent, *bound = cursor.execute.call_args.args
        # What SQL Server gets is the query after the formatting, by this module or by the driver.
        assert "[Discount %]" in (sent % dict.fromkeys(params, "@P1") if bound else sent)

    def test_falls_back_to_zero_without_capturing_on_persistent_error(self, impl, cursor, logger, mocker):
        # This COUNT(*) shares its FROM/WHERE with the real streaming query, so a genuine
        # problem resurfaces (and is captured) there. Capturing it here too would flood
        # error tracking with a handled duplicate of a transient/benign probe failure.
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.capture_exception"
        )
        cursor.execute.side_effect = RuntimeError("boom")
        assert impl.get_rows_to_sync(cursor, "SELECT id FROM t", {}, logger) == 0
        capture.assert_not_called()


# ---------------------------------------------------------------------------
# End-to-end build_pipeline — wired through MSSQLImplementation
# ---------------------------------------------------------------------------


@pytest.fixture
def build_pipeline_mocks(mocker):
    """Patch `open_connection` + per-cursor metadata methods on MSSQLImplementation
    so `build_pipeline` can run end-to-end without a real MSSQL server."""
    fake_table = Table(
        name="messages",
        parents=("dbo",),
        columns=[MSSQLColumn(name="id", data_type="int", nullable=False)],
    )
    mocker.patch.object(MSSQLImplementation, "get_table_metadata", return_value=fake_table)
    mocker.patch.object(MSSQLImplementation, "get_primary_keys_for_table", return_value=["id"])
    mocker.patch.object(MSSQLImplementation, "get_rows_to_sync", return_value=0)
    mocker.patch.object(MSSQLImplementation, "get_chunk_size", return_value=1000)
    mocker.patch.object(MSSQLImplementation, "get_partition_settings", return_value=None)

    streaming_cursor = MagicMock()
    streaming_cursor.__enter__.return_value = streaming_cursor
    streaming_cursor.description = [("id",)]
    streaming_cursor.fetchmany.return_value = []

    metadata_cursor = MagicMock()
    metadata_cursor.__enter__.return_value = metadata_cursor

    state = {"metadata_done": False}

    def cursor_factory(*args, **kwargs):
        if not state["metadata_done"]:
            state["metadata_done"] = True
            return metadata_cursor
        return streaming_cursor

    mock_connection = MagicMock()
    mock_connection.__enter__.return_value = mock_connection
    mock_connection.cursor.side_effect = cursor_factory

    mock_connect = mocker.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.open_connection",
        return_value=mock_connection,
    )
    return mock_connect, streaming_cursor


def _drain_source():
    source = MSSQLImplementation().build_pipeline(_make_config(), _make_inputs())
    list(source.items())  # type: ignore[arg-type]


class TestBuildPipeline:
    def test_setup_that_hangs_at_connect_raises_a_non_retryable_timeout(self, build_pipeline_mocks, mocker):
        mock_connect, _ = build_pipeline_mocks
        release = threading.Event()
        mock_connect.side_effect = lambda *args, **kwargs: release.wait()
        mocker.patch(f"{_MSSQL_MODULE}.MSSQL_TABLE_SETUP_DEADLINE_SECONDS", 0.05)

        try:
            with pytest.raises(MSSQLMetadataTimeoutError) as error:
                MSSQLImplementation().build_pipeline(_make_config(), _make_inputs())
        finally:
            release.set()

        assert error_message_matches(str(error.value), MSSQLSource().get_non_retryable_errors())

    @pytest.mark.parametrize(
        "hangs_at, batches_before_the_hang",
        [("execute", 0), ("fetchmany", 0), ("fetchmany", 1)],
        ids=["query", "first_fetch", "later_fetch"],
    )
    def test_row_read_that_goes_silent_raises_a_retryable_timeout(
        self, build_pipeline_mocks, mocker, hangs_at, batches_before_the_hang
    ):
        _, streaming_cursor = build_pipeline_mocks
        release = threading.Event()
        # One full batch of the 1000 row chunk size for each batch before the hang.
        answers = [[(n,) for n in range(1000)] for _ in range(batches_before_the_hang)]

        def _answer_then_hang(*args):
            # Every connection of the fixture shares this cursor, and each one sets its lock timeout.
            if args and str(args[0]).startswith("SET LOCK_TIMEOUT"):
                return None
            return answers.pop(0) if answers else release.wait()

        getattr(streaming_cursor, hangs_at).side_effect = _answer_then_hang
        mocker.patch(f"{_MSSQL_MODULE}.MSSQL_FIRST_BATCH_DEADLINE_SECONDS", 0.05)
        mocker.patch(f"{_MSSQL_MODULE}.MSSQL_NEXT_BATCH_DEADLINE_SECONDS", 0.05)
        source = MSSQLImplementation().build_pipeline(_make_config(), _make_inputs())

        batches = []
        try:
            with pytest.raises(MSSQLRowReadTimeoutError) as error:
                for batch in source.items():  # type: ignore[union-attr]
                    batches.append(batch)
        finally:
            release.set()

        assert len(batches) == batches_before_the_hang
        message = str(error.value)
        assert error_message_matches(message, MSSQLSource().get_retryable_errors())
        assert not error_message_matches(message, {**Any_Source_Errors, **MSSQLSource().get_non_retryable_errors()})

    def test_row_read_connection_limits_its_lock_wait(self, build_pipeline_mocks, mocker):
        connect = mocker.spy(MSSQLImplementation, "connect")
        _drain_source()

        # Metadata, row count, then the connection that reads the rows.
        assert [
            (call.kwargs.get("lock_timeout_ms"), call.kwargs.get("socket_timeout_seconds"))
            for call in connect.call_args_list
        ] == [
            (None, None),
            (None, MSSQL_ROW_COUNT_DEADLINE_SECONDS + MSSQL_SOCKET_TIMEOUT_MARGIN_SECONDS),
            (MSSQL_ROW_READ_LOCK_TIMEOUT_MS, MSSQL_ROW_READ_SOCKET_TIMEOUT_SECONDS),
        ]

    @pytest.mark.parametrize("fails", [False, True], ids=["count_hangs", "count_connection_fails"])
    def test_row_count_fault_costs_the_estimate_and_not_the_import(self, build_pipeline_mocks, mocker, fails):
        release = threading.Event()

        def _count(*args):
            if fails:
                raise pytds.OperationalError(_UNREACHABLE)
            release.wait()

        mocker.patch.object(MSSQLImplementation, "get_rows_to_sync", side_effect=_count)
        mocker.patch(f"{_MSSQL_MODULE}.MSSQL_ROW_COUNT_DEADLINE_SECONDS", 0.05)

        try:
            source = MSSQLImplementation().build_pipeline(_make_config(), _make_inputs())
        finally:
            release.set()

        assert source.rows_to_sync == 0


class TestConnectTimeouts:
    @pytest.mark.parametrize(
        "connect_kwargs, expected_statements, expected_socket_timeout",
        [
            (
                {},
                [
                    f"SET LOCK_TIMEOUT {MSSQL_METADATA_LOCK_TIMEOUT_MS}; SET ARITHABORT ON; SET CONCAT_NULL_YIELDS_NULL ON; SET NOCOUNT ON"
                ],
                MSSQL_METADATA_SOCKET_TIMEOUT_SECONDS,
            ),
            (
                {
                    "lock_timeout_ms": MSSQL_ROW_READ_LOCK_TIMEOUT_MS,
                    "socket_timeout_seconds": MSSQL_ROW_READ_SOCKET_TIMEOUT_SECONDS,
                },
                [
                    f"SET LOCK_TIMEOUT {MSSQL_ROW_READ_LOCK_TIMEOUT_MS}; SET ARITHABORT ON; SET CONCAT_NULL_YIELDS_NULL ON; SET NOCOUNT ON"
                ],
                MSSQL_ROW_READ_SOCKET_TIMEOUT_SECONDS,
            ),
        ],
        ids=["metadata_connection", "row_reading_connection"],
    )
    def test_connect_limits_the_login_the_lock_wait_and_the_socket_wait(
        self, mocker, connect_kwargs, expected_statements, expected_socket_timeout
    ):
        mocker.patch(f"{_MSSQL_MODULE}.open_ssh_tunnel").return_value.__enter__.return_value = ("localhost", 1433)
        connection = MagicMock()
        connection.__enter__.return_value = connection
        cursor = connection.cursor.return_value.__enter__.return_value
        mock_connect = mocker.patch(f"{_MSSQL_MODULE}.open_connection", return_value=connection)

        with MSSQLImplementation().connect(_make_config(), **connect_kwargs):
            pass

        assert mock_connect.call_args.kwargs["login_timeout_seconds"] == MSSQL_LOGIN_TIMEOUT_SECONDS
        assert mock_connect.call_args.kwargs["work_timeout_seconds"] == expected_socket_timeout
        assert [call.args[0] for call in cursor.execute.call_args_list] == expected_statements

    @pytest.mark.parametrize("overrides,expected", [({}, False), ({"require_encryption": "true"}, True)])
    def test_connect_requires_encryption_only_when_asked(self, mocker, overrides, expected):
        mocker.patch(f"{_MSSQL_MODULE}.open_ssh_tunnel").return_value.__enter__.return_value = ("localhost", 1433)
        mock_connect = mocker.patch(f"{_MSSQL_MODULE}.open_connection")

        with MSSQLImplementation().connect(_make_config(**overrides)):
            pass

        assert mock_connect.call_args.kwargs["require_encryption"] is expected


_MIXINS_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins"


@contextmanager
def _direct_connect_on_cloud(*answers, tunnel_endpoint: tuple[str, int] | None = None) -> Iterator[MagicMock]:
    lookups = iter(answers)

    def getaddrinfo(host, *_args, **_kwargs):
        answer = next(lookups, answers[-1])
        if isinstance(answer, BaseException):
            raise answer
        return addrinfo(1433, *answer)

    with (
        override_settings(CLOUD_DEPLOYMENT="US"),
        patch(f"{_MIXINS_MODULE}.settings") as mock_settings,
        patch(f"{_MIXINS_MODULE}.socket.getaddrinfo", side_effect=getaddrinfo),
        patch("posthog.psycopg_helpers.has_ipv6_route", return_value=True),
        patch(f"{_MSSQL_MODULE}.open_connection") as mock_connect,
    ):
        mock_settings.TEST = False
        mock_settings.DEBUG = False
        mock_settings.E2E_TESTING = False
        if tunnel_endpoint is None:
            yield mock_connect
        else:
            with patch(f"{_MSSQL_MODULE}.open_ssh_tunnel") as tunnel:
                tunnel.return_value.__enter__.return_value = tunnel_endpoint
                yield mock_connect


_AZURE_HOST = "myserver.database.windows.net"
_AZURE_WORKER = "ring.eastus1-a.worker.database.windows.net"
_TUNNEL = {"ssh_tunnel": {"host": "bastion.example.com", "port": 22, "enabled": "true"}}


class TestConnectDialsTheValidatedAddress:
    @parameterized.expand(
        [
            ("ipv4", "db.example.com", ["52.1.2.3"], "52.1.2.3"),
            ("ipv6", "db.example.com", ["2600:1f18::1"], "2600:1f18::1"),
            ("azure_sql", "myserver.database.windows.net", ["52.1.2.3"], "myserver.database.windows.net"),
            (
                "azure_synapse_gov",
                "ws.sql.azuresynapse.usgovcloudapi.net",
                ["52.1.2.3"],
                "ws.sql.azuresynapse.usgovcloudapi.net",
            ),
            ("azure_synapse_china", "ws.sql.azuresynapse.azure.cn", ["52.1.2.3"], "ws.sql.azuresynapse.azure.cn"),
            ("azure_zone_mid_name", "myserver.database.windows.net.example.com", ["52.1.2.3"], "52.1.2.3"),
            ("azure_zone_without_dot", "evildatabase.windows.net", ["52.1.2.3"], "52.1.2.3"),
        ]
    )
    def test_address_dialled_and_name_sent_to_the_server(self, _name, host, answer, expected_address):
        with _direct_connect_on_cloud(answer) as mock_connect:
            with MSSQLImplementation().connect(_make_config(host=host), team_id=999):
                pass

        assert mock_connect.call_args.args == (expected_address, 1433)
        # The login and the TLS handshake still carry the name, which a gateway routes on.
        assert mock_connect.call_args.kwargs["server_name"] == host

    @parameterized.expand(
        [
            ("rebinds_after_the_first_lookup", "db.example.com", [["52.1.2.3"], ["10.0.0.5"]], HostNotAllowedError),
            ("azure_host_is_still_checked", "myserver.database.windows.net", [["10.0.0.5"]], HostNotAllowedError),
            (
                "resolver_blip_on_the_pin_stays_retryable",
                "db.example.com",
                [["52.1.2.3"], socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")],
                TemporaryHostResolutionError,
            ),
        ]
    )
    def test_never_dials_an_unapproved_address(self, _name, host, answers, expected_error):
        with _direct_connect_on_cloud(*answers) as mock_connect:
            with pytest.raises(expected_error):
                with MSSQLImplementation().connect(_make_config(host=host), team_id=999):
                    pass

        mock_connect.assert_not_called()

    @parameterized.expand(
        [
            ("unreachable_address_falls_over", pytds.OperationalError(_UNREACHABLE), ["52.1.2.3", "52.1.2.4"], None),
            (
                "login_failure_stops",
                pytds.OperationalError("Login failed for user 'u'."),
                ["52.1.2.3"],
                pytds.OperationalError,
            ),
        ]
    )
    def test_tries_the_next_validated_address_only_when_one_is_unreachable(
        self, _name, first_error, expected_servers, expected_error
    ):
        with _direct_connect_on_cloud(["52.1.2.3", "52.1.2.4"]) as mock_connect:
            mock_connect.side_effect = [first_error, MagicMock()]
            with pytest.raises(expected_error) if expected_error else nullcontext():
                with MSSQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                    pass

        assert [call.args[0] for call in mock_connect.call_args_list] == expected_servers

    def test_a_tunnel_loopback_is_dialled_without_a_lookup(self):
        with _direct_connect_on_cloud(
            socket.gaierror(socket.EAI_NONAME, "unused"), tunnel_endpoint=("127.0.0.1", 40000)
        ) as mock_connect:
            with MSSQLImplementation().connect(_make_config(host="db.example.com"), team_id=999):
                pass

        assert mock_connect.call_args.args == ("127.0.0.1", 40000)
        # The login still names the server the customer entered, which a gateway routes on.
        assert mock_connect.call_args.kwargs["server_name"] == "db.example.com"

    def test_a_named_instance_is_refused_before_the_host_check_and_the_connect(self):
        # The host check would report the whole string as a host it cannot resolve.
        config = _make_config(host=r"db.example.com\SQLEXPRESS")
        # A lookup that fails, so a host check that ran first would give its own error instead.
        with _direct_connect_on_cloud(socket.gaierror(socket.EAI_NONAME, "Name or service not known")) as mock_connect:
            with pytest.raises(pytds.OperationalError) as error:
                with MSSQLImplementation().connect(config, team_id=999):
                    pass
            validation = MSSQLSource().validate_credentials(config, team_id=999)

        mock_connect.assert_not_called()
        assert error_message_matches(str(error.value), MSSQLSource().get_non_retryable_errors())
        assert validation == (False, _NAMED_INSTANCE_MESSAGE)

    def test_an_azure_gateway_redirect_is_followed_to_the_checked_address(self):
        with _direct_connect_on_cloud(["52.1.2.3"], ["52.1.2.9"]) as mock_connect:
            mock_connect.side_effect = [MSSQLRedirectError(_AZURE_WORKER, 11005), MagicMock()]
            with MSSQLImplementation().connect(_make_config(host="myserver.database.windows.net"), team_id=999):
                pass

        assert mock_connect.call_args.args == ("52.1.2.9", 11005)
        assert mock_connect.call_args.kwargs["server_name"] == _AZURE_WORKER
        assert mock_connect.call_args.kwargs["password"] == "p"

    @parameterized.expand(
        [
            ("not_from_an_azure_host", "db.example.com", {}, [["52.1.2.3"]], ("replica.example.com", 11000), 1),
            ("through_an_ssh_tunnel", _AZURE_HOST, _TUNNEL, [["52.1.2.3"]], (_AZURE_WORKER, 11000), 1),
            ("to_another_azure_zone", _AZURE_HOST, {}, [["52.1.2.3"]], ("w.database.chinacloudapi.cn", 11000), 1),
            ("to_a_host_outside_azure", _AZURE_HOST, {}, [["52.1.2.3"]], ("db.example.com", 11000), 1),
            ("to_an_address", _AZURE_HOST, {}, [["52.1.2.3"]], ("52.1.2.9", 11000), 1),
            ("to_a_port_outside_the_range", _AZURE_HOST, {}, [["52.1.2.3"]], (_AZURE_WORKER, 1433), 1),
            ("to_a_private_address", _AZURE_HOST, {}, [["52.1.2.3"], ["10.0.0.5"]], (_AZURE_WORKER, 11000), 1),
            ("a_second_time", _AZURE_HOST, {}, [["52.1.2.3"]], (_AZURE_WORKER, 11000), 2),
        ]
    )
    def test_a_redirect_is_refused(self, _name, host, overrides, answers, redirect, expected_calls):
        # The server names the redirect target, and the next login would carry the password to it.
        tunnel_endpoint = ("127.0.0.1", 40000) if overrides else None
        with _direct_connect_on_cloud(*answers, tunnel_endpoint=tunnel_endpoint) as mock_connect:
            mock_connect.side_effect = [MSSQLRedirectError(*redirect), MSSQLRedirectError(*redirect), MagicMock()]
            with pytest.raises(pytds.OperationalError) as error:
                with MSSQLImplementation().connect(_make_config(host=host, **overrides), team_id=999):
                    pass

        assert mock_connect.call_count == expected_calls
        assert redirect[0] not in str(error.value)
        assert error_message_matches(str(error.value), MSSQLSource().get_non_retryable_errors())

    def test_a_redirect_to_a_name_with_a_nul_byte_is_refused_where_the_host_check_is_skipped(self):
        # The resolver reads this name as 127.0.0.1. On Cloud the host check refuses it, and a
        # self-hosted install skips that check.
        with (
            _direct_connect_on_cloud(["52.1.2.3"]) as mock_connect,
            patch(f"{_MSSQL_MODULE}.host_lookup_is_skipped", return_value=True),
        ):
            mock_connect.side_effect = [MSSQLRedirectError("127.0.0.1\x00.database.windows.net", 11000), MagicMock()]
            with pytest.raises(pytds.OperationalError) as error:
                with MSSQLImplementation().connect(_make_config(host=_AZURE_HOST), team_id=999):
                    pass

        assert mock_connect.call_count == 1
        assert error_message_matches(str(error.value), MSSQLSource().get_non_retryable_errors())


class TestConnectTranslatesTLSClose:
    def test_orderly_tls_close_is_a_retryable_closed_connection(self, mocker):
        # pyOpenSSL raises a TLS close with no text, which no retryable pattern can match.
        mocker.patch(f"{_MSSQL_MODULE}.open_ssh_tunnel").return_value.__enter__.return_value = ("localhost", 1433)
        mocker.patch(f"{_MSSQL_MODULE}.open_connection")

        with pytest.raises(pytds.ClosedConnectionError) as error:
            with MSSQLImplementation().connect(_make_config()):
                raise OpenSSL.SSL.ZeroReturnError()

        assert error_message_matches(str(error.value), MSSQLSource().get_retryable_errors())

    def test_dead_connection_fails_the_read_instead_of_the_query_after_the_probe(self, build_pipeline_mocks, mocker):
        # The catalog probe before the read swallows its errors. On a connection that died, the
        # read query after it would then fail with an error that no retryable pattern matches.
        mocker.patch.object(
            MSSQLImplementation,
            "get_table_metadata",
            side_effect=[mocker.DEFAULT, pytds.ClosedConnectionError()],
            return_value=Table(
                name="messages", parents=("dbo",), columns=[MSSQLColumn(name="id", data_type="int", nullable=False)]
            ),
        )
        with pytest.raises(pytds.ClosedConnectionError):
            _drain_source()


class _RaisingTunnel:
    """Context manager whose `__enter__` raises, standing in for paramiko's handshake EOFError."""

    def __enter__(self):
        raise EOFError()

    def __exit__(self, *args):
        return False


class TestConnectSSHTunnel:
    def test_bare_handshake_eof_is_translated_and_non_retryable(self, mocker):
        mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.open_ssh_tunnel",
            return_value=_RaisingTunnel(),
        )
        mock_connect = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.open_connection"
        )

        with pytest.raises(Exception, match=_SSH_HANDSHAKE_EOF_ERROR) as exc_info:
            with MSSQLImplementation().connect(_make_config()):
                pass

        # Cause preserved, the database connection is never attempted, and the translated
        # message is classified non-retryable so the sync stops instead of retrying forever.
        assert isinstance(exc_info.value.__cause__, EOFError)
        mock_connect.assert_not_called()
        non_retryable = MSSQLSource().get_non_retryable_errors()
        assert any(pattern in str(exc_info.value) for pattern in non_retryable.keys())


class TestMSSQLSourceNonRetryableErrors:
    @pytest.mark.parametrize(
        "error_msg",
        [
            # Azure SQL error 40615 — the server firewall rejected the client IP. Redacted shape;
            # the server name / client IP are volatile, the matched phrase is not.
            "Cannot open server 'example' requested by the login. Client with IP address "
            "'203.0.113.10' is not allowed to access the server.",
        ],
    )
    def test_firewall_block_is_non_retryable(self, error_msg):
        non_retryable = MSSQLSource().get_non_retryable_errors()
        matches = [msg for pattern, msg in non_retryable.items() if pattern in error_msg]
        assert matches, error_msg
        # The actionable firewall guidance must win over the generic catch-all, so the first match
        # can't be the message-less entry.
        assert matches[0] is not None

    @pytest.mark.parametrize(
        "error_msg",
        [
            # SQL Server error 229 on a table, in the shape of a driver that appends its own text.
            "SQL Server message 229, severity 14, state 5, procedure b'', line 1:\n"
            "b\"The SELECT permission was denied on the object 'ExistenciasProductoMagiQ', "
            "database 'VirtualMedios', schema 'dbo'.DB-Lib error message 20018, severity 14:\n"
            'General SQL Server error: Check messages from the SQL Server\n"',
            # Different object/database names must still match the stable substring.
            "The SELECT permission was denied on the object 'zzz_segtieint', database 'VirtualMedios', schema 'dbo'.",
        ],
    )
    def test_permission_denied_errors_are_non_retryable(self, error_msg):
        non_retryable = MSSQLSource().get_non_retryable_errors()
        assert any(pattern in error_msg for pattern in non_retryable.keys()), error_msg

    @pytest.mark.parametrize(
        "error_msg",
        [
            # SQL Server error 230 — the column-level counterpart of 229: some access to the
            # object, but a column-level GRANT/DENY blocks SELECT on one specific column.
            "SQL Server message 230, severity 14, state 1, procedure b'', line 1:\n"
            "b\"The SELECT permission was denied on the column 'Salary', of the object "
            "'Employees', database 'mydb', schema 'dbo'.DB-Lib error message 20018, severity 14:\n"
            'General SQL Server error: Check messages from the SQL Server\n"',
            # Different column/object/database names must still match the stable substring.
            "The SELECT permission was denied on the column 'Notes', of the object 'Tickets', "
            "database 'otherdb', schema 'dbo'.",
        ],
    )
    def test_column_permission_denied_errors_are_non_retryable(self, error_msg):
        non_retryable = MSSQLSource().get_non_retryable_errors()
        assert any(pattern in error_msg for pattern in non_retryable.keys()), error_msg

    def test_table_not_found_is_non_retryable(self, impl, cursor):
        # Drive the real raise site so the message and the rule can't drift apart: a table dropped
        # after schema discovery yields no columns from INFORMATION_SCHEMA and must stop retrying.
        cursor.__iter__.return_value = iter([])
        with pytest.raises(ValueError) as exc_info:
            impl.get_table_metadata(cursor, "dbo", "dropped_table")

        non_retryable = MSSQLSource().get_non_retryable_errors()
        assert any(pattern in str(exc_info.value) for pattern in non_retryable.keys())


class TestMSSQLSourceRetryableErrors:
    @pytest.mark.parametrize(
        "error",
        [
            pytds.OperationalError("Lock request time out period exceeded."),
            # The server closed the connection mid-stream (see `MSSQLSource.get_retryable_errors`).
            pytds.ClosedConnectionError(),
            # The network dropped the connection mid-stream. python-tds does not wrap these.
            ConnectionResetError(104, "Connection reset by peer"),
            BrokenPipeError(32, "Broken pipe"),
            # SQL Server error 1205 raised mid-stream from `cursor.fetchmany`, past the point
            # `retry_on_deadlock` can safely rerun the query (see `MSSQLSource.get_retryable_errors`).
            pytds.OperationalError(_DEADLOCK_VICTIM),
        ],
    )
    def test_transient_connection_errors_are_retryable(self, error):
        retryable = MSSQLSource().get_retryable_errors()
        assert any(pattern.lower() in str(error).lower() for pattern in retryable), str(error)

    @pytest.mark.parametrize(
        "error_msg",
        [
            # SQL Server error 1105 during an ORDER BY sort spill into tempdb.
            "(1105, b\"Could not allocate space for object 'dbo.SORT temporary run storage:  "
            "140760200970240' in database 'tempdb' because the 'PRIMARY' filegroup is full due to "
            'lack of storage space or database files reaching the maximum allowed size.")',
            "Could not allocate space for object 'dbo.sysobjvalues' in database 'tempdb' because the "
            "'SECONDARY' filegroup is full due to lack of storage space or database files reaching "
            "the maximum allowed size.",
        ],
    )
    def test_tempdb_storage_exhausted_is_retryable(self, error_msg):
        retryable = MSSQLSource().get_retryable_errors()
        assert any(pattern in error_msg for pattern in retryable), error_msg

    def test_tempdb_storage_exhausted_is_not_non_retryable(self):
        error_msg = (
            "Could not allocate space for object 'dbo.sysobjvalues' in database 'tempdb' because the "
            "'PRIMARY' filegroup is full due to lack of storage space."
        )
        non_retryable = MSSQLSource().get_non_retryable_errors()
        assert not any(pattern in error_msg for pattern in non_retryable.keys()), error_msg

    def test_tempdb_storage_exhausted_has_a_friendly_exhausted_message(self):
        exhausted = MSSQLSource().get_retry_exhausted_errors()
        error_msg = (
            "Could not allocate space for object 'dbo.SORT temporary run storage' in database "
            "'tempdb' because the 'PRIMARY' filegroup is full due to lack of storage space."
        )
        matches = [message for pattern, message in exhausted.items() if pattern in error_msg]
        assert matches, error_msg
        assert "still enabled" in matches[0]


class TestMSSQLSourceValidateCredentials:
    @pytest.fixture
    def source(self):
        return MSSQLSource()

    def test_firewall_block_returns_actionable_message_without_capturing(self, source, mocker):
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source.capture_exception"
        )
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        # Redacted Azure SQL error 40615 — real server name and client IP are volatile.
        firewall_error = pytds.OperationalError(
            "Cannot open server 'example' requested by the login. Client with IP address "
            "'203.0.113.10' is not allowed to access the server."
        )
        mocker.patch.object(source, "get_schemas", side_effect=firewall_error)

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error == _FIREWALL_BLOCKED_ERROR
        capture.assert_not_called()

    @pytest.mark.parametrize(
        "ssh_error, expected_error, captured",
        [
            (SSHGatewayClosedBeforeBannerError(), SSH_GATEWAY_CLOSED_BEFORE_BANNER_SETUP_MESSAGE, False),
            (
                BaseSSHTunnelForwarderError("Could not establish session to SSH gateway"),
                _SSH_GATEWAY_UNREACHABLE_ERROR,
                False,
            ),
            (
                BaseSSHTunnelForwarderError("Could not resolve IP address for ssh.example.com, aborting!"),
                _SSH_TUNNEL_GENERIC_ERROR,
                True,
            ),
        ],
    )
    def test_ssh_tunnel_errors_return_actionable_message(self, source, mocker, ssh_error, expected_error, captured):
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source.capture_exception"
        )
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        mocker.patch.object(source, "get_schemas", side_effect=ssh_error)

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error == expected_error
        assert capture.called is captured

    def test_lock_timeout_returns_actionable_message_without_capturing(self, source, mocker):
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source.capture_exception"
        )
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        # Real SQL Server error 1222: a metadata statement waited past `SET LOCK_TIMEOUT` for a lock
        # held by the customer's own workload.
        lock_timeout_error = pytds.OperationalError("Lock request time out period exceeded.")
        mocker.patch.object(source, "get_schemas", side_effect=lock_timeout_error)

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error == _LOCK_TIMEOUT_VALIDATION_ERROR
        capture.assert_not_called()

    @pytest.mark.parametrize(
        "driver_error, expected_error",
        [
            (
                pytds.OperationalError(
                    f"{MSSQL_SERVER_CONNECTION_FAILED_ERROR} (127.0.0.1:1433): "
                    "ConnectionResetError: [Errno 104] Connection reset by peer"
                ),
                _CONNECTION_DROPPED_ERROR,
            ),
            # The specific cause arrives inside the generic login failure, and must win over it.
            (
                pytds.OperationalError(
                    f"{MSSQL_SERVER_CONNECTION_FAILED_ERROR} (127.0.0.1:1433): "
                    "Error: You requested encryption but it is not supported by server"
                ),
                _ENCRYPTION_NOT_SUPPORTED_MESSAGE,
            ),
            # The server accepted the login and then dropped the connection on every discovery attempt.
            (pytds.ClosedConnectionError(), _CONNECTION_DROPPED_ERROR),
            (ConnectionResetError(104, "Connection reset by peer"), _CONNECTION_DROPPED_ERROR),
        ],
        ids=["login_dropped", "encryption_not_supported", "closed_after_login", "reset_after_login"],
    )
    def test_login_failure_names_likely_causes_without_capturing(self, source, mocker, driver_error, expected_error):
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source.capture_exception"
        )
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        mocker.patch.object(source, "get_schemas", side_effect=driver_error)

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error == expected_error
        capture.assert_not_called()

    @pytest.mark.parametrize(
        ("driver_error", "expected_guidance"),
        [
            # A wrong host or port fails the TCP connect in the same way as a server that cannot be
            # reached, so the copy has to cover the values and the network.
            (_UNREACHABLE, ("host and port", "firewall")),
            (
                f"{MSSQL_SERVER_UNREACHABLE_ERROR} (db.example.com:1433): {MSSQL_CONNECT_TIMED_OUT_ERROR}",
                ("public internet", "firewall", "SSH tunnel"),
            ),
        ],
    )
    def test_connect_failure_names_a_network_cause(self, source, mocker, driver_error, expected_guidance):
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        mocker.patch.object(source, "get_schemas", side_effect=pytds.OperationalError(driver_error))

        valid, error = source.validate_credentials(_make_config(), team_id=1)

        assert valid is False
        assert error is not None
        for fragment in expected_guidance:
            assert fragment in error
        assert MSSQL_SERVER_UNREACHABLE_ERROR not in error


class TestRetryOnTransientConnectionError:
    def test_does_not_retry_non_transient(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.time.sleep")
        operation = MagicMock(side_effect=pytds.OperationalError("Login failed for user 'reporting'."))

        with pytest.raises(pytds.OperationalError):
            retry_on_transient_connection_error(operation)
        assert operation.call_count == 1
        sleep.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [pytds.ClosedConnectionError(), ConnectionResetError(104, "Connection reset by peer")],
        ids=["closed_by_server", "reset_by_network"],
    )
    def test_gives_up_after_max_attempts(self, mocker, error):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.time.sleep")
        operation = MagicMock(side_effect=error)

        with pytest.raises(type(error)):
            retry_on_transient_connection_error(operation, max_attempts=3)
        assert operation.call_count == 3


class TestGetSchemasDeadline:
    def test_discovery_that_hangs_raises_before_the_activity_timeout(self, mocker):
        release = threading.Event()
        mocker.patch(f"{_MSSQL_MODULE}.open_ssh_tunnel").return_value.__enter__.return_value = ("localhost", 1433)
        mocker.patch(f"{_MSSQL_MODULE}.open_connection", side_effect=lambda *args, **kwargs: release.wait())
        mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.source"
            ".MSSQL_SCHEMA_DISCOVERY_DEADLINE_SECONDS",
            0.05,
        )

        try:
            with pytest.raises(MSSQLMetadataTimeoutError, match="SQL Server did not answer in time"):
                MSSQLSource().get_schemas(_make_config(), team_id=1)
        finally:
            release.set()

    def test_discovery_deadline_is_inside_the_activity_timeout(self):
        assert MSSQL_SCHEMA_DISCOVERY_DEADLINE_SECONDS < DISCOVER_SCHEMAS_ACTIVITY_TIMEOUT.total_seconds()


class TestGetSchemasRetriesTransientDrop:
    @pytest.mark.parametrize(
        "transient_error",
        [
            pytds.ClosedConnectionError(),
            ConnectionResetError(104, "Connection reset by peer"),
        ],
        ids=["closed_by_server", "reset_by_network"],
    )
    def test_get_schemas_retries_then_recovers(self, mocker, transient_error):
        # A transient connection death mid-discovery must retry the whole connect-and-discover cycle
        # in-process instead of failing the activity on the first blip.
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.time.sleep")
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.open_connection",
            return_value=mock_conn,
        )
        get_columns = mocker.patch.object(
            MSSQLImplementation,
            "get_columns",
            side_effect=[transient_error, {}],
        )

        schemas = MSSQLSource().get_schemas(_make_config(), team_id=1)

        assert schemas == []
        assert get_columns.call_count == 2


class TestRetryOnDeadlock:
    def _deadlock_victim(self) -> pytds.OperationalError:
        return pytds.OperationalError(_DEADLOCK_VICTIM)

    def test_does_not_retry_non_deadlock(self, mocker):
        sleep = mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.time.sleep")
        operation = MagicMock(side_effect=pytds.OperationalError("Login failed for user 'reporting'."))

        with pytest.raises(pytds.OperationalError):
            retry_on_deadlock(operation)
        assert operation.call_count == 1
        sleep.assert_not_called()

    def test_gives_up_after_max_attempts(self, mocker):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.time.sleep")
        operation = MagicMock(side_effect=self._deadlock_victim())

        with pytest.raises(pytds.OperationalError):
            retry_on_deadlock(operation, max_attempts=3)
        assert operation.call_count == 3
