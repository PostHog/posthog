from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, incremental_field

PRODUCTION_BASE_URL = "https://api.yousign.app/v3"
SANDBOX_BASE_URL = "https://api-sandbox.yousign.app/v3"

# Cursor-paginated list endpoints cap `limit` at 100 (workspaces defaults to 10, so we always
# pass the cap explicitly).
DEFAULT_PAGE_SIZE = 100

# The signature requests list defaults to `source[eq]=public_api`, silently hiding requests
# created from the Yousign app or other integrations. Override with every documented source so
# the warehouse sees the whole account; a value Yousign adds later would be missed until this
# list is updated.
SIGNATURE_REQUEST_SOURCES = (
    "app,public_api,hubspot_integration,connector_salesforce_api,connector_google_api,connector_zapier_api"
)

# Server-side date filters (`<field>[after]=yyyy-mm-dd`). The signature requests list and the
# consumption records lists are the only v3 endpoints with timestamp filters; every other list
# endpoint is full refresh.
SIGNATURE_REQUEST_INCREMENTAL_FIELDS: list[IncrementalField] = [
    incremental_field("created_at"),
    incremental_field("activated_at"),
    incremental_field("completed_at"),
]
CONSUMPTION_RECORD_INCREMENTAL_FIELDS: list[IncrementalField] = [incremental_field("created_at")]


@dataclass(frozen=True)
class YousignEndpointConfig:
    name: str
    path: str
    # jsonpath into the response body: "data" for cursor-paginated wrappers, "$" for the bare
    # arrays the per-signature-request child endpoints return.
    data_selector: str
    primary_key: str | list[str]
    # Cursor pagination (`after` param, `meta.next_cursor` in the body). Child endpoints return
    # everything in one response.
    paginated: bool = True
    # Most lists nest the cursor under `meta`; the custom properties list returns it at the root.
    cursor_path: str = "meta.next_cursor"
    page_size: int = DEFAULT_PAGE_SIZE
    # Stable creation-time field for datetime partitioning; never an updated-style field.
    partition_key: Optional[str] = None
    # Pages arrive newest-first on signature_requests (observed, undocumented). Incremental
    # endpoints whose order is unverified set None. Full refresh ignores the value.
    sort_mode: Optional[Literal["asc", "desc"]] = "desc"
    params: dict[str, Any] = field(default_factory=dict)
    fanout: Optional[DependentEndpointConfig] = None
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    default_incremental_field: Optional[str] = None
    supports_webhooks: bool = False
    description: Optional[str] = None


