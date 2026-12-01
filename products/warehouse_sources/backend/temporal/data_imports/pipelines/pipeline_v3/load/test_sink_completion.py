"""How a run with several sinks completes its job, against real job and sink run rows."""

import uuid
from collections.abc import Iterator

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from prometheus_client import REGISTRY

from posthog.models import Organization, Team

from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    get_or_create_warehouse_destination,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_sink import ExternalDataSinkRun
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.sink_runs import close_sink_runs, create_sink_runs, run_sinks_for_job
from products.warehouse_sources.backend.temporal.data_imports.metrics import LOCK_TAKEOVER_LATEST_ERROR
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import PostLoadResult
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.processor import (
    _complete_run,
    _defers_sync_bookkeeping,
    _mark_job_completed,
    _process_external_destinations_only,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage

pytestmark = [pytest.mark.django_db]

_PROCESSOR = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.processor"
_DELIVERY = "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.destinations_load.delivery"
_JOBS = "products.data_warehouse.backend.logic.external_data_source.jobs"

Status = ExternalDataSinkRun.Status


class _Run:
    """A Running job whose run delivers to the warehouse and a Postgres destination, or to Postgres only."""

    def __init__(self, *, external_only: bool = False) -> None:
        organization = Organization.objects.create(name="Org")
        self.team = Team.objects.create(organization=organization, name="Team")
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="running",
            source_type="Postgres",
        )
        self.schema = ExternalDataSchema.objects.create(name="orders", team=self.team, source=source)
        warehouse = get_or_create_warehouse_destination(self.team.pk)
        postgres = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team=self.team, type=ExternalDataDestination.Type.POSTGRES, name="Postgres"
        )
        destination_ids = [str(postgres.id)] if external_only else [str(warehouse.id), str(postgres.id)]
        self.job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=self.schema,
            status=ExternalDataJob.Status.RUNNING,
            rows_synced=10,
            destination_ids=destination_ids,
            workflow_run_id="wf-run-1",
        )
        create_sink_runs(
            job_id=str(self.job.id),
            team_id=self.team.pk,
            schema_id=str(self.schema.id),
            destination_ids=destination_ids,
        )
        self.sink_ids = {
            "postgres" if sink.external_destination_id else "warehouse": sink.sink_id
            for sink in run_sinks_for_job(job_id=str(self.job.id), team_id=self.team.pk)
        }
        self.postgres_id = str(postgres.id)

    def signal(self, sink: str | None) -> ExportSignalMessage:
        external_ids = [self.postgres_id] if sink == "postgres" else []
        return ExportSignalMessage.from_dict(
            {
                "team_id": self.team.pk,
                "job_id": str(self.job.id),
                "schema_id": str(self.schema.id),
                "source_id": str(self.schema.source_id),
                "resource_name": "orders",
                "run_uuid": "run-1",
                "batch_index": 3,
                "s3_path": "s3://bucket/run-1/3",
                "row_count": 1,
                "byte_size": 1,
                "is_final_batch": True,
                "total_batches": 4,
                "total_rows": 10,
                "sync_type": "full_refresh",
                "data_folder": None,
                "schema_path": None,
                "primary_keys": None,
                "destination_ids": external_ids,
                "external_destination_ids": external_ids,
                "sink_id": self.sink_ids[sink] if sink is not None else None,
            }
        )

    def job_status(self) -> str:
        return ExternalDataJob.objects.get(id=self.job.id).status

    def set_job(self, **fields: object) -> None:
        ExternalDataJob.objects.filter(id=self.job.id).update(**fields)

    def sink_runs(self) -> dict[str, tuple[str, int | None]]:
        names = {sink_id: name for name, sink_id in self.sink_ids.items()}
        return {
            names[str(run.sink_id)]: (run.status, run.rows_synced)
            for run in ExternalDataSinkRun.objects.for_team(self.team.pk).filter(job_id=self.job.id)
        }


