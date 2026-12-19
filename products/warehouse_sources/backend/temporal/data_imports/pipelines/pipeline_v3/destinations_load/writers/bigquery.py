"""Delivering a run's batches to BigQuery.

BigQuery loads Arrow natively, so batches are loaded as parquet rather than turned into INSERT
statements. The shape is otherwise the same as the other SQL destinations:

- A full refresh loads into a per-run staging table and copies it over the live table on the
  final batch. `WRITE_TRUNCATE` on a copy job is atomic, so readers never see a partial run.
- An incremental run loads the batch into a temporary table and runs `MERGE` on the schema's
  primary keys, which is what makes re-applying a batch harmless.
"""

from __future__ import annotations

import io
import hashlib
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import ClassVar

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from asgiref.sync import async_to_sync, sync_to_async
from google.api_core.exceptions import Forbidden, NotFound
from google.cloud import bigquery

from posthog.models.integration.google_cloud import GoogleCloudServiceAccountIntegration

from products.batch_exports.backend.facade.destinations.bigquery import (
    BigQueryClient,
    verify_impersonated_service_account_ownership,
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

CUSTOM_QUOTA_EXCEEDED_DETAIL = (
    "Your Google Cloud project used up its custom daily BigQuery query quota. Raise the quota in "
    "the Google Cloud console, then run the sync again."
)


# The Arrow type that loads into each BigQuery column type. A merge chunk whose column loads as a
# different type is cast to it first, because a `MERGE` does not convert a STRING into an INT64.
_ARROW_TYPE_FOR_BIGQUERY_TYPE: dict[str, pa.DataType] = {
    "INT64": pa.int64(),
    "FLOAT64": pa.float64(),
    "BOOL": pa.bool_(),
    "STRING": pa.string(),
    "DATE": pa.date32(),
    "TIME": pa.time64("us"),
    "DATETIME": pa.timestamp("us"),
    "TIMESTAMP": pa.timestamp("us", tz="UTC"),
}

# `SchemaField.field_type` can report the legacy SQL names.
_STANDARD_BIGQUERY_TYPE = {"INTEGER": "INT64", "FLOAT": "FLOAT64", "BOOLEAN": "BOOL"}


def _bigquery_type_of(arrow_type: pa.DataType) -> str | None:
    """The BigQuery type that schema autodetect gives a parquet column of this Arrow type."""
    if pa.types.is_integer(arrow_type):
        return "INT64"
    if pa.types.is_floating(arrow_type):
        return "FLOAT64"
    if pa.types.is_boolean(arrow_type):
        return "BOOL"
    if pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type):
        return "STRING"
    if pa.types.is_date(arrow_type):
        return "DATE"
    if pa.types.is_time(arrow_type):
        return "TIME"
    if pa.types.is_timestamp(arrow_type):
        return "TIMESTAMP" if arrow_type.tz else "DATETIME"
    return None


def _drop_null_columns(table: pa.Table) -> pa.Table:
    """Drop every column this chunk carries with no values at all.

    Autodetect fixes a column's type from whichever chunk first loads it, and
    `ALLOW_FIELD_ADDITION` only adds a column the target lacks — it never changes the type the
    target already settled on. Loading a null-typed column (every value absent in this chunk)
    would lock in whatever autodetect guesses for null, usually STRING, before a later chunk's
    real values ever reach it. Dropping it here instead defers its creation to the first chunk
    that actually has a value, so it is published as that value's real type.
    """
    keep = [i for i, field in enumerate(table.schema) if not pa.types.is_null(field.type)]
    return table if len(keep) == len(table.schema) else table.select(keep)


# Safe numeric widenings BigQuery's `ALTER COLUMN ... SET DATA TYPE` accepts. Only used for the
# staging path; see `_align_to_target`.
_SAFE_WIDENING: dict[str, tuple[str, ...]] = {
    "INT64": ("NUMERIC", "BIGNUMERIC", "FLOAT64"),
    "NUMERIC": ("BIGNUMERIC", "FLOAT64"),
}


