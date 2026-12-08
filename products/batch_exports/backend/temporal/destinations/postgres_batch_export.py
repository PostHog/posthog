import io
import re
import csv
import json
import random
import typing
import asyncio
import datetime as dt
import tempfile
import ipaddress
import contextlib
import dataclasses
import collections.abc

from django.conf import settings

import psycopg
import pyarrow as pa
from psycopg import sql
from psycopg.errors import SerializationFailure
from structlog.contextvars import bind_contextvars
from temporalio import activity, exceptions, workflow
from temporalio.common import RetryPolicy

from posthog.integrations import IntegrationManager, IntegrationNotFound
from posthog.models.integration import MISSING_CERT_PATH, TLS, Authority, Credentials, PostgreSQLIntegration
from posthog.psycopg_helpers import (
    UserServerAsyncCursor,
    find_refused_result,
    is_resolvable_hostname,
    resolve_psycopg_hostaddr_with_timeout,
)
from posthog.security.url_validation import (
    INVALID_HOST_MESSAGE,
    UNREACHABLE_HOST_MESSAGE,
    ResolvedIPs,
    ShapeError,
    validate_external_host,
)
from posthog.temporal.common.base import PostHogWorkflow
from posthog.temporal.common.heartbeat import Heartbeater
from posthog.temporal.common.logger import get_logger, get_write_only_logger

from products.batch_exports.backend.facade.enums import IncrementalMode
from products.batch_exports.backend.service import (
    AnyBatchExportModel,
    BatchExportEventsModel,
    BatchExportField,
    BatchExportInsertInputs,
    PostgresBatchExportInputs,
    migrate_batch_export_model,
)
from products.batch_exports.backend.temporal.batch_exports import (
    StartBatchExportRunInputs,
    default_fields,
    get_data_interval,
    is_over_billing_limit_error,
    start_batch_export_run,
)
from products.batch_exports.backend.temporal.destinations.utils import get_query_timeout
from products.batch_exports.backend.temporal.errors import ColumnTypeMappingError
from products.batch_exports.backend.temporal.pipeline.consumer import Consumer, run_consumer_from_stage
from products.batch_exports.backend.temporal.pipeline.entrypoint import execute_batch_export_using_internal_stage
from products.batch_exports.backend.temporal.pipeline.producer import Producer
from products.batch_exports.backend.temporal.pipeline.transformer import CSVStreamTransformer
from products.batch_exports.backend.temporal.pipeline.types import BatchExportResult
from products.batch_exports.backend.temporal.queue import RecordBatchQueue, wait_for_schema_or_producer
from products.batch_exports.backend.temporal.utils import (
    JsonType,
    handle_column_type_mapping_errors,
    handle_non_retryable_errors,
    make_retryable_with_exponential_backoff,
)

PostgreSQLField = tuple[str, typing.LiteralString]
Fields = collections.abc.Iterable[PostgreSQLField]

_TransactionResult = typing.TypeVar("_TransactionResult")

# Compiled regex patterns for PostgreSQL data cleaning
NULL_UNICODE_PATTERN = re.compile(rb"(?<!\\)\\u0000")
UNPAIRED_SURROGATE_PATTERN = re.compile(
    rb"(\\u[dD][89A-Fa-f][0-9A-Fa-f]{2}\\u[dD][c-fC-F][0-9A-Fa-f]{2})|(\\u[dD][89A-Fa-f][0-9A-Fa-f]{2})"
)
UNPAIRED_SURROGATE_PATTERN_2 = re.compile(
    rb"(\\u[dD][89A-Fa-f][0-9A-Fa-f]{2}\\u[dD][c-fC-F][0-9A-Fa-f]{2})|(\\u[dD][c-fC-F][0-9A-Fa-f]{2})"
)

LOGGER = get_write_only_logger(__name__)
EXTERNAL_LOGGER = get_logger("EXTERNAL")

NON_RETRYABLE_ERROR_TYPES = (
    "UnsupportedColumnTypeError",
    "BinaryResultRefusedError",
    # Raised on errors that are related to database operation.
    # For example: unexpected disconnect, database or other object not found.
    "OperationalError",
    # The schema name provided is invalid (usually because it doesn't exist).
    "InvalidSchemaName",
    # Missing permissions to, e.g., insert into table.
    "InsufficientPrivilege",
    # Issue with exported data compared to schema, retrying won't help.
    "NotNullViolation",
    # A user added a unique constraint on their table, but batch exports (particularly events)
    # can cause duplicates.
    "UniqueViolation",
    # Something changed in the target table's schema that we were not expecting.
    "UndefinedColumn",
    # Only if raised by the copy method, would indicate missing USAGE permissions on the schema.
    # Otherwise we should create the table and not see this.
    "UndefinedTable",
    # A VARCHAR column is too small.
    "StringDataRightTruncation",
    # Raised by PostgreSQL client. Self explanatory.
    "DiskFull",
    # Raised by our PostgreSQL client when failing to connect after several attempts.
    "PostgreSQLConnectionError",
    # The integration backing this export was deleted. Retrying can never recover it,
    # so fail fast and let the user reconnect the destination.
    "PostgreSQLIntegrationNotFoundError",
    # Raised when merging without a primary key.
    "MissingPrimaryKeyError",
    # Raised when the database doesn't support a particular feature we use.
    # Generally, we have seen this when the database is read-only.
    "FeatureNotSupported",
    # A check constraint has been violated.
    # We do not create any ourselves, so this generally is a user-managed check, so we
    # should not retry.
    "CheckViolation",
    # We do not create foreign keys, so this is a user managed check we have failed.
    "ForeignKeyViolation",
    # Data (usually event properties) contains garbage that we cannot clean.
    "UntranslatableCharacter",
    "InvalidTextRepresentation",
    # Can be raised when merging tables with an incompatible schema (eg if the destination table has been
    # created manually)
    "DatatypeMismatch",
    # Exceeded limits for indexes that we do not maintain.
    "ProgramLimitExceeded",
    # Raised when the destination table schema is incompatible with the schema of the data we are trying to export.
    "PostgreSQLIncompatibleSchemaError",
    # Raised when a transaction fails to complete after a certain number of retries.
    "PostgreSQLTransactionError",
    # Raised when a query takes too long.
    "TimeoutError",
    # Raised when a PostgreSQL stored procedure or function fails.
    # We don't (at the moment) create or run any ourselves, so it must be something set up by the user.
    "SqlRoutineException",
    # The inputs are missing required connection details (e.g. credentials or host).
    # This usually means the backing integration is misconfigured or absent, so retrying won't help.
    "PostgreSQLMissingRequiredInputsError",
    # The final merge waited on locks or hit the destination's statement timeout after several attempts.
    "PostgreSQLMergeTimeoutError",
)