@pytest.fixture
def effects() -> Iterator[dict[str, MagicMock]]:
    """The side effects of a completion outside the app DB."""
    with (
        # It would close the test's own connection, which holds the test transaction.
        patch(f"{_PROCESSOR}.close_old_connections"),
        # Reads the queue DB. `test_jobs_db` covers it.
        patch(f"{_PROCESSOR}._refuse_incomplete_run"),
        patch(f"{_PROCESSOR}.release_v3_pipeline_lock") as release,
        patch(f"{_PROCESSOR}.finish_row_tracking", new_callable=AsyncMock),
        patch(f"{_PROCESSOR}.resume_schedule_after_ad_hoc_run"),
        patch(f"{_PROCESSOR}._promote_staged_cursor") as promote,
        patch(f"{_PROCESSOR}._trigger_ducklake_register_data_imports") as ducklake,
        patch(f"{_PROCESSOR}._trigger_post_import_workflow") as post_import,
        # Writes the schema on a connection of its own, outside the test transaction.
        patch(f"{_PROCESSOR}.finalize_sync_bookkeeping", new_callable=AsyncMock) as bookkeeping,
        patch(f"{_DELIVERY}.deliver_batch_to_destinations"),
        patch(f"{_JOBS}.emit_data_import_app_metrics"),
    ):
        yield {
            "release": release,
            "promote": promote,
            "ducklake": ducklake,
            "post_import": post_import,
            "bookkeeping": bookkeeping,
        }


