from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, SortMode

OPENAI_ADS_BASE_URL = "https://api.ads.openai.com"

# Entity list endpoints (campaigns, ad groups, ads) allow up to 500 per page.
LIST_PAGE_SIZE = 500
# The audit log list allows up to 100 per page.
AUDIT_LOGS_PAGE_SIZE = 100
# Insights allow up to 2000 per page; 500 keeps individual pages modest.
INSIGHTS_PAGE_SIZE = 500

# Insights buckets for recent days get restated as reporting catches up (delivery is real-time,
# reporting is not), so each incremental run re-reads a trailing window and merge dedupes on the
# bucket row id.
INSIGHTS_LOOKBACK_SECONDS = 60 * 60 * 24 * 3
AUDIT_LOGS_LOOKBACK_SECONDS = 60 * 60 * 24

# Delivery metrics exposed by every insights aggregation level, requested as
# `{aggregation_level}.{metric}` and returned as bare wire keys (impressions, clicks, ...).
_INSIGHTS_METRICS = ("impressions", "clicks", "spend", "ctr", "cpc", "cpm")


def _insights_fields(level: str, metadata: tuple[str, ...]) -> list[str]:
    return [
        "metadata.readable_time",
        *(f"{level}.{name}" for name in metadata),
        *(f"{level}.{metric}" for metric in _INSIGHTS_METRICS),
    ]


def _segmented_insights_fields(
    level: str, level_metadata: tuple[str, ...], segment: str, segment_metadata: tuple[str, ...]
) -> list[str]:
    # Segment metrics (`country.clicks`) give the segment's share of each row entity. The
    # aggregation-level metrics would repeat the entity total on every segment row.
    return [
        "metadata.readable_time",
        *(f"{level}.{name}" for name in level_metadata),
        *(f"{segment}.{name}" for name in segment_metadata),
        *(f"{segment}.{metric}" for metric in _INSIGHTS_METRICS),
    ]


def _datetime_incremental_field(name: str) -> IncrementalField:
    return {
        "label": name,
        "type": IncrementalFieldType.DateTime,
        "field": name,
        "field_type": IncrementalFieldType.DateTime,
    }


@dataclass(frozen=True)
class OpenAIAdsEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    # Stable creation-style timestamp used for datetime partitioning — never an
    # `updated_at`-style field.
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Only True where the API has a genuine server-side time filter: the insights endpoints'
    # `time_ranges[]` and the audit log's `start_time`. Entity lists expose created_at/updated_at
    # on rows but no date filter param, so they are full-refresh only.
    supports_incremental: bool = False
    sort_mode: Optional[SortMode] = "asc"
    page_size: int = LIST_PAGE_SIZE
    # List endpoints only: the query param that takes the incremental watermark as Unix seconds.
    start_time_param: Optional[str] = None
    # Row fields the API sends as Unix seconds and the source converts to timestamps.
    epoch_fields: tuple[str, ...] = ()
    # Insights-only: the `aggregation_level` picking the row entity, and the `fields[]`
    # projection requested for that level.
    aggregation_level: Optional[str] = None
    insights_fields: list[str] = field(default_factory=list)
    # Insights-only: the one `segments[]` breakdown dimension (product, country, device).
    segment: Optional[str] = None
    # The endpoint returns one JSON object, not a paginated list.
    single_object: bool = False
    default_incremental_lookback_seconds: Optional[int] = None


def _insights_endpoint(
    name: str,
    level: str,
    metadata: tuple[str, ...],
    segment: Optional[str] = None,
    segment_metadata: tuple[str, ...] = (),
) -> OpenAIAdsEndpointConfig:
    return OpenAIAdsEndpointConfig(
        name=name,
        # Account-scoped insights cover every entity of the account; `aggregation_level`
        # picks the row entity, so no per-entity fan-out is needed.
        path="/v1/ad_account/insights",
        # The API's composite bucket id ("start=<unix>:end=<unix>:entity_id=<id>") is unique and
        # stable per (bucket, entity) as long as the request shape stays fixed. A segmented request
        # encodes the segment value into `entity_id`, so its ids are unique per (bucket, entity,
        # segment value). The id can also carry a `plan=` segment that changes between requests,
        # so the source removes that segment before the merge.
        primary_keys=["id"],
        partition_key="start_time",
        incremental_fields=[_datetime_incremental_field("start_time")],
        supports_incremental=True,
        # Row ordering within a multi-day window is undocumented and unverified, so "desc" makes
        # the pipeline commit the incremental watermark only at sync completion — correct
        # regardless of arrival order.
        sort_mode="desc",
        aggregation_level=level,
        insights_fields=(
            _segmented_insights_fields(level, metadata, segment, segment_metadata)
            if segment is not None
            else _insights_fields(level, metadata)
        ),
        segment=segment,
        default_incremental_lookback_seconds=INSIGHTS_LOOKBACK_SECONDS,
    )


