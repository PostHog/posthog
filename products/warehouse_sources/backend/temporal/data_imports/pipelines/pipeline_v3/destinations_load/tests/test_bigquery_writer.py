import io
import decimal
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace

import pytest
from unittest.mock import AsyncMock, Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq
from google.api_core.exceptions import BadRequest
from google.cloud import bigquery
from parameterized import parameterized

from posthog.credentials_service.callers import CredentialsCaller
from posthog.integrations.testing import fake_integrations_backend

from products.warehouse_destinations.backend.facade.api import open_bigquery_client
from products.warehouse_destinations.backend.facade.contracts import TableReference
from products.warehouse_destinations.backend.facade.destinations.bigquery import (
    BigQueryBillingNotEnabled,
    BigQueryClient,
    BigQueryError,
    BigQueryImpersonationDenied,
    BigQueryPermissionDenied,
    BigQueryTable,
)
from products.warehouse_sources.backend.temporal.data_imports.destinations.contracts import (
    BatchWriteOutcome,
    DestinationBatchContext,
    DestinationRunContext,
)
from products.warehouse_sources.backend.temporal.data_imports.destinations.registry import resolve_destination_writer
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.builtin_writers import (
    ensure_builtin_destination_writers_registered,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.errors import (
    DestinationConfigurationError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.tests.fake_bigquery import (
    FakeBigQueryClient,
    MergeMultiMatchError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.writers.bigquery import (
    _OWNERSHIP_LABEL_KEY,
    BigQueryDestinationConfigurationError,
    BigQueryDestinationWriter,
    UnrelatedTableExistsError,
    staging_table_name,
)

CHARGES = TableReference("charges", ("proj", "dataset"))


def _ctx(
    schema_id: str = "schema",
    sync_type: str = "full_refresh",
    primary_keys: tuple[str, ...] = (),
    run_uuid: str = "run-a1",
) -> DestinationRunContext:
    return DestinationRunContext(
        team_id=1,
        schema_id=schema_id,
        source_id="source",
        job_id="job",
        run_uuid=run_uuid,
        destination_id="destination",
        destination_type="BigQuery",
        destination_name="test bigquery",
        table_name="charges",
        sync_type=sync_type,
        primary_keys=primary_keys,
        config={"project": "proj", "dataset": "dataset"},
    )


def _table(labels: dict[str, str] | None = None) -> BigQueryTable:
    return BigQueryTable(CHARGES.name, (), CHARGES.parents, labels=labels)


@contextmanager
def _use_test_sdk(sdk: FakeBigQueryClient, team_id: int) -> Iterator[int]:
    with (
        fake_integrations_backend() as integrations,
        patch("google.oauth2.service_account.Credentials.from_service_account_info"),
        patch("google.cloud.bigquery.Client", return_value=sdk),
    ):
        integration = integrations.seed(
            team_id=team_id,
            kind="google-cloud-service-account",
            external_id="warehouse@example.com",
            config={"project_id": sdk.project, "service_account_email": "warehouse@example.com"},
            sensitive_config={
                "private_key": "test-key",
                "private_key_id": "test",
                "token_uri": "https://oauth2.googleapis.com/token",
            },
        )
        yield integration.id


class LocalBigQueryWriter(BigQueryDestinationWriter):
    """Points the writer at an in-memory BigQuery instead of a customer's project."""

    def __init__(self, ctx: DestinationRunContext, client: FakeBigQueryClient) -> None:
        super().__init__(ctx)
        self._fake = client

    @asynccontextmanager
    async def _open_client(self) -> AsyncIterator[BigQueryClient]:
        with _use_test_sdk(self._fake, self._ctx.team_id) as integration_id:
            async with open_bigquery_client(
                team_id=self._ctx.team_id, integration_id=integration_id, caller=CredentialsCaller.WAREHOUSE_SOURCES
            ) as client:
                yield client


async def _batches(*record_batches: pa.RecordBatch) -> AsyncIterator[pa.RecordBatch]:
    for batch in record_batches:
        yield batch


def _rows(ids: list[int], names: list[str]) -> pa.RecordBatch:
    return pa.RecordBatch.from_pydict({"id": ids, "name": names})


def _parquet(batch: pa.RecordBatch) -> io.BytesIO:
    buffer = io.BytesIO()
    pq.write_table(pa.Table.from_batches([batch]), buffer)
    buffer.seek(0)
    return buffer


def _read(client: FakeBigQueryClient, table: str = "charges") -> list[tuple]:
    rows = client.tables[f"proj.dataset.{table}"].rows
    return sorted((row["id"], row["name"]) for row in rows)


async def _deliver(
    writer: BigQueryDestinationWriter,
    ctx: DestinationRunContext,
    batch: pa.RecordBatch,
    batch_index: int,
    *,
    is_final: bool = False,
) -> BatchWriteOutcome:
    await writer.prepare_run(ctx)
    outcome = await writer.write_batch(
        _batches(batch), DestinationBatchContext(run=ctx, batch_index=batch_index, is_final_batch=is_final)
    )
    if is_final:
        await writer.finalize_run(ctx)

    return outcome


@pytest.mark.asyncio
class TestOwnedTable:
    async def test_a_table_that_does_not_exist_is_reported_absent(self) -> None:
        writer = BigQueryDestinationWriter(_ctx())
        client = AsyncMock(spec=BigQueryClient)
        client.get_table_if_exists.return_value = None

        assert await writer._owned_table(client, CHARGES, "write to it") is None

    async def test_returns_the_owned_table(self) -> None:
        writer = BigQueryDestinationWriter(_ctx("schema-a"))
        client = AsyncMock(spec=BigQueryClient)
        table = _table({_OWNERSHIP_LABEL_KEY: writer._schema_label()})
        client.get_table_if_exists.return_value = table

        assert await writer._owned_table(client, CHARGES, "write to it") is table

    async def test_a_table_with_no_labels_at_all_raises(self) -> None:
        writer = BigQueryDestinationWriter(_ctx())
        client = AsyncMock(spec=BigQueryClient)
        client.get_table_if_exists.return_value = _table(None)

        with pytest.raises(UnrelatedTableExistsError):
            await writer._owned_table(client, CHARGES, "write to it")

    async def test_a_table_owned_by_a_different_schema_raises(self) -> None:
        writer = BigQueryDestinationWriter(_ctx("schema-a"))
        other = BigQueryDestinationWriter(_ctx("schema-b"))
        client = AsyncMock(spec=BigQueryClient)
        client.get_table_if_exists.return_value = _table({_OWNERSHIP_LABEL_KEY: other._schema_label()})

        with pytest.raises(UnrelatedTableExistsError):
            await writer._owned_table(client, CHARGES, "write to it")


class TestConfigValidation:
    def test_a_destination_with_no_dataset_is_rejected_before_a_batch_is_read(self) -> None:
        ctx = DestinationRunContext(
            team_id=1,
            schema_id="schema",
            source_id="source",
            job_id="job",
            run_uuid="run-a1",
            destination_id="destination",
            destination_type="BigQuery",
            destination_name="test bigquery",
            table_name="charges",
            sync_type="full_refresh",
            config={"project": "proj"},
        )

        with pytest.raises(BigQueryDestinationConfigurationError):
            BigQueryDestinationWriter(ctx)

    @pytest.mark.asyncio
    async def test_a_service_account_posthog_cannot_impersonate_is_a_configuration_error(self) -> None:
        client = FakeBigQueryClient()
        client.create_dataset = Mock(side_effect=BigQueryImpersonationDenied("access denied"))  # type: ignore[method-assign]
        writer = LocalBigQueryWriter(_ctx(), client)

        with pytest.raises(DestinationConfigurationError, match="Token Creator"):
            await writer.prepare_run(_ctx())

    @pytest.mark.asyncio
    async def test_a_service_account_missing_an_iam_permission_is_a_configuration_error(self) -> None:
        client = FakeBigQueryClient()
        client.create_dataset = Mock(side_effect=BigQueryPermissionDenied("access denied"))  # type: ignore[method-assign]
        writer = LocalBigQueryWriter(_ctx(), client)

        with pytest.raises(DestinationConfigurationError, match="Data Editor"):
            await writer.prepare_run(_ctx())

    @pytest.mark.asyncio
    async def test_a_project_with_no_billing_account_is_a_configuration_error(self) -> None:
        # Without this, a free-tier project's DML rejection reads as transient and the sync
        # retries forever instead of telling the customer to enable billing.
        client = FakeBigQueryClient()
        client.create_dataset = Mock(side_effect=BigQueryBillingNotEnabled("billing disabled"))  # type: ignore[method-assign]
        writer = LocalBigQueryWriter(_ctx(), client)

        with pytest.raises(DestinationConfigurationError, match="Enable billing"):
            await writer.prepare_run(_ctx())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sync_type,primary_keys",
    [("full_refresh", ()), ("incremental", ("id",)), ("incremental", ())],
    ids=["full_refresh", "merge", "append"],
)
async def test_write_outcome_sums_delivered_rows_and_uploaded_bytes(
    sync_type: str, primary_keys: tuple[str, ...]
) -> None:
    client = FakeBigQueryClient()
    config = {"dataset": "dataset"}
    if primary_keys:
        config["project"] = "target-project"
    ctx = _ctx(sync_type=sync_type, primary_keys=primary_keys)
    with (
        _use_test_sdk(client, ctx.team_id) as integration_id,
        patch(f"{BigQueryDestinationWriter.__module__}.open_bigquery_client", wraps=open_bigquery_client) as factory,
    ):
        ctx = replace(ctx, config=config, integration_id=integration_id)
        ensure_builtin_destination_writers_registered()
        writer = resolve_destination_writer(ctx)
        await writer.prepare_run(ctx)
        outcome = await writer.write_batch(
            _batches(_rows([1], ["a"]), _rows([2], ["b"])),
            DestinationBatchContext(run=ctx, batch_index=0, is_final_batch=True),
        )
        await writer.finalize_run(ctx)
        factory.assert_called_with(
            team_id=ctx.team_id, integration_id=integration_id, caller=CredentialsCaller.WAREHOUSE_SOURCES
        )

    dataset = f"{config.get('project', client.project)}.dataset"
    assert client.datasets == {dataset}
    assert list(client.tables) == [f"{dataset}.charges"]
    assert sorted((row["id"], row["name"]) for row in client.tables[f"{dataset}.charges"].rows) == [(1, "a"), (2, "b")]
    assert len(client.uploaded_bytes) == 2
    assert outcome == BatchWriteOutcome(rows_written=2, bytes_written=sum(client.uploaded_bytes))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create_table", "load_table_from_file"])
async def test_first_staging_write_can_retry_after_create_or_load_fails(operation: str) -> None:
    client = FakeBigQueryClient()
    ctx = _ctx()
    writer = LocalBigQueryWriter(ctx, client)
    batch = _rows([1], ["a"])
    staging = f"proj.dataset.{staging_table_name(ctx)}"

    failure = BadRequest("invalid request")
    with patch.object(client, operation, side_effect=failure):
        with pytest.raises(BigQueryError) as exc:
            await _deliver(writer, ctx, batch, 0)
    assert str(exc.value) == str(failure)

    if operation == "create_table":
        assert staging not in client.tables
        assert not client.uploaded_bytes
    else:
        assert client.tables[staging].rows == []

    await _deliver(writer, ctx, batch, 0, is_final=True)
    assert _read(client) == [(1, "a")]


@pytest.mark.asyncio
class TestFullRefresh:
    async def test_the_live_table_only_changes_once_the_run_completes(self) -> None:
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1], ["a"]), 0)
        assert "proj.dataset.charges" not in client.tables

        await _deliver(writer, ctx, _rows([2], ["b"]), 1, is_final=True)

        assert _read(client) == [(1, "a"), (2, "b")]

    async def test_reapplying_a_batch_does_not_duplicate_its_rows(self) -> None:
        # Without the batch-index stamp only batch 0 truncated, so re-applying any later batch
        # appended a second copy of its rows to the staging table.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1], ["a"]), 0)
        await _deliver(writer, ctx, _rows([2], ["b"]), 1)
        await _deliver(writer, ctx, _rows([2], ["b"]), 1)
        await _deliver(writer, ctx, _rows([3], ["c"]), 2, is_final=True)

        assert _read(client) == [(1, "a"), (2, "b"), (3, "c")]

    async def test_replaying_the_published_final_batch_keeps_the_earlier_batches(self) -> None:
        # Without the publish stamp this replays as "rebuild a staging table from one batch,
        # then copy it over the finished table", leaving only the final batch's rows.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1, 2], ["a", "b"]), 0)
        await _deliver(writer, ctx, _rows([3], ["c"]), 1, is_final=True)
        assert _read(client) == [(1, "a"), (2, "b"), (3, "c")]

        replay = await _deliver(writer, ctx, _rows([3], ["c"]), 1, is_final=True)

        assert replay == BatchWriteOutcome(rows_written=0, bytes_written=0)
        assert _read(client) == [(1, "a"), (2, "b"), (3, "c")]

    async def test_the_published_table_does_not_carry_the_batch_index_column(self) -> None:
        # The column is the staging table's own bookkeeping, and a synced table is supposed to
        # mirror its source.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1], ["a"]), 0, is_final=True)

        assert client.tables["proj.dataset.charges"].columns == ["id", "name"]

    async def test_a_run_that_never_finishes_leaves_the_previous_data_in_place(self) -> None:
        client = FakeBigQueryClient()
        first = _ctx(run_uuid="run-a1")
        await _deliver(LocalBigQueryWriter(first, client), first, _rows([1], ["old"]), 0, is_final=True)

        second = _ctx(run_uuid="run-b2")
        await _deliver(LocalBigQueryWriter(second, client), second, _rows([2], ["new"]), 0)
        # `abort_destinations` builds a fresh writer, so cleanup has to run on one that has
        # never connected.
        await LocalBigQueryWriter(second, client).abort_run(second)

        assert _read(client) == [(1, "old")]
        assert f"proj.dataset.{staging_table_name(second)}" not in client.tables

    async def test_redelivering_a_batch_reclaims_its_unlabeled_staging_table(self) -> None:
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1], ["a"]), 0)
        client.tables[f"proj.dataset.{staging_table_name(ctx)}"].labels = {}

        await _deliver(writer, ctx, _rows([1], ["a"]), 0)
        await _deliver(writer, ctx, _rows([2], ["b"]), 1, is_final=True)

        assert _read(client) == [(1, "a"), (2, "b")]

    async def test_a_column_that_is_null_in_an_earlier_batch_publishes_as_the_later_batchs_real_type(
        self,
    ) -> None:
        # Regression: BigQuery autodetects a column's type from whichever chunk first loads it,
        # and an all-null column comes out as STRING. Loading it anyway in the batch that
        # creates the staging table used to lock in STRING for the column's whole life, so a
        # later batch's real integer published as the string "42" instead of the integer 42.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "note": [None]}), 0)
        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [2], "note": [42]}), 1, is_final=True)

        table = client.tables["proj.dataset.charges"]
        assert table.types["note"] == "INTEGER"
        assert sorted((row["id"], row["note"]) for row in table.rows) == [(1, None), (2, 42)]

    async def test_a_whole_number_followed_by_a_fraction_widens_the_staging_column(self) -> None:
        # Regression: a column an earlier batch sends only as whole numbers fixes the staging
        # table's column as INTEGER, and a later batch's fractional value failed the whole load
        # job outright. The staging table belongs to this run alone, so BigQuery can widen its
        # column instead of losing precision or failing.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "rate": [1]}), 0)
        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [2], "rate": [0.5]}), 1, is_final=True)

        table = client.tables["proj.dataset.charges"]
        assert table.types["rate"] == "FLOAT"
        assert sorted((row["id"], row["rate"]) for row in table.rows) == [(1, 1), (2, 0.5)]

    async def test_a_value_that_cannot_convert_between_batches_is_a_configuration_error_naming_the_table(
        self,
    ) -> None:
        # Regression: the staging table is rebuilt every run and takes its types from whichever
        # batch arrives first, so reusing the merge and append paths' wording ("change the
        # column type in BigQuery") sent the customer to a fix that cannot work here — the next
        # run rebuilds the same staging table from the same clashing batches. The message also
        # has to name which table is affected: one destination's `latest_error` serves every
        # table it syncs.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "active": [True]}), 0)

        with pytest.raises(DestinationConfigurationError, match="active") as excinfo:
            await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [2], "active": [2]}), 1)

        assert "BigQuery" not in str(excinfo.value)
        assert ctx.table_name in str(excinfo.value)
        # Regression: `abort_destinations` skips `abort_run` for a configuration error, on the
        # contract that it is raised before anything is staged. This one fires after the first
        # batch already loaded real rows into the staging table, so without deleting it here the
        # table would never be cleaned up and would sit in the customer's dataset forever.
        assert f"proj.dataset.{staging_table_name(ctx)}" not in client.tables


@pytest.mark.asyncio
class TestIncremental:
    async def test_the_first_run_of_an_incremental_schema_creates_its_merge_target(self) -> None:
        # A schema is on sync_type "incremental" from its very first run, and nothing else
        # creates the table the MERGE needs, so without this the first sync could never land.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental", primary_keys=("id",))
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1, 2], ["a", "b"]), 0, is_final=True)

        assert _read(client) == [(1, "a"), (2, "b")]

    async def test_rows_are_merged_on_the_primary_key(self) -> None:
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental", primary_keys=("id",))
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1, 2], ["first", "second"]), 0)
        await _deliver(writer, ctx, _rows([1], ["updated"]), 1, is_final=True)

        assert _read(client) == [(1, "updated"), (2, "second")]

    async def test_a_batch_carrying_one_key_twice_keeps_the_last_row(self) -> None:
        # Nothing upstream promises a staged batch holds each key once, and BigQuery rejects a
        # MERGE whose source matches a target row more than once — on every retry.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental", primary_keys=("id",))
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1], ["first"]), 0)
        outcome = await _deliver(writer, ctx, _rows([1, 1], ["stale", "latest"]), 1, is_final=True)

        assert outcome.rows_written == 1
        assert _read(client) == [(1, "latest")]

    async def test_the_fake_rejects_a_duplicated_key_the_way_bigquery_does(self) -> None:
        # Guards the test above: if the fake accepted a multi-matching MERGE, that test would
        # pass with or without the dedup.
        client = FakeBigQueryClient()
        client.load_table_from_file(
            _parquet(_rows([1], ["first"])),
            "proj.dataset.charges",
            bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
        )
        client.load_table_from_file(
            _parquet(_rows([1, 1], ["stale", "latest"])),
            "proj.dataset.source",
            bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
        )

        with pytest.raises(MergeMultiMatchError):
            client.query(
                "MERGE `proj.dataset.charges` T USING `proj.dataset.source` S ON T.`id` = S.`id` "
                "WHEN MATCHED THEN UPDATE SET T.`name` = S.`name` "
                "WHEN NOT MATCHED THEN INSERT (`id`, `name`) VALUES (S.`id`, S.`name`)"
            )

    async def test_a_column_sent_as_text_merges_into_its_int64_column(self) -> None:
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental", primary_keys=("id",))
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "delivered_at": [1700000000]}), 0)
        await _deliver(
            writer,
            ctx,
            pa.RecordBatch.from_pydict({"id": [1, 2], "delivered_at": ["1700000500", None]}),
            1,
            is_final=True,
        )

        table = client.tables["proj.dataset.charges"]
        assert table.types["delivered_at"] == "INTEGER"
        assert sorted((row["id"], row["delivered_at"]) for row in table.rows) == [(1, 1700000500), (2, None)]

    @parameterized.expand(
        [
            ("clicks", 10),
            ("rate", 0.5),
        ]
    )
    async def test_a_column_a_later_batch_grows_is_added_to_the_target_before_merging(
        self, column: str, value: float
    ) -> None:
        # MERGE does not evolve schema on its own, so a column only the second batch carries
        # must be added to the target first, or the MERGE fails referencing a column T lacks.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental", primary_keys=("id",))
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, _rows([1], ["a"]), 0)
        await _deliver(
            writer,
            ctx,
            pa.RecordBatch.from_pydict({"id": [2], "name": ["b"], column: [value]}),
            1,
            is_final=True,
        )

        table = client.tables["proj.dataset.charges"]
        assert table.columns == ["id", "name", column]
        assert sorted((row["id"], row["name"], row.get(column)) for row in table.rows) == [
            (1, "a", None),
            (2, "b", value),
        ]

    def test_the_fake_rejects_a_ddl_type_with_no_alias_the_way_bigquery_does(self) -> None:
        client = FakeBigQueryClient()
        client.load_table_from_file(
            _parquet(_rows([1], ["a"])),
            "proj.dataset.charges",
            bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
        )

        with pytest.raises(BadRequest, match="FLOAT"):
            client.query("ALTER TABLE `proj.dataset.charges` ADD COLUMN IF NOT EXISTS `rate` FLOAT")

    async def test_text_that_cannot_convert_to_the_int64_column_is_a_configuration_error(self) -> None:
        # A retry sends the same values, so a retryable error would fail until someone changes the table.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental", primary_keys=("id",))
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "delivered_at": [1700000000]}), 0)

        with pytest.raises(DestinationConfigurationError, match="delivered_at"):
            await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "delivered_at": ["soon"]}), 1)


