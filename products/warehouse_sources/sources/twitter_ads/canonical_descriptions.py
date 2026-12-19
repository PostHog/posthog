from products.warehouse_sources.sources.sdk import CanonicalDescriptions
from products.warehouse_sources.sources.twitter_ads.settings import (
    CONVERSION_ATTRIBUTIONS,
    CONVERSION_METRICS,
    VIDEO_METRICS,
    conversion_column,
)

_VIDEO_DESCRIPTIONS = {
    "video_total_views": "Video views where the video was 100% in view for at least 3 seconds, plus views a user started by clicking play.",
    "video_views_25": "Video views that reached 25% of the video.",
    "video_views_50": "Video views that reached 50% of the video.",
    "video_views_75": "Video views that reached 75% of the video.",
    "video_views_100": "Video views that reached the end of the video.",
    "video_3s100pct_views": "Video views where at least 3 seconds played while the video was 100% in view, without click-to-play views. X's original view definition.",
    "video_6s_views": "Video views that lasted at least 6 seconds.",
    "video_15s_views": "Video views that lasted at least 15 seconds or 95% of the video.",
    "video_content_starts": "Video views where playback started.",
    "video_cta_clicks": "Clicks on the video's call to action.",
}

_CONVERSION_LABELS = {
    "conversion_purchases": "Purchase",
    "conversion_sign_ups": "Sign-up",
    "conversion_site_visits": "Site visit",
    "conversion_downloads": "Download",
    "conversion_custom": "Custom",
    "conversion_add_to_carts": "Add-to-cart",
    "conversion_checkouts_initiated": "Checkout",
    "conversion_content_views": "Content view",
    "conversion_payment_info_additions": "Payment info",
    "conversion_add_to_wishlists": "Add-to-wishlist",
    "conversion_searches": "Search",
    "conversion_landing_page_views": "Landing page view",
    "conversion_subscriptions": "Subscription",
}

_ATTRIBUTION_SUFFIXES = {
    "metric": "attributed to the ad",
    "post_view": "after a user viewed the ad without engaging",
    "post_engagement": "after a user engaged with the ad",
    "assisted": "the ad assisted, as reported by X",
}