MERGE_LOCK_TIMEOUT_SECONDS = 5 * 60
MERGE_MAX_ATTEMPTS = 3


class PostgreSQLConnectionError(Exception):
    pass


class MissingPrimaryKeyError(Exception):
    def __init__(self, table: sql.Identifier, primary_key: sql.Composed):
        super().__init__(f"An operation could not be completed as '{table}' is missing a primary key on {primary_key}")


class PostgreSQLIncompatibleSchemaError(Exception):
    """Raised when the destination table schema is incompatible with the schema of the data we are trying to export."""

    def __init__(self, err_msg: str):
        super().__init__(f"The data being exported is incompatible with the schema of the destination table: {err_msg}")


class PostgreSQLTransactionError(Exception):
    """Raised when a transaction fails to complete after a certain number of retries."""

    def __init__(self, max_attempts: int, err_msg: str):
        super().__init__(f"A transaction failed to complete after {max_attempts} attempts: {err_msg}")


class PostgreSQLMergeTimeoutError(Exception):
    """Raised when the final merge waits on locks or exceeds the statement timeout after several attempts."""


class PostgreSQLMissingRequiredInputsError(Exception):
    """Raised when the export is missing required connection inputs (credentials or host/port).

    This usually means the backing integration is misconfigured or absent, so retrying won't recover it.
    """

    def __init__(self, err_msg: str):
        super().__init__(f"The export is missing required connection inputs: {err_msg}")


class _PostgreSQLClientInputsProtocol(typing.Protocol):
    def credentials(self) -> Credentials: ...

    def authority(self) -> Authority: ...

    def tls(self) -> TLS: ...


@dataclasses.dataclass(frozen=False, kw_only=True)
class PostgresInsertInputs(BatchExportInsertInputs):
    """Inputs for Postgres."""

    data_interval_end: str
    database: str
    table_name: str
    schema: str = "public"
    host: str | None = None
    port: int | None = None
    user: str | None = None
    password: str | None = dataclasses.field(default=None, repr=False)
    has_self_signed_cert: bool | None = None
    integration_id: int | None = None

    def credentials(self) -> Credentials:
        user = self.user
        password = self.password

        if user is None or password is None:
            raise ValueError("Missing required inputs")

        return Credentials(user, password)

    def authority(self) -> Authority:
        host = self.host
        port = self.port

        if host is None or port is None:
            raise ValueError("Missing required inputs")

        return Authority(host, port)

    def tls(self) -> TLS:
        return TLS(
            ssl_mode="prefer" if settings.TEST else "require",
        )


def _table_identifier(schema: str, table_name: str) -> sql.Identifier:
    return sql.Identifier(schema, table_name) if schema else sql.Identifier(table_name)


def _join_field_names(fields: Fields) -> sql.Composed:
    return sql.SQL(",").join(sql.Identifier(field[0]) for field in fields)


def _is_statement_timeout(err: Exception) -> bool:
    return isinstance(err, psycopg.errors.QueryCanceled) and "statement timeout" in (err.diag.message_primary or "")


async def run_in_retryable_transaction(
    connection: psycopg.AsyncConnection,
    fn: collections.abc.Callable[[], collections.abc.Awaitable[_TransactionResult]],
    max_attempts: int = 3,
) -> _TransactionResult:
    """Run a callable inside a transaction with retry logic for serialization failures.

    Inspiration: https://github.com/cockroachdb/example-app-python-psycopg3/blob/main/example.py#L70-L105

    Args:
        connection: The PostgreSQL connection to use
        fn: An async callable to execute within the transaction
        max_attempts: Maximum number of retry attempts
    Returns:
        The return value of fn
    """
    for attempt in range(1, max_attempts + 1):
        try:
            async with connection.transaction():
                return await fn()

        except SerializationFailure as e:
            if attempt == max_attempts:
                raise PostgreSQLTransactionError(max_attempts, str(e)) from e

            LOGGER.debug("SerializationFailure caught in transaction (attempt %d/%d): %s", attempt, max_attempts, e)
            sleep_seconds = (2**attempt) * 0.1 * (random.random() + 0.5)
            LOGGER.debug("Sleeping %s seconds", sleep_seconds)
            await asyncio.sleep(sleep_seconds)

    # Only reachable when the loop never ran, which means no attempt was allowed.
    raise ValueError(f"max_attempts must be at least 1, got {max_attempts}")


