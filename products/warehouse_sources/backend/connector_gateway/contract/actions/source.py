"""Args and results of the `source.*` actions, one per capability of the source base classes."""

from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from products.warehouse_sources.backend.connector_gateway.contract.actions.base import ActionArgs, ActionResult
from products.warehouse_sources.backend.connector_gateway.contract.envelope import ContractModel, JsonObject

PREVIEW_DEFAULT_ROWS = 10
PREVIEW_MAX_ROWS = 50


class ValidateArgs(ActionArgs):
    """`validate_credentials`, or `validate_credentials_for_access_method` when `access_method` is set.

    The host checks are part of validation, so there is no separate action for them.
    """

    access_method: str | None = None
    schema_name: str | None = None
    # Only the Custom source reads these two, and only without an access method.
    source_id: str | None = None
    owner_user_id: int | None = None
    # Only the access-method check of Postgres and MySQL reads it.
    require_ssl: bool = False

    @model_validator(mode="after")
    def _check_access_method_args(self) -> Self:
        if self.access_method is None and self.require_ssl:
            raise PydanticCustomError("invalid_args", "require_ssl needs an access_method")
        if self.access_method is not None and (self.source_id is not None or self.owner_user_id is not None):
            raise PydanticCustomError("invalid_args", "source_id and owner_user_id cannot go with an access_method")
        return self


class ValidateResult(ActionResult):
    valid: bool
    # The message the source returns. Django shows it as it does today.
    message: str | None = None
    # `is_unreachable_validation_error(message)` of the source: only the network path failed.
    unreachable: bool = False


class IncrementalField(ContractModel):
    """`facade.types.IncrementalField`. The optional keys stay unset when the source leaves them out."""

    label: str
    type: str
    field: str
    field_type: str
    nullable: bool | None = None
    is_indexed: bool | None = None
    recommended: bool | None = None
    picked_by_model: bool | None = None
    notes: list[str] | None = None


class SourceSchema(ContractModel):
    """`common.schema.SourceSchema`. A test fails when the two drift apart."""

    name: str
    supports_incremental: bool
    supports_append: bool
    incremental_fields: list[IncrementalField] = Field(default_factory=list)
    row_count: int | None = None
    supports_webhooks: bool = False
    webhook_only: bool = False
    supports_cdc: bool = False
    supports_xmin: bool = False
    columns: list[tuple[str, str, bool]] = Field(default_factory=list)
    foreign_keys: list[tuple[str, str, str]] = Field(default_factory=list)
    description: str | None = None
    source_catalog: str | None = None
    source_schema: str | None = None
    source_table_name: str | None = None
    should_sync_default: bool = True
    label: str | None = None
    detected_primary_keys: list[str] | None = None
    rls_warning: str | None = None
    default_incremental_lookback_seconds: int | None = None
    schema_metadata: JsonObject | None = None
    prefers_full_refresh: bool = False
    declares_primary_keys: bool = False


class DiscoverSchemasArgs(ActionArgs):
    names: list[str] | None = None
    # `refresh_schemas` sets it to skip the source's schema cache.
    force_refresh: bool = False


class DiscoverSchemasResult(ActionResult):
    schemas: list[SourceSchema]


class DescribeSchemaArgs(ActionArgs):
    name: str
    schema_metadata: JsonObject


class DescribeSchemaResult(ActionResult):
    # None when the pinned table no longer exists.
    source_schema: SourceSchema | None


class EndpointPermissionsArgs(ActionArgs):
    endpoints: list[str]


class EndpointPermissionsResult(ActionResult):
    # The permission error of each endpoint, or None when the credentials can read it.
    permissions: dict[str, str | None]


class ConnectionMetadataArgs(ActionArgs):
    require_ssl: bool = False


class ConnectionMetadataResult(ActionResult):
    # None when the source has no connection metadata call. Django then uses its fallback.
    metadata: JsonObject | None


class AccountKind(StrEnum):
    OAUTH = "oauth"
    CREDENTIAL = "credential"


class ListAccountsArgs(ActionArgs):
    """`get_oauth_accounts` for `oauth`, `get_credential_accounts` for `credential`."""

    kind: AccountKind
    # The integration row to list from. `oauth` only.
    integration_id: int | None = None
    search: str | None = None

    @model_validator(mode="after")
    def _check_kind_args(self) -> Self:
        if self.kind == AccountKind.OAUTH and self.integration_id is None:
            raise PydanticCustomError("invalid_args", "an oauth listing needs an integration_id")
        if self.kind == AccountKind.CREDENTIAL and (self.integration_id is not None or self.search is not None):
            raise PydanticCustomError("invalid_args", "a credential listing takes no integration_id or search")
        return self


class IntegrationAccount(ContractModel):
    """`common.integration_accounts.IntegrationAccount`."""

    value: str
    display_name: str
    is_primary: bool = False
    badges: tuple[str, ...] = ()
    group: str | None = None
    secondary_text: str | None = None


class ListAccountsResult(ActionResult):
    accounts: list[IntegrationAccount]


class PreviewResourceArgs(ActionArgs):
    resource_name: str
    max_rows: int = Field(default=PREVIEW_DEFAULT_ROWS, ge=1, le=PREVIEW_MAX_ROWS)
    owner_user_id: int | None = None


class PreviewResourceResult(ActionResult):
    """`custom.source.PreviewResult`. `error` is set only for a live fetch failure."""

    # Customer data, so it stays out of `repr`.
    rows: list[JsonObject] = Field(repr=False)
    row_count: int
    columns: list[dict[str, str]]
    error: str | None = None
