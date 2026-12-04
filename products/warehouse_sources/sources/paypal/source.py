from typing import Optional, cast

from products.warehouse_sources.sources.paypal._config import PayPalSourceConfig
from products.warehouse_sources.sources.paypal.paypal import (
    PayPalResumeConfig,
    check_endpoint_permissions,
    paypal_source,
    validate_credentials as validate_paypal_credentials,
)
from products.warehouse_sources.sources.paypal.settings import (
    ENDPOINTS,
    INCREMENTAL_FIELDS,
    TRANSACTIONS_INCREMENTAL_LOOKBACK_SECONDS,
)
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

_ENVIRONMENT_MISMATCH = "Check the client ID and the secret, and that they belong to the {} environment."


@SourceRegistry.register
class PayPalSource(ResumableSource[PayPalSourceConfig, PayPalResumeConfig]):
    codebase_detection = detect(
        env=("^PAYPAL_",),
        script_hosts=("www.paypal.com", "www.paypalobjects.com"),
        npm=(
            "@paypal/paypal-js",
            "@paypal/react-paypal-js",
            "@paypal/paypal-server-sdk",
            "@paypal/checkout-server-sdk",
        ),
        pypi=("paypal-server-sdk", "paypal-checkout-serversdk", "paypalrestsdk"),
        composer=("paypal/paypal-server-sdk", "paypal/paypal-checkout-sdk", "paypal/rest-api-sdk-php"),
        maven=("com.paypal.sdk:paypal-server-sdk", "com.paypal.sdk:checkout-sdk"),
        rubygems=("paypal-server-sdk", "paypal-sdk-rest"),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    # PayPal versions each API on its own (/v1/reporting, /v2/invoicing), with no account-wide
    # version to pin.
    api_docs_url = "https://developer.paypal.com/api/rest/"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.PAYPAL

    @property
    def connection_host_fields(self) -> list[str]:
        # `environment` picks the host that receives the client secret.
        return ["environment"]

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "401 Client Error: Unauthorized for url: https://api-m.paypal.com": "PayPal rejected your app credentials. "
            + _ENVIRONMENT_MISMATCH.format("live"),
            "401 Client Error: Unauthorized for url: https://api-m.sandbox.paypal.com": "PayPal rejected your app credentials. "
            + _ENVIRONMENT_MISMATCH.format("sandbox"),
            "400 Client Error: Bad Request for url: https://api-m.paypal.com/v1/oauth2/token": "PayPal could not issue a token for your app. "
            + _ENVIRONMENT_MISMATCH.format("live"),
            "400 Client Error: Bad Request for url: https://api-m.sandbox.paypal.com/v1/oauth2/token": "PayPal could not issue a token for your app. "
            + _ENVIRONMENT_MISMATCH.format("sandbox"),
            "PayPal error: RESULTSET_TOO_LARGE": "PayPal found more than 10,000 transactions in a single hour, which Transaction Search can't return, so the transactions table can't sync for this account.",
            "403 Client Error: Forbidden for url": "Your PayPal app can't read this table. In the PayPal developer dashboard, turn on the feature the table needs (Transaction search, Disputes, Invoicing or Subscriptions) for the app.",
        }

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.paypal.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_schemas(
        self,
        config: PayPalSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(
            ENDPOINTS,
            INCREMENTAL_FIELDS,
            names,
            # Both re-read rows that change after creation, so an append would duplicate them.
            merge_only=("transactions", "disputes"),
            default_incremental_lookback_seconds={"transactions": TRANSACTIONS_INCREMENTAL_LOOKBACK_SECONDS},
        )

    def validate_credentials(
        self,
        config: PayPalSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        valid, error = validate_paypal_credentials(config.environment, config.client_id, config.client_secret)
        if not valid or schema_name is None:
            # At create, a token proves the credentials. Table access is reported per table.
            return valid, error
        reason = self.get_endpoint_permissions(config, team_id, [schema_name]).get(schema_name)
        return reason is None, reason

    def get_endpoint_permissions(
        self,
        config: PayPalSourceConfig,
        team_id: int,
        endpoints: list[str],
        api_version: str | None = None,
    ) -> dict[str, str | None]:
        return check_endpoint_permissions(config.environment, config.client_id, config.client_secret, endpoints)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[PayPalResumeConfig]:
        return ResumableSourceManager[PayPalResumeConfig](inputs, PayPalResumeConfig)

    def source_for_pipeline(
        self,
        config: PayPalSourceConfig,
        resumable_source_manager: ResumableSourceManager[PayPalResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return paypal_source(
            environment=config.environment,
            client_id=config.client_id,
            client_secret=config.client_secret,
            endpoint=inputs.schema_name,
            manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.PAYPAL,
            category=DataWarehouseSourceCategory.PAYMENTS___BILLING,
            label="PayPal",
            caption="""Import transactions (with fees, refunds and denied payments), balances, disputes, invoices, subscription plans and catalog products from a PayPal business account.

Create a REST app for the account in the [PayPal developer dashboard](https://developer.paypal.com/dashboard/applications), turn on **Transaction search** (and **Disputes**, **Invoicing** or **Subscriptions** for those tables), then paste the app's client ID and secret. To import more than one PayPal account, add one source per account.

PayPal serves three years of transaction history.""",
            docsUrl="https://posthog.com/docs/cdp/sources/paypal",
            iconPath="/static/services/paypal.png",
            releaseStatus=ReleaseStatus.BETA,
            fields=cast(
                list[FieldType],
                [
                    SourceFieldSelectConfig(
                        name="environment",
                        label="Environment",
                        required=True,
                        defaultValue="live",
                        options=[
                            SourceFieldSelectConfigOption(label="Live", value="live"),
                            SourceFieldSelectConfigOption(label="Sandbox", value="sandbox"),
                        ],
                    ),
                    SourceFieldInputConfig(
                        name="client_id",
                        label="Client ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="",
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
                ],
            ),
        )