OPENAI_ADS_ENDPOINTS: dict[str, OpenAIAdsEndpointConfig] = {
    # The key's ad account as one row. The object has no creation timestamp to partition on.
    "ad_account": OpenAIAdsEndpointConfig(
        name="ad_account",
        path="/v1/ad_account",
        primary_keys=["id"],
        single_object=True,
    ),
    "campaigns": OpenAIAdsEndpointConfig(
        name="campaigns",
        path="/v1/campaigns",
        primary_keys=["id"],
        partition_key="created_at",
    ),
    # `GET /v1/ad_groups` requires a `campaign_id` query param, so ad groups fan out one
    # listing per campaign. The response objects don't carry their parent id — the transport
    # stamps `campaign_id` onto every row, and the key is composite because ad group id
    # uniqueness across campaigns isn't documented.
    "ad_groups": OpenAIAdsEndpointConfig(
        name="ad_groups",
        path="/v1/ad_groups",
        primary_keys=["campaign_id", "id"],
        partition_key="created_at",
    ),
    # `GET /v1/ads` requires an `ad_group_id` query param — a two-level fan-out
    # (campaigns -> ad groups -> ads). Rows are stamped with both parent ids.
    "ads": OpenAIAdsEndpointConfig(
        name="ads",
        path="/v1/ads",
        primary_keys=["ad_group_id", "id"],
        partition_key="created_at",
    ),
    "campaign_insights": _insights_endpoint("campaign_insights", "campaign", ("id", "name", "status")),
    "ad_group_insights": _insights_endpoint("ad_group_insights", "ad_group", ("id", "name", "status")),
    "ad_insights": _insights_endpoint("ad_insights", "ad", ("id", "name", "title", "status", "review_status")),
    "ad_account_insights": _insights_endpoint("ad_account_insights", "ad_account", ("name",)),
    # Segmented insights need the segment to be enabled for the ad account.
    "campaign_country_insights": _insights_endpoint(
        "campaign_country_insights", "campaign", ("id", "name"), segment="country", segment_metadata=("name",)
    ),
    "campaign_device_insights": _insights_endpoint(
        "campaign_device_insights", "campaign", ("id", "name"), segment="device", segment_metadata=("type",)
    ),
    "campaign_product_insights": _insights_endpoint(
        "campaign_product_insights",
        "campaign",
        ("id", "name"),
        segment="product",
        segment_metadata=("feed_id", "item_id", "title", "brand", "seller_name", "price", "availability"),
    ),
    # Conversion definitions. The objects have no creation timestamp to partition on.
    "conversion_event_settings": OpenAIAdsEndpointConfig(
        name="conversion_event_settings",
        path="/v1/conversions/event_settings",
        primary_keys=["id"],
    ),
    # Change history of the account. `start_time` filters on `ts` (inclusive). The `order` param
    # pages by audit log id, and the docs do not say that id order is `ts` order, so the row order
    # stays unknown and each run re-reads a trailing day for entries recorded late with an older
    # `ts`. The merge dedupes the overlap on `id`.
    "audit_logs": OpenAIAdsEndpointConfig(
        name="audit_logs",
        path="/v1/audit_logs",
        primary_keys=["id"],
        partition_key="ts",
        incremental_fields=[_datetime_incremental_field("ts")],
        supports_incremental=True,
        sort_mode=None,
        page_size=AUDIT_LOGS_PAGE_SIZE,
        start_time_param="start_time",
        epoch_fields=("ts",),
        default_incremental_lookback_seconds=AUDIT_LOGS_LOOKBACK_SECONDS,
    ),
}

ENDPOINTS = tuple(OPENAI_ADS_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in OPENAI_ADS_ENDPOINTS.items()
}
