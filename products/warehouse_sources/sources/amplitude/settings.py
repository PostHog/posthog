from dataclasses import field
from enum import StrEnum

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

# Amplitude exposes regional deployments. The project's API key + secret key authenticate
# against a single project that lives in one region, so the host is chosen by the `region`
# form field rather than by a user-supplied URL (no SSRF surface — the set is fixed).
AMPLITUDE_HOSTS: dict[str, str] = {
    "us": "https://amplitude.com",
    "eu": "https://analytics.eu.amplitude.com",
}
# The Lookup Table API (v2) and the Experiment Management API live on their own hosts.
AMPLITUDE_DATA_API_HOSTS: dict[str, str] = {
    "us": "https://data-api.amplitude.com",
    "eu": "https://data-api.eu.amplitude.com",
}
AMPLITUDE_EXPERIMENT_HOSTS: dict[str, str] = {
    "us": "https://experiment.amplitude.com",
    "eu": "https://experiment.eu.amplitude.com",
}

# The Experiment Management API caps `limit` at 1000.
EXPERIMENT_PAGE_SIZE = 1000

# The Export API enforces a ~2 hour ingestion latency (events uploaded in the last couple of
# hours may not be queryable yet) and rejects windows longer than 365 days. We page through
# history one day at a time using the hour-granular `start`/`end` params (YYYYMMDDTHH).
EVENTS_EXPORT_LATENCY_HOURS = 2
EVENTS_EXPORT_WINDOW_HOURS = 24
# Bound the first sync to a recent window so an initial backfill of a high-volume project does
# not attempt to pull years of raw events in one run. Subsequent incremental syncs only fetch
# windows newer than the stored cursor.
EVENTS_DEFAULT_LOOKBACK_DAYS = 30

EVENTS_ENDPOINT = "events"
COHORTS_ENDPOINT = "cohorts"
ANNOTATIONS_ENDPOINT = "annotations"
EVENT_TYPES_ENDPOINT = "event_types"
EVENT_PROPERTIES_ENDPOINT = "event_properties"
USER_PROPERTIES_ENDPOINT = "user_properties"
EVENT_CATEGORIES_ENDPOINT = "event_categories"
GROUP_PROPERTIES_ENDPOINT = "group_properties"
RETENTION_ENDPOINT = "retention"
COMPOSITION_ENDPOINT = "composition"
REVENUE_LTV_ENDPOINT = "revenue_ltv"
LOOKUP_TABLES_ENDPOINT = "lookup_tables"
EXPERIMENTS_ENDPOINT = "experiments"
FLAGS_ENDPOINT = "flags"
DEPLOYMENTS_ENDPOINT = "deployments"
HOLDOUTS_ENDPOINT = "holdouts"
USER_COUNTS_ENDPOINT = "user_counts"
AVERAGE_SESSION_LENGTH_ENDPOINT = "average_session_length"

TAXONOMY_EVENT_PATH = "/api/2/taxonomy/event"

# Dashboard REST charts are computed over a date range we pick, and their values keep changing
# until a cohort matures (retention days, LTV r1d..r90d), so these tables are a full refresh of a
# trailing window. Queries that run at the same time may cost 1,000 in total, and retention costs
# 8 per day, so the window must stay under 125 days.
DASHBOARD_LOOKBACK_DAYS = 90

# The default retention chart: new users, returning with any event.
RETENTION_START_EVENT = "_new"
RETENTION_RETURN_EVENT = "_all"

# The built-in properties the composition endpoint documents for `p`. Custom `gp:` properties are
# per project and have no list call, so they are not queried.
COMPOSITION_PROPERTIES = (
    "version",
    "country",
    "city",
    "region",
    "DMA",
    "language",
    "platform",
    "os",
    "device",
    "start_version",
    "paying",
)

# The `m` values of the revenue LTV endpoint.
REVENUE_LTV_METRICS: dict[int, str] = {
    0: "arpu",
    1: "arppu",
    2: "total_revenue",
    3: "paying_users",
}

