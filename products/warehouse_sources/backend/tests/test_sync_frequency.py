from datetime import timedelta

from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized

from products.authorization.backend.facade.contracts import Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.warehouse_sources.backend.facade.api import editable_schema_ids
from products.warehouse_sources.backend.logic.sync_frequency import set_schema_sync_frequency
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable

TEMPORAL = "products.data_warehouse.backend.facade.api"
SETTER = "products.warehouse_sources.backend.logic.sync_frequency"


class TestSetSchemaSyncFrequency(BaseTest):
    def _schema(
        self, *, sync_type: str = "incremental", interval: timedelta = timedelta(hours=6)
    ) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(
            team=self.team, source_type="Linear", status="Running", prefix="linear_"
        )
        return ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="issues",
            should_sync=True,
            sync_type=sync_type,
            sync_frequency_interval=interval,
        )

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
            changed = set_schema_sync_frequency(self.team.id, schema.id, interval, expected_interval=timedelta(hours=6))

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

    @parameterized.expand(
        [
            # The caller read 6 hours, then someone set 5 minutes in the warehouse: the newer, faster value wins.
            ("a_newer_frequency_wins", "incremental", timedelta(minutes=5), False),
            ("a_full_refresh_table_keeps_its_frequency", "full_refresh", timedelta(hours=6), False),
            ("an_unchanged_incremental_table_changes", "incremental", timedelta(hours=6), True),
        ]
    )
    def test_rechecks_the_table_when_it_writes(self, _name, sync_type, current, expected_changed) -> None:
        schema = self._schema(sync_type=sync_type, interval=current)

        with patch(f"{TEMPORAL}.external_data_workflow_exists", return_value=False):
            changed = set_schema_sync_frequency(
                self.team.id, schema.id, timedelta(hours=1), expected_interval=timedelta(hours=6)
            )

        schema.refresh_from_db()
        assert changed is expected_changed
        assert schema.sync_frequency_interval == (timedelta(hours=1) if expected_changed else current)

    def test_a_paused_source_type_keeps_its_frequency(self) -> None:
        schema = self._schema()

        with (
            patch(f"{SETTER}.is_source_type_paused", return_value=True) as paused,
            patch(f"{TEMPORAL}.sync_external_data_job_workflow") as update_schedule,
        ):
            changed = set_schema_sync_frequency(
                self.team.id, schema.id, timedelta(hours=1), expected_interval=timedelta(hours=6)
            )

        schema.refresh_from_db()
        assert changed is False
        paused.assert_called_once_with(self.team.id, "Linear")
        update_schedule.assert_not_called()
        assert schema.sync_frequency_interval == timedelta(hours=6)

    def test_a_failed_schedule_update_restores_the_frequency_so_a_retry_applies_it(self) -> None:
        schema = self._schema()

        with (
            patch(f"{TEMPORAL}.external_data_workflow_exists", return_value=True),
            patch(f"{TEMPORAL}.is_any_external_data_schema_paused", return_value=False),
            patch(
                f"{TEMPORAL}.sync_external_data_job_workflow", side_effect=[RuntimeError("Temporal is down"), None]
            ) as update_schedule,
            patch(f"{TEMPORAL}.trigger_external_data_workflow") as sync_now,
        ):
            with self.assertRaises(RuntimeError):
                set_schema_sync_frequency(
                    self.team.id, schema.id, timedelta(hours=1), expected_interval=timedelta(hours=6)
                )
            schema.refresh_from_db()
            assert schema.sync_frequency_interval == timedelta(hours=6)
            sync_now.assert_not_called()

            changed = set_schema_sync_frequency(
                self.team.id, schema.id, timedelta(hours=1), expected_interval=timedelta(hours=6)
            )

        schema.refresh_from_db()
        assert changed is True
        assert update_schedule.call_count == 2
        sync_now.assert_called_once()
        assert schema.sync_frequency_interval == timedelta(hours=1)


class TestEditableSchemaIds(BaseTest):
    @parameterized.expand(
        [
            ("editor_on_the_source_and_the_table", True, True, True),
            # Editor on the tables but only a viewer of sources: the schema API refuses this member.
            ("viewer_of_the_source", False, True, False),
            ("viewer_of_the_table", True, False, False),
        ]
    )
    def test_needs_editor_access_to_the_source_and_the_table(
        self, _name, source_editor, table_editor, expected_editable
    ) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team, source_type="Linear", status="Running", prefix="linear_"
        )
        table = DataWarehouseTable.objects.create(
            team=self.team, name="linear_issues", format="Parquet", url_pattern="s3://bucket/linear_issues"
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team, source=source, table=table, name="issues", should_sync=True
        )
        allowed = {ResourceType.EXTERNAL_DATA_SOURCE: source_editor, ResourceType.WAREHOUSE_TABLE: table_editor}

        with patch(
            "products.authorization.backend.facade.api.check",
            side_effect=lambda requests: [
                request.action == Action.EDIT and allowed[request.resource.type] for request in requests
            ],
        ) as check:
            editable = editable_schema_ids(self.team.id, [schema.id], Subject(user_id=self.user.id))

        assert editable == ({schema.id} if expected_editable else frozenset())
        table_request = next(
            request for request in check.call_args.args[0] if request.resource.type == ResourceType.WAREHOUSE_TABLE
        )
        # The table falls back to its source's rules, as in the schema API.
        assert table_request.resource.parent.id == str(source.id)
        assert {request.subject for request in check.call_args.args[0]} == {Subject(user_id=self.user.id)}
