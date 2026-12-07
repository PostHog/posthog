from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    frozen,
)

# xMatters caps `limit` at 1000; using the max reduces round-trips.
PAGE_SIZE = 1000

# The default is 3 recipients per shift; 100 is the documented maximum, and the summary has no paging.
ON_CALL_SUMMARY_RECIPIENTS_PER_SHIFT = 100


@frozen
class XmattersChainedFanoutConfig:
    # A fan-out endpoint in this catalog; its own parent is the root of the chain.
    parent_name: str
    # Child path param -> field of the parent row that binds it.
    resolve_fields: dict[str, str]
    include_from_parent: list[str]
    parent_field_renames: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class XmattersEndpointConfig:
    name: str
    path: str  # Path under the API base URL, e.g. "/events"
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    partition_key: Optional[str] = None  # Stable datetime field used to partition (never a mutable field)
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # True only when the endpoint exposes a server-side time-window filter (`from`) on the
    # created timestamp AND accepts a `sortBy`/`sortOrder` ordering we control. Both are
    # required for safe incremental sync: the filter bounds the window and the ascending
    # sort guarantees a stable watermark. Reference/config endpoints stay full-refresh.
    supports_from: bool = False
    # The `sortBy` value that orders rows by the same timestamp `from` filters on.
    sort_by: Optional[str] = None
    # Set for per-parent endpoints; the parent is another endpoint in this catalog.
    fanout: Optional[DependentEndpointConfig] = None
    # Set for endpoints two levels below a top-level listing (groups -> shifts -> members).
    chained_fanout: Optional[XmattersChainedFanoutConfig] = None
    # False for endpoints that return a bare JSON array with no pagination.
    paginated: bool = True
    # False when the list has no stable order, so a saved offset can point past unread rows.
    resumable: bool = True
    default_incremental_field: Optional[str] = None
    page_size: int = PAGE_SIZE


_CREATED_INCREMENTAL: list[IncrementalField] = [
    {
        "label": "created",
        "type": IncrementalFieldType.DateTime,
        "field": "created",
        "field_type": IncrementalFieldType.DateTime,
    },
]


_RECEIVED_INCREMENTAL: list[IncrementalField] = [
    {
        "label": "received",
        "type": IncrementalFieldType.DateTime,
        "field": "received",
        "field_type": IncrementalFieldType.DateTime,
    },
]


# Sent explicitly so the audit table does not depend on the API's default set of types.
AUDIT_TYPES = (
    "EVENT_ANNOTATED",
    "EVENT_CREATED",
    "EVENT_SUSPENDED",
    "EVENT_RESUMED",
    "EVENT_COMPLETED",
    "EVENT_TERMINATED",
    "RESPONSE_RECEIVED",
)