YOUSIGN_ENDPOINTS: dict[str, YousignEndpointConfig] = {
    "signature_requests": YousignEndpointConfig(
        name="signature_requests",
        path="/signature_requests",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        params={"source[in]": SIGNATURE_REQUEST_SOURCES},
        incremental_fields=SIGNATURE_REQUEST_INCREMENTAL_FIELDS,
        default_incremental_field="created_at",
        supports_webhooks=True,
        description=(
            "One row per signature request, with embedded signer, approver, and document ids and their statuses."
        ),
    ),
    "signers": YousignEndpointConfig(
        name="signers",
        path="/signature_requests/{signatureRequestId}/signers",
        data_selector="$",
        # Signer ids are UUIDs, but the docs don't state global uniqueness — the parent id keeps
        # the key unique across the aggregated table.
        primary_key=["signature_request_id", "id"],
        paginated=False,
        fanout=DependentEndpointConfig(
            parent_name="signature_requests",
            resolve_param="signatureRequestId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "signature_request_id"},
            parent_params={"source[in]": SIGNATURE_REQUEST_SOURCES},
        ),
        description="Signer details for every signature request, one row per signer.",
    ),
    "approvers": YousignEndpointConfig(
        name="approvers",
        path="/signature_requests/{signatureRequestId}/approvers",
        data_selector="$",
        primary_key=["signature_request_id", "id"],
        paginated=False,
        fanout=DependentEndpointConfig(
            parent_name="signature_requests",
            resolve_param="signatureRequestId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "signature_request_id"},
            parent_params={"source[in]": SIGNATURE_REQUEST_SOURCES},
        ),
        description="Approver details for every signature request, one row per approver.",
    ),
    "followers": YousignEndpointConfig(
        name="followers",
        path="/signature_requests/{signatureRequestId}/followers",
        data_selector="data",
        # Followers carry no id; a follower is identified by email within its request.
        primary_key=["signature_request_id", "email"],
        paginated=False,
        fanout=DependentEndpointConfig(
            parent_name="signature_requests",
            resolve_param="signatureRequestId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "signature_request_id"},
            parent_params={"source[in]": SIGNATURE_REQUEST_SOURCES},
        ),
        description="Followers kept informed of each signature request's progress, one row per follower.",
    ),
    "documents": YousignEndpointConfig(
        name="documents",
        path="/signature_requests/{signatureRequestId}/documents",
        data_selector="$",
        primary_key=["signature_request_id", "id"],
        paginated=False,
        partition_key="created_at",
        fanout=DependentEndpointConfig(
            parent_name="signature_requests",
            resolve_param="signatureRequestId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "signature_request_id"},
            parent_params={"source[in]": SIGNATURE_REQUEST_SOURCES},
        ),
        description="Document metadata for every signature request, one row per document.",
    ),
    "contacts": YousignEndpointConfig(
        name="contacts",
        path="/contacts",
        data_selector="data",
        primary_key="id",
        description="Contacts saved in the organization's contact book.",
    ),
    "users": YousignEndpointConfig(
        name="users",
        path="/users",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Members of the Yousign organization.",
    ),
    "workspaces": YousignEndpointConfig(
        name="workspaces",
        path="/workspaces",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Workspaces in the Yousign organization.",
    ),
    "labels": YousignEndpointConfig(
        name="labels",
        path="/labels",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Labels used to organize signature requests.",
    ),
    "templates": YousignEndpointConfig(
        name="templates",
        path="/templates",
        data_selector="data",
        primary_key="id",
        # The templates list caps `limit` at 10, unlike the other list endpoints.
        page_size=10,
        partition_key="created_at",
        description="Signature request templates in the organization.",
    ),
    "workflow_sessions": YousignEndpointConfig(
        name="workflow_sessions",
        path="/workflow_sessions",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Workflow sessions, one row per workflow run with its action groups and status.",
    ),
    "workflow_session_applicants": YousignEndpointConfig(
        name="workflow_session_applicants",
        path="/workflow_sessions/{workflowSessionId}/applicants",
        data_selector="data",
        primary_key=["workflow_session_id", "id"],
        partition_key="created_at",
        fanout=DependentEndpointConfig(
            parent_name="workflow_sessions",
            resolve_param="workflowSessionId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "workflow_session_id"},
        ),
        description="Applicants verified inside each workflow session, one row per applicant.",
    ),
    "custom_properties": YousignEndpointConfig(
        name="custom_properties",
        path="/custom_properties",
        data_selector="data",
        primary_key="id",
        cursor_path="next_cursor",
        partition_key="created_at",
        description="Custom properties defined by the organization, with their type and list options.",
    ),
    # Consumption records carry no id of their own. Their row order is unverified, so they
    # declare no sort mode.
    "invited_signer_consumption_records": YousignEndpointConfig(
        name="invited_signer_consumption_records",
        path="/consumptions/records/invited_signers",
        data_selector="data",
        primary_key=["signer_id", "created_at"],
        incremental_fields=CONSUMPTION_RECORD_INCREMENTAL_FIELDS,
        default_incremental_field="created_at",
        partition_key="created_at",
        sort_mode=None,
        description="Billable invited signer records, one row per signer invited to a signature request.",
    ),
    "identification_consumption_records": YousignEndpointConfig(
        name="identification_consumption_records",
        path="/consumptions/records/identifications",
        data_selector="data",
        primary_key=["signer_id", "created_at"],
        incremental_fields=CONSUMPTION_RECORD_INCREMENTAL_FIELDS,
        default_incremental_field="created_at",
        partition_key="created_at",
        sort_mode=None,
        description="Billable signer identification records, with the identification outcome.",
    ),
    "electronic_seal_consumption_records": YousignEndpointConfig(
        name="electronic_seal_consumption_records",
        path="/consumptions/records/electronic_seals",
        data_selector="data",
        primary_key="seal_id",
        incremental_fields=CONSUMPTION_RECORD_INCREMENTAL_FIELDS,
        default_incremental_field="created_at",
        partition_key="created_at",
        sort_mode=None,
        description="Billable electronic seal records, one row per seal applied to a document.",
    ),
    # The verification lists return status metadata only; the extracted personal data is on the
    # per-verification detail endpoints, which we don't call.
    "identity_document_verifications": YousignEndpointConfig(
        name="identity_document_verifications",
        path="/verifications/identity_documents",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Identity document verifications and their outcome.",
    ),
    "identity_video_verifications": YousignEndpointConfig(
        name="identity_video_verifications",
        path="/verifications/identity_videos",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Identity video verifications and their outcome.",
    ),
    "company_verifications": YousignEndpointConfig(
        name="company_verifications",
        path="/verifications/companies",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Company registry verifications and their outcome.",
    ),
    "watchlist_verifications": YousignEndpointConfig(
        name="watchlist_verifications",
        path="/verifications/watchlists",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Watchlist (sanctions and PEP) screenings and their outcome.",
    ),
    "proof_of_address_verifications": YousignEndpointConfig(
        name="proof_of_address_verifications",
        path="/verifications/proofs_of_address",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Proof of address verifications and their outcome.",
    ),
    "bank_account_lookup_verifications": YousignEndpointConfig(
        name="bank_account_lookup_verifications",
        path="/verifications/bank_account_lookups",
        data_selector="data",
        primary_key="id",
        partition_key="created_at",
        description="Bank account lookup (IBAN) verifications and their outcome.",
    ),
}

ENDPOINTS = tuple(YOUSIGN_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in YOUSIGN_ENDPOINTS.items()
}

ENDPOINT_DESCRIPTIONS: dict[str, str] = {
    name: config.description for name, config in YOUSIGN_ENDPOINTS.items() if config.description
}

# Maps our schema name to the object type prefix of Yousign webhook event names
# (`signature_request.done` -> `signature_request`), used to route incoming webhooks to tables.
RESOURCE_TO_WEBHOOK_OBJECT_TYPE: dict[str, str] = {
    "signature_requests": "signature_request",
}

# Lifecycle events that change a signature request's state. Reminder events are excluded — they
# carry the same object without a state change and would only add delivery volume.
WEBHOOK_EVENTS: list[str] = [
    "signature_request.activated",
    "signature_request.approved",
    "signature_request.canceled",
    "signature_request.declined",
    "signature_request.deleted",
    "signature_request.done",
    "signature_request.expired",
    "signature_request.permanently_deleted",
    "signature_request.reactivated",
    "signature_request.rejected",
    "signature_request.paused",
    "signature_request.resumed",
]


def all_webhook_events() -> list[str]:
    return list(WEBHOOK_EVENTS)
