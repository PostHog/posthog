from datetime import timedelta

from posthog.test.base import BaseTest

from django.utils import timezone

from parameterized import parameterized

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.tasks.tasks import UNFINISHED_FIRST_SYNCS_GAUGE, sweep_unfinished_first_syncs
from products.warehouse_sources.backend.unfinished_first_syncs import find_unfinished_first_syncs


class TestUnfinishedFirstSyncs(BaseTest):
    def _schema(
        self,
        *,
        age: timedelta = timedelta(days=10),
        job_statuses: tuple[str, ...] = (
            ExternalDataJob.Status.FAILED,
            ExternalDataJob.Status.FAILED,
            ExternalDataJob.Status.RUNNING,
        ),
        source_overrides: dict | None = None,
        **overrides,
    ) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team, source_type="Zendesk", job_inputs={}, **(source_overrides or {})
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="ticket_comments",
            status=overrides.pop("status", ExternalDataSchema.Status.RUNNING),
            **overrides,
        )
        # `created_at` is set on insert, so the age is written afterwards.
        ExternalDataSchema.objects.filter(id=schema.id).update(created_at=timezone.now() - age)
        for status in job_statuses:
            ExternalDataJob.objects.create(team=self.team, pipeline=source, schema=schema, status=status, rows_synced=0)
        return schema

    def test_reports_a_first_sync_that_keeps_restarting(self) -> None:
        schema = self._schema()

        found = find_unfinished_first_syncs()

        assert [(s.schema_id, s.attempts) for s in found] == [(str(schema.id), 3)]

    @parameterized.expand(
        [
            # A run that imports nothing still completes, so an empty table is not a stuck one.
            (
                "an earlier run completed",
                {
                    "job_statuses": (
                        ExternalDataJob.Status.FAILED,
                        ExternalDataJob.Status.COMPLETED,
                        ExternalDataJob.Status.FAILED,
                        ExternalDataJob.Status.FAILED,
                    )
                },
            ),
            ("too young", {"age": timedelta(days=1)}),
            ("too few attempts", {"job_statuses": (ExternalDataJob.Status.FAILED, ExternalDataJob.Status.FAILED)}),
            ("sync turned off", {"should_sync": False}),
            ("deleted schema", {"deleted": True}),
            ("billing limited", {"status": ExternalDataSchema.Status.BILLING_LIMIT_REACHED}),
            ("paused by the user", {"status": ExternalDataSchema.Status.PAUSED}),
            # A CDC snapshot can run for days by design.
            ("cdc snapshot", {"sync_type": ExternalDataSchema.SyncType.CDC}),
            ("direct query source", {"source_overrides": {"access_method": ExternalDataSource.AccessMethod.DIRECT}}),
        ]
    )
    def test_leaves_out_schemas_that_are_not_this_fault(self, _name: str, overrides: dict) -> None:
        self._schema(**overrides)

        assert find_unfinished_first_syncs() == []

    def test_the_sweep_sets_the_gauge_and_changes_nothing(self) -> None:
        schema = self._schema()

        sweep_unfinished_first_syncs()

        assert UNFINISHED_FIRST_SYNCS_GAUGE._value.get() == 1
        schema.refresh_from_db()
        assert schema.status == ExternalDataSchema.Status.RUNNING
        assert schema.should_sync
