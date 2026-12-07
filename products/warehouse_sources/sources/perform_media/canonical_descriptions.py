from products.warehouse_sources.sources.sdk import CanonicalDescriptions, CanonicalEndpoint

_DOCS = "https://performmedia.com/reports-api-generate-custom-report-requests/"

_MEASURE_COLUMNS = {
    "date": "The day the report row covers.",
    "impressions": "Ad impressions served that day.",
    "clicks": "Ad clicks that day.",
    "ctr": "Click-through rate.",
    "cost": "Amount billed that day (spend).",
    "conversions": "Sum of weighted conversion events.",
    "conversion_rate": "Average conversions per ad interaction, as a percentage.",
    "conversion_value": "Total value of weighted conversions.",
    "cpc": "Average cost per click.",
    "cpm": "Average cost per 1,000 impressions.",
    "cpa": "Average cost per conversion.",
    "value_per_conversion": "Average value of each conversion.",
}

_CAMPAIGN_COLUMNS = {
    "campaign_id": "ID of the campaign.",
    "campaign_name": "Name of the campaign.",
}

_AD_GROUP_COLUMNS = {
    "ad_group_id": "ID of the ad group.",
    "ad_group_name": "Name of the ad group.",
}


def _report(description: str, columns: dict[str, str]) -> CanonicalEndpoint:
    return {"description": description, "docs_url": _DOCS, "columns": {**columns, **_MEASURE_COLUMNS}}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "campaign_report_daily": _report("Daily performance per campaign.", _CAMPAIGN_COLUMNS),
    "ad_group_report_daily": _report("Daily performance per ad group.", {**_CAMPAIGN_COLUMNS, **_AD_GROUP_COLUMNS}),
    "ad_report_daily": _report(
        "Daily performance per ad.", {**_CAMPAIGN_COLUMNS, **_AD_GROUP_COLUMNS, "ad_id": "ID of the ad."}
    ),
    "keyword_report_daily": _report(
        "Daily performance per matched search term and keyword match type.",
        {
            **_CAMPAIGN_COLUMNS,
            **_AD_GROUP_COLUMNS,
            "matched_term": "The search term that matched a keyword.",
            "keyword_match_type": "How the keyword matched: Broad, Phrase or Exact.",
        },
    ),
}
