"""The single table of actions.

Each action runs one capability of a source or destination connector. `ACTIONS` gives each one its
timeouts, its retry policy, and the models of its args and its result. The Rust router reads a generated
copy of the table, `rust/connector-gateway-router/src/contract_table.rs`, see `generate_rust.py`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from products.warehouse_sources.backend.connector_gateway.contract.actions.base import (
    ActionArgs,
    ActionResult,
    NoArgs,
    NoResult,
)
from products.warehouse_sources.backend.connector_gateway.contract.actions.cdc import (
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
)
from products.warehouse_sources.backend.connector_gateway.contract.actions.destination import (
    DestinationCheckResult,
    DestinationTestStepArgs,
    DestinationTestStepResult,
)
from products.warehouse_sources.backend.connector_gateway.contract.actions.source import (
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    DescribeSchemaArgs,
    DescribeSchemaResult,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    EndpointPermissionsArgs,
    EndpointPermissionsResult,
    ListAccountsArgs,
    ListAccountsResult,
    PreviewResourceArgs,
    PreviewResourceResult,
    ValidateArgs,
    ValidateResult,
)
from products.warehouse_sources.backend.connector_gateway.contract.actions.webhook import (
    WebhookArgs,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookInputsUpdatedArgs,
    WebhookOutcomeResult,
    WebhookSyncEventsArgs,
)
from products.warehouse_sources.backend.connector_gateway.contract.envelope import CUSTOM_SOURCE_TYPE


class ConnectorAction(StrEnum):
    SOURCE_VALIDATE = "source.validate"
    SOURCE_DISCOVER_SCHEMAS = "source.discover_schemas"
    SOURCE_DESCRIBE_SCHEMA = "source.describe_schema"
    SOURCE_GET_ENDPOINT_PERMISSIONS = "source.get_endpoint_permissions"
    SOURCE_GET_CONNECTION_METADATA = "source.get_connection_metadata"
    SOURCE_LIST_ACCOUNTS = "source.list_accounts"
    SOURCE_PREVIEW_RESOURCE = "source.preview_resource"
    WEBHOOK_GET_INFO = "webhook.get_info"
    WEBHOOK_CREATE = "webhook.create"
    WEBHOOK_SYNC_EVENTS = "webhook.sync_events"
    WEBHOOK_DELETE = "webhook.delete"
    WEBHOOK_INPUTS_UPDATED = "webhook.inputs_updated"
    CDC_CHECK_PREREQUISITES = "cdc.check_prerequisites"
    CDC_GET_STATUS = "cdc.get_status"
    CDC_SETUP_RESOURCES = "cdc.setup_resources"
    CDC_CLEANUP_RESOURCES = "cdc.cleanup_resources"
    CDC_RECREATE_STREAM = "cdc.recreate_stream"
    CDC_ALTER_TABLES = "cdc.alter_tables"
    DESTINATION_CHECK_CONNECTION = "destination.check_connection"
    DESTINATION_RUN_TEST_STEP = "destination.run_test_step"


@dataclass(frozen=True, kw_only=True, slots=True)
class ActionSpec:
    # The deadline Django sends when the caller sets none.
    timeout_seconds: float
    # The longest deadline the service accepts. Django may send any deadline up to it.
    max_timeout_seconds: float
    # True when a second run has the same effect as one, so the router may send the call again after a
    # worker started it. A caller can still forbid that for one call, see `is_idempotent_call`.
    idempotent: bool
    args_model: type[ActionArgs]
    result_model: type[ActionResult]


def _spec(
    timeout_seconds: float,
    max_timeout_seconds: float,
    args_model: type[ActionArgs],
    result_model: type[ActionResult],
    *,
    idempotent: bool,
) -> ActionSpec:
    return ActionSpec(
        timeout_seconds=timeout_seconds,
        max_timeout_seconds=max_timeout_seconds,
        idempotent=idempotent,
        args_model=args_model,
        result_model=result_model,
    )


# The timeouts come from measured web request durations. A web request stops at 120 seconds today, so the
# longest hard cap is 110 seconds, which leaves time for Django to answer.
# The destination actions create and drop scratch objects, and the preview of a Custom source can send
# POST requests that its manifest defines, so none of them may run twice.
ACTIONS: Mapping[ConnectorAction, ActionSpec] = MappingProxyType(
    {
        ConnectorAction.SOURCE_VALIDATE: _spec(60, 110, ValidateArgs, ValidateResult, idempotent=True),
        ConnectorAction.SOURCE_DISCOVER_SCHEMAS: _spec(
            90, 110, DiscoverSchemasArgs, DiscoverSchemasResult, idempotent=True
        ),
        ConnectorAction.SOURCE_DESCRIBE_SCHEMA: _spec(
            60, 110, DescribeSchemaArgs, DescribeSchemaResult, idempotent=True
        ),
        ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS: _spec(
            30, 60, EndpointPermissionsArgs, EndpointPermissionsResult, idempotent=True
        ),
        ConnectorAction.SOURCE_GET_CONNECTION_METADATA: _spec(
            30, 60, ConnectionMetadataArgs, ConnectionMetadataResult, idempotent=True
        ),
        ConnectorAction.SOURCE_LIST_ACCOUNTS: _spec(20, 60, ListAccountsArgs, ListAccountsResult, idempotent=True),
        ConnectorAction.SOURCE_PREVIEW_RESOURCE: _spec(
            30, 60, PreviewResourceArgs, PreviewResourceResult, idempotent=False
        ),
        ConnectorAction.WEBHOOK_GET_INFO: _spec(30, 60, WebhookArgs, WebhookInfoResult, idempotent=True),
        ConnectorAction.WEBHOOK_CREATE: _spec(30, 60, WebhookArgs, WebhookCreateResult, idempotent=False),
        ConnectorAction.WEBHOOK_SYNC_EVENTS: _spec(
            30, 60, WebhookSyncEventsArgs, WebhookOutcomeResult, idempotent=False
        ),
        ConnectorAction.WEBHOOK_DELETE: _spec(30, 60, WebhookArgs, WebhookOutcomeResult, idempotent=False),
        ConnectorAction.WEBHOOK_INPUTS_UPDATED: _spec(
            30, 60, WebhookInputsUpdatedArgs, WebhookOutcomeResult, idempotent=False
        ),
        ConnectorAction.CDC_CHECK_PREREQUISITES: _spec(
            30, 60, CdcCheckPrerequisitesArgs, CdcPrerequisitesResult, idempotent=True
        ),
        ConnectorAction.CDC_GET_STATUS: _spec(30, 60, CdcSourceArgs, CdcStatusResult, idempotent=True),
        ConnectorAction.CDC_SETUP_RESOURCES: _spec(
            30, 60, CdcSetupResourcesArgs, CdcSourceFieldsResult, idempotent=False
        ),
        ConnectorAction.CDC_CLEANUP_RESOURCES: _spec(30, 60, CdcSourceArgs, NoResult, idempotent=False),
        ConnectorAction.CDC_RECREATE_STREAM: _spec(
            30, 60, CdcRecreateStreamArgs, CdcSourceFieldsResult, idempotent=False
        ),
        ConnectorAction.CDC_ALTER_TABLES: _spec(30, 60, CdcAlterTablesArgs, NoResult, idempotent=False),
        ConnectorAction.DESTINATION_CHECK_CONNECTION: _spec(30, 60, NoArgs, DestinationCheckResult, idempotent=False),
        ConnectorAction.DESTINATION_RUN_TEST_STEP: _spec(
            60, 110, DestinationTestStepArgs, DestinationTestStepResult, idempotent=False
        ),
    }
)

# The actions whose Custom source call can send a request that its manifest defines, such as a POST.
_MANIFEST_REQUEST_ACTIONS = frozenset({ConnectorAction.SOURCE_VALIDATE, ConnectorAction.SOURCE_PREVIEW_RESOURCE})


def is_idempotent_call(action: ConnectorAction, source_type: str) -> bool:
    """Whether the router may send this one call again after a worker started it.

    The table's flag, except that a Custom source call that can send a manifest-defined request is never
    sent twice: the manifest decides whether that request writes, and the contract cannot see it.
    """
    if source_type == CUSTOM_SOURCE_TYPE and action in _MANIFEST_REQUEST_ACTIONS:
        return False
    return ACTIONS[action].idempotent
