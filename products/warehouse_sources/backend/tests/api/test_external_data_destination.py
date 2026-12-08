import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import DEFAULT, patch

from django.core.cache import cache
from django.db import connection
from django.http import HttpResponse
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from posthog.constants import AvailableFeature
from posthog.integrations import UndecryptedIntegrationSecretError
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.batch_exports.backend.facade.contracts import (
    DestinationTest,
    DestinationTestStep,
    DestinationTestStepResult,
)
from products.warehouse_sources.backend.logic.destination_check_messages import FAILURE_MESSAGES, CheckFailure
from products.warehouse_sources.backend.migration.types import ItemProposal, ProposedDestination
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    ExternalDataSchemaDestination,
    ExternalDataSourceDestination,
    get_or_create_warehouse_destination,
)
from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import INCREMENTAL_HISTORY_KEY, ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.models.warehouse_migration import WarehouseMigration, WarehouseMigrationItem
from products.warehouse_sources.backend.presentation.destination_connect_tokens import (
    CONNECT_TOKEN_TTL,
    issue_connect_token,
)
from products.warehouse_sources.backend.presentation.destination_connection_check import DestinationConnectionCheckError
from products.warehouse_sources.backend.presentation.destination_connection_testing import (
    CONNECTION_TEST_TABLE_PREFIX,
    new_connection_test_table,
)
from products.warehouse_sources.backend.presentation.views.external_data_destination import (
    DELIVERY_FAILURES_LIMIT,
    UNREADABLE_CREDENTIALS_ERROR,
    DestinationConnectLinkQuerySerializer,
    ExternalDataDestinationViewSet,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import WAREHOUSE_SOURCES_PAUSED_FLAG
from products.warehouse_sources.backend.types import ExternalDataSourceType

DESTINATION_VIEWS = "products.warehouse_sources.backend.presentation.views.external_data_destination"
REDSHIFT_ROLE_ARN = "arn:aws:iam::123456789012:role/posthog-redshift"
REDSHIFT_CLUSTER_HOST = "my-cluster.abc123.us-east-1.redshift.amazonaws.com"
REDSHIFT_WORKGROUP_HOST = "my-wg.123456789012.us-east-1.redshift-serverless.amazonaws.com"
REDSHIFT_WORKGROUP_ARN = "arn:aws:redshift-serverless:us-east-1:123456789012:workgroup/1a2b3c4d"


def _destination_test(step_count: int) -> DestinationTest:
    return DestinationTest(
        steps=tuple(
            DestinationTestStep(name=f"Step {index}", description=f"Checks {index}", result=None)
            for index in range(step_count)
        )
    )


def _step_results(*statuses: str):
    def run_step(*, destination_type: str, config, step: int):
        status = statuses[step] if step < len(statuses) else "Passed"
        message = None if status == "Passed" else f"Step {step} said no"
        return DestinationTestStep(
            name=f"Step {step}",
            description=f"Checks {step}",
            result=DestinationTestStepResult(status=status, message=message),
        )

    return run_step


class DestinationAPITestBase(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        check_patcher = patch(
            "products.warehouse_sources.backend.presentation.views.external_data_destination.check_postgres_destination"
        )
        self.check_connection = check_patcher.start()
        self.addCleanup(check_patcher.stop)
        motherduck_check_patcher = patch(
            "products.warehouse_sources.backend.presentation.views.external_data_destination.check_motherduck_destination"
        )
        self.check_motherduck = motherduck_check_patcher.start()
        self.addCleanup(motherduck_check_patcher.stop)
        # The patch replaces the module-wide function, so it must leave the source-type pause off.
        flag_patcher = patch(
            "products.warehouse_sources.backend.temporal.data_imports.destinations.enablement.posthoganalytics.feature_enabled",
            return_value=True,
            side_effect=lambda flag, *_, **__: False if flag == WAREHOUSE_SOURCES_PAUSED_FLAG else DEFAULT,
        )
        self.type_flag = flag_patcher.start()
        self.addCleanup(flag_patcher.stop)
        facade = "products.warehouse_sources.backend.presentation.destination_connection_testing.batch_exports_api"
        describe_patcher = patch(f"{facade}.describe_destination_test", return_value=_destination_test(1))
        self.describe_test = describe_patcher.start()
        self.addCleanup(describe_patcher.stop)
        resolve_patcher = patch(f"{facade}.resolve_destination_test_config", return_value={"resolved": True})
        self.resolve_test_config = resolve_patcher.start()
        self.addCleanup(resolve_patcher.stop)
        run_patcher = patch(f"{facade}.execute_destination_test_step", side_effect=_step_results("Passed"))
        self.run_test_step = run_patcher.start()
        self.addCleanup(run_patcher.stop)
        table_patcher = patch(
            "products.warehouse_sources.backend.presentation.destination_connection_testing.new_connection_test_table",
            return_value=f"{CONNECTION_TEST_TABLE_PREFIX}_abc123",
        )
        table_patcher.start()
        self.addCleanup(table_patcher.stop)
        self.base = f"/api/projects/{self.team.pk}/external_data_destinations"
        self.source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="src",
            connection_id="conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        self.schema = ExternalDataSchema.objects.create(team=self.team, source=self.source, name="charges")

    def _integration(self, kind: str = Integration.IntegrationKind.POSTGRESQL) -> Integration:
        if kind == Integration.IntegrationKind.AWS_REDSHIFT:
            return self._redshift_integration("password")
        self._integration_seq = getattr(self, "_integration_seq", 0) + 1
        return Integration.objects.create(
            team=self.team, kind=kind, integration_id=f"{kind}-{self._integration_seq}", config={}
        )

    def _redshift_integration(self, mode: str, **config) -> Integration:
        self._integration_seq = getattr(self, "_integration_seq", 0) + 1
        sensitive_config: dict[str, str] = {}
        if mode == "role":
            config = {"aws_role_arn": REDSHIFT_ROLE_ARN, "user": "posthog", **config}
        elif mode == "access_key":
            config = {"name": "keys", "user": "posthog", **config}
            sensitive_config = {"aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "fake-secret"}
        else:
            config = {"host": "my-cluster.example.com", "port": 5439, "user": "posthog", **config}
            sensitive_config = {"password": "fake-secret"}
        return Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.AWS_REDSHIFT,
            integration_id=f"redshift-{self._integration_seq}",
            config=config,
            sensitive_config=sensitive_config,
        )

    def _create_destination(self, **overrides) -> ExternalDataDestination:
        payload = {
            "type": ExternalDataDestination.Type.POSTGRES,
            "name": "analytics postgres",
            "integration": self._integration().pk,
            **overrides,
        }
        response = self.client.post(self.base, payload)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        return ExternalDataDestination.objects.for_team(self.team.pk).get(id=response.json()["id"])


class TestExternalDataDestinationAPI(DestinationAPITestBase):
    def test_create_and_list(self) -> None:
        destination = self._create_destination()

        listing = self.client.get(self.base).json()

        assert [d["id"] for d in listing["results"]] == [str(destination.id)]
        assert listing["results"][0]["is_posthog_warehouse"] is False
        assert listing["results"][0]["status"] == ExternalDataDestination.Status.HEALTHY
        assert listing["results"][0]["latest_error"] is None

    def test_a_destination_needs_an_integration(self) -> None:
        response = self.client.post(self.base, {"type": ExternalDataDestination.Type.POSTGRES, "name": "no creds"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "integration" in response.json()["attr"]

    def test_the_integration_must_match_the_destination_type(self) -> None:
        # Postgres needs a postgresql integration, not a Snowflake one.
        snowflake_integration = self._integration(Integration.IntegrationKind.SNOWFLAKE)

        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.POSTGRES,
                "name": "mismatched",
                "integration": snowflake_integration.pk,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "integration" in response.json()["attr"]

    @parameterized.expand(
        [
            (CheckFailure.UNREACHABLE, "integration"),
            (CheckFailure.AUTHENTICATION, "integration"),
            (CheckFailure.UNKNOWN_DATABASE, "config"),
            (CheckFailure.MISSING_PRIVILEGE, "config"),
        ]
    )
    def test_a_postgres_destination_that_fails_the_connection_test_is_not_created(
        self, failure: CheckFailure, expected_field: str
    ) -> None:
        self.check_connection.side_effect = DestinationConnectionCheckError(failure)

        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.POSTGRES,
                "name": "unusable",
                "integration": self._integration().pk,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == expected_field
        assert response.json()["detail"] == FAILURE_MESSAGES[failure]
        assert not ExternalDataDestination.objects.for_team(self.team.pk).filter(name="unusable").exists()

    def test_the_connection_test_gets_the_requested_config(self) -> None:
        integration = self._integration()

        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.POSTGRES,
                "name": "with config",
                "integration": integration.pk,
                "config": {"database": "analytics", "schema": "posthog"},
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        self.check_connection.assert_called_once_with(integration, {"database": "analytics", "schema": "posthog"})

    @parameterized.expand(
        [
            (
                "bigquery",
                ExternalDataDestination.Type.BIGQUERY,
                Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT,
                {"dataset": "analytics", "project": "acme-project"},
                "BigQueryCreateDataset",
                {
                    "project_id": "acme-project",
                    "dataset_id": "analytics",
                    "table_id": f"{CONNECTION_TEST_TABLE_PREFIX}_abc123",
                },
            ),
            (
                "bigquery_aliases_without_project",
                ExternalDataDestination.Type.BIGQUERY,
                Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT,
                {"dataset_id": "analytics"},
                "BigQueryCreateDataset",
                {
                    "project_id": None,
                    "dataset_id": "analytics",
                    "table_id": f"{CONNECTION_TEST_TABLE_PREFIX}_abc123",
                },
            ),
            (
                "aws_s3",
                ExternalDataDestination.Type.S3,
                Integration.IntegrationKind.AWS_S3,
                {"bucket": "/my-bucket/", "region": " us-east-1 ", "prefix": "posthog"},
                "AwsS3",
                {"bucket_name": "my-bucket", "region": "us-east-1"},
            ),
            (
                "s3_compatible",
                ExternalDataDestination.Type.S3,
                Integration.IntegrationKind.S3_COMPATIBLE,
                {"bucket_name": "my-bucket"},
                "S3Compatible",
                {"bucket_name": "my-bucket", "region": None},
            ),
            (
                "azure_blob",
                ExternalDataDestination.Type.AZURE_BLOB,
                Integration.IntegrationKind.AZURE_BLOB,
                {"container": "exports"},
                "AzureBlob",
                {"container_name": "exports"},
            ),
            (
                "snowflake",
                ExternalDataDestination.Type.SNOWFLAKE,
                Integration.IntegrationKind.SNOWFLAKE,
                {"database": "ANALYTICS", "warehouse": "COMPUTE_WH"},
                "Snowflake",
                {"database": "ANALYTICS", "schema": "PUBLIC", "warehouse": "COMPUTE_WH", "role": None},
            ),
            (
                "databricks",
                ExternalDataDestination.Type.DATABRICKS,
                Integration.IntegrationKind.DATABRICKS,
                {"http_path": "/sql/1.0/warehouses/abc"},
                "Databricks",
                {
                    "catalog": "main",
                    "schema": "default",
                    "http_path": "/sql/1.0/warehouses/abc",
                    "table_name": f"{CONNECTION_TEST_TABLE_PREFIX}_abc123",
                },
            ),
        ]
    )
    def test_creating_a_destination_runs_its_connection_test(
        self,
        _name: str,
        destination_type: str,
        kind: str,
        config: dict,
        expected_test: str,
        expected_config: dict,
    ) -> None:
        integration = self._integration(kind)
        self.describe_test.return_value = _destination_test(2)

        response = self.client.post(
            self.base,
            {"type": destination_type, "name": "tested", "integration": integration.pk, "config": config},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        self.describe_test.assert_called_once_with(expected_test)
        self.resolve_test_config.assert_called_once_with(
            self.team.pk, destination_type=expected_test, config=expected_config, integration_id=integration.pk
        )
        assert [call.kwargs for call in self.run_test_step.call_args_list] == [
            {"destination_type": expected_test, "config": {"resolved": True}, "step": step} for step in range(2)
        ]
        self.check_connection.assert_not_called()

    def test_each_connection_test_run_uses_its_own_scratch_table(self) -> None:
        names = {new_connection_test_table() for _ in range(5)}

        assert len(names) == 5
        assert all(name.startswith(f"{CONNECTION_TEST_TABLE_PREFIX}_") for name in names)

    @parameterized.expand(
        [
            # BigQuery's first three steps check the service account and project on the integration.
            (
                "credential_step",
                ExternalDataDestination.Type.BIGQUERY,
                Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT,
                ("Skipped", "Failed"),
                1,
                "integration",
            ),
            (
                "target_step",
                ExternalDataDestination.Type.BIGQUERY,
                Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT,
                ("Skipped", "Skipped", "Passed", "Failed"),
                3,
                "config",
            ),
            (
                "assume_role",
                ExternalDataDestination.Type.S3,
                Integration.IntegrationKind.AWS_S3,
                ("Failed",),
                0,
                "integration",
            ),
            (
                "bucket",
                ExternalDataDestination.Type.S3,
                Integration.IntegrationKind.S3_COMPATIBLE,
                ("Failed",),
                0,
                "config",
            ),
        ]
    )
    def test_a_destination_that_fails_a_connection_test_step_is_not_created(
        self,
        _name: str,
        destination_type: str,
        kind: str,
        statuses: tuple[str, ...],
        failed_step: int,
        expected_field: str,
    ) -> None:
        self.describe_test.return_value = _destination_test(5)
        self.run_test_step.side_effect = _step_results(*statuses)

        response = self.client.post(
            self.base,
            {"type": destination_type, "name": "unusable", "integration": self._integration(kind).pk},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == expected_field
        assert response.json()["detail"] == f"Step {failed_step}: Step {failed_step} said no"
        assert self.run_test_step.call_count == failed_step + 1
        assert not ExternalDataDestination.objects.for_team(self.team.pk).filter(name="unusable").exists()

    @parameterized.expand(
        [
            (ExternalDataDestination.Type.POSTGRES, Integration.IntegrationKind.POSTGRESQL),
            (ExternalDataDestination.Type.REDSHIFT, Integration.IntegrationKind.AWS_REDSHIFT),
        ]
    )
    def test_types_without_a_batch_export_test_skip_it(self, destination_type: str, kind: str) -> None:
        self._create_destination(type=destination_type, integration=self._integration(kind).pk)

        self.describe_test.assert_not_called()
        self.run_test_step.assert_not_called()

    @parameterized.expand(
        [
            ("password_needs_no_host", "password", {}, {}, None),
            ("role_with_cluster_host", "role", {}, {"host": REDSHIFT_CLUSTER_HOST}, None),
            ("role_with_cluster_host_and_port", "role", {}, {"host": REDSHIFT_CLUSTER_HOST, "port": 5440}, None),
            ("access_key_with_cluster_host", "access_key", {}, {"host": REDSHIFT_CLUSTER_HOST}, None),
            ("host_with_stray_space", "access_key", {}, {"host": f" {REDSHIFT_CLUSTER_HOST} "}, None),
            (
                "role_with_workgroup_host_and_arn",
                "role",
                {"workgroup_arn": REDSHIFT_WORKGROUP_ARN},
                {"host": REDSHIFT_WORKGROUP_HOST},
                None,
            ),
            ("access_key_with_workgroup_host", "access_key", {}, {"host": REDSHIFT_WORKGROUP_HOST}, None),
            ("role_without_host", "role", {}, {}, "Add the cluster endpoint"),
            ("access_key_without_host", "access_key", {}, {}, "Add the cluster endpoint"),
            ("role_with_blank_host", "role", {}, {"host": "  "}, "Add the cluster endpoint"),
            ("host_not_a_redshift_endpoint", "role", {}, {"host": "db.example.com"}, "not a recognized"),
            ("role_with_workgroup_host_no_arn", "role", {}, {"host": REDSHIFT_WORKGROUP_HOST}, "workgroup_arn"),
            (
                "role_with_workgroup_arn_in_another_account",
                "role",
                {"workgroup_arn": REDSHIFT_WORKGROUP_ARN.replace("123456789012", "210987654321")},
                {"host": REDSHIFT_WORKGROUP_HOST},
                "does not match",
            ),
            ("port_zero", "role", {}, {"host": REDSHIFT_CLUSTER_HOST, "port": 0}, "Port must be"),
            ("port_too_large", "role", {}, {"host": REDSHIFT_CLUSTER_HOST, "port": 70000}, "Port must be"),
            ("port_as_text", "role", {}, {"host": REDSHIFT_CLUSTER_HOST, "port": "5439"}, "Port must be"),
        ]
    )
    def test_a_redshift_destination_names_the_cluster_when_its_connection_has_none(
        self, _name: str, mode: str, integration_config: dict, target: dict, error: str | None
    ) -> None:
        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.REDSHIFT,
                "name": "analytics redshift",
                "integration": self._redshift_integration(mode, **integration_config).pk,
                "config": {"database": "dev", "schema": "public", **target},
            },
            format="json",
        )

        if error is None:
            assert response.status_code == status.HTTP_201_CREATED, response.json()
            if "host" in target:
                assert response.json()["config"]["host"] == target["host"].strip()
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "config"
            assert error in response.json()["detail"]

    @parameterized.expand(
        [
            ("empty", {}, {}, "host, port, username or password"),
            ("no_password", {"host": "my-cluster.example.com", "port": 5439, "user": "posthog"}, {}, "password"),
            (
                "blank_password",
                {"host": "my-cluster.example.com", "port": 5439, "user": "posthog"},
                {"password": ""},
                "password",
            ),
            ("no_host", {"port": 5439, "user": "posthog"}, {"password": "fake-secret"}, "host"),
            ("blank_host", {"host": "  ", "port": 5439, "user": "posthog"}, {"password": "fake-secret"}, "host"),
            ("no_port", {"host": "my-cluster.example.com", "user": "posthog"}, {"password": "fake-secret"}, "port"),
            (
                "no_user",
                {"host": "my-cluster.example.com", "port": 5439},
                {"password": "fake-secret"},
                "username",
            ),
        ]
    )
    def test_a_redshift_destination_rejects_an_incomplete_password_connection(
        self, _name: str, config: dict, sensitive_config: dict, missing: str
    ) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.AWS_REDSHIFT,
            integration_id=f"redshift-incomplete-{_name}",
            config=config,
            sensitive_config=sensitive_config,
        )

        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.REDSHIFT,
                "name": "broken redshift",
                "integration": integration.pk,
                "config": {"database": "dev", "schema": "public", "host": REDSHIFT_CLUSTER_HOST},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "integration"
        assert f"This Redshift connection has no {missing}." in response.json()["detail"]
        assert "fake-secret" not in response.content.decode()
        assert not ExternalDataDestination.objects.for_team(self.team.pk).filter(name="broken redshift").exists()

    @parameterized.expand(
        [
            ("another_host", {"host": "other.abc123.us-east-1.redshift.amazonaws.com"}, "keeps the host"),
            ("port_negative", {"port": -1}, "Port must be"),
            ("port_too_large", {"port": 70000}, "Port must be"),
            ("port_as_text", {"port": "5440"}, "Port must be"),
            ("port_as_bool", {"port": True}, "Port must be"),
            ("valid_port", {"port": 5440}, None),
        ]
    )
    def test_a_redshift_destination_update_keeps_the_host_and_checks_the_port(
        self, _name: str, patch: dict, error: str | None
    ) -> None:
        created = {"database": "dev", "schema": "public", "host": REDSHIFT_CLUSTER_HOST, "port": 5439}
        destination = self._create_destination(
            type=ExternalDataDestination.Type.REDSHIFT,
            integration=self._redshift_integration("access_key").pk,
            config=created,
        )

        response = self.client.patch(f"{self.base}/{destination.id}", {"config": patch}, format="json")

        destination.refresh_from_db()
        if error is None:
            assert response.status_code == status.HTTP_200_OK, response.json()
            assert destination.config == {**created, **patch}
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert response.json()["attr"] == "config"
            assert error in response.json()["detail"]
            assert destination.config == created

    @parameterized.expand(
        [
            ("date_folders", "exports/{year}/{month}/{day}/{table}/", status.HTTP_201_CREATED),
            ("unknown_variable", "{year}/{foo}/", status.HTTP_400_BAD_REQUEST),
            ("format_spec", "{year:>2000000000}", status.HTTP_400_BAD_REQUEST),
            ("empty_braces", "a{}b", status.HTTP_400_BAD_REQUEST),
            ("attribute", "{table.foo}", status.HTTP_400_BAD_REQUEST),
            ("escaped_brace", "{{table}}", status.HTTP_400_BAD_REQUEST),
            ("too_long", "{table}" * 147, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_a_prefix_may_only_use_the_documented_variables(self, _name: str, prefix: str, expected: int) -> None:
        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.S3,
                "name": "dated s3",
                "integration": self._integration(Integration.IntegrationKind.AWS_S3).pk,
                "config": {"bucket": "my-bucket", "region": "us-east-1", "prefix": prefix},
            },
            format="json",
        )

        assert response.status_code == expected, response.json()
        if expected == status.HTTP_400_BAD_REQUEST:
            assert response.json()["attr"] == "config"
            assert "prefix" in response.json()["detail"]

    @parameterized.expand(
        [
            ("list_on_create", "create", ["invalid"]),
            ("text_on_create", "create", "invalid"),
            ("number_on_create", "create", 5439),
            ("list_on_update", "update", ["invalid"]),
            ("text_on_update", "update", "invalid"),
        ]
    )
    def test_a_destination_config_must_be_an_object(self, _name: str, action: str, config: object) -> None:
        integration = self._redshift_integration("role")
        if action == "create":
            response = self.client.post(
                self.base,
                {
                    "type": ExternalDataDestination.Type.REDSHIFT,
                    "name": "malformed redshift",
                    "integration": integration.pk,
                    "config": config,
                },
                format="json",
            )
        else:
            destination = self._create_destination(
                type=ExternalDataDestination.Type.REDSHIFT,
                name="malformed redshift",
                integration=integration.pk,
                config={"database": "dev", "schema": "public", "host": REDSHIFT_CLUSTER_HOST},
            )
            response = self.client.patch(f"{self.base}/{destination.id}", {"config": config}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "config"
        assert "Config must be an object" in response.json()["detail"]
        if action == "update":
            destination.refresh_from_db()
            assert destination.config == {"database": "dev", "schema": "public", "host": REDSHIFT_CLUSTER_HOST}

    def test_updating_a_destination_does_not_run_the_connection_test(self) -> None:
        destination = self._create_destination()
        self.check_connection.reset_mock()

        response = self.client.patch(f"{self.base}/{destination.id}", {"name": "renamed"})

        assert response.status_code == status.HTTP_200_OK
        self.check_connection.assert_not_called()

    def test_test_connection_returns_each_step_and_stops_at_the_first_failure(self) -> None:
        destination = self._create_destination(
            type=ExternalDataDestination.Type.BIGQUERY,
            integration=self._integration(Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT).pk,
            config={"dataset": "analytics"},
        )
        self.describe_test.return_value = _destination_test(3)
        self.run_test_step.side_effect = _step_results("Skipped", "Failed")

        response = self.client.post(f"{self.base}/{destination.id}/test_connection")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == {
            "steps": [
                {"name": "Step 0", "description": "Checks 0", "status": "Skipped", "message": "Step 0 said no"},
                {"name": "Step 1", "description": "Checks 1", "status": "Failed", "message": "Step 1 said no"},
                {"name": "Step 2", "description": "Checks 2", "status": None, "message": None},
            ]
        }

    @parameterized.expand(
        [
            (None, "Passed", None),
            (
                DestinationConnectionCheckError(CheckFailure.AUTHENTICATION),
                "Failed",
                FAILURE_MESSAGES[CheckFailure.AUTHENTICATION],
            ),
        ]
    )
    def test_test_connection_runs_the_postgres_check_as_one_step(
        self, error: Exception | None, expected_status: str, expected_message: str | None
    ) -> None:
        destination = self._create_destination(config={"database": "analytics"})

        with patch(
            "products.warehouse_sources.backend.presentation.destination_connection_testing.check_postgres_destination",
            side_effect=error,
        ) as check:
            response = self.client.post(f"{self.base}/{destination.id}/test_connection")

        assert response.status_code == status.HTTP_200_OK, response.json()
        check.assert_called_once_with(destination.integration, {"database": "analytics"})
        assert [(step["status"], step["message"]) for step in response.json()["steps"]] == [
            (expected_status, expected_message)
        ]

    @parameterized.expand(
        [
            (CheckFailure.AUTHENTICATION, "integration"),
            (CheckFailure.UNREACHABLE, "integration"),
            (CheckFailure.UNKNOWN_DATABASE, "config"),
            (CheckFailure.MISSING_PRIVILEGE, "config"),
        ]
    )
    def test_a_motherduck_destination_that_fails_the_connection_check_is_not_created(
        self, failure: CheckFailure, expected_field: str
    ) -> None:
        self.check_motherduck.side_effect = DestinationConnectionCheckError(failure, "MotherDuck said no")
        integration = self._integration(Integration.IntegrationKind.MOTHERDUCK)

        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.MOTHERDUCK,
                "name": "unusable",
                "integration": integration.pk,
                "config": {"database": "analytics"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == expected_field
        assert response.json()["detail"] == "MotherDuck said no"
        self.check_motherduck.assert_called_once_with(integration, {"database": "analytics"})
        assert not ExternalDataDestination.objects.for_team(self.team.pk).filter(name="unusable").exists()

    @parameterized.expand(
        [
            ("schema_number", {"database": "analytics", "schema": 123}),
            ("database_list", {"database": ["analytics"]}),
            ("schema_control_character", {"database": "analytics", "schema": "main\u0000"}),
        ]
    )
    def test_a_motherduck_target_must_be_plain_text(self, _name: str, config: dict) -> None:
        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.MOTHERDUCK,
                "name": "bad target",
                "integration": self._integration(Integration.IntegrationKind.MOTHERDUCK).pk,
                "config": config,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "config"
        self.check_motherduck.assert_not_called()

    def test_a_motherduck_destination_cannot_be_created_while_its_flag_is_off(self) -> None:
        existing = self._create_destination(
            type=ExternalDataDestination.Type.MOTHERDUCK,
            integration=self._integration(Integration.IntegrationKind.MOTHERDUCK).pk,
            config={"database": "analytics"},
        )
        self.type_flag.return_value = False

        created = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.MOTHERDUCK,
                "name": "too early",
                "integration": self._integration(Integration.IntegrationKind.MOTHERDUCK).pk,
            },
        )
        renamed = self.client.patch(f"{self.base}/{existing.id}", {"name": "renamed"})

        assert created.status_code == status.HTTP_400_BAD_REQUEST
        assert created.json()["attr"] == "type"
        assert renamed.status_code == status.HTTP_200_OK, renamed.json()

    def test_test_connection_runs_the_motherduck_check_as_one_step(self) -> None:
        destination = self._create_destination(
            type=ExternalDataDestination.Type.MOTHERDUCK,
            integration=self._integration(Integration.IntegrationKind.MOTHERDUCK).pk,
            config={"database": "analytics"},
        )

        with patch(
            "products.warehouse_sources.backend.presentation.destination_connection_testing.check_motherduck_destination",
            side_effect=DestinationConnectionCheckError(CheckFailure.AUTHENTICATION, "MotherDuck said no"),
        ) as check:
            response = self.client.post(f"{self.base}/{destination.id}/test_connection")

        assert response.status_code == status.HTTP_200_OK, response.json()
        check.assert_called_once_with(destination.integration, {"database": "analytics"})
        assert [(step["name"], step["status"], step["message"]) for step in response.json()["steps"]] == [
            ("Connect to MotherDuck", "Failed", "MotherDuck said no")
        ]

    def test_test_connection_rejects_destinations_without_a_test(self) -> None:
        redshift = self._create_destination(
            type=ExternalDataDestination.Type.REDSHIFT,
            integration=self._integration(Integration.IntegrationKind.AWS_REDSHIFT).pk,
        )
        warehouse = get_or_create_warehouse_destination(self.team.pk)

        for destination in (redshift, warehouse):
            response = self.client.post(f"{self.base}/{destination.id}/test_connection")

            assert response.status_code == status.HTTP_400_BAD_REQUEST, destination.type
            assert response.json()["attr"] == "type"

    def test_the_posthog_warehouse_is_not_user_managed(self) -> None:
        response = self.client.post(self.base, {"type": ExternalDataDestination.Type.POSTHOG_WAREHOUSE, "name": "mine"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_the_connection_cannot_be_changed(self) -> None:
        # Repointing at another server strands everything already synced there, so a second
        # destination is the supported route rather than editing this one.
        destination = self._create_destination()
        other = self._integration()

        response = self.client.patch(f"{self.base}/{destination.id}", {"integration": other.pk})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "integration" in response.json()["attr"]

    @parameterized.expand(
        [
            (ExternalDataDestination.Type.POSTGRES, Integration.IntegrationKind.POSTGRESQL, ("database", "schema")),
            (ExternalDataDestination.Type.REDSHIFT, Integration.IntegrationKind.AWS_REDSHIFT, ("database", "schema")),
            (ExternalDataDestination.Type.SNOWFLAKE, Integration.IntegrationKind.SNOWFLAKE, ("database", "schema")),
            (ExternalDataDestination.Type.DATABRICKS, Integration.IntegrationKind.DATABRICKS, ("catalog", "schema")),
            (
                ExternalDataDestination.Type.BIGQUERY,
                Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT,
                ("dataset", "project"),
            ),
            (ExternalDataDestination.Type.S3, Integration.IntegrationKind.AWS_S3, ("bucket", "prefix")),
            (
                ExternalDataDestination.Type.AZURE_BLOB,
                Integration.IntegrationKind.AZURE_BLOB,
                ("container_name", "prefix"),
            ),
            (ExternalDataDestination.Type.MOTHERDUCK, Integration.IntegrationKind.MOTHERDUCK, ("database", "schema")),
        ]
    )
    def test_the_target_cannot_be_changed(self, destination_type: str, kind: str, fields: tuple[str, ...]) -> None:
        # Every type pins where its rows land, on its own field names. A type missing from
        # `RETARGETING_FIELDS_BY_TYPE` would accept a retarget silently and strand everything
        # already written there.
        destination = self._create_destination(
            type=destination_type,
            integration=self._integration(kind).pk,
            config=dict.fromkeys(fields, "original"),
        )

        for field in fields:
            response = self.client.patch(f"{self.base}/{destination.id}", {"config": {field: "somewhere_else"}})

            assert response.status_code == status.HTTP_400_BAD_REQUEST, f"{destination_type}.{field}"
            assert "config" in response.json()["attr"], f"{destination_type}.{field}"

    @parameterized.expand(
        [
            (ExternalDataDestination.Type.S3, Integration.IntegrationKind.AWS_S3, "bucket", "bucket_name"),
            (
                ExternalDataDestination.Type.AZURE_BLOB,
                Integration.IntegrationKind.AZURE_BLOB,
                "container_name",
                "container",
            ),
        ]
    )
    def test_the_target_cannot_be_changed_through_its_alias(
        self, destination_type: str, kind: str, stored: str, alias: str
    ) -> None:
        # These writers read either spelling, so guarding only the preferred one would let a
        # retarget through under the other name.
        destination = self._create_destination(
            type=destination_type, integration=self._integration(kind).pk, config={stored: "original"}
        )

        response = self.client.patch(f"{self.base}/{destination.id}", {"config": {alias: "somewhere_else"}})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "config" in response.json()["attr"]

    def test_the_name_can_still_be_changed(self) -> None:
        destination = self._create_destination()

        response = self.client.patch(f"{self.base}/{destination.id}", {"name": "renamed"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        destination.refresh_from_db()
        assert destination.name == "renamed"

    def test_resending_the_same_target_is_not_a_change(self) -> None:
        # A form that posts every field back must not be rejected for the fields it left alone.
        destination = self._create_destination()

        response = self.client.patch(
            f"{self.base}/{destination.id}",
            {"name": "renamed", "integration": destination.integration_id, "config": destination.config},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            ("s3_bucket", ExternalDataDestination.Type.S3, Integration.IntegrationKind.AWS_S3, "bucket", True),
            (
                "s3_bucket_alias",
                ExternalDataDestination.Type.S3,
                Integration.IntegrationKind.AWS_S3,
                "bucket_name",
                True,
            ),
            ("s3_region", ExternalDataDestination.Type.S3, Integration.IntegrationKind.AWS_S3, "region", True),
            ("s3_prefix", ExternalDataDestination.Type.S3, Integration.IntegrationKind.AWS_S3, "prefix", False),
            (
                "azure_container",
                ExternalDataDestination.Type.AZURE_BLOB,
                Integration.IntegrationKind.AZURE_BLOB,
                "container_name",
                True,
            ),
            (
                "azure_container_alias",
                ExternalDataDestination.Type.AZURE_BLOB,
                Integration.IntegrationKind.AZURE_BLOB,
                "container",
                True,
            ),
            (
                "postgres_schema",
                ExternalDataDestination.Type.POSTGRES,
                Integration.IntegrationKind.POSTGRESQL,
                "schema",
                False,
            ),
            (
                "motherduck_database",
                ExternalDataDestination.Type.MOTHERDUCK,
                Integration.IntegrationKind.MOTHERDUCK,
                "database",
                True,
            ),
        ]
    )
    def test_a_name_saved_with_a_stray_space_is_trimmed(
        self, _name: str, destination_type: str, kind: str, field: str, trimmed: bool
    ) -> None:
        destination = self._create_destination(
            type=destination_type, integration=self._integration(kind).pk, config={field: " example-name "}
        )

        assert destination.config[field] == ("example-name" if trimmed else " example-name ")

    @parameterized.expand([("resent_as_stored", " example-bucket"), ("resent_trimmed", "example-bucket")])
    def test_a_bucket_saved_before_trimming_can_still_be_edited(self, _name: str, resent: str) -> None:
        destination = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            type=ExternalDataDestination.Type.S3,
            name="exports",
            integration=self._integration(Integration.IntegrationKind.AWS_S3),
            config={"bucket": " example-bucket", "region": "us-east-1"},
        )

        response = self.client.patch(f"{self.base}/{destination.id}", {"config": {"bucket": resent}})

        assert response.status_code == status.HTTP_200_OK, response.json()
        destination.refresh_from_db()
        assert destination.config == {"bucket": "example-bucket", "region": "us-east-1"}

    def test_a_partial_config_update_keeps_the_fields_it_did_not_mention(self) -> None:
        # `config` is one JSON blob. A PATCH naming only the key it means to change must not
        # replace the whole blob and silently drop the target fields alongside it.
        destination = self._create_destination(config={"database": "analytics", "schema": "public"})

        response = self.client.patch(f"{self.base}/{destination.id}", {"config": {"ssl_mode": "require"}})

        assert response.status_code == status.HTTP_200_OK, response.json()
        destination.refresh_from_db()
        assert destination.config == {"database": "analytics", "schema": "public", "ssl_mode": "require"}

    def test_delete_detaches_everything_that_synced_to_it(self) -> None:
        destination = self._create_destination()
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=destination
        )
        ExternalDataSchemaDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, schema=self.schema, destination=destination
        )

        response = self.client.delete(f"{self.base}/{destination.id}")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        destination.refresh_from_db()
        assert destination.deleted is True
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0
        assert ExternalDataSchemaDestination.objects.for_team(self.team.pk).count() == 0

    def test_another_teams_destinations_are_not_visible(self) -> None:
        self._create_destination()
        other_team = self.create_team_with_organization(self.organization)

        listing = self.client.get(f"/api/projects/{other_team.pk}/external_data_destinations").json()

        assert listing["results"] == []

    def test_delete_requires_editor_on_every_wired_table(self) -> None:
        destination = self._create_destination()
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=destination
        )

        with patch.object(ExternalDataDestinationViewSet, "_assert_can_mutate", side_effect=PermissionDenied("nope")):
            response = self.client.delete(f"{self.base}/{destination.id}")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        destination.refresh_from_db()
        assert destination.deleted is False
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 1

    def test_update_requires_editor_on_every_wired_table(self) -> None:
        destination = self._create_destination()
        ExternalDataSchemaDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, schema=self.schema, destination=destination
        )

        with patch.object(ExternalDataDestinationViewSet, "_assert_can_mutate", side_effect=PermissionDenied("nope")):
            response = self.client.patch(f"{self.base}/{destination.id}", {"name": "renamed"})

        assert response.status_code == status.HTTP_403_FORBIDDEN
        destination.refresh_from_db()
        assert destination.name == "analytics postgres"


class TestAddSources(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        self.destination = self._create_destination()
        self.url = f"{self.base}/{self.destination.id}/add_sources/"

    def _source(self, name: str) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=self.team,
            source_id=name,
            connection_id=f"{name}-connection",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )

    def test_attaches_two_sources_and_keeps_existing_destinations(self) -> None:
        second = self._source("second")
        previous = self._create_destination(name="previous")
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=previous
        )

        response = self.client.post(self.url, {"source_ids": [str(self.source.id), str(second.id)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [entry["id"] for entry in response.json()["attached"]] == [str(self.source.id), str(second.id)]
        assert response.json()["skipped"] == []
        assert response.json()["tables_resyncing"] == 0
        links = ExternalDataSourceDestination.objects.for_team(self.team.pk)
        assert set(links.filter(source=self.source, enabled=True).values_list("destination_id", flat=True)) == {
            previous.id,
            self.destination.id,
        }
        assert list(links.filter(source=second, enabled=True).values_list("destination_id", flat=True)) == [
            self.destination.id
        ]

    def test_a_source_whose_table_keeps_history_needs_the_posthog_warehouse(self) -> None:
        self.schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        self.schema.sync_type_config = {"cdc_table_mode": "both", INCREMENTAL_HISTORY_KEY: True}
        self.schema.save()

        response = self.client.post(self.url, {"source_ids": [str(self.source.id)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["attached"] == []
        assert "PostHog warehouse" in response.json()["skipped"][0]["reason"]
        assert not ExternalDataSourceDestination.objects.for_team(self.team.pk).filter(source=self.source).exists()

    def test_already_attached_source_is_skipped_without_duplicate(self) -> None:
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=self.destination
        )

        response = self.client.post(self.url, {"source_ids": [str(self.source.id)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["attached"] == []
        assert response.json()["skipped"][0]["id"] == str(self.source.id)
        assert response.json()["skipped"][0]["reason"] == "Already attached."
        assert (
            ExternalDataSourceDestination.objects.for_team(self.team.pk)
            .filter(source=self.source, destination=self.destination)
            .count()
            == 1
        )

    def test_limit_skips_one_source_and_attaches_another(self) -> None:
        second = self._source("second")
        for index in range(10):
            other = ExternalDataDestination.objects.for_team(self.team.pk).create(
                team_id=self.team.pk, type=ExternalDataDestination.Type.POSTGRES, name=f"other-{index}"
            )
            ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
                team_id=self.team.pk, source=self.source, destination=other
            )

        response = self.client.post(self.url, {"source_ids": [str(self.source.id), str(second.id)]}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [entry["id"] for entry in response.json()["attached"]] == [str(second.id)]
        assert response.json()["skipped"][0]["id"] == str(self.source.id)
        assert "10 enabled destinations" in response.json()["skipped"][0]["reason"]
        assert (
            not ExternalDataSourceDestination.objects.for_team(self.team.pk)
            .filter(source=self.source, destination=self.destination)
            .exists()
        )

    @parameterized.expand([("empty", []), ("too_many", [str(uuid4()) for _ in range(51)])])
    def test_rejects_invalid_source_count(self, _name: str, source_ids: list[str]) -> None:
        response = self.client.post(self.url, {"source_ids": source_ids}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0

    def test_unknown_source_is_rejected_and_named(self) -> None:
        unknown = str(uuid4())

        response = self.client.post(self.url, {"source_ids": [str(self.source.id), unknown]}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert unknown in str(response.json())
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0

    def test_soft_deleted_destination_is_rejected(self) -> None:
        self.destination.deleted = True
        self.destination.save(update_fields=["deleted"])

        response = self.client.post(self.url, {"source_ids": [str(self.source.id)]}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0

    def test_resync_false_does_not_start_a_resync(self) -> None:
        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_destination.resync_schema"
        ) as resync:
            response = self.client.post(self.url, {"source_ids": [str(self.source.id)], "resync": False}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["tables_resyncing"] == 0
        resync.assert_not_called()

    def test_resync_true_only_starts_enabled_tables_on_new_sources(self) -> None:
        disabled = ExternalDataSchema.objects.create(
            team=self.team, source=self.source, name="disabled", should_sync=False
        )
        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_destination.resync_schema",
            return_value=Response(status=status.HTTP_200_OK),
        ) as resync:
            response = self.client.post(self.url, {"source_ids": [str(self.source.id)], "resync": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["tables_resyncing"] == 1
        resync.assert_called_once()
        assert resync.call_args.args[0].id == self.schema.id
        assert resync.call_args.args[0].id != disabled.id

    def test_rejects_system_managed_sources(self) -> None:
        self.source.connection_metadata = {"system_managed": True}
        self.source.save(update_fields=["connection_metadata"])

        response = self.client.post(self.url, {"source_ids": [str(self.source.id)], "resync": True}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0

    def test_resync_true_rejected_before_attaching_when_syncs_are_paused(self) -> None:
        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_destination.is_any_external_data_schema_paused",
            return_value=True,
        ):
            response = self.client.post(self.url, {"source_ids": [str(self.source.id)], "resync": True}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0

    def test_resync_failure_is_reported_and_links_are_kept(self) -> None:
        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_destination.resync_schema",
            return_value=Response(status=status.HTTP_400_BAD_REQUEST, data={"detail": "boom"}),
        ):
            response = self.client.post(self.url, {"source_ids": [str(self.source.id)], "resync": True}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["tables_resyncing"] == 0
        assert [failure["schema_id"] for failure in body["resync_failures"]] == [str(self.schema.id)]
        assert len(body["attached"]) == 1
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 1

    def test_requires_editor_on_selected_source_tables(self) -> None:
        table = DataWarehouseTable.objects.create(name="charges", team=self.team, external_data_source=self.source)
        self.schema.table = table
        self.schema.save(update_fields=["table"])

        original = UserAccessControl.get_user_access_level

        def access_level(uac: UserAccessControl, obj: object, *args: object, **kwargs: object) -> str | None:
            # Only the source and its table are overridden; the team keeps its real project-level access.
            if obj == table:
                return "viewer"
            if obj == self.source:
                return "editor"
            return original(uac, obj, *args, **kwargs)  # type: ignore[arg-type]

        with patch.object(UserAccessControl, "get_user_access_level", access_level):
            response = self.client.post(self.url, {"source_ids": [str(self.source.id)]}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert ExternalDataSourceDestination.objects.for_team(self.team.pk).count() == 0

    def test_requires_editor_on_tables_already_wired_to_destination(self) -> None:
        second = self._source("second")
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=self.destination
        )

        with patch.object(ExternalDataDestinationViewSet, "_assert_can_mutate", side_effect=PermissionDenied("nope")):
            response = self.client.post(self.url, {"source_ids": [str(second.id)]}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert (
            not ExternalDataSourceDestination.objects.for_team(self.team.pk)
            .filter(source=second, destination=self.destination)
            .exists()
        )


class TestSyncedSources(DestinationAPITestBase):
    def _listing(self) -> dict:
        results = self.client.get(self.base).json()["results"]
        return {row["name"]: row["synced_sources"] for row in results}

    def test_a_source_linked_to_a_destination_is_listed_against_it(self) -> None:
        destination = self._create_destination()
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=destination
        )

        listed = self._listing()["analytics postgres"]

        assert [entry["source_type"] for entry in listed] == ["Stripe"]
        assert listed[0]["via_table_override"] is False

    def test_a_source_reaching_it_only_through_one_table_is_marked_as_such(self) -> None:
        destination = self._create_destination()
        ExternalDataSchemaDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, schema=self.schema, destination=destination
        )

        listed = self._listing()["analytics postgres"]

        assert [entry["via_table_override"] for entry in listed] == [True]

    def test_a_source_nobody_configured_is_listed_against_the_posthog_warehouse(self) -> None:
        # It has no links, but it is not syncing nowhere: it writes to the warehouse by default,
        # so deleting or editing that destination does affect it.
        get_or_create_warehouse_destination(self.team.pk)

        listed = self._listing()["PostHog warehouse"]

        assert [entry["source_type"] for entry in listed] == ["Stripe"]

    def test_a_configured_source_stops_counting_against_the_warehouse(self) -> None:
        get_or_create_warehouse_destination(self.team.pk)
        destination = self._create_destination()
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=destination
        )

        listed = self._listing()

        assert listed["PostHog warehouse"] == []
        assert [entry["source_type"] for entry in listed["analytics postgres"]] == ["Stripe"]

    def test_a_deleted_source_is_not_listed(self) -> None:
        destination = self._create_destination()
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=destination
        )
        self.source.deleted = True
        self.source.save(update_fields=["deleted"])

        assert self._listing()["analytics postgres"] == []

    def test_listing_destinations_does_not_query_per_destination(self) -> None:
        # The point of the prefetch: adding destinations must not add queries per row, or this
        # scene degrades as a project grows.
        get_or_create_warehouse_destination(self.team.pk)
        first = self._create_destination(name="one", integration=self._integration().pk)
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=first
        )

        def count_queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                self.client.get(self.base)
            return len(captured)

        with_two = count_queries()
        for index in range(6):
            self._create_destination(name=f"extra {index}", integration=self._integration().pk)
        with_eight = count_queries()

        assert with_eight == with_two


@pytest.mark.ee
class TestSyncedSourcesAccessControl(DestinationAPITestBase):
    """A source blocked from a viewer must not leak its id/name/type through synced_sources
    just because it shares a destination with a source that viewer can see."""

    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        self.viewer = User.objects.create_and_join(self.organization, "viewer@posthog.com", "testtest")
        # Resource-level viewer access by default (needed just to list destinations at all —
        # the endpoint requires it, see `requires_resource_level_access` above), plus an
        # explicit `none` grant blocking one specific source below in each test.
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=None,
            access_level="viewer",
            organization_member=self.organization.memberships.get(user=self.viewer),
        )

    def test_a_source_the_viewer_cannot_see_is_omitted(self) -> None:
        hidden_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="hidden",
            connection_id="hidden-conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(hidden_source.id),
            access_level="none",
            organization_member=self.organization.memberships.get(user=self.viewer),
        )
        destination = self._create_destination()
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.source, destination=destination
        )
        ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=hidden_source, destination=destination
        )

        self.client.force_login(self.viewer)
        results = self.client.get(self.base).json()["results"]
        listed = next(row for row in results if row["name"] == "analytics postgres")["synced_sources"]

        assert [entry["id"] for entry in listed] == [str(self.source.id)]

    def test_the_unconfigured_warehouse_source_is_omitted_when_hidden(self) -> None:
        hidden_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="hidden",
            connection_id="hidden-conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(hidden_source.id),
            access_level="none",
            organization_member=self.organization.memberships.get(user=self.viewer),
        )
        get_or_create_warehouse_destination(self.team.pk)

        self.client.force_login(self.viewer)
        results = self.client.get(self.base).json()["results"]
        listed = next(row for row in results if row["name"] == "PostHog warehouse")["synced_sources"]

        assert [entry["id"] for entry in listed] == [str(self.source.id)]
        assert str(hidden_source.id) not in [entry["id"] for entry in listed]

    def test_delivery_failures_omit_a_source_the_viewer_cannot_see(self) -> None:
        hidden_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="hidden",
            connection_id="hidden-conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(hidden_source.id),
            access_level="none",
            organization_member=self.organization.memberships.get(user=self.viewer),
        )
        destination = self._create_destination()
        for source in (self.source, hidden_source):
            ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                status=ExternalDataJob.Status.FAILED,
                latest_error="analytics postgres: connection refused",
                destination_ids=[str(destination.id)],
            )

        self.client.force_login(self.viewer)
        results = self.client.get(f"{self.base}/{destination.id}/delivery_failures").json()["results"]

        assert [row["source_id"] for row in results] == [str(self.source.id)]

    def test_delivery_failures_omit_a_table_the_viewer_cannot_see(self) -> None:
        hidden_table = DataWarehouseTable.objects.create(
            name="charges", team=self.team, external_data_source=self.source
        )
        self.schema.table = hidden_table
        self.schema.save(update_fields=["table"])
        visible_schema = ExternalDataSchema.objects.create(team=self.team, source=self.source, name="customers")
        AccessControl.objects.create(
            team=self.team,
            resource="warehouse_table",
            resource_id=str(hidden_table.id),
            access_level="none",
            organization_member=self.organization.memberships.get(user=self.viewer),
        )
        destination = self._create_destination()
        for schema in (self.schema, visible_schema):
            ExternalDataJob.objects.create(
                team=self.team,
                pipeline=self.source,
                schema=schema,
                status=ExternalDataJob.Status.FAILED,
                latest_error="analytics postgres: connection refused",
                destination_ids=[str(destination.id)],
            )

        self.client.force_login(self.viewer)
        results = self.client.get(f"{self.base}/{destination.id}/delivery_failures").json()["results"]

        assert [row["schema_name"] for row in results] == ["customers"]


class TestDestinationLinkEndpoints(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        self.destination = self._create_destination()
        self.source_url = f"/api/projects/{self.team.pk}/external_data_sources/{self.source.id}/destinations"
        self.schema_url = f"/api/projects/{self.team.pk}/external_data_schemas/{self.schema.id}/destinations"

    def test_setting_source_destinations_round_trips(self) -> None:
        patch = self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        assert patch.status_code == status.HTTP_200_OK, patch.json()
        assert self.client.get(self.source_url).json()["destination_ids"] == [str(self.destination.id)]

    def test_setting_source_destinations_replaces_the_previous_set(self) -> None:
        other = self._create_destination(name="second", integration=self._integration().pk)
        self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        self.client.patch(self.source_url, {"destination_ids": [str(other.id)]})

        assert self.client.get(self.source_url).json()["destination_ids"] == [str(other.id)]

    @parameterized.expand(
        [
            ("edit_paused", "edit", ExternalDataDestination.Status.PAUSED),
            ("edit_failing", "edit", ExternalDataDestination.Status.FAILING),
            ("select_on_source", "source", ExternalDataDestination.Status.PAUSED),
            ("select_on_table", "schema", ExternalDataDestination.Status.PAUSED),
        ]
    )
    def test_a_user_turns_a_paused_destination_back_on(self, _name: str, action: str, status_before: str) -> None:
        other_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="other",
            connection_id="conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        paused = status_before == ExternalDataDestination.Status.PAUSED
        source_link = ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=other_source, destination=self.destination, enabled=not paused
        )
        schema_link = ExternalDataSchemaDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, schema=self.schema, destination=self.destination, enabled=not paused
        )
        ExternalDataDestination.objects.for_team(self.team.pk).filter(id=self.destination.id).update(
            status=status_before, consecutive_configuration_failures=3, latest_error="The host name does not exist."
        )

        if action == "edit":
            response = self.client.patch(f"{self.base}/{self.destination.id}", {"name": "fixed"})
        else:
            url = self.source_url if action == "source" else self.schema_url
            response = self.client.patch(url, {"destination_ids": [str(self.destination.id)]})

        assert response.status_code == status.HTTP_200_OK, response.json()
        if action == "edit":
            assert response.json()["status"] == ExternalDataDestination.Status.HEALTHY
        self.destination.refresh_from_db()
        assert self.destination.status == ExternalDataDestination.Status.HEALTHY
        assert self.destination.consecutive_configuration_failures == 0
        assert self.destination.latest_error == "The host name does not exist."
        source_link.refresh_from_db()
        assert source_link.enabled is True
        if action != "schema":
            schema_link.refresh_from_db()
            assert schema_link.enabled is True

    def test_selecting_a_destination_recovers_a_pause_that_races_with_selection(self) -> None:
        from products.warehouse_sources.backend.presentation.views.destination_links import _resolve_destinations

        def pause_after_resolving(*args, **kwargs):
            destinations = _resolve_destinations(*args, **kwargs)
            ExternalDataDestination.objects.for_team(self.team.pk).filter(id=self.destination.id).update(
                status=ExternalDataDestination.Status.PAUSED,
                consecutive_configuration_failures=3,
            )
            return destinations

        with patch(
            "products.warehouse_sources.backend.presentation.views.destination_links._resolve_destinations",
            side_effect=pause_after_resolving,
        ):
            response = self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        assert response.status_code == status.HTTP_200_OK, response.json()
        self.destination.refresh_from_db()
        assert self.destination.status == ExternalDataDestination.Status.HEALTHY
        assert self.destination.consecutive_configuration_failures == 0
        assert (
            ExternalDataSourceDestination.objects.for_team(self.team.pk)
            .get(source=self.source, destination=self.destination)
            .enabled
        )

    def test_an_unknown_destination_is_rejected(self) -> None:
        response = self.client.patch(self.source_url, {"destination_ids": ["00000000-0000-0000-0000-000000000000"]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_table_inherits_its_source_until_it_is_overridden(self) -> None:
        self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        body = self.client.get(self.schema_url).json()

        assert body["inherits_from_source"] is True
        assert body["destination_ids"] is None
        assert body["effective_destination_ids"] == [str(self.destination.id)]

    def test_overriding_a_table_stops_it_following_the_source(self) -> None:
        other = self._create_destination(name="table only", integration=self._integration().pk)
        self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        self.client.patch(self.schema_url, {"destination_ids": [str(other.id)]})

        body = self.client.get(self.schema_url).json()
        assert body["inherits_from_source"] is False
        assert body["effective_destination_ids"] == [str(other.id)]

    def test_clearing_the_override_restores_inheritance(self) -> None:
        other = self._create_destination(name="table only", integration=self._integration().pk)
        self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})
        self.client.patch(self.schema_url, {"destination_ids": [str(other.id)]})

        self.client.patch(self.schema_url, {"destination_ids": None})

        body = self.client.get(self.schema_url).json()
        assert body["inherits_from_source"] is True
        assert body["effective_destination_ids"] == [str(self.destination.id)]

    def test_an_empty_set_is_rejected_rather_than_silently_inheriting(self) -> None:
        # With no rows left there is nothing to tell "override with nothing" apart from "no
        # override", so accepting it would quietly fall back to the source's destinations.
        self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        response = self.client.patch(self.schema_url, {"destination_ids": []})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = self.client.get(self.schema_url).json()
        assert body["effective_destination_ids"] == [str(self.destination.id)]

    def test_a_source_cannot_be_left_with_no_destinations(self) -> None:
        response = self.client.patch(self.source_url, {"destination_ids": []})

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_rejected_override_leaves_the_previous_one_in_place(self) -> None:
        # There are no ATOMIC_REQUESTS, so clearing the override before validating the
        # replacement would commit the clear and re-route the table to its source.
        other = self._create_destination(name="table only", integration=self._integration().pk)
        self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})
        self.client.patch(self.schema_url, {"destination_ids": [str(other.id)]})

        response = self.client.patch(self.schema_url, {"destination_ids": ["00000000-0000-0000-0000-000000000000"]})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = self.client.get(self.schema_url).json()
        assert body["inherits_from_source"] is False
        assert body["destination_ids"] == [str(other.id)]

    def _keep_history(self, mode: str) -> None:
        self.schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        self.schema.sync_type_config = {
            "incremental_field": "created",
            "incremental_field_type": "datetime",
            "primary_key_columns": ["id"],
            "cdc_table_mode": mode,
            INCREMENTAL_HISTORY_KEY: mode != "consolidated",
        }
        self.schema.save()

    @parameterized.expand(
        [
            ("table_override_without_the_warehouse", "schema", "both", False, "PostHog warehouse"),
            ("source_set_without_the_warehouse", "source", "both", False, "charges: History tables"),
            ("history_only_beside_another_destination", "schema", "cdc_only", True, "other destinations"),
        ]
    )
    def test_a_table_that_keeps_history_keeps_the_posthog_warehouse(
        self, _name: str, level: str, mode: str, with_warehouse: bool, refusal: str
    ) -> None:
        self._keep_history(mode)
        warehouse = get_or_create_warehouse_destination(self.team.pk)
        destination_ids = [str(self.destination.id), *([str(warehouse.id)] if with_warehouse else [])]

        response = self.client.patch(
            self.source_url if level == "source" else self.schema_url, {"destination_ids": destination_ids}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert refusal in str(response.json())
        assert not ExternalDataSchemaDestination.objects.for_team(self.team.pk).filter(schema=self.schema).exists()
        assert not ExternalDataSourceDestination.objects.for_team(self.team.pk).filter(source=self.source).exists()

    def test_a_source_edit_leaves_a_table_with_its_own_destinations_alone(self) -> None:
        self._keep_history("both")
        warehouse = get_or_create_warehouse_destination(self.team.pk)
        assert self.client.patch(self.schema_url, {"destination_ids": [str(warehouse.id)]}).status_code == 200

        response = self.client.patch(self.source_url, {"destination_ids": [str(self.destination.id)]})

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            ("both_without_the_warehouse", "both", False, "PostHog warehouse"),
            ("history_only_beside_another_destination", "cdc_only", True, "other destinations"),
            ("both_beside_another_destination", "both", True, None),
        ]
    )
    def test_turning_history_on_needs_destinations_that_can_take_it(
        self, _name: str, mode: str, with_warehouse: bool, refusal: str | None
    ) -> None:
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        warehouse = get_or_create_warehouse_destination(self.team.pk)
        destination_ids = [str(self.destination.id), *([str(warehouse.id)] if with_warehouse else [])]
        assert self.client.patch(self.schema_url, {"destination_ids": destination_ids}).status_code == 200
        self._keep_history("consolidated")
        serializer = ExternalDataSchemaSerializer(
            self.schema,
            data={"cdc_table_mode": mode},
            partial=True,
            context={"team_id": self.team.pk, "post_commit_actions": []},
        )
        views = "products.warehouse_sources.backend.presentation.views.external_data_schema"

        with (
            patch(f"{views}.is_incremental_history_enabled_for_team", return_value=True),
            patch(f"{views}.is_any_external_data_schema_paused", return_value=False),
        ):
            serializer.is_valid(raise_exception=True)
            if refusal:
                with pytest.raises(ValidationError, match=refusal):
                    serializer.save()
            else:
                serializer.save()

        self.schema.refresh_from_db()
        assert self.schema.cdc_table_mode == ("consolidated" if refusal else mode)