class PostgreSQLClient:
    """PostgreSQL connection client used in batch exports."""

    def __init__(
        self,
        user: str,
        password: str,
        host: str,
        port: int,
        database: str,
        ssl_mode: typing.Literal["prefer", "require", "verify-ca", "verify-full"],
        ssl_root_cert: str | typing.Literal["system"] = MISSING_CERT_PATH,
        connection_timeout: int = 30,
    ):
        self.user = user
        self.password = password
        self.database = database
        self.host = host
        self.port = port
        self.ssl_mode = ssl_mode
        self.ssl_root_cert = ssl_root_cert
        self.connection_timeout = connection_timeout

        self.logger = LOGGER.bind(host=host, port=port, database=database, user=user)
        self.external_logger = EXTERNAL_LOGGER.bind(host=host, port=port, database=database, user=user)
        self._connection: None | psycopg.AsyncConnection = None

    @classmethod
    def from_inputs(cls, inputs: _PostgreSQLClientInputsProtocol, /, database: str) -> typing.Self:
        """Initialize from any implementation of `_PostgreSQLClientInputsProtocol`.

        This could be either inputs directly passed to the workflow or an `Integration` model.

        Additionally, the database that we are meant to connect to needs to be specified.
        """
        creds = inputs.credentials()
        authority = inputs.authority()
        tls = inputs.tls()

        return cls(
            user=creds.user,
            password=creds.password,
            database=database,
            host=authority.host,
            port=authority.port,
            ssl_mode=tls.ssl_mode,
            ssl_root_cert=tls.ssl_root_cert,
        )

    @property
    def connection(self) -> psycopg.AsyncConnection:
        """Raise if a `psycopg.AsyncConnection` hasn't been established, else return it."""
        if self._connection is None:
            raise PostgreSQLConnectionError("Not connected, open a connection by calling connect")
        return self._connection

    @contextlib.asynccontextmanager
    async def connect(
        self,
        *,
        is_error_retryable: typing.Callable[[Exception], bool] | None = None,
    ) -> typing.AsyncIterator[typing.Self]:
        """Context manager for a PostgreSQL connection, backed by `psycopg`.

        Connection parameters are set when initializing a client.

        `is_error_retryable` lets a caller stop the connect retries early on an error it knows
        fails the same way every time. The `PostgreSQLConnectionError` raised then keeps that
        error as its `__cause__`. Without it, every `OperationalError` is retried.
        """
        max_attempts = 5

        async def connect_to_checked_host(**kwargs: typing.Any) -> psycopg.AsyncConnection:
            host_kwargs = await asyncio.to_thread(self._checked_host_kwargs)
            return await psycopg.AsyncConnection.connect(**{**kwargs, **host_kwargs})

        connect: typing.Callable[..., typing.Awaitable[psycopg.AsyncConnection]] = (
            make_retryable_with_exponential_backoff(
                connect_to_checked_host,
                max_attempts=max_attempts,
                retryable_exceptions=(psycopg.OperationalError, psycopg.errors.ConnectionTimeout),
                is_exception_retryable=is_error_retryable or (lambda _: True),
            )
        )

        try:
            async with self._ensure_ssl_root_cert_file() as ssl_root_cert:
                connection: psycopg.AsyncConnection = await connect(
                    user=self.user,
                    password=self.password,
                    dbname=self.database,
                    port=self.port,
                    sslmode=self.ssl_mode,
                    sslrootcert=ssl_root_cert,
                    connect_timeout=self.connection_timeout,
                    cursor_factory=UserServerAsyncCursor,
                )
        except psycopg.errors.ConnectionTimeout as err:
            raise PostgreSQLConnectionError(
                f"Timed-out while trying to connect for {max_attempts} attempts. Is the "
                f"server running at '{self.host}', port '{self.port}' and accepting "
                "TCP/IP connections?"
            ) from err
        except psycopg.OperationalError as err:
            raise PostgreSQLConnectionError(
                f"Failed to connect after {max_attempts} attempts due to an unrecoverable error. "
                "Please review connection configuration. "
                f"Error message: {str(err)}"
            ) from err

        async with connection as connection:
            self._connection = connection
            yield self

    def _checked_host_kwargs(self) -> dict[str, str]:
        """Return the libpq `host`/`hostaddr` that dial only addresses that pass the SSRF check.

        The API checks the host when a destination is saved, but the hostname is what gets stored,
        and libpq resolves it again on every connect. A record with a short TTL can answer public
        for the save and private for the connect, and no egress proxy sees a raw Postgres socket,
        so the check has to run on the addresses this connect dials. `host` repeats the hostname
        once per address because libpq pairs the two lists by position, and TLS checks the server
        certificate against `host`.
        """
        resolved_ips: ResolvedIPs | None = None
        host_kwargs = {"host": self.host}
        if is_resolvable_hostname(self.host):
            addresses = resolve_psycopg_hostaddr_with_timeout(
                self.host,
                self.port,
                self.connection_timeout,
                fail_on_resolution_error=True,
                raise_on_temporary_failure=True,
            )
            if not addresses:
                raise psycopg.OperationalError("Could not resolve database host name")
            resolved_ips = {ipaddress.ip_address(address) for address in addresses}
            host_kwargs = {"host": ",".join([self.host] * len(addresses)), "hostaddr": ",".join(addresses)}

        try:
            validate_external_host(self.host, resolved_ips=resolved_ips)
        except ShapeError as err:
            raise PostgreSQLConnectionError(INVALID_HOST_MESSAGE) from err
        except ValueError as err:
            self.logger.warning(
                "Refused to connect to a host that failed the SSRF check",
                reason=str(err),
                hostaddr=host_kwargs.get("hostaddr"),
            )
            raise PostgreSQLConnectionError(UNREACHABLE_HOST_MESSAGE) from err

        return host_kwargs

    @contextlib.asynccontextmanager
    async def _ensure_ssl_root_cert_file(self):
        if self.ssl_root_cert in ("system", MISSING_CERT_PATH):
            yield self.ssl_root_cert
            return

        with tempfile.NamedTemporaryFile(mode="w+", suffix=".crt", delete_on_close=False) as fp:
            await asyncio.to_thread(fp.write, self.ssl_root_cert)
            fp.close()

            yield fp.name

    async def acreate_table(
        self,
        schema: str | None,
        table_name: str,
        fields: Fields,
        exists_ok: bool = True,
        primary_key: collections.abc.Sequence[str] | None = None,
        log_statements: bool = False,
    ) -> None:
        """Create a table in PostgreSQL.

        Args:
            schema: Name of the schema where the table is to be created.
            table_name: Name of the table to create.
            fields: An iterable of PostgreSQL fields for the table.
            exists_ok: Whether to ignore if the table already exists.
            primary_key: Optionally set a primary key on these fields, needed for merges.
            log_statements: If `True`, log the statements executed (useful for debugging)
        """
        if schema:
            table_identifier = sql.Identifier(schema, table_name)
        else:
            table_identifier = sql.Identifier(table_name)

        if exists_ok is True:
            base_query = "CREATE TABLE IF NOT EXISTS {table} ({fields}{pkey})"
        else:
            base_query = "CREATE TABLE {table} ({fields}{pkey})"

        if primary_key is not None:
            primary_key_clause = sql.SQL(", PRIMARY KEY ({fields})").format(
                fields=sql.SQL(",").join(sql.Identifier(field) for field in primary_key)
            )

        async with self.connection.transaction():
            async with self.connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ WRITE")

                query = sql.SQL(base_query).format(
                    pkey=primary_key_clause if primary_key else sql.SQL(""),
                    table=table_identifier,
                    fields=sql.SQL(",").join(
                        sql.SQL("{field} {type}").format(
                            field=sql.Identifier(field),
                            type=sql.SQL(field_type),
                        )
                        for field, field_type in fields
                    ),
                )

                if log_statements:
                    LOGGER.info("Executing create table statement: %s", query.as_string(cursor))

                await cursor.execute(query)

    async def adelete_table(self, schema: str | None, table_name: str, not_found_ok: bool = True) -> None:
        """Delete a table in PostgreSQL.

        Args:
            schema: Name of the schema where the table to delete is located.
            table_name: Name of the table to delete.
            not_found_ok: Whether to ignore if the table doesn't exist.
        """
        if schema:
            table_identifier = sql.Identifier(schema, table_name)
        else:
            table_identifier = sql.Identifier(table_name)

        if not_found_ok is True:
            base_query = "DROP TABLE IF EXISTS {table}"
        else:
            base_query = "DROP TABLE {table}"

        async with self.connection.transaction():
            async with self.connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ WRITE")

                await cursor.execute(sql.SQL(base_query).format(table=table_identifier))

    async def aget_table_columns(self, schema: str | None, table_name: str) -> list[str]:
        """Get the column names for a table in PostgreSQL.

        Args:
            schema: Name of the schema where the table is located.
            table_name: Name of the table to get columns for.

        Returns:
            A list of column names in the table.
        """
        if schema:
            table_identifier = sql.Identifier(schema, table_name)
        else:
            table_identifier = sql.Identifier(table_name)

        async with self.connection.transaction():
            async with self.connection.cursor() as cursor:
                await cursor.execute(sql.SQL("SELECT * FROM {} WHERE 1=0").format(table_identifier))
                columns = [column.name for column in cursor.description or []]
                return columns

    @contextlib.asynccontextmanager
    async def managed_table(
        self,
        schema: str,
        table_name: str,
        fields: Fields,
        primary_key: collections.abc.Sequence[str] | None = None,
        exists_ok: bool = True,
        not_found_ok: bool = True,
        delete: bool = True,
        create: bool = True,
        log_statements: bool = False,
    ) -> collections.abc.AsyncGenerator[str]:
        """Manage a table in PostgreSQL by ensure it exists while in context.

        Managing a table implies two operations: creation of a table, which happens upon entering the
        context manager, and deletion of the table, which happens upon exiting.

        Args:
            schema: Schema where the managed table is.
            table_name: A name for the managed table.
            fields: An iterable of PostgreSQL fields for the table when it has to be created.
            primary_key: Optionally set a primary key on these fields on creation.
            exists_ok: Whether to ignore if the table already exists on creation.
            not_found_ok: Whether to ignore if the table doesn't exist.
            delete: If `False`, do not delete the table on exiting context manager.
            create: If `False`, do not attempt to create the table.
            log_statements: If `True`, log the statements executed (useful for debugging)
        """
        if create is True:
            await self.acreate_table(
                schema, table_name, fields, exists_ok, primary_key=primary_key, log_statements=log_statements
            )

        refused = False
        try:
            yield table_name
        except Exception as e:
            refused = find_refused_result(e) is not None
            raise
        finally:
            if delete is True:
                try:
                    await self.adelete_table(schema, table_name, not_found_ok)
                except psycopg.Error:
                    # A cleanup error would replace the refusal, which is the error that stops the retries.
                    if not refused:
                        raise
                    self.logger.warning("Failed to delete table after a refused result", exc_info=True)

    @staticmethod
    def _build_merge_query(
        final_table: sql.Identifier,
        stage_table: sql.Identifier,
        merge_key: collections.abc.Sequence[str],
        update_key: collections.abc.Sequence[str],
        update_when_matched: Fields,
    ) -> sql.Composed:
        merge_key_names = sql.SQL(",").join(sql.Identifier(field) for field in merge_key)
        update_condition = sql.SQL(" OR ").join(
            sql.SQL("EXCLUDED.{stage_field} > final.{final_field}").format(
                final_field=sql.Identifier(field),
                stage_field=sql.Identifier(field),
            )
            for field in update_key
        )
        update_filter = sql.SQL("WHERE ({})").format(update_condition) if update_key else sql.SQL("")
        update_clause = sql.SQL(",").join(
            sql.SQL("{final_field} = EXCLUDED.{stage_field}").format(
                final_field=sql.Identifier(field[0]),
                stage_field=sql.Identifier(field[0]),
            )
            for field in update_when_matched
        )

        return sql.SQL(
            """\
        INSERT INTO {final_table} AS final ({field_names})
        SELECT {field_names} FROM {stage_table}
        ORDER BY {order_by}
        ON CONFLICT ({conflict_fields}) DO UPDATE SET
            {update_clause}
        {update_filter}
        """
        ).format(
            final_table=final_table,
            order_by=merge_key_names,
            conflict_fields=merge_key_names,
            stage_table=stage_table,
            update_filter=update_filter,
            update_clause=update_clause,
            field_names=_join_field_names(update_when_matched),
        )

    async def _amerge_once(
        self,
        merge_query: sql.Composed,
        schema: str,
        lock_timeout: float | int,
    ) -> None:
        """Run one merge attempt in its own transaction."""
        async with self.connection.transaction():
            async with self.connection.cursor() as cursor:
                if schema:
                    await cursor.execute(sql.SQL("SET search_path TO {schema}").format(schema=sql.Identifier(schema)))
                await cursor.execute("SET TRANSACTION READ WRITE")

                # The nested transaction() is a savepoint. If the server rejects the SET, only the savepoint rolls
                # back and the merge transaction stays usable. The merge then runs as before, without a lock limit.
                try:
                    async with self.connection.transaction():
                        await cursor.execute(
                            sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(f"{int(lock_timeout * 1000)}ms"))
                        )
                except psycopg.Error as e:
                    # The fallback is for a server that rejects the SET, not for one that sends a refused result.
                    if (refused := find_refused_result(e)) is not None:
                        raise refused
                    self.logger.warning("Failed to set lock_timeout for merge", exc_info=True)

                await cursor.execute(merge_query)

    async def amerge_mutable_tables(
        self,
        final_table_name: str,
        stage_table_name: str,
        schema: str,
        merge_key: collections.abc.Sequence[str],
        update_key: collections.abc.Sequence[str],
        update_when_matched: Fields,
        timeout: float | int | None = None,
        lock_timeout: float | int = MERGE_LOCK_TIMEOUT_SECONDS,
        max_attempts: int = MERGE_MAX_ATTEMPTS,
    ) -> None:
        """Merge two identical person model tables in PostgreSQL.

        Merging utilizes PostgreSQL's `INSERT INTO ... ON CONFLICT` statement. PostgreSQL version
        15 and later supports a `MERGE` command, but to ensure support for older versions of PostgreSQL
        we do not use it. There are differences in the way concurrency is managed in `MERGE` but those
        are less relevant concerns for us than compatibility.
        """
        final_table = _table_identifier(schema, final_table_name)
        stage_table = _table_identifier(schema, stage_table_name)
        merge_query = self._build_merge_query(
            final_table=final_table,
            stage_table=stage_table,
            merge_key=merge_key,
            update_key=update_key,
            update_when_matched=update_when_matched,
        )
        merge_with_retries = make_retryable_with_exponential_backoff(
            self._amerge_once,
            max_attempts=max_attempts,
            retryable_exceptions=(psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled),
            is_exception_retryable=lambda err: (
                isinstance(err, psycopg.errors.LockNotAvailable) or _is_statement_timeout(err)
            ),
        )

        try:
            async with asyncio.timeout(timeout):
                await merge_with_retries(merge_query, schema, lock_timeout)
        except psycopg.errors.InvalidColumnReference:
            raise MissingPrimaryKeyError(final_table, sql.SQL(",").join(sql.Identifier(field) for field in merge_key))
        except TimeoutError as e:
            self.external_logger.exception(
                "Final merge into '%s.%s' is taking too long to complete and will be rolled-back. Perhaps the database is under too much load?",
                schema,
                final_table_name,
            )
            raise TimeoutError(
                f"Timed-out final merge into '{schema}.{final_table_name}' after {timeout} seconds"
            ) from e
        except psycopg.errors.LockNotAvailable as err:
            raise PostgreSQLMergeTimeoutError(
                f"Final merge into '{schema}.{final_table_name}' waited more than {lock_timeout} seconds for a lock "
                f"held by another session, after {max_attempts} attempts. "
                "A long-running or idle transaction on the destination database can hold these locks. "
                "To find the blocking session, query 'pg_stat_activity' together with 'pg_blocking_pids()'."
            ) from err
        except psycopg.errors.QueryCanceled as err:
            if not _is_statement_timeout(err):
                raise
            raise PostgreSQLMergeTimeoutError(
                f"The 'statement_timeout' of the destination database canceled the final merge into "
                f"'{schema}.{final_table_name}' after {max_attempts} attempts. "
                "The merge can be slow, or it can wait for a lock held by another session. "
                "Increase 'statement_timeout' for this user, or query 'pg_stat_activity' together with "
                "'pg_blocking_pids()' to find a blocking session."
            ) from err

    async def copy_tsv_to_postgres(
        self,
        tsv_file,
        schema: str,
        table_name: str,
        schema_columns: list[str],
    ) -> None:
        """Execute a COPY FROM query with given connection to copy contents of tsv_file.

        Arguments:
            tsv_file: A file-like object to interpret as TSV to copy its contents.
            schema: The schema where the table we are COPYing into exists.
            table_name: The name of the table we are COPYing into.
            schema_columns: The column names of the table we are COPYing into.
        """
        tsv_file.seek(0)

        async def _copy_tsv_in_transaction():
            async with self.connection.cursor() as cursor:
                if schema:
                    await cursor.execute(sql.SQL("SET search_path TO {schema}").format(schema=sql.Identifier(schema)))

                await cursor.execute("SET TRANSACTION READ WRITE")

                async with cursor.copy(
                    # TODO: Switch to binary encoding as CSV has a million edge cases.
                    sql.SQL("COPY {table_name} ({fields}) FROM STDIN WITH (FORMAT CSV, DELIMITER '\t')").format(
                        table_name=sql.Identifier(table_name),
                        fields=sql.SQL(",").join(sql.Identifier(column) for column in schema_columns),
                    )
                ) as copy:
                    while data := await asyncio.to_thread(tsv_file.read):
                        data = remove_invalid_json(data)
                        await copy.write(data)

        await run_in_retryable_transaction(self.connection, _copy_tsv_in_transaction)


