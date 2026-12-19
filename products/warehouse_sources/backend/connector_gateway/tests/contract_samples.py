import json
from typing import Any

from products.warehouse_sources.backend.connector_gateway.contract import (
    AccountKind,
    ActionArgs,
    ActionRequest,
    ActionResult,
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    ConnectorAction,
    CustomOAuth2RefreshError,
    CustomOAuth2Snapshot,
    DescribeSchemaArgs,
    DescribeSchemaResult,
    DestinationCheckFailure,
    DestinationCheckResult,
    DestinationTestOutcome,
    DestinationTestStatus,
    DestinationTestStepArgs,
    DestinationTestStepResult,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    EndpointPermissionsArgs,
    EndpointPermissionsResult,
    ExternalWebhookInfo,
    IncrementalField,
    IntegrationAccount,
    IntegrationSnapshot,
    ListAccountsArgs,
    ListAccountsResult,
    ManagedWarehouseEndpoint,
    NoArgs,
    NoResult,
    PreviewResourceArgs,
    PreviewResourceResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    SourceSchema,
    TeamContext,
    ValidateArgs,
    ValidateResult,
    WebhookArgs,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookInputsUpdatedArgs,
    WebhookOutcomeResult,
    WebhookSyncEventsArgs,
    build_request,
)

SECRET_PASSWORD = "fake-password-7f3a9c"
SECRET_TOKEN = "fake-access-token-b81e42"
SECRET_SIGNING = "fake-signing-secret-5d0c11"
SECRET_ROW_VALUE = "fake-customer-row-91aa07"
SECRET_DETAIL = "fake-driver-text-e3b2c8"
SECRETS = (SECRET_PASSWORD, SECRET_TOKEN, SECRET_SIGNING, SECRET_ROW_VALUE, SECRET_DETAIL)

WEBHOOK_URL = "https://webhooks.example.com/hook/abc"
CDC_SETTINGS: dict[str, Any] = {"cdc_slot_name": "posthog_slot", "cdc_publication_name": "posthog_pub"}
CDC_SOURCE: dict[str, Any] = {"source_id": "src-1", "cdc_settings": CDC_SETTINGS, "require_ssl": True}

SAMPLES: dict[ConnectorAction, tuple[ActionArgs, ActionResult]] = {
    ConnectorAction.SOURCE_VALIDATE: (
        ValidateArgs(access_method="direct", schema_name="public", require_ssl=True),
        ValidateResult(valid=False, message="The database rejected the username or password."),
    ),
    ConnectorAction.SOURCE_DISCOVER_SCHEMAS: (
        DiscoverSchemasArgs(names=["users"], force_refresh=True),
        DiscoverSchemasResult(
            schemas=[
                SourceSchema(
                    name="users",
                    supports_incremental=True,
                    supports_append=True,
                    incremental_fields=[
                        IncrementalField(label="id", type="integer", field="id", field_type="integer", nullable=False)
                    ],
                    row_count=10,
                    columns=[("id", "integer", False), ("email", "text", True)],
                    foreign_keys=[("org_id", "orgs", "id")],
                    detected_primary_keys=["id"],
                )
            ]
        ),
    ),
    ConnectorAction.SOURCE_DESCRIBE_SCHEMA: (
        DescribeSchemaArgs(name="users", schema_metadata={"columns": ["id"], "row_count": None}),
        DescribeSchemaResult(source_schema=None),
    ),
    ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: (
        EndpointPermissionsArgs(endpoints=["charges", "refunds"]),
        EndpointPermissionsResult(permissions={"charges": None, "refunds": "The key cannot read refunds."}),
    ),
    ConnectorAction.SOURCE_GET_CONNECTION_METADATA: (
        ConnectionMetadataArgs(require_ssl=True),
        ConnectionMetadataResult(metadata=None),
    ),
    ConnectorAction.SOURCE_LIST_ACCOUNTS: (
        ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=42, search="example"),
        ListAccountsResult(
            accounts=[IntegrationAccount(value="123", display_name="Example", is_primary=True, badges=("Active",))]
        ),
    ),
    ConnectorAction.SOURCE_PREVIEW_RESOURCE: (
        PreviewResourceArgs(resource_name="orders", max_rows=5, owner_user_id=7),
        PreviewResourceResult(
            rows=[{"id": 1, "note": SECRET_ROW_VALUE, "total": 9.5}],
            row_count=1,
            columns=[{"name": "id", "type": "integer"}],
        ),
    ),
    ConnectorAction.WEBHOOK_GET_INFO: (
        WebhookArgs(webhook_url=WEBHOOK_URL),
        WebhookInfoResult(info=ExternalWebhookInfo(exists=True, url=WEBHOOK_URL, enabled_events=["charge.succeeded"])),
    ),
    ConnectorAction.WEBHOOK_CREATE: (
        WebhookArgs(webhook_url=WEBHOOK_URL),
        WebhookCreateResult(success=True, extra_inputs={"signing_secret": SECRET_SIGNING}),
    ),
    ConnectorAction.WEBHOOK_SYNC_EVENTS: (
        WebhookSyncEventsArgs(webhook_url=WEBHOOK_URL, eligible_schema_names=["Charge"]),
        WebhookOutcomeResult(success=True),
    ),
    ConnectorAction.WEBHOOK_DELETE: (
        WebhookArgs(webhook_url=WEBHOOK_URL),
        WebhookOutcomeResult(success=False, error="The webhook does not exist."),
    ),
    ConnectorAction.WEBHOOK_INPUTS_UPDATED: (
        WebhookInputsUpdatedArgs(webhook_url=WEBHOOK_URL, inputs={"signing_secret": SECRET_SIGNING}),
        WebhookOutcomeResult(success=True),
    ),
    ConnectorAction.CDC_CHECK_PREREQUISITES: (
        CdcCheckPrerequisitesArgs(
            management_mode="posthog", tables=["users"], setup={}, source_id="src-1", default_schema="app"
        ),
        CdcPrerequisitesResult(errors=["wal_level must be logical."]),
    ),
    ConnectorAction.CDC_GET_STATUS: (
        CdcSourceArgs(**CDC_SOURCE),
        CdcStatusResult(
            slot_name="posthog_slot",
            publication_name="posthog_pub",
            slot_exists=True,
            publication_exists=False,
            lag_bytes=None,
            published_tables=[],
        ),
    ),
    ConnectorAction.CDC_SETUP_RESOURCES: (
        CdcSetupResourcesArgs(source_id="src-1", setup={"cdc_management_mode": "posthog"}, require_ssl=False),
        CdcSourceFieldsResult(source_fields={}, error="A replication slot named 'posthog_slot' already exists."),
    ),
    ConnectorAction.CDC_CLEANUP_RESOURCES: (CdcSourceArgs(**CDC_SOURCE), NoResult()),
    ConnectorAction.CDC_RECREATE_STREAM: (
        CdcRecreateStreamArgs(**CDC_SOURCE, default_schema="public", tables=["users"]),
        CdcSourceFieldsResult(source_fields={"cdc_slot_name": "posthog_slot", "cdc_consistent_point": "0/16B3748"}),
    ),
    ConnectorAction.CDC_ALTER_TABLES: (
        CdcAlterTablesArgs(
            **CDC_SOURCE,
            default_schema="public",
            table_schema="app",
            table="users",
            add=True,
            active_cdc_tables=["users"],
        ),
        NoResult(),
    ),
    ConnectorAction.DESTINATION_CHECK_CONNECTION: (
        NoArgs(),
        DestinationCheckResult(
            failure=DestinationCheckFailure.AUTHENTICATION, message="The server rejected the user name or password."
        ),
    ),
    ConnectorAction.DESTINATION_RUN_TEST_STEP: (
        DestinationTestStepArgs(destination_type="BigQuery", config={"private_key": SECRET_TOKEN}, step=1),
        DestinationTestStepResult(
            name="Create a table",
            description="Create a table in the dataset.",
            result=DestinationTestOutcome(status=DestinationTestStatus.FAILED, message="Permission denied."),
        ),
    ),
}


