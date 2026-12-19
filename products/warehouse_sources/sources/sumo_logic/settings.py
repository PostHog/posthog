from dataclasses import dataclass, field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# "token": Sumo Logic management APIs paginated with `limit` + `token` params; the response body
#     carries the record list under `data_key` plus a `next` continuation token.
# "offset": `limit` + `offset` params; a short page signals the end.
# "single": one unpaginated GET that returns every record.
# "search_job": the async Search Job API (submit / poll / fetch) — bespoke path in sumo_logic.py.
# "slo_sli": walks the SLO search pages and bulk-fetches the SLI status of each page's SLOs.
# "content_tree": walks the content library folder tree from the personal folder down.
PaginationStyle = Literal["token", "offset", "single", "search_job", "slo_sli", "content_tree"]

# First sync of the logs table reaches back this far. Log volume through the Search Job API is
# expensive (one async job per time window), so this is deliberately shorter than typical retention.
DEFAULT_LOGS_LOOKBACK_DAYS = 7


@dataclass(frozen=False)
class SumoLogicEndpointConfig:
    name: str
    path: str
    # Key in the response body holding the list of records. ``None`` means the body itself is the list.
    data_key: Optional[str] = None
    # Key in the response body holding the continuation token of a "token" endpoint.
    next_token_key: str = "next"
    # "POST" token endpoints take `limit` and the `next` token in a JSON body instead of the query string.
    method: Literal["GET", "POST"] = "GET"
    pagination: PaginationStyle = "token"
    page_size: int = 100
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    # Each record is nested under this key (e.g. monitors search returns {"item": {...}, "path": ...});
    # the record is lifted to the root and the remaining sibling keys are kept alongside it.
    nest_key: Optional[str] = None
    # Extra query params sent on every request (e.g. the monitors search query).
    extra_params: dict[str, str] = field(default_factory=dict)
    # Fan out over every collector, fetching this endpoint per collector id. When True, ``path`` is a
    # template with a ``{collector_id}`` placeholder.
    fan_out_over_collectors: bool = False
    # Stable, immutable datetime field used for partitioning (never a last-modified field).
    partition_key: Optional[str] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Top-level keys stripped from every record before it's yielded. Used to drop credential-bearing
    # fields (e.g. webhook URLs and auth headers) that a warehouse reader must never see.
    redact_fields: frozenset[str] = frozenset()
    # Keys stripped wherever they appear in the record tree (any depth), for credential-bearing
    # fields that live below the top level — e.g. monitor notification payload overrides nested
    # under the `notifications` list.
    redact_nested_fields: frozenset[str] = frozenset()