def remove_invalid_json(data: bytes) -> bytes:
    """Remove invalid JSON from a byte string."""
    # \u0000 cannot be present in PostgreSQL's jsonb type, and will cause an error.
    # See: https://www.postgresql.org/docs/17/datatype-json.html
    # We use a regex to avoid replacing escaped \u0000 (for example, \\u0000, which we have seen in
    # some actual data)
    data = NULL_UNICODE_PATTERN.sub(b"", data)
    # Remove unpaired unicode surrogates
    data = UNPAIRED_SURROGATE_PATTERN.sub(rb"\1", data)
    data = UNPAIRED_SURROGATE_PATTERN_2.sub(rb"\1", data)
    return data


def postgres_default_fields() -> list[BatchExportField]:
    batch_export_fields = default_fields()
    batch_export_fields.append(
        {
            "expression": "ip",
            "alias": "ip",
        }
    )
    # Fields kept or removed for backwards compatibility with legacy apps schema.
    batch_export_fields.append({"expression": "toJSONString(toJSONString(elements_chain))", "alias": "elements"})
    batch_export_fields.append({"expression": "Null::Nullable(String)", "alias": "site_url"})
    batch_export_fields.pop(batch_export_fields.index({"expression": "created_at", "alias": "created_at"}))
    # Team ID is (for historical reasons) an INTEGER (4 bytes) in PostgreSQL, but in ClickHouse is stored as Int64.
    # We can't encode it as an Int64, as this includes 4 extra bytes, and PostgreSQL will reject the data with a
    # 'incorrect binary data format' error on the column, so we cast it to Int32.
    team_id_field = batch_export_fields.pop(
        batch_export_fields.index(BatchExportField(expression="team_id", alias="team_id"))
    )
    team_id_field["expression"] = "toInt32(team_id)"
    batch_export_fields.append(team_id_field)
    return batch_export_fields