@pytest.mark.ee
class TestDestinationResumeAccessControl(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.editor = User.objects.create_and_join(self.organization, "editor@posthog.com", "testtest")
        membership = self.organization.memberships.get(user=self.editor)
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=None,
            access_level="editor",
            organization_member=membership,
        )
        self.hidden_source = ExternalDataSource.objects.create(
            team=self.team,
            source_id="hidden",
            connection_id="hidden-conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        ExternalDataSchema.objects.create(team=self.team, source=self.hidden_source, name="hidden_table")
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(self.hidden_source.id),
            access_level="none",
            organization_member=membership,
        )
        self.destination = self._create_destination()
        self.hidden_link = ExternalDataSourceDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, source=self.hidden_source, destination=self.destination, enabled=False
        )
        ExternalDataDestination.objects.for_team(self.team.pk).filter(id=self.destination.id).update(
            status=ExternalDataDestination.Status.PAUSED
        )
        self.client.force_login(self.editor)

    @parameterized.expand([("edit",), ("select_on_source",), ("select_on_table",)])
    def test_resuming_requires_editor_access_to_every_wired_table(self, action: str) -> None:
        if action == "edit":
            response = self.client.patch(f"{self.base}/{self.destination.id}", {"name": "fixed"})
        elif action == "select_on_source":
            response = self.client.patch(
                f"/api/projects/{self.team.pk}/external_data_sources/{self.source.id}/destinations",
                {"destination_ids": [str(self.destination.id)]},
            )
        else:
            response = self.client.patch(
                f"/api/projects/{self.team.pk}/external_data_schemas/{self.schema.id}/destinations",
                {"destination_ids": [str(self.destination.id)]},
            )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        self.destination.refresh_from_db()
        self.hidden_link.refresh_from_db()
        assert self.destination.status == ExternalDataDestination.Status.PAUSED
        assert self.hidden_link.enabled is False


