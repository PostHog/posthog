from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, IncrementalFieldType

PAGE_SIZE = 100

# Binding values derived from a fan-out parent's `uri` (see `_with_parent_lookup_fields`), because
# no Calendly resource carries its own UUID or an escaped copy of its URI.
PARENT_UUID_FIELD = "_uuid"
PARENT_URI_PARAM_FIELD = "_uri_param"
# Percent-encoded URI of the user embedded in an organization membership row.
PARENT_USER_URI_PARAM_FIELD = "_user_uri_param"

# Filled with the token's organization UUID, for endpoints that take the organization in the path.
ORGANIZATION_UUID_PLACEHOLDER = "{organization_uuid}"


@dataclass(frozen=True)
class CalendlyEndpointConfig:
    name: str
    path: str
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Query param used to scope the request to the user's organization. Every Calendly v2
    # list endpoint we sync requires this (an `organization` URI).
    scope_param: Optional[str] = "organization"
    # Stable field used for datetime partitioning. Never use `updated_at` (it changes).
    partition_key: Optional[str] = "created_at"
    # Server-side time filter param, only set where the API genuinely filters (see settings below).
    incremental_filter_param: Optional[str] = None
    # Sort value passed to keep pagination ordering stable/monotonic.
    sort: Optional[str] = None
    # Set when the endpoint is scoped to one parent resource and has to be fanned out over it.
    fanout: Optional[DependentEndpointConfig] = None
    # Read by the shared fan-out helper for the `count` param and the incremental cursor.
    page_size: int = PAGE_SIZE
    default_incremental_field: Optional[str] = None
    primary_keys: list[str] = field(default_factory=lambda: ["uri"])
    # Set on a fan-out child that returns one object under `resource` rather than a paginated
    # `collection`, so the child request carries no `count` param and reads no `next_page`.
    single_resource: bool = False
    # Set on a fan-out child that returns all its rows in one unpaginated `collection`, so the
    # child request carries no `count` param and reads no `next_page`.
    single_page: bool = False