def get_postgres_fields_from_record_schema(
    record_schema: pa.Schema, known_json_columns: list[str]
) -> list[PostgreSQLField]:
    """Generate a list of supported PostgreSQL fields from PyArrow schema.

    This function is used to map custom schemas to PostgreSQL-supported types. Some loss of precision is
    expected.
    """
    pg_schema: list[PostgreSQLField] = []

    for name in record_schema.names:
        pa_field = record_schema.field(name)

        if pa.types.is_string(pa_field.type) or isinstance(pa_field.type, JsonType):
            if pa_field.name in known_json_columns:
                pg_type = "JSONB"
            else:
                pg_type = "TEXT"

        elif isinstance(pa_field.type, pa.UuidType):
            pg_type = "UUID"

        elif pa.types.is_signed_integer(pa_field.type) or pa.types.is_unsigned_integer(pa_field.type):
            if pa.types.is_uint64(pa_field.type) or pa.types.is_int64(pa_field.type):
                pg_type = "BIGINT"
            else:
                pg_type = "INTEGER"

        elif pa.types.is_floating(pa_field.type):
            if pa.types.is_float64(pa_field.type):
                pg_type = "DOUBLE PRECISION"
            else:
                pg_type = "REAL"

        elif pa.types.is_boolean(pa_field.type):
            pg_type = "BOOLEAN"

        elif pa.types.is_timestamp(pa_field.type):
            if pa_field.type.tz is not None:
                pg_type = "TIMESTAMPTZ"
            else:
                pg_type = "TIMESTAMP"

        elif pa.types.is_list(pa_field.type) and pa.types.is_string(pa_field.type.value_type):
            pg_type = "TEXT[]"

        else:
            raise ColumnTypeMappingError("PostgreSQL", name, pa_field.type)

        pg_schema.append((name, pg_type))

    return pg_schema


