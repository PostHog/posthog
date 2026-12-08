import io
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from types import TracebackType
from typing import IO, Literal, Self

import pyarrow as pa
import structlog
import pyarrow.parquet as pq
from google.api_core.exceptions import BadRequest
from google.cloud import bigquery
from google.cloud.bigquery.table import RowIterator

from posthog.credentials_service.callers import CredentialsCaller

from ...core.blocking import run_blocking
from ...core.table import TableReference
from ...facade.contracts import WriteDisposition
from ...facade.destinations.bigquery import (
    BigQueryError,
    BigQueryForbidden,
    BigQueryLoadResult,
    BigQueryNotFound,
    BigQueryRow,
    BigQueryScalarParameter,
    BigQueryUploadResult,
    DatasetReference,
    quote_identifier,
)
from .jobs import BigQueryJobRunner, ParquetLoad, Query, TableCopy
from .sdk import await_client_call, call_sdk, has_reason
from .table import BigQueryField, BigQueryTable

FileFormat = Literal["Parquet"]


class BigQueryIncompatibleSchemaError(BigQueryError):
    """Raised when the destination table schema is incompatible with the schema of the file we are trying to load."""

    def __init__(self, err_msg: str) -> None:
        super().__init__(
            f"The data being loaded into the destination table is incompatible with the schema of the destination table: {err_msg}"
        )


def _get_incompatible_load_field(err: BadRequest) -> str | None:
    if not has_reason(err, "invalidQuery") or "Required field" not in str(err):
        return None

    fields = str(err.message).partition("Required field")[2].split()
    return fields[0] if fields else "unknown"


