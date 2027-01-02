from enum import Enum

from products.warehouse_sources.sources.sdk import IncrementalFieldType


class BingAdsResource(str, Enum):
    CAMPAIGNS = "campaigns"
    CAMPAIGN_PERFORMANCE_REPORT = "campaign_performance_report"
    AD_GROUP_PERFORMANCE_REPORT = "ad_group_performance_report"
    AD_PERFORMANCE_REPORT = "ad_performance_report"
    DESTINATION_URL_PERFORMANCE_REPORT = "destination_url_performance_report"
    KEYWORD_PERFORMANCE_REPORT = "keyword_performance_report"
    CAMPAIGN_PERFORMANCE_REPORT_HOURLY = "campaign_performance_report_hourly"
    KEYWORD_PERFORMANCE_REPORT_HOURLY = "keyword_performance_report_hourly"


DAILY_AGGREGATION = "Daily"
HOURLY_AGGREGATION = "Hourly"

# Microsoft keeps daily performance data for 36 months and hourly data for 6. A report whose end
# date is older than that is rejected with InvalidCustomDateRangeEnd.
DAILY_RETENTION_MONTHS = 36
HOURLY_RETENTION_MONTHS = 6


REPORT_CONFIG: dict[BingAdsResource, dict] = {
    BingAdsResource.DESTINATION_URL_PERFORMANCE_REPORT: {
        "report_type": "DestinationUrlPerformanceReportRequest",
        "column_array_type": "ArrayOfDestinationUrlPerformanceReportColumn",
        "column_field": "DestinationUrlPerformanceReportColumn",
        "scope_type": "AccountThroughAdGroupReportScope",
        "report_name": "Destination URL Performance Report",
    },
    BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT: {
        "report_type": "CampaignPerformanceReportRequest",
        "column_array_type": "ArrayOfCampaignPerformanceReportColumn",
        "column_field": "CampaignPerformanceReportColumn",
        "scope_type": "AccountThroughCampaignReportScope",
        "report_name": "Campaign Performance Report",
    },
    BingAdsResource.AD_GROUP_PERFORMANCE_REPORT: {
        "report_type": "AdGroupPerformanceReportRequest",
        "column_array_type": "ArrayOfAdGroupPerformanceReportColumn",
        "column_field": "AdGroupPerformanceReportColumn",
        "scope_type": "AccountThroughAdGroupReportScope",
        "report_name": "Ad Group Performance Report",
    },
    BingAdsResource.AD_PERFORMANCE_REPORT: {
        "report_type": "AdPerformanceReportRequest",
        "column_array_type": "ArrayOfAdPerformanceReportColumn",
        "column_field": "AdPerformanceReportColumn",
        "scope_type": "AccountThroughAdGroupReportScope",
        "report_name": "Ad Performance Report",
    },
    BingAdsResource.KEYWORD_PERFORMANCE_REPORT: {
        "report_type": "KeywordPerformanceReportRequest",
        "column_array_type": "ArrayOfKeywordPerformanceReportColumn",
        "column_field": "KeywordPerformanceReportColumn",
        "scope_type": "AccountThroughAdGroupReportScope",
        "report_name": "Keyword Performance Report",
    },
    BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT_HOURLY: {
        "report_type": "CampaignPerformanceReportRequest",
        "column_array_type": "ArrayOfCampaignPerformanceReportColumn",
        "column_field": "CampaignPerformanceReportColumn",
        "scope_type": "AccountThroughCampaignReportScope",
        "report_name": "Campaign Performance Report (Hourly)",
        "aggregation": HOURLY_AGGREGATION,
    },
    BingAdsResource.KEYWORD_PERFORMANCE_REPORT_HOURLY: {
        "report_type": "KeywordPerformanceReportRequest",
        "column_array_type": "ArrayOfKeywordPerformanceReportColumn",
        "column_field": "KeywordPerformanceReportColumn",
        "scope_type": "AccountThroughAdGroupReportScope",
        "report_name": "Keyword Performance Report (Hourly)",
        "aggregation": HOURLY_AGGREGATION,
    },
}

