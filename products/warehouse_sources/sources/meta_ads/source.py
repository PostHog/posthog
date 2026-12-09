from datetime import date
from typing import cast

from products.warehouse_sources.sources.meta_ads._config import MetaAdsSourceConfig
from products.warehouse_sources.sources.meta_ads.meta_ads import (
    ENTITY_PAGE_REFUSED_ERROR_MESSAGE,
    INCONSISTENT_INSIGHTS_ERROR_MESSAGE,
    META_ADS_API_VERSION_V25,
    META_ADS_API_VERSION_V26,
    META_AUTH_ERROR_MESSAGE,
    META_CHECKPOINT_ERROR_MESSAGE,
    META_INVALID_CURSOR_ERROR_MESSAGE,
    META_RATE_LIMIT_ERROR_MESSAGE,
    META_TOKEN_REFRESH_ERROR_MESSAGE,
    META_UNSUPPORTED_METHOD_MESSAGE,
    SHRINK_EXHAUSTED_ERROR_MESSAGE,
    MetaAdsAuthError,
    MetaAdsRateLimitError,
    MetaAdsResumeConfig,
    MetaAdsTokenRefreshError,
    get_integration_by_id,
    list_ad_accounts,
    meta_ads_source,
)
from products.warehouse_sources.sources.meta_ads.schemas import ENDPOINTS, INCREMENTAL_FIELDS, SHOULD_SYNC_DEFAULT
from products.warehouse_sources.sources.sdk import (
    MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP,
    CanonicalDescriptions,
    DataWarehouseSourceCategory,
    ExternalDataSourceType,
    FieldType,
    IntegrationAccount,
    IntegrationAccountListingError,
    IntegrationNotFound,
    OAuthMixin,
    ReleaseStatus,
    ResumableSource,
    ResumableSourceManager,
    SourceConfig,
    SourceFieldInputConfig,
    SourceFieldInputConfigType,
    SourceFieldOauthAccountSelectConfig,
    SourceFieldOauthConfig,
    SourceFieldSelectConfig,
    SourceFieldSelectConfigOption,
    SourceInputs,
    SourceRegistry,
    SourceResponse,
    SourceSchema,
    SuggestedTable,
    VersionDeprecation,
    build_endpoint_schemas,
    detect,
)

# Meta's numeric `account_status`, as the Ads Manager labels it. 201/202 (ANY_ACTIVE, ANY_CLOSED)
# are query filters rather than states an account is ever returned in, so they're absent here.
ACCOUNT_STATUS_LABELS = {
    1: "Active",
    2: "Disabled",
    3: "Unsettled",
    7: "Pending risk review",
    8: "Pending settlement",
    9: "In grace period",
    100: "Pending closure",
    101: "Closed",
}


def _status_badges(account: dict) -> tuple[str, ...]:
    status = account.get("account_status")
    label = ACCOUNT_STATUS_LABELS.get(status) if status is not None else None
    return (label,) if label else ()


