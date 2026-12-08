import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest
from unittest.mock import MagicMock, call, patch

import psycopg
import pyarrow as pa
from psycopg import sql
from psycopg.pq import TransactionStatus
from sshtunnel import BaseSSHTunnelForwarderError

from posthog.psycopg_helpers import (
    BINARY_RESULT_ERROR,
    HOST_RESOLUTION_TIMEOUT_ERROR,
    TEMPORARY_HOST_RESOLUTION_ERROR,
    UNEXPECTED_FETCH_RESULT_ERROR,
    BinaryResultRefusedError,
)

from products.warehouse_sources.backend.models.ssh_tunnel import SSHGatewayClosedBeforeBannerError
from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    TemporaryFileSizeExceedsLimitException,
)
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
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.redshift import (
    RedshiftSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift import (
    REDSHIFT_SINGLE_NODE_FETCH_LIMIT,
    STREAM_FIRST_BATCH_DEADLINE_SECONDS,
    STREAM_NEXT_BATCH_DEADLINE_SECONDS,
    RedshiftColumn,
    RedshiftImplementation,
    RedshiftReadTimeoutError,
    SafeDateLoader,
    SafeTimestampLoader,
    SafeTimestamptzLoader,
    _build_query,
    _explain_query,
    _is_transient_connection_drop_error,
    _stream_arrow_batches,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.redshift.source import RedshiftSource
from products.warehouse_sources.backend.temporal.data_imports.util import NonRetryableException
from products.warehouse_sources.backend.types import IncrementalFieldType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _catalog_primary_key_rows(
    constraints: list[tuple[str, str, Any]], attributes: list[tuple[str, str, int, str]]
) -> Callable[[], list[tuple[Any, ...]]]:
    """`fetchall` side effect for the two `pg_catalog` reads a key lookup makes."""
    rows: list[list[tuple[Any, ...]]] = [list(constraints), list(attributes)]

    def fetchall() -> list[tuple[Any, ...]]:
        return rows.pop(0) if rows else []

    return fetchall


def _make_config(**overrides) -> RedshiftSourceConfig:
    defaults: dict = {
        "host": "localhost",
        "port": 5439,
        "database": "dev",
        "user": "u",
        "password": "p",
        "schema": "public",
    }
    defaults.update(overrides)
    return RedshiftSourceConfig.from_dict(defaults)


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


class TestBuildQueryRowFilters:
    def _filter(self, column, operator, value, category=ColumnTypeCategory.INTEGER):
        return ValidatedRowFilter(column=column, operator=operator, value=value, category=category)

    def test_full_refresh_row_filter(self):
        composed = _build_query(
            schema="public",
            table_name="users",
            should_use_incremental_field=False,
            table_type=None,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[self._filter("age", ">", 21)],
        )
        rendered = composed.as_string()
        assert 'WHERE "age" > 21' in rendered

    def test_row_filters_compose_with_incremental(self):
        composed = _build_query(
            schema="public",
            table_name="users",
            should_use_incremental_field=True,
            table_type=None,
            incremental_field="created_at",
            incremental_field_type=IncrementalFieldType.DateTime,
            db_incremental_field_last_value="2025-01-01",
            row_filters=[self._filter("age", ">", 21)],
        )
        rendered = composed.as_string()
        assert 'WHERE "created_at"' in rendered
        assert 'AND "age" > 21' in rendered
        assert rendered.rstrip().endswith('ORDER BY "created_at" ASC')

    def test_not_in_string_list_values_are_escaped_literals(self):
        composed = _build_query(
            schema="public",
            table_name="users",
            should_use_incremental_field=False,
            table_type=None,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[
                self._filter("name", "NOT IN", ["a", "'; DROP TABLE y; --"], category=ColumnTypeCategory.STRING)
            ],
        )
        rendered = composed.as_string()
        assert "\"name\" NOT IN ('a', '''; DROP TABLE y; --')" in rendered

    def test_string_value_is_escaped_literal_not_injectable(self):
        # psycopg's sql.Literal inlines values, but escapes them: the `;` stays inside a quoted
        # literal (single quote doubled), so it can't break out into executable SQL.
        composed = _build_query(
            schema="public",
            table_name="users",
            should_use_incremental_field=False,
            table_type=None,
            incremental_field=None,
            incremental_field_type=None,
            db_incremental_field_last_value=None,
            row_filters=[self._filter("name", "=", "x'; DROP TABLE y; --", category=ColumnTypeCategory.STRING)],
        )
        rendered = composed.as_string()
        assert "'x''; DROP TABLE y; --'" in rendered


class TestRedshiftColumnToArrowField:
    def test_decimal_requires_precision(self):
        col = RedshiftColumn(name="x", data_type="decimal", nullable=True)
        with pytest.raises(TypeError, match="numeric_precision"):
            col.to_arrow_field()

    def test_timestamptz_carries_utc_timezone(self):
        col = RedshiftColumn(name="x", data_type="timestamptz", nullable=True)
        field = col.to_arrow_field()
        assert "UTC" in str(field.type)


class TestSafeDateLoader:
    @pytest.fixture
    def loader(self):
        return SafeDateLoader(oid=1082)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            (b"2024-01-15", date(2024, 1, 15)),
            (b"0001-01-01", date(1, 1, 1)),
            (b"9999-12-31", date(9999, 12, 31)),
            # Reproduces the reported incident: psycopg's default `DateLoader` raises
            # `DataError: can't parse date '0000-01-01': year 0 is out of range`, aborting the sync.
            (b"0000-01-01", date.min),
            (b"10000-01-01", date.max),
            (b"infinity", date.max),
            (b"-infinity", date.min),
            (b"-0001-01-01", date.min),
            (b"0044-03-15 BC", date.min),
            (None, None),
        ],
    )
    def test_load_dates(self, loader, input_data, expected):
        assert loader.load(input_data) == expected

    @pytest.mark.parametrize("input_data", [b"04/01/2022", b"not-a-date", b"20220401"])
    def test_unparseable_dates_raise_instead_of_clamping(self, loader, input_data):
        # A silent clamp to date.max corrupts the whole column with a real-looking date;
        # an unparseable value must surface as a loud sync failure instead.
        with pytest.raises(ValueError):
            loader.load(input_data)


