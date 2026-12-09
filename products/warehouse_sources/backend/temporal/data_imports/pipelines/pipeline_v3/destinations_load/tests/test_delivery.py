import uuid
import dataclasses

from posthog.test.base import BaseTest
from unittest import TestCase, mock

from django.db import OperationalError

import structlog.testing
from asgiref.sync import sync_to_async
from parameterized import parameterized

from products.warehouse_sources.backend.destination_health import TRANSIENT_DELIVERY_ERROR
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    ExternalDataSchemaDestination,
    ExternalDataSourceDestination,
    get_or_create_warehouse_destination,
)
from products.warehouse_sources.backend.models.external_data_destination_delivery import ExternalDataDestinationDelivery
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.destinations.contracts import BatchWriteOutcome
from products.warehouse_sources.backend.temporal.data_imports.destinations.registry import (
    register_destination_writer,
    restore_registered_writers,
    snapshot_registered_writers,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load import delivery
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.builtin_writers import (
    ensure_builtin_destination_writers_registered,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery import (
    destination_table_name,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.errors import (
    DESTINATION_CONFIGURATION_ERROR_MARKER,
    DestinationConfigurationError,
    destination_named_in_failure,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.processor import (
    process_message,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.run_completion import (
    IncompleteRunError,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources_queue.backend.core.jobs_db import UnfinishedEarlierBatches

_PROCESSOR = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.processor"
_RUN_COMPLETION = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.run_completion"
_EVERY_EARLIER_BATCH_DELIVERED = UnfinishedEarlierBatches(count=0, first_batch_index=None, states=())


class RecordingWriter:
    holds_sync_lock = False
    runs_post_load = False
    calls: list[tuple[str, str, int]] = []
    primary_keys: list[tuple[str, ...]] = []
    run_started_at: list = []
    fail_for: set[str] = set()
    configuration_error_for: set[str] = set()
    rows_written = 1
    bytes_written: dict[str, int] = {}

    def __init__(self, ctx) -> None:
        self._ctx = ctx

    async def prepare_run(self, ctx) -> None:
        return None

    async def write_batch(self, batches, batch_ctx) -> BatchWriteOutcome:
        if self._ctx.destination_name in RecordingWriter.fail_for:
            raise RuntimeError("destination unreachable")
        if self._ctx.destination_name in RecordingWriter.configuration_error_for:
            raise DestinationConfigurationError(self._ctx.destination_name, "The host name does not exist.")
        RecordingWriter.calls.append(("write", self._ctx.destination_name, batch_ctx.batch_index))
        RecordingWriter.primary_keys.append(batch_ctx.run.primary_keys)
        RecordingWriter.run_started_at.append(batch_ctx.run.run_started_at)
        return BatchWriteOutcome(
            rows_written=RecordingWriter.rows_written,
            bytes_written=RecordingWriter.bytes_written.get(self._ctx.destination_name, 0),
        )

    async def finalize_run(self, ctx) -> None:
        RecordingWriter.calls.append(("finalize", self._ctx.destination_name, -1))

    async def abort_run(self, ctx) -> None:
        RecordingWriter.calls.append(("abort", self._ctx.destination_name, -1))


class DeliveryTestCase(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        RecordingWriter.calls = []
        RecordingWriter.primary_keys = []
        RecordingWriter.run_started_at = []
        RecordingWriter.fail_for = set()
        RecordingWriter.configuration_error_for = set()
        RecordingWriter.rows_written = 1
        RecordingWriter.bytes_written = {}

        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src", connection_id="conn", status="Running", source_type="Stripe"
        )
        self.job = ExternalDataJob.objects.create(team=self.team, pipeline=source, status="Running")

        # Registered before the snapshot, so the first delivery in the process cannot replace the
        # fakes below, and the cleanup puts the real writers back.
        ensure_builtin_destination_writers_registered()
        # The registry is process-global, so these fakes have to come back out or every later
        # test sees destination types this deployment cannot really write.
        self.addCleanup(restore_registered_writers, snapshot_registered_writers())
        for destination_type in (ExternalDataDestination.Type.REDSHIFT, ExternalDataDestination.Type.SNOWFLAKE):
            register_destination_writer(destination_type, RecordingWriter)

        # Idempotency markers live in memory, so every test starts with none and the writers
        # never touch Redis. The staged parquet is never read, since no batch reaches a writer.
        self._seen: set[str] = set()
        patches = [
            mock.patch.object(delivery, "aiter_record_batches", return_value=iter(())),
            mock.patch.object(delivery, "is_batch_already_processed", side_effect=self._already),
            mock.patch.object(delivery, "mark_batch_as_processed", side_effect=self._mark),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def _already(self, team_id, schema_id, run_uuid, batch_index, delta_table_ref=None, destination_id=None) -> bool:
        return f"{run_uuid}:{batch_index}:{destination_id}" in self._seen

    def _mark(self, team_id, schema_id, run_uuid, batch_index, destination_id=None) -> None:
        self._seen.add(f"{run_uuid}:{batch_index}:{destination_id}")

    def _destination(
        self, name: str, type_: str = str(ExternalDataDestination.Type.REDSHIFT)
    ) -> ExternalDataDestination:
        return ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, type=type_, name=name, config={"table_name": "charges"}
        )

    def _signal(
        self,
        destination_ids: list[str],
        *,
        batch_index: int = 0,
        is_final: bool = False,
        schema_id: str | None = None,
        primary_keys: list[str] | None = None,
        job_id: str | None = None,
        mask_rebuild_generation: int | None = None,
        column_selection_generation: int | None = None,
    ) -> ExportSignalMessage:
        return ExportSignalMessage(
            team_id=self.team.pk,
            job_id=job_id or str(self.job.id),
            schema_id=schema_id or str(uuid.uuid4()),
            source_id=str(uuid.uuid4()),
            resource_name="charges",
            run_uuid="run-a1",
            batch_index=batch_index,
            s3_path="s3://bucket/part-0.parquet",
            row_count=1,
            byte_size=1,
            is_final_batch=is_final,
            total_batches=1,
            total_rows=1,
            sync_type="incremental",
            data_folder=None,
            schema_path=None,
            primary_keys=["id"] if primary_keys is None else primary_keys,
            destination_ids=destination_ids,
            mask_rebuild_generation=mask_rebuild_generation,
            column_selection_generation=column_selection_generation,
        )

    @staticmethod
    def _writes() -> list[str]:
        return [name for kind, name, _ in RecordingWriter.calls if kind == "write"]

    def _recorded_egress(self) -> dict[str, int]:
        return {
            delivered.destination.name: delivered.bytes_exported
            for delivered in ExternalDataDestinationDelivery.objects.for_team(self.team.pk).select_related(
                "destination"
            )
        }


class TestDelivery(DeliveryTestCase):
    def test_every_destination_receives_the_batch(self) -> None:
        a = self._destination("warehouse a")
        b = self._destination("warehouse b", ExternalDataDestination.Type.SNOWFLAKE)
        RecordingWriter.bytes_written = {"warehouse a": 2048, "warehouse b": 512}

        written = delivery.deliver_batch_to_destinations(self._signal([str(a.id), str(b.id)]))

        assert written == 2
        assert sorted(self._writes()) == ["warehouse a", "warehouse b"]
        assert self._recorded_egress() == {"warehouse a": 2048, "warehouse b": 512}

    def test_a_batch_delivered_again_bills_its_egress_once(self) -> None:
        a = self._destination("warehouse a")
        RecordingWriter.bytes_written = {"warehouse a": 2048}
        signal = self._signal([str(a.id)])

        delivery.deliver_batch_to_destinations(signal)
        # The idempotency marker expired or was never written, so the batch is written again.
        self._seen.clear()
        delivery.deliver_batch_to_destinations(signal)

        assert self._writes() == ["warehouse a", "warehouse a"]
        assert self._recorded_egress() == {"warehouse a": 2048}

    def test_a_later_attempt_bills_its_batches_too(self) -> None:
        a = self._destination("warehouse a")
        RecordingWriter.bytes_written = {"warehouse a": 2048}
        first_attempt = self._signal([str(a.id)])

        # A resumed attempt of the same job numbers its batches from zero again.
        delivery.deliver_batch_to_destinations(first_attempt)
        delivery.deliver_batch_to_destinations(dataclasses.replace(first_attempt, run_uuid="run-a2"))

        recorded = ExternalDataDestinationDelivery.objects.for_team(self.team.pk).values_list(
            "run_uuid", "bytes_exported"
        )
        assert sorted(recorded) == [("run-a1", 2048), ("run-a2", 2048)]

    def test_a_failed_egress_record_warns_and_the_batch_still_succeeds(self) -> None:
        a = self._destination("warehouse a")
        RecordingWriter.bytes_written = {"warehouse a": 2048}
        signal = self._signal([str(a.id)])

        with (
            mock.patch.object(
                ExternalDataDestinationDelivery.objects,
                "for_team",
                side_effect=OperationalError("database unavailable"),
            ),
            structlog.testing.capture_logs() as logs,
        ):
            assert delivery.deliver_batch_to_destinations(signal) == 1
        # A retry finds the batch delivered, so an append is never written twice.
        delivery.deliver_batch_to_destinations(signal)

        failed = next(entry for entry in logs if entry["event"] == "destination_delivery_record_failed")
        assert failed["bytes_exported"] == 2048
        assert failed["job_id"] == signal.job_id
        assert self._writes() == ["warehouse a"]
        assert self._recorded_egress() == {}

    @parameterized.expand(
        [
            ("camel_case", ["AdId", "TimePeriod"], ("ad_id", "time_period")),
            ("already_normalized", ["ad_id", "time_period"], ("ad_id", "time_period")),
            ("lowercase", ["id"], ("id",)),
            ("spaces_and_symbols", ["Order ID", "Line#"], ("order_id", "linex")),
            ("no_keys", [], ()),
        ]
    )
    def test_the_writer_merges_on_the_column_names_the_staged_batch_carries(
        self, _name: str, source_keys: list[str], expected: tuple[str, ...]
    ) -> None:
        redshift = self._destination("Redshift")

        delivery.deliver_batch_to_destinations(self._signal([str(redshift.id)], primary_keys=source_keys))

        assert RecordingWriter.primary_keys == [expected]

    def test_every_batch_of_a_run_carries_the_time_its_job_started(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src", connection_id="conn", status="Running", source_type="Stripe"
        )
        job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, status=ExternalDataJob.Status.RUNNING, rows_synced=0
        )
        redshift = self._destination("Redshift")

        for batch_index in (0, 1):
            delivery.deliver_batch_to_destinations(
                self._signal([str(redshift.id)], batch_index=batch_index, job_id=str(job.id))
            )

        assert RecordingWriter.run_started_at == [job.created_at, job.created_at]

    def test_the_logs_say_where_the_rows_went(self) -> None:
        # A run writing to several destinations is otherwise indistinguishable in the logs from
        # one writing to the warehouse alone, which is what makes a partial failure hard to read.
        a = self._destination("customer postgres")

        with structlog.testing.capture_logs() as logs:
            delivery.deliver_batch_to_destinations(self._signal([str(a.id)]))

        by_event = {entry["event"]: entry for entry in logs}

        assert "destination_batch_started" in by_event
        assert by_event["destination_batch_started"]["destination_name"] == "customer postgres"
        assert by_event["destination_batch_started"]["table_name"]

        delivered = by_event["destination_batch_delivered"]
        assert delivered["destination_name"] == "customer postgres"
        assert delivered["rows_written"] == 1
        assert delivered["table_name"]
        assert delivered["duration_seconds"] >= 0

    def test_a_failed_destination_names_itself_and_its_table_in_the_logs(self) -> None:
        a = self._destination("customer postgres")
        RecordingWriter.fail_for = {"customer postgres"}

        with structlog.testing.capture_logs() as logs:
            with self.assertRaises(delivery.DestinationDeliveryError):
                delivery.deliver_batch_to_destinations(self._signal([str(a.id)]))

        failed = next(entry for entry in logs if entry["event"] == "destination_batch_failed")
        assert failed["destination_name"] == "customer postgres"
        assert failed["table_name"]
        assert "destination unreachable" in failed["error"]

    def test_a_destination_that_already_took_the_batch_is_not_written_again(self) -> None:
        a = self._destination("warehouse a")
        signal = self._signal([str(a.id)])

        delivery.deliver_batch_to_destinations(signal)
        delivery.deliver_batch_to_destinations(signal)

        assert self._writes() == ["warehouse a"]

    def test_a_retry_writes_only_the_destination_that_failed(self) -> None:
        a = self._destination("warehouse a")
        b = self._destination("warehouse b", ExternalDataDestination.Type.SNOWFLAKE)
        signal = self._signal([str(a.id), str(b.id)])

        # Destinations are visited in id order, so fail the one visited last. Picking by name
        # would make the test depend on which uuid happened to sort first.
        last = max((a, b), key=lambda d: str(d.id))
        first = min((a, b), key=lambda d: str(d.id))
        RecordingWriter.fail_for = {str(last.name)}

        RecordingWriter.bytes_written = {first.name: 2048, last.name: 512}

        with self.assertRaises(delivery.DestinationDeliveryError):
            delivery.deliver_batch_to_destinations(signal)
        assert self._writes() == [first.name]
        assert self._recorded_egress() == {first.name: 2048}

        RecordingWriter.calls = []
        RecordingWriter.fail_for = set()
        RecordingWriter.configuration_error_for = set()
        delivery.deliver_batch_to_destinations(signal)

        assert self._writes() == [last.name]
        assert self._recorded_egress() == {first.name: 2048, last.name: 512}

    @parameterized.expand(
        [
            ("transient", "fail_for", "customer redshift: destination unreachable"),
            (
                "configuration",
                "configuration_error_for",
                f"customer redshift: {DESTINATION_CONFIGURATION_ERROR_MARKER}. The host name does not exist.",
            ),
        ]
    )
    def test_the_error_names_the_destination_that_stopped_the_sync(
        self, _name: str, failure_attribute: str, expected_message: str
    ) -> None:
        a = self._destination("customer redshift")
        setattr(RecordingWriter, failure_attribute, {"customer redshift"})

        with self.assertRaises(delivery.DestinationDeliveryError) as caught:
            delivery.deliver_batch_to_destinations(self._signal([str(a.id)]))

        assert str(caught.exception) == expected_message

    def test_the_final_batch_publishes_each_destination(self) -> None:
        a = self._destination("warehouse a")

        delivery.deliver_batch_to_destinations(self._signal([str(a.id)], batch_index=3, is_final=True))

        assert ("finalize", "warehouse a", -1) in RecordingWriter.calls

    def test_a_batch_that_is_not_final_publishes_nothing(self) -> None:
        a = self._destination("warehouse a")

        delivery.deliver_batch_to_destinations(self._signal([str(a.id)]))

        assert not [c for c in RecordingWriter.calls if c[0] == "finalize"]

    def test_the_posthog_warehouse_is_not_delivered_here(self) -> None:
        warehouse = get_or_create_warehouse_destination(self.team.pk)
        a = self._destination("warehouse a")

        written = delivery.deliver_batch_to_destinations(self._signal([str(warehouse.id), str(a.id)]))

        assert written == 1
        assert self._writes() == ["warehouse a"]
        assert self._recorded_egress() == {"warehouse a": 0}

    def test_a_deleted_destination_fails_the_batch(self) -> None:
        a = self._destination("warehouse a")
        a.deleted = True
        a.save(update_fields=["deleted"])

        with self.assertRaises(delivery.DestinationDeliveryError) as caught:
            delivery.deliver_batch_to_destinations(self._signal([str(a.id)]))

        assert "warehouse a" in str(caught.exception)
        assert not RecordingWriter.calls

    def test_a_deleted_destination_stops_the_others_from_being_delivered_to_too(self) -> None:
        a = self._destination("warehouse a")
        b = self._destination("warehouse b", ExternalDataDestination.Type.SNOWFLAKE)
        a.deleted = True
        a.save(update_fields=["deleted"])

        # The batch is not done until every destination in the snapshot has taken it, so a
        # deleted one blocks the whole batch rather than letting the survivors finish and the
        # run complete short of what it promised.
        with self.assertRaises(delivery.DestinationDeliveryError):
            delivery.deliver_batch_to_destinations(self._signal([str(a.id), str(b.id)]))

        assert not self._writes()

    def test_stale_mask_generation_skips_destination_write_and_publish(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src-mask", connection_id="conn-mask", source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"mask_rebuild_generation": 2},
        )
        dest = self._destination("customer redshift")

        stale_signal = self._signal([str(dest.id)], is_final=True, schema_id=str(schema.id), mask_rebuild_generation=1)
        assert delivery.deliver_batch_to_destinations(stale_signal) == 0
        assert RecordingWriter.calls == []

        unmasked_signal = self._signal(
            [str(dest.id)], is_final=True, schema_id=str(schema.id), mask_rebuild_generation=None
        )
        assert delivery.deliver_batch_to_destinations(unmasked_signal) == 0
        assert RecordingWriter.calls == []

        current_signal = self._signal(
            [str(dest.id)], is_final=True, schema_id=str(schema.id), mask_rebuild_generation=2
        )
        assert delivery.deliver_batch_to_destinations(current_signal) == 1
        assert RecordingWriter.calls == [("write", "customer redshift", 0), ("finalize", "customer redshift", -1)]

    def test_mask_generation_bumped_mid_write_skips_publish_and_aborts(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src-mask-mid", connection_id="conn-mask-mid", source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"mask_rebuild_generation": 1},
        )
        first = self._destination("warehouse a")
        second = self._destination("warehouse b", ExternalDataDestination.Type.SNOWFLAKE)

        original_write = RecordingWriter.write_batch

        async def bump_generation_during_write(writer_self, batches, batch_ctx):
            outcome = await original_write(writer_self, batches, batch_ctx)
            schema.sync_type_config = {"mask_rebuild_generation": 2}
            await sync_to_async(schema.save)(update_fields=["sync_type_config"])
            return outcome

        signal = self._signal(
            [str(first.id), str(second.id)], is_final=True, schema_id=str(schema.id), mask_rebuild_generation=1
        )
        with mock.patch.object(RecordingWriter, "write_batch", bump_generation_during_write):
            delivery.deliver_batch_to_destinations(signal)

        assert ("finalize", "warehouse a", -1) not in RecordingWriter.calls
        assert ("abort", "warehouse a", -1) in RecordingWriter.calls
        assert ("write", "warehouse b", 0) not in RecordingWriter.calls

    def test_stale_column_selection_generation_skips_destination_write_and_publish(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src-sel", connection_id="conn-sel", source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            enabled_columns=["id", "created"],
            sync_type_config={"column_selection_generation": 2},
        )
        dest = self._destination("customer redshift")

        stale_signal = self._signal(
            [str(dest.id)], is_final=True, schema_id=str(schema.id), column_selection_generation=1
        )
        assert delivery.deliver_batch_to_destinations(stale_signal) == 0
        assert RecordingWriter.calls == []

        unversioned_signal = self._signal(
            [str(dest.id)], is_final=True, schema_id=str(schema.id), column_selection_generation=None
        )
        assert delivery.deliver_batch_to_destinations(unversioned_signal) == 0
        assert RecordingWriter.calls == []

        current_signal = self._signal(
            [str(dest.id)], is_final=True, schema_id=str(schema.id), column_selection_generation=2
        )
        assert delivery.deliver_batch_to_destinations(current_signal) == 1
        assert RecordingWriter.calls == [("write", "customer redshift", 0), ("finalize", "customer redshift", -1)]

    def test_column_selection_generation_bumped_mid_write_skips_publish_and_aborts(self) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src-sel-mid", connection_id="conn-sel-mid", source_type="Stripe"
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Customer",
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"column_selection_generation": 1},
        )
        first = self._destination("warehouse a")
        second = self._destination("warehouse b", ExternalDataDestination.Type.SNOWFLAKE)

        original_write = RecordingWriter.write_batch

        async def bump_selection_during_write(writer_self, batches, batch_ctx):
            outcome = await original_write(writer_self, batches, batch_ctx)
            schema.sync_type_config = {"column_selection_generation": 2}
            await sync_to_async(schema.save)(update_fields=["sync_type_config"])
            return outcome

        signal = self._signal(
            [str(first.id), str(second.id)], is_final=True, schema_id=str(schema.id), column_selection_generation=1
        )
        with mock.patch.object(RecordingWriter, "write_batch", bump_selection_during_write):
            delivery.deliver_batch_to_destinations(signal)

        assert ("finalize", "warehouse a", -1) not in RecordingWriter.calls
        assert ("abort", "warehouse a", -1) in RecordingWriter.calls
        assert ("write", "warehouse b", 0) not in RecordingWriter.calls


class TestExternalOnlyRunCompletion(DeliveryTestCase):
    def setUp(self) -> None:
        super().setUp()
        source = ExternalDataSource.objects.create(
            team=self.team, source_id="src", connection_id="conn", source_type="Hubspot"
        )
        self.schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="contacts",
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            initial_sync_complete=False,
        )
        self.job = ExternalDataJob.objects.create(
            team=self.team, pipeline=source, schema=self.schema, status=ExternalDataJob.Status.RUNNING, rows_synced=0
        )
        self.destination = self._destination("customer redshift")

    def _process_final_batch(self, earlier_batches: UnfinishedEarlierBatches = _EVERY_EARLIER_BATCH_DELIVERED) -> None:
        signal = self._signal(
            [str(self.destination.id)],
            batch_index=earlier_batches.count,
            is_final=True,
            schema_id=str(self.schema.id),
            job_id=str(self.job.id),
        )
        # The pooled helpers run on another thread, which cannot see this test's uncommitted rows, and
        # closing old connections would close the test's own connection. The completion check reads
        # the queue database, which these tests do not have.
        with (
            mock.patch(
                "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync.database_sync_to_async_pool",
                sync_to_async,
            ),
            mock.patch(f"{_PROCESSOR}.close_old_connections"),
            mock.patch(f"{_RUN_COMPLETION}.close_old_connections"),
            mock.patch(
                f"{_RUN_COMPLETION}.BatchQueue.get_unfinished_earlier_batches_sync", return_value=earlier_batches
            ),
        ):
            process_message(signal.to_dict())

    def test_the_final_batch_marks_the_schema_synced(self) -> None:
        self._process_final_batch()

        self.schema.refresh_from_db()
        self.job.refresh_from_db()
        assert self.job.status == ExternalDataJob.Status.COMPLETED
        assert self.schema.initial_sync_complete is True
        assert self.schema.last_synced_at == self.job.created_at

    def test_a_run_with_an_undelivered_earlier_batch_leaves_the_schema_unsynced(self) -> None:
        with self.assertRaises(IncompleteRunError):
            self._process_final_batch(UnfinishedEarlierBatches(count=1, first_batch_index=0, states=("failed",)))

        self.schema.refresh_from_db()
        assert self.schema.initial_sync_complete is False
        assert self.schema.last_synced_at is None

    def test_a_job_that_already_failed_leaves_the_schema_unsynced(self) -> None:
        self.job.status = ExternalDataJob.Status.FAILED
        self.job.save()

        self._process_final_batch()

        self.schema.refresh_from_db()
        self.job.refresh_from_db()
        assert self.job.status == ExternalDataJob.Status.FAILED
        assert self.schema.initial_sync_complete is False
        assert self.schema.last_synced_at is None

    def test_stale_mask_generation_leaves_external_only_schema_unsynced(self) -> None:
        self.schema.sync_type_config = {"mask_rebuild_generation": 2}
        self.schema.save(update_fields=["sync_type_config"])

        self._process_final_batch()

        self.schema.refresh_from_db()
        self.job.refresh_from_db()
        assert RecordingWriter.calls == []
        assert self.job.status == ExternalDataJob.Status.RUNNING
        assert self.schema.initial_sync_complete is False
        assert self.schema.last_synced_at is None


class TestAbortDestinations(DeliveryTestCase):
    @parameterized.expand(
        [
            ("no_reason", "", ["Prod", "My Prod"]),
            ("unrelated_failure", "max retries exceeded: Prod: destination unreachable", ["Prod", "My Prod"]),
            ("configuration_error_of_one", f"Prod: {DESTINATION_CONFIGURATION_ERROR_MARKER}. Bad host.", ["My Prod"]),
            (
                "configuration_error_of_the_other",
                f"My Prod: {DESTINATION_CONFIGURATION_ERROR_MARKER}. Bad host.",
                ["Prod"],
            ),
            (
                "wrapped_configuration_error",
                f"permanent apply error: Prod: {DESTINATION_CONFIGURATION_ERROR_MARKER}. Bad host.",
                ["My Prod"],
            ),
        ]
    )
    def test_skips_only_the_destination_that_failed_on_its_configuration(
        self, _name: str, failure_reason: str, expected_aborted: list[str]
    ) -> None:
        a = self._destination("Prod")
        b = self._destination("My Prod", ExternalDataDestination.Type.SNOWFLAKE)

        delivery.abort_destinations(self._signal([str(a.id), str(b.id)]), failure_reason=failure_reason)

        aborted = [name for kind, name, _ in RecordingWriter.calls if kind == "abort"]
        assert sorted(aborted) == sorted(expected_aborted)


class TestDestinationTableName(DeliveryTestCase):
    """The name a destination writes under, which a customer sees in their own database."""

    def _schema_for(self, source_type: str, prefix: str, name: str) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id=f"src-{prefix}{name}",
            connection_id=f"conn-{prefix}{name}",
            status="Running",
            source_type=source_type,
            prefix=prefix,
        )
        return ExternalDataSchema.objects.create(team=self.team, source=source, name=name)

    def test_it_leads_with_the_source_type(self) -> None:
        schema = self._schema_for("Stripe", "", "Charge")

        signal = self._signal([], schema_id=str(schema.id))

        assert destination_table_name(signal, {}) == "stripe_charge"

    @parameterized.expand([("no trailing underscore", "eu"), ("trailing underscore", "eu_")])
    def test_a_source_prefix_sits_between_the_type_and_the_table(self, _name: str, prefix: str) -> None:
        # Two Stripe accounts are told apart by prefix in PostHog, so they must be told apart in
        # the customer's database too rather than both landing on `stripe_charge`. The warehouse
        # would glue this into `eu_stripe_charge`; separated, it reads as type, source, table.
        schema = self._schema_for("Stripe", prefix, "Charge")

        assert destination_table_name(self._signal([], schema_id=str(schema.id)), {}) == "stripe_eu_charge"

    def test_two_sources_sharing_a_resource_name_do_not_collide(self) -> None:
        postgres = self._schema_for("Postgres", "", "users")
        mysql = self._schema_for("MySQL", "", "users")

        assert destination_table_name(self._signal([], schema_id=str(postgres.id)), {}) != destination_table_name(
            self._signal([], schema_id=str(mysql.id)), {}
        )

    def test_a_dotted_schema_name_is_flattened(self) -> None:
        # A dot would read as `<table>.<column>`, so the warehouse rewrites it and so must this.
        schema = self._schema_for("Postgres", "", "public.auth_group")

        assert destination_table_name(self._signal([], schema_id=str(schema.id)), {}) == "postgres_public__auth_group"

    def test_a_configured_prefix_still_applies(self) -> None:
        schema = self._schema_for("Stripe", "", "Charge")

        name = destination_table_name(self._signal([], schema_id=str(schema.id)), {"table_prefix": "raw_"})

        assert name == "raw_stripe_charge"

    def test_it_falls_back_to_the_resource_name_when_the_schema_is_gone(self) -> None:
        assert destination_table_name(self._signal([]), {}) == "charges"


class TestWarehousePresence(DeliveryTestCase):
    def test_no_destination_ids_means_the_warehouse(self) -> None:
        assert delivery.warehouse_is_a_destination(self._signal([])) is True

    def test_the_warehouse_is_recognized_when_listed(self) -> None:
        warehouse = get_or_create_warehouse_destination(self.team.pk)

        assert delivery.warehouse_is_a_destination(self._signal([str(warehouse.id)])) is True

    def test_external_only_runs_do_not_write_the_warehouse(self) -> None:
        a = self._destination("warehouse a")

        assert delivery.warehouse_is_a_destination(self._signal([str(a.id)])) is False


class TestDestinationHealth(DeliveryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team=self.team, source_id="src", connection_id="conn", status="Running", source_type="Stripe"
        )
        self.schema = ExternalDataSchema.objects.create(team=self.team, source=self.source, name="charges")
        # destination_health imports this lazily (inside _record_failure) to avoid a circular
        # import with posthog.tasks.email, so the patch target is the task's home module, not
        # destination_health itself.
        email_patch = mock.patch("posthog.tasks.email.send_warehouse_destination_paused")
        self.paused_email = email_patch.start()
        self.addCleanup(email_patch.stop)

    def _deliver(self, destination: ExternalDataDestination) -> Exception | None:
        try:
            with self.captureOnCommitCallbacks(execute=True):
                delivery.deliver_batch_to_destinations(self._signal([str(destination.id)]))
        except delivery.DestinationDeliveryError as e:
            return e
        return None

    def _set_health(self, destination: ExternalDataDestination, status: str, failures: int) -> None:
        ExternalDataDestination.objects.for_team(self.team.pk).filter(id=destination.id).update(
            status=status, consecutive_configuration_failures=failures
        )
        destination.refresh_from_db()

    @parameterized.expand(
        [
            ("configuration_error", "configuration_error_for", "The host name does not exist.", 2),
            ("transient_error", "fail_for", TRANSIENT_DELIVERY_ERROR, 1),
        ]
    )
    def test_a_failed_delivery_records_the_error_on_the_destination(
        self, _name: str, failure_attribute: str, expected_error: str, expected_failures: int
    ) -> None:
        destination = self._destination("customer redshift")
        self._set_health(destination, ExternalDataDestination.Status.HEALTHY, 1)
        setattr(RecordingWriter, failure_attribute, {"customer redshift"})

        assert self._deliver(destination) is not None

        destination.refresh_from_db()
        assert destination.status == ExternalDataDestination.Status.FAILING
        assert destination.latest_error == expected_error
        assert destination.latest_error_at is not None
        assert destination.consecutive_configuration_failures == expected_failures
        self.paused_email.delay.assert_not_called()

    @parameterized.expand(
        [
            (
                "failing_is_reset",
                ExternalDataDestination.Status.FAILING,
                2,
                1,
                ExternalDataDestination.Status.HEALTHY,
                0,
            ),
            (
                "paused_stays_paused",
                ExternalDataDestination.Status.PAUSED,
                3,
                1,
                ExternalDataDestination.Status.PAUSED,
                3,
            ),
            (
                "empty_delivery_keeps_configuration_failures",
                ExternalDataDestination.Status.FAILING,
                2,
                0,
                ExternalDataDestination.Status.FAILING,
                2,
            ),
            (
                "empty_delivery_clears_a_transient_failure",
                ExternalDataDestination.Status.FAILING,
                0,
                0,
                ExternalDataDestination.Status.HEALTHY,
                0,
            ),
        ]
    )
    def test_a_successful_delivery_resets_a_failing_destination(
        self,
        _name: str,
        status: str,
        failures: int,
        rows_written: int,
        expected_status: str,
        expected_failures: int,
    ) -> None:
        destination = self._destination("customer redshift")
        self._set_health(destination, status, failures)
        RecordingWriter.rows_written = rows_written

        assert self._deliver(destination) is None

        destination.refresh_from_db()
        assert destination.status == expected_status
        assert destination.consecutive_configuration_failures == expected_failures

    def test_repeated_configuration_errors_pause_only_the_links_to_that_destination(self) -> None:
        broken = self._destination("customer redshift")
        working = self._destination("customer snowflake", ExternalDataDestination.Type.SNOWFLAKE)
        links = ExternalDataSourceDestination.objects.for_team(self.team.pk)
        broken_source_link = links.create(team_id=self.team.pk, source=self.source, destination=broken)
        working_source_link = links.create(team_id=self.team.pk, source=self.source, destination=working)
        broken_schema_link = ExternalDataSchemaDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, schema=self.schema, destination=broken
        )
        RecordingWriter.configuration_error_for = {"customer redshift"}

        statuses = []
        with self.settings(DATA_WAREHOUSE_DESTINATION_PAUSE_AFTER_CONFIGURATION_FAILURES=2):
            # The third delivery is a run that started before the pause, so it still reaches the destination.
            for _ in range(3):
                self._deliver(broken)
                broken.refresh_from_db()
                statuses.append(broken.status)

        assert statuses == [
            ExternalDataDestination.Status.FAILING,
            ExternalDataDestination.Status.PAUSED,
            ExternalDataDestination.Status.PAUSED,
        ]
        for link in (broken_source_link, working_source_link, broken_schema_link):
            link.refresh_from_db()
        assert (broken_source_link.enabled, broken_schema_link.enabled, working_source_link.enabled) == (
            False,
            False,
            True,
        )
        self.schema.refresh_from_db()
        assert self.schema.should_sync is True
        self.paused_email.delay.assert_called_once_with(
            self.team.pk, str(broken.id), "customer redshift", "The host name does not exist.", mock.ANY
        )

    @parameterized.expand(
        [
            ("failure", "configuration_error_for", DestinationConfigurationError),
            ("success", None, None),
        ]
    )
    def test_a_health_write_that_fails_does_not_change_the_delivery_outcome(
        self, _name: str, failure_attribute: str | None, expected_error: type[Exception] | None
    ) -> None:
        destination = self._destination("customer redshift")
        destination.status = ExternalDataDestination.Status.FAILING
        if failure_attribute:
            setattr(RecordingWriter, failure_attribute, {"customer redshift"})
        signal = self._signal([str(destination.id)])

        with mock.patch.object(
            ExternalDataDestination.objects, "for_team", side_effect=OperationalError("database unavailable")
        ):
            if expected_error:
                with self.assertRaises(expected_error):
                    delivery.deliver_batch_to_destinations(signal, destinations=[destination])
            else:
                assert delivery.deliver_batch_to_destinations(signal, destinations=[destination]) == 1


class TestDestinationNamedInFailure(TestCase):
    @parameterized.expand(
        [
            ("prefix", "Prod: boom", ["Prod"], "Prod"),
            ("after_separator", "Charge: Prod: boom", ["Prod"], "Prod"),
            ("longest_wins", "My Prod: boom", ["Prod", "My Prod"], "My Prod"),
            ("substring_of_other_name", "My Prod: boom", ["Prod"], None),
            ("no_separator", "Prod went away", ["Prod"], None),
            ("no_destinations", "Prod: boom", [], None),
            ("empty_name_ignored", "Charge: : boom", [""], None),
        ]
    )
    def test_matches(self, _name, reason, names, expected):
        assert destination_named_in_failure(reason, names) == expected