# Every list response is wrapped in a `data` array with `count`, `total`, and `links`.
XMATTERS_ENDPOINTS: dict[str, XmattersEndpointConfig] = {
    "events": XmattersEndpointConfig(
        name="events",
        path="/events",
        partition_key="created",
        incremental_fields=_CREATED_INCREMENTAL,
        # `/events` accepts `from`/`to` (ISO 8601) that filter by the event's created time and a
        # `sortBy=START_TIME&sortOrder=ASCENDING` ordering we control, so incremental sync is safe.
        # Note this picks up newly *created* events only — status changes to events created before
        # the cursor are not re-fetched (xMatters filters on created time, not an updated cursor).
        supports_from=True,
        sort_by="START_TIME",
    ),
    "people": XmattersEndpointConfig(
        name="people",
        path="/people",
    ),
    "groups": XmattersEndpointConfig(
        name="groups",
        path="/groups",
    ),
    "devices": XmattersEndpointConfig(
        name="devices",
        path="/devices",
    ),
    "sites": XmattersEndpointConfig(
        name="sites",
        path="/sites",
    ),
    "roles": XmattersEndpointConfig(
        name="roles",
        path="/roles",
    ),
    "dynamic_teams": XmattersEndpointConfig(
        name="dynamic_teams",
        path="/dynamic-teams",
    ),
    "plans": XmattersEndpointConfig(
        name="plans",
        path="/plans",
    ),
    "subscriptions": XmattersEndpointConfig(
        name="subscriptions",
        path="/subscriptions",
    ),
    "services": XmattersEndpointConfig(
        name="services",
        path="/services",
    ),
    "signals": XmattersEndpointConfig(
        name="signals",
        path="/signals",
        partition_key="received",
        incremental_fields=_RECEIVED_INCREMENTAL,
        # `from` keeps signals received at or after the cursor, and RECEIVED is a documented sort.
        supports_from=True,
        sort_by="RECEIVED",
    ),
    "incidents": XmattersEndpointConfig(
        name="incidents",
        path="/incidents",
        # `from` filters on createdAt, but the sort order is undocumented and incidents change
        # status after creation, so this stays full refresh.
        partition_key="createdAt",
    ),
    "audits": XmattersEndpointConfig(
        name="audits",
        # /audits only answers for one event at a time, so it fans out over /events.
        path="/audits?eventId={event_id}",
        primary_keys=["event_id", "id"],
        partition_key="at",
        fanout=DependentEndpointConfig(
            parent_name="events",
            resolve_param="event_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "event_id"},
            parent_params={"sortBy": "START_TIME", "sortOrder": "ASCENDING"},
            child_params={"auditType": ",".join(AUDIT_TYPES), "sortOrder": "ASCENDING"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "group_members": XmattersEndpointConfig(
        name="group_members",
        path="/groups/{group_id}/members",
        primary_keys=["group_id", "member_id"],
        fanout=DependentEndpointConfig(
            parent_name="groups",
            resolve_param="group_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "group_id"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "group_shifts": XmattersEndpointConfig(
        name="group_shifts",
        path="/groups/{group_id}/shifts",
        primary_keys=["group_id", "id"],
        partition_key="created",
        fanout=DependentEndpointConfig(
            parent_name="groups",
            resolve_param="group_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "group_id"},
            # Only On-Call groups have shifts.
            parent_params={"groupType": "ON_CALL"},
            child_params={"embed": "rotation"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "user_deliveries": XmattersEndpointConfig(
        name="user_deliveries",
        # One row per notified person per event. The endpoint reads historical data only, so the
        # transport adds the required `at` timestamp per sync.
        path="/events/{event_id}/user-deliveries",
        primary_keys=["event_id", "person_id"],
        fanout=DependentEndpointConfig(
            parent_name="events",
            resolve_param="event_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "event_id"},
            parent_params={"sortBy": "START_TIME", "sortOrder": "ASCENDING"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "on_call": XmattersEndpointConfig(
        name="on_call",
        # With no timeframe, /on-call returns the shift occurrences that are on call right now.
        path="/on-call?groups={group_id}",
        primary_keys=["group_id", "shift_id", "start"],
        fanout=DependentEndpointConfig(
            parent_name="groups",
            resolve_param="group_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "group_id"},
            parent_params={"groupType": "ON_CALL"},
            # The default is 3 members per shift; 100 is the documented maximum.
            child_params={"membersPerShift": 100},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "on_call_summary": XmattersEndpointConfig(
        name="on_call_summary",
        # Returns a bare array of each shift's active members in escalation order, with no paging.
        path="/on-call-summary?groups={group_id}",
        primary_keys=["group_id", "shift_id", "recipient_id", "escalationLevel"],
        paginated=False,
        fanout=DependentEndpointConfig(
            parent_name="groups",
            resolve_param="group_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "group_id"},
            parent_params={"groupType": "ON_CALL"},
            child_params={"recipientsPerShift": ON_CALL_SUMMARY_RECIPIENTS_PER_SHIFT},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "shift_members": XmattersEndpointConfig(
        name="shift_members",
        path="/groups/{group_id}/shifts/{shift_id}/members",
        primary_keys=["group_id", "shift_id", "recipient_id"],
        chained_fanout=XmattersChainedFanoutConfig(
            parent_name="group_shifts",
            resolve_fields={"group_id": "group_id", "shift_id": "id"},
            include_from_parent=["id", "group_id"],
            parent_field_renames={"id": "shift_id", "group_id": "group_id"},
        ),
    ),
    "forms": XmattersEndpointConfig(
        name="forms",
        path="/forms",
        # No documented sort, so a saved offset can skip forms that moved across a page boundary.
        resumable=False,
    ),
    "changes": XmattersEndpointConfig(
        name="changes",
        # `/changes` documents no time filter or sort, so it stays full refresh. Change records
        # cannot be edited after creation, so `changedAt` is a stable partition key.
        path="/changes",
        partition_key="changedAt",
        # With no documented sort, records added after an offset was saved shift every later page,
        # so a resume up to a day later would skip them. Records added during one run can still
        # shift pages; the API offers no way to pin the order.
        resumable=False,
    ),
}

ENDPOINTS = tuple(XMATTERS_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in XMATTERS_ENDPOINTS.items() if config.incremental_fields
}
