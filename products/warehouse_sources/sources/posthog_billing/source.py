from collections.abc import Callable
from typing import Optional, cast

from products.warehouse_sources.sources.posthog_billing._config import PosthogBillingSourceConfig
from products.warehouse_sources.sources.posthog_billing.posthog_billing import (
    FULL_BILLING_TABLES_OFF,
    PosthogBillingResumeConfig,
    endpoint_permissions,
    posthog_billing_source,
    validate_credentials as validate_posthog_billing_credentials,
)
from products.warehouse_sources.sources.posthog_billing.settings import (
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    INCREMENTAL_LOOKBACK_SECONDS,
    POSTHOG_BILLING_ENDPOINTS,
)
from products.warehouse_sources.sources.sdk import (
    NOT_DETECTABLE,
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigConverter,
    SourceFieldSelectConfigOption,
    SourceInputs,
    SourceKey,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    source_key,
)

SOURCE_KEY = "PosthogBilling"


@SourceRegistry.register
class PosthogBillingSource(ResumableSource[PosthogBillingSourceConfig, PosthogBillingResumeConfig]):
    # Every PostHog customer's codebase holds the PostHog SDK, so it tells nothing about billing.
    codebase_detection = NOT_DETECTABLE

    lists_tables_without_credentials = True
    api_docs_url = "https://posthog.com/docs/api"

    @property
    def connection_host_fields(self) -> list[str]:
        # The two switches widen what the saved key reads, so turning one on must come from the key's holder.
        return ["region", "organization_id", "include_all_projects", "full_billing_tables"]

    @property
    def source_type(self) -> SourceKey:
        return source_key(SOURCE_KEY)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=self.source_type,
            category=DataWarehouseSourceCategory.FINANCE___ACCOUNTING,
            keywords=["posthog", "billing", "invoices", "usage", "spend", "cost"],
            label="PostHog billing",
            releaseStatus=ReleaseStatus.BETA,
            caption="""Pull your PostHog organization's daily usage and spend per usage type and project, its invoices and the forecast for the current billing period into the PostHog Data warehouse.

In PostHog, go to Settings, User, Personal API keys and create a key with the `billing:read` scope and access to the organization. Find the organization ID under Settings, Organization, General.

The usage, spend and project tables need a user who can see billing usage and spend, and cover only this project unless you include every project. The invoice and forecast tables need full billing access, which organization owners have, and sync only when you turn them on below.

Everyone who can query this project's data warehouse can read the synced tables. Turning a switch off later doesn't remove rows that are already synced.
""",
            iconPath="/static/warehouse-sources/posthog_billing/icon.png",
            docsUrl="https://posthog.com/docs/cdp/sources/posthog-billing",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldSelectConfig(
                        name="region",
                        label="Region",
                        required=True,
                        defaultValue="us",
                        options=[
                            SourceFieldSelectConfigOption(label="US Cloud (us.posthog.com)", value="us"),
                            SourceFieldSelectConfigOption(label="EU Cloud (eu.posthog.com)", value="eu"),
                        ],
                    ),
                    SourceFieldInputConfig(
                        name="personal_api_key",
                        label="Personal API key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="phx_...",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="organization_id",
                        label="Organization ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="018f1234-5678-7abc-def0-123456789abc",
                        caption="To import another organization, create a new source.",
                        secret=False,
                    ),
                    SourceFieldSelectConfig(
                        name="include_all_projects",
                        label="Include all projects in the organization?",
                        caption=(
                            "Import usage and spend for every project in the organization, not only this one. "
                            "Everyone who can query this project's data warehouse will see every project's usage "
                            "and spend, including projects they can't open. Changing this needs the key again."
                        ),
                        required=True,
                        defaultValue="false",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                    SourceFieldSelectConfig(
                        name="full_billing_tables",
                        label="Sync invoices and forecast?",
                        caption=(
                            "Allow the invoices and forecast tables, which need full billing access. Everyone who "
                            "can query this project's data warehouse will see the organization's invoices and "
                            "forecast. Changing this needs the key again."
                        ),
                        required=True,
                        defaultValue="false",
                        converter=SourceFieldSelectConfigConverter.STR_TO_BOOL,
                        options=[
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.posthog_billing.canonical_descriptions import (  # noqa: PLC0415
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        errors: dict[str, str | None] = {FULL_BILLING_TABLES_OFF: FULL_BILLING_TABLES_OFF}
        for host in ("https://us.posthog.com", "https://eu.posthog.com"):
            errors[f"401 Client Error: Unauthorized for url: {host}"] = (
                "PostHog didn't accept your personal API key. It may be revoked. Create a new key, then reconnect the source."
            )
            errors[f"403 Client Error: Forbidden for url: {host}"] = (
                "Your personal API key can't read this billing data. Give it the `billing:read` scope and access to the "
                "organization, and check your user's billing access. Or turn this table off."
            )
            errors[f"404 Client Error: Not Found for url: {host}"] = (
                "PostHog found no organization with this ID in this region. Check the organization ID and the region, "
                "then reconnect the source."
            )
        return errors

    def get_schemas(
        self,
        config: PosthogBillingSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        # Incremental runs read a lookback window again, which append would store twice.
        return build_endpoint_schemas(
            ENDPOINTS,
            INCREMENTAL_FIELDS,
            names,
            merge_only=tuple(INCREMENTAL_LOOKBACK_SECONDS),
            should_sync_default={
                name: False for name, config in POSTHOG_BILLING_ENDPOINTS.items() if config.needs_full_access
            },
            default_incremental_lookback_seconds=INCREMENTAL_LOOKBACK_SECONDS,
        )

    def validate_sync_config(
        self, get_config: Callable[[], PosthogBillingSourceConfig], is_schema_enabled: Callable[[str], bool]
    ) -> str | None:
        gated = [name for name, config in POSTHOG_BILLING_ENDPOINTS.items() if config.needs_full_access]
        if any(is_schema_enabled(name) for name in gated) and not get_config().full_billing_tables:
            return FULL_BILLING_TABLES_OFF
        return None

    def get_endpoint_permissions(
        self,
        config: PosthogBillingSourceConfig,
        team_id: int,
        endpoints: list[str],
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return endpoint_permissions(
            config.region,
            config.personal_api_key,
            config.organization_id,
            endpoints,
            full_billing_tables=config.full_billing_tables,
        )

    def validate_credentials(
        self,
        config: PosthogBillingSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        return validate_posthog_billing_credentials(config.region, config.personal_api_key, config.organization_id)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[PosthogBillingResumeConfig]:
        return ResumableSourceManager[PosthogBillingResumeConfig](inputs, PosthogBillingResumeConfig)

    def source_for_pipeline(
        self,
        config: PosthogBillingSourceConfig,
        resumable_source_manager: ResumableSourceManager[PosthogBillingResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return posthog_billing_source(
            region=config.region,
            api_key=config.personal_api_key,
            organization_id=config.organization_id,
            endpoint=inputs.schema_name,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            team_ids=None if config.include_all_projects else [inputs.team_id],
            full_billing_tables=config.full_billing_tables,
        )
