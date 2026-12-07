import uuid
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

import requests
from parameterized import parameterized
from rest_framework import status

from products.warehouse_sources.backend.connector_gateway.executor import ConnectorExecutor
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema

GET_EXECUTOR = (
    "products.warehouse_sources.backend.presentation.views.external_data_source.schema_operations.get_executor"
)


def _schema(name: str = "Customer") -> SourceSchema:
    return SourceSchema(
        name=name, supports_incremental=False, supports_append=False, columns=[("id", "integer", False)]
    )


def _fake_executor() -> MagicMock:
    executor = MagicMock(spec=ConnectorExecutor)
    executor.validate_credentials.return_value = (True, None)
    executor.validate_credentials_for_access_method.return_value = (True, None)
    executor.get_schemas.return_value = [_schema()]
    executor.get_endpoint_permissions.return_value = {"Customer": "missing scope"}
    executor.get_connection_metadata.return_value = None
    return executor


class TestSchemaDiscoveryUsesExecutor(APIBaseTest):
    def _create_source(self) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            prefix="test",
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
        )

    def _database_schema(self, payload: dict[str, Any]) -> Any:
        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/database_schema/", data=payload, format="json"
        )

    @parameterized.expand(
        [
            (
                "api_source",
                {"source_type": "Stripe", "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_fake"}},
                "validate_credentials",
                "validate_credentials_for_access_method",
            ),
            (
                "sql_source",
                {
                    "source_type": "Postgres",
                    "access_method": "direct",
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                },
                "validate_credentials_for_access_method",
                "validate_credentials",
            ),
        ]
    )
    def test_database_schema_runs_every_connection_call_on_the_executor(
        self, _name, payload, expected_validation, unused_validation
    ):
        executor = _fake_executor()

        with patch(GET_EXECUTOR, return_value=executor) as get_executor:
            response = self._database_schema(payload)

        assert response.status_code == status.HTTP_200_OK, response.json()
        get_executor.assert_called_once_with(self.team.pk)
        getattr(executor, expected_validation).assert_called_once()
        getattr(executor, unused_validation).assert_not_called()
        assert getattr(executor, expected_validation).call_args.args[:1] == (payload["source_type"],)
        executor.get_schemas.assert_called_once()
        executor.get_endpoint_permissions.assert_called_once()
        assert executor.get_endpoint_permissions.call_args.args[3] == ["Customer"]
        assert [(row["table"], row["permission_error"]) for row in response.json()] == [("Customer", "missing scope")]

    def test_refresh_schemas_discovers_through_the_executor(self):
        source = self._create_source()
        executor = _fake_executor()
        executor.get_schemas.return_value = [_schema("Customer"), _schema("Invoice")]

        with patch(GET_EXECUTOR, return_value=executor) as get_executor:
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        get_executor.assert_called_once_with(self.team.pk)
        executor.get_schemas.assert_called_once()
        assert executor.get_schemas.call_args.args[0] == "Stripe"
        assert executor.get_schemas.call_args.kwargs["force_refresh"] is True
        assert set(ExternalDataSchema.objects.filter(source=source).values_list("name", flat=True)) == {
            "Customer",
            "Invoice",
        }

    def test_bulk_update_schemas_discovers_default_sync_settings_through_the_executor(self):
        source = self._create_source()
        schema = ExternalDataSchema.objects.create(
            name="Customer", team_id=self.team.pk, source=source, should_sync=False, sync_type=None
        )
        executor = _fake_executor()
        executor.get_schemas.side_effect = requests.ConnectionError("connection refused")

        with patch(GET_EXECUTOR, return_value=executor) as get_executor:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "should_sync": True, "apply_sync_defaults": True}]},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "could not read the source" in response.json()["detail"]
        get_executor.assert_called_once_with(self.team.pk)
        executor.get_schemas.assert_called_once()
        assert executor.get_schemas.call_args.args[0] == "Stripe"
        assert executor.get_schemas.call_args.kwargs["names"] == ["Customer"]
