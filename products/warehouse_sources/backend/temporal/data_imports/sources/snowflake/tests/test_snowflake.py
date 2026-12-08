from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from unittest.mock import MagicMock, patch

import pyarrow as pa
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from snowflake.connector.errors import DatabaseError, HttpError, OperationalError, ProgrammingError

from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ResumableSource,
    error_message_matches,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.snowflake import (
    SnowflakeSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import source_requires_ssl
from products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake import (
    _SNOWFLAKE_LOGIN_TIMEOUT_SECONDS,
    _SNOWFLAKE_NETWORK_TIMEOUT_SECONDS,
    _SNOWFLAKE_QUERY_TIMEOUT_SECONDS,
    _SNOWFLAKE_ROW_COUNT_TIMEOUT_SECONDS,
    SnowflakeImplementation,
    SnowflakeResumeState,
    _batch_checkpoint,
    _build_query,
    _parse_clustering_key_leading_column,
    _split_display_name,
    filter_snowflake_incremental_fields,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source import SnowflakeSource
from products.warehouse_sources.backend.types import IncrementalFieldType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _generate_pem_key() -> str:
    """Generate a real PEM-encoded RSA key so `serialization.load_pem_private_key` succeeds."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048, backend=default_backend())
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _make_config(auth_type: str = "password", **overrides) -> SnowflakeSourceConfig:
    auth: dict
    if auth_type == "password":
        auth = {"selection": "password", "user": "u", "password": "p"}
    else:
        auth = {
            "selection": "keypair",
            "user": "u",
            "private_key": _generate_pem_key(),
            "passphrase": "",
        }
    defaults: dict = {
        "account_id": "acc",
        "database": "DB",
        "warehouse": "WH",
        "schema": "PUBLIC",
        "role": "ROLE",
        "auth_type": auth,
    }
    defaults.update(overrides)
    return SnowflakeSourceConfig.from_dict(defaults)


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
# Module-level pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "clustering_key,expected",
    [
        # Snowflake stores clustering keys wrapped in LINEAR(...). Unquoted
        # identifiers are uppercased to match the form Snowflake returns from
        # INFORMATION_SCHEMA.COLUMNS — otherwise the source-level membership
        # check `field_name in indexed_cols` misses on every clustering key
        # that was written in lowercase.
        ("LINEAR(created_at)", "CREATED_AT"),
        ("LINEAR(created_at, user_id)", "CREATED_AT"),
        ("LINEAR(CreatedAt)", "CREATEDAT"),
        # Quoted identifiers preserve case sensitivity in Snowflake — strip the
        # quotes and keep the case as-written.
        ('LINEAR("CreatedAt", user_id)', "CreatedAt"),
        ('LINEAR("created_at")', "created_at"),
        # Older / non-LINEAR forms appear unwrapped in INFORMATION_SCHEMA.
        ("created_at", "CREATED_AT"),
        ("  created_at  ", "CREATED_AT"),
        # Function expressions don't accelerate WHERE col >= … on the column
        # they wrap, so we conservatively report no leading column.
        ("LINEAR(DATE_TRUNC('day', created_at))", None),
        # Empty / malformed inputs.
        ("", None),
        (None, None),
        ("LINEAR(", None),
    ],
)
def test_parse_clustering_key_leading_column(clustering_key, expected):
    assert _parse_clustering_key_leading_column(clustering_key) == expected


@pytest.mark.parametrize(
    "display_name,default_schema,expected",
    [
        # Bare name uses the configured schema (single-schema source).
        ("users", "PUBLIC", ("PUBLIC", "users")),
        ("users", None, (None, "users")),
        # Qualified name splits; the dotted schema wins over the default.
        ("analytics.users", "PUBLIC", ("analytics", "users")),
        ("analytics.users", None, ("analytics", "users")),
        # Whitespace-only dotted prefix normalizes away and falls back to the default.
        ("   .users", "PUBLIC", ("PUBLIC", "users")),
    ],
)
def test_split_display_name(display_name, default_schema, expected):
    assert _split_display_name(display_name, default_schema) == expected


class TestFilterIncrementalFields:
    @pytest.mark.parametrize(
        "data_type,expected",
        [
            ("TIMESTAMP_NTZ", IncrementalFieldType.Timestamp),
            ("timestamp_ltz", IncrementalFieldType.Timestamp),
            ("date", IncrementalFieldType.Date),
            ("datetime", IncrementalFieldType.DateTime),
            ("NUMBER", IncrementalFieldType.Numeric),
            ("numeric", IncrementalFieldType.Numeric),
        ],
    )
    def test_picks_up_supported_types(self, data_type, expected):
        out = filter_snowflake_incremental_fields([("c", data_type, True)])
        assert out == [("c", expected, True)]

    def test_drops_unsupported(self):
        assert filter_snowflake_incremental_fields([("c", "varchar", True)]) == []


class TestBuildQuery:
    def test_incremental_requires_field(self):
        with pytest.raises(ValueError, match="incremental_field"):
            _build_query("DB", "PUBLIC", "t", True, None, None, None)

    def test_incremental_uses_operator_and_orders(self):
        sql, params = _build_query("DB", "PUBLIC", "t", True, "created_at", IncrementalFieldType.DateTime, "2025-01-01")
        assert 'WHERE "created_at"' in sql
        assert sql.endswith(' ORDER BY "created_at" ASC')
        assert params == ("DB.PUBLIC.t", "2025-01-01")

    def test_incremental_seeds_initial_value_when_missing(self):
        # None last-value triggers fallback to incremental_type_to_initial_value
        _, params = _build_query("DB", "PUBLIC", "t", True, "created_at", IncrementalFieldType.DateTime, None)
        assert params[1] is not None

    def test_incremental_field_with_space_is_quoted_not_rejected(self):
        # Real Snowflake column names can contain spaces (e.g. "Date Established").
        sql, _ = _build_query("DB", "PUBLIC", "t", True, "Date Established", IncrementalFieldType.DateTime, None)
        assert 'WHERE "Date Established"' in sql
        assert 'ORDER BY "Date Established" ASC' in sql


class TestBuildQueryResume:
    def test_full_refresh_orders_by_key_without_resume(self):
        sql, params = _build_query("DB", "PUBLIC", "t", False, None, None, None, order_by_key="ID")
        assert sql.endswith('ORDER BY "ID" ASC')
        assert "WHERE" not in sql
        assert params == ("DB.PUBLIC.t",)

    def test_full_refresh_resume_bounds_scan_before_filters(self):
        sql, params = _build_query(
            "DB",
            "PUBLIC",
            "t",
            False,
            None,
            None,
            None,
            row_filters=[ValidatedRowFilter(column="AGE", operator=">", value=21, category=ColumnTypeCategory.INTEGER)],
            order_by_key="ID",
            resume_value=500,
        )
        assert 'WHERE "ID" > %s AND "AGE" > %s ORDER BY "ID" ASC' in sql
        assert params == ("DB.PUBLIC.t", 500, 21)

    def test_incremental_resume_is_inclusive(self):
        # The checkpoint is a persisted batch's max, and rows sharing it can sit in the next batch —
        # a strict bound would skip them, so the resume re-reads the boundary and the merge dedups.
        sql, params = _build_query(
            "DB",
            "PUBLIC",
            "t",
            True,
            "created_at",
            IncrementalFieldType.DateTime,
            "2025-01-01",
            resume_value="2025-06-01",
        )
        assert 'WHERE "created_at" >= %s' in sql
        assert params == ("DB.PUBLIC.t", "2025-06-01")


class TestBatchCheckpoint:
    def test_takes_max_of_order_column(self):
        batch = pa.RecordBatch.from_pydict({"ID": [3, 9, 5], "V": ["a", "b", "c"]})
        assert _batch_checkpoint(batch, "ID") == SnowflakeResumeState(order_column="ID", last_value=9)

    def test_coerces_timestamps_to_iso_for_json_state(self):
        # The state crosses Redis as JSON; a raw datetime would fail the dump and lose the checkpoint.
        batch = pa.RecordBatch.from_pydict({"created_at": [datetime(2026, 1, 2, 3, 4, 5)]})
        state = _batch_checkpoint(batch, "created_at")
        assert state is not None
        assert state.last_value == "2026-01-02T03:04:05"

    def test_missing_or_empty_column_yields_no_checkpoint(self):
        batch = pa.RecordBatch.from_pydict({"ID": [1]})
        assert _batch_checkpoint(batch, "OTHER") is None
        empty = pa.RecordBatch.from_pydict({"ID": pa.array([None], type=pa.int64())})
        assert _batch_checkpoint(empty, "ID") is None


class TestBuildQueryRowFilters:
    def _filter(self, column, operator, value, category=ColumnTypeCategory.INTEGER):
        return ValidatedRowFilter(column=column, operator=operator, value=value, category=category)

    def test_full_refresh_appends_filters_after_table_ref(self):
        sql, params = _build_query(
            "DB", "PUBLIC", "t", False, None, None, None, row_filters=[self._filter("AGE", ">", 21)]
        )
        assert 'WHERE "AGE" > %s' in sql
        # Positional order: IDENTIFIER table ref first, then the filter value.
        assert params == ("DB.PUBLIC.t", 21)

    def test_incremental_orders_table_then_incremental_then_filters(self):
        sql, params = _build_query(
            "DB",
            "PUBLIC",
            "t",
            True,
            "created_at",
            IncrementalFieldType.DateTime,
            "2025-01-01",
            row_filters=[self._filter("AGE", ">", 21), self._filter("SCORE", "<=", 100)],
        )
        assert 'WHERE "created_at" > %s AND "AGE" > %s AND "SCORE" <= %s ORDER BY "created_at" ASC' in sql
        # Critical: positional values must be (table_ref, incremental_value, *filter_values) in order.
        assert params == ("DB.PUBLIC.t", "2025-01-01", 21, 100)

    def test_value_never_interpolated(self):
        sql, params = _build_query(
            "DB",
            "PUBLIC",
            "t",
            False,
            None,
            None,
            None,
            row_filters=[
                ValidatedRowFilter(
                    column="NAME", operator="=", value="x'; DROP TABLE y; --", category=ColumnTypeCategory.STRING
                )
            ],
        )
        assert "DROP TABLE" not in sql
        assert params == ("DB.PUBLIC.t", "x'; DROP TABLE y; --")

    def test_in_filter_positional_values_in_order(self):
        sql, params = _build_query(
            "DB",
            "PUBLIC",
            "t",
            True,
            "created_at",
            IncrementalFieldType.DateTime,
            "2025-01-01",
            row_filters=[self._filter("AGE", "IN", [21, 30, 40])],
        )
        assert 'WHERE "created_at" > %s AND "AGE" IN (%s, %s, %s)' in sql
        # table_ref, incremental_value, then each IN element in order.
        assert params == ("DB.PUBLIC.t", "2025-01-01", 21, 30, 40)


class TestBuildQueryEnabledColumns:
    def test_full_refresh_none_uses_select_star(self):
        sql, _ = _build_query("DB", "PUBLIC", "t", False, None, None, None, enabled_columns=None, primary_keys=["id"])
        assert sql.startswith("SELECT * FROM IDENTIFIER(%s)")

    def test_full_refresh_subset_projects_pk_retained(self):
        sql, _ = _build_query(
            "DB", "PUBLIC", "t", False, None, None, None, enabled_columns=["EMAIL"], primary_keys=["ID"]
        )
        assert sql.startswith('SELECT "EMAIL", "ID" FROM IDENTIFIER(%s)')

    def test_full_refresh_subset_keeps_incremental_field(self):
        sql, _ = _build_query(
            "DB",
            "PUBLIC",
            "t",
            False,
            None,
            None,
            None,
            enabled_columns=["EMAIL"],
            primary_keys=["ID"],
        )
        assert '"EMAIL"' in sql
        assert '"ID"' in sql

    def test_incremental_subset_retains_incremental_field(self):
        sql, params = _build_query(
            "DB",
            "PUBLIC",
            "t",
            True,
            "CREATED_AT",
            IncrementalFieldType.DateTime,
            "2025-01-01",
            enabled_columns=["EMAIL"],
            primary_keys=["ID"],
        )
        assert sql.startswith('SELECT "EMAIL", "ID", "CREATED_AT" FROM IDENTIFIER(%s)')
        assert 'WHERE "CREATED_AT"' in sql
        assert 'ORDER BY "CREATED_AT" ASC' in sql
        assert params == ("DB.PUBLIC.t", "2025-01-01")


# ---------------------------------------------------------------------------
# Implementation fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def impl() -> SnowflakeImplementation:
    return SnowflakeImplementation()


@pytest.fixture
def logger() -> MagicMock:
    return MagicMock()


@pytest.fixture
def cursor() -> MagicMock:
    c = MagicMock()
    c.__enter__.return_value = c
    c.fetchall.return_value = []
    c.fetchone.return_value = None
    return c


# ---------------------------------------------------------------------------
# connect() — keypair auth passes DER bytes in-memory (no tempfile)
# ---------------------------------------------------------------------------


class TestConnect:
    def test_keypair_passes_der_bytes_in_memory(self, impl):
        # Regression guard: the pre-refactor streaming path never wrote the
        # private key to disk. Make sure `connect()` matches it — DER bytes
        # via `private_key=`, no `private_key_file` kwarg.
        with patch("snowflake.connector.connect") as mock_connect:
            mock_connect.return_value.__enter__.return_value = MagicMock()
            with impl.connect(_make_config("keypair")):
                pass
            kwargs = mock_connect.call_args.kwargs
            assert "private_key_file" not in kwargs
            assert isinstance(kwargs["private_key"], bytes)
            # Sanity-check it's a DER-encoded PKCS8 blob the connector can parse.
            serialization.load_der_private_key(kwargs["private_key"], password=None, backend=default_backend())

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_blank_schema_reaches_connector_as_none(self, impl, blank):
        # `schema=""` would make the connector try `USE SCHEMA ""` (invalid) — normalize to None.
        with patch("snowflake.connector.connect") as mock_connect:
            mock_connect.return_value.__enter__.return_value = MagicMock()
            with impl.connect(_make_config(schema=blank)):
                pass
            assert mock_connect.call_args.kwargs["schema"] is None

    def test_set_schema_reaches_connector(self, impl):
        with patch("snowflake.connector.connect") as mock_connect:
            mock_connect.return_value.__enter__.return_value = MagicMock()
            with impl.connect(_make_config(schema="SALES")):
                pass
            assert mock_connect.call_args.kwargs["schema"] == "SALES"

    def test_bounds_network_timeout(self, impl):
        # Without a bounded `network_timeout` the connector retries a stalled request forever, so the
        # threaded sync activity hangs until Temporal cancels it mid socket-read (a noisy WantReadError
        # / "Cancelled"). Keep a finite bound so the stall becomes a fast, retryable error instead.
        with patch("snowflake.connector.connect") as mock_connect:
            mock_connect.return_value.__enter__.return_value = MagicMock()
            with impl.connect(_make_config()):
                pass
            assert mock_connect.call_args.kwargs["login_timeout"] == _SNOWFLAKE_LOGIN_TIMEOUT_SECONDS
            network_timeout = mock_connect.call_args.kwargs["network_timeout"]
            # A finite, positive bound is the invariant. `0` reads as infinite to the connector, so
            # guard that explicitly — equality alone can't catch the constant regressing to `0`.
            assert network_timeout == _SNOWFLAKE_NETWORK_TIMEOUT_SECONDS
            assert network_timeout > 0


class TestSourceRequiresSsl:
    def test_handles_config_without_ssh_tunnel(self):
        # `source_requires_ssl` is shared with Postgres/MySQL whose configs carry an `ssh_tunnel`.
        # The Snowflake config has none, so a naive `source_config.ssh_tunnel` access 500s on create.
        source = ExternalDataSource(created_at=datetime.now(UTC))
        assert source_requires_ssl(source, _make_config()) is True


# ---------------------------------------------------------------------------
# Listing methods — they take a pre-opened connection
# ---------------------------------------------------------------------------


def _conn_with_cursor(cursor: MagicMock) -> MagicMock:
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn


class TestGetColumns:
    def test_groups_columns_by_table(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("PUBLIC", "users", "id", "NUMBER", "NO"),
            ("PUBLIC", "users", "email", "VARCHAR", "YES"),
            ("PUBLIC", "orders", "id", "NUMBER", "NO"),
        ]
        conn = _conn_with_cursor(cursor)
        result = impl.get_columns(conn, _make_config(), names=None)
        # Single-schema source keeps bare table names.
        assert set(result.keys()) == {"users", "orders"}
        assert ("id", "NUMBER", False) in result["users"]
        assert ("email", "VARCHAR", True) in result["users"]

    def test_filters_by_names(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("PUBLIC", "users", "id", "NUMBER", "NO"),
            ("PUBLIC", "orders", "id", "NUMBER", "NO"),
        ]
        conn = _conn_with_cursor(cursor)
        result = impl.get_columns(conn, _make_config(), names=["users"])
        assert list(result.keys()) == ["users"]

    def test_single_schema_filters_by_configured_schema(self, impl, cursor):
        cursor.fetchall.return_value = []
        conn = _conn_with_cursor(cursor)
        impl.get_columns(conn, _make_config(schema="SALES"), names=None)
        sql = cursor.execute.call_args.args[0]
        params = cursor.execute.call_args.args[1]
        assert "table_schema = %(schema)s" in sql
        assert params == {"schema": "SALES"}

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_blank_schema_discovers_all_namespaces_qualified(self, impl, cursor, blank):
        cursor.fetchall.return_value = [
            ("analytics", "users", "id", "NUMBER", "NO"),
            ("sales", "users", "id", "NUMBER", "NO"),
            ("sales", "orders", "id", "NUMBER", "NO"),
        ]
        conn = _conn_with_cursor(cursor)
        result = impl.get_columns(conn, _make_config(schema=blank), names=None)
        # Same table name in two schemas must stay distinct and qualified.
        assert set(result.keys()) == {"analytics.users", "sales.users", "sales.orders"}
        sql = cursor.execute.call_args.args[0]
        assert "table_schema != %(system_schema)s" in sql
        assert cursor.execute.call_args.args[1] == {"system_schema": "INFORMATION_SCHEMA"}

    def test_blank_schema_filters_by_qualified_names(self, impl, cursor):
        cursor.fetchall.return_value = [
            ("analytics", "users", "id", "NUMBER", "NO"),
            ("sales", "users", "id", "NUMBER", "NO"),
        ]
        conn = _conn_with_cursor(cursor)
        result = impl.get_columns(conn, _make_config(schema=""), names=["sales.users"])
        assert list(result.keys()) == ["sales.users"]

    def test_qualified_name_falls_back_to_bare_discovery_key(self, impl, cursor):
        # Mid-migration a row may be requested qualified while a configured-schema source still
        # discovers it bare — keep the requested (qualified) key, mapped to the bare columns.
        cursor.fetchall.return_value = [("PUBLIC", "users", "id", "NUMBER", "NO")]
        conn = _conn_with_cursor(cursor)
        result = impl.get_columns(conn, _make_config(schema="PUBLIC"), names=["PUBLIC.users"])
        assert result == {"PUBLIC.users": [("id", "NUMBER", False)]}


def _pk_description() -> list[MagicMock]:
    """`SHOW PRIMARY KEYS IN SCHEMA` description: table_name, column_name, key_sequence at 0,1,2."""
    cols = []
    for col_name in ("table_name", "column_name", "key_sequence"):
        desc = MagicMock()
        desc.name = col_name
        cols.append(desc)
    return cols


class TestGetPrimaryKeys:
    def test_extracts_pk_column_names(self, impl, cursor):
        cursor.description = _pk_description()
        cursor.__iter__.return_value = iter([("t", "id", 1)])
        conn = _conn_with_cursor(cursor)
        out = impl.get_primary_keys(conn, _make_config(), tables=["t"])
        assert out["t"] == ["id"]
        # Batched per schema, not per table.
        sql = cursor.execute.call_args.args[0]
        assert "SHOW PRIMARY KEYS IN SCHEMA" in sql
        assert '"DB"."PUBLIC"' in sql

    def test_orders_composite_key_by_sequence(self, impl, cursor):
        cursor.description = _pk_description()
        cursor.__iter__.return_value = iter([("t", "b", 2), ("t", "a", 1)])
        conn = _conn_with_cursor(cursor)
        out = impl.get_primary_keys(conn, _make_config(), tables=["t"])
        assert out["t"] == ["a", "b"]

    def test_swallows_per_schema_failure(self, impl, cursor):
        # Per-schema failure leaves the None placeholder so schema discovery keeps going
        cursor.execute.side_effect = Exception("permission denied")
        conn = _conn_with_cursor(cursor)
        out = impl.get_primary_keys(conn, _make_config(), tables=["t"])
        assert out == {"t": None}

    def test_multi_schema_routes_keys_to_qualified_display_names(self, impl, cursor):
        cursor.description = _pk_description()
        # One SHOW per distinct schema, in sorted order: analytics, then sales.
        cursor.__iter__.side_effect = [
            iter([("users", "id", 1)]),
            iter([("users", "uuid", 1), ("orders", "id", 1)]),
        ]
        conn = _conn_with_cursor(cursor)
        out = impl.get_primary_keys(
            conn, _make_config(schema=""), tables=["analytics.users", "sales.users", "sales.orders"]
        )
        assert out == {"analytics.users": ["id"], "sales.users": ["uuid"], "sales.orders": ["id"]}
        assert cursor.execute.call_count == 2


class TestGetLeadingIndexColumns:
    def test_returns_leading_column_set_per_table(self, impl, cursor):
        cursor.__iter__.return_value = iter([("PUBLIC", "users", "LINEAR(created_at)"), ("PUBLIC", "orders", None)])
        conn = _conn_with_cursor(cursor)
        out = impl.get_leading_index_columns(conn, _make_config(), tables=["users", "orders"])
        assert out is not None
        assert out["users"] == {"CREATED_AT"}
        assert out["orders"] == set()

    def test_returns_none_on_failure(self, impl, cursor):
        # Discovery failure returns None so caller defaults to no warning
        cursor.execute.side_effect = Exception("perm")
        conn = _conn_with_cursor(cursor)
        assert impl.get_leading_index_columns(conn, _make_config(), tables=["t"]) is None

    def test_multi_schema_maps_clustering_keys_to_qualified_names(self, impl, cursor):
        # Same table name across schemas must not cross-contaminate clustering keys.
        cursor.__iter__.return_value = iter(
            [
                ("analytics", "users", "LINEAR(created_at)"),
                ("sales", "users", "LINEAR(signed_up)"),
            ]
        )
        conn = _conn_with_cursor(cursor)
        out = impl.get_leading_index_columns(conn, _make_config(schema=""), tables=["analytics.users", "sales.users"])
        assert out is not None
        assert out["analytics.users"] == {"CREATED_AT"}
        assert out["sales.users"] == {"SIGNED_UP"}
        # The query matches exact (schema, table) pairs, not a schemas × table-names cross-product.
        assert cursor.execute.call_args.args[1] == ("DB", "analytics", "users", "sales", "users")


class TestGetSourceMetadata:
    def test_single_schema_pins_configured_namespace(self, impl):
        meta = impl.get_source_metadata(MagicMock(), _make_config(schema="PUBLIC"), tables=["users"])
        assert meta.catalog_by_table == {"users": "DB"}
        assert meta.schema_by_table == {"users": "PUBLIC"}
        assert meta.table_name_by_table == {"users": "users"}

    def test_multi_schema_splits_qualified_display_names(self, impl):
        meta = impl.get_source_metadata(MagicMock(), _make_config(schema=""), tables=["analytics.users", "sales.users"])
        assert meta.catalog_by_table == {"analytics.users": "DB", "sales.users": "DB"}
        assert meta.schema_by_table == {"analytics.users": "analytics", "sales.users": "sales"}
        assert meta.table_name_by_table == {"analytics.users": "users", "sales.users": "users"}


# ---------------------------------------------------------------------------
# Per-cursor metadata methods
# ---------------------------------------------------------------------------


class TestGetPrimaryKeysForTable:
    def test_returns_keys_when_present(self, impl, cursor):
        desc = MagicMock()
        desc.name = "column_name"
        cursor.description = [desc]
        cursor.__iter__.return_value = iter([("id",), ("email",)])
        assert impl.get_primary_keys_for_table(cursor, "DB", "PUBLIC", "t") == ["id", "email"]

    def test_raises_when_column_name_missing(self, impl, cursor):
        # Cursor description without `column_name` shouldn't silently return None — it's a Snowflake driver shape change worth surfacing.
        desc = MagicMock()
        desc.name = "something_else"
        cursor.description = [desc]
        with pytest.raises(ValueError, match="column_name"):
            impl.get_primary_keys_for_table(cursor, "DB", "PUBLIC", "t")

    def test_returns_none_when_show_fails(self, impl, cursor):
        # A transient/permission SHOW failure must degrade to None so the pipeline falls back to a
        # persisted or `id`-column PK, instead of crashing the incremental merge intermittently.
        cursor.execute.side_effect = Exception("does not exist or not authorized")
        assert impl.get_primary_keys_for_table(cursor, "DB", "PUBLIC", "t") is None

    @pytest.mark.parametrize(
        "error_msg,expect_capture",
        [
            # Table/schema dropped, renamed, or grant revoked after discovery — already classified
            # as user/upstream and non-retryable by SnowflakeSource; not worth reporting as a bug.
            (
                "002003 (42S02): 01c5ed45-0a1f-ee98-0067-5f032313bb4a: SQL compilation error:\n"
                "Table 'DB.PUBLIC.T' does not exist or not authorized.",
                False,
            ),
            # Snowflake's backend was briefly unavailable — a self-recovering blip already
            # classified as retryable elsewhere; not worth reporting as a bug.
            ("290503: 290503: HTTP 503: Service Unavailable", False),
            # Anything else is unexpected and should still be surfaced.
            ("some other driver failure", True),
        ],
    )
    def test_captures_only_unexpected_show_failures(self, impl, cursor, error_msg, expect_capture):
        cursor.execute.side_effect = Exception(error_msg)
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake.capture_exception"
        ) as mock_capture:
            assert impl.get_primary_keys_for_table(cursor, "DB", "PUBLIC", "t") is None
        assert mock_capture.called is expect_capture


class TestGetRowsToSync:
    def test_returns_count(self, impl, cursor, logger):
        cursor.fetchone.return_value = (321,)
        assert impl.get_rows_to_sync(cursor, "SELECT 1", (), logger) == 321
        # The count runs before the first row on each attempt, so it must not get the long limit
        # of the read.
        assert cursor.execute.call_args.kwargs["timeout"] == _SNOWFLAKE_ROW_COUNT_TIMEOUT_SECONDS

    @pytest.mark.parametrize(
        "error, expect_capture",
        [
            (RuntimeError("boom"), True),
            # The connector's error when the count reaches its `timeout`.
            (
                ProgrammingError(
                    msg="SQL execution was cancelled by the client due to a timeout. "
                    "Error message received from the server: SQL execution canceled",
                    errno=604,
                    sqlstate="57014",
                ),
                False,
            ),
        ],
        ids=["unexpected_error", "count_past_its_limit"],
    )
    def test_returns_zero_on_exception(self, impl, cursor, logger, error, expect_capture):
        # Sync must never bail because the COUNT(*) probe failed
        cursor.execute.side_effect = error
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake.capture_exception"
        ) as mock_capture:
            assert impl.get_rows_to_sync(cursor, "SELECT 1", (), logger) == 0
        assert mock_capture.called is expect_capture


# ---------------------------------------------------------------------------
# build_pipeline end-to-end (mocked driver)
# ---------------------------------------------------------------------------


class TestBuildPipeline:
    def test_builds_source_response_and_streams(self, impl):
        # Two separate cursors: one for metadata pass, one for streaming.
        metadata_cursor = MagicMock()
        metadata_cursor.__enter__.return_value = metadata_cursor
        desc = MagicMock()
        desc.name = "column_name"
        metadata_cursor.description = [desc]
        metadata_cursor.__iter__.return_value = iter([("id",)])
        metadata_cursor.fetchone.return_value = (5,)

        streaming_cursor = MagicMock()
        streaming_cursor.__enter__.return_value = streaming_cursor
        batches = [pa.table({"id": [1, 2, 3]}), pa.table({"id": [4, 5]})]
        streaming_cursor.fetch_arrow_batches.return_value = iter(batches)

        cursors = iter([metadata_cursor, streaming_cursor])

        def cursor_factory():
            return next(cursors)

        mock_connection = MagicMock()
        mock_connection.__enter__.return_value = mock_connection
        mock_connection.cursor.side_effect = cursor_factory

        with patch("snowflake.connector.connect", return_value=mock_connection):
            response = impl.build_pipeline(_make_config(), _make_inputs(schema_name="messages"))
            assert response.name == "messages"
            assert response.primary_keys == ["id"]
            assert response.rows_to_sync == 5
            assert list(response.items()) == batches
            # Pin a single timestamp unit so mixed ns/us batches don't break pyarrow assembly.
            streaming_cursor.fetch_arrow_batches.assert_called_once_with(force_microsecond_precision=True)
            # The streaming scan must run with a per-query timeout well above `network_timeout`, or the
            # connector's timebomb cancels a legitimately long full-table sync with ProgrammingError
            # 000604/57014. Guards the regression that reused the 300s `network_timeout` as the cap.
            assert streaming_cursor.execute.call_args.kwargs["timeout"] == _SNOWFLAKE_QUERY_TIMEOUT_SECONDS
            assert _SNOWFLAKE_QUERY_TIMEOUT_SECONDS > _SNOWFLAKE_NETWORK_TIMEOUT_SECONDS

    def test_multi_schema_row_routes_to_qualified_namespace(self, impl):
        # A blank-namespace source pins each row's schema via the dotted schema_name.
        metadata_cursor = MagicMock()
        metadata_cursor.__enter__.return_value = metadata_cursor
        desc = MagicMock()
        desc.name = "column_name"
        metadata_cursor.description = [desc]
        metadata_cursor.__iter__.return_value = iter([("id",)])
        metadata_cursor.fetchone.return_value = (3,)

        streaming_cursor = MagicMock()
        streaming_cursor.__enter__.return_value = streaming_cursor
        batch = pa.table({"id": [1, 2, 3]})
        streaming_cursor.fetch_arrow_batches.return_value = iter([batch])

        cursors = iter([metadata_cursor, streaming_cursor])
        mock_connection = MagicMock()
        mock_connection.__enter__.return_value = mock_connection
        mock_connection.cursor.side_effect = lambda: next(cursors)

        with patch("snowflake.connector.connect", return_value=mock_connection):
            response = impl.build_pipeline(_make_config(schema=""), _make_inputs(schema_name="analytics.users"))
            # Delta subdir keeps the qualified, normalized name so cross-schema duplicates stay distinct.
            assert response.name == "analytics_users"
            assert list(response.items()) == [batch]

        # PK probe and streaming query both target DB.analytics.users (resolved schema, unqualified table).
        pk_param = metadata_cursor.execute.call_args_list[0].args[1]
        assert pk_param == ("DB.analytics.users",)
        stream_param = streaming_cursor.execute.call_args.args[1]
        assert stream_param == ("DB.analytics.users",)


_INCREMENTAL_INPUTS: dict[str, Any] = {
    "should_use_incremental_field": True,
    "incremental_field": "created_at",
    "incremental_field_type": IncrementalFieldType.DateTime,
}


class TestResumableStreaming:
    def _metadata_cursor(self):
        metadata_cursor = MagicMock()
        metadata_cursor.__enter__.return_value = metadata_cursor
        desc = MagicMock()
        desc.name = "column_name"
        metadata_cursor.description = [desc]
        metadata_cursor.__iter__.return_value = iter([("ID",)])
        metadata_cursor.fetchone.return_value = (5,)
        return metadata_cursor

    def _connection(self, metadata_cursor, streaming_cursor):
        cursors = iter([metadata_cursor, streaming_cursor])
        mock_connection = MagicMock()
        mock_connection.__enter__.return_value = mock_connection
        mock_connection.cursor.side_effect = lambda: next(cursors)
        return mock_connection

    def _streaming_cursor(self, batches):
        streaming_cursor = MagicMock()
        streaming_cursor.__enter__.return_value = streaming_cursor
        streaming_cursor.fetch_arrow_batches.return_value = iter(batches)
        return streaming_cursor

    def test_checkpoints_only_batches_the_pipeline_has_persisted(self, impl):
        batches = [
            pa.RecordBatch.from_pydict({"ID": [1, 2]}),
            pa.RecordBatch.from_pydict({"ID": [3, 4]}),
            pa.RecordBatch.from_pydict({"ID": [5]}),
        ]
        streaming_cursor = self._streaming_cursor(batches)
        manager = MagicMock()
        manager.can_resume.return_value = False
        connection = self._connection(self._metadata_cursor(), streaming_cursor)
        with patch("snowflake.connector.connect", return_value=connection):
            response = impl.build_pipeline(
                _make_config(), _make_inputs(verified_primary_keys=["ID"]), resumable_source_manager=manager
            )
            iterator = iter(response.items())
            next(iterator)
            # The first batch was yielded but not yet persisted, so nothing may be checkpointed.
            manager.save_state.assert_not_called()
            next(iterator)
            assert manager.save_state.call_args.args[0] == SnowflakeResumeState(order_column="ID", last_value=2)
            next(iterator)
            assert manager.save_state.call_args.args[0] == SnowflakeResumeState(order_column="ID", last_value=4)
            with pytest.raises(StopIteration):
                next(iterator)
        # The final batch's checkpoint is never saved, so a post-extraction retry re-reads only it.
        assert manager.save_state.call_count == 2
        assert response.supports_resume is True

    def test_resume_bounds_the_scan_and_skips_the_count(self, impl):
        metadata_cursor = self._metadata_cursor()
        streaming_cursor = self._streaming_cursor([pa.RecordBatch.from_pydict({"ID": [5]})])
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = SnowflakeResumeState(order_column="ID", last_value=4)
        with patch("snowflake.connector.connect", return_value=self._connection(metadata_cursor, streaming_cursor)):
            response = impl.build_pipeline(
                _make_config(), _make_inputs(verified_primary_keys=["ID"]), resumable_source_manager=manager
            )
            list(response.items())
        # No COUNT(*) re-issued on a resumed attempt: the metadata cursor only ran SHOW PRIMARY KEYS.
        assert response.rows_to_sync is None
        assert metadata_cursor.execute.call_count == 1
        query = streaming_cursor.execute.call_args.args[0]
        params = streaming_cursor.execute.call_args.args[1]
        assert '"ID" > %s' in query
        assert 'ORDER BY "ID" ASC' in query
        assert params == ("DB.PUBLIC.messages", 4)

    def test_checkpoint_for_a_different_column_is_ignored(self, impl):
        # The schema's key changed between attempts; resuming past another column's value would
        # skip arbitrary rows, so the stale checkpoint must not bound the scan.
        metadata_cursor = self._metadata_cursor()
        streaming_cursor = self._streaming_cursor([])
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = SnowflakeResumeState(order_column="OLD_ID", last_value=4)
        with patch("snowflake.connector.connect", return_value=self._connection(metadata_cursor, streaming_cursor)):
            response = impl.build_pipeline(
                _make_config(), _make_inputs(verified_primary_keys=["ID"]), resumable_source_manager=manager
            )
            list(response.items())
        assert response.rows_to_sync == 5
        assert streaming_cursor.execute.call_args.args[1] == ("DB.PUBLIC.messages",)

    def test_unverified_key_keeps_restart_from_zero(self):
        # Snowflake declares but does not enforce primary keys. A strict `>` resume on a key with
        # duplicate boundary values spanning batches would skip rows, so an unverified key must not
        # order the scan, checkpoint, or bound a resume.
        impl = SnowflakeImplementation()
        metadata_cursor = self._metadata_cursor()
        streaming_cursor = self._streaming_cursor([pa.RecordBatch.from_pydict({"ID": [1, 2]})])
        manager = MagicMock()
        manager.can_resume.return_value = True
        manager.load_state.return_value = SnowflakeResumeState(order_column="ID", last_value=4)
        with patch("snowflake.connector.connect", return_value=self._connection(metadata_cursor, streaming_cursor)):
            response = impl.build_pipeline(_make_config(), _make_inputs(), resumable_source_manager=manager)
            list(cast("Iterable[Any]", response.items()))
        assert response.rows_to_sync == 5
        query = streaming_cursor.execute.call_args.args[0]
        assert "ORDER BY" not in query
        assert streaming_cursor.execute.call_args.args[1] == ("DB.PUBLIC.messages",)
        manager.save_state.assert_not_called()
        assert response.supports_resume is False

    @pytest.mark.parametrize(
        "primary_key_rows,input_overrides,expected_supports_resume,expected_ascending",
        [
            pytest.param([("ID",)], _INCREMENTAL_INPUTS, True, True, id="incremental_with_primary_key"),
            pytest.param([], _INCREMENTAL_INPUTS, False, True, id="incremental_without_primary_key"),
            pytest.param([("ID",)], {"verified_primary_keys": ["ID"]}, True, False, id="full_refresh_by_verified_key"),
            pytest.param([("ID",)], {}, False, False, id="full_refresh_without_order"),
        ],
    )
    def test_claims_ascending_order_only_for_an_incremental_run(
        self,
        impl: SnowflakeImplementation,
        primary_key_rows: list[tuple[str]],
        input_overrides: dict[str, Any],
        expected_supports_resume: bool,
        expected_ascending: bool,
    ) -> None:
        metadata_cursor = self._metadata_cursor()
        metadata_cursor.__iter__.return_value = iter(primary_key_rows)
        manager = MagicMock()
        manager.can_resume.return_value = False
        connection = self._connection(metadata_cursor, self._streaming_cursor([]))
        with patch("snowflake.connector.connect", return_value=connection):
            response = impl.build_pipeline(
                _make_config(), _make_inputs(**input_overrides), resumable_source_manager=manager
            )
        assert response.supports_resume is expected_supports_resume
        assert response.sort_mode == ("asc" if expected_ascending else None)


def test_snowflake_source_is_resumable():
    # Resumable registration is what routes the import through the resumable retry policy and
    # hands build_pipeline a state manager — without it every mid-job retry restarts from row zero.
    source = SnowflakeSource()
    assert isinstance(source, ResumableSource)
    manager = source.get_resumable_source_manager(_make_inputs())
    assert manager._data_class is SnowflakeResumeState


class TestSnowflakeSourceNonRetryableErrors:
    @pytest.fixture
    def source(self):
        return SnowflakeSource()

    @pytest.mark.parametrize(
        "error_msg",
        [
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. User access disabled. Contact your local system administrator.",
            "User access disabled. Contact your local system administrator.",
        ],
    )
    def test_disabled_user_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Disabled-user error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Duo Security authentication is denied",
            # The real shape from production: codes + host vary, but the Duo substring is stable.
            "250001 (08001): None: Failed to connect to DB: wv65496-re80354.snowflakecomputing.com:443. "
            "Duo Security authentication is denied.",
        ],
    )
    def test_duo_security_denied_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Duo-denied error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Multi-factor authentication is required for this account",
            # The real shape from production: codes + host vary, but the MFA substring is stable.
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Multi-factor authentication is required for this account. Log in to Snowsight to enroll.",
        ],
    )
    def test_mfa_enrollment_required_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"MFA-enrollment error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "MFA with TOTP is required",
            # The real shape from production: codes + host vary, but the TOTP substring is stable.
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Failed to authenticate: MFA with TOTP is required. To authenticate, provide both your "
            "password and a current TOTP passcode.",
        ],
    )
    def test_mfa_totp_required_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"MFA-TOTP-required error should be non-retryable: {error_msg}"

    def test_mfa_required_maps_to_a_message_instead_of_the_raw_snowflake_text(self, source):
        # The raw text carries the account host and vendor codes, so the entry must supply its own
        # message rather than letting the failure surface unchanged.
        error_msg = (
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "MFA authentication is required."
        )
        non_retryable = source.get_non_retryable_errors()
        messages = [message for pattern, message in non_retryable.items() if pattern in error_msg]
        assert messages, f"MFA-required error should be non-retryable: {error_msg}"
        assert all(message is not None and "multi-factor authentication" in message for message in messages)

    @pytest.mark.parametrize(
        "error_msg",
        [
            "No active warehouse selected in the current session.  Select an active warehouse with the 'use warehouse' command.",
            # The real shape from production: the query id varies, but the warehouse substring is stable.
            "000606 (57P03): 01c51211-0105-f139-0002-113a46e58fba: No active warehouse selected in the current "
            "session.  Select an active warehouse with the 'use warehouse' command.",
        ],
    )
    def test_no_active_warehouse_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"No-active-warehouse error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Hit non-retryable SSL error",
            # The real shape from production: host, port, and request ids vary, but the connector's
            # own stable phrase for a non-retryable SSLError (e.g. a certificate hostname mismatch)
            # is not.
            "250003: 250003: Hit non-retryable SSL error, HTTPSConnectionPool(host='example.snowflakecomputing.com', "
            "port=443): Max retries exceeded with url: /session/v1/login-request?request_id=... "
            "(Caused by SSLError(CertificateError(\"hostname 'example.snowflakecomputing.com' doesn't match "
            "either of '*.snowflakecomputing.com'\"))).",
        ],
    )
    def test_non_retryable_tls_error_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Non-retryable TLS error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg,expected_quota",
        [
            (
                "090073 (22000): 01c00000-0000-0000-0000-000000000000: Warehouse 'EXAMPLE_WH' cannot be resumed "
                "because resource monitor 'EXAMPLE_MONITOR' has exceeded its quota.",
                True,
            ),
            (
                "Warehouse 'EXAMPLE_WH' cannot be resumed because resource monitor 'EXAMPLE_MONITOR' has exceeded its quota.",
                True,
            ),
            ("090001 (22000): 01c00000-0000-0000-0000-000000000000: Warehouse 'EXAMPLE_WH' cannot be resumed.", False),
        ],
    )
    def test_resource_monitor_quota_keeps_the_schema_enabled(self, source, error_msg, expected_quota):
        assert error_message_matches(error_msg, source.get_retryable_errors()) is expected_quota
        assert not error_message_matches(error_msg, source.get_non_retryable_errors())
        exhausted = [
            message
            for key, message in source.get_retry_exhausted_errors().items()
            if error_message_matches(error_msg, [key])
        ]
        assert bool(exhausted) is expected_quota
        if expected_quota:
            assert "tries again on its own" in exhausted[0]

    @pytest.mark.parametrize(
        "error_msg",
        [
            "This session does not have a current database",
            # The real shape from production: the query id varies, but the substring is stable.
            "090105 (22000): 01c56677-0108-abbc-0090-000000000000: Cannot perform SELECT. This session does "
            "not have a current database. Call 'USE DATABASE', or use a qualified name.",
        ],
    )
    def test_no_current_database_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"No-current-database error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "invalid identifier 'PROPERTIES_HS_DATE_ENTERED_2698018010'",
            # The real shape from production: the error code and identifier vary, but the
            # "invalid identifier" substring is stable. Newlines are normalized to spaces upstream.
            "000904 (42000): 01c5127d-0107-1b91-0002-d576110f85ca: SQL compilation error: error line 64 at position 36 "
            "invalid identifier 'PROPERTIES_HS_DATE_ENTERED_2698018010'",
        ],
    )
    def test_invalid_identifier_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Invalid-identifier error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Specified password has expired",
            # The real shape from production: codes + host vary, but the substring is stable.
            "250001 (08001): None: Failed to connect to DB: gbnacyk-mlb13594.snowflakecomputing.com:443. "
            "Specified password has expired.  Password must be changed using the Snowflake web console.",
        ],
    )
    def test_expired_password_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Expired-password error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Programmatic access token is expired",
            # The real shape from production: codes, host, and request id vary, but the substring is stable.
            "394401 (08001): None: Failed to connect to DB: abc123-xy98765.snowflakecomputing.com:443. "
            "Programmatic access token is expired. [11111111-2222-3333-4444-555555555555]",
        ],
    )
    def test_expired_programmatic_access_token_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Expired-PAT error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "is not allowed to access Snowflake",
            # The real shape from production: codes, IP/token, host, and help URL all vary,
            # but the network-policy substring is stable.
            "250001 (08001): None: Failed to connect to DB: ihoilnv-wd33458.snowflakecomputing.com:443. "
            "Incoming request with IP/Token 44.208.188.173 is not allowed to access Snowflake. "
            "Contact your account administrator. For more information about this error, go to "
            "https://community.snowflake.com/s/ip-xxxxxxxxxxxx-is-not-allowed-to-access.",
        ],
    )
    def test_network_policy_block_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Network-policy block should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "HTTP 403: Forbidden",
            # The real shape from production: the errno prefix and host vary, but the status
            # text is stable. Newlines are normalized to spaces upstream.
            "290403: 290403: HTTP 403: Forbidden",
        ],
    )
    def test_forbidden_403_is_non_retryable_and_names_both_causes(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        messages = [message for pattern, message in non_retryable.items() if pattern in error_msg]
        assert messages, f"HTTP 403 should be non-retryable: {error_msg}"
        assert all(message is not None and "expired" in message and "grants" in message for message in messages)

    @pytest.mark.parametrize(
        "error_msg",
        [
            "JWT token is invalid",
            # The real shape from production: codes, host, and request id vary, but the substring is stable.
            "250001 (08001): None: Failed to connect to DB: novjltn-acme.snowflakecomputing.com:443. "
            "JWT token is invalid. [daf5b833-38d8-4aa9-9971-9d6bd736d978]",
        ],
    )
    def test_invalid_jwt_token_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Invalid-JWT error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Table dropped/renamed or grant revoked (002003 / 42S02). Object name and query id vary.
            "002003 (42S02): 01c511e7-0307-1937-0000-7c994379a9c2: SQL compilation error:\n"
            "Table 'PRODUCTION.DBTNOVA.SCOPE_CATEGORIZATION' does not exist or not authorized.",
            # Schema variant (002003 / 02000).
            "002003 (02000): 01c4a15c-0105-a872-0002-113a44c42eaa: SQL compilation error:\n"
            "Schema 'AXIOM.PRECOG_PRECOG_OPERATIONS_PRODUCT_US' does not exist or not authorized.",
        ],
    )
    def test_object_not_found_or_unauthorized_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Missing/unauthorized object error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "but view query produces",
            # The real shape from production: the view name and column counts vary, but the
            # "but view query produces" substring is stable.
            "002057 (42601): 01c5120c-0009-a976-0001-40ae0960c0a6: SQL compilation error: View definition for "
            "'DB.PUBLIC.SOME_VIEW' declared 42 column(s), but view query produces 43 column(s).",
        ],
    )
    def test_broken_view_column_count_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Broken-view error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Incorrect username or password was specified",
            # The real shape from production: codes + host vary, but the substring is stable.
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Incorrect username or password was specified.",
        ],
    )
    def test_incorrect_credentials_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Incorrect-credentials error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Unable to load PEM file. See https://cryptography.io/en/latest/faq/#why-can-t-i-import-my-pem-file for more details. MalformedFraming",
            "Unable to load PEM file.",
        ],
    )
    def test_unparseable_private_key_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unparseable private-key error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Wrong passphrase for an encrypted key (cryptography ValueError).
            "Incorrect password, could not decrypt key",
            # No passphrase given for an encrypted key (cryptography TypeError).
            "Password was not given but private key is encrypted",
        ],
    )
    def test_encrypted_key_passphrase_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Encrypted-key passphrase error should be non-retryable: {error_msg}"

    def test_unencrypted_key_with_passphrase_is_non_retryable(self, source):
        # A passphrase supplied for an unencrypted key (cryptography TypeError) — the inverse of the
        # encrypted-key cases above. Fails to parse before reaching Snowflake, so retrying can't help.
        error_msg = "Password was given but private key is not encrypted."
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Unencrypted-key-with-passphrase error should be non-retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "250003 (08001): Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. Connection timed out",
            "Operation timed out while waiting for the warehouse to resume",
            # 502 proxy failure exhausting the connector's internal retry budget — transient, not a
            # user config error; the retry count varies so only the stable prefix is matched.
            "250001: 250001: Could not connect to Snowflake backend after 11 attempt(s).Aborting",
        ],
    )
    def test_transient_errors_are_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert not is_non_retryable, f"Error should remain retryable: {error_msg}"

    @pytest.mark.parametrize(
        "error_msg",
        [
            "Invalid account identifier: only letters, digits, '_', '-' and '.' (as a label "
            "separator) allowed; no slashes or backslashes",
            # The real shape from production: the duplicated errno prefix varies, the substring is stable.
            "251001: 251001: Invalid account identifier: only letters, digits, '_', '-' and '.' "
            "(as a label separator) allowed; no slashes or backslashes",
        ],
    )
    def test_invalid_account_identifier_is_non_retryable(self, source, error_msg):
        non_retryable = source.get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable, f"Invalid-account-identifier error should be non-retryable: {error_msg}"


class TestSnowflakeSourceRetryableErrors:
    @pytest.fixture
    def source(self):
        return SnowflakeSource()

    @pytest.mark.parametrize(
        "error_msg",
        [
            # The real shape from production: the connector's BadRequest formats as "<errno>: <errno>: <msg>".
            "290400: 290400: HTTP 400: Bad Request",
            "HTTP 400: Bad Request",
        ],
    )
    def test_chunk_download_bad_request_is_retryable(self, source, error_msg):
        # Downloading a query result chunk got HTTP 400, and the connector's own retry budget
        # (`result_batch.py::_download`) was already exhausted before `BadRequest` re-raised. Without
        # this classification `_handle_import_error` logs it at `exception` on every occurrence,
        # flooding error tracking with a self-recovering failure.
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Chunk-download bad-request error should be classified retryable: {error_msg}"

    def test_login_internal_error_is_retryable(self, source):
        # The real shape from production: the login-request endpoint responded with a generic
        # internal-error message instead of a credential/config-specific one.
        error_msg = (
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Internal error:  [f189e7a4-177b-4b96-a5cf-50a7193e2fff]"
        )
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Snowflake login internal-error should be classified retryable: {error_msg}"

    def test_backend_connection_failure_after_retries_is_retryable(self, source):
        # The real shape from production: the connector exhausted its 11-attempt login retry budget
        # after a proxy returned 502 Bad Gateway. The attempt count is volatile; the stable prefix is matched.
        error_msg = "250001: 250001: Could not connect to Snowflake backend after 11 attempt(s).Aborting"
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Proxy-502 backend-connection failure should be classified retryable: {error_msg}"

    def test_connection_reset_mid_stream_is_retryable(self, source):
        # The real shape from production: a ChunkedEncodingError wrapping a ConnectionResetError,
        # raised while streaming a query result's chunked HTTP body. The errno and nested quoting vary
        # by OS; the stable requests-library wrapper phrase is matched.
        error_msg = (
            "('Connection broken: ConnectionResetError(104, \"(104, 'ECONNRESET')\")', "
            "ConnectionResetError(104, \"(104, 'ECONNRESET')\"))"
        )
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Mid-stream connection-reset error should be classified retryable: {error_msg}"

    def test_service_unavailable_is_retryable(self, source):
        # The real shape from production: the connector re-raised after exhausting its own
        # internal `RetryRequest` budget against a briefly-unavailable Snowflake backend.
        error_msg = "290503: 290503: HTTP 503: Service Unavailable"
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Backend service-unavailable error should be classified retryable: {error_msg}"

    def test_client_query_timeout_cancellation_is_retryable(self, source):
        # The real shape from production: a metadata-listing query (column discovery) ran past the
        # connector's client-side `network_timeout` timebomb and was cancelled. The query id is volatile.
        error_msg = (
            "000604 (57014): 01c77269-0209-c610-0090-351520cb5b97: SQL execution was cancelled by the "
            "client due to a timeout. Error message received from the server: SQL execution canceled"
        )
        retryable = source.get_retryable_errors()
        is_retryable = any(pattern in error_msg for pattern in retryable)
        assert is_retryable, f"Client-side query-timeout cancellation should be classified retryable: {error_msg}"
        # The read query reaches the same error at its own limit, and that must not stop the sync.
        assert not error_message_matches(error_msg, {**Any_Source_Errors, **source.get_non_retryable_errors()})


class TestSnowflakeValidateCredentials:
    @pytest.fixture
    def source(self):
        return SnowflakeSource()

    def test_unparseable_private_key_returns_friendly_message_without_capture(self, source):
        pem_error = ValueError(
            "Unable to load PEM file. See https://cryptography.io/en/latest/faq/"
            "#why-can-t-i-import-my-pem-file for more details. MalformedFraming"
        )
        with (
            patch.object(source, "get_schemas", side_effect=pem_error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("keypair"), team_id=1)

        assert ok is False
        assert message is not None and "PEM private key" in message
        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            # Wrong passphrase for an encrypted key.
            ValueError("Incorrect password, could not decrypt key"),
            # No passphrase given for an encrypted key — a TypeError, not a ValueError.
            TypeError("Password was not given but private key is encrypted"),
        ],
    )
    def test_encrypted_key_passphrase_returns_friendly_message_without_capture(self, source, error):
        with (
            patch.object(source, "get_schemas", side_effect=error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("keypair"), team_id=1)

        assert ok is False
        assert message is not None and "passphrase" in message
        mock_capture.assert_not_called()

    def test_resource_monitor_quota_names_the_quota_not_a_network_blip(self, source):
        error = ProgrammingError(
            msg="090073 (22000): 01c00000-0000-0000-0000-000000000000: Warehouse 'EXAMPLE_WH' cannot be resumed "
            "because resource monitor 'EXAMPLE_MONITOR' has exceeded its quota.",
            errno=90073,
        )
        with patch.object(source, "get_schemas", side_effect=error):
            ok, message = source.validate_credentials(_make_config("password"), team_id=1)

        assert ok is False
        assert message is not None and "resource monitor" in message
        assert "brief" not in message

    def test_unencrypted_key_with_passphrase_returns_friendly_message_without_capture(self, source):
        # A passphrase supplied for an unencrypted key — a TypeError raised while parsing, so it's a
        # user config error that should surface an actionable message, not be captured.
        error = TypeError("Password was given but private key is not encrypted.")
        with (
            patch.object(source, "get_schemas", side_effect=error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("keypair"), team_id=1)

        assert ok is False
        assert message is not None and "not encrypted" in message
        mock_capture.assert_not_called()

    def test_mfa_enrollment_required_returns_friendly_message_without_capture(self, source):
        # The account enforces MFA enrollment, so validate_credentials must surface an actionable
        # message instead of capturing it as an unexpected failure.
        mfa_error = DatabaseError(
            msg="250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Multi-factor authentication is required for this account. Log in to Snowsight to enroll.",
            errno=250001,
            sqlstate="08001",
        )
        with (
            patch.object(source, "get_schemas", side_effect=mfa_error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("password"), team_id=1)

        assert ok is False
        assert message is not None and "multi-factor authentication" in message
        mock_capture.assert_not_called()

    def test_transient_connect_blip_returns_friendly_message_without_capture(self, source):
        # Opening the connection failed after the connector exhausted its own login retries, raising
        # OperationalError (a DatabaseError subclass) with the stable connect-backend phrase. The sync
        # path retries this blip quietly, so validate must surface a "try again" message rather than
        # capturing it and telling the user their correct connection details are wrong.
        connect_error = OperationalError(
            msg="250001: Could not connect to Snowflake backend after 3 attempt(s).Aborting",
            errno=250001,
        )
        with (
            patch.object(source, "get_schemas", side_effect=connect_error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("password"), team_id=1)

        assert ok is False
        assert message is not None and "try again" in message
        mock_capture.assert_not_called()

    @pytest.mark.parametrize(
        "raw_message",
        [
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Duo Security authentication is denied.",
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "MFA authentication is required.",
            "250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "Failed to authenticate: MFA with TOTP is required. To authenticate, provide both your "
            "password and a current TOTP passcode.",
        ],
    )
    def test_mfa_enforced_login_returns_friendly_message_without_capture(self, source, raw_message):
        # Without a mapping these fall back to the generic "check all connection details" message,
        # which sends people round re-entering credentials that were correct all along.
        error = DatabaseError(msg=raw_message, errno=250001, sqlstate="08001")
        with (
            patch.object(source, "get_schemas", side_effect=error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("password"), team_id=1)

        assert ok is False
        assert message is not None and "multi-factor authentication" in message
        assert "snowflakecomputing.com" not in message
        mock_capture.assert_not_called()

    def test_keypair_mismatch_returns_friendly_message_without_capture(self, source):
        error = DatabaseError(
            msg="250001 (08001): None: Failed to connect to DB: acme-xy123.snowflakecomputing.com:443. "
            "JWT token is invalid. [00000000-0000-0000-0000-000000000000]",
            errno=250001,
            sqlstate="08001",
        )
        with (
            patch.object(source, "get_schemas", side_effect=error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("keypair"), team_id=1)

        assert ok is False
        assert message is not None and "public key" in message
        assert "snowflakecomputing.com" not in message
        mock_capture.assert_not_called()

    def test_invalid_account_identifier_returns_friendly_message_without_capture(self, source):
        # The connector's own `_validate_account` rejects the account id (e.g. a pasted URL or
        # hostname) before any request reaches Snowflake. This is a user config error, not an
        # unexpected failure worth capturing.
        error = ProgrammingError(
            msg="251001: 251001: Invalid account identifier: only letters, digits, '_', '-' and '.' "
            "(as a label separator) allowed; no slashes or backslashes",
            errno=251001,
        )
        with (
            patch.object(source, "get_schemas", side_effect=error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("password"), team_id=1)

        assert ok is False
        assert message is not None and "account identifier" in message
        mock_capture.assert_not_called()

    def test_unexpected_value_error_is_still_captured(self, source):
        with (
            patch.object(source, "get_schemas", side_effect=ValueError("something unexpected")),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("keypair"), team_id=1)

        assert ok is False
        mock_capture.assert_called_once()

    @pytest.mark.parametrize(
        "http_error, expect_capture, message_fragment",
        [
            # HttpError is a sibling of DatabaseError/ProgrammingError, so a 404 on the login-request
            # endpoint (a wrong/incomplete account id) must be recognised as a user config error and
            # surface a friendly message without capture.
            (
                HttpError(
                    msg="404 Not Found: post acme.snowflakecomputing.com:443/session/v1/login-request",
                    errno=290404,
                    sqlstate="08001",
                    send_telemetry=False,
                ),
                False,
                "account ID",
            ),
            # An unknown HttpError falls through the known-error matching and must still be captured.
            (
                HttpError(
                    msg="503 Service Unavailable: post acme.snowflakecomputing.com:443/session/v1/login-request",
                    errno=290503,
                    sqlstate="08001",
                    send_telemetry=False,
                ),
                True,
                None,
            ),
        ],
    )
    def test_http_error_routing(self, source, http_error, expect_capture, message_fragment):
        with (
            patch.object(source, "get_schemas", side_effect=http_error),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.capture_exception"
            ) as mock_capture,
        ):
            ok, message = source.validate_credentials(_make_config("password"), team_id=1)

        assert ok is False
        if expect_capture:
            mock_capture.assert_called_once()
        else:
            assert message is not None and message_fragment in message
            mock_capture.assert_not_called()