class PostgreSQLConsumer(Consumer):
    """Consumer for PostgreSQL batch exports using internal stage."""

    def __init__(
        self,
        client: PostgreSQLClient,
        schema: str,
        table_name: str,
        schema_columns: list[str],
        model: str = "events",
    ):
        super().__init__(model=model)

        self.client = client
        self.schema = schema
        self.table_name = table_name
        self.schema_columns = schema_columns

        self.logger = self.logger.bind(schema=schema, table=table_name)

        self.current_file_index = 0
        self.current_buffer = io.BytesIO()

    async def consume_chunk(self, data: bytes):
        """Buffer data chunks in memory."""
        self.current_buffer.write(data)
        await asyncio.sleep(0)

    async def finalize_file(self):
        """Upload the current buffer and start a new file."""
        await self._upload_current_buffer()
        self._start_new_file()

    def _start_new_file(self):
        """Start a new file (reset state for file splitting)."""
        self.current_file_index += 1

    async def finalize(self):
        """Finalize by uploading any remaining data."""
        await self._upload_current_buffer()

    async def _upload_current_buffer(self):
        """Upload the current buffer to PostgreSQL using COPY."""
        buffer_size = self.current_buffer.tell()
        if buffer_size == 0:
            return

        self.logger.debug(
            "Starting COPY to PostgreSQL",
            current_file_index=self.current_file_index,
            buffer_size=buffer_size,
        )

        self.current_buffer.seek(0)

        await self.client.copy_tsv_to_postgres(
            self.current_buffer,
            self.schema,
            self.table_name,
            self.schema_columns,
        )

        self.current_buffer = io.BytesIO()


def _get_table_fields(
    model: AnyBatchExportModel,
    record_batch_schema: pa.Schema,
) -> Fields:
    """Extract table field definitions from model and schema."""
    if model.name == "events":
        table_fields: Fields = [
            ("uuid", "VARCHAR(200)"),
            ("event", "VARCHAR(200)"),
            ("properties", "JSONB"),
            ("elements", "JSONB"),
            ("set", "JSONB"),
            ("set_once", "JSONB"),
            ("distinct_id", "VARCHAR(200)"),
            ("team_id", "INTEGER"),
            ("ip", "VARCHAR(200)"),
            ("site_url", "VARCHAR(200)"),
            ("timestamp", "TIMESTAMP WITH TIME ZONE"),
            ("person_properties", "JSONB"),
            ("person_id", "VARCHAR(200)"),
        ]
        # A retry can consume files staged before a new default column was added.
        return [field for field in table_fields if field[0] in record_batch_schema.names]
    else:
        with handle_column_type_mapping_errors(model):
            return get_postgres_fields_from_record_schema(
                record_batch_schema,
                known_json_columns=["properties", "set", "set_once", "person_properties"],
            )