@pytest.mark.asyncio
class TestAppend:
    """sync_type "incremental" with no primary keys: plain `WRITE_APPEND`, no `MERGE`."""

    async def test_a_whole_number_float_appends_without_changing_the_int64_column(self) -> None:
        # Regression: the append path used to load the raw batch straight through, so a column
        # BigQuery had autodetected as INTEGER on an earlier batch failed the whole load job as
        # soon as a later batch sent it as a float, even when every value still fit as a whole
        # number. The merge path already aligned to the target's type before this writer existed
        # for plain appends.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental")
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "count": [1]}), 0)
        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [2], "count": [2.0]}), 1, is_final=True)

        table = client.tables["proj.dataset.charges"]
        assert table.types["count"] == "INTEGER"
        assert sorted(row["count"] for row in table.rows) == [1, 2]

    async def test_a_fractional_value_that_cannot_fit_the_int64_column_is_a_configuration_error(self) -> None:
        # A retry sends the same values, so a retryable error would fail until someone widens
        # the column in BigQuery to FLOAT64.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental")
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "rate": [1]}), 0)

        with pytest.raises(DestinationConfigurationError, match="rate"):
            await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [2], "rate": [0.5]}), 1)

    async def test_a_number_other_than_0_or_1_cannot_convert_to_the_bool_column(self) -> None:
        # Regression: `pc.cast` treats any nonzero number as truthy rather than raising, unlike
        # its float-to-int64 cast, so aligning to a BOOL target used to silently turn 2 into true
        # instead of raising the way a direct append to BigQuery always did.
        client = FakeBigQueryClient()
        ctx = _ctx(sync_type="incremental")
        writer = LocalBigQueryWriter(ctx, client)

        await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [1], "active": [True]}), 0)

        with pytest.raises(DestinationConfigurationError, match="active"):
            await _deliver(writer, ctx, pa.RecordBatch.from_pydict({"id": [2], "active": [2]}), 1)


