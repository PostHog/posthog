import uuid
from typing import Any

from posthog.test.base import BaseTest
from unittest import mock

from parameterized import parameterized

from posthog.models.health_issue import HealthIssue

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
    def __init__(
        self,
        enabled_events: list[str] | None,
        exists: bool = True,
        error: str | None = None,
        status: str | None = "enabled",
    ) -> None:
        self._enabled_events = enabled_events
        self._exists = exists
        self._error = error
        self._status = status

    def parse_config(self, job_inputs: dict) -> dict:
        return job_inputs

    def resolve_api_version(self, pinned: str | None) -> str:
        return pinned or "2020-08-27"

    def webhook_mapping_key(self, schema_name: str) -> str:
        return schema_name

    def get_external_webhook_info(
        self, config: Any, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo:
        return ExternalWebhookInfo(
            exists=self._exists, enabled_events=self._enabled_events, error=self._error, status=self._status
        )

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
        return ExternalDataSchema.objects.create(
            name=name,
            team=self.team,
            source=source,
            sync_type=sync_type,
            should_sync=True,
            table=table,
        )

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

    def _detect_results(self, source_impl: _FakeStripeSource) -> list[Any]:
        registry = mock.Mock()
        registry.get_source.return_value = source_impl
        with (
            mock.patch(f"{SOURCE_MGMT}.SourceRegistry", registry),
            mock.patch(f"{SOURCE_MGMT}.WebhookSource", _FakeWebhookBase),
        ):
            issues = WebhookSubscriptionStaleCheck().detect([self.team.id])
        return issues.get(self.team.id, [])

    def _detect(self, source_impl: _FakeStripeSource) -> list[dict]:
        return [result.payload for result in self._detect_results(source_impl)]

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

    @parameterized.expand(
        [
            ("endpoint_deleted_at_provider", False, "enabled", None, True, False, "endpoint_missing"),
            ("endpoint_disabled_at_provider", True, "disabled", None, True, False, "endpoint_disabled"),
            ("endpoint_enabled", True, "enabled", None, True, False, None),
            ("endpoint_unreadable", False, None, "cannot read webhook endpoint", True, False, None),
            ("webhook_disabled_on_our_side", False, "enabled", None, False, False, None),
            ("webhook_disabled_on_our_side_with_new_table", False, "enabled", None, False, True, None),
        ]
    )
    def test_flags_endpoint_the_provider_deleted_or_disabled(
        self,
        _name: str,
        exists: bool,
        status: str | None,
        error: str | None,
        webhook_enabled: bool,
        with_new_table: bool,
        reason: str | None,
    ) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "customer", table=self._table_with_rows("customer_tbl", 5))
        if with_new_table:
            self._create_webhook_schema(source, "charge")
        if webhook_enabled:
            self._enable_webhook(source, "whsec_test", ["customer"])

        payloads = self._detect(_FakeStripeSource(["*"], exists=exists, error=error, status=status))

        if reason is None:
            assert payloads == []
        else:
            assert payloads == [
                {
                    "pipeline_type": "external_data_webhook",
                    "pipeline_id": str(source.pk),
                    "pipeline_name": "Stripe",
                    "source_type": "Stripe",
                    "problem": "deliveries_stopped",
                    "reason": reason,
                    "stalled_schemas": ["customer"],
                }
            ]

    def test_each_problem_is_a_separate_issue(self) -> None:
        source = self._create_webhook_source()
        self._create_webhook_schema(source, "customer", table=self._table_with_rows("customer_tbl", 5))
        self._create_webhook_schema(source, "charge")
        self._create_webhook_schema(source, "invoice", table=self._table_with_rows("invoice_tbl", 5))
        self._enable_webhook(source, "whsec_test", ["customer", "charge"])

        results = self._detect_results(_FakeStripeSource(["customer.created"], status="disabled"))

        problems = {result.payload.get("problem", "subscription_gap"): result.payload for result in results}
        assert problems["subscription_gap"]["missing_events"] == ["charge.succeeded"]
        assert problems["deliveries_dropped"]["dropping_schemas"] == ["invoice"]
        assert problems["deliveries_stopped"]["reason"] == "endpoint_disabled"
        hashes = {
            HealthIssue.compute_unique_hash(WebhookSubscriptionStaleCheck.kind, result.payload, result.hash_keys)
            for result in results
        }
        assert len(results) == len(hashes) == 3
