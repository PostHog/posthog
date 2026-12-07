"""Hubspot source settings and constants"""

import re
from dataclasses import field
from datetime import datetime
from typing import Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType, frozen

STARTDATE = datetime(year=2000, month=1, day=1)

# Vendor API version labels. HubSpot moved to date-based versioning ("YYYY-MM"); the legacy
# "v3" pin keeps the historical /crm/v3/ (objects, properties) + /crm/v4/ (association
# batch-read) URL split. Under a date version the version segment moves to *after* the API
# resource name, so for 2026-09, /crm/v3/objects/... becomes /crm/objects/2026-09/... and
# /crm/v4/associations/... becomes /crm/associations/2026-09/... .
HUBSPOT_API_VERSION_V3 = "v3"
HUBSPOT_API_VERSION_2026_03 = "2026-03"
HUBSPOT_API_VERSION_2026_09 = "2026-09"

# Matches the leading "/crm/<v3|v4>/<resource>" of a CRM path, capturing the resource name
# (objects, properties, associations, pipelines, owners) so the version can be re-inserted after
# it. The trailing separator is optional so a resource-only path like "/crm/v3/owners" rewrites too.
_CRM_VERSION_SEGMENT = re.compile(r"^/crm/v[34]/([^/]+)(/|$)")


def apply_crm_api_version(path: str, api_version: str) -> str:
    """Rewrite a HubSpot CRM path to the pinned vendor API version. The legacy "v3" pin is
    returned unchanged so existing syncs are byte-for-byte unaffected. For a date version the
    version segment moves behind the resource name, e.g. /crm/v3/objects/contacts ->
    /crm/objects/2026-03/contacts and /crm/v4/associations/a/b/batch/read ->
    /crm/associations/2026-03/a/b/batch/read."""
    if api_version == HUBSPOT_API_VERSION_V3:
        return path
    return _CRM_VERSION_SEGMENT.sub(rf"/crm/\1/{api_version}\2", path)


# Reading leads requires Sales Hub Professional or above, so `OauthIntegration.oauth_config_for_kind`
# asks HubSpot for this scope as an optional one and a connection can be authorized without it.
LEADS_SCOPE = "crm.objects.leads.read"
# Forecasts need Sales or Service Hub Professional+, and existing connections lack both scopes.
FORECASTS_SCOPE = "crm.objects.forecasts.read"
CONVERSATIONS_SCOPE = "conversations.read"
USERS_SCOPE = "crm.objects.users.read"
TEAMS_SCOPE = "settings.users.teams.read"
# Marketing Hub Professional+ only.
MARKETING_CAMPAIGNS_SCOPE = "marketing.campaigns.read"
GOALS_SCOPE = "crm.objects.goals.read"
MARKETING_EVENTS_SCOPE = "crm.objects.marketing_events.read"
# The audit log also accepts `account.audit_logs.read`, but HubSpot offers that scope to user-level
# apps only. Audit logs need an Enterprise portal.
AUDIT_LOGS_SCOPE = "account-info.security.read"
BLOG_POSTS_SCOPE = "cms.blogs.blog_posts.read"

CONTACT = "contact"
COMPANY = "company"
DEAL = "deal"
TICKET = "ticket"
QUOTE = "quote"
EMAILS = "emails"
MEETINGS = "meetings"
LEAD = "lead"

CRM_CONTACTS_ENDPOINT = "/crm/v3/objects/contacts?associations=deals,tickets,quotes"
CRM_COMPANIES_ENDPOINT = "/crm/v3/objects/companies?associations=contacts,deals,tickets,quotes"
CRM_DEALS_ENDPOINT = "/crm/v3/objects/deals"
CRM_TICKETS_ENDPOINT = "/crm/v3/objects/tickets"
CRM_QUOTES_ENDPOINT = "/crm/v3/objects/quotes"
CRM_EMAILS_ENDPOINT = "/crm/v3/objects/emails"
CRM_MEETINGS_ENDPOINT = "/crm/v3/objects/meetings"