def _ddl_type(field: bigquery.SchemaField) -> str:
    """The DDL type declaration an `ALTER TABLE ADD COLUMN` needs for this field.

    `field.field_type` alone is only the element type: a `REPEATED` field needs `ARRAY<...>`
    around it, and a `RECORD`/`STRUCT` field needs its subfields spelled out, recursively for a
    nested struct or a struct inside an array.
    """
    base = (
        f"STRUCT<{', '.join(f'{_backtick(sub.name)} {_ddl_type(sub)}' for sub in field.fields)}>"
        if field.field_type in ("RECORD", "STRUCT")
        # DDL only accepts the standard SQL type names: FLOAT has no DDL alias, unlike INTEGER
        # (INT64) and BOOLEAN (BOOL), so an unmapped FLOAT fails the ALTER TABLE outright.
        else _STANDARD_BIGQUERY_TYPE.get(field.field_type, field.field_type)
    )
    return f"ARRAY<{base}>" if field.mode == "REPEATED" else base


class BigQueryDestinationConfigurationError(ValueError):
    """The destination's config cannot produce a valid BigQuery write."""


class UnrelatedTableExistsError(RuntimeError):
    """A sync would have overwritten, merged into or appended to a table it never created."""


def _is_impersonation_denied(err: Exception) -> bool:
    """Whether Google refused to mint a token for the service account PostHog impersonates.

    The refusal comes lazily, on the first request that needs a token. Over REST it is a
    `RefreshError`, and over gRPC the auth plugin's failure reaches the caller as a 503, so the
    wording is all the two shapes share. Same match as the BigQuery source's validation.
    """
    message = str(err)
    return "iam.serviceAccounts.getAccessToken" in message and "denied" in message


def _is_missing_permission(err: Exception) -> bool:
    """Whether Google rejected the request outright for a missing IAM permission.

    e.g. "Access Denied: Project <id>: User does not have bigquery.datasets.create permission
    ...". Distinct from BigQuery's rate-limit and quota-exceeded 403s, also raised as `Forbidden`,
    which recover on their own and must stay retryable.
    """
    if not isinstance(err, Forbidden):
        return False
    message = str(err)
    return "does not have" in message and "permission" in message


def _is_billing_not_enabled(err: Exception) -> bool:
    """Whether Google refused a DML query because the project has no billing account.

    e.g. "... 403 Billing has not been enabled for this project. ...; reason: billingNotEnabled,
    ...". A free-tier project never gains the right to run DML on its own, so unlike a
    quota-exceeded 403 this never recovers without the customer attaching a billing account.
    """
    return isinstance(err, Forbidden) and "reason: billingNotEnabled" in str(err)


def _is_custom_quota_exceeded(err: Exception) -> bool:
    """Whether a query hit a custom query quota that the project's administrator set.

    e.g. "403 Custom quota exceeded: Your usage exceeded the custom quota for QueryUsagePerDay,
    which is set by your administrator. ...". The quota resets once a day, so a retry within the
    run hits it again. Only this wording: the other quota and rate-limit 403s stay retryable.
    """
    return isinstance(err, Forbidden) and "Custom quota exceeded" in str(err)


def staging_table_name(ctx: DestinationRunContext) -> str:
    return f"{ctx.table_name}__ph_stage_{run_scope(ctx.run_uuid)}"


def _backtick(name: str) -> str:
    # BigQuery quoted identifiers cannot contain a backtick at all (there is no escape
    # sequence for one inside backticks), so a name carrying one is rejected rather than
    # silently stripped, which could otherwise let two differently-named source columns
    # collide on the same destination column.
    if "`" in name:
        raise ValueError(f"BigQuery identifier {name!r} cannot contain a backtick")
    return f"`{name}`"


