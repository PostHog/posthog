from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import (
    DependentEndpointConfig,
    IncrementalField,
    IncrementalFieldType,
    PartitionFormat,
    SortMode,
)

# Page size the fan-out helper reads for an endpoint that declares no ``limit`` of its own.
# Front's documented maximum.
DEFAULT_PAGE_SIZE = 100


@dataclass(frozen=True)
class FrontEndpointConfig:
    name: str
    path: str
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Stable creation-time field to partition by (never a mutable field like updated_at).
    # Front timestamps are Unix epoch seconds (e.g. 1453770984.123), partitioned as datetime.
    partition_key: Optional[str] = None
    partition_format: PartitionFormat = "month"
    supports_incremental: bool = False
    # Per-page size. ``None`` means don't send a ``limit`` param (endpoint takes no query params).
    limit: Optional[int] = None
    sort_by: Optional[str] = None
    sort_order: Optional[str] = None  # "asc" / "desc"
    # ``q`` sub-property used as the server-side "after" time filter (e.g. "after" -> q[after]).
    # Only set where Front documents a genuine server-side timestamp filter.
    incremental_query_property: Optional[str] = None
    # Bound the first incremental sync to the last N days (None = full history).
    default_lookback_days: Optional[int] = None
    # Order rows actually arrive in, which is not always the order we ask for: some endpoints
    # take no sort param and Front fixes the order itself.
    sort_mode: SortMode = "asc"
    # Set when the endpoint hangs off a parent resource and has to be fanned out from it.
    fanout: Optional[DependentEndpointConfig] = None

    @property
    def page_size(self) -> int:
        return self.limit if self.limit is not None else DEFAULT_PAGE_SIZE

    @property
    def default_incremental_field(self) -> Optional[str]:
        return self.incremental_fields[0]["field"] if self.incremental_fields else None


# Every sub-resource under /conversations resolves the same way: one request per conversation,
# with the parent's id carried onto each child row.
_CONVERSATION_FANOUT = DependentEndpointConfig(
    parent_name="conversations",
    resolve_param="conversation_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "conversation_id"},
)

_TEAMMATE_GROUP_FANOUT = DependentEndpointConfig(
    parent_name="teammate_groups",
    resolve_param="teammate_group_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "teammate_group_id"},
)

_CONTACT_LIST_FANOUT = DependentEndpointConfig(
    parent_name="contact_lists",
    resolve_param="contact_list_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "contact_list_id"},
)

_KNOWLEDGE_BASE_FANOUT = DependentEndpointConfig(
    parent_name="knowledge_bases",
    resolve_param="knowledge_base_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "knowledge_base_id"},
)

_LINK_FANOUT = DependentEndpointConfig(
    parent_name="links",
    resolve_param="link_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "link_id"},
)

_SHIFT_FANOUT = DependentEndpointConfig(
    parent_name="shifts",
    resolve_param="shift_id",
    resolve_field="id",
    include_from_parent=["id"],
    parent_field_renames={"id": "shift_id"},
)


def _datetime_incremental_field(field_name: str) -> IncrementalField:
    # Front timestamps are Unix epoch seconds, surfaced to users as a datetime cursor but
    # stored/compared as a numeric column (mirrors how Stripe handles its `created` field).
    return {
        "label": field_name,
        "type": IncrementalFieldType.DateTime,
        "field": field_name,
        "field_type": IncrementalFieldType.Integer,
    }


