from dataclasses import field
from datetime import timedelta

from products.warehouse_sources.sources.sdk import IncrementalField, frozen, incremental_field

QUO_BASE_URL = "https://api.quo.com"

# v1 carries its version in the URL path. Dated versions drop the path prefix and require the
# version in a header on every request; Quo has no default version, so a missing header is a 400.
QUO_API_VERSION_V1 = "v1"
QUO_API_VERSION_2026_03_30 = "2026-03-30"
QUO_API_VERSION_HEADER = "Quo-Api-Version"

# Quo caps `maxResults` at 100 on calls, messages and conversations, and at 50 on contacts.
# The users endpoint declares no maximum in the OpenAPI spec, so it stays on the lower cap.
MAX_PAGE_SIZE = 100
SMALL_PAGE_SIZE = 50
# Dated versions cap `limit` at 50 on every list endpoint.
DATED_PAGE_SIZE = 50


CALL_ARTIFACT_LOOKBACK = timedelta(days=1)
# Quo makes call transcripts available only on its Business and Scale plans.
CALL_TRANSCRIPTS_FORBIDDEN = "Quo denied access to call transcripts"


@frozen
class QuoEndpointConfig:
    name: str
    path: str
    primary_keys: tuple[str, ...] = ("id",)
    # None means the endpoint returns the full collection in one unpaginated response.
    page_size: int | None = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Incremental field name -> the server-side query param that filters on it.
    incremental_params: dict[str, str] = field(default_factory=dict)
    # Stable creation-time field used for datetime partitioning, never an updated_at-style
    # field, which would rewrite partitions on every sync.
    partition_key: str | None = None
    # Quo requires `phoneNumberId` and `participants` on every calls/messages request, so those
    # endpoints fan out over the conversations list, which carries both per row.
    fan_out_over_conversations: bool = False
    # /v1/calls serves one-to-one conversations only (`participants` caps at one number);
    # /v1/messages accepts the full participants array of a group conversation.
    supports_group_conversations: bool = True
    # Endpoints that exist only under 2026-03-30 fan out over this dated parent list ("contacts" or
    # "calls") under every pinned version. `path` is then the dated path of the per-parent list.
    dated_parent: str | None = None
    # Column that carries the parent ID on each row, and the placeholder that `path` fills with it.
    parent_id_column: str | None = None
    # Parent field -> the column that copies it onto each row.
    parent_fields: dict[str, str] = field(default_factory=dict)
    # Optional section of the parent list that holds the row itself. The parent list is asked for it
    # through `include`, so no request is made per parent.
    embedded_section: str | None = None
    # Incremental runs read parents from this far before the watermark again, for rows that keep
    # changing after their parent is created.
    incremental_lookback: timedelta | None = None
    # Message for a 403 on the per-parent list, when that list has a known permanent cause.
    forbidden_message: str | None = None


