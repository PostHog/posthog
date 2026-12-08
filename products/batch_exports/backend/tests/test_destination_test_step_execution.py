import json
from typing import Any

import pytest
from unittest import mock

from posthog.models import Integration

from products.batch_exports.backend import destination_tests
from products.batch_exports.backend.destination_tests.base import DestinationTestStep, DestinationTestStepResult, Status
from products.batch_exports.backend.facade import api, contracts

pytestmark = [pytest.mark.django_db]

IMPERSONATED_BIGQUERY_INTEGRATION: tuple[str, dict[str, str], dict[str, str]] = (
    "google-cloud-service-account",
    {"project_id": "project", "service_account_email": "exporter@project.iam.gserviceaccount.com"},
    {},
)
KEY_FILE_BIGQUERY_INTEGRATION: tuple[str, dict[str, str], dict[str, str]] = (
    "google-cloud-service-account",
    {"project_id": "project", "service_account_email": "exporter@project.iam.gserviceaccount.com"},
    {
        "private_key": "private-key",
        "private_key_id": "private-key-id",
        "token_uri": "https://oauth2.googleapis.com/token",
    },
)
BIGQUERY_CONFIG = {"project_id": "project", "dataset_id": "dataset", "table_id": "table"}

# The destination type, its request config and the integration row it authenticates with, as
# (kind, config, sensitive_config) or None.
CASES = [
    pytest.param(
        "S3Compatible",
        {"bucket_name": "bucket", "region": "us-east-1", "endpoint_url": "https://s3.example.com"},
        ("s3-compatible", {}, {"aws_access_key_id": "key-id", "aws_secret_access_key": "secret"}),
        id="s3-compatible-integration",
    ),
    pytest.param(
        "S3Compatible",
        {
            "bucket_name": "bucket",
            "region": "us-east-1",
            "endpoint_url": "https://s3.example.com",
            "aws_access_key_id": "key-id",
            "aws_secret_access_key": "secret",
        },
        None,
        id="s3-compatible-inline-credentials",
    ),
    pytest.param(
        "AwsS3",
        {"bucket_name": "bucket", "region": "us-east-1"},
        ("aws-s3", {"aws_role_arn": "arn:aws:iam::123456789012:role/exporter"}, {}),
        id="aws-s3-role",
    ),
    pytest.param(
        "AwsS3",
        {"bucket_name": "bucket", "region": "us-east-1", "aws_access_key_id": "key-id", "aws_secret_access_key": "x"},
        None,
        id="aws-s3-inline-credentials",
    ),
    pytest.param("BigQuery", BIGQUERY_CONFIG, IMPERSONATED_BIGQUERY_INTEGRATION, id="bigquery-impersonated"),
    pytest.param("BigQuery", BIGQUERY_CONFIG, KEY_FILE_BIGQUERY_INTEGRATION, id="bigquery-key-file"),
    pytest.param(
        "BigQuery",
        {
            **BIGQUERY_CONFIG,
            "private_key": "private-key",
            "private_key_id": "private-key-id",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_email": "exporter@project.iam.gserviceaccount.com",
        },
        None,
        id="bigquery-inline-credentials",
    ),
    pytest.param(
        "BigQueryCreateDataset", BIGQUERY_CONFIG, IMPERSONATED_BIGQUERY_INTEGRATION, id="bigquery-create-dataset"
    ),
    pytest.param(
        "Snowflake",
        {"warehouse": "wh", "database": "db", "schema": "public", "role": "exporter"},
        ("snowflake", {"account": "account", "user": "user"}, {"password": "password"}),
        id="snowflake-integration",
    ),
    pytest.param(
        "Snowflake",
        {"account": "account", "user": "user", "password": "password", "warehouse": "wh", "database": "db"},
        None,
        id="snowflake-inline-credentials",
    ),
    pytest.param(
        "Databricks",
        {"http_path": "path", "catalog": "main", "schema": "default", "table_name": "events"},
        ("databricks", {"server_hostname": "host"}, {"client_id": "client-id", "client_secret": "client-secret"}),
        id="databricks-integration",
    ),
    pytest.param(
        "AzureBlob",
        {"connection_string": "connection-string", "container_name": "container"},
        None,
        id="azure-blob",
    ),
]