class PostgreSQLIntegrationNotFoundError(Exception):
    """Error raised when the PostgreSQL integration is not found."""

    pass


async def _get_postgresql_integration(
    inputs: PostgresInsertInputs,
) -> PostgreSQLIntegration | None:
    """Get the PostgreSQL integration."""
    if inputs.integration_id is None:
        return None

    try:
        integration = await IntegrationManager.postgresql.credentials.aget(inputs.team_id, inputs.integration_id)
    except IntegrationNotFound:
        raise PostgreSQLIntegrationNotFoundError(f"PostgreSQL integration with id '{inputs.integration_id}' not found")
    return PostgreSQLIntegration(integration)


@activity.defn
@handle_non_retryable_errors(NON_RETRYABLE_ERROR_TYPES)
async def insert_into_postgres_activity_from_stage(inputs: PostgresInsertInputs) -> BatchExportResult:
    """Activity streams data from internal S3 stage to Postgres."""
    bind_contextvars(
        team_id=inputs.team_id,
        destination="PostgreSQL",
        data_interval_start=inputs.data_interval_start,
        data_interval_end=inputs.data_interval_end,
        batch_export_id=inputs.batch_export_id,
        integration_id=inputs.integration_id,
    )
    external_logger = EXTERNAL_LOGGER.bind()

    external_logger.info(
        "Batch exporting range %s - %s to PostgreSQL (using internal stage): %s.%s.%s",
        inputs.data_interval_start or "START",
        inputs.data_interval_end or "END",
        inputs.database,
        inputs.schema,
        inputs.table_name,
    )

    async with Heartbeater(), contextlib.AsyncExitStack() as cleanup:
        model = migrate_batch_export_model(inputs.batch_export_model)

        queue = RecordBatchQueue(max_size_bytes=settings.BATCH_EXPORT_POSTGRES_RECORD_BATCH_QUEUE_MAX_SIZE_BYTES)
        producer = Producer()
        assert inputs.batch_export_id is not None
        producer_task = await producer.start(
            queue=queue,
            batch_export_id=inputs.batch_export_id,
            data_interval_start=inputs.data_interval_start,
            data_interval_end=inputs.data_interval_end,
            max_record_batch_size_bytes=1024 * 1024 * 10,  # 10MB
            stage_folder=inputs.stage_folder,
        )
        cleanup.push_async_callback(producer.stop)

        record_batch_schema = await wait_for_schema_or_producer(queue, producer_task)
        if record_batch_schema is None:
            external_logger.info(
                "Batch export will finish early as there is no data matching specified filters in range %s - %s",
                inputs.data_interval_start or "START",
                inputs.data_interval_end or "END",
            )
            return BatchExportResult(records_completed=0, bytes_exported=0)

        record_batch_schema = pa.schema(
            [field.with_nullable(True) for field in record_batch_schema if field.name != "_inserted_at"]
        )

        table_fields = _get_table_fields(model, record_batch_schema)
        requires_merge = model.incremental_mode == IncrementalMode.MERGE
        primary_key = model.primary_key if requires_merge else None

        data_interval_end_str = dt.datetime.fromisoformat(inputs.data_interval_end).strftime("%Y-%m-%d_%H-%M-%S")

        attempt = activity.info().attempt
        # NOTE: PostgreSQL has a 63 byte limit on identifiers.
        # With a 6 digit `team_id`, this leaves 30 bytes for a table name input.
        # TODO: That should be enough, but we should add a proper check and alert on larger inputs.
        stage_table_name = (
            f"stage_{inputs.table_name}_{data_interval_end_str}_{inputs.team_id}_{attempt}"
            if requires_merge
            else inputs.table_name
        )[:63]

        client_inputs = await _get_postgresql_integration(inputs) or inputs
        try:
            pg_client = PostgreSQLClient.from_inputs(client_inputs, database=inputs.database)
        except ValueError as err:
            # Missing credentials/host usually means a misconfigured or absent integration, which retrying
            # can't recover. Surface it as a non-retryable error so the export fails fast instead of breaching SLA.
            raise PostgreSQLMissingRequiredInputsError(str(err)) from err

        async with pg_client.connect() as pg_client:
            table_exists = False
            try:
                columns = await pg_client.aget_table_columns(inputs.schema, inputs.table_name)
                table_exists = True
                table_fields = [field for field in table_fields if field[0] in columns]
                if not table_fields:
                    raise PostgreSQLIncompatibleSchemaError(
                        f"No matching columns found in the destination table '{inputs.schema}.{inputs.table_name}'"
                    )
            except psycopg.errors.InsufficientPrivilege:
                if isinstance(model, BatchExportEventsModel):
                    # Without introspection, do not require this column on older destination tables.
                    table_fields = [field for field in table_fields if field[0] != "person_id"]
                    external_logger.warning(
                        "Skipping person_id because the destination columns could not be inspected. "
                        "Grant SELECT permissions on the destination table to export person_id when the column exists."
                    )
                external_logger.warning(
                    "Insufficient privileges to get table columns for table '%s.%s'; "
                    "will assume all remaining columns are present. If this results in an error, please grant SELECT "
                    "permissions on this table or ensure the destination table is using the latest schema "
                    "as described in the docs: https://posthog.com/docs/cdp/batch-exports/postgres",
                    inputs.schema,
                    inputs.table_name,
                )
            except psycopg.errors.UndefinedTable:
                pass

            schema_columns = [field[0] for field in table_fields]

            async with (
                pg_client.managed_table(
                    inputs.schema,
                    inputs.table_name,
                    table_fields,
                    create=not table_exists,
                    delete=False,
                    primary_key=primary_key,
                    log_statements=True,
                ) as pg_table,
                pg_client.managed_table(
                    inputs.schema,
                    stage_table_name,
                    table_fields,
                    create=requires_merge,
                    delete=requires_merge,
                    primary_key=primary_key,
                ) as pg_stage_table,
            ):
                consumer = PostgreSQLConsumer(
                    client=pg_client,
                    schema=inputs.schema,
                    table_name=pg_stage_table if requires_merge else pg_table,
                    schema_columns=schema_columns,
                    model=model.name,
                )

                transformer = CSVStreamTransformer(
                    field_names=schema_columns,
                    delimiter="\t",
                    quote_char='"',
                    escape_char=None,
                    line_terminator="\n",
                    quoting=csv.QUOTE_STRINGS,
                    single_null_as_blank_line=True,
                    include_inserted_at=False,
                    max_file_size_bytes=settings.BATCH_EXPORT_POSTGRES_UPLOAD_CHUNK_SIZE_BYTES,
                )

                upload_refused = False
                try:
                    result = await run_consumer_from_stage(
                        queue=queue,
                        consumer=consumer,
                        producer_task=producer_task,
                        transformer=transformer,
                        json_columns=(),
                        records_total=inputs.records_total,
                    )
                except psycopg.errors.UndefinedTable:
                    # Table was not found in the search path despite guaranteed to exist
                    # at this point likely points to missing USAGE permissions on the schema.
                    external_logger.exception(
                        "The table '%s.%s' could not be found, even after we explicitly created it."
                        " This likely points to missing privileges on the schema (particularly 'USAGE')."
                        " Review the required privileges as described in the docs (https://posthog.com/docs/cdp/batch-exports/postgres) and retry.",
                        inputs.schema,
                        inputs.table_name,
                    )
                    raise
                except Exception as e:
                    refused = find_refused_result(e)
                    if refused is None:
                        raise
                    # The merge goes to the same server, and an error from it would replace the refusal.
                    upload_refused = True
                    raise refused

                finally:
                    if requires_merge and not upload_refused:
                        merge_query_timeout = get_query_timeout(
                            dt.datetime.fromisoformat(inputs.data_interval_start)
                            if inputs.data_interval_start
                            else None,
                            dt.datetime.fromisoformat(inputs.data_interval_end),
                        )

                        await pg_client.amerge_mutable_tables(
                            final_table_name=pg_table,
                            stage_table_name=pg_stage_table,
                            schema=inputs.schema,
                            update_when_matched=table_fields,
                            merge_key=model.primary_key,
                            update_key=model.version_key,
                            timeout=merge_query_timeout,
                        )

                return result