QUO_ENDPOINTS: dict[str, QuoEndpointConfig] = {
    "phone_numbers": QuoEndpointConfig(
        name="phone_numbers",
        path="/v1/phone-numbers",
        partition_key="createdAt",
    ),
    "users": QuoEndpointConfig(
        name="users",
        path="/v1/users",
        page_size=SMALL_PAGE_SIZE,
        partition_key="createdAt",
    ),
    "contacts": QuoEndpointConfig(
        name="contacts",
        path="/v1/contacts",
        page_size=SMALL_PAGE_SIZE,
        partition_key="createdAt",
    ),
    "contact_custom_fields": QuoEndpointConfig(
        name="contact_custom_fields",
        path="/v1/contact-custom-fields",
        primary_keys=("key",),
    ),
    "conversations": QuoEndpointConfig(
        name="conversations",
        path="/v1/conversations",
        page_size=MAX_PAGE_SIZE,
        incremental_fields=[incremental_field("createdAt"), incremental_field("updatedAt")],
        incremental_params={"createdAt": "createdAfter", "updatedAt": "updatedAfter"},
        partition_key="createdAt",
    ),
    "calls": QuoEndpointConfig(
        name="calls",
        path="/v1/calls",
        page_size=MAX_PAGE_SIZE,
        incremental_fields=[incremental_field("createdAt")],
        incremental_params={"createdAt": "createdAfter"},
        partition_key="createdAt",
        fan_out_over_conversations=True,
        supports_group_conversations=False,
    ),
    "messages": QuoEndpointConfig(
        name="messages",
        path="/v1/messages",
        page_size=MAX_PAGE_SIZE,
        incremental_fields=[incremental_field("createdAt")],
        incremental_params={"createdAt": "createdAfter"},
        partition_key="createdAt",
        fan_out_over_conversations=True,
    ),
    "contact_notes": QuoEndpointConfig(
        name="contact_notes",
        path="/contacts/{contactId}/notes",
        page_size=DATED_PAGE_SIZE,
        # Notes carry no contact reference, and Quo documents no global uniqueness for note IDs.
        primary_keys=("contactId", "id"),
        partition_key="createdAt",
        dated_parent="contacts",
        parent_id_column="contactId",
    ),
    "tasks": QuoEndpointConfig(
        name="tasks",
        path="/v1/tasks",
        page_size=MAX_PAGE_SIZE,
        primary_keys=("taskId",),
        partition_key="createdAt",
    ),
    # The call artifacts carry no call reference, so each row gets the call ID and creation time.
    # Incremental runs filter the parent calls list on the call creation time. Quo finishes the
    # artifacts after the call, so the lookback reads them again until they are done.
    "call_recordings": QuoEndpointConfig(
        name="call_recordings",
        path="/calls/{callId}/recordings",
        page_size=DATED_PAGE_SIZE,
        primary_keys=("callId", "id"),
        incremental_fields=[incremental_field("callCreatedAt")],
        incremental_params={"callCreatedAt": "createdAt[gte]"},
        partition_key="callCreatedAt",
        dated_parent="calls",
        parent_id_column="callId",
        parent_fields={"createdAt": "callCreatedAt"},
        incremental_lookback=CALL_ARTIFACT_LOOKBACK,
    ),
    "call_transcripts": QuoEndpointConfig(
        name="call_transcripts",
        path="/calls/{callId}/transcripts",
        page_size=DATED_PAGE_SIZE,
        primary_keys=("callId", "recordingId"),
        incremental_fields=[incremental_field("callCreatedAt")],
        incremental_params={"callCreatedAt": "createdAt[gte]"},
        partition_key="callCreatedAt",
        dated_parent="calls",
        parent_id_column="callId",
        parent_fields={"createdAt": "callCreatedAt"},
        incremental_lookback=CALL_ARTIFACT_LOOKBACK,
        forbidden_message=CALL_TRANSCRIPTS_FORBIDDEN,
    ),
    "call_voicemails": QuoEndpointConfig(
        name="call_voicemails",
        path="/calls",
        page_size=DATED_PAGE_SIZE,
        primary_keys=("callId", "id"),
        incremental_fields=[incremental_field("callCreatedAt")],
        incremental_params={"callCreatedAt": "createdAt[gte]"},
        partition_key="callCreatedAt",
        dated_parent="calls",
        parent_id_column="callId",
        parent_fields={"createdAt": "callCreatedAt"},
        incremental_lookback=CALL_ARTIFACT_LOOKBACK,
        embedded_section="voicemail",
    ),
}


@frozen
class QuoDatedEndpointConfig:
    path: str
    page_size: int = DATED_PAGE_SIZE
    # Incremental field name -> the bracketed range filter that bounds it.
    incremental_params: dict[str, str] = field(default_factory=dict)
    # Optional payload sections that the dated list omits unless asked for.
    include: str | None = None


# Tables missing here have no dated equivalent and stay on their v1 path under every version.
# 2026-03-30 lists calls and messages workspace-wide, so neither fans out over conversations.
QUO_2026_03_30_ENDPOINTS: dict[str, QuoDatedEndpointConfig] = {
    "phone_numbers": QuoDatedEndpointConfig(path="/phone-numbers", include="restrictions"),
    "users": QuoDatedEndpointConfig(path="/users"),
    "contacts": QuoDatedEndpointConfig(path="/contacts"),
    "tasks": QuoDatedEndpointConfig(path="/tasks"),
    "conversations": QuoDatedEndpointConfig(
        path="/conversations",
        incremental_params={"createdAt": "createdAt[gte]", "updatedAt": "updatedAt[gte]"},
    ),
    "calls": QuoDatedEndpointConfig(
        path="/calls",
        incremental_params={"createdAt": "createdAt[gte]"},
        include="summary",
    ),
    # /messages accepts only the exclusive `gt`/`lt` pair on createdAt.
    "messages": QuoDatedEndpointConfig(path="/messages", incremental_params={"createdAt": "createdAt[gt]"}),
}

DATED_ENDPOINTS_BY_VERSION: dict[str, dict[str, QuoDatedEndpointConfig]] = {
    QUO_API_VERSION_2026_03_30: QUO_2026_03_30_ENDPOINTS,
}

ENDPOINTS = tuple(QUO_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in QUO_ENDPOINTS.items() if config.incremental_fields
}
