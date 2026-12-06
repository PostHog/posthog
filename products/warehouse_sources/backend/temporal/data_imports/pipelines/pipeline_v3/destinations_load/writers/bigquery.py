"""Deliver a run's Arrow batches to BigQuery.

A full refresh publishes its per-run staging table in one atomic copy. A keyed incremental
sync merges through a scratch table so re-applying a chunk updates the same rows. Without
keys, an incremental sync appends directly to the live table.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import ClassVar

import pyarrow as pa

from posthog.credentials_service.callers import CredentialsCaller

from products.warehouse_destinations.backend.facade.api import open_bigquery_client
from products.warehouse_destinations.backend.facade.contracts import TableReference, WriteDisposition
from products.warehouse_destinations.backend.facade.destinations.bigquery import (
    BigQueryBillingNotEnabled,
    BigQueryClient,
    BigQueryColumnCastError,
    BigQueryField,
    BigQueryImpersonationDenied,
    BigQueryPermissionDenied,
    BigQueryTable,
    DatasetReference,
    drop_null_columns,
    hash_label_value,
)
from products.warehouse_sources.backend.temporal.data_imports.destinations.contracts import (
    BatchWriteOutcome,
    DestinationBatchContext,
    DestinationRunContext,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.errors import (
    DestinationConfigurationError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.merge_dedup import (
    dedupe_merge_source,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.run_markers import (
    BATCH_INDEX_COLUMN,
    run_scope,
    stamp_batch_index,
)

# Proof this writer created a table, so a sync never truncates, merges into or appends to one
# the customer already had. `table_name` comes from the source's resource name, which a custom
# source manifest controls, so without a marker any table sharing that name is fair game.
#
# Stored as a BigQuery label rather than a comment: labels survive `copy_table`'s WRITE_TRUNCATE
# (the destination table's own metadata is left alone, only its data is replaced), which is what
# lets `finalize_run` check the live table's label after the swap that publishes it.
_OWNERSHIP_LABEL_KEY = "posthog_sync_schema"

# The run that last published this table, carried beside the ownership label. A redelivered
# final batch reads it to tell "this run already published" from "this run never started";
# without it the replay rebuilds a staging table out of that one batch and copies it over the
# complete table.
_PUBLISHED_RUN_LABEL_KEY = "posthog_sync_run"

IMPERSONATION_DENIED_DETAIL = (
    "PostHog can't act as your Google Cloud service account. Grant the PostHog service account the "
    "Service Account Token Creator role on it, then run the sync again."
)

MISSING_PERMISSION_DETAIL = (
    "Your Google Cloud service account is missing a permission this sync needs. Grant it the "
    "BigQuery Data Editor and BigQuery Job User roles on the project, then run the sync again."
)

BILLING_NOT_ENABLED_DETAIL = (
    "Billing is not enabled on the Google Cloud project this destination writes to, and BigQuery's "
    "free tier does not allow the DML queries this sync runs. Enable billing on the project, then "
    "run the sync again."
)


class BigQueryDestinationConfigurationError(ValueError):
    """The destination's config cannot produce a valid BigQuery write."""


class UnrelatedTableExistsError(RuntimeError):
    """A sync would have overwritten, merged into or appended to a table it never created."""


def staging_table_name(ctx: DestinationRunContext) -> str:
    return f"{ctx.table_name}__ph_stage_{run_scope(ctx.run_uuid)}"