class TestSafeTimestampLoader:
    @pytest.fixture
    def loader(self):
        return SafeTimestampLoader(oid=1114)

    @pytest.mark.parametrize(
        "input_data,expected",
        [
            (b"2024-01-15 10:30:00", datetime(2024, 1, 15, 10, 30, 0)),
            (b"0001-01-01 00:00:00", datetime(1, 1, 1, 0, 0, 0)),
            (b"9999-12-31 23:59:59", datetime(9999, 12, 31, 23, 59, 59)),
            (b"10000-01-01 00:00:00", datetime.max),
            (b"infinity", datetime.max),
            (b"-infinity", datetime.min),
            # Reproduces the reported incident: psycopg's default `TimestampLoader` raises
            # `DataError: timestamp too small (before year 1)`, aborting the sync.
            (b"0001-02-11 00:00:00 BC", datetime.min),
            (None, None),
        ],
    )
    def test_load_timestamps(self, loader, input_data, expected):
        assert loader.load(input_data) == expected


class TestSafeTimestamptzLoader:
    @pytest.fixture
    def loader(self):
        return SafeTimestamptzLoader(oid=1184)

    def test_clamps_out_of_range_value_with_utc_tzinfo(self, loader):
        # `timestamptz` columns map to a UTC-aware Arrow type; mixing in a naive clamp would
        # raise when the batch tries to combine aware and naive datetimes in one column.
        assert loader.load(b"0001-02-11 00:00:00 BC") == datetime.min.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Per-cursor metadata queries — exercise impl methods directly
# ---------------------------------------------------------------------------


@pytest.fixture
def impl() -> RedshiftImplementation:
    return RedshiftImplementation()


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
    @pytest.mark.parametrize(
        "table_type,expected_phrase",
        [
            ("view", "A view cannot have a primary key"),
            ("materialized_view", "A materialized view cannot have a primary key"),
        ],
    )
    def test_warns_that_a_relation_without_a_key_cannot_have_one(
        self, impl, cursor, logger, table_type, expected_phrase
    ):
        # Neither relation can declare a PRIMARY KEY in Redshift, so the empty result is final —
        # the message has to name the remedies rather than send the operator looking for a key.
        cursor.fetchall.return_value = []

        impl.get_primary_keys_for_table(cursor, "public", "t", logger, table_type)

        warning = logger.warning.call_args.args[0]
        assert expected_phrase in warning
        assert "full table replication" in warning

    def test_warns_that_a_table_declares_no_key(self, impl, cursor, logger):
        # `pg_catalog` applies no privilege filter, and a failed read raises rather than returning
        # nothing, so an empty result is a real absence. Hedging it sends the operator after a
        # permission that cannot be the cause, and the suggested fix does not apply.
        cursor.fetchall.return_value = []

        impl.get_primary_keys_for_table(cursor, "public", "t", logger, "table")

        warning = logger.warning.call_args.args[0]
        assert "No primary key is set on t" in warning
        assert "full table replication" in warning

    @pytest.mark.parametrize("conkey", ["2 1", "{2,1}", [2, 1]])
    def test_orders_composite_key_columns_by_declared_position(self, impl, cursor, conkey):
        # The catalog holds the key as column numbers, in whichever form the driver hands back.
        # Sorting by column number instead assembles a composite key wrong, which silently
        # corrupts incremental merge matching.
        cursor.fetchall.side_effect = _catalog_primary_key_rows(
            [("public", "t", conkey)], [("public", "t", 1, "a"), ("public", "t", 2, "b")]
        )

        assert impl.get_primary_keys_for_table(cursor, "public", "t") == ["b", "a"]


class TestGetTableMetadata:
    def test_marks_materialized_view_when_svv_mv_info_matches(self, impl, cursor):
        # Redshift has no `pg_matviews`, so the `pg_views` lookup alone reported every
        # materialized view as a plain table.
        cursor.execute.return_value = cursor
        cursor.fetchone.side_effect = [(True,)]
        cursor.__iter__.return_value = iter([("id", "integer", "NO", None, None)])

        table = impl.get_table_metadata(cursor, "public", "daily_totals")

        assert table.type == "materialized_view"

    def test_falls_back_to_the_view_check_when_the_mv_probe_fails(self, impl, cursor):
        # A role without access to `svv_mv_info` must still get a classified relation.
        cursor.execute.side_effect = [Exception("permission denied for relation svv_mv_info"), cursor, cursor]
        cursor.fetchone.return_value = (True,)
        cursor.__iter__.return_value = iter([("id", "integer", "NO", None, None)])

        table = impl.get_table_metadata(cursor, "public", "myview")

        assert table.type == "view"

    def test_excludes_redshift_internal_columns_from_arrow_schema(self, impl, cursor):
        # Materialized views expose `padb_internal_*` bookkeeping columns in
        # `information_schema.columns`, but `SELECT *` never returns them. Leaving them in the
        # Arrow schema made `pa.Table.from_pydict` raise `KeyError: 'padb_internal_txn_id_col'`.
        cursor.execute.return_value = cursor
        cursor.fetchone.return_value = (False,)
        cursor.__iter__.return_value = iter([("id", "integer", "NO", None, None)])

        impl.get_table_metadata(cursor, "public", "my_mat_view")

        metadata_query = cursor.execute.call_args.args[0].as_string()
        assert "column_name NOT LIKE 'padb_internal%'" in metadata_query


