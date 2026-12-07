from typing import Optional, cast

from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
)
from products.warehouse_sources.sources.zoho_crm._config import ZohoCRMSourceConfig
from products.warehouse_sources.sources.zoho_crm.settings import (
    CUSTOM_MODULE_SCHEMA_PREFIX,
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    SHOULD_SYNC_DEFAULT,
    custom_module_config,
)
from products.warehouse_sources.sources.zoho_crm.zoho_crm import (
    REFRESH_TOKEN_REJECTED_MESSAGE,
    TOKEN_ERROR_MESSAGES,
    TOKEN_REFRESH_FAILED_PREFIX,
    ZohoCRMResumeConfig,
    discover_custom_modules,
    validate_credentials as validate_zoho_crm_credentials,
    zoho_crm_source,
)

SCOPE_MISMATCH_MESSAGE = (
    "Your Zoho CRM token is missing a scope for this table. Territories need ZohoCRM.settings.territories.READ, "
    "pipelines need ZohoCRM.settings.pipeline.READ and ZohoCRM.settings.layouts.READ, and currencies need "
    "ZohoCRM.settings.currencies.READ. Generate a new refresh token with these scopes, or turn off this table in the "
    "source's schema settings."
)


@SourceRegistry.register
class ZohoCRMSource(ResumableSource[ZohoCRMSourceConfig, ZohoCRMResumeConfig]):
    codebase_detection = detect(
        env=("^(ZOHO_CRM|ZOHOCRM)_",),
        npm=("@zohocrm/nodejs-sdk-8.0", "@zohocrm/typescript-sdk-8.0", "@zohocrm/nodejs-sdk-2.0"),
        pypi=("zohocrmsdk8-0", "zohocrmsdk2-1"),
        composer=("zohocrm/php-sdk-8.0", "zohocrm/php-sdk"),
        maven=(
            "com.zoho.crm:zohocrmsdk-8-0",
            "com.zoho.crm:zohocrmsdk-2-0",
            "com.zoho.crm:zohocrmsdk-2-1",
            "com.zoho.crm:zohocrmsdk-6-0",
            "com.zoho.crm:zohocrmsdk-7-0",
        ),
        rubygems=(
            "ZOHOCRMSDK8_0",
            "ZOHOCRMSDK2_0",
            "ZOHOCRMSDK2_1",
            "ZOHOCRMSDK5_0",
            "ZOHOCRMSDK6_0",
            "ZOHOCRMSDK7_0",
            "ZohoCRM_Client",
        ),
    )

    lists_tables_without_credentials = True  # static module catalog — safe for public docs
    supported_versions = ("v8",)
    default_version = "v8"
    api_docs_url = "https://www.zoho.com/crm/developer/docs/api/v8/"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.ZOHOCRM

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            **{f"{TOKEN_REFRESH_FAILED_PREFIX}: {code}": message for code, message in TOKEN_ERROR_MESSAGES.items()},
            TOKEN_REFRESH_FAILED_PREFIX: REFRESH_TOKEN_REJECTED_MESSAGE,
            # Zoho answers a missing scope with a 401, so this must come before the 401 entries.
            "OAUTH_SCOPE_MISMATCH": SCOPE_MISMATCH_MESSAGE,
            "400 Client Error: Bad Request for url: https://accounts.zoho": "Zoho CRM rejected your OAuth credentials. Check that the client ID, client secret, and refresh token all belong to the same self client.",
            # Some responses carry no reason phrase (e.g. over HTTP/2, which has none), so
            # `requests.raise_for_status()` renders it blank instead of "Bad Request" — match that
            # variant too, or the same credential rejection retries the whole activity budget.
            "400 Client Error:  for url: https://accounts.zoho": "Zoho CRM rejected your OAuth credentials. Check that the client ID, client secret, and refresh token all belong to the same self client.",
            "401 Client Error: Unauthorized for url": "Your Zoho CRM access token is invalid or expired. Reconnect the source to issue a new one.",
            # Same reason-phrase gap as the blank 400 variant above — match it here too, or a
            # response with no reason phrase retries the whole activity budget before failing.
            "401 Client Error:  for url": "Your Zoho CRM access token is invalid or expired. Reconnect the source to issue a new one.",
            # Zoho answers these with a 403, so they must come before the 403 entries.
            "FEATURE_NOT_SUPPORTED": "Your Zoho CRM edition doesn't include multiple currencies. Turn off the Currencies table in the source's schema settings.",
            "CURRENCIES_NOT_ENABLED": "Multiple currencies aren't turned on for your Zoho CRM org. Turn them on in Zoho CRM under Setup > Company Details > Currencies, or turn off the Currencies table in the source's schema settings.",
            "403 Client Error: Forbidden for url": "Your Zoho CRM token is missing a scope for this module. Re-authorize with the ZohoCRM.modules.ALL, ZohoCRM.settings.fields.READ, and ZohoCRM.settings.modules.READ scopes.",
            "403 Client Error:  for url": "Your Zoho CRM token is missing a scope for this module. Re-authorize with the ZohoCRM.modules.ALL, ZohoCRM.settings.fields.READ, and ZohoCRM.settings.modules.READ scopes.",
            "INVALID_MODULE": "Zoho CRM doesn't have this module enabled for your account. Turn off this table in the source's schema settings, or enable the module in Zoho CRM.",
            "NO_PERMISSION": "Your Zoho CRM user's profile doesn't have permission to access this module. Turn off this table in the source's schema settings, or grant the profile access to the module in Zoho CRM.",
            "Non-JSON response from": "Zoho CRM returned a non-JSON response, for example an HTML error or login page, instead of data. Check that the data center you picked matches your Zoho account, then try again.",
        }

    def get_retryable_errors(self) -> set[str]:
        # A 5xx reaches us only after the tracked session spent its retries (see `ZOHO_RETRY`), so
        # Zoho is briefly unavailable. A match makes the sync and the schema discovery activities
        # re-raise it as non-reportable, so Temporal retries without an error tracking issue. The
        # patterns leave out the reason phrase, because a response over HTTP/2 has none and
        # `raise_for_status()` then renders it blank.
        return {
            "500 Server Error",
            "502 Server Error",
            "503 Server Error",
            "504 Server Error",
        }

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.ZOHOCRM,
            category=DataWarehouseSourceCategory.CRM,
            keywords=["zoho"],
            label="Zoho CRM",
            releaseStatus=ReleaseStatus.GA,
            caption="""Connect your Zoho CRM account to pull leads, contacts, deals, and your other modules into the PostHog Data warehouse.

In the [Zoho API console](https://api-console.zoho.com), create a **Self Client** and generate a code for the scopes `ZohoCRM.modules.ALL`, `ZohoCRM.settings.fields.READ`, and `ZohoCRM.settings.modules.READ`. To sync territories, also add `ZohoCRM.settings.territories.READ`. To sync pipelines, also add `ZohoCRM.settings.pipeline.READ` and `ZohoCRM.settings.layouts.READ`. To sync currencies, also add `ZohoCRM.settings.currencies.READ`. That code is not a refresh token and expires within minutes. Exchange it for a refresh token by sending a POST request to `/oauth/v2/token` on your data center's Zoho accounts domain, with `grant_type=authorization_code`, your client ID, client secret, and the code. Paste the client ID, client secret, and refresh token below, then pick the data center your Zoho account lives in.""",
            iconPath="/static/services/zoho_crm.png",
            docsUrl="https://posthog.com/docs/cdp/sources/zoho-crm",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldSelectConfig(
                        name="region",
                        label="Data center",
                        required=True,
                        defaultValue="us",
                        options=[
                            SourceFieldSelectConfigOption(label="United States (.com)", value="us"),
                            SourceFieldSelectConfigOption(label="Europe (.eu)", value="eu"),
                            SourceFieldSelectConfigOption(label="India (.in)", value="in"),
                            SourceFieldSelectConfigOption(label="Australia (.com.au)", value="au"),
                            SourceFieldSelectConfigOption(label="Japan (.jp)", value="jp"),
                            SourceFieldSelectConfigOption(label="Canada (.ca)", value="ca"),
                            SourceFieldSelectConfigOption(label="China (.com.cn)", value="cn"),
                        ],
                    ),
                    SourceFieldInputConfig(
                        name="client_id",
                        label="Client ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="1000.XXXXXXXXXXXXXXXXXXXXXXXXXXXXXX",
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="client_secret",
                        label="Client secret",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                    SourceFieldInputConfig(
                        name="refresh_token",
                        label="Refresh token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="1000.XXXXXXXX.XXXXXXXX",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.zoho_crm.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: ZohoCRMSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        schemas = build_endpoint_schemas(
            ENDPOINTS,
            INCREMENTAL_FIELDS,
            names,
            should_sync_default=SHOULD_SYNC_DEFAULT,
        )
        if names is not None and not any(name.startswith(CUSTOM_MODULE_SCHEMA_PREFIX) for name in names):
            return schemas
        # Custom and linking modules differ per org. Without credentials (the public-docs catalog
        # path) there is nothing to discover.
        if not (config.region and config.client_id and config.client_secret and config.refresh_token):
            return schemas
        # A discovery error must propagate: a schema missing from the result gets its sync paused.
        custom_modules = discover_custom_modules(
            region=config.region,
            client_id=config.client_id,
            client_secret=config.client_secret,
            refresh_token=config.refresh_token,
            api_version=self.resolve_api_version(api_version),
        )

        modules = [custom_module_config(name) for name in custom_modules]
        return schemas + build_endpoint_schemas(
            [module.name for module in modules],
            {module.name: module.incremental_fields for module in modules},
            names,
            should_sync_default={module.name: module.should_sync_default for module in modules},
        )

    def validate_credentials(
        self,
        config: ZohoCRMSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        is_valid, error = validate_zoho_crm_credentials(
            region=config.region,
            client_id=config.client_id,
            client_secret=config.client_secret,
            refresh_token=config.refresh_token,
            api_version=self.resolve_api_version(api_version),
        )
        if is_valid:
            return True, None

        return False, error or "Invalid Zoho CRM credentials"

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[ZohoCRMResumeConfig]:
        # Each module keeps its own cursor: page tokens are bound to the query that issued them.
        return ResumableSourceManager[ZohoCRMResumeConfig](inputs, ZohoCRMResumeConfig).with_namespace(
            inputs.schema_name
        )

    def source_for_pipeline(
        self,
        config: ZohoCRMSourceConfig,
        resumable_source_manager: ResumableSourceManager[ZohoCRMResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return zoho_crm_source(
            region=config.region,
            client_id=config.client_id,
            client_secret=config.client_secret,
            refresh_token=config.refresh_token,
            endpoint=inputs.schema_name,
            api_version=self.resolve_api_version(inputs.api_version),
            resumable_source_manager=resumable_source_manager,
            logger=inputs.logger,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
            incremental_field=inputs.incremental_field,
        )