CRM_OBJECT_ENDPOINTS = {
    CONTACT: CRM_CONTACTS_ENDPOINT,
    COMPANY: CRM_COMPANIES_ENDPOINT,
    DEAL: CRM_DEALS_ENDPOINT,
    TICKET: CRM_TICKETS_ENDPOINT,
    QUOTE: CRM_QUOTES_ENDPOINT,
    EMAILS: CRM_EMAILS_ENDPOINT,
    MEETINGS: CRM_MEETINGS_ENDPOINT,
}

WEB_ANALYTICS_EVENTS_ENDPOINT = "/events/v3/events?objectType={objectType}&objectId={objectId}&occurredAfter={occurredAfter}&occurredBefore={occurredBefore}&sort=-occurredAt"

OBJECT_TYPE_SINGULAR = {
    "companies": COMPANY,
    "contacts": CONTACT,
    "deals": DEAL,
    "tickets": TICKET,
    "quotes": QUOTE,
    "emails": EMAILS,
    "meetings": MEETINGS,
    "leads": LEAD,
}

OBJECT_TYPE_PLURAL = {v: k for k, v in OBJECT_TYPE_SINGULAR.items()}


ENDPOINTS = (
    OBJECT_TYPE_PLURAL[CONTACT],
    OBJECT_TYPE_PLURAL[DEAL],
    OBJECT_TYPE_PLURAL[COMPANY],
    OBJECT_TYPE_PLURAL[TICKET],
    OBJECT_TYPE_PLURAL[QUOTE],
    OBJECT_TYPE_PLURAL[EMAILS],
    OBJECT_TYPE_PLURAL[MEETINGS],
    OBJECT_TYPE_PLURAL[LEAD],
    "calls",
    "notes",
    "tasks",
    "communications",
    "feedback_submissions",
    "line_items",
    "products",
    "invoices",
    "orders",
    "subscriptions",
    "commerce_payments",
    "forecasts",
    "users",
    "goal_targets",
    # Tables that are not CRM objects (see HUBSPOT_METADATA_ENDPOINTS).
    "pipelines",
    "pipeline_stages",
    "properties",
    "owners",
    "conversation_threads",
    "teams",
    "marketing_campaigns",
    "marketing_events",
    "audit_logs",
    "blog_posts",
)

# CRM search API constants — shared between windowing and pagination logic
SEARCH_PAGE_SIZE = 200
SEARCH_RESULT_CAP = 10_000  # HubSpot returns at most 10k total results per search query
SEARCH_WINDOW_DAYS = 30
ASSOCIATIONS_BATCH_SIZE = 1000  # HubSpot v4 batch-read limit

DEFAULT_DEAL_PROPS = [
    "amount",
    "closedate",
    "createdate",
    "dealname",
    "dealstage",
    "hs_lastmodifieddate",
    "hs_object_id",
    "pipeline",
    "hs_mrr",
]

DEFAULT_COMPANY_PROPS = [
    "createdate",
    "domain",
    "hs_lastmodifieddate",
    "hs_object_id",
    "hs_csm_sentiment",
    "hs_lead_status",
    "name",
]

DEFAULT_CONTACT_PROPS = [
    "createdate",
    "email",
    "firstname",
    "hs_object_id",
    "hs_lead_status",
    "lastmodifieddate",
    "lastname",
    "hs_buying_role",
]

DEFAULT_TICKET_PROPS = [
    "createdate",
    "content",
    "hs_lastmodifieddate",
    "hs_object_id",
    "hs_pipeline",
    "hs_pipeline_stage",
    "hs_ticket_category",
    "hs_ticket_priority",
    "subject",
]

DEFAULT_QUOTE_PROPS = [
    "hs_createdate",
    "hs_expiration_date",
    "hs_lastmodifieddate",
    "hs_object_id",
    "hs_public_url_key",
    "hs_status",
    "hs_title",
]

