from products.warehouse_sources.sources.sdk import IncrementalFieldType, frozen, incremental_field

BASE_URL = "https://api.checklyhq.com"
API_VERSION_V2 = "v2"
API_VERSION_V3 = "v3"
SUPPORTED_API_VERSIONS = (API_VERSION_V2, API_VERSION_V3)
DEFAULT_API_VERSION = API_VERSION_V3
PAGE_SIZE = 100
RESULT_HISTORY_SECONDS = 30 * 24 * 60 * 60
ALERT_HISTORY_SECONDS = 30 * 24 * 60 * 60
REPORT_HISTORY_DAYS = 90
USAGE_PAGE_SIZE = 500
USAGE_GROUP_BY = ("account", "usageTerm", "pricingRule", "checkType")
USAGE_INCLUDE = ("runs", "monitorDays")
USAGE_RUN_FIELDS = (
    "totalRuns",
    "finalRuns",
    "retryRuns",
    "cancelledRuns",
    "degradedRuns",
    "failedRuns",
    "errorRuns",
    "abortedRuns",
    "overMaxResponseTimeRuns",
)
RESULT_FIELDS = (
    "id,name,checkId,created_at,startedAt,stoppedAt,hasFailures,hasErrors,isDegraded,"
    "isCancelled,overMaxResponseTime,runLocation,responseTime,checkRunId,attempts,resultType"
)


@frozen
class ChecklyEndpoint:
    path: str
    primary_keys: tuple[str, ...] = ("id",)
    paginated: bool = True
    cursor_paginated: bool = False
    # Checkly rejects a from/to range wider than this, so the sync walks consecutive windows.
    window_seconds: int | None = None


ENDPOINTS = {
    "checks": ChecklyEndpoint(path="/{api_version}/checks"),
    "check_groups": ChecklyEndpoint(path="/v1/check-groups"),
    "alert_channels": ChecklyEndpoint(path="/v1/alert-channels"),
    "check_statuses": ChecklyEndpoint(path="/v1/check-statuses", primary_keys=("checkId",), paginated=False),
    # v3 has no check-results route, so every version reads results from /v2.
    "check_results": ChecklyEndpoint(path="/v2/check-results/{checkId}", primary_keys=("checkId", "id")),
    "locations": ChecklyEndpoint(path="/v1/locations", primary_keys=("region",), paginated=False),
    "private_locations": ChecklyEndpoint(path="/v1/private-locations", paginated=False),
    "error_groups": ChecklyEndpoint(path="/v1/error-groups"),
    "check_alerts": ChecklyEndpoint(path="/v1/check-alerts", window_seconds=6 * 60 * 60),
    "alert_notifications": ChecklyEndpoint(path="/v1/alert-notifications", window_seconds=24 * 60 * 60),
    "check_reports": ChecklyEndpoint(path="/v1/reporting", primary_keys=("checkId", "bucketStart"), paginated=False),
    # v1 status pages are the older v2 pages, so every version reads the v3 pages.
    "status_pages": ChecklyEndpoint(path="/v3/status-pages", cursor_paginated=True),
    "status_page_incidents": ChecklyEndpoint(
        path="/v3/status-pages/{statusPageId}/incidents", primary_keys=("statusPageId", "id"), cursor_paginated=True
    ),
    "status_page_incident_updates": ChecklyEndpoint(
        path="/v3/status-pages/{statusPageId}/incidents/{incidentId}/incident-updates",
        primary_keys=("incidentId", "id"),
        paginated=False,
    ),
    "test_sessions": ChecklyEndpoint(path="/v1/test-sessions", cursor_paginated=True),
    # v1 usage series is deprecated, so every version reads the v2 series.
    "usage_series": ChecklyEndpoint(
        path="/v2/usage/series",
        primary_keys=("periodStart", "accountId", "usageTermsId", "pricingRuleKey", "checkType"),
        cursor_paginated=True,
    ),
}
INCREMENTAL_FIELDS = {
    "check_results": [incremental_field("created_at")],
    "check_alerts": [incremental_field("created_at")],
    "alert_notifications": [incremental_field("timestamp")],
    "check_reports": [incremental_field("bucketStart")],
    "test_sessions": [incremental_field("created_at")],
    "usage_series": [incremental_field("periodStart", IncrementalFieldType.Date)],
}
# Test sessions change status after they start, and Checkly can restate usage for recent days.
INCREMENTAL_LOOKBACK_SECONDS = {"test_sessions": 24 * 60 * 60, "usage_series": 3 * 24 * 60 * 60}

AUTH_ERRORS = {
    401: "Checkly rejected your API key. Create a new key and reconnect.",
    403: "Your API key cannot read this Checkly account. Check the account ID and key permissions.",
}
