from typing import Optional, cast

import requests
import structlog
from google.auth.exceptions import RefreshError

from products.warehouse_sources.sources.google_analytics._config import GoogleAnalyticsSourceConfig
from products.warehouse_sources.sources.google_analytics.google_analytics import (
    QUOTA_EXHAUSTED_ERROR_PREFIX,
    SERVER_ERROR_PREFIX,
    GoogleAnalyticsResumeConfig,
    get_property_metadata,
    google_analytics_session,
    google_analytics_source,
    normalize_property_id,
)
from products.warehouse_sources.sources.google_analytics.settings import (
    GOOGLE_ANALYTICS_INCREMENTAL_FIELD,
    CustomReportError,
    build_report_schemas,
)
from products.warehouse_sources.sources.sdk import (
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    IntegrationNotFound,
    OAuthMixin,
    ProductKey,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldOauthConfig,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    capture_exception,
    detect,
)

logger = structlog.get_logger(__name__)

# Fallback messages for unexpected failures during credential validation. The raw exception can
# embed OAuth tokens, ids, or an HTML error body, so we capture it for debugging and show generic
# guidance instead of surfacing `str(e)` to the user.
_LOAD_CONNECTION_ERROR = (
    "PostHog couldn't load your Google Analytics connection. Reconnect your Google account, then try again."
)
_PROPERTY_METADATA_ERROR = (
    "PostHog couldn't reach Google Analytics to read your property. Wait a few minutes, then try again."
)

_QUOTA_EXHAUSTED_MESSAGE = (
    "Your Google Analytics property ran out of API quota before this sync finished. Lower 'Days of history "
    "to sync initially', or use fewer dimensions in your custom reports."
)
_SERVER_ERROR_MESSAGE = (
    "Google Analytics was temporarily unavailable, so this sync couldn't finish. This is on Google's side, "
    "and the next sync runs on schedule."
)

# Google answers the metadata probe with 403 both when the account can't read the property (or the
# property doesn't exist) and when the user unticked the Analytics scope on the consent screen. Only
# a 401 means the token itself is bad, so reconnecting is the fix for the scope and 401 cases only.
_CREDENTIALS_REJECTED_ERROR = (
    "Google rejected the credentials for this connection. Reconnect your Google account, then try again."
)
_PROPERTY_ACCESS_ERROR = (
    "Your connected Google account can't read this Google Analytics property. Check the property ID, "
    "or reconnect and choose the Google account that has access to it."
)
_MISSING_SCOPE_ERROR = (
    "Your Google connection doesn't include Google Analytics access. Reconnect your Google account "
    "and allow Google Analytics access when Google asks."
)