@workflow.defn(name="postgres-export", failure_exception_types=[workflow.NondeterminismError])
class PostgresBatchExportWorkflow(PostHogWorkflow):
    """A Temporal Workflow to export ClickHouse data into Postgres.

    This Workflow is intended to be executed both manually and by a Temporal
    Schedule. When ran by a schedule, `data_interval_end` should be set to
    `None` so that we will fetch the end of the interval from the Temporal
    search attribute `TemporalScheduledStartTime`.
    """

    @staticmethod
    def parse_inputs(inputs: list[str]) -> PostgresBatchExportInputs:
        """Parse inputs from the management command CLI."""
        loaded = json.loads(inputs[0])
        return PostgresBatchExportInputs(**loaded)

    @workflow.run
    async def run(self, inputs: PostgresBatchExportInputs):
        """Workflow implementation to export data to Postgres."""
        is_backfill = inputs.get_is_backfill()
        is_earliest_backfill = inputs.get_is_earliest_backfill()
        data_interval = get_data_interval(inputs.interval, inputs.data_interval_end, inputs.timezone)
        should_backfill_from_beginning = is_backfill and is_earliest_backfill

        start_batch_export_run_inputs = StartBatchExportRunInputs(
            team_id=inputs.team_id,
            batch_export_id=inputs.batch_export_id,
            data_interval_start=data_interval.start.isoformat() if not should_backfill_from_beginning else None,
            data_interval_end=data_interval.end.isoformat(),
            exclude_events=inputs.exclude_events,
            include_events=inputs.include_events,
            backfill_id=inputs.backfill_details.backfill_id if inputs.backfill_details else None,
        )
        try:
            run_id = await workflow.execute_activity(
                start_batch_export_run,
                start_batch_export_run_inputs,
                start_to_close_timeout=dt.timedelta(minutes=5),
                retry_policy=RetryPolicy(
                    initial_interval=dt.timedelta(seconds=10),
                    maximum_interval=dt.timedelta(seconds=60),
                    maximum_attempts=0,
                    non_retryable_error_types=["NotNullViolation", "IntegrityError", "OverBillingLimitError"],
                ),
            )
        except exceptions.ActivityError as e:
            if is_over_billing_limit_error(e):
                return
            raise

        insert_inputs = PostgresInsertInputs(
            team_id=inputs.team_id,
            user=inputs.user,
            password=inputs.password,
            host=inputs.host,
            port=inputs.port,
            database=inputs.database,
            schema=inputs.schema,
            table_name=inputs.table_name,
            has_self_signed_cert=inputs.has_self_signed_cert,
            data_interval_start=data_interval.start.isoformat() if not should_backfill_from_beginning else None,
            data_interval_end=data_interval.end.isoformat(),
            exclude_events=inputs.exclude_events,
            include_events=inputs.include_events,
            run_id=run_id,
            backfill_details=inputs.backfill_details,
            is_backfill=is_backfill,
            batch_export_model=inputs.batch_export_model,
            use_new_events_schema=inputs.use_new_events_schema,
            batch_export_id=inputs.batch_export_id,
            destination_default_fields=postgres_default_fields(),
            integration_id=inputs.integration_id,
        )

        await execute_batch_export_using_internal_stage(
            insert_into_postgres_activity_from_stage,
            insert_inputs,
            interval=inputs.interval,
        )
