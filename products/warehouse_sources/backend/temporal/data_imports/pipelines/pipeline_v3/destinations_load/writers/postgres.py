"""Delivering a run's batches to a Postgres database.

The connection, DDL, introspection and bulk load all come from batch exports'
`PostgreSQLClient`, which is the same client its Postgres destination runs on. This writer adds
only what a warehouse sync needs and a batch export does not:

- A full refresh writes into a per-run staging table and swaps it into place on the final
  batch, so the destination table holds the previous run's data right up to the moment the
  new one is complete. A run that dies half way leaves the live table untouched. A batch
  export commits per interval and has no run that spans many batches.
- An incremental run merges each batch into the destination table on the schema's primary
  keys. `amerge_mutable_tables` updates only where a column increases, which suits person
  tables and not a source table with no monotonic column. (Redshift's `amerge_tables` puts no
  such condition on a merge, so the Redshift writer does use it.)
- Column types come from `sql_types`, not `get_postgres_fields_from_record_schema`. That
  mapper raises on any type outside the event and person shapes, and a source table may hold
  dates, decimals, binaries or structs.
- Schema evolution is additive. Batch exports filter incoming data down to the columns the
  destination already has, which silently drops new fields, and a synced table is supposed to
  mirror its source.

Every write is idempotent per batch index, because the consumer re-claims any batch whose
outcome it could not confirm.
"""

from __future__ import annotations

import io
import re
import csv
import json
import socket
import asyncio
import ipaddress
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from typing import Any, ClassVar

import psycopg
import pyarrow as pa
from psycopg import sql

from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.models.integration import PostgreSQLIntegration
from posthog.psycopg_helpers import has_ipv6_route, is_resolvable_hostname, is_temporary_resolution_failure