DEFAULT_EMAIL_PROPS = [
    "hs_timestamp",
    "hs_lastmodifieddate",
    "hs_object_id",
    "hs_email_direction",
    "hs_email_html",
    "hs_email_status",
    "hs_email_subject",
    "hs_email_text",
    "hs_attachment_ids",
    "hs_email_headers",
]

DEFAULT_MEETINGS_PROPS = [
    "hs_timestamp",
    "hs_lastmodifieddate",
    "hs_object_id",
    "hs_meeting_title",
    "hs_meeting_body",
    "hs_internal_meeting_notes",
    "hs_meeting_external_URL",
    "hs_meeting_location",
    "hs_meeting_start_time",
    "hs_meeting_end_time",
    "hs_meeting_outcome",
    "hs_activity_type",
    "hs_attachment_ids",
]

# Lead-specific standard properties are all hs_-prefixed, so custom-property auto-discovery (which
# only pulls non-hs_ props) won't surface them — they must be listed here explicitly.
DEFAULT_LEAD_PROPS = [
    "hs_createdate",
    "hs_lastmodifieddate",
    "hs_lead_label",
    "hs_lead_name",
    "hs_lead_type",
    "hs_object_id",
    "hs_pipeline",
    "hs_pipeline_stage",
]

# Objects added after the original eight request their full property set from
# /crm/v3/properties/{objectType} instead of carrying a hand-written default list (see
# `discover_all_properties` below), so their entry here only seeds the properties HubSpot
# guarantees on every non-contact CRM object: the primary key and the incremental cursor.
# `hs_timestamp` is the activity time on engagement objects, matching emails and meetings above.
BASE_OBJECT_PROPS = ["hs_object_id", "hs_lastmodifieddate"]
BASE_ENGAGEMENT_PROPS = [*BASE_OBJECT_PROPS, "hs_timestamp"]

DEFAULT_PROPS = {
    OBJECT_TYPE_PLURAL[CONTACT]: DEFAULT_CONTACT_PROPS,
    OBJECT_TYPE_PLURAL[COMPANY]: DEFAULT_COMPANY_PROPS,
    OBJECT_TYPE_PLURAL[DEAL]: DEFAULT_DEAL_PROPS,
    OBJECT_TYPE_PLURAL[TICKET]: DEFAULT_TICKET_PROPS,
    OBJECT_TYPE_PLURAL[QUOTE]: DEFAULT_QUOTE_PROPS,
    OBJECT_TYPE_PLURAL[EMAILS]: DEFAULT_EMAIL_PROPS,
    OBJECT_TYPE_PLURAL[MEETINGS]: DEFAULT_MEETINGS_PROPS,
    OBJECT_TYPE_PLURAL[LEAD]: DEFAULT_LEAD_PROPS,
    "calls": BASE_ENGAGEMENT_PROPS,
    "notes": BASE_ENGAGEMENT_PROPS,
    "tasks": BASE_ENGAGEMENT_PROPS,
    "communications": BASE_ENGAGEMENT_PROPS,
    "feedback_submissions": BASE_OBJECT_PROPS,
    "line_items": BASE_OBJECT_PROPS,
    "products": BASE_OBJECT_PROPS,
    "invoices": BASE_OBJECT_PROPS,
    "orders": BASE_OBJECT_PROPS,
    "subscriptions": BASE_OBJECT_PROPS,
    "commerce_payments": BASE_OBJECT_PROPS,
    "forecasts": BASE_OBJECT_PROPS,
    "users": BASE_OBJECT_PROPS,
    "goal_targets": BASE_OBJECT_PROPS,
}


def datetime_incremental_field(name: str) -> IncrementalField:
    return IncrementalField(
        label=name,
        type=IncrementalFieldType.DateTime,
        field=name,
        field_type=IncrementalFieldType.DateTime,
    )


@frozen
class HubspotEndpointConfig:
    name: str
    path: str
    associations: list[str]
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    partition_key: Optional[str] = None
    # Name of the HubSpot property used both as the search filter and as the incremental cursor
    # (e.g. hs_lastmodifieddate). None means the endpoint does not support incremental sync.
    cursor_filter_property_field: Optional[str] = None
    # Whether this endpoint is selected for sync by default. False keeps a table off unless the
    # user opts in — used for objects that need an OAuth scope existing connections lack (leads).
    should_sync_default: bool = True
    # OAuth scope this endpoint needs beyond the mandatory set, when we request that scope as an
    # `optional_scope` because it only exists on some HubSpot plans. HubSpot grants optional scopes
    # silently, so the source checks the connection's granted scopes before offering or syncing
    # these endpoints instead of finding out via a 403 mid-sync.
    required_scope: Optional[str] = None
    # Request every property HubSpot defines for the object rather than only the non-hs_ ones.
    # Objects whose useful properties are all hs_-prefixed (engagements, commerce) would otherwise
    # sync near-empty rows, and listing those names by hand risks requesting properties a portal
    # doesn't have. The property list is still truncated by the URL-length / search caps.
    discover_all_properties: bool = False
    # Whether HubSpot's CRM Objects Search API (POST .../search) accepts this object type. An
    # endpoint with False always syncs through the GET path (get_rows), which ignores the
    # incremental watermark, so it is not offered append mode (see `HubspotSource.get_schemas`).
    # Every endpoint is searchable today: HubSpot documents search for all engagement objects, and
    # emails, calls, meetings, notes, tasks and communications searches return 200 in production.
    supports_search: bool = True


