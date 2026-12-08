from dataclasses import dataclass, field
from typing import Any

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# Kommo caps most list endpoints at 250 entities per response; chat templates cap at 50.
PAGE_LIMIT = 250

API_BASE_PATH = "/api/v4"


@dataclass(frozen=True)
class KommoEndpoint:
    path: str
    data_selector: str
    primary_key: list[str]
    # Server-side lower-bound filter for incremental syncs, e.g. `filter[updated_at][from]`.
    # None means the endpoint is full refresh only.
    incremental_param: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    # Endpoints that return their whole collection in one unpaginated response.
    paginated: bool = True
    page_limit: int = PAGE_LIMIT
    # Endpoints read once per catalog: `path` carries a `{catalog_id}` placeholder that the
    # fan-out over the Catalogs endpoint fills in.
    per_catalog: bool = False


# `order[updated_at]=asc` is set on every endpoint that documents it, so rows arrive in the
# same order the incremental watermark advances in. Tasks and Events are deliberately full
# refresh: both expose a server-side timestamp filter, but neither documents an ordering
# parameter for that timestamp, and an unordered incremental sync silently corrupts the
# watermark. Tasks still asks for `order[created_at]=asc` so pagination is at least stable.
ENDPOINT_CONFIG: dict[str, KommoEndpoint] = {
    "Leads": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads",
        data_selector="_embedded.leads",
        primary_key=["id"],
        incremental_param="filter[updated_at][from]",
        params={"with": "contacts,loss_reason,source", "order[updated_at]": "asc"},
    ),
    # Incoming leads have no updated_at and leave the list once accepted or declined, so a full
    # refresh is the only way to keep the table matching the current queue.
    "IncomingLeads": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads/unsorted",
        data_selector="_embedded.unsorted",
        primary_key=["uid"],
        params={"order[created_at]": "asc"},
    ),
    "Contacts": KommoEndpoint(
        path=f"{API_BASE_PATH}/contacts",
        data_selector="_embedded.contacts",
        primary_key=["id"],
        incremental_param="filter[updated_at][from]",
        params={"with": "leads", "order[updated_at]": "asc"},
    ),
    "Companies": KommoEndpoint(
        path=f"{API_BASE_PATH}/companies",
        data_selector="_embedded.companies",
        primary_key=["id"],
        incremental_param="filter[updated_at][from]",
        params={"with": "contacts,leads", "order[updated_at]": "asc"},
    ),
    "LeadNotes": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads/notes",
        data_selector="_embedded.notes",
        primary_key=["id"],
        incremental_param="filter[updated_at][from]",
        params={"order[updated_at]": "asc"},
    ),
    "ContactNotes": KommoEndpoint(
        path=f"{API_BASE_PATH}/contacts/notes",
        data_selector="_embedded.notes",
        primary_key=["id"],
        incremental_param="filter[updated_at][from]",
        params={"order[updated_at]": "asc"},
    ),
    "CompanyNotes": KommoEndpoint(
        path=f"{API_BASE_PATH}/companies/notes",
        data_selector="_embedded.notes",
        primary_key=["id"],
        incremental_param="filter[updated_at][from]",
        params={"order[updated_at]": "asc"},
    ),
    "Tasks": KommoEndpoint(
        path=f"{API_BASE_PATH}/tasks",
        data_selector="_embedded.tasks",
        primary_key=["id"],
        params={"order[created_at]": "asc"},
    ),
    "Events": KommoEndpoint(
        path=f"{API_BASE_PATH}/events",
        data_selector="_embedded.events",
        primary_key=["id"],
    ),
    "Pipelines": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads/pipelines",
        data_selector="_embedded.pipelines",
        primary_key=["id"],
        paginated=False,
    ),
    "Users": KommoEndpoint(
        path=f"{API_BASE_PATH}/users",
        data_selector="_embedded.users",
        primary_key=["id"],
        params={"with": "role,group"},
    ),
    "Catalogs": KommoEndpoint(
        path=f"{API_BASE_PATH}/catalogs",
        data_selector="_embedded.catalogs",
        primary_key=["id"],
    ),
    "CatalogElements": KommoEndpoint(
        path=f"{API_BASE_PATH}/catalogs/{{catalog_id}}/elements",
        data_selector="_embedded.elements",
        primary_key=["catalog_id", "id"],
        per_catalog=True,
    ),
    "CatalogCustomFields": KommoEndpoint(
        path=f"{API_BASE_PATH}/catalogs/{{catalog_id}}/custom_fields",
        data_selector="_embedded.custom_fields",
        primary_key=["catalog_id", "id"],
        per_catalog=True,
    ),
    "LeadCustomFields": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads/custom_fields",
        data_selector="_embedded.custom_fields",
        primary_key=["id"],
    ),
    "ContactCustomFields": KommoEndpoint(
        path=f"{API_BASE_PATH}/contacts/custom_fields",
        data_selector="_embedded.custom_fields",
        primary_key=["id"],
    ),
    "CompanyCustomFields": KommoEndpoint(
        path=f"{API_BASE_PATH}/companies/custom_fields",
        data_selector="_embedded.custom_fields",
        primary_key=["id"],
    ),
    # Field group ids are strings, and the predefined group is `default` for every entity type.
    "LeadCustomFieldGroups": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads/custom_fields/groups",
        data_selector="_embedded.custom_field_groups",
        primary_key=["id"],
        paginated=False,
    ),
    "ContactCustomFieldGroups": KommoEndpoint(
        path=f"{API_BASE_PATH}/contacts/custom_fields/groups",
        data_selector="_embedded.custom_field_groups",
        primary_key=["id"],
        paginated=False,
    ),
    "CompanyCustomFieldGroups": KommoEndpoint(
        path=f"{API_BASE_PATH}/companies/custom_fields/groups",
        data_selector="_embedded.custom_field_groups",
        primary_key=["id"],
        paginated=False,
    ),
    "LeadTags": KommoEndpoint(
        path=f"{API_BASE_PATH}/leads/tags",
        data_selector="_embedded.tags",
        primary_key=["id"],
    ),
    "ContactTags": KommoEndpoint(
        path=f"{API_BASE_PATH}/contacts/tags",
        data_selector="_embedded.tags",
        primary_key=["id"],
    ),
    "CompanyTags": KommoEndpoint(
        path=f"{API_BASE_PATH}/companies/tags",
        data_selector="_embedded.tags",
        primary_key=["id"],
    ),
    # Conversations, Salesbots and chat templates have no server-side timestamp filter, so they
    # are full refresh.
    "Conversations": KommoEndpoint(
        path=f"{API_BASE_PATH}/talks",
        data_selector="_embedded.talks",
        primary_key=["talk_id"],
    ),
    "Salesbots": KommoEndpoint(
        path=f"{API_BASE_PATH}/bots",
        data_selector="_embedded.items",
        primary_key=["id"],
    ),
    "ChatTemplates": KommoEndpoint(
        path=f"{API_BASE_PATH}/chats/templates",
        data_selector="_embedded.chat_templates",
        primary_key=["id"],
        params={"with": "reviews"},
        page_limit=50,
    ),
    # Without `language_code` the names come back in the token owner's interface language.
    "EventTypes": KommoEndpoint(
        path=f"{API_BASE_PATH}/events/types",
        data_selector="_embedded.events_types",
        primary_key=["key"],
        params={"language_code": "en"},
        paginated=False,
    ),
}

ENDPOINTS = tuple(ENDPOINT_CONFIG.keys())


def _updated_at_field() -> list[IncrementalField]:
    return [
        {
            "label": "updated_at",
            "type": IncrementalFieldType.DateTime,
            "field": "updated_at",
            "field_type": IncrementalFieldType.Integer,
        }
    ]


INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: _updated_at_field() for name, endpoint in ENDPOINT_CONFIG.items() if endpoint.incremental_param is not None
}