def _stub_run(executed: list[DestinationTestStep]):
    async def run(self: DestinationTestStep) -> DestinationTestStepResult:
        executed.append(self)
        return DestinationTestStepResult(status=Status.PASSED)

    return mock.patch.object(DestinationTestStep, "run", run)


def _create_integration(team, user, integration) -> int | None:
    if integration is None:
        return None
    kind, config, sensitive_config = integration
    return Integration.objects.create(
        team=team, kind=kind, integration_id="test", config=config, sensitive_config=sensitive_config, created_by=user
    ).id


def _describe(step: DestinationTestStep) -> dict[str, Any]:
    described = {key: value for key, value in vars(step).items() if key not in ("result", "integration")}
    integration = getattr(step, "integration", None)
    if integration is not None:
        described["integration"] = {
            "has_key": integration.has_key(),
            "project_id": integration.project_id,
            "service_account_email": integration.service_account_email,
            "service_account_info": integration.service_account_info if integration.has_key() else None,
        }
    return described


def _configure_from_integration_row(destination_type: str, config: dict, integration_id: int | None):
    destination_test = destination_tests.get_destination_test(destination=destination_type)
    test_configuration = dict(config)
    if integration_id is not None:
        row = Integration.objects.select_related("team").get(id=integration_id)
        test_configuration = {
            **test_configuration,
            **row.config,
            **row.sensitive_config,
            "integration": {
                "config": row.config,
                "sensitive_config": row.sensitive_config,
                "organization_id": str(row.team.organization_id),
            },
        }
    destination_test.configure(**test_configuration)
    return destination_test


@pytest.mark.parametrize("destination_type,config,integration", CASES)
def test_execute_destination_test_step_makes_no_database_queries(
    django_assert_num_queries, team, user, destination_type, config, integration
):
    resolved = api.resolve_destination_test_config(
        team.id,
        destination_type=destination_type,
        config=config,
        integration_id=_create_integration(team, user, integration),
    )
    # The worker receives the config over the wire, so it has to survive a JSON round trip.
    resolved = json.loads(json.dumps(resolved))
    steps = api.describe_destination_test(destination_type).steps

    executed: list[DestinationTestStep] = []
    with _stub_run(executed), django_assert_num_queries(0):
        results = [
            api.execute_destination_test_step(destination_type=destination_type, config=resolved, step=index)
            for index in range(len(steps))
        ]

    assert len(executed) == len(steps)
    assert [result.name for result in results] == [step.name for step in steps]
    assert all(
        result.result == contracts.DestinationTestStepResult(status="Passed", message=None) for result in results
    )


@pytest.mark.parametrize("destination_type,config,integration", CASES)
def test_resolve_then_execute_configures_the_steps_from_the_integration_row(
    team, user, destination_type, config, integration
):
    integration_id = _create_integration(team, user, integration)
    previous_steps = _configure_from_integration_row(destination_type, config, integration_id).steps

    executed: list[DestinationTestStep] = []
    with _stub_run(executed):
        results = [
            api.run_destination_test_step(
                team.id, destination_type=destination_type, config=config, integration_id=integration_id, step=index
            )
            for index in range(len(previous_steps))
        ]

    assert [_describe(step) for step in executed] == [_describe(step) for step in previous_steps]
    assert [(result.name, result.description) for result in results] == [
        (step.name, step.description) for step in previous_steps
    ]


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            lambda team: api.resolve_destination_test_config(
                team.id, destination_type="Postgres", config={}, integration_id=None
            ),
            id="resolve",
        ),
        pytest.param(
            lambda team: api.execute_destination_test_step(destination_type="Postgres", config={}, step=0),
            id="execute",
        ),
    ],
)
def test_destination_without_a_test_is_unsupported(team, call) -> None:
    with pytest.raises(contracts.UnsupportedDestinationTestError):
        call(team)
