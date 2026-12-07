from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import IO, Literal, Protocol

import pyarrow as pa
from dateutil.relativedelta import relativedelta

from posthog.dataclasses import frozen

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
from ..contracts import TableReference, WriteDisposition

DatasetReference = TableReference


def quote_identifier(name: str) -> str:
    return _quote_identifier(name, "`")


@frozen
class BigQueryLoadResult:
    job_id: str
    output_rows: int | None


@frozen
class BigQueryUploadResult:
    rows_loaded: int
    bytes_uploaded: int


type BigQueryValue = (
    None
    | bool
    | int
    | float
    | str
    | bytes
    | Decimal
    | dt.date
    | dt.datetime
    | dt.time
    | relativedelta
    | list[BigQueryValue]
    | dict[str, BigQueryValue]
)
type BigQueryRow = dict[str, BigQueryValue]


@frozen
class BigQueryScalarParameter:
    name: str
    type: BigQueryTypeName
    value: str | int | float | Decimal | bool | dt.datetime | dt.date | None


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
    """Set allow_replay on a query only if the entire SQL can run again safely.

    A failed script can already have committed earlier statements. Retrying a request
    for the existing job does not replay the SQL and does not require opting in.
    """

    @property
    def project_id(self) -> str: ...
    async def create_dataset(self, dataset: DatasetReference, *, exists_ok: bool = True) -> None: ...
    async def create_table(self, table: BigQueryTable | TableReference, exists_ok: bool = True) -> BigQueryTable: ...
    async def get_table(self, table: BigQueryTable | TableReference) -> BigQueryTable: ...
    async def get_table_if_exists(self, table: BigQueryTable | TableReference) -> BigQueryTable | None: ...
    async def update_table_labels(self, table: BigQueryTable | TableReference, labels: dict[str, str]) -> None: ...
    async def add_columns(self, table: BigQueryTable | TableReference, fields: Sequence[BigQueryField]) -> None: ...
    async def drop_column(self, table: BigQueryTable | TableReference, column: str) -> None: ...
    async def delete_rows(self, table: BigQueryTable | TableReference, *, column: str, value: int) -> None: ...
    async def merge_tables(
        self,
        target: BigQueryTable | TableReference,
        source: BigQueryTable | TableReference,
        *,
        columns: Sequence[str],
        primary_keys: Sequence[str],
    ) -> None: ...
    async def prepare_load(
        self, target: BigQueryTable, data: pa.Table, *, allow_widening: bool = False
    ) -> pa.Table: ...
    async def load_arrow(
        self,
        data: pa.Table,
        table: BigQueryTable | TableReference,
        *,
        write_disposition: WriteDisposition = "append",
        infer_schema: bool = False,
    ) -> BigQueryUploadResult: ...
    async def copy_table(
        self,
        source: BigQueryTable | TableReference,
        destination: BigQueryTable | TableReference,
        *,
        write_disposition: WriteDisposition,
    ) -> None: ...
    async def delete_table(self, table: BigQueryTable | TableReference, not_found_ok: bool = True) -> None: ...
    async def test_permissions(self, table: BigQueryTable | TableReference, permissions: list[str]) -> bool: ...
    async def execute_query(
        self,
        query: str,
        start_query_timeout: float = 15 * 60,
        poll_interval: float = 0.5,
        *,
        allow_replay: bool = False,
        table: BigQueryTable | TableReference | None = None,
        parameters: tuple[BigQueryScalarParameter, ...] = (),
    ) -> None: ...
    async def read_query(
        self,
        query: str,
        start_query_timeout: float = 15 * 60,
        poll_interval: float = 0.5,
        *,
        allow_replay: bool = False,
    ) -> AsyncIterator[BigQueryRow]: ...
    async def load_file(
        self,
        file: IO[bytes],
        format: Literal["Parquet"],
        table: BigQueryTable | TableReference,
        poll_interval: float = 1.0,
        *,
        write_disposition: WriteDisposition = "append",
        infer_schema: bool = False,
    ) -> BigQueryLoadResult: ...
