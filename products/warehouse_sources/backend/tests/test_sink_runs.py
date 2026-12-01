import uuid

from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, transaction

from parameterized import parameterized

from posthog.models.team import Team

from products.data_warehouse.backend.facade.api import update_external_job_status
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    get_or_create_warehouse_destination,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_sink import ExternalDataSink, ExternalDataSinkRun
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.sink_runs import (
    RunSink,
    WarehousePostLoadResult,
    close_sink_runs,
    complete_sink_run,
    create_sink_runs,
    fail_sink_run,
    reopen_sink_runs,
    run_sinks_for_job,
    save_post_load_result,
    saved_post_load_result,
)
from products.warehouse_sources.backend.temporal.data_imports.metrics import LOCK_TAKEOVER_LATEST_ERROR

Status = ExternalDataSinkRun.Status
_JOBS = "products.data_warehouse.backend.logic.external_data_source.jobs"


class TestSinkRuns(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
        )
        self.schema = ExternalDataSchema.objects.create(team_id=self.team.pk, source=self.source, name="orders")
        self.warehouse = get_or_create_warehouse_destination(self.team.pk)
        self.postgres = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, type=ExternalDataDestination.Type.POSTGRES, name="Postgres"
        )
        self.job = self._job()

    def _job(self, status: str = ExternalDataJob.Status.RUNNING, rows_synced: int = 0) -> ExternalDataJob:
        return ExternalDataJob.objects.create(
            team_id=self.team.pk,
            pipeline=self.source,
            schema=self.schema,
            status=status,
            rows_synced=rows_synced,
            destination_ids=[str(self.warehouse.id), str(self.postgres.id)],
        )

    def _create(self, destination_ids: list[str] | None = None) -> None:
        if destination_ids is None:
            destination_ids = [str(self.warehouse.id), str(self.postgres.id)]
        create_sink_runs(
            job_id=str(self.job.id),
            team_id=self.team.pk,
            schema_id=str(self.schema.id),
            destination_ids=destination_ids,
        )

    def _sinks(self) -> dict[str, RunSink]:
        """The job's sinks keyed by `warehouse` or `postgres`."""
        return {
            "postgres" if sink.external_destination_id else "warehouse": sink
            for sink in run_sinks_for_job(job_id=str(self.job.id), team_id=self.team.pk)
        }

    def _statuses(self) -> dict[str, tuple[str, int | None]]:
        sinks = self._sinks()
        by_sink_id = {sink.sink_id: name for name, sink in sinks.items()}
        return {
            by_sink_id[str(run.sink_id)]: (run.status, run.rows_synced)
            for run in ExternalDataSinkRun.objects.for_team(self.team.pk).filter(job_id=self.job.id)
        }

    def _complete(self, sink_id: str | None) -> str:
        with transaction.atomic():
            return complete_sink_run(job_id=str(self.job.id), team_id=self.team.pk, sink_id=sink_id)

    def _set_job(self, **fields) -> None:
        ExternalDataJob.objects.filter(id=self.job.id).update(**fields)

    def _sink_run_count(self) -> int:
        return ExternalDataSinkRun.objects.for_team(self.team.pk).filter(job_id=self.job.id).count()

    def test_create_sink_runs_registers_each_destination_once(self) -> None:
        self._create()
        self._create()

        sinks = self._sinks()
        assert sinks["postgres"].external_destination_id == str(self.postgres.id)
        assert sinks["warehouse"].external_destination_id is None
        assert ExternalDataSink.objects.for_team(self.team.pk).filter(schema=self.schema).count() == 2
        assert {status for status, _ in self._statuses().values()} == {Status.RUNNING}

        # The next run reuses the registry rows.
        self.job = self._job()
        self._create()
        assert self._sink_run_count() == 2
        assert ExternalDataSink.objects.for_team(self.team.pk).filter(schema=self.schema).count() == 2

    def test_create_sink_runs_with_no_destinations_creates_the_warehouse_sink(self) -> None:
        self._create(destination_ids=[])

        sinks = run_sinks_for_job(job_id=str(self.job.id), team_id=self.team.pk)
        assert [sink.external_destination_id for sink in sinks] == [None]
        assert (
            ExternalDataSink.objects.for_team(self.team.pk).get(schema=self.schema).destination_id == self.warehouse.id
        )

    def test_create_sink_runs_ignores_another_teams_destination_and_schema(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        foreign = ExternalDataDestination.objects.for_team(other_team.pk).create(
            team_id=other_team.pk, type=ExternalDataDestination.Type.POSTGRES, name="Foreign"
        )

        self._create(destination_ids=[str(self.postgres.id), str(foreign.id)])

        assert set(self._sinks()) == {"postgres"}
        assert self._sinks()["postgres"].external_destination_id == str(self.postgres.id)

        foreign_schema = ExternalDataSchema.objects.create(
            team_id=other_team.pk,
            source=ExternalDataSource.objects.create(
                team_id=other_team.pk, source_id="s", connection_id="c", status="Completed", source_type="Postgres"
            ),
            name="orders",
        )
        self.job = self._job()
        create_sink_runs(
            job_id=str(self.job.id),
            team_id=self.team.pk,
            schema_id=str(foreign_schema.id),
            destination_ids=[str(self.postgres.id)],
        )
        assert self._sink_run_count() == 0

    def test_create_sink_runs_keeps_a_project_destination_for_an_environment_job(self) -> None:
        environment = Team.objects.create(organization=self.organization, name="env", parent_team=self.team)
        source = ExternalDataSource.objects.create(
            team_id=environment.pk, source_id="s", connection_id="c", status="Completed", source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(team_id=environment.pk, source=source, name="orders")
        job = ExternalDataJob.objects.create(
            team_id=environment.pk, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING
        )

        create_sink_runs(
            job_id=str(job.id),
            team_id=environment.pk,
            schema_id=str(schema.id),
            destination_ids=[str(self.postgres.id)],
        )

        sinks = run_sinks_for_job(job_id=str(job.id), team_id=environment.pk)
        assert [sink.external_destination_id for sink in sinks] == [str(self.postgres.id)]

    def test_create_sink_runs_gives_an_environment_job_the_projects_warehouse_sink(self) -> None:
        environment = Team.objects.create(organization=self.organization, name="env", parent_team=self.team)
        source = ExternalDataSource.objects.create(
            team_id=environment.pk, source_id="s", connection_id="c", status="Completed", source_type="Postgres"
        )
        schema = ExternalDataSchema.objects.create(team_id=environment.pk, source=source, name="orders")
        job = ExternalDataJob.objects.create(
            team_id=environment.pk, pipeline=source, schema=schema, status=ExternalDataJob.Status.RUNNING
        )

        create_sink_runs(job_id=str(job.id), team_id=environment.pk, schema_id=str(schema.id), destination_ids=[])

        sinks = run_sinks_for_job(job_id=str(job.id), team_id=environment.pk)
        assert [sink.external_destination_id for sink in sinks] == [None]
        sink = ExternalDataSink.objects.for_team(environment.pk, canonical=True).get(schema=schema)
        assert sink.destination_id == self.warehouse.id

    def test_create_sink_runs_skips_a_job_that_is_no_longer_running(self) -> None:
        self._set_job(status=ExternalDataJob.Status.FAILED)

        self._create()
        assert self._sink_run_count() == 0

    def test_run_sinks_for_a_job_without_sink_runs_is_empty(self) -> None:
        assert run_sinks_for_job(job_id=str(self.job.id), team_id=self.team.pk) == []

    def test_complete_sink_run_waits_for_every_sink(self) -> None:
        self._create()
        sinks = self._sinks()

        assert self._complete(sinks["postgres"].sink_id) == "waiting"
        assert self._statuses() == {"postgres": (Status.COMPLETED, None), "warehouse": (Status.RUNNING, None)}

        assert self._complete(sinks["warehouse"].sink_id) == "all_done"
        assert self._statuses() == {"postgres": (Status.COMPLETED, None), "warehouse": (Status.COMPLETED, None)}

    def test_complete_sink_run_without_sink_id_completes_every_sink(self) -> None:
        self._create()

        assert self._complete(None) == "all_done"
        assert {status for status, _ in self._statuses().values()} == {Status.COMPLETED}

    def test_complete_sink_run_without_sink_runs(self) -> None:
        assert self._complete(None) == "no_sink_runs"

    @parameterized.expand(
        [
            ("failed", ExternalDataJob.Status.FAILED, "the source broke"),
            ("completed", ExternalDataJob.Status.COMPLETED, None),
            ("billing_limit", ExternalDataJob.Status.BILLING_LIMIT_REACHED, None),
        ]
    )
    def test_complete_sink_run_writes_nothing_for_a_closed_job(
        self, _name: str, status: str, error: str | None
    ) -> None:
        self._create()
        self._set_job(status=status, latest_error=error)

        assert self._complete(self._sinks()["warehouse"].sink_id) == "job_closed"
        assert self._statuses()["warehouse"] == (Status.RUNNING, None)

    def test_complete_sink_run_reopens_cancelled_sinks_after_a_lock_takeover(self) -> None:
        self._create()
        sinks = self._sinks()
        self._set_job(status=ExternalDataJob.Status.FAILED, latest_error=LOCK_TAKEOVER_LATEST_ERROR)
        close_sink_runs(
            job_id=str(self.job.id), team_id=self.team.pk, job_status=ExternalDataJob.Status.FAILED, rows_synced=0
        )

        assert self._complete(sinks["warehouse"].sink_id) == "waiting"
        assert self._statuses()["warehouse"][0] == Status.COMPLETED
        assert self._statuses()["postgres"][0] == Status.CANCELLED

        assert self._complete(sinks["postgres"].sink_id) == "all_done"

    def test_a_fresh_attempt_does_not_count_an_earlier_attempts_completed_sink(self) -> None:
        self._create()
        sinks = self._sinks()
        self._complete(sinks["warehouse"].sink_id)

        reopen_sink_runs(job_id=str(self.job.id), team_id=self.team.pk)

        assert self._complete(sinks["postgres"].sink_id) == "waiting"
        assert self._complete(sinks["warehouse"].sink_id) == "all_done"

    def test_reopen_leaves_the_sinks_of_a_closed_job_alone(self) -> None:
        self._create()
        self._complete(None)
        self._set_job(status=ExternalDataJob.Status.COMPLETED)

        reopen_sink_runs(job_id=str(self.job.id), team_id=self.team.pk)

        assert {status for status, _ in self._statuses().values()} == {Status.COMPLETED}

    def test_close_completed_job_writes_rows_once(self) -> None:
        self._create()
        self._complete(self._sinks()["postgres"].sink_id)

        close_sink_runs(
            job_id=str(self.job.id), team_id=self.team.pk, job_status=ExternalDataJob.Status.COMPLETED, rows_synced=42
        )
        assert self._statuses() == {"postgres": (Status.COMPLETED, 42), "warehouse": (Status.COMPLETED, 42)}

        # A redelivered last batch writes Completed again with whatever the job holds by then.
        close_sink_runs(
            job_id=str(self.job.id), team_id=self.team.pk, job_status=ExternalDataJob.Status.COMPLETED, rows_synced=0
        )
        assert self._statuses() == {"postgres": (Status.COMPLETED, 42), "warehouse": (Status.COMPLETED, 42)}

    @parameterized.expand(
        [
            (ExternalDataJob.Status.FAILED,),
            (ExternalDataJob.Status.BILLING_LIMIT_REACHED,),
            (ExternalDataJob.Status.BILLING_LIMIT_TOO_LOW,),
        ]
    )
    def test_close_unsuccessful_job_cancels_only_running_sinks(self, job_status: str) -> None:
        self._create()
        sinks = self._sinks()
        self._complete(sinks["warehouse"].sink_id)

        close_sink_runs(job_id=str(self.job.id), team_id=self.team.pk, job_status=job_status, rows_synced=42)

        assert self._statuses() == {"postgres": (Status.CANCELLED, None), "warehouse": (Status.COMPLETED, None)}

    def test_fail_sink_run_only_fails_a_running_sink(self) -> None:
        self._create()
        sinks = self._sinks()
        self._complete(sinks["warehouse"].sink_id)

        assert (
            fail_sink_run(job_id=str(self.job.id), team_id=self.team.pk, sink_id=sinks["warehouse"].sink_id, error="x")
            is False
        )
        assert (
            fail_sink_run(
                job_id=str(self.job.id), team_id=self.team.pk, sink_id=sinks["postgres"].sink_id, error="refused"
            )
            is True
        )

        failed = ExternalDataSinkRun.objects.for_team(self.team.pk).get(
            job_id=self.job.id, sink_id=sinks["postgres"].sink_id
        )
        assert (failed.status, failed.latest_error) == (Status.FAILED, "refused")
        assert self._statuses()["warehouse"][0] == Status.COMPLETED

    def test_saved_post_load_result_reads_the_warehouse_sink(self) -> None:
        self._create()
        sinks = self._sinks()
        assert saved_post_load_result(job_id=str(self.job.id), team_id=self.team.pk) is None

        save_post_load_result(
            job_id=str(self.job.id),
            team_id=self.team.pk,
            sink_id=sinks["warehouse"].sink_id,
            queryable_folder="folder",
            table_size_written=True,
        )

        assert saved_post_load_result(job_id=str(self.job.id), team_id=self.team.pk) == WarehousePostLoadResult(
            queryable_folder="folder", table_size_written=True
        )

    def test_saved_post_load_result_ignores_an_external_sink(self) -> None:
        self._create()

        save_post_load_result(
            job_id=str(self.job.id),
            team_id=self.team.pk,
            sink_id=self._sinks()["postgres"].sink_id,
            queryable_folder="folder",
            table_size_written=True,
        )

        assert saved_post_load_result(job_id=str(self.job.id), team_id=self.team.pk) is None

    @parameterized.expand([("sink",), ("sink_run",)])
    def test_unique_constraints(self, model: str) -> None:
        self._create()
        existing = (
            ExternalDataSinkRun.objects.for_team(self.team.pk).filter(job_id=self.job.id).select_related("sink").first()
        )
        assert existing is not None

        with self.assertRaises(IntegrityError), transaction.atomic():
            if model == "sink":
                ExternalDataSink.objects.for_team(self.team.pk).create(
                    team_id=self.team.pk,
                    schema_id=existing.sink.schema_id,
                    destination_id=existing.sink.destination_id,
                    role=ExternalDataSink.Role.PRIMARY,
                )
            else:
                ExternalDataSinkRun.objects.for_team(self.team.pk).create(
                    team_id=self.team.pk, job_id=self.job.id, sink_id=existing.sink_id
                )

    def _finish_job(self, status: str, error: str | None = None) -> None:
        with patch(f"{_JOBS}.emit_data_import_app_metrics"), patch(f"{_JOBS}.schedule_external_data_failure_digest"):
            update_external_job_status(
                job_id=str(self.job.id), team_id=self.team.pk, status=status, logger=MagicMock(), latest_error=error
            )

    @parameterized.expand(
        [
            (ExternalDataJob.Status.COMPLETED, {"postgres": (Status.COMPLETED, 7), "warehouse": (Status.COMPLETED, 7)}),
            (
                ExternalDataJob.Status.FAILED,
                {"postgres": (Status.CANCELLED, None), "warehouse": (Status.COMPLETED, None)},
            ),
            (
                ExternalDataJob.Status.BILLING_LIMIT_REACHED,
                {"postgres": (Status.CANCELLED, None), "warehouse": (Status.COMPLETED, None)},
            ),
            (
                ExternalDataJob.Status.BILLING_LIMIT_TOO_LOW,
                {"postgres": (Status.CANCELLED, None), "warehouse": (Status.COMPLETED, None)},
            ),
        ]
    )
    def test_a_final_job_status_closes_the_sink_runs(self, status: str, expected: dict) -> None:
        self._create()
        self._complete(self._sinks()["warehouse"].sink_id)
        self._set_job(rows_synced=7)

        self._finish_job(status, error="the source broke" if status == ExternalDataJob.Status.FAILED else None)

        assert self._statuses() == expected

    def test_a_rejected_transition_leaves_the_sink_runs_alone(self) -> None:
        self._create()
        self._finish_job(ExternalDataJob.Status.FAILED, error="the source broke")

        self._finish_job(ExternalDataJob.Status.COMPLETED)

        assert self._statuses() == {"postgres": (Status.CANCELLED, None), "warehouse": (Status.CANCELLED, None)}
        # A batch of the dead job that the loader then skips fails its row, not its sink.
        assert not fail_sink_run(
            job_id=str(self.job.id), team_id=self.team.pk, sink_id=self._sinks()["postgres"].sink_id, error="skipped"
        )