@SourceRegistry.register
class GoogleAnalyticsSource(ResumableSource[GoogleAnalyticsSourceConfig, GoogleAnalyticsResumeConfig], OAuthMixin):
    # gtag.js loads from googletagmanager.com, so a Tag Manager container also matches. It nearly always carries GA.
    codebase_detection = detect(
        env=(
            "^GOOGLE_ANALYTICS_",
            "^GA4_",
            "^NEXT_PUBLIC_GA_ID$",
            "^NEXT_PUBLIC_GA_MEASUREMENT_ID$",
            "^NUXT_PUBLIC_GTAG_ID$",
            "^GA_MEASUREMENT_ID$",
            "^GA_TRACKING_ID$",
            "^ANALYTICS_PROPERTY_ID$",
        ),
        script_hosts=("google-analytics.com", "googletagmanager.com", "stats.g.doubleclick.net"),
        npm=(
            "react-ga4",
            "@google-analytics/data",
            "@google-analytics/admin",
            "react-ga",
            "ga-gtag",
            "vue-gtag",
            "vue-gtag-next",
            "vue-analytics",
            "nuxt-gtag",
            "@nuxtjs/google-analytics",
            "@nuxtjs/google-gtag",
            "gatsby-plugin-google-gtag",
            "gatsby-plugin-google-analytics",
            "ngx-google-analytics",
            "@analytics/google-analytics",
            "@types/gtag.js",
            "@types/google.analytics",
            "universal-analytics",
            "@react-native-firebase/analytics",
            "expo-firebase-analytics",
            "ga-4-react",
            "nextjs-google-analytics",
            "autotrack",
            "@vuepress/plugin-google-analytics",
        ),
        pypi=(
            "google-analytics-data",
            "google-analytics-admin",
            "analytics-mcp",
            "ga4mp",
            "google-measurement-protocol",
        ),
        cargo=(
            "google-analytics3",
            "google-analyticsreporting4",
            "google-analyticsdata1_beta",
            "google-analyticsadmin1_alpha",
        ),
        cocoapods=("FirebaseAnalytics", "GoogleAnalytics", "GoogleAppMeasurement"),
        composer=(
            "google/analytics-data",
            "google/analytics-admin",
            "theiconic/php-ga-measurement-protocol",
            "spatie/laravel-analytics",
            "br33f/php-ga4-mp",
        ),
        go=("cloud.google.com/go/analytics",),
        hex=(
            "google_api_analytics",
            "google_api_analytics_admin",
            "google_api_analytics_data",
            "google_api_analytics_reporting",
        ),
        maven=(
            "com.google.analytics:google-analytics-data",
            "com.google.analytics:google-analytics-admin",
            "com.google.apis:google-api-services-analytics",
            "com.google.apis:google-api-services-analyticsreporting",
            "com.google.apis:google-api-services-analyticsadmin",
            "com.google.apis:google-api-services-analyticsdata",
            "com.google.firebase:firebase-analytics",
            "com.google.firebase:firebase-analytics-ktx",
            "com.google.android.gms:play-services-analytics",
        ),
        pub=("firebase_analytics", "usage"),
        rubygems=(
            "google-analytics-data",
            "google-analytics-admin",
            "google-analytics-data-v1beta",
            "google-analytics-admin-v1alpha",
            "google-apis-analytics_v3",
            "google-apis-analyticsreporting_v4",
            "google-apis-analyticsadmin_v1alpha",
            "google-apis-analyticsdata_v1beta",
            "staccato",
            "legato",
            "gabba",
            "google-analytics-rails",
        ),
        swiftpm=("github.com/google/googleappmeasurement",),
        alternative_to=(ProductKey.WEB_ANALYTICS,),
    )

    supported_versions = ("v1",)
    default_version = "v1"
    api_docs_url = "https://developers.google.com/analytics/devguides/reporting/data/v1"

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.GOOGLEANALYTICS

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.google_analytics.canonical_descriptions import (
            CANONICAL_DESCRIPTIONS,  # noqa: PLC0415
        )

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            # `_run_report` raises this verbatim for any runReport response that isn't quota
            # exhaustion or a 5xx — GA4 rejected the request itself (e.g. an invalid custom
            # report dimension/metric name, or an incompatible dimension/metric combination),
            # so retrying replays the identical request and fails identically every time.
            "400 Client Error: Bad Request for url: https://analyticsdata.googleapis.com": (
                "Google Analytics rejected this report request as invalid. This is usually caused by "
                "a custom report dimension or metric name — GA4 API names are camelCase (e.g. "
                "'bounceRate', not 'bounce_rate'). Check your custom report configuration against the "
                "GA4 Data API schema, then try again."
            ),
            "401 Client Error": "Your Google Analytics connection is invalid or expired. Please reconnect your account.",
            "403 Client Error": "PostHog is not authorized to read this Google Analytics property. Please make sure the connected Google account has access to the property.",
            "ACCESS_TOKEN_SCOPE_INSUFFICIENT": "Insufficient permissions. Please reconnect your Google Analytics account with the required scopes.",
            # Raised as a bare `RefreshError` from `AuthorizedSession` when the stored refresh token
            # has been revoked or expired. `validate_credentials` already maps this to a reconnect
            # prompt, but only runs before a sync starts. Mid-sync it reaches `_run_report` via
            # `session.post()` before any HTTP status is available to match on, so match Google's
            # stable OAuth error code instead.
            "invalid_grant": "Your Google Analytics connection has expired or been revoked. Please reconnect your account.",
            # google.auth.exceptions.RefreshError raised when the user's Google Workspace admin has
            # restricted third-party API access for this app (org policy / app not approved).
            # Retrying cannot recover because an admin must grant access before the user reconnects.
            # Same error code and non-retryable classification as the `google_ads` source.
            "access_not_configured": "Your Google Workspace administrator has restricted API access for this app. Ask your admin to approve it, then reconnect your Google Analytics account.",
            # A custom report was removed or renamed in the source settings while its table was still
            # enabled. Schema discovery disables that table only on its next run, so until then every
            # sync of it fails identically.
            "Unknown Google Analytics schema": (
                "This table's custom report was removed or renamed in the source settings. Add the report "
                "back to keep syncing this table, or turn off syncing for it."
            ),
        }

    def get_retryable_errors(self) -> set[str]:
        # `_run_report` already retries Data API quota exhaustion in-line with backoff; if it's
        # still exhausted once those retries run out, the property's token quota refills over
        # time and the resumable source picks up from the last saved chunk, so let Temporal
        # retry the activity without paging it as a bug.
        #
        # "Connection aborted"/"Connection reset by peer"/"Read timed out" are transport-level blips
        # from `requests` raised by `session.post()` in `_run_report`, which now backs off on them
        # inline, so they reach here only once that budget is spent. The resumable source picks up
        # from the last saved chunk on the next Temporal retry, same as ClickHouse's source
        # classifies this text.
        #
        # "Connection broken" is the urllib3 `ProtocolError` prefix for a body cut off mid-stream.
        # It carries the underlying reason (an incomplete read, an invalid chunk length, or a reset),
        # so only the reset variant matches the text above — match the prefix to cover them all.
        # urllib3 2 reports a body cut off at a chunk boundary as "Response ended prematurely".
        #
        # "Max retries exceeded with url" is the urllib3 wrapper around a connect that never
        # succeeded (a DNS failure, a refused connection, or a connect timeout). `Retry.increment`
        # tests for a connection error before it tests the method allowlist, so the shared adapter
        # retries this POST too and wraps the exhausted failure in that text, which carries none of
        # the messages above. Google Sheets, Langfuse, Notion and SigNoz match the same prefix.
        return {
            "(retryable)",
            "Connection aborted",
            "Connection broken",
            "Connection reset by peer",
            "Max retries exceeded with url",
            "Read timed out",
            "Response ended prematurely",
            # `_run_report` already retries a 409 inline as Google's ABORTED concurrency conflict
            # (see `_is_retryable_server_error`); if it's still 409 once that budget is spent, the
            # conflict is still clearing on Google's end, so let Temporal retry the activity too.
            "409 Client Error",
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        # Both raise sites name the property id, the HTTP status and a `(retryable)` tag, which is
        # what the job stored once Temporal's retries ran out too.
        return {
            QUOTA_EXHAUSTED_ERROR_PREFIX: _QUOTA_EXHAUSTED_MESSAGE,
            SERVER_ERROR_PREFIX: _SERVER_ERROR_MESSAGE,
        }

    def get_schemas(
        self,
        config: GoogleAnalyticsSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        schemas = [
            SourceSchema(
                name=name,
                supports_incremental=True,
                supports_append=True,
                incremental_fields=[GOOGLE_ANALYTICS_INCREMENTAL_FIELD],
                description=schema["description"],
                should_sync_default=schema["should_sync_default"],
            )
            for name, schema in build_report_schemas(config.custom_reports).items()
        ]

        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]

        return schemas

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[GoogleAnalyticsResumeConfig]:
        return ResumableSourceManager[GoogleAnalyticsResumeConfig](inputs, GoogleAnalyticsResumeConfig)

    def source_for_pipeline(
        self,
        config: GoogleAnalyticsSourceConfig,
        resumable_source_manager: ResumableSourceManager[GoogleAnalyticsResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return google_analytics_source(
            config=config,
            resource_name=inputs.schema_name,
            team_id=inputs.team_id,
            resumable_source_manager=resumable_source_manager,
            should_use_incremental_field=inputs.should_use_incremental_field,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )

    def validate_credentials(
        self,
        config: GoogleAnalyticsSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        try:
            build_report_schemas(config.custom_reports)
        except CustomReportError as e:
            return False, str(e)

        property_id = normalize_property_id(config.property_id)
        if not property_id.isdigit():
            # Name the IDs users most often paste by mistake — they are non-numeric and
            # look plausible, so the generic "use a numeric ID" hint leaves them hunting.
            upper_id = property_id.upper()
            if upper_id.startswith("G-"):
                return (
                    False,
                    f"'{config.property_id}' looks like a Measurement ID (from your GA4 data stream / "
                    "website tag), not a property ID. Use the numeric property ID from Google Analytics "
                    "Admin → Property settings → Property details (e.g. '123456789').",
                )
            if upper_id.startswith("GTM-"):
                return (
                    False,
                    "This is a Google Tag Manager container ID, not a GA4 property ID. Copy the numeric ID "
                    "from Admin → Property settings → Property details in Google Analytics.",
                )
            if upper_id.startswith("UA-"):
                return (
                    False,
                    f"'{config.property_id}' is a Universal Analytics property ID. This connector supports "
                    "Google Analytics 4 only — use the numeric GA4 property ID from Admin → Property "
                    "settings → Property details (e.g. '123456789').",
                )
            return (
                False,
                f"'{config.property_id}' is not a valid GA4 property ID. Use the numeric ID from "
                "Google Analytics admin settings (e.g. '123456789' or 'properties/123456789').",
            )

        try:
            session = google_analytics_session(config.google_analytics_integration_id, team_id)
        except IntegrationNotFound:
            # The stored OAuth integration row has been deleted/disconnected before validation runs.
            # Caught explicitly so an unrelated model's DoesNotExist still surfaces as a real bug below.
            return (
                False,
                "The Google Analytics connection for this source no longer exists. Please reconnect your Google account.",
            )
        except Exception as e:
            capture_exception(e)
            return False, _LOAD_CONNECTION_ERROR

        try:
            get_property_metadata(session, property_id)
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 401:
                return False, _CREDENTIALS_REJECTED_ERROR
            if status == 403:
                if "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in e.response.text:
                    return False, _MISSING_SCOPE_ERROR
                return False, _PROPERTY_ACCESS_ERROR
            if status == 404:
                return (
                    False,
                    f"GA4 property '{property_id}' was not found. Verify the numeric property ID in "
                    "Google Analytics admin settings.",
                )
            if status == 429 or (status is not None and 500 <= status < 600):
                # Google is rate-limiting this metadata probe or briefly unavailable — both clear on
                # their own and the status means nothing actionable for us, so log it rather than
                # paging error tracking (same call as app_store_connect's credential probe).
                logger.warning("ga4_property_metadata_probe_transient_status", status=status)
                return False, _PROPERTY_METADATA_ERROR
            capture_exception(e)
            return False, _PROPERTY_METADATA_ERROR
        except RefreshError:
            # Raised while AuthorizedSession refreshes the OAuth access token (e.g. invalid_scope or
            # invalid_grant): the stored token is missing the required permissions, or has expired or
            # been revoked. Retrying can't recover it — the raw RefreshError repr is meaningless to
            # users, so guide them to reconnect.
            return (
                False,
                "PostHog could not authenticate with Google Analytics. Your connection may have "
                "expired or is missing the required permissions. Please reconnect your Google "
                "account and grant access to Google Analytics.",
            )
        except Exception as e:
            capture_exception(e)
            return False, _PROPERTY_METADATA_ERROR

        return True, None

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.GOOGLEANALYTICS,
            category=DataWarehouseSourceCategory.ANALYTICS,
            keywords=["ga4", "ga"],
            label="Google Analytics",
            caption=(
                "Connect a Google Analytics 4 property to sync daily report data (users, sessions, page views, "
                "devices, locations, traffic sources, and events). Requires a Google account with read access "
                "to the GA4 property."
            ),
            releaseStatus=ReleaseStatus.GA,
            iconPath="/static/services/google_analytics.png",
            docsUrl="https://posthog.com/docs/cdp/sources/google-analytics",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldOauthConfig(
                        name="google_analytics_integration_id",
                        label="Google Analytics account",
                        required=True,
                        kind="google-analytics",
                        requiredScopes="https://www.googleapis.com/auth/analytics.readonly",
                    ),
                    SourceFieldInputConfig(
                        name="property_id",
                        account_selector=True,
                        label="Property ID",
                        type=SourceFieldInputConfigType.TEXT,
                        required=True,
                        placeholder="123456789",
                        caption=(
                            "The numeric GA4 property ID, found in Google Analytics under "
                            "Admin → Property settings → Property details. This is not the "
                            "'G-XXXXXXX' Measurement ID from your website tag."
                        ),
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="custom_reports",
                        sync_setting=True,
                        label="Custom reports (optional)",
                        type=SourceFieldInputConfigType.TEXTAREA,
                        required=False,
                        placeholder=(
                            '[{"name": "paid_campaigns", '
                            '"dimensions": ["sessionCampaignName", "sessionSource"], '
                            '"metrics": ["sessions", "totalUsers", "purchaseRevenue"]}]'
                        ),
                        caption=(
                            "Define your own report tables as a JSON array, on top of the built-in ones. "
                            "Each report needs a name, GA4 dimensions, and GA4 metrics. PostHog always adds "
                            "the date dimension and syncs each report daily. GA4 allows up to 9 dimensions "
                            "(including date) and 10 metrics per report."
                        ),
                        secret=False,
                    ),
                    SourceFieldInputConfig(
                        name="history_days",
                        sync_setting=True,
                        label="Days of history to sync initially (optional)",
                        type=SourceFieldInputConfigType.NUMBER,
                        required=False,
                        placeholder="730",
                        caption=(
                            "How far back the first sync of each report goes. The default is 730 days. "
                            "If a large property runs out of Google Analytics API quota, set a lower "
                            "value, for example 90 or 365."
                        ),
                        secret=False,
                    ),
                ],
            ),
        )