@pytest.mark.asyncio
class TestDecimalColumns:
    async def test_a_decimal_wider_than_numerics_scale_loads_as_bignumeric(self) -> None:
        # Regression: autodetect only ever offers NUMERIC (scale 9) unless the load job's
        # decimal_target_types also allows BIGNUMERIC, so a source decimal128 column with a
        # wider scale — a shape sources send routinely — failed the load outright on every retry.
        client = FakeBigQueryClient()
        ctx = _ctx()
        writer = LocalBigQueryWriter(ctx, client)
        amount = pa.array([decimal.Decimal("1.123456789012345678")], type=pa.decimal128(38, 18))
        batch = pa.RecordBatch.from_arrays([amount], names=["amount"])

        await _deliver(writer, ctx, batch, 0, is_final=True)

        assert client.tables["proj.dataset.charges"].types["amount"] == "BIGNUMERIC"

    def test_the_fake_rejects_the_wide_decimal_without_bignumeric_the_way_bigquery_does(self) -> None:
        # Guards the case above: if the fake accepted a wide-scale decimal regardless of
        # decimal_target_types, that case would pass with or without the writer requesting it.
        client = FakeBigQueryClient()
        amount = pa.array([decimal.Decimal("1.123456789012345678")], type=pa.decimal128(38, 18))
        batch = pa.RecordBatch.from_arrays([amount], names=["amount"])

        with pytest.raises(BadRequest, match="NUMERIC"):
            client.load_table_from_file(
                _parquet(batch),
                "proj.dataset.charges",
                bigquery.LoadJobConfig(write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE),
            )