# The `m` values of the active and new user counts endpoint.
USER_COUNT_METRICS = ("active", "new")


class AmplitudeApi(StrEnum):
    # Project API key + secret key, HTTP Basic auth.
    ANALYTICS = "analytics"
    DATA = "data"
    # The separate Management API key, Bearer auth.
    EXPERIMENT_MANAGEMENT = "experiment_management"


@frozen
class AmplitudeFanoutConfig:
    parent_path: str
    parent_data_selector: str
    # Stamped onto every child row, so the composite primary key is never half null.
    join_field: str


@frozen
class AmplitudeEndpointConfig:
    name: str
    path: str
    primary_keys: list[str]
    # The Export API (events) returns a zip of gzipped JSON archives rather than a JSON body,
    # so it has no data selector. The Dashboard REST endpoints wrap their list in a JSON key.
    is_export: bool = False
    data_selector: str | None = None
    supports_incremental: bool = False
    supports_append: bool = False
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Must be a STABLE datetime field (never `updated_at`/`last_seen`) so partitions don't
    # rewrite on every sync.
    partition_key: str | None = None
    # Set when the endpoint only lists rows for one parent at a time.
    fanout: AmplitudeFanoutConfig | None = None
    api: AmplitudeApi = AmplitudeApi.ANALYTICS
    params: dict[str, str] = field(default_factory=dict)
    # Fields dropped from every row before it is yielded.
    excluded_fields: tuple[str, ...] = ()

    @property
    def requires_management_api_key(self) -> bool:
        return self.api == AmplitudeApi.EXPERIMENT_MANAGEMENT