FRONT_ENDPOINTS: dict[str, FrontEndpointConfig] = {
    # Events expose a genuine server-side time filter via q[after]/q[before] (Unix seconds) and
    # are append-only, so this is the one incremental endpoint. Front caps the events page size
    # at 15. The initial sync is bounded to the last 365 days to avoid an unbounded backfill.
    "events": FrontEndpointConfig(
        name="events",
        path="/events",
        partition_key="emitted_at",
        partition_format="week",
        supports_incremental=True,
        limit=15,
        sort_by="created_at",
        sort_order="asc",
        incremental_query_property="after",
        default_lookback_days=365,
        incremental_fields=[_datetime_incremental_field("emitted_at")],
    ),
    # Contacts have no created_at/updated_at in the response object (only sortable server-side),
    # so we can't partition on a stable field. Full refresh.
    "contacts": FrontEndpointConfig(
        name="contacts",
        path="/contacts",
        limit=100,
        sort_by="created_at",
        sort_order="asc",
    ),
    # The list endpoint exposes no server-side time filter (only status filters), so full refresh.
    "conversations": FrontEndpointConfig(
        name="conversations",
        path="/conversations",
        partition_key="created_at",
        limit=100,
        sort_by="date",
        sort_order="asc",
    ),
    "accounts": FrontEndpointConfig(
        name="accounts",
        path="/accounts",
        partition_key="created_at",
        limit=100,
        sort_by="created_at",
        sort_order="asc",
    ),
    "tags": FrontEndpointConfig(
        name="tags",
        path="/tags",
        partition_key="created_at",
        limit=100,
        sort_by="id",
        sort_order="asc",
    ),
    # The remaining endpoints take no query params and have no stable creation timestamp in the
    # response, so they're plain full-refresh listings.
    # Front returns messages newest-first by default; `created_at` is the only sort it accepts,
    # so ask for ascending and page through with the same cursor the top-level endpoints use.
    "conversation_messages": FrontEndpointConfig(
        name="conversation_messages",
        path="/conversations/{conversation_id}/messages",
        partition_key="created_at",
        limit=100,
        sort_by="created_at",
        sort_order="asc",
        fanout=_CONVERSATION_FANOUT,
    ),
    # Comments take no query params at all — no paging, no sorting — and arrive newest-first.
    "conversation_comments": FrontEndpointConfig(
        name="conversation_comments",
        path="/conversations/{conversation_id}/comments",
        partition_key="posted_at",
        sort_mode="desc",
        fanout=_CONVERSATION_FANOUT,
    ),
    # Rows are teammates, so a teammate following many conversations repeats its id: key on the pair.
    "conversation_followers": FrontEndpointConfig(
        name="conversation_followers",
        path="/conversations/{conversation_id}/followers",
        primary_keys=["conversation_id", "id"],
        fanout=_CONVERSATION_FANOUT,
    ),
    # Resolves the ticket status id carried on each synced conversation.
    "ticket_statuses": FrontEndpointConfig(
        name="ticket_statuses", path="/company/statuses", partition_key="created_at"
    ),
    # Custom field definitions are listed per resource type, so each is its own lookup table.
    # `/custom_fields` is deprecated in favor of `/contacts/custom_fields` and is not synced.
    "account_custom_fields": FrontEndpointConfig(name="account_custom_fields", path="/accounts/custom_fields"),
    "contact_custom_fields": FrontEndpointConfig(name="contact_custom_fields", path="/contacts/custom_fields"),
    "conversation_custom_fields": FrontEndpointConfig(
        name="conversation_custom_fields", path="/conversations/custom_fields"
    ),
    "inbox_custom_fields": FrontEndpointConfig(name="inbox_custom_fields", path="/inboxes/custom_fields"),
    "link_custom_fields": FrontEndpointConfig(name="link_custom_fields", path="/links/custom_fields"),
    "teammate_custom_fields": FrontEndpointConfig(name="teammate_custom_fields", path="/teammates/custom_fields"),
    "teammates": FrontEndpointConfig(name="teammates", path="/teammates"),
    "inboxes": FrontEndpointConfig(name="inboxes", path="/inboxes"),
    "channels": FrontEndpointConfig(name="channels", path="/channels"),
    "teams": FrontEndpointConfig(name="teams", path="/teams"),
    "teammate_groups": FrontEndpointConfig(name="teammate_groups", path="/teammate_groups"),
    # Membership joins: the same teammate, team or inbox can sit in many groups.
    "teammate_group_teammates": FrontEndpointConfig(
        name="teammate_group_teammates",
        path="/teammate_groups/{teammate_group_id}/teammates",
        primary_keys=["teammate_group_id", "id"],
        fanout=_TEAMMATE_GROUP_FANOUT,
    ),
    "teammate_group_teams": FrontEndpointConfig(
        name="teammate_group_teams",
        path="/teammate_groups/{teammate_group_id}/teams",
        primary_keys=["teammate_group_id", "id"],
        fanout=_TEAMMATE_GROUP_FANOUT,
    ),
    "teammate_group_inboxes": FrontEndpointConfig(
        name="teammate_group_inboxes",
        path="/teammate_groups/{teammate_group_id}/inboxes",
        primary_keys=["teammate_group_id", "id"],
        fanout=_TEAMMATE_GROUP_FANOUT,
    ),
    # Contact lists replace the deprecated contact groups, which are not synced.
    "contact_lists": FrontEndpointConfig(name="contact_lists", path="/contact_lists"),
    "contact_list_contacts": FrontEndpointConfig(
        name="contact_list_contacts",
        path="/contact_lists/{contact_list_id}/contacts",
        primary_keys=["contact_list_id", "id"],
        limit=100,
        fanout=_CONTACT_LIST_FANOUT,
    ),
    "knowledge_bases": FrontEndpointConfig(name="knowledge_bases", path="/knowledge_bases", partition_key="created_at"),
    "knowledge_base_articles": FrontEndpointConfig(
        name="knowledge_base_articles",
        path="/knowledge_bases/{knowledge_base_id}/articles",
        primary_keys=["knowledge_base_id", "id"],
        partition_key="created_at",
        limit=100,
        fanout=_KNOWLEDGE_BASE_FANOUT,
    ),
    "knowledge_base_categories": FrontEndpointConfig(
        name="knowledge_base_categories",
        path="/knowledge_bases/{knowledge_base_id}/categories",
        primary_keys=["knowledge_base_id", "id"],
        partition_key="created_at",
        limit=100,
        fanout=_KNOWLEDGE_BASE_FANOUT,
    ),
    # Links carry no creation timestamp, and `id` is the only sort Front accepts.
    "links": FrontEndpointConfig(name="links", path="/links", limit=100, sort_by="id", sort_order="asc"),
    # One conversation can be attached to many links, so key on the pair.
    "link_conversations": FrontEndpointConfig(
        name="link_conversations",
        path="/links/{link_id}/conversations",
        primary_keys=["link_id", "id"],
        partition_key="created_at",
        limit=100,
        sort_by="date",
        sort_order="asc",
        fanout=_LINK_FANOUT,
    ),
    "shifts": FrontEndpointConfig(name="shifts", path="/shifts", partition_key="created_at"),
    "shift_teammates": FrontEndpointConfig(
        name="shift_teammates",
        path="/shifts/{shift_id}/teammates",
        primary_keys=["shift_id", "id"],
        fanout=_SHIFT_FANOUT,
    ),
}

ENDPOINTS = tuple(FRONT_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in FRONT_ENDPOINTS.items() if config.supports_incremental
}
