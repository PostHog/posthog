from typing import Optional, cast

from products.warehouse_sources.sources.paddle._config import PaddleSourceConfig
from products.warehouse_sources.sources.paddle.constants import (
    EVENT_RESOURCE_NAME,
    EXPLORE_METRICS_RESOURCE_NAME,
    SUBSCRIPTION_HISTORY_RESOURCE_NAME,
)
from products.warehouse_sources.sources.paddle.paddle import (
    PaddlePermissionError,
    PaddleResumeConfig,
    PaddleUnreachableError,
    paddle_source,
    validate_credentials as validate_paddle_credentials,
)
from products.warehouse_sources.sources.paddle.settings import (
    ENDPOINTS as PADDLE_ENDPOINTS,
    EXPLORE_METRICS_LOOKBACK_SECONDS,
    FANOUT_ENDPOINTS as PADDLE_FANOUT_ENDPOINTS,
    INCREMENTAL_FIELDS as PADDLE_INCREMENTAL_FIELDS,
    PARTITION_KEYS as PADDLE_PARTITION_KEYS,
    PRIMARY_KEYS as PADDLE_PRIMARY_KEYS,
)
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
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
    capture_exception,
    detect,
)

# Shared by the setup probe and by the sync-time error mapping below, so the same refusal reads
# the same way in the source wizard and in the sync error panel.
INVALID_API_KEY_ERROR = (
    "Your Paddle API key is invalid or has been revoked. Create a new API key in your Paddle dashboard, then reconnect."
)
MISSING_PERMISSIONS_ERROR = (
    "Paddle denied the request. Give your API key read permission for the data you want to sync, then reconnect."
)
KEY_CHECK_FAILED_ERROR = "PostHog could not check your Paddle API key. Wait a few minutes, then try again."


@SourceRegistry.register
class PaddleSource(ResumableSource[PaddleSourceConfig, PaddleResumeConfig]):
    codebase_detection = detect(
        env=(
            "^PADDLE_",
            "^NEXT_PUBLIC_PADDLE_CLIENT_TOKEN$",
            "^NEXT_PUBLIC_PADDLE_ENV$",
            "^NEXT_PUBLIC_PADDLE_PRICE_ID$",
        ),
        script_hosts=(
            "cdn.paddle.com",
            "sandbox-cdn.paddle.com",
            "buy.paddle.com",
            "sandbox-buy.paddle.com",
            "checkout.paddle.com",
            "sandbox-checkout.paddle.com",
        ),
        npm=(
            "@paddle/paddle-node-sdk",
            "@paddle/paddle-js",
            "@paddle/paddle-mcp",
            "@paddle/partner-embeds",
            "@paddle/partner-embeds-react",
        ),
        pypi=("paddle-python-sdk",),
        cocoapods=("Paddle", "PaddleV4", "Paddle-MAS"),
        composer=("paddlehq/paddle-php-sdk", "laravel/cashier-paddle"),
        go=("github.com/PaddleHQ/paddle-go-sdk",),
        rubygems=("paddle",),
        swiftpm=("github.com/paddlehq/mac-framework-v4",),
    )

    api_docs_url = "https://developer.paddle.com"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    has_managed_hogql_schema = True  # canonical Paddle schema in external_table_definitions

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.PADDLE

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.PADDLE,
            category=DataWarehouseSourceCategory.PAYMENTS___BILLING,
            label="Paddle",
            iconPath="/static/services/paddle.png",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="paddle_api_key",
                        label="API Key",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="pdl_live_...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.paddle.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "400 Client Error: Bad Request for url: https://api.paddle.com": "Paddle rejected the request parameters. Please check your source configuration and incremental sync state, then try again.",
            "401 Client Error: Unauthorized for url: https://api.paddle.com": INVALID_API_KEY_ERROR,
            "403 Client Error: Forbidden for url: https://api.paddle.com": MISSING_PERMISSIONS_ERROR,
            # 404 on a list endpoint we know exists means the resource isn't reachable for this
            # account — Paddle Billing isn't enabled, or the API key belongs to a different
            # environment (sandbox vs. production) than the data. Retrying can't change that.
            "404 Client Error: Not Found for url: https://api.paddle.com": "Paddle couldn't find the requested data. This usually means Paddle Billing isn't enabled for your account, or your API key is for a different environment (sandbox vs. production). Check your Paddle account and reconnect with a matching API key.",
        }

    def should_retry_non_retryable_errors(self) -> bool:
        return False

    def validate_credentials(
        self,
        config: PaddleSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            if validate_paddle_credentials(config.paddle_api_key, schema_name):
                return True, None
            return False, INVALID_API_KEY_ERROR
        except PaddlePermissionError:
            return False, MISSING_PERMISSIONS_ERROR
        except PaddleUnreachableError:
            return False, KEY_CHECK_FAILED_ERROR
        except Exception as e:
            # The probe names the endpoint it could not read, which does not help the person
            # filling in the form. Capture the exception so the detail stays available for
            # debugging, and show fixed guidance instead.
            capture_exception(e)
            return False, KEY_CHECK_FAILED_ERROR

    def get_schemas(
        self,
        config: PaddleSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(
            PADDLE_ENDPOINTS,
            PADDLE_INCREMENTAL_FIELDS,
            names,
            default_incremental_lookback_seconds={EXPLORE_METRICS_RESOURCE_NAME: EXPLORE_METRICS_LOOKBACK_SECONDS},
            # History is read with [GTE] and events with `from`, so rows on the watermark come back each sync
            # and only a merge dedupes them.
            merge_only={SUBSCRIPTION_HISTORY_RESOURCE_NAME, EVENT_RESOURCE_NAME},
        )

    def declared_required_columns(self, schema_name: str) -> tuple[str, ...]:
        if schema_name not in PADDLE_ENDPOINTS:
            return ()
        if schema_name == EXPLORE_METRICS_RESOURCE_NAME:
            return ("entity", "interval", "measure", "timestamp")
        fanout_config = PADDLE_FANOUT_ENDPOINTS.get(schema_name)
        if fanout_config is not None and fanout_config.fanout is not None:
            cols = list(fanout_config.primary_keys)
            if fanout_config.partition_key and fanout_config.partition_key not in cols:
                cols.append(fanout_config.partition_key)
            return tuple(cols)
        cols = list(PADDLE_PRIMARY_KEYS.get(schema_name, ["id"]))
        incremental_field_config = PADDLE_INCREMENTAL_FIELDS.get(schema_name, [])
        incremental_field_name = incremental_field_config[0]["field"] if incremental_field_config else None
        partition_key = incremental_field_name or PADDLE_PARTITION_KEYS.get(schema_name)
        if partition_key and partition_key not in cols:
            cols.append(partition_key)
        return tuple(cols)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[PaddleResumeConfig]:
        return ResumableSourceManager[PaddleResumeConfig](inputs, PaddleResumeConfig)

    def source_for_pipeline(
        self,
        config: PaddleSourceConfig,
        resumable_source_manager: ResumableSourceManager[PaddleResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return paddle_source(
            api_key=config.paddle_api_key,
            endpoint=inputs.schema_name,
            team_id=inputs.team_id,
            job_id=inputs.job_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )
