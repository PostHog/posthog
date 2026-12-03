from products.warehouse_sources.sources.sdk import CanonicalDescriptions

_DOCS_URL = "https://api-docs.tenjin.com/"

_APP_COLUMNS = {
    "date": "Date of the related data.",
    "app_id": "The ID of the app in Tenjin.",
    "platform": "The app's platform (ios, android, windows, or amazon).",
    "bundle_id": "The Bundle ID of the app in the App Store.",
    "store_id": "The Store ID of the app in the App Store.",
}

_SPEND_METRIC_COLUMNS = {
    "spend": "Ad spend attributed to the row, in the account currency.",
    "impressions": "Number of ad impressions.",
    "clicks": "Number of ad clicks.",
    "installs": "Number of attributed installs.",
    "cpi": "Cost per install.",
    "ctr": "Click-through rate.",
    "cvr": "Click-to-install conversion rate.",
    "tcpi": "Cost per tracked install.",
    "tracked_installs": "Number of installs tracked by Tenjin.",
}

_CHANNEL_COLUMNS = {
    "ad_network_id": "The ID of the channel in Tenjin.",
    "ad_network_name": "The name of the channel.",
}

_CAMPAIGN_COLUMNS = {
    **_APP_COLUMNS,
    "name": "The name of the campaign in Tenjin.",
    "campaign_id": "The ID of the campaign in Tenjin.",
    "app_name": "The name of the app in Tenjin.",
    "app_icon_url": "The icon of the app in the App Store.",
    **_CHANNEL_COLUMNS,
    "icon_url": "The icon of the channel.",
    "ad_network_icon_url": "The icon of the channel.",
}

_SKAN_COLUMNS = {
    "sk_ad_network_id": "SKAdNetwork ID for the ad network.",
    "sk_campaign_id": "SKAdNetwork campaign ID, an integer from 0-99.",
    "fidelity_type": "1 for StoreKit-rendered ads, 0 for view-through ads.",
    "conversion_value": "SKAdNetwork conversion value, an integer from 0-63.",
    "conversion_value_count": "Count of occurrences of the conversion value.",
    "conversion_value_total": "Sum of conversion values.",
    "conversion_value_avg": "Average of conversion values.",
}

_AD_REVENUE_COLUMNS = {
    **_APP_COLUMNS,
    "app_name": "The name of the app in Tenjin.",
    "app_icon_url": "The icon of the app in the App Store.",
    **_CHANNEL_COLUMNS,
    "ad_network_icon_url": "The icon of the channel.",
    "ad_network_short_id": "Friendly URL slug used to identify the channel.",
    "ad_network_custom": "Whether the channel is custom or natively supported by Tenjin.",
    "ad_revenue": "Ad revenue attributed to the row, in the account currency.",
    "impressions": "Number of ad impressions shown in the app.",
    "clicks": "Number of clicks on ads shown in the app.",
    "ecpm": "Effective cost per thousand impressions.",
    "ecpc": "Effective cost per click.",
}