class TestGetRowsToSync:
    def _inner(self):
        return sql.SQL("SELECT 1").format()

    def test_returns_count_from_row(self, impl, cursor, logger):
        cursor.fetchone.return_value = (123,)
        result = impl.get_rows_to_sync(cursor, self._inner(), None, logger)
        assert result == 123

    def test_returns_zero_on_none_row(self, impl, cursor, logger):
        cursor.fetchone.return_value = None
        assert impl.get_rows_to_sync(cursor, self._inner(), None, logger) == 0

    def test_returns_zero_on_generic_exception(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("boom")
        assert impl.get_rows_to_sync(cursor, self._inner(), None, logger) == 0

    def test_raises_on_temp_file_limit(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("temporary file size exceeds temp_file_limit")
        with pytest.raises(TemporaryFileSizeExceedsLimitException):
            impl.get_rows_to_sync(cursor, self._inner(), None, logger)

    def test_permission_denied_on_materialized_view_is_not_reported(self, impl, cursor, logger):
        # A materialized view's base relation can be denied even when the view itself is
        # selectable. That's an expected customer permission-config issue, not an actionable bug —
        # row-count estimation is best-effort (the caller defaults to 0), so skip gracefully
        # without reporting the non-actionable error to error tracking (the source of the reported
        # noise).
        cursor.execute.side_effect = psycopg.errors.InsufficientPrivilege(
            'permission denied for materialized view base relation "Payment_Actions"'
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.get_rows_to_sync(cursor, self._inner(), None, logger) == 0
        mock_capture.assert_not_called()

    def test_undefined_table_is_not_reported(self, impl, cursor, logger):
        # The table can be dropped or renamed between schema discovery and this count query
        # running. That's an expected, already-known customer/upstream condition (the overall
        # sync's `get_non_retryable_errors` already stops retrying on "does not exist"), not an
        # actionable bug — row-count estimation is best-effort (the caller defaults to 0), so skip
        # gracefully without reporting it to error tracking.
        cursor.execute.side_effect = psycopg.errors.UndefinedTable('relation "public.apps" does not exist')
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.get_rows_to_sync(cursor, self._inner(), None, logger) == 0
        mock_capture.assert_not_called()

    def test_remote_request_timeout_is_not_reported(self, impl, cursor, logger):
        # A `Remote request timeout` (code 29150) is Redshift's leader node losing internal RPC
        # contact with a compute node mid-query — a transient cluster-side hiccup, the same
        # non-actionable class as a WLM/QMR abort. Row-count estimation is best-effort (the caller
        # defaults to 0), so skip gracefully without reporting the expected error to error tracking.
        cursor.execute.side_effect = psycopg.errors.InternalError_(
            "Remote request timeout\nDETAIL:  \n  -----------------------------------------------\n"
            "  error:  Remote request timeout\n  code:      29150\n  context:   \n  query:     0\n"
            "  location:  redcat_rpc_client.cpp:3197\n  process:   padbmaster [pid=1074384894]\n"
            "  -----------------------------------------------"
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.get_rows_to_sync(cursor, self._inner(), None, logger) == 0
        mock_capture.assert_not_called()


class TestFetchTableStats:
    def test_permission_denied_on_svv_table_info_is_not_reported(self, impl, cursor, logger):
        # Some Redshift roles lack SELECT on `svv_table_info`. That's an expected customer
        # permission-config issue — stats are optional, so skip gracefully without reporting the
        # non-actionable error to error tracking (the source of the reported noise).
        cursor.execute.side_effect = psycopg.errors.InsufficientPrivilege(
            "permission denied for relation svv_table_info"
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.fetch_table_stats(cursor, "public", "t", logger) is None
        mock_capture.assert_not_called()

    def test_failed_explain_does_not_poison_real_query(self, impl, logger):
        # Reproduces the reported incident: EXPLAIN on `svv_table_info` fails (Redshift can't
        # EXPLAIN leader-node-only system views), aborting the transaction. Without recovery the
        # real stats query would then die with `InFailedSqlTransaction` and stats would be lost.
        cursor = _fake_poisoning_cursor(real_query_result=(2, 100))

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            stats = impl.fetch_table_stats(cursor, "public", "t", logger)

        assert stats == TableStats(table_size_bytes=2 * 1024 * 1024, row_count=100)
        cursor.connection.rollback.assert_called_once()
        mock_capture.assert_not_called()


def _fake_poisoning_cursor(real_query_result):
    """A cursor mock whose EXPLAIN fails and aborts the transaction, mirroring Redshift.

    The real (non-EXPLAIN) query only succeeds once the aborted transaction has been rolled
    back — exactly the behaviour `_explain_query` must restore.
    """
    cursor = MagicMock()
    state = {"poisoned": False}

    def execute(stmt, *args, **kwargs):
        text = stmt.as_string() if hasattr(stmt, "as_string") else str(stmt)
        if text.strip().upper().startswith("EXPLAIN"):
            state["poisoned"] = True
            cursor.connection.info.transaction_status = TransactionStatus.INERROR
            raise psycopg.errors.UndefinedColumn('column "t" does not exist in t')
        if state["poisoned"]:
            raise psycopg.errors.InFailedSqlTransaction("current transaction is aborted")
        return cursor

    def rollback():
        state["poisoned"] = False
        cursor.connection.info.transaction_status = TransactionStatus.IDLE

    cursor.execute.side_effect = execute
    cursor.connection.rollback.side_effect = rollback
    cursor.connection.info.transaction_status = TransactionStatus.IDLE
    cursor.fetchone.return_value = real_query_result
    return cursor


class TestExplainQuery:
    def test_rolls_back_aborted_transaction(self, logger):
        cursor = MagicMock()
        cursor.execute.side_effect = psycopg.errors.UndefinedColumn('column "t" does not exist in t')
        cursor.connection.info.transaction_status = TransactionStatus.INERROR

        _explain_query(cursor, sql.SQL("SELECT 1 FROM svv_table_info").format(), logger)

        cursor.connection.rollback.assert_called_once()


class TestFetchAverageRowSize:
    def _inner(self):
        return sql.SQL("SELECT 1").format()

    @pytest.mark.parametrize(
        "table_info_row,expected",
        [
            ((2, 100), 2 * 1024 * 1024 // 100),
            # Rows far smaller than a byte still have to report at least 1: a 0 would make the
            # caller discard the measurement and fall back to the full default chunk.
            ((1, 10_000_000), 1),
            (None, None),
            ((0, 100), None),
            ((10, 0), None),
        ],
    )
    def test_derives_row_size_from_table_stats(self, impl, cursor, logger, table_info_row, expected):
        cursor.fetchone.return_value = table_info_row
        assert impl.fetch_average_row_size(cursor, "public", "t", self._inner(), None, logger) == expected

    def test_returns_none_on_exception(self, impl, cursor, logger):
        cursor.execute.side_effect = RuntimeError("boom")
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ):
            assert impl.fetch_average_row_size(cursor, "public", "t", self._inner(), None, logger) is None


# ---------------------------------------------------------------------------
# Streaming reads
# ---------------------------------------------------------------------------


_REDSHIFT_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift"
_STREAM_SCHEMA = pa.schema([pa.field("id", pa.int64())])
_STREAM_QUERY = sql.SQL("SELECT id FROM public.t").format()


def _stream_cursor(batches: list[list[tuple]]) -> MagicMock:
    column = MagicMock()
    column.name = "id"

    cursor = MagicMock()
    cursor.description = [column]
    cursor.fetchmany.side_effect = [*batches, []]
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    return cursor


def _rows_cursor(rows: list[tuple] | Exception) -> MagicMock:
    """An unnamed cursor whose `stream()` yields `rows`, or raises when given an exception."""
    column = MagicMock()
    column.name = "id"

    cursor = MagicMock()
    cursor.description = [column]
    if isinstance(rows, Exception):
        cursor.stream.side_effect = rows
    else:
        cursor.stream.return_value = iter(rows)
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    return cursor


def _stream_connection(
    server_cursor: MagicMock,
    stream_cursor: MagicMock,
    transaction_status: TransactionStatus = TransactionStatus.INTRANS,
) -> MagicMock:
    connection = MagicMock()
    connection.cursor.side_effect = lambda name=None: server_cursor if name is not None else stream_cursor
    connection.info.transaction_status = transaction_status
    return connection


def _ids(tables) -> list[list[int]]:
    return [table.column("id").to_pylist() for table in tables]


class TestStreamArrowBatches:
    def test_retries_the_cursor_at_the_single_node_limit(self, logger):
        # A single-node cluster rejects the first FETCH of every sync, and that one a smaller fetch
        # does fix - so it must retry rather than give up on the cursor.
        stream_cursor = _rows_cursor(psycopg.errors.FeatureNotSupported("single row mode not supported"))
        server_cursor = _stream_cursor([[(1,), (2,)]])
        server_cursor.fetchmany.side_effect = [
            psycopg.errors.InternalError_("Fetch size 20000 exceeds the limit of 1000 for a single node configuration"),
            [(1,), (2,)],
            [],
        ]
        connection = _stream_connection(server_cursor, stream_cursor, TransactionStatus.INERROR)

        tables = list(_stream_arrow_batches(connection, _STREAM_QUERY, 20_000, _STREAM_SCHEMA, "cur", logger))

        assert _ids(tables) == [[1, 2]]
        # The retry has to actually shrink the fetch, or Redshift rejects it identically.
        assert [c.args[0] for c in server_cursor.fetchmany.call_args_list] == [
            20_000,
            REDSHIFT_SINGLE_NODE_FETCH_LIMIT,
            REDSHIFT_SINGLE_NODE_FETCH_LIMIT,
        ]

    def test_fails_the_sync_when_the_result_set_exceeds_the_cursor_limit(self, logger):
        # The production failure: streaming is unavailable and the table is over the cluster's cursor
        # cap. Reading it client-side instead OOM-killed the pod, taking co-tenant extractions with it.
        stream_cursor = _rows_cursor(psycopg.errors.FeatureNotSupported("single row mode not supported"))
        server_cursor = _stream_cursor([])
        server_cursor.fetchmany.side_effect = psycopg.errors.InternalError_(
            "exceeded the maximum size allowed for the total set of cursor data: 8000MB."
        )
        connection = _stream_connection(server_cursor, stream_cursor, TransactionStatus.INERROR)

        with pytest.raises(NonRetryableException) as failure:
            list(
                _stream_arrow_batches(
                    connection, _STREAM_QUERY, REDSHIFT_SINGLE_NODE_FETCH_LIMIT, _STREAM_SCHEMA, "cur", logger
                )
            )

        assert "too large to read" in str(failure.value)
        # Only the stream cursor and the one server cursor: no third, unnamed read of the whole table.
        assert connection.cursor.call_args_list == [call(), call(name="cur")]

    def test_propagates_an_unclassified_cursor_failure(self, logger):
        # Unclassified means possibly transient, so it must stay retryable rather than fail the
        # schema outright the way the cursor-cap case does.
        stream_cursor = _rows_cursor(psycopg.errors.FeatureNotSupported("single row mode not supported"))
        server_cursor = _stream_cursor([])
        server_cursor.fetchmany.side_effect = psycopg.OperationalError("connection lost")
        connection = _stream_connection(server_cursor, stream_cursor, TransactionStatus.INERROR)

        with pytest.raises(psycopg.OperationalError):
            list(_stream_arrow_batches(connection, _STREAM_QUERY, 2, _STREAM_SCHEMA, "cur", logger))

    def test_does_not_fall_back_once_a_batch_has_been_yielded(self, logger):
        def rows():
            yield (1,)
            raise psycopg.OperationalError("connection lost")

        stream_cursor = _rows_cursor([])
        stream_cursor.stream.return_value = rows()
        server_cursor = _stream_cursor([[(9,)]])
        connection = _stream_connection(server_cursor, stream_cursor)

        stream = _stream_arrow_batches(connection, _STREAM_QUERY, 1, _STREAM_SCHEMA, "cur", logger)

        assert next(stream).column("id").to_pylist() == [1]
        with pytest.raises(psycopg.OperationalError):
            next(stream)
        # Re-running the query here would re-emit rows the pipeline already merged.
        server_cursor.execute.assert_not_called()

    def test_a_refused_binary_result_does_not_fall_back_to_the_server_cursor(self, logger):
        stream_cursor = _rows_cursor(BinaryResultRefusedError(BINARY_RESULT_ERROR))
        server_cursor = _stream_cursor([[(9,)]])
        connection = _stream_connection(server_cursor, stream_cursor)

        with pytest.raises(BinaryResultRefusedError):
            list(_stream_arrow_batches(connection, _STREAM_QUERY, 2, _STREAM_SCHEMA, "cur", logger))

    def test_each_batch_gets_its_own_wait_limit(self, logger, mocker):
        # A limit on the read as a whole would end a long read that is in good health.
        deadlines: list[float] = []

        @contextmanager
        def record_deadline(_connection, timeout_seconds):
            deadlines.append(timeout_seconds)
            yield

        mocker.patch(f"{_REDSHIFT_MODULE}.client_side_deadline", record_deadline)
        connection = _stream_connection(_stream_cursor([]), _rows_cursor([(1,), (2,), (3,)]))

        list(_stream_arrow_batches(connection, _STREAM_QUERY, 2, _STREAM_SCHEMA, "cur", logger))

        # Two batches, then the wait that finds the end of the result.
        assert deadlines == [
            STREAM_FIRST_BATCH_DEADLINE_SECONDS,
            STREAM_NEXT_BATCH_DEADLINE_SECONDS,
            STREAM_NEXT_BATCH_DEADLINE_SECONDS,
        ]

    @pytest.mark.parametrize("read_path", ["stream", "server_cursor"])
    def test_a_silent_cluster_ends_the_read_with_a_retryable_error(self, logger, mocker, read_path):
        mocker.patch(f"{_REDSHIFT_MODULE}.STREAM_FIRST_BATCH_DEADLINE_SECONDS", 0.05)
        cancelled = threading.Event()

        def silent_until_cancelled(*args, **kwargs):
            assert cancelled.wait(5)
            raise psycopg.errors.QueryCanceled("canceling statement due to user request")

        if read_path == "stream":
            stream_cursor = _rows_cursor([])
            stream_cursor.stream.side_effect = silent_until_cancelled
            server_cursor = _stream_cursor([[(9,)]])
        else:
            stream_cursor = _rows_cursor(psycopg.errors.FeatureNotSupported("single row mode not supported"))
            server_cursor = _stream_cursor([])
            server_cursor.fetchmany.side_effect = silent_until_cancelled
        connection = _stream_connection(server_cursor, stream_cursor)
        connection.cancel_safe.side_effect = lambda timeout: cancelled.set()

        with pytest.raises(RedshiftReadTimeoutError) as error:
            list(_stream_arrow_batches(connection, _STREAM_QUERY, 2, _STREAM_SCHEMA, "cur", logger))

        if read_path == "stream":
            # The cursor fallback would run the same query on the same silent cluster.
            server_cursor.execute.assert_not_called()
        source = RedshiftSource()
        assert error_message_matches(str(error.value), source.get_retryable_errors())
        assert not error_message_matches(str(error.value), {**Any_Source_Errors, **source.get_non_retryable_errors()})


class TestHasDuplicatePrimaryKeys:
    def test_returns_false_when_no_pks(self, impl, cursor, logger):
        assert impl.has_duplicate_primary_keys(cursor, "public", "t", None, logger) is False
        assert impl.has_duplicate_primary_keys(cursor, "public", "t", [], logger) is False

    def test_returns_inconclusive_on_exception(self, impl: Any, cursor: Any, logger: Any) -> None:
        cursor.execute.side_effect = RuntimeError("boom")
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.has_duplicate_primary_keys(cursor, "public", "t", ["id"], logger) is None
        mock_capture.assert_called_once()

    def test_row_filters_bound_both_sides_of_the_check(self, impl: Any, cursor: Any, logger: Any) -> None:
        cursor.fetchone.return_value = None

        impl.has_duplicate_primary_keys(
            cursor,
            "public",
            "t",
            ["id"],
            logger,
            incremental_window=("updated_at", ">", "2026-01-01"),
            row_filters=[
                ValidatedRowFilter(column="tenant", operator="=", value="acme", category=ColumnTypeCategory.STRING)
            ],
        )

        executed = cursor.execute.call_args.args[0].as_string()
        assert executed.count('"tenant"') == 2

    def test_an_aborted_check_is_inconclusive_not_clean(self, impl: Any, cursor: Any, logger: Any) -> None:
        cursor.execute.side_effect = psycopg.errors.InternalError_("system requested abort")

        assert impl.has_duplicate_primary_keys(cursor, "public", "t", ["id"], logger) is None

    def test_query_canceled_is_propagated(self, impl: Any, cursor: Any, logger: Any) -> None:
        cursor.execute.side_effect = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        with pytest.raises(psycopg.errors.QueryCanceled):
            impl.has_duplicate_primary_keys(cursor, "public", "t", ["id"], logger)

    def test_operational_error_is_propagated(self, impl, cursor, logger):
        # A connection-level failure (e.g. the SSL connection dropping mid-query) means the probe
        # never ran — swallowing it as "no duplicate keys" would be a false negative, so it must
        # propagate instead of being reported to error tracking and defaulted to False.
        cursor.execute.side_effect = psycopg.OperationalError(
            "consuming input failed: SSL connection has been closed unexpectedly"
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            with pytest.raises(psycopg.OperationalError):
                impl.has_duplicate_primary_keys(cursor, "public", "t", ["id"], logger)
        mock_capture.assert_not_called()

    def test_insufficient_privilege_is_not_reported(self, impl: Any, cursor: Any, logger: Any) -> None:
        # The connecting role lacks SELECT on the relation (or a materialized view's base table) —
        # a customer permission-config issue, not an actionable bug. The probe is best-effort, so
        # skip gracefully without reporting the expected error to error tracking.
        cursor.execute.side_effect = psycopg.errors.InsufficientPrivilege(
            'permission denied for materialized view base relation "some_mv"'
        )
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.has_duplicate_primary_keys(cursor, "public", "t", ["id"], logger) is None
        mock_capture.assert_not_called()

    def test_undefined_table_is_not_reported(self, impl: Any, cursor: Any, logger: Any) -> None:
        # The table was dropped or renamed between schema discovery and this probe running — a
        # customer-side change, not an actionable bug. The probe is best-effort, so skip gracefully
        # without reporting the expected error to error tracking.
        cursor.execute.side_effect = psycopg.errors.UndefinedTable('relation "public.t" does not exist')
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.capture_exception"
        ) as mock_capture:
            assert impl.has_duplicate_primary_keys(cursor, "public", "t", ["id"], logger) is None
        mock_capture.assert_not_called()


# ---------------------------------------------------------------------------
# Listing — exercise impl methods that take a real cursor mock
# ---------------------------------------------------------------------------


def _columns_conn(*fetches: list[tuple[Any, ...]]) -> tuple[MagicMock, MagicMock]:
    conn = MagicMock()
    cur = MagicMock()
    cur.__enter__.return_value = cur
    cur.fetchall.side_effect = [*fetches, [], [], []]
    conn.cursor.return_value = cur
    return conn, cur


class TestGetColumns:
    def test_excludes_redshift_internal_columns(self, impl):
        # Discovery must drop the `padb_internal_*` columns Redshift stamps onto materialized
        # views — they never come back from `SELECT *`, so surfacing them desyncs the schema.
        conn, cur = _columns_conn([])

        impl.get_columns(conn, _make_config(), names=None)

        executed_sql, executed_params = cur.execute.call_args_list[0].args
        assert "column_name NOT LIKE %(internal_column)s" in executed_sql
        assert executed_params["internal_column"] == "padb_internal%"

    def test_requested_relation_hidden_from_information_schema_is_read_from_pg_catalog(self, impl):
        # A materialized view the role can read may still have no `information_schema.columns`
        # rows, which made "edit sync method" report the relation as missing or unreadable.
        conn, cur = _columns_conn(
            [("public", "orders", "id", "bigint", "NO")],
            [
                ("public", "daily_totals", "day", "date", "NO"),
                ("public", "daily_totals", "total", "numeric(18,2)", "YES"),
                ("public", "daily_totals", "label", "character varying(256)", "YES"),
                ("public", "daily_totals", "refreshed_at", "timestamp without time zone", "YES"),
            ],
        )

        result = impl.get_columns(conn, _make_config(schema=""), names=["public.orders", "public.daily_totals"])

        assert result == {
            "public.orders": [("id", "bigint", False)],
            "public.daily_totals": [
                ("day", "date", False),
                ("total", "numeric", True),
                ("label", "character varying", True),
                ("refreshed_at", "timestamp without time zone", True),
            ],
        }
        catalog_sql, catalog_params = cur.execute.call_args.args
        assert "pg_catalog.pg_attribute" in catalog_sql
        assert "n.nspname = %(sch_0)s AND c.relname = %(tbl_0)s" in catalog_sql
        assert catalog_params["tbl_0"] == "daily_totals"
        assert "orders" not in catalog_params.values()

    def test_full_listing_adds_materialized_views_missing_from_information_schema(self, impl):
        # A schema refresh disables the sync of every table it no longer lists, so a hidden
        # materialized view has to come back from `svv_mv_info` + `pg_catalog`. One that
        # `information_schema` did list must not be read twice.
        conn, cur = _columns_conn(
            [
                ("public", "orders", "id", "bigint", "NO"),
                ("public", "listed_mv", "id", "bigint", "NO"),
            ],
            [("public", "listed_mv"), ("public", "hidden_mv")],
            [("public", "hidden_mv", "id", "integer", "NO")],
        )

        result = impl.get_columns(conn, _make_config(), names=None)

        assert result == {
            "orders": [("id", "bigint", False)],
            "listed_mv": [("id", "bigint", False)],
            "hidden_mv": [("id", "integer", False)],
        }
        mv_sql = cur.execute.call_args_list[1].args[0]
        assert "svv_mv_info" in mv_sql
        catalog_params = cur.execute.call_args.args[1]
        assert catalog_params["name_0"] == "hidden_mv"
        assert "listed_mv" not in catalog_params.values()


class TestGetPrimaryKeys:
    def test_returns_empty_for_no_tables(self, impl):
        result = impl.get_primary_keys(MagicMock(), _make_config(), [])
        assert result == {}

    def test_blank_schema_bare_name_degrades_without_crashing(self, impl):
        # Unknown-schema key must not crash the batch query (None can't sort with str schemas).
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.fetchall.return_value = []
        conn.cursor.return_value = cur

        result = impl.get_primary_keys(conn, _make_config(schema=""), ["users"])
        assert result == {"users": None}

    def test_swallows_errors_and_returns_none_per_table(self, impl):
        # Discovery runs every probe on one transactional connection, so the aborted transaction
        # has to go here: the row-count and sortkey probes that follow would otherwise fail on
        # `InFailedSqlTransaction` and lose metadata this failure never touched.
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.execute.side_effect = Exception("denied")
        conn.cursor.return_value = cur
        conn.info.transaction_status = TransactionStatus.INERROR

        result = impl.get_primary_keys(conn, _make_config(), ["users"])

        assert result == {"users": None}
        conn.rollback.assert_called_once()


class TestGetRowCounts:
    def test_returns_empty_for_no_tables(self, impl):
        assert impl.get_row_counts(MagicMock(), _make_config(), []) == {}

    def test_blank_schema_counts_tables_and_views_per_namespace(self, impl):
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        # 1: SET statement_timeout, 2: svv_table_info, 3: pg_views, 4: svv_mv_info, 5: UNION ALL counts.
        cur.fetchall.side_effect = [
            [("analytics", "events", 500)],  # svv_table_info (materialized tables)
            [("public", "events")],  # pg_views (views aren't in svv_table_info)
            [],  # svv_mv_info
            [("public", "events", 42)],  # COUNT(*) per view
        ]
        conn.cursor.return_value = cur

        result = impl.get_row_counts(conn, _make_config(schema=""), ["analytics.events", "public.events"])

        # Same table name in two namespaces stays distinct; the view falls through to COUNT(*).
        assert result == {"analytics.events": 500, "public.events": 42}

    def test_materialized_view_falls_through_to_count_query(self, impl):
        # A materialized view is in neither `svv_table_info` (registered under an internal name)
        # nor `pg_views`, so without the `svv_mv_info` probe it got no row count at all.
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.fetchall.side_effect = [
            [],  # svv_table_info
            [],  # pg_views
            [("public", "daily_totals")],  # svv_mv_info
            [("public", "daily_totals", 7)],  # COUNT(*)
        ]
        conn.cursor.return_value = cur

        assert impl.get_row_counts(conn, _make_config(), ["daily_totals"]) == {"daily_totals": 7}

    def test_failed_materialized_view_probe_keeps_the_other_counts(self, impl):
        # The probe is isolated so a role without access to `svv_mv_info` loses only the
        # materialized-view counts, not every count in the batch.
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.execute.side_effect = [None, None, None, Exception("permission denied for relation svv_mv_info")]
        cur.fetchall.side_effect = [
            [("public", "users", 500)],  # svv_table_info
            [],  # pg_views
        ]
        conn.cursor.return_value = cur

        assert impl.get_row_counts(conn, _make_config(), ["users"]) == {"users": 500}

    def test_returns_empty_on_exception(self, impl):
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.execute.side_effect = Exception("denied")
        conn.cursor.return_value = cur

        assert impl.get_row_counts(conn, _make_config(), ["users"]) == {}


class TestGetLeadingIndexColumns:
    def _make_conn(self, rows):
        conn = MagicMock()
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.fetchall.return_value = rows
        conn.cursor.return_value = cur
        return conn

    def test_returns_empty_for_no_tables(self, impl):
        assert impl.get_leading_index_columns(MagicMock(), _make_config(), []) == {}

    def test_blank_schema_classifies_sortkeys_per_namespace(self, impl):
        conn = self._make_conn(
            [
                ("analytics", "messages", "created_at", 1),
                ("public", "messages", "a", -1),
                ("public", "messages", "b", 2),
            ]
        )
        result = impl.get_leading_index_columns(
            conn, _make_config(schema=""), ["analytics.messages", "public.messages"]
        )
        assert result == {"analytics.messages": {"created_at"}, "public.messages": {"a", "b"}}


# ---------------------------------------------------------------------------
# Source wiring — singleton + get_implementation + non-retryable errors
# ---------------------------------------------------------------------------


class TestRedshiftSourceNonRetryableErrors:
    def test_permission_denied_raw_message_is_non_retryable(self):
        # The activity-level check matches the raw `str(exception)`, which for a psycopg
        # `InsufficientPrivilege` never contains the class name — only the `InsufficientPrivilege`
        # key (which only matches once Temporal's `ApplicationError` wraps the failure with the
        # class name) would miss this, letting the activity burn its full retry budget on a
        # permission denial that can't resolve itself.
        error_msg = 'permission denied for materialized view base relation "Payment_Actions"'
        non_retryable = RedshiftSource().get_non_retryable_errors()
        is_non_retryable = any(pattern in error_msg for pattern in non_retryable.keys())
        assert is_non_retryable

    @pytest.mark.parametrize(
        "error_msg",
        [
            # The endpoint answers libpq's SSL request with an error, so every attempt fails the same
            # way. Schema discovery must skip it rather than retry and report each attempt.
            'connection failed: connection to server at "10.0.0.1", port 5439 failed: '
            "server sent an error response during SSL exchange",
            str(psycopg.errors.ProtocolViolation(BINARY_RESULT_ERROR)),
            str(psycopg.errors.ProtocolViolation(UNEXPECTED_FETCH_RESULT_ERROR)),
        ],
        ids=["ssl_exchange_error_response", "binary_result_refused", "fetch_result_refused"],
    )
    def test_permanent_server_failures_are_non_retryable(self, error_msg):
        source = RedshiftSource()
        assert error_message_matches(error_msg, {**Any_Source_Errors, **source.get_non_retryable_errors()})
        assert not error_message_matches(error_msg, source.get_retryable_errors())

    @pytest.mark.parametrize(
        "error_msg",
        [
            f"{HOST_RESOLUTION_TIMEOUT_ERROR} after 15.0s",
            TEMPORARY_HOST_RESOLUTION_ERROR,
            "connection timeout expired",
        ],
    )
    def test_connect_time_failures_are_classified_retryable(self, error_msg):
        source = RedshiftSource()
        assert any(pattern in error_msg for pattern in source.get_retryable_errors())
        assert not error_message_matches(error_msg, {**Any_Source_Errors, **source.get_non_retryable_errors()})
        assert source.get_retryable_errors() == set(source.get_retry_exhausted_errors().keys())

    @pytest.mark.parametrize(
        "error_msg",
        [
            # Reported by error tracking: a mid-stream socket drop raised once `cursor.stream()`
            # has already yielded rows, so `_stream_arrow_batches` can no longer retry in-process
            # (re-running the query would re-emit consumed rows) and the raw psycopg error
            # propagates all the way up to the activity.
            "consuming input failed: SSL SYSCALL error: EOF detected",
            "server closed the connection unexpectedly",
            "the connection is lost",
        ],
    )
    def test_mid_stream_connection_drops_are_classified_retryable(self, error_msg):
        # The retryable/exhausted key-set invariant is covered once, for any error message, by
        # `test_connect_time_failures_are_classified_retryable` above.
        source = RedshiftSource()
        assert error_message_matches(error_msg, source.get_retryable_errors())
        assert not error_message_matches(error_msg, {**Any_Source_Errors, **source.get_non_retryable_errors()})


class TestRedshiftValidateCredentials:
    @pytest.mark.parametrize(
        "raw_error,expected_fragment",
        [
            # We always connect with sslmode=require, so a server that doesn't support SSL is a
            # host/port misconfiguration on the customer's side.
            (
                'connection failed: connection to server at "10.0.0.1", port 5439 failed: '
                "server does not support SSL, but SSL was required",
                "does not support SSL",
            ),
            # The SSH tunnel's local forward closing during the startup handshake.
            (
                'connection failed: connection to server at "127.0.0.1", port 41000 failed: '
                "server closed the connection unexpectedly\n\tThis probably means the server "
                "terminated abnormally\n\tbefore or while processing the request.",
                "bastion can reach the cluster",
            ),
            (
                'connection failed: connection to server at "10.0.0.1", port 5439 failed: '
                "server sent an error response during SSL exchange",
                "not at a proxy or load balancer",
            ),
        ],
        ids=["ssl_unsupported", "ssh_forward_closed", "ssl_exchange_error_response"],
    )
    def test_known_connect_failures_return_friendly_error_without_capturing(self, mocker, raw_error, expected_fragment):
        config = _make_config()
        source = RedshiftSource()
        mocker.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None))
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        mocker.patch.object(source, "get_schemas", side_effect=psycopg.OperationalError(raw_error))
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.source.capture_exception"
        )

        ok, error = source.validate_credentials(config, team_id=1)

        assert ok is False
        assert error is not None and expected_fragment in error
        assert "127.0.0.1" not in error and "10.0.0.1" not in error
        capture.assert_not_called()

    @pytest.mark.parametrize(
        "refusal,expected_fragment",
        [
            (HostNotAllowedError("Database host not allowed: resolves to a private address"), "not allowed"),
            (TemporaryHostResolutionError("db.example.com"), "Try again in a moment"),
        ],
    )
    def test_a_host_the_policy_refuses_is_returned_without_capturing(self, mocker, refusal, expected_fragment):
        config = _make_config()
        source = RedshiftSource()
        mocker.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None))
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        mocker.patch.object(source, "get_schemas", side_effect=refusal)
        capture = mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.source.capture_exception"
        )

        ok, error = source.validate_credentials(config, team_id=1)

        assert ok is False
        assert error is not None and expected_fragment in error
        capture.assert_not_called()

    @pytest.mark.parametrize(
        ("err", "expected_fragments"),
        [
            # sshtunnel's raw "Could not establish session to SSH gateway" is meaningless to the user;
            # it must be replaced with concrete guidance rather than surfaced verbatim.
            (BaseSSHTunnelForwarderError("Could not establish session to SSH gateway"), ("SSH tunnel", "firewall")),
            (SSHGatewayClosedBeforeBannerError(), ("IP addresses", "MaxStartups")),
        ],
    )
    def test_ssh_gateway_session_error_maps_to_actionable_message(self, mocker, err, expected_fragments):
        config = _make_config()
        source = RedshiftSource()
        mocker.patch.object(source, "ssh_tunnel_is_valid", return_value=(True, None))
        mocker.patch.object(source, "is_database_host_valid", return_value=(True, None))
        mocker.patch.object(source, "get_schemas", side_effect=err)

        ok, error = source.validate_credentials(config, team_id=1)

        assert ok is False
        assert error is not None
        assert "Could not establish session to SSH gateway" not in error
        assert all(fragment in error for fragment in expected_fragments)