HUBSPOT_ENDPOINTS: dict[str, HubspotEndpointConfig] = {
    "contacts": HubspotEndpointConfig(
        name="contacts",
        path="/crm/v3/objects/contacts",
        associations=["deals", "tickets", "quotes"],
        partition_key="createdate",
        cursor_filter_property_field="lastmodifieddate",
        incremental_fields=[datetime_incremental_field("lastmodifieddate")],
    ),
    "companies": HubspotEndpointConfig(
        name="companies",
        path="/crm/v3/objects/companies",
        associations=["contacts", "deals", "tickets", "quotes"],
        partition_key="createdate",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
    ),
    "deals": HubspotEndpointConfig(
        name="deals",
        path="/crm/v3/objects/deals",
        associations=[],
        partition_key="createdate",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
    ),
    "tickets": HubspotEndpointConfig(
        name="tickets",
        path="/crm/v3/objects/tickets",
        associations=[],
        partition_key="createdate",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
    ),
    "quotes": HubspotEndpointConfig(
        name="quotes",
        path="/crm/v3/objects/quotes",
        associations=[],
        partition_key="hs_createdate",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
    ),
    "emails": HubspotEndpointConfig(
        name="emails",
        path="/crm/v3/objects/emails",
        associations=[],
        partition_key="hs_timestamp",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
    ),
    "meetings": HubspotEndpointConfig(
        name="meetings",
        path="/crm/v3/objects/meetings",
        associations=[],
        partition_key="hs_timestamp",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
    ),
    # Leads need the `crm.objects.leads.read` scope, which existing connections weren't granted,
    # and the object must be enabled in the portal (Sales Hub Pro+). Default-disabled so existing
    # customers aren't opted in — they reconnect (picking up the scope) before enabling it.
    "leads": HubspotEndpointConfig(
        name="leads",
        path="/crm/v3/objects/leads",
        associations=[],
        partition_key="hs_createdate",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        required_scope=LEADS_SCOPE,
    ),
    # Engagement objects. HubSpot authorizes all of them (and feedback submissions) under
    # `crm.objects.contacts.read`, which every connection already holds, so they can default on.
    # `hs_timestamp` is the activity time, matching the emails and meetings entries above.
    "calls": HubspotEndpointConfig(
        name="calls",
        path="/crm/v3/objects/calls",
        associations=[],
        partition_key="hs_timestamp",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        discover_all_properties=True,
    ),
    "notes": HubspotEndpointConfig(
        name="notes",
        path="/crm/v3/objects/notes",
        associations=[],
        partition_key="hs_timestamp",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        discover_all_properties=True,
    ),
    "tasks": HubspotEndpointConfig(
        name="tasks",
        path="/crm/v3/objects/tasks",
        associations=[],
        partition_key="hs_timestamp",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        discover_all_properties=True,
    ),
    "communications": HubspotEndpointConfig(
        name="communications",
        path="/crm/v3/objects/communications",
        associations=[],
        partition_key="hs_timestamp",
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        discover_all_properties=True,
    ),
    "feedback_submissions": HubspotEndpointConfig(
        name="feedback_submissions",
        path="/crm/v3/objects/feedback_submissions",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        discover_all_properties=True,
    ),
    # Commerce and product objects. Each needs its own read scope that existing connections were
    # never granted, so they start off and only sync once the account is reconnected. They are
    # also unpartitioned: their creation-date property was not verified against a live portal, and
    # partitioning on a property a portal doesn't have would put every row in one null partition.
    "line_items": HubspotEndpointConfig(
        name="line_items",
        path="/crm/v3/objects/line_items",
        associations=["deals"],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        discover_all_properties=True,
    ),
    "products": HubspotEndpointConfig(
        name="products",
        path="/crm/v3/objects/products",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        discover_all_properties=True,
    ),
    "invoices": HubspotEndpointConfig(
        name="invoices",
        path="/crm/v3/objects/invoices",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        discover_all_properties=True,
    ),
    "orders": HubspotEndpointConfig(
        name="orders",
        path="/crm/v3/objects/orders",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        discover_all_properties=True,
    ),
    "subscriptions": HubspotEndpointConfig(
        name="subscriptions",
        path="/crm/v3/objects/subscriptions",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        discover_all_properties=True,
    ),
    "commerce_payments": HubspotEndpointConfig(
        name="commerce_payments",
        path="/crm/v3/objects/commerce_payments",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        discover_all_properties=True,
    ),
    "forecasts": HubspotEndpointConfig(
        name="forecasts",
        path="/crm/v3/objects/forecasts",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        required_scope=FORECASTS_SCOPE,
        discover_all_properties=True,
    ),
    # HubSpot users as a CRM object: every seat, not only the users who own records (owners).
    "users": HubspotEndpointConfig(
        name="users",
        path="/crm/v3/objects/users",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        required_scope=USERS_SCOPE,
        discover_all_properties=True,
    ),
    # Sales goals per user, team and period: the quota side of forecasts.
    "goal_targets": HubspotEndpointConfig(
        name="goal_targets",
        path="/crm/v3/objects/goal_targets",
        associations=[],
        cursor_filter_property_field="hs_lastmodifieddate",
        incremental_fields=[datetime_incremental_field("hs_lastmodifieddate")],
        should_sync_default=False,
        required_scope=GOALS_SCOPE,
        discover_all_properties=True,
    ),
}


@frozen
class HubspotMetadataEndpointConfig:
    """A HubSpot table that is not a CRM object: no properties and no search endpoint. It is a full
    refresh unless its list endpoint filters on a timestamp server-side (`incremental_field`)."""

    name: str
    primary_keys: list[str]
    # Fixed column set, taken from the endpoint's OpenAPI response schema. Rows are backfilled to
    # this set so a portal that omits an optional field doesn't shift the table's schema.
    columns: list[str]
    should_sync_default: bool = True
    required_scope: Optional[str] = None
    # Column the list endpoint can filter on server-side; its fetcher takes the lower bound.
    incremental_field: Optional[str] = None
    partition_key: Optional[str] = None


# The campaign list returns only the properties it is asked for. These are the ones HubSpot documents.
CAMPAIGN_PROPERTIES = [
    "hs_object_id",
    "hs_name",
    "hs_campaign_status",
    "hs_start_date",
    "hs_end_date",
    "hs_notes",
    "hs_audience",
    "hs_goal",
    "hs_owner",
    "hs_currency_code",
    "hs_budget_items_sum_amount",
    "hs_spend_items_sum_amount",
    "hs_color_hex",
    "hs_utm",
    "hs_created_by_user_id",
]

