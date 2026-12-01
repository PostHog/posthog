from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Self

import structlog
from google.cloud import bigquery

from posthog.credentials_service.callers import CredentialsCaller

from ...core.table import TableReference
from ...facade.destinations.bigquery import BigQueryForbidden, BigQueryNotFound, DatasetReference
from .sdk import await_client_call, call_sdk
from .table import BigQueryTable


class BigQueryClient:
    """Async client to interact with BigQuery.

    Wraps a non-async `bigquery.Client` and exposes async versions of some of its
    methods. The async context owns the supplied client's transport.
    """

    def __init__(self, client: bigquery.Client) -> None:
        self._client = client
        self.logger = structlog.get_logger(__name__).bind(project_id=client.project)
        self.external_logger = structlog.get_logger("EXTERNAL").bind(project_id=client.project)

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

    async def test_permissions(self, table: BigQueryTable | TableReference, permissions: list[str]) -> bool:
        """Check that IAM grants every requested permission on the table. A missing table has no grants."""
        response = await call_sdk(self._client.test_iam_permissions, table.fully_qualified_name, permissions)
        return set(permissions).issubset(response.get("permissions", ()))