class TestRedshiftSourceForPipeline:
    def test_forwards_chunk_size_override_from_external_data_schema(self, mocker):
        schema_row = MagicMock()
        schema_row.chunk_size_override = 9999
        mocker.patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.source.ExternalDataSchema.objects.get",
            return_value=schema_row,
        )
        build_pipeline = mocker.patch.object(RedshiftImplementation, "build_pipeline", return_value=MagicMock())

        source = RedshiftSource()
        config = _make_config()
        inputs = _make_inputs()
        source.source_for_pipeline(config, inputs)

        build_pipeline.assert_called_once_with(config, inputs, chunk_size_override=9999)


# ---------------------------------------------------------------------------
# End-to-end build_pipeline — wired through RedshiftImplementation
# ---------------------------------------------------------------------------


@pytest.fixture
def build_pipeline_mocks(mocker):
    """Patch psycopg.connect + per-cursor metadata methods on RedshiftImplementation
    so `build_pipeline` can run end-to-end without a real Redshift server.
    """
    fake_table = Table(
        name="messages",
        parents=("public",),
        columns=[RedshiftColumn(name="id", data_type="integer", nullable=False)],
        type="table",
    )

    mocker.patch.object(RedshiftImplementation, "get_table_metadata", return_value=fake_table)
    mocker.patch.object(RedshiftImplementation, "get_primary_keys_for_table", return_value=["id"])
    mocker.patch.object(RedshiftImplementation, "get_rows_to_sync", return_value=0)
    mocker.patch.object(RedshiftImplementation, "get_chunk_size", return_value=1000)
    mocker.patch.object(RedshiftImplementation, "get_partition_settings", return_value=None)
    mocker.patch.object(RedshiftImplementation, "has_duplicate_primary_keys", return_value=False)

    streaming_cursor = MagicMock()
    streaming_cursor.__enter__.return_value = streaming_cursor
    streaming_cursor.description = [MagicMock(name="id")]
    streaming_cursor.description[0].name = "id"
    streaming_cursor.fetchmany.return_value = []

    # The metadata pass uses the patched `RedshiftImplementation`
    # methods, so a single cursor mock can serve both connections —
    # only the streaming connection requires `conn.adapters` to be set.
    state = {"first_conn": True}
    created_conns: list = []

    def connect_side_effect(*args, **kwargs):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value = streaming_cursor
        # psycopg requires autocommit be set before a transaction starts; default the mock to
        # False so a test can assert build_pipeline flips it on the metadata connection.
        conn.autocommit = False
        if not state["first_conn"]:
            conn.adapters = MagicMock()
        state["first_conn"] = False
        created_conns.append(conn)
        return conn

    mock_connect = mocker.patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.psycopg.connect",
        side_effect=connect_side_effect,
    )
    mock_connect.created_conns = created_conns
    return mock_connect, streaming_cursor


