from datetime import UTC, datetime, timedelta

from posthog.test.base import BaseTest
from unittest.mock import MagicMock

from parameterized import parameterized

from products.data_warehouse.backend.sync_status import get_warehouse_sync_warnings
from products.warehouse_sources.backend.facade.models import (
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataSchema,
    ExternalDataSource,
)
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType


class TestWarehouseSyncWarnings(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="source_id",
            connection_id="connection_id",
            status=ExternalDataSource.Status.COMPLETED,
            source_type=ExternalDataSourceType.STRIPE,
        )
        self.credential = DataWarehouseCredential.objects.create(
            team=self.team,
            access_key="key",
            access_secret="secret",
        )
        self.table = DataWarehouseTable.objects.create(
            name="stripe_charge",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            external_data_source=self.source,
            credential=self.credential,
            url_pattern="http://host.docker.internal:19000/test/*.parquet",
            columns={"id": "String"},
        )
        self.now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    def _make_schema(
        self,
        *,
        status: str | None,
        last_synced_at: datetime | None = None,
        sync_frequency_interval: timedelta | None = timedelta(hours=6),
        latest_error: str | None = None,
        should_sync: bool = True,
        last_full_run_at: str | None = None,
        last_checked_at: datetime | None = None,
    ) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name="Charge",
            team=self.team,
            source=self.source,
            table=self.table,
            status=status,
            last_synced_at=last_synced_at,
            sync_frequency_interval=sync_frequency_interval,
            latest_error=latest_error,
            should_sync=should_sync,
            last_checked_at=last_checked_at,
            sync_type_config={"last_full_run_at": last_full_run_at} if last_full_run_at is not None else {},
        )

    def test_no_warnings_for_self_managed_table(self) -> None:
        self.table.external_data_source = None
        self.table.save()
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert warnings == []

    def test_no_warnings_when_completed(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            last_synced_at=self.now - timedelta(hours=1),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert warnings == []

    def test_no_warning_when_running_within_interval(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.RUNNING,
            last_synced_at=self.now - timedelta(hours=6),
            sync_frequency_interval=timedelta(hours=6),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert warnings == []

    @parameterized.expand(
        [
            (ExternalDataSchema.Status.FAILED,),
            (ExternalDataSchema.Status.BILLING_LIMIT_REACHED,),
            (ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW,),
            (ExternalDataSchema.Status.PAUSED,),
        ]
    )
    def test_warning_for_problem_statuses(self, status: str) -> None:
        self._make_schema(
            status=status,
            last_synced_at=self.now - timedelta(hours=2),
            latest_error="boom" if status == ExternalDataSchema.Status.FAILED else None,
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        warning = warnings[0]
        assert warning.table_name == "stripe_charge"
        assert warning.schema_name == "Charge"
        assert warning.source_type == ExternalDataSourceType.STRIPE
        assert warning.source_id == str(self.source.id)
        assert warning.status == str(status)
        assert warning.data_is_current is (status == ExternalDataSchema.Status.PAUSED)
        assert "stripe_charge" in warning.message

    def test_failed_does_not_leak_raw_error(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.FAILED,
            last_synced_at=self.now - timedelta(hours=2),
            latest_error="connection to db-prod-1.internal:5432 failed: password authentication failed",
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        # Raw error text (hostnames, credentials) must not reach the warning message.
        assert "db-prod-1.internal" not in warnings[0].message
        assert "password" not in warnings[0].message
        assert "data warehouse source" in warnings[0].message.lower()

    @parameterized.expand([("legacy_run_stamp", True), ("check_stamp", False)])
    def test_no_warning_when_recent_runs_extracted_nothing(self, _name: str, legacy: bool) -> None:
        # The v3 pipeline leaves `last_synced_at` alone on a run that extracts zero rows, because
        # it doubles as the signals watermark. Such a run stamps `last_checked_at` (and, before that
        # column, only `last_full_run_at`), so a schema whose source is quiet must not read as stale.
        recent = self.now - timedelta(hours=1)
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=15),
            last_full_run_at=recent.isoformat() if legacy else None,
            last_checked_at=None if legacy else recent,
        )
        assert get_warehouse_sync_warnings(self.table, now=self.now) == []

    def test_warning_when_both_the_last_sync_and_the_last_run_are_old(self) -> None:
        # A schema that has genuinely stopped running still warns: the run stamp is no fresher
        # than the sync, so neither says the source was checked recently.
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=15),
            last_full_run_at=(self.now - timedelta(hours=14)).isoformat(),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert "more than twice its configured sync interval" in warnings[0].message

    @parameterized.expand(
        [
            ("not_a_timestamp", "whenever"),
            # A naive stamp cannot be compared against an aware `now`, and assuming a zone would
            # invent freshness a schema may not have.
            ("naive_timestamp", "2026-01-01T11:00:00"),
        ]
    )
    def test_an_unusable_run_stamp_falls_back_to_the_last_sync(self, _name: str, stamp: str) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=15),
            last_full_run_at=stamp,
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1

    def test_a_fast_returned_run_still_reads_as_fresh(self) -> None:
        # A fast return writes `last_synced_at` and deliberately not `last_full_run_at`, so the
        # freshest of the two has to be what staleness measures from.
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=1),
            last_full_run_at=(self.now - timedelta(hours=20)).isoformat(),
        )
        assert get_warehouse_sync_warnings(self.table, now=self.now) == []

    def test_no_warning_before_a_schema_has_ever_synced(self) -> None:
        # A run stamp without a sync means the table has never had data land in it; the
        # never-synced messages cover that, and a staleness warning would be noise.
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=None,
            last_full_run_at=(self.now - timedelta(hours=20)).isoformat(),
        )
        assert get_warehouse_sync_warnings(self.table, now=self.now) == []

    def test_warning_when_running_but_stale(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.RUNNING,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=13),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert warnings[0].status == str(ExternalDataSchema.Status.RUNNING)
        assert warnings[0].source_id == str(self.source.id)
        assert "more than twice" in warnings[0].message

    def test_no_warning_when_running_at_exact_threshold(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.RUNNING,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=12),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert warnings == []

    def test_no_warning_when_running_without_interval(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.RUNNING,
            sync_frequency_interval=None,
            last_synced_at=self.now - timedelta(days=5),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert warnings == []

    def test_should_not_sync_treated_as_paused(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            should_sync=False,
            last_synced_at=self.now - timedelta(hours=1),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert "paused" in warnings[0].message.lower()
        assert warnings[0].source_id == str(self.source.id)
        # status must be consistent with the "paused" message, not the raw schema status (Completed).
        assert warnings[0].status == ExternalDataSchema.Status.PAUSED

    def test_paused_but_fresh_does_not_imply_staleness(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            should_sync=False,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(minutes=36),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        message = warnings[0].message
        assert warnings[0].status == ExternalDataSchema.Status.PAUSED
        assert "paused" in message.lower()
        assert "current as of" in message
        assert "won't update" in message
        assert "reflect the last successful sync" not in message
        assert warnings[0].data_is_current is True

    def test_paused_and_stale_reflects_last_sync(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.PAUSED,
            should_sync=False,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=20),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert "reflect the last successful sync" in warnings[0].message
        assert warnings[0].data_is_current is False

    def test_paused_and_never_synced(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.PAUSED,
            should_sync=False,
            last_synced_at=None,
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert "hasn't completed a sync yet" in warnings[0].message
        assert warnings[0].data_is_current is False

    @parameterized.expand(
        [
            ("paused_and_stale", ExternalDataSchema.Status.COMPLETED, timedelta(hours=20)),
            ("paused_and_fresh", ExternalDataSchema.Status.COMPLETED, timedelta(minutes=30)),
            ("never_synced", ExternalDataSchema.Status.PAUSED, None),
            ("failed", ExternalDataSchema.Status.FAILED, timedelta(hours=20)),
        ]
    )
    def test_no_warnings_for_file_upload_source(self, _name: str, status: str, synced_ago: timedelta | None) -> None:
        self.source.source_type = ExternalDataSourceType.FILEUPLOAD
        self.source.save()
        self._make_schema(
            status=status,
            should_sync=False,
            last_synced_at=self.now - synced_ago if synced_ago is not None else None,
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert warnings == []

    def test_warning_when_completed_but_stale(self) -> None:
        self._make_schema(
            status=ExternalDataSchema.Status.COMPLETED,
            sync_frequency_interval=timedelta(hours=6),
            last_synced_at=self.now - timedelta(hours=13),
        )
        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert warnings[0].status == ExternalDataSchema.Status.COMPLETED
        assert "out of date" in warnings[0].message

    def test_uses_preloaded_schemas_when_available(self) -> None:
        """If `_active_external_data_schemas` is set on the table, it's used directly without a DB query."""
        fake_schema = MagicMock(spec=ExternalDataSchema)
        fake_schema.name = "PreloadedSchema"
        fake_schema.status = ExternalDataSchema.Status.FAILED
        fake_schema.last_synced_at = self.now - timedelta(hours=3)
        fake_schema.sync_frequency_interval = timedelta(hours=6)
        fake_schema.latest_error = "preloaded error"
        fake_schema.should_sync = True
        fake_schema.source_id = self.source.id
        fake_schema.source = self.source

        self.table.__dict__["_active_external_data_schemas"] = [fake_schema]

        warnings = get_warehouse_sync_warnings(self.table, now=self.now)
        assert len(warnings) == 1
        assert warnings[0].schema_name == "PreloadedSchema"
        assert warnings[0].status == ExternalDataSchema.Status.FAILED
