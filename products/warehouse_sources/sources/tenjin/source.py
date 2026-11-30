from typing import Optional, cast

import requests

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
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    build_endpoint_schemas,
    detect,
)
from products.warehouse_sources.sources.tenjin._config import TenjinSourceConfig
from products.warehouse_sources.sources.tenjin.settings import CAMPAIGNS, DESCRIPTIONS, ENDPOINTS, INCREMENTAL_FIELDS
from products.warehouse_sources.sources.tenjin.tenjin import (
    CAMPAIGNS_PERMISSION_MESSAGE,
    REJECTED_REQUEST_MESSAGE,
    TenjinCredentialsError,
    TenjinResumeConfig,
    TenjinRetryableError,
    TenjinUnexpectedResponseError,
    tenjin_source,
    validate_campaigns_access,
    validate_credentials as validate_tenjin_credentials,
)


@SourceRegistry.register
class TenjinSource(ResumableSource[TenjinSourceConfig, TenjinResumeConfig]):
    codebase_detection = detect(
        env=("^TENJIN_",),
        npm=("react-native-tenjin",),
        cocoapods=("TenjinSDK",),
        maven=("com.tenjin:android-sdk",),
        pub=("tenjin_plugin",),
        swiftpm=(
            "github.com/tenjin/tenjin-ios-sdk",
            "github.com/tenjin/tenjin-ionic-sdk",
            "github.com/tenjin/tenjin-ios-spm",
        ),
    )

    lists_tables_without_credentials = True  # static report catalog — safe for public docs
    supported_versions = ("v2",)
    default_version = "v2"
    api_docs_url = "https://api-docs.tenjin.com/"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.TENJIN

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # Tenjin also answers 401 for a valid token without access to the data. The first matching
            # key gives the message, so this one must stay above the generic 401.
            "401 Client Error: Unauthorized for url: https://api.tenjin.com/v2/campaigns": CAMPAIGNS_PERMISSION_MESSAGE,
            "401 Client Error: Unauthorized for url: https://api.tenjin.com": "Tenjin rejected your access token. Generate a new token under Automate > API Access Tokens in the Tenjin dashboard and reconnect.",
            "403 Client Error: Forbidden for url: https://api.tenjin.com": "Tenjin denied access. Check that your access token is valid and has the Reporting Metrics API permission. The campaigns table also needs the Campaign Management API permission.",
            # A 400 means the report request itself is invalid (unknown metric or group_by). The
            # request shape is fixed per table, so retrying it identically can never succeed.
            REJECTED_REQUEST_MESSAGE: None,
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.tenjin.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: TenjinSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names, descriptions=DESCRIPTIONS)

    def validate_credentials(
        self,
        config: TenjinSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            # validate_credentials returns True or raises — it never returns False — so an
            # unexpected status surfaces its real cause instead of a conflated credential error.
            if schema_name == CAMPAIGNS:
                validate_campaigns_access(config.api_key)
            else:
                validate_tenjin_credentials(config.api_key)
            return True, None
        except TenjinCredentialsError as e:
            return False, str(e)
        except (TenjinRetryableError, requests.RequestException):
            # A rate-limit, 5xx, or network blip isn't a bad credential. Don't mislabel it.
            return (
                False,
                "Could not reach Tenjin to validate credentials. This may be a temporary rate-limit or network issue. Please try again.",
            )

    def get_endpoint_permissions(
        self,
        config: TenjinSourceConfig,
        team_id: int,
        endpoints: list[str],
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        permissions: dict[str, str | None] = dict.fromkeys(endpoints)
        if CAMPAIGNS in endpoints:
            try:
                validate_campaigns_access(config.api_key)
            except (TenjinUnexpectedResponseError, TenjinRetryableError, requests.RequestException):
                # Only a denial is a missing permission; a throttle, a network blip, or an odd status is not.
                pass
            except TenjinCredentialsError as e:
                permissions[CAMPAIGNS] = str(e)
        return permissions

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[TenjinResumeConfig]:
        return ResumableSourceManager[TenjinResumeConfig](inputs, TenjinResumeConfig)

    def source_for_pipeline(
        self,
        config: TenjinSourceConfig,
        resumable_source_manager: ResumableSourceManager[TenjinResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return tenjin_source(
            api_key=config.api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.TENJIN,
            category=DataWarehouseSourceCategory.ADVERTISING,
            label="Tenjin",
            caption="""Enter your Tenjin API access token to pull daily user-acquisition spend, ad revenue, and SKAdNetwork reports into the PostHog Data warehouse.

Generate a token in the Tenjin dashboard under Automate > API Access Tokens. The token must have the Reporting Metrics API permission. The campaigns table also needs the Campaign Management API permission.

Tenjin's Reporting Metrics API returns metrics aggregated per day, so the report tables are daily time series rather than user-level events.""",
            iconPath="/static/services/tenjin.png",
            docsUrl="https://posthog.com/docs/cdp/sources/tenjin",
            releaseStatus=ReleaseStatus.GA,
            keywords=["mobile attribution", "user acquisition", "mmp"],
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="api_key",
                        label="API access token",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="",
                        secret=True,
                    ),
                ],
            ),
        )
