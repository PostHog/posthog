"""MSSQL driver for PostHog's data-warehouse import pipeline.

Everything MSSQL-specific — connection lifecycle (with SSH tunnel),
schema listing, per-cursor metadata for the streaming sync, the dlt
pipeline build, type conversions — lives on `MSSQLImplementation`.
The source-class `MSSQLSource` is a thin PostHog-layer wrapper that
just holds an instance and validates credentials.
"""

from __future__ import annotations

import time
import uuid
import datetime
import functools
import collections
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any, TypeVar, cast

import pyarrow as pa
import pymssql
import structlog
from structlog.types import FilteringBoundLogger

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.psycopg_helpers import is_resolvable_hostname
from posthog.temporal.common.errors import NonReportableError

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.arrow_utils import (
    DEFAULT_NUMERIC_PRECISION,
    DEFAULT_NUMERIC_SCALE,
    BinaryColumnReporter,
    build_pyarrow_decimal_type,
    restrict_schema_to_columns,
    table_from_iterator,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import (
    incremental_type_to_initial_value,
    incremental_type_to_operator,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.deadline import (
    DeadlineExceededError,
    iterate_with_deadline,
    run_with_deadline,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    HostNotAllowedError,
    bracket_host,
    host_lookup_is_skipped,
    open_ssh_tunnel,
    resolve_safe_host,
    unbracket_host,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql import (
    BracketIdentifierQuoter,
    Column,
    Table,
    TableProjection,
    ValidatedRowFilter,
    compute_projected_columns,
    format_projected_select_clause,
    render_named_conditions,
    resolve_table_projection,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.batching import fetch_row_batches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.implementation import (
    SourceMetadata,
    SQLSourceImplementation,
    TableStats,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.incremental import (
    IncrementalFieldFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.keyset import checked_keyset_key
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.location import (
    normalize_namespace,
    resolve_source_location,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mssql import MSSQLSourceConfig
from products.warehouse_sources.backend.types import ExternalDataSchemaSyncType, IncrementalFieldType, PartitionSettings

__all__ = [
    "MSSQLColumn",
    "MSSQLImplementation",
    "MSSQLResumeState",
    "filter_mssql_incremental_fields",
]

_IDENTIFIER_QUOTER = BracketIdentifierQuoter()

# Schemas every MSSQL database ships with that never hold user tables. `db_*` covers the
# fixed database roles (db_owner, db_datareader, …), which also surface as schemas.
SYSTEM_MSSQL_SCHEMAS = ("sys", "guest", "INFORMATION_SCHEMA")

_T = TypeVar("_T")

# FreeTDS applies this limit to the TCP connect and to the login.
MSSQL_LOGIN_TIMEOUT_SECONDS = 5

# The Azure SQL gateway routes a login on the name FreeTDS dials, so these hosts keep it. Microsoft
# runs these zones, so a record cannot be rebound: https://learn.microsoft.com/azure/private-link/private-endpoint-dns
# and https://docs.azure.cn/en-us/synapse-analytics/sql/connect-overview
_AZURE_SQL_DNS_ZONES = (
    "database.windows.net",
    "database.usgovcloudapi.net",
    "database.chinacloudapi.cn",
    "sql.azuresynapse.net",
    "sql.azuresynapse.usgovcloudapi.net",
    "sql.azuresynapse.azure.cn",
)

# DB-Lib errors 20009 and 20002. FreeTDS 1.5 (bundled by pymssql 2.4.x) renamed every DB-Lib
# message from "Adaptive Server" (its original Sybase-derived branding) to "TDS server"; a worker
# still on an older pymssql/FreeTDS build can report either wording, so a matcher must list both.
MSSQL_SERVER_UNREACHABLE_ERRORS = (
    "Adaptive Server is unavailable or does not exist",
    "TDS server is unavailable or does not exist",
)
MSSQL_SERVER_CONNECTION_FAILED_ERRORS = (
    "Adaptive Server connection failed",
    "TDS server connection failed",
)

# The longest a metadata statement waits for a lock before SQL Server ends it with error 1222. The
# catalog views wait behind a schema modification lock, so an open DDL transaction on the server
# blocks them without limit.
MSSQL_METADATA_LOCK_TIMEOUT_MS = 60_000

# The same limit for the connection that reads the rows. The server default is to wait without
# limit, so a read behind a long transaction of the customer's workload held its worker until that
# transaction ended. It is longer than the metadata limit because a read that waits and then
# continues loses nothing, and a read that fails starts again from its last checkpoint.
MSSQL_ROW_READ_LOCK_TIMEOUT_MS = 300_000

# Client-side limits on the wait for one batch of rows. pymssql cannot limit a query on one
# connection (see the note on `dbsettime` below), so the read runs under `iterate_with_deadline`.
# The limits are on one silent wait and not on the read, so a long read that keeps returning rows
# never reaches them. The first batch includes the connect, the catalog re-read, and the query,
# which sorts the full result of an incremental read before it returns a row. Both are above
# `MSSQL_ROW_READ_LOCK_TIMEOUT_MS`, so a lock wait ends with the error of the server first.
MSSQL_FIRST_BATCH_DEADLINE_SECONDS = 1800
MSSQL_NEXT_BATCH_DEADLINE_SECONDS = 600

# Stable prefix, matched by `MSSQLSource.get_retryable_errors`.
MSSQL_ROW_READ_TIMEOUT_ERROR = "SQL Server sent no rows"

# Client-side limits on the work that runs before the first row is read. pymssql has no limit that
# can do this job: its `timeout` argument calls the DB-Library function `dbsettime`, which applies
# to every connection in the process, so it would also end the row read of each other MSSQL import
# on this worker. The work runs under `run_with_deadline` instead.
#
# Schema discovery must end before the 10 minute `start_to_close_timeout` of its Temporal activity.
MSSQL_SCHEMA_DISCOVERY_DEADLINE_SECONDS = 300
MSSQL_TABLE_SETUP_DEADLINE_SECONDS = 300
MSSQL_ROW_COUNT_DEADLINE_SECONDS = 120

# Stable prefix, matched by `MSSQLSource.get_non_retryable_errors`.
MSSQL_METADATA_TIMEOUT_ERROR = "SQL Server did not answer in time"


class MSSQLMetadataTimeoutError(NonReportableError):
    """SQL Server gave no answer to the connect or to a metadata query before the deadline."""

    def __init__(self, action: str, timeout_seconds: float) -> None:
        super().__init__(f"{MSSQL_METADATA_TIMEOUT_ERROR} while PostHog {action} (waited {timeout_seconds:g} seconds)")


class MSSQLRowReadTimeoutError(Exception):
    """SQL Server sent no batch of rows before the deadline. A later attempt can succeed."""

    def __init__(self, timeout_seconds: float) -> None:
        super().__init__(f"{MSSQL_ROW_READ_TIMEOUT_ERROR} for {timeout_seconds:g} seconds, so PostHog ended the read")


def read_rows_with_deadline(read: Callable[[], Iterator[_T]]) -> Iterator[_T]:
    """Yield the batches of `read()`, and raise `MSSQLRowReadTimeoutError` when one does not come in time."""
    try:
        yield from iterate_with_deadline(
            read,
            first_item_timeout_seconds=MSSQL_FIRST_BATCH_DEADLINE_SECONDS,
            next_item_timeout_seconds=MSSQL_NEXT_BATCH_DEADLINE_SECONDS,
            thread_name="mssql-row-read",
        )
    except DeadlineExceededError as e:
        raise MSSQLRowReadTimeoutError(e.timeout_seconds) from e


def run_metadata_with_deadline(operation: Callable[[], _T], *, action: str, timeout_seconds: float) -> _T:
    """Run connect-and-read metadata work, and raise `MSSQLMetadataTimeoutError` when it hangs."""
    try:
        return run_with_deadline(operation, timeout_seconds=timeout_seconds, thread_name="mssql-metadata")
    except DeadlineExceededError as e:
        raise MSSQLMetadataTimeoutError(action, timeout_seconds) from e


# DB-Lib error 20047 — "DBPROCESS is dead or not enabled". The TDS connection died mid-stream (an
# idle cull, a failover, a brief network blip), leaving pymssql's dbprocess dead so the in-flight
# fetch raises. A fresh connection recovers, so this is transient rather than a config error.
_TRANSIENT_CONNECTION_ERROR = "DBPROCESS is dead or not enabled"

# pymssql's own InterfaceError, raised by `assert_connected` in `_mssql.pyx` when a statement
# (including the implicit transaction `Cursor.execute` starts, or its own `cancel()` clearing
# pending results) finds the dbprocess already dead. Same DBPROCESS-death class as the 20047 case
# above — just surfaced through a different internal code path — so a fresh connection recovers
# here too. Stable prefix, also matched by `MSSQLSource.get_retryable_errors`.
_DEAD_CONNECTION_ERROR = "Not connected to any MS SQL server"
_MAX_DISCOVERY_CONNECTION_ATTEMPTS = 5

# SQL Server error 9002 raised while running `sp_spaceused` for table stats. The transaction log
# for the shared `tempdb` database filled up because another session's active transaction is
# holding it open, so it can't be truncated — this clears once that transaction ends or is rolled
# back and a later attempt can succeed. `fetch_table_stats` is best-effort, so this is matched like
# `_is_transient_connection_error` below and skipped rather than captured as tracked noise.
_TEMPDB_LOG_FULL_ERROR = "The transaction log for database 'tempdb' is full"


def _is_tempdb_log_full_error(error: BaseException) -> bool:
    """True for a SQL Server 9002 tempdb-log-full error that clears once the holding transaction ends."""
    message = " ".join(str(arg) for arg in error.args) if error.args else str(error)
    return _TEMPDB_LOG_FULL_ERROR in message


# pymssql's own message, raised by `Cursor.fetchone`/`fetchmany` when the last `execute()` left no
# result-set header to read. `sp_spaceused` hits this for an object type it can't report on (e.g.
# an external table): SQL Server emits a non-fatal warning and returns without running its SELECT,
# so `execute()` succeeds but leaves nothing to fetch. Table stats are best-effort, so this is
# skipped like the other known pymssql quirks above rather than captured as tracked noise.
_NO_RESULTSET_ERROR = "Statement not executed or executed statement has no resultset"


def _is_no_resultset_error(error: BaseException) -> bool:
    """True for pymssql's `fetchone`/`fetchmany` error when the executed statement had no result set."""
    message = " ".join(str(arg) for arg in error.args) if error.args else str(error)
    return _NO_RESULTSET_ERROR in message


# SQL Server error 1205 — this session was picked as the deadlock victim and its transaction was
# rolled back to break a lock cycle with a concurrent process. SQL Server's own guidance is to
# rerun the transaction: lock contention is momentary, so re-running the identical query usually
# succeeds. Transient lock contention, not a config or data problem.
_DEADLOCK_VICTIM_ERROR = "was deadlocked on lock resources"
_MAX_DEADLOCK_ATTEMPTS = 5

# paramiko raises a bare, message-less EOFError from `start_client` when the SSH gateway accepts
# the TCP connection but closes it during the SSH handshake — a non-SSH service on the port, a
# bastion refusing PostHog's IPs, or a proxy that resets the stream. sshtunnel doesn't wrap it, so
# it escapes as an EOFError whose `str()` is empty, matching no non-retryable rule and retrying
# forever. `connect` translates it into this stable, classifiable message (see
# `MSSQLSource.get_non_retryable_errors`) — same gateway-config class as a wrapped tunnel failure.
_SSH_HANDSHAKE_EOF_ERROR = "SSH gateway closed the connection during the SSH handshake"

# Raised by `get_table_metadata` when INFORMATION_SCHEMA.COLUMNS returns no rows for a table we
# were asked to sync — the table was dropped or renamed at the source after schema discovery (or
# its schema/name no longer matches under the server's collation). Unlike a live SELECT against a
# missing object (SQL Server error 208, "Invalid object name"), this metadata lookup returns an
# empty result set rather than erroring, so this guard fires first. Retrying replays the identical
# lookup and gets the same empty result, so it's classified non-retryable (see
# `MSSQLSource.get_non_retryable_errors`). Kept as a stable prefix so the match stays clear of the
# volatile schema/table name that follows it.
_TABLE_NOT_FOUND_ERROR = "Table not found when reading column metadata"


def _is_transient_connection_error(error: BaseException) -> bool:
    """True for a dbprocess-death error, mid-stream or at connect, that a fresh connection recovers from."""
    message = " ".join(str(arg) for arg in error.args) if error.args else str(error)
    return _TRANSIENT_CONNECTION_ERROR in message or _DEAD_CONNECTION_ERROR in message


def _is_deadlock_victim_error(error: BaseException) -> bool:
    """True for a SQL Server 1205 deadlock-victim error that a rerun recovers from."""
    message = " ".join(str(arg) for arg in error.args) if error.args else str(error)
    return _DEADLOCK_VICTIM_ERROR in message


def retry_on_transient_connection_error(
    operation: Callable[[], _T],
    *,
    max_attempts: int = _MAX_DISCOVERY_CONNECTION_ATTEMPTS,
) -> _T:
    """Run `operation`, retrying a transient MSSQL connection death with bounded backoff.

    Mirrors the in-process discovery retry the Postgres and MySQL sources use: a momentary
    connection death recovers on a fresh connect-and-discover cycle, so retry it here instead of
    failing schema discovery on the first blip and surfacing it as captured error-tracking noise.
    Permanent errors re-raise immediately — `_is_transient_connection_error` only matches the
    transient mid-stream drop.
    """
    attempt = 0
    while True:
        try:
            return operation()
        except pymssql.Error as e:
            attempt += 1
            if attempt >= max_attempts or not _is_transient_connection_error(e):
                raise
            structlog.get_logger().warning(
                "Transient MSSQL connection death during schema discovery; retrying",
                attempt=attempt,
                max_attempts=max_attempts,
                exc_info=e,
            )
            time.sleep(min(2 * attempt, 30))


def retry_on_deadlock(
    operation: Callable[[], _T],
    *,
    max_attempts: int = _MAX_DEADLOCK_ATTEMPTS,
    logger: FilteringBoundLogger | None = None,
) -> _T:
    """Run `operation`, rerunning it with bounded backoff when SQL Server picks us as the deadlock victim.

    A 1205 rolls back our transaction to break the lock cycle, so rerunning the identical query is
    safe and usually succeeds once the contending process releases its locks. Used around the read
    query before any rows are streamed — retrying mid-stream would re-yield already-emitted rows.
    Anything other than a deadlock victim re-raises immediately.
    """
    attempt = 0
    while True:
        try:
            return operation()
        except pymssql.Error as e:
            attempt += 1
            if attempt >= max_attempts or not _is_deadlock_victim_error(e):
                raise
            (logger or structlog.get_logger()).warning(
                "MSSQL query chosen as deadlock victim; rerunning",
                attempt=attempt,
                max_attempts=max_attempts,
                exc_info=e,
            )
            time.sleep(min(2 * attempt, 30))


def _non_system_schema_clause(column: str) -> tuple[str, dict[str, str]]:
    """Predicate excluding MSSQL system schemas + the fixed `db_*` database roles.

    `db[_]%` brackets the `_` so it matches literally (it is a LIKE wildcard otherwise);
    `%%` survives pymssql's pyformat paramstyle since a params dict is always passed.
    """
    params = {f"sys_schema_{index}": name for index, name in enumerate(SYSTEM_MSSQL_SCHEMAS)}
    placeholders = ", ".join(f"%(sys_schema_{index})s" for index in range(len(SYSTEM_MSSQL_SCHEMAS)))
    clause = f"{column} NOT IN ({placeholders}) AND {column} NOT LIKE 'db[_]%%'"
    return clause, params


def _unqualified_table(display: str) -> str:
    """The table part of a qualified `schema.table` (or the whole name if unqualified)."""
    return display.partition(".")[2] or display


def _filter_qualified_tables(
    all_tables: dict[str, list[tuple[str, str, bool]]], names: list[str]
) -> dict[str, list[tuple[str, str, bool]]]:
    """Keep only the requested tables from a qualified (`schema.table`) discovery.

    Matches a qualified name directly; a legacy bare `table` (a pre-migration row whose
    name isn't qualified yet) matches every discovered `*.table`.
    """
    filtered: dict[str, list[tuple[str, str, bool]]] = {}
    for name in names:
        if name in all_tables:
            filtered[name] = all_tables[name]
            continue
        if "." not in name:
            for display, columns in all_tables.items():
                if display.partition(".")[2] == name:
                    filtered[display] = columns
    return filtered


def filter_mssql_incremental_fields(
    columns: list[tuple[str, str, bool]],
) -> list[tuple[str, IncrementalFieldType, bool]]:
    results: list[tuple[str, IncrementalFieldType, bool]] = []
    for column_name, type, nullable in columns:
        type = type.lower()
        if type == "date":
            results.append((column_name, IncrementalFieldType.Date, nullable))
        elif type == "datetime" or type == "datetime2" or type == "smalldatetime":
            results.append((column_name, IncrementalFieldType.DateTime, nullable))
        elif type == "tinyint" or type == "smallint" or type == "int" or type == "bigint":
            results.append((column_name, IncrementalFieldType.Integer, nullable))

    return results


# Key column types a keyset walk can seek on, mapped to the type the seek value is cast to. The
# server compares and orders each of them itself, and each value survives the trip through JSON to
# the next worker without loss. The cast keeps the comparison in the column's own type, so the seek
# stays an index range.
#
# Date and time types with a fraction are left out: pymssql sends a datetime value with millisecond
# precision, so the seek value can be lower than the key it came from. Text is left out because a
# string parameter arrives as nvarchar, which makes the server convert a varchar key column for each
# comparison.
_KEYSET_KEY_TYPES = {
    "tinyint": "tinyint",
    "smallint": "smallint",
    "int": "int",
    "bigint": "bigint",
    "date": "date",
    "uniqueidentifier": "uniqueidentifier",
}


@frozen
class MSSQLResumeState:
    """Where an interrupted read continues from.

    A full refresh stores the key of the last row it handed over, with the columns that key belongs
    to. An incremental read stores the incremental value of that row.
    """

    key_columns: list[str] | None = None
    last_key: list[Any] | None = None
    incremental_value: Any = None


@frozen
class MSSQLUniqueIndex:
    """A unique index from the catalog. Each column is `(name, base type, nullable)`."""

    name: str
    is_clustered: bool
    is_primary_key: bool
    columns: list[tuple[str, str, bool]]


@frozen
class MSSQLKeyset:
    """The unique key a full refresh pages on, or the reason it cannot.

    `reason` is a stable token, so the share of tables that stay on the single query is countable
    from logs.
    """

    columns: list[str] | None = None
    cast_types: list[str] | None = None
    reason: str | None = None


def _keyset_index_reason(index: MSSQLUniqueIndex, readable_columns: set[str]) -> str | None:
    for name, data_type, nullable in index.columns:
        if nullable:
            # `key > last` never matches a NULL, so a row with a NULL key would never be read.
            return "nullable_key"
        if data_type not in _KEYSET_KEY_TYPES:
            return f"non_orderable_type:{data_type}"
        if name not in readable_columns:
            return "key_not_projected"
    return None


def resolve_mssql_keyset(
    *,
    unique_indexes: list[MSSQLUniqueIndex],
    readable_columns: set[str],
    should_use_incremental_field: bool,
) -> MSSQLKeyset:
    """Pick the unique index a full refresh pages on.

    The clustered index comes first, because a walk in its order reads the table in storage order.
    The primary key comes next, then the index with the fewest columns.
    """
    if should_use_incremental_field:
        return MSSQLKeyset(reason="incremental_sync")
    if not unique_indexes:
        return MSSQLKeyset(reason="no_unique_index")

    first_reason: str | None = None
    for index in sorted(
        unique_indexes, key=lambda i: (not i.is_clustered, not i.is_primary_key, len(i.columns), i.name)
    ):
        reason = _keyset_index_reason(index, readable_columns)
        if reason is None:
            return MSSQLKeyset(
                columns=[name for name, _, _ in index.columns],
                cast_types=[_KEYSET_KEY_TYPES[data_type] for _, data_type, _ in index.columns],
            )
        first_reason = first_reason or reason
    return MSSQLKeyset(reason=first_reason)


def _keyset_key_value(value: Any) -> Any:
    """The form of a key value that goes into the checkpoint and into the next seek.

    One form for both uses, so a resumed walk sends the server the same value as an uninterrupted
    one.
    """
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


def _keyset_resume_key(state: MSSQLResumeState | None, keyset_columns: list[str]) -> tuple[Any, ...] | None:
    """The key to seek past, or None to start from the first row.

    A checkpoint for other columns means the table's indexes changed after it was written. A seek
    with it would compare the wrong columns, so the walk starts again.
    """
    if state is None or not state.last_key or state.key_columns != keyset_columns:
        return None
    return tuple(state.last_key)


def _incremental_resume_value(
    state: MSSQLResumeState | None, incremental_field_type: IncrementalFieldType | None
) -> Any | None:
    """The stored incremental value, in the type the query binds."""
    value = state.incremental_value if state is not None else None
    if not isinstance(value, str):
        return value
    if incremental_field_type == IncrementalFieldType.Date:
        return datetime.date.fromisoformat(value)
    if incremental_field_type in (IncrementalFieldType.DateTime, IncrementalFieldType.Timestamp):
        return datetime.datetime.fromisoformat(value)
    return value


class _TrackedFetch:
    """`cursor.fetchmany` that records when the result set has no more rows."""

    def __init__(self, cursor: pymssql.Cursor) -> None:
        self._cursor = cursor
        self.exhausted = False

    def __call__(self, size: int) -> list[Any]:
        rows = self._cursor.fetchmany(size) or []
        self.exhausted = not rows
        return rows


def _keyset_seek_condition(quoted_columns: list[str], placeholders: list[str]) -> str:
    """Rows after the last key, in the order of the key.

    SQL Server has no row-value comparison. This form keeps a range on the first column, which the
    server can seek on. A plain OR of one branch per column often makes it scan the index.
    """
    column, placeholder = quoted_columns[0], placeholders[0]
    if len(quoted_columns) == 1:
        return f"{column} > {placeholder}"
    rest = _keyset_seek_condition(quoted_columns[1:], placeholders[1:])
    return f"{column} >= {placeholder} AND ({column} > {placeholder} OR ({rest}))"


def _build_keyset_query(
    schema: str,
    table_name: str,
    keyset: MSSQLKeyset,
    after: tuple[Any, ...] | None,
    limit: int,
    enabled_columns: list[str] | None = None,
    primary_keys: list[str] | None = None,
    row_filters: list[ValidatedRowFilter] | None = None,
) -> tuple[str, dict[str, Any]]:
    """One page of a full refresh: the next `limit` rows after `after`, in key order."""
    if not keyset.columns or not keyset.cast_types:
        raise ValueError("A keyset query needs key columns")

    qualified_table = _IDENTIFIER_QUOTER.quote_qualified(schema, table_name)
    projected = compute_projected_columns(enabled_columns, primary_keys, None)
    select_clause = format_projected_select_clause(projected, _IDENTIFIER_QUOTER)
    quoted_keys = [_IDENTIFIER_QUOTER.quote(column) for column in keyset.columns]

    conditions, params = render_named_conditions(row_filters or [], _IDENTIFIER_QUOTER)
    if after is not None:
        placeholders = [f"CAST(%(keyset_{index})s AS {cast_type})" for index, cast_type in enumerate(keyset.cast_types)]
        params.update({f"keyset_{index}": value for index, value in enumerate(after)})
        conditions.insert(0, f"({_keyset_seek_condition(quoted_keys, placeholders)})")

    query = f"SELECT TOP ({int(limit)}) {select_clause} FROM {qualified_table}"
    if conditions:
        query = f"{query} WHERE {' AND '.join(conditions)}"
    order_by = ", ".join(f"{column} ASC" for column in quoted_keys)
    return f"{query} ORDER BY {order_by}", params


def _build_query(
    schema: str,
    table_name: str,
    should_use_incremental_field: bool,
    incremental_field: str | None,
    incremental_field_type: IncrementalFieldType | None,
    db_incremental_field_last_value: Any | None,
    add_limit: bool = False,
    enabled_columns: list[str] | None = None,
    primary_keys: list[str] | None = None,
    row_filters: list[ValidatedRowFilter] | None = None,
    include_last_value: bool = False,
) -> tuple[str, dict[str, Any]]:
    # Every identifier interpolated below is validated by the bracket
    # quoter — bad input (`;`, `]`, whitespace, etc.) raises before any
    # SQL is built. Parameter values still flow through pymssql binding.
    qualified_table = _IDENTIFIER_QUOTER.quote_qualified(schema, table_name)
    top = "TOP 100 " if add_limit else ""
    projected = compute_projected_columns(enabled_columns, primary_keys, incremental_field)
    select_clause = format_projected_select_clause(projected, _IDENTIFIER_QUOTER)
    base_query = f"SELECT {top}{select_clause} FROM {qualified_table}"

    filter_conditions, filter_params = render_named_conditions(row_filters or [], _IDENTIFIER_QUOTER)

    if not should_use_incremental_field:
        if filter_conditions:
            return f"{base_query} WHERE {' AND '.join(filter_conditions)}", filter_params
        return base_query, {}

    if incremental_field is None or incremental_field_type is None:
        raise ValueError("incremental_field and incremental_field_type can't be None")

    if db_incremental_field_last_value is None:
        db_incremental_field_last_value = incremental_type_to_initial_value(incremental_field_type)

    # A resumed read stopped at a batch boundary, and rows with the boundary value can sit on both
    # sides of it. It reads that value again, and the merge on the primary key drops the repeats.
    operator = ">=" if include_last_value else incremental_type_to_operator(incremental_field_type)
    quoted_incremental = _IDENTIFIER_QUOTER.quote(incremental_field)
    conditions = [f"{quoted_incremental} {operator} %(incremental_value)s", *filter_conditions]
    query = f"{base_query} WHERE {' AND '.join(conditions)}"
    # it is only safe to have this order by nested in a CTE if TOP is also specified
    # ordering for incremental sync purposes where TOP is not specified is handled in get_rows()
    if add_limit:
        query = f"{query} ORDER BY {quoted_incremental} ASC"

    return query, {"incremental_value": db_incremental_field_last_value, **filter_params}


class MSSQLColumn(Column):
    """Implementation of the `Column` protocol for a MSSQL source.

    Attributes:
        name: The column's name.
        data_type: The name of the column's data type as described in
            https://learn.microsoft.com/en-us/sql/t-sql/data-types/data-types-transact-sql.
        nullable: Whether the column is nullable or not.
        numeric_precision: The number of significant digits. Only used with
            numeric `data_type`s, otherwise `None`.
        numeric_scale: The number of significant digits to the right of
            decimal point. Only used with numeric `data_type`s, otherwise
            `None`.
    """

    def __init__(
        self,
        name: str,
        data_type: str,
        nullable: bool,
        numeric_precision: int | None = None,
        numeric_scale: int | None = None,
    ) -> None:
        self.name = name
        self.data_type = data_type
        self.nullable = nullable
        self.numeric_precision = numeric_precision
        self.numeric_scale = numeric_scale

    def to_arrow_field(self) -> pa.Field[pa.DataType]:
        """Return a `pyarrow.Field` that closely matches this column."""
        arrow_type: pa.DataType

        match self.data_type:
            case "bigint":
                arrow_type = pa.int64()
            case "int" | "integer":
                arrow_type = pa.int32()
            case "smallint":
                arrow_type = pa.int16()
            case "tinyint":
                # MSSQL's tinyint is unsigned (0 to 255), unlike every other integer type here.
                arrow_type = pa.uint8()
            case "decimal" | "numeric" | "money":
                if not self.numeric_precision or not self.numeric_scale:
                    raise TypeError("expected `numeric_precision` and `numeric_scale` to be `int`, got `NoneType`")

                arrow_type = build_pyarrow_decimal_type(self.numeric_precision, self.numeric_scale)
            case "float" | "real":
                arrow_type = pa.float64()
            case "varchar" | "char" | "text" | "nchar" | "nvarchar" | "ntext":
                arrow_type = pa.string()
            case "date":
                arrow_type = pa.date32()
            case "datetime" | "datetime2" | "smalldatetime" | "datetimeoffset":
                arrow_type = pa.timestamp("us")
            case "time":
                arrow_type = pa.time64("us")
            case "bit" | "boolean" | "bool":
                arrow_type = pa.bool_()
            case "binary" | "varbinary" | "image":
                arrow_type = pa.binary()
            case "json":
                arrow_type = pa.string()
            case _:
                arrow_type = pa.string()

        return pa.field(self.name, arrow_type, nullable=self.nullable)


@frozen
class MSSQLTableSetup:
    """Everything `build_pipeline` learns about a table before it can stream rows."""

    primary_keys: list[str] | None
    projection: TableProjection[MSSQLColumn]
    inner_query: str
    inner_query_args: dict[str, Any]
    chunk_size: int
    partition_settings: PartitionSettings | None
    keyset: MSSQLKeyset


def _is_azure_sql_host(host: str) -> bool:
    name = host.lower().strip().rstrip(".")
    return any(name.endswith(f".{zone}") for zone in _AZURE_SQL_DNS_ZONES)


def _pinned_servers(host: str, port: int, team_id: int | None) -> list[str]:
    """Return the `server` values pymssql may dial, in order, for the `(host, port)` the tunnel layer yielded.

    A hostname is resolved and checked here, and only the approved addresses are dialled. Handing
    FreeTDS the name would resolve it again, and a record with a short TTL can answer public for the
    check and private for the connect. An address (the SSH tunnel's loopback bind) has no lookup to
    race, and an Azure SQL host keeps its name, see `_AZURE_SQL_DNS_ZONES`; the tunnel layer has
    checked both. A host the policy exempts comes back as its name.
    """
    addresses: tuple[str, ...] = (host,)
    if is_resolvable_hostname(host) and not host_lookup_is_skipped() and not _is_azure_sql_host(host):
        resolution = resolve_safe_host(host, team_id)
        if resolution.connect_host is None:
            raise HostNotAllowedError(
                f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {resolution.error or DATABASE_HOST_NOT_ALLOWED_GUIDANCE}"
            )
        addresses = resolution.addresses or (resolution.connect_host,)
    return [_freetds_server(address, port) for address in addresses]


def _freetds_server(host: str, port: int) -> str:
    # FreeTDS reads an IPv6 address only as `[address]:port`, and pymssql appends `port` only to a
    # server without a colon.
    bracketed = bracket_host(unbracket_host(host))
    return f"{bracketed}:{port}" if bracketed.startswith("[") else host


def _connect_first_reachable(servers: list[str], **connect_kwargs: Any) -> pymssql.Connection:
    """Connect to the first of `servers` that answers, as FreeTDS does across the addresses of a name it resolves."""
    for server in servers[:-1]:
        try:
            return pymssql.connect(server=server, **connect_kwargs)
        except pymssql.OperationalError as e:
            message = " ".join(str(arg) for arg in e.args)
            if not any(wording in message for wording in MSSQL_SERVER_UNREACHABLE_ERRORS):
                raise
    return pymssql.connect(server=servers[-1], **connect_kwargs)


class MSSQLImplementation(SQLSourceImplementation[MSSQLSourceConfig, pymssql.Connection, pymssql.Cursor]):  # ty: ignore[invalid-type-arguments]
    """MSSQL driver implementation paired with `MSSQLSource`.

    One class owns everything MSSQL-specific: the SSH tunnel + pymssql
    connection lifecycle, `information_schema` / `sys.*` batch queries
    used during schema listing, per-cursor metadata used during the
    streaming sync (primary keys, column types, row counts,
    partition/chunk sizing), and the dlt pipeline factory
    (`build_pipeline`).
    """

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    @contextmanager
    def connect(
        self,
        config: MSSQLSourceConfig,
        *,
        team_id: int | None = None,
        lock_timeout_ms: int = MSSQL_METADATA_LOCK_TIMEOUT_MS,
    ) -> Iterator[pymssql.Connection]:
        """Open a pymssql connection for the duration of the context.

        Opens the SSH tunnel (if configured) once, then connects with the
        MSSQL-wide conventions: `MSSQL_LOGIN_TIMEOUT_SECONDS` login timeout.

        `lock_timeout_ms` limits how long each statement on this connection waits for a lock.
        The default suits metadata work. The connection that reads the rows passes
        `MSSQL_ROW_READ_LOCK_TIMEOUT_MS`.

        A direct connection dials only the addresses the host check approved, see `_pinned_servers`.
        """
        with self._ssh_tunnel_endpoint(config, team_id) as (host, port):
            with _connect_first_reachable(
                _pinned_servers(host, port, team_id),
                # pymssql requires port to be str
                port=str(port),
                database=config.database,
                user=config.user,
                password=config.password,
                login_timeout=MSSQL_LOGIN_TIMEOUT_SECONDS,
                # None keeps the FreeTDS default, which encrypts only when the server offers it.
                encryption="require" if config.require_encryption else None,
            ) as conn:
                with conn.cursor() as cursor:
                    cursor.execute(f"SET LOCK_TIMEOUT {int(lock_timeout_ms)}")
                yield conn

    @contextmanager
    def _ssh_tunnel_endpoint(self, config: MSSQLSourceConfig, team_id: int | None) -> Iterator[tuple[str, int]]:
        """Yield the `(host, port)` to connect to, going through the SSH tunnel if configured.

        Translates a bare paramiko handshake `EOFError` into `_SSH_HANDSHAKE_EOF_ERROR`. The
        `yield` sits outside the `except` so a failure raised by the connection body can never be
        misattributed to the tunnel handshake.
        """
        with ExitStack() as stack:
            try:
                host, port = stack.enter_context(open_ssh_tunnel(config, team_id))
            except EOFError as e:
                raise Exception(_SSH_HANDSHAKE_EOF_ERROR) from e
            yield host, port

    # ------------------------------------------------------------------
    # Listing — batch queries run once during `get_schemas`
    # ------------------------------------------------------------------

    def get_columns(
        self,
        conn: pymssql.Connection,
        config: MSSQLSourceConfig,
        names: list[str] | None,
    ) -> dict[str, list[tuple[str, str, bool]]]:
        """Discover columns per table.

        With a namespace set, lists that one schema and keys by bare table name (the
        single-schema fast path). With a blank namespace, lists every non-system schema
        and keys by qualified `schema.table` so duplicate table names stay distinct.
        """
        selected_schema = normalize_namespace(config.schema)
        qualify = selected_schema is None

        params: dict[str, Any] = {}
        if selected_schema is not None:
            schema_clause = "table_schema = %(schema)s"
            params["schema"] = selected_schema
        else:
            schema_clause, sys_params = _non_system_schema_clause("table_schema")
            params.update(sys_params)

        # Single-schema names are bare and can be pushed into SQL; multi-schema names arrive
        # qualified (`schema.table`), so they're filtered in Python after discovery.
        names_filter = ""
        if names and not qualify:
            params["names"] = tuple(names)
            names_filter = "AND table_name IN %(names)s"

        with conn.cursor(as_dict=False) as cursor:
            cursor.execute(
                "SELECT table_schema, table_name, column_name, data_type, is_nullable"
                " FROM information_schema.columns"
                f" WHERE {schema_clause} {names_filter}"
                " ORDER BY table_schema ASC, table_name ASC",
                params,
            )

            schema_list: dict[str, list[tuple[str, str, bool]]] = collections.defaultdict(list)

            for row in cursor:
                if not row:
                    continue
                table_schema, table_name, column_name, data_type, is_nullable = cast(
                    "tuple[str, str, str, str, str]", row
                )
                display = f"{table_schema}.{table_name}" if qualify else table_name
                schema_list[display].append((column_name, data_type, is_nullable == "YES"))

        columns_by_table = dict(schema_list)
        if names and qualify:
            return _filter_qualified_tables(columns_by_table, names)
        return columns_by_table

    def get_primary_keys(
        self,
        conn: pymssql.Connection,
        config: MSSQLSourceConfig,
        tables: list[str],
    ) -> dict[str, list[str] | None]:
        """Detect primary keys for all tables in a single query.

        Permission-sensitive — some MSSQL deployments restrict access to
        `sys.indexes` / `sys.tables`. Swallow and log any failure so
        schema discovery keeps working without PKs. With a blank namespace,
        scans every non-system schema and keys by qualified `schema.table`.
        """
        result: dict[str, list[str] | None] = dict.fromkeys(tables)
        if not tables:
            return result

        selected_schema = normalize_namespace(config.schema)
        base_query = """
            SELECT s.name AS schema_name, t.name AS table_name, c.name AS column_name
            FROM sys.indexes i
            JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
            JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
            JOIN sys.tables t ON i.object_id = t.object_id
            JOIN sys.schemas s ON t.schema_id = s.schema_id
            WHERE i.is_primary_key = 1
        """
        # Bound the scan by table name server-side even in multi-schema mode (where two
        # schemas can share a name → false positives the `if display in result` guard drops).
        params: dict[str, Any] = {}
        if selected_schema is not None:
            schema_clause = "s.name = %(schema)s"
            params["schema"] = selected_schema
            params["names"] = tuple(tables)
        else:
            schema_clause, sys_params = _non_system_schema_clause("s.name")
            params.update(sys_params)
            params["names"] = tuple({_unqualified_table(table) for table in tables})
        query = base_query + f" AND {schema_clause} AND t.name IN %(names)s ORDER BY s.name, t.name, ic.key_ordinal"

        pks: dict[str, list[str]] = collections.defaultdict(list)
        try:
            with conn.cursor(as_dict=False) as cursor:
                cursor.execute(query, params)
                rows = cast("list[tuple[str, str, str]]", cursor.fetchall() or [])
            for schema_name, table_name, column_name in rows:
                display = f"{schema_name}.{table_name}" if selected_schema is None else table_name
                if display in result:
                    pks[display].append(column_name)
        except Exception as e:
            structlog.get_logger().warning("Failed to detect primary keys for MSSQL schemas", exc_info=e)
            return result

        for display, pk_cols in pks.items():
            result[display] = pk_cols
        return result

    def get_incremental_filter(self) -> IncrementalFieldFilter:
        return filter_mssql_incremental_fields

    def get_source_metadata(
        self,
        conn: pymssql.Connection,
        config: MSSQLSourceConfig,
        tables: list[str],
    ) -> SourceMetadata:
        """Per-table catalog/schema/table-name overrides for the qualified display names.

        `catalog` is the connected database (display only); `schema` is the source
        namespace; `table` is unqualified. Persisted into `schema_metadata` so per-row
        sync routes to the right namespace without re-querying the catalog.
        """
        selected_schema = normalize_namespace(config.schema)
        catalog_by_table: dict[str, str | None] = {}
        schema_by_table: dict[str, str | None] = {}
        table_name_by_table: dict[str, str | None] = {}
        for display in tables:
            schema: str | None
            if selected_schema is None and "." in display:
                schema, _, table = display.partition(".")
            else:
                schema = selected_schema
                table = display
            catalog_by_table[display] = config.database
            schema_by_table[display] = schema
            table_name_by_table[display] = table
        return SourceMetadata(
            catalog_by_table=catalog_by_table,
            schema_by_table=schema_by_table,
            table_name_by_table=table_name_by_table,
        )

    def get_leading_index_columns(
        self,
        conn: pymssql.Connection,
        config: MSSQLSourceConfig,
        tables: list[str],
    ) -> dict[str, set[str]] | None:
        """Return the leading column of each index per table.

        `sys.index_columns.key_ordinal = 1` identifies the first key column of an
        index. `is_included_column = 0` excludes columns that are only payload of
        a covering index — those don't accelerate `WHERE col >= …` predicates.
        `i.has_filter = 0` excludes filtered indexes for the same reason Postgres
        excludes partial indexes: a filtered index only accelerates queries whose
        predicate the planner can prove implies the index filter, which the
        incremental sync's `WHERE col >= last_max` generally won't satisfy. Crediting
        the leading column would suppress a warning the user genuinely needs.
        `i.is_disabled = 0` excludes disabled indexes (the planner won't use them).
        Heap tables (no clustered index) and tables with no indexes return an empty
        set so the UI warning fires for them.

        Returns None when discovery fails.
        """
        if not tables:
            return {}

        result: dict[str, set[str]] = {table: set() for table in tables}

        selected_schema = normalize_namespace(config.schema)
        base_query = """
            SELECT s.name AS schema_name, t.name AS table_name, c.name AS column_name
            FROM sys.indexes i
            JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
            JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
            JOIN sys.tables t ON i.object_id = t.object_id
            JOIN sys.schemas s ON t.schema_id = s.schema_id
            WHERE ic.key_ordinal = 1
              AND ic.is_included_column = 0
              AND i.has_filter = 0
              AND i.is_disabled = 0
        """
        # Bound the scan by table name server-side even in multi-schema mode; the
        # `if display in result` guard drops any same-name false positives.
        params: dict[str, Any] = {}
        if selected_schema is not None:
            schema_clause = "s.name = %(schema)s"
            params["schema"] = selected_schema
            params["names"] = tuple(tables)
        else:
            schema_clause, sys_params = _non_system_schema_clause("s.name")
            params.update(sys_params)
            params["names"] = tuple({_unqualified_table(table) for table in tables})
        query = base_query + f" AND {schema_clause} AND t.name IN %(names)s"

        try:
            with conn.cursor(as_dict=False) as cursor:
                cursor.execute(query, params)
                rows = cast("list[tuple[str, str, str]]", cursor.fetchall() or [])
                for schema_name, table_name, column_name in rows:
                    display = f"{schema_name}.{table_name}" if selected_schema is None else table_name
                    if display in result:
                        result[display].add(column_name)
        except Exception as e:
            structlog.get_logger().warning("Failed to detect leading index columns for MSSQL schemas", exc_info=e)
            return None

        return result

    # ------------------------------------------------------------------
    # Per-cursor metadata — used during `build_pipeline`
    # ------------------------------------------------------------------

    def get_primary_keys_for_table(self, cursor: pymssql.Cursor, schema: str, table_name: str) -> list[str] | None:
        """Return the primary-key column names for a single table, or None."""
        query = """
            SELECT c.name AS column_name
            FROM sys.indexes i
            JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
            JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
            JOIN sys.tables t ON i.object_id = t.object_id
            JOIN sys.schemas s ON t.schema_id = s.schema_id
            WHERE i.is_primary_key = 1
            AND s.name = %(schema)s
            AND t.name = %(table_name)s
            ORDER BY ic.key_ordinal"""

        cursor.execute(
            query,
            {
                "schema": schema,
                "table_name": table_name,
            },
        )
        rows = cast("list[tuple[str]]", cursor.fetchall())
        if not rows:
            return None

        return [row[0] for row in rows]

    def get_unique_indexes_for_table(
        self, cursor: pymssql.Cursor, schema: str, table_name: str, logger: FilteringBoundLogger
    ) -> list[MSSQLUniqueIndex]:
        """Return the unique indexes a keyset walk could page on.

        A filtered index is unique only for the rows it covers, and the server does not use a
        disabled one. The type is the base type, so a key of an alias type keeps its real order.
        A failure returns no indexes, and the read then takes the single query.
        """
        query = """
            SELECT i.name, i.type, i.is_primary_key, c.name, ty.name, c.is_nullable
            FROM sys.indexes i
            JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
            JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
            JOIN sys.types ty ON c.system_type_id = ty.user_type_id
            JOIN sys.tables t ON i.object_id = t.object_id
            JOIN sys.schemas s ON t.schema_id = s.schema_id
            WHERE i.is_unique = 1
            AND i.has_filter = 0
            AND i.is_disabled = 0
            AND i.is_hypothetical = 0
            AND ic.is_included_column = 0
            AND ic.key_ordinal > 0
            AND s.name = %(schema)s
            AND t.name = %(table_name)s
            ORDER BY i.index_id, ic.key_ordinal"""
        try:
            cursor.execute(query, {"schema": schema, "table_name": table_name})
            rows = cast("list[tuple[str, int, bool, str, str, bool]]", cursor.fetchall() or [])
        except Exception as e:
            logger.debug(f"Could not read the unique indexes: {e}", exc_info=e)
            return []

        columns_by_index: dict[str, list[tuple[str, str, bool]]] = collections.defaultdict(list)
        flags_by_index: dict[str, tuple[bool, bool]] = {}
        for index_name, index_type, is_primary_key, column_name, type_name, is_nullable in rows:
            columns_by_index[index_name].append((column_name, type_name, bool(is_nullable)))
            flags_by_index[index_name] = (index_type == 1, bool(is_primary_key))
        return [
            MSSQLUniqueIndex(
                name=name,
                is_clustered=flags_by_index[name][0],
                is_primary_key=flags_by_index[name][1],
                columns=columns,
            )
            for name, columns in columns_by_index.items()
        ]

    def get_table_metadata(self, cursor: pymssql.Cursor, schema: str, table_name: str) -> Table[MSSQLColumn]:
        """Return rich column metadata for building a PyArrow schema."""
        query = """
            SELECT
                COLUMN_NAME,
                DATA_TYPE,
                CASE IS_NULLABLE WHEN 'YES' THEN 1 ELSE 0 END as IS_NULLABLE,
                NUMERIC_PRECISION,
                NUMERIC_SCALE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = %(schema)s
            AND TABLE_NAME = %(table_name)s
            ORDER BY ORDINAL_POSITION"""

        cursor.execute(
            query,
            {
                "schema": schema,
                "table_name": table_name,
            },
        )

        numeric_data_types = {"numeric", "decimal", "money"}
        columns = []
        for row in cursor:
            name, data_type, nullable, numeric_precision_candidate, numeric_scale_candidate = cast(
                "tuple[str, str, int, int | None, int | None]", row
            )
            if data_type in numeric_data_types:
                numeric_precision = numeric_precision_candidate or DEFAULT_NUMERIC_PRECISION
                numeric_scale = numeric_scale_candidate or DEFAULT_NUMERIC_SCALE
            else:
                numeric_precision = None
                numeric_scale = None

            columns.append(
                MSSQLColumn(
                    name=name,
                    data_type=data_type,
                    nullable=bool(nullable),
                    numeric_precision=numeric_precision,
                    numeric_scale=numeric_scale,
                )
            )

        if not columns:
            raise ValueError(f"{_TABLE_NOT_FOUND_ERROR}: {schema}.{table_name}")

        return Table(
            name=table_name,
            parents=(schema,),
            columns=columns,
        )

    def fetch_table_stats(
        self,
        cursor: pymssql.Cursor,
        schema: str,
        table_name: str,
        logger: FilteringBoundLogger,
    ) -> TableStats | None:
        """Return table size + row count from `sp_spaceused`.

        Uses sp_spaceused which is the official way to get accurate table size and row count.
        Falls back to the older single-arg form for SQL Server versions before 2012.
        Returns `None` on any failure so the base class falls back to safe defaults.
        """
        # `sp_spaceused` receives the qualified name as a *parameter* (not
        # interpolated), but validate it through the quoter anyway so an
        # injection attempt in `schema` / `table_name` is rejected at the
        # boundary rather than leaning on driver parameter binding.
        full_table_name = _IDENTIFIER_QUOTER.quote_qualified(schema, table_name)
        try:
            try:
                cursor.execute(
                    "EXEC sp_spaceused %(full_table_name)s, @updateusage = 'TRUE'", {"full_table_name": full_table_name}
                )
            except Exception as e:
                # A dead connection (DB-Lib 20047) needs a fresh connection, not a retry on the
                # same dead cursor — retrying here raises a confusing secondary InterfaceError
                # ("Not connected to any MS SQL server") instead of the real, transient cause.
                if isinstance(e, pymssql.Error) and _is_transient_connection_error(e):
                    raise
                # If @updateusage parameter fails, try the older version
                cursor.execute("EXEC sp_spaceused %(full_table_name)s", {"full_table_name": full_table_name})

            result = cast(
                "tuple[str, str | None, str | None, str | None, str | None, str | None] | None", cursor.fetchone()
            )
            if result is None:
                logger.debug("fetch_table_stats: sp_spaceused returned no results")
                return None

            # sp_spaceused returns: name, rows, reserved, data, index_size, unused
            _, row_count_text, _, data_size, _, _ = result

            # Views (and other storage-less objects) return NULL for rows/data
            # from sp_spaceused. Treat that as "no stats available" and fall
            # back to safe defaults rather than crashing on int(None).
            if row_count_text is None or data_size is None:
                logger.debug("fetch_table_stats: sp_spaceused returned NULL row count or data size")
                return None

            total_rows = int(row_count_text)

            # Parse size with unit (e.g. "1024.45 MB" -> 1024.45, "MB")
            size_parts = data_size.strip().split(" ")
            if len(size_parts) != 2:
                logger.debug(f"fetch_table_stats: Invalid sp_spaceused result: expected 2 parts, got {len(size_parts)}")
                return None

            size_value = float(size_parts[0])
            unit = size_parts[1].upper()

            multiplier = {
                "KB": 1024,
                "MB": 1024 * 1024,
                "GB": 1024 * 1024 * 1024,
                "TB": 1024 * 1024 * 1024 * 1024,
            }.get(unit)
            if multiplier is None:
                logger.debug(f"fetch_table_stats: Unexpected unit '{unit}' in sp_spaceused result")
                return None

            total_bytes = int(size_value * multiplier)
            return TableStats(table_size_bytes=total_bytes, row_count=total_rows)
        except Exception as e:
            # A transient connection death recovers on the next sync attempt with a fresh
            # connection (see `retry_on_transient_connection_error`); a tempdb-log-full error
            # recovers once the other session's transaction ends; a no-resultset error means
            # `sp_spaceused` can't report on this object at all and will say so again next time;
            # table stats are best-effort, so all three are skipped rather than captured as
            # tracked noise.
            if isinstance(e, pymssql.Error) and (
                _is_transient_connection_error(e) or _is_tempdb_log_full_error(e) or _is_no_resultset_error(e)
            ):
                logger.debug(f"fetch_table_stats: known MSSQL/pymssql quirk, returning None: {e}")
                return None
            logger.debug(f"fetch_table_stats: Error: {e}. Returning None", exc_info=e)
            capture_exception(e)
            return None

    def fetch_average_row_size(
        self,
        cursor: pymssql.Cursor,
        schema: str,
        table_name: str,
        inner_query: str,
        inner_query_args: Any,
        logger: FilteringBoundLogger,
    ) -> int | None:
        """Sample `DATALENGTH(col)` across columns on a `SELECT TOP 100` query.

        Unlike other drivers, MSSQL uses an unconditional `SELECT TOP 100 *`
        rather than the live `inner_query`. MSSQL has no `LIMIT N` keyword,
        and wrapping the incremental query in a sub-select for size sampling
        adds complexity without meaningfully improving the estimate (row sizes
        don't vary much across time windows). `inner_query` and
        `inner_query_args` are accepted for API parity with the base class but
        are intentionally ignored.
        """
        try:
            # `inner_query` / `inner_query_args` accepted for API parity only.
            del inner_query, inner_query_args

            # Get column names from the table
            cursor.execute(
                "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = %(schema)s AND TABLE_NAME = %(table)s ORDER BY ORDINAL_POSITION",
                {"schema": schema, "table": table_name},
            )
            rows = cast("list[tuple[str]]", cursor.fetchall())
            if not rows:
                logger.debug("fetch_average_row_size: No columns found.")
                return None

            columns = [row[0] for row in rows]
            # Column names come from INFORMATION_SCHEMA but must still be
            # validated before SQL interpolation — `DATALENGTH(...)` has no
            # parameterized form.
            datalength_sum = " + ".join(f"DATALENGTH({_IDENTIFIER_QUOTER.quote(col)})" for col in columns)

            sample_query = f"SELECT TOP 100 * FROM {_IDENTIFIER_QUOTER.quote_qualified(schema, table_name)}"
            size_query = f"SELECT AVG({datalength_sum}) as avg_row_size FROM ({sample_query}) as t"

            cursor.execute(size_query)
            row = cast("tuple[int | None] | None", cursor.fetchone())

            if row is None or row[0] is None:
                logger.debug("fetch_average_row_size: No results returned.")
                return None

            row_size_bytes = max(row[0] or 0, 1)
            return int(row_size_bytes)
        except Exception as e:
            # This `SELECT TOP 100 *` is a best-effort sample over the same table/columns as the
            # real streaming query, same as `get_rows_to_sync` above: a genuine problem (missing
            # column, permissions) resurfaces there and is classified through the normal
            # retryable/non-retryable path. Capturing it here too would only flood error tracking
            # with a handled duplicate.
            logger.debug(f"fetch_average_row_size: Error: {e}.", exc_info=e)
            return None

    def get_rows_to_sync(
        self,
        cursor: pymssql.Cursor,
        inner_query: str,
        inner_query_args: Any,
        logger: FilteringBoundLogger,
    ) -> int:
        """Count the rows the given `inner_query` will produce. Returns 0 on error.

        Runs before any rows are streamed, so a 1205 deadlock victim here is exactly as
        safe to rerun as the main read query — wrap it in the same `retry_on_deadlock`
        rather than falling straight through to the base class's catch-all, which would
        give up on the first lock conflict instead of recovering an accurate count.
        """
        try:
            query = f"SELECT COUNT(*) FROM ({inner_query}) as t"

            def _run() -> Any:
                cursor.execute(query, inner_query_args)
                return cursor.fetchone()

            row = retry_on_deadlock(_run, logger=logger)

            if row is None:
                logger.debug("get_rows_to_sync: No results returned. Using 0 as rows to sync")
                return 0

            rows_to_sync_int = int(row[0] or 0)
            logger.debug(f"get_rows_to_sync: rows_to_sync_int={rows_to_sync_int}")
            return rows_to_sync_int
        except Exception as e:
            # This COUNT(*) is a best-effort estimate for progress reporting and partition
            # sizing. It shares its FROM/WHERE with the real streaming query, so any genuine
            # problem (missing column, bad incremental field, permissions) resurfaces there
            # and is classified through the normal retryable/non-retryable path. Capturing it
            # here too would only flood error tracking with handled duplicates, so log at
            # debug and fall back to 0.
            logger.debug(f"get_rows_to_sync: Error: {e}. Using 0 as rows to sync", exc_info=e)
            return 0

    # ------------------------------------------------------------------
    # Pipeline build — the dlt `SourceResponse` for a single table
    # ------------------------------------------------------------------

    def build_pipeline(
        self,
        config: MSSQLSourceConfig,
        inputs: SourceInputs,
        resumable_source_manager: ResumableSourceManager[MSSQLResumeState] | None = None,
    ) -> SourceResponse:
        # Resolve the per-row namespace + table from `schema_metadata` (multi-schema) or the
        # config namespace (legacy single-schema). `response_name` keeps the legacy Delta path.
        # No fallback namespace: every real source either has a config schema or carries
        # per-row metadata, so a missing schema means a genuinely broken row — fail loudly
        # rather than guess a namespace and sync the wrong table.
        location = resolve_source_location(inputs, config_namespace=config.schema)
        schema = location.schema
        table_name = location.table_name
        if not table_name:
            raise ValueError("Table name is missing")
        if not schema:
            raise ValueError("Schema is missing")

        logger = inputs.logger
        should_use_incremental_field = inputs.should_use_incremental_field
        incremental_field = inputs.incremental_field
        incremental_field_type = inputs.incremental_field_type
        db_incremental_field_last_value = inputs.db_incremental_field_last_value
        enabled_columns = inputs.enabled_columns
        row_filters = inputs.row_filters
        manager = resumable_source_manager

        def _resolve_projection(
            full_table: Table[MSSQLColumn], primary_keys: list[str] | None
        ) -> TableProjection[MSSQLColumn]:
            return resolve_table_projection(
                full_table,
                enabled_columns=enabled_columns,
                primary_keys=primary_keys,
                incremental_field=incremental_field,
            )

        def _read_table_setup() -> MSSQLTableSetup:
            with self.connect(config, team_id=inputs.team_id) as connection:
                with connection.cursor() as cursor:
                    primary_keys = self.get_primary_keys_for_table(cursor, schema, table_name)
                    full_table = self.get_table_metadata(cursor, schema, table_name)

                    # Resolve PKs before projection so SELECT and Arrow schema agree.
                    if primary_keys is None and "id" in full_table:
                        primary_keys = ["id"]

                    projection = _resolve_projection(full_table, primary_keys)
                    logger.debug(f"Source schema: {projection.table.to_arrow_schema()}")

                    inner_query, inner_query_args = _build_query(
                        schema,
                        table_name,
                        should_use_incremental_field,
                        incremental_field,
                        incremental_field_type,
                        db_incremental_field_last_value,
                        enabled_columns=projection.enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                    )

                    if manager is None or should_use_incremental_field:
                        unique_indexes: list[MSSQLUniqueIndex] = []
                    else:
                        unique_indexes = self.get_unique_indexes_for_table(cursor, schema, table_name, logger)

                    return MSSQLTableSetup(
                        primary_keys=primary_keys,
                        projection=projection,
                        keyset=resolve_mssql_keyset(
                            unique_indexes=unique_indexes,
                            readable_columns={column.name for column in projection.table.columns},
                            should_use_incremental_field=should_use_incremental_field,
                        ),
                        inner_query=inner_query,
                        inner_query_args=inner_query_args,
                        chunk_size=self.get_chunk_size(
                            cursor, schema, table_name, inner_query, inner_query_args, logger
                        ),
                        partition_settings=(
                            self.get_partition_settings(cursor, schema, table_name, logger)
                            if should_use_incremental_field
                            else None
                        ),
                    )

        setup = run_metadata_with_deadline(
            _read_table_setup,
            action="read the table's columns and keys",
            timeout_seconds=MSSQL_TABLE_SETUP_DEADLINE_SECONDS,
        )
        primary_keys = setup.primary_keys
        setup_projection = setup.projection

        def _count_rows() -> int:
            with self.connect(config, team_id=inputs.team_id) as connection:
                with connection.cursor() as cursor:
                    return self.get_rows_to_sync(cursor, setup.inner_query, setup.inner_query_args, logger)

        # The count is only a progress estimate, and on a large table without a useful index it can
        # run for longer than the read itself. It has its own connection and deadline, so a slow
        # count costs the estimate and not the import.
        try:
            rows_to_sync = run_with_deadline(
                _count_rows, timeout_seconds=MSSQL_ROW_COUNT_DEADLINE_SECONDS, thread_name="mssql-row-count"
            )
        except DeadlineExceededError:
            logger.debug("get_rows_to_sync: the count did not finish in time. Using 0 as rows to sync")
            rows_to_sync = 0
        except Exception as e:
            # A fault on this connection is not a fault of the import. If it is a real one, the
            # connection that reads the rows hits it too, and it is classified there.
            logger.debug(f"get_rows_to_sync: could not open the count connection: {e}. Using 0 as rows to sync")
            rows_to_sync = 0

        def _refreshed_projection(connection: pymssql.Connection) -> TableProjection[MSSQLColumn]:
            """Re-read the catalog on the streaming connection, right before the read query.

            A probe that fails keeps the setup projection, which is where this read would have
            started anyway. See `resolve_table_projection` for why the read resolves again.
            """
            try:
                with connection.cursor() as cursor:
                    fresh_table = self.get_table_metadata(cursor, schema, table_name)
            except Exception as e:
                logger.debug(f"Could not re-read the catalog before streaming: {e}", exc_info=e)
                return setup_projection
            return _resolve_projection(fresh_table, primary_keys)

        def _execute(cursor: pymssql.Cursor, query: str, args: dict[str, Any]) -> list[str]:
            logger.debug(f"MS SQL query: {query} with args: {args}")
            retry_on_deadlock(lambda: cursor.execute(query, args), logger=logger)
            return [column[0] for column in cursor.description or []]

        keyset = setup.keyset
        if manager is not None and keyset.reason is not None and not should_use_incremental_field:
            logger.info(f"MSSQL keyset resume unavailable: reason={keyset.reason}")
        if manager is not None and keyset.columns is not None and manager.can_resume():
            state = manager.load_state()
            if state is None or not state.last_key or state.key_columns != keyset.columns:
                logger.info("MSSQL keyset checkpoint does not match the selected key; restarting the read")
                manager.clear_state()

        # A resumed incremental read repeats the rows at its checkpoint value. Only a merge on a
        # primary key drops them, so an append sync and a table without a key restart from the
        # stored watermark as before.
        resumes_incremental = (
            manager is not None
            and should_use_incremental_field
            and incremental_field is not None
            and inputs.sync_type == ExternalDataSchemaSyncType.INCREMENTAL
            and bool(primary_keys)
        )

        def get_rows() -> Iterator[Any]:
            binary_reporter = BinaryColumnReporter(logger)
            last_value = db_incremental_field_last_value
            resumed = False
            if manager is not None and resumes_incremental and manager.can_resume():
                resume_value = _incremental_resume_value(manager.load_state(), incremental_field_type)
                if resume_value is not None:
                    logger.debug(f"MSSQL incremental resume: {incremental_field} >= {resume_value}")
                    last_value, resumed = resume_value, True

            with self.connect(
                config, team_id=inputs.team_id, lock_timeout_ms=MSSQL_ROW_READ_LOCK_TIMEOUT_MS
            ) as streaming_connection:
                projection = _refreshed_projection(streaming_connection)
                arrow_schema = projection.table.to_arrow_schema()
                with streaming_connection.cursor() as cursor:
                    query, args = _build_query(
                        schema,
                        table_name,
                        should_use_incremental_field,
                        incremental_field,
                        incremental_field_type,
                        last_value,
                        enabled_columns=projection.enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                        include_last_value=resumed,
                    )
                    if incremental_field:
                        query = f"{query} ORDER BY {_IDENTIFIER_QUOTER.quote(incremental_field)} ASC"

                    column_names = _execute(cursor, query, args)

                    # The read can still return fewer columns than the catalog listed, so restrict
                    # the schema to what came back instead of failing the Arrow build.
                    read_schema = restrict_schema_to_columns(arrow_schema, column_names)
                    incremental_index = (
                        column_names.index(incremental_field) if resumes_incremental and incremental_field else None
                    )

                    for rows in fetch_row_batches(cursor.fetchmany, max_rows=setup.chunk_size):
                        table = table_from_iterator(
                            (dict(zip(column_names, row)) for row in rows),
                            read_schema,
                            primary_keys=primary_keys,
                            binary_reporter=binary_reporter,
                        )
                        # The rows arrive in ascending order, so the last row holds the highest value.
                        # See `get_rows_by_keyset` for why the stage comes directly before the yield.
                        if manager is not None and incremental_index is not None:
                            reached = rows[-1][incremental_index]
                            if reached is not None:
                                manager.save_state(MSSQLResumeState(incremental_value=reached))
                        yield table

            # Only a finished read gets here. A read that stops early keeps its checkpoint.
            if manager is not None and resumes_incremental:
                manager.clear_state()

        def get_rows_by_keyset(
            manager: ResumableSourceManager[MSSQLResumeState], key_columns: list[str]
        ) -> Iterator[Any]:
            binary_reporter = BinaryColumnReporter(logger)
            last_key = _keyset_resume_key(manager.load_state() if manager.can_resume() else None, key_columns)
            if last_key is not None:
                logger.debug(f"MSSQL keyset resume: {key_columns} > {last_key}")

            with self.connect(
                config, team_id=inputs.team_id, lock_timeout_ms=MSSQL_ROW_READ_LOCK_TIMEOUT_MS
            ) as connection:
                # Each page is its own transaction, so the walk holds no transaction open on the
                # source between pages.
                connection.autocommit(True)
                projection = _refreshed_projection(connection)
                arrow_schema = projection.table.to_arrow_schema()
                page_rows = setup.chunk_size
                while True:
                    query, args = _build_keyset_query(
                        schema,
                        table_name,
                        keyset,
                        last_key,
                        page_rows,
                        enabled_columns=projection.enabled_columns,
                        primary_keys=primary_keys,
                        row_filters=row_filters,
                    )
                    rows_in_page = 0
                    with connection.cursor() as cursor:
                        column_names = _execute(cursor, query, args)
                        key_indexes = [column_names.index(column) for column in key_columns]
                        read_schema = restrict_schema_to_columns(arrow_schema, column_names)

                        fetch = _TrackedFetch(cursor)
                        for rows in fetch_row_batches(fetch, max_rows=page_rows):
                            rows_in_page += len(rows)
                            # A hand-off after the only batch of a table has nothing left to read.
                            # With a checkpoint, the next attempt would read no rows, and the
                            # loader does not finalize a run that sends it no batch. With no
                            # checkpoint, the next attempt is a new read that replaces the table.
                            is_only_batch = last_key is None and fetch.exhausted and rows_in_page < page_rows
                            batch_key = checked_keyset_key(
                                tuple(_keyset_key_value(rows[-1][index]) for index in key_indexes), key_columns
                            )
                            table = table_from_iterator(
                                (dict(zip(column_names, row)) for row in rows),
                                read_schema,
                                primary_keys=primary_keys,
                                binary_reporter=binary_reporter,
                            )
                            # The rows arrive in key order, so each batch ends at a key the walk can
                            # continue from. The pipeline commits the staged key only after it writes
                            # the batch below. A stage after the yield would leave the committed key
                            # one batch behind, and a full refresh appends, so a resumed read would
                            # write that batch twice. Nothing that can fail sits between the two.
                            last_key = batch_key
                            if not is_only_batch:
                                manager.save_state(MSSQLResumeState(key_columns=key_columns, last_key=list(batch_key)))
                            yield table

                    if rows_in_page < page_rows:
                        break

            # Only a finished walk gets here. A walk that stops early keeps its checkpoint.
            manager.clear_state()

        items: Callable[[], Iterator[Any]] = get_rows
        takes_keyset_path = manager is not None and keyset.columns is not None
        if manager is not None and keyset.columns is not None:
            items = functools.partial(get_rows_by_keyset, manager, keyset.columns)

        return SourceResponse(
            name=location.response_name,
            items=functools.partial(read_rows_with_deadline, items),
            primary_keys=primary_keys,
            partition_count=setup.partition_settings.partition_count if setup.partition_settings else None,
            partition_size=setup.partition_settings.partition_size if setup.partition_settings else None,
            rows_to_sync=rows_to_sync,
            # `supports_resume` defaults to True. A read on the single query has no position to
            # hand to another worker, so it must say so.
            supports_resume=takes_keyset_path or resumes_incremental,
            # The single query has `ORDER BY <incremental field>`. The keyset walk orders by its key.
            sort_mode=("asc" if not takes_keyset_path and should_use_incremental_field and incremental_field else None),
        )