AMPLITUDE_ENDPOINTS: dict[str, AmplitudeEndpointConfig] = {
    EVENTS_ENDPOINT: AmplitudeEndpointConfig(
        name=EVENTS_ENDPOINT,
        path="/api/2/export",
        primary_keys=["uuid"],
        is_export=True,
        supports_incremental=True,
        supports_append=True,
        # The Export API filters on server upload time, so that is the only correct cursor —
        # an event's `event_time` can be backdated by offline/late clients, but the window we
        # ask for is bounded by when Amplitude received the event.
        incremental_fields=[
            {
                "label": "server_upload_time",
                "type": IncrementalFieldType.DateTime,
                "field": "server_upload_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
        partition_key="event_time",
    ),
    COHORTS_ENDPOINT: AmplitudeEndpointConfig(
        name=COHORTS_ENDPOINT,
        path="/api/3/cohorts",
        primary_keys=["id"],
        data_selector="cohorts",
    ),
    ANNOTATIONS_ENDPOINT: AmplitudeEndpointConfig(
        name=ANNOTATIONS_ENDPOINT,
        path="/api/2/annotations",
        primary_keys=["id"],
        data_selector="data",
    ),
    # Taxonomy API lookups. None expose a timestamp filter or a cursor, so all are full refresh.
    EVENT_TYPES_ENDPOINT: AmplitudeEndpointConfig(
        name=EVENT_TYPES_ENDPOINT,
        path=TAXONOMY_EVENT_PATH,
        primary_keys=["event_type"],
        data_selector="data",
    ),
    EVENT_PROPERTIES_ENDPOINT: AmplitudeEndpointConfig(
        name=EVENT_PROPERTIES_ENDPOINT,
        path="/api/2/taxonomy/event-property",
        # A property name is only unique within its event type, so the event type is part of the key.
        primary_keys=["event_type", "event_property"],
        data_selector="data",
        fanout=AmplitudeFanoutConfig(
            parent_path=TAXONOMY_EVENT_PATH,
            parent_data_selector="data",
            join_field="event_type",
        ),
    ),
    USER_PROPERTIES_ENDPOINT: AmplitudeEndpointConfig(
        name=USER_PROPERTIES_ENDPOINT,
        path="/api/2/taxonomy/user-property",
        primary_keys=["user_property"],
        data_selector="data",
    ),
    EVENT_CATEGORIES_ENDPOINT: AmplitudeEndpointConfig(
        name=EVENT_CATEGORIES_ENDPOINT,
        path="/api/2/taxonomy/category",
        primary_keys=["id"],
        data_selector="data",
    ),
    # Without `group_type` Amplitude returns the shared group properties of the tracking plan,
    # where each name is unique. Per-group-type overrides are not listed.
    GROUP_PROPERTIES_ENDPOINT: AmplitudeEndpointConfig(
        name=GROUP_PROPERTIES_ENDPOINT,
        path="/api/2/taxonomy/group-property",
        primary_keys=["group_property"],
        data_selector="data",
    ),
    # Dashboard REST charts, all full refresh over DASHBOARD_LOOKBACK_DAYS.
    RETENTION_ENDPOINT: AmplitudeEndpointConfig(
        name=RETENTION_ENDPOINT,
        path="/api/2/retention",
        primary_keys=["date", "day"],
        data_selector="data",
    ),
    COMPOSITION_ENDPOINT: AmplitudeEndpointConfig(
        name=COMPOSITION_ENDPOINT,
        path="/api/2/composition",
        primary_keys=["property", "value"],
        data_selector="data",
    ),
    REVENUE_LTV_ENDPOINT: AmplitudeEndpointConfig(
        name=REVENUE_LTV_ENDPOINT,
        path="/api/2/revenue/ltv",
        primary_keys=["date", "metric"],
        data_selector="data",
    ),
    USER_COUNTS_ENDPOINT: AmplitudeEndpointConfig(
        name=USER_COUNTS_ENDPOINT,
        path="/api/2/users",
        primary_keys=["date", "metric"],
        data_selector="data",
    ),
    AVERAGE_SESSION_LENGTH_ENDPOINT: AmplitudeEndpointConfig(
        name=AVERAGE_SESSION_LENGTH_ENDPOINT,
        path="/api/2/sessions/average",
        primary_keys=["date"],
        data_selector="data",
    ),
    # Lookup Table API 2 returns a bare list of table definitions, with no paging.
    LOOKUP_TABLES_ENDPOINT: AmplitudeEndpointConfig(
        name=LOOKUP_TABLES_ENDPOINT,
        path="/api/3/lookup_table",
        primary_keys=["name"],
        api=AmplitudeApi.DATA,
    ),
    # Experiment Management API lists, paged with `cursor`/`nextCursor` and ordered newest first.
    # None has a timestamp filter, so all are full refresh.
    EXPERIMENTS_ENDPOINT: AmplitudeEndpointConfig(
        name=EXPERIMENTS_ENDPOINT,
        path="/api/1/experiments",
        primary_keys=["id"],
        data_selector="experiments",
        api=AmplitudeApi.EXPERIMENT_MANAGEMENT,
        params={"includeArchived": "true"},
    ),
    FLAGS_ENDPOINT: AmplitudeEndpointConfig(
        name=FLAGS_ENDPOINT,
        path="/api/1/flags",
        primary_keys=["id"],
        data_selector="flags",
        api=AmplitudeApi.EXPERIMENT_MANAGEMENT,
        params={"includeArchived": "true"},
    ),
    DEPLOYMENTS_ENDPOINT: AmplitudeEndpointConfig(
        name=DEPLOYMENTS_ENDPOINT,
        path="/api/1/deployments",
        primary_keys=["id"],
        data_selector="deployments",
        api=AmplitudeApi.EXPERIMENT_MANAGEMENT,
        # `key` is the deployment key that SDKs use to fetch variants. A server deployment key is a
        # secret, so it is not copied into the warehouse.
        excluded_fields=("key",),
    ),
    HOLDOUTS_ENDPOINT: AmplitudeEndpointConfig(
        name=HOLDOUTS_ENDPOINT,
        path="/api/1/holdouts",
        primary_keys=["id"],
        data_selector="holdouts",
        api=AmplitudeApi.EXPERIMENT_MANAGEMENT,
    ),
}

ENDPOINTS = tuple(AMPLITUDE_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in AMPLITUDE_ENDPOINTS.items()
}
