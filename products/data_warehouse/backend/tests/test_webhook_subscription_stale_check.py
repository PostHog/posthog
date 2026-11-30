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

    def _create_job(
        self, schema: ExternalDataSchema, days_ago: float, rows_synced: int, cursor: str | None = None
    ) -> None:
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=schema.source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=rows_synced,
            schema_snapshot={
                "sync_type": schema.sync_type,
                "sync_type_config": {"incremental_field_last_value": cursor},
                "initial_sync_complete": True,
            },
        )
        ExternalDataJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(days=days_ago))

    def _create_stalled_source(self, recent_delivery: bool, cursors: tuple[str, str]) -> ExternalDataSource:
        source = self._create_webhook_source()
        customer = self._create_webhook_schema(source, "customer", table=self._table_with_rows("customer_tbl", 5))
        ExternalDataSchema.objects.filter(pk=customer.pk).update(created_at=timezone.now() - timedelta(days=60))
        self._create_job(customer, days_ago=0.5, rows_synced=0)
        for days_ago in (10, 17, 24, *([2] if recent_delivery else [])):
            self._create_job(customer, days_ago=days_ago, rows_synced=3)
        event = self._create_webhook_schema(
            source,
            "event",
            table=self._table_with_rows("event_tbl", 5),
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )
        self._create_job(event, days_ago=3, rows_synced=8, cursor=cursors[0])
        self._create_job(event, days_ago=0.5, rows_synced=1, cursor=cursors[1])
        return source

    def _enable_webhook(self, source: ExternalDataSource, signing_secret: str | None, routed: list[str]) -> None:
        inputs: dict[str, Any] = {
            "source_id": {"value": str(source.pk)},
            "schema_mapping": {
                "value": {
                    schema.name: str(schema.id)
                    for schema in ExternalDataSchema.objects.filter(source=source, name__in=routed)
                }
            },
        }
        if signing_secret is not None:
            inputs["signing_secret"] = {"value": signing_secret}
        HogFunction.objects.filter(team=self.team, inputs__source_id__value=str(source.pk)).update(
            enabled=True, inputs=inputs
        )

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

    @parameterized.expand(
        [
            ("no_delivery_while_cursor_moves", False, ("100", "200"), True),
            ("recent_delivery", True, ("100", "200"), False),
            ("polled_boundary_row_reread", False, ("200", "200"), False),
        ]
    )
    def test_flags_source_whose_webhook_stopped_delivering(
        self, _name: str, recent_delivery: bool, cursors: tuple[str, str], flagged: bool
    ) -> None:
        source = self._create_stalled_source(recent_delivery, cursors)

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

    def test_snapshot_marked_runs_are_not_deliveries(self) -> None:
        source = self._create_stalled_source(recent_delivery=False, cursors=("100", "200"))
        customer = ExternalDataSchema.objects.get(source=source, name="customer")
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=customer,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=50,
            schema_snapshot={
                "sync_type": "webhook",
                "sync_type_config": {"reset_pipeline": True},
                "initial_sync_complete": True,
            },
        )
        ExternalDataJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(days=2))

        payloads = self._detect(_FakeStripeSource(["*"]))

        assert [payload.get("problem") for payload in payloads] == ["deliveries_stopped"]

    @parameterized.expand(
        [
            ("missing_signing_secret", None, ["customer"], ["customer"], ["missing_inputs"]),
            ("table_not_routed", "whsec_test", [], ["customer"], ["not_routed"]),
            ("configured", "whsec_test", ["customer"], None, None),
        ]
    )
    def test_flags_webhook_that_drops_deliveries(
        self,
        _name: str,
        signing_secret: str | None,
        routed: list[str],
        dropping_schemas: list[str] | None,
        reasons: list[str] | None,
    ) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "customer", table=self._table_with_rows("customer_tbl", 5))
        self._enable_webhook(source, signing_secret, routed)

        payloads = self._detect(_FakeStripeSource(["*"]))

        if dropping_schemas is None:
            assert payloads == []
        else:
            assert payloads == [
                {
                    "pipeline_type": "external_data_webhook",
                    "pipeline_id": str(source.pk),
                    "pipeline_name": "Stripe",
                    "source_type": "Stripe",
                    "problem": "deliveries_dropped",
                    "dropping_schemas": dropping_schemas,
                    "reasons": reasons,
                }
            ]

    def test_subscription_gap_and_stopped_deliveries_are_separate_issues(self) -> None:
        source = self._create_stalled_source(recent_delivery=False, cursors=("100", "200"))
        self._create_webhook_schema(source, "charge")

        payloads = self._detect(_FakeStripeSource(["customer.created"]))

        assert sorted(payload.get("problem", "subscription_gap") for payload in payloads) == [
            "deliveries_stopped",
            "subscription_gap",
        ]
        gap = next(payload for payload in payloads if "problem" not in payload)
        assert gap["missing_events"] == ["charge.succeeded"]


NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
HISTORY = [NOW - timedelta(days=days_ago) for days_ago in (10, 17, 24)]
RECENT_RUNS = {"customer": NOW - timedelta(hours=5)}


def _table(
    schema_id: str = "customer",
    created_days_ago: int = 90,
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


def _days(*days_ago: int) -> list[datetime]:
    return [NOW - timedelta(days=days) for days in days_ago]


class TestDeliveryStall(SimpleTestCase):
    @parameterized.expand(
        [
            ("deliveries_stopped", [_table()], HISTORY, RECENT_RUNS, False, True, ["customer"]),
            ("recent_delivery", [_table()], [*HISTORY, *_days(2)], RECENT_RUNS, False, True, []),
            ("delivery_on_window_edge_day", [_table()], [*HISTORY, *_days(7)], RECENT_RUNS, False, True, []),
            ("never_delivered", [_table()], [], RECENT_RUNS, False, True, []),
            ("missed_an_earlier_window", [_table()], _days(10, 24), RECENT_RUNS, False, True, []),
            ("polled_cursor_did_not_move", [_table()], HISTORY, RECENT_RUNS, False, False, []),
            ("no_enabled_webhook_polls_instead", [_table()], HISTORY, RECENT_RUNS, True, True, []),
            ("table_never_loaded_rows", [_table(has_rows=False)], HISTORY, RECENT_RUNS, False, True, []),
            ("table_already_reported", [_table(reportable=False)], HISTORY, RECENT_RUNS, False, True, []),
            ("table_newer_than_window", [_table(created_days_ago=3)], HISTORY, RECENT_RUNS, False, True, []),
            ("own_schedule_stalled", [_table()], HISTORY, {"customer": NOW - timedelta(days=5)}, False, True, []),
            ("no_run_at_all", [_table()], HISTORY, {}, False, True, []),
            (
                "only_tables_with_recent_runs",
                [_table(), _table("invoice")],
                HISTORY,
                RECENT_RUNS,
                False,
                True,
                ["customer"],
            ),
            (
                "monthly_table_inside_its_window",
                [_table(created_days_ago=400, sync_interval=timedelta(days=30))],
                _days(20, 70, 130, 190),
                {"customer": NOW - timedelta(days=1)},
                False,
                True,
                [],
            ),
            (
                "monthly_table_past_its_window",
                [_table(created_days_ago=400, sync_interval=timedelta(days=30))],
                _days(70, 130, 190),
                {"customer": NOW - timedelta(days=1)},
                False,
                True,
                ["customer"],
            ),
        ]
    )
    def test_stalled_tables(
        self,
        _name: str,
        tables: list[WebhookTable],
        delivery_days: list[datetime],
        latest_runs: dict[str, datetime],
        polled_fallback: bool,
        polled_cursor_advanced: bool,
        expected: list[str],
    ) -> None:
        assert (
            DeliveryStall.stalled_tables(
                tables,
                delivery_days=delivery_days,
                latest_runs=latest_runs,
                polled_fallback=polled_fallback,
                polled_cursor_advanced=polled_cursor_advanced,
                now=NOW,
            )
            == expected
        )