class TestConnect:
    @pytest.mark.parametrize(
        "overrides,expected_sslmode",
        [({}, "require"), ({"verify_server_certificate": "true"}, "verify-full")],
    )
    def test_certificate_verification_is_opt_in(self, mocker, overrides, expected_sslmode):
        mock_connect = mocker.patch(f"{_REDSHIFT_MODULE}.psycopg.connect")

        with RedshiftImplementation().connect(_make_config(**overrides), statement_timeout_ms=None):
            pass

        assert mock_connect.call_args.kwargs["sslmode"] == expected_sslmode


class TestIsTransientConnectionDropError:
    def test_does_not_match_non_operational_error(self):
        assert _is_transient_connection_drop_error(ValueError("the connection is lost")) is False


class TestBuildPipeline:
    def test_gives_up_after_max_attempts_on_persistent_connection_drop(self, build_pipeline_mocks, mocker):
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.time.sleep")
        mocker.patch.object(
            RedshiftImplementation,
            "get_table_metadata",
            side_effect=psycopg.OperationalError("the connection is lost"),
        )

        impl = RedshiftImplementation()
        with pytest.raises(psycopg.OperationalError):
            impl.build_pipeline(_make_config(), _make_inputs())

    def test_retries_once_on_transient_connection_drop_opening_the_streaming_connection(
        self, build_pipeline_mocks, mocker
    ):
        # Regression: unlike the metadata connect above, opening the streaming connection had no
        # in-process retry. Nothing has been read yet at that point, so a drop there is exactly as
        # safe to retry as a setup-phase drop — but without the retry it fell straight through to a
        # full Temporal activity retry that restarts the whole sync.
        mocker.patch("products.warehouse_sources.backend.temporal.data_imports.sources.redshift.redshift.time.sleep")
        mock_connect, streaming_cursor = build_pipeline_mocks
        real_side_effect = mock_connect.side_effect
        attempts = {"n": 0}

        def flaky_streaming_connect(*args, **kwargs):
            attempts["n"] += 1
            # Call 1 is the metadata connect; call 2 is the first streaming connect attempt.
            if attempts["n"] == 2:
                raise psycopg.OperationalError("the connection is lost")
            return real_side_effect(*args, **kwargs)

        mock_connect.side_effect = flaky_streaming_connect

        impl = RedshiftImplementation()
        response = impl.build_pipeline(_make_config(), _make_inputs())
        list(response.items())  # type: ignore[arg-type]

        assert attempts["n"] == 3
        # The metadata connect's own `SET statement_timeout` also calls `execute` on this shared
        # cursor mock, so asserting `execute.called` would pass even if the retried streaming
        # connection never ran its query. `stream` is only called once the retry succeeds.
        streaming_cursor.stream.assert_called_once()

    def test_sync_all_names_the_columns_rediscovered_before_streaming(self, build_pipeline_mocks, mocker):
        # A role holding column grants instead of table grants cannot run `SELECT *`, because the
        # star expands to columns it may not read. The cluster drops `nickname` between setup and
        # the read here: naming it would fail the read as a permanent error, which disables the
        # schema.
        def table_with(*columns: str) -> Table:
            return Table(
                name="messages",
                parents=("public",),
                columns=[RedshiftColumn(name=name, data_type="varchar", nullable=True) for name in columns],
                type="table",
            )

        mocker.patch.object(
            RedshiftImplementation,
            "get_table_metadata",
            side_effect=[table_with("id", "email", "nickname"), table_with("id", "email")],
        )
        _, streaming_cursor = build_pipeline_mocks
        impl = RedshiftImplementation()

        response = impl.build_pipeline(_make_config(), _make_inputs())
        list(response.items())  # type: ignore[arg-type]

        streaming_query = streaming_cursor.stream.call_args.args[0]
        assert streaming_query.as_string().startswith('SELECT "id", "email" FROM')

    def test_chunk_size_override_skips_probe(self, build_pipeline_mocks, mocker):
        mocked_chunk_size = mocker.patch.object(RedshiftImplementation, "get_chunk_size")
        impl = RedshiftImplementation()
        impl.build_pipeline(_make_config(), _make_inputs(), chunk_size_override=4242)
        mocked_chunk_size.assert_not_called()

    @pytest.mark.parametrize(
        "input_overrides,expected",
        [
            pytest.param(
                {
                    "should_use_incremental_field": True,
                    "incremental_field": "id",
                    "incremental_field_type": IncrementalFieldType.Integer,
                },
                True,
                id="incremental",
            ),
            pytest.param({}, False, id="full_refresh"),
        ],
    )
    def test_claims_ascending_order_only_for_an_incremental_run(
        self, build_pipeline_mocks: Any, input_overrides: dict[str, Any], expected: bool
    ) -> None:
        response = RedshiftImplementation().build_pipeline(_make_config(), _make_inputs(**input_overrides))
        assert response.sort_mode == ("asc" if expected else None)


# ---------------------------------------------------------------------------
# Connection lifecycle
# ---------------------------------------------------------------------------


class TestGetConnectionMetadata:
    # Source creation looks this method up by name (duck-typed) and silently persists {} when
    # it's absent — which left direct Redshift connections labeled as Postgres in the SQL editor.
    @pytest.mark.parametrize(
        "schema,expected_schema",
        [("public", "public"), ("", None), (None, None)],
    )
    def test_reports_redshift_engine_without_connecting(self, schema, expected_schema):
        metadata = RedshiftSource().get_connection_metadata(_make_config(schema=schema), team_id=1)

        assert metadata == {"engine": "redshift", "database": "dev", "schema": expected_schema}