# Indexing by the settings tuples makes import fail when a synced column has no description.
_METRIC_DESCRIPTIONS = {
    **{key: _VIDEO_DESCRIPTIONS[key] for key in VIDEO_METRICS},
    **{
        conversion_column(metric, attribution): (
            f"{_CONVERSION_LABELS[metric]} website conversions {_ATTRIBUTION_SUFFIXES[attribution]}."
        )
        for metric in CONVERSION_METRICS
        for attribution in CONVERSION_ATTRIBUTIONS
    },
}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "campaigns": {
        "description": "An X advertising campaign containing line items and funded by a funding instrument.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#campaigns",
        "columns": {
            "id": "Campaign identifier.",
            "funding_instrument_id": "Funding instrument that supplies the campaign's budget and billing currency.",
            "name": "Campaign name.",
            "deleted": "Whether the campaign has been deleted.",
        },
    },
    "line_items": {
        "description": "An ad group within an X campaign, with its objective, targeting, and bid settings.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#line-items",
        "columns": {
            "id": "Line item identifier.",
            "campaign_id": "Parent campaign identifier.",
            "objective": "Advertising objective.",
        },
    },
    "promoted_tweets": {
        "description": "An association between an X Post and the line item that promotes it.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#promoted-tweets",
        "columns": {
            "id": "Promoted Post identifier.",
            "tweet_id": "Identifier of the promoted Post.",
            "line_item_id": "Line item that promotes the Post.",
        },
    },
    "funding_instruments": {
        "description": "A payment or credit arrangement funding X advertising campaigns.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#funding-instruments",
        "columns": {
            "id": "Funding instrument identifier.",
            "currency": "ISO 4217 billing currency.",
            "type": "Funding instrument type.",
        },
    },
    "media_creatives": {
        "description": "A media creative associated with an X advertising line item.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#media-creatives",
        "columns": {"id": "Media creative identifier.", "line_item_id": "Line item that promotes the creative."},
    },
    "lead_forms": {
        "description": "A native lead form that Lead Gen ads attach to a card to collect leads.",
        "docs_url": "https://docs.x.com/x-ads-api/lead-generation/reference#lead-forms",
        "columns": {
            "id": "Lead form identifier (UUID).",
            "name": "Form name.",
            "purpose": "What the collected leads are used for.",
            "fields": "Fields the lead fills in, each with a key such as EMAIL and whether it is optional.",
            "privacy_policy": "Privacy policy URL and company name of the advertiser collecting the leads.",
            "deleted": "Whether the lead form has been archived.",
        },
    },
    "accounts": {
        "description": "The X Ads account selected for this source.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#get-accounts",
        "columns": {"id": "Ad account identifier.", "name": "Ad account name.", "timezone": "Ad account time zone."},
    },
    "promoted_accounts": {
        "description": "An association between an X user account and the line item that promotes it.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#get-accounts-account-id-promoted-accounts",
        "columns": {
            "id": "Promoted account identifier.",
            "user_id": "Identifier of the X user account that the line item promotes.",
            "line_item_id": "Identifier of the line item that promotes the account.",
        },
    },
    "targeting_criteria": {
        "description": "A targeting rule for an X Ads line item.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#get-accounts-account-id-targeting-criteria",
        "columns": {
            "id": "Targeting rule identifier.",
            "line_item_id": "Identifier of the line item that uses the rule.",
            "targeting_type": "Category of the rule, such as location or custom audience.",
            "targeting_value": "Value that the rule uses to match the audience.",
        },
    },
    "tweets": {
        "description": "A published Post of the ad account's full promotable user, organic or Promoted-only.",
        "docs_url": "https://docs.x.com/x-ads-api/creatives/reference#get-accounts-account-id-tweets",
        "columns": {
            "id": "Post identifier.",
            "tweet_id": "Post identifier as a string. Matches tweet_id in promoted_tweets.",
            "full_text": "Text of the Post.",
            "nullcast": "Whether the Post is Promoted-only and does not show on the user's timeline.",
            "created_at": "When the Post was published, in UTC.",
        },
    },
    "custom_audiences": {
        "description": "A custom audience that the ad account owns, for use in line item targeting.",
        "docs_url": "https://docs.x.com/x-ads-api/audiences/reference#get-accounts-account-id-custom-audiences",
        "columns": {
            "id": "Custom audience identifier.",
            "name": "Custom audience name.",
            "audience_type": "How the audience was built, such as CRM or WEB.",
            "audience_size": "Approximate number of users in the audience.",
            "targetable": "Whether line items can target the audience.",
            "reasons_not_targetable": "Why the audience cannot be targeted yet, such as a size below the minimum.",
            "deleted": "Whether the custom audience has been deleted.",
        },
    },
    "scheduled_promoted_tweets": {
        "description": "An association between a scheduled Post and the line item that will promote it.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#get-accounts-account-id-scheduled-promoted-tweets",
        "columns": {
            "id": "Scheduled promoted Post identifier.",
            "line_item_id": "Line item that will promote the Post.",
            "scheduled_tweet_id": "Identifier of the scheduled Post.",
            "tweet_id": "Identifier of the Post after it is published, or null before.",
            "deleted": "Whether the scheduled promoted Post has been deleted.",
        },
    },
    "tracking_tags": {
        "description": "A third-party tracking tag that a line item fires on impressions or clicks.",
        "docs_url": "https://docs.x.com/x-ads-api/campaign-management/reference#get-accounts-account-id-tracking-tags",
        "columns": {
            "id": "Tracking tag identifier.",
            "line_item_id": "Line item that uses the tag.",
            "tracking_tag_type": "Tag type, such as IMPRESSION_TAG or CLICK_TRACKER.",
            "tracking_tag_url": "URL of the third-party tracker.",
            "deleted": "Whether the tracking tag has been deleted.",
        },
    },
    **{
        table: {
            "description": f"Daily unsegmented X advertising metrics for a {entity}, separated by placement.",
            "docs_url": "https://docs.x.com/x-ads-api/analytics",
            "columns": {
                "entity_id": f"Identifier of the {entity} whose metrics are reported.",
                "date": "Report day in the ad account's reporting timezone.",
                "placement": "Advertising placement for these metrics.",
                "billed_charge_local_micro": "Billed spend in millionths of the funding instrument's currency.",
                "currency": "ISO 4217 billing currency from the campaign's funding instrument.",
                "impressions": "Number of times the ad was served.",
                "clicks": "Total clicks, including favorites and other engagements.",
                **_METRIC_DESCRIPTIONS,
            },
        }
        for table, entity in (("campaign_stats", "campaign"), ("line_item_stats", "line item"))
    },
}
