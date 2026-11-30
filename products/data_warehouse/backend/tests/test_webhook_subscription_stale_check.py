import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest import mock

from django.test import SimpleTestCase
from django.utils import timezone

from parameterized import parameterized

from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.data_warehouse.backend.temporal.health_checks.webhook_subscription_stale import (
    DeliveryStall,
    SyncRun,
    WebhookSubscriptionStaleCheck,
    WebhookTable,
)
from products.warehouse_sources.backend.facade.models import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

SOURCE_MGMT = "products.warehouse_sources.backend.facade.source_management"

DESIRED_EVENTS = ["charge.succeeded", "customer.created", "invoice.paid"]


class _FakeWebhookBase:
    pass


class _FakeStripeSource(_FakeWebhookBase):
    def __init__(self, enabled_events: list[str] | None, exists: bool = True, error: str | None = None) -> None:
        self._enabled_events = enabled_events
        self._exists = exists
        self._error = error

    def parse_config(self, job_inputs: dict) -> dict:
        return job_inputs

    def resolve_api_version(self, pinned: str | None) -> str:
        return pinned or "2020-08-27"

    def webhook_mapping_key(self, schema_name: str) -> str:
        return schema_name

    def get_external_webhook_info(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo:
        return ExternalWebhookInfo(exists=self._exists, enabled_events=self._enabled_events, error=self._error)

    def get_desired_webhook_events(self, config: Any, eligible_schema_names: list[str]) -> list[str]:
        return DESIRED_EVENTS


class TestWebhookSubscriptionStaleCheck(BaseTest):
    def _create_webhook_source(self) -> ExternalDataSource:
        source = ExternalDataSource.objects.create(
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            team=self.team,
            source_type="Stripe",
            job_inputs={"stripe_secret_key": "sk_test_x"},
        )
        HogFunction.objects.create(
            team=self.team,
            type="warehouse_source_webhook",
            hog="return event",
            inputs_schema=[{"key": "source_id", "type": "string"}],
            inputs={"source_id": {"value": str(source.pk)}},
        )
        return source

    def _table_with_rows(self, name: str, row_count: int) -> DataWarehouseTable:
        return DataWarehouseTable.objects.create(
            team=self.team, name=name, columns={"id": "String"}, row_count=row_count
        )

    def _create_webhook_schema(
        self,
        source: ExternalDataSource,
        name: str,
        table: DataWarehouseTable | None = None,
        sync_type: str = ExternalDataSchema.SyncType.WEBHOOK,
    ) -> ExternalDataSchema:
        schema = ExternalDataSchema.objects.create(
            name=name,
            team=self.team,
            source=source,
            sync_type=sync_type,
            should_sync=True,
            table=table,
        )
        ExternalDataSchema.objects.filter(pk=schema.pk).update(created_at=timezone.now() - timedelta(days=30))
        return schema

    def _create_job(self, schema: ExternalDataSchema, days_ago: float, rows_synced: int) -> None:
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=schema.source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=rows_synced,
            schema_snapshot={"sync_type": schema.sync_type, "sync_type_config": {}, "initial_sync_complete": True},
        )
        ExternalDataJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(days=days_ago))

    def _create_stalled_source(self, webhook_delivery_days_ago: int | None) -> ExternalDataSource:
        source = self._create_webhook_source()
        customer = self._create_webhook_schema(source, "customer", table=self._table_with_rows("customer_tbl", 5))
        self._create_job(customer, days_ago=0.5, rows_synced=0)
        if webhook_delivery_days_ago is not None:
            self._create_job(customer, days_ago=webhook_delivery_days_ago, rows_synced=3)
        event = self._create_webhook_schema(
            source,
            "event",
            table=self._table_with_rows("event_tbl", 5),
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )
        self._create_job(event, days_ago=0.5, rows_synced=8)
        return source

    def _detect(self, source_impl: _FakeStripeSource) -> list[dict]:
        registry = mock.Mock()
        registry.get_source.return_value = source_impl
        with (
            mock.patch(f"{SOURCE_MGMT}.SourceRegistry", registry),
            mock.patch(f"{SOURCE_MGMT}.WebhookSource", _FakeWebhookBase),
        ):
            issues = WebhookSubscriptionStaleCheck().detect([self.team.id])
        return [result.payload for result in issues.get(self.team.id, [])]

    @parameterized.expand(
        [
            ("own_events_unsubscribed", ["invoice.paid"], True),
            ("own_events_subscribed", ["charge.succeeded"], False),
            ("wildcard", ["*"], False),
        ]
    )
    def test_reports_only_when_a_schemas_own_events_are_missing(
        self, _name: str, enabled_events: list[str], flagged: bool
    ) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "charge")

        payloads = self._detect(_FakeStripeSource(enabled_events))

        if flagged:
            assert len(payloads) == 1
            assert payloads[0]["pipeline_id"] == str(source.pk)
            assert payloads[0]["missing_events"] == ["charge.succeeded"]
            assert payloads[0]["affected_schemas"] == ["charge"]
        else:
            assert payloads == []

    def test_only_flags_schemas_whose_own_events_are_unsubscribed(self) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "charge")
        self._create_webhook_schema(source, "customer")

        payloads = self._detect(_FakeStripeSource(["charge.succeeded"]))

        assert len(payloads) == 1
        assert payloads[0]["affected_schemas"] == ["customer"]
        assert payloads[0]["missing_events"] == ["customer.created"]

    def test_row_count_gates_candidacy(self) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "charge", table=self._table_with_rows("charge_tbl", 0))
        self._create_webhook_schema(source, "customer", table=self._table_with_rows("customer_tbl", 5))

        payloads = self._detect(_FakeStripeSource([]))

        assert len(payloads) == 1
        assert payloads[0]["affected_schemas"] == ["charge"]
        assert payloads[0]["missing_events"] == ["charge.succeeded"]

    def test_unreadable_endpoint_is_skipped(self) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "charge")

        assert self._detect(_FakeStripeSource(None, exists=False, error="cannot read webhook endpoint")) == []

    @parameterized.expand([("no_delivery", None, True), ("recent_delivery", 2, False)])
    def test_flags_source_whose_webhook_stopped_delivering(
        self, _name: str, webhook_delivery_days_ago: int | None, flagged: bool
    ) -> None:
        source = self._create_stalled_source(webhook_delivery_days_ago)

        payloads = self._detect(_FakeStripeSource(["*"]))

        if flagged:
            assert payloads == [
                {
                    "pipeline_type": "external_data_webhook",
                    "pipeline_id": str(source.pk),
                    "pipeline_name": "Stripe",
                    "source_type": "Stripe",
                    "problem": "deliveries_stopped",
                    "stalled_schemas": ["customer"],
                }
            ]
        else:
            assert payloads == []

    def test_subscription_gap_and_stopped_deliveries_are_separate_issues(self) -> None:
        source = self._create_stalled_source(webhook_delivery_days_ago=None)
        self._create_webhook_schema(source, "charge")

        payloads = self._detect(_FakeStripeSource(["customer.created"]))

        assert sorted(payload.get("problem", "subscription_gap") for payload in payloads) == [
            "deliveries_stopped",
            "subscription_gap",
        ]
        gap = next(payload for payload in payloads if "problem" not in payload)
        assert gap["missing_events"] == ["charge.succeeded"]


NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
ROUTINE: dict[str, Any] = {"sync_type": "webhook", "sync_type_config": {}, "initial_sync_complete": True}


def _table(
    schema_id: str = "customer",
    created_days_ago: int = 30,
    has_rows: bool = True,
    reportable: bool = True,
    sync_interval: timedelta | None = timedelta(hours=6),
) -> WebhookTable:
    return WebhookTable(
        schema_id=schema_id,
        name=schema_id,
        created_at=NOW - timedelta(days=created_days_ago),
        has_rows=has_rows,
        reportable=reportable,
        sync_interval=sync_interval,
    )


def _run(
    days_ago: float, rows: int = 0, schema_id: str = "customer", snapshot: dict[str, Any] | None = None
) -> SyncRun:
    return SyncRun(
        schema_id=schema_id,
        created_at=NOW - timedelta(days=days_ago),
        rows_synced=rows,
        snapshot=ROUTINE if snapshot is None else snapshot,
    )


QUIET_RUNS = [_run(days_ago) for days_ago in (0.2, 1, 3, 6, 9)]
ACTIVE_POLL = [NOW - timedelta(days=1)]


class TestDeliveryStall(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_delivery_while_poll_active", [_table()], QUIET_RUNS, ACTIVE_POLL, ["customer"]),
            ("recent_delivery", [_table()], [*QUIET_RUNS, _run(2, rows=3)], ACTIVE_POLL, []),
            (
                "other_webhook_table_delivers",
                [_table(), _table("invoice")],
                [*QUIET_RUNS, _run(2, rows=3, schema_id="invoice")],
                ACTIVE_POLL,
                [],
            ),
            ("poll_quiet_in_window", [_table()], QUIET_RUNS, [NOW - timedelta(days=9)], []),
            ("no_poll_activity", [_table()], QUIET_RUNS, [], []),
            ("table_never_loaded_rows", [_table(has_rows=False)], QUIET_RUNS, ACTIVE_POLL, []),
            ("table_already_reported", [_table(reportable=False)], QUIET_RUNS, ACTIVE_POLL, []),
            ("table_newer_than_window", [_table(created_days_ago=3)], QUIET_RUNS, ACTIVE_POLL, []),
            (
                "monthly_table_delivered_within_two_intervals",
                [_table(sync_interval=timedelta(days=30))],
                [_run(1), _run(20, rows=3)],
                ACTIVE_POLL,
                [],
            ),
            (
                "monthly_table_without_delivery_for_two_intervals",
                [_table(created_days_ago=90, sync_interval=timedelta(days=30))],
                [_run(1), _run(31), _run(61)],
                ACTIVE_POLL,
                ["customer"],
            ),
            ("own_schedule_stalled", [_table()], [_run(5), _run(9)], ACTIVE_POLL, []),
            (
                "resync_rows_are_not_deliveries",
                [_table()],
                [*QUIET_RUNS, _run(2, rows=50, snapshot={**ROUTINE, "sync_type_config": {"reset_pipeline": True}})],
                ACTIVE_POLL,
                ["customer"],
            ),
            (
                "first_import_rows_are_not_deliveries",
                [_table()],
                [*QUIET_RUNS, _run(2, rows=50, snapshot={**ROUTINE, "initial_sync_complete": False})],
                ACTIVE_POLL,
                ["customer"],
            ),
            (
                "no_enabled_webhook_polls_instead",
                [_table()],
                [*QUIET_RUNS, _run(2, rows=4, snapshot={**ROUTINE, "webhook_fallback": "incremental"})],
                ACTIVE_POLL,
                [],
            ),
        ]
    )
    def test_stalled_tables(
        self,
        _name: str,
        tables: list[WebhookTable],
        webhook_runs: list[SyncRun],
        polled_activity: list[datetime],
        expected: list[str],
    ) -> None:
        assert DeliveryStall.stalled_tables(tables, webhook_runs, polled_activity, NOW) == expected

    @parameterized.expand(
        [
            ("routine_incremental_with_rows", {"sync_type": "incremental"}, 5, True),
            ("routine_append_with_rows", {"sync_type": "append"}, 5, True),
            ("no_rows", {"sync_type": "incremental"}, 0, False),
            ("full_refresh", {"sync_type": "full_refresh"}, 5, False),
            ("webhook", {"sync_type": "webhook"}, 5, False),
            ("reset", {"sync_type": "incremental", "sync_type_config": {"reset_pipeline": True}}, 5, False),
            ("first_import", {"sync_type": "incremental", "initial_sync_complete": False}, 5, False),
            ("scheduled_full_refresh", {"sync_type": "incremental", "scheduled_full_refresh": True}, 5, False),
            (
                "lookback_rereads_rows",
                {"sync_type": "incremental", "sync_type_config": {"incremental_field_lookback_seconds": 3600}},
                5,
                False,
            ),
        ]
    )
    def test_is_polled_activity(
        self, _name: str, snapshot_overrides: dict[str, Any], rows: int, expected: bool
    ) -> None:
        run = _run(1, rows=rows, schema_id="event", snapshot={**ROUTINE, **snapshot_overrides})

        assert DeliveryStall.is_polled_activity(run) is expected
