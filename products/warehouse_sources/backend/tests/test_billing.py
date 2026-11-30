import uuid
from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest

from django.db import transaction

from parameterized import parameterized

from posthog.models.team import Team

from products.warehouse_sources.backend.billing import (
    FREE_HISTORICAL_ROWS_SYNCED_USAGE_KEY,
    FREE_PERIOD_START,
    ROWS_SYNCED_USAGE_KEY,
    billed_usage_for_job,
    get_destination_bytes_exported_by_team,
    get_free_historical_rows_synced_by_team,
    get_rows_synced_by_team,
    get_rows_synced_for_team,
    sink_run_rows_for_job,
)
from products.warehouse_sources.backend.models.external_data_destination import ExternalDataDestination
from products.warehouse_sources.backend.models.external_data_destination_delivery import ExternalDataDestinationDelivery
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_sink import ExternalDataSinkRun
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.sink_runs import close_sink_runs, complete_sink_run, create_sink_runs
from products.warehouse_sources.backend.types import ExternalDataJobStatus

PERIOD_BEGIN = datetime(2026, 3, 10, 0, 0, 0, tzinfo=UTC)
PERIOD_END = datetime(2026, 3, 10, 23, 59, 59, tzinfo=UTC)
FINISHED_AT = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)


class TestWarehouseRowsBilling(BaseTest):
    def _job(
        self,
        *,
        source_created_at: datetime,
        rows: int = 100,
        finished_at: datetime | None = FINISHED_AT,
        status: str = ExternalDataJobStatus.COMPLETED,
        billable: bool = True,
        team_id: int | None = None,
        destination_ids: list[str] | None = None,
    ) -> ExternalDataJob:
        source = ExternalDataSource.objects.create(
            team_id=team_id or self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Postgres",
        )
        # created_at is auto_now_add, so it can only be set after the insert.
        ExternalDataSource.objects.filter(id=source.id).update(created_at=source_created_at)
        source.refresh_from_db()
        return ExternalDataJob.objects.create(
            team_id=team_id or self.team.pk,
            pipeline=source,
            status=status,
            rows_synced=rows,
            billable=billable,
            finished_at=finished_at,
            destination_ids=destination_ids or [],
        )

    def _report_totals(self, begin: datetime = PERIOD_BEGIN, end: datetime = PERIOD_END) -> dict[tuple[int, str], int]:
        return {
            (row["team_id"], usage_key): row["total"]
            for usage_key, rows in (
                (ROWS_SYNCED_USAGE_KEY, get_rows_synced_by_team(begin, end)),
                (FREE_HISTORICAL_ROWS_SYNCED_USAGE_KEY, get_free_historical_rows_synced_by_team(begin, end)),
            )
            for row in rows
        }

    def _collector_totals(self) -> dict[tuple[int, str], int]:
        totals: dict[tuple[int, str], int] = {}
        for job in ExternalDataJob.objects.select_related("pipeline").all():
            billed = billed_usage_for_job(job)
            if billed is None:
                continue
            usage_key, rows = billed
            totals[(job.team_id, usage_key)] = totals.get((job.team_id, usage_key), 0) + rows
        return totals

    def test_collector_and_report_bill_the_same_jobs(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        self._job(source_created_at=PERIOD_END - timedelta(days=30), rows=100, destination_ids=["one", "two"])
        self._job(source_created_at=PERIOD_END - timedelta(days=8), rows=200)
        self._job(source_created_at=PERIOD_END - timedelta(days=2), rows=400)
        self._job(source_created_at=PERIOD_END - timedelta(days=30), rows=800, team_id=other_team.pk)
        # Bill nothing: the report's filters drop each of these.
        self._job(source_created_at=PERIOD_END - timedelta(days=30), rows=1, billable=False)
        self._job(source_created_at=PERIOD_END - timedelta(days=30), rows=2, status=ExternalDataJobStatus.FAILED)
        self._job(source_created_at=PERIOD_END - timedelta(days=30), rows=4, finished_at=None)
        self._job(source_created_at=PERIOD_END - timedelta(days=30), rows=0)

        expected = {
            (self.team.pk, ROWS_SYNCED_USAGE_KEY): 400,
            (self.team.pk, FREE_HISTORICAL_ROWS_SYNCED_USAGE_KEY): 400,
            (other_team.pk, ROWS_SYNCED_USAGE_KEY): 800,
        }
        assert self._report_totals() == expected
        assert self._collector_totals() == expected
        assert get_rows_synced_for_team(self.team.pk, PERIOD_BEGIN, PERIOD_END) == 800
        assert get_rows_synced_for_team(other_team.pk, PERIOD_BEGIN, PERIOD_END) == 800

    def test_collector_and_report_agree_during_the_free_period(self) -> None:
        begin = FREE_PERIOD_START
        end = FREE_PERIOD_START + timedelta(days=1)
        self._job(source_created_at=begin - timedelta(days=30), rows=100, finished_at=begin + timedelta(hours=12))

        expected = {(self.team.pk, FREE_HISTORICAL_ROWS_SYNCED_USAGE_KEY): 100}
        assert self._report_totals(begin, end) == expected
        assert self._collector_totals() == expected

    def test_a_job_outside_the_period_bills_nothing_in_the_report(self) -> None:
        self._job(
            source_created_at=PERIOD_END - timedelta(days=30), rows=100, finished_at=PERIOD_END + timedelta(days=1)
        )

        assert self._report_totals() == {}

    def _deliveries(self, job: ExternalDataJob, *bytes_per_batch: int) -> None:
        destination = ExternalDataDestination.objects.for_team(job.team_id).create(
            team_id=job.team_id, type=ExternalDataDestination.Type.SNOWFLAKE, name=f"dest {uuid.uuid4()}"
        )
        ExternalDataDestinationDelivery.objects.for_team(job.team_id).bulk_create(
            ExternalDataDestinationDelivery(
                team_id=job.team_id,
                job=job,
                destination=destination,
                run_uuid="run-a1",
                batch_index=batch_index,
                rows_written=1,
                bytes_exported=bytes_exported,
            )
            for batch_index, bytes_exported in enumerate(bytes_per_batch)
        )

    def test_destination_bytes_are_summed_per_team_over_completed_billable_jobs(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="other")
        source_created_at = PERIOD_END - timedelta(days=30)
        first = self._job(source_created_at=source_created_at)
        self._deliveries(first, 100, 200)
        self._deliveries(first, 50)
        # The free historical window covers rows synced, not egress.
        self._deliveries(self._job(source_created_at=PERIOD_END - timedelta(days=2)), 400)
        self._deliveries(self._job(source_created_at=source_created_at, team_id=other_team.pk), 800)
        # Bill nothing: the report's filters drop each of these.
        self._deliveries(self._job(source_created_at=source_created_at, billable=False), 1)
        self._deliveries(self._job(source_created_at=source_created_at, status=ExternalDataJobStatus.FAILED), 2)
        self._deliveries(self._job(source_created_at=source_created_at, finished_at=None), 4)
        self._deliveries(self._job(source_created_at=source_created_at, finished_at=PERIOD_END + timedelta(days=1)), 8)

        totals = {
            row["team_id"]: row["total"] for row in get_destination_bytes_exported_by_team(PERIOD_BEGIN, PERIOD_END)
        }

        assert totals == {self.team.pk: 750, other_team.pk: 800}

    def _job_with_sink_runs(self, external_destinations: int, *, status: str) -> ExternalDataJob:
        job = self._job(
            source_created_at=PERIOD_END - timedelta(days=30), rows=100, status=ExternalDataJobStatus.RUNNING
        )
        schema = ExternalDataSchema.objects.create(team_id=self.team.pk, source=job.pipeline, name="orders")
        destination_ids = [
            str(
                ExternalDataDestination.objects.for_team(self.team.pk)
                .create(team_id=self.team.pk, type=ExternalDataDestination.Type.POSTGRES, name=f"postgres {index}")
                .id
            )
            for index in range(external_destinations)
        ]
        ExternalDataJob.objects.filter(id=job.id).update(schema=schema, destination_ids=destination_ids)
        create_sink_runs(
            job_id=str(job.id), team_id=self.team.pk, schema_id=str(schema.id), destination_ids=destination_ids
        )
        with transaction.atomic():
            complete_sink_run(job_id=str(job.id), team_id=self.team.pk, sink_id=None)
        close_sink_runs(job_id=str(job.id), team_id=self.team.pk, job_status=status, rows_synced=100)
        ExternalDataJob.objects.filter(id=job.id).update(status=status)
        job.refresh_from_db()
        return job

    @parameterized.expand([("warehouse_only", 0), ("one", 1), ("two", 2), ("three", 3)])
    def test_sink_runs_bill_what_the_job_bills(self, _name: str, external_destinations: int) -> None:
        job = self._job_with_sink_runs(external_destinations, status=ExternalDataJobStatus.COMPLETED)

        billed = billed_usage_for_job(job)

        assert billed is not None
        assert sink_run_rows_for_job(job) == billed[1] == 100 * max(1, external_destinations)

    def test_a_failed_job_with_a_completed_sink_run_bills_nothing(self) -> None:
        job = self._job_with_sink_runs(2, status=ExternalDataJobStatus.FAILED)
        # Only the job's status may keep these rows out of billing.
        ExternalDataSinkRun.objects.for_team(self.team.pk).filter(job_id=job.id).update(rows_synced=100)

        assert billed_usage_for_job(job) is None
        assert sink_run_rows_for_job(job) == 0