@SourceRegistry.register
class MetaAdsSource(ResumableSource[MetaAdsSourceConfig, MetaAdsResumeConfig], OAuthMixin):
    codebase_detection = detect(
        env=("^META_ADS_", "^FACEBOOK_ADS_", "^FACEBOOK_PIXEL_ID$", "^NEXT_PUBLIC_FACEBOOK_PIXEL_ID$"),
        npm=(
            "facebook-nodejs-business-sdk",
            "capi-param-builder-nodejs",
            "meta-capi-param-builder-clientjs",
            "react-facebook-pixel",
            "@types/facebook-pixel",
            "gatsby-plugin-facebook-pixel",
            "nuxt-facebook-pixel-module",
        ),
        pypi=("facebook-business", "capi-param-builder-python", "facebookads"),
        cocoapods=("FBAEMKit", "FBSDKMarketingKit"),
        composer=(
            "facebook/php-business-sdk",
            "facebook/capi-param-builder-php",
            "facebook/php-ads-sdk",
            "facebook/facebook-for-magento2",
        ),
        maven=(
            "com.facebook.business.sdk:facebook-java-business-sdk",
            "com.facebook.capi.sdk:capi-param-builder",
            "com.facebook.android:facebook-marketing",
        ),
        pub=("facebook_app_events",),
        rubygems=("facebookbusiness", "capi_param_builder_ruby"),
    )

    lists_tables_without_credentials = True  # static endpoint catalog — safe for public docs

    supported_versions = (META_ADS_API_VERSION_V25, META_ADS_API_VERSION_V26)
    default_version = META_ADS_API_VERSION_V26
    api_docs_url = "https://developers.facebook.com/docs/graph-api/changelog"
    deprecated_versions = (VersionDeprecation(version=META_ADS_API_VERSION_V25, sunset_at=date(2028, 7, 29)),)

    @property
    def source_type(self) -> ExternalDataSourceType:
        return ExternalDataSourceType.METAADS

    def get_canonical_descriptions(self) -> CanonicalDescriptions:
        from products.warehouse_sources.sources.meta_ads.canonical_descriptions import CANONICAL_DESCRIPTIONS

        return CANONICAL_DESCRIPTIONS

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {
            META_TOKEN_REFRESH_ERROR_MESSAGE: None,
            # The data warehouse source still references a `meta_ads_integration_id` whose
            # Integration row no longer exists for the team (the integration was deleted or
            # de-authorized). `get_integration` then raises Django's `Integration.DoesNotExist`
            # ("Integration matching query does not exist."); retrying can never make the row
            # reappear — the only fix is the user reconnecting the integration.
            "Integration matching query does not exist.": (
                "The Meta Ads integration for this source no longer exists. Please reconnect the Meta Ads integration."
            ),
            # `_fetch_integration_row` raises `IntegrationNotFound("Integration not found: <id>")` for the same case.
            "Integration not found": (
                "The Meta Ads integration for this source no longer exists. Please reconnect the Meta Ads integration."
            ),
            META_CHECKPOINT_ERROR_MESSAGE: META_CHECKPOINT_ERROR_MESSAGE,
            # Graph API code 200: "Ad account owner has NOT granted ads_management or ads_read
            # permission." The connected Meta user can't read this ad account's data. Retrying
            # can't grant the permission — the account owner has to. Without a message here the
            # raw Graph API JSON blob surfaces to the user, so give actionable guidance instead.
            "Ad account owner has NOT": (
                "The Meta account you connected doesn't have ads_read access to this ad account. Ask "
                "the ad account owner to grant it, then reconnect your Meta Ads account."
            ),
            # Graph API code 100: "This endpoint cannot be loaded due to missing permissions." A
            # specific endpoint can't be read with the permissions the user granted. Same as above:
            # not fixable by retrying, and the raw JSON would otherwise reach the user.
            "cannot be loaded due to missing permissions": (
                "Meta blocked this request because the connected account is missing a permission "
                "required to read your ads data. Please reconnect the Meta Ads integration and grant "
                "all requested permissions."
            ),
            # Graph API code 100: "Missing perms" — the shorter, generic sibling of the message
            # above for the same missing-permission condition on a specific field or endpoint.
            "Missing perms": (
                "Meta blocked this request because the connected account is missing a permission "
                "required to read your ads data. Please reconnect the Meta Ads integration and grant "
                "all requested permissions."
            ),
            # Graph API code 100 (GraphMethodException): Meta refuses to route a GET at all for the
            # node and edge our request named. The error body carries no further detail, so retrying
            # reaches the same node+edge again and fails the same way every time — only a change on
            # the account's own side (e.g. the table isn't available for this ad account) can fix it.
            META_UNSUPPORTED_METHOD_MESSAGE: (
                "Meta rejected this request as unsupported for your Meta Ads account. This can happen "
                "when a table isn't available for your ad account. Contact PostHog support if this "
                "keeps happening."
            ),
            # Graph API code 200: "Requires business_management permission to manage the object."
            # Distinct from the generic re-authorize message above — re-authorizing can never grant
            # this scope, since the Meta OAuth consent only requests `ads_read` (see
            # `AD_ACCOUNT_FIELDS` in meta_ads.py). Only the account owner granting
            # `business_management`, or PostHog dropping the field that needs it, fixes this.
            "Requires business_management permission": (
                "Meta needs the business_management permission for part of this table, which PostHog "
                "doesn't request, so reconnecting won't fix it. Contact PostHog support about this table."
            ),
            # Graph API code 100: the source's "Attribution windows for insights" setting (a
            # free-text field, see `SourceFieldInputConfig` above) contains a value Meta's
            # Insights API doesn't recognise. Retrying resends the same invalid parameter, so
            # only editing the source config fixes it. Matches the message regardless of which
            # array index Meta reports as invalid.
            "action_attribution_windows[": (
                'Meta rejected the "Attribution windows for insights" setting on this source — one '
                "of the configured values isn't a window Meta supports (e.g. 1d_click, 7d_click, "
                "28d_click, 1d_view, 7d_view, 28d_view). Fix it in your Meta Ads source settings, "
                "then run the sync again."
            ),
            # Meta returns this 500 when the requested query is too large for their backend to
            # service. Both pagination paths adapt to it (stats chunks shrink 30 → 7 → 1 day, and
            # both paths shrink the per-page limit 500 → 100 → 50); if it still escapes after those
            # fallbacks are exhausted, retrying the whole job won't help.
            "Please reduce the amount of data you're asking for": None,
            # Raised by `meta_ads._raise_shrink_exhausted_error` once both ladders
            # have bottomed out. The next attempt would re-issue the identical
            # single-day, smallest-page request that just failed, so the only thing
            # left is for the user to narrow the sync window.
            SHRINK_EXHAUSTED_ERROR_MESSAGE: (
                "Meta couldn't return this data even at the smallest request size. Lower the sync "
                "history for insights in your Meta Ads source settings, then run the sync again."
            ),
            # Raised by `_iter_time_range_pagination` once a single day's insights still
            # contradict themselves (zero impressions with a nonzero cpm/ctr) — the narrowest
            # window that pagination falls back to. Retrying immediately re-issues the same
            # request against the same (still bad) stored data on Meta's side, so only a later
            # sync, after Meta's backend reconciles the day, can succeed.
            INCONSISTENT_INSIGHTS_ERROR_MESSAGE: INCONSISTENT_INSIGHTS_ERROR_MESSAGE,
            # Graph API code 2642, or code 100 with subcode 1885719: the pagination cursor was
            # rejected as invalid. The resumable source manager would resume this exact job with
            # the same saved cursor and fail the same way every time, so retrying is pointless —
            # only a fresh sync run (a new job, with a fresh cursor) can recover.
            # `meta_ads._raise_meta_api_error` raises this message for either code.
            META_INVALID_CURSOR_ERROR_MESSAGE: META_INVALID_CURSOR_ERROR_MESSAGE,
            # The schema's sync type wants an incremental cursor (incremental/append) but no
            # incremental field is stored in its config, so `meta_ads_source.get_rows` raises this
            # before any request. The stored config stays fixed until the customer edits it, so
            # every retry hits the same error.
            "incremental_field and incremental_field_type can't be None": (
                "This table is set to sync incrementally but has no incremental field selected. "
                "Choose date_start as the incremental field in the table's sync settings, or switch "
                "it to full refresh, then run the sync again."
            ),
            # Permanent auth/permission failures from the Graph API (e.g. revoked or expired
            # access tokens, invalidated sessions, permission denials).
            # `meta_ads._raise_meta_api_error` prefixes these with this exact message. Last, because
            # the first matching entry supplies the message, and the code 200 entries above match
            # the same prefixed errors with more specific guidance.
            META_AUTH_ERROR_MESSAGE: META_AUTH_ERROR_MESSAGE,
        }

    def get_retryable_errors(self) -> set[str]:
        return {
            # Meta error codes 1 ("API Unknown") and 2 ("API Service") are momentary backend blips
            # Meta's own docs recommend simply retrying. `meta_ads._raise_meta_api_error` tags them
            # with this marker once `_get_with_transient_retry`'s in-process retries are exhausted, so
            # the eventual Temporal-level retry doesn't page us as a bug.
            "Meta API request failed (retryable)",
            # Meta throttling (rate limiting) — the request itself is fine, Meta just rejected it
            # for volume. Only waiting helps, and the sync already retries via Temporal, so this
            # shouldn't page us as a bug either.
            META_RATE_LIMIT_ERROR_MESSAGE,
            ENTITY_PAGE_REFUSED_ERROR_MESSAGE,
        }

    def get_retry_exhausted_errors(self) -> dict[str, str]:
        # Both markers above are raised with Meta's raw response appended for debugging
        # (`_raise_meta_api_error`), so a failure that also outlives Temporal's retries stores that
        # JSON blob, HTTP status and trace id included, as the error the customer reads.
        return {
            "Meta API request failed (retryable)": (
                "Meta kept returning temporary errors, so this sync run did not finish. This usually "
                "clears on its own and the next sync runs on schedule."
            ),
            META_RATE_LIMIT_ERROR_MESSAGE: (
                "Meta is rate limiting requests for this connection, so this sync run did not finish. "
                "The next sync runs on schedule."
            ),
            ENTITY_PAGE_REFUSED_ERROR_MESSAGE: (
                "Meta was too busy to return this table's data, so this sync run did not finish. "
                "This usually clears on its own and the next sync runs on schedule."
            ),
            # Graph API code 100, subcode 2446211: Meta refuses to serve an Advantage+ creative
            # ("degrees of freedom") ad whose asset feed disagrees with its object story spec. The
            # raw 400 body lands in the stored error otherwise. Keyed on the subcode because Meta
            # localizes the title and message to the connected user's language.
            '"error_subcode":2446211': (
                "Meta refused to return an Advantage+ creative ad whose asset variations don't match "
                "its main creative. Fix that ad in Ads Manager; the next sync runs on schedule."
            ),
            '"error_subcode":1443048': (
                "Meta refused to return an ad creative whose story is incomplete, such as one with no "
                "Page. Fix or delete that creative in Ads Manager; the next sync runs on schedule."
            ),
            # Graph API code 100, subcode 1885649: Meta refuses to return budget fields for an ad set
            # under Campaign Budget Optimization, whose budget lives on the campaign instead. Keyed on
            # the subcode for the same reason as above — Meta localizes the message.
            '"error_subcode":1885649': (
                "Meta refused to return the budget for an ad set that uses Campaign Budget "
                "Optimization; its budget lives on the campaign instead. The next sync runs on schedule."
            ),
        }

    def get_schemas(
        self,
        config: MetaAdsSourceConfig,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return build_endpoint_schemas(ENDPOINTS, INCREMENTAL_FIELDS, names, should_sync_default=SHOULD_SYNC_DEFAULT)

    def get_resumable_source_manager(self, inputs: SourceInputs) -> ResumableSourceManager[MetaAdsResumeConfig]:
        return ResumableSourceManager[MetaAdsResumeConfig](inputs, MetaAdsResumeConfig)

    def source_for_pipeline(
        self,
        config: MetaAdsSourceConfig,
        resumable_source_manager: ResumableSourceManager[MetaAdsResumeConfig],
        inputs: SourceInputs,
    ) -> SourceResponse:
        return meta_ads_source(
            resource_name=inputs.schema_name,
            config=config,
            team_id=inputs.team_id,
            resumable_source_manager=resumable_source_manager,
            api_version=self.resolve_api_version(inputs.api_version),
            should_use_incremental_field=inputs.should_use_incremental_field,
            incremental_field=inputs.incremental_field if inputs.should_use_incremental_field else None,
            incremental_field_type=inputs.incremental_field_type if inputs.should_use_incremental_field else None,
            db_incremental_field_last_value=inputs.db_incremental_field_last_value
            if inputs.should_use_incremental_field
            else None,
        )

    @property
    def get_source_config(self) -> SourceConfig:
        return SourceConfig(
            name=ExternalDataSourceType.METAADS,
            category=DataWarehouseSourceCategory.ADVERTISING,
            featured=True,
            keywords=[
                "facebook ads",
                "instagram ads",
                "facebook",
                "instagram",
                "fb",
                "meta business",
                "meta business suite",
                "business manager",
                "facebook business",
            ],
            label="Meta Ads",
            caption="Ensure you have granted PostHog access to your Meta Ads account, learn how to do this in the [documentation](https://posthog.com/docs/cdp/sources/meta-ads).",
            iconPath="/static/services/meta-ads.png",
            fields=cast(
                list[FieldType],
                [
                    SourceFieldOauthConfig(
                        name="meta_ads_integration_id",
                        label="Meta Ads account",
                        required=True,
                        kind="meta-ads",
                    ),
                    SourceFieldOauthAccountSelectConfig(
                        name="account_id",
                        label="Account ID",
                        integrationField="meta_ads_integration_id",
                        integrationKind="meta-ads",
                        required=True,
                    ),
                    SourceFieldInputConfig(
                        name="sync_lookback_days",
                        sync_setting=True,
                        label="Sync history for insights (days) - applies to every stats table",
                        type=SourceFieldInputConfigType.NUMBER,
                        required=False,
                        placeholder="90",
                        secret=False,
                        caption=(
                            "A stats table that already imported keeps its current start date. A higher "
                            "value pulls in older data only after you resync that table."
                        ),
                    ),
                    # Attribution settings for insights (spend/conversion) tables. Left unset, Meta
                    # applies its own default, so existing connections are unaffected. Set them to
                    # reconcile PostHog's numbers with Ads Manager, which reports on a specific window.
                    SourceFieldInputConfig(
                        name="action_attribution_windows",
                        sync_setting=True,
                        label="Attribution windows for insights (comma-separated, e.g. 7d_click,1d_view)",
                        type=SourceFieldInputConfigType.TEXT,
                        required=False,
                        placeholder="7d_click,1d_view",
                        secret=False,
                    ),
                    SourceFieldSelectConfig(
                        name="use_unified_attribution_setting",
                        sync_setting=True,
                        label="Use Meta's unified attribution setting",
                        required=False,
                        defaultValue="",
                        options=[
                            SourceFieldSelectConfigOption(label="Use Meta's default", value=""),
                            SourceFieldSelectConfigOption(label="Yes", value="true"),
                            SourceFieldSelectConfigOption(label="No", value="false"),
                        ],
                    ),
                ],
            ),
            releaseStatus=ReleaseStatus.GA,
            suggestedTables=[
                SuggestedTable(
                    table="campaigns",
                    tooltip=MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP,
                ),
                SuggestedTable(
                    table="campaign_stats",
                    tooltip=MARKETING_ANALYTICS_SUGGESTED_TABLE_TOOLTIP,
                ),
            ],
        )

    def get_oauth_accounts(
        self, integration_id: int, team_id: int, search: str | None = None
    ) -> list[IntegrationAccount]:
        # A Meta user's ad accounts are few, so `search` is ignored here and the endpoint filters the list.
        try:
            integration = get_integration_by_id(integration_id, team_id)
        except IntegrationNotFound as e:
            raise IntegrationAccountListingError(
                "The linked Meta Ads integration could not be found. Please reconnect your Meta Ads integration."
            ) from e
        except MetaAdsTokenRefreshError as e:
            raise IntegrationAccountListingError(str(e)) from e

        try:
            accounts = list_ad_accounts(integration)
        except MetaAdsAuthError as e:
            raise IntegrationAccountListingError(META_AUTH_ERROR_MESSAGE) from e
        except MetaAdsRateLimitError as e:
            # Throttling is not a bug: surface it as an actionable 400 the user can retry, rather
            # than a 500 that pages us.
            raise IntegrationAccountListingError(str(e)) from e

        return [
            IntegrationAccount(
                # Bare id, as the Ads Manager shows it; the pipeline's `_clean_account_id` adds the
                # `act_` prefix the Graph API wants.
                value=account["account_id"],
                display_name=account.get("name") or "Unnamed account",
                badges=_status_badges(account),
            )
            for account in accounts
        ]