_COHORT_METRIC_COLUMNS = {
    column: description
    for days in (1, 7, 30)
    for column, description in {
        f"users_{days}d": f"Number of {days}-day retained users from the install cohort.",
        f"sessions_{days}d": f"Number of {days}-day sessions from the install cohort.",
        f"retention_{days}d": f"Average {days}-day retention rate percentage of the install cohort.",
        f"revenues_{days}d": f"Total {days}-day in-app purchase lifetime value of the install cohort.",
        f"total_rev_{days}d": f"Total {days}-day lifetime value from ad network revenue, in-app purchases, and subscriptions.",
        f"roas_{days}d": f"Average {days}-day return on ad spend percentage (ad network revenue, in-app purchases, and subscriptions).",
    }.items()
}

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "app_report": {
        "description": "Daily user-acquisition performance per app from Tenjin's spend report.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_APP_COLUMNS,
            "name": "The name of the app.",
            "icon_url": "The icon of the app in the App Store.",
            **_SPEND_METRIC_COLUMNS,
        },
    },
    "campaign_report": {
        "description": "Daily user-acquisition performance per campaign from Tenjin's spend report, including the campaign's app and channel.",
        "docs_url": _DOCS_URL,
        "columns": {**_CAMPAIGN_COLUMNS, **_SPEND_METRIC_COLUMNS},
    },
    "ad_revenue_report": {
        "description": "Daily ad monetization revenue per app and channel from Tenjin's ad revenue report.",
        "docs_url": _DOCS_URL,
        "columns": _AD_REVENUE_COLUMNS,
    },
    "sk_ad_network_report": {
        "description": "Daily SKAdNetwork postback aggregates per app, channel, SKAN campaign, source app, and conversion value (iOS only).",
        "docs_url": _DOCS_URL,
        "columns": {
            **_APP_COLUMNS,
            "app_name": "The name of the app in Tenjin.",
            **_CHANNEL_COLUMNS,
            "ad_network_short_id": "Friendly URL slug used to identify the channel.",
            "campaign_id": "The ID of the campaign in Tenjin.",
            "campaign_name": "The name of the campaign in Tenjin.",
            "remote_campaign_id": "The campaign's ID on the ad network.",
            "sk_source_app_id": "The Store ID of the app that showed the advertisement that led to a conversion.",
            **_SKAN_COLUMNS,
        },
    },
    "campaign_cohort_report": {
        "description": "Daily install cohorts per campaign from Tenjin's spend report: retained users, sessions, retention rate, lifetime value, and ROAS at day 1, 7, and 30.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_CAMPAIGN_COLUMNS,
            "spend": "Ad spend attributed to the row, in the account currency.",
            "installs": "Number of attributed installs.",
            **_COHORT_METRIC_COLUMNS,
        },
    },
    "campaign_country_report": {
        "description": "Daily user-acquisition performance per campaign and country from Tenjin's spend report.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_CAMPAIGN_COLUMNS,
            "country": "The ISO 3166 two-letter country code.",
            **_SPEND_METRIC_COLUMNS,
        },
    },
    "ad_placement_report": {
        "description": "Daily ad monetization revenue per ad placement from Tenjin's ad revenue report.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_AD_REVENUE_COLUMNS,
            "ad_placement_id": "The ID of the ad placement in Tenjin.",
            "ad_placement_name": "The name of the ad placement.",
        },
    },
    "creative_report": {
        "description": "Daily user-acquisition performance per ad creative from Tenjin's spend report, including the creative's app and channel.",
        "docs_url": _DOCS_URL,
        "columns": {
            **_APP_COLUMNS,
            "creative_id": "The ID of the creative in Tenjin.",
            "name": "The name of the creative.",
            "remote_creative_id": "The creative's ID on the ad network.",
            "app_name": "The name of the app in Tenjin.",
            "app_icon_url": "The icon of the app in the App Store.",
            **_CHANNEL_COLUMNS,
            "ad_network_icon_url": "The icon of the channel.",
            **_SPEND_METRIC_COLUMNS,
        },
    },
    "skan_apple_report": {
        "description": "Daily SKAdNetwork aggregates from the postbacks Apple sends, per app, channel, SKAN campaign, fidelity type, and conversion value (iOS only).",
        "docs_url": _DOCS_URL,
        "columns": {
            **_APP_COLUMNS,
            "app_name": "The name of the app in Tenjin.",
            **_CHANNEL_COLUMNS,
            "ad_network_short_id": "Friendly URL slug used to identify the channel.",
            **_SKAN_COLUMNS,
        },
    },
    "campaigns": {
        "description": "Campaigns configured in Tenjin from the Campaign Management API.",
        "docs_url": "https://api-docs.tenjin.com/campaign-management-api",
        "columns": {
            "id": "The ID of the campaign in Tenjin.",
            "type": "The resource type, always campaign.",
            "app_id": "The ID of the app the campaign promotes.",
            "channel_id": "The ID of the campaign's channel.",
            "ad_account_id": "The ID of the campaign's ad account.",
            "name": "The name of the campaign in Tenjin.",
            "short_id": "URL-safe ID of the campaign in Tenjin.",
            "remote_campaign_id": "The campaign's ID on the ad network.",
            "click_tracking_url": "Click tracking URL of the campaign, with the ad network's macros left as is.",
            "impression_tracking_url": "Impression tracking URL of the campaign, with the ad network's macros left as is.",
            "attribution_window": "Click attribution window in seconds. Null uses the ad account's window.",
            "created_at": "When the campaign was created.",
            "hidden": "Whether the campaign is deleted.",
        },
    },
}