# Columns the hourly tables leave out. Microsoft rejects the impression-share columns with error 2053
# at hourly aggregation, returns meaningless values for the top-impression columns, and scores quality
# once a day, so none of them describe an hour.
_HOURLY_UNSUPPORTED_COLUMNS = {
    "AbsoluteTopImpressionRatePercent",
    "AbsoluteTopImpressionSharePercent",
    "AdRelevance",
    "ExpectedCtr",
    "ImpressionLostToBudgetPercent",
    "ImpressionLostToRankAggPercent",
    "ImpressionSharePercent",
    "LandingPageExperience",
    "QualityScore",
    "TopImpressionRatePercent",
    "TopImpressionSharePercent",
}


def _hourly_schema(resource_name: str, daily: dict, grain_key: str) -> dict:
    """The hourly variant of a daily report: one row per grain, date, UTC hour and device type.

    `Hour` is not a Bing column. Bing packs the hour into `TimePeriod` ("<date>|<hour>"), and the
    client splits it out so `TimePeriod` stays a plain date that the daily partitioning and
    incremental sync already handle.
    """
    return {
        **daily,
        "resource_name": resource_name,
        "primary_key": [grain_key, "TimePeriod", "Hour", "DeviceType"],
        "field_names": sorted(
            {*(field for field in daily["field_names"] if field not in _HOURLY_UNSUPPORTED_COLUMNS), "DeviceType"}
        ),
        "retention_months": HOURLY_RETENTION_MONTHS,
        # An hourly report has up to 24 rows per device type for each daily row, so each request
        # covers one month instead of a year to keep Bing's report generation inside its timeout.
        "chunk_months": 1,
        "should_sync_default": False,
    }


RESOURCE_SCHEMAS: dict[BingAdsResource, dict] = {
    BingAdsResource.DESTINATION_URL_PERFORMANCE_REPORT: {
        "resource_name": "destination_url_performance_report",
        "primary_key": ["AccountId", "AdId", "DestinationUrl", "CurrencyCode", "AdDistribution", "TimePeriod"],
        "field_names": [
            "AccountId",
            "AdId",
            "DestinationUrl",
            "CurrencyCode",
            "AdDistribution",
            "TimePeriod",
            "Clicks",
            "Impressions",
            "TopImpressionRatePercent",
            "AbsoluteTopImpressionRatePercent",
            "Spend",
            "ConversionsQualified",
        ],
        "partition_keys": ["TimePeriod"],
        "partition_mode": "datetime",
        "partition_format": "month",
        "is_stats": True,
        "partition_size": 1,
        "filter_field_names": [("TimePeriod", IncrementalFieldType.Date)],
    },
    BingAdsResource.CAMPAIGNS: {
        "resource_name": "campaigns",
        "primary_key": ["Id"],
        "field_names": [
            "AudienceAdsBidAdjustment",
            "BudgetType",
            "CampaignType",
            "DailyBudget",
            "Id",
            "Languages",
            "Name",
            "Status",
            "TimeZone",
        ],
        "partition_keys": [],
        "partition_mode": None,
        "partition_format": None,
        "is_stats": False,
        "partition_size": 1000,
    },
    BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT: {
        "resource_name": "campaign_performance_report",
        "primary_key": ["CampaignId", "TimePeriod"],
        "field_names": [
            "AbsoluteTopImpressionSharePercent",
            "AccountName",
            "AdRelevance",
            "Assists",
            "AverageCpc",
            "AverageCpm",
            "CampaignId",
            "CampaignName",
            "Clicks",
            "ConversionRate",
            "Conversions",
            "CostPerConversion",
            "Ctr",
            "CurrencyCode",
            "ExpectedCtr",
            "ImpressionLostToBudgetPercent",
            "ImpressionLostToRankAggPercent",
            "Impressions",
            "ImpressionSharePercent",
            "LandingPageExperience",
            "QualityScore",
            "ReturnOnAdSpend",
            "Revenue",
            "Spend",
            "TimePeriod",
            "TopImpressionSharePercent",
        ],
        "partition_keys": ["TimePeriod"],
        "partition_mode": "datetime",
        "partition_format": "month",
        "is_stats": True,
        "partition_size": 1,
        "filter_field_names": [("TimePeriod", IncrementalFieldType.Date)],
    },
    BingAdsResource.AD_GROUP_PERFORMANCE_REPORT: {
        "resource_name": "ad_group_performance_report",
        "primary_key": ["AdGroupId", "TimePeriod"],
        "field_names": [
            "AbsoluteTopImpressionSharePercent",
            "AccountName",
            "AdGroupId",
            "AdGroupName",
            "AdRelevance",
            "Assists",
            "AverageCpc",
            "AverageCpm",
            "CampaignId",
            "CampaignName",
            "Clicks",
            "ConversionRate",
            "Conversions",
            "CostPerConversion",
            "Ctr",
            "CurrencyCode",
            "ExpectedCtr",
            "ImpressionLostToBudgetPercent",
            "ImpressionLostToRankAggPercent",
            "Impressions",
            "ImpressionSharePercent",
            "LandingPageExperience",
            "QualityScore",
            "ReturnOnAdSpend",
            "Revenue",
            "Spend",
            "TimePeriod",
            "TopImpressionSharePercent",
        ],
        "partition_keys": ["TimePeriod"],
        "partition_mode": "datetime",
        "partition_format": "month",
        "is_stats": True,
        "partition_size": 1,
        "filter_field_names": [("TimePeriod", IncrementalFieldType.Date)],
    },
    BingAdsResource.AD_PERFORMANCE_REPORT: {
        "resource_name": "ad_performance_report",
        "primary_key": ["AdId", "TimePeriod"],
        "field_names": [
            "AccountName",
            "AdGroupId",
            "AdGroupName",
            "AdId",
            "AdTitle",
            "AdType",
            "Assists",
            "AverageCpc",
            "AverageCpm",
            "CampaignId",
            "CampaignName",
            "Clicks",
            "ConversionRate",
            "Conversions",
            "CostPerConversion",
            "Ctr",
            "CurrencyCode",
            "Impressions",
            "ReturnOnAdSpend",
            "Revenue",
            "Spend",
            "TimePeriod",
        ],
        "partition_keys": ["TimePeriod"],
        "partition_mode": "datetime",
        "partition_format": "month",
        "is_stats": True,
        "partition_size": 1,
        "filter_field_names": [("TimePeriod", IncrementalFieldType.Date)],
    },
    BingAdsResource.KEYWORD_PERFORMANCE_REPORT: {
        "resource_name": "keyword_performance_report",
        # KeywordId encodes the keyword text and its match type, so one keyword yields one row per
        # day. DeliveredMatchType is intentionally excluded from the columns below — requesting it
        # would split a keyword-day into one row per served match type and break this grain.
        "primary_key": ["KeywordId", "TimePeriod"],
        "field_names": [
            "AccountName",
            "AdGroupId",
            "AdGroupName",
            "AdRelevance",
            "Assists",
            "AverageCpc",
            "AverageCpm",
            "BidMatchType",
            "CampaignId",
            "CampaignName",
            "Clicks",
            "ConversionRate",
            "Conversions",
            "CostPerConversion",
            "Ctr",
            "CurrencyCode",
            "ExpectedCtr",
            "Impressions",
            "TopImpressionRatePercent",
            "AbsoluteTopImpressionRatePercent",
            "Keyword",
            "KeywordId",
            "KeywordStatus",
            "LandingPageExperience",
            "QualityScore",
            "ReturnOnAdSpend",
            "Revenue",
            "Spend",
            "TimePeriod",
        ],
        "partition_keys": ["TimePeriod"],
        "partition_mode": "datetime",
        "partition_format": "month",
        "is_stats": True,
        "partition_size": 1,
        "filter_field_names": [("TimePeriod", IncrementalFieldType.Date)],
    },
}


RESOURCE_SCHEMAS[BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT_HOURLY] = _hourly_schema(
    BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT_HOURLY.value,
    RESOURCE_SCHEMAS[BingAdsResource.CAMPAIGN_PERFORMANCE_REPORT],
    grain_key="CampaignId",
)
RESOURCE_SCHEMAS[BingAdsResource.KEYWORD_PERFORMANCE_REPORT_HOURLY] = _hourly_schema(
    BingAdsResource.KEYWORD_PERFORMANCE_REPORT_HOURLY.value,
    RESOURCE_SCHEMAS[BingAdsResource.KEYWORD_PERFORMANCE_REPORT],
    grain_key="KeywordId",
)