class BigQueryDestinationWriter:
    holds_sync_lock: ClassVar[bool] = False
    runs_post_load: ClassVar[bool] = False

    def __init__(self, ctx: DestinationRunContext) -> None:
        self._ctx = ctx
        config = ctx.config or {}
        self._dataset = config.get("dataset") or config.get("dataset_id") or ""
        self._project: str = config.get("project") or config.get("project_id") or ""

        self._validate_config()

    def _validate_config(self) -> None:
        """Reject a config that cannot write, before a batch is read.

        Left to fail later, a missing dataset fails inside a load job, hundreds of MiB into the
        batch, and reports itself as a table-reference error rather than as missing config.
        """
        if not self._dataset:
            raise BigQueryDestinationConfigurationError(
                f"Destination {self._ctx.destination_name} has no dataset. Add a dataset to the destination, "
                "then run the sync again."
            )

    @asynccontextmanager
    async def _open_client(self) -> AsyncIterator[BigQueryClient]:
        if self._ctx.integration_id is None:
            raise ValueError(f"Destination {self._ctx.destination_name} has no integration to connect with")
        async with open_bigquery_client(
            team_id=self._ctx.team_id,
            integration_id=self._ctx.integration_id,
            caller=CredentialsCaller.WAREHOUSE_SOURCES,
        ) as client:
            self._project = self._project or client.project_id
            yield client

    @contextmanager
    def _permission_errors_as_configuration_error(self) -> Iterator[None]:
        # Without this, both shapes read as transient and the run retries until it gives up.
        try:
            yield
        except BigQueryImpersonationDenied as err:
            raise DestinationConfigurationError(self._ctx.destination_name, IMPERSONATION_DENIED_DETAIL) from err
        except BigQueryPermissionDenied as err:
            raise DestinationConfigurationError(self._ctx.destination_name, MISSING_PERMISSION_DETAIL) from err
        except BigQueryBillingNotEnabled as err:
            raise DestinationConfigurationError(self._ctx.destination_name, BILLING_NOT_ENABLED_DETAIL) from err

    def _table_ref(self, table: str) -> TableReference:
        return TableReference(name=table, parents=(self._project, self._dataset))

    def _schema_label(self) -> str:
        return hash_label_value(self._ctx.schema_id)

    def _run_label(self) -> str:
        return hash_label_value(self._ctx.run_uuid)

    async def _owned_table(
        self, client: BigQueryClient, table_ref: TableReference, action: str
    ) -> BigQueryTable | None:
        """The table at `table_ref`, or None when it does not exist yet.

        Raises if it exists and was not created by this schema's sync, rather than silently
        truncating, merging into or appending to a table that predates this sync and merely
        happens to share the generated name.
        """
        existing = await client.get_table_if_exists(table_ref)
        if existing is None:
            return None
        if existing.labels.get(_OWNERSHIP_LABEL_KEY) != self._schema_label():
            raise UnrelatedTableExistsError(
                f"{table_ref} already exists and was not created by this sync; refusing to {action}."
            )
        return existing

    async def _claim_staging_table(self, client: BigQueryClient, staging_ref: TableReference) -> BigQueryTable | None:
        """The run UUID in the staging name lets a retry reclaim its table even if the label is missing."""
        staging = await client.get_table_if_exists(staging_ref)
        if staging is not None and staging.labels.get(_OWNERSHIP_LABEL_KEY) != self._schema_label():
            await client.update_table_labels(staging, {_OWNERSHIP_LABEL_KEY: self._schema_label()})
        return staging

    async def _create_owned_table(
        self, client: BigQueryClient, ref: TableReference, fields: tuple[BigQueryField, ...] = ()
    ) -> BigQueryTable:
        return await client.create_table(
            BigQueryTable(ref.name, fields, ref.parents, labels={_OWNERSHIP_LABEL_KEY: self._schema_label()}),
            exists_ok=False,
        )

    async def _mark_published(self, client: BigQueryClient, table: BigQueryTable | TableReference) -> None:
        await client.update_table_labels(
            table,
            {_OWNERSHIP_LABEL_KEY: self._schema_label(), _PUBLISHED_RUN_LABEL_KEY: self._run_label()},
        )

    async def _already_published(self, client: BigQueryClient, ctx: DestinationRunContext) -> bool:
        """Whether this run already copied its staging table over the live table."""
        if await client.get_table_if_exists(self._table_ref(staging_table_name(ctx))) is not None:
            return False

        live = await client.get_table_if_exists(self._table_ref(ctx.table_name))
        return live is not None and live.labels.get(_PUBLISHED_RUN_LABEL_KEY) == self._run_label()

    async def prepare_run(self, ctx: DestinationRunContext) -> None:
        with self._permission_errors_as_configuration_error():
            async with self._open_client() as client:
                await client.create_dataset(
                    DatasetReference(name=self._dataset, parents=(self._project,)), exists_ok=True
                )

    async def write_batch(
        self, batches: AsyncIterator[pa.RecordBatch], ctx: DestinationBatchContext
    ) -> BatchWriteOutcome:
        with self._permission_errors_as_configuration_error():
            async with self._open_client() as client:
                return await self._write_batch(client, batches, ctx)

    async def _write_batch(
        self, client: BigQueryClient, batches: AsyncIterator[pa.RecordBatch], ctx: DestinationBatchContext
    ) -> BatchWriteOutcome:
        if ctx.run.is_full_refresh and await self._already_published(client, ctx.run):
            # This run's staging table is gone and the live table carries this run's publish
            # label, so the run finished. Rebuilding a staging table from this one batch and
            # copying it over the live table would replace the whole table with it.
            return BatchWriteOutcome(rows_written=0, bytes_written=0)

        outcome = BatchWriteOutcome(rows_written=0, bytes_written=0)
        chunk = 0

        async for record_batch in batches:
            if record_batch.num_rows == 0:
                continue
            # Keep only one chunk per destination in memory while it uploads.
            outcome += await self._write_one(client, record_batch, ctx, chunk)
            chunk += 1

        return outcome

    async def _write_one(
        self, client: BigQueryClient, record_batch: pa.RecordBatch, ctx: DestinationBatchContext, chunk: int
    ) -> BatchWriteOutcome:
        run = ctx.run
        if run.is_full_refresh:
            return await self._write_full_refresh_chunk(client, record_batch, ctx, first_chunk=chunk == 0)
        if run.is_incremental and run.primary_keys:
            return await self._merge_chunk(client, record_batch, ctx, chunk)

        table = pa.Table.from_batches([record_batch])
        target_ref = self._table_ref(run.table_name)
        target = await self._owned_table(client, target_ref, "append to it")
        if target is None:
            target = await self._create_owned_table(client, target_ref)
        else:
            table = await self._align_to_target(client, table, target)

        return await self._load(client, target, table, "append")

    async def _write_full_refresh_chunk(
        self, client: BigQueryClient, record_batch: pa.RecordBatch, ctx: DestinationBatchContext, *, first_chunk: bool
    ) -> BatchWriteOutcome:
        """Append one chunk to the run's staging table, having cleared this batch's own rows.

        Every staged row carries the batch that wrote it, and the first chunk of a batch deletes
        the rows its previous attempt left. Without that, a re-applied batch appends a second
        copy of its rows: the consumer re-claims any batch whose outcome it could not confirm,
        and the staging table lives for the whole run, so nothing else removes them.
        """
        staging_ref = self._table_ref(staging_table_name(ctx.run))
        table = drop_null_columns(pa.Table.from_batches([stamp_batch_index(record_batch, ctx.batch_index)]))
        if first_chunk:
            staging = await self._claim_staging_table(client, staging_ref)
            # A failed first load leaves an empty table with no batch-index column or rows to delete.
            if staging is not None and staging.fields:
                await client.delete_rows(staging, column=BATCH_INDEX_COLUMN, value=ctx.batch_index)
        else:
            staging = await client.get_table(staging_ref)

        if staging is None:
            staging = await self._create_owned_table(client, staging_ref)
        else:
            # Only this run reads the staging table. It can widen an integer column if a later
            # batch contains a fraction; a live table must retain its existing schema.
            try:
                table = await self._align_to_target(client, table, staging, staging=True)
            except DestinationConfigurationError:
                # `abort_destinations` skips `abort_run` for a configuration error, on the
                # contract that one is raised before anything is staged. This one is raised
                # mid-run, after earlier batches already loaded into this staging table, so
                # without deleting it here it is never cleaned up and sits in the customer's
                # dataset under every run's own id, forever.
                await client.delete_table(staging, not_found_ok=True)
                raise

        return await self._load(client, staging, table, "append")

    async def _merge_chunk(
        self, client: BigQueryClient, record_batch: pa.RecordBatch, ctx: DestinationBatchContext, chunk: int
    ) -> BatchWriteOutcome:
        """Upsert one chunk on the primary keys, staging it in a scratch table first."""
        run = ctx.run
        primary_keys = list(run.primary_keys)
        # BigQuery rejects a `MERGE` whose source matches one target row more than once, and it
        # rejects it again on every retry.
        table = pa.Table.from_batches([await asyncio.to_thread(dedupe_merge_source, record_batch, primary_keys)])

        temp_ref = self._table_ref(f"{run.table_name}__ph_tmp_{run_scope(run.run_uuid, 8)}_{ctx.batch_index}_{chunk}")
        target_ref = self._table_ref(run.table_name)
        target = await self._owned_table(client, target_ref, "merge into it")
        if target is not None:
            table = await self._align_to_target(client, table, target)

        temp = await client.create_table(temp_ref, exists_ok=True)
        try:
            outcome = await self._load(client, temp, table, "overwrite")
            if target is None:
                # `MERGE` fails outright against a target that does not exist, and an
                # incremental schema is on `sync_type` "incremental" from its very first run,
                # so nothing else ever creates it. Take the schema BigQuery just derived for the
                # scratch table rather than mapping Arrow types a second time.
                temp = await client.get_table(temp)
                target = await self._create_owned_table(client, target_ref, temp.fields)
            else:
                await self._add_missing_columns(client, target, temp, table.column_names)

            await client.merge_tables(target, temp, columns=table.column_names, primary_keys=primary_keys)
        finally:
            await client.delete_table(temp, not_found_ok=True)

        return outcome

    async def _align_to_target(
        self,
        client: BigQueryClient,
        table: pa.Table,
        target: BigQueryTable,
        *,
        staging: bool = False,
    ) -> pa.Table:
        try:
            return await client.prepare_load(target, table, allow_widening=staging)
        except BigQueryColumnCastError as err:
            field_name = err.field.name
            target_type = err.field.type.sql_name
            if staging:
                detail = (
                    f"An earlier batch syncing {self._ctx.table_name} loaded the column {field_name} as "
                    f"{target_type}, but a later batch sent a value that cannot convert to {target_type}. Fix "
                    f"the source so {field_name} sends one type for the whole sync, then run the sync again."
                )
            else:
                detail = (
                    f"The column {field_name} in {target} is {target_type}, "
                    f"but this sync sent values that cannot convert to {target_type}. Change the column type "
                    "in BigQuery to match the source, then run the sync again."
                )

            raise DestinationConfigurationError(self._ctx.destination_name, detail) from err

    async def _add_missing_columns(
        self,
        client: BigQueryClient,
        target: BigQueryTable,
        temp: BigQueryTable,
        column_names: list[str],
    ) -> None:
        """A merge cannot introduce columns. Fetch their inferred types only when the chunk adds one."""
        existing = {field.name for field in target}
        if all(name in existing for name in column_names):
            return

        scratch = await client.get_table(temp)
        additions = [field for field in scratch if field.name not in existing]
        await client.add_columns(target, additions)

    async def _load(
        self, client: BigQueryClient, table: BigQueryTable, data: pa.Table, disposition: WriteDisposition
    ) -> BatchWriteOutcome:
        receipt = await client.load_arrow(data, table, write_disposition=disposition, infer_schema=True)
        return BatchWriteOutcome(rows_written=receipt.rows_loaded, bytes_written=receipt.bytes_uploaded)

    async def finalize_run(self, ctx: DestinationRunContext) -> None:
        """Copy a completed full refresh over the live table. Idempotent: no staging table means done."""
        if not ctx.is_full_refresh:
            return

        with self._permission_errors_as_configuration_error():
            async with self._open_client() as client:
                staging_ref = self._table_ref(staging_table_name(ctx))
                # No staging table means an earlier attempt already published. Anything else
                # has to propagate: swallowing it would leave the live table on stale data
                # and complete the run anyway.
                staging = await client.get_table_if_exists(staging_ref)
                if staging is None:
                    return
                target_ref = self._table_ref(ctx.table_name)
                # The live table could have appeared or lost its ownership label since write_batch.
                existing = await self._owned_table(
                    client, target_ref, "replace it with the full refresh's staging table"
                )
                target = existing if existing is not None else target_ref
                # The batch index belongs only to staging and must not be published.
                await client.drop_column(staging, BATCH_INDEX_COLUMN)
                await client.copy_table(staging, target, write_disposition="overwrite")
                # Stamp the run that published so a redelivered final batch cannot replace the whole table.
                await self._mark_published(client, target)
                await client.delete_table(staging, not_found_ok=True)

    async def abort_run(self, ctx: DestinationRunContext) -> None:
        if not ctx.is_full_refresh:
            return

        try:
            async with self._open_client() as client:
                await client.delete_table(self._table_ref(staging_table_name(ctx)), not_found_ok=True)
        except Exception:
            pass
