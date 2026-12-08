from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

PERFORM_MEDIA_BASE_URL = "https://campaigns.performmedia.com"
REPORTS_PATH = "/reportservice/api/v1/reports"

# The API accepts page sizes from 50 to 5,000.
PAGE_SIZE = 5000

# The API rejects a date more than 365 days back (DATE_LOOKUP_INVALID). The API's own "today" can be a
# day ahead of or behind ours, so stop two days short of the limit rather than fail on the boundary.
HISTORY_DAYS = 363

# Re-read the last 14 days each run, so conversions attributed after the first import of a day land.
# Users can change it per table in the sync settings.
LOOKBACK_SECONDS = 14 * 24 * 60 * 60


@frozen
class Dimension:
    field: str
    output_name: str


@frozen
class Measure:
    field: str
    output_name: str


@frozen
class PerformMediaReportConfig:
    name: str
    # Every dimension but `date`, which each report requests first.
    dimensions: tuple[Dimension, ...]
    primary_keys: tuple[str, ...]


DATE_DIMENSION = Dimension(field="date", output_name="date")
CAMPAIGN_ID = Dimension(field="campaignId", output_name="campaign_id")
CAMPAIGN_NAME = Dimension(field="campaign", output_name="campaign_name")
AD_GROUP_ID = Dimension(field="adGroupId", output_name="ad_group_id")
AD_GROUP_NAME = Dimension(field="adGroup", output_name="ad_group_name")
AD_ID = Dimension(field="adId", output_name="ad_id")
# The API has no keyword dimension. The matched search term and its match type are the closest grain.
MATCHED_TERM = Dimension(field="matchedTerm", output_name="matched_term")
KEYWORD_MATCH_TYPE = Dimension(field="keywordMatchType", output_name="keyword_match_type")

MEASURES: tuple[Measure, ...] = (
    Measure(field="impressions", output_name="impressions"),
    Measure(field="clicks", output_name="clicks"),
    Measure(field="ctr", output_name="ctr"),
    Measure(field="cost", output_name="cost"),
    Measure(field="conversions", output_name="conversions"),
    Measure(field="conversionRate", output_name="conversion_rate"),
    Measure(field="conversionValue", output_name="conversion_value"),
    Measure(field="cpc", output_name="cpc"),
    Measure(field="cpm", output_name="cpm"),
    Measure(field="cpa", output_name="cpa"),
    Measure(field="valuePerConversion", output_name="value_per_conversion"),
)

PERFORM_MEDIA_REPORTS: dict[str, PerformMediaReportConfig] = {
    "campaign_report_daily": PerformMediaReportConfig(
        name="campaign_report_daily",
        dimensions=(CAMPAIGN_ID, CAMPAIGN_NAME),
        primary_keys=("date", "campaign_id"),
    ),
    "ad_group_report_daily": PerformMediaReportConfig(
        name="ad_group_report_daily",
        dimensions=(CAMPAIGN_ID, CAMPAIGN_NAME, AD_GROUP_ID, AD_GROUP_NAME),
        primary_keys=("date", "campaign_id", "ad_group_id"),
    ),
    "ad_report_daily": PerformMediaReportConfig(
        name="ad_report_daily",
        dimensions=(CAMPAIGN_ID, CAMPAIGN_NAME, AD_GROUP_ID, AD_GROUP_NAME, AD_ID),
        primary_keys=("date", "campaign_id", "ad_group_id", "ad_id"),
    ),
    "keyword_report_daily": PerformMediaReportConfig(
        name="keyword_report_daily",
        dimensions=(CAMPAIGN_ID, CAMPAIGN_NAME, AD_GROUP_ID, AD_GROUP_NAME, MATCHED_TERM, KEYWORD_MATCH_TYPE),
        primary_keys=("date", "campaign_id", "ad_group_id", "matched_term", "keyword_match_type"),
    ),
}

ENDPOINTS = tuple(PERFORM_MEDIA_REPORTS)

DATE_INCREMENTAL_FIELD: IncrementalField = {
    "label": "date",
    "type": IncrementalFieldType.Date,
    "field": "date",
    "field_type": IncrementalFieldType.Date,
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {name: [DATE_INCREMENTAL_FIELD] for name in ENDPOINTS}

LOOKBACK: dict[str, int] = dict.fromkeys(ENDPOINTS, LOOKBACK_SECONDS)

# Every report re-reads a trailing window each run. Appending would write those rows again.
MERGE_ONLY = ENDPOINTS
