from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.presentation.views.external_data_schema import ExternalDataSchemaSerializer
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema

SCHEMA_MODULE = "products.warehouse_sources.backend.presentation.views.external_data_schema"

STRIPE_INPUTS = {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}}
POSTGRES_INPUTS = {"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"}


def _source_schema(name: str) -> SourceSchema:
    return SourceSchema(
        name=name,
        supports_incremental=False,
        supports_append=False,
        supports_xmin=True,
        supports_webhooks=False,
        incremental_fields=[],
        columns=[("id", "integer", False)],
    )


class _FakeExecutor:
    def __init__(self, schema_name: str, pinned: bool = False) -> None:
        self.calls: set[str] = set()
        self._schema_name = schema_name
        self._pinned = pinned

    def validate_credentials(self, *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
        self.calls.add("validate_credentials")
        return True, None

    def get_schemas(self, *args: Any, **kwargs: Any) -> list[SourceSchema]:
        self.calls.add("get_schemas")
        return [_source_schema(self._schema_name)]

    def describe_pinned_schema(self, *args: Any, **kwargs: Any) -> SourceSchema | None:
        self.calls.add("describe_pinned_schema")
        return _source_schema(self._schema_name) if self._pinned else None


class TestSchemaFieldDiscoveryRoutesThroughExecutor(APIBaseTest):
    def _create_schema(
        self, source_type: str, job_inputs: dict[str, Any], name: str, schema_metadata: dict[str, Any] | None = None
    ) -> ExternalDataSchema:
        source = ExternalDataSource.objects.create(team=self.team, source_type=source_type, job_inputs=job_inputs)
        return ExternalDataSchema.objects.create(
            name=name,
            team=self.team,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_type_config={"schema_metadata": schema_metadata} if schema_metadata else {},
        )

    def _schema_url(self, schema: ExternalDataSchema, suffix: str = "") -> str:
        return f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}{suffix}"

    def _incremental_fields(self, schema: ExternalDataSchema) -> None:
        response = self.client.post(self._schema_url(schema, "/incremental_fields"))
        assert response.status_code == status.HTTP_200_OK, response.content

    def _patch(self, schema: ExternalDataSchema, data: dict[str, Any]) -> None:
        response = self.client.patch(self._schema_url(schema), data=data, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content

    @parameterized.expand(
        [
            ("incremental_fields", "Stripe", STRIPE_INPUTS, "Customer", False, {"validate_credentials", "get_schemas"}),
            ("incremental_fields", "Postgres", POSTGRES_INPUTS, "public.orders", True, {"describe_pinned_schema"}),
            ("sync_type_webhook_only_check", "Stripe", STRIPE_INPUTS, "Customer", False, {"get_schemas"}),
            ("sync_type_xmin_check", "Postgres", POSTGRES_INPUTS, "public.orders", False, {"get_schemas"}),
            ("sync_type_xmin_check", "Postgres", POSTGRES_INPUTS, "public.orders", True, {"describe_pinned_schema"}),
        ]
    )
    def test_discovery_calls_go_through_the_executor(
        self,
        action: str,
        source_type: str,
        job_inputs: dict[str, Any],
        schema_name: str,
        pinned: bool,
        expected_calls: set[str],
    ) -> None:
        schema = self._create_schema(
            source_type, job_inputs, schema_name, schema_metadata={"pinned": True} if pinned else None
        )
        executor = _FakeExecutor(schema_name, pinned=pinned)

        with patch(f"{SCHEMA_MODULE}.get_executor", return_value=executor):
            if action == "incremental_fields":
                self._incremental_fields(schema)
            elif action == "sync_type_webhook_only_check":
                self._patch(schema, {"sync_type": "full_refresh"})
            else:
                self._patch(schema, {"sync_type": "xmin", "primary_key_columns": ["id"]})

        assert executor.calls == expected_calls

    @parameterized.expand(
        [("webhook_support_check", "_webhook_support_error"), ("webhook_creation", "_maybe_create_webhook")]
    )
    def test_webhook_checks_go_through_the_executor(self, _name: str, method: str) -> None:
        schema = self._create_schema("Stripe", STRIPE_INPUTS, "Customer")
        executor = _FakeExecutor("Customer")
        serializer = ExternalDataSchemaSerializer(schema, data={"sync_type": "webhook"}, context={})

        with patch(f"{SCHEMA_MODULE}.get_executor", return_value=executor):
            getattr(serializer, method)(schema)

        assert executor.calls == {"get_schemas"}
