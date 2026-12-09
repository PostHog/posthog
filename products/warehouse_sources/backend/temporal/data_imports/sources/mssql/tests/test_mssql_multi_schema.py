import pytest
from unittest.mock import MagicMock

import pytds

from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import Table
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mssql import MSSQLSourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.connection import (
    MSSQL_RESPONSE_TOO_LARGE_ERROR,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql import (
    MSSQLColumn,
    MSSQLImplementation,
    _columns_read_as_stored,
    _filter_qualified_tables,
)


def _make_config(**overrides) -> MSSQLSourceConfig:
    defaults: dict = {
        "host": "localhost",
        "port": 1433,
        "database": "warehouse",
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


def _conn_with_rows(rows: list[tuple]) -> tuple[MagicMock, MagicMock]:
    """A mock connection whose single cursor yields `rows` for both iteration and fetchall."""
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.__iter__.return_value = iter(rows)
    cursor.fetchall.return_value = rows
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


@pytest.fixture
def impl() -> MSSQLImplementation:
    return MSSQLImplementation()


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestFilterQualifiedTables:
    def test_legacy_bare_name_matches_every_namespace(self):
        all_tables = {"dbo.users": [("id", "int", False)], "sales.users": [("uid", "int", False)]}
        assert set(_filter_qualified_tables(all_tables, ["users"]).keys()) == {"dbo.users", "sales.users"}


# ---------------------------------------------------------------------------
# Discovery — blank namespace vs single-namespace fast path
# ---------------------------------------------------------------------------


class TestGetColumns:
    def test_single_schema_pushes_names_filter(self, impl):
        rows = [("dbo", "users", "id", "int", 0)]
        conn, cursor = _conn_with_rows(rows)
        impl.get_columns(conn, _make_config(schema="dbo"), ["users"])
        sql, params = cursor.execute.call_args.args
        assert "table_name IN (%(name_0)s)" in sql
        assert params["name_0"] == "users"

    def test_names_past_the_parameter_limit_of_one_request_go_in_several_queries(self, impl):
        # SQL Server refuses a request with more than 2100 parameters, and each name is one.
        names = [f"table_{index}" for index in range(2500)]
        conn, cursor = _conn_with_rows([])
        impl.get_columns(conn, _make_config(schema="dbo"), names)
        sent = [name for call in cursor.execute.call_args_list for key, name in call.args[1].items() if key != "schema"]
        assert sent == names
        assert all(len(call.args[1]) < 2100 for call in cursor.execute.call_args_list)

    def test_multi_schema_filters_qualified_names_in_python(self, impl):
        rows = [
            ("dbo", "users", "id", "int", 0),
            ("sales", "users", "uid", "int", 0),
        ]
        conn, cursor = _conn_with_rows(rows)
        result = impl.get_columns(conn, _make_config(schema=""), ["sales.users"])
        assert set(result.keys()) == {"sales.users"}
        # Names aren't pushed into SQL in multi-schema mode (they arrive qualified).
        sql, _params = cursor.execute.call_args.args
        assert "table_name IN" not in sql


class TestGetSourceMetadata:
    @pytest.mark.parametrize(
        "schema,tables,expected_schema,expected_table",
        [
            (
                "",
                ["dbo.users", "sales.orders"],
                {"dbo.users": "dbo", "sales.orders": "sales"},
                {"dbo.users": "users", "sales.orders": "orders"},
            ),
            ("dbo", ["users"], {"users": "dbo"}, {"users": "users"}),
        ],
    )
    def test_splits_namespace(self, impl, schema, tables, expected_schema, expected_table):
        meta = impl.get_source_metadata(MagicMock(), _make_config(schema=schema), tables)
        assert meta.schema_by_table == expected_schema
        assert meta.table_name_by_table == expected_table
        assert meta.catalog_by_table == dict.fromkeys(tables, "warehouse")


class TestGetPrimaryKeys:
    def test_multi_schema_keys_by_qualified_name(self, impl):
        rows = [("dbo", "users", "id"), ("sales", "users", "uid")]
        conn, cursor = _conn_with_rows(rows)
        result = impl.get_primary_keys(conn, _make_config(schema=""), ["dbo.users", "sales.users"])
        assert result == {"dbo.users": ["id"], "sales.users": ["uid"]}
        sql, params = cursor.execute.call_args.args
        assert "db[_]" in sql
        # Scan is bounded server-side by the unqualified table names.
        assert "t.name IN (%(name_0)s)" in sql
        assert params["name_0"] == "users"

    def test_single_schema_keys_by_bare_name(self, impl):
        rows = [("dbo", "users", "id"), ("dbo", "users", "email")]
        conn, cursor = _conn_with_rows(rows)
        result = impl.get_primary_keys(conn, _make_config(schema="dbo"), ["users"])
        assert result == {"users": ["id", "email"]}
        sql, params = cursor.execute.call_args.args
        assert "s.name = %(schema)s" in sql
        assert params["schema"] == "dbo"

    @pytest.mark.parametrize("schema,tables", [("", ["dbo.users"]), ("dbo", ["users"])])
    def test_unexpected_row_shape_degrades_to_no_primary_keys(self, impl, schema, tables):
        rows = [("dbo", "users", "id", "int", 0)]
        conn, _cursor = _conn_with_rows(rows)
        result = impl.get_primary_keys(conn, _make_config(schema=schema), tables)
        assert result == dict.fromkeys(tables)


class TestGetLeadingIndexColumns:
    @pytest.mark.parametrize(
        "schema,tables,rows,expected",
        [
            (
                "",
                ["dbo.users", "sales.orders"],
                [("dbo", "users", "created_at"), ("sales", "orders", "ts")],
                {"dbo.users": {"created_at"}, "sales.orders": {"ts"}},
            ),
            ("dbo", ["users"], [("dbo", "users", "created_at")], {"users": {"created_at"}}),
        ],
    )
    def test_keys_by_namespace(self, impl, schema, tables, rows, expected):
        conn, cursor = _conn_with_rows(rows)
        result = impl.get_leading_index_columns(conn, _make_config(schema=schema), tables)
        assert result == expected
        sql, _params = cursor.execute.call_args.args
        assert "t.name IN (%(name_0)s" in sql


# ---------------------------------------------------------------------------
# Per-row routing in build_pipeline
# ---------------------------------------------------------------------------


@pytest.fixture
def routing_mocks(mocker):
    """Capture the (schema, table) the streaming-metadata methods receive, mocking the connection."""
    captured: dict[str, tuple[str, str]] = {}

    def fake_metadata(self, cursor, schema, table_name):
        captured["metadata"] = (schema, table_name)
        return Table(
            name=table_name,
            parents=(schema,),
            columns=[MSSQLColumn(name="id", data_type="int", nullable=False)],
        )

    def fake_pks(self, cursor, schema, table_name):
        captured["pks"] = (schema, table_name)
        return ["id"]

    mocker.patch.object(MSSQLImplementation, "get_table_metadata", fake_metadata)
    mocker.patch.object(MSSQLImplementation, "get_primary_keys_for_table", fake_pks)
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

    mocker.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql.open_connection",
        return_value=mock_connection,
    )
    return captured


class TestBuildPipelineRouting:
    def test_raises_when_namespace_indeterminate(self, routing_mocks):
        # Blank config schema, no metadata, bare name — nothing resolves a namespace, so the
        # row is broken: fail loudly rather than guess.
        inputs = _make_inputs(schema_name="messages")
        with pytest.raises(ValueError, match="Schema is missing"):
            MSSQLImplementation().build_pipeline(_make_config(schema=""), inputs)


class TestColumnsReadAsStored:
    def test_returns_the_masked_and_encrypted_columns(self):
        _, cursor = _conn_with_rows([("email",), ("ssn",)])
        assert _columns_read_as_stored(cursor, "dbo", "users", MagicMock()) == {"email", "ssn"}

    @pytest.mark.parametrize("number, raises", [(207, False), (1222, True)], ids=["older_server", "lock_timeout"])
    def test_only_a_server_without_these_catalog_columns_means_no_such_column(self, number, raises):
        # Any other failure leaves the answer unknown. Read as "none", it would convert a masked or
        # an encrypted column, which loses the mask or fails the read.
        error = pytds.ProgrammingError("Invalid column name 'is_masked'.")
        error.number = number
        _, cursor = _conn_with_rows([])
        cursor.execute.side_effect = error
        if raises:
            with pytest.raises(pytds.ProgrammingError):
                _columns_read_as_stored(cursor, "dbo", "users", MagicMock())
        else:
            assert _columns_read_as_stored(cursor, "dbo", "users", MagicMock()) == frozenset()


def _lock_timeout_error() -> pytds.OperationalError:
    error = pytds.OperationalError("Lock request time out period exceeded.")
    error.number = 1222
    return error


@pytest.mark.parametrize(
    "lookup",
    [
        lambda impl, conn, cursor: impl.get_primary_keys(conn, _make_config(schema="dbo"), ["users"]),
        lambda impl, conn, cursor: impl.get_leading_index_columns(conn, _make_config(schema="dbo"), ["users"]),
        lambda impl, conn, cursor: impl.get_unique_indexes_for_table(cursor, "dbo", "users", MagicMock()),
    ],
    ids=["primary_keys", "leading_index_columns", "unique_indexes"],
)
@pytest.mark.parametrize(
    "error",
    [
        pytds.OperationalError(f"{MSSQL_RESPONSE_TOO_LARGE_ERROR} (10 values)"),
        pytds.ClosedConnectionError(),
        TimeoutError("timed out"),
        _lock_timeout_error(),
    ],
    ids=["size_limit", "dropped", "timed_out", "lock_timeout"],
)
def test_catalog_lookup_fails_on_a_connection_failure_instead_of_guessing(impl, lookup, error):
    conn, cursor = _conn_with_rows([])
    cursor.execute.side_effect = error
    with pytest.raises(type(error)):
        lookup(impl, conn, cursor)
