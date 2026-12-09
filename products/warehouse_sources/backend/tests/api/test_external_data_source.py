import json
import uuid
import typing as t
import contextlib
from datetime import date, timedelta
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, PropertyMock, call, create_autospec, patch

from django.conf import settings
from django.db import OperationalError, connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import psycopg
import requests
from google.auth.exceptions import RefreshError
from parameterized import parameterized
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from sshtunnel import BaseSSHTunnelForwarderError

from posthog.constants import AvailableFeature
from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationReference
from posthog.models import OrganizationMembership, Team
from posthog.models.file_system.file_system_shortcut import FileSystemShortcut
from posthog.models.integration import Integration
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.project import Project
from posthog.models.user import User
from posthog.models.utils import generate_random_token_personal

from products.access_control.backend.models.access_control import AccessControl
from products.cdp.backend.facade.models import HogFunction
from products.data_modeling.backend.facade.api import set_declared_target
from products.data_modeling.backend.facade.models import DAG, DataWarehouseSavedQuery, Edge, Node, NodeType
from products.data_tools.backend.models.join import DataWarehouseJoin
from products.data_warehouse.backend.facade.api import (
    DIRECT_POSTGRES_URL_PATTERN,
    DIRECT_TRINO_URL_PATTERN,
    get_webhook_url,
)
from products.data_warehouse.backend.facade.models import ExternalDataSourceRevenueAnalyticsConfig
from products.revenue_analytics.backend.joins import get_customer_revenue_view_name
from products.warehouse_sources.backend.facade.connector_executor import ConnectorExecutor
from products.warehouse_sources.backend.facade.contracts import (
    CONNECTION_FIELDS_STRIPPED_KEY,
    CREDENTIALS_REFERENCE_INPUT_KEY,
)
from products.warehouse_sources.backend.facade.models import (
    INCREMENTAL_HISTORY_KEY,
    DataWarehouseCredential,
    DataWarehouseTable,
    ExternalDataJob,
    ExternalDataSchema,
    ExternalDataSource,
    PendingSourceCredential,
    sync_frequency_interval_to_sync_frequency,
)
from products.warehouse_sources.backend.facade.source_config import (
    DataWarehouseSourceCategory,
    SourceConfig,
    SourceFieldCredentialAccountSelectConfig,
    SourceFieldFileUploadConfig,
    SourceFieldFileUploadJsonFormatConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldOauthAccountSelectConfig,
    SourceFieldOauthConfig,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceFieldSSHTunnelConfig,
    SourceFieldSwitchGroupConfig,
)
from products.warehouse_sources.backend.facade.source_management import history_table_name
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType, IncrementalFieldType, SourceKey
from products.warehouse_sources.backend.logic.source_credentials import WarehouseSourceCredentialsStore
from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore
from products.warehouse_sources.backend.models.custom_oauth2_integration import CustomOAuth2Integration
from products.warehouse_sources.backend.models.external_data_destination import (
    ExternalDataDestination,
    ExternalDataSourceDestination,
)
from products.warehouse_sources.backend.models.warehouse_migration import WarehouseMigration, WarehouseMigrationItem
from products.warehouse_sources.backend.presentation.views.external_data_schema import ExternalDataSchemaSerializer
from products.warehouse_sources.backend.presentation.views.external_data_source.helpers import (
    DIRECT_QUERY_UNSUPPORTED_SOURCE_MESSAGE,
    INVALID_CREDENTIALS_FALLBACK_MESSAGE,
    UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE,
    _classify_refresh_schemas_error,
    get_credential_account_field_names,
    get_declared_field_names,
    get_direct_connection_metadata,
    get_error_redaction_values,
    get_nonsensitive_and_sensitive_field_names,
    get_oauth_integration_kinds,
    has_preserved_credentials,
    merge_ssh_tunnel,
    restore_declared_field_names,
    strip_sensitive_from_dict,
)
from products.warehouse_sources.backend.presentation.views.external_data_source.source_setup import (
    ExternalDataSourceSerializers,
    _payload_sync_frequency_interval,
)
from products.warehouse_sources.backend.presentation.views.external_data_source.viewset import ExternalDataSourceViewSet
from products.warehouse_sources.backend.self_managed_access import MIGRATION_MARKER_KEY
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import (
    NEW_SOURCE_TYPE_PAUSED_MESSAGE,
    SOURCE_TYPE_PAUSED_MESSAGE,
    WAREHOUSE_SOURCES_PAUSED_FLAG,
)
from products.warehouse_sources.backend.temporal.data_imports.sources import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.bigquery import BigQuerySourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source import BigQuerySource
from products.warehouse_sources.backend.temporal.data_imports.sources.clickhouse.source import ClickHouseSource
from products.warehouse_sources.backend.temporal.data_imports.sources.common import config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    FieldType,
    SimpleSource,
    VersionDeprecation,
    WebhookCreationResult,
    nest_flat_select_containers,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
    IntegrationAccountListingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.job_input_classification import (
    stored_field_kinds,
    stored_reference_options,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    CredentialAccountsMixin,
    HostNotAllowedError,
    TemporaryHostResolutionError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.filesystem import StoredObject
from products.warehouse_sources.backend.temporal.data_imports.sources.common.object_store.source_base import (
    ObjectStorageSource,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import (
    MAX_CUSTOM_SOURCES_PER_TEAM,
    PREVIEW_DEFAULT_ROWS,
    PREVIEW_MAX_ROWS,
    ManifestValidationError,
    PreviewResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import PostgresCDCAdapter
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import (
    PostgresDiscoveredSchema,
    SSLRequiredError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import (
    _CONNECT_TIMEOUT_VALIDATION_ERROR,
    PostgresSource,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
    BALANCE_TRANSACTION_RESOURCE_NAME as STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
    CHARGE_RESOURCE_NAME as STRIPE_CHARGE_RESOURCE_NAME,
    CREDIT_NOTE_RESOURCE_NAME as STRIPE_CREDIT_NOTE_RESOURCE_NAME,
    CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME as STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
    CUSTOMER_RESOURCE_NAME as STRIPE_CUSTOMER_RESOURCE_NAME,
    DISCOUNT_RESOURCE_NAME as STRIPE_DISCOUNT_RESOURCE_NAME,
    DISPUTE_RESOURCE_NAME as STRIPE_DISPUTE_RESOURCE_NAME,
    INVOICE_ITEM_RESOURCE_NAME as STRIPE_INVOICE_ITEM_RESOURCE_NAME,
    INVOICE_RESOURCE_NAME as STRIPE_INVOICE_RESOURCE_NAME,
    PAYOUT_RESOURCE_NAME as STRIPE_PAYOUT_RESOURCE_NAME,
    PRICE_RESOURCE_NAME as STRIPE_PRICE_RESOURCE_NAME,
    PRODUCT_RESOURCE_NAME as STRIPE_PRODUCT_RESOURCE_NAME,
    REFUND_RESOURCE_NAME as STRIPE_REFUND_RESOURCE_NAME,
    SUBSCRIPTION_RESOURCE_NAME as STRIPE_SUBSCRIPTION_RESOURCE_NAME,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.settings import (
    ENDPOINTS as STRIPE_ENDPOINTS,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source import StripeSource
from products.warehouse_sources.backend.temporal.data_imports.sources.trino.source import TrinoSource
from products.warehouse_sources.backend.tests.api.utils import fake_decision_model, open_orders_schema

_PH_HISTORY_NAMING_FLAG = (
    "products.warehouse_sources.backend.temporal.data_imports.cdc.history_table.is_source_flag_enabled"
)


def _test_team_not_allowlisted_for_internal_hosts() -> contextlib.ExitStack:
    # The test team's id depends on which tests ran before it in the same database. The allowlist exempts
    # team 2 in the US region and team 1 in the EU region from the internal-host check.
    stack = contextlib.ExitStack()
    stack.enter_context(
        patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.is_team_allowlisted_for_internal_hosts",
            return_value=False,
        )
    )
    stack.enter_context(
        patch(
            "products.warehouse_sources.backend.presentation.views.external_data_source.source_setup.is_team_allowlisted_for_internal_hosts",
            return_value=False,
        )
    )
    return stack


EXECUTOR_SOURCE_REGISTRY = "products.warehouse_sources.backend.connector_gateway.executor.SourceRegistry"


def _mock_source_without_oauth_fields(mock_get_source) -> None:
    """Each read and write of the inputs asks the source class where its OAuth pointer is. A bare MagicMock answers
    with a MagicMock, which is not an integration id, so give the mock source no OAuth field."""
    mock_get_source.return_value.in_use_oauth_slot.return_value = None
    mock_get_source.return_value.in_use_oauth_pointer.return_value = None
    mock_get_source.return_value.oauth_pointer_paths = frozenset()


def _configure_source_mock_versioning(mock_get_source) -> None:
    """Tests that patch `SourceRegistry.get_source` with a bare MagicMock must give the versioning
    attributes real values: the create path persists `default_version` into the `api_version`
    column, and the serializer renders `get_version_deprecation` into the response. The create path
    also reads `max_instances_per_team` to enforce the per-team source limit — leave it unset so the
    limit check is skipped rather than comparing against a MagicMock. `database_schema` renders
    `detects_primary_keys` straight into the response, where a MagicMock does not serialize.

    The update path also asks the source whether an edit introduces a new connection host or leaves
    row-backed credentials preserved; a bare MagicMock returns truthy for both, which would wrongly
    trip the credential-reentry gate. Stub them to their real (falsy) defaults.

    Both the create and update paths persist `source.serialize_config(source_config)` rather than
    `source_config.to_dict()` directly, so a source stays able to retain rollout-compatible fields
    (see `AppleSearchAdsSource.serialize_config`). A bare MagicMock's `serialize_config` otherwise
    returns an unconfigured MagicMock, which Django's ORM then tries to treat as a query expression
    and rejects. Delegate it to the parsed config's own `to_dict()`, matching the base class's
    default implementation, so a test that only sets up `parse_config` keeps working.

    Both paths also ask `validate_sync_config` for an error before they save. A bare MagicMock
    returns a truthy MagicMock there, so stub it to the base class's `None`."""
    _mock_source_without_oauth_fields(mock_get_source)
    mock_get_source.return_value.default_version = "v1"
    mock_get_source.return_value.get_version_deprecation.return_value = None
    mock_get_source.return_value.max_instances_per_team = None
    mock_get_source.return_value.connection_host_fields = []
    mock_get_source.return_value.detects_primary_keys = False
    mock_get_source.return_value.server_managed_job_input_fields.return_value = []
    mock_get_source.return_value.job_inputs_add_connection_host.return_value = False
    mock_get_source.return_value.has_preserved_row_backed_credentials.return_value = False
    mock_get_source.return_value.serialize_config.side_effect = lambda config: config.to_dict()
    mock_get_source.return_value.uploaded_file_name.return_value = None
    mock_get_source.return_value.validate_sync_config.return_value = None


@config.config
class _GateAuthenticationConfig(config.Config):
    selection: str = "basic"
    username: str | None = None
    password: str | None = None


@config.config
class _GateAppCredentialsConfig(config.Config):
    app_id: str
    app_secret: str
    enabled: bool = config.value(converter=config.str_to_bool, default=False)


@config.config
class _ConnectionGateSourceConfig(config.Config):
    tenant: str
    api_key: str
    account_id: str | None = None
    instance_url: str | None = None
    authentication: _GateAuthenticationConfig | None = None
    app_credentials: _GateAppCredentialsConfig | None = None


class _ConnectionGateSource(SimpleSource[_ConnectionGateSourceConfig]):
    """A source with every shape of connection target and secret that the update gate reads:
    named target fields, a top-level secret, a secret in a select container, and a secret in a
    switch group. `serialize_config` adds a derived key, as a source that keeps rollout fields does."""

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.TRINO

    @property
    def _config_class(self) -> type[_ConnectionGateSourceConfig]:
        return _ConnectionGateSourceConfig

    @property
    def connection_host_fields(self) -> list[str]:
        return ["tenant", "account_id"]

    def serialize_config(self, config: _ConnectionGateSourceConfig) -> dict[str, Any]:
        return {**config.to_dict(), "derived_region": "eu"}

    def validate_credentials(
        self,
        config: _ConnectionGateSourceConfig,
        team_id: int,
        schema_name: str | None = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return True, None

    @property
    def get_source_config(self) -> SourceConfig:
        def text(name: str, secret: bool = False, required: bool = True) -> SourceFieldInputConfig:
            return SourceFieldInputConfig(
                name=name,
                label=name,
                type=SourceFieldInputConfigType.PASSWORD if secret else SourceFieldInputConfigType.TEXT,
                required=required,
                placeholder="",
                secret=secret,
            )

        return SourceConfig(
            name=ExternalDataSourceType.TRINO,
            category=DataWarehouseSourceCategory.DATABASES,
            label="Connection gate test source",
            iconPath="/static/services/trino.png",
            fields=cast(
                list[FieldType],
                [
                    text("tenant"),
                    text("account_id", required=False),
                    text("instance_url", required=False),
                    text("api_key", secret=True),
                    SourceFieldSelectConfig(
                        name="authentication",
                        label="Authentication",
                        required=False,
                        defaultValue="basic",
                        options=[
                            SourceFieldSelectConfigOption(
                                label="Basic",
                                value="basic",
                                fields=cast(
                                    list[FieldType],
                                    [text("username", required=False), text("password", secret=True, required=False)],
                                ),
                            )
                        ],
                    ),
                    SourceFieldSwitchGroupConfig(
                        name="app_credentials",
                        label="App credentials",
                        default=False,
                        fields=cast(list[FieldType], [text("app_id"), text("app_secret", secret=True)]),
                    ),
                ],
            ),
        )


@config.config
class _CredentialPickerSourceConfig(config.Config):
    client_id: str
    private_key: str
    account_id: str | None = None


class _CredentialPickerSource(
    CredentialAccountsMixin[_CredentialPickerSourceConfig], SimpleSource[_CredentialPickerSourceConfig]
):
    """A source whose account picker lists accounts from the typed-in `client_id` and `private_key`."""

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.TRINO

    @property
    def _config_class(self) -> type[_CredentialPickerSourceConfig]:
        return _CredentialPickerSourceConfig

    def validate_credentials(
        self,
        config: _CredentialPickerSourceConfig,
        team_id: int,
        schema_name: str | None = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return True, None

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.TRINO,
            category=DataWarehouseSourceCategory.DATABASES,
            label="Credential picker test source",
            iconPath="/static/services/trino.png",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="client_id",
                        label="Client ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="private_key",
                        label="Private key",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                    SourceFieldCredentialAccountSelectConfig(
                        name="account_id",
                        label="Account",
                        credentialFields=["client_id", "private_key"],
                        required=False,
                    ),
                ],
            ),
        )


_PLUGIN_ONLY_SOURCE_KEY = "OpenKeyTestVendor"


@config.config
class _PluginOnlySourceConfig(config.Config):
    api_key: str


class _PluginOnlySource(SimpleSource[_PluginOnlySourceConfig]):
    @property
    def source_type(self) -> SourceKey:
        return _PLUGIN_ONLY_SOURCE_KEY

    @property
    def _config_class(self) -> type[_PluginOnlySourceConfig]:
        return _PluginOnlySourceConfig

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            iconPath="/static/warehouse-sources/open_key_test_vendor/icon.png",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    )
                ],
            ),
        )

    def validate_credentials(self, *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
        return True, None

    def get_schemas(self, *args: Any, **kwargs: Any) -> list[SourceSchema]:
        return [SourceSchema(name="Widgets", supports_incremental=False, supports_append=False)]

    def source_for_pipeline(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


class TestExternalDataSource(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # Tests here patch `SourceRegistry.get_source` on the class, so the job input classification
        # would read a MagicMock source. Its results are cached per source type, so filling the
        # cache from the real registry before a test's patch starts keeps it on the real declarations.
        for source_type in SourceRegistry.get_all_sources():
            stored_field_kinds(source_type)
            stored_reference_options(source_type)

    def _create_external_data_source(self, created_via: str = ExternalDataSource.CreatedVia.WEB) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            created_via=created_via,
            prefix="test",
            job_inputs={
                "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
            },
        )

    def _create_external_data_schema(self, source_id) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name="Customers", team_id=self.team.pk, source_id=source_id, table=None
        )

    def _make_source(self, prefix: str) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            prefix=prefix,
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
        )

    def _make_schema_with_table(
        self,
        source: ExternalDataSource,
        name: str,
        *,
        status: str | None = None,
        latest_error: str | None = None,
        should_sync: bool = True,
        row_count: int = 0,
        sync_type: str | None = None,
    ) -> ExternalDataSchema:
        table = DataWarehouseTable.objects.create(
            name=name, team=self.team, external_data_source=source, row_count=row_count
        )
        return ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name=name,
            table=table,
            status=status,
            latest_error=latest_error,
            should_sync=should_sync,
            sync_type=sync_type,
        )

    def _make_webhook_function(
        self, source: ExternalDataSource, *, enabled: bool = True, deleted: bool = False
    ) -> None:
        HogFunction.objects.create(
            team=self.team,
            type="warehouse_source_webhook",
            hog="return event",
            enabled=enabled,
            deleted=deleted,
            inputs_schema=[{"key": "source_id", "type": "string"}],
            inputs={"source_id": {"value": str(source.pk)}},
        )

    @parameterized.expand(
        [
            ("no_webhook", "webhook", True, None, True),
            ("disabled_webhook", "webhook", True, "disabled", True),
            ("deleted_webhook", "webhook", True, "deleted", True),
            ("webhook_for_other_source", "webhook", True, "other_source", True),
            ("enabled_webhook", "webhook", True, "enabled", False),
            ("webhook_table_not_syncing", "webhook", False, None, False),
            ("no_webhook_table", "incremental", True, None, False),
        ]
    )
    def test_webhook_not_registered(
        self, _name: str, sync_type: str, should_sync: bool, webhook: str | None, expected: bool
    ) -> None:
        source = self._make_source("webhooked")
        other_source = self._make_source("other")
        self._make_schema_with_table(source, "Customer", sync_type=sync_type, should_sync=should_sync)
        self._make_schema_with_table(source, "Invoice", sync_type="full_refresh")
        if webhook is not None:
            self._make_webhook_function(
                other_source if webhook == "other_source" else source,
                enabled=webhook != "disabled",
                deleted=webhook == "deleted",
            )

        listed = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/").json()["results"]
        detail = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/").json()

        assert {row["prefix"]: row["webhook_not_registered"] for row in listed} == {
            "webhooked": expected,
            "other": False,
        }
        assert detail["webhook_not_registered"] is expected
        assert {row["name"]: row["webhook_not_registered"] for row in detail["schemas"]} == {
            "Customer": expected,
            "Invoice": False,
        }

    def test_exists_ignores_deleted_and_other_project_sources_without_loading_schemas(self) -> None:
        source = self._make_source("exists")
        self._make_schema_with_table(source, "example_customers")
        url = f"/api/projects/{self.team.pk}/external_data_sources/exists/"

        with (
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.Database.create_for"
            ) as database,
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json(), {"exists": True})
        database.assert_not_called()
        self.assertFalse(any(ExternalDataSchema._meta.db_table in query["sql"] for query in queries))

        source.deleted = True
        source.save(update_fields=["deleted"])
        other_team = Team.objects.create(organization=self.organization)
        ExternalDataSource.objects.create(team=other_team, source_type="Stripe")
        self.assertEqual(self.client.get(url).json(), {"exists": False})

    @parameterized.expand(
        [
            ("schema_status", lambda schema: ExternalDataSchema.objects.filter(pk=schema.pk).update(status="Running")),
            ("sync_toggle", lambda schema: ExternalDataSchema.objects.filter(pk=schema.pk).update(should_sync=False)),
            (
                "row_count",
                lambda schema: DataWarehouseTable.objects.filter(pk=schema.table_id).update(row_count=10),
            ),
            (
                "completed_run",
                lambda schema: ExternalDataJob.objects.create(
                    team_id=schema.team_id,
                    pipeline_id=schema.source_id,
                    schema=schema,
                    status=ExternalDataJob.Status.COMPLETED,
                ),
            ),
            ("schema_deleted", lambda schema: ExternalDataSchema.objects.filter(pk=schema.pk).update(deleted=True)),
            (
                "source_deleted",
                lambda schema: ExternalDataSource.objects.filter(pk=schema.source_id).update(deleted=True),
            ),
        ]
    )
    def test_sync_state_fingerprint_changes_only_with_sync_state(self, _name, change_sync_state) -> None:
        schema = self._make_schema_with_table(self._make_source("tracked"), "Customer", status="Completed")
        url = f"/api/projects/{self.team.pk}/external_data_sources/sync_state/"
        before = self.client.get(url).json()["fingerprint"]
        other_team = Team.objects.create(organization=self.organization)
        ExternalDataSource.objects.create(team=other_team, source_type="Stripe")

        assert self.client.get(url).json()["fingerprint"] == before
        change_sync_state(schema)
        assert self.client.get(url).json()["fingerprint"] != before

    def test_list_serializes_trimmed_schema_shape_while_retrieve_stays_full(self):
        # The sources list embeds every schema of every source, so it serializes a trimmed per-schema
        # shape (the fields the list UI reads); the single-source view keeps the full schema.
        source = self._make_source("trim")
        schema = self._make_schema_with_table(source, "Customers", row_count=42)
        schema.sync_frequency_interval = timedelta(hours=6)
        schema.save(update_fields=["sync_frequency_interval"])

        list_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")
        self.assertEqual(list_response.status_code, 200)
        listed_schema = list_response.json()["results"][0]["schemas"][0]
        self.assertEqual(
            set(listed_schema.keys()),
            {
                "id",
                "name",
                "label",
                "should_sync",
                "status",
                "sync_type",
                "last_synced_at",
                "last_checked_at",
                "sync_frequency",
                "latest_error",
                "table",
                "table_id",
                "pending_self_managed_table",
            },
        )
        self.assertEqual(listed_schema["sync_frequency"], "6hour")
        self.assertEqual(listed_schema["table"]["row_count"], 42)
        self.assertEqual(listed_schema["table"]["name"], "Customers")
        # sync_type is kept for the PostHog Desktop app, which reads it from the list; without it the
        # app treats every schema as needing an update and sends a redundant PATCH per toggle.
        self.assertIn("sync_type", listed_schema)

        detail_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/")
        self.assertEqual(detail_response.status_code, 200)
        detail_schema = detail_response.json()["schemas"][0]
        # fields the settings page needs that the list intentionally drops
        self.assertIn("sync_type", detail_schema)
        self.assertIn("available_columns", detail_schema)

        ExternalDataSchema.objects.filter(team_id=self.team.pk, pk=schema.pk).update(
            sync_frequency_interval=timedelta(hours=7)
        )
        list_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")
        self.assertEqual(list_response.status_code, 200)
        self.assertIsNone(list_response.json()["results"][0]["schemas"][0]["sync_frequency"])

    def test_list_source_status_and_latest_error_reflect_syncing_schemas(self):
        # `active_schemas` is derived in Python from the single schemas prefetch; the derived subset
        # must still drive the source-level status/error the same way the second prefetch did.
        source = self._make_source("status")
        self._make_schema_with_table(
            source, "Customers", status=ExternalDataSchema.Status.FAILED, latest_error="boom", should_sync=True
        )
        # a disabled schema must not drag the source into a failed state
        self._make_schema_with_table(source, "Old", status=ExternalDataSchema.Status.COMPLETED, should_sync=False)
        # nor lend it a stale error, even when it sorts first
        self._make_schema_with_table(
            source, "Accounts", status=ExternalDataSchema.Status.FAILED, latest_error="stale", should_sync=False
        )

        result = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/").json()["results"][0]
        self.assertEqual(result["status"], ExternalDataSchema.Status.FAILED)
        self.assertEqual(result["latest_error"], "boom")

    @parameterized.expand(
        [
            ("stored_secret", "Stripe rejected key sk_test_123 for this account", "sk_test_123"),
            (
                "url_query_param",
                "HTTP 503 for https://api.example.com/v1/items?api_key=abc123xyz&page=2",
                "abc123xyz",
            ),
            (
                "url_userinfo",
                "could not connect to postgres://admin:hunter2secret@db.example.com:5432",
                "hunter2secret",
            ),
            ("bearer_header", "401 Unauthorized, sent Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload", "eyJhbGci"),
        ]
    )
    def test_latest_error_masks_credentials(self, _name, error, secret):
        source = self._make_source("redact")
        self._make_schema_with_table(
            source, "Customers", status=ExternalDataSchema.Status.FAILED, latest_error=error, should_sync=True
        )

        base = f"/api/environments/{self.team.pk}"
        listed = self.client.get(f"{base}/external_data_sources/").json()["results"][0]
        detail = self.client.get(f"{base}/external_data_sources/{source.pk}/").json()
        schemas = self.client.get(f"{base}/external_data_schemas/").json()["results"]
        compact_listed = self.client.get(f"{base}/external_data_sources/?compact=true").json()["results"][0]
        compact_detail = self.client.get(f"{base}/external_data_sources/{source.pk}/?compact=true").json()
        compact_schemas = self.client.get(f"{base}/external_data_schemas/?compact=true").json()["results"]

        errors = [
            listed["latest_error"],
            listed["schemas"][0]["latest_error"],
            detail["latest_error"],
            detail["schemas"][0]["latest_error"],
            schemas[0]["latest_error"],
            compact_listed["latest_error"],
            compact_listed["schemas"][0]["latest_error"],
            compact_detail["latest_error"],
            compact_detail["schemas"][0]["latest_error"],
            compact_schemas[0]["latest_error"],
        ]
        for masked in errors:
            self.assertIn("***", masked)
            self.assertNotIn(secret, masked)

    def test_list_query_count_does_not_scale_with_source_count(self):
        # Guards the prefetch design: adding sources (each with schemas + tables) must not add queries.
        # A regression to per-source credential/source lookups or the duplicate schema prefetch shows up
        # here as a rising query count.
        first = self._make_source("one")
        self._make_schema_with_table(first, "A", sync_type="webhook")

        # warm any per-request caches so the two measurements compare like with like
        self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")

        with CaptureQueriesContext(connection) as one_source_queries:
            self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")

        for index in range(4):
            extra = self._make_source(f"many-{index}")
            self._make_schema_with_table(extra, f"S{index}", sync_type="webhook")
            if index % 2:
                self._make_webhook_function(extra)

        with CaptureQueriesContext(connection) as many_source_queries:
            self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")

        self.assertEqual(len(many_source_queries.captured_queries), len(one_source_queries.captured_queries))

    @parameterized.expand(
        [
            ("list_default", "list", "", "full", True),
            ("list_compact", "list", "?compact=true", "compact", True),
            ("list_compact_no_schemas", "list", "?compact=true&include_schemas=false", "compact", False),
            ("list_full_no_schemas", "list", "?include_schemas=false", "full", False),
            ("retrieve_default", "retrieve", "", "full", True),
            ("retrieve_compact", "retrieve", "?compact=true", "compact", True),
            ("retrieve_compact_no_schemas", "retrieve", "?compact=true&include_schemas=false", "compact", False),
            ("retrieve_full_no_schemas", "retrieve", "?include_schemas=false", "full", False),
        ]
    )
    def test_read_response_shape(
        self, _name: str, action: str, query: str, expected_shape: str, expect_schemas: bool
    ) -> None:
        source = self._make_source("shape")
        self._make_schema_with_table(
            source, "Customers", status=ExternalDataSchema.Status.FAILED, latest_error="boom", should_sync=True
        )
        self._make_schema_with_table(source, "Invoices", status=ExternalDataSchema.Status.COMPLETED)

        base = f"/api/environments/{self.team.pk}/external_data_sources/"
        response = self.client.get(f"{base}{query}" if action == "list" else f"{base}{source.pk}/{query}")
        assert response.status_code == status.HTTP_200_OK, response.content
        data = response.json()["results"][0] if action == "list" else response.json()

        compact_fields = {
            "id",
            "created_at",
            "source_type",
            "prefix",
            "description",
            "access_method",
            "status",
            "latest_error",
            "last_run_at",
        }
        if expected_shape == "compact":
            assert set(data) == compact_fields | ({"schemas"} if expect_schemas else set())
        else:
            # The default stays the full form the frontend reads, connection settings included.
            assert {"job_inputs", "revenue_analytics_config", "webhook_not_registered", "user_access_level"} <= set(
                data
            )
            assert ("schemas" in data) is expect_schemas
        assert data["status"] == ExternalDataSchema.Status.FAILED
        assert data["latest_error"] == "boom"

        if not expect_schemas:
            return
        rows = {row["name"]: row for row in data["schemas"]}
        assert set(rows) == {"Customers", "Invoices"}
        if expected_shape == "compact":
            assert rows["Customers"] == {
                "id": str(rows["Customers"]["id"]),
                "name": "Customers",
                "should_sync": True,
                "status": ExternalDataSchema.Status.FAILED,
                "last_synced_at": None,
                "last_checked_at": None,
                "latest_error": "boom",
            }
        else:
            assert "table" in rows["Customers"]

    @parameterized.expand([("list",), ("retrieve",)])
    def test_compact_truncates_long_errors(self, action: str) -> None:
        source = self._make_source("long")
        self._make_schema_with_table(
            source, "Customers", status=ExternalDataSchema.Status.FAILED, latest_error="x" * 5000, should_sync=True
        )

        base = f"/api/environments/{self.team.pk}/external_data_sources/"
        url = f"{base}?compact=true" if action == "list" else f"{base}{source.pk}/?compact=true"
        response = self.client.get(url)
        data = response.json()["results"][0] if action == "list" else response.json()

        for error in (data["latest_error"], data["schemas"][0]["latest_error"]):
            assert error.startswith("x" * 500)
            assert error.endswith("[truncated, 5000 characters]")
            assert len(error) < 600

    @parameterized.expand(
        [
            ("list_bad_compact", "list", "?compact=nope"),
            ("list_bad_include_schemas", "list", "?include_schemas=maybe"),
            ("retrieve_bad_compact", "retrieve", "?compact=nope"),
            ("retrieve_bad_include_schemas", "retrieve", "?include_schemas=maybe"),
        ]
    )
    def test_read_rejects_invalid_shape_params(self, _name: str, action: str, query: str) -> None:
        source = self._make_source("bad")
        base = f"/api/environments/{self.team.pk}/external_data_sources/"

        response = self.client.get(f"{base}{query}" if action == "list" else f"{base}{source.pk}/{query}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand([("list",), ("retrieve",)])
    def test_compact_query_count_does_not_scale(self, action: str) -> None:
        first = self._make_source("one")
        self._make_schema_with_table(first, "A", status=ExternalDataSchema.Status.FAILED, latest_error="err")

        base = f"/api/environments/{self.team.pk}/external_data_sources/"
        url = f"{base}?compact=true" if action == "list" else f"{base}{first.pk}/?compact=true"
        self.client.get(url)  # warm

        with CaptureQueriesContext(connection) as before:
            assert self.client.get(url).status_code == 200

        for index in range(4):
            extra = self._make_source(f"many-{index}") if action == "list" else first
            self._make_schema_with_table(
                extra, f"S{index}", status=ExternalDataSchema.Status.FAILED, latest_error=f"err {index}"
            )

        with CaptureQueriesContext(connection) as after:
            assert self.client.get(url).status_code == 200

        assert len(after.captured_queries) == len(before.captured_queries)

    def _make_credentialed_schema(self, source: ExternalDataSource, name: str) -> ExternalDataSchema:
        credential = DataWarehouseCredential.objects.create(
            team=self.team, access_key=f"key-{name}", access_secret=f"secret-{name}"
        )
        table = DataWarehouseTable.objects.create(
            name=name,
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            credential=credential,
            columns={"id": {"clickhouse": "Int32", "hogql": "integer", "valid": True}},
        )
        return ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.id, name=name, table=table, should_sync=True
        )

    def test_retrieve_query_count_does_not_scale_with_schema_count(self):
        # Retrieve serializes columns (include_columns=True), and building them reads
        # table.credential.access_key per schema. The prefetch must keep credentials joined on this
        # path; if it stops, each schema adds a credential SELECT. Guards the N+1 on the detail page.
        source = self._make_source("detail")
        self._make_credentialed_schema(source, "first")

        url = f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/"
        self.client.get(url)  # warm

        with CaptureQueriesContext(connection) as one_schema_queries:
            assert self.client.get(url).status_code == 200

        for index in range(4):
            self._make_credentialed_schema(source, f"more-{index}")

        with CaptureQueriesContext(connection) as many_schema_queries:
            assert self.client.get(url).status_code == 200

        self.assertEqual(len(many_schema_queries.captured_queries), len(one_schema_queries.captured_queries))

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": name, "should_sync": True, "sync_type": "full_refresh"} for name in STRIPE_ENDPOINTS
                    ],
                },
            },
        )
        payload = response.json()

        self.assertEqual(response.status_code, 201)
        # every schema in the request becomes a row, so a source created with the full Stripe
        # endpoint catalog ends up with one schema per endpoint
        self.assertEqual(
            ExternalDataSchema.objects.filter(source_id=payload["id"]).count(),
            len(STRIPE_ENDPOINTS),
        )
        # new sources are pinned to the source type's default vendor API version at creation,
        # so a later default flip never changes their sync behavior
        source = ExternalDataSource.objects.get(id=payload["id"])
        self.assertEqual(source.api_version, "2026-10-28.endive")

    @parameterized.expand(
        [
            ("registered_plugin_key", _PLUGIN_ONLY_SOURCE_KEY, status.HTTP_201_CREATED),
            ("unknown_key", "NotARegisteredSource", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_create_accepts_a_registered_source_key_without_an_enum_member(self, _name, source_type, expected_status):
        SourceRegistry.register(_PluginOnlySource)
        self.addCleanup(SourceRegistry._sources.pop, _PLUGIN_ONLY_SOURCE_KEY, None)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": source_type,
                "payload": {
                    "api_key": "test-api-key",
                    "schemas": [{"name": "Widgets", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
        )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["attr"] == "source_type"
            assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exists()
            return
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.source_type == _PLUGIN_ONLY_SOURCE_KEY
        listed = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/").json()
        assert listed["source_type"] == _PLUGIN_ONLY_SOURCE_KEY
        assert [schema["name"] for schema in listed["schemas"]] == ["Widgets"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_destinations_are_attached_before_the_first_sync_is_scheduled(self, _mock_validate):
        # Extraction snapshots the destination set onto the run. Attaching after the schedule
        # starts means the opening run writes to the warehouse alone, and reaching the chosen
        # destination costs a full resync of every table.
        integration = Integration.objects.create(
            team=self.team, kind=Integration.IntegrationKind.POSTGRESQL, integration_id="pg-1", config={}
        )
        destination = ExternalDataDestination.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            type=ExternalDataDestination.Type.POSTGRES,
            name="customer postgres",
            integration=integration,
            config={"database": "posthog", "schema": "export"},
        )

        attached_when_scheduled: list[list[str]] = []

        def record_links(schemas):
            source_ids = {schema.source_id for schema, _ in schemas}
            attached_when_scheduled.append(
                [
                    str(link.destination_id)
                    for link in ExternalDataSourceDestination.objects.for_team(self.team.pk).filter(
                        source_id__in=source_ids, enabled=True
                    )
                ]
            )
            return []

        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_source.base.bulk_create_external_data_job_schedules",
            side_effect=record_links,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "Stripe",
                    "created_via": "web",
                    "destination_ids": [str(destination.pk)],
                    "payload": {
                        "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                        "schemas": [{"name": "Customer", "should_sync": True, "sync_type": "full_refresh"}],
                    },
                },
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert attached_when_scheduled, "the schedules were never created"
        assert str(destination.pk) in attached_when_scheduled[0]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_a_source_created_without_destinations_is_linked_to_the_warehouse(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [{"name": "Customer", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        link = ExternalDataSourceDestination.objects.for_team(self.team.pk).get(source_id=response.json()["id"])
        assert link.enabled is True
        assert link.destination.type == ExternalDataDestination.Type.POSTHOG_WAREHOUSE

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_rejects_an_empty_destination_set_before_creating_the_source(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "destination_ids": [],
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [{"name": "Customer", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "at least one destination" in response.json()["detail"]
        assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exists()

    @parameterized.expand(
        [
            ("unexpected_error", AttributeError("boom"), INVALID_CREDENTIALS_FALLBACK_MESSAGE),
            (
                "non_latin1_header_value",
                UnicodeEncodeError("latin-1", "sk_test\u2019", 7, 8, "ordinal not in range(256)"),
                UNSUPPORTED_CREDENTIAL_CHARACTER_MESSAGE,
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
    )
    def test_create_surfaces_400_when_credential_probe_raises(self, _name, error, expected_message, mock_validate):
        # A source whose validate_credentials raises (rather than returning (False, message)) must
        # not 500 the create request — the user gets an actionable message and no source is created.
        mock_validate.side_effect = error
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": name, "should_sync": True, "sync_type": "full_refresh"} for name in STRIPE_ENDPOINTS
                    ],
                },
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["message"], expected_message)
        self.assertFalse(ExternalDataSource.objects.filter(team_id=self.team.pk).exists())

    def test_api_version_pin_is_read_only_via_api(self):
        source = self._create_external_data_source()
        original_pin = source.api_version
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}",
            data={"api_version": "2099-01-01", "prefix": source.prefix},
        )
        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.api_version == original_pin

    def test_api_version_deprecation_surfaces_for_deprecated_pin(self):
        source = self._create_external_data_source()
        source.api_version = "2024-09-30.acacia"
        source.save(update_fields=["api_version"])

        with (
            patch.object(StripeSource, "supported_versions", ("2024-09-30.acacia", "2026-02-25.clover")),
            patch.object(StripeSource, "default_version", "2026-02-25.clover"),
            patch.object(
                StripeSource,
                "deprecated_versions",
                (VersionDeprecation(version="2024-09-30.acacia", sunset_at=date(2026, 12, 31)),),
            ),
        ):
            response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/")

        assert response.status_code == 200
        assert response.json()["api_version"] == "2024-09-30.acacia"
        assert response.json()["api_version_deprecation"] == {
            "version": "2024-09-30.acacia",
            "sunset_at": "2026-12-31",
            "default_version": "2026-02-25.clover",
        }

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_canonicalizes_incremental_field_label_to_declared_field(self, _mock_validate):
        # Discovery surfaces Stripe's incremental field as label "created_at" / field "created";
        # callers regularly send the label, which used to be persisted verbatim and then fail
        # every sync with a missing-column error at cursor extraction.
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "append",
                            "incremental_field": "created_at",
                            "incremental_field_type": "datetime",
                        },
                    ],
                },
            },
        )

        self.assertEqual(response.status_code, 201)
        schema = ExternalDataSchema.objects.get(source_id=response.json()["id"], name=STRIPE_CUSTOMER_RESOURCE_NAME)
        self.assertEqual(schema.sync_type_config["incremental_field"], "created")
        self.assertEqual(schema.sync_type_config["incremental_field_type"], "integer")

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_rejects_row_filters_for_source_without_pushdown(self, _mock_validate):
        # Stripe doesn't push filters into a SQL WHERE — accepting one on creation would save it
        # and then silently sync unfiltered rows (mirrors the PATCH-path
        # test_row_filters_rejected_for_source_without_pushdown in test_external_data_schema.py).
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "full_refresh",
                            "row_filters": [{"column": "id", "operator": ">", "value": "10"}],
                        },
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not supported for this source type" in str(response.json())
        assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_discover_schemas_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_creates_discovery_schedule(self, _mock_validate, mock_sync_discover):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_SUBSCRIPTION_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )

        assert response.status_code == 201, response.json()
        mock_sync_discover.assert_called_once()
        assert mock_sync_discover.call_args.kwargs == {"create": True}
        # First positional arg is the freshly created ExternalDataSource model
        created_source = mock_sync_discover.call_args.args[0]
        assert str(created_source.id) == response.json()["id"]

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_discover_schemas_schedule"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_query_source_skips_discovery_schedule(self, mock_get_source, mock_sync_discover):
        _configure_source_mock_versioning(mock_get_source)
        # Direct-query sources resolve schemas at query time and opt out of all
        # background sync — no discovery schedule should be created.
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_connection_metadata.return_value = {
            "database": "app",
            "version": "Duckgres/DuckDB",
            "engine": "duckdb",
            "function_source": "duckdb_functions",
            "available_functions": ["duckdb_functions", "date_bin"],
        }
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Primary database",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [{"name": "accounts", "should_sync": True, "sync_type": None}],
                },
            },
        )

        assert response.status_code == 201, response.json()
        mock_sync_discover.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.trino.source.TrinoSource.get_schemas",
        return_value=[
            SourceSchema(
                name="analytics.events",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "bigint", False)],
                source_catalog="hive",
                source_schema="analytics",
                source_table_name="events",
            )
        ],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.trino.source.TrinoSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_direct_trino_connection(self, _mock_validate, _mock_get_schemas):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Trino",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Lakehouse",
                "payload": {
                    "host": "trino.example.com",
                    "port": 443,
                    "catalog": "hive",
                    "schema": "analytics",
                    "auth_type": {"selection": "password", "user": "posthog", "password": "secret"},
                    "use_ssl": True,
                    "verify_ssl": True,
                    "schemas": [{"name": "analytics.events", "should_sync": True, "sync_type": None}],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        schema = ExternalDataSchema.objects.get(source=source, name="analytics.events")
        assert source.direct_engine == "trino"
        assert source.access_method == ExternalDataSource.AccessMethod.DIRECT
        assert schema.table is not None
        assert schema.table.url_pattern == DIRECT_TRINO_URL_PATTERN
        assert schema.table.options == {
            "direct_trino_catalog": "hive",
            "direct_trino_schema": "analytics",
            "direct_trino_table": "events",
        }

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.trino.source.TrinoSource.get_schemas",
        return_value=[
            SourceSchema(
                name="analytics.events",
                supports_incremental=True,
                supports_append=True,
                columns=[("id", "bigint", False), ("updated_at", "timestamp(3)", True)],
                source_catalog="hive",
                source_schema="analytics",
                source_table_name="events",
                detected_primary_keys=["id"],
            )
        ],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.trino.source.TrinoSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_warehouse_trino_source_syncs_incrementally(self, _mock_validate, _mock_get_schemas):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Trino",
                "created_via": "web",
                "access_method": "warehouse",
                "payload": {
                    "host": "trino.example.com",
                    "port": 443,
                    "catalog": "hive",
                    "schema": "",
                    "auth_type": {"selection": "password", "user": "posthog", "password": "secret"},
                    "use_ssl": True,
                    "verify_ssl": True,
                    "schemas": [
                        {
                            "name": "analytics.events",
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "updated_at",
                            "incremental_field_type": "timestamp",
                        }
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        schema = ExternalDataSchema.objects.get(source=source, name="analytics.events")
        assert source.access_method == ExternalDataSource.AccessMethod.WAREHOUSE
        assert schema.sync_type == ExternalDataSchema.SyncType.INCREMENTAL
        assert schema.incremental_field == "updated_at"

    def test_create_rejects_warehouse_mode_for_a_direct_only_source(self):
        with patch.object(TrinoSource, "supports_scheduled_sync", False):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "Trino",
                    "created_via": "web",
                    "access_method": "warehouse",
                    "payload": {},
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "message": "Trino is available only as a direct connection. Create it with access_method 'direct' instead.",
            "code": "source_unavailable",
        }

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_delete_on_non_list_schemas(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": False,
                },
            },
        )

        assert response.status_code == 400
        assert ExternalDataSource.objects.count() == 0

    @parameterized.expand([("omitted", {}), ("empty_list", {"schemas": []})])
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_defaults_schemas(self, _name, extra_payload, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    **extra_payload,
                },
            },
        )

        assert response.status_code == 201
        source = ExternalDataSource.objects.get()
        assert source.schemas.filter(should_sync=True).exists()

    @parameterized.expand(
        [
            ("unknown_name", {"name": "SomeOtherSchema", "should_sync": True, "sync_type": "full_refresh"}),
            ("unknown_sync_type", {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full"}),
            (
                "webhook_without_webhook_support",
                {"name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME, "should_sync": True, "sync_type": "webhook"},
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_delete_on_bad_schema(self, _name, schema, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [schema],
                },
            },
        )

        assert response.status_code == 400
        assert ExternalDataSource.objects.count() == 0
        assert ExternalDataSchema.objects.count() == 0

    @parameterized.expand(
        [
            (ExternalDataSource.CreatedVia.WEB,),
            (ExternalDataSource.CreatedVia.API,),
            (ExternalDataSource.CreatedVia.MCP,),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_persists_created_via(self, created_via, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": created_via,
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.created_via == created_via

    @parameterized.expand(
        [
            # The MCP tool injects `mcp`; a wizard or PostHog Desktop user agent upgrades it.
            ("posthog/wizard/1.0.0", ExternalDataSource.CreatedVia.MCP, ExternalDataSource.CreatedVia.WIZARD),
            ("posthog/code 1.2.3", ExternalDataSource.CreatedVia.MCP, ExternalDataSource.CreatedVia.SELF_DRIVING),
            # The wizard's self-driving program marks its UA distinctly → self_driving, not plain wizard.
            (
                "posthog/wizard; version: 1.0.0; program: self-driving",
                ExternalDataSource.CreatedVia.MCP,
                ExternalDataSource.CreatedVia.SELF_DRIVING,
            ),
            # The self-driving marker only refines the mcp upgrade — it never rewrites explicit values.
            (
                "posthog/wizard; version: 1.0.0; program: self-driving",
                ExternalDataSource.CreatedVia.API,
                ExternalDataSource.CreatedVia.API,
            ),
            # The MCP server appends the originating client to its own UA when proxying.
            (
                "posthog/mcp-server; version: 1.0.0; for posthog/code",
                ExternalDataSource.CreatedVia.MCP,
                ExternalDataSource.CreatedVia.SELF_DRIVING,
            ),
            # Plain MCP clients keep the machine-injected value.
            (
                "posthog/mcp-server; version: 1.0.0",
                ExternalDataSource.CreatedVia.MCP,
                ExternalDataSource.CreatedVia.MCP,
            ),
            # Explicit non-MCP values are never rewritten, even with an upgrading user agent.
            ("posthog/wizard/1.0.0", ExternalDataSource.CreatedVia.WEB, ExternalDataSource.CreatedVia.WEB),
            ("posthog/wizard/1.0.0", ExternalDataSource.CreatedVia.API, ExternalDataSource.CreatedVia.API),
            ("posthog/code 1.2.3", ExternalDataSource.CreatedVia.WEB, ExternalDataSource.CreatedVia.WEB),
            ("posthog/code 1.2.3", ExternalDataSource.CreatedVia.API, ExternalDataSource.CreatedVia.API),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_transport_user_agent_upgrades_mcp_created_via(
        self, user_agent, sent_created_via, expected_created_via, _mock_validate
    ):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": sent_created_via,
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
            headers={"user-agent": user_agent},
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.created_via == expected_created_via

    @parameterized.expand(
        [
            # The MCP server overwrites User-Agent with its own token and forwards the wizard's real
            # UA in X-Posthog-Mcp-User-Agent. The self-driving marker lives there, not on User-Agent.
            (
                "self_driving_marker_in_mcp_header",
                "posthog/wizard; version: 2.45.0; program: self-driving-setup",
                ExternalDataSource.CreatedVia.SELF_DRIVING,
            ),
            # Same proxy shape, plain wizard run: stays wizard, not self_driving.
            (
                "plain_wizard_no_marker",
                "posthog/wizard; version: 2.45.0",
                ExternalDataSource.CreatedVia.WIZARD,
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_self_driving_via_proxied_mcp_user_agent(
        self, _name, mcp_user_agent, expected_created_via, _mock_validate
    ):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": ExternalDataSource.CreatedVia.MCP,
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
            headers={
                "user-agent": "posthog/mcp-server; version: 1.0.0; for posthog/wizard",
                "x-posthog-mcp-user-agent": mcp_user_agent,
            },
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.created_via == expected_created_via

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_defaults_created_via_to_api_when_missing(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.created_via == ExternalDataSource.CreatedVia.API

    @parameterized.expand(
        [
            ("garbage_value", "hacker"),
            # `wizard` and `self_driving` are derived server-side; a caller must not be able to
            # self-label as wizard- or PostHog Desktop-created.
            ("wizard_is_not_caller_settable", ExternalDataSource.CreatedVia.WIZARD),
            ("self_driving_is_not_caller_settable", ExternalDataSource.CreatedVia.SELF_DRIVING),
        ]
    )
    def test_create_external_data_source_rejects_invalid_created_via(self, _name, created_via):
        # created_via choice validation happens before credentials, so no StripeSource mock is needed here.
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": created_via,
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )

        assert response.status_code == 400
        assert response.json()["attr"] == "created_via"
        assert ExternalDataSource.objects.count() == 0

    def test_patch_external_data_source_ignores_created_via(self):
        source = self._create_external_data_source(created_via=ExternalDataSource.CreatedVia.WEB)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"created_via": "mcp"},
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.created_via == ExternalDataSource.CreatedVia.WEB

    def test_patch_external_data_source_accepts_null_created_via(self):
        # Historical rows created before migration 0049 have created_via=NULL. The
        # settings page spreads the GET payload back into PATCH, so null round-trips
        # through the serializer. allow_null=True keeps that path working.
        source = self._create_external_data_source()
        ExternalDataSource.objects.filter(pk=source.pk).update(created_via=None)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"created_via": None, "description": "edited"},
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.created_via is None
        assert source.description == "edited"

    @parameterized.expand(
        [
            ("omitted_defaults_false", {}, False),
            ("explicit_true", {"direct_query_enabled": True}, True),
            ("explicit_false", {"direct_query_enabled": False}, False),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_direct_query_enabled(self, _name, body, expected, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                **body,
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.direct_query_enabled is expected

    @patch("posthog.event_usage.posthoganalytics.capture")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_reports_analytics_event(self, _mock_validate, mock_capture):
        # report_user_action runs for real (not mocked) and the request carries the MCP marker, so the
        # test fails if the request stops being forwarded or `source` stops landing — the mcp/ui/api
        # attribution this PR exists to deliver.
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "mcp",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        assert response.status_code == 201, response.json()
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "data warehouse source created"]
        assert len(events) == 1
        properties = events[0].kwargs["properties"]
        assert properties["source"] == "mcp"  # request-derived transport
        assert properties["created_via"] == "mcp"  # caller's explicit intent
        assert properties["source_type"] == "Stripe"
        assert properties["source_id"] == str(response.json()["id"])
        assert properties["ssh_tunnel_enabled"] is False

    @parameterized.expand([("tunnel_on", True), ("tunnel_off", False)])
    @patch("posthog.event_usage.posthoganalytics.capture")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source.MySQLSource.get_connection_metadata",
        return_value={},
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source.MySQLSource.get_schemas",
        return_value=[
            SourceSchema(
                name="orders",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "bigint", False)],
            )
        ],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source.MySQLSource.validate_credentials_for_access_method",
        return_value=(True, None),
    )
    def test_create_direct_mysql_source_reports_ssh_tunnel_use(
        self, _name, tunnel_enabled, _mock_validate, _mock_get_schemas, _mock_metadata, mock_capture
    ):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "MySQL",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Private replica",
                "payload": {
                    "host": "db.internal.example.com",
                    "port": 3306,
                    "database": "app",
                    "user": "reader",
                    "password": "fake-password",
                    "ssh_tunnel": {
                        "enabled": tunnel_enabled,
                        "host": "bastion.example.com",
                        "port": 22,
                        "auth_type": {"selection": "password", "username": "tunnel", "password": "fake-password"},
                    },
                    "schemas": [{"name": "orders", "should_sync": True, "sync_type": None}],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "data warehouse source created"]
        assert len(events) == 1
        assert events[0].kwargs["properties"]["source_access_method"] == "direct"
        assert events[0].kwargs["properties"]["ssh_tunnel_enabled"] is tunnel_enabled

    @patch("posthog.event_usage.posthoganalytics.capture")
    def test_patch_external_data_source_reports_analytics_event(self, mock_capture):
        # Source originally created via the UI, then edited over MCP: the event must carry both the
        # edit's transport (source=mcp) and the unchanged original origin (created_via=web).
        source = self._create_external_data_source(created_via=ExternalDataSource.CreatedVia.WEB)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"description": "edited"},
            HTTP_X_POSTHOG_CLIENT="mcp",
        )

        assert response.status_code == 200, response.json()
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "data warehouse source updated"]
        assert len(events) == 1
        properties = events[0].kwargs["properties"]
        assert properties["source"] == "mcp"  # who performed the edit
        assert properties["created_via"] == ExternalDataSource.CreatedVia.WEB  # original origin, preserved
        assert properties["source_type"] == "Stripe"
        assert properties["source_id"] == str(source.pk)
        assert properties["ssh_tunnel_enabled"] is False

    @patch("posthog.event_usage.posthoganalytics.capture")
    def test_patch_reports_no_tunnel_when_saved_inputs_cannot_be_read(self, mock_capture):
        source = self._create_external_data_source()

        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_source.source_setup.uses_ssh_tunnel",
            side_effect=RuntimeError("credentials store unavailable"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"description": "edited"},
            )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.description == "edited"
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "data warehouse source updated"]
        assert len(events) == 1
        assert events[0].kwargs["properties"]["ssh_tunnel_enabled"] is False

    @parameterized.expand([("tunnel_on", "True", True), ("tunnel_off", "False", False)])
    @patch("posthog.event_usage.posthoganalytics.capture")
    def test_patch_direct_mysql_source_reports_ssh_tunnel_use(self, _name, stored_enabled, expected, mock_capture):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="MySQL",
            created_by=self.user,
            prefix="Private replica",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={
                "host": "db.internal.example.com",
                "port": "3306",
                "database": "app",
                "user": "reader",
                "password": "fake-password",
                "ssh_tunnel": {
                    "enabled": stored_enabled,
                    "host": "bastion.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "tunnel",
                        "password": "fake-password",
                        "passphrase": None,
                        "private_key": None,
                    },
                },
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"description": "edited"},
        )

        assert response.status_code == 200, response.json()
        events = [c for c in mock_capture.call_args_list if c.kwargs.get("event") == "data warehouse source updated"]
        assert len(events) == 1
        assert events[0].kwargs["properties"]["source_access_method"] == "direct"
        assert events[0].kwargs["properties"]["ssh_tunnel_enabled"] is expected

    def test_patch_external_data_source_toggles_direct_query_enabled(self):
        source = self._create_external_data_source()
        assert source.direct_query_enabled is False

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"direct_query_enabled": True},
        )

        assert response.status_code == 200, response.json()
        assert response.json()["direct_query_enabled"] is True
        source.refresh_from_db()
        assert source.direct_query_enabled is True

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials_for_access_method",
        return_value=(True, None),
    )
    def test_patch_external_data_source_preserves_cdc_config_when_schema_cleared(self, _mock_validate):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            job_inputs={
                "host": "localhost",
                "port": 5432,
                "database": "testdb",
                "user": "test",
                "password": "test",
                "schema": "public",
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "posthog_slot",
                "cdc_publication_name": "posthog_pub",
                "cdc_auto_drop_slot": False,
                "cdc_lag_warning_threshold_mb": 512,
                "cdc_lag_critical_threshold_mb": 1024,
                "cdc_consistent_point": "0/AA",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "testdb",
                    "user": "test",
                    "schema": "",
                    "cdc_enabled": False,
                    "cdc_management_mode": "self_managed",
                    "cdc_slot_name": "attacker_slot",
                    "cdc_publication_name": "attacker_pub",
                    "cdc_auto_drop_slot": True,
                    "cdc_lag_warning_threshold_mb": 1,
                    "cdc_lag_critical_threshold_mb": 2,
                    "cdc_consistent_point": "0/BAD",
                }
            },
            format="json",
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.job_inputs["schema"] == ""
        assert str(source.job_inputs["cdc_enabled"]) == "True"
        assert source.job_inputs["cdc_management_mode"] == "posthog"
        assert source.job_inputs["cdc_slot_name"] == "posthog_slot"
        assert source.job_inputs["cdc_publication_name"] == "posthog_pub"
        assert str(source.job_inputs["cdc_auto_drop_slot"]) == "False"
        assert str(source.job_inputs["cdc_lag_warning_threshold_mb"]) == "512"
        assert str(source.job_inputs["cdc_lag_critical_threshold_mb"]) == "1024"
        assert source.job_inputs["cdc_consistent_point"] == "0/AA"

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas(self, _mock_workflow_exists):
        source = self._create_external_data_source()
        schema_one = ExternalDataSchema.objects.create(
            name="Customers",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        schema_two = ExternalDataSchema.objects.create(
            name="Invoices",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
            data={
                "schemas": [
                    {"id": str(schema_one.id), "should_sync": False},
                    {"id": str(schema_two.id), "should_sync": False},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert {schema["id"]: schema["should_sync"] for schema in response.json()} == {
            str(schema_one.id): False,
            str(schema_two.id): False,
        }

        schema_one.refresh_from_db()
        schema_two.refresh_from_db()
        assert schema_one.should_sync is False
        assert schema_two.should_sync is False

    def test_bulk_update_schemas_reschedules_a_shared_view_once(self):
        source = self._create_external_data_source()
        dag = DAG.get_or_create_default(self.team)
        view = DataWarehouseSavedQuery.objects.create(
            name="orders_view", team=self.team, query={"query": "SELECT 1", "kind": "HogQLQuery"}
        )
        view_node = Node.objects.create(team=self.team, dag=dag, saved_query=view, type=NodeType.MAT_VIEW)
        set_declared_target(view_node, timedelta(minutes=15))
        schemas = []
        for name in ("Customers", "Invoices"):
            table = DataWarehouseTable.objects.create(name=f"stripe_{name.lower()}", team=self.team)
            schemas.append(
                ExternalDataSchema.objects.create(
                    name=name,
                    team_id=self.team.pk,
                    source=source,
                    table=table,
                    should_sync=True,
                    sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
                    sync_frequency_interval=timedelta(hours=24),
                )
            )
            source_node = Node.objects.create(
                team=self.team,
                dag=dag,
                name=name,
                type=NodeType.TABLE,
                properties={"origin": "warehouse", "warehouse_table_id": str(table.id)},
            )
            Edge.objects.create(team=self.team, dag=dag, source=source_node, target=view_node)

        async def no_existing_schedules(*_args, **_kwargs):
            async def empty():
                return
                yield

            return empty()

        service = "products.data_warehouse.backend.logic.data_load.service"
        reconcile = "products.data_modeling.backend.logic.schedule_reconcile"
        with (
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
                return_value=True,
            ),
            patch(f"{service}.sync_connect"),
            patch(f"{service}.update_schedule"),
            patch(f"{service}.trigger_schedule"),
            patch(f"{reconcile}.async_connect", new=AsyncMock(return_value=Mock(list_schedules=no_existing_schedules))),
            patch(f"{reconcile}.a_create_schedule", new=AsyncMock()) as create_tier_schedule,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={
                    "schemas": [
                        {"id": str(schemas[0].id), "sync_frequency": "1hour"},
                        {"id": str(schemas[1].id), "sync_frequency": "15min"},
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        created_tier_ids = [create_call.kwargs["id"] for create_call in create_tier_schedule.call_args_list]
        assert created_tier_ids == [f"{dag.id}:{int(timedelta(minutes=15).total_seconds())}"]

    @parameterized.expand(
        [
            ("canonical", "24hour", 200, timedelta(hours=24)),
            ("daily", "daily", 200, timedelta(hours=24)),
            ("hourly", "hourly", 200, timedelta(hours=1)),
            ("weekly", "weekly", 200, timedelta(days=7)),
            ("sixty_minutes", "60min", 200, timedelta(hours=1)),
            ("one_h", "1h", 200, timedelta(hours=1)),
            ("never", "never", 400, timedelta(hours=6)),
            ("unknown", "fortnightly", 400, timedelta(hours=6)),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_sync_frequency_synonyms(
        self, _name, sync_frequency, expected_status, expected_interval, _mock_workflow_exists
    ):
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(hours=6),
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
            data={"schemas": [{"id": str(schema.id), "sync_frequency": sync_frequency}]},
            format="json",
        )

        assert response.status_code == expected_status, response.content
        schema.refresh_from_db()
        assert schema.sync_frequency_interval == expected_interval
        if sync_frequency == "never":
            assert "should_sync" in str(response.json())
        elif expected_status == 400:
            assert "5min" in str(response.json())
            assert "30day" in str(response.json())

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_sets_primary_key_columns(self, _mock_workflow_exists):
        # A keyless incremental table fails its sync until someone picks a primary key, and a source
        # can land hundreds of them at once. Undeclared fields are dropped in validation, so without
        # primary_key_columns on this serializer the batch returns 200 having changed nothing.
        source = self._create_external_data_source()
        schemas = [
            ExternalDataSchema.objects.create(
                name=name,
                team_id=self.team.pk,
                source=source,
                should_sync=True,
                sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
                sync_type_config={"incremental_field": "updated_at", "incremental_field_type": "datetime"},
            )
            for name in ("Customers", "Invoices")
        ]

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
            data={"schemas": [{"id": str(schema.id), "primary_key_columns": ["id"]} for schema in schemas]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [schema["primary_key_columns"] for schema in response.json()] == [["id"], ["id"]]

        for schema in schemas:
            schema.refresh_from_db()
            assert schema.sync_type_config.get("primary_key_columns") == ["id"]

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_sets_full_refresh_interval(self, _mock_workflow_exists):
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={"incremental_field": "updated_at", "incremental_field_type": "datetime"},
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
            data={
                "schemas": [
                    {"id": str(schema.id), "full_refresh_interval_days": 7, "full_refresh_time_of_day": "03:00:00"}
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()[0]["full_refresh_interval_days"] == 7
        schema.refresh_from_db()
        assert schema.full_refresh_interval_days == 7
        assert str(schema.full_refresh_time_of_day) == "03:00:00"
        assert schema.next_full_refresh_at is not None
        assert schema.next_full_refresh_at.strftime("%H:%M:%S") == "03:00:00"

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=True,
    )
    def test_bulk_update_schemas_runs_deferred_temporal_updates(self, _mock_workflow_exists):
        # Enabled schema with an existing schedule: a frequency change re-issues (updates) it.
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
        ) as mock_sync_external_data_job_workflow:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "sync_frequency": "7day"}]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

        schema.refresh_from_db()
        assert sync_frequency_interval_to_sync_frequency(schema.sync_frequency_interval) == "7day"
        assert mock_sync_external_data_job_workflow.call_count == 1
        assert mock_sync_external_data_job_workflow.call_args.kwargs == {"create": False, "should_sync": True}
        assert mock_sync_external_data_job_workflow.call_args.args[0].id == schema.id

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_runs_source_discovery_outside_transaction(self, _mock_workflow_exists):
        # `_is_webhook_only_schema` reaches the external source (e.g. Google Ads token refresh + field
        # query). It must run before the per-schema transaction opens — running it inside update()'s
        # transaction held the DB connection idle-in-transaction long enough for the server to close it.

        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Customers",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        # The bulk loop opens a per-schema transaction (a nested savepoint) around update(). Compare the
        # savepoint depth at call time against the baseline before the request: equal ⇒ called from the
        # pre-transaction warm step (the fix); baseline + 1 ⇒ called inside update()'s transaction.
        baseline_savepoint_depth = len(connection.savepoint_ids)
        savepoint_depth_at_call: list[int] = []

        def record_savepoint_depth(_schema):
            savepoint_depth_at_call.append(len(connection.savepoint_ids))
            return False

        with patch.object(ExternalDataSchemaSerializer, "_is_webhook_only_schema", side_effect=record_savepoint_depth):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "should_sync": True, "sync_type": "full_refresh"}]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        # Called exactly once (memoized across warm + update), outside the per-schema transaction.
        assert savepoint_depth_at_call == [baseline_savepoint_depth]
        schema.refresh_from_db()
        assert schema.should_sync is True

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_to_xmin_discovers_every_table_in_one_call_outside_transaction(
        self, _mock_workflow_exists
    ):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
            SourceSchema as _SourceSchema,
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_type=ExternalDataSourceType.POSTGRES,
            job_inputs={"host": "h", "port": 5432, "database": "d", "user": "u", "password": "p", "schema": "public"},
        )
        schemas = {
            name: ExternalDataSchema.objects.create(
                name=name,
                team_id=self.team.pk,
                source=source,
                should_sync=False,
                sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
                sync_type_config={"primary_key_columns": ["id"]},
            )
            for name in ("orders", "users", "orders_view")
        }

        baseline_savepoint_depth = len(connection.savepoint_ids)
        discovery_calls: list[tuple[list[str], int]] = []

        def discover(_config, _team_id, names=None, force_refresh=False, api_version=None):
            discovery_calls.append((sorted(names or []), len(connection.savepoint_ids)))
            return [
                _SourceSchema(
                    name=name,
                    supports_incremental=False,
                    supports_append=False,
                    supports_xmin=name != "orders_view",
                )
                for name in names or []
            ]

        with patch.object(PostgresSource, "get_schemas", side_effect=discover):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "sync_type": "xmin"} for schema in schemas.values()]},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        detail = response.json()["detail"]
        assert "orders_view (xmin replication is not available" in detail
        assert discovery_calls == [(["orders", "orders_view", "users"], baseline_savepoint_depth)]
        for name, schema in schemas.items():
            schema.refresh_from_db()
            expected = (
                ExternalDataSchema.SyncType.FULL_REFRESH if name == "orders_view" else ExternalDataSchema.SyncType.XMIN
            )
            assert schema.sync_type == expected, name

    @parameterized.expand(
        [
            (
                "db_error",
                psycopg.OperationalError("the connection is closed"),
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "temporary error",
                True,
            ),
            # A validation failure fails the same way on retry, so the message must not advise one.
            (
                "validation_error",
                ValidationError("Table1 cannot be changed"),
                status.HTTP_400_BAD_REQUEST,
                "cannot be changed",
                False,
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_one_schema_failing_does_not_block_others(
        self,
        _name,
        raised_exception,
        expected_status,
        expected_detail_substring,
        expect_retry_advice,
        _mock_workflow_exists,
    ):
        # Each schema commits in its own transaction. A failure on one schema — a database error
        # mid-save, or a validation error raised inside update() — must not roll back or block the
        # others: every schema is attempted, and the failures are reported per schema (503 for a
        # database error, 400 when it is only validation) instead of 500ing the whole batch.
        from products.warehouse_sources.backend.presentation.views.external_data_schema import (
            ExternalDataSchemaSerializer,
        )

        source = self._create_external_data_source()
        schemas = [
            ExternalDataSchema.objects.create(
                name=f"Table{i}",
                team_id=self.team.pk,
                source=source,
                should_sync=True,
                sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            )
            for i in range(3)
        ]
        original_interval = schemas[1].sync_frequency_interval

        original_update = ExternalDataSchemaSerializer.update
        attempted = 0

        def _failing_update(serializer_self, instance, validated_data):
            nonlocal attempted
            attempted += 1
            if attempted == 2:
                raise raised_exception
            return original_update(serializer_self, instance, validated_data)

        with (
            patch.object(ExternalDataSchemaSerializer, "update", _failing_update),
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(s.id), "sync_frequency": "7day"} for s in schemas]},
                format="json",
            )

        # Every schema is attempted despite the second one failing.
        assert attempted == 3
        # The failure is surfaced with the right status and names only the schema that failed.
        assert response.status_code == expected_status
        detail = response.json()["detail"]
        assert "Table1" in detail
        assert expected_detail_substring in detail
        assert ("try again" in detail.lower() or "retry" in detail.lower()) == expect_retry_advice
        assert "Table0" not in detail
        assert "Table2" not in detail

        for schema in schemas:
            schema.refresh_from_db()
        # The schemas before and after the failure are committed...
        assert sync_frequency_interval_to_sync_frequency(schemas[0].sync_frequency_interval) == "7day"
        assert sync_frequency_interval_to_sync_frequency(schemas[2].sync_frequency_interval) == "7day"
        # ...and the one that failed keeps its original frequency.
        assert schemas[1].sync_frequency_interval == original_interval

    def test_bulk_update_schemas_invalid_payload_rejected_before_any_write(self):
        # The batch is validated up front (per-schema is_valid), so an invalid payload rejects the
        # whole request with nothing written — even the valid schema listed alongside it is not
        # committed. With per-schema commits, this preflight is what keeps a bad batch all-or-nothing.
        source = self._create_external_data_source()
        valid_schema = ExternalDataSchema.objects.create(
            name="Valid",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        invalid_schema = ExternalDataSchema.objects.create(
            name="Invalid",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        valid_original = valid_schema.sync_frequency_interval
        invalid_original = invalid_schema.sync_frequency_interval

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
            data={
                "schemas": [
                    {"id": str(valid_schema.id), "sync_frequency": "7day"},
                    {"id": str(invalid_schema.id), "sync_frequency": "not_a_real_frequency"},
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

        valid_schema.refresh_from_db()
        invalid_schema.refresh_from_db()
        # Nothing was persisted — the valid schema, listed first, was not committed.
        assert valid_schema.sync_frequency_interval == valid_original
        assert invalid_schema.sync_frequency_interval == invalid_original

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_fails_when_schedule_update_fails_after_save(self, _mock_workflow_exists):
        # When a schema's row commits but its Temporal schedule update fails in the post-commit step,
        # the request fails — the batch did not fully apply. The committed row stands (it can't be
        # un-committed), and the failure is logged with the schema id.
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Table0",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with (
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow",
                side_effect=Exception("temporal unavailable"),
            ),
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_source.base.logger"
            ) as mock_logger,
        ):
            try:
                response = self.client.patch(
                    f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                    data={"schemas": [{"id": str(schema.id), "sync_frequency": "7day"}]},
                    format="json",
                )
            except Exception:
                response = None

        # The request did not succeed — it either raised or returned a server error.
        assert response is None or response.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR
        # The per-schema commit happened before the schedule update, so the row is still persisted...
        schema.refresh_from_db()
        assert sync_frequency_interval_to_sync_frequency(schema.sync_frequency_interval) == "7day"
        # ...and the failure was logged with the schema id.
        assert any(call.kwargs.get("schema_id") == str(schema.id) for call in mock_logger.warning.call_args_list)

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_webhook_reconcile_raising_does_not_500(self, _mock_workflow_exists):
        # Webhook reconcile runs as a deferred post-commit hook in the bulk path, AFTER the
        # atomic block. If it raised there it would 500 the request with the rows already
        # committed. Guard that a raising reconcile is swallowed and the response stays 200.
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookCreationResult
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
            SourceSchema as _SourceSchema,
        )

        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Charge",
            team_id=self.team.pk,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        from products.data_warehouse.backend.facade.contracts import WebhookHogFunctionCreateResult

        mock_hog_fn_result = WebhookHogFunctionCreateResult(
            hog_function_id=str(uuid.uuid4()),
            webhook_url="https://test.com/webhook",
            hog_function_created=False,
        )
        mock_webhook_schemas = [
            _SourceSchema(name="Charge", supports_incremental=True, supports_append=True, supports_webhooks=True),
        ]

        with (
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.get_or_create_webhook_hog_function",
                return_value=mock_hog_fn_result,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.sync_webhook_events",
                side_effect=ValueError("Missing Stripe API key"),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas",
                return_value=mock_webhook_schemas,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook",
                return_value=WebhookCreationResult(success=True),
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={
                    "schemas": [
                        {
                            "id": str(schema.id),
                            "sync_type": "webhook",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        }
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        schema.refresh_from_db()
        assert schema.sync_type == ExternalDataSchema.SyncType.WEBHOOK

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_apply_sync_defaults_fills_settings_from_source(self, _mock_workflow_exists):
        # `apply_sync_defaults` on a schema with no sync method: one discovery call fills in the
        # default sync settings and the schema is enabled with them. Without this the request
        # would 400 with "Sync type must be set up first before enabling schema".
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
            SourceSchema as _SourceSchema,
        )
        from products.warehouse_sources.backend.types import IncrementalFieldType

        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
            sync_type=None,
        )

        discovered = [
            _SourceSchema(
                name="Customer",
                supports_incremental=True,
                supports_append=True,
                incremental_fields=[
                    {
                        "label": "updated_at",
                        "type": IncrementalFieldType.DateTime,
                        "field": "updated_at",
                        "field_type": IncrementalFieldType.DateTime,
                        "nullable": False,
                    }
                ],
                detected_primary_keys=["id"],
            )
        ]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas",
                return_value=discovered,
            ) as mock_get_schemas,
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ) as mock_sync_workflow,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "should_sync": True, "apply_sync_defaults": True}]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()[0]["should_sync"] is True
        assert response.json()[0]["sync_type"] == "incremental"

        schema.refresh_from_db()
        assert schema.should_sync is True
        assert schema.sync_type == ExternalDataSchema.SyncType.INCREMENTAL
        assert schema.sync_type_config.get("incremental_field") == "updated_at"
        assert schema.sync_type_config.get("incremental_field_type") == "datetime"
        assert schema.sync_type_config.get("primary_key_columns") == ["id"]

        # One discovery round-trip for the whole batch — the webhook-only warm check reuses it.
        assert mock_get_schemas.call_count == 1
        assert mock_get_schemas.call_args.kwargs.get("names") == ["Customer"]
        # The newly enabled schema gets its Temporal schedule created.
        assert mock_sync_workflow.call_count == 1
        assert mock_sync_workflow.call_args.kwargs == {"create": True, "should_sync": True}

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_finds_renamed_schema_by_resource_id(self, _mock_workflow_exists):
        from products.warehouse_sources.backend.models.external_data_schema import SCHEMA_RESOURCE_ID_METADATA_KEY
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema

        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="budget",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
            sync_type=None,
            sync_type_config={"schema_metadata": {SCHEMA_RESOURCE_ID_METADATA_KEY: "7"}},
        )
        discovered = SourceSchema(
            name="budget_2025",
            supports_incremental=False,
            supports_append=False,
            schema_metadata={SCHEMA_RESOURCE_ID_METADATA_KEY: "7"},
        )

        with (
            patch.object(StripeSource, "uses_stable_schema_resource_ids", True),
            patch.object(StripeSource, "get_schemas", return_value=[discovered]) as mock_get_schemas,
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "should_sync": True, "apply_sync_defaults": True}]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()[0]["should_sync"] is True
        assert response.json()[0]["sync_type"] == "full_refresh"
        assert mock_get_schemas.call_args.kwargs["names"] is None

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    def test_bulk_update_schemas_apply_sync_defaults_webhook_only_fails_only_that_schema(self, _mock_workflow_exists):
        # A webhook-only table can't be enabled with polling defaults: it fails with a clear
        # reason while the rest of the batch is still applied.
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import (
            SourceSchema as _SourceSchema,
        )

        source = self._create_external_data_source()
        webhook_only_schema = ExternalDataSchema.objects.create(
            name="Discount", team_id=self.team.pk, source=source, should_sync=False, sync_type=None
        )
        normal_schema = ExternalDataSchema.objects.create(
            name="Customer", team_id=self.team.pk, source=source, should_sync=False, sync_type=None
        )

        discovered = [
            _SourceSchema(
                name="Discount",
                supports_incremental=False,
                supports_append=False,
                supports_webhooks=True,
                webhook_only=True,
            ),
            _SourceSchema(name="Customer", supports_incremental=False, supports_append=False),
        ]

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas",
                return_value=discovered,
            ),
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.sync_external_data_job_workflow"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={
                    "schemas": [
                        {"id": str(webhook_only_schema.id), "should_sync": True, "apply_sync_defaults": True},
                        {"id": str(normal_schema.id), "should_sync": True, "apply_sync_defaults": True},
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        detail = response.json()["detail"]
        assert "Discount" in detail
        assert "pick the webhook sync method" in detail.lower()
        assert "try again" not in detail.lower() and "retry" not in detail.lower()

        webhook_only_schema.refresh_from_db()
        normal_schema.refresh_from_db()
        assert webhook_only_schema.should_sync is False
        assert webhook_only_schema.sync_type is None
        assert normal_schema.should_sync is True
        assert normal_schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=True,
    )
    def test_bulk_update_schemas_apply_sync_defaults_discovery_failure_spares_other_items(self, _mock_workflow_exists):
        # An unreachable source fails only the items that needed discovery; items that don't
        # need defaults still apply.
        source = self._create_external_data_source()
        unconfigured_schema = ExternalDataSchema.objects.create(
            name="Customer", team_id=self.team.pk, source=source, should_sync=False, sync_type=None
        )
        configured_schema = ExternalDataSchema.objects.create(
            name="Invoice",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas",
                side_effect=requests.ConnectionError("connection refused"),
            ),
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.unpause_external_data_schedule"
            ) as mock_unpause,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={
                    "schemas": [
                        {"id": str(unconfigured_schema.id), "should_sync": True, "apply_sync_defaults": True},
                        {"id": str(configured_schema.id), "should_sync": True},
                    ]
                },
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        detail = response.json()["detail"]
        assert "Customer" in detail
        assert "could not read the source" in detail

        unconfigured_schema.refresh_from_db()
        configured_schema.refresh_from_db()
        assert unconfigured_schema.should_sync is False
        assert configured_schema.should_sync is True
        assert mock_unpause.call_count == 1

    @parameterized.expand(
        [
            # A bad-credentials rejection from the customer's database is theirs to fix and is
            # already reported back in the response, so it must not be captured as error-tracking noise.
            (
                "expected_credential_error",
                psycopg.OperationalError(
                    'connection failed: FATAL:  password authentication failed for user "postgres"'
                ),
                False,
            ),
            # An unexpected error still points at a bug in our discovery code, so keep capturing it.
            ("unexpected_error", ValueError("unexpected discovery failure"), True),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=False,
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    def test_bulk_update_schemas_apply_sync_defaults_skips_capture_for_expected_errors(
        self, _name, raised_exception, should_capture, mock_capture_exception, _mock_workflow_exists
    ):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="pg",
            job_inputs={
                "host": "localhost",
                "port": 5432,
                "database": "app",
                "user": "user",
                "password": "pass",
                "schema": "public",
            },
        )
        schema = ExternalDataSchema.objects.create(
            name="Customer", team_id=self.team.pk, source=source, should_sync=False, sync_type=None
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.get_schemas",
            side_effect=raised_exception,
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "should_sync": True, "apply_sync_defaults": True}]},
                format="json",
            )

        # Discovery failed, so the schema is reported back either way and stays unconfigured.
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "could not read the source" in response.json()["detail"]
        schema.refresh_from_db()
        assert schema.should_sync is False

        assert mock_capture_exception.called is should_capture

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_schema.external_data_workflow_exists",
        return_value=True,
    )
    def test_bulk_update_schemas_apply_sync_defaults_noop_for_configured_schema(self, _mock_workflow_exists):
        # A schema that already has a sync method is just re-enabled: no discovery round-trip,
        # and its existing sync settings are not clobbered by defaults.
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="Customer",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas"
            ) as mock_get_schemas,
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_schema.unpause_external_data_schedule"
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas",
                data={"schemas": [{"id": str(schema.id), "should_sync": True, "apply_sync_defaults": True}]},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        schema.refresh_from_db()
        assert schema.should_sync is True
        assert schema.sync_type == ExternalDataSchema.SyncType.FULL_REFRESH
        mock_get_schemas.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_prefix_external_data_source(self, _mock_validate):
        # Create no prefix

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "full_refresh",
                        },
                        {"name": STRIPE_SUBSCRIPTION_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRODUCT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CHARGE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_REFUND_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CREDIT_NOTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_ITEM_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PAYOUT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_DISPUTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )
        self.assertEqual(response.status_code, 201)

        # Try to create same type without prefix again

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "full_refresh",
                        },
                        {"name": STRIPE_SUBSCRIPTION_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRODUCT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CHARGE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_REFUND_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CREDIT_NOTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_ITEM_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PAYOUT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_DISPUTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "message": "You already have a source of this type. Add a table prefix so this connection's tables don't clash with your existing source.",
                "code": "duplicate_source",
            },
        )

        # Create with prefix
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "full_refresh",
                        },
                        {"name": STRIPE_SUBSCRIPTION_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRODUCT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CHARGE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_REFUND_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CREDIT_NOTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_ITEM_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PAYOUT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_DISPUTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
                "prefix": "test_",
            },
        )

        self.assertEqual(response.status_code, 201)

        # Try to create same type with same prefix again
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "full_refresh",
                        },
                        {"name": STRIPE_SUBSCRIPTION_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRODUCT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PRICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CHARGE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_REFUND_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_CREDIT_NOTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_INVOICE_ITEM_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_PAYOUT_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                        {"name": STRIPE_DISPUTE_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
                "prefix": "test_",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(),
            {
                "message": "Another source of this type already uses the prefix 'test_'. Choose a different prefix so this connection's tables don't clash.",
                "code": "duplicate_prefix",
            },
        )

    def _make_external_data_source(
        self, source_type: str = "Postgres", prefix: t.Optional[str] = None, deleted: bool = False
    ) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type=source_type,
            created_by=self.user,
            prefix=prefix,
            deleted=deleted,
            job_inputs={},
        )

    @parameterized.expand(
        [
            # (description, existing_sources, requested_prefix, expected_status, expected_message)
            ("empty team allows no prefix", [], "", 200, None),
            ("empty team allows any prefix", [], "foo_", 200, None),
            (
                "only prefixed sources allow new no-prefix source",
                [("foo_", False), ("bar_", False)],
                "",
                200,
                None,
            ),
            (
                "only prefixed sources allow new distinct prefix",
                [("foo_", False)],
                "baz_",
                200,
                None,
            ),
            (
                "duplicate prefix is rejected",
                [("foo_", False)],
                "foo_",
                400,
                "Another source of this type already uses the prefix 'foo_'. Choose a different prefix so this connection's tables don't clash.",
            ),
            (
                "no-prefix source (null) blocks another no-prefix",
                [(None, False)],
                "",
                400,
                "You already have a source of this type. Add a table prefix so this connection's tables don't clash with your existing source.",
            ),
            (
                "no-prefix source (empty string) blocks another no-prefix",
                [("", False)],
                "",
                400,
                "You already have a source of this type. Add a table prefix so this connection's tables don't clash with your existing source.",
            ),
            (
                "no-prefix source still allows a prefixed source",
                [(None, False)],
                "foo_",
                200,
                None,
            ),
            (
                # Regression: GitHub issue #60559
                "soft-deleted no-prefix source does not block recreation",
                [(None, True), ("foo_", False), ("bar_", False)],
                "",
                200,
                None,
            ),
            (
                "soft-deleted prefix does not block reuse",
                [("foo_", True)],
                "foo_",
                200,
                None,
            ),
        ]
    )
    def test_source_prefix_validation(
        self,
        _description: str,
        existing_sources: list[tuple[t.Optional[str], bool]],
        requested_prefix: str,
        expected_status: int,
        expected_message: t.Optional[str],
    ) -> None:
        for prefix, deleted in existing_sources:
            self._make_external_data_source(source_type="Postgres", prefix=prefix, deleted=deleted)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/source_prefix/",
            data={"source_type": "Postgres", "prefix": requested_prefix},
        )

        self.assertEqual(response.status_code, expected_status)
        if expected_message is not None:
            self.assertEqual(response.json()["message"], expected_message)

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_can_recreate_no_prefix_source_after_deletion(self, _mock_validate):
        # Regression for GitHub #60559: deleting the only no-prefix source of a
        # type must allow recreating one with the same (empty) prefix, even when
        # other prefixed sources of the same type still exist.
        self._make_external_data_source(source_type="Stripe", prefix="foo_")

        create_response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )
        self.assertEqual(create_response.status_code, 201, create_response.json())
        source_id = create_response.json()["id"]

        delete_response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source_id}")
        self.assertEqual(delete_response.status_code, 204)

        recreate_response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )
        self.assertEqual(recreate_response.status_code, 201, recreate_response.json())

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_incremental(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_SUBSCRIPTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_PRODUCT_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_PRICE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_INVOICE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_CHARGE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                        },
                    ],
                },
            },
        )
        self.assertEqual(response.status_code, 201)

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_incremental_missing_field(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_SUBSCRIPTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_PRODUCT_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_PRICE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_INVOICE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                        {
                            "name": STRIPE_CHARGE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field_type": "integer",
                        },
                    ],
                },
            },
        )
        assert response.status_code == 400
        assert len(ExternalDataSource.objects.all()) == 0

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_incremental_missing_type(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                        {
                            "name": STRIPE_SUBSCRIPTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                        {
                            "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                        {
                            "name": STRIPE_PRODUCT_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                        {
                            "name": STRIPE_PRICE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                        {
                            "name": STRIPE_INVOICE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                        {
                            "name": STRIPE_CHARGE_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                        },
                    ],
                },
            },
        )
        assert response.status_code == 400
        assert len(ExternalDataSource.objects.all()) == 0

    @parameterized.expand(
        [
            ("too_large", 5_184_001),
            ("negative", -1),
            ("non_integer_string", "soon"),
            ("non_integer_float", 1.5),
            ("boolean", True),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_incremental_invalid_lookback(
        self, _name: str, lookback_value: object, _mock_validate: MagicMock
    ):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                            "incremental_field_lookback_seconds": lookback_value,
                        },
                    ],
                },
            },
        )
        assert response.status_code == 400
        assert len(ExternalDataSource.objects.all()) == 0

    @parameterized.expand(
        [
            ("max_allowed", 5_184_000),
            ("zero", 0),
            ("whole_number_float", 3600.0),
            ("none", None),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_incremental_valid_lookback(
        self, _name: str, lookback_value: object, _mock_validate: MagicMock
    ):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "schemas": [
                        {
                            "name": STRIPE_BALANCE_TRANSACTION_RESOURCE_NAME,
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "created",
                            "incremental_field_type": "integer",
                            "incremental_field_lookback_seconds": lookback_value,
                        },
                    ],
                },
            },
        )
        assert response.status_code == 201

    def test_create_external_data_source_bigquery_removes_project_id_prefix(self):
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.get_schemas",
                return_value=[
                    SourceSchema(
                        name="my_table",
                        supports_incremental=False,
                        supports_append=False,
                        columns=[("something", "DATE", False)],
                        detected_primary_keys=["something"],
                    )
                ],
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
                return_value=(True, None),
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "BigQuery",
                    "created_via": "web",
                    "payload": {
                        "schemas": [
                            {
                                "name": "my_table",
                                "should_sync": True,
                                "sync_type": "incremental",
                                "incremental_field": "id",
                                "incremental_field_type": "integer",
                            },
                        ],
                        "dataset_id": "my_project.my_dataset",
                        "auth_type": {
                            "selection": "key_file",
                            "key_file": {
                                "project_id": "my_project",
                                "private_key": "my_private_key",
                                "private_key_id": "my_private_key_id",
                                "token_uri": "https://google.com",
                                "client_email": "test@posthog.com",
                            },
                        },
                    },
                },
            )
        assert response.status_code == 201
        assert len(ExternalDataSource.objects.all()) == 1

        source = response.json()
        source_model = ExternalDataSource.objects.get(id=source["id"])

        assert SourceInputsStore.load(source_model)["auth_type"]["key_file"]["project_id"] == "my_project"
        assert SourceInputsStore.load(source_model)["auth_type"]["key_file"]["private_key"] == "my_private_key"
        assert SourceInputsStore.load(source_model)["auth_type"]["key_file"]["private_key_id"] == "my_private_key_id"
        assert SourceInputsStore.load(source_model)["dataset_id"] == "my_project.my_dataset"

    def test_create_external_data_source_missing_required_bigquery_job_input(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "BigQuery",
                "created_via": "web",
                "payload": {
                    "dataset_id": "my_dataset",
                    "auth_type": {
                        "selection": "key_file",
                        "key_file": {
                            "project_id": "my_project",
                            "token_uri": "https://google.com",
                            "client_email": "test@posthog.com",
                        },
                    },
                },
            },
        )
        assert response.status_code == 400
        assert len(ExternalDataSource.objects.all()) == 0
        assert response.json()["message"].startswith("Invalid source config")
        assert "not a complete Google Cloud service account key" in response.json()["message"]

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    def test_create_external_data_source_bigquery_returns_400_on_credentials_rejected_during_schema_discovery(
        self, mock_capture_exception
    ):
        # `get_schemas` opens its own BigQuery connection, so credentials that passed the earlier
        # live validation can still be rejected here (e.g. a key rotated/revoked in between).
        from products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.bigquery import (
            BIGQUERY_CREDENTIALS_REJECTED_ERROR,
            BigQueryCredentialsRejectedError,
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
                return_value=(True, None),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.get_schemas",
                # Mirrors the real message `get_columns` raises: it keeps the `invalid_grant` marker
                # inline so `get_non_retryable_errors` ("invalid_grant" -> BIGQUERY_CREDENTIALS_REJECTED_ERROR)
                # still matches it, unlike the plain BIGQUERY_CREDENTIALS_REJECTED_ERROR constant.
                side_effect=BigQueryCredentialsRejectedError(
                    "Your BigQuery service account credentials were rejected by Google (invalid_grant). "
                    "The key may have been rotated or revoked, or the service account deleted. "
                    "Please upload a new Google Cloud JSON key file."
                ),
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "BigQuery",
                    "created_via": "web",
                    "payload": {
                        "schemas": [
                            {"name": "my_table", "should_sync": True, "sync_type": "full_refresh"},
                        ],
                        "dataset_id": "my_project.my_dataset",
                        "auth_type": {
                            "selection": "key_file",
                            "key_file": {
                                "project_id": "my_project",
                                "private_key": "my_private_key",
                                "private_key_id": "my_private_key_id",
                                "token_uri": "https://google.com",
                                "client_email": "test@posthog.com",
                            },
                        },
                    },
                },
            )

        assert response.status_code == 400
        assert response.json()["message"] == BIGQUERY_CREDENTIALS_REJECTED_ERROR
        assert ExternalDataSource.objects.count() == 0
        mock_capture_exception.assert_not_called()

    def test_list_external_data_source_query_count_does_not_scale_with_sources(self):
        # N+1 regression guard: created_by, revenue_analytics_config, schemas and the latest job are
        # all fetched up front, so listing must cost the same number of queries regardless of how many
        # sources exist. Comparing two source counts catches a re-introduced per-source query (e.g.
        # dropping select_related on the revenue_analytics_config reverse 1:1) without pinning a magic
        # number. A warm-up request first primes any per-process caches so the two measurements match.
        self._create_external_data_source()
        self._create_external_data_source()
        self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")

        with CaptureQueriesContext(connection) as two_sources:
            response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 2)

        self._create_external_data_source()
        self._create_external_data_source()
        with CaptureQueriesContext(connection) as four_sources:
            response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")
        self.assertEqual(len(response.json()["results"]), 4)

        self.assertEqual(
            len(four_sources.captured_queries),
            len(two_sources.captured_queries),
            "Listing external data sources should not issue additional queries per source",
        )

    def test_list_omits_table_columns_but_retrieve_includes_them(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )
        table = DataWarehouseTable.objects.create(
            name="Accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns={"id": {"clickhouse": "Int32", "hogql": "integer", "valid": True}},
        )
        ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="Accounts",
            should_sync=True,
            table=table,
        )

        # The list view never reads schemas[].table.columns, so it serializes a trimmed table shape
        # (id, name, row_count) and omits columns entirely — no expensive HogQL field serialization.
        list_payload = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/").json()
        list_table = list_payload["results"][0]["schemas"][0]["table"]
        self.assertEqual(list_table["name"], "Accounts")
        self.assertNotIn("columns", list_table)

        # The single-source read still populates columns for the schema detail page.
        retrieve_payload = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}").json()
        retrieve_columns = retrieve_payload["schemas"][0]["table"]["columns"]
        self.assertTrue(any(column["key"] == "id" for column in retrieve_columns))

    def _create_searchable_source(self, source_type: str, prefix: str) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type=source_type,
            created_by=self.user,
            prefix=prefix,
        )

    # Sentinel resolved to a freshly-created source's opaque internal source_id at runtime,
    # to assert that searching by it no longer matches.
    SEARCH_BY_INTERNAL_SOURCE_ID = object()

    @parameterized.expand(
        [
            ("by_source_type", "Stripe", ["prod_payments"]),
            ("by_source_type_other", "Postgres", ["analytics"]),
            ("by_prefix_partial", "prod_", ["prod_payments"]),
            ("by_prefix_full", "analytics", ["analytics"]),
            ("no_match", "nonexistent", []),
            ("internal_source_id_is_not_searchable", SEARCH_BY_INTERNAL_SOURCE_ID, []),
        ]
    )
    def test_list_external_data_source_search(self, _name, term, expected_prefixes):
        sources = {
            "prod_payments": self._create_searchable_source(source_type="Stripe", prefix="prod_payments"),
            "analytics": self._create_searchable_source(source_type="Postgres", prefix="analytics"),
        }
        if term is self.SEARCH_BY_INTERNAL_SOURCE_ID:
            term = sources["analytics"].source_id

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/?search={term}")

        assert response.status_code == 200
        returned_prefixes = sorted(r["prefix"] for r in response.json()["results"])
        assert returned_prefixes == sorted(expected_prefixes)

    def test_connections_returns_lightweight_direct_connection_options(self):
        postgres_source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="Primary database",
            description="Prod Postgres replica",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "password": "secret", "schema": "public"},
            connection_metadata={"engine": "duckdb", "database": "ducklake", "available_functions": ["date_bin"]},
        )
        mysql_source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="MySQL",
            created_by=self.user,
            prefix="Reporting MySQL",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "password": "secret"},
            connection_metadata={"engine": "mysql", "database": "warehouse", "version": "9.6.0"},
        )
        snowflake_source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Snowflake",
            created_by=self.user,
            prefix="Analytics Snowflake",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"account_id": "acct", "database": "TPCH_SF1"},
            connection_metadata={"engine": "snowflake", "database": "TPCH_SF1"},
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/connections/")

        self.assertEqual(response.status_code, 200)
        payload = sorted(response.json(), key=lambda item: item["prefix"])
        self.assertEqual(
            payload,
            [
                {
                    "id": str(snowflake_source.pk),
                    "prefix": "Analytics Snowflake",
                    "engine": "snowflake",
                    "source_type": "Snowflake",
                    "access_method": "direct",
                    "supports_hogql": True,
                    "is_builtin_managed_warehouse": False,
                    "description": None,
                    "schema_name": None,
                },
                {
                    "id": str(postgres_source.pk),
                    "prefix": "Primary database",
                    "engine": "duckdb",
                    "source_type": "Postgres",
                    "access_method": "direct",
                    "supports_hogql": True,
                    "is_builtin_managed_warehouse": False,
                    "description": "Prod Postgres replica",
                    "schema_name": "public",
                },
                {
                    "id": str(mysql_source.pk),
                    "prefix": "Reporting MySQL",
                    "engine": "mysql",
                    "source_type": "MySQL",
                    "access_method": "direct",
                    "supports_hogql": True,
                    "is_builtin_managed_warehouse": False,
                    "description": None,
                    "schema_name": None,
                },
            ],
        )

    def test_connections_lists_synced_sources_only_when_direct_query_enabled(self):
        enabled_synced = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="Enabled synced",
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=True,
            job_inputs={"host": "localhost", "password": "secret"},
        )
        # Toggle off: must not be listed.
        ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="Disabled synced",
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=False,
            job_inputs={"host": "localhost", "password": "secret"},
        )
        # No direct engine for the type: must not be listed even with the toggle on.
        ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            prefix="Stripe synced",
            access_method=ExternalDataSource.AccessMethod.WAREHOUSE,
            direct_query_enabled=True,
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/connections/")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual([item["id"] for item in payload], [str(enabled_synced.pk)])
        self.assertEqual(payload[0]["access_method"], "warehouse")
        self.assertEqual(payload[0]["source_type"], "Postgres")
        self.assertEqual(payload[0]["supports_hogql"], True)

    def test_direct_connection_options_lists_every_direct_capable_source_type(self):
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/direct_connection_options/")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        source_types = {option["source_type"] for option in payload}

        # Guards the drift the picker hit: a direct-capable engine must surface as an addable option.
        self.assertTrue({"Postgres", "MySQL", "Snowflake", "Redshift", "ClickHouse", "Trino"}.issubset(source_types))
        self.assertNotIn("Stripe", source_types)
        # BigQuery is gated on the bigquery-direct-query flag, off by default.
        self.assertNotIn("BigQuery", source_types)

        with patch(
            "posthog.hogql.direct_sql.capability.bigquery_direct_query_enabled",
            return_value=True,
        ):
            flag_on = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/direct_connection_options/"
            )
        self.assertIn("BigQuery", {option["source_type"] for option in flag_on.json()})

        clickhouse = next(option for option in payload if option["source_type"] == "ClickHouse")
        self.assertEqual(clickhouse["label"], "ClickHouse")
        self.assertIsNotNone(clickhouse["icon_path"])
        self.assertTrue(clickhouse["icon_path"].endswith("clickhouse.png"))

        trino = next(option for option in payload if option["source_type"] == "Trino")
        self.assertEqual(trino["label"], "Trino")
        self.assertEqual(trino["icon_path"], "/static/services/trino.svg")

        for option in payload:
            self.assertTrue(option["label"])
            self.assertIn("icon_path", option)

        labels = [option["label"] for option in payload]
        self.assertEqual(labels, sorted(labels, key=str.lower))

    def test_dont_expose_job_inputs(self):
        self._create_external_data_source()

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")
        payload = response.json()
        results = payload["results"]

        assert len(results) == 1

        result = results[0]
        # sensitive fields like stripe_secret_key should be stripped, but auth_method selection is kept
        assert result.get("job_inputs") == {"auth_method": {"selection": "api_key"}}

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_after_get_preserves_stripe_secret_key(self, _mock_validate):
        source = self._create_external_data_source()

        # GET strips stripe_secret_key from auth_method
        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        get_data = get_response.json()
        assert "stripe_secret_key" not in get_data["job_inputs"]["auth_method"]

        # PATCH with the sanitized data from GET (simulating user saving without changes)
        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": get_data["job_inputs"]},
        )
        assert patch_response.status_code == 200

        # stripe_secret_key must still be in the DB
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["auth_method"]["stripe_secret_key"] == "sk_test_123"

    @parameterized.expand(
        [
            # The settings form resubmits the connection config even when someone only flips an
            # unrelated setting, so an unreachable source must not fail that save.
            ("unchanged_config", {}, 200, False),
            # A submitted credential change still has to be probed before it's stored.
            (
                "changed_credential",
                {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_456"}},
                400,
                True,
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Could not reach your source."),
    )
    def test_patch_external_data_source_probes_connection_only_when_config_changed(
        self, _name, job_input_overrides, expected_status, expect_probe, mock_validate
    ):
        source = self._create_external_data_source()
        get_data = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}").json()

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {**get_data["job_inputs"], **job_input_overrides},
                "auto_sync_new_schemas": True,
            },
        )

        assert response.status_code == expected_status, response.json()
        assert mock_validate.called is expect_probe
        source.refresh_from_db()
        assert source.auto_sync_new_schemas is (expected_status == 200)

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Could not reach your source."),
    )
    def test_patch_external_data_source_probes_connection_when_stored_config_cannot_be_parsed(self, mock_validate):
        # A stored secret that still carries the Fernet marker (e.g. decrypted with a key that's since
        # been rotated out) makes the stored config unparseable. The submitted config is otherwise the
        # same shape the source was created with, so a naive comparison could call this "unchanged" —
        # but with nothing valid to compare against, the probe must still run rather than being skipped.
        source = self._create_external_data_source()
        source.job_inputs = {"auth_method": {"selection": "api_key", "stripe_secret_key": "gAAAAA_undecryptable"}}
        source.save()

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
                "auto_sync_new_schemas": True,
            },
        )

        assert response.status_code == 400, response.json()
        assert mock_validate.called is True
        source.refresh_from_db()
        # The rejected probe means the save didn't go through — the corrupted secret is still stored,
        # not silently replaced by an unvalidated one.
        assert source.job_inputs["auth_method"]["stripe_secret_key"] == "gAAAAA_undecryptable"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.SnowflakeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_after_get_preserves_snowflake_keypair_private_key(self, _mock_validate):
        """Regression: Snowflake's keypair auth uses `auth_type` (not `auth_method`).
        After redaction, a PATCH that doesn't re-supply private_key must not wipe it.
        """
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Snowflake",
            created_by=self.user,
            prefix="snowflake-test",
            job_inputs={
                "account_id": "abc-123",
                "database": "MY_DB",
                "warehouse": "COMPUTE_WH",
                "schema": "PUBLIC",
                "auth_type": {
                    "selection": "keypair",
                    "user": "myuser",
                    "private_key": "-----BEGIN PRIVATE KEY-----\nMIIE...\n-----END PRIVATE KEY-----",
                    "passphrase": "secret-passphrase",
                },
            },
        )

        # GET strips private_key and passphrase from auth_type
        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        get_data = get_response.json()
        assert "private_key" not in get_data["job_inputs"]["auth_type"]
        assert "passphrase" not in get_data["job_inputs"]["auth_type"]
        assert get_data["job_inputs"]["auth_type"]["user"] == "myuser"

        # PATCH with the redacted data (simulating a save without re-pasting credentials)
        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": get_data["job_inputs"]},
        )
        assert patch_response.status_code == 200, patch_response.json()

        # Sensitive fields nested in auth_type must still be in the DB
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["auth_type"]["selection"] == "keypair"
        assert SourceInputsStore.load(source)["auth_type"]["user"] == "myuser"
        assert SourceInputsStore.load(source)["auth_type"]["private_key"].startswith("-----BEGIN PRIVATE KEY-----")
        assert SourceInputsStore.load(source)["auth_type"]["passphrase"] == "secret-passphrase"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_switching_auth_method_drops_old_secret_key(self, _mock_validate):
        source = self._create_external_data_source()

        # Switch from api_key to oauth — old stripe_secret_key should NOT carry over
        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"auth_method": {"selection": "oauth", "stripe_integration_id": "42"}}},
        )
        assert patch_response.status_code == 200

        source.refresh_from_db()
        assert SourceInputsStore.load(source)["auth_method"]["selection"] == "oauth"
        assert SourceInputsStore.load(source)["auth_method"]["stripe_integration_id"] == 42
        # Old secret key must not carry over — config round-trip may include it as None (default)
        assert SourceInputsStore.load(source)["auth_method"].get("stripe_secret_key") is None

    def test_get_github_oauth_preserves_integration_id_strips_token(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Github",
            created_by=self.user,
            prefix="gh",
            job_inputs={
                "auth_method": {"selection": "oauth", "github_integration_id": "99"},
                "repository": "org/repo",
            },
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert response.status_code == 200
        auth_method = response.json()["job_inputs"]["auth_method"]
        assert auth_method == {"selection": "oauth", "github_integration_id": 99}

    def test_get_github_pat_strips_token(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Github",
            created_by=self.user,
            prefix="gh",
            job_inputs={
                "auth_method": {"selection": "pat", "personal_access_token": "ghp_secret"},
                "repository": "org/repo",
            },
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert response.status_code == 200
        auth_method = response.json()["job_inputs"]["auth_method"]
        assert auth_method == {"selection": "pat"}
        assert "personal_access_token" not in auth_method

    def test_get_stripe_oauth_preserves_integration_id(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            prefix="st",
            job_inputs={
                "auth_method": {"selection": "oauth", "stripe_integration_id": "42"},
            },
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert response.status_code == 200
        auth_method = response.json()["job_inputs"]["auth_method"]
        assert auth_method == {"selection": "oauth", "stripe_integration_id": 42}

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GithubSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_after_get_preserves_github_pat(self, _mock_validate):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Github",
            created_by=self.user,
            prefix="gh",
            job_inputs={
                "auth_method": {"selection": "pat", "personal_access_token": "ghp_secret"},
                "repository": "org/repo",
            },
        )

        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        assert "personal_access_token" not in get_response.json()["job_inputs"]["auth_method"]

        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": get_response.json()["job_inputs"]},
        )
        assert patch_response.status_code == 200

        source.refresh_from_db()
        assert SourceInputsStore.load(source)["auth_method"]["personal_access_token"] == "ghp_secret"

    @parameterized.expand(
        [
            # The settings form resubmits what GET returned, with the secrets left out.
            ("form_resubmit", None, "AKIAEXAMPLE", "example-secret", False),
            # An API client still on the old shape rotates the keys at the top level.
            (
                "flat_rotation",
                {"aws_access_key_id": "AKIAROTATED", "aws_secret_access_key": "rotated-secret"},
                "AKIAROTATED",
                "rotated-secret",
                True,
            ),
            # A client edits the top-level copy that GET returned and sends the whole object back.
            (
                "rotation_through_returned_copy",
                {
                    "aws_auth": {"selection": "access_keys", "aws_access_key_id": "AKIAEXAMPLE"},
                    "aws_access_key_id": "AKIAROTATED",
                    "aws_secret_access_key": "rotated-secret",
                    "region": "eu-west-1",
                },
                "AKIAROTATED",
                "rotated-secret",
                True,
            ),
            # An API client rotates one secret in the container and leaves out the selection.
            (
                "nested_partial_rotation",
                {"aws_auth": {"aws_secret_access_key": "rotated-secret"}},
                "AKIAEXAMPLE",
                "rotated-secret",
                True,
            ),
            # The settings form edits the container and echoes the unchanged top-level copy.
            (
                "form_edit_with_echoed_copy",
                {
                    "aws_auth": {
                        "selection": "access_keys",
                        "aws_access_key_id": "AKIAFORM",
                        "aws_secret_access_key": "form-secret",
                    },
                    "aws_access_key_id": "AKIAEXAMPLE",
                    "region": "eu-west-1",
                },
                "AKIAFORM",
                "form-secret",
                True,
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.sources.aws_config.source.AwsConfigSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_of_keys_stored_before_the_auth_select(
        self, _name, submitted, expected_key_id, expected_secret, expect_probe, mock_validate
    ):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="AwsConfig",
            created_by=self.user,
            prefix="aws",
            job_inputs={
                "aws_access_key_id": "AKIAEXAMPLE",
                "aws_secret_access_key": "example-secret",
                "aws_session_token": "example-session",
                "region": "eu-west-1",
            },
        )

        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        assert get_response.json()["job_inputs"] == {
            "aws_auth": {"selection": "access_keys", "aws_access_key_id": "AKIAEXAMPLE"},
            "aws_access_key_id": "AKIAEXAMPLE",
            "region": "eu-west-1",
        }

        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": submitted or get_response.json()["job_inputs"]},
        )
        assert patch_response.status_code == 200

        source.refresh_from_db()
        aws_config = SourceRegistry.get_source(ExternalDataSourceType.AWSCONFIG)
        stored: dict[str, Any] = nest_flat_select_containers(
            SourceInputsStore.load(source), aws_config.get_source_config.fields, aws_config.flat_stored_selects
        )
        # An unchanged resubmit keeps the legacy row, which reads lift into the container.
        assert {key: value for key, value in stored["aws_auth"].items() if value is not None} == {
            "selection": "access_keys",
            "aws_access_key_id": expected_key_id,
            "aws_secret_access_key": expected_secret,
            "aws_session_token": "example-session",
        }
        # Workers deployed before `aws_auth` read the keys at the top level only.
        assert (
            SourceInputsStore.load(source)["aws_access_key_id"],
            SourceInputsStore.load(source)["aws_secret_access_key"],
        ) == (
            expected_key_id,
            expected_secret,
        )
        assert mock_validate.called is expect_probe

    @patch(
        "products.warehouse_sources.sources.aws_config.source.AwsConfigSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_with_access_keys_at_the_top_level(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "AwsConfig",
                "created_via": "api",
                "payload": {
                    "aws_access_key_id": "AKIAEXAMPLE",
                    "aws_secret_access_key": "example-secret",
                    "region": "eu-west-1",
                    "schemas": [{"name": "config_rules", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert SourceInputsStore.load(source)["aws_auth"]["selection"] == "access_keys"
        assert SourceInputsStore.load(source)["aws_auth"]["aws_secret_access_key"] == "example-secret"
        assert SourceInputsStore.load(source)["aws_secret_access_key"] == "example-secret"

    @patch(
        "products.warehouse_sources.sources.aws_config.source.AwsConfigSource.validate_credentials",
        return_value=(True, None),
    )
    def test_switching_flat_keys_to_a_role_drops_the_stored_keys(self, _mock_validate):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="AwsConfig",
            created_by=self.user,
            prefix="aws",
            job_inputs={
                "aws_access_key_id": "AKIAEXAMPLE",
                "aws_secret_access_key": "example-secret",
                "aws_session_token": "example-session",
                "region": "eu-west-1",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "aws_auth": {"selection": "role", "aws_integration_id": 5},
                    "aws_access_key_id": "AKIAEXAMPLE",
                    "region": "eu-west-1",
                }
            },
        )
        assert response.status_code == 200, response.json()

        source.refresh_from_db()
        assert SourceInputsStore.load(source)["aws_auth"]["selection"] == "role"
        stored_keys = {"aws_access_key_id", "aws_secret_access_key", "aws_session_token"}
        assert stored_keys.isdisjoint(source.job_inputs)
        assert not any(SourceInputsStore.load(source)["aws_auth"].get(key) for key in stored_keys)

    def test_update_with_malformed_auth_method_returns_400(self):
        source = self._create_external_data_source()

        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"auth_method": "invalid"}},
        )
        assert patch_response.status_code == 400

    def test_update_with_json_encoded_string_job_inputs_returns_400(self):
        source = self._create_external_data_source()

        patch_response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": json.dumps({"auth_method": {"selection": "api_key"}})},
            format="json",
        )

        assert patch_response.status_code == 400, patch_response.json()
        assert patch_response.json()["attr"] == "job_inputs"
        source.refresh_from_db()
        assert source.job_inputs == {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}}

    def test_get_external_data_source_with_schema(self):
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        payload = response.json()

        self.assertEqual(response.status_code, 200)
        self.assertListEqual(
            list(payload.keys()),
            [
                "id",
                "created_at",
                "created_by",
                "created_via",
                "status",
                "source_type",
                "latest_error",
                "prefix",
                "description",
                "access_method",
                "direct_query_enabled",
                "auto_sync_new_schemas",
                "auto_sync_schema_patterns",
                "engine",
                "last_run_at",
                "schemas",
                "job_inputs",
                "revenue_analytics_config",
                "user_access_level",
                "supports_webhooks",
                "webhook_not_registered",
                "supports_column_selection",
                "supports_adding_tables",
                "table_root",
                "supports_table_discovery",
                "file_name",
                "api_version",
                "api_version_deprecation",
                "connection_warning",
            ],
        )
        self.assertIsNone(payload["engine"])
        self.assertEqual(
            payload["schemas"],
            [
                {
                    "id": str(schema.pk),
                    "incremental": False,
                    "incremental_field": None,
                    "incremental_field_type": None,
                    "incremental_field_lookback_seconds": None,
                    "last_synced_at": schema.last_synced_at,
                    "last_checked_at": None,
                    "name": schema.name,
                    "label": schema.label,
                    "latest_error": schema.latest_error,
                    "should_sync": schema.should_sync,
                    "live_query_enabled": False,
                    "live_query_unavailable_reason": "Live queries are only available on synced sources that have live queries turned on.",
                    "status": schema.status,
                    "pending_self_managed_table": False,
                    "sync_type": schema.sync_type,
                    "table": schema.table,
                    "table_id": None,
                    "sync_frequency": sync_frequency_interval_to_sync_frequency(schema.sync_frequency_interval),
                    "sync_time_of_day": schema.sync_time_of_day,
                    "full_refresh_interval_days": None,
                    "full_refresh_time_of_day": None,
                    "next_full_refresh_at": None,
                    "description": schema.description,
                    "primary_key_columns": None,
                    "cdc_table_mode": "consolidated",
                    "incremental_sync_blocked": None,
                    "webhook_not_registered": False,
                    "webhook_issue": None,
                    "enabled_columns": None,
                    "masked_columns": None,
                    "row_filters": None,
                    "row_filter_columns": None,
                    "resync_history_limit_days": None,
                    "available_columns": [],
                    "revenue_analytics_protected_columns": [],
                    "required_columns": [],
                    "source_column_metadata_available": False,
                    "history_table_name": None,
                    "registered_history_table_name": None,
                    "source": None,
                    "api_version": None,
                    "api_version_deprecation": None,
                    "user_access_level": "manager",
                }
            ],
        )

    @parameterized.expand(
        [
            (
                "failed_disabled_schema_ignored",
                ExternalDataSchema.Status.FAILED,
                ExternalDataSchema.Status.COMPLETED,
                ExternalDataSchema.Status.COMPLETED,
            ),
            (
                "billing_limit_reached_disabled_schema_ignored",
                ExternalDataSchema.Status.BILLING_LIMIT_REACHED,
                ExternalDataSchema.Status.COMPLETED,
                ExternalDataSchema.Status.COMPLETED,
            ),
            (
                "billing_limit_too_low_disabled_schema_ignored",
                ExternalDataSchema.Status.BILLING_LIMIT_TOO_LOW,
                ExternalDataSchema.Status.RUNNING,
                ExternalDataSchema.Status.RUNNING,
            ),
            (
                "failed_enabled_schema_still_propagates",
                ExternalDataSchema.Status.COMPLETED,
                ExternalDataSchema.Status.FAILED,
                ExternalDataSchema.Status.FAILED,
            ),
        ]
    )
    def test_status_excludes_disabled_schemas_from_negative_statuses(
        self,
        _name: str,
        disabled_schema_status: str,
        enabled_schema_status: str,
        expected_source_status: str,
    ):
        source = self._create_external_data_source()
        ExternalDataSchema.objects.create(
            name="DisabledWithError",
            team_id=self.team.pk,
            source_id=source.pk,
            table=None,
            should_sync=False,
            status=disabled_schema_status,
            latest_error="boom",
        )
        ExternalDataSchema.objects.create(
            name="EnabledHealthy",
            team_id=self.team.pk,
            source_id=source.pk,
            table=None,
            should_sync=True,
            status=enabled_schema_status,
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 200
        assert response.json()["status"] == expected_source_status

    def test_delete_external_data_source(self):
        source = self._create_external_data_source()
        other_source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        other_user = User.objects.create_user(email="other@example.com", first_name="Sam", password="test")
        for user, ref in [(self.user, source.pk), (other_user, source.pk), (self.user, other_source.pk)]:
            FileSystemShortcut.objects.create(
                team=self.team, user=user, path="Stripe", type="data_source", ref=str(ref)
            )

        response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204

        assert ExternalDataSource.objects.filter(pk=source.pk, deleted=True).exists()
        assert ExternalDataSchema.objects.filter(pk=schema.pk, deleted=True).exists()
        assert list(
            FileSystemShortcut.objects.filter(team=self.team, type="data_source").values_list("ref", flat=True)
        ) == [str(other_source.pk)]

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.delete_discover_schemas_schedule"
    )
    def test_delete_external_data_source_tears_down_discovery_schedule(self, mock_delete_discover):
        source = self._create_external_data_source()
        self._create_external_data_schema(source.pk)

        response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204
        mock_delete_discover.assert_called_once_with(str(source.pk))

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.bulk_delete_external_data_schedules",
        return_value=[("schema-id", Exception("Schema schedule delete failed"))],
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.delete_external_data_schedule",
        side_effect=Exception("External delete failed"),
    )
    def test_delete_external_data_source_soft_deletes_even_if_external_cleanup_fails(
        self, _mock_delete_schedule, _mock_bulk_delete, mock_capture_exception
    ):
        source = self._create_external_data_source()
        table = DataWarehouseTable.objects.create(
            name="test_table",
            format=DataWarehouseTable.TableFormat.CSVWithNames,
            team=self.team,
            external_data_source=source,
            url_pattern="http://example.com/data/*.csv",
        )
        schema = ExternalDataSchema.objects.create(
            name="Customers", team_id=self.team.pk, source_id=source.pk, table=table
        )

        response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204
        assert ExternalDataSource.objects.filter(pk=source.pk, deleted=True).exists()
        assert ExternalDataSchema.objects.filter(pk=schema.pk, deleted=True).exists()
        assert DataWarehouseTable.raw_objects.filter(pk=table.pk, deleted=True).exists()
        assert mock_capture_exception.call_count == 2  # one for source, one for schema

    # TODO: update this test
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.trigger_external_data_source_workflow"
    )
    def test_reload_external_data_source(self, mock_trigger):
        source = self._create_external_data_source()
        failing, healthy = (
            ExternalDataSchema.objects.create(
                name=name, team=self.team, source=source, should_sync=True, sync_type_config=config
            )
            for name, config in (("Charge", {"failure_streak": {"runs": 8}}), ("Customer", {}))
        )

        response = self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/reload/")

        source.refresh_from_db()
        failing.refresh_from_db()
        healthy.refresh_from_db()

        self.assertEqual(mock_trigger.call_count, 1)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(source.status, "Running")
        assert failing.manual_run_requested is True
        assert healthy.manual_run_requested is False
        assert "failure_streak" not in healthy.sync_type_config
        assert (failing.manual_sync_pending, healthy.manual_sync_pending) == (True, True)

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_creates_new_schemas_and_returns_counts(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="table_a", supports_incremental=False, supports_append=False),
            SourceSchema(name="table_b", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["added"], 2)
        self.assertEqual(data["deleted"], 0)
        self.assertEqual(data["auto_enabled"], 0)
        self.assertEqual(data["total_tables_seen"], 2)
        self.assertEqual(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).count(), 2
        )
        names = list(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).values_list(
                "name", flat=True
            )
        )
        self.assertCountEqual(names, ["table_a", "table_b"])

    @parameterized.expand(
        [
            ("refresh_schemas", None, SOURCE_TYPE_PAUSED_MESSAGE),
            ("database_schema", "Stripe", NEW_SOURCE_TYPE_PAUSED_MESSAGE),
            ("database_schema_with_another_spelling", "stripe", NEW_SOURCE_TYPE_PAUSED_MESSAGE),
        ]
    )
    @patch.object(StripeSource, "get_schemas")
    @patch.object(StripeSource, "validate_credentials")
    def test_a_paused_source_type_is_refused_before_the_source_is_reached(
        self, _name, submitted_type, expected_message, mock_validate_credentials, mock_get_schemas
    ):
        source = self._create_external_data_source()
        if submitted_type is None:
            url = f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
            data: dict[str, Any] = {}
        else:
            url = f"/api/environments/{self.team.pk}/external_data_sources/database_schema/"
            data = {"source_type": submitted_type, "stripe_secret_key": "sk_test_fake"}

        with patch(
            "posthoganalytics.feature_enabled",
            side_effect=lambda flag, *_, person_properties=None, **__: (
                flag == WAREHOUSE_SOURCES_PAUSED_FLAG and (person_properties or {}).get("source_type") == "Stripe"
            ),
        ):
            response = self.client.post(url, data=data, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == expected_message
        mock_validate_credentials.assert_not_called()
        mock_get_schemas.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_system_managed_source_rejects_schema_refresh(self, mock_get_source):
        source = self._create_external_data_source()
        source.connection_metadata = {"system_managed": True}
        source.save(update_fields=["connection_metadata"])
        mock_get_source.reset_mock()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_get_source.assert_not_called()

    def test_system_managed_source_schema_rejects_update(self):
        source = self._create_external_data_source()
        source.connection_metadata = {"system_managed": True}
        source.save(update_fields=["connection_metadata"])
        schema = ExternalDataSchema.objects.create(
            name="sibling_team_events",
            team_id=self.team.pk,
            source=source,
            should_sync=False,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.pk}/",
            data={"should_sync": True},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        schema.refresh_from_db()
        assert schema.should_sync is False

    @patch("products.data_warehouse.backend.facade.api.sync_external_data_job_workflow")
    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_auto_enables_matching_new_schemas(
        self, mock_get_schemas: Mock, mock_schedule: Mock
    ) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(
                name="raw_events",
                supports_incremental=True,
                supports_append=False,
                incremental_fields=[
                    {
                        "label": "updated_at",
                        "type": IncrementalFieldType.DateTime,
                        "field": "updated_at",
                        "field_type": IncrementalFieldType.DateTime,
                    }
                ],
            ),
            SourceSchema(name="audit_log", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()
        source.auto_sync_new_schemas = True
        source.auto_sync_schema_patterns = ["raw_*"]
        source.save()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["added"], 2)
        self.assertEqual(data["auto_enabled"], 1)
        enabled = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="raw_events")
        self.assertTrue(enabled.should_sync)
        self.assertEqual(enabled.sync_type, ExternalDataSchema.SyncType.INCREMENTAL)
        self.assertEqual(enabled.sync_type_config.get("incremental_field"), "updated_at")
        disabled = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="audit_log")
        self.assertFalse(disabled.should_sync)
        mock_schedule.assert_called_once()

    def test_update_source_auto_sync_new_schemas_fields(self):
        source = self._create_external_data_source()

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"auto_sync_new_schemas": True, "auto_sync_schema_patterns": ["raw_*", "billing_?"]},
        )

        self.assertEqual(response.status_code, 200, response.content)
        source.refresh_from_db()
        self.assertTrue(source.auto_sync_new_schemas)
        self.assertEqual(source.auto_sync_schema_patterns, ["raw_*", "billing_?"])

    def test_update_source_rejects_auto_sync_for_direct_query(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            created_by=self.user,
            prefix="direct source",
            job_inputs={
                "host": "172.16.0.0",
                "port": "123",
                "database": "database",
                "user": "user",
                "password": "password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"auto_sync_new_schemas": True},
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("direct query sources", response.json()["detail"])
        source.refresh_from_db()
        self.assertFalse(source.auto_sync_new_schemas)

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_creates_new_schemas_and_deletes_missing_schemas(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="new_table", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()
        ExternalDataSchema.objects.create(name="existing", team_id=self.team.pk, source_id=source.pk, should_sync=False)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["added"], 1)
        self.assertEqual(data["deleted"], 1)
        self.assertEqual(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).count(), 1
        )
        self.assertEqual(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=True).count(), 1
        )
        names = list(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).values_list(
                "name", flat=True
            )
        )
        self.assertCountEqual(names, ["new_table"])

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_adds_only_new_schemas(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="existing", supports_incremental=False, supports_append=False),
            SourceSchema(name="new_table", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()
        ExternalDataSchema.objects.create(name="existing", team_id=self.team.pk, source_id=source.pk, should_sync=False)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["added"], 1)
        self.assertEqual(data["deleted"], 0)
        self.assertEqual(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).count(), 2
        )
        self.assertTrue(
            ExternalDataSchema.objects.filter(
                team_id=self.team.pk, source_id=source.pk, name="new_table", deleted=False
            ).exists()
        )

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_idempotent_no_duplicates(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="only_one", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()

        self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/")
        response2 = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response2.status_code, 200)
        self.assertEqual(response2.json()["added"], 0)
        self.assertEqual(
            ExternalDataSchema.objects.filter(
                team_id=self.team.pk, source_id=source.pk, name="only_one", deleted=False
            ).count(),
            1,
        )

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_restores_deleted_schema_instead_of_creating_duplicate(
        self, mock_get_schemas: Mock
    ) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(
                name="restored_table",
                supports_incremental=False,
                supports_append=False,
            ),
        ]
        source = self._create_external_data_source()
        # Simulate the realistic soft-delete path: the schema was syncing,
        # then got removed from the source which sets should_sync=False before
        # soft-deleting (see sync_old_schemas_with_new_schemas).
        deleted_schema = ExternalDataSchema.objects.create(
            name="restored_table",
            team_id=self.team.pk,
            source_id=source.pk,
            should_sync=False,
            deleted=True,
            sync_type_config={"legacy_key": "keep"},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["added"], 1)
        self.assertEqual(response.json()["deleted"], 0)
        self.assertEqual(
            ExternalDataSchema.objects.filter(
                team_id=self.team.pk, source_id=source.pk, name="restored_table", deleted=False
            ).count(),
            1,
        )
        self.assertEqual(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, name="restored_table").count(),
            1,
        )

        restored_schema = ExternalDataSchema.objects.get(pk=deleted_schema.pk)
        self.assertFalse(restored_schema.deleted)
        # Restored schemas come back disabled — the user must opt in again
        self.assertFalse(restored_schema.should_sync)
        self.assertEqual(restored_schema.sync_type_config.get("legacy_key"), "keep")

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_updates_labels_on_existing_schemas(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="c123", label="general", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="c123", team_id=self.team.pk, source_id=source.pk, should_sync=False
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        schema.refresh_from_db()
        self.assertEqual(schema.label, "general")

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_updates_changed_label(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="c123", label="renamed-channel", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()
        schema = ExternalDataSchema.objects.create(
            name="c123", label="general", team_id=self.team.pk, source_id=source.pk, should_sync=False
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        schema.refresh_from_db()
        self.assertEqual(schema.label, "renamed-channel")

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_sets_label_on_new_schema(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="c456", label="random", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="c456")
        self.assertEqual(schema.label, "random")

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_sets_label_on_restored_deleted_schema(self, mock_get_schemas: Mock) -> None:
        mock_get_schemas.return_value = [
            SourceSchema(name="c789", label="announcements", supports_incremental=False, supports_append=False),
        ]
        source = self._create_external_data_source()
        deleted_schema = ExternalDataSchema.objects.create(
            name="c789", team_id=self.team.pk, source_id=source.pk, should_sync=False, deleted=True
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        deleted_schema.refresh_from_db()
        self.assertFalse(deleted_schema.deleted)
        self.assertEqual(deleted_schema.label, "announcements")

    def test_refresh_schemas_returns_400_when_no_job_inputs(self):
        source = self._create_external_data_source()
        source.job_inputs = None
        source.credentials_integration_id = None
        source.save()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("configuration", response.json().get("message", ""))

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_returns_400_when_get_schemas_raises(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_non_retryable_errors.return_value = {"Connection failed": None}
        mock_source_registry.get_source.return_value.get_schemas.side_effect = Exception("Connection failed")
        source = self._create_external_data_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("Could not fetch schemas from source", response.json().get("message", ""))

    @patch.object(StripeSource, "get_schemas")
    def test_refresh_schemas_returns_zero_total_tables_seen_when_source_returns_nothing(
        self, mock_get_schemas: Mock
    ) -> None:
        mock_get_schemas.return_value = []
        source = self._create_external_data_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["added"], 0)
        self.assertEqual(data["deleted"], 0)
        self.assertEqual(data["total_tables_seen"], 0)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_returns_specific_message_without_capture_for_expected_source_error(
        self, mock_source_registry, mock_capture_exception
    ):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_non_retryable_errors.return_value = {"timeout": None}
        mock_source_registry.get_source.return_value.get_schemas.side_effect = TimeoutError("connection timed out")
        source = self._create_external_data_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json().get("message"),
            "Connection timed out while fetching schemas from the source.",
        )
        mock_capture_exception.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_captures_unexpected_source_error(self, mock_source_registry, mock_capture_exception):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        error = RuntimeError("schema parser exploded")
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_non_retryable_errors.return_value = {}
        mock_source_registry.get_source.return_value.get_schemas.side_effect = error
        source = self._create_external_data_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json().get("message"), "Could not fetch schemas from source.")
        mock_capture_exception.assert_called_once_with(
            error,
            {
                "source_id": str(source.id),
                "source_type": source.source_type,
                "team_id": self.team.pk,
                "refresh_schemas": True,
            },
        )

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.trigger_external_data_source_workflow"
    )
    def test_reload_direct_external_data_source_refreshes_schemas(self, mock_trigger, mock_get_source):
        _mock_source_without_oauth_fields(mock_get_source)
        mock_get_source.return_value.parse_config.return_value = None
        mock_get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="table_a",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False), ("user_id", "integer", False)],
                foreign_keys=[("user_id", "posthog_user", "id")],
            ),
        ]
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )

        response = self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/reload/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_trigger.call_count, 0)
        self.assertEqual(
            ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).count(), 1
        )
        self.assertEqual(
            DataWarehouseTable.objects.filter(
                team_id=self.team.pk,
                external_data_source=source,
                deleted=False,
                name="table_a",
            ).count(),
            0,
        )
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="table_a")
        self.assertFalse(schema.should_sync)
        self.assertIsNone(schema.table)
        self.assertEqual(
            schema.sync_type_config.get("schema_metadata", {}).get("foreign_keys"),
            [{"column": "user_id", "target_table": "posthog_user", "target_column": "id"}],
        )

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_direct_postgres_soft_deletes_live_tables_for_deleted_schemas(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_schemas.return_value = []
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )

        table = DataWarehouseTable.objects.create(
            name="legacy_table",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns=[],
        )
        stale_schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="legacy_table",
            table=table,
            deleted=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(DataWarehouseTable.raw_objects.filter(pk=table.pk, deleted=True).exists())
        self.assertTrue(ExternalDataSchema.objects.filter(pk=stale_schema.pk, deleted=True).exists())

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_direct_postgres_keeps_disabled_schema_table_deleted(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="Accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            )
        ]
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )

        table = DataWarehouseTable.objects.create(
            name="Accounts",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns={"id": {"clickhouse": "Int32", "hogql": "integer", "valid": True}},
        )
        schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="Accounts",
            should_sync=False,
            table=table,
            sync_type_config={"schema_metadata": {"columns": [], "foreign_keys": []}},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        schema.refresh_from_db()
        self.assertFalse(schema.should_sync)
        self.assertTrue(DataWarehouseTable.raw_objects.get(pk=table.pk).deleted)
        self.assertEqual(schema.sync_type_config["schema_metadata"]["columns"][0]["name"], "id")

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_direct_postgres_new_schema_is_opt_in(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="Accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            )
        ]
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="Accounts")
        self.assertFalse(schema.should_sync)
        self.assertIsNone(schema.table)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_direct_postgres_preserves_disabled_schema_when_it_reappears(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )
        schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="Accounts",
            should_sync=False,
            sync_type_config={"schema_metadata": {"columns": [], "foreign_keys": []}},
        )

        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_schemas.return_value = []
        first_response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(first_response.status_code, status.HTTP_200_OK)
        schema.refresh_from_db()
        self.assertTrue(schema.deleted)

        mock_source_registry.get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="Accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            )
        ]
        second_response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(second_response.status_code, status.HTTP_200_OK)
        schema.refresh_from_db()
        self.assertFalse(schema.deleted)
        self.assertFalse(schema.should_sync)
        self.assertIsNone(schema.table)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_direct_postgres_preserves_enabled_schema_when_it_reappears(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432},
        )
        schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="Accounts",
            should_sync=True,
            deleted=True,
            sync_type_config={"schema_metadata": {"columns": [], "foreign_keys": []}},
        )

        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="Accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            )
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        schema.refresh_from_db()
        self.assertFalse(schema.deleted)
        self.assertTrue(schema.should_sync)
        table = schema.table
        assert table is not None
        self.assertEqual(table.name, "Accounts")

    @parameterized.expand(
        [
            (
                "duckdb_direct",
                ExternalDataSource.AccessMethod.DIRECT,
                {
                    "database": "ducklake",
                    "version": "PostgreSQL 15.0 (Duckgres/DuckDB)",
                    "engine": "duckdb",
                    "function_source": "duckdb_functions",
                    "available_functions": ["duckdb_functions", "date_bin"],
                },
            ),
            (
                "pgcrypto_synced_live",
                ExternalDataSource.AccessMethod.WAREHOUSE,
                {
                    "database": "analytics",
                    "version": "PostgreSQL 15.12",
                    "engine": "postgres",
                    "function_source": "pg_proc",
                    "available_functions": ["count", "digest"],
                    "pgcrypto_schema": "crypto",
                },
            ),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_direct_postgres_updates_connection_metadata(
        self, _name, access_method, expected_metadata, mock_source_registry
    ):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            access_method=access_method,
            direct_query_enabled=access_method == ExternalDataSource.AccessMethod.WAREHOUSE,
            job_inputs={"host": "localhost", "port": 5432},
            connection_metadata={"database": "old_db", "available_functions": ["count"]},
        )

        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_connection_metadata.return_value = expected_metadata
        mock_source_registry.get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="Accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            )
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        source.refresh_from_db()
        self.assertEqual(source.connection_metadata, expected_metadata)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_postgres_preserves_numeric_as_decimal(self, mock_get_source):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_connection_metadata.return_value = {
            "database": "app",
            "version": "Duckgres/DuckDB",
            "engine": "duckdb",
            "function_source": "duckdb_functions",
            "available_functions": ["duckdb_functions", "date_bin"],
        }
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("amount", "numeric", False)],
                foreign_keys=[],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Primary database",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [{"name": "accounts", "should_sync": True, "sync_type": None}],
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source__id=response.json()["id"], name="accounts")
        table = schema.table
        assert table is not None
        assert schema.sync_type_config is not None
        assert table.columns is not None
        self.assertEqual(schema.sync_type_config["schema_metadata"]["columns"][0]["data_type"], "numeric")
        self.assertEqual(table.columns["amount"]["clickhouse"], "Decimal")
        self.assertEqual(table.columns["amount"]["hogql"], "numeric")
        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        connection_metadata = source.connection_metadata
        assert connection_metadata is not None
        self.assertEqual(connection_metadata["database"], "app")
        self.assertEqual(connection_metadata["available_functions"], ["duckdb_functions", "date_bin"])

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_bigquery_source_without_table_registration(self, mock_get_source):
        # BigQuery has no materialization engine, so a pure-direct connection is created with
        # schema rows but no DataWarehouseTable. Creation is gated on the bigquery-direct-query flag.
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {"dataset_id": "analytics"}
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="orders",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "INTEGER", False)],
                foreign_keys=[],
            ),
        ]

        request_data = {
            "source_type": "BigQuery",
            "created_via": "web",
            "access_method": "direct",
            "prefix": "Analytics warehouse",
            "payload": {"dataset_id": "analytics"},
        }

        # Flag off (the default): a direct BigQuery connection cannot be created.
        response = self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/", data=request_data)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(), {"message": DIRECT_QUERY_UNSUPPORTED_SOURCE_MESSAGE, "code": "direct_query_unsupported"}
        )

        with patch(
            "posthog.hogql.direct_sql.capability.bigquery_direct_query_enabled",
            return_value=True,
        ):
            response = self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/", data=request_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        self.assertEqual(source.access_method, ExternalDataSource.AccessMethod.DIRECT)
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source=source, name="orders")
        self.assertIsNone(schema.table)

    def test_create_direct_postgres_requires_name(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "   ",
                "payload": {},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {
                "message": "Name is required for direct query sources. Pass a non-empty prefix to name the connection.",
                "code": "direct_query_name_required",
            },
        )

    def test_create_direct_postgres_rejects_the_managed_warehouse_name(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "managed_warehouse",
                "payload": {},
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "message": "This source name is reserved by PostHog. Choose a different prefix.",
            "code": "reserved_name",
        }
        assert not ExternalDataSource.objects.filter(team=self.team, prefix="managed_warehouse").exists()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_postgres_does_not_require_prefix_namespace(self, mock_get_source):
        _configure_source_mock_versioning(mock_get_source)
        ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix=None,
        )

        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Read replica",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [{"name": "accounts", "should_sync": True, "sync_type": None}],
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_postgres_creates_only_selected_tables(self, mock_get_source):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            ),
            SourceSchema(
                name="payments",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Primary database",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [
                        {"name": "accounts", "should_sync": True, "sync_type": None},
                        {"name": "payments", "should_sync": False, "sync_type": None},
                    ],
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        source = ExternalDataSource.objects.get(id=response.json()["id"])

        self.assertEqual(source.prefix, "Primary database")

        accounts_schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="accounts")
        payments_schema = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="payments")

        self.assertTrue(accounts_schema.should_sync)
        self.assertFalse(payments_schema.should_sync)
        self.assertIsNotNone(accounts_schema.table)
        self.assertIsNone(payments_schema.table)

        self.assertEqual(
            DataWarehouseTable.objects.filter(
                team_id=self.team.pk,
                external_data_source=source,
                deleted=False,
                name="accounts",
            ).count(),
            1,
        )

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_postgres_rejects_row_filters(self, mock_get_source):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Primary database",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [
                        {
                            "name": "accounts",
                            "should_sync": True,
                            "sync_type": None,
                            "row_filters": [{"column": "id", "operator": ">", "value": 10}],
                        },
                    ],
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not supported for direct-query sources", str(response.json()))
        self.assertFalse(ExternalDataSource.objects.filter(team_id=self.team.pk).exists())

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_direct_postgres_blank_schema_prefixes_table_names_and_preserves_physical_schema(
        self, mock_get_source
    ):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="public.accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="public",
                source_table_name="accounts",
            ),
            SourceSchema(
                name="analytics.accounts",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="analytics",
                source_table_name="accounts",
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Primary database",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "",
                    "schemas": [
                        {"name": "public.accounts", "should_sync": True, "sync_type": None},
                        {"name": "analytics.accounts", "should_sync": True, "sync_type": None},
                    ],
                },
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        source = ExternalDataSource.objects.get(id=response.json()["id"])

        public_schema = ExternalDataSchema.objects.get(
            team_id=self.team.pk, source_id=source.pk, name="public.accounts"
        )
        analytics_schema = ExternalDataSchema.objects.get(
            team_id=self.team.pk, source_id=source.pk, name="analytics.accounts"
        )
        assert public_schema.table is not None
        assert analytics_schema.table is not None

        self.assertEqual(public_schema.table.name, "public.accounts")
        self.assertEqual(public_schema.table.options["direct_postgres_schema"], "public")
        self.assertEqual(public_schema.table.options["direct_postgres_table"], "accounts")
        self.assertEqual(analytics_schema.table.name, "analytics.accounts")
        self.assertEqual(analytics_schema.table.options["direct_postgres_schema"], "analytics")
        self.assertEqual(analytics_schema.table.options["direct_postgres_table"], "accounts")
        self.assertEqual(public_schema.sync_type_config["schema_metadata"]["source_schema"], "public")
        self.assertEqual(analytics_schema.sync_type_config["schema_metadata"]["source_schema"], "analytics")

    def _post_postgres_cdc_source_with_one_table(
        self,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        schema_extra: dict[str, t.Any] | None = None,
    ):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = ""
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="analytics.events",
                supports_incremental=False,
                supports_append=False,
                supports_cdc=True,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="analytics",
                source_table_name="events",
            )
        ]

        mock_cdc_pg_connection.return_value.__enter__.return_value = object()
        mock_cdc_pg_connection.return_value.__exit__.return_value = None
        mock_get_primary_key_columns.return_value = {"events": ["id"]}

        def setup_cdc_slot(_adapter, source_model, _payload):
            source_model.job_inputs = {
                **(source_model.job_inputs or {}),
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "test_slot",
                "cdc_publication_name": "test_pub",
            }
            source_model.save(update_fields=["job_inputs", "updated_at"])
            return None

        mock_setup_cdc_resources.side_effect = setup_cdc_slot

        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "",
                    "cdc_enabled": True,
                    "schemas": [
                        {"name": "analytics.events", "should_sync": True, "sync_type": "cdc", **(schema_extra or {})},
                    ],
                },
            },
        )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.get_primary_key_columns")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.cdc_pg_connection")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_cdc_with_blank_schema_uses_physical_schema_metadata(
        self,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        mock_add_table,
    ):
        response = self._post_postgres_cdc_source_with_one_table(
            mock_get_source, mock_cdc_pg_connection, mock_get_primary_key_columns, mock_setup_cdc_resources
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, name="analytics.events")
        assert schema.sync_type_config["primary_key_columns"] == ["id"]

        mock_get_primary_key_columns.assert_called_once()
        assert mock_get_primary_key_columns.call_args.args[1] == "analytics"
        assert mock_get_primary_key_columns.call_args.args[2] == ["events"]

        # The adapter reads the publication name from config itself, so the call is just
        # (source, schema, table). The first arg is the source model.
        mock_add_table.assert_called_once()
        assert mock_add_table.call_args.args[1:3] == ("analytics", "events")

    @parameterized.expand(
        [
            ("masked_primary_key", {"masked_columns": ["id"]}),
            ("malformed_mask", {"masked_columns": "id"}),
            ("incremental_table_without_a_cursor", {"sync_type": "incremental", "incremental_field": None}),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.get_primary_key_columns")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.cdc_pg_connection")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_cdc_refused_table_drops_the_replication_slot(
        self,
        _name,
        schema_extra,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        mock_cleanup_resources,
    ):
        mock_get_source.return_value.has_managed_hogql_schema = False
        response = self._post_postgres_cdc_source_with_one_table(
            mock_get_source,
            mock_cdc_pg_connection,
            mock_get_primary_key_columns,
            mock_setup_cdc_resources,
            schema_extra=schema_extra,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        mock_cleanup_resources.assert_called_once()
        assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table",
        side_effect=psycopg.errors.InsufficientPrivilege("must be owner of table events"),
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.get_primary_key_columns")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.cdc_pg_connection")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_cdc_refused_when_a_table_cannot_join_the_publication(
        self,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        _mock_add_table,
        mock_cleanup_resources,
    ):
        response = self._post_postgres_cdc_source_with_one_table(
            mock_get_source, mock_cdc_pg_connection, mock_get_primary_key_columns, mock_setup_cdc_resources
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "PostgreSQL only lets a table's owner publish it" in response.json()["message"]
        mock_cleanup_resources.assert_called_once()
        assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exists()
        assert not ExternalDataSchema.objects.filter(team_id=self.team.pk, name="analytics.events").exists()

    @parameterized.expand(
        [
            ("default_mode_keeps_no_history", None, []),
            ("history_mode_reports_enabled", "both", ["both"]),
        ]
    )
    @patch("posthog.event_usage.posthoganalytics.capture")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.get_primary_key_columns")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.cdc_pg_connection")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_cdc_leaves_unenabled_schemas_without_sync_type(
        self,
        _name,
        events_table_mode,
        expected_history_modes,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        mock_add_table,
        mock_capture,
    ):
        _configure_source_mock_versioning(mock_get_source)
        # A CDC source discovers every table, but the user only enables a few. Tables the user
        # didn't enable haven't had a sync method set up, so they must be created with a blank
        # sync_type (the schemas UI keys off this to prompt setup). Only the enabled table gets
        # the concrete `cdc` method + config + publication add.
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "analytics"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "analytics",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="analytics.events",
                supports_incremental=False,
                supports_append=False,
                supports_cdc=True,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="analytics",
                source_table_name="events",
            ),
            SourceSchema(
                name="analytics.sessions",
                supports_incremental=False,
                supports_append=False,
                supports_cdc=True,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="analytics",
                source_table_name="sessions",
            ),
        ]

        mock_cdc_pg_connection.return_value.__enter__.return_value = object()
        mock_cdc_pg_connection.return_value.__exit__.return_value = None
        mock_get_primary_key_columns.return_value = {"events": ["id"]}

        def setup_cdc_resources(_adapter, source_model, _payload):
            source_model.job_inputs = {
                **(source_model.job_inputs or {}),
                "cdc_enabled": True,
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "test_slot",
                "cdc_publication_name": "test_pub",
            }
            source_model.save(update_fields=["job_inputs", "updated_at"])
            return None

        mock_setup_cdc_resources.side_effect = setup_cdc_resources

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "analytics",
                    "cdc_enabled": True,
                    "schemas": [
                        {
                            "name": "analytics.events",
                            "should_sync": True,
                            "sync_type": "cdc",
                            **({"cdc_table_mode": events_table_mode} if events_table_mode else {}),
                        },
                        {"name": "analytics.sessions", "should_sync": False, "sync_type": "cdc"},
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content

        enabled = ExternalDataSchema.objects.get(team_id=self.team.pk, name="analytics.events")
        assert enabled.sync_type == ExternalDataSchema.SyncType.CDC
        assert enabled.sync_type_config["cdc_mode"] == "snapshot"
        assert enabled.sync_type_config["cdc_table_mode"] == (events_table_mode or "consolidated")
        assert enabled.sync_type_config.get("history_naming") == ("legacy" if expected_history_modes else None)
        history_events = [
            c.kwargs["properties"]
            for c in mock_capture.call_args_list
            if c.kwargs.get("event") == "data warehouse history enabled"
        ]
        assert [(e["schema_id"], e["table_mode"]) for e in history_events] == [
            (str(enabled.id), mode) for mode in expected_history_modes
        ]

        unenabled = ExternalDataSchema.objects.get(team_id=self.team.pk, name="analytics.sessions")
        assert unenabled.sync_type is None
        assert unenabled.should_sync is False
        # No CDC config noise — just the discovered metadata so column selection still works.
        assert "cdc_mode" not in unenabled.sync_type_config
        assert "cdc_table_mode" not in unenabled.sync_type_config

        # Only the enabled table is added to the replication publication. The adapter reads the
        # publication name from config itself, so the call is just (source, schema, table).
        mock_add_table.assert_called_once()
        assert mock_add_table.call_args.args[1:3] == ("analytics", "events")

    @parameterized.expand(
        [
            ("no_primary_key", [("id", "uuid", False)], {}, "primary key", "consolidated", None, None),
            (
                "reserved_column",
                [("id", "uuid", False), ("_ph_cdc_seq", "bigint", True)],
                {"tracking_link": ["id"]},
                "_ph_cdc_seq",
                "consolidated",
                None,
                None,
            ),
            (
                "capture_column_the_load_renames",
                [("id", "uuid", False), ("_PH_DELETED", "boolean", True)],
                {"tracking_link": ["id"]},
                "tracking_link (_ph_deleted)",
                "consolidated",
                None,
                None,
            ),
            (
                "validity_column_with_a_history_table",
                [("id", "uuid", False), ("_ph_valid_to", "timestamp", True)],
                {"tracking_link": ["id"]},
                "_ph_valid_to",
                "cdc_only",
                None,
                None,
            ),
            (
                "validity_column_in_enabled_columns_that_hold_a_non_string",
                [("id", "uuid", False), ("_ph_valid_to", "timestamp", True)],
                {"tracking_link": ["id"]},
                "enabled_columns",
                "cdc_only",
                ["id", "_ph_valid_to", {}],
                None,
            ),
            (
                "history_table_named_like_another_synced_table",
                [("id", "uuid", False)],
                {"tracking_link": ["id"]},
                "same name",
                "both",
                None,
                "tracking_link_history",
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.add_table"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.get_primary_key_columns")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.cdc_pg_connection")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    @patch(_PH_HISTORY_NAMING_FLAG, new=lambda *_: True)
    def test_create_postgres_cdc_rejects_a_table_it_cannot_capture(
        self,
        _name,
        columns,
        primary_keys,
        expected_in_message,
        cdc_table_mode,
        enabled_columns,
        sibling_table,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        mock_add_table,
    ):
        _configure_source_mock_versioning(mock_get_source)
        # CDC (logical replication) cannot identify rows on UPDATE/DELETE without a primary key.
        # Frontend gates on `supports_cdc`, but the backend must enforce too — direct API/MCP
        # callers, or a UI that lost track of `supports_cdc`, would otherwise create a schema
        # that enters streaming mode and breaks downstream.
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="tracking_link",
                supports_incremental=False,
                supports_append=False,
                supports_cdc=False,
                columns=columns,
                foreign_keys=[],
                source_schema="public",
                source_table_name="tracking_link",
            ),
            *(
                [
                    SourceSchema(
                        name=sibling_table,
                        supports_incremental=False,
                        supports_append=False,
                        supports_cdc=False,
                        columns=[("id", "uuid", False)],
                        foreign_keys=[],
                        source_schema="public",
                        source_table_name=sibling_table,
                    )
                ]
                if sibling_table
                else []
            ),
        ]

        mock_cdc_pg_connection.return_value.__enter__.return_value = object()
        mock_cdc_pg_connection.return_value.__exit__.return_value = None
        mock_get_primary_key_columns.return_value = primary_keys

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "cdc_enabled": True,
                    "schemas": [
                        {
                            "name": "tracking_link",
                            "should_sync": True,
                            "sync_type": "cdc",
                            "cdc_table_mode": cdc_table_mode,
                            **({"enabled_columns": enabled_columns} if enabled_columns is not None else {}),
                        },
                        *(
                            [{"name": sibling_table, "should_sync": True, "sync_type": "full_refresh"}]
                            if sibling_table
                            else []
                        ),
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected_in_message in response.json()["message"].lower()
        assert "tracking_link" in response.json()["message"]
        # No source row left behind on validation failure.
        assert ExternalDataSource.objects.filter(team_id=self.team.pk).count() == 0
        # CDC slot setup must not run when validation rejects — otherwise we'd leave a
        # replication slot + publication on the source for a config we're about to refuse.
        mock_setup_cdc_resources.assert_not_called()
        mock_add_table.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.get_primary_key_columns")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.cdc_pg_connection")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_cdc_returns_400_when_pk_detection_connection_fails(
        self,
        mock_get_source,
        mock_cdc_pg_connection,
        mock_get_primary_key_columns,
        mock_setup_cdc_resources,
        mock_capture_exception,
    ):
        _configure_source_mock_versioning(mock_get_source)
        # Credential validation connects with sslmode=prefer (falls back to unencrypted), but the
        # CDC primary-key detection connection requires SSL. A database that doesn't support SSL
        # raises SSLRequiredError here — a user/upstream connection problem, not a bug. It must
        # surface as a clean 400, leave no source row behind, and not be captured as error noise.
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="borrower",
                supports_incremental=True,
                supports_append=True,
                supports_cdc=True,
                columns=[("id", "uuid", False)],
                foreign_keys=[],
                source_schema="public",
                source_table_name="borrower",
            )
        ]

        mock_cdc_pg_connection.return_value.__enter__.side_effect = SSLRequiredError(
            "SSL/TLS connection is required but your database does not support it. "
            "Please enable SSL/TLS on your PostgreSQL server or contact your database administrator."
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "cdc_enabled": True,
                    "schemas": [
                        {"name": "borrower", "should_sync": True, "sync_type": "cdc"},
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "change data capture" in response.json()["message"].lower()
        # No source row left behind on a connection failure.
        assert ExternalDataSource.objects.filter(team_id=self.team.pk).count() == 0
        # CDC slot setup must not run, and the expected connection failure isn't captured as noise.
        mock_get_primary_key_columns.assert_not_called()
        mock_setup_cdc_resources.assert_not_called()
        mock_capture_exception.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_rejects_cdc_schemas_when_source_cdc_disabled(
        self,
        mock_get_source,
        mock_setup_cdc_resources,
    ):
        _configure_source_mock_versioning(mock_get_source)
        # If the user never toggled CDC on at the source-setup step, `payload.cdc_enabled` is
        # False and `_setup_cdc_resources` never runs — so no replication slot/publication exists
        # on the source. Accepting per-schema `sync_type=cdc` in that state would persist
        # broken configs (no slot, empty PKs, snapshot→streaming flip leaving everything
        # Failed). Backend must reject up front.
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="borrower",
                supports_incremental=True,
                supports_append=True,
                supports_cdc=True,
                columns=[("id", "uuid", False)],
                foreign_keys=[],
                source_schema="public",
                source_table_name="borrower",
            )
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "created_via": "web",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    # Note: no cdc_enabled flag here — source-level CDC is off.
                    "schemas": [
                        {"name": "borrower", "should_sync": True, "sync_type": "cdc"},
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "cdc must be enabled" in response.json()["message"].lower()
        assert "borrower" in response.json()["message"]
        assert ExternalDataSource.objects.filter(team_id=self.team.pk).count() == 0
        mock_setup_cdc_resources.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_rejects_incremental_for_a_table_with_no_key_to_merge_on(self, mock_get_source):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="events",
                supports_incremental=True,
                supports_append=True,
                columns=[("amount", "integer", False), ("updated_at", "timestamp", False)],
                foreign_keys=[],
                incremental_fields=[
                    {
                        "label": "updated_at",
                        "type": IncrementalFieldType.Timestamp,
                        "field": "updated_at",
                        "field_type": IncrementalFieldType.Timestamp,
                        "nullable": False,
                    }
                ],
                detected_primary_keys=None,
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [
                        {
                            "name": "events",
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "updated_at",
                            "incremental_field_type": "timestamp",
                        },
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        message = response.json()["message"]
        assert "no primary key" in message.lower()
        # The wizard shows this verbatim, so it has to name the sync method the form offers
        # rather than the API field and enum value behind it.
        assert "full table replication" in message
        assert "primary_key_columns" not in message
        assert "full_refresh" not in message
        assert ExternalDataSource.objects.filter(team_id=self.team.pk).count() == 0

    @parameterized.expand(
        [
            # Frontend sends null when the user leaves the PK selector empty — backend falls
            # back to the source-detected primary key so sync-time detection is not the only
            # line of defense.
            ("fallback_to_detected", "incremental", None, ["id"], ["id"]),
            # User explicitly overrides — caller value wins, detected is ignored.
            ("explicit_wins_over_detected", "incremental", ["custom_pk"], ["id"], ["custom_pk"]),
            # Nothing detected and nothing provided, but the table has an `id` column, which is
            # what resolution falls back to — so the key is omitted here and found at sync time.
            ("both_absent_omits_key", "incremental", None, None, None),
            ("xmin_fallback_to_detected", "xmin", None, ["id"], ["id"]),
            ("xmin_ignores_caller_key", "xmin", ["custom_pk"], ["id"], ["id"]),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_primary_key_fallback(
        self,
        _name: str,
        sync_type: str,
        payload_primary_keys: list[str] | None,
        detected_primary_keys: list[str] | None,
        expected_persisted: list[str] | None,
        mock_get_source,
    ):
        response = self._create_postgres_source_with_primary_key(
            mock_get_source, sync_type, payload_primary_keys, detected_primary_keys
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, name="events")
        if expected_persisted is None:
            assert "primary_key_columns" not in schema.sync_type_config
        else:
            assert schema.sync_type_config["primary_key_columns"] == expected_persisted

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_rejects_non_list_primary_key(self, mock_get_source):
        # A stored string would later split into one key per character.
        response = self._create_postgres_source_with_primary_key(mock_get_source, "incremental", "id", ["id"])

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "must be a list" in response.json()["message"]
        assert ExternalDataSource.objects.filter(team_id=self.team.pk).count() == 0

    def _create_postgres_source_with_primary_key(
        self,
        mock_get_source,
        sync_type: str,
        payload_primary_keys: list[str] | str | None,
        detected_primary_keys: list[str] | None,
    ):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="events",
                supports_incremental=True,
                supports_append=True,
                columns=[("id", "integer", False), ("updated_at", "timestamp", False)],
                foreign_keys=[],
                incremental_fields=[
                    {
                        "label": "updated_at",
                        "type": IncrementalFieldType.Timestamp,
                        "field": "updated_at",
                        "field_type": IncrementalFieldType.Timestamp,
                        "nullable": False,
                    }
                ],
                detected_primary_keys=detected_primary_keys,
            ),
        ]

        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [
                        {
                            "name": "events",
                            "should_sync": True,
                            "sync_type": sync_type,
                            "incremental_field": "updated_at",
                            "incremental_field_type": "timestamp",
                            "primary_key_columns": payload_primary_keys,
                        },
                    ],
                },
            },
        )

    @parameterized.expand(
        [
            ("mask_is_saved", ["email"], status.HTTP_201_CREATED, ["email"]),
            ("empty_list_masks_nothing", [], status.HTTP_201_CREATED, None),
            ("mask_on_the_detected_primary_key", ["id"], status.HTTP_400_BAD_REQUEST, "can't be masked"),
            ("mask_on_an_unknown_column", ["nope"], status.HTTP_400_BAD_REQUEST, "Unknown columns"),
            ("mask_that_is_not_a_list", "email", status.HTTP_400_BAD_REQUEST, "must be a list"),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_validates_and_persists_masked_columns(
        self,
        _name: str,
        masked_columns: list[str] | str,
        expected_status: int,
        expected: list[str] | str | None,
        mock_get_source,
    ):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        source_mock.has_managed_hogql_schema = False
        parsed_config = Mock()
        parsed_config.schema = "public"
        payload = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        parsed_config.to_dict.return_value = payload
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="events",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False), ("email", "text", True)],
                foreign_keys=[],
                detected_primary_keys=["id"],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "payload": {
                    **payload,
                    "schemas": [
                        {"name": "events", "should_sync": True, "sync_type": None, "masked_columns": masked_columns}
                    ],
                },
            },
        )

        assert response.status_code == expected_status, response.content
        schemas = ExternalDataSchema.objects.filter(team_id=self.team.pk, name="events")
        if expected_status == status.HTTP_201_CREATED:
            assert schemas.get().masked_columns == expected
        else:
            assert isinstance(expected, str) and expected in response.json()["message"]
            assert not schemas.exists()

    @parameterized.expand(
        [
            (
                "exclude_required_charge_column",
                "Charge",
                {"enabled_columns": ["id"]},
                status.HTTP_400_BAD_REQUEST,
                "amount_captured",
            ),
            (
                "mask_required_charge_column",
                "Charge",
                {"masked_columns": ["amount_captured"]},
                status.HTTP_400_BAD_REQUEST,
                "required by Revenue analytics",
            ),
            (
                "exclude_optional_customer_pii",
                "Customer",
                {"enabled_columns": ["id", "created"]},
                status.HTTP_201_CREATED,
                None,
            ),
            ("mask_optional_customer_pii", "Customer", {"masked_columns": ["email"]}, status.HTTP_201_CREATED, None),
        ]
    )
    def test_create_stripe_enforces_revenue_analytics_column_locks(
        self,
        _name: str,
        schema_name: str,
        schema_overrides: dict[str, Any],
        expected_status: int,
        expected_error: str | None,
    ) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source import StripeSource

        payload = {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}}
        discovered_schemas = [
            SourceSchema(
                name="Charge",
                supports_incremental=True,
                supports_append=True,
                columns=[
                    ("id", "text", False),
                    ("created", "bigint", False),
                    ("customer", "text", True),
                    ("invoice", "text", True),
                    ("currency", "text", True),
                    ("amount_captured", "bigint", True),
                    ("status", "text", True),
                ],
                foreign_keys=[],
                detected_primary_keys=["id"],
            ),
            SourceSchema(
                name="Customer",
                supports_incremental=True,
                supports_append=True,
                columns=[
                    ("id", "text", False),
                    ("created", "bigint", False),
                    ("email", "text", True),
                ],
                foreign_keys=[],
                detected_primary_keys=["id"],
            ),
        ]

        with (
            patch.object(StripeSource, "validate_credentials", return_value=(True, None)),
            patch.object(StripeSource, "get_schemas", return_value=discovered_schemas),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "Stripe",
                    "payload": {
                        **payload,
                        "schemas": [
                            {
                                "name": schema_name,
                                "should_sync": False,
                                "sync_type": None,
                                **schema_overrides,
                            }
                        ],
                    },
                },
            )

        assert response.status_code == expected_status, response.content
        schemas = ExternalDataSchema.objects.filter(team_id=self.team.pk, name=schema_name)
        if expected_status == status.HTTP_201_CREATED:
            assert schemas.exists()
        else:
            assert expected_error is not None and expected_error in response.json()["message"]
            assert not schemas.exists()
            assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exclude(deleted=True).exists()

    @parameterized.expand(
        [
            # Field omitted -> None: sync everything (default).
            ("omitted_means_sync_all", "omitted", None),
            # Explicit null -> None: also sync everything.
            ("null_means_sync_all", None, None),
            # Subset list passes through verbatim.
            ("subset_passes_through", ["email", "name"], ["email", "name"]),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_persists_enabled_columns_payload(
        self,
        _name: str,
        payload_value: list[str] | None | str,
        expected_persisted: list[str] | None,
        mock_get_source,
    ):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="events",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False), ("email", "text", True), ("name", "text", True)],
                foreign_keys=[],
            ),
        ]

        schema_payload: dict[str, t.Any] = {"name": "events", "should_sync": True, "sync_type": None}
        if payload_value != "omitted":
            schema_payload["enabled_columns"] = payload_value

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [schema_payload],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        schema = ExternalDataSchema.objects.get(team_id=self.team.pk, name="events")
        assert schema.enabled_columns == expected_persisted

    @parameterized.expand(
        [
            ("bare_string", "id"),
            ("empty_list", []),
            ("non_string_entry", ["id", 123]),
            ("empty_string_entry", [""]),
            ("dict_value", {"id": True}),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_create_postgres_rejects_malformed_enabled_columns_payload(
        self,
        _name: str,
        payload_value: t.Any,
        mock_get_source,
    ):
        _configure_source_mock_versioning(mock_get_source)
        source_mock = mock_get_source.return_value
        source_mock.validate_config.return_value = (True, [])
        parsed_config = Mock()
        parsed_config.schema = "public"
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": 5432,
            "database": "app",
            "user": "user",
            "password": "pass",
            "schema": "public",
        }
        source_mock.parse_config.return_value = parsed_config
        source_mock.validate_credentials.return_value = (True, None)
        source_mock.get_schemas.return_value = [
            SourceSchema(
                name="events",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False), ("email", "text", True)],
                foreign_keys=[],
            ),
        ]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Postgres",
                "payload": {
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                    "schemas": [
                        {
                            "name": "events",
                            "should_sync": True,
                            "sync_type": None,
                            "enabled_columns": payload_value,
                        }
                    ],
                },
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "enabled_columns" in response.json()["message"]
        assert ExternalDataSource.objects.filter(team_id=self.team.pk).count() == 0

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry")
    def test_refresh_schemas_renames_legacy_direct_query_rows(self, mock_source_registry):
        self.enterContext(patch(EXECUTOR_SOURCE_REGISTRY, mock_source_registry))
        _mock_source_without_oauth_fields(mock_source_registry.get_source)
        # Direct-query mode opts in to eager renaming: the live `DataWarehouseTable` is rebuilt
        # from `schema_metadata` on every `refresh_schemas`, so renaming the row never orphans
        # data. This is the long-standing behavior we MUST preserve for direct sources.
        mock_source_registry.get_source.return_value.parse_config.return_value = None
        mock_source_registry.get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="public.auth_group",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="public",
                source_table_name="auth_group",
            ),
        ]
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="direct",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            job_inputs={"host": "localhost", "port": 5432, "schema": "public"},
        )
        legacy_table = DataWarehouseTable.objects.create(
            name="auth_group",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns={"id": {"hogql": "IntegerDatabaseField", "clickhouse": "Int64"}},
        )
        legacy_schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="auth_group",
            should_sync=True,
            table=legacy_table,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
        )
        assert response.status_code == status.HTTP_200_OK

        legacy_schema.refresh_from_db()
        # Direct mode renames the row to the qualified discovered name.
        assert legacy_schema.name == "public.auth_group"
        assert legacy_schema.table_id == legacy_table.id

    def test_create_direct_unsupported_source_type_is_rejected(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "access_method": "direct",
                "prefix": "Read replica",
                "payload": {},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {"message": DIRECT_QUERY_UNSUPPORTED_SOURCE_MESSAGE, "code": "direct_query_unsupported"},
        )

    def test_source_prefix_rejects_direct_unsupported_source_type(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/source_prefix/",
            data={
                "source_type": "Stripe",
                "access_method": "direct",
                "prefix": "Read replica",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.json(),
            {"message": DIRECT_QUERY_UNSUPPORTED_SOURCE_MESSAGE, "code": "direct_query_unsupported"},
        )

    def test_source_prefix_accepts_direct_mysql(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/source_prefix/",
            data={
                "source_type": "MySQL",
                "access_method": "direct",
                "prefix": "Read replica",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_postgres_direct_allows_blank_schema(self, mock_get_source):
        source = PostgresSource()
        mock_get_source.return_value = source

        with (
            patch.object(source, "validate_credentials_for_access_method", return_value=(True, None)) as validate,
            patch.object(
                source,
                "get_schemas",
                return_value=[
                    SourceSchema(
                        name="public.accounts",
                        supports_incremental=False,
                        supports_append=False,
                        columns=[("id", "integer", False)],
                        foreign_keys=[],
                    )
                ],
            ),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "access_method": "direct",
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[0]["table"], "public.accounts")
        validate.assert_called_once()
        self.assertEqual(validate.call_args.args[2], "direct")

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_returns_rule_order_and_recommendations_add_the_model_pick(self, mock_get_source):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        source = PostgresSource()
        mock_get_source.return_value = source
        discovered = open_orders_schema("public.orders")

        with (
            patch.object(source, "validate_credentials_for_access_method", return_value=(True, None)),
            patch.object(source, "get_schemas", return_value=[discovered]),
            fake_decision_model() as model_calls,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                },
            )
            listed = response.json()[0]
            recommended = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/incremental_field_recommendations/",
                data={"tables": [{"table": listed["table"], "incremental_fields": listed["incremental_fields"]}]},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(listed["incremental_field"], "created_at")
        self.assertEqual(recommended.status_code, status.HTTP_200_OK, recommended.json())
        self.assertEqual(
            [(t["table"], t["incremental_fields"][0]["field"]) for t in recommended.json()["tables"]],
            [("public.orders", "fecha_actualizacion")],
        )
        self.assertEqual(len(model_calls), 1)

    @parameterized.expand(
        [
            ("unusable_answer", True, "c9", {}),
            ("forged_pick_without_consent", False, "c1", {"picked_by_model": True}),
        ]
    )
    def test_incremental_field_recommendations_return_only_model_picks(self, name, ai_approved, choice, forged):
        self.organization.is_ai_data_processing_approved = ai_approved
        self.organization.save()
        # A table name per case keeps the per-team answer cache from answering for another case.
        table = f"public.{name}"
        candidates = open_orders_schema(table).incremental_fields
        sent = [{**candidates[0], **forged}, *candidates[1:]]

        with fake_decision_model(choice=choice):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/incremental_field_recommendations/",
                data={"tables": [{"table": table, "incremental_fields": sent}]},
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(response.json()["tables"], [])

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_postgres_requires_ssl_while_setting_the_source_up(self, mock_get_source):
        source = PostgresSource()
        mock_get_source.return_value = source

        with patch.object(source, "validate_credentials_for_access_method", return_value=(True, None)) as validate:
            self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                },
            )

        # A source created now syncs over SSL, so the setup probe has to hold the connection to the
        # same requirement — otherwise a server without SSL support only fails after setup reports
        # success.
        self.assertIs(validate.call_args.kwargs["require_ssl"], True)

    @parameterized.expand(
        [
            # (test name, source_type, supports_xmin, expected_xmin_available)
            ("postgres_capable", "Postgres", True, True),
            ("postgres_not_capable", "Postgres", False, False),
            ("non_postgres", "MySQL", True, None),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_xmin_available_gating(
        self, _name, source_type, supports_xmin, expected_xmin_available, mock_get_source
    ):
        # xmin is Postgres-only: the discovery response reports `xmin_available=None` for any other
        # source, regardless of the (erroneous) per-schema `supports_xmin` flag.
        from products.warehouse_sources.backend.temporal.data_imports.sources.mysql.source import MySQLSource

        source = PostgresSource() if source_type == "Postgres" else MySQLSource()
        mock_get_source.return_value = source

        fake_schema = SourceSchema(
            name="public.accounts",
            supports_incremental=False,
            supports_append=False,
            supports_xmin=supports_xmin,
            columns=[("id", "integer", False)],
            foreign_keys=[],
        )

        with (
            patch.object(source, "validate_credentials_for_access_method", return_value=(True, None)),
            patch.object(source, "get_schemas", return_value=[fake_schema]),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": source_type,
                    "host": "localhost",
                    "port": 5432,
                    "database": "app",
                    "user": "user",
                    "password": "pass",
                    "schema": "public",
                },
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.json()[0]["xmin_available"], expected_xmin_available)

    def test_database_schema(self):
        postgres_connection = psycopg.connect(
            host=settings.PG_HOST,
            port=settings.PG_PORT,
            dbname=settings.PG_DATABASE,
            user=settings.PG_USER,
            password=settings.PG_PASSWORD,
        )

        with postgres_connection.cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS posthog_test (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(50)
                );
                """
            )

            postgres_connection.commit()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
            data={
                "source_type": "Postgres",
                "host": settings.PG_HOST,
                "port": int(settings.PG_PORT),
                "database": settings.PG_DATABASE,
                "user": settings.PG_USER,
                "password": settings.PG_PASSWORD,
                "schema": "public",
            },
        )
        results = response.json()

        self.assertEqual(response.status_code, 200)

        table_names = [table["table"] for table in results]
        self.assertTrue("posthog_test" in table_names)

        with postgres_connection.cursor() as cursor:
            cursor.execute(
                """
                DROP TABLE posthog_test;
                """
            )
            postgres_connection.commit()

        postgres_connection.close()

    def test_database_schema_unknown_source_type(self):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
            data={"source_type": "GoogleAdz"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == "Unknown source_type 'GoogleAdz'"

    def test_database_schema_stripe_credentials(self):
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials"
            ) as validate_credentials_mock,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.check_stripe_endpoint_permissions"
            ) as check_perms_mock,
        ):
            validate_credentials_mock.return_value = True
            check_perms_mock.return_value = {}

            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Stripe",
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "blah"},
                    "stripe_account_id": "blah",
                },
            )

            assert response.status_code == 200
            # Each schema in the response should expose the new permission_error field —
            # mock returns {} so every entry defaults to None (available).
            for entry in response.json():
                assert entry["permission_error"] is None

    def test_database_schema_stripe_credentials_sad_path(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials"
        ) as validate_credentials_mock:
            validate_credentials_mock.side_effect = Exception("Invalid API key")

            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Stripe",
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "invalid_key"},
                },
            )

            assert response.status_code == 400
            assert "Invalid API key" in response.json()["message"]

    def test_database_schema_stripe_permissions_error(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials"
        ) as validate_credentials_mock:
            from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.stripe import (
                StripePermissionError,
            )

            missing_permissions = {"Account": "Error message for Account", "Invoice": "Error message for Invoice"}
            validate_credentials_mock.side_effect = StripePermissionError(missing_permissions)

            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Stripe",
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "invalid_key"},
                },
            )

            assert response.status_code == 400
            assert "Stripe credentials lack permissions for Account, Invoice" in response.json()["message"]

    @parameterized.expand(
        [
            ("expected_source_error", False),
            ("unexpected_source_error", True),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_captures_only_unexpected_source_errors(
        self, _name, expect_capture, mock_get_source, mock_capture_exception
    ):
        from products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.bigquery import (
            BIGQUERY_DATASET_NOT_FOUND_ERROR,
            BigQueryDatasetNotFoundError,
        )
        from products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source import BigQuerySource

        error: Exception = (
            RuntimeError("schema discovery exploded")
            if expect_capture
            else BigQueryDatasetNotFoundError(BIGQUERY_DATASET_NOT_FOUND_ERROR)
        )
        source = BigQuerySource()
        mock_get_source.return_value = source

        with (
            patch.object(source, "validate_config", return_value=(True, [])),
            patch.object(source, "parse_config", return_value=None),
            patch.object(source, "validate_credentials", return_value=(True, None)),
            patch.object(source, "get_schemas", side_effect=error),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={"source_type": "BigQuery"},
            )

        assert response.status_code == 400
        if expect_capture:
            # Unexpected errors return the safe generic fallback, never the raw exception string.
            assert response.json()["message"] == "Could not fetch schemas from source."
            mock_capture_exception.assert_called_once_with(error, {"source_type": "BigQuery", "team_id": self.team.pk})
        else:
            # Expected per-source errors surface the classifier's friendly copy.
            assert response.json()["message"] == str(error)
            mock_capture_exception.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_rejects_source_without_schema_discovery(self, mock_get_source, mock_capture_exception):
        # A source that omits get_schemas makes the base raise NotImplementedError. The endpoint
        # must return a clean 400 without capturing it as a server error, mirroring `setup`.
        source = BigQuerySource()
        mock_get_source.return_value = source

        with (
            patch.object(source, "validate_config", return_value=(True, [])),
            patch.object(source, "parse_config", return_value=None),
            patch.object(source, "validate_credentials", return_value=(True, None)),
            patch.object(source, "get_schemas", side_effect=NotImplementedError),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={"source_type": "BigQuery"},
            )

        assert response.status_code == 400
        assert response.json()["message"] == (
            "The BigQuery source isn't available to connect yet. "
            "Choose a different source, or contact support if you were expecting it."
        )
        mock_capture_exception.assert_not_called()

    def test_database_schema_stripe_surfaces_per_endpoint_permission_errors(self):
        """Schema-selection step calls get_endpoint_permissions and merges the per-endpoint
        result into each schema row so the UI can disable tables the credentials can't reach."""
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials"
            ) as validate_credentials_mock,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.check_stripe_endpoint_permissions"
            ) as check_perms_mock,
        ):
            validate_credentials_mock.return_value = True
            # Mark Charge as denied; everything else implicitly returns None via .get()
            check_perms_mock.return_value = {"Charge": "Missing rak_charge_read"}

            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Stripe",
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "blah"},
                    "stripe_account_id": "blah",
                },
            )

            assert response.status_code == 200
            by_table = {entry["table"]: entry for entry in response.json()}
            assert by_table["Charge"]["permission_error"] == "Missing rak_charge_read"
            assert by_table["Customer"]["permission_error"] is None

    def test_database_schema_non_postgres_source(self):
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.validate_stripe_credentials"
        ) as validate_credentials_mock:
            validate_credentials_mock.return_value = True
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Stripe",
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                    "stripe_account_id": "blah",
                },
            )
            results = response.json()

            self.assertEqual(response.status_code, 200)

            table_names = [table["table"] for table in results]
            for table in STRIPE_ENDPOINTS:
                assert table in table_names

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_database_schema_does_not_request_row_counts(self, mock_get_source):
        parsed_config = Mock()
        mock_source = mock_get_source.return_value
        mock_source.validate_config.return_value = (True, [])
        mock_source.parse_config.return_value = parsed_config
        mock_source.validate_credentials.return_value = (True, None)
        mock_source.get_schemas.return_value = [
            SourceSchema(name="table_1", supports_incremental=False, supports_append=False, row_count=42)
        ]
        mock_source.get_endpoint_permissions.return_value = {}
        mock_source.detects_primary_keys = False

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
            data={
                "source_type": "Stripe",
                "api_key": "test",
            },
        )

        self.assertEqual(response.status_code, 200)
        mock_source.get_schemas.assert_called_once_with(
            parsed_config, self.team.pk, names=None, force_refresh=False, api_version=None
        )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_schemas",
        return_value={
            "table_1": PostgresDiscoveredSchema(
                source_catalog=None,
                source_schema="public",
                source_table_name="table_1",
                columns=[("id", "integer", True)],
            )
        },
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_foreign_keys",
        return_value={},
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_primary_key_columns",
        return_value={},
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.pg_connection")
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_row_count")
    def test_internal_postgres(
        self,
        patch_get_postgres_row_count,
        patch_pg_connection,
        _patch_get_primary_key_columns,
        _patch_get_postgres_foreign_keys,
        patch_get_sql_schemas_for_source_type,
    ):
        patch_pg_connection.return_value.__enter__.return_value = object()
        patch_pg_connection.return_value.__exit__.return_value = None

        # This test checks handling of project ID 2 in Cloud US and project ID 1 in Cloud EU,
        # so let's make sure there are no projects with these IDs in the test DB
        Project.objects.filter(id__in=[1, 2]).delete()
        Team.objects.filter(id__in=[1, 2]).delete()

        expected = [
            {
                "table": "table_1",
                "label": None,
                "should_sync": False,
                "should_sync_default": True,
                "description": None,
                "rows": None,
                "incremental_fields": [
                    {
                        "label": "id",
                        "type": "integer",
                        "field": "id",
                        "field_type": "integer",
                        "nullable": True,
                        # Index lookup raises against the mocked pg_connection (object())
                        # and falls back to the no-warning default (is_indexed=True).
                        "is_indexed": True,
                        "recommended": True,
                        "notes": [
                            "Only marks new rows. Edits to existing rows don't sync.",
                            "Can be empty. Rows where it's empty never sync.",
                        ],
                    }
                ],
                "incremental_available": True,
                "append_available": True,
                "cdc_available": False,
                "xmin_available": False,
                "incremental_field": "id",
                "sync_type": None,
                "supports_webhooks": False,
                "webhook_only": False,
                "prefers_full_refresh": False,
                "declares_primary_keys": False,
                "available_columns": [
                    {"field": "id", "label": "id", "type": "integer", "nullable": True, "sensitivity": None},
                ],
                "detected_primary_keys": ["id"],
                "primary_key_detection_supported": True,
                "permission_error": None,
                "rls_warning": None,
            }
        ]

        with override_settings(CLOUD_DEPLOYMENT="US"):
            team_2 = Team.objects.create(id=2, organization=self.team.organization)
            response = self.client.post(
                f"/api/environments/{team_2.id}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "host": "172.16.0.0",
                    "port": int(settings.PG_PORT),
                    "database": settings.PG_DATABASE,
                    "user": settings.PG_USER,
                    "password": settings.PG_PASSWORD,
                    "schema": "public",
                },
            )
            assert response.status_code == 200
            assert response.json() == expected

            new_team = Team.objects.create(id=984961485, name="new_team", organization=self.team.organization)

            response = self.client.post(
                f"/api/environments/{new_team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "host": "172.16.0.0",
                    "port": int(settings.PG_PORT),
                    "database": settings.PG_DATABASE,
                    "user": settings.PG_USER,
                    "password": settings.PG_PASSWORD,
                    "schema": "public",
                },
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json(),
                {
                    "message": "This host points to an internal or private IP address, which PostHog can't reach. "
                    "Use a host that's reachable from the public internet. "
                    "If your database isn't publicly reachable, connect through an SSH tunnel."
                },
            )

        with override_settings(CLOUD_DEPLOYMENT="EU"):
            team_1 = Team.objects.create(id=1, organization=self.team.organization)
            response = self.client.post(
                f"/api/environments/{team_1.id}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "host": "172.16.0.0",
                    "rows": 42,
                    "port": int(settings.PG_PORT),
                    "database": settings.PG_DATABASE,
                    "user": settings.PG_USER,
                    "password": settings.PG_PASSWORD,
                    "schema": "public",
                },
            )

            assert response.status_code == 200
            assert response.json() == expected

            new_team = Team.objects.create(id=984961486, name="new_team", organization=self.team.organization)

            response = self.client.post(
                f"/api/environments/{new_team.pk}/external_data_sources/database_schema/",
                data={
                    "source_type": "Postgres",
                    "host": "172.16.0.0",
                    "port": int(settings.PG_PORT),
                    "database": settings.PG_DATABASE,
                    "user": settings.PG_USER,
                    "password": settings.PG_PASSWORD,
                    "schema": "public",
                },
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json(),
                {
                    "message": "This host points to an internal or private IP address, which PostHog can't reach. "
                    "Use a host that's reachable from the public internet. "
                    "If your database isn't publicly reachable, connect through an SSH tunnel."
                },
            )

        patch_get_postgres_row_count.assert_not_called()

    @parameterized.expand(
        [
            ("192.168.1.1",),
            ("169.254.169.254",),
            ("localhost",),
            ("127.0.0.1",),
            ("0.0.0.0",),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.get_postgres_schemas",
        return_value={
            "table_1": PostgresDiscoveredSchema(
                source_catalog=None,
                source_schema="public",
                source_table_name="table_1",
                columns=[("id", "integer", True)],
            )
        },
    )
    def test_blocks_internal_host(self, host, _patch_schemas):
        database_schema_url = f"/api/environments/{self.team.pk}/external_data_sources/database_schema/"
        database_schema_data = {
            "source_type": "Postgres",
            "host": host,
            "port": int(settings.PG_PORT),
            "database": settings.PG_DATABASE,
            "user": settings.PG_USER,
            "password": settings.PG_PASSWORD,
            "schema": "public",
        }
        create_url = f"/api/environments/{self.team.pk}/external_data_sources/"
        create_data = {
            "source_type": "Postgres",
            "created_via": "web",
            "payload": {
                "host": host,
                "port": 5432,
                "database": "mydb",
                "user": "user",
                "password": "pass",
                "schema": "public",
            },
            "schemas": [],
        }
        with override_settings(CLOUD_DEPLOYMENT="US"), _test_team_not_allowlisted_for_internal_hosts():
            for url, data in [(database_schema_url, database_schema_data), (create_url, create_data)]:
                response = self.client.post(url, data=data)
                self.assertEqual(response.status_code, 400, f"Expected 400 for {host} on {url}")
                self.assertEqual(
                    response.json()["message"],
                    "This host points to an internal or private IP address, which PostHog can't reach. "
                    "Use a host that's reachable from the public internet. "
                    "If your database isn't publicly reachable, connect through an SSH tunnel.",
                )
                if url == create_url:
                    self.assertEqual(response.json()["code"], "credential_validation_failed")

            self.assertFalse(
                ExternalDataSource.objects.filter(team=self.team, source_type="Postgres").exists(),
            )

    def test_list_last_run_at_is_newest_completed_job(self):
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        never_completed = self._create_external_data_source()
        for created_at, job_status in [
            ("2024-07-01T12:00:00.000Z", ExternalDataJob.Status.COMPLETED),
            ("2024-07-01T18:00:00.000Z", ExternalDataJob.Status.COMPLETED),
            ("2024-07-02T06:00:00.000Z", ExternalDataJob.Status.FAILED),
        ]:
            with time_machine.travel(created_at, tick=False):
                ExternalDataJob.objects.create(team=self.team, pipeline=source, schema=schema, status=job_status)
        with time_machine.travel("2024-07-02T06:00:00.000Z", tick=False):
            ExternalDataJob.objects.create(
                team=self.team, pipeline=never_completed, status=ExternalDataJob.Status.RUNNING
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/")

        assert response.status_code == status.HTTP_200_OK
        last_run_at = {row["id"]: row["last_run_at"] for row in response.json()["results"]}
        assert last_run_at == {str(source.pk): "2024-07-01T18:00:00+00:00", str(never_completed.pk): None}
        job_row_select = f'SELECT "{ExternalDataJob._meta.db_table}"."id"'
        assert not any(job_row_select in query["sql"] for query in queries.captured_queries)

    def test_source_jobs(self):
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=100,
            workflow_run_id="test_run_id",
            pipeline_version=ExternalDataJob.PipelineVersion.V1,
        )

        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.Database.create_for"
        ) as database:
            response = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs",
            )

        data = response.json()

        assert response.status_code == status.HTTP_200_OK
        database.assert_not_called()
        assert len(data) == 1
        assert data[0]["id"] == str(job.pk)
        assert data[0]["status"] == "Completed"
        assert data[0]["rows_synced"] == 100
        assert data[0]["schema"]["id"] == str(schema.pk)
        assert data[0]["workflow_run_id"] is not None
        assert data[0]["billable"] is True

    def test_source_jobs_includes_non_billable(self):
        # Non-billable jobs (system-initiated runs the customer isn't charged for) must show up
        # in the sync history, flagged so the UI can tag them.
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        job = ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=100,
            workflow_run_id="test_run_id",
            pipeline_version=ExternalDataJob.PipelineVersion.V2,
            billable=False,
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs",
        )

        data = response.json()

        assert response.status_code == status.HTTP_200_OK
        assert len(data) == 1
        assert data[0]["id"] == str(job.pk)
        assert data[0]["billable"] is False

    def test_source_jobs_pagination(self):
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        with time_machine.travel("2024-07-01T12:00:00.000Z", tick=False):
            job1 = ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=ExternalDataJob.Status.COMPLETED,
                rows_synced=100,
                workflow_run_id="test_run_id",
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

            response = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs",
            )

            data = response.json()

            assert response.status_code, status.HTTP_200_OK
            assert len(data) == 1
            assert data[0]["id"] == str(job1.pk)

        # Query newer jobs
        with time_machine.travel("2024-07-01T18:00:00.000Z", tick=False):
            job2 = ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=ExternalDataJob.Status.COMPLETED,
                rows_synced=100,
                workflow_run_id="test_run_id",
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

            response = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs?after=2024-07-01T12:00:00.000Z",
            )

            data = response.json()

            assert response.status_code, status.HTTP_200_OK
            assert len(data) == 1
            assert data[0]["id"] == str(job2.pk)

        # Query older jobs
        with time_machine.travel("2024-07-01T09:00:00.000Z", tick=False):
            job3 = ExternalDataJob.objects.create(
                team=self.team,
                pipeline=source,
                schema=schema,
                status=ExternalDataJob.Status.COMPLETED,
                rows_synced=100,
                workflow_run_id="test_run_id",
                pipeline_version=ExternalDataJob.PipelineVersion.V1,
            )

            response = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs?before=2024-07-01T12:00:00.000Z",
            )

            data = response.json()

            assert response.status_code, status.HTTP_200_OK
            assert len(data) == 1
            assert data[0]["id"] == str(job3.pk)

    @parameterized.expand(
        [
            ("single_schema", "?schemas=Customers", 1),
            ("multiple_schemas", "?schemas=Customers&schemas=Invoices", 2),
            ("no_filter", "", 2),
        ]
    )
    def test_source_jobs_schema_filter(self, _name, query_string, expected_count):
        source = self._create_external_data_source()
        schema1 = ExternalDataSchema.objects.create(
            name="Customers", team_id=self.team.pk, source_id=source.pk, table=None
        )
        schema2 = ExternalDataSchema.objects.create(
            name="Invoices", team_id=self.team.pk, source_id=source.pk, table=None
        )
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema1,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=100,
            pipeline_version=ExternalDataJob.PipelineVersion.V1,
        )
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema2,
            status=ExternalDataJob.Status.COMPLETED,
            rows_synced=200,
            pipeline_version=ExternalDataJob.PipelineVersion.V1,
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs{query_string}",
        )
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == expected_count

    @parameterized.expand(
        [
            ("malformed_after", "?after=yesterday"),
            ("malformed_before", "?before=not-a-date"),
            ("malformed_both", "?after=yesterday&before=not-a-date"),
            ("limit_zero", "?limit=0"),
            ("limit_above_max", "?limit=101"),
            ("limit_negative", "?limit=-5"),
            ("limit_not_a_number", "?limit=ten"),
        ]
    )
    def test_source_jobs_rejects_malformed_timestamp(self, _name, query_string):
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            pipeline_version=ExternalDataJob.PipelineVersion.V1,
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs{query_string}",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @parameterized.expand(
        [
            ("default", "", 50),
            ("limit_one", "?limit=1", 1),
            ("limit_below_total", "?limit=3", 3),
            ("limit_max", "?limit=100", 55),
            ("empty_limit", "?limit=", 50),
        ]
    )
    def test_source_jobs_limit(self, _name: str, query_string: str, expected_count: int) -> None:
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        ExternalDataJob.objects.bulk_create(
            [
                ExternalDataJob(
                    team=self.team,
                    pipeline=source,
                    schema=schema,
                    status=ExternalDataJob.Status.COMPLETED,
                    pipeline_version=ExternalDataJob.PipelineVersion.V1,
                )
                for _ in range(55)
            ]
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs{query_string}",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert len(response.json()) == expected_count

    @parameterized.expand(
        [
            ("valid_after", "?after=2024-07-01T12:00:00.000Z", status.HTTP_200_OK),
            ("valid_before", "?before=2024-07-01T12:00:00.000Z", status.HTTP_200_OK),
            ("empty_values", "?after=&before=", status.HTTP_200_OK),
        ]
    )
    def test_source_jobs_accepts_valid_timestamps(self, _name, query_string, expected_status):
        source = self._create_external_data_source()
        schema = self._create_external_data_schema(source.pk)
        ExternalDataJob.objects.create(
            team=self.team,
            pipeline=source,
            schema=schema,
            status=ExternalDataJob.Status.COMPLETED,
            pipeline_version=ExternalDataJob.PipelineVersion.V1,
        )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/jobs{query_string}",
        )
        assert response.status_code == expected_status

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_trimming_payload(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "created_via": "web",
                "payload": {
                    "auth_method": {"selection": "api_key", "stripe_secret_key": "  sk_test_123   "},
                    "stripe_account_id": "  blah   ",
                    "schemas": [
                        {"name": "BalanceTransaction", "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )
        payload = response.json()

        assert response.status_code == 201

        source = ExternalDataSource.objects.get(id=payload["id"])
        assert SourceInputsStore.load(source) is not None

        assert SourceInputsStore.load(source)["auth_method"]["stripe_secret_key"] == "  sk_test_123   "
        assert SourceInputsStore.load(source)["stripe_account_id"] == "blah"

    def test_update_then_get_external_data_source_with_ssh_tunnel(self):
        """Test that updating a source with SSH tunnel info properly normalizes the structure and
        manipulates the flattened structure.
        """
        # First create a source without SSH tunnel
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test",
            job_inputs={
                "source_type": "Postgres",
                "host": "172.16.0.0",
                "port": "123",
                "database": "database",
                "user": "user",
                "password": "password",
                "schema": "public",
            },
        )

        # Update with SSH tunnel config
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
            return_value=(True, None),
        ) as mock_validate_credentials:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{str(source.pk)}/",
                data={
                    "job_inputs": {
                        # Adding an SSH tunnel requires re-supplying the database password.
                        "password": "password",
                        "ssh_tunnel": {
                            "enabled": True,
                            "host": "ssh.example.com",
                            "port": 22,
                            "auth_type": {
                                "selection": "password",
                                "username": "testuser",
                                "password": "testpass",
                                "passphrase": "testphrase",
                                "private_key": "testkey",
                            },
                        },
                    },
                },
            )
        mock_validate_credentials.assert_called_once()

        assert response.status_code == 200

        # Verify the SSH tunnel config was normalized correctly
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["ssh_tunnel"]["enabled"] == "True"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["host"] == "ssh.example.com"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["port"] == "22"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["type"] == "password"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["username"] == "testuser"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "testpass"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["passphrase"] == "testphrase"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["private_key"] == "testkey"

        # Test the to_representation from flattened to nested structure
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 200
        data = response.json()

        assert "job_inputs" in data
        assert "ssh_tunnel" in data["job_inputs"]
        ssh_tunnel = data["job_inputs"]["ssh_tunnel"]

        assert ssh_tunnel["enabled"] == "True"
        assert ssh_tunnel["host"] == "ssh.example.com"
        assert ssh_tunnel["port"] == "22"
        assert "auth" in ssh_tunnel
        assert ssh_tunnel["auth"]["selection"] == "password"
        assert ssh_tunnel["auth"]["username"] == "testuser"
        # Sensitive fields should not be included in response (to prevent them being echoed back)
        assert "password" not in ssh_tunnel["auth"]
        assert "passphrase" not in ssh_tunnel["auth"]
        assert "private_key" not in ssh_tunnel["auth"]

    def test_update_after_get_preserves_ssh_tunnel_credentials(self):
        """
        Regression test for P0 bug: updating a source after viewing it should preserve credentials.

        The bug flow was:
        1. User creates source with SSH tunnel credentials
        2. User GETs source - API returns ssh_tunnel.auth with password=null (masked for security)
        3. User updates any field - frontend sends back the response including password=null
        4. Backend merges null over stored password - credentials lost
        5. Validation fails: "Required field 'auth' is missing"

        Fix: Don't include sensitive fields (password, passphrase, private_key) in API response at all.
        """
        # Create a source with SSH tunnel and credentials
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_creds",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                        "passphrase": None,
                        "private_key": None,
                    },
                },
            },
        )

        # Step 1: GET the source (simulating user opening the config page)
        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        get_data = get_response.json()

        # Step 2: PATCH with the exact data from GET (simulating user saving without changes)
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
            return_value=(True, None),
        ) as mock_validate_credentials:
            patch_response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": get_data["job_inputs"]},
            )

        # Should succeed, not fail with "Required field 'auth' is missing"
        assert patch_response.status_code == 200, (
            f"Expected 200, got {patch_response.status_code}: {patch_response.json()}"
        )

        # Verify credentials are still intact
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["password"] == "db_password"  # Main DB password preserved
        assert (
            SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "ssh_secret_password"
        )  # SSH password preserved
        # Saving without changes leaves the connection untouched, so it isn't probed
        mock_validate_credentials.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_with_null_password_preserves_existing(self, mock_validate_credentials):
        """Regression test: sending password=null should not overwrite stored password."""
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_null_pw",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        # Send update with password explicitly set to null (simulating frontend behavior)
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "database": "other_db",
                    "password": None,  # Frontend sends null
                },
            },
        )

        assert response.status_code == 200

        # Verify password was preserved, not overwritten with null
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["database"] == "other_db"  # Database was updated
        assert SourceInputsStore.load(source)["password"] == "original_password"  # Password preserved
        mock_validate_credentials.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_with_empty_string_password_preserves_existing(self, mock_validate_credentials):
        """Regression test: sending password="" (empty string) should not overwrite stored password.

        This reproduces the bug where the frontend form sends an empty string for password
        when the user doesn't enter a new value, causing the stored password to be lost.
        """
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_empty_pw",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        # Send update with password as empty string (simulating frontend form behavior)
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "database": "other_db",
                    "password": "",  # Frontend sends empty string when user doesn't enter new password
                },
            },
        )

        assert response.status_code == 200

        # Verify password was preserved, not overwritten with empty string
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["database"] == "other_db"  # Database was updated
        assert SourceInputsStore.load(source)["password"] == "original_password"  # Password preserved
        mock_validate_credentials.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_with_new_password_updates_password(self, mock_validate_credentials):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_new_pw",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        # Send update with a new password value
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "password": "new_password",
                },
            },
        )

        assert response.status_code == 200

        # Verify password was actually updated
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["password"] == "new_password"
        mock_validate_credentials.assert_called_once()

    @parameterized.expand(
        [
            (
                "postgres_host",
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource",
                "Postgres",
                {
                    "host": "db.example.com",
                    "port": "5432",
                    "database": "mydb",
                    "user": "dbuser",
                    "password": "original_password",
                    "schema": "public",
                },
                {"host": "new-host.example.com"},
            ),
            (
                "postgres_port",
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource",
                "Postgres",
                {
                    "host": "db.example.com",
                    "port": "5432",
                    "database": "mydb",
                    "user": "dbuser",
                    "password": "original_password",
                    "schema": "public",
                },
                {"port": 6543},
            ),
            (
                "woocommerce_store_url",
                "products.warehouse_sources.sources.woocommerce.source.WooCommerceSource",
                "WooCommerce",
                {
                    "store_url": "https://shop.example.com",
                    "consumer_key": "ck_stored",
                    "consumer_secret": "cs_stored",
                },
                {"store_url": "https://attacker.example.net"},
            ),
            (
                "pganalyze_api_url",
                "products.warehouse_sources.sources.pganalyze.source.PgAnalyzeSource",
                "PgAnalyze",
                {
                    "api_key": "stored_api_key",
                    "organization_slug": "acme",
                    "api_url": "https://app.pganalyze.com/graphql",
                },
                {"api_url": "https://attacker.example.net/graphql"},
            ),
            (
                "zendesk_subdomain",
                "products.warehouse_sources.sources.zendesk.source.ZendeskSource",
                "Zendesk",
                {"subdomain": "acme", "api_key": "stored_api_key", "email_address": "admin@example.com"},
                {"subdomain": "other-tenant"},
            ),
            (
                "zendesk_sunshine_subdomain",
                "products.warehouse_sources.sources.zendesk_sunshine.source.ZendeskSunshineSource",
                "ZendeskSunshine",
                {"subdomain": "acme", "api_key": "stored_api_key", "email_address": "admin@example.com"},
                {"subdomain": "other-tenant"},
            ),
            (
                "gorgias_domain",
                "products.warehouse_sources.sources.gorgias.source.GorgiasSource",
                "Gorgias",
                {"gorgias_domain": "acme", "email": "admin@example.com", "api_key": "stored_api_key"},
                {"gorgias_domain": "other-tenant"},
            ),
        ]
    )
    def test_update_with_connection_target_change_without_credentials_is_rejected(
        self,
        _name: str,
        source_class_path: str,
        source_type: str,
        stored_job_inputs: dict[str, Any],
        incoming_job_inputs: dict[str, Any],
    ) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type=source_type,
            created_by=self.user,
            prefix="test_target_only",
            job_inputs={"source_type": source_type, **stored_job_inputs},
        )

        with patch(f"{source_class_path}.validate_credentials", return_value=(True, None)) as mock_validate:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": incoming_job_inputs},
            )

        assert response.status_code == 400, response.json()
        assert "re-entering your credentials" in str(response.json())
        source.refresh_from_db()
        for key in incoming_job_inputs:
            assert SourceInputsStore.load(source)[key] == stored_job_inputs[key]
        mock_validate.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_with_host_change_and_credentials_succeeds(self, mock_validate_credentials):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_host_with_creds",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "host": "new-host.example.com",
                    "password": "new_password",
                },
            },
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["host"] == "new-host.example.com"
        assert SourceInputsStore.load(source)["password"] == "new_password"
        mock_validate_credentials.assert_called_once()

    @parameterized.expand(
        [
            ("internal_host_team_saves_with_warning", True, _CONNECT_TIMEOUT_VALIDATION_ERROR, 200),
            ("other_team_is_rejected", False, _CONNECT_TIMEOUT_VALIDATION_ERROR, 400),
            ("internal_host_team_with_rejected_credentials_is_rejected", True, "Invalid password.", 400),
        ]
    )
    def test_update_with_failed_connection_probe(self, _name, allowlisted, probe_error, expected_status):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_failed_probe",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
                return_value=(False, probe_error),
            ),
            patch(
                "products.warehouse_sources.backend.presentation.views.external_data_source.source_setup.is_team_allowlisted_for_internal_hosts",
                return_value=allowlisted,
            ),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": {"host": "new-host.example.com", "password": "new_password"}},
            )

        assert response.status_code == expected_status, response.json()
        source.refresh_from_db()
        if expected_status == 200:
            assert SourceInputsStore.load(source)["host"] == "new-host.example.com"
            assert probe_error in response.json()["connection_warning"]
        else:
            assert SourceInputsStore.load(source)["host"] == "db.example.com"

    def _connection_gate_source(self, job_inputs: dict[str, Any]) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type=ExternalDataSourceType.TRINO,
            created_by=self.user,
            prefix="test_connection_gate",
            job_inputs=job_inputs,
        )

    @parameterized.expand(
        [
            (
                "named_target_without_secret",
                {"tenant": "acme", "api_key": "stored_key"},
                {"tenant": "attacker"},
                400,
            ),
            (
                "named_target_with_secret",
                {"tenant": "acme", "api_key": "stored_key"},
                {"tenant": "newco", "api_key": "new_key"},
                200,
            ),
            (
                "generic_target_without_secret",
                {"tenant": "acme", "api_key": "stored_key", "instance_url": "https://acme.example.com"},
                {"instance_url": "https://attacker.example.com"},
                400,
            ),
            (
                "secret_in_select_container_not_reentered",
                {
                    "tenant": "acme",
                    "api_key": "stored_key",
                    "authentication": {"selection": "basic", "username": "user", "password": "stored_password"},
                },
                {"tenant": "attacker", "api_key": "new_key"},
                400,
            ),
            (
                "secret_in_select_container_reentered",
                {
                    "tenant": "acme",
                    "api_key": "stored_key",
                    "authentication": {"selection": "basic", "username": "user", "password": "stored_password"},
                },
                {
                    "tenant": "newco",
                    "api_key": "new_key",
                    "authentication": {"selection": "basic", "username": "user", "password": "new_password"},
                },
                200,
            ),
            (
                "secret_in_switch_group_not_reentered",
                {
                    "tenant": "acme",
                    "api_key": "stored_key",
                    "app_credentials": {"enabled": "True", "app_id": "app", "app_secret": "stored_secret"},
                },
                {"tenant": "attacker", "api_key": "new_key"},
                400,
            ),
            (
                "secret_in_switch_group_reentered",
                {
                    "tenant": "acme",
                    "api_key": "stored_key",
                    "app_credentials": {"enabled": "True", "app_id": "app", "app_secret": "stored_secret"},
                },
                {
                    "tenant": "newco",
                    "api_key": "new_key",
                    "app_credentials": {"enabled": "True", "app_id": "app", "app_secret": "new_secret"},
                },
                200,
            ),
        ]
    )
    def test_update_connection_target_change_requires_every_stored_secret(
        self,
        _name: str,
        stored_job_inputs: dict[str, Any],
        incoming_job_inputs: dict[str, Any],
        expected_status: int,
    ) -> None:
        # A preserved secret that the edit does not re-enter follows the new target, so the gate
        # must find every stored secret: at the top level, in a select container, or in a switch group.
        # The encrypted job_inputs field stores booleans as strings, so the fixtures use "True".
        with (
            patch.object(SourceRegistry, "get_source", return_value=_ConnectionGateSource()),
            patch.object(_ConnectionGateSource, "validate_credentials", return_value=(True, None)) as mock_validate,
        ):
            source = self._connection_gate_source(stored_job_inputs)
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": incoming_job_inputs},
            )

        assert response.status_code == expected_status, response.json()
        assert ("re-entering your credentials" in str(response.json())) == (expected_status == 400)
        source.refresh_from_db()
        if expected_status == 400:
            assert SourceInputsStore.load(source) == stored_job_inputs
        else:
            for key, value in incoming_job_inputs.items():
                if isinstance(value, dict):
                    assert {
                        nested_key: SourceInputsStore.load(source)[key][nested_key] for nested_key in value
                    } == value
                else:
                    assert SourceInputsStore.load(source)[key] == value
        # The credential probe runs only after the re-entry gate passes.
        assert mock_validate.called == (expected_status == 200)

    @parameterized.expand([("with_password", {"password": "new_password"}, 200), ("without_password", {}, 400)])
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_host_change_with_stored_connection_string(
        self, _name, extra_creds, expected_status, mock_validate_credentials
    ):
        # A stored `connection_string` (never re-suppliable via the edit form) must not block a host
        # change, while `password` stays gated: re-entering it succeeds, omitting it is still rejected.
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_host_conn_string",
            job_inputs={
                "source_type": "Postgres",
                "connection_string": "postgresql://dbuser:original_password@db.example.com:5432/mydb",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"host": "new-host.example.com", **extra_creds}},
        )

        assert response.status_code == expected_status, response.json()
        assert ("re-entering your credentials" in str(response.json())) == (expected_status == 400)
        source.refresh_from_db()
        # Preserved by the merge regardless of outcome — connection-string-based sources rely on this.
        assert (
            SourceInputsStore.load(source)["connection_string"]
            == "postgresql://dbuser:original_password@db.example.com:5432/mydb"
        )
        if expected_status == 200:
            assert SourceInputsStore.load(source)["host"] == "new-host.example.com"
            assert SourceInputsStore.load(source)["password"] == "new_password"
            mock_validate_credentials.assert_called_once()
        else:
            assert SourceInputsStore.load(source)["host"] == "db.example.com"
            assert SourceInputsStore.load(source)["password"] == "original_password"
            mock_validate_credentials.assert_not_called()

    @parameterized.expand(
        [
            ("blank_for_a_target_field_never_stored", {"tenant": "12345", "account_id": ""}, None),
            ("stored_value_arriving_as_a_number", {"tenant": 12345}, None),
            ("same_target_value", {"tenant": "12345"}, False),
            ("full_resubmit_of_stored_values", {"tenant": "12345", "api_key": "stored_key"}, False),
        ]
    )
    def test_update_without_a_real_connection_target_change_is_allowed(
        self, _name: str, incoming_job_inputs: dict[str, Any], expect_probe: bool | None
    ) -> None:
        # The edit form resubmits every declared field, so a field the stored source never had
        # arrives blank, and an encrypted-JSON scalar can come back as a number. Neither points the
        # stored secret anywhere new, so neither may gate the edit behind a credential re-entry —
        # that would leave the source uneditable, including its sync settings. An unchanged
        # connection must also not be probed again, also when `serialize_config` adds keys.
        with (
            patch.object(SourceRegistry, "get_source", return_value=_ConnectionGateSource()),
            patch.object(_ConnectionGateSource, "validate_credentials", return_value=(True, None)) as mock_validate,
        ):
            source = self._connection_gate_source({"tenant": "12345", "api_key": "stored_key"})
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": incoming_job_inputs, "auto_sync_new_schemas": True},
            )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["api_key"] == "stored_key"
        assert source.auto_sync_new_schemas is True
        if expect_probe is not None:
            assert mock_validate.called is expect_probe

    def _custom_source(self, base_url: str, resource_paths: list[str] | None = None) -> ExternalDataSource:
        paths = resource_paths if resource_paths is not None else ["/users"]
        manifest = {
            "client": {"base_url": base_url, "auth": {"type": "api_key", "name": "key", "location": "query"}},
            "resources": [{"name": f"resource_{i}", "endpoint": {"path": p}} for i, p in enumerate(paths)],
        }
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Custom",
            created_by=self.user,
            prefix="custom_src",
            job_inputs={"manifest_json": json.dumps(manifest), "auth_api_key": "sk_existing"},
        )

    @parameterized.expand([("without_credentials", {}, 400), ("with_credentials", {"auth_api_key": "sk_new"}, 200)])
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_manifest_host_change(
        self, _name, extra_creds, expected_status, mock_validate_credentials
    ):
        # The custom source's host lives inside the manifest. Retargeting it to a new host requires
        # re-supplying the secret; without it the preserved credential would reach a server the editor
        # chose, so the change is rejected and nothing is persisted.
        source = self._custom_source("https://api.example.com")
        new_manifest = {
            "client": {
                "base_url": "https://attacker.example.net",
                "auth": {"type": "api_key", "name": "key", "location": "query"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest), **extra_creds}},
        )

        assert response.status_code == expected_status, response.json()
        assert ("re-entering your credentials" in str(response.json())) == (expected_status == 400)
        source.refresh_from_db()
        persisted_host = "attacker.example.net" if expected_status == 200 else "api.example.com"
        assert persisted_host in source.job_inputs["manifest_json"]
        # The credential probe only runs once the re-entry gate has passed.
        assert mock_validate_credentials.called == (expected_status == 200)

    def _custom_oauth2_source(self, token_url: str) -> ExternalDataSource:
        manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "oauth2", "client_id": "cid", "token_url": token_url},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Custom",
            created_by=self.user,
            prefix="custom_oauth2",
            job_inputs={"manifest_json": json.dumps(manifest), "auth_oauth2_client_secret": "cs_existing"},
        )

    @parameterized.expand(
        [("without_credentials", {}, 400), ("with_credentials", {"auth_oauth2_client_secret": "cs_new"}, 200)]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_oauth2_token_url_change_requires_reentry(
        self, _name, extra_creds, expected_status, mock_validate_credentials
    ):
        # The OAuth2 token endpoint receives the stored client_secret. Repointing token_url to a new
        # host without re-supplying the secret would exfiltrate it to a server the editor chose — so it
        # is gated exactly like a base_url change. This is the net-new credential-redirect coverage that
        # the Smokescreen egress proxy structurally cannot provide.
        source = self._custom_oauth2_source("https://auth.example.com/oauth2/token")
        new_manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "oauth2", "client_id": "cid", "token_url": "https://attacker.example.net/token"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest), **extra_creds}},
        )

        assert response.status_code == expected_status, response.json()
        assert ("re-entering your credentials" in str(response.json())) == (expected_status == 400)
        # The credential probe only runs once the re-entry gate has passed.
        assert mock_validate_credentials.called == (expected_status == 200)

    def _custom_oauth2_integration_source(self) -> ExternalDataSource:
        manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "oauth2", "client_id": "cid", "token_url": "https://auth.example.com/token"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Custom",
            created_by=self.user,
            prefix="custom_oauth2_int",
            job_inputs={
                "manifest_json": json.dumps(manifest),
                "auth_oauth2_integration_id": "11111111-1111-1111-1111-111111111111",
            },
        )

    @parameterized.expand(
        [
            ("no_reentry", {}, 400),
            ("partial_reentry", {"auth_oauth2_client_secret": "cs_new"}, 400),
            (
                "full_reentry",
                {"auth_oauth2_client_secret": "cs_new", "auth_oauth2_refresh_token": "rt_new"},
                200,
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_oauth2_row_backed_source_host_change_requires_full_reentry(
        self, _name, extra_inputs, expected_status, mock_validate_credentials
    ):
        # A row-backed OAuth2 source keeps no secret in job_inputs — the token lives in the bound
        # CustomOAuth2Integration row and is injected at sync time. A manifest host change would still
        # redirect the row's injected token, so the gate fires unless the editor re-enters every secret
        # the row holds (which validation then rotates into the row) — a partial re-entry still
        # preserves a secret the editor may not know.
        source = self._custom_oauth2_integration_source()
        CustomOAuth2Integration.objects.for_team(self.team.pk).create(
            team=self.team,
            external_data_source=source,
            config={"client_id": "cid", "token_url": "https://auth.example.com/token"},
            sensitive_config={"client_secret": "cs", "refresh_token": "rt"},
        )
        new_manifest = {
            "client": {
                "base_url": "https://attacker.example.net",
                "auth": {"type": "oauth2", "client_id": "cid", "token_url": "https://auth.example.com/token"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest), **extra_inputs}},
        )

        assert response.status_code == expected_status, response.json()
        assert ("re-entering your credentials" in str(response.json())) == (expected_status == 400)
        assert mock_validate_credentials.called == (expected_status == 200)

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_oauth2_source_cannot_clear_pointer_to_move_host_while_bound(self, mock_validate_credentials):
        # Bypass guard: clearing auth_oauth2_integration_id does not unbind the CustomOAuth2Integration row,
        # so an editor must not be able to clear the pointer, move the manifest host, then re-add the pointer
        # to redirect the still-bound token. A row bound to the source makes the host-change gate fire even
        # when job_inputs currently omits the pointer.
        source = self._custom_oauth2_integration_source()
        CustomOAuth2Integration.objects.for_team(self.team.pk).create(
            team=self.team,
            external_data_source=source,
            config={"client_id": "cid", "token_url": "https://auth.example.com/token"},
            sensitive_config={"client_secret": "s"},
        )
        new_manifest = {
            "client": {
                "base_url": "https://attacker.example.net",
                "auth": {"type": "oauth2", "client_id": "cid", "token_url": "https://auth.example.com/token"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest), "auth_oauth2_integration_id": ""}},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "re-entering your credentials" in str(response.json())
        mock_validate_credentials.assert_not_called()

    def _valid_oauth2_manifest(self) -> dict:
        return {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {
                    "type": "oauth2",
                    "client_id": "cid",
                    "token_url": "https://auth.example.com/token",
                    "grant_type": "refresh_token",
                },
            },
            "resources": [
                {"name": "users", "primary_key": "id", "endpoint": {"path": "/users", "data_selector": "data"}}
            ],
        }

    def _mock_oauth2_network(self, mock_token_session, mock_probe_session) -> None:
        token_response = MagicMock()
        token_response.status_code = 200
        token_response.raw.read.return_value = json.dumps(
            {"access_token": "minted-AT", "expires_in": 3600, "refresh_token": "rotated-RT"}
        ).encode()
        mock_token_session.return_value.post.return_value = token_response
        mock_probe_session.return_value.request.return_value = MagicMock(status_code=200, text="{}")

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.trigger_external_data_source_workflow"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.make_tracked_session")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth.make_tracked_session"
    )
    def test_create_custom_oauth2_source_adopts_secrets_into_bound_row(
        self, mock_token_session, mock_probe_session, _mock_trigger
    ):
        # The whole flow through the real create endpoint: secrets typed on the source config screen
        # end up in a CustomOAuth2Integration row bound to the new source, and the persisted
        # job_inputs carry only the server-written pointer — never the raw secrets. A client-supplied
        # pointer is dropped, so it cannot pre-seed the adoption.
        self._mock_oauth2_network(mock_token_session, mock_probe_session)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Custom",
                "prefix": "customoauth_",
                "payload": {
                    "manifest_json": json.dumps(self._valid_oauth2_manifest()),
                    "auth_oauth2_client_secret": "cs",
                    "auth_oauth2_refresh_token": "orig-RT",
                    "auth_oauth2_integration_id": "22222222-2222-2222-2222-222222222222",
                    "schemas": [{"name": "users", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        row = CustomOAuth2Integration.objects.for_team(self.team.pk).get()
        assert source.job_inputs["auth_oauth2_integration_id"] == str(row.pk)
        assert not source.job_inputs.get("auth_oauth2_client_secret")
        assert not source.job_inputs.get("auth_oauth2_refresh_token")
        assert row.external_data_source_id == source.pk
        assert row.created_by_id == self.user.pk
        assert row.sensitive_config["client_secret"] == "cs"
        assert row.sensitive_config["refresh_token"] == "rotated-RT"

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.trigger_external_data_source_workflow"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.make_tracked_session")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth.make_tracked_session"
    )
    def test_setup_custom_oauth2_source_stores_pointer_not_secrets(
        self, mock_token_session, mock_probe_session, _mock_trigger
    ):
        # `setup` validates first and then re-parses the raw payload with the credential gate skipped —
        # the adoption rewrite must be propagated onto that payload, or the created source would keep
        # the raw secrets in job_inputs and orphan the row.
        self._mock_oauth2_network(mock_token_session, mock_probe_session)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={
                "source_type": "Custom",
                "prefix": "customoauthsetup_",
                "payload": {
                    "manifest_json": json.dumps(self._valid_oauth2_manifest()),
                    "auth_oauth2_client_secret": "cs",
                    "auth_oauth2_refresh_token": "orig-RT",
                },
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        row = CustomOAuth2Integration.objects.for_team(self.team.pk).get()
        assert source.job_inputs["auth_oauth2_integration_id"] == str(row.pk)
        assert not source.job_inputs.get("auth_oauth2_client_secret")
        assert not source.job_inputs.get("auth_oauth2_refresh_token")
        assert row.external_data_source_id == source.pk

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.make_tracked_session")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth.make_tracked_session"
    )
    def test_update_reenters_oauth2_secrets_into_bound_row(self, mock_token_session, mock_probe_session):
        # Reconnect happens on the source config screen: re-entered secrets must land in the bound row
        # (not in job_inputs) via the update path's re-serialization.
        self._mock_oauth2_network(mock_token_session, mock_probe_session)
        manifest = self._valid_oauth2_manifest()
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Custom",
            created_by=self.user,
            prefix="customoauthreconnect_",
            job_inputs={"manifest_json": json.dumps(manifest)},
        )
        row = CustomOAuth2Integration.objects.for_team(self.team.pk).create(
            team=self.team,
            created_by=self.user,
            external_data_source=source,
            config={"client_id": "cid", "token_url": "https://auth.example.com/token", "grant_type": "refresh_token"},
            sensitive_config={"client_secret": "old-cs", "refresh_token": "old-rt"},
        )
        source.job_inputs["auth_oauth2_integration_id"] = str(row.pk)
        source.save(update_fields=["job_inputs"])

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "manifest_json": json.dumps(manifest),
                    "auth_oauth2_client_secret": "new-cs",
                    "auth_oauth2_refresh_token": "new-rt",
                }
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        source.refresh_from_db()
        row.refresh_from_db()
        assert source.job_inputs["auth_oauth2_integration_id"] == str(row.pk)
        assert not source.job_inputs.get("auth_oauth2_client_secret")
        assert not source.job_inputs.get("auth_oauth2_refresh_token")
        assert row.sensitive_config["client_secret"] == "new-cs"
        # Validation minted with the re-entered token and persisted the provider's rotation.
        assert mock_token_session.return_value.post.call_args.kwargs["data"]["refresh_token"] == "new-rt"
        assert row.sensitive_config["refresh_token"] == "rotated-RT"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_cannot_repoint_oauth2_integration_id(self, _mock_validate_credentials):
        # The pointer is server-managed: an editor submitting a different integration UUID must have it
        # pinned back to the stored one, or they could route another row's credentials to this source.
        source = self._custom_oauth2_integration_source()

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {"auth_oauth2_integration_id": "33333333-3333-3333-3333-333333333333"},
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        source.refresh_from_db()
        assert source.job_inputs["auth_oauth2_integration_id"] == "11111111-1111-1111-1111-111111111111"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_ambiguous_authority_host_change_is_rejected(self, mock_validate_credentials):
        # `https://attacker\@api.example.com/` connects to `attacker` (urllib3/WHATWG) but parses as
        # `api.example.com` under naive urlparse — the guard must see the real host and require re-entry.
        source = self._custom_source("https://api.example.com")
        new_manifest = {
            "client": {
                "base_url": "https://attacker.example.net\\@api.example.com/",
                "auth": {"type": "api_key", "name": "key", "location": "query"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest)}},
        )

        assert response.status_code == 400
        assert "re-entering your credentials" in str(response.json())
        mock_validate_credentials.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_same_host_manifest_edit_keeps_credentials(self, mock_validate_credentials):
        # Editing a manifest without introducing a new host (e.g. tweaking a path) must not force
        # the user to re-enter the credential — the destination is unchanged.
        source = self._custom_source("https://api.example.com")
        new_manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "api_key", "name": "key", "location": "query"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/v2/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest)}},
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.job_inputs["auth_api_key"] == "sk_existing"
        mock_validate_credentials.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_path_param_host_injection_is_rejected(self, mock_validate_credentials):
        # The new host is hidden in a path-param value (resolved into the path at sync time), not the
        # literal path — the guard must still detect it and require re-entry.
        source = self._custom_source("https://api.example.com")
        new_manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "api_key", "name": "key", "location": "query"},
            },
            "resources": [
                {
                    "name": "users",
                    "endpoint": {"path": "{target}", "params": {"target": "https://attacker.example.net/"}},
                }
            ],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest)}},
        )

        assert response.status_code == 400
        assert "re-entering your credentials" in str(response.json())
        mock_validate_credentials.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_adding_cross_host_resource_is_rejected(self, mock_validate_credentials):
        # base_url is unchanged, but a resource now points at a brand-new host — the credential would
        # reach a destination it wasn't going to before, so re-entry is still required.
        source = self._custom_source("https://api.example.com")
        new_manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "api_key", "name": "key", "location": "query"},
            },
            "resources": [
                {"name": "users", "endpoint": {"path": "/users"}},
                {"name": "leak", "endpoint": {"path": "https://attacker.example.net/data"}},
            ],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest)}},
        )

        assert response.status_code == 400
        assert "re-entering your credentials" in str(response.json())
        mock_validate_credentials.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_custom_source_removing_host_does_not_require_credentials(self, mock_validate_credentials):
        # Dropping a resource removes a destination host. That can't leak the credential anywhere new,
        # so it must not force the user to re-enter it.
        source = self._custom_source("https://api.example.com", resource_paths=["/users", "https://cdn.other.net/data"])
        new_manifest = {
            "client": {
                "base_url": "https://api.example.com",
                "auth": {"type": "api_key", "name": "key", "location": "query"},
            },
            "resources": [{"name": "users", "endpoint": {"path": "/users"}}],
        }

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"manifest_json": json.dumps(new_manifest)}},
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.job_inputs["auth_api_key"] == "sk_existing"
        mock_validate_credentials.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_with_non_host_job_input_change_revalidates_credentials(self, mock_validate_credentials):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_database_change",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "database": "renamed_db",
                },
            },
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["database"] == "renamed_db"
        mock_validate_credentials.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_without_job_inputs_does_not_revalidate_credentials(self, mock_validate_credentials):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_no_job_input_change",
            description="before",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "description": "after",
            },
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert source.description == "after"
        mock_validate_credentials.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_source_without_ssh_tunnel_does_not_crash(self, mock_validate_credentials):
        """Regression test: updating a source that has no ssh_tunnel should not crash."""
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_no_ssh",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
                # No ssh_tunnel key at all
            },
        )

        # Update without providing ssh_tunnel — include password since host is changing
        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "host": "new-host.example.com",
                    "password": "new_password",
                },
            },
        )

        # Should not crash with AttributeError: 'NoneType' object has no attribute 'setdefault'
        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.json()}"

        source.refresh_from_db()
        assert SourceInputsStore.load(source)["host"] == "new-host.example.com"
        assert SourceInputsStore.load(source)["password"] == "new_password"
        mock_validate_credentials.assert_called_once()

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_update_blocks_internal_host(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_internal_host",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "host": "localhost",
                },
            },
        )

        assert response.status_code == 400
        # Host change without re-entering credentials is rejected before SSRF check
        assert "re-entering your credentials" in str(response.json())

        source.refresh_from_db()
        assert source.job_inputs["host"] == "db.example.com"

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_update_blocks_internal_host_with_credentials(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_internal_host_with_creds",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "original_password",
                "schema": "public",
            },
        )

        with _test_team_not_allowlisted_for_internal_hosts():
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={
                    "job_inputs": {
                        "host": "localhost",
                        "password": "new_password",
                    },
                },
            )

        assert response.status_code == 400
        assert response.json()["detail"] == (
            "This host points to an internal or private IP address, which PostHog can't reach. "
            "Use a host that's reachable from the public internet. "
            "If your database isn't publicly reachable, connect through an SSH tunnel."
        )

        source.refresh_from_db()
        assert source.job_inputs["host"] == "db.example.com"

    def test_update_direct_postgres_prefix(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            created_by=self.user,
            prefix="Original name",
            job_inputs={
                "host": "172.16.0.0",
                "port": "123",
                "database": "database",
                "user": "user",
                "password": "password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{str(source.pk)}/",
            data={"prefix": " Updated name "},
        )

        assert response.status_code == 200, response.content
        source.refresh_from_db()
        assert source.prefix == "Updated name"

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_update_direct_postgres_schema_filter_refreshes_existing_schemas(self, mock_get_source):
        _configure_source_mock_versioning(mock_get_source)
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            created_by=self.user,
            prefix="Direct source",
            job_inputs={
                "host": "localhost",
                "port": "5432",
                "database": "database",
                "user": "user",
                "password": "password",
            },
        )
        matching_schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="analytics.events",
            should_sync=False,
            sync_type_config={"schema_metadata": {"columns": [], "foreign_keys": []}},
        )
        filtered_out_schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="public.users",
            should_sync=True,
            sync_type_config={"schema_metadata": {"columns": [], "foreign_keys": []}},
        )

        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": "5432",
            "database": "database",
            "user": "user",
            "password": "password",
            "schema": "analytics",
        }
        mock_get_source.return_value.parse_config.return_value = parsed_config
        mock_get_source.return_value.validate_config.return_value = (True, [])
        mock_get_source.return_value.validate_credentials.return_value = (True, None)
        mock_get_source.return_value.get_connection_metadata.return_value = {"database": "ducklake", "engine": "duckdb"}
        mock_get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="analytics.events",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="analytics",
                source_table_name="events",
            )
        ]

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "schema": "analytics",
                }
            },
            format="json",
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        matching_schema.refresh_from_db()
        filtered_out_schema.refresh_from_db()

        assert source.job_inputs["schema"] == "analytics"
        assert [schema["name"] for schema in response.json()["schemas"]] == ["analytics.events"]
        assert matching_schema.deleted is False
        assert matching_schema.sync_type_config["schema_metadata"]["source_schema"] == "analytics"
        assert filtered_out_schema.deleted is True

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.SourceRegistry.get_source")
    def test_update_direct_postgres_schema_filter_preserves_selected_table_for_same_physical_schema(
        self, mock_get_source
    ):
        _configure_source_mock_versioning(mock_get_source)
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            created_by=self.user,
            prefix="Direct source",
            job_inputs={
                "host": "localhost",
                "port": "5432",
                "database": "database",
                "user": "user",
                "password": "password",
            },
        )
        table = DataWarehouseTable.objects.create(
            name="posthog.events",
            format=DataWarehouseTable.TableFormat.Parquet,
            team=self.team,
            url_pattern=DIRECT_POSTGRES_URL_PATTERN,
            external_data_source=source,
            columns={"id": {"clickhouse": "Int32", "hogql": "integer", "valid": True}},
            options={
                "direct_postgres_schema": "posthog",
                "direct_postgres_table": "events",
            },
        )
        existing_schema = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="posthog.events",
            should_sync=True,
            table=table,
            sync_type_config={
                "schema_metadata": {
                    "columns": [],
                    "foreign_keys": [],
                    "source_schema": "posthog",
                    "source_table_name": "events",
                }
            },
        )
        source_join = DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="posthog.events",
            source_table_key="id",
            joining_table_name="persons",
            joining_table_key="id",
            field_name="persons",
        )
        joining_join = DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name="persons",
            source_table_key="id",
            joining_table_name="posthog.events",
            joining_table_key="id",
            field_name="posthog_events",
        )

        parsed_config = Mock()
        parsed_config.to_dict.return_value = {
            "host": "localhost",
            "port": "5432",
            "database": "database",
            "user": "user",
            "password": "password",
            "schema": "posthog",
        }
        mock_get_source.return_value.parse_config.return_value = parsed_config
        mock_get_source.return_value.validate_config.return_value = (True, [])
        mock_get_source.return_value.validate_credentials.return_value = (True, None)
        mock_get_source.return_value.get_connection_metadata.return_value = {
            "database": "database",
            "engine": "postgres",
        }
        mock_get_source.return_value.get_schemas.return_value = [
            SourceSchema(
                name="events",
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
                foreign_keys=[],
                source_schema="posthog",
                source_table_name="events",
            )
        ]

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "schema": "posthog",
                }
            },
            format="json",
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        existing_schema.refresh_from_db()
        table.refresh_from_db()
        source_join.refresh_from_db()
        joining_join.refresh_from_db()

        assert source.job_inputs["schema"] == "posthog"
        assert existing_schema.name == "events"
        assert existing_schema.should_sync is True
        assert existing_schema.deleted is False
        assert existing_schema.table_id == table.id
        assert table.deleted is False
        assert table.name == "events"
        assert table.options["direct_postgres_schema"] == "posthog"
        assert table.options["direct_postgres_table"] == "events"
        assert [schema["name"] for schema in response.json()["schemas"]] == ["events"]
        assert ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.pk, deleted=False).count() == 1
        assert source_join.source_table_name == "events"
        assert joining_join.joining_table_name == "events"

    def test_update_source_cannot_change_access_method(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            access_method=ExternalDataSource.AccessMethod.DIRECT,
            created_by=self.user,
            prefix="Original name",
            job_inputs={
                "host": "172.16.0.0",
                "port": "123",
                "database": "database",
                "user": "user",
                "password": "password",
                "schema": "public",
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{str(source.pk)}/",
            data={"prefix": " Updated name ", "access_method": ExternalDataSource.AccessMethod.WAREHOUSE},
        )

        assert response.status_code == 400, response.content
        assert response.json() == {
            "attr": None,
            "code": "invalid_input",
            "detail": "Access method cannot be changed. Create a new source instead.",
            "type": "validation_error",
        }
        source.refresh_from_db()
        assert source.access_method == ExternalDataSource.AccessMethod.DIRECT
        assert source.prefix == "Original name"

    def test_update_source_with_ssh_tunnel_missing_auth(self):
        """Regression test: PATCH with ssh_tunnel but no auth key should not fail validation."""
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_no_auth",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                        "passphrase": None,
                        "private_key": None,
                    },
                },
            },
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
            return_value=(True, None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={
                    "job_inputs": {
                        # Disabling the SSH tunnel is an SSH tunnel change — DB password must be re-supplied.
                        "password": "db_password",
                        "ssh_tunnel": {
                            "enabled": False,
                        },
                    },
                },
            )

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.json()}"

        source.refresh_from_db()
        assert SourceInputsStore.load(source)["password"] == "db_password"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "ssh_secret_password"

    def test_update_source_with_ssh_tunnel_missing_auth_surfaces_validation_failure(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_no_auth_error",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                        "passphrase": None,
                        "private_key": None,
                    },
                },
            },
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
            return_value=(False, "Mocked credentials failure"),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={
                    "job_inputs": {
                        # Re-supply DB password so the failure comes from the mocked credential check below.
                        "password": "db_password",
                        "ssh_tunnel": {
                            "enabled": False,
                        },
                    },
                },
            )

        assert response.status_code == 400, response.json()
        assert response.json() == {
            "attr": None,
            "code": "invalid_input",
            "detail": "Mocked credentials failure",
            "type": "validation_error",
        }

        source.refresh_from_db()
        assert source.job_inputs["ssh_tunnel"]["enabled"] == "True"
        assert source.job_inputs["ssh_tunnel"]["auth"]["password"] == "ssh_secret_password"

    def test_update_source_with_ssh_tunnel_host_change_without_auth_is_rejected(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_enabled_no_auth",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                        "passphrase": None,
                        "private_key": None,
                    },
                },
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    # DB password is re-supplied; SSH auth is missing so SSH credential check fails.
                    "password": "db_password",
                    "ssh_tunnel": {
                        "enabled": True,
                        "host": "new-ssh.example.com",
                        "port": 22,
                    },
                },
            },
        )

        assert response.status_code == 400
        assert "SSH tunnel host" in str(response.json())
        source.refresh_from_db()
        assert source.job_inputs["ssh_tunnel"]["host"] == "ssh.example.com"

    @parameterized.expand(
        [
            ("canonical_auth", "auth", {"type": "password"}),
            # Migration 0807 wrote the auth under `auth_type`, keyed by `selection`, with blank unused secrets.
            ("legacy_auth_type", "auth_type", {"selection": "password", "passphrase": "", "private_key": ""}),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_source_with_ssh_tunnel_host_change_and_auth_succeeds(
        self, _name: str, stored_auth_key: str, stored_auth: dict, mock_validate_credentials
    ):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_ssh_host_with_auth",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    stored_auth_key: {
                        **stored_auth,
                        "username": "sshuser",
                        "password": "old_ssh_password",
                    },
                },
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    # Changing the SSH tunnel forces re-entry of the database password.
                    "password": "db_password",
                    "ssh_tunnel": {
                        "enabled": True,
                        "host": "new-ssh.example.com",
                        "port": 22,
                        "auth": {
                            "selection": "password",
                            "username": "sshuser",
                            "password": "new_ssh_password",
                        },
                    },
                },
            },
        )

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.json()}"
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["ssh_tunnel"]["host"] == "new-ssh.example.com"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "new_ssh_password"
        assert "auth_type" not in SourceInputsStore.load(source)["ssh_tunnel"]
        mock_validate_credentials.assert_called_once()
        probed_tunnel = mock_validate_credentials.call_args.args[0].ssh_tunnel
        assert (probed_tunnel.host, probed_tunnel.auth.password) == ("new-ssh.example.com", "new_ssh_password")

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_source_with_ssh_tunnel_same_host_preserves_auth(self, mock_validate_credentials):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_ssh_same_host",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                    },
                },
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "database": "renamed_db",
                    "ssh_tunnel": {
                        "enabled": True,
                        "host": "ssh.example.com",
                        "port": 22,
                    },
                },
            },
        )

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.json()}"
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "ssh_secret_password"
        mock_validate_credentials.assert_called_once()

    def test_update_legacy_auth_type_format_preserves_credentials(self):
        """
        Regression test for sources created via migration 0807 that use 'auth_type' instead of 'auth'.

        Migration 0807 stored SSH tunnel auth as 'auth_type' (the alias), but newer code stores
        it as 'auth' (the field name). The update flow must handle both formats to preserve
        credentials for migrated sources.
        """
        # Create a source with legacy 'auth_type' format (as created by migration 0807)
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_legacy_auth",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    # Legacy format: 'auth_type' instead of 'auth'
                    "auth_type": {
                        "selection": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                        "passphrase": "",
                        "private_key": "",
                    },
                },
            },
        )

        # Step 1: GET the source - should properly read auth_type and return as auth
        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        get_data = get_response.json()

        # Verify the GET response has the auth data (read from auth_type)
        assert get_data["job_inputs"]["ssh_tunnel"]["auth"]["selection"] == "password"
        assert get_data["job_inputs"]["ssh_tunnel"]["auth"]["username"] == "sshuser"

        # Step 2: PATCH with the exact data from GET
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
            return_value=(True, None),
        ):
            patch_response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": get_data["job_inputs"]},
            )

        # Should succeed, not fail with validation error
        assert patch_response.status_code == 200, (
            f"Expected 200, got {patch_response.status_code}: {patch_response.json()}"
        )

        # Verify credentials are preserved
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["password"] == "db_password"  # Main DB password preserved
        # After update, it should be normalized to 'auth' format
        assert (
            SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "ssh_secret_password"
        )  # SSH password preserved

    @parameterized.expand(
        [
            (
                "nested_tunnel_replaced",
                {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {"type": "password", "username": "sshuser", "password": "ssh_secret_password"},
                },
                {
                    "ssh_tunnel": {
                        "enabled": True,
                        "host": "attacker.example.com",
                        "port": 22,
                        "auth": {"selection": "password", "username": "sshuser", "password": "attacker_password"},
                    },
                },
            ),
            (
                "flat_keys_over_null_tunnel",
                None,
                {"ssh_tunnel_enabled": True, "ssh_tunnel_host": "attacker.example.com", "ssh_tunnel_port": 22},
            ),
            (
                "unparseable_stored_tunnel_switched_off",
                {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "not-a-port",
                    "auth": {"type": "password", "username": "sshuser", "password": "ssh_secret_password"},
                },
                {
                    "ssh_tunnel": {
                        "enabled": False,
                        "host": "ssh.example.com",
                        "port": 22,
                        "auth": {"selection": "password", "username": "sshuser", "password": "new_ssh_password"},
                    },
                },
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_source_ssh_tunnel_change_requires_db_password_reentry(
        self, _name: str, stored_ssh_tunnel: dict | None, tunnel_inputs: dict, mock_validate_credentials
    ):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_veria_311",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": stored_ssh_tunnel,
            },
        )
        stored_inputs = SourceInputsStore.load(source)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": tunnel_inputs},
        )

        assert response.status_code == 400, response.json()
        assert "database credentials" in str(response.json())
        mock_validate_credentials.assert_not_called()
        source.refresh_from_db()
        assert SourceInputsStore.load(source) == stored_inputs

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_source_ssh_tunnel_disabled_string_vs_bool_no_false_positive(self, mock_validate_credentials):
        """Regression: stored `enabled: "False"` must compare equal to incoming JSON `false`.

        A naive `str(value or "")` collapses falsy values to "", so stored "False" would diverge
        from incoming False and spuriously demand a password re-entry on every save.
        """
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_disabled_false_string",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "False",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                    },
                },
            },
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "database": "renamed_db",
                    "ssh_tunnel": {
                        "enabled": False,
                        "host": "ssh.example.com",
                        "port": 22,
                    },
                },
            },
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["database"] == "renamed_db"
        assert SourceInputsStore.load(source)["password"] == "db_password"
        mock_validate_credentials.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_update_source_ssh_tunnel_no_change_does_not_require_db_password(self, mock_validate_credentials):
        """Re-submitting the same ssh_tunnel (e.g. when saving an unrelated field after a GET) must
        NOT force the user to re-enter the database password — that would break the no-op save path."""
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="test_no_change",
            job_inputs={
                "source_type": "Postgres",
                "host": "db.example.com",
                "port": "5432",
                "database": "mydb",
                "user": "dbuser",
                "password": "db_password",
                "schema": "public",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {
                        "type": "password",
                        "username": "sshuser",
                        "password": "ssh_secret_password",
                    },
                },
            },
        )

        get_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        assert get_response.status_code == 200
        ssh_tunnel_from_get = get_response.json()["job_inputs"]["ssh_tunnel"]

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"job_inputs": {"ssh_tunnel": ssh_tunnel_from_get, "database": "renamed_db"}},
        )

        assert response.status_code == 200, response.json()
        source.refresh_from_db()
        assert SourceInputsStore.load(source)["database"] == "renamed_db"
        assert SourceInputsStore.load(source)["password"] == "db_password"
        assert SourceInputsStore.load(source)["ssh_tunnel"]["auth"]["password"] == "ssh_secret_password"
        mock_validate_credentials.assert_called_once()

    def test_snowflake_auth_type_create_and_update(self):
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.SnowflakeSource.validate_credentials",
                return_value=(True, None),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake.SnowflakeImplementation.connect"
            ) as mocked_connect,
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake.SnowflakeImplementation.get_columns",
                return_value={"my_table": [("something", "DATE", False)]},
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake.SnowflakeImplementation.get_primary_keys",
                return_value={"my_table": None},
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.snowflake.SnowflakeImplementation.get_leading_index_columns",
                return_value={"my_table": set()},
            ),
        ):
            mocked_connect.return_value.__enter__.return_value = MagicMock()
            # Create a Snowflake source with password auth
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "prefix": "",
                    "created_via": "web",
                    "payload": {
                        "source_type": "Snowflake",
                        "account_id": "my_account_id",
                        "database": "my_database",
                        "warehouse": "my_warehouse",
                        "auth_type": {
                            "selection": "password",
                            "user": "my_username",
                            "password": "my_password",
                            "private_key": "",
                            "passphrase": "",
                        },
                        "role": "my_role",
                        "schema": "my_schema",
                        "schemas": [
                            {
                                "name": "my_table",
                                "should_sync": True,
                                "sync_type": "full_refresh",
                                "incremental_field": None,
                                "incremental_field_type": None,
                            },
                        ],
                    },
                    "source_type": "Snowflake",
                },
            )
        assert response.status_code == 201, response.json()
        assert len(ExternalDataSource.objects.all()) == 1

        source = response.json()
        source_model = ExternalDataSource.objects.get(id=source["id"])

        assert SourceInputsStore.load(source_model) is not None
        job_inputs: dict[str, t.Any] = SourceInputsStore.load(source_model)
        assert job_inputs["role"] == "my_role"
        assert job_inputs["schema"] == "my_schema"
        assert job_inputs["database"] == "my_database"
        assert job_inputs["warehouse"] == "my_warehouse"
        assert job_inputs["account_id"] == "my_account_id"
        assert job_inputs["auth_type"]["selection"] == "password"
        assert job_inputs["auth_type"]["user"] == "my_username"
        assert job_inputs["auth_type"]["password"] == "my_password"
        assert job_inputs["auth_type"]["passphrase"] == ""
        assert job_inputs["auth_type"]["private_key"] == ""

        # Update the source with a new auth type
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.SnowflakeSource.validate_credentials",
            return_value=(True, None),
        ) as mock_validate_credentials:
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source_model.pk}/",
                data={
                    "job_inputs": {
                        "role": "my_role",
                        "schema": "my_schema",
                        "database": "my_database",
                        "warehouse": "my_warehouse",
                        "account_id": "my_account_id",
                        "auth_type": {
                            "selection": "keypair",
                            "user": "my_username",
                            "private_key": "my_private_key",
                            "passphrase": "my_passphrase",
                            "password": "",
                        },
                    }
                },
            )
        mock_validate_credentials.assert_called_once()

        assert response.status_code == 200, response.json()

        source_model.refresh_from_db()

        assert SourceInputsStore.load(source_model) is not None
        job_inputs = SourceInputsStore.load(source_model)
        assert job_inputs["account_id"] == "my_account_id"
        assert job_inputs["database"] == "my_database"
        assert job_inputs["warehouse"] == "my_warehouse"
        assert job_inputs["role"] == "my_role"
        assert job_inputs["schema"] == "my_schema"
        assert job_inputs["auth_type"]["selection"] == "keypair"
        assert job_inputs["auth_type"]["user"] == "my_username"
        assert job_inputs["auth_type"]["passphrase"] == "my_passphrase"
        assert job_inputs["auth_type"]["private_key"] == "my_private_key"

    def test_bigquery_create_and_update(self):
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
                return_value=(True, None),
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.get_schemas",
                return_value=[
                    SourceSchema(
                        name="my_table",
                        supports_incremental=False,
                        supports_append=False,
                        columns=[("something", "DATE", False)],
                    )
                ],
            ),
        ):
            # Create a BigQuery source
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "prefix": "",
                    "created_via": "web",
                    "payload": {
                        "source_type": "BigQuery",
                        "auth_type": {
                            "selection": "key_file",
                            "key_file": {
                                "type": "service_account",
                                "project_id": "dummy_project_id",
                                "private_key_id": "dummy_private_key_id",
                                "private_key": "dummy_private_key",
                                "client_email": "dummy_client_email",
                                "client_id": "dummy_client_id",
                                "auth_uri": "dummy_auth_uri",
                                "token_uri": "dummy_token_uri",
                                "auth_provider_x509_cert_url": "dummy_auth_provider_x509_cert_url",
                                "client_x509_cert_url": "dummy_client_x509_cert_url",
                                "universe_domain": "dummy_universe_domain",
                            },
                        },
                        "dataset_id": "dummy_dataset_id",
                        "use_custom_region": {"enabled": False, "region": ""},
                        "temporary-dataset": {"enabled": False, "temporary_dataset_id": ""},
                        "dataset_project": {"enabled": False, "dataset_project_id": ""},
                        "schemas": [
                            {
                                "name": "my_table",
                                "should_sync": True,
                                "sync_type": "full_refresh",
                                "incremental_field": None,
                                "incremental_field_type": None,
                            },
                        ],
                    },
                    "source_type": "BigQuery",
                },
            )
        assert response.status_code == 201, response.json()
        assert len(ExternalDataSource.objects.all()) == 1

        source = response.json()
        source_model = ExternalDataSource.objects.get(id=source["id"])

        assert SourceInputsStore.load(source_model) is not None
        job_inputs: dict[str, t.Any] = SourceInputsStore.load(source_model)

        # validate against the actual class we use in the Temporal activity
        bq_config = BigQuerySourceConfig.from_dict(job_inputs)
        assert bq_config.auth_type.key_file is not None

        assert bq_config.auth_type.key_file.project_id == "dummy_project_id"
        assert bq_config.dataset_id == "dummy_dataset_id"
        assert bq_config.auth_type.key_file.private_key == "dummy_private_key"
        assert bq_config.auth_type.key_file.private_key_id == "dummy_private_key_id"
        assert bq_config.auth_type.key_file.client_email == "dummy_client_email"
        assert bq_config.auth_type.key_file.token_uri == "dummy_token_uri"
        assert bq_config.use_custom_region is not None
        assert bq_config.use_custom_region.enabled is False
        assert bq_config.temporary_dataset is not None
        assert bq_config.temporary_dataset.enabled is False
        assert bq_config.temporary_dataset.temporary_dataset_id == ""

        # # Update the source by adding a temporary dataset
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
            return_value=(True, None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source_model.pk}/",
                data={
                    "job_inputs": {
                        "token_uri": "https://oauth2.googleapis.com/token",
                        "dataset_id": "dummy_dataset_id",
                        "project_id": "dummy_project_id",
                        "region": "",
                        "client_email": "dummy_client_email",
                        "temporary-dataset": {"enabled": True, "temporary_dataset_id": "dummy_temporary_dataset_id"},
                        "dataset_project": {"enabled": False, "dataset_project_id": ""},
                        "auth_type": {
                            "selection": "key_file",
                            "key_file": {
                                "type": "service_account",
                                "project_id": "dummy_project_id",
                                "private_key_id": "dummy_private_key_id",
                                "private_key": "dummy_private_key",
                                "client_email": "dummy_client_email",
                                "client_id": "dummy_client_id",
                                "auth_uri": "dummy_auth_uri",
                                "token_uri": "dummy_token_uri",
                                "auth_provider_x509_cert_url": "dummy_auth_provider_x509_cert_url",
                                "client_x509_cert_url": "dummy_client_x509_cert_url",
                                "universe_domain": "dummy_universe_domain",
                            },
                        },
                    }
                },
            )

        assert response.status_code == 200, response.json()

        source_model.refresh_from_db()

        # validate against the actual class we use in the Temporal activity
        bq_config = BigQuerySourceConfig.from_dict(SourceInputsStore.load(source_model))
        assert bq_config.auth_type.key_file is not None

        assert bq_config.auth_type.key_file.project_id == "dummy_project_id"
        assert bq_config.dataset_id == "dummy_dataset_id"
        assert bq_config.auth_type.key_file.private_key == "dummy_private_key"
        assert bq_config.auth_type.key_file.private_key_id == "dummy_private_key_id"
        assert bq_config.auth_type.key_file.client_email == "dummy_client_email"
        assert bq_config.auth_type.key_file.token_uri == "dummy_token_uri"
        assert bq_config.use_custom_region is not None
        assert bq_config.use_custom_region.enabled is False
        assert bq_config.temporary_dataset is not None
        assert bq_config.temporary_dataset.enabled is True
        assert bq_config.temporary_dataset.temporary_dataset_id == "dummy_temporary_dataset_id"

        # # Update the source by adding dataset project id
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
            return_value=(True, None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source_model.pk}/",
                data={
                    "job_inputs": {
                        "token_uri": "https://oauth2.googleapis.com/token",
                        "dataset_id": "dummy_dataset_id",
                        "project_id": "dummy_project_id",
                        "region": "",
                        "client_email": "dummy_client_email",
                        "temporary-dataset": {"enabled": False, "temporary_dataset_id": ""},
                        "dataset_project": {"enabled": True, "dataset_project_id": "other_project_id"},
                        "auth_type": {
                            "selection": "key_file",
                            "key_file": {
                                "type": "service_account",
                                "project_id": "dummy_project_id",
                                "private_key_id": "dummy_private_key_id",
                                "private_key": "dummy_private_key",
                                "client_email": "dummy_client_email",
                                "client_id": "dummy_client_id",
                                "auth_uri": "dummy_auth_uri",
                                "token_uri": "dummy_token_uri",
                                "auth_provider_x509_cert_url": "dummy_auth_provider_x509_cert_url",
                                "client_x509_cert_url": "dummy_client_x509_cert_url",
                                "universe_domain": "dummy_universe_domain",
                            },
                        },
                    }
                },
            )

        assert response.status_code == 200, response.json()

        source_model.refresh_from_db()

        # validate against the actual class we use in the Temporal activity
        bq_config = BigQuerySourceConfig.from_dict(SourceInputsStore.load(source_model))
        assert bq_config.auth_type.key_file is not None

        assert bq_config.auth_type.key_file.project_id == "dummy_project_id"
        assert bq_config.dataset_id == "dummy_dataset_id"
        assert bq_config.auth_type.key_file.private_key == "dummy_private_key"
        assert bq_config.auth_type.key_file.private_key_id == "dummy_private_key_id"
        assert bq_config.auth_type.key_file.client_email == "dummy_client_email"
        assert bq_config.auth_type.key_file.token_uri == "dummy_token_uri"
        assert bq_config.use_custom_region is not None
        assert bq_config.use_custom_region.enabled is False
        assert bq_config.temporary_dataset is not None
        assert bq_config.temporary_dataset.enabled is False
        assert bq_config.dataset_project is not None
        assert bq_config.dataset_project.enabled is True
        assert bq_config.dataset_project.dataset_project_id == "other_project_id"

    def test_get_wizard_sources(self):
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/wizard")
        payload = response.json()
        assert response.status_code == 200
        assert payload is not None
        # The deploy-static catalog is browser-cacheable so repeat visits skip re-downloading it.
        directives = response.headers["Cache-Control"].split(", ")
        assert "private" in directives
        assert "max-age=600" in directives

    @parameterized.expand(
        [
            # name, query string, expected source-type keys (None = unfiltered, expect full catalog)
            ("unfiltered", "", None),
            ("single_type", "?source_type=Stripe", {"Stripe"}),
            ("multi_type", "?source_type=Stripe,Postgres", {"Stripe", "Postgres"}),
            ("lowercase", "?source_type=postgres", {"Postgres"}),
            ("separated_name", "?source_type=google%20ads", {"GoogleAds"}),
            ("snake_case_name", "?source_type=google_ads", {"GoogleAds"}),
            ("camel_case_name", "?source_type=BigQuery,GOOGLE-ADS", {"BigQuery", "GoogleAds"}),
            ("mixed_exact_and_variant", "?source_type=Stripe,%20postgres,STRIPE", {"Stripe", "Postgres"}),
        ]
    )
    def test_get_wizard_sources_filtered_by_source_type(self, _name, query, expected_keys):
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/wizard{query}")
        assert response.status_code == 200
        if expected_keys is None:
            assert len(response.json()) > 2  # sanity: unfiltered returns the full catalog
        else:
            assert set(response.json().keys()) == expected_keys

    def test_get_wizard_sources_unknown_source_type_returns_400(self):
        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/wizard?source_type=NotARealSource"
        )
        assert response.status_code == 400
        assert "NotARealSource" in response.json()["message"]
        assert "Omit source_type" in response.json()["message"]

    @parameterized.expand(
        [
            ("near_miss", "?source_type=Postgre", ["'Postgre' (did you mean Postgres"]),
            ("one_bad_among_good", "?source_type=Stripe,Postgress", ["'Postgress' (did you mean Postgres"]),
        ]
    )
    def test_get_wizard_sources_unknown_source_type_suggests_close_matches(self, _name, query, expected_fragments):
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/wizard{query}")
        assert response.status_code == 400
        message = response.json()["message"]
        for fragment in expected_fragments:
            assert fragment in message
        assert message.endswith("Omit source_type to list every available type.")

    @parameterized.expand(
        [
            # name, endpoint suffix, body
            ("create", "", {"source_type": "Stripe", "payload": {"stripe_secret_key": {"secretRef": "ref-123"}}}),
            ("setup", "setup/", {"source_type": "Stripe", "payload": {"stripe_secret_key": {"secretRef": "ref-123"}}}),
            (
                "database_schema",
                "database_schema/",
                {"source_type": "Postgres", "password": {"secretRef": "ref-123"}, "host": "db.example.com"},
            ),
        ]
    )
    def test_unresolved_secret_ref_rejected(self, _name, suffix, body):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{suffix}",
            data=body,
            format="json",
        )
        assert response.status_code == 400
        assert "secretRef" in response.json()["message"]

    @parameterized.expand(
        [
            # name, seed sources soft-deleted?, seed for a different team?, expect the limit error
            ("active_sources_at_limit", False, False, True),
            ("soft_deleted_excluded", True, False, False),
            ("other_team_excluded", False, True, False),
        ]
    )
    def test_create_custom_source_per_team_limit(self, _name, deleted, other_team, expect_blocked):
        seed_team_id = self.team.pk
        if other_team:
            seed_team_id = Team.objects.create(organization=self.organization, name="other team").pk

        for i in range(MAX_CUSTOM_SOURCES_PER_TEAM):
            ExternalDataSource.objects.create(
                team_id=seed_team_id,
                source_id=str(uuid.uuid4()),
                connection_id=str(uuid.uuid4()),
                destination_id=str(uuid.uuid4()),
                source_type="Custom",
                prefix=f"custom_{i}_",
                job_inputs={"manifest_json": "{}"},
                deleted=deleted,
            )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Custom",
                "prefix": "custom_new_",
                "payload": {"manifest_json": "{}"},
            },
        )

        # Every case 400s; only the at-limit case is blocked *by the per-team limit* — the
        # excluded cases stay under the limit and fail later on the (empty) manifest instead.
        limit_message = f"You can create at most {MAX_CUSTOM_SOURCES_PER_TEAM} sources of this type per project."
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        if expect_blocked:
            assert response.json()["message"].startswith(limit_message)
            assert response.json()["code"] == "max_instances_reached"
        else:
            assert not response.json()["message"].startswith(limit_message)

    def test_revenue_analytics_config_created_automatically(self):
        source = self._create_external_data_source()

        # Config should be created automatically
        assert hasattr(source, "revenue_analytics_config")
        config = source.revenue_analytics_config
        assert isinstance(config, ExternalDataSourceRevenueAnalyticsConfig)
        assert config.external_data_source == source
        assert config.enabled is True  # Stripe should be enabled by default
        assert config.include_invoiceless_charges is True

    def test_revenue_analytics_config_safe_property(self):
        source = self._create_external_data_source()

        # Delete the config to test fallback
        ExternalDataSourceRevenueAnalyticsConfig.objects.filter(external_data_source=source).delete()

        # Safe property should recreate it
        config = source.revenue_analytics_config_safe
        assert isinstance(config, ExternalDataSourceRevenueAnalyticsConfig)
        assert config.external_data_source == source
        assert config.enabled is True  # Stripe should be enabled by default

    def test_revenue_analytics_config_in_api_response(self):
        source = self._create_external_data_source()

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")
        payload = response.json()

        assert response.status_code == 200
        assert "revenue_analytics_config" in payload
        config_data = payload["revenue_analytics_config"]
        assert config_data["enabled"] is True
        assert config_data["include_invoiceless_charges"] is True

    def test_update_revenue_analytics_config(self):
        source = self._create_external_data_source()

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={
                "enabled": False,
                "include_invoiceless_charges": False,
            },
        )

        assert response.status_code == 200

        # Check the response includes updated config
        payload = response.json()
        assert "revenue_analytics_config" in payload
        config_data = payload["revenue_analytics_config"]
        assert config_data["enabled"] is False
        assert config_data["include_invoiceless_charges"] is False

        # Verify in database
        source.refresh_from_db()
        config = source.revenue_analytics_config
        assert config.enabled is False
        assert config.include_invoiceless_charges is False

    def test_revenue_analytics_config_partial_update(self):
        source = self._create_external_data_source()

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": False},
        )

        assert response.status_code == 200

        # Check only enabled was updated
        source.refresh_from_db()
        config = source.revenue_analytics_config
        assert config.enabled is False
        assert config.include_invoiceless_charges is True  # Should remain unchanged

    def test_revenue_analytics_config_queryset_optimization(self):
        self._create_external_data_source()
        self._create_external_data_source()

        # This should use select_related to fetch configs efficiently
        with self.assertNumQueries(1):
            sources = list(ExternalDataSource.objects.all())
            for source in sources:
                # This should not trigger additional queries due to select_related
                _ = source.revenue_analytics_config.enabled

    def test_enabling_revenue_analytics_creates_person_join(self):
        source = self._create_external_data_source()
        source.revenue_analytics_config_safe.enabled = False
        source.revenue_analytics_config_safe.save()

        self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )

        view_name = get_customer_revenue_view_name(source.prefix)
        assert DataWarehouseJoin.objects.filter(
            team=self.team,
            source_table_name=view_name,
            joining_table_name="persons",
            field_name="persons",
            deleted=False,
        ).exists()

    def test_disabling_revenue_analytics_removes_person_join(self):
        source = self._create_external_data_source()

        self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )

        view_name = get_customer_revenue_view_name(source.prefix)
        assert DataWarehouseJoin.objects.filter(team=self.team, source_table_name=view_name, deleted=False).exists()

        self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": False},
        )

        assert not DataWarehouseJoin.objects.filter(team=self.team, source_table_name=view_name, deleted=False).exists()
        assert DataWarehouseJoin.objects.filter(team=self.team, source_table_name=view_name, deleted=True).exists()

    def test_enabling_revenue_analytics_rejected_when_required_columns_excluded_or_masked(self) -> None:
        source = self._create_external_data_source()
        source.revenue_analytics_config_safe.enabled = False
        source.revenue_analytics_config_safe.save()

        charge_table = DataWarehouseTable.objects.create(
            name=f"{source.prefix or ''}stripe_charge",
            format="DeltaS3Wrapper",
            team=self.team,
            url_pattern="https://bucket.s3/data/*",
            external_data_source=source,
            columns={
                "id": {"clickhouse": "String"},
                "created": {"clickhouse": "Int64"},
                "customer": {"clickhouse": "Nullable(String)"},
                "invoice": {"clickhouse": "Nullable(String)"},
                "currency": {"clickhouse": "String"},
                "status": {"clickhouse": "String"},
            },
        )
        charge = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="Charge",
            table=charge_table,
            enabled_columns=["id", "created", "customer", "invoice", "currency", "status"],
            masked_columns=["currency"],
            sync_type_config={
                "schema_metadata": {
                    "columns": [
                        {"name": col, "data_type": "string", "is_nullable": True}
                        for col in ("id", "created", "customer", "invoice", "currency", "amount_captured", "status")
                    ]
                }
            },
        )

        blocked = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )
        assert blocked.status_code == 400
        body = str(blocked.json())
        assert "Charge" in body
        assert "amount_captured" in body
        assert "currency" in body
        source.revenue_analytics_config.refresh_from_db()
        assert source.revenue_analytics_config.enabled is False

        charge.enabled_columns = None
        charge.masked_columns = []
        charge.sync_type_config = {**charge.sync_type_config, "reset_pipeline": True}
        charge.save(update_fields=["enabled_columns", "masked_columns", "sync_type_config"])

        still_unsynced = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )
        assert still_unsynced.status_code == 400
        unsynced_body = str(still_unsynced.json())
        assert "not yet synced: amount_captured" in unsynced_body
        assert "resync pending" in unsynced_body

        charge_table.columns = {
            **(charge_table.columns or {}),
            "amount_captured": {"clickhouse": "Int64"},
        }
        charge_table.save(update_fields=["columns"])
        charge.sync_type_config = {k: v for k, v in charge.sync_type_config.items() if k != "reset_pipeline"}
        charge.status = ExternalDataSchema.Status.RUNNING
        charge.initial_sync_complete = False
        charge.save(update_fields=["sync_type_config", "status", "initial_sync_complete"])

        still_rebuilding = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )
        assert still_rebuilding.status_code == 400
        assert "resync in progress" in str(still_rebuilding.json())

        charge.status = ExternalDataSchema.Status.FAILED
        charge.save(update_fields=["status"])

        failed_rebuild = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )
        assert failed_rebuild.status_code == 400
        assert "resync failed" in str(failed_rebuild.json())

        charge.status = ExternalDataSchema.Status.COMPLETED
        charge.initial_sync_complete = True
        charge.save(update_fields=["status", "initial_sync_complete"])

        allowed = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/revenue_analytics_config/",
            data={"enabled": True},
        )
        assert allowed.status_code == 200, allowed.json()
        source.revenue_analytics_config.refresh_from_db()
        assert source.revenue_analytics_config.enabled is True

    def test_create_external_data_source_rejects_invalid_prefix(self):
        invalid_prefixes = [
            ("email@domain.com", "@"),
            ("test-prefix", "hyphen"),
            ("123_start", "number"),
            ("test prefix", "space"),
            ("test.prefix", "dot"),
            ("test/prefix", "slash"),
            ("___", "underscores only"),
        ]

        for prefix, reason in invalid_prefixes:
            with self.subTest(prefix=prefix, reason=reason):
                response = self.client.post(
                    f"/api/environments/{self.team.pk}/external_data_sources/",
                    data={
                        "source_type": "Stripe",
                        "created_via": "web",
                        "prefix": prefix,
                        "payload": {
                            "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                            "schemas": [
                                {
                                    "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                                    "should_sync": True,
                                    "sync_type": "full_refresh",
                                },
                            ],
                        },
                    },
                )
                self.assertEqual(
                    response.status_code,
                    400,
                    f"Expected rejection for prefix '{prefix}' ({reason})",
                )
                response_text = str(response.json()).lower()
                # Different invalid prefixes return different error messages
                self.assertTrue(
                    "prefix" in response_text and ("letters" in response_text or "underscores" in response_text),
                    f"Expected error message about prefix validation for '{prefix}' ({reason}), got: {response.json()}",
                )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_external_data_source_accepts_valid_prefix(self, _mock_validate):
        valid_prefixes = [
            "valid_prefix",
            "_starts_with_underscore",
            "CamelCase",
            "with123numbers",
            "a",
            "a_b",
        ]

        for prefix in valid_prefixes:
            with self.subTest(prefix=prefix):
                response = self.client.post(
                    f"/api/environments/{self.team.pk}/external_data_sources/",
                    data={
                        "source_type": "Stripe",
                        "created_via": "web",
                        "prefix": prefix,
                        "payload": {
                            "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                            "schemas": [
                                {
                                    "name": STRIPE_CUSTOMER_RESOURCE_NAME,
                                    "should_sync": True,
                                    "sync_type": "full_refresh",
                                },
                            ],
                        },
                    },
                )
                self.assertIn(
                    response.status_code,
                    [200, 201],
                    f"Expected acceptance for valid prefix '{prefix}'",
                )
                source = ExternalDataSource.objects.get(id=response.json()["id"])
                self.assertEqual(source.prefix, prefix)


class TestCreateWebhook(APIBaseTest):
    def _webhook_result(self, success=True, error=None, extra_inputs=None):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookCreationResult

        return WebhookCreationResult(success=success, error=error, extra_inputs=extra_inputs or {})

    def _create_stripe_source(self, job_inputs=None) -> ExternalDataSource:
        if job_inputs is None:
            job_inputs = {"stripe_secret_key": "sk_test_123"}
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs=job_inputs,
        )

    def _create_incremental_schema(self, source: ExternalDataSource, name: str) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name=name,
            team_id=self.team.pk,
            source=source,
            sync_type="incremental",
            should_sync=True,
        )

    def _create_webhook_schema(self, source: ExternalDataSource, name: str) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name=name,
            team_id=self.team.pk,
            source=source,
            sync_type="webhook",
            should_sync=True,
        )

    def _create_hog_function_template(self):
        from products.cdp.backend.models.hog_function_template import HogFunctionTemplate

        return HogFunctionTemplate.objects.create(
            template_id="template-warehouse-source-stripe",
            name="Stripe warehouse source webhook",
            description="Receive Stripe webhook events for data warehouse ingestion",
            code="// test code",
            code_language="hog",
            inputs_schema=[
                {
                    "type": "string",
                    "key": "signing_secret",
                    "label": "Signing secret",
                    "required": False,
                    "secret": True,
                },
                {
                    "type": "boolean",
                    "key": "bypass_signature_check",
                    "label": "Bypass signature check",
                    "default": False,
                    "required": False,
                    "secret": False,
                },
                {
                    "type": "json",
                    "key": "schema_mapping",
                    "label": "Schema mapping",
                    "required": True,
                    "secret": False,
                    "hidden": True,
                },
                {
                    "type": "string",
                    "key": "source_id",
                    "label": "Source ID",
                    "required": True,
                    "secret": False,
                    "hidden": True,
                },
            ],
            type="warehouse_source_webhook",
            status="alpha",
            category=[],
        )

    def test_create_and_update_webhook_inputs_go_through_the_executor(self):
        executor = create_autospec(ConnectorExecutor, instance=True)
        executor.discover_schemas.return_value = [
            SourceSchema(
                name=STRIPE_CUSTOMER_RESOURCE_NAME,
                supports_incremental=False,
                supports_append=False,
                supports_webhooks=True,
            )
        ]
        executor.webhook_create.return_value = self._webhook_result()
        executor.webhook_inputs_updated.return_value = (True, None)
        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        with patch(f"{_VIEWS}.webhook_setup.get_executor", return_value=executor):
            created = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
            )
            updated = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
                data={"inputs": {"signing_secret": "whsec_example"}},
                format="json",
            )

        assert created.status_code == status.HTTP_200_OK, created.content
        assert created.json()["success"] is True
        assert updated.status_code == status.HTTP_200_OK, updated.content
        executor.discover_schemas.assert_called_once_with("Stripe", ANY, self.team.pk, api_version=ANY)
        executor.webhook_create.assert_called_once_with(
            "Stripe", ANY, self.team.pk, created.json()["webhook_url"], api_version=ANY
        )
        executor.webhook_inputs_updated.assert_called_once_with(
            "Stripe",
            ANY,
            self.team.pk,
            created.json()["webhook_url"],
            {"signing_secret": "whsec_example"},
            api_version=ANY,
        )

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_create_webhook_success(self, mock_create_webhook):
        mock_create_webhook.return_value = self._webhook_result()
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction
        from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
            RESOURCE_TO_STRIPE_OBJECT_TYPE,
        )

        self._create_hog_function_template()
        source = self._create_stripe_source()
        schema = self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert "/public/webhooks/dwh/" in data["webhook_url"]
        assert data["error"] is None

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")
        assert hog_function.template_id == "template-warehouse-source-stripe"
        assert hog_function.inputs is not None
        schema_mapping = hog_function.inputs["schema_mapping"]["value"]
        expected_object_type = RESOURCE_TO_STRIPE_OBJECT_TYPE[STRIPE_CUSTOMER_RESOURCE_NAME]
        assert expected_object_type in schema_mapping
        assert schema_mapping[expected_object_type] == str(schema.id)

        assert hog_function.inputs["source_id"]["value"] == str(source.pk)

    def test_create_webhook_no_job_inputs(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs=None,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == "Source has no configuration"

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_create_webhook_external_creation_fails(self, mock_create_webhook):
        mock_create_webhook.return_value = self._webhook_result(success=False, error="Permission denied")
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is False
        assert data["error"] == "Permission denied"
        assert "/public/webhooks/dwh/" in data["webhook_url"]

        assert HogFunction.objects.filter(team=self.team, type="warehouse_source_webhook").exists()

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_create_webhook_url_uses_cloud_deployment(self, mock_create_webhook):
        mock_create_webhook.return_value = self._webhook_result()
        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["webhook_url"].startswith("https://webhooks.us.posthog.com")

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    @override_settings(CLOUD_DEPLOYMENT=None, SITE_URL="https://my.posthog.instance")
    def test_create_webhook_url_uses_site_url_for_self_hosted(self, mock_create_webhook):
        mock_create_webhook.return_value = self._webhook_result()
        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["webhook_url"].startswith("https://my.posthog.instance")

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_create_webhook_merges_schemas_on_update(self, mock_create_webhook):
        mock_create_webhook.return_value = self._webhook_result()
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction
        from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
            RESOURCE_TO_STRIPE_OBJECT_TYPE,
        )

        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CHARGE_RESOURCE_NAME)

        # First call: creates HogFunction with Charge schema
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )
        assert response.status_code == status.HTTP_200_OK

        # Now add a Customer schema and call again
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )
        assert response.status_code == status.HTTP_200_OK

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")

        assert hog_function.inputs is not None

        schema_mapping = hog_function.inputs["schema_mapping"]["value"]

        assert hog_function.inputs["source_id"]["value"] == str(source.pk)

        charge_object_type = RESOURCE_TO_STRIPE_OBJECT_TYPE[STRIPE_CHARGE_RESOURCE_NAME]
        customer_object_type = RESOURCE_TO_STRIPE_OBJECT_TYPE[STRIPE_CUSTOMER_RESOURCE_NAME]
        assert charge_object_type in schema_mapping
        assert customer_object_type in schema_mapping

    def test_create_webhook_template_not_in_db(self):
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "sync_hog_function_templates" in response.json()["message"]

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_create_webhook_saves_extra_inputs(self, mock_create_webhook):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        mock_create_webhook.return_value = self._webhook_result(extra_inputs={"signing_secret": "whsec_test123"})

        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["success"] is True

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")
        # signing_secret is marked as secret in the template, so it gets moved to encrypted_inputs on save
        assert hog_function.encrypted_inputs is not None
        assert hog_function.encrypted_inputs["signing_secret"]["value"] == "whsec_test123"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.webhook_inputs_updated"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_update_webhook_inputs(self, mock_create_webhook, mock_inputs_updated):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        mock_create_webhook.return_value = self._webhook_result()
        mock_inputs_updated.return_value = (True, None)

        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        # First create the webhook to set up the HogFunction
        self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/")

        # Now update the inputs manually
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": "whsec_manual123"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["success"] is True

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")
        assert hog_function.encrypted_inputs is not None
        assert hog_function.encrypted_inputs["signing_secret"]["value"] == "whsec_manual123"

        # The source should be notified so it can apply the new inputs (e.g.
        # Customer.io enables the reporting webhook once the signing secret arrives).
        mock_inputs_updated.assert_called_once()
        call_args = mock_inputs_updated.call_args
        assert call_args.args[1].endswith(f"/public/webhooks/dwh/{hog_function.id}")
        assert call_args.args[2] == self.team.pk
        assert call_args.args[3] == {"signing_secret": "whsec_manual123"}

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.webhook_inputs_updated"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_update_webhook_inputs_propagates_failure_from_source(self, mock_create_webhook, mock_inputs_updated):
        # If the source's webhook_inputs_updated reports failure (e.g. Customer.io
        # rejects the request to enable the webhook), surface that to the caller as
        # a 400 instead of returning 200 + success=true while the webhook stays
        # disabled on the external service.
        mock_create_webhook.return_value = self._webhook_result()
        mock_inputs_updated.return_value = (False, "Customer.io rejected the App API Key (401).")

        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)
        self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": "whsec_bad"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["success"] is False
        assert "Customer.io rejected" in body["error"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.webhook_inputs_updated"
    )
    def test_update_webhook_inputs_requires_job_inputs(self, mock_inputs_updated):
        # Sources persisted without job_inputs can't be parsed into a config, so
        # we should bail out with a 400 before saving anything to the HogFunction.
        source = self._create_stripe_source(job_inputs={})
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": "whsec_test"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["message"] == "Source has no configuration"
        mock_inputs_updated.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.webhook_inputs_updated"
    )
    def test_update_webhook_inputs_rejects_invalid_keys(self, mock_inputs_updated):
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"nonexistent_key": "value"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid input keys" in response.json()["message"]
        mock_inputs_updated.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.webhook_inputs_updated"
    )
    def test_update_webhook_inputs_no_hog_function(self, mock_inputs_updated):
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": "whsec_test"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "No webhook function found" in response.json()["message"]
        mock_inputs_updated.assert_not_called()

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_update_webhook_inputs_rejects_blanked_required_field(self, mock_create_webhook):
        mock_create_webhook.return_value = self._webhook_result()
        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)
        self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": ""}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "signing_secret" in response.json()["message"]

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_update_webhook_inputs_partial_update_preserves_other_required_fields(self, mock_create_webhook):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        mock_create_webhook.return_value = self._webhook_result(extra_inputs={"signing_secret": "whsec_initial"})
        self._create_hog_function_template()
        source = self._create_stripe_source()
        self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)
        self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/")

        # Inject a second required webhook field into the source config so we can test
        # that a partial update which omits one required field is accepted while still
        # preserving the existing value on the HogFunction.
        from products.warehouse_sources.backend.facade.types import ExternalDataSourceType

        original_source = SourceRegistry.get_source(ExternalDataSourceType("Stripe"))
        original_config = original_source.get_source_config
        extra_field = SourceFieldInputConfig(
            name="extra_required",
            label="Extra required",
            type=SourceFieldInputConfigType.TEXT,
            required=True,
            placeholder="",
            secret=False,
        )
        patched_config = original_config.model_copy(
            update={"webhookFields": [*(original_config.webhookFields or []), extra_field]}
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_source_config",
            new_callable=PropertyMock,
            return_value=patched_config,
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
                data={"inputs": {"signing_secret": "whsec_rotated"}},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["success"] is True

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")
        assert hog_function.encrypted_inputs is not None
        assert hog_function.encrypted_inputs["signing_secret"]["value"] == "whsec_rotated"

    def test_update_webhook_inputs_rejects_non_webhook_source(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            job_inputs={"host": "localhost"},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": "whsec_test"}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not support webhooks" in response.json()["message"]

    def test_update_webhook_inputs_rejects_empty_payload(self):
        source = self._create_stripe_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "No inputs provided" in response.json()["message"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.webhook_inputs_updated"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_update_webhook_inputs_rotates_secret_without_webhook_schemas(
        self, mock_create_webhook, mock_inputs_updated
    ):
        # Regression for Zendesk 57818: the signing secret is a source-level credential
        # stored on the HogFunction inputs, not per-schema. A source can legitimately
        # have zero schemas on webhook sync (e.g. Stripe with all schemas on incremental
        # polling) and still need its signing secret rotated to keep the existing
        # webhook hog function authenticating deliveries.
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        mock_create_webhook.return_value = self._webhook_result()
        mock_inputs_updated.return_value = (True, None)

        self._create_hog_function_template()
        source = self._create_stripe_source()
        schema = self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)
        self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/")

        schema.sync_type = ExternalDataSchema.SyncType.INCREMENTAL
        schema.save(update_fields=["sync_type"])

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_webhook_inputs/",
            data={"inputs": {"signing_secret": "whsec_rotated"}},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["success"] is True

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")
        assert hog_function.encrypted_inputs is not None
        assert hog_function.encrypted_inputs["signing_secret"]["value"] == "whsec_rotated"
        mock_inputs_updated.assert_called_once()

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    def test_create_webhook_maps_all_webhook_schemas(self, mock_create_webhook):
        """Regression: creating a source with multiple webhook tables then hitting the
        create_webhook endpoint must populate schema_mapping for every webhook schema.
        Webhook schemas have sync_type='webhook' (not 'incremental')."""
        mock_create_webhook.return_value = self._webhook_result()
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction
        from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
            RESOURCE_TO_STRIPE_OBJECT_TYPE,
        )

        self._create_hog_function_template()
        source = self._create_stripe_source()
        customer_schema = self._create_webhook_schema(source, STRIPE_CUSTOMER_RESOURCE_NAME)
        charge_schema = self._create_webhook_schema(source, STRIPE_CHARGE_RESOURCE_NAME)
        invoice_schema = self._create_webhook_schema(source, STRIPE_INVOICE_RESOURCE_NAME)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/create_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["success"] is True

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook")
        assert hog_function.inputs is not None

        schema_mapping = hog_function.inputs["schema_mapping"]["value"]
        assert schema_mapping[RESOURCE_TO_STRIPE_OBJECT_TYPE[STRIPE_CUSTOMER_RESOURCE_NAME]] == str(customer_schema.id)
        assert schema_mapping[RESOURCE_TO_STRIPE_OBJECT_TYPE[STRIPE_CHARGE_RESOURCE_NAME]] == str(charge_schema.id)
        assert schema_mapping[RESOURCE_TO_STRIPE_OBJECT_TYPE[STRIPE_INVOICE_RESOURCE_NAME]] == str(invoice_schema.id)
        assert len(schema_mapping) == 3

        assert hog_function.inputs["source_id"]["value"] == str(source.pk)


class TestExternalDataSourceJobInputsValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("json_encoded_string", json.dumps({"auth_method": {"selection": "api_key"}})),
            ("plain_string", "not-an-object"),
            ("empty_string", ""),
            ("list", [{"auth_method": {"selection": "api_key"}}]),
            ("number", 1),
            ("boolean", True),
            ("null", None),
        ]
    )
    def test_rejects_non_object(self, _name: str, job_inputs: Any):
        with self.assertRaisesMessage(ValidationError, "Must be an object."):
            ExternalDataSourceSerializers().validate_job_inputs(job_inputs)

    @parameterized.expand([("empty", {}), ("populated", {"auth_method": {"selection": "api_key"}})])
    def test_accepts_object(self, _name: str, job_inputs: dict[str, Any]):
        assert ExternalDataSourceSerializers().validate_job_inputs(job_inputs) == job_inputs


class TestSensitiveFieldClassification(SimpleTestCase):
    def test_classifies_password_fields_as_sensitive(self):
        fields: list[FieldType] = [
            SourceFieldInputConfig(
                name="host",
                label="Host",
                placeholder="",
                required=True,
                type=SourceFieldInputConfigType.TEXT,
                secret=False,
            ),
            SourceFieldInputConfig(
                name="password",
                label="Password",
                placeholder="",
                required=True,
                type=SourceFieldInputConfigType.PASSWORD,
                secret=True,
            ),
        ]
        split = get_nonsensitive_and_sensitive_field_names(fields)
        assert "host" in split.nonsensitive
        assert "password" in split.sensitive
        assert "password" not in split.nonsensitive
        assert "host" not in split.sensitive

    def test_classifies_file_upload_as_sensitive(self):
        fields: list[FieldType] = [
            SourceFieldFileUploadConfig(
                name="key_file",
                label="Key file",
                required=True,
                fileFormat=SourceFieldFileUploadJsonFormatConfig(keys=["project_id", "private_key"]),
            ),
        ]
        split = get_nonsensitive_and_sensitive_field_names(fields)
        assert "key_file" in split.sensitive
        assert "key_file" not in split.nonsensitive

    def test_classifies_select_with_nested_password(self):
        fields: list[FieldType] = [
            SourceFieldSelectConfig(
                name="auth_type",
                label="Auth",
                required=True,
                defaultValue="password",
                options=[
                    SourceFieldSelectConfigOption(
                        label="Password",
                        value="password",
                        fields=[
                            SourceFieldInputConfig(
                                name="user",
                                label="User",
                                placeholder="",
                                required=True,
                                type=SourceFieldInputConfigType.TEXT,
                                secret=False,
                            ),
                            SourceFieldInputConfig(
                                name="password",
                                label="Password",
                                placeholder="",
                                required=True,
                                type=SourceFieldInputConfigType.PASSWORD,
                                secret=True,
                            ),
                        ],
                    ),
                ],
            ),
        ]
        split = get_nonsensitive_and_sensitive_field_names(fields)
        assert "auth_type" in split.nonsensitive
        assert "user" in split.nonsensitive
        assert "password" in split.sensitive

    def test_classifies_ssh_tunnel_nested_fields(self):
        fields: list[FieldType] = [SourceFieldSSHTunnelConfig(name="ssh_tunnel", label="SSH Tunnel")]
        split = get_nonsensitive_and_sensitive_field_names(fields)
        assert "ssh_tunnel" in split.nonsensitive
        assert "host" in split.nonsensitive
        assert "port" in split.nonsensitive
        assert "username" in split.nonsensitive
        assert "auth" in split.nonsensitive
        assert "auth_type" in split.nonsensitive
        assert "password" in split.sensitive
        assert "passphrase" in split.sensitive
        assert "private_key" in split.sensitive

    def test_classifies_secret_flag_as_sensitive_regardless_of_type(self):
        fields: list[FieldType] = [
            SourceFieldInputConfig(
                name="client_private_key",
                label="Client private key",
                placeholder="",
                required=True,
                type=SourceFieldInputConfigType.TEXTAREA,
                secret=True,
            ),
            SourceFieldInputConfig(
                name="namespace",
                label="Namespace",
                placeholder="",
                required=True,
                type=SourceFieldInputConfigType.TEXT,
                secret=False,
            ),
        ]
        split = get_nonsensitive_and_sensitive_field_names(fields)
        assert "client_private_key" in split.sensitive
        assert "client_private_key" not in split.nonsensitive
        assert "namespace" in split.nonsensitive
        assert "namespace" not in split.sensitive

    def test_strip_sensitive_from_dict_basic(self):
        data = {"host": "localhost", "password": "secret", "unknown_key": "val"}
        result = strip_sensitive_from_dict(data, nonsensitive={"host"}, sensitive={"password"})
        assert result == {"host": "localhost"}

    def test_strip_sensitive_from_dict_recursive(self):
        data = {
            "ssh_tunnel": {
                "enabled": True,
                "host": "bastion.example.com",
                "port": 22,
                "auth": {
                    "selection": "password",
                    "username": "ubuntu",
                    "password": "secret",
                    "private_key": "-----BEGIN-----",
                },
            },
        }
        nonsensitive = {"ssh_tunnel", "host", "port", "username", "auth"}
        sensitive = {"password", "private_key", "passphrase"}
        result = strip_sensitive_from_dict(data, nonsensitive, sensitive)

        assert result["ssh_tunnel"]["enabled"] is True
        assert result["ssh_tunnel"]["host"] == "bastion.example.com"
        assert result["ssh_tunnel"]["port"] == 22
        assert result["ssh_tunnel"]["auth"]["selection"] == "password"
        assert result["ssh_tunnel"]["auth"]["username"] == "ubuntu"
        assert "password" not in result["ssh_tunnel"]["auth"]
        assert "private_key" not in result["ssh_tunnel"]["auth"]

    def test_hyphenated_field_names_include_underscore_variant(self):
        """Fields with hyphens (e.g. "temporary-dataset") should also match the
        snake_case variant ("temporary_dataset") produced by dataclasses.asdict()."""
        fields: list[FieldType] = [
            SourceFieldSwitchGroupConfig(
                name="temporary-dataset",
                label="Temporary dataset",
                default=False,
                fields=cast(
                    list[FieldType],
                    [
                        SourceFieldInputConfig(
                            name="temporary_dataset_id",
                            label="Dataset ID",
                            placeholder="",
                            required=True,
                            type=SourceFieldInputConfigType.TEXT,
                            secret=False,
                        ),
                    ],
                ),
            ),
        ]
        split = get_nonsensitive_and_sensitive_field_names(fields)
        assert "temporary-dataset" in split.nonsensitive
        assert "temporary_dataset" in split.nonsensitive

    def test_strip_preserves_aliased_switch_group_from_to_dict(self):
        """job_inputs persisted via to_dict() uses snake_case keys even when
        the source field name uses hyphens. The strip function must keep these."""
        fields: list[FieldType] = [
            SourceFieldInputConfig(
                name="dataset_id",
                label="Dataset ID",
                placeholder="",
                required=True,
                type=SourceFieldInputConfigType.TEXT,
                secret=False,
            ),
            SourceFieldSwitchGroupConfig(
                name="temporary-dataset",
                label="Temporary dataset",
                default=False,
                fields=cast(
                    list[FieldType],
                    [
                        SourceFieldInputConfig(
                            name="temporary_dataset_id",
                            label="Dataset ID",
                            placeholder="",
                            required=True,
                            type=SourceFieldInputConfigType.TEXT,
                            secret=False,
                        ),
                    ],
                ),
            ),
        ]
        split = get_nonsensitive_and_sensitive_field_names(fields)

        # Simulate job_inputs as persisted by dataclasses.asdict() (snake_case keys)
        persisted_data = {
            "dataset_id": "my-dataset",
            "temporary_dataset": {
                "enabled": True,
                "temporary_dataset_id": "tmp-dataset",
            },
        }
        result = strip_sensitive_from_dict(persisted_data, split.nonsensitive, split.sensitive)
        assert "temporary_dataset" in result
        assert result["temporary_dataset"]["enabled"] is True
        assert result["temporary_dataset"]["temporary_dataset_id"] == "tmp-dataset"

    def test_restore_prefers_the_declared_name_when_both_spellings_are_stored(self):
        fields: list[FieldType] = [
            SourceFieldSwitchGroupConfig(
                name="temporary-dataset",
                label="Temporary dataset",
                default=False,
                fields=cast(
                    list[FieldType],
                    [
                        SourceFieldInputConfig(
                            name="temporary_dataset_id",
                            label="Dataset ID",
                            placeholder="",
                            required=True,
                            type=SourceFieldInputConfigType.TEXT,
                            secret=False,
                        ),
                    ],
                ),
            ),
        ]
        declared = get_declared_field_names(fields)

        result = restore_declared_field_names(
            {
                "temporary-dataset": {"temporary_dataset_id": "declared"},
                "temporary_dataset": {"temporary_dataset_id": "persisted"},
            },
            declared.hyphenated,
        )

        assert result["temporary-dataset"]["temporary_dataset_id"] == "declared"
        assert "temporary_dataset" not in result


class TestWebhookInfo(APIBaseTest):
    def _create_stripe_source(self, job_inputs=None) -> ExternalDataSource:
        if job_inputs is None:
            job_inputs = {"stripe_secret_key": "sk_test_123"}
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs=job_inputs,
        )

    def _create_postgres_source(self) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            job_inputs={"host": "localhost"},
        )

    def _create_hog_function(self, source: ExternalDataSource, enabled: bool = True):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        return HogFunction.objects.create(
            team=self.team,
            name="Stripe warehouse source webhook",
            type="warehouse_source_webhook",
            hog="// test",
            enabled=enabled,
            inputs_schema=[
                {"type": "string", "key": "source_id", "label": "Source ID", "required": True, "secret": False},
                {"type": "json", "key": "schema_mapping", "label": "Schema mapping", "required": True, "secret": False},
            ],
            inputs={
                "source_id": {"value": str(source.pk)},
                "schema_mapping": {"value": {"customer": "schema-id-1", "charge": "schema-id-2"}},
            },
        )

    def test_webhook_info_non_webhook_source(self):
        source = self._create_postgres_source()

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["supports_webhooks"] is False

    def test_webhook_info_no_hog_function(self):
        source = self._create_stripe_source()

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["supports_webhooks"] is True
        assert data["exists"] is False

    def test_webhook_info_reads_external_status_through_the_executor(self):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        executor = create_autospec(ConnectorExecutor, instance=True)
        executor.webhook_get_info.return_value = ExternalWebhookInfo(exists=True, status="enabled")
        source = self._create_stripe_source()
        hog_function = self._create_hog_function(source)

        with patch(f"{_VIEWS}.webhook_setup.get_executor", return_value=executor) as mock_get_executor:
            response = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["external_status"]["status"] == "enabled"
        mock_get_executor.assert_called_once_with(self.team.pk)
        executor.webhook_get_info.assert_called_once_with(
            "Stripe",
            ANY,
            self.team.pk,
            get_webhook_url(str(hog_function.id)),
            api_version=ANY,
        )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_with_hog_function(self, mock_get_info):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        mock_get_info.return_value = ExternalWebhookInfo(
            exists=True,
            url="https://webhooks.us.posthog.com/public/webhooks/dwh/test-id",
            status="enabled",
            enabled_events=["charge.created", "charge.updated"],
            description="PostHog data warehouse webhook",
        )

        source = self._create_stripe_source()
        hog_function = self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["supports_webhooks"] is True
        assert data["exists"] is True
        assert data["hog_function"]["id"] == str(hog_function.id)
        assert data["hog_function"]["enabled"] is True
        assert data["webhook_url"] is not None
        assert data["schema_mapping"] == {"customer": "schema-id-1", "charge": "schema-id-2"}
        assert data["external_status"]["exists"] is True
        assert data["external_status"]["status"] == "enabled"
        assert data["external_status"]["enabled_events"] == ["charge.created", "charge.updated"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_surfaces_read_failure(self, mock_get_info):
        mock_get_info.side_effect = Exception("cannot read webhook endpoint: sk_test_secret leaked here")

        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["exists"] is True
        assert data["external_status"] is not None
        assert data["external_status"]["exists"] is False
        assert data["external_status"]["error"]
        assert "sk_test_secret" not in data["external_status"]["error"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_desired_webhook_events"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_reports_missing_events(self, mock_get_info, mock_desired):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        mock_get_info.return_value = ExternalWebhookInfo(
            exists=True,
            status="enabled",
            enabled_events=["charge.created"],
        )
        mock_desired.return_value = ["charge.created", "customer.created", "customer.updated"]

        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["missing_events"] == ["customer.created", "customer.updated"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_desired_webhook_events"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_no_missing_events_when_in_sync(self, mock_get_info, mock_desired):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        mock_get_info.return_value = ExternalWebhookInfo(
            exists=True,
            status="enabled",
            enabled_events=["charge.created", "customer.created"],
        )
        mock_desired.return_value = ["charge.created", "customer.created"]

        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["missing_events"] == []

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_desired_webhook_events"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_wildcard_endpoint_has_no_missing_events(self, mock_get_info, mock_desired):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        mock_get_info.return_value = ExternalWebhookInfo(exists=True, status="enabled", enabled_events=["*"])
        mock_desired.return_value = ["charge.created", "customer.created"]

        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["missing_events"] == []

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_external_not_found(self, mock_get_info):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        mock_get_info.return_value = ExternalWebhookInfo(exists=False)

        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["exists"] is True
        assert data["external_status"]["exists"] is False

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info"
    )
    def test_webhook_info_external_error(self, mock_get_info):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import ExternalWebhookInfo

        mock_get_info.return_value = ExternalWebhookInfo(
            exists=False,
            error="Your Stripe API key doesn't have permission to read webhooks.",
        )

        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["exists"] is True
        assert data["external_status"]["error"] is not None

    def test_webhook_info_source_returns_none(self):
        """When a source doesn't implement get_external_webhook_info, external_status should be null."""
        source = self._create_stripe_source()
        self._create_hog_function(source)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info",
            return_value=None,
        ):
            response = self.client.get(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/"
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["exists"] is True
        assert data["external_status"] is None

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info",
        return_value=None,
    )
    def test_webhook_info_masks_set_secret_input(self, _mock_info):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        source = self._create_stripe_source()
        hog_function = self._create_hog_function(source)
        hog_function.inputs_schema = [
            *hog_function.inputs_schema,
            {"type": "string", "key": "signing_secret", "label": "Signing secret", "required": True, "secret": True},
        ]
        hog_function.encrypted_inputs = {"signing_secret": {"value": "whsec_existing"}}
        hog_function.save()
        # Sanity check the model routed the secret correctly.
        hog_function.refresh_from_db()
        assert (
            HogFunction.objects.get(pk=hog_function.pk).encrypted_inputs["signing_secret"]["value"] == "whsec_existing"
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["inputs"] == {"signing_secret": {"secret": True}}

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_external_webhook_info",
        return_value=None,
    )
    def test_webhook_info_omits_unset_inputs(self, _mock_info):
        source = self._create_stripe_source()
        self._create_hog_function(source)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/webhook_info/")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["inputs"] == {}


class TestDeleteWebhook(APIBaseTest):
    def _create_stripe_source(self, job_inputs=None) -> ExternalDataSource:
        if job_inputs is None:
            job_inputs = {"stripe_secret_key": "sk_test_123"}
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs=job_inputs,
        )

    def _create_hog_function(self, source: ExternalDataSource, enabled: bool = True):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        return HogFunction.objects.create(
            team=self.team,
            name="Stripe warehouse source webhook",
            type="warehouse_source_webhook",
            hog="// test",
            enabled=enabled,
            inputs_schema=[
                {"type": "string", "key": "source_id", "label": "Source ID", "required": True, "secret": False},
                {"type": "json", "key": "schema_mapping", "label": "Schema mapping", "required": True, "secret": False},
            ],
            inputs={
                "source_id": {"value": str(source.pk)},
                "schema_mapping": {"value": {"customer": "schema-id-1"}},
            },
        )

    def _create_incremental_schema(self, source: ExternalDataSource, name: str) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name=name,
            team_id=self.team.pk,
            source=source,
            sync_type="incremental",
            should_sync=True,
        )

    def _create_webhook_schema(self, source: ExternalDataSource, name: str) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name=name,
            team_id=self.team.pk,
            source=source,
            sync_type="webhook",
            should_sync=True,
        )

    def _create_full_refresh_schema(self, source: ExternalDataSource, name: str) -> ExternalDataSchema:
        return ExternalDataSchema.objects.create(
            name=name,
            team_id=self.team.pk,
            source=source,
            sync_type="full_refresh",
            should_sync=True,
        )

    def test_delete_webhook_goes_through_the_executor(self):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookDeletionResult

        executor = create_autospec(ConnectorExecutor, instance=True)
        executor.webhook_delete.return_value = WebhookDeletionResult(success=True)
        source = self._create_stripe_source()
        hog_function = self._create_hog_function(source)

        with patch(f"{_VIEWS}.webhook_setup.get_executor", return_value=executor) as mock_get_executor:
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["external_deleted"] is True
        mock_get_executor.assert_called_once_with(self.team.pk)
        executor.webhook_delete.assert_called_once_with(
            "Stripe", ANY, self.team.pk, get_webhook_url(str(hog_function.id)), api_version=ANY
        )

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.delete_webhook")
    def test_delete_webhook_success(self, mock_delete_webhook):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookDeletionResult

        mock_delete_webhook.return_value = WebhookDeletionResult(success=True)

        source = self._create_stripe_source()
        self._create_full_refresh_schema(source, "Customers")
        hog_function = self._create_hog_function(source)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["external_deleted"] is True
        assert data["error"] is None

        hog_function.refresh_from_db()
        assert hog_function.deleted is True
        assert hog_function.enabled is False

    def test_delete_webhook_blocked_by_webhook_schemas(self):
        source = self._create_stripe_source()
        self._create_webhook_schema(source, "Customers")
        self._create_hog_function(source)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "webhook sync" in response.json()["message"]
        assert "Customers" in response.json()["message"]

    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.delete_webhook")
    def test_delete_webhook_external_fails_still_deletes_hog_function(self, mock_delete_webhook):
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookDeletionResult

        mock_delete_webhook.return_value = WebhookDeletionResult(success=False, error="Permission denied")

        source = self._create_stripe_source()
        self._create_full_refresh_schema(source, "Customers")
        hog_function = self._create_hog_function(source)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["external_deleted"] is False
        assert data["error"] == "Permission denied"

        hog_function.refresh_from_db()
        assert hog_function.deleted is True
        assert hog_function.enabled is False

    def test_delete_webhook_no_hog_function(self):
        source = self._create_stripe_source()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["external_deleted"] is False

    def test_delete_webhook_non_webhook_source(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            job_inputs={"host": "localhost"},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not support webhooks" in response.json()["message"]

    def test_delete_webhook_no_job_inputs_still_cleans_up_hog_function(self):
        source = self._create_stripe_source(job_inputs={})
        hog_function = self._create_hog_function(source)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/delete_webhook/"
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["success"] is True
        assert data["external_deleted"] is False

        hog_function.refresh_from_db()
        assert hog_function.deleted is True
        assert hog_function.enabled is False


class TestDestroySourceCleansUpWebhook(APIBaseTest):
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.delete_webhook")
    def test_destroy_source_deletes_webhook_and_hog_function(self, mock_delete_webhook):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction
        from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import WebhookDeletionResult

        mock_delete_webhook.return_value = WebhookDeletionResult(success=True)

        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        hog_function = HogFunction.objects.create(
            team=self.team,
            name="Stripe warehouse source webhook",
            type="warehouse_source_webhook",
            hog="// test",
            enabled=True,
            inputs_schema=[
                {"type": "string", "key": "source_id", "label": "Source ID", "required": True, "secret": False},
            ],
            inputs={"source_id": {"value": str(source.pk)}},
        )

        response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204
        assert ExternalDataSource.objects.filter(pk=source.pk, deleted=True).exists()

        hog_function.refresh_from_db()
        assert hog_function.deleted is True
        assert hog_function.enabled is False
        mock_delete_webhook.assert_called_once()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.delete_webhook",
        side_effect=Exception("Stripe API error"),
    )
    def test_destroy_source_continues_if_webhook_cleanup_fails(self, _mock_delete_webhook, mock_capture_exception):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        HogFunction.objects.create(
            team=self.team,
            name="Stripe warehouse source webhook",
            type="warehouse_source_webhook",
            hog="// test",
            enabled=True,
            inputs_schema=[
                {"type": "string", "key": "source_id", "label": "Source ID", "required": True, "secret": False},
            ],
            inputs={"source_id": {"value": str(source.pk)}},
        )

        response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204
        assert ExternalDataSource.objects.filter(pk=source.pk, deleted=True).exists()
        assert mock_capture_exception.called


class TestDestroySourceCleansUpCompanionTables(APIBaseTest):
    def test_destroy_source_deletes_companion_cdc_tables(self):
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )

        main_table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name="test_orders",
            external_data_source_id=source.pk,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/main",
        )
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            table=main_table,
        )

        # Companion _cdc table — linked to source but NOT to schema.table
        companion_table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name="test_orders_cdc",
            external_data_source_id=source.pk,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/cdc",
        )

        # Unrelated table from another source — should NOT be deleted
        other_source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_456"},
        )
        unrelated_table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name="other_table",
            external_data_source_id=other_source.pk,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/other",
        )

        response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204

        # Main table soft-deleted via schema.table
        main_table.refresh_from_db()
        assert main_table.deleted is True

        # Schema soft-deleted
        schema.refresh_from_db()
        assert schema.deleted is True

        # Companion _cdc table soft-deleted by the companion cleanup query
        companion_table.refresh_from_db()
        assert companion_table.deleted is True

        # Unrelated table NOT deleted
        unrelated_table.refresh_from_db()
        assert unrelated_table.deleted is False

    def _create_source_mid_first_sync(self) -> tuple[ExternalDataSource, ExternalDataSchema, DataWarehouseTable]:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        # A first sync creates the table before it links the schema to it.
        schema = ExternalDataSchema.objects.create(name="orders", team_id=self.team.pk, source_id=source.pk)
        unlinked_table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name="test_orders",
            external_data_source_id=source.pk,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/main",
        )
        return source, schema, unlinked_table

    def test_destroy_locks_tables_before_schemas(self):
        source, schema, unlinked_table = self._create_source_mid_first_sync()

        with CaptureQueriesContext(connection) as queries:
            response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204
        statements = [query["sql"] for query in queries.captured_queries]

        def first_index(predicate: t.Callable[[str], bool]) -> int:
            return next((i for i, sql in enumerate(statements) if predicate(sql)), len(statements))

        table_lock = first_index(lambda sql: "FOR UPDATE" in sql and 'FROM "posthog_datawarehousetable"' in sql)
        schema_write = first_index(
            lambda sql: (
                sql.startswith('UPDATE "posthog_externaldataschema"')
                or ("FOR UPDATE" in sql and 'FROM "posthog_externaldataschema"' in sql)
            )
        )
        # The sync locks the table and then writes the schema row, so the other order deadlocks.
        assert table_lock < schema_write

        schema.refresh_from_db()
        unlinked_table.refresh_from_db()
        assert schema.deleted is True
        assert unlinked_table.deleted is True

    def test_destroy_cleans_up_a_table_the_sync_linked_while_destroy_waited(self):
        source, schema, synced_table = self._create_source_mid_first_sync()
        join = DataWarehouseJoin.objects.create(
            team=self.team,
            source_table_name=synced_table.name,
            source_table_key="id",
            joining_table_name="persons",
            joining_table_key="id",
            field_name="persons",
        )
        real_assert_can_write_schemas = ExternalDataSourceViewSet._assert_can_write_schemas
        checks = 0

        def link_table_after_destroy_read_schemas(viewset: Any, schemas: Any) -> None:
            nonlocal checks
            checks += 1
            if checks == 1:
                ExternalDataSchema.objects.filter(pk=schema.pk).update(table=synced_table)
            real_assert_can_write_schemas(viewset, schemas)

        with patch.object(
            ExternalDataSourceViewSet,
            "_assert_can_write_schemas",
            autospec=True,
            side_effect=link_table_after_destroy_read_schemas,
        ):
            response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == 204
        schema.refresh_from_db()
        synced_table.refresh_from_db()
        join.refresh_from_db()
        assert (schema.deleted, schema.table_id) == (True, None)
        assert synced_table.deleted is True
        assert synced_table.deleted_at is not None
        assert join.deleted is True

    @parameterized.expand(
        [
            ("deadlock_once_is_retried", psycopg.errors.DeadlockDetected, 1, 204),
            ("deadlock_twice_fails", psycopg.errors.DeadlockDetected, 2, 500),
            ("other_operational_error_is_not_retried", psycopg.errors.LockNotAvailable, 1, 500),
        ]
    )
    def test_destroy_retries_once_on_deadlock(
        self, _name: str, cause: type[psycopg.Error], failures: int, expected_status: int
    ):
        source, schema, unlinked_table = self._create_source_mid_first_sync()
        real_soft_delete = ExternalDataSource.soft_delete
        attempts = 0

        def soft_delete_hitting_lock_error(source_instance: ExternalDataSource) -> None:
            nonlocal attempts
            attempts += 1
            if attempts <= failures:
                raise OperationalError("lock error") from cause("lock error")
            real_soft_delete(source_instance)

        self.client.raise_request_exception = False
        with patch.object(ExternalDataSource, "soft_delete", autospec=True, side_effect=soft_delete_hitting_lock_error):
            response = self.client.delete(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}")

        assert response.status_code == expected_status
        source.refresh_from_db()
        schema.refresh_from_db()
        unlinked_table.refresh_from_db()
        expect_deleted = expected_status == 204
        assert (source.deleted, schema.deleted, unlinked_table.deleted) == (expect_deleted,) * 3


class TestExternalDataSourceCreateSerializerValidation(APIBaseTest):
    @parameterized.expand(
        [
            ("missing_source_type", {"payload": {"host": "localhost"}}),
            ("missing_payload", {"source_type": "Postgres"}),
            ("invalid_source_type", {"source_type": "InvalidType", "payload": {"host": "localhost"}}),
        ]
    )
    def test_create_rejects_invalid_input(self, _name: str, data: dict) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data,
            format="json",
        )
        assert response.status_code == 400


def _make_postgres_source(
    team_id: int,
    user,
    *,
    cdc_enabled: bool = False,
    management_mode: str = "posthog",
    slot_name: str = "posthog_slot",
    pub_name: str = "posthog_pub",
    extra_job_inputs: dict | None = None,
    source_type: str = "Postgres",
) -> ExternalDataSource:
    job_inputs: dict[str, t.Any] = {
        "host": "localhost",
        "port": 5432,
        "database": "app",
        "user": "user",
        "password": "pass",
        "schema": "public",
    }
    if cdc_enabled:
        job_inputs.update(
            {
                "cdc_enabled": True,
                "cdc_management_mode": management_mode,
                "cdc_slot_name": slot_name,
                "cdc_publication_name": pub_name,
                "cdc_auto_drop_slot": True,
                "cdc_lag_warning_threshold_mb": 512,
                "cdc_lag_critical_threshold_mb": 2048,
                "cdc_consistent_point": "0/12345",
            }
        )
    if extra_job_inputs:
        job_inputs.update(extra_job_inputs)
    return ExternalDataSource.objects.create(
        team_id=team_id,
        source_id=str(uuid.uuid4()),
        connection_id=str(uuid.uuid4()),
        destination_id=str(uuid.uuid4()),
        source_type=source_type,
        created_by=user,
        prefix="pg_",
        job_inputs=job_inputs,
    )


class TestCheckCDCPrerequisitesForSource(APIBaseTest):
    def test_rejects_source_type_without_cdc_support(self) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 400
        assert "CDC is not supported" in response.json()["message"]

    def test_rejects_invalid_management_mode(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
            data={"cdc_management_mode": "nonsense"},
            format="json",
        )
        assert response.status_code == 400
        assert "cdc_management_mode" in response.json()["message"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    def test_uses_stored_credentials_not_client_payload(self, mock_validate) -> None:
        # The whole point of this endpoint: the client never sends the password (it's
        # stripped from API responses), so prereqs must validate against the stored source.
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json() == {"valid": True, "errors": []}
        # The adapter was handed the stored source's connection config, not a client-supplied one.
        called_target = mock_validate.call_args.args[0]
        assert called_target.source_id == str(source.pk)
        assert called_target.config.password == "pass"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=["wal_level must be 'logical'"],
    )
    def test_returns_errors_when_prereqs_fail(self, _mock_validate) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["valid"] is False
        assert body["errors"] == ["wal_level must be 'logical'"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    def test_forwards_self_managed_publication_name(self, mock_validate) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
            data={"cdc_management_mode": "self_managed", "cdc_publication_name": "customer_pub"},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert mock_validate.call_args.kwargs["setup"]["cdc_publication_name"] == "customer_pub"
        assert mock_validate.call_args.kwargs["management_mode"] == "self_managed"

    @parameterized.expand(
        [
            (
                "ssl_required_error",
                SSLRequiredError("SSL/TLS connection is required but your database does not support it."),
            ),
            (
                "operational_error",
                psycopg.OperationalError(
                    'connection failed: connection to server at "127.0.0.1", port 5434 failed: '
                    "server does not support SSL, but SSL was required"
                ),
            ),
            ("ssh_tunnel_error", BaseSSHTunnelForwarderError("Could not establish session to SSH gateway")),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    def test_connection_failure_returns_400_without_capture(self, _name, exc, mock_capture) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        with patch.object(PostgresCDCAdapter, "validate_prerequisites", side_effect=exc):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
                data={"cdc_management_mode": "posthog"},
                format="json",
            )
        assert response.status_code == 400
        assert "Could not connect to source" in response.json()["message"]
        # User/upstream connection failures must not pollute error tracking.
        mock_capture.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch.object(PostgresCDCAdapter, "validate_prerequisites", side_effect=ValueError("unexpected bug"))
    def test_unexpected_error_is_still_captured(self, _mock_validate, mock_capture) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/check_cdc_prerequisites_for_source/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 400
        mock_capture.assert_called_once()


class TestCheckCDCPrerequisitesWizard(APIBaseTest):
    """The detail=False wizard endpoint validates a client-supplied Postgres config before the
    source exists. Connecting to a user's database is expected to fail on bad creds/host/tunnel,
    so those connection errors should surface as a 400 without being captured to error tracking."""

    BASE_PAYLOAD = {
        "source_type": "Postgres",
        "host": "db.example.com",
        "port": 5432,
        "database": "postgres",
        "user": "postgres",
        "password": "password",
        "cdc_management_mode": "posthog",
        "tables": ["public.users"],
    }

    def _post(self, **overrides):
        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/check_cdc_prerequisites/",
            data={**self.BASE_PAYLOAD, **overrides},
            format="json",
        )

    @parameterized.expand(
        [
            (
                "operational_error",
                psycopg.OperationalError(
                    'connection failed: connection to server at "127.0.0.1", port 46377 failed: '
                    "server closed the connection unexpectedly"
                ),
            ),
            ("ssh_tunnel_error", BaseSSHTunnelForwarderError("Could not establish session to SSH gateway")),
            ("ssl_required_error", SSLRequiredError("SSL/TLS is required but not supported by the server")),
            # The host policy's own lookup answered "try again" while probing the source. Nothing is
            # wrong with the source and a fresh attempt recovers, so it must not be captured either.
            ("temporary_host_resolution_error", TemporaryHostResolutionError("db.example.com")),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    def test_connection_failure_returns_400_without_capture(
        self, _name, exc, _mock_ssh, _mock_host, mock_capture
    ) -> None:
        with patch.object(PostgresSource, "check_cdc_prerequisites", side_effect=exc):
            response = self._post()
        assert response.status_code == 400, response.content
        assert "Could not connect to Postgres to check prerequisites" in response.json()["message"]
        # User/upstream connection failures must not pollute error tracking.
        mock_capture.assert_not_called()

    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    @patch.object(PostgresSource, "check_cdc_prerequisites", return_value=[])
    def test_supabase_source_type_is_accepted(self, _mock_prereqs, _mock_ssh, _mock_host) -> None:
        # Supabase is Postgres on the wire — the prereq endpoint must not reject it by source type.
        response = self._post(source_type="Supabase")
        assert response.status_code == 200, response.content
        assert response.json() == {"valid": True, "errors": []}

    @parameterized.expand(
        [
            ("blank_slot", {"cdc_slot_name": ""}),
            ("blank_publication", {"cdc_publication_name": ""}),
            ("null_names", {"cdc_slot_name": None, "cdc_publication_name": None}),
        ]
    )
    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    @patch.object(PostgresSource, "check_cdc_prerequisites", return_value=[])
    def test_blank_optional_cdc_names_are_accepted(self, _name, names, _mock_prereqs, _mock_ssh, _mock_host) -> None:
        response = self._post(**names)
        assert response.status_code == 200, response.content

    def test_unsupported_source_type_is_rejected(self) -> None:
        response = self._post(source_type="Stripe")
        assert response.status_code == 400
        assert response.json()["code"] == "cdc_unsupported_source_type"

    @parameterized.expand(
        [
            ("stripe", "Stripe"),
            ("unknown_type", "NotARealSource"),
        ]
    )
    def test_non_cdc_source_type_returns_coded_error_naming_supported_types(self, _name, source_type) -> None:
        response = self._post(source_type=source_type)
        assert response.status_code == 400
        body = response.json()
        assert body["code"] == "cdc_unsupported_source_type"
        assert source_type in body["message"]
        assert "Postgres" in body["message"]

    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    @patch.object(PostgresSource, "check_cdc_prerequisites", return_value=["wal_level must be logical"])
    def test_full_payload_is_read_from_payload_field(self, mock_prereqs, _mock_ssh, _mock_host) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/check_cdc_prerequisites/",
            data={
                "source_type": "Postgres",
                "payload": {
                    "host": "payload-host.example.com",
                    "port": 5432,
                    "database": "postgres",
                    "user": "postgres",
                    "password": "password",
                    "schema": "public",
                },
                "cdc_management_mode": "self_managed",
                "tables": ["public.users"],
            },
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json() == {"valid": False, "errors": ["wal_level must be logical"]}
        assert mock_prereqs.call_args.args[0].host == "payload-host.example.com"
        assert mock_prereqs.call_args.kwargs["management_mode"] == "self_managed"
        assert mock_prereqs.call_args.kwargs["tables"] == ["public.users"]

    @parameterized.expand(
        [
            ("missing_host", {"port": 5432, "database": "postgres", "user": "postgres", "password": "password"}),
            ("empty_payload", {}),
        ]
    )
    def test_incomplete_payload_returns_invalid_config_with_next_step(self, _name, payload) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/check_cdc_prerequisites/",
            data={"source_type": "Postgres", "payload": payload},
            format="json",
        )
        assert response.status_code == 400
        body = response.json()
        assert body["code"] == "invalid_config"
        assert "host" in body["message"]
        assert "external-data-sources-wizard" in body["message"]

    def _store_postgres_credential(self, **kwargs) -> PendingSourceCredential:
        kwargs.setdefault("created_by", self.user)
        return PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type="Postgres",
            payload={
                "host": "stored-host.example.com",
                "port": 5432,
                "database": "postgres",
                "user": "postgres",
                "password": "stored-secret-value",
            },
            **kwargs,
        )

    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    @patch.object(PostgresSource, "check_cdc_prerequisites", return_value=[])
    def test_stored_credential_is_resolved_and_not_consumed(self, mock_prereqs, _mock_ssh, _mock_host) -> None:
        credential = self._store_postgres_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/check_cdc_prerequisites/",
            data={"source_type": "Postgres", "payload": {"credential_id": str(credential.pk), "host": "ignored.test"}},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json() == {"valid": True, "errors": []}
        assert mock_prereqs.call_args.args[0].host == "stored-host.example.com"
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    @parameterized.expand(
        [
            ("nested_ssh_tunnel", {"ssh_tunnel": {"enabled": True, "host": "relay.example.com", "port": 22}}),
            ("flat_ssh_tunnel", {"ssh_tunnel_enabled": True, "ssh_tunnel_host": "relay.example.com"}),
            ("connection_string", {"connection_string": "postgres://u:p@relay.example.com:5432/db"}),
            ("tls_options", {"verify_server_certificate": True, "ca_certificate": "attacker-ca"}),
        ]
    )
    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    @patch.object(PostgresSource, "check_cdc_prerequisites", return_value=[])
    def test_stored_credential_ignores_inline_routing_keys(
        self, _name, inline, mock_prereqs, _mock_ssh, _mock_host
    ) -> None:
        credential = self._store_postgres_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/check_cdc_prerequisites/",
            data={"source_type": "Postgres", "payload": {"credential_id": str(credential.pk), **inline}},
            format="json",
        )
        assert response.status_code == 200, response.content
        config = mock_prereqs.call_args.args[0]
        assert config.host == "stored-host.example.com"
        assert not (config.ssh_tunnel and config.ssh_tunnel.enabled)
        assert config.connection_string is None
        assert config.ca_certificate is None
        assert config.verify_server_certificate is False

    @parameterized.expand(
        [
            ("not_found", "credential_not_found"),
            ("expired", "credential_expired"),
            ("other_source_type", "credential_source_type_mismatch"),
            ("other_user", "credential_not_found"),
        ]
    )
    def test_stored_credential_problems_return_coded_errors_without_secrets(self, case, expected_code) -> None:
        if case == "not_found":
            credential_id = str(uuid.uuid4())
        elif case == "expired":
            credential_id = str(self._store_postgres_credential(expires_at=timezone.now() - timedelta(minutes=1)).pk)
        elif case == "other_user":
            credential_id = str(self._store_postgres_credential(created_by=self._create_user("mate@posthog.com")).pk)
        else:
            credential = self._store_postgres_credential()
            credential_id = str(credential.pk)
        # The stored credential is for Postgres, so a second CDC-capable type triggers the mismatch.
        source_type = "Supabase" if case == "other_source_type" else "Postgres"
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/check_cdc_prerequisites/",
            data={"source_type": source_type, "payload": {"credential_id": credential_id}},
            format="json",
        )
        assert response.status_code == 400
        assert response.json()["code"] == expected_code
        assert "stored-secret-value" not in response.content.decode()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch.object(PostgresSource, "is_database_host_valid", return_value=(True, None))
    @patch.object(PostgresSource, "ssh_tunnel_is_valid", return_value=(True, None))
    @patch.object(PostgresSource, "check_cdc_prerequisites", side_effect=ValueError("unexpected bug"))
    def test_unexpected_error_is_still_captured(self, _mock_prereqs, _mock_ssh, _mock_host, mock_capture) -> None:
        response = self._post()
        assert response.status_code == 400, response.content
        # Genuine bugs (not connection failures) should still be captured.
        mock_capture.assert_called_once()


class TestEnableCDC(APIBaseTest):
    def test_enable_cdc_rejects_source_type_without_cdc_support(self) -> None:
        # Stripe has no CDC adapter — the viewset must surface that as a 400, not crash.
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 400
        assert "CDC is not supported" in response.json()["message"]

    def test_enable_cdc_rejects_when_already_enabled(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 409

    @parameterized.expand(
        [
            ("blank", ""),
            ("invalid", "garbage_mode"),
            ("none", None),
        ]
    )
    def test_enable_cdc_rejects_invalid_management_mode(self, _name: str, mode_value) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": mode_value},
            format="json",
        )
        assert response.status_code == 400
        assert "cdc_management_mode" in response.json()["message"]

    @parameterized.expand(
        [
            ("json", "json", False),
            ("multipart", "multipart", "false"),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_cdc_slot_cleanup_schedule"
    )
    def test_enable_cdc_passes_scalar_settings_for_any_request_format(
        self, _name: str, request_format: str, auto_drop_value, _ensure, _sync, mock_setup_cdc_resources, mock_check
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={
                "cdc_management_mode": "self_managed",
                "cdc_publication_name": "my_pub",
                "cdc_auto_drop_slot": auto_drop_value,
                "cdc_lag_warning_threshold_mb": 100,
            },
            format=request_format,
        )

        assert response.status_code == 200, response.content
        payload = mock_setup_cdc_resources.call_args.args[2]
        assert payload["cdc_management_mode"] == "self_managed"
        assert payload["cdc_publication_name"] == "my_pub"
        assert payload["cdc_auto_drop_slot"] is False
        assert payload["cdc_lag_warning_threshold_mb"] == 100
        assert mock_check.call_args.kwargs["setup"]["cdc_publication_name"] == "my_pub"

    @parameterized.expand(
        [
            ("non_numeric_warning", {"cdc_lag_warning_threshold_mb": "20mb"}, "cdc_lag_warning_threshold_mb"),
            ("zero_critical", {"cdc_lag_critical_threshold_mb": 0}, "cdc_lag_critical_threshold_mb"),
            (
                "warning_not_below_critical",
                {"cdc_lag_warning_threshold_mb": 5000, "cdc_lag_critical_threshold_mb": 1000},
                "Warning threshold",
            ),
            ("warning_not_below_default_critical", {"cdc_lag_warning_threshold_mb": 99999}, "Warning threshold"),
        ]
    )
    def test_enable_cdc_rejects_invalid_tuning(self, _name: str, tuning: dict, expected_message: str) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog", **tuning},
            format="json",
        )
        assert response.status_code == 400
        assert expected_message in response.json()["message"]
        source.refresh_from_db()
        assert "cdc_enabled" not in (source.job_inputs or {})

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=["wal_level must be 'logical'", "Missing REPLICATION privilege"],
    )
    def test_enable_cdc_returns_400_when_prereqs_fail(self, _check) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 400
        body = response.json()
        assert body["message"] == "CDC prerequisites not met."
        assert body["errors"] == ["wal_level must be 'logical'", "Missing REPLICATION privilege"]
        source.refresh_from_db()
        assert (source.job_inputs or {}).get("cdc_enabled") is not True

    @parameterized.expand(
        [
            (
                "ssl_required_error",
                SSLRequiredError("SSL/TLS connection is required but your database does not support it."),
            ),
            (
                "operational_error",
                psycopg.OperationalError(
                    'connection failed: connection to server at "127.0.0.1", port 5434 failed: '
                    "server does not support SSL, but SSL was required"
                ),
            ),
            ("ssh_tunnel_error", BaseSSHTunnelForwarderError("Could not establish session to SSH gateway")),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    def test_enable_cdc_connection_failure_returns_400_without_capture(self, _name, exc, mock_capture) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        with patch.object(PostgresCDCAdapter, "validate_prerequisites", side_effect=exc):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
                data={"cdc_management_mode": "posthog"},
                format="json",
            )
        assert response.status_code == 400
        assert "Could not connect to source" in response.json()["message"]
        # User/upstream connection failures must not pollute error tracking.
        mock_capture.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch.object(PostgresCDCAdapter, "validate_prerequisites", side_effect=ValueError("unexpected bug"))
    def test_enable_cdc_unexpected_error_is_still_captured(self, _check, mock_capture) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 400
        mock_capture.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_cdc_slot_cleanup_schedule"
    )
    def test_enable_cdc_posthog_managed_success(
        self,
        mock_ensure_cleanup,
        mock_sync_extraction,
        mock_setup_cdc_resources,
        _check,
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user)

        def setup_cdc_slot(_adapter, source_model, payload):
            job_inputs = dict(source_model.job_inputs or {})
            job_inputs.update(
                {
                    "cdc_enabled": True,
                    "cdc_management_mode": payload.get("cdc_management_mode", "posthog"),
                    "cdc_slot_name": payload.get("cdc_slot_name") or f"posthog_{source_model.id.hex[:12]}",
                    "cdc_publication_name": (
                        payload.get("cdc_publication_name") or f"posthog_pub_{source_model.id.hex[:12]}"
                    ),
                    "cdc_auto_drop_slot": payload.get("cdc_auto_drop_slot", True),
                    "cdc_lag_warning_threshold_mb": payload.get("cdc_lag_warning_threshold_mb", 512),
                    "cdc_lag_critical_threshold_mb": payload.get("cdc_lag_critical_threshold_mb", 2048),
                    "cdc_consistent_point": "0/ABCDEF",
                }
            )
            source_model.job_inputs = job_inputs
            source_model.save(update_fields=["job_inputs", "updated_at"])
            return None

        mock_setup_cdc_resources.side_effect = setup_cdc_slot

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={
                "cdc_management_mode": "posthog",
                "cdc_auto_drop_slot": False,
                "cdc_lag_warning_threshold_mb": 512,
                "cdc_lag_critical_threshold_mb": 4096,
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert response.json() == {"success": True, "schedules_ready": True}

        source.refresh_from_db()
        ji = source.job_inputs or {}
        # `EncryptedJSONField` round-trips scalar values as strings.
        assert ji["cdc_enabled"] == "True"
        assert ji["cdc_management_mode"] == "posthog"
        assert ji["cdc_auto_drop_slot"] == "False"
        assert int(ji["cdc_lag_warning_threshold_mb"]) == 512
        assert int(ji["cdc_lag_critical_threshold_mb"]) == 4096
        assert ji["cdc_consistent_point"] == "0/ABCDEF"

        mock_sync_extraction.assert_called_once()
        mock_ensure_cleanup.assert_called_once()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_cdc_slot_cleanup_schedule"
    )
    def test_enable_cdc_succeeds_for_supabase(
        self,
        _mock_ensure_cleanup,
        _mock_sync_extraction,
        mock_setup_cdc_resources,
        _check,
    ) -> None:
        # Supabase reuses the Postgres CDC adapter, so the source-type gate must let it through.
        source = _make_postgres_source(self.team.pk, self.user, source_type="Supabase")
        mock_setup_cdc_resources.return_value = None

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )

        assert response.status_code == 200, response.content

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_cdc_slot_cleanup_schedule"
    )
    def test_enable_cdc_self_managed_passes_publication_name(
        self,
        _mock_ensure_cleanup,
        _mock_sync_extraction,
        mock_setup_cdc_resources,
        mock_check,
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user)

        def setup_cdc_slot(_adapter, source_model, payload):
            job_inputs = dict(source_model.job_inputs or {})
            job_inputs.update(
                {
                    "cdc_enabled": True,
                    "cdc_management_mode": "self_managed",
                    "cdc_slot_name": f"posthog_{source_model.id.hex[:12]}",
                    "cdc_publication_name": payload.get("cdc_publication_name") or "posthog_pub",
                    "cdc_consistent_point": "0/DEADBEEF",
                }
            )
            source_model.job_inputs = job_inputs
            source_model.save(update_fields=["job_inputs", "updated_at"])
            return None

        mock_setup_cdc_resources.side_effect = setup_cdc_slot

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={
                "cdc_management_mode": "self_managed",
                "cdc_publication_name": "customer_pub",
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        # Prereq check forwarded the publication name we received.
        assert mock_check.call_args.kwargs["setup"]["cdc_publication_name"] == "customer_pub"

        source.refresh_from_db()
        ji = source.job_inputs or {}
        assert ji["cdc_management_mode"] == "self_managed"
        assert ji["cdc_publication_name"] == "customer_pub"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.viewset.ExternalDataSourceViewSet._setup_cdc_resources"
    )
    def test_enable_cdc_returns_400_when_slot_setup_fails(self, mock_setup_cdc_resources, _check) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        mock_setup_cdc_resources.return_value = "Failed to create replication slot: connection lost"

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={"cdc_management_mode": "posthog"},
            format="json",
        )
        assert response.status_code == 400
        assert "connection lost" in response.json()["message"]

        # Source must NOT be deleted (this is not the create path).
        source.refresh_from_db()
        assert source.deleted is False
        assert (source.job_inputs or {}).get("cdc_enabled") is not True

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.publication_exists",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.slot_exists",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.drop_slot_and_publication"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.drop_slot")
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.drop_publication")
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.create_slot")
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.create_publication")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.cdc_target_connection"
    )
    def test_enable_cdc_posthog_rolls_back_partial_slot_on_failure(
        self,
        mock_cdc_pg_connection,
        mock_create_publication,
        mock_create_slot,
        mock_drop_publication,
        mock_drop_slot,
        mock_drop_slot_and_publication,
        _mock_slot_exists,
        _mock_publication_exists,
        _check,
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user)

        # Fake a no-op connection context — actual slot calls are themselves mocked.
        mock_cdc_pg_connection.return_value.__enter__.return_value = object()
        mock_cdc_pg_connection.return_value.__exit__.return_value = None

        # Publication is created first; the slot creation then fails (e.g. max_replication_slots reached).
        mock_create_slot.side_effect = RuntimeError("max_replication_slots reached")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "leaky_slot",
                "cdc_publication_name": "leaky_pub",
            },
            format="json",
        )

        assert response.status_code == 400
        assert "max_replication_slots reached" in response.json()["message"]

        # Only the publication was created before the slot failed, so rollback drops just the publication.
        mock_create_publication.assert_called_once()
        mock_drop_publication.assert_called_once()
        assert mock_drop_publication.call_args.args[1] == "leaky_pub"
        mock_drop_slot.assert_not_called()
        mock_drop_slot_and_publication.assert_not_called()

        # Source's job_inputs must NOT have been persisted with cdc_enabled — we never reached save().
        source.refresh_from_db()
        assert (source.job_inputs or {}).get("cdc_enabled") is not True
        assert source.deleted is False

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.validate_prerequisites",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.drop_slot_and_publication"
    )
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.drop_slot")
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.create_slot")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.slot_exists",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.publication_exists",
        return_value=True,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.cdc_target_connection"
    )
    def test_enable_cdc_self_managed_rolls_back_slot_only_on_failure(
        self,
        mock_cdc_pg_connection,
        _mock_publication_exists,
        _mock_slot_exists,
        mock_create_slot,
        mock_drop_slot,
        mock_drop_slot_and_publication,
        _check,
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user)

        mock_cdc_pg_connection.return_value.__enter__.return_value = object()
        mock_cdc_pg_connection.return_value.__exit__.return_value = None

        mock_create_slot.side_effect = RuntimeError("replication permission denied")

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/enable_cdc/",
            data={
                "cdc_management_mode": "self_managed",
                "cdc_slot_name": "self_slot",
                "cdc_publication_name": "customer_owned_pub",
            },
            format="json",
        )

        assert response.status_code == 400
        assert "replication permission denied" in response.json()["message"]

        # In self-managed mode the publication is customer-owned — only drop the slot.
        mock_drop_slot.assert_called_once()
        assert mock_drop_slot.call_args.args[1] == "self_slot"
        mock_drop_slot_and_publication.assert_not_called()

        source.refresh_from_db()
        assert (source.job_inputs or {}).get("cdc_enabled") is not True
        assert source.deleted is False


class TestDisableCDC(APIBaseTest):
    def test_disable_cdc_rejects_source_type_without_cdc_support(self) -> None:
        # Stripe has no CDC adapter — the viewset must surface that as a 400, not crash.
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 400
        assert "CDC is not supported" in response.json()["message"]

    def test_disable_cdc_noops_when_cdc_not_enabled(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body.get("already_disabled") is True

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture.is_external_data_schedule_paused",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture.pause_external_data_schedule"
    )
    def test_disable_cdc_clears_cdc_keys_and_pauses_schemas(self, mock_pause_schedule, _is_paused, _cleanup) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)

        cdc_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )
        history_schema = ExternalDataSchema.objects.create(
            name="cdc_history_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            sync_type_config={"cdc_table_mode": "both"},
            should_sync=True,
        )
        non_cdc_schema = ExternalDataSchema.objects.create(
            name="incremental_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={"cdc_table_mode": "both", INCREMENTAL_HISTORY_KEY: True},
            should_sync=True,
        )
        history_off_schema = ExternalDataSchema.objects.create(
            name="incremental_history_off",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            sync_type_config={"cdc_table_mode": "both", INCREMENTAL_HISTORY_KEY: True},
            should_sync=True,
        )
        history_tables = {
            schema.name: DataWarehouseTable.objects.create(
                team_id=self.team.pk,
                name=str(history_table_name(schema)),
                format="DeltaS3Wrapper",
                url_pattern="s3://bucket/history",
                external_data_source=source,
                options={"history_table": True, "history_naming": "ph_validity"},
            )
            for schema in (history_schema, non_cdc_schema, history_off_schema)
        }
        # History turned off later keeps the table it wrote, with the only copy of its past versions.
        history_off_schema.sync_type_config = {"cdc_table_mode": "consolidated"}
        history_off_schema.save()

        with patch("posthog.event_usage.posthoganalytics.capture") as mock_capture:
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
            )
        assert response.status_code == 200, response.content

        history_events = [
            c.kwargs for c in mock_capture.call_args_list if c.kwargs.get("event") == "data warehouse history disabled"
        ]
        assert [(e["properties"]["schema_id"], e["properties"]["table_mode"]) for e in history_events] == [
            (str(history_schema.id), "both")
        ]

        source.refresh_from_db()
        ji = source.job_inputs or {}
        # Every cdc_* key must be gone — leaving a stale consistent_point behind
        # would corrupt LSN tracking on re-enable.
        assert not any(k.startswith("cdc_") for k in ji.keys())
        # Non-CDC connection fields are preserved.
        assert ji["host"] == "localhost"
        assert ji["user"] == "user"

        cdc_schema.refresh_from_db()
        assert cdc_schema.sync_type is None
        assert cdc_schema.should_sync is False

        # The CDC history table goes; the incremental ones stay, also one that stopped writing its table.
        assert {
            name: DataWarehouseTable.objects.get(id=table.id).deleted for name, table in history_tables.items()
        } == {
            "cdc_history_table": True,
            "incremental_table": False,
            "incremental_history_off": False,
        }

        # Non-CDC schema must NOT be touched.
        non_cdc_schema.refresh_from_db()
        assert non_cdc_schema.sync_type == ExternalDataSchema.SyncType.INCREMENTAL
        assert non_cdc_schema.should_sync is True
        assert {c.args[0] for c in mock_pause_schedule.call_args_list} == {str(cdc_schema.id), str(history_schema.id)}

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture.unpause_external_data_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture.is_external_data_schedule_paused",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture.pause_external_data_schedule",
        side_effect=RuntimeError("temporal unavailable"),
    )
    def test_disable_cdc_changes_nothing_when_a_table_schedule_cannot_be_paused(
        self, _pause, _is_paused, mock_unpause, cleanup
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        cdc_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )

        assert response.status_code == 503, response.content
        cleanup.assert_not_called()
        source.refresh_from_db()
        assert "cdc_enabled" in (source.job_inputs or {})
        cdc_schema.refresh_from_db()
        assert cdc_schema.sync_type == ExternalDataSchema.SyncType.CDC
        assert cdc_schema.should_sync is True
        # No pause succeeded, so there is nothing to resume.
        mock_unpause.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture.unpause_external_data_schedule"
    )
    def test_disable_cdc_resumes_only_the_schedules_it_paused_when_a_later_pause_fails(
        self, mock_unpause, _cleanup
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        for name in ("cdc_one", "cdc_two", "cdc_three"):
            ExternalDataSchema.objects.create(
                name=name,
                team_id=self.team.pk,
                source_id=source.pk,
                sync_type=ExternalDataSchema.SyncType.CDC,
                should_sync=True,
            )

        pause_attempts: list[str] = []

        def fake_is_paused(schedule_id: str) -> bool:
            # The first table reached stands in for a schedule that was paused before the request.
            return not pause_attempts

        def fake_pause(schedule_id: str) -> None:
            pause_attempts.append(schedule_id)
            if len(pause_attempts) == 3:
                raise RuntimeError("temporal unavailable")

        view = "products.warehouse_sources.backend.presentation.views.external_data_source.change_data_capture"
        with (
            patch(f"{view}.is_external_data_schedule_paused", side_effect=fake_is_paused),
            patch(f"{view}.pause_external_data_schedule", side_effect=fake_pause),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
            )

        assert response.status_code == 503, response.content
        # The first table was already paused and the third never paused, so only the second resumes.
        assert mock_unpause.call_args_list == [call(pause_attempts[1])]

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.purge_buffer_prefix")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    def test_disable_cdc_clears_an_earlier_auto_disable(self, _cleanup, _purge_buffer_prefix) -> None:
        # PostHog can halt a CDC schema before the user gives up on CDC. The halt must not
        # survive their disable, or the failure digest keeps emailing them about a sync
        # they switched off themselves.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)

        halted_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )
        ExternalDataSchema.objects.filter(pk=halted_schema.pk).update(
            should_sync=False,
            status=ExternalDataSchema.Status.FAILED,
            auto_disabled_at=timezone.now(),
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content

        halted_schema.refresh_from_db()
        assert halted_schema.auto_disabled_at is None

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.purge_buffer_prefix")
    def test_disable_cdc_requires_editor_on_every_table(self, mock_purge) -> None:
        # A table can be locked below source-level editor; the per-table gate must run
        # before any destructive step (job cancel, slot drop, buffer purge, schema reset).
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        cdc_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )

        with patch.object(
            ExternalDataSourceViewSet,
            "_assert_can_write_schemas",
            side_effect=PermissionDenied("You do not have editor access to every table in this source."),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
            )

        assert response.status_code == 403
        mock_purge.assert_not_called()
        cdc_schema.refresh_from_db()
        assert cdc_schema.sync_type == ExternalDataSchema.SyncType.CDC  # nothing was reset

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.purge_buffer_prefix")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    def test_disable_cdc_purges_shadow_buffer_prefixes(self, _cleanup, mock_purge) -> None:
        # The shadow lane's buffer files are raw customer change data with no consumer
        # once CDC is off, and nothing else expires them.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        cdc_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )
        ExternalDataSchema.objects.create(
            name="incremental_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            should_sync=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content

        purged = {call.args[1] for call in mock_purge.call_args_list}
        assert purged == {str(cdc_schema.id)}  # CDC schemas only

    @parameterized.expand(
        [
            # Registered before the history marker existed, so only its name says what it is.
            ("legacy_table_without_the_marker", "orders_cdc", {}),
            ("new_table", "orders_history", {"history_table": True, "history_naming": "ph_validity"}),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    def test_disable_cdc_soft_deletes_companion_cdc_tables(
        self, _name: str, storage_name: str, options: dict, _cleanup
    ) -> None:
        from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import build_table_name

        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataSchema.objects.create(
            team_id=self.team.pk, name="orders", source=source, sync_type=ExternalDataSchema.SyncType.CDC
        )

        cdc_companion = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name=build_table_name(source, storage_name),
            external_data_source_id=source.pk,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern=f"s3://bucket/{storage_name}",
            options=options,
        )
        main_table = DataWarehouseTable.objects.create(
            team_id=self.team.pk,
            name=build_table_name(source, "orders"),
            external_data_source_id=source.pk,
            format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
            url_pattern="s3://bucket/orders",
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content

        cdc_companion.refresh_from_db()
        assert cdc_companion.deleted is True

        # Non-_cdc-suffixed table must NOT be soft-deleted by disable_cdc —
        # the user might still pick a new sync strategy and reuse it.
        main_table.refresh_from_db()
        assert main_table.deleted is False

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.cancel_external_data_workflow"
    )
    def test_disable_cdc_cancels_running_workflow(self, mock_cancel, _cleanup) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        cdc_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )
        running_job = ExternalDataJob.objects.create(
            pipeline_id=source.pk,
            team_id=self.team.pk,
            schema=cdc_schema,
            workflow_id="cdc-extraction-running-workflow",
            status="Running",
            rows_synced=0,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content
        mock_cancel.assert_called_once_with(running_job.workflow_id)

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.cancel_external_data_workflow"
    )
    def test_disable_cdc_does_not_cancel_non_cdc_running_jobs(self, mock_cancel, _cleanup) -> None:
        # A running incremental sync on the same source must NOT be cancelled by disable_cdc.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        incremental_schema = ExternalDataSchema.objects.create(
            name="incremental_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            should_sync=True,
        )
        ExternalDataJob.objects.create(
            pipeline_id=source.pk,
            team_id=self.team.pk,
            schema=incremental_schema,
            workflow_id="incremental-running-workflow",
            status="Running",
            rows_synced=0,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content
        mock_cancel.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.cancel_external_data_workflow"
    )
    def test_disable_cdc_does_not_cancel_non_running_workflow(self, mock_cancel, _cleanup) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataJob.objects.create(
            pipeline_id=source.pk,
            team_id=self.team.pk,
            workflow_id="cdc-extraction-completed-workflow",
            status="Completed",
            rows_synced=10,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content
        mock_cancel.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        side_effect=RuntimeError("slot drop network blip"),
    )
    def test_disable_cdc_succeeds_even_if_external_cleanup_fails(self, _cleanup) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        cdc_schema = ExternalDataSchema.objects.create(
            name="cdc_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        # The user's intent to disable CDC must be honored even if the customer's DB
        # is briefly unreachable for the slot drop — we still clear local state.
        assert response.status_code == 200, response.content

        source.refresh_from_db()
        ji = source.job_inputs or {}
        assert "cdc_enabled" not in ji

        cdc_schema.refresh_from_db()
        assert cdc_schema.sync_type is None
        assert cdc_schema.should_sync is False

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.cleanup_resources",
        return_value=None,
    )
    def test_disable_cdc_calls_source_cleanup_helper(self, mock_cleanup) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/disable_cdc/",
        )
        assert response.status_code == 200, response.content

        # Helper called with the source's resolved target (drops slot + publication).
        mock_cleanup.assert_called_once()
        called_with = mock_cleanup.call_args.args[0]
        assert called_with.source_id == str(source.pk)


BROKEN_MARKER = {"reason": "slot_missing", "at": "2026-06-29T10:40:00+00:00"}


class TestRepairCDC(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        # The load queue lives in the warehouse-sources database, which these tests do not create.
        # Left real, the probe raises and repair hands every reset to capture instead of doing it.
        queue_probe = patch(
            "products.warehouse_sources.backend.temporal.data_imports.cdc.source_manager.has_queued_batches",
            return_value=False,
        )
        queue_probe.start()
        self.addCleanup(queue_probe.stop)

    def _repair(self, source: ExternalDataSource):
        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/repair_cdc/",
        )

    def test_repair_cdc_rejects_when_cdc_not_enabled(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self._repair(source)
        assert response.status_code == 400
        assert "CDC is not enabled" in response.json()["message"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream"
    )
    def test_repair_cdc_rejects_when_no_active_cdc_schemas(self, mock_recreate) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataSchema.objects.create(
            name="incremental_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            should_sync=True,
        )
        response = self._repair(source)
        assert response.status_code == 400
        assert "no active CDC schemas" in response.json()["message"]
        mock_recreate.assert_not_called()

    @patch("products.data_warehouse.backend.logic.data_load.service.sync_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.trigger_external_data_workflow")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_external_data_schedule")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream",
        return_value={"cdc_consistent_point": "0/AABBCC"},
    )
    def test_repair_cdc_resets_schemas_and_resumes_schedules(
        self, mock_recreate, mock_unpause_schema, mock_trigger, mock_unpause_extraction, mock_sync_extraction
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        source.status = ExternalDataSource.Status.ERROR
        source.save()

        broken_schema = ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            latest_error="The replication slot no longer exists on the source database.",
            initial_sync_complete=True,
            sync_type_config={
                "cdc_mode": "streaming",
                "cdc_last_log_position": "0/123",
                "cdc_broken": BROKEN_MARKER,
            },
        )
        streaming_schema = ExternalDataSchema.objects.create(
            name="users",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            initial_sync_complete=True,
            sync_type_config={"cdc_mode": "streaming", "cdc_broken": BROKEN_MARKER},
        )
        disabled_cdc_schema = ExternalDataSchema.objects.create(
            name="ignored",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=False,
            initial_sync_complete=True,
            sync_type_config={"cdc_mode": "streaming"},
        )
        non_cdc_schema = ExternalDataSchema.objects.create(
            name="incremental_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            should_sync=True,
        )

        response = self._repair(source)
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["success"] is True
        assert body["schemas_reset"] == 2

        # Slot recreated against the qualified capture set of active CDC schemas only.
        mock_recreate.assert_called_once()
        assert sorted(mock_recreate.call_args.kwargs["tables"]) == ["public.orders", "public.users"]

        for schema in (broken_schema, streaming_schema):
            schema.refresh_from_db()
            config = schema.sync_type_config
            assert config["cdc_mode"] == "snapshot"
            assert config["reset_pipeline"] is True
            assert "cdc_broken" not in config
            assert "cdc_last_log_position" not in config
            assert schema.initial_sync_complete is False
            assert schema.latest_error is None

        disabled_cdc_schema.refresh_from_db()
        assert disabled_cdc_schema.sync_type_config == {"cdc_mode": "snapshot", "reset_pipeline": True}
        assert disabled_cdc_schema.initial_sync_complete is False
        non_cdc_schema.refresh_from_db()
        assert non_cdc_schema.sync_type_config == {}

        source.refresh_from_db()
        assert source.job_inputs["cdc_consistent_point"] == "0/AABBCC"
        assert source.status == ExternalDataSource.Status.RUNNING

        unpaused_ids = {call.args[0] for call in mock_unpause_schema.call_args_list}
        assert unpaused_ids == {str(broken_schema.id), str(streaming_schema.id)}
        triggered_ids = {str(call.args[0].id) for call in mock_trigger.call_args_list}
        assert triggered_ids == {str(broken_schema.id), str(streaming_schema.id)}
        mock_sync_extraction.assert_called_once()
        mock_unpause_extraction.assert_called_once_with(str(source.pk))

    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.trigger_external_data_workflow")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_external_data_schedule")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream",
        side_effect=psycopg.OperationalError("connection refused"),
    )
    def test_repair_cdc_failure_keeps_broken_state(
        self, _mock_recreate, mock_unpause_schema, mock_trigger, mock_unpause_extraction
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            sync_type_config={"cdc_mode": "streaming", "cdc_broken": BROKEN_MARKER},
        )

        response = self._repair(source)
        assert response.status_code == 400
        assert "Could not connect to source to repair CDC" in response.json()["message"]

        # Broken state must survive a failed repair so a retry starts from the same place.
        schema.refresh_from_db()
        assert schema.sync_type_config["cdc_broken"] == BROKEN_MARKER
        assert schema.status == ExternalDataSchema.Status.FAILED
        mock_unpause_schema.assert_not_called()
        mock_trigger.assert_not_called()
        mock_unpause_extraction.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream",
        side_effect=psycopg.errors.InsufficientPrivilege("must be owner of table orders"),
    )
    def test_repair_cdc_table_ownership_failure_is_not_captured(self, _mock_recreate, mock_capture) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config={"cdc_mode": "streaming", "cdc_broken": BROKEN_MARKER},
        )

        response = self._repair(source)
        assert response.status_code == 400
        message = response.json()["message"]
        assert "must be owner of table orders" in message
        assert "Incremental sync" in message
        # A missing grant on the customer's database is not a PostHog exception.
        mock_capture.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status"
    )
    def test_repair_cdc_rejects_healthy_source(self, mock_status, mock_recreate) -> None:
        # No broken markers and a live probe showing slot + publication present: repair must
        # refuse — otherwise a stray API call drops a healthy slot and forces a full re-sync.
        mock_status.return_value = {"slot_exists": True, "publication_exists": True, "lag_bytes": 0}
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config={"cdc_mode": "streaming"},
        )

        response = self._repair(source)
        assert response.status_code == 400
        assert "CDC looks healthy" in response.json()["message"]
        mock_recreate.assert_not_called()

    @patch("products.data_warehouse.backend.logic.data_load.service.sync_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.trigger_external_data_workflow")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_external_data_schedule")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream",
        return_value={"cdc_consistent_point": "0/AABBCC"},
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": False, "publication_exists": True, "lag_bytes": None},
    )
    def test_repair_cdc_allows_missing_slot_without_marker(
        self, mock_status, mock_recreate, _unpause, _trigger, _unpause_ext, _sync_ext
    ) -> None:
        # A slot dropped on the source database before any extraction run noticed leaves no
        # cdc_broken marker — the live probe is the evidence that lets repair proceed.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config={"cdc_mode": "streaming"},
        )

        response = self._repair(source)
        assert response.status_code == 200, response.content
        mock_recreate.assert_called_once()

    @patch("products.data_warehouse.backend.logic.data_load.service.sync_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.trigger_external_data_workflow")
    @patch(
        "products.data_warehouse.backend.logic.data_load.service.unpause_external_data_schedule",
        side_effect=[RuntimeError("temporal down"), None],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream",
        return_value={"cdc_consistent_point": "0/AABBCC"},
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        side_effect=[
            {"slot_exists": False, "publication_exists": True, "lag_bytes": None},
            {"slot_exists": True, "publication_exists": True, "lag_bytes": 0},
        ],
    )
    def test_repair_cdc_retry_is_allowed_after_a_failure_once_the_new_slot_exists(
        self, _status, mock_recreate, _unpause, _trigger, _unpause_ext, _sync_ext
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        schema = ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config={"cdc_mode": "streaming"},
        )

        assert self._repair(source).status_code != 200
        schema.refresh_from_db()
        assert schema.sync_type_config["cdc_broken"]["reason"] == "repair_in_progress"

        response = self._repair(source)
        assert response.status_code == 200, response.content
        schema.refresh_from_db()
        assert "cdc_broken" not in schema.sync_type_config
        assert mock_recreate.call_count == 2

    @patch("products.data_warehouse.backend.logic.data_load.service.pause_external_data_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.cancel_external_data_workflow")
    @patch("products.data_warehouse.backend.logic.data_load.service.sync_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_cdc_extraction_schedule")
    @patch("products.data_warehouse.backend.logic.data_load.service.trigger_external_data_workflow")
    @patch("products.data_warehouse.backend.logic.data_load.service.unpause_external_data_schedule")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.recreate_stream",
        return_value={"cdc_consistent_point": "0/AABBCC"},
    )
    def test_repair_cdc_cancels_running_cdc_jobs(
        self,
        _mock_recreate,
        mock_unpause_schedule,
        mock_trigger,
        mock_unpause_extraction,
        _sync_extraction,
        mock_cancel,
        mock_pause_schedule,
    ) -> None:
        # A run still holding the slot fails pg_drop_replication_slot, and a wedged Running
        # workflow would block the resumed SKIP-overlap schedules — repair must cancel them.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        cdc_schema = ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config={"cdc_mode": "streaming", "cdc_broken": BROKEN_MARKER},
        )
        non_cdc_schema = ExternalDataSchema.objects.create(
            name="incremental_table",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.INCREMENTAL,
            should_sync=True,
        )
        ExternalDataJob.objects.create(
            team_id=self.team.pk,
            pipeline_id=source.pk,
            schema_id=cdc_schema.id,
            status=ExternalDataJob.Status.RUNNING,
            workflow_id="cdc-workflow-1",
            rows_synced=0,
        )
        ExternalDataJob.objects.create(
            team_id=self.team.pk,
            pipeline_id=source.pk,
            schema_id=non_cdc_schema.id,
            status=ExternalDataJob.Status.RUNNING,
            workflow_id="incremental-workflow-1",
            rows_synced=0,
        )

        response = self._repair(source)
        assert response.status_code == 200, response.content
        # Only the CDC schema's run is cancelled — unrelated incremental syncs keep running.
        assert {c.args[0] for c in mock_cancel.call_args_list} == {"cdc-workflow-1"}
        cdc_schema.refresh_from_db()
        # `awaiting_slot`: the slot this table would snapshot against is gone until repair
        # recreates it, so a capture run firing meanwhile must hold the reset instead of starting.
        assert cdc_schema.sync_type_config["cdc_reset_pending"] == {
            "trigger": True,
            "awaiting_slot": True,
            "generation": 1,
        }
        assert "reset_pipeline" not in cdc_schema.sync_type_config
        mock_pause_schedule.assert_called_once_with(str(cdc_schema.id))
        mock_unpause_schedule.assert_not_called()
        mock_trigger.assert_not_called()
        mock_unpause_extraction.assert_called_once_with(str(source.id))

    def test_repair_cdc_conflicts_while_another_repair_holds_the_lock(self) -> None:
        from posthog.redis import get_client

        from products.warehouse_sources.backend.temporal.data_imports.cdc.repair import _repair_lock_key

        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            sync_type_config={"cdc_mode": "streaming", "cdc_broken": BROKEN_MARKER},
        )

        redis = get_client()
        lock_key = _repair_lock_key(str(source.pk))
        assert redis.set(lock_key, "1", nx=True, ex=60)
        try:
            response = self._repair(source)
        finally:
            redis.delete(lock_key)

        assert response.status_code == 409
        assert "already running" in response.json()["message"]


class TestUpdateCDCSettings(APIBaseTest):
    def test_update_cdc_settings_rejects_source_type_without_cdc_support(self) -> None:
        # Stripe has no CDC adapter — the viewset must surface that as a 400, not crash.
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={"cdc_lag_warning_threshold_mb": 100},
            format="json",
        )
        assert response.status_code == 400
        assert "CDC is not supported" in response.json()["message"]

    def test_update_cdc_settings_rejects_when_cdc_not_enabled(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={"cdc_lag_warning_threshold_mb": 100},
            format="json",
        )
        assert response.status_code == 400
        assert "CDC is not enabled" in response.json()["message"]

    @parameterized.expand(
        [
            ("non_numeric", "fast"),
            ("negative", -10),
            ("zero", 0),
        ]
    )
    def test_update_cdc_settings_rejects_invalid_thresholds(self, _name: str, value) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={"cdc_lag_warning_threshold_mb": value},
            format="json",
        )
        assert response.status_code == 400

    def test_update_cdc_settings_rejects_warn_not_less_than_crit(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={
                "cdc_lag_warning_threshold_mb": 5000,
                "cdc_lag_critical_threshold_mb": 5000,
            },
            format="json",
        )
        assert response.status_code == 400
        assert "less than" in response.json()["message"]

    def test_update_cdc_settings_validates_warn_vs_existing_crit(self) -> None:
        # If only `warning` is sent, we must still compare against the persisted critical value.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={"cdc_lag_warning_threshold_mb": 99999},
            format="json",
        )
        assert response.status_code == 400
        assert "less than" in response.json()["message"]

    def test_update_cdc_settings_partial_update_preserves_other_fields(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        original_slot = source.job_inputs["cdc_slot_name"]
        original_pub = source.job_inputs["cdc_publication_name"]
        original_mode = source.job_inputs["cdc_management_mode"]

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={"cdc_auto_drop_slot": False},
            format="json",
        )
        assert response.status_code == 200, response.content

        source.refresh_from_db()
        ji = source.job_inputs
        # `EncryptedJSONField` round-trips scalar values as strings.
        assert ji["cdc_auto_drop_slot"] == "False"
        # Untouched fields preserved.
        assert ji["cdc_slot_name"] == original_slot
        assert ji["cdc_publication_name"] == original_pub
        assert ji["cdc_management_mode"] == original_mode
        # Thresholds preserved at defaults.
        assert int(ji["cdc_lag_warning_threshold_mb"]) == 512
        assert int(ji["cdc_lag_critical_threshold_mb"]) == 2048

    def test_update_cdc_settings_empty_payload_is_unchanged(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={},
            format="json",
        )
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["success"] is True
        assert body.get("unchanged") is True

    def test_update_cdc_settings_updates_all_tunable_fields(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={
                "cdc_auto_drop_slot": False,
                "cdc_lag_warning_threshold_mb": 256,
                "cdc_lag_critical_threshold_mb": 2048,
            },
            format="json",
        )
        assert response.status_code == 200, response.content

        source.refresh_from_db()
        ji = source.job_inputs
        # `EncryptedJSONField` round-trips scalar values as strings.
        assert ji["cdc_auto_drop_slot"] == "False"
        assert int(ji["cdc_lag_warning_threshold_mb"]) == 256
        assert int(ji["cdc_lag_critical_threshold_mb"]) == 2048

    def test_update_cdc_settings_coerces_bool_truthiness(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/update_cdc_settings/",
            data={"cdc_auto_drop_slot": True},
            format="json",
        )
        assert response.status_code == 200, response.content

        source.refresh_from_db()
        # `EncryptedJSONField` round-trips scalar values as strings.
        assert source.job_inputs["cdc_auto_drop_slot"] == "True"


class TestCDCJobInputsExposure(APIBaseTest):
    def test_retrieve_exposes_cdc_fields_but_not_password(self) -> None:
        # cdc_* keys aren't source-config form fields; without the explicit allowlist they'd be
        # stripped from reads as "unknown" and the Configuration page would never see CDC as on.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/")
        assert response.status_code == 200, response.content

        job_inputs = response.json()["job_inputs"]
        assert job_inputs["cdc_enabled"] == "True"
        assert job_inputs["cdc_management_mode"] == "posthog"
        assert job_inputs["cdc_slot_name"] == "posthog_slot"
        assert job_inputs["cdc_publication_name"] == "posthog_pub"
        assert "cdc_lag_warning_threshold_mb" in job_inputs
        assert "cdc_lag_critical_threshold_mb" in job_inputs
        # Secret connection field must still be stripped.
        assert "password" not in job_inputs

    def test_retrieve_omits_cdc_fields_when_not_enabled(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/")
        assert response.status_code == 200, response.content
        job_inputs = response.json()["job_inputs"]
        assert not any(k.startswith("cdc_") for k in job_inputs)


class TestCDCStatus(APIBaseTest):
    def test_rejects_source_type_without_cdc_support(self) -> None:
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            job_inputs={"stripe_secret_key": "sk_test_123"},
        )
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 400
        assert "CDC is not supported" in response.json()["message"]

    def test_returns_disabled_when_cdc_off(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 200, response.content
        assert response.json()["enabled"] is False
        assert "management_mode" not in response.json()

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.is_cdc_extraction_schedule_paused",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={
            "slot_name": "posthog_slot",
            "publication_name": "posthog_pub",
            "slot_exists": True,
            "publication_exists": True,
            "lag_bytes": 2048,
        },
    )
    def test_returns_live_status_when_enabled(self, mock_get_status, _mock_paused) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["enabled"] is True
        assert body["management_mode"] == "posthog"
        assert body["slot_name"] == "posthog_slot"
        assert body["publication_name"] == "posthog_pub"
        assert body["slot_exists"] is True
        assert body["publication_exists"] is True
        assert body["lag_bytes"] == 2048
        assert body["schedule_paused"] is False
        # Read against the stored source, not a client payload.
        assert mock_get_status.call_args.args[0].source_id == str(source.pk)

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.is_cdc_extraction_schedule_paused",
        return_value=True,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": True, "publication_exists": True, "lag_bytes": 2048},
    )
    def test_surfaces_schedule_paused(self, _mock_get_status, _mock_paused) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 200, response.content
        assert response.json()["schedule_paused"] is True

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.is_cdc_extraction_schedule_paused",
        side_effect=Exception("temporal unavailable"),
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": True, "publication_exists": True, "lag_bytes": 2048},
    )
    def test_schedule_paused_lookup_failure_degrades_to_false(self, _mock_get_status, _mock_paused) -> None:
        # A Temporal outage must not 500 this otherwise DB-only status read.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 200, response.content
        assert response.json()["schedule_paused"] is False

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.is_cdc_extraction_schedule_paused",
        return_value=False,
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": False, "publication_exists": True, "lag_bytes": None},
    )
    def test_surfaces_missing_slot(self, _mock_get_status, _mock_paused) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["slot_exists"] is False
        assert body["lag_bytes"] is None

    @parameterized.expand(
        [
            ("connection_refused", psycopg.OperationalError("connection refused"), False),
            ("ssl_required", SSLRequiredError("SSL/TLS connection is required"), False),
            ("unexpected_bug", ValueError("unexpected status shape"), True),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status"
    )
    def test_returns_400_when_status_read_fails(
        self, _name: str, exc: Exception, should_capture: bool, mock_get_status, mock_capture_exception
    ) -> None:
        mock_get_status.side_effect = exc
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/cdc_status/")
        assert response.status_code == 400
        assert "Could not connect to source" in response.json()["message"]
        assert mock_capture_exception.called is should_capture


class TestResumeCDC(APIBaseTest):
    def _resume(self, source: ExternalDataSource):
        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/resume_cdc/",
        )

    def _cdc_schema(
        self, source: ExternalDataSource, *, broken_marker: dict[str, str] | None = None
    ) -> ExternalDataSchema:
        config: dict[str, t.Any] = {"cdc_mode": "streaming"}
        if broken_marker:
            config["cdc_broken"] = broken_marker
        return ExternalDataSchema.objects.create(
            name="orders",
            team_id=self.team.pk,
            source_id=source.pk,
            sync_type=ExternalDataSchema.SyncType.CDC,
            should_sync=True,
            status=ExternalDataSchema.Status.FAILED,
            sync_type_config=config,
        )

    def test_resume_cdc_rejects_when_cdc_not_enabled(self) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        response = self._resume(source)
        assert response.status_code == 400
        assert "CDC is not enabled" in response.json()["message"]

    def test_resume_cdc_rejects_when_no_cdc_schemas(self) -> None:
        # CDC enabled but nothing syncs via CDC — resuming would report success while nothing runs.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        response = self._resume(source)
        assert response.status_code == 400
        assert "nothing to resume" in response.json()["message"]

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.unpause_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": True, "publication_exists": True, "lag_bytes": 128},
    )
    def test_resume_cdc_unpauses_when_slot_intact(self, mock_get_status, mock_unpause, mock_sync) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        schema = self._cdc_schema(source)
        # The non-retryable failure that paused the schedule also stamped this marker; a resume
        # that leaves it behind keeps the schema reading as halted (digest badge, status guard).
        schema.sync_type_config["cdc_extraction_paused"] = {"reason": "auth_failed", "at": "2026-07-16T05:42:00+00:00"}
        schema.save()

        response = self._resume(source)
        assert response.status_code == 200, response.content
        assert response.json()["success"] is True
        # Recreate-if-missing then unpause, so a schedule deleted out-of-band can't report false success.
        mock_sync.assert_called_once()
        assert mock_sync.call_args.args[0].pk == source.pk
        mock_unpause.assert_called_once_with(str(source.pk))
        assert mock_get_status.call_args.args[0].source_id == str(source.pk)
        schema.refresh_from_db()
        assert "cdc_extraction_paused" not in schema.sync_type_config
        assert schema.sync_halted is False

    @parameterized.expand(
        [
            # A lost slot/publication: resume must route to Repair, and not even probe the source.
            ("slot_lost", BROKEN_MARKER, 400),
            ("marker_without_a_reason", {"at": "2026-06-29T10:40:00+00:00"}, 400),
            # The slot is intact, and the marker clears only once capture runs and the lag drops.
            ("self_managed_lag", {"reason": "critical_lag_self_managed", "at": "2026-09-22T15:02:21+00:00"}, 200),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.sync_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.unpause_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": True, "publication_exists": True, "lag_bytes": 128},
    )
    def test_resume_cdc_with_a_broken_marker(
        self, _name, marker, expected_status, mock_get_status, mock_unpause, _mock_sync
    ) -> None:
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        self._cdc_schema(source, broken_marker=marker)

        response = self._resume(source)
        assert response.status_code == expected_status, response.content
        if expected_status == 400:
            assert "Repair CDC" in response.json()["message"]
        assert mock_unpause.called is (expected_status == 200)
        assert mock_get_status.called is (expected_status == 200)

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.unpause_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        side_effect=psycopg.OperationalError("password authentication failed"),
    )
    def test_resume_cdc_rejected_when_connection_still_fails(self, _mock_get_status, mock_unpause) -> None:
        # The whole point: don't unpause straight back into the same deterministic auth failure.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        self._cdc_schema(source)

        response = self._resume(source)
        assert response.status_code == 400
        assert "check the credentials" in response.json()["message"]
        mock_unpause.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.unpause_cdc_extraction_schedule"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter.PostgresCDCAdapter.get_status",
        return_value={"slot_exists": False, "publication_exists": True, "lag_bytes": None},
    )
    def test_resume_cdc_rejected_when_slot_missing_without_marker(self, _mock_get_status, mock_unpause) -> None:
        # Slot dropped on the source DB before any run set cdc_broken: the live probe still catches it.
        source = _make_postgres_source(self.team.pk, self.user, cdc_enabled=True)
        self._cdc_schema(source)

        response = self._resume(source)
        assert response.status_code == 400
        assert "Repair CDC" in response.json()["message"]
        mock_unpause.assert_not_called()


class TestExternalDataSourceConnectLink(APIBaseTest):
    def _connect_link(self, source_type: str):
        return self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/connect_link?source_type={source_type}"
        )

    @parameterized.expand(
        [
            # OAuth-only sources connect via the same page — the form renders the integration picker.
            ("oauth_only", "Hubspot", "oauth"),
            ("credentials_only", "Postgres", "credentials"),
            # Stripe's OAuth option is nested inside the auth_method select alongside API key —
            # the page form offers both, so the user chooses how to authenticate.
            ("mixed_auth", "Stripe", "credentials"),
            # A near-miss name resolves to the canonical key, which the link then carries.
            ("lowercase_name", "postgres", "credentials"),
        ]
    )
    def test_connect_link_always_points_at_the_connect_page(self, _name, source_type, expected_auth_method):
        response = self._connect_link(source_type)
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["auth_method"] == expected_auth_method
        canonical = {"postgres": "Postgres"}.get(source_type, source_type)
        assert f"/project/{self.team.pk}/data-warehouse/connect/{canonical}?" in data["connect_url"]
        assert urlparse(data["index_url"]).path == f"/project/{self.team.pk}/data-warehouse/connect"
        # One discovery path for every source: the page stores a credential, the agent passes its id.
        assert "data-warehouse-stored-credentials-list" in data["instructions"]
        assert "credential_id" in data["instructions"]

    @parameterized.expand(
        [
            ("browser_session", {}, "web"),
            ("wizard", {"HTTP_USER_AGENT": "posthog/wizard; version: 2.0.0"}, "wizard"),
        ]
    )
    def test_connect_link_names_the_surface_that_made_it(self, _name, headers, expected_source):
        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/connect_link?source_type=Postgres", **headers
        )
        assert response.status_code == status.HTTP_200_OK
        for url in (response.json()["connect_url"], response.json()["index_url"]):
            assert parse_qs(urlparse(url).query)["utm_source"] == [expected_source]

    @parameterized.expand(
        [
            ("agent_link", "", None, True),
            ("index_link", "&return_to=index", ["index"], False),
        ]
    )
    def test_connect_link_return_to(self, _name, query, expected_return_to, agent_creates_source):
        response = self._connect_link(f"Postgres{query}")

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert parse_qs(urlparse(data["connect_url"]).query).get("return_to") == expected_return_to
        assert "return_to" not in data["index_url"]
        assert ("data-warehouse-source-setup" in data["instructions"]) is agent_creates_source

    def test_connect_link_missing_source_type(self):
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/connect_link")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_connect_link_unknown_source_type(self):
        response = self._connect_link("NotARealSource")
        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestExternalDataSourceSetup(APIBaseTest):
    # Stripe enables revenue analytics, whose post-create view sync builds the HogQL Database — patched
    # out here so the test exercises setup's own logic rather than that unrelated side effect.
    @parameterized.expand(
        [
            # The MCP tool injects `mcp`; a direct API call sends nothing.
            ("mcp_tool", {"created_via": "mcp"}, ExternalDataSource.CreatedVia.MCP),
            ("direct_api_call", {}, ExternalDataSource.CreatedVia.API),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_creates_source_with_all_tables_and_records_created_via(
        self, _name, extra_body, expected_created_via, _mock_validate, _mock_sync_views, _mock_person_join
    ):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={
                "source_type": "Stripe",
                "prefix": "stripe_setup_test",
                "payload": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
                **extra_body,
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        assert source.created_via == expected_created_via
        assert source.prefix == "stripe_setup_test"

        schemas = ExternalDataSchema.objects.filter(source=source)
        # Every discovered Stripe endpoint becomes a schema...
        assert schemas.count() == len(STRIPE_ENDPOINTS)
        # ...and the syncable ones are enabled with a sync type (incremental for Stripe's created-based tables).
        synced = schemas.filter(should_sync=True)
        assert synced.exists()
        assert all(s.sync_type in ("incremental", "append", "full_refresh") for s in synced)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_persists_direct_query_enabled_false(self, _mock_validate, _mock_sync_views, _mock_person_join):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={
                "source_type": "Stripe",
                "direct_query_enabled": False,
                "payload": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        assert source.direct_query_enabled is False

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    def test_setup_rejects_source_without_schema_discovery(self, mock_capture_exception):
        # AmazonEventBridge doesn't implement get_schemas, so the base raises NotImplementedError.
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "AmazonEventBridge", "prefix": "scaffold_setup_test", "payload": {}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "isn't available to connect yet" in response.json()["message"]
        mock_capture_exception.assert_not_called()
        assert not ExternalDataSource.objects.filter(team=self.team).exists()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_classifies_schema_discovery_error_instead_of_leaking_raw(
        self, _mock_validate, mock_capture_exception
    ):
        # Credentials pass the earlier gate, but `get_schemas` opens its own connection and can still
        # fail (e.g. the key expired in between). One-shot setup must classify via the source's
        # non-retryable-error map, same as the `create` path, not surface the raw driver error.
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas",
            side_effect=Exception("Expired API Key provided"),
        ):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/setup/",
                data={
                    "source_type": "Stripe",
                    "prefix": "stripe_setup_error",
                    "payload": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
                },
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert (
            response.json()["message"]
            == "Your Stripe credentials have expired. If you connected with OAuth, reconnect your Stripe account. If you use an API key, create a new key and update the source."
        )
        mock_capture_exception.assert_not_called()
        assert not ExternalDataSource.objects.filter(team=self.team).exists()

    def test_create_rejects_source_without_schema_discovery_without_persisting(self):
        # A source with no get_schemas (an unreleased scaffold) must 400 and leave no row behind.
        # Otherwise get_schemas raises NotImplementedError as an uncaught 500 after the source row
        # is already persisted, orphaning it.
        with patch.object(SourceRegistry, "get_source", return_value=_ConnectionGateSource()):
            response = self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": ExternalDataSourceType.TRINO,
                    "prefix": "gate_create_test",
                    "payload": {"tenant": "acme", "api_key": "key"},
                },
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "isn't available to connect yet" in response.json()["message"]
        assert not ExternalDataSource.objects.filter(team=self.team).exists()

    def _create_stripe_webhook_template(self):
        from products.cdp.backend.models.hog_function_template import HogFunctionTemplate

        return HogFunctionTemplate.objects.create(
            template_id="template-warehouse-source-stripe",
            name="Stripe warehouse source webhook",
            description="Receive Stripe webhook events for data warehouse ingestion",
            code="// test code",
            code_language="hog",
            inputs_schema=[
                {
                    "type": "string",
                    "key": "signing_secret",
                    "label": "Signing secret",
                    "required": False,
                    "secret": True,
                },
                {"type": "json", "key": "schema_mapping", "label": "Schema mapping", "required": True, "hidden": True},
                {"type": "string", "key": "source_id", "label": "Source ID", "required": True, "hidden": True},
            ],
            type="warehouse_source_webhook",
            status="alpha",
            category=[],
        )

    def _setup_stripe(self):
        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={
                "source_type": "Stripe",
                "prefix": "stripe_webhook_test",
                "payload": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
            },
        )

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook",
        return_value=WebhookCreationResult(success=True, extra_inputs={"signing_secret": "whsec_123"}),
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_auto_registers_webhook_and_switches_capable_tables(
        self, _mock_validate, _mock_create_webhook, _mock_sync_views, _mock_person_join
    ):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        self._create_stripe_webhook_template()
        response = self._setup_stripe()
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        data = response.json()
        assert data["webhook"]["success"] is True
        assert "/public/webhooks/dwh/" in data["webhook"]["webhook_url"]
        assert data["webhook"]["error"] is None
        assert data["webhook"]["pending_inputs"] == []

        schemas = ExternalDataSchema.objects.filter(source_id=data["id"])
        # Webhook-only tables (no list API) are unlocked by the registered webhook...
        webhook_only = schemas.get(name=STRIPE_DISCOUNT_RESOURCE_NAME)
        assert webhook_only.should_sync is True
        assert webhook_only.sync_type == ExternalDataSchema.SyncType.WEBHOOK
        # ...and dual-capability tables switch from polling to real-time webhook sync.
        customer = schemas.get(name=STRIPE_CUSTOMER_RESOURCE_NAME)
        assert customer.should_sync is True
        assert customer.sync_type == ExternalDataSchema.SyncType.WEBHOOK

        hog_function = HogFunction.objects.get(team=self.team, type="warehouse_source_webhook", deleted=False)
        assert hog_function.enabled is True
        assert hog_function.inputs is not None
        assert hog_function.inputs["source_id"]["value"] == data["id"]

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook",
        return_value=WebhookCreationResult(success=False, error="This API key lacks webhook permissions"),
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_falls_back_to_polling_when_webhook_registration_fails(
        self, _mock_validate, _mock_create_webhook, _mock_sync_views, _mock_person_join
    ):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        self._create_stripe_webhook_template()
        response = self._setup_stripe()
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        data = response.json()
        assert data["webhook"]["success"] is False
        assert "lacks webhook permissions" in data["webhook"]["error"]

        schemas = ExternalDataSchema.objects.filter(source_id=data["id"])
        # Webhook-only tables have no polling fallback, so they stay disabled...
        webhook_only = schemas.get(name=STRIPE_DISCOUNT_RESOURCE_NAME)
        assert webhook_only.should_sync is False
        # ...while dual-capability tables keep their polling sync defaults.
        customer = schemas.get(name=STRIPE_CUSTOMER_RESOURCE_NAME)
        assert customer.should_sync is True
        assert customer.sync_type in ("incremental", "append", "full_refresh")
        # The orphaned handler is removed so nothing dangles.
        assert not HogFunction.objects.filter(team=self.team, type="warehouse_source_webhook", deleted=False).exists()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch("products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.create_webhook")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_keeps_polling_defaults_when_webhook_template_missing(
        self, _mock_validate, mock_create_webhook, _mock_sync_views, _mock_person_join
    ):
        response = self._setup_stripe()
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        data = response.json()
        assert data["webhook"]["success"] is False
        assert "sync_hog_function_templates" in data["webhook"]["error"]
        mock_create_webhook.assert_not_called()

        schemas = ExternalDataSchema.objects.filter(source_id=data["id"])
        assert schemas.get(name=STRIPE_DISCOUNT_RESOURCE_NAME).should_sync is False
        customer = schemas.get(name=STRIPE_CUSTOMER_RESOURCE_NAME)
        assert customer.sync_type in ("incremental", "append", "full_refresh")

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_leaves_unreadable_tables_disabled(self, _mock_validate, _mock_sync_views, _mock_person_join):
        # One-shot setup used to enable every default-on table regardless of the per-table scope
        # probe, so an OAuth connection whose grant excludes a resource queued a sync that could
        # only ever 403. The picker already honored the probe; setup did not.
        denied = {STRIPE_CUSTOMER_RESOURCE_NAME: "Requires the customer_read permission"}
        with patch.object(
            StripeSource,
            "get_endpoint_permissions",
            side_effect=lambda config, team_id, endpoints, **kwargs: {name: denied.get(name) for name in endpoints},
        ):
            response = self._setup_stripe()

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        schemas = ExternalDataSchema.objects.filter(source_id=response.json()["id"])
        assert schemas.get(name=STRIPE_CUSTOMER_RESOURCE_NAME).should_sync is False
        # Every other readable table still gets the normal polling default.
        assert schemas.filter(should_sync=True).exists()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_ignores_a_probe_that_denies_every_table(self, _mock_validate, _mock_sync_views, _mock_person_join):
        # Stripe reports a probe it couldn't run as a per-table reason rather than raising, so an
        # unreachable provider marks everything denied. Setup has no UI to show that, and honoring
        # it would silently create a source with nothing enabled.
        with patch.object(
            StripeSource,
            "get_endpoint_permissions",
            side_effect=lambda config, team_id, endpoints, **kwargs: dict.fromkeys(endpoints, "Connection error"),
        ):
            response = self._setup_stripe()

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        schemas = ExternalDataSchema.objects.filter(source_id=response.json()["id"])
        assert schemas.filter(should_sync=True).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Missing Stripe API key"),
    )
    def test_setup_returns_credential_error(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"auth_method": {"selection": "api_key"}}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Missing Stripe API key" in response.json()["message"]
        assert not ExternalDataSource.objects.exists()

    def _store_stripe_credential(self, team=None, **kwargs) -> PendingSourceCredential:
        team = team or self.team
        kwargs.setdefault("created_by", self.user)
        return PendingSourceCredential.objects.for_team(team.pk).create(
            team=team,
            source_type="Stripe",
            payload={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_stored"}},
            **kwargs,
        )

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_with_credential_id_merges_stored_payload(self, mock_validate, _mock_sync_views, _mock_person_join):
        credential = self._store_stripe_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        # The stored secret was merged in server-side and used for validation.
        validated_config = mock_validate.call_args.args[0]
        assert validated_config.auth_method.stripe_secret_key == "sk_test_stored"
        # Stored credentials are single-use — consumed on successful setup.
        assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Invalid Stripe API key"),
    )
    def test_setup_failure_keeps_stored_credential(self, _mock_validate):
        credential = self._store_stripe_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    @parameterized.expand(
        [
            ("missing", "ba07775f-8eaf-4d09-aa6f-50e37f17f243"),
            ("not_a_uuid", "abc"),
            ("not_a_string", 999999),
        ]
    )
    def test_setup_with_unknown_credential_id_returns_400(self, _name, credential_id):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"credential_id": credential_id}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in response.json()["message"]
        assert not ExternalDataSource.objects.exists()

    def test_setup_with_expired_credential_returns_400(self):
        credential = self._store_stripe_credential(expires_at=timezone.now() - timedelta(minutes=1))
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found or expired" in response.json()["message"]
        assert not ExternalDataSource.objects.exists()

    def test_setup_with_other_teams_credential_returns_400(self):
        other_team = Team.objects.create(organization=self.organization, name="other")
        credential = self._store_stripe_credential(team=other_team)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in response.json()["message"]

    def test_setup_with_credential_for_other_source_type_returns_400(self):
        credential = self._store_stripe_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Postgres", "payload": {"credential_id": str(credential.pk)}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "is for 'Stripe'" in response.json()["message"]

    def _database_schema(self, payload: dict, source_type: str | None = "Stripe"):
        data = {**payload} if source_type is None else {"source_type": source_type, **payload}
        return self.client.post(f"/api/environments/{self.team.pk}/external_data_sources/database_schema/", data=data)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_database_schema_with_credential_id_uses_stored_payload_and_keeps_it_for_setup(
        self, mock_validate, _mock_sync_views, _mock_person_join
    ):
        credential = self._store_stripe_credential()

        response = self._database_schema({"credential_id": str(credential.pk)})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert "sk_test_stored" not in response.content.decode()
        validated_config = mock_validate.call_args.args[0]
        assert validated_config.auth_method.stripe_secret_key == "sk_test_stored"
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

        setup_response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/setup/",
            data={"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}},
        )

        assert setup_response.status_code == status.HTTP_201_CREATED, setup_response.json()
        assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_database_schema_form_encoded_body_keeps_scalar_values(self, mock_validate):
        credential = self._store_stripe_credential()

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/database_schema/",
            data={"source_type": "Stripe", "credential_id": str(credential.pk)},
            format="multipart",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_validate.call_args.args[0].auth_method.stripe_secret_key == "sk_test_stored"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_database_schema_stored_credential_overrides_inline_secret(self, mock_validate):
        credential = self._store_stripe_credential()

        response = self._database_schema(
            {
                "credential_id": str(credential.pk),
                "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_inline"},
            }
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_validate.call_args.args[0].auth_method.stripe_secret_key == "sk_test_stored"

    @parameterized.expand(
        [
            ("missing", "ba07775f-8eaf-4d09-aa6f-50e37f17f243", "not found or expired"),
            ("not_a_uuid", "abc", "not found or expired"),
            ("not_a_string", 999999, "not found or expired"),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials"
    )
    def test_database_schema_with_unknown_credential_id_returns_400(
        self, _name, credential_id, expected_message, mock_validate
    ):
        response = self._database_schema({"credential_id": credential_id})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_message in response.json()["message"]
        assert "data-warehouse-stored-credentials-list" in response.json()["message"]
        mock_validate.assert_not_called()

    @parameterized.expand(
        [
            ("expired", "expired", "not found or expired"),
            ("other_team", "other_team", "not found or expired"),
            ("other_user", "other_user", "not found or expired"),
            ("wrong_source_type", "wrong_source_type", "is for 'Stripe', not 'Postgres'"),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials"
    )
    def test_database_schema_with_unusable_stored_credential_returns_400_and_keeps_it(
        self, _name, scenario, expected_message, mock_validate
    ):
        if scenario == "expired":
            credential = self._store_stripe_credential(expires_at=timezone.now() - timedelta(minutes=1))
        elif scenario == "other_team":
            credential = self._store_stripe_credential(
                team=Team.objects.create(organization=self.organization, name="o")
            )
        elif scenario == "other_user":
            credential = self._store_stripe_credential(created_by=self._create_user("teammate@posthog.com"))
        else:
            credential = self._store_stripe_credential()
        source_type = "Postgres" if scenario == "wrong_source_type" else "Stripe"

        response = self._database_schema({"credential_id": str(credential.pk)}, source_type=source_type)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_message in response.json()["message"]
        assert "sk_test_stored" not in response.content.decode()
        mock_validate.assert_not_called()
        assert PendingSourceCredential.objects.for_team(credential.team_id).filter(pk=credential.pk).exists()

    def test_database_schema_without_source_type_points_at_the_wizard(self):
        response = self._database_schema({"host": "localhost"}, source_type=None)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "source_type" in response.json()["message"]
        assert "external-data-sources-wizard" in response.json()["message"]

    @parameterized.expand(
        [
            ("setup", "setup/"),
            ("create", ""),
        ]
    )
    def test_consuming_another_team_members_credential_returns_400(self, _name, endpoint):
        teammate = self._create_user("teammate@posthog.com")
        credential = self._store_stripe_credential(created_by=teammate)
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{endpoint}",
            data={"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not found" in response.json()["message"]
        assert not ExternalDataSource.objects.exists()
        # The teammate's stash must survive untouched.
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.ensure_person_join")
    @patch("products.data_modeling.backend.models.datawarehouse_managed_viewset.DataWarehouseManagedViewSet.sync_views")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_create_with_stored_credential_targets_only_requested_schemas_and_consumes_it(
        self, mock_validate, _mock_sync_views, _mock_person_join
    ):
        credential = self._store_stripe_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "payload": {
                    "credential_id": str(credential.pk),
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        source = ExternalDataSource.objects.get(pk=response.json()["id"])
        # The stored secret was merged in server-side and used for validation.
        assert mock_validate.call_args.args[0].auth_method.stripe_secret_key == "sk_test_stored"
        # Unlike setup, create honors the caller's schemas: only the requested table syncs.
        should_sync = {s.name: s.should_sync for s in ExternalDataSchema.objects.filter(source_id=source.pk)}
        assert should_sync.get(STRIPE_CUSTOMER_RESOURCE_NAME) is True
        assert should_sync.get(STRIPE_SUBSCRIPTION_RESOURCE_NAME) in (False, None)
        # Stored credentials are single-use — consumed on successful create.
        assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Invalid Stripe API key"),
    )
    def test_create_with_stored_credential_failure_keeps_it(self, _mock_validate):
        credential = self._store_stripe_credential()
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            data={
                "source_type": "Stripe",
                "payload": {
                    "credential_id": str(credential.pk),
                    "schemas": [
                        {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                    ],
                },
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    def _create_stripe_source(self) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            created_by=self.user,
            prefix="reconnect",
            job_inputs={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_old"}},
        )

    def _reconnect(self, source: ExternalDataSource, credential_id: Any, **extra: Any):
        return self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"payload": {"credential_id": credential_id}, **extra},
            format="json",
        )

    @parameterized.expand([("rotated_secret", "api_key"), ("oauth_integration", "oauth")])
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_with_stored_credential_reconnects_the_source_and_consumes_it(
        self, _name: str, selection: str, mock_validate: MagicMock
    ) -> None:
        source = self._create_stripe_source()
        if selection == "oauth":
            integration_id = IntegrationManager.stripe.oauth.create(self.team.pk, external_id="acct_new", config={}).id
            stored_auth: dict[str, Any] = {"selection": "oauth", "stripe_integration_id": integration_id}
        else:
            stored_auth = {"selection": "api_key", "stripe_secret_key": "sk_test_rotated"}
        credential = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team, source_type="Stripe", payload={"auth_method": stored_auth}, created_by=self.user
        )

        response = self._reconnect(source, str(credential.pk))

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_validate.call_count == 1
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))["auth_method"]
        if selection == "oauth":
            assert stored["selection"] == "oauth"
            assert stored["stripe_integration_id"] == integration_id
            assert stored.get("stripe_secret_key") is None
        else:
            assert stored["stripe_secret_key"] == "sk_test_rotated"
        assert not PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    @parameterized.expand(
        [
            ("another_users_credential", {"created_by": "teammate"}, "not found or expired"),
            ("expired_credential", {"expires_at": "past"}, "not found or expired"),
            ("other_teams_credential", {"team": "other"}, "not found or expired"),
            ("source_type_mismatch", {"source_type": "Postgres"}, "is for 'Postgres', not 'Stripe'"),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_with_unusable_stored_credential_is_rejected(
        self, _name: str, overrides: dict[str, str], expected_detail: str, mock_validate: MagicMock
    ) -> None:
        source = self._create_stripe_source()
        team = Team.objects.create(organization=self.organization, name="other") if "team" in overrides else self.team
        created_by = self._create_user("teammate@posthog.com") if "created_by" in overrides else self.user
        credential = PendingSourceCredential.objects.for_team(team.pk).create(
            team=team,
            source_type=overrides.get("source_type", "Stripe"),
            payload={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_rotated"}},
            created_by=created_by,
            **({"expires_at": timezone.now() - timedelta(minutes=1)} if "expires_at" in overrides else {}),
        )

        response = self._reconnect(source, str(credential.pk))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "payload__credential_id"
        assert expected_detail in response.json()["detail"]
        mock_validate.assert_not_called()
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))["auth_method"]
        assert stored["stripe_secret_key"] == "sk_test_old"
        assert PendingSourceCredential.objects.for_team(team.pk).filter(pk=credential.pk).exists()

    @parameterized.expand(
        [
            ("missing_credential_id", {}, {"payload": {}}, "payload__credential_id"),
            # Inline job_inputs could pair the user's new secrets with a tunnel or host the user did not enter.
            (
                "inline_job_inputs",
                {},
                {"job_inputs": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_inline"}}},
                "payload",
            ),
            (
                "stored_credentials_reference",
                {"credentials_integration_id": "some-other-row"},
                {},
                "payload__credential_id",
            ),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_with_invalid_reconnect_request_is_rejected(
        self,
        _name: str,
        extra_stored: dict[str, Any],
        body: dict[str, Any],
        expected_attr: str,
        mock_validate: MagicMock,
    ) -> None:
        source = self._create_stripe_source()
        credential = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type="Stripe",
            payload={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_rotated"}, **extra_stored},
            created_by=self.user,
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={"payload": {"credential_id": str(credential.pk)}, **body},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == expected_attr
        mock_validate.assert_not_called()
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))["auth_method"]
        assert stored["stripe_secret_key"] == "sk_test_old"
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_with_stored_credential_drops_a_tunnel_the_user_did_not_enter(self, mock_validate: MagicMock) -> None:
        connection = {
            "host": "db.example.com",
            "port": "5432",
            "database": "mydb",
            "user": "dbuser",
            "schema": "public",
        }
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="reconnect_tunnel",
            job_inputs={
                **connection,
                "password": "old_password",
                "ssh_tunnel": {
                    "enabled": "True",
                    "host": "ssh.example.com",
                    "port": "22",
                    "auth": {"type": "password", "username": "sshuser", "password": "ssh_password"},
                },
            },
        )
        credential = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type="Postgres",
            payload={**connection, "password": "new_password"},
            created_by=self.user,
        )

        response = self._reconnect(source, str(credential.pk))

        assert response.status_code == status.HTTP_200_OK, response.json()
        validated_config = mock_validate.call_args.args[0]
        assert validated_config.password == "new_password"
        assert validated_config.ssh_tunnel is None or validated_config.ssh_tunnel.enabled is False
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))
        assert stored["password"] == "new_password"
        assert str((stored.get("ssh_tunnel") or {}).get("enabled", False)) == "False"
        assert not PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.snowflake.source.SnowflakeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_with_stored_credential_keeps_no_secret_the_user_left_blank(self, mock_validate: MagicMock) -> None:
        connection = {"account_id": "abc-123", "database": "MY_DB", "warehouse": "COMPUTE_WH", "schema": "PUBLIC"}
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Snowflake",
            created_by=self.user,
            prefix="reconnect_keypair",
            job_inputs={
                **connection,
                "auth_type": {
                    "selection": "keypair",
                    "user": "myuser",
                    "private_key": "old-encrypted-key",
                    "passphrase": "old-passphrase",
                },
            },
        )
        # The new key is not encrypted, so the user leaves the passphrase blank on the connect page.
        credential = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type="Snowflake",
            payload={
                **connection,
                "auth_type": {"selection": "keypair", "user": "myuser", "private_key": "new-key", "passphrase": ""},
            },
            created_by=self.user,
        )

        response = self._reconnect(source, str(credential.pk))

        assert response.status_code == status.HTTP_200_OK, response.json()
        validated_auth = mock_validate.call_args.args[0].auth_type
        assert validated_auth.private_key == "new-key"
        assert not validated_auth.passphrase
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))["auth_type"]
        assert stored["private_key"] == "new-key"
        assert not stored.get("passphrase")

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.clickhouse.source.ClickHouseSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_with_stored_credential_inherits_no_connection_field_the_user_left_out(
        self, mock_validate: MagicMock
    ) -> None:
        # An optional secret or TLS setting the stored payload omits must not come from the source, or the new
        # host would get the old password over a connection the connect page never checked.
        source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="ClickHouse",
            created_by=self.user,
            prefix="reconnect_clickhouse",
            job_inputs={
                "host": "old.example.com",
                "port": "8443",
                "database": "default",
                "user": "reader",
                "password": "old_password",
                "secure": "false",
                "verify": "false",
            },
        )
        credential = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type="ClickHouse",
            payload={"host": "new.example.com", "port": "8443", "database": "default", "user": "reader"},
            created_by=self.user,
        )

        response = self._reconnect(source, str(credential.pk))

        assert response.status_code == status.HTTP_200_OK, response.json()
        validated_config = mock_validate.call_args.args[0]
        assert validated_config.host == "new.example.com"
        assert not validated_config.password
        assert validated_config.secure is True
        assert validated_config.verify is True
        assert not SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk)).get("password")

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Invalid Stripe API key"),
    )
    def test_patch_with_stored_credential_that_fails_the_connection_check_keeps_it(
        self, _mock_validate: MagicMock
    ) -> None:
        source = self._create_stripe_source()
        credential = self._store_stripe_credential()

        response = self._reconnect(source, str(credential.pk))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))["auth_method"]
        assert stored["stripe_secret_key"] == "sk_test_old"
        assert PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=credential.pk).exists()


class TestPayloadSyncFrequency(SimpleTestCase):
    @parameterized.expand(
        [
            ("settable", "15min", timedelta(minutes=15)),
            # Below the 5-minute floor a schema update enforces, so creation falls back to the default.
            ("below_floor", "1min", timedelta(hours=6)),
            ("never", "never", timedelta(hours=6)),
            ("unknown", "2hour", timedelta(hours=6)),
            ("missing", None, timedelta(hours=6)),
        ]
    )
    def test_creation_takes_only_frequencies_a_schema_update_accepts(
        self, _name: str, frequency: str | None, expected: timedelta
    ) -> None:
        assert _payload_sync_frequency_interval(frequency) == expected


class TestExternalDataSourceStoreCredentials(APIBaseTest):
    def _store(self, source_type: str = "Stripe", payload: dict | None = None, **extra: str):
        return self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/store_credentials/",
            data={
                "source_type": source_type,
                "payload": payload
                if payload is not None
                else {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
                **extra,
            },
        )

    @parameterized.expand(
        [
            ("matching_prefill", "api_key", status.HTTP_201_CREATED),
            # The connect page shows prefilled settings read-only, so a changed one never reaches the live check.
            ("changed_prefill", "oauth", status.HTTP_400_BAD_REQUEST),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_store_credentials_for_a_migration_item_keeps_its_prefill(
        self, _name: str, prefilled_selection: str, expected_status: int, mock_validate: MagicMock
    ) -> None:
        migration = WarehouseMigration.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, provider=WarehouseMigration.Provider.FIVETRAN
        )
        item = WarehouseMigrationItem.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            migration=migration,
            vendor_connection_id="conn_stripe",
            vendor_service="stripe",
            name="stripe",
            verdict=WarehouseMigrationItem.Verdict.AS_IS,
            proposal={"source_type": "Stripe", "prefill": {"auth_method": {"selection": prefilled_selection}}},
        )

        response = self._store(migration_item_id=str(item.id))

        assert response.status_code == expected_status, response.json()
        assert mock_validate.called == (expected_status == status.HTTP_201_CREATED)
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert "auth_method.selection" in response.json()["message"]
            assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    @parameterized.expand([("unknown_item", False), ("other_team_item", True)])
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_store_credentials_for_an_unknown_migration_item_is_rejected(
        self, _name: str, other_team: bool, _mock_validate: MagicMock
    ) -> None:
        item_id = "01a1a3b0-0000-7000-8000-000000000009"
        if other_team:
            team = Team.objects.create(organization=self.organization)
            migration = WarehouseMigration.objects.for_team(team.pk).create(
                team_id=team.pk, provider=WarehouseMigration.Provider.FIVETRAN
            )
            item_id = str(
                WarehouseMigrationItem.objects.for_team(team.pk)
                .create(
                    team_id=team.pk,
                    migration=migration,
                    vendor_connection_id="conn_stripe",
                    vendor_service="stripe",
                    name="stripe",
                    verdict=WarehouseMigrationItem.Verdict.AS_IS,
                    proposal={"source_type": "Stripe", "prefill": {}},
                )
                .id
            )
        response = self._store(migration_item_id=item_id)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_store_credentials_creates_pending_credential_without_source(self, _mock_validate):
        response = self._store()
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        data = response.json()
        assert data["source_type"] == "Stripe"

        credential = PendingSourceCredential.objects.for_team(self.team.pk).get(pk=data["credential_id"])
        assert credential.team_id == self.team.pk
        assert credential.source_type == "Stripe"
        assert credential.payload["auth_method"]["stripe_secret_key"] == "sk_test_123"
        assert credential.created_by == self.user
        assert credential.expires_at > timezone.now()
        # Storing credentials must not create a source.
        assert not ExternalDataSource.objects.exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_store_credentials_purges_expired_credentials(self, _mock_validate):
        expired = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type="Stripe",
            payload={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_old"}},
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        response = self._store()
        assert response.status_code == status.HTTP_201_CREATED
        assert not PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=expired.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(False, "Invalid Stripe API key"),
    )
    def test_store_credentials_rejects_invalid_credentials(self, _mock_validate):
        response = self._store()
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid Stripe API key" in response.json()["message"]
        assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    def test_store_credentials_rejects_invalid_config(self):
        response = self._store(source_type="Postgres", payload={"host": "localhost"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid source config" in response.json()["message"]
        assert not PendingSourceCredential.objects.for_team(self.team.pk).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
        return_value=(True, None),
    )
    def test_stored_credentials_list_returns_metadata_only(self, _mock_validate):
        response = self._store()
        assert response.status_code == status.HTTP_201_CREATED

        list_response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/stored_credentials/")
        assert list_response.status_code == status.HTTP_200_OK
        results = list_response.json()
        assert len(results) == 1
        assert results[0]["credential_id"] == response.json()["credential_id"]
        assert results[0]["source_type"] == "Stripe"
        assert "sk_test_123" not in json.dumps(list_response.json())

    def test_stored_credentials_list_filters_by_source_type_and_hides_expired_other_teams_and_other_users(self):
        def _create(team, source_type, **kwargs):
            kwargs.setdefault("created_by", self.user)
            return PendingSourceCredential.objects.for_team(team.pk).create(
                team=team, source_type=source_type, payload={"key": "secret"}, **kwargs
            )

        stripe_credential = _create(self.team, "Stripe")
        _create(self.team, "Postgres")
        _create(self.team, "Stripe", expires_at=timezone.now() - timedelta(minutes=1))
        other_team = Team.objects.create(organization=self.organization, name="other")
        _create(other_team, "Stripe")
        # A teammate's credential in the same team must not be enumerable — its id would be a
        # consumable capability.
        _create(self.team, "Stripe", created_by=self._create_user("teammate@posthog.com"))

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/stored_credentials/?source_type=Stripe"
        )
        assert response.status_code == status.HTTP_200_OK
        results = response.json()
        assert [result["credential_id"] for result in results] == [str(stripe_credential.pk)]

    @parameterized.expand(
        [
            ("none_stored", [], "Postgres", 0, [], 0),
            ("one_match", [("Postgres", False)], "Postgres", 1, [], 0),
            ("several_matches", [("Postgres", False), ("Postgres", False)], "Postgres", 2, [], 0),
            ("other_spelling", [("Postgres", False)], "postgres", 0, ["Postgres"], 0),
            ("other_kind", [("Supabase", False), ("Postgres", False)], "Postgres", 1, ["Supabase"], 0),
            ("teammate_stored_it", [("Postgres", True)], "Postgres", 0, [], 1),
        ]
    )
    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.credential_store.report_user_action"
    )
    def test_stored_credentials_list_reports_what_the_lookup_found(
        self,
        _name,
        stored,
        requested_source_type,
        expected_count,
        expected_other_source_types,
        expected_other_user_count,
        mock_report,
    ):
        teammate = self._create_user("teammate@posthog.com")
        for source_type, by_teammate in stored:
            PendingSourceCredential.objects.for_team(self.team.pk).create(
                team=self.team,
                source_type=source_type,
                payload={"password": "hunter2"},
                created_by=teammate if by_teammate else self.user,
            )

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/stored_credentials/",
            {"source_type": requested_source_type},
        )

        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()) == expected_count
        mock_report.assert_called_once()
        assert mock_report.call_args.args[1] == "data warehouse stored credentials listed"
        properties = mock_report.call_args.args[2]
        assert properties == {
            "source_type": requested_source_type,
            "credential_count": expected_count,
            "other_source_types": expected_other_source_types,
            "other_user_credential_count": expected_other_user_count,
        }

    def test_stored_credentials_list_orders_newest_first(self):
        older = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team, source_type="Stripe", payload={"key": "secret"}, created_by=self.user
        )
        newer = PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team, source_type="Stripe", payload={"key": "secret"}, created_by=self.user
        )
        PendingSourceCredential.objects.for_team(self.team.pk).filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(hours=1)
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/stored_credentials/")
        assert response.status_code == status.HTTP_200_OK
        assert [result["credential_id"] for result in response.json()] == [str(newer.pk), str(older.pk)]


class TestGetOAuthIntegrationKinds(SimpleTestCase):
    """These kinds are what the OAuth accounts endpoint pins a caller-supplied integration id against, so
    a source whose OAuth field this fails to find would have its account listing rejected."""

    def test_collects_kinds_from_both_oauth_field_types(self):
        # A picker (`oauth-account-select`) and the plain `oauth` field it reads from, as the ad sources
        # declare them. GitHub lists accounts off the plain field alone, with no picker.
        fields = [
            SourceFieldOauthConfig(
                name="linkedin_ads_integration_id", label="Account", kind="linkedin-ads", required=True
            ),
            SourceFieldOauthAccountSelectConfig(
                name="account_id",
                label="Account ID",
                integrationField="linkedin_ads_integration_id",
                integrationKind="linkedin-ads",
                required=True,
            ),
            SourceFieldInputConfig(
                name="unrelated",
                label="Unrelated",
                type=SourceFieldInputConfigType.TEXT,
                required=False,
                placeholder="",
                secret=False,
            ),
        ]

        assert get_oauth_integration_kinds(cast(list, fields)) == {"linkedin-ads"}

    def test_finds_nested_oauth_fields(self):
        # No source nests its OAuth field today, but one that did would otherwise resolve to no kinds at
        # all and get its account listing 400'd.
        fields = [
            SourceFieldSwitchGroupConfig(
                name="advanced",
                label="Advanced",
                default=False,
                fields=cast(
                    list,
                    [
                        SourceFieldOauthConfig(
                            name="integration_id", label="Connection", kind="in-a-switch-group", required=True
                        )
                    ],
                ),
            ),
            SourceFieldSelectConfig(
                name="auth_method",
                label="Auth method",
                required=True,
                defaultValue="oauth",
                options=[
                    SourceFieldSelectConfigOption(
                        label="OAuth",
                        value="oauth",
                        fields=cast(
                            list,
                            [
                                SourceFieldOauthAccountSelectConfig(
                                    name="account_id",
                                    label="Account",
                                    integrationField="integration_id",
                                    integrationKind="in-a-select-option",
                                    required=True,
                                )
                            ],
                        ),
                    )
                ],
            ),
        ]

        assert get_oauth_integration_kinds(cast(list, fields)) == {"in-a-switch-group", "in-a-select-option"}

    def test_source_without_oauth_fields_has_no_kinds(self):
        fields = [
            SourceFieldInputConfig(
                name="host",
                label="Host",
                type=SourceFieldInputConfigType.TEXT,
                required=True,
                placeholder="",
                secret=False,
            )
        ]

        assert get_oauth_integration_kinds(cast(list, fields)) == set()


_VIEWS = "products.warehouse_sources.backend.presentation.views.external_data_source"


class TestOAuthAccountsEndpoint(APIBaseTest):
    _GSC_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.google_search_console.source"

    def setUp(self):
        super().setUp()
        # The endpoint requires manage access (it enumerates the provider's accounts), so default the
        # user to admin; the forbidden-member test drops back to MEMBER explicitly.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    def _url(self, source_type: str, integration_id: int) -> str:
        return (
            f"/api/environments/{self.team.pk}/external_data_sources/oauth_accounts/"
            f"?source_type={source_type}&integration_id={integration_id}"
        )

    def _gsc_integration(self) -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="google-search-console",
            config={},
            sensitive_config={"access_token": "ya29.test"},
            integration_id="gsc_test",
            created_by=self.user,
        )

    @staticmethod
    def _http_error(status_code: int) -> requests.HTTPError:
        response = requests.Response()
        response.status_code = status_code
        return requests.HTTPError(f"{status_code} Client Error", response=response)

    def test_lists_accounts_through_the_executor(self):
        integration = self._gsc_integration()
        executor = create_autospec(ConnectorExecutor, instance=True)
        executor.list_accounts.return_value = [
            IntegrationAccount(value="sc-domain:example.com", display_name="example.com")
        ]

        with patch(f"{_VIEWS}.oauth_accounts.get_executor", return_value=executor) as mock_get_executor:
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [account["value"] for account in response.json()["accounts"]] == ["sc-domain:example.com"]
        mock_get_executor.assert_called_once_with(self.team.pk)
        executor.list_accounts.assert_called_once_with(
            "GoogleSearchConsole", self.team.pk, kind="oauth", integration_id=integration.id, search=None
        )

    def test_regular_member_is_forbidden(self):
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()
        integration = self._gsc_integration()

        response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert "fill in the account yourself" in response.json()["detail"]

    def test_missing_params_returns_400(self):
        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/oauth_accounts/?source_type=GoogleSearchConsole"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_unknown_source_type_returns_400(self):
        response = self.client.get(self._url("NotARealSource", 1))
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_non_oauth_source_returns_400(self):
        response = self.client.get(self._url("Postgres", 1))
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    def test_oauth_source_without_listing_returns_400(self):
        # An OAuth source that hasn't implemented get_oauth_accounts passes the isinstance check but
        # raises NotImplementedError — it must surface as a 400, not an unhandled 500.
        response = self.client.get(self._url("Salesforce", 1))
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content

    @parameterized.expand(
        [
            ("integration_of_another_kind", "github", True),
            ("integration_of_another_team", "google-search-console", False),
            ("missing_integration", None, True),
        ]
    )
    def test_integration_the_source_cannot_use_is_rejected(self, _name: str, kind: str | None, same_team: bool):
        # Each source looks the integration up by (id, team_id) only, so this check is what stops a
        # token of another provider or another team from reaching the source's provider API.
        integration_id = 99999999
        if kind is not None:
            team = self.team if same_team else Team.objects.create(organization=self.organization)
            integration_id = Integration.objects.create(
                team=team,
                kind=kind,
                config={},
                sensitive_config={"access_token": "token"},
                integration_id=_name,
            ).id
        with patch(f"{self._GSC_MODULE}.GoogleSearchConsoleSource.get_oauth_accounts") as mock_list:
            response = self.client.get(self._url("GoogleSearchConsole", integration_id))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "reconnect" in str(response.json()).lower()
        mock_list.assert_not_called()

    @parameterized.expand(
        [
            ("not_implemented", NotImplementedError(), 400, "does not support listing"),
            (
                "listing_error",
                IntegrationAccountListingError("Reconnect the example account."),
                400,
                "Reconnect the example account.",
            ),
            ("unexpected_error", RuntimeError("boom"), 500, None),
        ]
    )
    def test_listing_failure_maps_to_status(
        self, _name: str, error: Exception, expected_status: int, expected_message: str | None
    ):
        integration = self._gsc_integration()
        with patch(f"{self._GSC_MODULE}.GoogleSearchConsoleSource.get_oauth_accounts", side_effect=error):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == expected_status, response.content
        if expected_message is not None:
            assert expected_message in str(response.json())

    @parameterized.expand(
        [
            ("non_empty_result_is_cached", [IntegrationAccount(value="site", display_name="Site")], 1),
            ("empty_result_is_not_cached", [], 2),
        ]
    )
    def test_listing_is_cached_unless_empty(self, _name: str, accounts: list[IntegrationAccount], expected_calls: int):
        integration = self._gsc_integration()
        with patch(
            f"{self._GSC_MODULE}.GoogleSearchConsoleSource.get_oauth_accounts", return_value=accounts
        ) as mock_list:
            first = self.client.get(self._url("GoogleSearchConsole", integration.id))
            second = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert first.status_code == second.status_code == status.HTTP_200_OK
        assert first.json() == second.json()
        assert mock_list.call_count == expected_calls

    def test_gsc_success_maps_sites_to_accounts(self):
        integration = self._gsc_integration()
        with (
            patch(f"{self._GSC_MODULE}.google_search_console_session"),
            patch(
                f"{self._GSC_MODULE}.list_sites",
                return_value=[{"siteUrl": "https://example.com/", "permissionLevel": "siteOwner"}],
            ),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["accounts"] == [
            {
                "value": "https://example.com/",
                "display_name": "https://example.com/",
                "is_primary": False,
                "badges": ["siteOwner"],
                "group": None,
                "secondary_text": None,
            }
        ]

    def test_search_filters_returned_accounts(self):
        # GSC ignores `search`, so the endpoint filters its returned list generically.
        integration = self._gsc_integration()
        with (
            patch(f"{self._GSC_MODULE}.google_search_console_session"),
            patch(
                f"{self._GSC_MODULE}.list_sites",
                return_value=[
                    {"siteUrl": "https://example.com/", "permissionLevel": "siteOwner"},
                    {"siteUrl": "https://other.org/", "permissionLevel": "siteOwner"},
                ],
            ),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id) + "&search=other")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [a["value"] for a in response.json()["accounts"]] == ["https://other.org/"]

    def test_github_lists_repositories_with_search(self):
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            config={},
            sensitive_config={"access_token": "gho_test"},
            integration_id="gh_test",
            created_by=self.user,
        )
        gh_path = "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GitHubIntegration"
        with patch(gh_path) as mock_gh:
            mock_gh.return_value.list_cached_repositories.return_value = ([{"full_name": "PostHog/posthog"}], False)
            response = self.client.get(self._url("Github", integration.id) + "&search=posthog")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [a["value"] for a in response.json()["accounts"]] == ["PostHog/posthog"]
        mock_gh.return_value.list_cached_repositories.assert_called_once_with(search="posthog", limit=100, offset=0)

    # A 401 is always a stale connection. A 403 without quota markers means the account can't read
    # any property, which is a different next step — see `_property_list_http_error`.
    @parameterized.expand(
        [
            (401, "reconnect your google account"),
            (403, "can't read any search console property"),
        ]
    )
    def test_gsc_auth_error_returns_actionable_400(self, status_code: int, expected_substring: str):
        integration = self._gsc_integration()
        with (
            patch(f"{self._GSC_MODULE}.google_search_console_session"),
            patch(f"{self._GSC_MODULE}.list_sites", side_effect=self._http_error(status_code)),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert expected_substring in str(response.json()).lower()

    def test_gsc_non_auth_http_error_is_not_swallowed(self):
        # Only 401/403 become an actionable 400 — any other status keeps surfacing as a 500 so a
        # genuine bug isn't masked by the auth handling. Restores the parity the old endpoint test had.
        integration = self._gsc_integration()
        with (
            patch(f"{self._GSC_MODULE}.google_search_console_session"),
            patch(f"{self._GSC_MODULE}.list_sites", side_effect=self._http_error(500)),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, response.content

    def test_gsc_unexpected_error_is_not_swallowed(self):
        # A non-actionable runtime failure inside listing must surface as a 500, not a 400 — a bare
        # exception is a server bug, not bad user input.
        integration = self._gsc_integration()
        with (
            patch(f"{self._GSC_MODULE}.google_search_console_session"),
            patch(f"{self._GSC_MODULE}.list_sites", side_effect=RuntimeError("boom")),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR, response.content

    def test_gsc_revoked_token_returns_actionable_400(self):
        # The lazy OAuth refresh raises RefreshError when the stored token is revoked/expired; it must
        # become an actionable 400, not an unhandled 500.
        integration = self._gsc_integration()
        with (
            patch(f"{self._GSC_MODULE}.google_search_console_session"),
            patch(f"{self._GSC_MODULE}.list_sites", side_effect=RefreshError("invalid_grant")),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "reconnect the integration" in str(response.json()).lower()

    def test_gsc_missing_integration_returns_400(self):
        # google_search_console_session raises IntegrationNotFound for a missing/foreign id — it
        # must surface as an actionable 400, not a 500. (Mocked rather than hitting the real session,
        # whose lazy credential load calls close_old_connections and would drop the test connection.)
        integration = self._gsc_integration()
        with patch(
            f"{self._GSC_MODULE}.google_search_console_session",
            side_effect=IntegrationNotFound(),
        ):
            response = self.client.get(self._url("GoogleSearchConsole", integration.id))

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert "reconnect" in str(response.json()).lower()


_PREVIEW_MANIFEST = {
    "client": {
        "base_url": "https://api.example.com",
        "auth": {"type": "api_key", "name": "key", "location": "query"},
    },
    "resources": [
        {"name": "users", "primary_key": "id", "endpoint": {"path": "/users", "data_selector": "data"}},
    ],
}


class TestGetCredentialAccountFieldNames(SimpleTestCase):
    """This set is the allowlist the credential accounts endpoint enforces, so a field it fails to
    find is one the picker can never send, and a field it wrongly includes is one a caller can push
    into `parse_config`."""

    def test_collects_declared_credential_fields(self):
        fields = [
            SourceFieldCredentialAccountSelectConfig(
                name="ad_account_id",
                label="Ad account ID",
                credentialFields=["client_id", "private_key"],
                required=False,
            ),
            SourceFieldInputConfig(
                name="private_key",
                label="Private key",
                type=SourceFieldInputConfigType.TEXTAREA,
                required=True,
                placeholder="",
                secret=True,
            ),
        ]

        assert get_credential_account_field_names(cast(list, fields)) == {"client_id", "private_key"}

    def test_finds_fields_nested_under_a_select_option(self):
        # A source offering two auth methods would otherwise resolve to an empty allowlist, which the
        # endpoint reads as "no picker" and rejects.
        fields = [
            SourceFieldSelectConfig(
                name="auth_method",
                label="Auth method",
                defaultValue="key_pair",
                required=True,
                options=[
                    SourceFieldSelectConfigOption(
                        label="Key pair",
                        value="key_pair",
                        fields=[
                            SourceFieldCredentialAccountSelectConfig(
                                name="ad_account_id",
                                label="Ad account ID",
                                credentialFields=["client_id"],
                                required=False,
                            )
                        ],
                    )
                ],
            )
        ]

        assert get_credential_account_field_names(cast(list, fields)) == {"client_id"}

    def test_a_source_with_no_picker_declares_nothing(self):
        fields = [
            SourceFieldInputConfig(
                name="api_key",
                label="API key",
                type=SourceFieldInputConfigType.PASSWORD,
                required=True,
                placeholder="",
                secret=True,
            )
        ]

        assert get_credential_account_field_names(cast(list, fields)) == set()


class TestCredentialAccountsEndpoint(APIBaseTest):
    _CREDENTIALS = {
        "client_id": "client-example",
        "private_key": "-----BEGIN EC PRIVATE KEY-----\nkey\n-----END EC PRIVATE KEY-----",
    }

    def setUp(self):
        super().setUp()
        # Same disclosure concern as the OAuth picker, so the endpoint requires manage access.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    @property
    def _url(self) -> str:
        return f"/api/environments/{self.team.pk}/external_data_sources/credential_accounts/"

    def _post(self, credentials: dict[str, str]):
        return self.client.post(
            self._url, {"source_type": ExternalDataSourceType.TRINO, "credentials": credentials}, format="json"
        )

    def test_lists_the_accounts_the_credentials_can_read(self):
        with (
            patch.object(SourceRegistry, "get_source", return_value=_CredentialPickerSource()),
            patch.object(_CredentialPickerSource, "get_credential_accounts") as mock_accounts,
        ):
            mock_accounts.return_value = [
                IntegrationAccount(value="1111111", display_name="Example Retail"),
                IntegrationAccount(value="2222222", display_name="Example Retail Apps"),
            ]
            response = self._post(self._CREDENTIALS)

        assert response.status_code == status.HTTP_200_OK
        assert [account["value"] for account in response.json()["accounts"]] == ["1111111", "2222222"]
        assert mock_accounts.call_args.args[0].client_id == "client-example"

    def test_lists_accounts_through_the_executor(self):
        executor = create_autospec(ConnectorExecutor, instance=True)
        executor.list_accounts.return_value = [IntegrationAccount(value="1111111", display_name="Example")]

        with (
            patch.object(SourceRegistry, "get_source", return_value=_CredentialPickerSource()),
            patch(f"{_VIEWS}.oauth_accounts.get_executor", return_value=executor) as mock_get_executor,
        ):
            response = self._post(self._CREDENTIALS)

        assert response.status_code == status.HTTP_200_OK, response.content
        assert [account["value"] for account in response.json()["accounts"]] == ["1111111"]
        mock_get_executor.assert_called_once_with(self.team.pk)
        executor.list_accounts.assert_called_once_with(
            ExternalDataSourceType.TRINO, self.team.pk, kind="credential", config=ANY, api_version=None
        )
        assert executor.list_accounts.call_args.kwargs["config"].client_id == "client-example"

    def test_a_credential_field_the_source_did_not_declare_is_rejected(self):
        # The allowlist is the only thing standing between this endpoint and an arbitrary-config
        # proxy: everything in `credentials` is handed to the source's own `parse_config`.
        with (
            patch.object(SourceRegistry, "get_source", return_value=_CredentialPickerSource()),
            patch.object(_CredentialPickerSource, "get_credential_accounts") as mock_accounts,
        ):
            response = self._post({**self._CREDENTIALS, "account_id": "555"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "account_id" in response.json()["detail"]
        mock_accounts.assert_not_called()

    def test_a_source_without_a_credential_picker_is_rejected(self):
        response = self.client.post(
            self._url, {"source_type": "Stripe", "credentials": {"stripe_secret_key": "sk_test"}}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_unknown_source_type_is_rejected(self):
        response = self.client.post(self._url, {"source_type": "NotASource", "credentials": {}}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_a_provider_rejection_is_a_400_carrying_its_message(self):
        # Without the `IntegrationAccountListingError` catch this 500s, and the user setting the
        # source up sees an opaque server error instead of the reason their key was refused.
        with (
            patch.object(SourceRegistry, "get_source", return_value=_CredentialPickerSource()),
            patch.object(_CredentialPickerSource, "get_credential_accounts") as mock_accounts,
        ):
            mock_accounts.side_effect = IntegrationAccountListingError("The provider rejected the signed key.")
            response = self._post(self._CREDENTIALS)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "The provider rejected the signed key." in response.json()["detail"]

    def test_regular_member_is_forbidden(self):
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

        with patch.object(SourceRegistry, "get_source", return_value=_CredentialPickerSource()):
            response = self._post(self._CREDENTIALS)

        assert response.status_code == status.HTTP_403_FORBIDDEN


class TestExternalDataSourcePreviewAndCustomPayload(APIBaseTest):
    def _url(self, action: str) -> str:
        return f"/api/environments/{self.team.pk}/external_data_sources/{action}/"

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.preview_resource"
    )
    def test_preview_resource_happy_path(self, mock_preview):
        mock_preview.return_value = PreviewResult(
            rows=[{"id": 1, "name": "a"}],
            row_count=1,
            columns=[{"name": "id", "type": "integer"}, {"name": "name", "type": "string"}],
            error=None,
        )

        response = self.client.post(
            self._url("preview_resource"),
            data={
                "source_type": "Custom",
                "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST), "auth_api_key": "sk_test"},
                "resource_name": "users",
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        assert body["row_count"] == 1
        assert body["rows"] == [{"id": 1, "name": "a"}]
        assert body["columns"] == [{"name": "id", "type": "integer"}, {"name": "name", "type": "string"}]
        assert body["error"] is None
        assert mock_preview.call_args.args[2] == "users"
        assert mock_preview.call_args.args[3] == PREVIEW_DEFAULT_ROWS

    def test_preview_resource_goes_through_the_executor(self):
        executor = create_autospec(ConnectorExecutor, instance=True)
        executor.preview_resource.return_value = PreviewResult(rows=[], row_count=0, columns=[], error=None)

        with patch(f"{_VIEWS}.source_setup.get_executor", return_value=executor) as mock_get_executor:
            response = self.client.post(
                self._url("preview_resource"),
                data={
                    "source_type": "Custom",
                    "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST)},
                    "resource_name": "users",
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_get_executor.assert_called_once_with(self.team.pk)
        executor.preview_resource.assert_called_once_with(
            "Custom", ANY, self.team.pk, "users", PREVIEW_DEFAULT_ROWS, owner_user_id=self.user.pk
        )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.preview_resource"
    )
    def test_preview_resource_forwards_explicit_limit(self, mock_preview):
        mock_preview.return_value = PreviewResult(rows=[], row_count=0, columns=[], error=None)

        response = self.client.post(
            self._url("preview_resource"),
            data={
                "source_type": "Custom",
                "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST)},
                "resource_name": "users",
                "limit": 25,
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert mock_preview.call_args.args[3] == 25

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.preview_resource"
    )
    def test_preview_resource_manifest_error_returns_400(self, mock_preview):
        mock_preview.side_effect = ManifestValidationError("resources[0].endpoint.path: must not be empty")

        response = self.client.post(
            self._url("preview_resource"),
            data={
                "source_type": "Custom",
                "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST)},
                "resource_name": "users",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "must not be empty" in response.json()["message"]

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.preview_resource"
    )
    def test_preview_resource_fetch_error_returns_200_with_error(self, mock_preview):
        mock_preview.return_value = PreviewResult(rows=[], row_count=0, columns=[], error="could not reach host")

        response = self.client.post(
            self._url("preview_resource"),
            data={
                "source_type": "Custom",
                "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST)},
                "resource_name": "users",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["error"] == "could not reach host"
        assert response.json()["rows"] == []

    def test_preview_resource_non_custom_source_returns_400(self):
        response = self.client.post(
            self._url("preview_resource"),
            data={"source_type": "Stripe", "payload": {"api_key": "sk"}, "resource_name": "charges"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not supported" in response.json()["message"]

    def test_preview_resource_limit_over_cap_returns_400(self):
        response = self.client.post(
            self._url("preview_resource"),
            data={
                "source_type": "Custom",
                "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST)},
                "resource_name": "users",
                "limit": PREVIEW_MAX_ROWS + 1,
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_database_schema_accepts_custom_payload(self, _mock_validate):
        response = self.client.post(
            self._url("database_schema"),
            data={
                "source_type": "Custom",
                "manifest_json": json.dumps(_PREVIEW_MANIFEST),
                "auth_api_key": "sk_test",
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [table["table"] for table in response.json()] == ["users"]

    @patch(
        "products.warehouse_sources.backend.presentation.views.external_data_source.base.trigger_external_data_source_workflow"
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.custom.source.CustomSource.validate_credentials",
        return_value=(True, None),
    )
    def test_setup_accepts_custom_payload(self, _mock_validate, _mock_trigger):
        response = self.client.post(
            self._url("setup"),
            data={
                "source_type": "Custom",
                "payload": {"manifest_json": json.dumps(_PREVIEW_MANIFEST), "auth_api_key": "sk_test"},
                "prefix": "custom_preview_",
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        source = ExternalDataSource.objects.get(id=response.json()["id"])
        assert source.source_type == "Custom"


class TestGetDirectConnectionMetadata(SimpleTestCase):
    def _source_impl(self, error: Exception, non_retryable: dict | None = None) -> Mock:
        impl = Mock()
        impl.get_connection_metadata.side_effect = error
        impl.get_non_retryable_errors.return_value = non_retryable or {}
        return impl

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.helpers.capture_exception")
    def test_expected_connection_error_is_not_captured(self, mock_capture):
        # An unreachable customer host fails the best-effort metadata probe — already surfaced by
        # credential validation, so it must degrade to the fallback without flooding error tracking.
        impl = self._source_impl(
            psycopg.OperationalError('connection to server at "192.0.2.1", port 5432 failed: Network is unreachable')
        )
        fallback = {"database": "existing"}

        result = get_direct_connection_metadata(source_impl=impl, source_config=Mock(), team_id=1, fallback=fallback)

        self.assertEqual(result, fallback)
        mock_capture.assert_not_called()

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.helpers.capture_exception")
    def test_unexpected_error_is_still_captured(self, mock_capture):
        error = ValueError("unexpected bug in metadata probe")
        impl = self._source_impl(error)

        result = get_direct_connection_metadata(source_impl=impl, source_config=Mock(), team_id=1, fallback=None)

        self.assertEqual(result, {})
        mock_capture.assert_called_once_with(error)

    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.helpers.capture_exception")
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.clickhouse.source.get_clickhouse_connection_metadata",
        return_value={"database": "analytics", "engine": "clickhouse", "version": "24.8"},
    )
    def test_clickhouse_source_returns_live_metadata(self, _mock_fetch, mock_capture):
        source = ClickHouseSource()
        config = source.parse_config(
            {"host": "ch.example.com", "port": 8443, "database": "analytics", "user": "reader", "password": "secret"}
        )

        result = get_direct_connection_metadata(
            source_impl=source,
            source_config=config,
            team_id=1,
            fallback={"database": "stale"},
        )

        self.assertEqual(result, {"database": "analytics", "engine": "clickhouse", "version": "24.8"})
        mock_capture.assert_not_called()


class TestHasPreservedCredentials(SimpleTestCase):
    # A group declared with a hyphen is persisted under its underscore variant, so a gate that
    # only looked up the declared spelling would miss the stored secret and let a host change
    # through without forcing re-entry.
    @parameterized.expand([("temporary-dataset",), ("temporary_dataset",)])
    def test_finds_a_secret_stored_under_either_spelling(self, stored_key: str) -> None:
        preserved = has_preserved_credentials(
            {stored_key: {"enabled": True, "api_key": "stored"}},
            {"host": "new-host"},
            {"api_key"},
            nested_containers=("temporary-dataset",),
        )

        assert preserved is True


class TestMergeSshTunnel(SimpleTestCase):
    STORED_LEGACY = {
        "enabled": "True",
        "host": "ssh.example.com",
        "port": "22",
        "auth_type": {"selection": "password", "username": "sshuser", "password": "stored_ssh_password"},
    }

    def test_retarget_with_new_auth_drops_the_legacy_auth(self) -> None:
        merged = merge_ssh_tunnel(
            self.STORED_LEGACY,
            {"host": "new-ssh.example.com", "auth": {"selection": "password", "username": "u", "password": "new"}},
        )

        assert merged == {
            "enabled": "True",
            "host": "new-ssh.example.com",
            "port": "22",
            "auth": {"selection": "password", "username": "u", "password": "new"},
        }

    def test_same_endpoint_keeps_the_stored_secret_under_auth(self) -> None:
        merged = merge_ssh_tunnel(
            self.STORED_LEGACY, {"host": "ssh.example.com", "port": 22, "auth": {"selection": "password"}}
        )

        assert merged["auth"] == {"selection": "password", "password": "stored_ssh_password"}
        assert "auth_type" not in merged

    @parameterized.expand(
        [
            ("host_without_auth", {"host": "new-ssh.example.com"}),
            ("host_with_auth_but_no_secret", {"host": "new-ssh.example.com", "auth": {"username": "sshuser"}}),
            ("port_without_secret", {"port": 2222, "auth": {"selection": "password", "username": "sshuser"}}),
            (
                "conflicting_auth_and_auth_type",
                {
                    "auth": {"selection": "password", "password": "new"},
                    "auth_type": {"selection": "password", "password": "other"},
                },
            ),
            ("auth_not_an_object", {"auth": "password"}),
        ]
    )
    def test_rejects_update(self, _name: str, incoming: dict) -> None:
        with self.assertRaises(ValidationError):
            merge_ssh_tunnel(self.STORED_LEGACY, incoming)


class TestGithubMultiRepoPatch(APIBaseTest):
    def _create_github_source(self, job_inputs: dict) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Github",
            created_by=self.user,
            prefix="gh",
            job_inputs=job_inputs,
        )

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GithubSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_adding_repo_creates_qualified_rows_and_pins_legacy_marker(self, _mock_validate):
        source = self._create_github_source(
            {
                "auth_method": {"selection": "pat", "personal_access_token": "ghp_secret"},
                "repository": "org/repo",
            }
        )
        legacy_row = ExternalDataSchema.objects.create(
            team_id=self.team.pk, source_id=source.pk, name="issues", should_sync=True
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
            data={
                "job_inputs": {
                    "auth_method": {"selection": "pat"},
                    "repositories": ["org/repo", "acme/other"],
                    # A client must not be able to re-point the bare-naming marker: renaming it
                    # would detach the legacy rows' tables.
                    "repository": "attacker/override",
                }
            },
        )
        assert response.status_code == 200, response.json()

        source.refresh_from_db()
        assert source.job_inputs["repository"] == "org/repo"
        assert source.job_inputs["repositories"] == ["org/repo", "acme/other"]

        legacy_row.refresh_from_db()
        assert legacy_row.should_sync is True
        assert legacy_row.name == "issues"

        new_row = ExternalDataSchema.objects.get(team_id=self.team.pk, source_id=source.pk, name="acme/other.issues")
        assert new_row.should_sync is False
        assert new_row.sync_type_config.get("schema_metadata") == {
            "source_repository": "acme/other",
            "source_endpoint": "issues",
        }
        # The legacy repo keeps bare names — no qualified duplicates for it.
        assert not ExternalDataSchema.objects.filter(
            team_id=self.team.pk, source_id=source.pk, name="org/repo.issues"
        ).exists()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GithubSource.delete_webhooks_for_repositories",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GithubSource.ensure_webhooks_for_repositories",
        return_value=[],
    )
    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.github.source.GithubSource.validate_credentials",
        return_value=(True, None),
    )
    def test_patch_repo_change_reconciles_webhooks_and_prunes_mapping(self, _mock_validate, mock_ensure, mock_delete):
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction
        from products.warehouse_sources.backend.temporal.data_imports.sources.github.webhook_template import (
            template as github_webhook_template,
        )

        source = self._create_github_source(
            {
                "auth_method": {"selection": "pat", "personal_access_token": "ghp_secret"},
                "repository": "org/repo",
                "repositories": ["org/repo", "acme/other"],
            }
        )
        legacy_webhook_row = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="workflow_runs",
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
        )
        removed_webhook_row = ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source_id=source.pk,
            name="acme/other.workflow_runs",
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.WEBHOOK,
            sync_type_config={
                "schema_metadata": {"source_repository": "acme/other", "source_endpoint": "workflow_runs"}
            },
        )
        hog_function = HogFunction.objects.create(
            team=self.team,
            type="warehouse_source_webhook",
            name="GitHub webhook",
            enabled=True,
            inputs_schema=github_webhook_template.inputs_schema,
            inputs={
                "source_id": {"value": str(source.pk)},
                "schema_mapping": {
                    "value": {
                        "workflow_run": str(legacy_webhook_row.id),
                        "acme/other.workflow_run": str(removed_webhook_row.id),
                    }
                },
                "signing_secret": {"value": "sekret"},
            },
        )

        # Retiring a removed repo's rows finishes after the commit, so run the callbacks.
        with (
            patch("products.data_warehouse.backend.facade.api.pause_external_data_schedule"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={
                    "job_inputs": {
                        "auth_method": {"selection": "pat"},
                        "repositories": ["org/repo", "new/repo"],
                    }
                },
            )
        assert response.status_code == 200, response.json()

        # New repo's hooks are pinned to the source's existing secret; removed repo's hook deleted.
        assert mock_ensure.call_args.args[3] == ["new/repo"]
        assert mock_ensure.call_args.args[4] == "sekret"
        assert mock_delete.call_args.args[3] == ["acme/other"]

        # Mapping is rewritten, pruning the removed repo — a merge would leave its key routing
        # events into a disabled schema forever.
        hog_function.refresh_from_db()
        assert hog_function.inputs is not None
        mapping = hog_function.inputs["schema_mapping"]["value"]
        assert mapping == {"workflow_run": str(legacy_webhook_row.id)}

        removed_webhook_row.refresh_from_db()
        assert removed_webhook_row.deleted is True or removed_webhook_row.should_sync is False


class TestBigQuerySwitchGroups(APIBaseTest):
    def _create_bigquery_source(self, job_inputs: dict[str, Any]) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="BigQuery",
            created_by=self.user,
            prefix="bq",
            job_inputs={
                "auth_type": {
                    "selection": "key_file",
                    "key_file": {
                        "project_id": "project_id",
                        "private_key_id": "private_key_id",
                        "private_key": "private_key",
                        "client_email": "client_email",
                        "token_uri": "token_uri",
                    },
                },
                "dataset_id": "my_dataset",
                **job_inputs,
            },
        )

    # A source saved since migration 0807 stores "temporary_dataset"; one untouched since stores
    # "temporary-dataset". The settings form only looks for the declared, hyphenated name.
    @parameterized.expand([("temporary-dataset",), ("temporary_dataset",)])
    def test_temporary_dataset_reads_back_under_the_declared_name(self, stored_key: str) -> None:
        source = self._create_bigquery_source({stored_key: {"enabled": True, "temporary_dataset_id": "tmp_dataset"}})

        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/")
        assert response.status_code == status.HTTP_200_OK

        job_inputs = response.json()["job_inputs"]
        assert job_inputs["temporary-dataset"]["temporary_dataset_id"] == "tmp_dataset"
        assert job_inputs["temporary-dataset"]["enabled"] == "True"
        # A leftover second spelling would win the settings form's merge and blank the field.
        assert "temporary_dataset" not in job_inputs

    @parameterized.expand(
        [
            ("temporary-dataset", "temporary_dataset", False, "temporary_dataset_id", "tmp_dataset"),
            ("use_custom_region", "use_custom_region", False, "region", "us-east1"),
            ("dataset_project", "dataset_project", True, "dataset_project_id", "other_project"),
        ]
    )
    def test_toggling_a_switch_group_keeps_its_stored_value(
        self, group_key: str, stored_key: str, enabled: bool, nested_key: str, nested_value: str
    ) -> None:
        source = self._create_bigquery_source(
            {
                "temporary_dataset": {"enabled": True, "temporary_dataset_id": "tmp_dataset"},
                "use_custom_region": {"enabled": True, "region": "us-east1"},
                "dataset_project": {"enabled": False, "dataset_project_id": "other_project"},
            }
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
            return_value=(True, None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": {group_key: {"enabled": enabled}}},
            )

        assert response.status_code == status.HTTP_200_OK, response.json()

        source.refresh_from_db()
        config = BigQuerySourceConfig.from_dict(SourceInputsStore.load(source))
        group = getattr(config, stored_key)
        assert group is not None
        assert group.enabled is enabled
        assert getattr(group, nested_key) == nested_value

    def test_enabling_a_group_the_source_never_stored_keeps_the_submitted_value(self) -> None:
        source = self._create_bigquery_source({})

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
            return_value=(True, None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": {"temporary-dataset": {"enabled": True, "temporary_dataset_id": "first_dataset"}}},
            )

        assert response.status_code == status.HTTP_200_OK, response.json()

        source.refresh_from_db()
        config = BigQuerySourceConfig.from_dict(source.job_inputs)
        assert config.temporary_dataset is not None
        assert config.temporary_dataset.enabled is True
        assert config.temporary_dataset.temporary_dataset_id == "first_dataset"

    # Merging a non-dict group would raise a TypeError and surface as a 500.
    def test_a_switch_group_that_is_not_an_object_is_rejected(self) -> None:
        source = self._create_bigquery_source(
            {"temporary_dataset": {"enabled": True, "temporary_dataset_id": "tmp_dataset"}}
        )

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.bigquery.source.BigQuerySource.validate_credentials",
            return_value=(True, None),
        ):
            response = self.client.patch(
                f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/",
                data={"job_inputs": {"temporary-dataset": "not-an-object"}},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


class TestFanoutParentCreation(APIBaseTest):
    """Source creation places no fan-out constraint on the schema selection: any combination of
    parent and child creates, and the run-time gate decides per run whether the child can read
    its parent from the warehouse."""

    def _post_stripe_source(self, schemas: list[dict]):
        with patch.object(StripeSource, "validate_credentials", return_value=(True, None)):
            return self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={
                    "source_type": "Stripe",
                    "created_via": "web",
                    "payload": {
                        "auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"},
                        "schemas": schemas,
                    },
                },
            )

    def test_create_accepts_child_when_parent_also_selected(self):
        response = self._post_stripe_source(
            [
                {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": True, "sync_type": "full_refresh"},
                {
                    "name": STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
                    "should_sync": True,
                    "sync_type": "full_refresh",
                },
            ]
        )

        assert response.status_code == 201, response.json()
        source = ExternalDataSource.objects.get(team_id=self.team.pk)
        should_sync_by_name = {
            schema.name: schema.should_sync
            for schema in ExternalDataSchema.objects.filter(team_id=self.team.pk, source_id=source.id)
        }
        assert should_sync_by_name[STRIPE_CUSTOMER_RESOURCE_NAME] is True
        assert should_sync_by_name[STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME] is True

    @parameterized.expand(
        [
            ("unconfigured_parent", {"name": STRIPE_CUSTOMER_RESOURCE_NAME, "should_sync": False}),
            ("missing_parent", None),
        ]
    )
    def test_create_accepts_child_without_a_usable_parent(self, _name, parent_entry):
        # Selecting only the child is a supported setup: it syncs off the parent API, exactly as
        # it does today. Refusing it here would force the customer to pay for parent rows.
        schemas = [
            {
                "name": STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME,
                "should_sync": True,
                "sync_type": "full_refresh",
            }
        ]
        if parent_entry is not None:
            schemas.insert(0, parent_entry)

        response = self._post_stripe_source(schemas)

        assert response.status_code == 201, response.json()
        assert (
            ExternalDataSchema.objects.get(
                team_id=self.team.pk, name=STRIPE_CUSTOMER_BALANCE_TRANSACTION_RESOURCE_NAME
            ).should_sync
            is True
        )


class TestAlphaVantageTranscriptSetup(APIBaseTest):
    @patch(
        "products.warehouse_sources.sources.alpha_vantage.source.validate_alpha_vantage_credentials",
        return_value=True,
    )
    def test_create_rejects_transcript_sync_without_quarter(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/",
            {
                "source_type": "AlphaVantage",
                "payload": {
                    "api_key": "test-key",
                    "symbols": "ACME",
                    "schemas": [{"name": "earnings_call_transcript", "should_sync": True, "sync_type": "full_refresh"}],
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["code"] == "invalid_config"
        assert "Enter an earnings call quarter" in response.json()["message"]
        assert not ExternalDataSource.objects.filter(team=self.team, source_type="AlphaVantage").exists()

    def test_update_rejects_enabling_transcript_sync_without_quarter(self):
        source = SourceInputsStore.create(
            team=self.team, source_type="AlphaVantage", inputs={"api_key": "test-key", "symbols": "ACME"}
        )
        schema = ExternalDataSchema.objects.create(
            team=self.team,
            source=source,
            name="earnings_call_transcript",
            should_sync=False,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
            sync_frequency_interval=timedelta(days=1),
        )

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_schemas/{schema.id}/",
            {"should_sync": True},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "Enter an earnings call quarter" in response.json()["detail"]
        schema.refresh_from_db()
        assert not schema.should_sync


class TestRefreshSchemasErrorClassification(SimpleTestCase):
    def test_a_rejected_host_returns_the_guidance_without_a_source_registry(self) -> None:
        message, is_expected = _classify_refresh_schemas_error(
            None, HostNotAllowedError("Database host not allowed: resolves to a private address")
        )

        assert message == DATABASE_HOST_NOT_ALLOWED_GUIDANCE
        assert is_expected is True


SOURCE_SETUP_MODULE = "products.warehouse_sources.backend.presentation.views.external_data_source.source_setup"


class TestSourceRegistryBackedFields(SimpleTestCase):
    @parameterized.expand(
        [
            ("removed_vendor", "Delighted", False),
            ("unknown_plugin_key", "NotARegisteredSource", False),
            ("registered_webhook_source", ExternalDataSourceType.STRIPE.value, True),
        ]
    )
    def test_fields_fall_back_without_reporting_an_unregistered_source_type(
        self, _name: str, source_type: str, supports_webhooks: bool
    ) -> None:
        serializer = ExternalDataSourceSerializers()
        instance = ExternalDataSource(source_type=source_type)

        with patch(f"{SOURCE_SETUP_MODULE}.capture_exception") as mock_capture_exception:
            assert serializer.get_supports_webhooks(instance) is supports_webhooks
            assert serializer.get_file_name(instance) is None

        mock_capture_exception.assert_not_called()

    def test_file_name_still_reports_an_error_from_a_registered_source(self) -> None:
        serializer = ExternalDataSourceSerializers()
        instance = ExternalDataSource(source_type=ExternalDataSourceType.STRIPE.value)
        error = RuntimeError("boom")

        with (
            patch(f"{SOURCE_SETUP_MODULE}.SourceRegistry.get_source") as mock_get_source,
            patch(f"{SOURCE_SETUP_MODULE}.capture_exception") as mock_capture_exception,
        ):
            mock_get_source.return_value.uploaded_file_name.side_effect = error
            assert serializer.get_file_name(instance) is None

        mock_capture_exception.assert_called_once_with(error)


class TestExternalDataSourceAPIKeyScopes(APIBaseTest):
    def _make_api_key(self, scopes: list[str]) -> str:
        value = generate_random_token_personal()
        PersonalAPIKey.objects.create(user=self.user, label="test", secure_value=hash_key_value(value), scopes=scopes)
        return value

    @parameterized.expand(
        [
            ("external_data_source:write", True),
            ("external_data_source:read", False),
        ]
    )
    def test_bulk_update_schemas_is_a_write_action(self, scope: str, should_have_access: bool) -> None:
        source = ExternalDataSource.objects.create(
            team=self.team,
            source_type="Stripe",
            job_inputs={"stripe_secret_key": "123"},
        )
        schema = ExternalDataSchema.objects.create(
            name="BalanceTransaction",
            team=self.team,
            source=source,
            should_sync=True,
            sync_type=ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        self.client.force_authenticate(None)

        response = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/bulk_update_schemas/",
            {"schemas": [{"id": str(schema.id), "should_sync": False}]},
            format="json",
            headers={"authorization": f"Bearer {self._make_api_key([scope])}"},
        )

        if should_have_access:
            assert response.status_code != status.HTTP_403_FORBIDDEN, response.content
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    @parameterized.expand(
        [
            (f"{action}_{scope_name}", action, scope, should_have_access)
            for action in ("enable_cdc", "disable_cdc", "repair_cdc", "resume_cdc", "update_cdc_settings")
            for scope_name, scope, should_have_access in (
                ("write", "external_data_source:write", True),
                ("read", "external_data_source:read", False),
            )
        ]
    )
    def test_cdc_actions_are_write_actions(self, _name: str, action: str, scope: str, should_have_access: bool) -> None:
        source = _make_postgres_source(self.team.pk, self.user)
        self.client.force_authenticate(None)

        response = self.client.post(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/{action}/",
            {"cdc_management_mode": "invalid"},
            format="json",
            headers={"authorization": f"Bearer {self._make_api_key([scope])}"},
        )

        if should_have_access:
            assert response.status_code != status.HTTP_403_FORBIDDEN, response.content
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    @parameterized.expand(
        [
            ("external_data_source:read", True),
            ("external_data_source:write", True),
            ("another_resource:read", False),
        ]
    )
    def test_direct_connection_options_is_a_read_action(self, scope: str, should_have_access: bool) -> None:
        self.client.force_authenticate(None)

        response = self.client.get(
            f"/api/environments/{self.team.pk}/external_data_sources/direct_connection_options/",
            headers={"authorization": f"Bearer {self._make_api_key([scope])}"},
        )

        if should_have_access:
            assert response.status_code != status.HTTP_403_FORBIDDEN, response.content
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content

    @parameterized.expand(
        [
            ("read_get", "destinations", "external_data_source:read", "GET", True),
            ("read_patch", "destinations", "external_data_source:read", "PATCH", False),
            ("write_patch", "destinations", "external_data_source:write", "PATCH", True),
            ("access_controls_read", "access_controls", "access_control:read", "GET", True),
            ("access_controls_source_read", "access_controls", "external_data_source:read", "GET", False),
        ]
    )
    def test_action_scopes(self, _name: str, action: str, scope: str, method: str, should_have_access: bool) -> None:
        source = ExternalDataSource.objects.create(team=self.team, source_type="Stripe")
        self.client.force_authenticate(None)
        url = f"/api/environments/{self.team.pk}/external_data_sources/{source.id}/{action}/"
        headers = {"authorization": f"Bearer {self._make_api_key([scope])}"}

        if method == "GET":
            response = self.client.get(url, headers=headers)
        else:
            response = self.client.patch(url, {"destination_ids": []}, format="json", headers=headers)

        if should_have_access:
            assert response.status_code != status.HTTP_403_FORBIDDEN, response.content
        else:
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content


class TestExternalDataSourceReadsCredentialsFromIntegration(APIBaseTest):
    INPUTS: dict[str, str] = {
        "host": "db.example.com",
        "port": "5432",
        "database": "mydb",
        "user": "dbuser",
        "password": "fake-password",
        "schema": "public",
    }

    def setUp(self) -> None:
        super().setUp()
        self.source = SourceInputsStore.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="read_switch",
            inputs=self.INPUTS,
        )
        assert self.source.credentials_integration_id is not None
        self.reference = self.source.credentials_integration_id

    def test_errors_redact_the_password_that_reads_return(self) -> None:
        ExternalDataSchema.objects.create(
            team_id=self.team.pk,
            source=self.source,
            name="users",
            latest_error="connection failed for password fake-password",
        )

        assert "fake-password" in get_error_redaction_values(self.source)
        response = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{self.source.pk}/")

        assert response.status_code == 200, response.content
        assert "fake-password" not in response.content.decode()
        assert response.json()["job_inputs"].get("password") is None


@patch(
    "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source.PostgresSource.validate_credentials_for_access_method",
    return_value=(True, None),
)
class TestSourceUpdateCredentialsRow(APIBaseTest):
    INPUTS: dict[str, Any] = {
        "host": "db.example.com",
        "port": "5432",
        "database": "app",
        "user": "reader",
        "password": "fake-password",
        "schema": "public",
        # The API writes the parsed config, which has this default.
        "verify_server_certificate": "False",
    }

    def _create(self, inputs: dict[str, Any]) -> ExternalDataSource:
        return SourceInputsStore.create(
            inputs=inputs,
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status="Running",
            source_type="Postgres",
            created_by=self.user,
        )

    def _reference(self, source: ExternalDataSource) -> str:
        reference = ExternalDataSource.objects.get(pk=source.pk).credentials_integration_id
        assert reference is not None
        return reference

    def _sharing(self, source: ExternalDataSource, inputs: dict[str, Any]) -> ExternalDataSource:
        other = self._create(inputs)
        ExternalDataSource.objects.filter(pk=other.pk).update(credentials_integration_id=self._reference(source))
        return other

    def _patch(self, source: ExternalDataSource, job_inputs: dict[str, Any], query: str = "") -> Any:
        return self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{source.pk}/{query}",
            data={"job_inputs": job_inputs},
            format="json",
        )

    @parameterized.expand(
        [("query", "?update_shared_credentials=true", {}), ("body", "", {"update_shared_credentials": True})]
    )
    def test_edit_of_shared_credentials_needs_a_confirmation(
        self, _validate: MagicMock, _name: str, query: str, body: dict[str, Any]
    ) -> None:
        first = self._create(self.INPUTS)
        second = self._sharing(first, self.INPUTS)
        rotated = {**self.INPUTS, "password": "fake-rotated"}

        refused = self._patch(first, rotated)

        assert refused.status_code == status.HTTP_409_CONFLICT, refused.json()
        assert refused.json()["code"] == "shared_credentials"
        assert refused.json()["usages"] == [
            {"type": "warehouse_source", "id": str(second.id), "name": "Postgres"},
        ]
        assert SourceInputsStore.load(ExternalDataSource.objects.get(pk=first.pk))["password"] == "fake-password"

        confirmed = self.client.patch(
            f"/api/environments/{self.team.pk}/external_data_sources/{first.pk}/{query}",
            data={"job_inputs": rotated, **body},
            format="json",
        )

        assert confirmed.status_code == status.HTTP_200_OK, confirmed.json()
        row = IntegrationManager.source("postgresql").credentials.get(self.team.pk, int(self._reference(first)))
        assert row.sensitive_config["fields"]["password"] == "fake-rotated"
        assert self._reference(second) == self._reference(first)

    @patch(
        "products.warehouse_sources.sources.aws_config.source.AwsConfigSource.validate_credentials",
        return_value=(True, None),
    )
    def test_resubmitting_keys_stored_before_the_auth_select_needs_no_confirmation(
        self, _validate_aws: MagicMock, _validate: MagicMock
    ) -> None:
        inputs = {"aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "example-secret", "region": "eu-west-1"}
        first = SourceInputsStore.create(
            inputs=inputs,
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status="Running",
            source_type="AwsConfig",
            created_by=self.user,
        )
        other = SourceInputsStore.create(
            inputs=inputs,
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status="Running",
            source_type="AwsConfig",
            created_by=self.user,
        )
        ExternalDataSource.objects.filter(pk=other.pk).update(credentials_integration_id=self._reference(first))
        returned = self.client.get(f"/api/environments/{self.team.pk}/external_data_sources/{first.pk}").json()

        response = self._patch(first, returned["job_inputs"])

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_an_edit_keeps_the_stored_reference(self, _validate: MagicMock) -> None:
        source = self._create(self.INPUTS)
        reference = self._reference(source)

        response = self._patch(source, {**self.INPUTS, "password": "fake-rotated"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._reference(source) == reference
        assert len(IntegrationManager.source("postgresql").credentials.list(self.team.pk)) == 1

    @parameterized.expand(
        [
            ("unshared", False, {}),
            ("shared", True, {}),
            (
                "other_row_tunnels",
                False,
                {
                    # The API writes the parsed config, so a row it stored holds the tunnel in this form.
                    "ssh_tunnel": {
                        "enabled": True,
                        "host": "ssh.example.com",
                        "port": 22,
                        "auth": {
                            "type": "password",
                            "username": "sshuser",
                            "password": "fake-ssh",
                            "passphrase": None,
                            "private_key": None,
                        },
                        "require_tls": {"enabled": True},
                        "host_key": None,
                    }
                },
            ),
        ]
    )
    def test_an_edit_that_points_the_source_at_another_row_adopts_its_credentials(
        self, _validate: MagicMock, _name: str, shared: bool, other_tunnel: dict[str, Any]
    ) -> None:
        source = self._create(self.INPUTS)
        other_inputs = {**self.INPUTS, "password": "fake-other", **other_tunnel}
        other = self._create(other_inputs)
        if shared:
            self._sharing(other, other_inputs)
        target = int(self._reference(other))
        rows = IntegrationManager.source("postgresql").credentials
        before = rows.get(self.team.pk, target).sensitive_config
        # The settings form resubmits every field except the secrets, which the API never returns.
        form_inputs = {key: value for key, value in self.INPUTS.items() if key != "password"}

        response = self._patch(source, {**form_inputs, CREDENTIALS_REFERENCE_INPUT_KEY: target})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self._reference(source) == str(target)
        stored = SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))
        assert stored["password"] == "fake-other"
        assert CREDENTIALS_REFERENCE_INPUT_KEY not in stored
        assert rows.get(self.team.pk, target).sensitive_config == before

    def test_a_failed_source_save_rolls_back_the_row_write(self, _validate: MagicMock) -> None:
        source = self._create(self.INPUTS)
        reference = int(self._reference(source))

        with patch.object(ExternalDataSource, "save", side_effect=RuntimeError("database down")):
            response = self._patch(source, {**self.INPUTS, "password": "fake-rotated"})

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        row = IntegrationManager.source("postgresql").credentials.get(self.team.pk, reference)
        assert row.sensitive_config["fields"]["password"] == "fake-password"

    @parameterized.expand([("other_team",), ("oauth_row",), ("missing",)])
    def test_an_edit_cannot_point_the_source_at_a_row_it_cannot_use(self, _validate: MagicMock, case: str) -> None:
        source = self._create(self.INPUTS)
        reference = self._reference(source)
        if case == "other_team":
            other_team = Team.objects.create(organization=self.organization, name="Other")
            other_source = ExternalDataSource.objects.create(
                team_id=other_team.pk, source_id="s", connection_id="c", source_type="Postgres"
            )
            requested: Any = WarehouseSourceCredentialsStore.create(other_source, {"host": "h"}).legacy_id
        elif case == "oauth_row":
            requested = IntegrationManager.slack.oauth.create(self.team.pk, external_id="T1", config={}).id
        else:
            requested = 999999999

        response = self._patch(source, {**self.INPUTS, CREDENTIALS_REFERENCE_INPUT_KEY: requested})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert self._reference(source) == reference

    def _log_in_without_access_to(self, restricted: ExternalDataSource) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        member = User.objects.create_and_join(self.organization, "member@posthog.com", "testtest")
        AccessControl.objects.create(
            team=self.team,
            resource="external_data_source",
            resource_id=str(restricted.id),
            access_level="none",
            organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
        )
        self.client.force_login(member)

    def test_an_edit_cannot_adopt_credentials_of_a_source_the_user_cannot_edit(self, _validate: MagicMock) -> None:
        source = self._create(self.INPUTS)
        reference = self._reference(source)
        restricted = self._create({**self.INPUTS, "password": "fake-restricted"})
        self._log_in_without_access_to(restricted)

        response = self._patch(
            source, {**self.INPUTS, CREDENTIALS_REFERENCE_INPUT_KEY: int(self._reference(restricted))}
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert self._reference(source) == reference
        assert SourceInputsStore.load(ExternalDataSource.objects.get(pk=source.pk))["password"] == "fake-password"

    def test_a_shared_credentials_edit_hides_and_protects_sources_the_user_cannot_access(
        self, _validate: MagicMock
    ) -> None:
        source = self._create(self.INPUTS)
        restricted = self._sharing(source, self.INPUTS)
        self._log_in_without_access_to(restricted)
        rotated = {**self.INPUTS, "password": "fake-rotated"}

        refused = self._patch(source, rotated)

        assert refused.status_code == status.HTTP_409_CONFLICT, refused.json()
        assert refused.json()["usages"] == []
        assert refused.json()["hidden_usages_count"] == 1
        assert str(restricted.id) not in json.dumps(refused.json())

        confirmed = self._patch(source, rotated, query="?update_shared_credentials=true")

        assert confirmed.status_code == status.HTTP_403_FORBIDDEN, confirmed.json()
        row = IntegrationManager.source("postgresql").credentials.get(self.team.pk, int(self._reference(source)))
        assert row.sensitive_config["fields"]["password"] == "fake-password"


_VIEWS = "products.warehouse_sources.backend.presentation.views.external_data_source"


@patch.object(PostgresSource, "validate_credentials_for_access_method", return_value=(True, None))
@patch(f"{_VIEWS}.base.capture_exception")
@patch(f"{_VIEWS}.base.sync_discover_schemas_schedule")
@patch(f"{_VIEWS}.base.bulk_create_external_data_job_schedules", return_value=[])
class TestCreateSourceCredentialsRow(APIBaseTest):
    CONNECTION: dict[str, Any] = {
        "host": "db.example.com",
        "port": 5432,
        "database": "app",
        "user": "reader",
        "password": "fake-password",
        "schema": "public",
    }

    def _discovered(self) -> list[SourceSchema]:
        return [
            SourceSchema(
                name="orders",
                supports_incremental=True,
                supports_append=True,
                supports_cdc=True,
                columns=[("id", "integer", False), ("updated_at", "timestamp", False)],
                foreign_keys=[],
                detected_primary_keys=["id"],
                source_schema="public",
                source_table_name="orders",
            )
        ]

    def _post(self, payload: dict[str, Any], *, get_schemas_error: Exception | None = None):
        with (
            patch.object(PostgresSource, "get_schemas", return_value=self._discovered(), side_effect=get_schemas_error),
            patch(f"{_VIEWS}.base.cdc_pg_connection"),
            patch(f"{_VIEWS}.base.get_primary_key_columns", return_value={"orders": ["id"]}),
            patch.object(ExternalDataSourceViewSet, "_setup_cdc_resources", return_value="Could not create the slot"),
        ):
            return self.client.post(
                f"/api/environments/{self.team.pk}/external_data_sources/",
                data={"source_type": "Postgres", "payload": {**self.CONNECTION, **payload}},
                format="json",
            )

    def _credentials_rows(self) -> list[Any]:
        return IntegrationManager.source("postgresql").credentials.list(self.team.pk)

    @parameterized.expand(
        [
            ("discovery_fails", {}, RuntimeError("connection reset")),
            ("schemas_not_a_list", {"schemas": "orders"}, None),
            ("unknown_table", {"schemas": [{"name": "missing", "should_sync": True}]}, None),
            (
                "unknown_sync_type",
                {"schemas": [{"name": "orders", "should_sync": True, "sync_type": "bogus"}]},
                None,
            ),
            (
                "webhook_unsupported",
                {"schemas": [{"name": "orders", "should_sync": True, "sync_type": "webhook"}]},
                None,
            ),
            (
                "cdc_not_enabled",
                {"schemas": [{"name": "orders", "should_sync": True, "sync_type": "cdc"}]},
                None,
            ),
            (
                "cdc_setup_fails_after_insert",
                {"cdc_enabled": True, "schemas": [{"name": "orders", "should_sync": True, "sync_type": "cdc"}]},
                None,
            ),
            (
                "incremental_field_missing_after_insert",
                {"schemas": [{"name": "orders", "should_sync": True, "sync_type": "incremental"}]},
                None,
            ),
            (
                "lookback_out_of_range_after_insert",
                {
                    "schemas": [
                        {
                            "name": "orders",
                            "should_sync": True,
                            "sync_type": "incremental",
                            "incremental_field": "updated_at",
                            "incremental_field_type": "timestamp",
                            "incremental_field_lookback_seconds": 10**9,
                        }
                    ]
                },
                None,
            ),
        ]
    )
    def test_failed_create_leaves_no_source_and_no_credentials_row(
        self,
        _bulk_create_schedules: MagicMock,
        _discover_schedule: MagicMock,
        _capture: MagicMock,
        _validate: MagicMock,
        _name: str,
        payload: dict[str, Any],
        get_schemas_error: Exception | None,
    ) -> None:
        response = self._post(payload, get_schemas_error=get_schemas_error)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert not ExternalDataSource.objects.filter(team_id=self.team.pk).exists()
        assert self._credentials_rows() == []

    def test_successful_create_keeps_one_credentials_row_that_the_source_uses(self, *_mocks: MagicMock) -> None:
        response = self._post({"schemas": [{"name": "orders", "should_sync": True, "sync_type": "full_refresh"}]})

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        rows = self._credentials_rows()
        assert len(rows) == 1
        source = ExternalDataSource.objects.get(team_id=self.team.pk)
        assert source.credentials_integration_id == str(IntegrationReference.from_legacy_id(rows[0].id))
        assert rows[0].sensitive_config["fields"]["password"] == "fake-password"


@patch(
    "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
    return_value=(True, None),
)
class TestStrippedOAuthSourceAPI(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.first, self.second = (
            IntegrationManager.stripe.oauth.create(self.team.pk, external_id=name, config={}).id
            for name in ("acct_first", "acct_second")
        )
        self.source = ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            status="Completed",
            source_type="Stripe",
            created_by=self.user,
            job_inputs={
                "auth_method": {"selection": "oauth"},
                CONNECTION_FIELDS_STRIPPED_KEY: "2026-01-01T00:00:00+00:00",
            },
            credentials_integration_id=str(self.first),
        )

    def _url(self) -> str:
        return f"/api/environments/{self.team.pk}/external_data_sources/{self.source.pk}/"

    def test_the_form_shows_the_pointer_of_the_column_at_its_nested_path(self, _validate: MagicMock) -> None:
        response = self.client.get(self._url())

        assert response.status_code == 200, response.content
        assert response.json()["job_inputs"]["auth_method"] == {
            "selection": "oauth",
            "stripe_integration_id": self.first,
        }

    def test_an_edit_of_the_form_value_moves_it_to_the_column(self, _validate: MagicMock) -> None:
        response = self.client.patch(
            self._url(),
            data={"job_inputs": {"auth_method": {"selection": "oauth", "stripe_integration_id": self.second}}},
            format="json",
        )

        assert response.status_code == 200, response.content
        self.source.refresh_from_db()
        assert self.source.credentials_integration_id == str(self.second)
        stored = SourceInputsStore.load_stored(self.source)
        assert stored["auth_method"]["selection"] == "oauth"
        assert "stripe_integration_id" not in stored["auth_method"]
        assert CONNECTION_FIELDS_STRIPPED_KEY in stored


class TestSourceSetupErrorCodes(APIBaseTest):
    SETUP_URL = "external_data_sources/setup/"
    CREATE_URL = "external_data_sources/"

    def _post(self, endpoint, data):
        return self.client.post(f"/api/environments/{self.team.pk}/{endpoint}", data=data, format="json")

    def _store_credential(self, source_type="Stripe", **kwargs) -> PendingSourceCredential:
        kwargs.setdefault("created_by", self.user)
        return PendingSourceCredential.objects.for_team(self.team.pk).create(
            team=self.team,
            source_type=source_type,
            payload={"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_stored_secret"}},
            **kwargs,
        )

    def _stripe_source(self, prefix=None) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Stripe",
            prefix=prefix,
            created_by=self.user,
        )

    @parameterized.expand(
        [
            ("not_found", None, "credential_not_found", "data-warehouse-stored-credentials-list"),
            ("expired", timedelta(minutes=-1), "credential_expired", "data-warehouse-source-connect-link"),
            ("wrong_source_type", timedelta(hours=1), "credential_source_type_mismatch", "source_type to 'Stripe'"),
        ]
    )
    def test_stored_credential_errors_carry_code_and_next_step(self, case, expires_in, expected_code, hint):
        if expires_in is None:
            credential_id = str(uuid.uuid4())
        else:
            credential_id = str(self._store_credential(expires_at=timezone.now() + expires_in).pk)
        source_type = "Postgres" if case == "wrong_source_type" else "Stripe"
        response = self._post(self.SETUP_URL, {"source_type": source_type, "payload": {"credential_id": credential_id}})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == expected_code
        assert hint in body["message"]
        assert "sk_test_stored_secret" not in response.content.decode()

    def test_expired_credential_message_states_the_ttl(self):
        credential = self._store_credential(expires_at=timezone.now() - timedelta(minutes=1))
        response = self._post(
            self.SETUP_URL, {"source_type": "Stripe", "payload": {"credential_id": str(credential.pk)}}
        )
        assert "24 hours" in response.json()["message"]

    @parameterized.expand(
        [
            ("unresolved_secret_ref", "setup", {"payload": {"api_key": {"secretRef": "abc"}}}, "unresolved_secret_ref"),
            ("invalid_config", "setup", {"source_type": "Postgres", "payload": {}}, "invalid_config"),
            ("reserved_name", "create", {"prefix": "managed_warehouse", "payload": {}}, "reserved_name"),
            (
                "direct_unsupported",
                "create",
                {"access_method": "direct", "prefix": "x", "payload": {}},
                "direct_query_unsupported",
            ),
            ("duplicate_source", "create", {"payload": {}}, "duplicate_source"),
            ("duplicate_prefix", "create", {"prefix": "taken", "payload": {}}, "duplicate_prefix"),
        ]
    )
    def test_request_level_failures_carry_code(self, _name, flow, overrides, expected_code):
        self._stripe_source()
        self._stripe_source(prefix="taken")
        endpoint = self.SETUP_URL if flow == "setup" else self.CREATE_URL
        response = self._post(endpoint, {"source_type": "Stripe", **overrides})
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == expected_code
        assert response.json()["message"]

    def test_invalid_config_message_names_field_and_points_to_wizard(self):
        response = self._post(self.SETUP_URL, {"source_type": "Postgres", "payload": {"port": 5432}})
        message = response.json()["message"]
        assert "host" in message
        assert "external-data-sources-wizard" in message

    @parameterized.expand(
        [
            ("credentials_rejected", (False, "Invalid Stripe API key"), None, "credential_validation_failed"),
            ("no_tables", (True, None), [], "no_tables_found"),
            ("discovery_failed", (True, None), RuntimeError("boom"), "schema_discovery_failed"),
            ("discovery_unimplemented", (True, None), NotImplementedError(), "source_unavailable"),
        ]
    )
    @patch("products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception")
    def test_validation_and_discovery_failures_carry_code(
        self, _name, validation, schemas, expected_code, _mock_capture
    ):
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.validate_credentials",
                return_value=validation,
            ),
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.stripe.source.StripeSource.get_schemas",
                side_effect=schemas if isinstance(schemas, Exception) else None,
                return_value=schemas if not isinstance(schemas, Exception) else None,
            ),
        ):
            response = self._post(
                self.SETUP_URL,
                {
                    "source_type": "Stripe",
                    "payload": {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}},
                },
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["code"] == expected_code
        assert "sk_test_123" not in response.content.decode()

    def test_billing_limit_failure_carries_code(self):
        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_source.source_setup.is_any_external_data_schema_paused",
            return_value=True,
        ):
            response = self._post(self.CREATE_URL, {"source_type": "Stripe", "payload": {}})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "billing_limit_reached"


def _stored_files(*paths: str) -> list[StoredObject]:
    return [StoredObject(path=path, size=10, modified_at=timezone.now()) for path in paths]


def _store_with_files(*paths: str) -> MagicMock:
    store = MagicMock()
    store.list_objects.side_effect = lambda prefix, _max: [] if prefix.endswith("_delta_log") else _stored_files(*paths)
    return store


class TestAddTableByPath(APIBaseTest):
    def _source(
        self, source_type: str = "AmazonS3", connection_metadata: dict | None = None, bucket: str = "example-bucket"
    ) -> ExternalDataSource:
        job_inputs = (
            {
                "url_pattern": f"https://s3.us-east-1.amazonaws.com/{bucket}/",
                "access_key_id": "AKIAEXAMPLE",
                "secret_access_key": "c2VjcmV0",
                "file_format": "infer",
                "csv_allow_double_quotes": "true",
            }
            if source_type == "AmazonS3"
            else {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_123"}}
        )
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            source_type=source_type,
            created_by=self.user,
            prefix="bucket",
            job_inputs=job_inputs,
            connection_metadata=connection_metadata or {},
        )

    def _add_table(self, source: ExternalDataSource, store: Any, **body: Any) -> Any:
        with patch.object(ObjectStorageSource, "open_store", return_value=store):
            return self.client.post(
                f"/api/projects/{self.team.pk}/external_data_sources/{source.pk}/add_table/",
                {"name": "orders", "path": "tables/orders/", **body},
            )

    @parameterized.expand(
        [
            ("relative_folder", "tables/orders/"),
            ("full_url", "s3://example-bucket/tables/orders/"),
        ]
    )
    def test_creates_a_pinned_table_that_is_turned_off(self, _name: str, path: str) -> None:
        source = self._source()
        store = _store_with_files("tables/orders/a.csv", "tables/orders/b.csv")

        with patch(
            "products.warehouse_sources.sources.amazon_s3.source.lookup_s3_bucket_region",
            return_value="us-east-1",
        ):
            response = self._add_table(source, store, path=path, csv_allow_double_quotes=False)

        assert response.status_code == status.HTTP_201_CREATED, response.content
        schema = ExternalDataSchema.objects.get(pk=response.json()["id"])
        assert (schema.name, schema.should_sync, schema.sync_type) == (
            "orders",
            False,
            ExternalDataSchema.SyncType.FULL_REFRESH,
        )
        metadata = schema.sync_type_config["schema_metadata"]
        assert metadata["pinned"] is True
        assert (metadata["kind"], metadata["scope"], metadata["path"], metadata["csv"]["allow_double_quotes"]) == (
            "files",
            "all",
            "tables/orders",
            False,
        )
        assert [c.args[0] for c in store.list_objects.call_args_list] == ["tables/orders/_delta_log", "tables/orders"]

    @parameterized.expand(
        [
            ("name_starts_with_a_number", {"name": "1orders"}, "name", "must start with a letter"),
            ("name_with_a_dash", {"name": "my-orders"}, "name", "must start with a letter"),
            ("unknown_file_format", {"file_format": "avro"}, "file_format", "valid choice"),
            ("path_in_another_bucket", {"path": "s3://other-bucket/a.csv"}, "path", "in another bucket"),
            ("path_with_a_parent_folder", {"path": "tables/../a.csv"}, "path", "'..' folders"),
        ]
    )
    def test_refuses_invalid_input_before_reading_the_bucket(
        self, _name: str, body: dict[str, Any], attr: str, detail: str
    ) -> None:
        store = MagicMock()

        with patch(
            "products.warehouse_sources.sources.amazon_s3.source.lookup_s3_bucket_region",
            return_value="us-east-1",
        ):
            response = self._add_table(self._source(), store, **body)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["attr"] == attr
        assert detail in response.json()["detail"]
        store.list_objects.assert_not_called()

    @parameterized.expand(
        [
            ("live_table", "orders", False, {}),
            ("live_table_in_another_case", "Orders", False, {}),
            ("deleted_table_that_stays_self_managed", "orders", True, {"self_managed_table": {"table_id": "t"}}),
        ]
    )
    def test_refuses_a_name_another_table_holds(
        self, _name: str, existing_name: str, deleted: bool, metadata: dict[str, Any]
    ) -> None:
        source = self._source()
        ExternalDataSchema.objects.create(
            name=existing_name,
            team_id=self.team.pk,
            source=source,
            deleted=deleted,
            sync_type_config={"schema_metadata": metadata},
        )
        store = MagicMock()

        response = self._add_table(source, store)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["attr"] == "name"
        assert response.json()["detail"] == "A table named orders already exists in this source."
        store.list_objects.assert_not_called()

    def test_a_deleted_table_does_not_hold_its_name(self) -> None:
        source = self._source()
        ExternalDataSchema.objects.create(name="orders", team_id=self.team.pk, source=source, deleted=True)
        store = _store_with_files("tables/orders/a.csv")

        response = self._add_table(source, store)

        assert response.status_code == status.HTTP_201_CREATED, response.content

    @parameterized.expand(
        [
            ("access_denied", PermissionError("Access Denied"), "The storage provider denied access", False),
            ("unexpected_error", RuntimeError("boom"), "PostHog couldn't read this path.", True),
        ]
    )
    def test_a_storage_failure_is_an_error_on_the_path(
        self, _name: str, raised: Exception, detail: str, captured: bool
    ) -> None:
        source = self._source()
        store = MagicMock()
        store.list_objects.side_effect = raised

        with patch(
            "products.warehouse_sources.backend.presentation.views.external_data_source.base.capture_exception"
        ) as capture:
            response = self._add_table(source, store)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["attr"] == "path"
        assert response.json()["detail"].startswith(detail)
        assert capture.called is captured
        assert not ExternalDataSchema.objects.filter(source=source).exists()

    def test_a_location_without_files_is_an_error_on_the_path(self) -> None:
        store = MagicMock()
        store.list_objects.return_value = []

        response = self._add_table(self._source(), store)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["attr"] == "path"
        assert "is empty or doesn't exist" in response.json()["detail"]

    @parameterized.expand(
        [
            ("hidden_table_of_the_source", "self", None, status.HTTP_403_FORBIDDEN),
            ("hidden_table_of_a_migration_source_for_the_bucket", "migration_sibling", None, status.HTTP_403_FORBIDDEN),
            (
                "hidden_table_of_another_source_for_the_bucket",
                "plain_source",
                "example-bucket",
                status.HTTP_403_FORBIDDEN,
            ),
            ("hidden_table_of_a_source_for_another_bucket", "plain_source", "other-bucket", status.HTTP_201_CREATED),
            (
                "hidden_self_managed_table_without_a_region",
                "self_managed",
                "https://example-bucket.s3.amazonaws.com/hr/payroll/*.parquet",
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "hidden_self_managed_table_posthog_can_not_map",
                "self_managed",
                "https://example-bucket.s3.amazonaws.com/hr/payroll/?.parquet",
                status.HTTP_403_FORBIDDEN,
            ),
        ]
    )
    def test_refuses_a_table_that_would_show_files_another_table_hides(
        self, _name: str, holder_kind: str, holder_bucket: str | None, expected_status: int
    ) -> None:
        migration = {MIGRATION_MARKER_KEY: {"group_key": "s3/us-east-1/example-bucket"}}
        source = self._source(connection_metadata=migration)
        holder = {
            "self": lambda: source,
            "self_managed": lambda: source,
            "migration_sibling": lambda: self._source(connection_metadata=migration),
            "plain_source": lambda: self._source(bucket=holder_bucket or "example-bucket"),
        }[holder_kind]()
        if holder_kind == "self_managed":
            # `holder_bucket` is the table's URL here.
            payroll = DataWarehouseTable.objects.create(
                name="payroll",
                team=self.team,
                format=DataWarehouseTable.TableFormat.Parquet,
                url_pattern=holder_bucket or "",
                credential=DataWarehouseCredential.objects.create(
                    team=self.team, access_key="AKIAEXAMPLE", access_secret="c2VjcmV0"
                ),
            )
        else:
            payroll = DataWarehouseTable.objects.create(name="payroll", team=self.team, external_data_source=holder)
            ExternalDataSchema.objects.create(team=self.team, source=holder, name="payroll", table=payroll)
        AccessControl.objects.create(
            team=self.team, resource="warehouse_table", resource_id=str(payroll.id), access_level="none"
        )
        store = _store_with_files("tables/payroll/a.csv")

        response = self._add_table(source, store, name="payroll_copy", path="tables/payroll/")

        assert response.status_code == expected_status, response.content
        added = ExternalDataSchema.objects.filter(source=source, name="payroll_copy").exists()
        assert added is (expected_status == status.HTTP_201_CREATED)
        if expected_status == status.HTTP_403_FORBIDDEN:
            assert "access rules that a new table in this source would not keep" in response.json()["detail"]
            store.list_objects.assert_not_called()

    def test_a_source_that_is_not_object_storage_can_not_add_a_table(self) -> None:
        response = self._add_table(self._source("Stripe"), MagicMock())

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["detail"] == "Only object storage sources can add a table by path."

    @parameterized.expand(
        [
            ("migrated_bucket_source", {MIGRATION_MARKER_KEY: {"group_key": "s3/us-east-1/example-bucket"}}, 400),
            ("source_a_user_created", {}, 200),
        ]
    )
    def test_refresh_schemas_refuses_a_source_rooted_at_a_whole_bucket(
        self, _name: str, connection_metadata: dict[str, Any], expected_status: int
    ) -> None:
        source = self._source(connection_metadata=connection_metadata)

        with patch.object(ObjectStorageSource, "get_schemas", return_value=[]) as get_schemas:
            response = self.client.post(
                f"/api/projects/{self.team.pk}/external_data_sources/{source.pk}/refresh_schemas/"
            )

        assert response.status_code == expected_status, response.content
        assert get_schemas.called is (expected_status == 200)
        if expected_status == 400:
            assert "Add each table by its path instead" in response.json()["message"]

    @parameterized.expand(
        [
            ("object_storage_source", "AmazonS3", {}, True, True, "example-bucket/", False),
            ("migrated_bucket_source", "AmazonS3", {MIGRATION_MARKER_KEY: {}}, True, False, "example-bucket/", False),
            ("api_source", "Stripe", {}, False, True, None, False),
            ("unreadable_inputs", "AmazonS3", {}, False, True, None, True),
        ]
    )
    def test_source_says_how_it_gets_new_tables(
        self,
        _name: str,
        source_type: str,
        connection_metadata: dict[str, Any],
        supports_adding_tables: bool,
        supports_table_discovery: bool,
        table_root: str | None,
        unreadable_inputs: bool,
    ) -> None:
        source = self._source(source_type, connection_metadata)
        if unreadable_inputs:
            ExternalDataSource.objects.filter(pk=source.pk).update(job_inputs="not json")

        response = self.client.get(f"/api/projects/{self.team.pk}/external_data_sources/{source.pk}/")

        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert (body["supports_adding_tables"], body["supports_table_discovery"], body["table_root"]) == (
            supports_adding_tables,
            supports_table_discovery,
            table_root,
        )
