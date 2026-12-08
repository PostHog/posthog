from datetime import timedelta

from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.warehouse_sources.backend.logic.sync_frequency import set_schema_sync_frequency
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource

TEMPORAL = "products.data_warehouse.backend.facade.api"


class TestSetSchemaSyncFrequency(BaseTest):
    @parameterized.expand(
        [
            ("shorter_syncs_now", "incremental", timedelta(hours=1), True, True, timedelta(hours=1)),
            ("longer_waits_for_the_schedule", "incremental", timedelta(hours=12), True, False, timedelta(hours=12)),
            ("cdc_keeps_its_schedule", "cdc", timedelta(hours=1), False, False, timedelta(hours=6)),
        ]
    )
    def test_reissues_the_schedule_without_unpausing_it(
        self, _name, sync_type, interval, expected_changed, expected_sync_now, expected_interval
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_type="Linear", status="Running", prefix="linear_"
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="issues",
            should_sync=True,
            sync_type=sync_type,
            sync_frequency_interval=timedelta(hours=6),
        )

        with (
            patch(f"{TEMPORAL}.external_data_workflow_exists", return_value=True),
            patch(f"{TEMPORAL}.is_any_external_data_schema_paused", return_value=False),
            patch(f"{TEMPORAL}.sync_external_data_job_workflow") as update_schedule,
            patch(f"{TEMPORAL}.trigger_external_data_workflow") as sync_now,
        ):
            changed = set_schema_sync_frequency(self.team.id, schema.id, interval)

        schema.refresh_from_db()
        assert changed is expected_changed
        assert schema.sync_frequency_interval == expected_interval
        if expected_changed:
            update_schedule.assert_called_once()
            assert update_schedule.call_args.kwargs == {"create": False, "should_sync": True, "keep_paused": True}
            assert update_schedule.call_args.args[0].sync_frequency_interval == interval
        else:
            update_schedule.assert_not_called()
        assert sync_now.called is expected_sync_now
