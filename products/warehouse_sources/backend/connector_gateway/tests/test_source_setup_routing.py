import uuid
from typing import Any

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from products.data_modeling.backend.facade.models import DataWarehouseManagedViewSet
from products.warehouse_sources.backend.facade.models import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema

SETUP_MODULE = "products.warehouse_sources.backend.presentation.views.external_data_source.source_setup"
CREDENTIAL_STORE_MODULE = "products.warehouse_sources.backend.presentation.views.external_data_source.credential_store"

STRIPE_PAYLOAD = {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}}
POSTGRES_INPUTS = {"host": "localhost", "port": "5432", "database": "database", "user": "user", "password": "password"}


class _FakeExecutor:
    """Answers every call with a success and records which calls reached it."""

    def __init__(self) -> None:
        self.calls: set[str] = set()

    def validate_credentials(self, *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
        self.calls.add("validate_credentials")
        return True, None

    def validate_credentials_for_access_method(self, *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
        self.calls.add("validate_credentials_for_access_method")
        return True, None

    def get_schemas(self, *args: Any, **kwargs: Any) -> list[SourceSchema]:
        self.calls.add("get_schemas")
        return [
            SourceSchema(
                name="analytics.events" if args[0] == "Postgres" else "Customer",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                source_schema="analytics",
                source_table_name="events",
            )
        ]

    def describe_pinned_schema(self, *args: Any, **kwargs: Any) -> SourceSchema | None:
        self.calls.add("describe_pinned_schema")
        return None

    def get_endpoint_permissions(self, *args: Any, **kwargs: Any) -> dict[str, str | None]:
        self.calls.add("get_endpoint_permissions")
        return {}

    def get_connection_metadata(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.add("get_connection_metadata")
        return {"database": "database", "engine": "postgres"}


class TestSourceSetupRoutesThroughExecutor(APIBaseTest):
    def _sources_url(self, suffix: str = "") -> str:
        return f"/api/environments/{self.team.pk}/external_data_sources/{suffix}"

    def _create_source(self, source_type: str, job_inputs: dict[str, Any], **extra: Any) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type=source_type,
            created_by=self.user,
            prefix="routing",
            job_inputs=job_inputs,
            **extra,
        )

    def _store_credentials(self) -> None:
        response = self.client.post(
            self._sources_url("store_credentials/"), data={"source_type": "Stripe", "payload": STRIPE_PAYLOAD}
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def _setup(self) -> None:
        response = self.client.post(
            self._sources_url("setup/"),
            data={"source_type": "Stripe", "prefix": "routing", "payload": STRIPE_PAYLOAD},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def _create(self) -> None:
        response = self.client.post(
            self._sources_url(),
            data={
                "source_type": "Stripe",
                "payload": {
                    **STRIPE_PAYLOAD,
                    "schemas": [{"name": "Customer", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def _update(self) -> None:
        source = self._create_source("Stripe", STRIPE_PAYLOAD)
        response = self.client.patch(
            self._sources_url(f"{source.pk}/"),
            data={"job_inputs": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_456"}}},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

    def _update_direct(self) -> None:
        source = self._create_source("Postgres", POSTGRES_INPUTS, access_method=ExternalDataSource.AccessMethod.DIRECT)
        response = self.client.patch(
            self._sources_url(f"{source.pk}/"), data={"job_inputs": {"schema": "analytics"}}, format="json"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            ("store_credentials", {"validate_credentials"}),
            ("setup", {"validate_credentials", "get_schemas", "get_endpoint_permissions"}),
            ("create", {"validate_credentials", "get_schemas"}),
            ("update", {"validate_credentials"}),
            (
                "update_direct",
                {"validate_credentials_for_access_method", "get_schemas", "get_connection_metadata"},
            ),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    def test_connection_calls_go_through_the_executor(
        self, action: str, expected_calls: set[str], _mock_person_join
    ) -> None:
        executor = _FakeExecutor()

        with (
            patch.object(DataWarehouseManagedViewSet, "sync_views"),
            patch(f"{SETUP_MODULE}.get_executor", return_value=executor),
            patch(f"{CREDENTIAL_STORE_MODULE}.get_executor", return_value=executor),
        ):
            getattr(self, f"_{action}")()

        assert executor.calls == expected_calls
