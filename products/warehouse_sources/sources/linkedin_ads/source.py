from datetime import date
from typing import Optional, cast

from products.warehouse_sources.sources.linkedin_ads._config import LinkedinAdsSourceConfig
from products.warehouse_sources.sources.sdk import (
    MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP,
    UNVERSIONED_API_VERSION,
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    IntegrationAccount,
    IntegrationAccountListingError,
    IntegrationManager,
    IntegrationNotFound,
    OAuthMixin,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldOauthAccountSelectConfig,
    SourceFieldOauthConfig,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    SuggestedTable,
    VersionDeprecation,
    capture_exception,
    detect,
)

from .client import API_VERSION, LinkedinAdsApiError, LinkedinAdsDailyRateLimitError
from .linkedin_ads import (
    LinkedinAdsMissingTokenError,
    LinkedInAdsResumeConfig,
    LinkedinAdsTokenRefreshError,
    get_incremental_fields as get_linkedin_ads_incremental_fields,
    get_schemas as get_linkedin_ads_schemas,
    linkedin_ads_client_for_integration,
    linkedin_ads_source,
)

_MISSING_INTEGRATION_ERROR = (
    "The LinkedIn Ads connection for this source no longer exists. Reconnect your LinkedIn Ads account, then try again."
)
# The catch-all this backs also covers a transient database failure, which a reconnect never fixes,
# so lead with the retry and keep reconnecting as the fallback.
_CONNECTION_CHECK_ERROR = (
    "PostHog couldn't check your LinkedIn Ads connection. Try again in a few minutes, "
    "and reconnect your LinkedIn Ads account if it keeps failing."
)
# LinkedIn lists every ad account the signed-in member has a role on, so an empty list means the
# member has no role. Reconnecting as the same member returns the same empty list.
_NO_AD_ACCOUNTS_ERROR = (
    "The LinkedIn member you connected with has no role on any ad account. Ask an account admin "
    "to add you in Campaign Manager, or reconnect with a member who has access."
)

# LinkedIn's Marketing API uses monthly date-based versioning (YYYYMM) sent as a request header.
LINKEDIN_ADS_VERSION_202606 = "202606"
LINKEDIN_ADS_VERSION_202607 = "202607"
LINKEDIN_ADS_VERSION_202608 = "202608"
LINKEDIN_ADS_VERSION_202609 = "202609"
LINKEDIN_ADS_VERSION_202610 = "202610"

# Opaque source version label -> LinkedIn API version header. The legacy `v1` pin keeps sending the
# header it always has (`API_VERSION`), so existing syncs are byte-for-byte unchanged.
_API_HEADER_BY_VERSION = {
    UNVERSIONED_API_VERSION: API_VERSION,
    LINKEDIN_ADS_VERSION_202606: LINKEDIN_ADS_VERSION_202606,
    LINKEDIN_ADS_VERSION_202607: LINKEDIN_ADS_VERSION_202607,
    LINKEDIN_ADS_VERSION_202608: LINKEDIN_ADS_VERSION_202608,
    LINKEDIN_ADS_VERSION_202609: LINKEDIN_ADS_VERSION_202609,
    LINKEDIN_ADS_VERSION_202610: LINKEDIN_ADS_VERSION_202610,
}