class TestMarkJobCompleted:
    @pytest.mark.parametrize(("first", "last"), [("postgres", "warehouse"), ("warehouse", "postgres")])
    def test_the_last_sink_completes_the_job(self, effects: dict[str, MagicMock], first: str, last: str) -> None:
        run = _Run()

        assert _mark_job_completed(run.signal(first)) is False

        # The first sink keeps the lock and the cursor where they are.
        assert run.job_status() == ExternalDataJob.Status.RUNNING
        assert run.sink_runs() == {first: (Status.COMPLETED, None), last: (Status.RUNNING, None)}
        effects["release"].assert_not_called()
        effects["promote"].assert_not_called()

        assert _mark_job_completed(run.signal(last)) is True

        assert run.job_status() == ExternalDataJob.Status.COMPLETED
        assert run.sink_runs() == {"warehouse": (Status.COMPLETED, 10), "postgres": (Status.COMPLETED, 10)}
        effects["release"].assert_called_once()
        effects["promote"].assert_called_once()

    def test_a_last_batch_without_a_sink_completes_every_sink(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()

        assert _mark_job_completed(run.signal(None)) is True

        assert run.sink_runs() == {"warehouse": (Status.COMPLETED, 10), "postgres": (Status.COMPLETED, 10)}

    def test_a_redelivered_last_batch_keeps_the_rows(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()
        _mark_job_completed(run.signal("warehouse"))
        _mark_job_completed(run.signal("postgres"))
        run.set_job(rows_synced=0)

        _mark_job_completed(run.signal("postgres"))

        assert run.sink_runs() == {"warehouse": (Status.COMPLETED, 10), "postgres": (Status.COMPLETED, 10)}

    def test_a_last_batch_of_a_failed_job_completes_nothing_and_frees_the_lock(
        self, effects: dict[str, MagicMock]
    ) -> None:
        run = _Run()
        run.set_job(status=ExternalDataJob.Status.FAILED, latest_error="the source broke")
        close_sink_runs(
            job_id=str(run.job.id), team_id=run.team.pk, job_status=ExternalDataJob.Status.FAILED, rows_synced=0
        )

        assert _mark_job_completed(run.signal("warehouse")) is False

        assert run.job_status() == ExternalDataJob.Status.FAILED
        assert run.sink_runs() == {"warehouse": (Status.CANCELLED, None), "postgres": (Status.CANCELLED, None)}
        effects["release"].assert_called_once()

    def test_a_lock_takeover_completes_the_job_only_if_every_sink_lands(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()
        run.set_job(status=ExternalDataJob.Status.FAILED, latest_error=LOCK_TAKEOVER_LATEST_ERROR)
        close_sink_runs(
            job_id=str(run.job.id), team_id=run.team.pk, job_status=ExternalDataJob.Status.FAILED, rows_synced=0
        )

        assert _mark_job_completed(run.signal("warehouse")) is False
        assert run.job_status() == ExternalDataJob.Status.FAILED
        assert run.sink_runs()["postgres"] == (Status.CANCELLED, None)

        assert _mark_job_completed(run.signal("postgres")) is True
        assert run.job_status() == ExternalDataJob.Status.COMPLETED


class TestSinkRunBillingComparison:
    def _mismatches(self) -> float:
        return REGISTRY.get_sample_value("warehouse_load_sink_run_billing_mismatch_total") or 0.0

    def test_sink_runs_that_bill_what_the_job_bills_count_no_mismatch(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()
        before = self._mismatches()

        _mark_job_completed(run.signal(None))

        assert self._mismatches() == before

    def test_a_destination_without_a_sink_run_counts_a_mismatch(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()
        # The job bills a destination that has no sink run, so the sink runs bill less.
        run.set_job(destination_ids=[*run.job.destination_ids, str(uuid.uuid4())])
        before = self._mismatches()

        assert _mark_job_completed(run.signal(None)) is True
        # A redelivered last batch of the completed job is not counted again.
        _mark_job_completed(run.signal(None))

        assert self._mismatches() == before + 1

    def test_a_failing_comparison_does_not_fail_the_completion(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()
        before = self._mismatches()

        with patch(f"{_PROCESSOR}.sink_run_rows_for_job", side_effect=RuntimeError("db down")):
            assert _mark_job_completed(run.signal(None)) is True

        assert run.job_status() == ExternalDataJob.Status.COMPLETED
        assert self._mismatches() == before


class TestPostCompletionWorkflows:
    def test_an_external_sink_that_lands_last_starts_them_from_the_warehouse_result(
        self, effects: dict[str, MagicMock]
    ) -> None:
        run = _Run()

        _complete_run(run.signal("warehouse"), PostLoadResult(queryable_folder="folder", table_size_written=True))
        effects["ducklake"].assert_not_called()
        effects["post_import"].assert_not_called()

        _process_external_destinations_only(run.signal("postgres"), verify_ownership=None)

        effects["ducklake"].assert_called_once()
        assert effects["ducklake"].call_args.args[1] == "folder"
        effects["post_import"].assert_called_once()
        assert effects["post_import"].call_args.args[1] is True

    def test_the_warehouse_sink_that_lands_last_starts_them(self, effects: dict[str, MagicMock]) -> None:
        run = _Run()

        _process_external_destinations_only(run.signal("postgres"), verify_ownership=None)
        effects["post_import"].assert_not_called()

        _complete_run(run.signal("warehouse"), PostLoadResult(queryable_folder="folder", table_size_written=False))

        effects["ducklake"].assert_called_once()
        effects["post_import"].assert_called_once()

    def test_a_run_with_no_warehouse_sink_starts_neither(self, effects: dict[str, MagicMock]) -> None:
        run = _Run(external_only=True)

        _process_external_destinations_only(run.signal("postgres"), verify_ownership=None)

        assert run.job_status() == ExternalDataJob.Status.COMPLETED
        effects["ducklake"].assert_not_called()
        effects["post_import"].assert_not_called()


class TestSyncBookkeeping:
    @pytest.mark.parametrize("warehouse_first", [True, False])
    def test_the_sync_counts_as_done_only_once_every_sink_lands(
        self, effects: dict[str, MagicMock], warehouse_first: bool
    ) -> None:
        run = _Run()

        def warehouse() -> None:
            _complete_run(run.signal("warehouse"), PostLoadResult(queryable_folder="folder", table_size_written=True))

        def postgres() -> None:
            _process_external_destinations_only(run.signal("postgres"), verify_ownership=None)

        first, last = (warehouse, postgres) if warehouse_first else (postgres, warehouse)

        first()
        effects["bookkeeping"].assert_not_called()

        last()
        effects["bookkeeping"].assert_awaited_once()
        assert effects["bookkeeping"].await_args.kwargs["schema_id"] == str(run.schema.id)

    def test_a_run_with_no_warehouse_sink_does_no_bookkeeping(self, effects: dict[str, MagicMock]) -> None:
        run = _Run(external_only=True)

        _process_external_destinations_only(run.signal("postgres"), verify_ownership=None)

        effects["bookkeeping"].assert_not_called()

    @pytest.mark.parametrize(
        ("external_only", "sink", "defers"), [(False, "warehouse", True), (True, "postgres", False)]
    )
    def test_post_load_leaves_the_bookkeeping_to_completion_only_with_several_sinks(
        self, external_only: bool, sink: str, defers: bool
    ) -> None:
        assert _defers_sync_bookkeeping(_Run(external_only=external_only).signal(sink)) is defers
