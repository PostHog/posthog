import re
import dataclasses
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable, Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Optional, cast

from django.db import close_old_connections, connection

from products.warehouse_sources.backend.facade.codebase_detection import detect
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_events import WebhookEvents
from products.warehouse_sources.backend.temporal.data_imports.sources.common.webhook_s3 import WebhookSourceManager

if TYPE_CHECKING:
    from products.cdp.backend.templates.hog_function_template import HogFunctionTemplateDC

from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationRecord
from posthog.models.integration import OauthIntegration

from products.warehouse_sources.backend.facade.source_config import (
    DataWarehouseSourceCategory,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldOauthConfig,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceFieldSwitchGroupConfig,
    SuggestedTable,
)
from products.warehouse_sources.backend.temporal.data_imports.schema_flags import is_team_flag_enabled
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    FieldType,
    ResumableSource,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSource,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.canonical_descriptions import (
    CanonicalDescriptions,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import OAuthMixin
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs, SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.stripe import StripeSourceConfig
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.constants import (
    CHARGE_RESOURCE_NAME,
    CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME,
    CUSTOMER_RESOURCE_NAME,
    INVOICE_RESOURCE_NAME,
    PAYMENT_METHOD_HISTORY_MAPPING_KEY,
    PRODUCT_RESOURCE_NAME,
    RESOURCE_TO_STRIPE_OBJECT_TYPE,
    RESOURCE_TO_STRIPE_WEBHOOK_EVENT,
    STRIPE_API_VERSION_ACACIA,
    STRIPE_API_VERSION_ENDIVE,
    STRIPE_HAS_PAYMENT_METHOD_FLAG,
    STRIPE_V2_MONEY_MANAGEMENT_VERSIONS,
    SUBSCRIPTION_RESOURCE_NAME,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.settings import (
    APPEND_ONLY_INCREMENTAL_FIELDS as STRIPE_APPEND_ONLY_INCREMENTAL_FIELDS,
    DEFAULT_OFF_ENDPOINTS as STRIPE_DEFAULT_OFF_ENDPOINTS,
    ENDPOINTS as STRIPE_ENDPOINTS,
    V2_LIST_PATHS as STRIPE_V2_LIST_PATHS,
    WAREHOUSE_PARENT_FANOUT,
    WEBHOOK_ONLY_ENDPOINTS as STRIPE_WEBHOOK_ONLY_ENDPOINTS,
    WEBHOOK_SYNC_ONLY_ENDPOINTS as STRIPE_WEBHOOK_SYNC_ONLY_ENDPOINTS,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.stripe import (
    StripeAuthenticationError,
    StripePermissionError,
    StripeResumeConfig,
    StripeTransientError,
    StripeValidationError,
    WebhookRepin,
    _all_known_webhook_events,
    check_endpoint_permissions as check_stripe_endpoint_permissions,
    create_pinned_webhook_replacement,
    create_webhook,
    delete_webhook,
    delete_webhook_endpoint,
    get_external_webhook_info,
    stripe_source,
    update_webhook_events,
    validate_credentials as validate_stripe_credentials,
    webhook_events as stripe_webhook_events,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

STRIPE_OAUTH_RECONNECT_ERROR = (
    "Your Stripe OAuth connection has expired or been revoked. Please reconnect your Stripe account."
)

STRIPE_OAUTH_REFRESH_FAILED_ERROR = (
    "Couldn't refresh your Stripe OAuth connection. This is usually temporary. Try again in a few minutes."
)

# Stripe's 403 for an OAuth (Stripe App) token names this scope when the app's granted permissions
# don't cover the endpoint. The user can't add a permission to the app, so a restricted API key is
# the way to read the table.
STRIPE_OAUTH_MISSING_SCOPE_PATTERN = "Having the 'read_only' scope"
STRIPE_OAUTH_MISSING_SCOPE_NEXT_STEP = "Connect Stripe with a restricted API key that has read access instead."
STRIPE_OAUTH_MISSING_SCOPE_ERROR = (
    f"The PostHog Stripe app doesn't have access to this table. {STRIPE_OAUTH_MISSING_SCOPE_NEXT_STEP}"
)
# get_non_retryable_errors has no auth method, so this copy also has to hold for an API key.
STRIPE_READ_ONLY_SCOPE_SYNC_ERROR = (
    "Your Stripe connection doesn't have read access to this table, so syncing for it was turned off. "
    "Connect Stripe with a restricted API key that has read access, then turn syncing back on."
)

STRIPE_FULL_ACCESS_KEY_REJECTED_PATTERN = "Full access secret keys aren't allowed for this API"

# These entries describe a sync that was turned off, so credential validation must not show them.
STRIPE_SYNC_ONLY_ERROR_PATTERNS = frozenset(
    {STRIPE_OAUTH_MISSING_SCOPE_PATTERN, STRIPE_FULL_ACCESS_KEY_REJECTED_PATTERN}
)

STRIPE_BASE_URL = "https://dashboard.stripe.com"
STRIPE_ACCOUNT_URL = f"{STRIPE_BASE_URL}/settings/account"

# The API keys URL will pre-fill the form with the account ID, key name and also all the required permissions.
PERMISSIONS = [
    "rak_balance_transaction_source_read",
    "rak_charge_read",
    "rak_customer_read",
    "rak_dispute_read",
    "rak_payout_read",
    "rak_product_read",
    "rak_credit_note_read",
    "rak_invoice_read",
    "rak_plan_read",  # This is `price` in the UI, but `plan` in their API
    "rak_coupon_read",  # Coupons is an importable table and needs its own scope; refunds ride on charge_read
    "rak_subscription_read",
    "rak_application_fee_read",
    "rak_transfer_read",
    "rak_connected_account_read",
    "rak_payment_method_read",
    "rak_event_read",
    "rak_payment_intent_read",
    "rak_setup_intent_read",
    "rak_checkout_session_read",
    "rak_promotion_code_read",
    "rak_tax_rate_read",
    "rak_quote_read",
    "rak_billing_meter_read",
    "rak_entitlement_read",
    "rak_payment_links_read",
    "rak_top_up_read",
    "rak_review_read",
    "rak_shipping_rate_read",
    "rak_webhook_write",
]
# Stripe's 403 text names the scope that would allow the request, e.g. "Having the 'rak_event_read' permission..."
STRIPE_PERMISSION_NAME_PATTERN = re.compile(r"\brak_[a-z0-9_]+")

STRIPE_API_KEYS_URL = f"{STRIPE_BASE_URL}/apikeys/create?name=PostHog&{'&'.join([f'permissions[{i}]={permission}' for i, permission in enumerate(PERMISSIONS)])}"


# Stripe's rejections of the access token itself. Each is also a key of `get_non_retryable_errors`.
STRIPE_TOKEN_REJECTED_PATTERNS = (
    "401 Client Error: Unauthorized for url: https://api.stripe.com",
    "Expired API Key provided",
    "The request does not have valid authentication credentials",
    "Invalid API Key provided",
)


@dataclasses.dataclass(frozen=True)
class _StripeApiKey:
    token: str
    # Stripe refused the refresh token, but the integration is not terminal yet: a later refresh
    # round can still succeed, so a rejection of this token must stay retryable.
    refresh_recoverable: bool = False


def _stripe_grant_rejected(integration: IntegrationRecord) -> bool:
    """Whether Stripe refused the refresh token itself, either for good or in the current failure streak."""
    config = integration.config
    return bool(config.get("refresh_terminal") or config.get("refresh_invalid_grant_count"))


def _retry_token_rejection_until_terminal(
    items: Callable[[], Iterable[Any] | AsyncIterable[Any]], refresh_recoverable: Callable[[], bool]
) -> Callable[[], Iterable[Any] | AsyncIterable[Any]]:
    """Raise Stripe's rejection of the access token as the retryable refresh error while a refresh can still recover.

    The rejection is non-retryable and turns the table off, which no later refresh turns back on.
    """

    def retryable(error: Exception) -> bool:
        return refresh_recoverable() and any(pattern in str(error) for pattern in STRIPE_TOKEN_REJECTED_PATTERNS)

    def sync_items(rows: Iterable[Any]) -> Iterator[Any]:
        try:
            yield from rows
        except Exception as e:
            if retryable(e):
                raise ValueError(STRIPE_OAUTH_REFRESH_FAILED_ERROR) from e
            raise

    async def async_items(rows: AsyncIterable[Any]) -> AsyncIterator[Any]:
        try:
            async for row in rows:
                yield row
        except Exception as e:
            if retryable(e):
                raise ValueError(STRIPE_OAUTH_REFRESH_FAILED_ERROR) from e
            raise

    def wrapped() -> Iterable[Any] | AsyncIterable[Any]:
        rows = items()
        if isinstance(rows, AsyncIterable):
            return async_items(cast(AsyncIterable[Any], rows))
        return sync_items(cast(Iterable[Any], rows))

    return wrapped


@SourceRegistry.register
class StripeSource(
    ResumableSource[StripeSourceConfig, StripeResumeConfig],
    WebhookSource[StripeSourceConfig],
    OAuthMixin,
):
    codebase_detection = detect(
        env=(
            "^STRIPE_(SECRET|API)_KEY$",
            "^STRIPE_PUBLISHABLE_KEY$",
            "^STRIPE_WEBHOOK_SECRET$",
            "^NEXT_PUBLIC_STRIPE_PUBLISHABLE_KEY$",
            "^STRIPE_KEY$",
            "^STRIPE_SECRET$",
            "^STRIPE_(LIVE|TEST)_SECRET_KEY$",
            "^STRIPE_DEVICE_NAME$",
        ),
        script_hosts=("js.stripe.com", "connect-js.stripe.com", "crypto-js.stripe.com", "checkout.stripe.com"),
        npm=(
            "stripe",
            "@stripe/stripe-js",
            "@stripe/react-stripe-js",
            "@stripe/stripe-react-native",
            "@stripe/connect-js",
            "@stripe/react-connect-js",
            "@stripe/terminal-js",
            "@stripe/stripe-terminal-react-native",
            "@stripe/stripe-identity-react-native",
            "@stripe/crypto",
            "@stripe/agent-toolkit",
            "@stripe/ai-sdk",
            "@stripe/token-meter",
            "@stripe/mcp",
            "@stripe/link-cli",
            "@stripe/cli",
            "@stripe/sync-engine",
            "@stripe/sync-integration-supabase",
            "@stripe/ui-extension-sdk",
            "@stripe/extensibility-sdk",
            "@stripe/scripts",
            "@stripe/firestore-stripe-payments",
            "react-stripe-elements",
            "tipsi-stripe",
            "ngx-stripe",
            "@vue-stripe/vue-stripe",
            "svelte-stripe",
        ),
        pypi=("stripe", "stripe-agent-toolkit", "dj-stripe"),
        cargo=(
            "async-stripe",
            "async-stripe-billing",
            "async-stripe-checkout",
            "async-stripe-connect",
            "async-stripe-core",
            "async-stripe-fraud",
            "async-stripe-issuing",
            "async-stripe-misc",
            "async-stripe-payment",
            "async-stripe-product",
            "async-stripe-terminal",
            "async-stripe-treasury",
            "async-stripe-webhook",
            "async-stripe-client-core",
            "stripe-rust",
        ),
        cocoapods=(
            "Stripe",
            "StripePaymentSheet",
            "StripePayments",
            "StripeApplePay",
            "StripePaymentsUI",
            "StripeIdentity",
            "StripeFinancialConnections",
            "StripeConnect",
            "StripeCardScan",
            "StripeCryptoOnramp",
            "StripeIssuing",
            "StripeTerminal",
        ),
        composer=("stripe/stripe-php", "laravel/cashier"),
        go=("github.com/stripe/stripe-go",),
        hex=("stripity_stripe",),
        maven=(
            "com.stripe:stripe-java",
            "com.stripe:stripe-android",
            "com.stripe:paymentsheet",
            "com.stripe:payments-core",
            "com.stripe:financial-connections",
            "com.stripe:financial-connections-lite",
            "com.stripe:identity",
            "com.stripe:connect",
            "com.stripe:crypto-onramp",
            "com.stripe:link",
            "com.stripe:stripecardscan",
            "com.stripe:payment-method-messaging",
            "com.stripe:stripe-wechatpay",
            "com.stripe:stripe-android-issuing-push-provisioning",
            "com.stripe:stripeterminal",
            "com.stripe:stripeterminal-taptopay",
            "com.stripe:stripeterminal-localmobile",
            "com.stripe:stripeterminal-ktx",
            "com.stripe:stripeterminal-appsondevices",
        ),
        pub=(
            "flutter_stripe",
            "flutter_stripe_web",
            "stripe_js",
            "stripe_checkout",
            "stripe_platform_interface",
            "stripe_android",
            "stripe_ios",
        ),
        rubygems=("stripe", "stripe_event"),
        swiftpm=("github.com/stripe/stripe-ios", "github.com/stripe/stripe-terminal-ios"),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs
    has_managed_hogql_schema = True  # canonical Stripe schema in external_table_definitions
    supports_revenue_analytics = True

    REVENUE_ANALYTICS_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
        CHARGE_RESOURCE_NAME: ("id", "created", "customer", "invoice", "currency", "amount_captured", "status"),
        CUSTOMER_RESOURCE_NAME: ("id", "created"),
        INVOICE_RESOURCE_NAME: (
            "id",
            "created",
            "customer",
            "subscription",
            "parent",
            "lines",
            "paid",
            "status",
            "discount",
        ),
        PRODUCT_RESOURCE_NAME: ("id", "name"),
        SUBSCRIPTION_RESOURCE_NAME: ("id", "created", "customer", "status", "plan", "ended_at"),
    }

    supported_versions = (STRIPE_API_VERSION_ACACIA, STRIPE_API_VERSION_ENDIVE)
    default_version = STRIPE_API_VERSION_ENDIVE
    api_docs_url = "https://docs.stripe.com/changelog"

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.STRIPE

    def revenue_analytics_required_columns(self, schema_name: str) -> tuple[str, ...]:
        lowered = schema_name.lower()
        for resource_name, columns in self.REVENUE_ANALYTICS_REQUIRED_COLUMNS.items():
            if resource_name.lower() == lowered:
                return columns
        return ()

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.canonical_descriptions import (
            CANONICAL_DESCRIPTIONS,
        )

        return CANONICAL_DESCRIPTIONS

    @property
    def webhook_template(self) -> Optional["HogFunctionTemplateDC"]:
        from products.warehouse_sources.backend.temporal.data_imports.sources.stripe.webhook_template import template

        return template

    @property
    def webhook_resource_map(self) -> dict[str, str]:
        return RESOURCE_TO_STRIPE_OBJECT_TYPE

    def webhook_events(self, schema_name: str) -> WebhookEvents | None:
        return stripe_webhook_events(schema_name) if schema_name in self.webhook_resource_map else None

    def webhook_mapping_key(self, schema_name: str) -> str:
        # The history table consumes the same `payment_method` events as CustomerPaymentMethod,
        # but `schema_mapping` routes one schema per key — so it registers under a suffixed key
        # that the webhook template fans out to alongside the object-type routing.
        if schema_name == CUSTOMER_PAYMENT_METHOD_HISTORY_RESOURCE_NAME:
            return PAYMENT_METHOD_HISTORY_MAPPING_KEY
        return super().webhook_mapping_key(schema_name)

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.STRIPE,
            category=DataWarehouseSourceCategory.PAYMENTS___BILLING,
            caption=f"Connect your Stripe account to automatically sync your Stripe data into PostHog. You can choose between OAuth (recommended) or legacy RAK Stripe keys. If you choose the latter, you will need your [Stripe account ID]({STRIPE_ACCOUNT_URL}), and create a [restricted API key]({STRIPE_API_KEYS_URL})",
            permissionsCaption="""Currently, **read permissions are required** for the following resources:
            - Under the **Core** resource type, select *read* for **Balance transaction sources**, **Charges**, **Customers**, **Disputes**, **Events**, **PaymentIntents**, **Payment methods**, **Payouts**, **Products**, and **SetupIntents**
            - Under the **Billing** resource type, select *read* for **Credit notes**, **Invoices**, **Prices**, and **Subscriptions**
            - Under the **Connect** resource type, select *read* for the **entire resource**
            - Also select *read* for **Checkout Sessions**, **Coupons**, **Entitlements**, **Meters**, **Payment Links**, **Promotion codes**, **Quotes**, **Reviews**, **Shipping rates**, **Tax rates**, and **Top-ups**
            - Under the **Webhooks** resource type, select *write* for **Webhook endpoints** (required for automatic webhook creation)
            These permissions are automatically pre-filled in the API key creation form if you use the link above, so all you need to do is scroll down and click "Create Key".
            """,
            iconPath="/static/services/stripe.png",
            docsUrl="https://posthog.com/docs/cdp/sources/stripe",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldSelectConfig(
                        name="auth_method",
                        label="Authentication type",
                        required=True,
                        defaultValue="api_key",
                        options=[
                            SourceFieldSelectConfigOption(
                                label="Restricted API key",
                                value="api_key",
                                fields=cast(
                                    list[FieldType],
                                    [
                                        SourceFieldInputConfig(
                                            name="stripe_secret_key",
                                            label="API key",
                                            type=SourceFieldInputConfigType.PASSWORD,
                                            required=True,
                                            placeholder="rk_live_...",
                                            caption=f"Create a [restricted API key]({STRIPE_API_KEYS_URL}) with the pre-defined permissions",
                                            secret=True,
                                        ),
                                    ],
                                ),
                            ),
                            SourceFieldSelectConfigOption(
                                label="OAuth connection",
                                value="oauth",
                                fields=cast(
                                    list[FieldType],
                                    [
                                        SourceFieldOauthConfig(
                                            name="stripe_integration_id",
                                            label="Stripe account",
                                            required=True,
                                            kind="stripe",
                                        ),
                                    ],
                                ),
                            ),
                        ],
                    ),
                    SourceFieldInputConfig(
                        name="stripe_account_id",
                        account_selector=True,
                        label="Account id (optional)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="acct_...",
                        caption="Leave blank in most cases, including when connecting with OAuth. Only set this if you use a Stripe Connect platform key and want to sync a specific connected account. You can find it under Account details in your [Stripe account settings](https://dashboard.stripe.com/settings/account).",
                        secret=False,
                    ),
                    SourceFieldSwitchGroupConfig(
                        name="balance_history_all_customers",
                        sync_setting=True,
                        label="Sync balance history for every customer",
                        caption="By default, the CustomerBalanceTransaction table only includes customers whose balance isn't zero. Turn this on to also include customers whose balance went back to zero. The sync then makes one Stripe request per customer, so it takes longer.",
                        default=False,
                        fields=[],
                    ),
                ],
            ),
            suggestedTables=[
                SuggestedTable(
                    table=CUSTOMER_RESOURCE_NAME,
                    tooltip="Enable for the best Revenue analytics experience.",
                ),
                SuggestedTable(
                    table=CHARGE_RESOURCE_NAME,
                    tooltip="Enable for the best Revenue analytics experience.",
                ),
                SuggestedTable(
                    table=INVOICE_RESOURCE_NAME,
                    tooltip="Enable for the best Revenue analytics experience.",
                ),
                SuggestedTable(
                    table=SUBSCRIPTION_RESOURCE_NAME,
                    tooltip="Enable for the best Revenue analytics experience.",
                ),
                SuggestedTable(
                    table=PRODUCT_RESOURCE_NAME,
                    tooltip="Enable for the best Revenue analytics experience.",
                ),
            ],
            featured=True,
            webhookSetupCaption="""To set up the webhook manually:

1. Go to your [Stripe Dashboard > Developers > Webhooks](https://dashboard.stripe.com/webhooks)
2. Click **Add endpoint**
3. Paste the webhook URL shown below into the **Endpoint URL** field
4. Under **Events to send**, select **All events** (or choose specific events matching your synced tables)
5. Click **Add endpoint**

Once created, copy the **Signing secret** from the webhook details page and add it to your source configuration for signature verification.

If automatic creation failed with a permissions error, the fix depends on how you connected:

- **Restricted API key**: give the key **Write** access on **Webhook endpoints** in your [Stripe API keys settings](https://dashboard.stripe.com/apikeys), then reconnect the source.
- **OAuth**: Stripe doesn't let apps create webhooks, so reconnecting won't fix this. Use the manual steps above.""",
            webhookFields=cast(
                list[FieldType],
                [
                    SourceFieldInputConfig(
                        name="signing_secret",
                        label="Signing secret",
                        type=SourceFieldInputConfigType.PASSWORD,
                        required=True,
                        placeholder="whsec_...",
                        secret=True,
                    ),
                ],
            ),
        )

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        # Order matters: the finalization activity shows the message of the *first* pattern that
        # matches, so keys that carry actionable copy come before the catch-alls that surface
        # Stripe's own text.
        return {
            "401 Client Error: Unauthorized for url: https://api.stripe.com": "Your Stripe credentials do not have permissions to access endpoint. Please check your configuration and permissions in Stripe, then try again.",
            "403 Client Error: Forbidden for url: https://api.stripe.com": "Your Stripe credentials do not have permissions to access endpoint. Please check your configuration and permissions in Stripe, then try again.",
            "Expired API Key provided": "Your Stripe credentials have expired. If you connected with OAuth, reconnect your Stripe account. If you use an API key, create a new key and update the source.",
            # Stripe's generic 401, with none of the detail "Invalid"/"Expired API Key provided"
            # carry and no named cause. Surface Stripe's own text (None) instead of asserting one.
            "The request does not have valid authentication credentials": None,
            "Invalid API Key provided": None,
            # Stripe rejects the request when the restricted key has an IP allowlist that doesn't
            # include PostHog's egress IPs. This is a customer-side key configuration that retrying
            # can never satisfy, so stop retrying. Match the stable phrase, not the appended IP.
            "does not allow requests from your IP address": "Your Stripe API key restricts requests by IP address and is blocking PostHog. Remove the IP restriction on your restricted key in Stripe (or allowlist PostHog's IP addresses), then try again.",
            STRIPE_OAUTH_MISSING_SCOPE_PATTERN: STRIPE_READ_ONLY_SCOPE_SYNC_ERROR,
            # Restricted key is missing a read scope for the endpoint being synced (e.g. "Prices Read"
            # / 'plan_read'). The customer must add the scope in Stripe — retrying won't help. Surface
            # Stripe's raw message (None) since it names the exact scope to enable.
            "does not have the required permissions for this endpoint": None,
            # The customer pasted a publishable key (pk_...) instead of a secret/restricted key.
            # Publishable keys can't authenticate any of the read endpoints we sync, so every retry
            # fails identically — match Stripe's stable rejection text (the request id varies).
            "This API call cannot be made with a publishable API key": "Your Stripe API key is a publishable key, which cannot be used to sync data. Please use a secret or restricted key instead, then reconnect.",
            # Stripe's API v2 endpoints (the money management tables in V2_LIST_PATHS) refuse a full
            # access secret key (sk_...), while the v1 tables accept it. Every retry sends the same key,
            # so it fails identically. The message `str(stripe.PermissionError)` gives inside the
            # activity has no class name, so the "PermissionError" catch-all below does not match it.
            STRIPE_FULL_ACCESS_KEY_REJECTED_PATTERN: "Stripe's Money Management tables (OutboundPayment, PayoutIntent, ReceivedCredit, and InboundTransfer) don't accept a full access secret key, so syncing for this table was turned off. To sync it, reconnect the source with a restricted API key, then turn syncing back on.",
            # The connected Stripe account's plan doesn't include billing credit grants in livemode.
            # Raised from `client.billing.credit_grants.list`, the parent call for BillingCreditGrant,
            # BillingCreditBalanceTransaction, and BillingCreditBalanceSummary, so every retry against
            # any of the three fails the same way until the plan changes.
            "does not include billing credit grants": "Your Stripe account's plan doesn't include billing credit grants, so syncing for this table was turned off. BillingCreditGrant, BillingCreditBalanceTransaction, and BillingCreditBalanceSummary all list through the same Stripe call, so each will fail the same way until the plan changes. Contact the Stripe sales team to upgrade your plan if you need this data, then turn syncing back on.",
            # The customer pasted an Organization API key, which Stripe scopes to no single account —
            # every request needs a target account via a Stripe-Context header. Only the v2 money-
            # management lists send one, and only when an "Account id" is configured (_stripe_v2_client),
            # so every v1 endpoint this source syncs still fails identically; retrying can't help, and
            # Stripe's own text is stable (no request id or account id embedded).
            "Please include the Stripe-Context header with your target account when using an Organization API key": "Your Stripe API key is an Organization API key, which isn't supported. Please use a secret or restricted API key scoped to a single Stripe account instead, then reconnect.",
            # A non-Connect key was sent with a `stripe_account` header (the source's "Account id"),
            # so Stripe rejects the whole request for the account rather than a specific scope.
            "Only Stripe Connect platforms can work with other accounts": "Stripe rejected the request because your API key isn't authorized for the configured Stripe account. The 'Account id' in your source settings only applies to Stripe Connect platform accounts — remove or correct it if your key belongs directly to the account, then reconnect.",
            # Stripe's `account_invalid` rejection: the key can't reach the configured account (a
            # `stripe_account` header it isn't authorized for) or the connected application's access
            # was revoked. Surfaced mid-sync as `stripe.PermissionError` straight out of `get_rows`,
            # so it never matches the URL-based 403 key. Retrying can't fix a key/account mismatch or
            # a revoked grant — match Stripe's stable message (the account id and key are redacted out
            # of the substring). `_is_stripe_account_access_error` classifies the same phrase for the
            # webhook-creation path.
            "does not have access to account": "Stripe rejected the request because your API key isn't authorized for the configured Stripe account. Remove or correct the 'Account id' in your source settings if your key belongs directly to the account. If you connected via OAuth, the application access may have been revoked — reconnect your Stripe account.",
            # The key itself belongs to a connected account (not the platform), so Stripe refuses the
            # `stripe_account` header (the source's "Account id") outright — nesting Connect access
            # two levels deep isn't supported. This surfaces on every endpoint the sync calls with
            # that header set (observed on `disputes.list`, not just `accounts.list`), so the fix is
            # the account/key configuration, not any one table. Same customer misconfiguration as the
            # platform-only rejection above, just Stripe's other wording for it.
            "connected accounts of your platform's connected accounts": "Stripe rejected the request because your API key belongs to a connected account, which cannot access other connected accounts. Remove the 'Account id' in your source settings, or use a platform API key instead, then reconnect.",
            # The connected Stripe account's plan doesn't include a feature in live mode (seen for
            # billing credit grants). Every retry hits the same account/plan combination and fails
            # identically, so there's nothing to do but stop. Stripe's own text already tells the
            # customer who to contact, so surface it as-is (None).
            "does not include billing credit grants in livemode": None,
            # Deterministic credential/config errors from _get_api_key and OAuthMixin
            "Missing Stripe API key": "Stripe API key is not configured. Please update the source configuration.",
            "Missing Stripe integration ID": "Stripe integration ID is not configured. Please reconnect your Stripe account.",
            "Missing integration ID": "Integration ID is not configured. Please reconnect your Stripe account.",
            "Integration not found": "The linked Stripe integration no longer exists. Please reconnect your Stripe account.",
            "Stripe access token not found": "Stripe OAuth access token is missing. Please reconnect your Stripe account.",
            STRIPE_OAUTH_RECONNECT_ERROR: STRIPE_OAUTH_RECONNECT_ERROR,
            # A table that only newer API versions serve, synced under an older pinned version.
            # The message names the versions that serve it.
            "is not available on Stripe API version": None,
            # Stripe's own `invalid_request_error` body with no usable detail, seen when listing a
            # specific customer's nested resources (e.g. payment methods). It is a 400-class error,
            # so retrying replays the identical request against the same customer and fails
            # identically every time. Stripe's own message isn't actionable, so surface a message
            # that points at the account rather than showing the raw string.
            "error_details_unknown": "Stripe rejected a request for one of your resources without a specific reason. Check your Stripe account for any restrictions or contact Stripe support, then try again.",
            # Catch-all for every other `stripe.PermissionError`, surfacing Stripe's raw permission
            # message (None) because it names the specific scope that's missing (e.g. "Having the
            # 'rak_payment_method_read' permission would allow this request to continue").
            # `_clean_stripe_error_message` collapses the redacted-key asterisk run before the
            # message reaches this layer, so it stays toast-sized.
            #
            # Last on purpose. The message this is matched against carries the failing exception
            # class (Temporal renders a wrapped activity failure as `<ExceptionClass>: <message>`),
            # so this key matches every permission failure raised mid-sync — including the ones the
            # keys above already explain. Ordered any earlier it wins the first-match and strands
            # those failures on Stripe's raw text.
            "PermissionError": None,
        }

    def get_retryable_errors(self) -> set[str]:
        # A 429 is already retried in-process by _RateLimitRetryingRequestsClient's Retry-After-aware
        # backoff (see stripe.py); if that budget still exhausts, Temporal's activity retry picks it
        # back up, so this is self-recovering rather than a tracked-exception-worthy failure.
        #
        # A non-4xx `stripe.APIError` (a genuine backend problem on Stripe's side) is already retried
        # in-process by the SDK's own 5xx backoff before it can reach here, so the same reasoning
        # applies. Stripe's docs describe these as safe to retry. The server-generated message text
        # varies between several known phrasings, so match the boilerplate phrases they share rather
        # than the full message: "notified of the problem" covers Stripe's backend-communication
        # errors, and "An unknown error occurred" covers the generic 5xx it can't attribute to a more
        # specific cause (some of which arrive without the "notified" boilerplate).
        return {
            "Request rate limit exceeded",
            "notified of the problem",
            "An unknown error occurred",
            STRIPE_OAUTH_REFRESH_FAILED_ERROR,
        }

    def _get_api_key(self, config: StripeSourceConfig, team_id: int) -> str:
        return self._resolve_api_key(config, team_id).token

    def _resolve_api_key(self, config: StripeSourceConfig, team_id: int) -> _StripeApiKey:
        if config.auth_method.selection == "api_key":
            if not config.auth_method.stripe_secret_key:
                raise ValueError("Missing Stripe API key")
            return _StripeApiKey(config.auth_method.stripe_secret_key)

        if not config.auth_method.stripe_integration_id:
            raise ValueError("Missing Stripe integration ID")

        integration = self.get_oauth_integration(config.auth_method.stripe_integration_id, team_id)

        # Stripe can reject the refresh token while the stored access token still works, so a
        # rejected grant does not stop the sync. Stripe's own 401 decides when the token is dead.
        # A terminal integration is not refreshed again.
        oauth_integration = OauthIntegration(integration)
        if not integration.config.get("refresh_terminal") and oauth_integration.access_token_expired():
            integration = oauth_integration.refresh_access_token()
            # A failed refresh does not raise. A transient failure leaves an expired token, and
            # Stripe's 401 for it is non-retryable, so raise a retryable error before it.
            if not _stripe_grant_rejected(integration) and OauthIntegration(integration).access_token_expired(
                time_threshold=timedelta(minutes=1)
            ):
                raise ValueError(STRIPE_OAUTH_REFRESH_FAILED_ERROR)

        if not integration.access_token:
            raise ValueError("Stripe access token not found")
        return _StripeApiKey(
            integration.access_token,
            refresh_recoverable=_stripe_grant_rejected(integration) and not integration.config.get("refresh_terminal"),
        )

    def _resolve_api_key_closing_connection(self, config: StripeSourceConfig, team_id: int) -> _StripeApiKey:
        # Runs in a long-lived executor thread outside Django's request cycle, so close the
        # connection an OAuth lookup opens instead of leaving it idle on that thread.
        close_old_connections()
        try:
            return self._resolve_api_key(config, team_id)
        finally:
            connection.close()

    def get_schemas(
        self,
        config: StripeSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        serves_v2_lists = self.resolve_api_version(api_version) in STRIPE_V2_MONEY_MANAGEMENT_VERSIONS
        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=False,
                # An endpoint supports webhooks iff a Stripe event emits its object type — i.e. it's in
                # RESOURCE_TO_STRIPE_WEBHOOK_EVENT (the same map that drives event subscription) — or
                # it's webhook-only (e.g. Discount, no list API). This is what lets CustomerPaymentMethod
                # move to webhook sync after its initial backfill instead of re-sweeping every customer,
                # while CustomerBalanceTransaction (no Stripe event) stays API-sweep-only.
                supports_webhooks=(
                    endpoint in RESOURCE_TO_STRIPE_WEBHOOK_EVENT or endpoint in STRIPE_WEBHOOK_ONLY_ENDPOINTS
                ),
                # Two flavors restrict the UI to the webhook sync method: resources with no list
                # API at all (WEBHOOK_ONLY_ENDPOINTS — their poll yields nothing), and history
                # tables (WEBHOOK_SYNC_ONLY_ENDPOINTS) whose non-webhook sync would truncate the
                # captured history on every run. Only the former sets `webhook_only` on the
                # SourceResponse (`stripe_source`): history tables still poll once, to seed from
                # the currently-attached sweep before webhook events take over.
                webhook_only=(
                    endpoint in STRIPE_WEBHOOK_ONLY_ENDPOINTS or endpoint in STRIPE_WEBHOOK_SYNC_ONLY_ENDPOINTS
                ),
                # nested resources are only full refresh and are not in STRIPE_APPEND_ONLY_INCREMENTAL_FIELDS
                supports_append=STRIPE_APPEND_ONLY_INCREMENTAL_FIELDS.get(endpoint, None) is not None,
                incremental_fields=STRIPE_APPEND_ONLY_INCREMENTAL_FIELDS.get(endpoint, []),
                should_sync_default=endpoint not in STRIPE_DEFAULT_OFF_ENDPOINTS,
            )
            for endpoint in STRIPE_ENDPOINTS
            if serves_v2_lists or endpoint not in STRIPE_V2_LIST_PATHS
        ]
        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]
        return schemas

    def validate_credentials(
        self,
        config: StripeSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        # No schema_name → basic auth probe. With schema_name → probe that endpoint.
        endpoints = [schema_name] if schema_name is not None else None
        try:
            api_key = self._get_api_key(config, team_id)
            if validate_stripe_credentials(
                api_key,
                endpoints,
                auth_method=config.auth_method.selection,
                api_version=self.resolve_api_version(api_version),
            ):
                return True, None
            else:
                return False, "Invalid Stripe credentials"
        except StripeAuthenticationError:
            if config.auth_method.selection == "oauth":
                return False, STRIPE_OAUTH_RECONNECT_ERROR
            # Stripe's 401 body echoes the rejected key verbatim, so interpolating `e.stripe_message`
            # leaks whatever the user pasted (often a password) into the toast and the
            # `warehouse credentials invalid` analytics event. The guidance below stands on its own.
            return (
                False,
                "Stripe rejected the API key. Double-check that you pasted a restricted key (rk_live_...) for the same Stripe account, with no extra whitespace, and that it has not been revoked.",
            )
        except StripePermissionError as e:
            stripe_messages = list(e.missing_permissions.values())
            if config.auth_method.selection == "oauth" and any(
                STRIPE_OAUTH_MISSING_SCOPE_PATTERN in msg for msg in stripe_messages
            ):
                return (
                    False,
                    f"The PostHog Stripe app doesn't have access to {', '.join(e.missing_permissions.keys())}. "
                    f"{STRIPE_OAUTH_MISSING_SCOPE_NEXT_STEP}",
                )
            # Other 403s, such as revoked app access, have curated copy.
            for msg in stripe_messages:
                for pattern, friendly in self.get_non_retryable_errors().items():
                    if friendly and pattern not in STRIPE_SYNC_ONLY_ERROR_PATTERNS and pattern in msg:
                        return False, friendly
            # Stripe's verbose error (request id, status, headers) bloats the toast, so keep only the
            # resource names and the scope names Stripe says would allow the request.
            message = f"Stripe credentials lack permissions for {', '.join(e.missing_permissions.keys())}."
            scopes = sorted(
                {
                    scope
                    for stripe_message in stripe_messages
                    for scope in STRIPE_PERMISSION_NAME_PATTERN.findall(stripe_message)
                }
            )
            if scopes:
                message += f" In Stripe, add these permissions to your restricted API key: {', '.join(scopes)}."
            return False, message
        except StripeTransientError:
            # Stripe was unreachable or 5xx'd during the probe. The key may be fine, so don't echo
            # Stripe's internal text as a validation failure — point the user at a retry.
            return (
                False,
                "Couldn't reach Stripe to validate your credentials. This is usually temporary. Please try again in a few minutes.",
            )
        except StripeValidationError as e:
            # Non-403, non-transient failures. Stripe's own text names request parameters the user
            # never controls, so map known rejections to their curated copy and send the rest to
            # error tracking behind a generic next step.
            for msg in e.errors.values():
                for pattern, friendly in self.get_non_retryable_errors().items():
                    if friendly and pattern in msg:
                        return False, friendly
            capture_exception(e, {"stripe_errors": e.errors, "missing_permissions": e.missing_permissions})
            return (
                False,
                "Stripe couldn't read your account with this API key. Check that the account is active in "
                "your Stripe dashboard or contact Stripe support, then reconnect.",
            )
        except ValueError as e:
            # `_get_api_key` raises ValueError for config problems (missing API key, missing
            # integration ID, missing access token) and for a failed OAuth refresh. The user-facing
            # wording for the config problems lives in `get_non_retryable_errors`; reuse it so this
            # path doesn't leak the internal "Missing Stripe integration ID" string. The refresh
            # message is already user-facing, so it falls through as the raw message.
            raw = str(e)
            for pattern, friendly in self.get_non_retryable_errors().items():
                if friendly and pattern in raw:
                    return False, friendly
            return False, raw
        except Exception as e:
            return False, str(e)

    def get_endpoint_permissions(
        self, config: StripeSourceConfig, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        # 401 → mark every endpoint with the auth error so caller can surface it once.
        try:
            api_key = self._get_api_key(config, team_id)
        except ValueError as e:
            # Credential-config issues and a failed OAuth refresh from _get_api_key. Each message is
            # curated and safe to surface.
            return dict.fromkeys(endpoints, str(e))
        except Exception as e:
            # Unknown failure (OAuth refresh, integration lookup, etc.). Capture for triage but
            # render a generic reason so we never leak an unintended message to the UI.
            capture_exception(e)
            return dict.fromkeys(endpoints, "Stripe credentials are not available")

        try:
            permissions = check_stripe_endpoint_permissions(
                api_key,
                endpoints,
                auth_method=config.auth_method.selection,
                api_version=self.resolve_api_version(api_version),
            )
        except StripeAuthenticationError as e:
            return dict.fromkeys(endpoints, e.stripe_message)

        if config.auth_method.selection != "oauth":
            return permissions
        return {
            endpoint: STRIPE_OAUTH_MISSING_SCOPE_ERROR
            if reason and STRIPE_OAUTH_MISSING_SCOPE_PATTERN in reason
            else reason
            for endpoint, reason in permissions.items()
        }

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[StripeResumeConfig]:
        return ResumableSourceManager[StripeResumeConfig](inputs, StripeResumeConfig)

    def get_webhook_source_manager(self, inputs: SourceInputs) -> WebhookSourceManager:
        return WebhookSourceManager(inputs, inputs.logger)

    def create_webhook(
        self, config: StripeSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookCreationResult:
        api_key = self._get_api_key(config, team_id)
        return create_webhook(
            api_key,
            config.stripe_account_id,
            webhook_url,
            api_version=self.resolve_api_version(api_version),
            auth_method=config.auth_method.selection,
        )

    def get_desired_webhook_events(
        self, config: StripeSourceConfig, eligible_schema_names: list[str]
    ) -> list[str] | None:
        # Every mappable event, not just the selected tables — auto-heals webhooks created
        # before RESOURCE_TO_STRIPE_WEBHOOK_EVENT gained new resources.
        return _all_known_webhook_events()

    def sync_webhook_events(
        self,
        config: StripeSourceConfig,
        webhook_url: str,
        team_id: int,
        eligible_schema_names: list[str],
        api_version: str | None = None,
    ) -> WebhookSyncResult:
        api_key = self._get_api_key(config, team_id)
        desired_events = self.get_desired_webhook_events(config, eligible_schema_names) or []
        return update_webhook_events(api_key, config.stripe_account_id, webhook_url, desired_events)

    def get_external_webhook_info(
        self, config: StripeSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> ExternalWebhookInfo:
        api_key = self._get_api_key(config, team_id)
        return get_external_webhook_info(api_key, config.stripe_account_id, webhook_url)

    def delete_webhook(
        self, config: StripeSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookDeletionResult:
        try:
            api_key = self._get_api_key(config, team_id)
        except ValueError as e:
            if str(e) == STRIPE_OAUTH_REFRESH_FAILED_ERROR:
                return WebhookDeletionResult(
                    success=False,
                    error="Couldn't remove the Stripe webhook because the Stripe connection couldn't be refreshed. Remove the webhook endpoint in your Stripe dashboard.",
                )
            # Removing the endpoint is best-effort cleanup when a source is deleted, by which point
            # its OAuth integration may already be gone, leaving no key to reach Stripe. Report the
            # skip instead of raising: raising aborts the caller before it disables the hog function,
            # and captures noise on an otherwise-successful deletion.
            return WebhookDeletionResult(
                success=False,
                error="Couldn't remove the Stripe webhook because the connected account is no longer available.",
            )
        return delete_webhook(api_key, config.stripe_account_id, webhook_url)

    def create_pinned_webhook_replacement(
        self, config: StripeSourceConfig, webhook_url: str, team_id: int, api_version: str | None = None
    ) -> WebhookRepin:
        """Step one of moving an unpinned endpoint onto this source's API version.
        The caller must store the returned signing secret before it calls
        `delete_webhook_endpoint` for the replaced endpoint."""
        api_key = self._get_api_key(config, team_id)
        return create_pinned_webhook_replacement(
            api_key,
            config.stripe_account_id,
            webhook_url,
            api_version=self.resolve_api_version(api_version),
        )

    def delete_webhook_endpoint(
        self, config: StripeSourceConfig, endpoint_id: str, team_id: int
    ) -> WebhookDeletionResult:
        api_key = self._get_api_key(config, team_id)
        return delete_webhook_endpoint(api_key, config.stripe_account_id, endpoint_id)

    def source_for_pipeline(
        self,
        config: StripeSourceConfig,
        resumable_source_manager: ResumableSourceManager[StripeResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        webhook_source_manager = self.get_webhook_source_manager(inputs)
        resolved_key: list[_StripeApiKey] = []

        def remember(api_key: _StripeApiKey) -> str:
            resolved_key[:] = [api_key]
            return api_key.token

        response = stripe_source(
            api_key=lambda: remember(self._resolve_api_key(config, inputs.team_id)),
            account_id=config.stripe_account_id,
            endpoint=inputs.schema_name,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value,
            db_incremental_field_earliest_value=inputs.db_incremental_field_earliest_value,
            logger=inputs.logger,
            resumable_source_manager=resumable_source_manager,
            webhook_source_manager=webhook_source_manager,
            events=self.webhook_events(inputs.schema_name),
            api_version=self.resolve_api_version(inputs.api_version),
            team_id=inputs.team_id,
            source_id=inputs.source_id,
            # Both are required for the warehouse parent path, and both default to off, so a
            # conversion that declares a parent without threading these silently keeps polling
            # the parent API while the fan-out telemetry reports otherwise.
            use_warehouse_parent=inputs.fanout_warehouse_reuse,
            api_key_provider=lambda: remember(self._resolve_api_key_closing_connection(config, inputs.team_id)),
            include_zero_balance_customers=bool(
                config.balance_history_all_customers and config.balance_history_all_customers.enabled
            ),
            parent_gated_expand_enabled=lambda: is_team_flag_enabled(inputs.team_id, STRIPE_HAS_PAYMENT_METHOD_FLAG),
        )
        response.items = _retry_token_rejection_until_terminal(
            response.items, lambda: bool(resolved_key) and resolved_key[0].refresh_recoverable
        )
        return response

    def get_required_parent_schemas(self, schema_name: str) -> list[str]:
        # These sweeps run from the SDK rather than a DependentEndpointConfig, so the dependency
        # is read off the same declaration the resolve and the sweep read rather than derived.
        converted = WAREHOUSE_PARENT_FANOUT.get(schema_name)
        return [converted.schema] if converted else []