@SourceRegistry.register
class LinkedInAdsSource(ResumableSource[LinkedinAdsSourceConfig, LinkedInAdsResumeConfig], OAuthMixin):
    codebase_detection = detect(
        env=("^LINKEDIN_ADS_", "^NEXT_PUBLIC_LINKEDIN_PARTNER_ID$"),
        script_hosts=("snap.licdn.com", "px.ads.linkedin.com", "dc.ads.linkedin.com"),
        npm=("nextjs-linkedin-insight-tag", "react-linkedin-insight", "gatsby-plugin-linkedin-insight"),
        pypi=("tap-linkedin-ads", "airbyte-source-linkedin-ads"),
    )

    api_docs_url = "https://learn.microsoft.com/en-us/linkedin/marketing/versioning"

    supported_versions = (
        UNVERSIONED_API_VERSION,
        LINKEDIN_ADS_VERSION_202606,
        LINKEDIN_ADS_VERSION_202607,
        LINKEDIN_ADS_VERSION_202608,
        LINKEDIN_ADS_VERSION_202609,
        LINKEDIN_ADS_VERSION_202610,
    )
    default_version = LINKEDIN_ADS_VERSION_202610
    # LinkedIn supports each version for a minimum of one year, then starts rejecting it with a 426
    # `NONEXISTENT_VERSION` (see `get_non_retryable_errors`). The legacy `v1` pin sends the header it
    # always has (202508, August 2025 — `_API_HEADER_BY_VERSION`), which reached that one-year mark;
    # 202606 sunsets 2027-06-15. Repin migration lives alongside this bump.
    deprecated_versions = (
        VersionDeprecation(version=UNVERSIONED_API_VERSION, sunset_at=date(2026, 8, 1)),
        VersionDeprecation(version=LINKEDIN_ADS_VERSION_202606, sunset_at=date(2027, 6, 15)),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.LINKEDINADS

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.linkedin_ads.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            "REVOKED_ACCESS_TOKEN": None,
            "The token used in the request has expired": "Failed to refresh token for LinkedIn Ads integration. Please re-authorize the integration.",
            # Raised by `linkedin_ads_client` when an expired access token can't be refreshed (revoked
            # or expired refresh token). The only fix is the user re-authorizing, so stop retrying. The
            # message is already user-facing, so map it to itself (None).
            "Failed to refresh token for LinkedIn Ads integration. Please re-authorize the integration.": None,
            # LinkedIn rejects a non-numeric Account ID with a 400 whose message names the offending
            # key value (volatile) followed by this stable type-coercion phrase. The account id is a
            # fixed config value, so retrying can't help — fail fast and tell the user to fix it.
            "must be of type 'java.lang.Long'": "LinkedIn rejected the configured Account ID. It must be the numeric LinkedIn ad account ID (digits only). Please correct the Account ID in your source settings and re-sync.",
            # LinkedIn returns a 404 with this stable error code when the requested ad account /
            # resource can't be resolved — typically a deleted account, a wrong Account ID, or lost
            # access. Retrying can't recover it, so stop syncing instead of looping the 404.
            "RESOURCE_NOT_FOUND": "LinkedIn could not find the requested ad account. It may have been deleted, the configured Account ID may be wrong, or PostHog may have lost access. Check the Account ID and re-authorize the LinkedIn Ads integration.",
            # LinkedIn returns a plain 404 with this generic error code (no "RESOURCE_" prefix) for
            # the same underlying condition — a deleted account, a wrong Account ID, or lost access
            # to it. Match the quoted JSON key/value so this never also matches "RESOURCE_NOT_FOUND"
            # above, which carries a more specific message.
            '"code":"NOT_FOUND"': "LinkedIn could not find the requested ad account. It may have been deleted, the configured Account ID may be wrong, or PostHog may have lost access. Check the Account ID and re-authorize the LinkedIn Ads integration.",
            # LinkedIn returns a 401 with this stable error code when the member who authorized the
            # integration has been restricted on LinkedIn's side (suspended / flagged account). The
            # token can't be used until LinkedIn lifts the restriction, so retrying never recovers —
            # stop syncing and tell the user to resolve it with LinkedIn and re-authorize.
            "RESTRICTED_MEMBER": "LinkedIn has restricted the account that authorized this integration, so PostHog can no longer access your ad data. Resolve the restriction with LinkedIn, then re-authorize the LinkedIn Ads integration.",
            # LinkedIn returns a 401 with this stable error code when it rejects the access token
            # itself (invalid, malformed, or simply no longer accepted) — distinct from the more
            # specific REVOKED_ACCESS_TOKEN / RESTRICTED_MEMBER cases above. Retrying can't recover;
            # only re-authorizing gets a usable token.
            '"code":"AUTHENTICATION_FAILED"': "LinkedIn rejected the credentials for this integration. Please re-authorize the LinkedIn Ads integration.",
            # LinkedIn returns a 401 with this stable error code when the access token itself is
            # invalid — our own expiry check (`access_token_expired`) missed it, so this is LinkedIn
            # rejecting a token we believed was still good (revoked mid-session, or malformed).
            # Retrying the same token can't recover; only re-authorizing gets a usable one.
            '"code":"INVALID_ACCESS_TOKEN"': "LinkedIn rejected the access token for this integration. Please re-authorize the LinkedIn Ads integration.",
            # The Account ID is a free-text field. A malformed value (a profile URL, a name, stray
            # whitespace) makes LinkedIn reject the `urn:li:sponsoredAccount:<id>` accounts param with
            # a deterministic 400 ("...is invalid. Reason: Deserializing output ... failed"). Retrying
            # never succeeds, so fail fast and tell the user to fix the configured Account ID. Match on
            # the stable prefix only — the offending value that follows varies per source.
            "Array parameter 'accounts' value 'urn:li:sponsoredAccount:": "The LinkedIn Ads Account ID is invalid. Please check the Account ID in your source configuration — it should be the numeric account ID from your LinkedIn Campaign Manager.",
            # Integration.DoesNotExist raised by `_get_integration` when the stored OAuth integration
            # row has been deleted/disconnected before the sync runs. Retrying cannot recover — the
            # user must re-authorize. Model-specific so we don't swallow unrelated `DoesNotExist`
            # errors from other models, which may be real bugs.
            "Integration matching query does not exist": "Your LinkedIn Ads connection is no longer available — it may have been disconnected. Please re-authorize the LinkedIn Ads integration.",
            # `_get_integration` raises `IntegrationNotFound("Integration not found: <id>")` for the same case.
            "Integration not found": "Your LinkedIn Ads connection is no longer available — it may have been disconnected. Please re-authorize the LinkedIn Ads integration.",
            # LinkedIn rejects a deprecated/sunset version header with this stable code (see
            # `deprecated_versions`). It happens on every call under that pin regardless of resource
            # or account, so retrying can never succeed — only repinning to a supported version does.
            "NONEXISTENT_VERSION": "PostHog is using a LinkedIn Ads API version that LinkedIn has sunset. This is being fixed on our side — no action is needed from you.",
        }

    def get_retryable_errors(self) -> set[str]:
        # `client.py`'s `_call_finder` already retries these in-process via tenacity (5 attempts,
        # exponential backoff honoring Retry-After) before re-raising `LinkedinAdsRetryableError`. A
        # 429/5xx/malformed-body that survives all 5 attempts is a transient LinkedIn/edge blip, not
        # a bug — Temporal's activity retry recovers once the upstream issue clears, so keep it out
        # of error tracking as noise. Match the stable message prefix LinkedIn's own status/body are
        # appended to, not the volatile status code or body.
        return {
            "LinkedIn API error (retryable, ",
            "LinkedIn API returned a malformed (non-JSON) response",
        }

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.LINKEDINADS,
            category=DataWarehouseSourceCategory.ADVERTISING,
            featured=True,
            keywords=["linkedin advertising"],
            label="LinkedIn Ads",
            caption="Connect with a LinkedIn member who has a role on your ad account in Campaign Manager. Learn more in [the documentation](https://posthog.com/docs/cdp/sources/linkedin-ads).",
            releaseStatus=ReleaseStatus.GA,
            iconPath="/static/services/linkedin.png",
            docsUrl="https://posthog.com/docs/cdp/sources/linkedin-ads",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldOauthConfig(
                        name="linkedin_ads_integration_id",
                        label="LinkedIn Ads account",
                        required=True,
                        kind="linkedin-ads",
                    ),
                    SourceFieldOauthAccountSelectConfig(
                        name="account_id",
                        label="Account ID",
                        integrationField="linkedin_ads_integration_id",
                        integrationKind="linkedin-ads",
                        required=True,
                    ),
                ],
            ),
            suggestedTables=[
                SuggestedTable(
                    table="campaign_groups",
                    tooltip=MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP,
                ),
                SuggestedTable(
                    table="campaign_group_stats",
                    tooltip=MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP,
                ),
            ],
        )

    def get_oauth_accounts(
        self, integration_id: int, team_id: int, search: str | None = None
    ) -> list[IntegrationAccount]:
        # A member's ad accounts are few, so `search` is ignored here and the endpoint filters the list.
        # List against the default version's header (not the client's legacy default) so the account
        # picker tracks the version new sources are created on, rather than the oldest declared label.
        try:
            client = linkedin_ads_client_for_integration(
                integration_id, team_id, api_version=_API_HEADER_BY_VERSION[self.default_version]
            )
        except IntegrationNotFound as e:
            raise IntegrationAccountListingError(
                "Your LinkedIn Ads connection is no longer available — it may have been disconnected. "
                "Please re-authorize the LinkedIn Ads integration."
            ) from e
        except LinkedinAdsTokenRefreshError as e:
            raise IntegrationAccountListingError(str(e)) from e
        except LinkedinAdsMissingTokenError as e:
            raise IntegrationAccountListingError(
                "The LinkedIn Ads integration has no access token. Please re-authorize the integration."
            ) from e

        try:
            accounts = client.get_accounts()
        except LinkedinAdsApiError as e:
            if e.api_status_code not in (401, 403):
                # Any other status means we built a bad request, which the user cannot fix.
                raise
            raise IntegrationAccountListingError(
                "LinkedIn rejected the credentials for this integration. Please re-authorize the "
                "LinkedIn Ads integration and make sure the signed-in member can access your ad accounts."
            ) from e
        except LinkedinAdsDailyRateLimitError as e:
            raise IntegrationAccountListingError(
                "LinkedIn's daily API limit for this connection has been reached. "
                "Please try again after it resets at midnight UTC."
            ) from e

        if not accounts:
            raise IntegrationAccountListingError(_NO_AD_ACCOUNTS_ERROR)

        return [
            IntegrationAccount(
                value=str(account["id"]),
                display_name=account.get("name") or "Unnamed account",
                badges=(account["status"],) if account.get("status") else (),
            )
            for account in accounts
        ]

    def validate_credentials(
        self,
        config: LinkedinAdsSourceConfig,
        team_id: int,
        schema_name: Optional[str] = None,
        api_version: str | None = None,
    ) -> tuple[bool, str | None]:
        if not config.account_id or not config.linkedin_ads_integration_id:
            return False, "Account ID and LinkedIn Ads integration are required"

        # LinkedIn only accepts the numeric ad account ID. A free-text value (a profile URL, a
        # name, stray whitespace) is otherwise accepted here and only fails on the first sync, so
        # reject it up front with the same guidance the sync-time error gives.
        if not config.account_id.isdigit():
            return (
                False,
                "The LinkedIn Ads Account ID must be the numeric account ID from your LinkedIn Campaign Manager (digits only).",
            )

        try:
            IntegrationManager.linkedin_ads.oauth.get(team_id, config.linkedin_ads_integration_id)
            return True, None
        except IntegrationNotFound:
            return False, _MISSING_INTEGRATION_ERROR
        except Exception as e:
            capture_exception(e)
            return False, _CONNECTION_CHECK_ERROR

    def get_schemas(
        self,
        config: LinkedinAdsSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        linkedin_ads_schemas = get_linkedin_ads_schemas()
        ads_incremental_fields = get_linkedin_ads_incremental_fields()

        schemas = [
            SourceSchema(
                name=endpoint,
                supports_incremental=ads_incremental_fields.get(endpoint, None) is not None,
                supports_append=ads_incremental_fields.get(endpoint, None) is not None,
                incremental_fields=[
                    {"label": column_name, "type": column_type, "field": column_name, "field_type": column_type}
                    for column_name, column_type in ads_incremental_fields.get(endpoint, [])
                ],
                should_sync_default=schema.should_sync_default,
            )
            for endpoint, schema in linkedin_ads_schemas.items()
        ]

        if names is not None:
            names_set = set(names)
            schemas = [s for s in schemas if s.name in names_set]

        return schemas

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[LinkedInAdsResumeConfig]:
        return ResumableSourceManager[LinkedInAdsResumeConfig](inputs, LinkedInAdsResumeConfig)

    def source_for_pipeline(
        self,
        config: LinkedinAdsSourceConfig,
        resumable_source_manager: ResumableSourceManager[LinkedInAdsResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        # `inputs.api_version` is already resolved upstream; resolving again is idempotent and keeps
        # this correct if ever called with a raw pin. An unmapped label passes through to LinkedIn.
        resolved_version = self.resolve_api_version(inputs.api_version)
        api_version = _API_HEADER_BY_VERSION.get(resolved_version, resolved_version)
        return linkedin_ads_source(
            config=config,
            resource_name=inputs.schema_name,
            team_id=inputs.team_id,
            resumable_source_manager=resumable_source_manager,
            logger=inputs.logger,
            api_version=api_version,
            should_use_incremental_field=inputs.should_use_incremental_field,
            incremental_field=inputs.incremental_field if inputs.should_use_incremental_field else None,
            incremental_field_type=inputs.incremental_field_type if inputs.should_use_incremental_field else None,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )
