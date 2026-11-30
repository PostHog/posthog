import uuid
from datetime import timedelta
from typing import Any

from posthog.test.base import BaseTest
from unittest import mock

from django.utils import timezone

from parameterized import parameterized

from products.cdp.backend.models.hog_functions.hog_function import HogFunction
from products.data_warehouse.backend.temporal.health_checks.webhook_subscription_stale import (
    WebhookSubscriptionStaleCheck,
)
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
        synced_days_ago: int | None = None,
        status: str | None = None,
        sync_type: str = ExternalDataSchema.SyncType.WEBHOOK,
    ) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name=name,
            team=self.team,
            source=source,
            sync_type=sync_type,
            should_sync=True,
            table=table,
            status=status,
            last_synced_at=None if synced_days_ago is None else timezone.now() - timedelta(days=synced_days_ago),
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
            ("deliveries_stopped_while_polled_table_syncs", 10, None, 5, None, 1, True),
            ("delivery_landed_recently", 2, None, 5, None, 1, False),
            ("other_webhook_table_still_receives", 10, 2, 5, None, 1, False),
            ("polled_table_also_quiet", 10, None, 5, None, 10, False),
            ("no_polled_table", 10, None, 5, None, None, False),
            ("never_loaded_rows", 10, None, 0, None, 1, False),
            ("already_failed", 10, None, 5, ExternalDataSchema.Status.FAILED, 1, False),
            ("paused", 10, None, 5, ExternalDataSchema.Status.PAUSED, 1, False),
        ]
    )
    def test_flags_webhook_tables_that_stopped_receiving_deliveries(
        self,
        _name: str,
        webhook_days_ago: int,
        other_webhook_days_ago: int | None,
        webhook_rows: int,
        webhook_status: str | None,
        polled_days_ago: int | None,
        flagged: bool,
    ) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(
            source,
            "customer",
            table=self._table_with_rows("customer_tbl", webhook_rows),
            synced_days_ago=webhook_days_ago,
            status=webhook_status,
        )
        if other_webhook_days_ago is not None:
            self._create_webhook_schema(
                source,
                "invoice",
                table=self._table_with_rows("invoice_tbl", 5),
                synced_days_ago=other_webhook_days_ago,
            )
        if polled_days_ago is not None:
            self._create_webhook_schema(
                source,
                "event",
                table=self._table_with_rows("event_tbl", 5),
                synced_days_ago=polled_days_ago,
                sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            )

        payloads = self._detect(_FakeStripeSource(["*"]))

        if flagged:
            assert payloads == [
                {
                    "pipeline_type": "external_data_webhook",
                    "pipeline_id": str(source.pk),
                    "pipeline_name": "Stripe",
                    "source_type": "Stripe",
                    "affected_schemas": [],
                    "missing_events": [],
                    "stalled_schemas": ["customer"],
                }
            ]
        else:
            assert payloads == []

    def test_reports_subscription_gap_and_stalled_tables_as_one_issue(self) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "charge", synced_days_ago=10)
        self._create_webhook_schema(
            source, "customer", table=self._table_with_rows("customer_tbl", 5), synced_days_ago=10
        )
        self._create_webhook_schema(
            source,
            "event",
            table=self._table_with_rows("event_tbl", 5),
            synced_days_ago=1,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
        )

        payloads = self._detect(_FakeStripeSource(["customer.created"]))

        assert len(payloads) == 1
        assert payloads[0]["affected_schemas"] == ["charge"]
        assert payloads[0]["missing_events"] == ["charge.succeeded"]
        assert payloads[0]["stalled_schemas"] == ["customer"]