CALENDLY_ENDPOINTS: dict[str, CalendlyEndpointConfig] = {
    "event_types": CalendlyEndpointConfig(
        name="event_types",
        path="/event_types",
    ),
    # The only endpoint with a real server-side timestamp filter (`min_start_time`). It filters on
    # `start_time` (the scheduled meeting time), so incremental syncs advance on `start_time`, not on
    # created/updated. Late-created events with a `start_time` below the watermark can be missed; the
    # merge dedupes on `uri` for everything re-fetched. Partitioning stays on the stable `created_at`.
    "scheduled_events": CalendlyEndpointConfig(
        name="scheduled_events",
        path="/scheduled_events",
        incremental_filter_param="min_start_time",
        sort="start_time:asc",
        default_incremental_field="start_time",
        incremental_fields=[
            {
                "label": "start_time",
                "type": IncrementalFieldType.DateTime,
                "field": "start_time",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    # Fanned out over `scheduled_events`: the invitee is the person who booked the meeting, with
    # their answers, tracking and cancellation. The endpoint takes no organization param and no
    # server-side time filter, so every sync re-reads each event's invitees and merges on `uri`.
    "invitees": CalendlyEndpointConfig(
        name="invitees",
        path="/scheduled_events/{uuid}/invitees",
        scope_param=None,
        sort="created_at:asc",
        fanout=DependentEndpointConfig(
            parent_name="scheduled_events",
            resolve_param="uuid",
            resolve_field=PARENT_UUID_FIELD,
            # The invitee row already carries `event`, the parent's URI — nothing to copy down.
            include_from_parent=[],
        ),
    ),
    "groups": CalendlyEndpointConfig(
        name="groups",
        path="/groups",
    ),
    "organization_memberships": CalendlyEndpointConfig(
        name="organization_memberships",
        path="/organization_memberships",
    ),
    "routing_forms": CalendlyEndpointConfig(
        name="routing_forms",
        path="/routing_forms",
    ),
    # Fanned out over `routing_forms`. The parent URI rides in a query param rather than the path,
    # which the fan-out helper only binds through a `{placeholder}`, hence the query in `path`.
    "routing_form_submissions": CalendlyEndpointConfig(
        name="routing_form_submissions",
        path="/routing_form_submissions?form={form}",
        scope_param=None,
        sort="created_at:asc",
        fanout=DependentEndpointConfig(
            parent_name="routing_forms",
            resolve_param="form",
            resolve_field=PARENT_URI_PARAM_FIELD,
            # The submission row already carries `routing_form`, the parent's URI.
            include_from_parent=[],
        ),
    ),
    # Calendly calls these event type hosts; the path is `/event_type_memberships`. Fanned out over
    # `event_types`, and the only list endpoint here that accepts no `sort` param.
    "event_type_memberships": CalendlyEndpointConfig(
        name="event_type_memberships",
        path="/event_type_memberships?event_type={event_type}",
        scope_param=None,
        fanout=DependentEndpointConfig(
            parent_name="event_types",
            resolve_param="event_type",
            resolve_field=PARENT_URI_PARAM_FIELD,
            # The membership row embeds the whole parent event type object.
            include_from_parent=[],
        ),
    ),
    # Account-scoped: `/contacts` takes no `organization` param, unlike every other table here.
    "contacts": CalendlyEndpointConfig(
        name="contacts",
        path="/contacts",
        scope_param=None,
        sort="created_at:asc",
    ),
    "group_relationships": CalendlyEndpointConfig(
        name="group_relationships",
        path="/group_relationships",
    ),
    # Needs an Enterprise plan. Entries are immutable and carry no `created_at`, so they partition
    # and advance on `occurred_at`, which `min_occurred_at` filters on server-side.
    "activity_log_entries": CalendlyEndpointConfig(
        name="activity_log_entries",
        path="/activity_log_entries",
        partition_key="occurred_at",
        incremental_filter_param="min_occurred_at",
        sort="occurred_at:asc",
        default_incremental_field="occurred_at",
        incremental_fields=[
            {
                "label": "occurred_at",
                "type": IncrementalFieldType.DateTime,
                "field": "occurred_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    # Needs an Enterprise plan. The rows carry no `uri` or other id, so the key combines the
    # fields that tell two messages apart. The endpoint accepts `min_created_at` but no `sort`,
    # and its order is undocumented, so it stays full refresh.
    "outgoing_communications": CalendlyEndpointConfig(
        name="outgoing_communications",
        path="/outgoing_communications",
        primary_keys=["type", "to", "event_uri", "created_at"],
    ),
    # Account-scoped like `/contacts`. The API returns only recaps whose status is `available`
    # unless a `status` is passed, which is the set that has a transcript.
    "meeting_recaps": CalendlyEndpointConfig(
        name="meeting_recaps",
        path="/meeting_recaps",
        scope_param=None,
    ),
    # Fanned out over `meeting_recaps`, one transcript per recap. A transcript has no timestamp
    # to partition on, so it carries the recap URI instead for the join back.
    "meeting_recap_transcripts": CalendlyEndpointConfig(
        name="meeting_recap_transcripts",
        path="/meeting_recaps/{uuid}/transcript",
        scope_param=None,
        partition_key=None,
        single_resource=True,
        fanout=DependentEndpointConfig(
            parent_name="meeting_recaps",
            resolve_param="uuid",
            resolve_field=PARENT_UUID_FIELD,
            include_from_parent=["uri"],
            parent_field_renames={"uri": "meeting_recap"},
            # Calendly can list a recap before its transcript is ready; skip it until then.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    # Fanned out over `organization_memberships`, one request per member. The endpoint returns every
    # schedule of the user in one unpaginated `collection`, takes no `sort`, and its rows carry no
    # timestamp to partition on. Each row carries `user`, so nothing is copied down from the parent.
    "user_availability_schedules": CalendlyEndpointConfig(
        name="user_availability_schedules",
        path="/user_availability_schedules?user={user}",
        scope_param=None,
        partition_key=None,
        single_page=True,
        fanout=DependentEndpointConfig(
            parent_name="organization_memberships",
            resolve_param="user",
            resolve_field=PARENT_USER_URI_PARAM_FIELD,
            include_from_parent=[],
        ),
    ),
    # The organization is a path segment here rather than the `organization` query param. The
    # endpoint has no server-side time filter, so it stays full refresh.
    "organization_invitations": CalendlyEndpointConfig(
        name="organization_invitations",
        path=f"/organizations/{ORGANIZATION_UUID_PLACEHOLDER}/invitations",
        scope_param=None,
        sort="created_at:asc",
    ),
}

ENDPOINTS = tuple(CALENDLY_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in CALENDLY_ENDPOINTS.items()
}

# Calendly only emits webhooks for invitee lifecycle and routing form submissions. The invitee
# payloads embed the whole `scheduled_event` object under the same field names the REST list
# endpoint returns, so those deliveries can merge straight into `scheduled_events`. Nothing else
# we sync has a matching event: there is no event type for event types, groups or memberships,
# and `routing_form_submission.created` carries a submission rather than the form we sync.
CALENDLY_WEBHOOK_EVENTS = ("invitee.created", "invitee.canceled")

# Key the hog template routes on, not a Calendly event name: both subscribed events map to the
# one table, so the template routes on the resource it found in the payload rather than on
# `body.event`.
WEBHOOK_RESOURCE_MAP: dict[str, str] = {"scheduled_events": "scheduled_event"}

WEBHOOK_SCHEMA_NAMES = tuple(WEBHOOK_RESOURCE_MAP)