def team(**overrides: Any) -> TeamContext:
    values: dict[str, Any] = {
        "team_id": 7,
        "organization_id": "0190a1b2-0000-0000-0000-000000000001",
        "region": "us",
        "managed_warehouse_target": ManagedWarehouseEndpoint(
            host="warehouse.example.com", ports=[5432], ingress_ips=["10.0.0.4"]
        ),
    }
    return TeamContext(**{**values, **overrides})


def integration(**overrides: Any) -> IntegrationSnapshot:
    values: dict[str, Any] = {
        "id": 42,
        "reference": "integration:42",
        "kind": "example-oauth",
        "integration_id": "acct-1",
        "auth_type": "oauth",
        "config": {"account_name": "Example account"},
        "sensitive_config": {"access_token": SECRET_TOKEN, "refresh_token": "fake-refresh-token"},
        "errors": "",
    }
    return IntegrationSnapshot(**{**values, **overrides})


def custom_oauth2() -> CustomOAuth2Snapshot:
    return CustomOAuth2Snapshot(
        id="0190a1b2-0000-0000-0000-0000000000aa",
        external_data_source_id="0190a1b2-0000-0000-0000-0000000000bb",
        created_by_id=3,
        config={"refreshed_at": 1_700_000_000},
        access_token=SECRET_TOKEN,
        token_expiry="2030-01-01T00:00:00+00:00",
        refresh_error=CustomOAuth2RefreshError(message=SECRET_TOKEN, error_code="invalid_grant", is_permanent=True),
    )


def config(**overrides: Any) -> ResolvedConfig:
    values: dict[str, Any] = {
        "source_type": "Postgres",
        "job_inputs": {"host": "db.example.com", "port": 5432, "password": SECRET_PASSWORD},
        "integrations": [integration()],
        "api_version": "2024-01",
        "custom_oauth2_integrations": [custom_oauth2()],
    }
    return ResolvedConfig(**{**values, **overrides})


def request(action: ConnectorAction = ConnectorAction.SOURCE_VALIDATE, **overrides: Any) -> ActionRequest:
    values: dict[str, Any] = {
        "action": action,
        "args": SAMPLES[action][0],
        "request_id": "req-1",
        "team": team(),
        "config": config(),
    }
    return build_request(**{**values, **overrides})


def source_error(**overrides: Any) -> SourceError:
    values: dict[str, Any] = {
        "code": SourceErrorCode.INVALID_CREDENTIALS,
        "user_message": "We couldn't validate those credentials.",
        "retryable": False,
        "http_status": 400,
        "expected": True,
        "exception_type": "OperationalError",
        "detail": SECRET_DETAIL,
    }
    return SourceError(**{**values, **overrides})


def as_payload(data: bytes) -> dict[str, Any]:
    return json.loads(data)


def as_bytes(payload: Any) -> bytes:
    return json.dumps(payload).encode()


def with_value(payload: dict[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return payload


def with_raw(payload: dict[str, Any], path: tuple[str, ...], raw: str) -> bytes:
    # Writes JSON text that `json.dumps` cannot produce, such as NaN or a huge exponent.
    return as_bytes(with_value(payload, path, "__raw__")).replace(b'"__raw__"', raw.encode())