# Endpoint catalog. The headline stream is `logs` via the async Search Job API (the only Sumo Logic
# API that exports log data, and the only one with a genuine server-side time filter — hence the only
# incremental table). The management APIs are plain paginated GETs with no server-side timestamp
# filter, so they ship as full refresh.
#
# Endpoint paths and pagination follow the official API docs (https://api.sumologic.com/docs/).
# Sumo Logic returns 401 before routing, so unauthenticated probes can't confirm paths — the catalog
# is doc-verified only.
SUMO_LOGIC_ENDPOINTS: dict[str, SumoLogicEndpointConfig] = {
    "logs": SumoLogicEndpointConfig(
        name="logs",
        path="/v1/search/jobs",
        pagination="search_job",
        # Search Job message pages max out at 10,000 messages per fetch.
        page_size=10_000,
        # `_messageid` is documented as a unique message identifier; `_messagetime` is included
        # defensively so the key stays unique even if message ids ever repeat across sources.
        primary_keys=["_messageid", "_messagetime"],
        partition_key="message_time",
        incremental_fields=[
            {
                "label": "message_time",
                "type": IncrementalFieldType.DateTime,
                "field": "message_time",
                "field_type": IncrementalFieldType.DateTime,
            }
        ],
    ),
    "users": SumoLogicEndpointConfig(name="users", path="/v1/users", data_key="data"),
    "roles": SumoLogicEndpointConfig(name="roles", path="/v1/roles", data_key="data"),
    "collectors": SumoLogicEndpointConfig(
        name="collectors",
        path="/v1/collectors",
        data_key="collectors",
        pagination="offset",
    ),
    "collector_sources": SumoLogicEndpointConfig(
        name="collector_sources",
        path="/v1/collectors/{collector_id}/sources",
        data_key="sources",
        pagination="offset",  # applies to the parent collectors listing; the sources call is unpaginated
        # Source ids are only unique within their collector, so the parent id is part of the key.
        primary_keys=["collector_id", "id"],
        fan_out_over_collectors=True,
        # HTTP-source records carry a generated `url` that is itself a bearer credential for log
        # ingestion — anyone with it can inject arbitrary logs into the account. Drop it so a
        # warehouse reader sees the source metadata (id, name, type) without the ingestion secret.
        redact_fields=frozenset({"url"}),
    ),
    "dashboards": SumoLogicEndpointConfig(name="dashboards", path="/v2/dashboards", data_key="dashboards"),
    "monitors": SumoLogicEndpointConfig(
        name="monitors",
        path="/v1/monitors/search",
        pagination="offset",
        nest_key="item",
        extra_params={"query": "type:monitor"},
        # A monitor's `notifications` embed destination secrets in `payloadOverride` /
        # `resolutionPayloadOverride` (nested below the top level). Drop them wherever they appear
        # so a warehouse reader sees the monitor and its notification routing without the secrets.
        redact_nested_fields=frozenset({"payloadOverride", "resolutionPayloadOverride"}),
    ),
    "partitions": SumoLogicEndpointConfig(name="partitions", path="/v1/partitions", data_key="data"),
    "ingest_budgets": SumoLogicEndpointConfig(name="ingest_budgets", path="/v1/ingestBudgets", data_key="data"),
    "connections": SumoLogicEndpointConfig(
        name="connections",
        path="/v1/connections",
        data_key="data",
        # A connection definition embeds the outbound webhook secret: the destination URL carries
        # the auth token for Slack/PagerDuty-style webhooks, and the header fields can carry an
        # Authorization credential. Drop them so a warehouse reader sees that a connection exists
        # (name, type, description) without the credentials needed to forge notifications through it.
        redact_fields=frozenset({"url", "headers", "customHeaders", "defaultPayload"}),
    ),
    "field_extraction_rules": SumoLogicEndpointConfig(
        name="field_extraction_rules", path="/v1/extractionRules", data_key="data"
    ),
    "scheduled_views": SumoLogicEndpointConfig(name="scheduled_views", path="/v1/scheduledViews", data_key="data"),
    "slos": SumoLogicEndpointConfig(
        name="slos",
        path="/v1/slos/search",
        pagination="offset",
        nest_key="item",
        extra_params={"query": "type:slo"},
    ),
    "slo_sli_statuses": SumoLogicEndpointConfig(
        name="slo_sli_statuses",
        path="/v1/slos/sli",
        pagination="slo_sli",
        primary_keys=["slo_id"],
    ),
    "fields": SumoLogicEndpointConfig(
        name="fields",
        path="/v1/fields",
        data_key="data",
        pagination="single",
        primary_keys=["fieldId"],
    ),
    "muting_schedules": SumoLogicEndpointConfig(
        name="muting_schedules",
        path="/v1/mutingSchedules/search",
        pagination="offset",
        nest_key="item",
        extra_params={"query": "type:mutingschedule"},
    ),
    "content_folders": SumoLogicEndpointConfig(
        name="content_folders",
        path="/v2/content/folders/{folder_id}",
        pagination="content_tree",
    ),
    "log_searches": SumoLogicEndpointConfig(
        name="log_searches",
        path="/v1/logSearches",
        data_key="logSearches",
        next_token_key="token",
        # A webhook notification on a scheduled search carries a `payload` override that can embed
        # the destination's credentials, as the monitor payload overrides do.
        redact_nested_fields=frozenset({"payload"}),
    ),
    "metrics_searches": SumoLogicEndpointConfig(
        name="metrics_searches",
        path="/v2/metricsSearches",
        data_key="metricsSearches",
        # The default mode lists only the searches the key's user created.
        extra_params={"mode": "allViewableByUser"},
    ),
    "ot_collectors": SumoLogicEndpointConfig(
        name="ot_collectors",
        path="/v1/otCollectors",
        data_key="data",
        method="POST",
        # The base64 effective configuration YAML of a remotely managed collector can hold exporter
        # credentials.
        redact_fields=frozenset({"effectiveConfig"}),
    ),
    "health_events": SumoLogicEndpointConfig(
        name="health_events",
        path="/v1/healthEvents",
        data_key="data",
        primary_keys=["eventId"],
    ),
    "budgets": SumoLogicEndpointConfig(name="budgets", path="/v1/budgets", data_key="data"),
    "budget_usages": SumoLogicEndpointConfig(
        name="budget_usages",
        path="/v1/budgets/usage",
        data_key="data",
        primary_keys=["budgetId"],
    ),
    "parsers": SumoLogicEndpointConfig(
        name="parsers",
        path="/v1/parsers/search",
        pagination="offset",
        nest_key="item",
        extra_params={"query": "type:parser"},
    ),
    "macros": SumoLogicEndpointConfig(name="macros", path="/v2/macros", data_key="data"),
}

ENDPOINTS = tuple(SUMO_LOGIC_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in SUMO_LOGIC_ENDPOINTS.items()
}