from products.batch_exports.backend.facade.destinations.postgres import (
    Fields,
    PostgreSQLClient,
    PostgreSQLConnectionError,
    PostgreSQLIntegrationNotFoundError,
    run_in_retryable_transaction,
)
from products.batch_exports.backend.facade.pipeline import CSVStreamTransformer
from products.warehouse_sources.backend.temporal.data_imports.destinations.contracts import (
    BatchWriteOutcome,
    DestinationBatchContext,
    DestinationRunContext,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.errors import (
    MISSING_INTEGRATION_DETAIL,
    DestinationConfigurationError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.merge_dedup import (
    dedupe_merge_source,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.run_markers import (
    BATCH_INDEX_COLUMN,
    is_owned_by,
    is_published_by,
    owned_marker,
    published_marker,
    run_scope,
    stamp_batch_index,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.sql_types import (
    is_nested_type,
    postgres_type_for,
)

# The ownership and publish markers are stored as Postgres comments because those follow the
# table's OID, surviving the rename in `finalize_run`.


class UnrelatedTableExistsError(RuntimeError):
    """A sync would have replaced or mutated a table this writer never created."""


HOST_RESOLUTION_TIMEOUT_SECONDS = 10

IPV6_ONLY_HOST_DETAIL = (
    "The host has only IPv6 addresses, and PostHog connects to destinations over IPv4. "
    "Use a host name or address that has an IPv4 address, then run the sync again."
)
HOST_NOT_FOUND_DETAIL = "The host name does not exist. Check the host on the destination, then run the sync again."
NETWORK_UNREACHABLE_DETAIL = (
    "PostHog cannot reach the host's network. Check that the host is reachable from the internet over IPv4, "
    "then run the sync again."
)
AUTHENTICATION_FAILED_DETAIL = (
    "The database refused the user name or password. Update the credentials on the destination, "
    "then run the sync again."
)
ACCESS_RULE_DETAIL = (
    "The database does not allow connections from PostHog. Allow PostHog's IP addresses in the database's "
    "access rules, then run the sync again."
)
UNKNOWN_DATABASE_DETAIL = (
    "The database does not exist on this server. Check the database name on the destination, then run the sync again."
)
CONNECT_TIMEOUT_DETAIL = (
    "The database did not answer on the host and port given. Check the host and port on the destination, "
    "and allow PostHog's IP addresses through your firewall."
)
CONNECTION_CLOSED_DETAIL = (
    "The database closed the connection before PostHog could connect. Check that the server is up, "
    "and allow PostHog's IP addresses through your firewall."
)
PERMISSIONS_DETAIL = (
    "The Postgres user lacks permissions. Grant it USAGE and CREATE on the schema, and SELECT, "
    "INSERT, UPDATE and DELETE on its tables, then run the sync again."
)

# Connection failures carry no SQLSTATE: libpq reports them as text only, so these match the
# text. Each one fails the same way on every attempt. A server that sends its messages in another
# language matches none of them, which falls back to the retries, the safe side.
_CONNECT_CONFIGURATION_ERRORS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Network is unreachable"), NETWORK_UNREACHABLE_DETAIL),
    (re.compile(r"password authentication failed for user"), AUTHENTICATION_FAILED_DETAIL),
    (re.compile(r'role ".*" does not exist'), AUTHENTICATION_FAILED_DETAIL),
    (re.compile(r"no pg_hba\.conf entry for host"), ACCESS_RULE_DETAIL),
    (re.compile(r'database ".*" does not exist'), UNKNOWN_DATABASE_DETAIL),
)

# psycopg tries each address of a host in turn and, when all fail, puts the last attempt's error
# first and then this line before the list of every attempt. Only the last attempt decides: an
# IPv6 address that is unreachable before an IPv4 one that timed out is still a timeout.
_MULTIPLE_ATTEMPTS_LINE = "Multiple connection attempts failed"


def connect_configuration_error_detail(err: BaseException) -> str | None:
    """What the customer must fix when `err` stops every connection attempt, or None to retry."""
    if isinstance(err, psycopg.errors.ConnectionTimeout):
        return None
    if isinstance(err, psycopg.errors.InvalidPassword | psycopg.errors.InvalidAuthorizationSpecification):
        return AUTHENTICATION_FAILED_DETAIL
    if isinstance(err, psycopg.errors.InvalidCatalogName):
        return UNKNOWN_DATABASE_DETAIL
    if not isinstance(err, psycopg.OperationalError):
        return None

    last_attempt = str(err).split(_MULTIPLE_ATTEMPTS_LINE, 1)[0]
    for pattern, detail in _CONNECT_CONFIGURATION_ERRORS:
        if pattern.search(last_attempt):
            return detail
    return None


def connect_retry_detail(err: BaseException) -> str | None:
    """What to show the customer, in place of the client's own message, when retries of a
    transient connect failure run out, or None to keep that message."""
    if isinstance(err, psycopg.errors.ConnectionTimeout):
        return CONNECT_TIMEOUT_DETAIL
    if isinstance(err, psycopg.OperationalError):
        last_attempt = str(err).split(_MULTIPLE_ATTEMPTS_LINE, 1)[0]
        if "server closed the connection unexpectedly" in last_attempt:
            return CONNECTION_CLOSED_DETAIL
    return None


def _is_connect_error_retryable(err: Exception) -> bool:
    return connect_configuration_error_detail(err) is None


def _is_ipv6(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.strip("[]")).version == 6
    except ValueError:
        return False


async def _resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP),
        timeout=HOST_RESOLUTION_TIMEOUT_SECONDS,
    )
    return [str(info[4][0]) for info in infos]


async def host_configuration_error_detail(host: str, port: int) -> str | None:
    """What the customer must fix when `host` cannot work from here, or None to go on and connect.

    A lookup that fails on our side (a timeout, an unreachable resolver) returns None, and
    the connect retries handle it. Only an answer about the name itself is the customer's.
    """
    if not host or host.startswith("/"):
        return None

    if is_resolvable_hostname(host):
        try:
            addresses = await _resolve(host, port)
        except TimeoutError:
            return None
        except socket.gaierror as err:
            return None if is_temporary_resolution_failure(err) else HOST_NOT_FOUND_DETAIL
        if not addresses:
            return HOST_NOT_FOUND_DETAIL
    else:
        addresses = [host]

    if all(_is_ipv6(address) for address in addresses) and not has_ipv6_route():
        return IPV6_ONLY_HOST_DETAIL
    return None


# Postgres truncates identifiers past this, dropping the end — which is where our suffixes go.
# A long `table_name` would therefore collapse its staging table, merge stage and index back
# onto the base name. Truncate the base ourselves so the suffix always survives.
_MAX_PG_IDENTIFIER_BYTES = 63


def _scoped_identifier(base: str, suffix: str) -> str:
    """Append `suffix` to `base`, truncating `base` first so `suffix` always survives
    Postgres's own 63-byte identifier truncation."""
    trimmed = base.encode()[: _MAX_PG_IDENTIFIER_BYTES - len(suffix)].decode(errors="ignore")
    return f"{trimmed}{suffix}"


def staging_table_name(ctx: DestinationRunContext) -> str:
    # Run-scoped, so two runs of the same table never share a staging table.
    return _scoped_identifier(ctx.table_name, f"__ph_stage_{run_scope(ctx.run_uuid)}")


def merge_stage_name(target: str, ctx: DestinationRunContext) -> str:
    # `target` is the live table on an incremental run, so it can already be at the identifier
    # limit. Reserve room for the suffix or the stage name truncates onto the live table, and
    # dropping the stage would drop it.
    return _scoped_identifier(target, f"__ph_merge_{run_scope(ctx.run_uuid, 8)}")


def _to_json_text(value: Any, *, from_map: bool) -> str | None:
    if value is None:
        return None
    if from_map:
        # A map column reads back as key/value pairs rather than as a mapping.
        value = dict(value)
    # Dates, decimals and binaries can sit inside a struct, and none of them are JSON types.
    return json.dumps(value, default=str)


def json_encode_nested_columns(batch: pa.RecordBatch) -> pa.RecordBatch:
    """Replace every nested column with its JSON text.

    `sql_types` maps a list, struct or map onto JSONB, but the CSV transformer renders a list
    as a Postgres array literal and a dict as a Python repr, and JSONB accepts neither.
    """
    for index, field in enumerate(batch.schema):
        if not is_nested_type(field.type):
            continue

        encoded = [
            _to_json_text(value, from_map=pa.types.is_map(field.type)) for value in batch.column(index).to_pylist()
        ]
        batch = batch.set_column(index, pa.field(field.name, pa.string()), pa.array(encoded, type=pa.string()))

    return batch


class PostgresDestinationWriter:
    """Writes a run's batches into a Postgres table."""

    holds_sync_lock: ClassVar[bool] = False
    runs_post_load: ClassVar[bool] = False

    # The kind of integration a destination of this type is backed by. Loading any other kind
    # would hand this writer's client the credentials of a different service.
    integration_kind: ClassVar[str] = PostgreSQLIntegration.integration_kind

    def __init__(self, ctx: DestinationRunContext) -> None:
        self._ctx = ctx
        self._schema = (ctx.config or {}).get("schema") or "public"
        self._database = (ctx.config or {}).get("database") or "postgres"

    # --- connection -------------------------------------------------------------------

    async def _client_from_integration(self, integration: IntegrationRecord) -> PostgreSQLClient:
        # `from_inputs` accepts anything exposing credentials/authority/tls, which the
        # integration wrapper does, so the batch export path and this one resolve credentials
        # identically.
        return PostgreSQLClient.from_inputs(PostgreSQLIntegration(integration), database=self._database)

    async def _load_integration(self, integration_id: int) -> IntegrationRecord:
        try:
            return await IntegrationManager.kinds(self.integration_kind).aget(self._ctx.team_id, integration_id)
        except IntegrationNotFound as err:
            # The same error batch exports raises, which its destinations never retry: a
            # deleted or re-kinded integration cannot be recovered by trying again.
            raise PostgreSQLIntegrationNotFoundError(
                f"'{self.integration_kind}' integration with id '{integration_id}' not found"
            ) from err

    async def _make_client(self) -> PostgreSQLClient:
        if self._ctx.integration_id is None:
            raise DestinationConfigurationError(self._ctx.destination_name, MISSING_INTEGRATION_DETAIL)

        try:
            integration = await self._load_integration(self._ctx.integration_id)
        except PostgreSQLIntegrationNotFoundError as err:
            raise DestinationConfigurationError(self._ctx.destination_name, MISSING_INTEGRATION_DETAIL) from err
        return await self._client_from_integration(integration)

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[PostgreSQLClient]:
        client = await self._make_client()

        # The pre-check resolves the host only to classify it. `connect()` resolves it again,
        # checks those addresses, and dials only them.
        host_detail = await host_configuration_error_detail(client.host, client.port)
        if host_detail is not None:
            raise DestinationConfigurationError(self._ctx.destination_name, host_detail)

        async with AsyncExitStack() as stack:
            # Entered apart from the body, so only a failure to connect is classified here, never
            # an error the caller raises while it holds the connection.
            try:
                await stack.enter_async_context(client.connect(is_error_retryable=_is_connect_error_retryable))
            except PostgreSQLConnectionError as err:
                # The client's host check refused the address. Its message hides which check failed.
                if isinstance(err.__cause__, ValueError):
                    raise DestinationConfigurationError(self._ctx.destination_name, str(err)) from err
                # Still retried, since a timeout or a dropped connection can clear on its own. The
                # client's own message names the host and port and gives no next step.
                retry_detail = connect_retry_detail(err.__cause__) if err.__cause__ else None
                if retry_detail is not None:
                    raise PostgreSQLConnectionError(retry_detail) from err
                detail = connect_configuration_error_detail(err.__cause__) if err.__cause__ else None
                if detail is not None:
                    raise DestinationConfigurationError(self._ctx.destination_name, detail) from err
                raise
            yield client

    def _write_error_detail(self, err: Exception) -> str | None:
        """What the customer must fix when `err` stops a write that already connected, or None
        to retry.

        Covers only privilege: every connection-time failure is classified before this runs,
        and every other write failure (a deadlock, a serialization failure, a dropped
        connection) is the kind of thing a retry already handles.
        """
        if isinstance(err, psycopg.errors.InsufficientPrivilege):
            return PERMISSIONS_DETAIL
        return None

    @contextmanager
    def _write_errors(self) -> Iterator[None]:
        try:
            yield
        except Exception as err:
            detail = self._write_error_detail(err)
            if detail is not None:
                raise DestinationConfigurationError(self._ctx.destination_name, detail) from err
            raise

    @asynccontextmanager
    async def _write_cursor(self, client: PostgreSQLClient) -> AsyncIterator[psycopg.AsyncCursor]:
        """A cursor in a transaction of its own that is declared read-write.

        Every write path in batch exports declares this, because a cluster running with
        `default_transaction_read_only = on` rejects the statement otherwise. Postgres only
        accepts it as the first statement of a transaction, so each write gets its own.
        """
        async with client.connection.transaction():
            async with client.connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ WRITE")
                yield cursor

    # --- dialect seams ------------------------------------------------------------------
    # Overridden by the SQL destinations that share this writer's shape but not its types.

    @property
    def _batch_index_column(self) -> str:
        return BATCH_INDEX_COLUMN

    def _column_type(self, arrow_type: pa.DataType) -> str:
        return postgres_type_for(arrow_type)

    def _fields_for(self, schema: pa.Schema, *, with_batch_index: bool) -> Fields:
        fields: list[tuple[str, str]] = [(field.name, self._column_type(field.type)) for field in schema]
        if with_batch_index:
            fields.append((self._batch_index_column, "INTEGER"))
        return fields  # ty: ignore[invalid-explicit-return]

    # --- schema -----------------------------------------------------------------------

    async def _ensure_table(
        self,
        client: PostgreSQLClient,
        table: str,
        schema: pa.Schema,
        *,
        with_batch_index: bool,
        primary_keys: list[str] | None = None,
    ) -> None:
        # Needs CREATE on the database even when the schema exists, so only a missing one runs it.
        if not await self._schema_exists(client):
            async with self._write_cursor(client) as cursor:
                await cursor.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self._schema)))

        fields = self._fields_for(schema, with_batch_index=with_batch_index)
        # Declared at creation rather than added later, so the merge target carries its own
        # constraint. `_ensure_unique_index` still covers a table the customer already had,
        # which this never touches.
        key = [name for name, _ in fields if name in set(primary_keys or ())]

        await client.acreate_table(
            self._schema,
            table,
            fields,
            exists_ok=True,
            primary_key=key or None,
        )

    async def _evolve_table(self, client: PostgreSQLClient, table: str, schema: pa.Schema) -> None:
        """Add columns the source has grown since the destination table was created."""
        existing = set(await client.aget_table_columns(self._schema, table))

        for field in schema:
            if field.name in existing:
                continue
            async with self._write_cursor(client) as cursor:
                # TODO: `RedshiftDestinationWriter` inherits this statement, and Redshift may
                # not accept `ADD COLUMN IF NOT EXISTS`. If it does not, every Redshift sync
                # whose source grows a column fails here with a syntax error rather than
                # evolving the table. Confirm against a real cluster. The guard above already
                # skips columns the table has, so a plain `ADD COLUMN` would also do.
                await cursor.execute(
                    sql.SQL("ALTER TABLE {}.{} ADD COLUMN IF NOT EXISTS {} {}").format(
                        sql.Identifier(self._schema),
                        sql.Identifier(table),
                        sql.Identifier(field.name),
                        sql.SQL(self._column_type(field.type)),
                    )
                )

    async def _drop_batch_index_column(self, client: PostgreSQLClient, table: str) -> None:
        """Strip the per-batch dedup column before a staging table is published."""
        async with self._write_cursor(client) as cursor:
            await cursor.execute(
                sql.SQL("ALTER TABLE {}.{} DROP COLUMN IF EXISTS {}").format(
                    sql.Identifier(self._schema),
                    sql.Identifier(table),
                    sql.Identifier(self._batch_index_column),
                )
            )

    # --- writer protocol ----------------------------------------------------------------

    async def prepare_run(self, ctx: DestinationRunContext) -> None:
        # Tables are created from the first batch's schema, once it is known.
        return None

    async def write_batch(
        self, batches: AsyncIterator[pa.RecordBatch], ctx: DestinationBatchContext
    ) -> BatchWriteOutcome:
        with self._write_errors():
            run = ctx.run
            full_refresh = run.is_full_refresh
            target = staging_table_name(run) if full_refresh else run.table_name

            outcome = BatchWriteOutcome(rows_written=0, bytes_written=0)

            async with self._client() as client:
                if full_refresh and await self._already_published(client, run):
                    # This run's staging table is gone and the live table carries this run's
                    # publish stamp, so the run finished. Re-creating a staging table from this
                    # one batch and swapping it in would replace the whole table with it.
                    return outcome

                first = True
                async for batch in batches:
                    if first:
                        # An incremental run writes straight into the live table, and a full
                        # refresh writes into what it treats as *its own* staging table — either
                        # way, a table that predates this sync and merely happens to share the
                        # generated name must be refused up front, before its schema is evolved or
                        # a row in it is touched. Reusing an unowned table as staging would mutate
                        # or delete unrelated data and, on the final batch, replace its ownership
                        # marker and swap it in under `finalize_run`'s nose. A full refresh's own
                        # table gets one further check at swap time, once the new data is known to
                        # be complete.
                        table_existed = await self._table_exists(client, target)
                        if table_existed and not await self._is_owned(client, target, run.schema_id):
                            raise UnrelatedTableExistsError(
                                f'"{self._schema}"."{target}" already exists and was not created by this sync; '
                                + (
                                    "refusing to reuse it as a staging table."
                                    if full_refresh
                                    else "refusing to merge an incremental run's rows into it."
                                )
                            )

                        # Needs CREATE on the schema even when the table exists, so skip it then.
                        if not table_existed:
                            await self._ensure_table(
                                client,
                                target,
                                batch.schema,
                                with_batch_index=full_refresh,
                                primary_keys=list(run.primary_keys)
                                if run.is_incremental and not full_refresh
                                else None,
                            )
                        await self._evolve_table(client, target, batch.schema)
                        if full_refresh:
                            # This batch may be a re-apply after a crash, so clear whatever its
                            # previous attempt wrote before writing it again.
                            await self._delete_batch_rows(client, target, ctx.batch_index)
                            # Marked on the staging table, not the live one: the comment survives
                            # the rename in `finalize_run`, which is where it gets checked.
                            await self._mark_owned(client, target, run.schema_id)
                        elif not table_existed:
                            # A table this writer just created for an incremental run never gets
                            # renamed, so mark it in place rather than at swap time.
                            await self._mark_owned(client, target, run.schema_id)
                        first = False

                    outcome += await self._write_record_batch(client, target, batch, ctx, full_refresh=full_refresh)

            return outcome

    async def _delete_batch_rows(self, client: PostgreSQLClient, target: str, batch_index: int) -> None:
        async with self._write_cursor(client) as cursor:
            await cursor.execute(
                sql.SQL("DELETE FROM {}.{} WHERE {} = %s").format(
                    sql.Identifier(self._schema),
                    sql.Identifier(target),
                    sql.Identifier(self._batch_index_column),
                ),
                (batch_index,),
            )

    def _tsv_buffer(self, batch: pa.RecordBatch, column_names: list[str]) -> io.BytesIO:
        """Render a record batch as TSV, using the same transformer the batch export uses.

        The dialect has to be the one `copy_tsv_to_postgres` names in its COPY statement,
        which is CSV with a tab delimiter. Postgres CSV has no backslash escape, so a value
        holding a tab, a newline or a double quote only survives if the writer quotes it.
        """
        transformer = CSVStreamTransformer(
            field_names=column_names,
            delimiter="\t",
            quote_char='"',
            escape_char=None,
            line_terminator="\n",
            quoting=csv.QUOTE_STRINGS,
            include_inserted_at=False,
        )
        return io.BytesIO(transformer.write_record_batch(json_encode_nested_columns(batch)))

    async def _load_batch(
        self, client: PostgreSQLClient, table: str, batch: pa.RecordBatch, column_names: list[str]
    ) -> int:
        """Put one record batch into a table, whatever the dialect's bulk load is.

        Returns the bytes sent to the server for it.
        """
        buffer = self._tsv_buffer(batch, column_names)
        size = buffer.getbuffer().nbytes
        await client.copy_tsv_to_postgres(buffer, self._schema, table, column_names)
        return size

    async def _write_record_batch(
        self,
        client: PostgreSQLClient,
        target: str,
        batch: pa.RecordBatch,
        ctx: DestinationBatchContext,
        *,
        full_refresh: bool,
    ) -> BatchWriteOutcome:
        run = ctx.run
        if batch.num_rows == 0:
            return BatchWriteOutcome(rows_written=0, bytes_written=0)

        column_names = list(batch.schema.names)

        if full_refresh:
            stamped = stamp_batch_index(batch, ctx.batch_index)
            bytes_written = await self._load_batch(client, target, stamped, [*column_names, self._batch_index_column])
            return BatchWriteOutcome(rows_written=batch.num_rows, bytes_written=bytes_written)

        if run.is_incremental and run.primary_keys:
            return await self._merge_batch(client, target, batch, column_names)

        bytes_written = await self._load_batch(client, target, batch, column_names)
        return BatchWriteOutcome(rows_written=batch.num_rows, bytes_written=bytes_written)

    async def _merge_batch(
        self, client: PostgreSQLClient, target: str, batch: pa.RecordBatch, column_names: list[str]
    ) -> BatchWriteOutcome:
        """Upsert a batch on the schema's primary keys, through a stage table."""
        run = self._ctx
        stage = merge_stage_name(target, run)
        source = dedupe_merge_source(batch, list(run.primary_keys))

        await self._ensure_merge_stage(client, target, stage, batch.schema)
        bytes_written = await self._load_batch(client, stage, source, column_names)
        await self._upsert_from_stage(client, target, stage, column_names, list(run.primary_keys))

        return BatchWriteOutcome(rows_written=source.num_rows, bytes_written=bytes_written)

    async def _ensure_merge_stage(self, client: PostgreSQLClient, target: str, stage: str, schema: pa.Schema) -> None:
        """Ready the run's stage table to receive one batch.

        Created from `target`'s own column definitions (`LIKE`), not re-derived from `schema`:
        a batch whose rows are all null for a column carries no real type information for it
        (Arrow infers such a column as untyped, which `sql_types` falls back to mapping as
        TEXT), and building the stage straight from that batch would then create the column as
        TEXT against a `target` that already holds it as, say, BIGINT -- the upsert's
        `INSERT ... SELECT` refuses to assign the stage's TEXT output into target's BIGINT
        column. `target` always already carries every column this batch has, because the
        caller ensures and evolves it from this same `schema` first.

        Created once per run and emptied between batches rather than created and dropped per
        batch. A table per batch is not free on someone else's server: each one writes catalog
        rows that later have to be vacuumed, and vacuuming catalog tables can need locks.
        `abort_run` and `finalize_run` drop it.
        """
        async with self._write_cursor(client) as cursor:
            await cursor.execute(
                sql.SQL("CREATE TABLE IF NOT EXISTS {}.{} (LIKE {}.{})").format(
                    sql.Identifier(self._schema),
                    sql.Identifier(stage),
                    sql.Identifier(self._schema),
                    sql.Identifier(target),
                )
            )
        # The stage outlives the batch that created it, so a column the source grew mid-run has
        # to reach it too, or the COPY names a column the stage does not have.
        await self._evolve_table(client, stage, schema)
        async with self._write_cursor(client) as cursor:
            # Not DELETE: the stage is rewritten wholesale every batch, so truncating skips the
            # dead rows a delete would leave for autovacuum.
            await cursor.execute(
                sql.SQL("TRUNCATE TABLE {}.{}").format(sql.Identifier(self._schema), sql.Identifier(stage))
            )

    async def _upsert_from_stage(
        self,
        client: PostgreSQLClient,
        target: str,
        stage: str,
        column_names: list[str],
        primary_keys: list[str],
    ) -> None:
        await self._ensure_unique_index(client, target, primary_keys)

        updates = [c for c in column_names if c not in primary_keys]
        set_clause = sql.SQL(", ").join(
            sql.SQL("{col} = EXCLUDED.{col}").format(col=sql.Identifier(c)) for c in updates
        )
        columns = sql.SQL(", ").join(sql.Identifier(c) for c in column_names)
        conflict = sql.SQL(", ").join(sql.Identifier(c) for c in primary_keys)

        statement = sql.SQL(
            "INSERT INTO {schema}.{target} ({columns}) SELECT {columns} FROM {schema}.{stage} "
            "ON CONFLICT ({conflict}) DO {action}"
        ).format(
            schema=sql.Identifier(self._schema),
            target=sql.Identifier(target),
            stage=sql.Identifier(stage),
            columns=columns,
            conflict=conflict,
            action=sql.SQL("UPDATE SET {}").format(set_clause) if updates else sql.SQL("NOTHING"),
        )

        async def upsert() -> None:
            async with client.connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ WRITE")
                await cursor.execute(statement)

        # A concurrent `INSERT ... ON CONFLICT` is the shape that raises SerializationFailure,
        # and this is the one statement here that two runs of different schemas can contend on.
        await run_in_retryable_transaction(client.connection, upsert)

    async def _ensure_unique_index(self, client: PostgreSQLClient, target: str, primary_keys: list[str]) -> None:
        """`ON CONFLICT` needs a unique constraint on the merge keys.

        A table this writer created already carries one, declared as its primary key. This
        covers the other case: a table the customer already had. `IF NOT EXISTS` matches on
        the index name, not on the columns, so without the check below a table with a primary
        key would carry a second unique index over the same columns and pay for it on every
        write.
        """
        if await self._has_unique_index_on(client, target, primary_keys):
            return

        async with self._write_cursor(client) as cursor:
            await cursor.execute(
                sql.SQL("CREATE UNIQUE INDEX IF NOT EXISTS {} ON {}.{} ({})").format(
                    # Same truncation hazard as the merge stage above: an untruncated suffix
                    # on a `target` already at the byte limit collapses onto `target`'s own
                    # truncated name, and `IF NOT EXISTS` then silently skips creating the
                    # index at all because a relation by that name (the table itself) exists.
                    sql.Identifier(_scoped_identifier(target, "__ph_pk")),
                    sql.Identifier(self._schema),
                    sql.Identifier(target),
                    sql.SQL(", ").join(sql.Identifier(c) for c in primary_keys),
                )
            )

    async def _has_unique_index_on(self, client: PostgreSQLClient, target: str, columns: list[str]) -> bool:
        """Whether some unique index already covers exactly these columns, in any order."""
        # Demarcated like every other query here, unlike a bare cursor: left open, this
        # probe's own implicit transaction would still be live when the next statement on
        # this connection opens its own `transaction()`, which then nests as a savepoint
        # instead of starting clean. Redshift has no savepoints, so that next statement
        # fails outright with "current transaction is aborted", for a probe that already
        # finished and had nothing left to protect.
        async with client.connection.transaction():
            async with client.connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT array_agg(a.attname::text ORDER BY a.attname)
                    FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY (i.indkey)
                    WHERE i.indisunique AND c.relname = %(table)s AND n.nspname = %(schema)s
                    GROUP BY i.indexrelid
                    """,
                    {"table": target, "schema": self._schema},
                )
                wanted = sorted(columns)
                return any(sorted(row[0] or []) == wanted for row in await cursor.fetchall())

    async def _mark_owned(self, client: PostgreSQLClient, table: str, schema_id: str) -> None:
        async with self._write_cursor(client) as cursor:
            # `COMMENT ON TABLE ... IS <text>` is a utility statement: Postgres's grammar
            # only accepts a string literal there, not a bind parameter, so this can't go
            # through the usual `%s` placeholder (it fails with a syntax error at `$1`).
            # `schema_id` is the schema's immutable id, never user-editable input, so inlining
            # it as a literal is safe the same way the fixed constant was.
            await cursor.execute(
                sql.SQL("COMMENT ON TABLE {}.{} IS {}").format(
                    sql.Identifier(self._schema), sql.Identifier(table), sql.Literal(owned_marker(schema_id))
                )
            )

    async def _is_owned(self, client: PostgreSQLClient, table: str, schema_id: str) -> bool:
        return is_owned_by(await self._table_comment(client, table), schema_id)

    async def _table_comment(self, client: PostgreSQLClient, table: str) -> str | None:
        # See `_has_unique_index_on`: demarcated so this probe's implicit transaction closes
        # before the next statement on the connection can nest a savepoint into it.
        async with client.connection.transaction():
            async with client.connection.cursor() as cursor:
                await cursor.execute(
                    """
                    SELECT d.description
                    FROM pg_catalog.pg_description d
                    JOIN pg_catalog.pg_class c ON c.oid = d.objoid AND d.objsubid = 0
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relname = %(table)s AND n.nspname = %(schema)s
                    """,
                    {"table": table, "schema": self._schema},
                )
                row = await cursor.fetchone()
                return row[0] if row else None

    async def _already_published(self, client: PostgreSQLClient, ctx: DestinationRunContext) -> bool:
        """Whether this run already swapped its staging table into place."""
        if await self._table_exists(client, staging_table_name(ctx)):
            return False
        if not await self._table_exists(client, ctx.table_name):
            return False
        return is_published_by(await self._table_comment(client, ctx.table_name), ctx.schema_id, ctx.run_uuid)

    async def finalize_run(self, ctx: DestinationRunContext) -> None:
        """Publish a full refresh by swapping the staging table into place."""
        with self._write_errors():
            if not ctx.is_full_refresh:
                # An incremental run publishes as it goes, but its merge stage lives for the
                # whole run, so this is the point where it stops being needed.
                async with self._client() as client:
                    await client.adelete_table(self._schema, merge_stage_name(ctx.table_name, ctx), not_found_ok=True)
                return

            staging = staging_table_name(ctx)

            async with self._client() as client:
                if not await self._table_exists(client, staging):
                    # Already swapped by an earlier attempt at this same final batch.
                    return

                if await self._table_exists(client, ctx.table_name) and not await self._is_owned(
                    client, ctx.table_name, ctx.schema_id
                ):
                    # A table with this name exists and this writer never created it. Refuse
                    # rather than drop it: `table_name` comes from the source's resource name,
                    # which a custom-source manifest controls, and a table that predates this
                    # sync could be anything the customer already had in this schema.
                    raise UnrelatedTableExistsError(
                        f'"{self._schema}"."{ctx.table_name}" already exists and was not created by this sync; '
                        "refusing to replace it with the full refresh's staging table."
                    )

                await self._drop_batch_index_column(client, staging)

                async with self._write_cursor(client) as cursor:
                    await cursor.execute(
                        sql.SQL("DROP TABLE IF EXISTS {}.{}").format(
                            sql.Identifier(self._schema), sql.Identifier(ctx.table_name)
                        )
                    )
                    await cursor.execute(
                        sql.SQL("ALTER TABLE {}.{} RENAME TO {}").format(
                            sql.Identifier(self._schema),
                            sql.Identifier(staging),
                            sql.Identifier(ctx.table_name),
                        )
                    )
                    # Stamp the run that published, so a redelivery of the final batch can tell
                    # "already published" from "never started" and refuse to rebuild the table.
                    await cursor.execute(
                        sql.SQL("COMMENT ON TABLE {}.{} IS {}").format(
                            sql.Identifier(self._schema),
                            sql.Identifier(ctx.table_name),
                            sql.Literal(published_marker(ctx.schema_id, ctx.run_uuid)),
                        )
                    )

    async def _schema_exists(self, client: PostgreSQLClient) -> bool:
        async with client.connection.transaction():
            async with client.connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = %(schema)s", {"schema": self._schema}
                )
                return await cursor.fetchone() is not None

    async def _table_exists(self, client: PostgreSQLClient, table: str) -> bool:
        # The probe batch exports uses. `information_schema.tables` would be the obvious
        # query, but it only exists on the leader node of a Redshift cluster, and Redshift
        # inherits this method.
        #
        # `_ensure_table` only creates the schema once this returns, so a destination's
        # first-ever run against a schema it hasn't created yet must read as "table missing"
        # too, not raise: `InvalidSchemaName` is Postgres's and Redshift's error for a schema
        # that does not exist, the same way `UndefinedTable` is for a table.
        try:
            await client.aget_table_columns(self._schema, table)
        except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName):
            return False
        return True

    async def abort_run(self, ctx: DestinationRunContext) -> None:
        """Drop whatever a run that will not finish left staged."""
        with self._write_errors():
            async with self._client() as client:
                await self._drop_run_scratch(client, ctx)

    async def _drop_run_scratch(self, client: PostgreSQLClient, ctx: DestinationRunContext) -> None:
        """Drop the scratch tables a run owns, once it can no longer need them."""
        await client.adelete_table(self._schema, staging_table_name(ctx), not_found_ok=True)
        await client.adelete_table(self._schema, merge_stage_name(ctx.table_name, ctx), not_found_ok=True)
