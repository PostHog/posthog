from dataclasses import field
from datetime import UTC, datetime
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

PaginationStyle = Literal["single_page", "cursor", "post_windows"]

# `GET /api/posts?from=&to=` returns every non-canceled post in a span of up to 400 days, oldest
# first. The span walk starts before ShapelessAI existed and ends one window after now, so posts
# scheduled for the coming year are read too.
POSTS_WINDOW_ORIGIN = datetime(2024, 1, 1, tzinfo=UTC)
POSTS_WINDOW_DAYS = 365

# `GET /api/metrics/daily?days=` accepts 1 to 365 days, today included.
MAX_METRICS_DAYS = 365
# Reach and engagements for a day can still grow after the day ends, so an incremental read
# goes back a week.
METRICS_LOOKBACK_DAYS = 7


@frozen
class ShapelessAIEndpointConfig:
    name: str
    path: str
    data_selector: str
    pagination: PaginationStyle
    primary_keys: list[str]
    params: dict[str, Any] = field(default_factory=dict)
    # Only creation timestamps are stable enough to partition on.
    partition_key: Optional[str] = None
    # Send `days` for `GET /api/metrics/daily`: the whole range on a full read, and the days since
    # the cursor on an incremental read.
    metrics_window: bool = False
    incremental_fields: list[IncrementalField] = field(default_factory=list)


SHAPELESSAI_ENDPOINTS: dict[str, ShapelessAIEndpointConfig] = {
    "connections": ShapelessAIEndpointConfig(
        name="connections",
        path="/api/connections",
        data_selector="connections",
        pagination="single_page",
        primary_keys=["id"],
    ),
    "posts": ShapelessAIEndpointConfig(
        name="posts",
        path="/api/posts",
        data_selector="posts",
        pagination="post_windows",
        primary_keys=["id"],
    ),
    "jobs": ShapelessAIEndpointConfig(
        name="jobs",
        path="/api/v1/jobs",
        data_selector="jobs",
        pagination="cursor",
        primary_keys=["id"],
        partition_key="createdAt",
    ),
    "tags": ShapelessAIEndpointConfig(
        name="tags",
        path="/api/tags",
        data_selector="tags",
        pagination="single_page",
        primary_keys=["id"],
    ),
    "daily_metrics": ShapelessAIEndpointConfig(
        name="daily_metrics",
        path="/api/metrics/daily",
        data_selector="days",
        pagination="single_page",
        primary_keys=["date"],
        metrics_window=True,
        incremental_fields=[
            {
                "label": "date",
                "type": IncrementalFieldType.Date,
                "field": "date",
                "field_type": IncrementalFieldType.Date,
            }
        ],
    ),
    "connection_metrics": ShapelessAIEndpointConfig(
        name="connection_metrics",
        path="/api/metrics/daily",
        data_selector="connections",
        pagination="single_page",
        primary_keys=["connectionId"],
        params={"days": MAX_METRICS_DAYS},
    ),
}

ENDPOINTS = tuple(SHAPELESSAI_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in SHAPELESSAI_ENDPOINTS.items()
}