class BigQueryDestinationWriter:
    holds_sync_lock: ClassVar[bool] = False
    runs_post_load: ClassVar[bool] = False

    def __init__(self, ctx: DestinationRunContext) -> None:
        self._ctx = ctx
        config = ctx.config or {}
        self._dataset = config.get("dataset") or config.get("dataset_id") or ""
        self._client: bigquery.Client | None = None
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

    def _get_client(self) -> bigquery.Client:
        """The underlying BigQuery client, resolved the way the batch export resolves it.

        `from_service_account_integration` also covers the case where the integration holds no
        key and PostHog impersonates the service account instead, which hand-building the
        credentials from `sensitive_config` does not.
        """
        if self._client is not None:
            return self._client

        if self._ctx.integration_id is None:
            raise ValueError(f"Destination {self._ctx.destination_name} has no integration to connect with")

        from posthog.integrations import IntegrationManager  # noqa: PLC0415 — avoids a model import cycle

        integration = IntegrationManager.google_cloud_service_account.credentials.get(
            self._ctx.team_id, self._ctx.integration_id
        )
        google_cloud_integration = GoogleCloudServiceAccountIntegration(integration)
        if not google_cloud_integration.has_key():
            # Keyless means PostHog impersonates the team's service account instead of holding
            # its credentials. Confirm the team actually owns that account first — otherwise a
            # team that merely knows another org's service account email could have PostHog
            # impersonate it, the confused-deputy problem batch exports guards against at the
            # same call site.
            async_to_sync(verify_impersonated_service_account_ownership)(
                google_cloud_integration.service_account_email, self._ctx.team_id
            )
        client = BigQueryClient.from_service_account_integration(google_cloud_integration)

        self._client = client.sync_client
        self._project = self._project or self._client.project or ""
        return self._client

    @contextmanager
    def _permission_errors_as_configuration_error(self) -> Iterator[None]:
        # Without this, both shapes read as transient and the run retries until it gives up.
        try:
            yield
        except Exception as err:
            if _is_impersonation_denied(err):
                raise DestinationConfigurationError(self._ctx.destination_name, IMPERSONATION_DENIED_DETAIL) from err
            if _is_missing_permission(err):
                raise DestinationConfigurationError(self._ctx.destination_name, MISSING_PERMISSION_DETAIL) from err
            if _is_billing_not_enabled(err):
                raise DestinationConfigurationError(self._ctx.destination_name, BILLING_NOT_ENABLED_DETAIL) from err
            if _is_custom_quota_exceeded(err):
                raise DestinationConfigurationError(self._ctx.destination_name, CUSTOM_QUOTA_EXCEEDED_DETAIL) from err
            raise

    def _table_ref(self, table: str) -> str:
        return f"{self._project}.{self._dataset}.{table}"

    def _quoted_table(self, table: str) -> str:
        return _backtick(self._table_ref(table))

    def _schema_label(self) -> str:
        # BigQuery labels only allow lowercase letters, digits, underscores and dashes, at most
        # 63 bytes, and `schema_id` carries no such guarantee. Hashing sidesteps that validation
        # entirely while staying specific to the schema that owns the table. A hex digest is
        # already within the allowed character set, but a sha256 one is 64 characters long — one
        # over the limit — so it is truncated; 63 hex characters carries far more than enough
        # entropy left to stay collision-free for this many schemas.
        return hashlib.sha256(self._ctx.schema_id.encode()).hexdigest()[:63]

    def _run_label(self) -> str:
        # Hashed for the same reason as `_schema_label`: `run_uuid` carries no guarantee that it
        # only holds characters a BigQuery label value accepts.
        return hashlib.sha256(self._ctx.run_uuid.encode()).hexdigest()[:63]

    def _owned_table(self, client: bigquery.Client, table_ref: str, action: str) -> bigquery.Table | None:
        """The table at `table_ref`, or None when it does not exist yet.

        Raises if it exists and was not created by this schema's sync, rather than silently
        truncating, merging into or appending to a table that predates this sync and merely
        happens to share the generated name.
        """
        try:
            existing = client.get_table(table_ref)
        except NotFound:
            return None
        if (existing.labels or {}).get(_OWNERSHIP_LABEL_KEY) != self._schema_label():
            raise UnrelatedTableExistsError(
                f"{table_ref} already exists and was not created by this sync; refusing to {action}."
            )
        return existing

    def _check_owned_or_absent(self, client: bigquery.Client, table_ref: str, action: str) -> bool:
        """Whether `table_ref` does not exist yet. Raises like `_owned_table`."""
        return self._owned_table(client, table_ref, action) is None

    def _claim_staging_table(self, client: bigquery.Client, staging_ref: str) -> bool:
        """Whether `staging_ref` does not exist yet, claiming it as this run's own otherwise.

        Unlike `_owned_table`, a staging table never needs the foreign-table guard: its name
        embeds this run's own run_uuid, so nothing but an earlier attempt of this exact run
        could have produced it. `_write_full_refresh_chunk` labels a newly created staging
        table only after loading the first chunk into it, so a crash or a dropped connection
        in between leaves the table unlabeled; without this, the next attempt would read that
        gap as a foreign table and refuse to ever reuse its own staging table again.
        """
        try:
            client.get_table(staging_ref)
        except NotFound:
            return True
        self._mark_owned(client, staging_ref)
        return False

    def _set_labels(self, client: bigquery.Client, table_ref: str, labels: dict[str, str]) -> None:
        existing = client.get_table(table_ref)
        existing.labels = {**(existing.labels or {}), **labels}
        client.update_table(existing, ["labels"])

    def _mark_owned(self, client: bigquery.Client, table_ref: str) -> None:
        self._set_labels(client, table_ref, {_OWNERSHIP_LABEL_KEY: self._schema_label()})

    def _mark_published(self, client: bigquery.Client, table_ref: str) -> None:
        self._set_labels(
            client,
            table_ref,
            {_OWNERSHIP_LABEL_KEY: self._schema_label(), _PUBLISHED_RUN_LABEL_KEY: self._run_label()},
        )

    def _already_published(self, ctx: DestinationRunContext) -> bool:
        """Whether this run already copied its staging table over the live table."""
        client = self._get_client()
        try:
            client.get_table(self._table_ref(staging_table_name(ctx)))
        except NotFound:
            pass
        else:
            return False

        try:
            live = client.get_table(self._table_ref(ctx.table_name))
        except NotFound:
            return False
        return (live.labels or {}).get(_PUBLISHED_RUN_LABEL_KEY) == self._run_label()

    async def prepare_run(self, ctx: DestinationRunContext) -> None:
        def ensure_dataset() -> None:
            client = self._get_client()
            client.create_dataset(f"{self._project}.{self._dataset}", exists_ok=True)

        with self._permission_errors_as_configuration_error():
            await sync_to_async(ensure_dataset, thread_sensitive=False)()

    async def write_batch(
        self, batches: AsyncIterator[pa.RecordBatch], ctx: DestinationBatchContext
    ) -> BatchWriteOutcome:
        with self._permission_errors_as_configuration_error():
            return await self._write_batch(batches, ctx)

    async def _write_batch(
        self, batches: AsyncIterator[pa.RecordBatch], ctx: DestinationBatchContext
    ) -> BatchWriteOutcome:
        if ctx.run.is_full_refresh and await sync_to_async(self._already_published, thread_sensitive=False)(ctx.run):
            # This run's staging table is gone and the live table carries this run's publish
            # label, so the run finished. Rebuilding a staging table from this one batch and
            # copying it over the live table would replace the whole table with it.
            return BatchWriteOutcome(rows_written=0, bytes_written=0)

        outcome = BatchWriteOutcome(rows_written=0, bytes_written=0)
        chunk = 0

        async for record_batch in batches:
            if record_batch.num_rows == 0:
                continue
            # One load job per record batch. Collecting the whole staged batch first would hold
            # ~200 MiB of Arrow plus its parquet copy in memory, per destination.
            outcome += await self._write_one(record_batch, ctx, chunk)
            chunk += 1

        return outcome

    async def _write_one(
        self, record_batch: pa.RecordBatch, ctx: DestinationBatchContext, chunk: int
    ) -> BatchWriteOutcome:
        run = ctx.run
        full_refresh = run.is_full_refresh
        is_first_chunk = chunk == 0

        def write() -> BatchWriteOutcome:
            client = self._get_client()

            if full_refresh:
                return self._write_full_refresh_chunk(client, record_batch, ctx, first_chunk=is_first_chunk)

            if run.is_incremental and run.primary_keys:
                return self._merge_chunk(client, record_batch, ctx, chunk)

            # pq.write_table needs a Table, and one record batch is one load job.
            table = pa.Table.from_batches([record_batch])
            target_ref = self._table_ref(run.table_name)
            target = self._owned_table(client, target_ref, "append to it")
            if target is not None:
                # `ALLOW_FIELD_ADDITION` only covers a column the target lacks; it does not let
                # a load job widen a column's existing type, so a batch sending a wider type
                # than the target already has (e.g. a count turning into a fraction) fails the
                # load outright on every retry without this.
                table = self._align_to_target(client, table, target, target_ref)
            bytes_written = self._load(client, run.table_name, table, bigquery.WriteDisposition.WRITE_APPEND)
            if target is None:
                self._mark_owned(client, target_ref)
            return BatchWriteOutcome(rows_written=table.num_rows, bytes_written=bytes_written)

        return await sync_to_async(write, thread_sensitive=False)()

    def _write_full_refresh_chunk(
        self, client: bigquery.Client, record_batch: pa.RecordBatch, ctx: DestinationBatchContext, *, first_chunk: bool
    ) -> BatchWriteOutcome:
        """Append one chunk to the run's staging table, having cleared this batch's own rows.

        Every staged row carries the batch that wrote it, and the first chunk of a batch deletes
        the rows its previous attempt left. Without that, a re-applied batch appends a second
        copy of its rows: the consumer re-claims any batch whose outcome it could not confirm,
        and the staging table lives for the whole run, so nothing else removes them.
        """
        staging = staging_table_name(ctx.run)
        staging_ref = self._table_ref(staging)
        table = _drop_null_columns(pa.Table.from_batches([stamp_batch_index(record_batch, ctx.batch_index)]))
        staging_absent = False

        if first_chunk:
            staging_absent = self._claim_staging_table(client, staging_ref)
            if not staging_absent:
                self._delete_batch_rows(client, staging, ctx.batch_index)

        if not staging_absent:
            # The staging table spans the whole run, so every batch past the first lands here
            # with a schema BigQuery already fixed from an earlier one. `ALLOW_FIELD_ADDITION`
            # only covers a column new to this chunk; it does not let a column the table already
            # has load as a different type (e.g. an integer column widening to a fraction),
            # which fails the load outright on every retry without this.
            try:
                table = self._align_to_target(client, table, client.get_table(staging_ref), staging_ref, staging=True)
            except DestinationConfigurationError:
                # `abort_destinations` skips `abort_run` for a configuration error, on the
                # contract that one is raised before anything is staged. This one is raised
                # mid-run, after earlier batches already loaded into this staging table, so
                # without deleting it here it is never cleaned up and sits in the customer's
                # dataset under every run's own id, forever.
                client.delete_table(staging_ref, not_found_ok=True)
                raise

        bytes_written = self._load(client, staging, table, bigquery.WriteDisposition.WRITE_APPEND)
        if first_chunk and staging_absent:
            self._mark_owned(client, staging_ref)
        return BatchWriteOutcome(rows_written=table.num_rows, bytes_written=bytes_written)

    def _delete_batch_rows(self, client: bigquery.Client, table: str, batch_index: int) -> None:
        client.query(
            f"DELETE FROM {self._quoted_table(table)} WHERE {_backtick(BATCH_INDEX_COLUMN)} = {int(batch_index)}"
        ).result()

    def _merge_chunk(
        self, client: bigquery.Client, record_batch: pa.RecordBatch, ctx: DestinationBatchContext, chunk: int
    ) -> BatchWriteOutcome:
        """Upsert one chunk on the primary keys, staging it in a scratch table first."""
        run = ctx.run
        primary_keys = list(run.primary_keys)
        # BigQuery rejects a `MERGE` whose source matches one target row more than once, and it
        # rejects it again on every retry.
        table = pa.Table.from_batches([dedupe_merge_source(record_batch, primary_keys)])

        temp = f"{run.table_name}__ph_tmp_{run_scope(run.run_uuid, 8)}_{ctx.batch_index}_{chunk}"
        target_ref = self._table_ref(run.table_name)
        target = self._owned_table(client, target_ref, "merge into it")
        if target is not None:
            table = self._align_to_target(client, table, target, target_ref)

        bytes_written = self._load(client, temp, table, bigquery.WriteDisposition.WRITE_TRUNCATE)
        try:
            if target is None:
                # `MERGE` fails outright against a target that does not exist, and an
                # incremental schema is on `sync_type` "incremental" from its very first run,
                # so nothing else ever creates it. Take the schema BigQuery just derived for the
                # scratch table rather than mapping Arrow types a second time.
                self._create_like(client, target_ref, temp)
                self._mark_owned(client, target_ref)
            else:
                self._evolve_table(client, target_ref, target.schema, temp, list(table.schema.names))
            self._merge(client, run.table_name, temp, list(table.schema.names), primary_keys)
        finally:
            client.delete_table(self._table_ref(temp), not_found_ok=True)
        return BatchWriteOutcome(rows_written=table.num_rows, bytes_written=bytes_written)

    def _align_to_target(
        self,
        client: bigquery.Client,
        table: pa.Table,
        target: bigquery.Table,
        target_ref: str,
        *,
        staging: bool = False,
    ) -> pa.Table:
        """Cast each column to the type `target` already holds it as.

        `target` is the live table for the append and merge paths, and the run's own staging
        table for a full refresh. Either way it takes its types from data this chunk does not
        carry, so upstream can send a column as a different type than it already settled on,
        and without the cast the load fails on every retry. For the staging path, a numeric
        column the incoming value only widens (e.g. an integer column that later sends a
        fraction) widens the staging table's own column instead, since nothing outside this run
        reads it yet. A value that cannot convert or widen is a configuration error: a
        live-table mismatch needs a change to the live table, and a staging-table mismatch needs
        the source to send one type for the column for the whole run, since the staging table is
        rebuilt fresh on the next run either way.
        """
        for field in target.schema:
            if field.name not in table.schema.names or field.mode == "REPEATED":
                continue
            target_type = _STANDARD_BIGQUERY_TYPE.get(field.field_type, field.field_type)
            index = table.schema.get_field_index(field.name)
            column = table.column(index)
            incoming_type = _bigquery_type_of(column.type)
            if incoming_type == target_type:
                continue
            if staging and incoming_type in _SAFE_WIDENING.get(target_type, ()):
                client.query(
                    f"ALTER TABLE {_backtick(target_ref)} ALTER COLUMN {_backtick(field.name)} "
                    f"SET DATA TYPE {incoming_type}"
                ).result()
                continue
            arrow_type = _ARROW_TYPE_FOR_BIGQUERY_TYPE.get(target_type)
            if arrow_type is None:
                continue
            try:
                cast = pc.cast(column, arrow_type)
                # `safe` casting still lets any nonzero number through to BOOL as `true`, because
                # Arrow does not treat that as a loss of precision the way it does a fractional
                # float truncated to an int. Casting back and comparing catches it the same way a
                # retry against the live table would have, instead of silently losing the number.
                if arrow_type == pa.bool_() and not column.equals(pc.cast(cast, column.type)):
                    raise pa.ArrowInvalid(f"{field.name} holds a value other than 0 or 1")
            except pa.ArrowException as err:
                if staging:
                    detail = (
                        f"An earlier batch syncing {self._ctx.table_name} loaded the column {field.name} as "
                        f"{target_type}, but a later batch sent a value that cannot convert to {target_type}. Fix "
                        f"the source so {field.name} sends one type for the whole sync, then run the sync again."
                    )
                else:
                    detail = (
                        f"The column {field.name} in {self._table_ref(self._ctx.table_name)} is {target_type}, "
                        f"but this sync sent values that cannot convert to {target_type}. Change the column type "
                        "in BigQuery to match the source, then run the sync again."
                    )
                raise DestinationConfigurationError(self._ctx.destination_name, detail) from err
            table = table.set_column(index, pa.field(field.name, arrow_type), cast)
        return table

    def _evolve_table(
        self,
        client: bigquery.Client,
        target_ref: str,
        target_schema: list[bigquery.SchemaField],
        temp: str,
        column_names: list[str],
    ) -> None:
        """Add columns the source chunk has grown, before `MERGE` can reference them.

        Unlike `_load`'s `ALLOW_FIELD_ADDITION` on the plain-append path, `MERGE` does not
        evolve the target's schema on its own, so a column new to this chunk needs adding to
        the target first — otherwise the `MERGE` fails referencing a column T does not have.
        Additive only, same as the other SQL writers' `_evolve_table`. Skips the extra
        `get_table` call for the scratch table's schema when the chunk carries no column the
        target lacks, which is the common case on an incremental sync's steady-state batches.
        """
        existing = {field.name for field in target_schema}
        if all(name in existing for name in column_names):
            return
        additions = [field for field in client.get_table(self._table_ref(temp)).schema if field.name not in existing]
        if not additions:
            return
        clauses = ", ".join(f"ADD COLUMN IF NOT EXISTS {_backtick(f.name)} {_ddl_type(f)}" for f in additions)
        client.query(f"ALTER TABLE {_backtick(target_ref)} {clauses}").result()

    def _create_like(self, client: bigquery.Client, table_ref: str, model: str) -> None:
        """Create an empty table carrying another table's schema."""
        client.create_table(bigquery.Table(table_ref, schema=client.get_table(self._table_ref(model)).schema))

    def _load(self, client: bigquery.Client, table: str, data: pa.Table, disposition: str) -> int:
        """Load an Arrow table as parquet, letting BigQuery derive and evolve the schema.

        Returns the size of the parquet file uploaded, which is the egress for the load.
        """
        buffer = io.BytesIO()
        pq.write_table(data, buffer)
        buffer.seek(0)
        file_size = buffer.getbuffer().nbytes
        job_config = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.PARQUET,
            write_disposition=disposition,
            autodetect=True,
            # Without this, autodetect only ever offers NUMERIC (precision 38, scale 9) for a
            # parquet decimal column, and a source decimal wider than that — a decimal128 with a
            # scale above 9 is a common shape — fails the load outright instead of landing as
            # BIGNUMERIC.
            decimal_target_types=[
                bigquery.enums.DecimalTargetType.NUMERIC,
                bigquery.enums.DecimalTargetType.BIGNUMERIC,
            ],
        )
        if disposition == bigquery.WriteDisposition.WRITE_APPEND:
            # Additive evolution: a column the source grew is added rather than rejected.
            # BigQuery rejects this option on a truncating load, which replaces the schema
            # outright and so has nothing to evolve.
            job_config.schema_update_options = [bigquery.SchemaUpdateOption.ALLOW_FIELD_ADDITION]
        client.load_table_from_file(buffer, self._table_ref(table), job_config=job_config).result()
        return file_size

    def _merge(
        self, client: bigquery.Client, target: str, source: str, column_names: list[str], primary_keys: list[str]
    ) -> None:
        on_clause = " AND ".join(f"T.{_backtick(k)} = S.{_backtick(k)}" for k in primary_keys)
        updates = ", ".join(f"T.{_backtick(c)} = S.{_backtick(c)}" for c in column_names if c not in primary_keys)
        columns = ", ".join(_backtick(c) for c in column_names)
        values = ", ".join(f"S.{_backtick(c)}" for c in column_names)
        update_clause = f"WHEN MATCHED THEN UPDATE SET {updates} " if updates else ""
        client.query(
            f"MERGE {self._quoted_table(target)} T USING {self._quoted_table(source)} S ON {on_clause} "
            f"{update_clause}"
            f"WHEN NOT MATCHED THEN INSERT ({columns}) VALUES ({values})"
        ).result()

    async def finalize_run(self, ctx: DestinationRunContext) -> None:
        """Copy a completed full refresh over the live table. Idempotent: no staging table means done."""
        if not ctx.is_full_refresh:
            return

        def publish() -> None:
            client = self._get_client()
            staging = staging_table_name(ctx)
            try:
                client.get_table(self._table_ref(staging))
            except NotFound:
                # No staging table means an earlier attempt already published. Anything else
                # has to propagate: swallowing it would leave the live table on stale data
                # and complete the run anyway.
                return
            target_ref = self._table_ref(ctx.table_name)
            # The live table predates this run when it exists at all, so this is the one check
            # that cannot be skipped on the strength of `write_batch`'s: a table sharing the
            # generated name could have appeared, or lost its label, between the two calls.
            self._check_owned_or_absent(client, target_ref, "replace it with the full refresh's staging table")
            # The batch-index column belongs to the staging table's own bookkeeping, so it is
            # dropped before the copy rather than published as part of the synced table.
            client.query(
                f"ALTER TABLE {self._quoted_table(staging)} DROP COLUMN IF EXISTS {_backtick(BATCH_INDEX_COLUMN)}"
            ).result()
            client.copy_table(
                self._table_ref(staging),
                target_ref,
                job_config=bigquery.CopyJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
            ).result()
            # Stamp the run that published, so a redelivery of the final batch can tell "already
            # published" from "never started" and refuse to rebuild the table.
            self._mark_published(client, target_ref)
            client.delete_table(self._table_ref(staging), not_found_ok=True)

        with self._permission_errors_as_configuration_error():
            await sync_to_async(publish, thread_sensitive=False)()

    async def abort_run(self, ctx: DestinationRunContext) -> None:
        # No `self._client is None` guard: `abort_destinations` builds a fresh writer for this
        # call, so the client is always unset here and the cleanup would never run.
        if not ctx.is_full_refresh:
            return

        def drop() -> None:
            try:
                self._get_client().delete_table(self._table_ref(staging_table_name(ctx)), not_found_ok=True)
            except Exception:
                pass

        await sync_to_async(drop, thread_sensitive=False)()
