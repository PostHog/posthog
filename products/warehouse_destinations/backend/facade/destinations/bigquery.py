from __future__ import annotations

from typing import Protocol

from ...core.table import quote_identifier as _quote_identifier
from ...destinations.bigquery.table import (
    BigQueryColumnCastError as BigQueryColumnCastError,
    BigQueryField as BigQueryField,
    BigQueryTable as BigQueryTable,
    BigQueryTimePartitioning as BigQueryTimePartitioning,
    BigQueryType as BigQueryType,
    BigQueryTypeName as BigQueryTypeName,
    drop_null_columns as drop_null_columns,
    hash_label_value as hash_label_value,
)
from ..contracts import TableReference

DatasetReference = TableReference


def quote_identifier(name: str) -> str:
    return _quote_identifier(name, "`")


class BigQueryError(Exception):
    """The operation did not succeed in BigQuery."""


class BigQueryForbidden(BigQueryError):
    """BigQuery refused the operation."""


class BigQueryPermissionDenied(BigQueryForbidden):
    """The caller lacks an IAM permission required by the operation."""


class BigQueryNotFound(BigQueryError):
    """The requested BigQuery resource does not exist."""


class BigQueryImpersonationDenied(BigQueryError):
    """PostHog cannot act as the integration's service account."""


class BigQueryBillingNotEnabled(BigQueryForbidden):
    """The operation requires billing on the destination project."""


class BigQueryClient(Protocol):
    @property
    def project_id(self) -> str: ...
    async def create_dataset(self, dataset: DatasetReference, *, exists_ok: bool = True) -> None: ...
    async def create_table(self, table: BigQueryTable | TableReference, exists_ok: bool = True) -> BigQueryTable: ...
    async def get_table(self, table: BigQueryTable | TableReference) -> BigQueryTable: ...
    async def get_table_if_exists(self, table: BigQueryTable | TableReference) -> BigQueryTable | None: ...
    async def update_table_labels(self, table: BigQueryTable | TableReference, labels: dict[str, str]) -> None: ...
    async def delete_table(self, table: BigQueryTable | TableReference, not_found_ok: bool = True) -> None: ...
    async def test_permissions(self, table: BigQueryTable | TableReference, permissions: list[str]) -> bool: ...