class BigQueryClient:
    """Async client to interact with BigQuery.

    Wraps a non-async `bigquery.Client` and exposes async versions of some of its
    methods. The async context owns the supplied client's transport.
    """

    def __init__(self, client: bigquery.Client) -> None:
        self._client = client
        self.logger = structlog.get_logger(__name__).bind(project_id=client.project)
        self.external_logger = structlog.get_logger("EXTERNAL").bind(project_id=client.project)
        self._jobs = BigQueryJobRunner(client, self.logger, self.external_logger)

    @classmethod
    async def create_from_integration(cls, *, team_id: int, integration_id: int, caller: CredentialsCaller) -> Self:
        # The integration manager imports Django models; a client with existing credentials does not need Django.
        from .credentials import BigQueryCredentialsManager  # noqa: PLC0415

        resolved = await await_client_call(
            BigQueryCredentialsManager(caller).resolve(team_id=team_id, integration_id=integration_id)
        )
        return cls(await call_sdk(bigquery.Client, project=resolved.project_id, credentials=resolved.credentials))

    @property
    def project_id(self) -> str:
        return self._client.project

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await call_sdk(self._client.close)

    async def create_table(self, table: BigQueryTable | TableReference, exists_ok: bool = True) -> BigQueryTable:
        """Create a table in BigQuery."""
        schema = (
            tuple(field.to_destination_field() for field in table.fields) if isinstance(table, BigQueryTable) else ()
        )
        bq_table = bigquery.Table(table.fully_qualified_name, schema=schema)
        if isinstance(table, BigQueryTable):
            bq_table.labels = dict(table.labels)
            if (partitioning := table.time_partitioning) is not None:
                bq_table.time_partitioning = bigquery.TimePartitioning(
                    type_=partitioning.granularity,
                    field=partitioning.field,
                    expiration_ms=partitioning.expiration_ms,
                    require_partition_filter=partitioning.require_partition_filter,
                )
            if table.expires is not None:
                bq_table.expires = table.expires

        created = await call_sdk(self._client.create_table, bq_table, exists_ok=exists_ok)
        if isinstance(table, BigQueryTable):
            return BigQueryTable.from_bigquery_table(created, table.primary_key, table.version_key)
        return BigQueryTable.from_bigquery_table(created)

    async def delete_table(self, table: BigQueryTable | TableReference, not_found_ok: bool = True) -> None:
        """Delete a table in BigQuery."""
        await call_sdk(self._client.delete_table, table.fully_qualified_name, not_found_ok=not_found_ok)

    async def get_table(self, table: BigQueryTable | TableReference) -> BigQueryTable:
        """Get a table in BigQuery."""
        bq_table = await call_sdk(self._client.get_table, table.fully_qualified_name)
        if isinstance(table, BigQueryTable):
            return BigQueryTable.from_bigquery_table(bq_table, table.primary_key, table.version_key)
        return BigQueryTable.from_bigquery_table(bq_table)

    async def get_table_if_exists(self, table: BigQueryTable | TableReference) -> BigQueryTable | None:
        try:
            return await self.get_table(table)
        except BigQueryNotFound:
            return None

    async def get_or_create_table(self, table: BigQueryTable | TableReference) -> BigQueryTable:
        """Get a table in BigQuery, creating it only if it does not exist."""
        existing = await self.get_table_if_exists(table)
        if existing is None:
            return await self.create_table(table)

        return existing

    async def create_dataset(self, dataset: DatasetReference, *, exists_ok: bool = True) -> None:
        await call_sdk(self._client.create_dataset, dataset.fully_qualified_name, exists_ok=exists_ok)

    async def update_table_labels(self, table: BigQueryTable | TableReference, labels: dict[str, str]) -> None:
        remote = await call_sdk(self._client.get_table, table.fully_qualified_name)
        remote.labels = {**(remote.labels or {}), **labels}
        await call_sdk(self._client.update_table, remote, ["labels"])

    async def _table_for_job(self, table: BigQueryTable | TableReference) -> BigQueryTable:
        if isinstance(table, BigQueryTable) and table.location is not None:
            return table
        return await self.get_table(table)

    async def add_columns(self, table: BigQueryTable | TableReference, fields: Sequence[BigQueryField]) -> None:
        if not fields:
            return

        clauses = ", ".join(f"ADD COLUMN IF NOT EXISTS {quote_identifier(f.name)} {f.to_ddl_type()}" for f in fields)
        await self.execute_query(f"ALTER TABLE {table.quoted('`')} {clauses}", table=table)

    async def drop_column(self, table: BigQueryTable | TableReference, column: str) -> None:
        await self.execute_query(
            f"ALTER TABLE {table.quoted('`')} DROP COLUMN IF EXISTS {quote_identifier(column)}", table=table
        )

    async def delete_rows(self, table: BigQueryTable | TableReference, *, column: str, value: int) -> None:
        await self.execute_query(
            f"DELETE FROM {table.quoted('`')} WHERE {quote_identifier(column)} = @value",
            table=table,
            parameters=(BigQueryScalarParameter(name="value", type="INT64", value=value),),
        )

    async def merge_tables(
        self,
        target: BigQueryTable | TableReference,
        source: BigQueryTable | TableReference,
        *,
        columns: Sequence[str],
        primary_keys: Sequence[str],
    ) -> None:
        if not primary_keys or not set(primary_keys).issubset(columns):
            raise ValueError("A merge requires primary keys present in the source columns")

        keys = [quote_identifier(k) for k in primary_keys]
        fields = [quote_identifier(c) for c in columns]
        condition = " AND ".join(f"T.{k} = S.{k}" for k in keys)
        updates = ", ".join(f"T.{c} = S.{c}" for c in fields if c not in keys)
        update_clause = f"WHEN MATCHED THEN UPDATE SET {updates} " if updates else ""
        values = ", ".join(f"S.{c}" for c in fields)
        await self.execute_query(
            f"MERGE {target.quoted('`')} T USING {source.quoted('`')} S ON {condition} "
            f"{update_clause}WHEN NOT MATCHED THEN INSERT ({', '.join(fields)}) VALUES ({values})",
            table=target,
        )

    async def _widen_column(self, table: BigQueryTable, field: BigQueryField) -> None:
        await self.execute_query(
            f"ALTER TABLE {table.quoted('`')} ALTER COLUMN {quote_identifier(field.name)} SET DATA TYPE {field.to_ddl_type()}",
            table=table,
        )

    async def prepare_load(self, target: BigQueryTable, data: pa.Table, *, allow_widening: bool = False) -> pa.Table:
        if allow_widening:
            for field in target.get_widened_fields(data.schema):
                await self._widen_column(target, field)
                target = target.with_field(field)

        return await run_blocking(target.cast_for_load, data)

    async def copy_table(
        self,
        source: BigQueryTable | TableReference,
        destination: BigQueryTable | TableReference,
        *,
        write_disposition: WriteDisposition,
    ) -> None:
        job = TableCopy(
            source=await self._table_for_job(source), destination=destination, write_disposition=write_disposition
        )
        await await_client_call(self._jobs.run(job, allow_replay=True))

    @asynccontextmanager
    async def manage_table(
        self,
        table: BigQueryTable | TableReference,
        exists_ok: bool = True,
        not_found_ok: bool = True,
        delete: bool = True,
        create: bool = True,
    ) -> AsyncIterator[BigQueryTable]:
        """Manage a table in BigQuery by ensuring it exists while in context."""
        managed_table = await self.create_table(table, exists_ok) if create else await self.get_table(table)
        try:
            yield managed_table
        finally:
            if delete:
                try:
                    await self.delete_table(managed_table, not_found_ok)
                except BigQueryForbidden:
                    self.external_logger.warning(
                        "Table '%s' may not be properly cleaned up due to missing necessary permissions",
                        managed_table.fully_qualified_name,
                    )

    async def execute_query(
        self,
        query: str,
        start_query_timeout: float = 15 * 60,
        poll_interval: float = 0.5,
        *,
        allow_replay: bool = False,
        table: BigQueryTable | TableReference | None = None,
        parameters: tuple[BigQueryScalarParameter, ...] = (),
    ) -> None:
        """Wait for the statement to finish without downloading result rows."""
        job = Query(
            sql=query,
            start_query_timeout=start_query_timeout,
            poll_interval=poll_interval,
            max_results=0,
            parameters=parameters,
            location=(await self._table_for_job(table)).location if table is not None else None,
        )
        await await_client_call(self._jobs.run(job, allow_replay=allow_replay))

    async def read_query(
        self,
        query: str,
        start_query_timeout: float = 15 * 60,
        poll_interval: float = 0.5,
        *,
        allow_replay: bool = False,
    ) -> AsyncIterator[BigQueryRow]:
        """Wait for the query to finish. Consume the returned rows inside the client context."""
        job = Query(sql=query, start_query_timeout=start_query_timeout, poll_interval=poll_interval, max_results=None)
        rows = await await_client_call(self._jobs.run(job, allow_replay=allow_replay))
        return self._iterate_rows(rows)

    @staticmethod
    async def _iterate_rows(rows: RowIterator) -> AsyncIterator[BigQueryRow]:
        if rows.total_rows == 0:
            return
        pages = iter(rows.pages)

        def read_page() -> list[BigQueryRow] | None:
            page = next(pages, None)
            return None if page is None else [dict(row.items()) for row in page]

        while (page := await call_sdk(read_page)) is not None:
            for row in page:
                yield row

    async def test_permissions(self, table: BigQueryTable | TableReference, permissions: list[str]) -> bool:
        """Check that IAM grants every requested permission on the table. A missing table has no grants."""
        response = await call_sdk(self._client.test_iam_permissions, table.fully_qualified_name, permissions)
        return set(permissions).issubset(response.get("permissions", ()))

    async def load_file(
        self,
        file: IO[bytes],
        format: FileFormat,
        table: BigQueryTable | TableReference,
        poll_interval: float = 1.0,
        *,
        write_disposition: WriteDisposition = "append",
        infer_schema: bool = False,
    ) -> BigQueryLoadResult:
        """Load into an existing table. A reference always uses the schema in the Parquet file."""
        if format != "Parquet":
            raise ValueError(f"Unsupported file format '{format}'")

        schema = table.fields if isinstance(table, BigQueryTable) and not infer_schema else None
        destination = await self._table_for_job(table)
        self.logger.info("Creating BigQuery load job", format=format, table_id=table.name)
        job = ParquetLoad(
            file=file,
            destination=destination,
            write_disposition=write_disposition,
            poll_interval=poll_interval,
            schema=schema,
        )
        self.logger.info("Waiting for BigQuery load job", format=format, table_id=table.name)

        async def run_load_job() -> BigQueryLoadResult:
            try:
                return await self._jobs.run(job, allow_replay=True)
            except BadRequest as err:
                field_name = _get_incompatible_load_field(err)
                if field_name is None:
                    raise

                self.external_logger.warning(
                    "BigQuery load job failed as a nullable field ('%s') is REQUIRED in the destination table."
                    " Consider updating your table's schema so that the field is not REQUIRED.",
                    field_name,
                    error_code=err.code,
                    exc_info=err,
                )
                raise BigQueryIncompatibleSchemaError(repr(field_name)) from err

        return await await_client_call(run_load_job())

    async def load_arrow(
        self,
        data: pa.Table,
        table: BigQueryTable | TableReference,
        *,
        write_disposition: WriteDisposition = "append",
        infer_schema: bool = False,
    ) -> BigQueryUploadResult:
        with io.BytesIO() as file:
            await run_blocking(pq.write_table, data, file)
            size = file.tell()
            file.seek(0)
            result = await self.load_file(
                file, "Parquet", table, write_disposition=write_disposition, infer_schema=infer_schema
            )

        # A load rejects the whole file on a bad row, so success without statistics means every row landed.
        return BigQueryUploadResult(
            rows_loaded=result.output_rows if result.output_rows is not None else data.num_rows, bytes_uploaded=size
        )