# Object types whose pipelines HubSpot documents. Both read with scopes existing connections hold
# (crm.objects.deals.read / tickets); anything a portal hasn't enabled is skipped on 403/404.
PIPELINE_OBJECT_TYPES = ("deals", "tickets")

_PIPELINE_COLUMNS = ["object_type", "id", "label", "displayOrder", "archived", "archivedAt", "createdAt", "updatedAt"]

HUBSPOT_METADATA_ENDPOINTS: dict[str, HubspotMetadataEndpointConfig] = {
    "pipelines": HubspotMetadataEndpointConfig(
        name="pipelines",
        # Pipeline ids are only unique within an object type ("default" names both the default
        # deal pipeline and the default ticket pipeline), so the object type is part of the key.
        primary_keys=["object_type", "id"],
        columns=_PIPELINE_COLUMNS,
    ),
    "pipeline_stages": HubspotMetadataEndpointConfig(
        name="pipeline_stages",
        primary_keys=["object_type", "pipeline_id", "id"],
        columns=[
            "object_type",
            "pipeline_id",
            "id",
            "label",
            "displayOrder",
            "archived",
            "archivedAt",
            "createdAt",
            "updatedAt",
            "metadata",
            "writePermissions",
        ],
    ),
    "properties": HubspotMetadataEndpointConfig(
        name="properties",
        primary_keys=["object_type", "name"],
        columns=[
            "object_type",
            "name",
            "label",
            "description",
            "groupName",
            "type",
            "fieldType",
            "dataSensitivity",
            "archived",
            "archivedAt",
            "calculated",
            "calculationFormula",
            "createdAt",
            "createdUserId",
            "currencyPropertyName",
            "dateDisplayHint",
            "displayOrder",
            "externalOptions",
            "formField",
            "hasUniqueValue",
            "hidden",
            "hubspotDefined",
            "modificationMetadata",
            "numberDisplayHint",
            "options",
            "referencedObjectType",
            "sensitiveDataCategories",
            "showCurrencySymbol",
            "textDisplayHint",
            "updatedAt",
            "updatedUserId",
        ],
    ),
    # Owners needs `crm.objects.owners.read`, which existing connections were never granted.
    "owners": HubspotMetadataEndpointConfig(
        name="owners",
        primary_keys=["id"],
        columns=[
            "id",
            "email",
            "firstName",
            "lastName",
            "userId",
            "userIdIncludingInactive",
            "type",
            "archived",
            "createdAt",
            "updatedAt",
            "teams",
        ],
        should_sync_default=False,
    ),
    # The only server-side filter is the latest message time, so an incremental sync would miss a
    # thread that is closed or reassigned without a new message.
    "conversation_threads": HubspotMetadataEndpointConfig(
        name="conversation_threads",
        primary_keys=["id"],
        columns=[
            "id",
            "inboxId",
            "status",
            "archived",
            "spam",
            "assignedTo",
            "associatedContactId",
            "originalChannelId",
            "originalChannelAccountId",
            "threadAssociations",
            "createdAt",
            "closedAt",
            "latestMessageTimestamp",
            "latestMessageReceivedTimestamp",
            "latestMessageSentTimestamp",
        ],
        should_sync_default=False,
        required_scope=CONVERSATIONS_SCOPE,
    ),
    # Membership comes as the `userIds` and `secondaryUserIds` arrays on each team.
    "teams": HubspotMetadataEndpointConfig(
        name="teams",
        primary_keys=["id"],
        columns=["id", "name", "userIds", "secondaryUserIds"],
        should_sync_default=False,
        required_scope=TEAMS_SCOPE,
    ),
    "marketing_campaigns": HubspotMetadataEndpointConfig(
        name="marketing_campaigns",
        primary_keys=["id"],
        columns=["id", "createdAt", "updatedAt", "businessUnits", *CAMPAIGN_PROPERTIES],
        should_sync_default=False,
        required_scope=MARKETING_CAMPAIGNS_SCOPE,
    ),
    "marketing_events": HubspotMetadataEndpointConfig(
        name="marketing_events",
        primary_keys=["objectId"],
        columns=[
            "objectId",
            "externalEventId",
            "eventName",
            "eventType",
            "eventStatus",
            "eventStatusV2",
            "eventDescription",
            "eventOrganizer",
            "eventUrl",
            "eventCancelled",
            "eventCompleted",
            "startDateTime",
            "endDateTime",
            "registrants",
            "attendees",
            "cancellations",
            "noShows",
            "appInfo",
            "customProperties",
            "createdAt",
            "updatedAt",
        ],
        should_sync_default=False,
        required_scope=MARKETING_EVENTS_SCOPE,
        partition_key="createdAt",
    ),
    "audit_logs": HubspotMetadataEndpointConfig(
        name="audit_logs",
        primary_keys=["id"],
        columns=[
            "id",
            "category",
            "subCategory",
            "action",
            "targetObjectId",
            "occurredAt",
            "actingUserId",
            "actingUserEmail",
        ],
        should_sync_default=False,
        required_scope=AUDIT_LOGS_SCOPE,
        incremental_field="occurredAt",
        partition_key="occurredAt",
    ),
    # Only these fields are kept: the post also carries its access `password` and large layout and
    # widget blobs.
    "blog_posts": HubspotMetadataEndpointConfig(
        name="blog_posts",
        primary_keys=["id"],
        columns=[
            "id",
            "name",
            "slug",
            "url",
            "domain",
            "language",
            "translatedFromId",
            "contentGroupId",
            "blogAuthorId",
            "authorName",
            "tagIds",
            "campaign",
            "state",
            "currentState",
            "currentlyPublished",
            "htmlTitle",
            "metaDescription",
            "postSummary",
            "postBody",
            "featuredImage",
            "featuredImageAltText",
            "publishDate",
            "publishedAt",
            "created",
            "createdById",
            "updated",
            "updatedById",
            "archivedAt",
            "archivedInDashboard",
        ],
        should_sync_default=False,
        required_scope=BLOG_POSTS_SCOPE,
        incremental_field="updated",
        partition_key="created",
    ),
}


