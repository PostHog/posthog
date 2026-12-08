from dataclasses import field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

# Blueshift hosts one API per data region; the account's region is fixed at signup.
BLUESHIFT_REGION_URLS: dict[str, str] = {
    "us": "https://api.getblueshift.com",
    "eu": "https://api.eu.getblueshift.com",
}
DEFAULT_REGION = "us"

PAGE_SIZE = 100
# Blueshift's list examples start at page 0. The page walk also copes with an endpoint that counts from 1.
FIRST_PAGE = 0
# Without `startdate` the campaign list leaves out one-time campaigns that started over 30 days ago.
CAMPAIGNS_START_DATE = "2000-01-01T00:00:00.000Z"

# The v1 performance summary returns totals for a time window, so the stats table walks one UTC
# day at a time. The first sync reaches this far back when no watermark exists yet.
STATS_BACKFILL_DAYS = 365
# Opens, clicks and purchases keep arriving for days after a campaign sends, so every incremental
# stats sync reads this many days before its start position again.
STATS_REREAD_DAYS = 7
STATS_REQUEST_INTERVAL_SECONDS = 0.5

STATS_DATE_INCREMENTAL_FIELD: IncrementalField = {
    "label": "date",
    "type": IncrementalFieldType.Date,
    "field": "date",
    "field_type": IncrementalFieldType.Date,
}


@frozen
class BlueshiftEndpointConfig:
    name: str
    path: str
    # JSON key wrapping the list, or None when the body is the list itself.
    data_selector: Optional[str]
    primary_keys: list[str]
    # "daily" reads one UTC day per request through the stats walk instead of the REST framework.
    pagination: Literal["page", "single", "daily"] = "page"
    incremental_fields: list[IncrementalField] | None = None
    partition_key: Optional[str] = None
    params: dict[str, str] = field(default_factory=dict)
    passes: tuple[dict[str, str], ...] = ({},)
    # Fields left out of every row, such as credentials the API returns in plain text.
    dropped_fields: frozenset[str] = frozenset()


BLUESHIFT_ENDPOINTS: dict[str, BlueshiftEndpointConfig] = {
    # Full refresh only: the list takes no sort param, and `created_after` would miss status changes.
    "campaigns": BlueshiftEndpointConfig(
        name="campaigns",
        path="/api/v2/campaigns.json",
        data_selector="results",
        primary_keys=["uuid"],
        partition_key="created_at",
        params={"startdate": CAMPAIGNS_START_DATE},
        passes=({"archived": "false"}, {"archived": "true"}),
    ),
    "campaign_stats": BlueshiftEndpointConfig(
        name="campaign_stats",
        path="/api/v1/campaigns.json",
        data_selector="campaigns",
        primary_keys=["uuid", "date"],
        pagination="daily",
        incremental_fields=[STATS_DATE_INCREMENTAL_FIELD],
        partition_key="date",
    ),
    "email_templates": BlueshiftEndpointConfig(
        name="email_templates",
        path="/api/v1/email_templates.json",
        data_selector="templates",
        primary_keys=["uuid"],
    ),
    "push_templates": BlueshiftEndpointConfig(
        name="push_templates",
        path="/api/v1/push_templates.json",
        data_selector="results",
        primary_keys=["uuid"],
    ),
    "sms_templates": BlueshiftEndpointConfig(
        name="sms_templates",
        path="/api/v1/sms_templates.json",
        data_selector="results",
        primary_keys=["uuid"],
    ),
    "segments": BlueshiftEndpointConfig(
        name="segments",
        path="/api/v1/segments/list",
        data_selector=None,
        primary_keys=["uuid"],
    ),
    "subscription_groups": BlueshiftEndpointConfig(
        name="subscription_groups",
        path="/api/v1/subscription_groups",
        data_selector="subscription_groups",
        primary_keys=["uuid"],
        pagination="single",
    ),
    "catalogs": BlueshiftEndpointConfig(
        name="catalogs",
        path="/api/v1/catalogs",
        data_selector="catalogs",
        primary_keys=["uuid"],
        pagination="single",
        # The list returns the passwords and keys Blueshift uses to fetch each catalog feed.
        dropped_fields=frozenset(
            {"password", "sftp_password", "secret_access_key", "s3_access_key", "access_key", "error_access_key"}
        ),
    ),
    # The template list returns archived and active templates together when `archived` is left out.
    "cloud_app_templates": BlueshiftEndpointConfig(
        name="cloud_app_templates",
        path="/api/v1/webhook_templates.json",
        data_selector="results",
        primary_keys=["uuid"],
    ),
    # The scheme list returns active schemes only unless `archived=1` is sent, so it reads both.
    "recommendation_schemes": BlueshiftEndpointConfig(
        name="recommendation_schemes",
        path="/api/v1/account_algorithms.json",
        data_selector="results",
        primary_keys=["uuid"],
        passes=({"archived": "0"}, {"archived": "1"}),
    ),
    "tags": BlueshiftEndpointConfig(
        name="tags",
        path="/api/v1/tag_contexts/list",
        data_selector=None,
        primary_keys=["id"],
        pagination="single",
    ),
}

ENDPOINTS = tuple(BLUESHIFT_ENDPOINTS.keys())

# Daily tables read their last days again on every sync, so append would store those days twice.
MERGE_ONLY_ENDPOINTS = tuple(name for name, config in BLUESHIFT_ENDPOINTS.items() if config.pagination == "daily")

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: list(config.incremental_fields) for name, config in BLUESHIFT_ENDPOINTS.items() if config.incremental_fields
}
