from datetime import timedelta

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

MANAGEMENT_HOST = "management.azure.com"
MANAGEMENT_BASE_URL = f"https://{MANAGEMENT_HOST}"
TOKEN_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
TOKEN_SCOPE = f"{MANAGEMENT_BASE_URL}/.default"

METRICS_API_VERSION = "2023-10-01"
RESOURCES_API_VERSION = "2021-04-01"

TIME_GRAIN = "PT1H"
TIME_GRAIN_DELTA = timedelta(hours=1)
# Platform metrics are kept for 93 days.
RETENTION = timedelta(days=93)
HISTORY_LOOKBACK = timedelta(days=30)
WINDOW = timedelta(days=7)
INCREMENTAL_LOOKBACK_SECONDS = 3 * 60 * 60
MAX_METRICS_PER_REQUEST = 20
AGGREGATIONS = ("Average", "Minimum", "Maximum", "Total", "Count")

RESOURCES = "resources"
METRIC_DEFINITIONS = "metric_definitions"
METRICS = "metrics"

ENDPOINTS = (RESOURCES, METRIC_DEFINITIONS, METRICS)

PRIMARY_KEYS: dict[str, list[str]] = {
    RESOURCES: ["id"],
    METRIC_DEFINITIONS: ["resource_id", "namespace", "name"],
    METRICS: ["resource_id", "namespace", "name", "timestamp"],
}

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    RESOURCES: [],
    METRIC_DEFINITIONS: [],
    METRICS: [
        {
            "label": "timestamp",
            "type": IncrementalFieldType.DateTime,
            "field": "timestamp",
            "field_type": IncrementalFieldType.DateTime,
        }
    ],
}

DESCRIPTIONS: dict[str, str] = {
    RESOURCES: "Resources in the subscription. Full refresh only.",
    METRIC_DEFINITIONS: "Metrics each resource emits, with unit and supported aggregations. Full refresh only.",
    METRICS: "Hourly platform metric values per resource. Supports incremental sync on the timestamp.",
}