def conversation_threads_path(api_version: str) -> str:
    """HubSpot publishes the Conversations API only as v3 and 2026-09, so an older date pin stays
    on v3."""
    if api_version == HUBSPOT_API_VERSION_2026_09:
        return f"/conversations/conversations/{api_version}/threads"
    return "/conversations/v3/conversations/threads"


def teams_path(api_version: str) -> str:
    """Teams come from the User Provisioning API, whose 2026-09 release is a public beta, so a
    2026-09 pin reads the stable 2026-03 release."""
    if api_version == HUBSPOT_API_VERSION_V3:
        return "/settings/v3/users/teams"
    return f"/settings/users/{HUBSPOT_API_VERSION_2026_03}/teams"


def marketing_campaigns_path(api_version: str) -> str:
    """The 2026-09 Campaigns release is a public beta, so a 2026-09 pin reads the stable 2026-03
    release."""
    if api_version == HUBSPOT_API_VERSION_V3:
        return "/marketing/v3/campaigns"
    return f"/marketing/campaigns/{HUBSPOT_API_VERSION_2026_03}"


def marketing_events_path(api_version: str) -> str:
    if api_version == HUBSPOT_API_VERSION_V3:
        return "/marketing/v3/marketing-events"
    return f"/marketing/marketing-events/{api_version}"


def audit_logs_path(api_version: str) -> str:
    if api_version == HUBSPOT_API_VERSION_V3:
        return "/account-info/v3/activity/audit-logs"
    return f"/account-info/{api_version}/activity/audit-logs"


def blog_posts_path(api_version: str) -> str:
    if api_version == HUBSPOT_API_VERSION_V3:
        return "/cms/v3/blogs/posts"
    return f"/cms/blogs/{api_version}/posts"