class TestDestinationIntegrationAccessControl(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()
        self.destination = self._create_destination(
            type=ExternalDataDestination.Type.MOTHERDUCK,
            integration=self._integration(Integration.IntegrationKind.MOTHERDUCK).pk,
            config={"database": "analytics"},
        )
        self.member = User.objects.create_and_join(self.organization, "member@posthog.com", "testtest")
        membership = self.organization.memberships.get(user=self.member)
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=None,
            access_level="editor",
            organization_member=membership,
        )
        AccessControl.objects.create(
            team=self.team,
            resource="integration",
            resource_id=str(self.destination.integration_id),
            access_level="none",
            organization_member=membership,
        )
        # Creating the shared destination above already ran the check once.
        self.check_motherduck.reset_mock()
        self.client.force_login(self.member)

    def test_a_member_cannot_create_a_destination_with_an_integration_they_are_denied(self) -> None:
        response = self.client.post(
            self.base,
            {
                "type": ExternalDataDestination.Type.MOTHERDUCK,
                "name": "borrowed",
                "integration": self.destination.integration_id,
                "config": {"database": "analytics"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "integration"
        self.check_motherduck.assert_not_called()

    def test_a_member_cannot_test_a_connection_with_an_integration_they_are_denied(self) -> None:
        with patch(
            "products.warehouse_sources.backend.presentation.destination_connection_testing.check_motherduck_destination"
        ) as check:
            response = self.client.post(f"{self.base}/{self.destination.id}/test_connection")

        assert response.status_code == status.HTTP_403_FORBIDDEN
        check.assert_not_called()


class TestDestinationConnectLinkQuery(SimpleTestCase):
    @parameterized.expand(
        [
            ("posthog_warehouse", {"destination_type": "PostHogWarehouse"}, "destination_type"),
            ("unknown_type", {"destination_type": "Oracle"}, "destination_type"),
            ("kind_of_another_type", {"destination_type": "S3", "integration_kind": "snowflake"}, "integration_kind"),
            (
                "second_kind_on_single_kind_type",
                {"destination_type": "Snowflake", "integration_kind": "aws-s3"},
                "integration_kind",
            ),
        ]
    )
    def test_rejects(self, _name: str, query: dict[str, str], field: str) -> None:
        serializer = DestinationConnectLinkQuerySerializer(data=query)

        assert not serializer.is_valid()
        assert field in serializer.errors


class TestDestinationConnectLink(DestinationAPITestBase):
    @parameterized.expand(
        [
            ("single_kind", "destination_type=Snowflake", "Snowflake", "snowflake", True),
            ("s3_defaults_to_aws", "destination_type=S3", "S3", "aws-s3", True),
            ("s3_compatible", "destination_type=S3&integration_kind=s3-compatible", "S3", "s3-compatible", True),
            ("untested_type", "destination_type=Redshift", "Redshift", "aws-redshift", False),
        ]
    )
    def test_points_at_the_connect_page_for_the_integration_kind(
        self, _name: str, query: str, destination_type: str, kind: str, tested_on_create: bool
    ) -> None:
        response = self.client.get(f"{self.base}/connect_link?{query}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        assert data["destination_type"] == destination_type
        assert data["integration_kind"] == kind
        url = urlparse(data["connect_url"])
        assert url.path == f"/project/{self.team.pk}/data-warehouse/connect-destination"
        assert parse_qs(url.query) == {"kind": [kind], "token": [data["connect_token"]]}
        assert len(data["connect_token"]) >= 40
        assert "external-data-destinations-connect-link-status" in data["instructions"]
        assert f"type='{destination_type}'" in data["instructions"]
        assert ("tests the connection" in data["instructions"]) == tested_on_create

    def _planned_item(self, team: Team, destination_type: str = "Postgres") -> WarehouseMigrationItem:
        return WarehouseMigrationItem.objects.for_team(team.pk).create(
            team_id=team.pk,
            migration=WarehouseMigration.objects.for_team(team.pk).create(team_id=team.pk, provider="fivetran"),
            vendor_connection_id="conn_shop",
            vendor_service="postgres",
            name="shop",
            verdict=WarehouseMigrationItem.Verdict.AS_IS,
            proposal=ItemProposal(
                source_type=ExternalDataSourceType.POSTGRES,
                prefix="shop",
                prefill={},
                schemas=None,
                sync_frequency="6hour",
                sync_time_of_day=None,
                destination=ProposedDestination(
                    type=destination_type,
                    config={"host": "db.example.com", "port": 5432, "database": "analytics", "user": "loader"},
                ),
            ).to_json(),
        )

    @parameterized.expand(
        [
            ("planned_type", "own", "Postgres", status.HTTP_200_OK),
            ("other_team", "other", "Postgres", status.HTTP_400_BAD_REQUEST),
            ("type_mismatch", "own", "Snowflake", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_carries_a_migration_item_for_prefill(
        self, _name: str, owner: str, destination_type: str, expected_status: int
    ) -> None:
        team = self.team if owner == "own" else self.create_team_with_organization(organization=self.organization)
        item = self._planned_item(team)

        response = self.client.get(
            f"{self.base}/connect_link",
            {"destination_type": destination_type, "migration_item_id": str(item.id)},
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_200_OK:
            data = response.json()
            assert data["connect_url"].endswith(f"&migration_id={item.migration_id}&migration_item_id={item.id}")
            assert data["suggested_config"] == {"database": "analytics", "schema": "posthog_shop"}
            assert "suggested_config" in data["instructions"]
            assert "analytics" not in data["instructions"]

    @parameterized.expand(
        [
            ("matching_settings", "own", "Postgres", "db.example.com", 5432, status.HTTP_201_CREATED, None),
            ("port_as_text", "own", "Postgres", "db.example.com", "5432", status.HTTP_201_CREATED, None),
            (
                "changed_host",
                "own",
                "Postgres",
                "elsewhere.example.net",
                5432,
                status.HTTP_400_BAD_REQUEST,
                "integration",
            ),
            (
                "other_team_item",
                "other",
                "Postgres",
                "db.example.com",
                5432,
                status.HTTP_400_BAD_REQUEST,
                "migration_item_id",
            ),
            (
                "other_type_item",
                "own",
                "Snowflake",
                "db.example.com",
                5432,
                status.HTTP_400_BAD_REQUEST,
                "migration_item_id",
            ),
        ]
    )
    def test_create_rejects_an_integration_that_changes_the_migration_prefill(
        self,
        _name: str,
        item_owner: str,
        planned_type: str,
        host: str,
        port: int | str,
        expected_status: int,
        error_attr: str | None,
    ) -> None:
        team = self.team if item_owner == "own" else self.create_team_with_organization(organization=self.organization)
        item = self._planned_item(team, planned_type)
        integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.POSTGRESQL,
            integration_id="pg-shop",
            config={"host": host, "port": port, "user": "loader"},
        )

        response = self.client.post(
            self.base,
            {
                "type": "Postgres",
                "name": "shop",
                "integration": integration.pk,
                "config": {"database": "analytics", "schema": "posthog_shop"},
                "migration_item_id": str(item.id),
            },
            format="json",
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            self.check_connection.assert_called_once()
        else:
            assert response.json()["attr"] == error_attr
            self.check_connection.assert_not_called()

    @time_machine.travel("2026-03-01T12:00:00Z", tick=False)
    def test_each_link_gets_its_own_token_that_expires_after_the_ttl(self) -> None:
        first = self.client.get(f"{self.base}/connect_link?destination_type=Snowflake").json()
        second = self.client.get(f"{self.base}/connect_link?destination_type=Snowflake").json()

        assert first["connect_token"] != second["connect_token"]
        assert datetime.fromisoformat(first["expires_at"]) == datetime.fromisoformat("2026-03-01T12:00:00+00:00") + (
            CONNECT_TOKEN_TTL
        )


class TestDestinationConnectToken(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.SNOWFLAKE,
            integration_id="acme-account",
            config={"account": "acme", "user": "loader", "warehouse": "wh-config-only"},
            sensitive_config={"password": "hunter2-secret"},
        )

    def _link(self, destination_type: str = "Snowflake", **params: str) -> str:
        query = "&".join(f"{key}={value}" for key, value in {"destination_type": destination_type, **params}.items())
        response = self.client.get(f"{self.base}/connect_link?{query}")
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()["connect_token"]

    def _complete(self, token: str, integration_id: int) -> HttpResponse:
        return self.client.post(
            f"{self.base}/connect_link_complete",
            {"connect_token": token, "integration_id": integration_id},
            format="json",
        )

    def _status(self, token: str) -> dict:
        response = self.client.get(f"{self.base}/connect_link_status", {"connect_token": token})
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()

    def test_status_is_pending_until_the_page_reports_the_integration(self) -> None:
        token = self._link()

        assert self._status(token) == {
            "status": "pending",
            "integration_id": None,
            "integration_kind": "snowflake",
            "display_name": None,
        }

        completed = self._complete(token, self.integration.pk)

        assert completed.status_code == status.HTTP_200_OK, completed.content
        expected = {
            "status": "connected",
            "integration_id": self.integration.pk,
            "integration_kind": "snowflake",
            "display_name": self.integration.display_name,
        }
        assert json.loads(completed.content) == expected
        assert self._status(token) == expected

    def test_status_never_contains_integration_config_or_secrets(self) -> None:
        token = self._link()
        self._complete(token, self.integration.pk)

        body = self.client.get(f"{self.base}/connect_link_status", {"connect_token": token}).content.decode()

        for secret_or_config in ("hunter2-secret", "loader", "wh-config-only", "config"):
            assert secret_or_config not in body

    def test_s3_compatible_link_accepts_only_an_s3_compatible_integration(self) -> None:
        token = self._link("S3", integration_kind="s3-compatible")
        aws = self._integration(Integration.IntegrationKind.AWS_S3)
        compatible = self._integration(Integration.IntegrationKind.S3_COMPATIBLE)

        assert self._complete(token, aws.pk).status_code == status.HTTP_400_BAD_REQUEST
        assert self._complete(token, compatible.pk).status_code == status.HTTP_200_OK
        assert self._status(token)["integration_id"] == compatible.pk

    @parameterized.expand(
        [
            ("wrong_kind", status.HTTP_400_BAD_REQUEST),
            ("other_team_integration", status.HTTP_400_BAD_REQUEST),
            ("unknown_integration", status.HTTP_400_BAD_REQUEST),
            ("unknown_token", status.HTTP_404_NOT_FOUND),
            ("other_team_token", status.HTTP_404_NOT_FOUND),
            ("other_user_token", status.HTTP_403_FORBIDDEN),
            ("expired_token", status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_complete_rejects(self, case: str, expected_status: int) -> None:
        token = self._link()
        integration_id = self.integration.pk
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_user = User.objects.create_and_join(self.organization, "teammate@posthog.com", "testtest")
        if case == "wrong_kind":
            integration_id = self._integration(Integration.IntegrationKind.POSTGRESQL).pk
        elif case == "other_team_integration":
            integration_id = Integration.objects.create(
                team=other_team, kind=Integration.IntegrationKind.SNOWFLAKE, integration_id="theirs", config={}
            ).pk
        elif case == "unknown_integration":
            integration_id = 987654
        elif case == "unknown_token":
            token = "not-a-real-token"
        elif case == "other_team_token":
            token = issue_connect_token(team_id=other_team.pk, user_id=self.user.pk, integration_kind="snowflake").token
        elif case == "other_user_token":
            token = issue_connect_token(team_id=self.team.pk, user_id=other_user.pk, integration_kind="snowflake").token

        if case == "expired_token":
            with time_machine.travel(timezone.now() + CONNECT_TOKEN_TTL + timedelta(seconds=1), tick=False):
                response = self._complete(token, integration_id)
        else:
            response = self._complete(token, integration_id)

        assert response.status_code == expected_status, response.content
        if case in ("other_team_token", "other_user_token"):
            return
        assert self._status(token)["status"] in ("pending", "expired")
        assert self._status(token)["integration_id"] is None

    def test_complete_is_idempotent_and_does_not_switch_integrations(self) -> None:
        token = self._link()
        other = Integration.objects.create(
            team=self.team, kind=Integration.IntegrationKind.SNOWFLAKE, integration_id="other-account", config={}
        )

        first = self._complete(token, self.integration.pk)
        repeat = self._complete(token, self.integration.pk)
        switch = self._complete(token, other.pk)

        assert first.status_code == repeat.status_code == status.HTTP_200_OK
        assert json.loads(repeat.content) == json.loads(first.content)
        assert switch.status_code == status.HTTP_400_BAD_REQUEST
        assert self._status(token)["integration_id"] == self.integration.pk

    def test_concurrent_completions_with_different_integrations_keep_the_first(self) -> None:
        token = self._link()
        other = Integration.objects.create(
            team=self.team, kind=Integration.IntegrationKind.SNOWFLAKE, integration_id="other-account", config={}
        )
        record_key = f"wh_dest_connect:{self.team.pk}:{token}"
        pending = cache.get(record_key)

        first = self._complete(token, other.pk)
        # The second tab read the token before the first save landed, so it still sees it pending.
        cache.set(record_key, pending)
        second = self._complete(token, self.integration.pk)

        assert first.status_code == status.HTTP_200_OK, first.content
        assert second.status_code == status.HTTP_400_BAD_REQUEST, second.content
        assert self._status(token)["integration_id"] is None

    @parameterized.expand([("unknown",), ("other_user",), ("other_team",), ("evicted",)])
    def test_status_of_a_token_the_user_cannot_read_is_expired(self, case: str) -> None:
        token = self._link()
        if case == "unknown":
            token = "not-a-real-token"
        elif case == "other_user":
            other_user = User.objects.create_and_join(self.organization, "teammate@posthog.com", "testtest")
            token = issue_connect_token(team_id=self.team.pk, user_id=other_user.pk, integration_kind="snowflake").token
        elif case == "other_team":
            other_team = Team.objects.create(organization=self.organization, name="Other")
            token = issue_connect_token(team_id=other_team.pk, user_id=self.user.pk, integration_kind="snowflake").token
        else:
            cache.clear()

        assert self._status(token) == {
            "status": "expired",
            "integration_id": None,
            "integration_kind": None,
            "display_name": None,
        }

    def test_status_expires_while_pending_but_a_connection_outlives_the_link(self) -> None:
        pending_token = self._link()
        connected_token = self._link()
        with time_machine.travel(timezone.now() + CONNECT_TOKEN_TTL - timedelta(minutes=1), tick=False):
            assert self._complete(connected_token, self.integration.pk).status_code == status.HTTP_200_OK

        with time_machine.travel(timezone.now() + CONNECT_TOKEN_TTL + timedelta(minutes=1), tick=False):
            assert self._status(pending_token)["status"] == "expired"
            assert self._status(connected_token)["status"] == "connected"

    def test_status_needs_a_token(self) -> None:
        response = self.client.get(f"{self.base}/connect_link_status")

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestDestinationAPIKeyScopes(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        self.destination = self._create_destination(
            type=ExternalDataDestination.Type.BIGQUERY,
            integration=self._integration(Integration.IntegrationKind.GOOGLE_CLOUD_SERVICE_ACCOUNT).pk,
            config={"dataset": "analytics"},
        )
        self.client.force_authenticate(None)

    @parameterized.expand(
        [
            ("external_data_source:read", "GET", "connect_link?destination_type=Postgres", status.HTTP_200_OK),
            ("external_data_source:read", "GET", "connect_link_status?connect_token=unknown", status.HTTP_200_OK),
            ("external_data_source:read", "POST", "connect_link_complete", status.HTTP_403_FORBIDDEN),
            # The write scope passes, then the body (which has no token) fails validation.
            ("external_data_source:write", "POST", "connect_link_complete", status.HTTP_400_BAD_REQUEST),
            ("external_data_source:read", "POST", "{destination}/add_sources", status.HTTP_403_FORBIDDEN),
            ("external_data_source:write", "POST", "{destination}/add_sources", status.HTTP_200_OK),
            ("external_data_source:read", "POST", "{destination}/test_connection", status.HTTP_403_FORBIDDEN),
            ("external_data_source:write", "POST", "{destination}/test_connection", status.HTTP_200_OK),
        ]
    )
    def test_custom_actions_map_to_scopes(self, scope: str, method: str, path: str, expected_status: int) -> None:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(user=self.user, label="test", secure_value=hash_key_value(value), scopes=[scope])

        response = self.client.generic(
            method,
            f"{self.base}/{path.format(destination=self.destination.id)}",
            json.dumps({"source_ids": [str(self.source.id)]}),
            content_type="application/json",
            headers={"authorization": f"Bearer {value}"},
        )

        assert response.status_code == expected_status, response.json()


class TestDeliveryFailures(DestinationAPITestBase):
    def setUp(self) -> None:
        super().setUp()
        self.destination = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            type=ExternalDataDestination.Type.REDSHIFT,
            name="Prod",
            integration=self._redshift_integration("password"),
            config={"database": "analytics", "schema": "raw"},
        )
        self.other_destination = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            type=ExternalDataDestination.Type.POSTGRES,
            name="Prod EU",
            integration=self._integration(),
            config={},
        )

    def _failed_job(self, latest_error: str | None, **overrides) -> ExternalDataJob:
        fields = {
            "team": self.team,
            "pipeline": self.source,
            "schema": self.schema,
            "status": ExternalDataJob.Status.FAILED,
            "latest_error": latest_error,
            "destination_ids": [str(self.destination.id)],
            "workflow_run_id": "run-1",
            **overrides,
        }
        return ExternalDataJob.objects.create(**fields)

    def _failures(self, destination: ExternalDataDestination | None = None) -> list[dict]:
        destination = destination or self.destination
        response = self.client.get(f"{self.base}/{destination.id}/delivery_failures")
        assert response.status_code == status.HTTP_200_OK, response.json()
        return response.json()["results"]

    @parameterized.expand(
        [
            ("direct", "Prod: relation does not exist", "relation does not exist", False),
            (
                "after_retries",
                "max retries exceeded: Prod: SSL connection closed",
                "SSL connection closed",
                False,
            ),
            (
                "configuration_error",
                "Prod: Destination configuration error. The user lacks privileges.",
                "Destination configuration error. The user lacks privileges.",
                True,
            ),
        ]
    )
    def test_returns_the_error_of_a_failed_delivery(
        self, _name: str, latest_error: str, expected_error: str, is_configuration_error: bool
    ) -> None:
        job = self._failed_job(latest_error)

        assert self._failures() == [
            {
                "job_id": str(job.id),
                "source_id": str(self.source.id),
                "source_name": "Stripe",
                "source_type": "Stripe",
                "schema_id": str(self.schema.id),
                "schema_name": "charges",
                "error": expected_error,
                "is_configuration_error": is_configuration_error,
                "created_at": job.created_at.isoformat().replace("+00:00", "Z"),
                "finished_at": None,
                "workflow_run_id": "run-1",
            }
        ]

    @parameterized.expand(
        [
            ("another_destination_failed", {"latest_error": "Prod EU: timeout"}),
            ("source_error_not_delivery", {"latest_error": "Stripe returned 401"}),
            ("run_did_not_deliver_here", {"destination_ids": []}),
            ("run_succeeded", {"status": ExternalDataJob.Status.COMPLETED}),
            ("no_error", {"latest_error": None}),
            ("too_old", {"created_at": timezone.now() - timedelta(days=15)}),
        ]
    )
    def test_omits_runs_that_are_not_a_recent_failure_of_this_destination(self, _name: str, overrides: dict) -> None:
        overrides = {"latest_error": "Prod: boom", **overrides}
        created_at = overrides.pop("created_at", None)
        job = self._failed_job(
            overrides.pop("latest_error"),
            destination_ids=overrides.pop(
                "destination_ids", [str(self.destination.id), str(self.other_destination.id)]
            ),
            **overrides,
        )
        if created_at is not None:
            ExternalDataJob.objects.filter(id=job.id).update(created_at=created_at)

        assert self._failures() == []

    def test_a_longer_destination_name_claims_its_own_failure(self) -> None:
        self._failed_job("Prod EU: timeout", destination_ids=[str(self.destination.id), str(self.other_destination.id)])

        assert self._failures() == []
        assert [row["error"] for row in self._failures(self.other_destination)] == ["timeout"]

    def test_omits_runs_of_another_team(self) -> None:
        other_team = Team.objects.create(organization=self.organization)
        other_source = ExternalDataSource.objects.create(
            team=other_team,
            source_id="other",
            connection_id="other-conn",
            status="Running",
            source_type=ExternalDataSourceType.STRIPE,
        )
        self._failed_job("Prod: boom", team=other_team, pipeline=other_source, schema=None)

        assert self._failures() == []

    @parameterized.expand([("long_password", "fake-secret"), ("short_password", "x9")])
    def test_masks_the_destination_credentials_in_the_error(self, _name: str, password: str) -> None:
        integration = self.destination.integration
        assert integration is not None
        integration.sensitive_config = {"password": password}
        integration.save(update_fields=["sensitive_config"])
        self._failed_job(f"Prod: login for posthog on my-cluster.example.com rejected the value {password}")

        [failure] = self._failures()

        assert failure["error"] == "login for posthog on my-cluster.example.com rejected the value ***"

    def test_masks_every_same_named_destination_on_the_run(self) -> None:
        twin = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            type=ExternalDataDestination.Type.REDSHIFT,
            name="Prod",
            integration=self._redshift_integration("password"),
            config={"database": "analytics", "schema": "raw"},
        )
        assert twin.integration is not None
        twin.integration.sensitive_config = {"password": "twin-secret"}
        twin.integration.save(update_fields=["sensitive_config"])
        self._failed_job(
            "Prod: login rejected the value twin-secret", destination_ids=[str(self.destination.id), str(twin.id)]
        )

        for destination in (self.destination, twin):
            assert [row["error"] for row in self._failures(destination)] == ["login rejected the value ***"]

    def test_hides_the_error_when_the_credentials_service_cannot_read_the_secrets(self) -> None:
        self._failed_job("Prod: login rejected the value secret-pass")
        other = self._failed_job("Prod: boom")
        ExternalDataJob.objects.filter(id=other.id).update(created_at=timezone.now() - timedelta(minutes=1))

        with patch(
            f"{DESTINATION_VIEWS}.source_helpers.get_integration_error_redaction_values",
            side_effect=UndecryptedIntegrationSecretError(),
        ):
            results = self._failures()

        assert [row["error"] for row in results] == [UNREADABLE_CREDENTIALS_ERROR, UNREADABLE_CREDENTIALS_ERROR]
        assert all("secret-pass" not in json.dumps(row) for row in results)

    @parameterized.expand(
        [
            ("top_level_secret", {"password": "gAAAAAnot-a-readable-token"}),
            ("nested_secret", {"auth": {"password": "gAAAAAnot-a-readable-token"}}),
            ("one_of_several_secrets", {"password": "readable", "token": "gAAAAAnot-a-readable-token"}),
        ]
    )
    def test_hides_the_error_when_a_stored_secret_is_still_ciphertext(self, _name: str, sensitive_config: dict) -> None:
        integration = self.destination.integration
        assert integration is not None
        integration.sensitive_config = sensitive_config
        integration.save(update_fields=["sensitive_config"])
        self._failed_job("Prod: login rejected the value secret-pass")

        results = self._failures()

        assert [row["error"] for row in results] == [UNREADABLE_CREDENTIALS_ERROR]
        assert "secret-pass" not in json.dumps(results)

    def test_still_masks_a_readable_destination_next_to_an_unreadable_one(self) -> None:
        other_integration = self.other_destination.integration
        assert other_integration is not None
        other_integration.sensitive_config = {"password": "gAAAAAnot-a-readable-token"}
        other_integration.save(update_fields=["sensitive_config"])
        integration = self.destination.integration
        assert integration is not None
        integration.sensitive_config = {"password": "prod-secret"}
        integration.save(update_fields=["sensitive_config"])
        self._failed_job(
            "Prod: login rejected the value prod-secret",
            destination_ids=[str(self.destination.id), str(self.other_destination.id)],
        )

        assert [row["error"] for row in self._failures()] == ["login rejected the value ***"]

    def test_finds_failures_older_than_a_page_of_other_failed_runs(self) -> None:
        now = timezone.now()
        own = self._failed_job("Prod: boom")
        others = [self._failed_job("Stripe returned 401") for _ in range(3)]
        ExternalDataJob.objects.filter(id=own.id).update(created_at=now - timedelta(days=2))
        for index, job in enumerate(others):
            ExternalDataJob.objects.filter(id=job.id).update(created_at=now - timedelta(minutes=index))

        with patch(f"{DESTINATION_VIEWS}.DELIVERY_FAILURES_PAGE_SIZE", 2):
            results = self._failures()

        assert [row["job_id"] for row in results] == [str(own.id)]

    def test_returns_the_newest_runs_first_up_to_the_limit(self) -> None:
        now = timezone.now()
        jobs = [self._failed_job(f"Prod: failure {index}") for index in range(DELIVERY_FAILURES_LIMIT + 2)]
        for index, job in enumerate(jobs):
            ExternalDataJob.objects.filter(id=job.id).update(created_at=now - timedelta(minutes=index))

        results = self._failures()

        assert [row["error"] for row in results] == [f"failure {index}" for index in range(DELIVERY_FAILURES_LIMIT)]

    def test_the_posthog_warehouse_has_no_delivery_failures(self) -> None:
        warehouse = get_or_create_warehouse_destination(self.team.pk)
        self._failed_job("PostHog warehouse: boom", destination_ids=[str(warehouse.id)])

        assert self._failures(warehouse) == []
