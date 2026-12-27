from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, IncrementalFieldType

ENDPOINTS = (
    "Documents",
    "Folders",
    "Connections",
    "Schedules",
    "Users",
    "UserGroups",
    "Models",
    "ScheduleRecipients",
    "DocumentPermissions",
    "UserAttributes",
    "AiConversations",
    "Labels",
    "UserModelRoles",
    "UserGroupModelRoles",
    "FolderPermissions",
    "DocumentFavorites",
    "DocumentDrafts",
    "EmbedUsers",
    "EmailOnlyUsers",
)

# Only Documents exposes anything close to a timestamp cursor (`sortField=updatedAt`, no
# server-side `updatedAt`-since filter). Folders/Schedules only sort by name/path/favorites;
# Connections and the SCIM Users/UserGroups endpoints return their full result unpaginated or
# sorted purely by creation order, with no timestamp filter at all — full refresh only.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    "Documents": [
        {
            "label": "updatedAt",
            "type": IncrementalFieldType.DateTime,
            "field": "updatedAt",
            "field_type": IncrementalFieldType.DateTime,
        },
    ],
}

# Documents has no `id` field in the API response — only `identifier`, which is unique
# per-organization and used in the document's URL.
PRIMARY_KEYS: dict[str, list[str]] = {
    "Documents": ["identifier"],
    "Folders": ["id"],
    "Connections": ["id"],
    "Schedules": ["id"],
    "Users": ["id"],
    "UserGroups": ["id"],
    "Models": ["id"],
    "ScheduleRecipients": ["scheduleId"],
    # A principal appears twice when it has both direct and folder-inherited access to a document.
    "DocumentPermissions": ["documentId", "principalId", "accessSource"],
    # System-defined attributes return an empty `id`; `name` is unique within the organization.
    "UserAttributes": ["name"],
    "AiConversations": ["id"],
    # Label names are unique (case-insensitively) within the organization; labels have no id.
    "Labels": ["name"],
    # A user gets one row per model for each source of a role: a direct grant, each group it
    # belongs to, and the connection's base role.
    "UserModelRoles": ["userId", "modelId", "connectionId", "roleSource", "sourceUserGroupId"],
    "UserGroupModelRoles": ["userGroupId", "modelId", "connectionId"],
    "FolderPermissions": ["folderId", "principalId"],
    "DocumentFavorites": ["documentId", "userId"],
    "DocumentDrafts": ["documentId", "identifier"],
    "EmbedUsers": ["id"],
    "EmailOnlyUsers": ["user_id"],
}

# A stable field to partition on — never the incremental cursor (`updatedAt` changes on every
# edit and would rewrite partitions on every sync). Only Connections exposes a stable top-level
# `createdAt`; the rest either have no creation timestamp (Folders/Schedules) or nest it under
# `meta.created` (Users/UserGroups), which isn't worth partitioning on.
PARTITION_KEYS: dict[str, str | None] = {
    "Documents": None,
    "Folders": None,
    "Connections": "createdAt",
    "Schedules": None,
    "Users": None,
    "UserGroups": None,
    "Models": "createdAt",
    "ScheduleRecipients": None,
    "DocumentPermissions": None,
    "UserAttributes": None,
    "AiConversations": "createdAt",
    "Labels": None,
    "UserModelRoles": None,
    "UserGroupModelRoles": None,
    "FolderPermissions": None,
    "DocumentFavorites": "favoritedAt",
    "DocumentDrafts": "createdAt",
    "EmbedUsers": None,
    "EmailOnlyUsers": None,
}

DEFAULT_PAGE_SIZE = 100
EMAIL_ONLY_USERS_PAGE_SIZE = 20  # the documented maximum for this endpoint

# Endpoints that require an Organization API key (Personal Access Tokens are explicitly documented
# as unsupported for them): the SCIM users/groups endpoints, the model-role tables that fan out over
# them, and document favoriters.
ORG_KEY_ENDPOINTS = frozenset(
    {"Users", "UserGroups", "EmbedUsers", "UserModelRoles", "UserGroupModelRoles", "DocumentFavorites"}
)

# Child endpoints fetched once per parent row. The parent's sort is pinned to a field that rarely
# changes so cursor pagination doesn't skip rows edited mid-walk (Documents otherwise sorts by
# `updatedAt`).
FANOUT_ENDPOINTS: dict[str, DependentEndpointConfig] = {
    "ScheduleRecipients": DependentEndpointConfig(
        parent_name="Schedules",
        resolve_param="scheduleId",
        resolve_field="id",
        include_from_parent=["id"],
        parent_field_renames={"id": "scheduleId"},
        child_response_actions=[{"status_code": 404, "action": "ignore"}],
    ),
    "DocumentPermissions": DependentEndpointConfig(
        parent_name="Documents",
        resolve_param="documentId",
        resolve_field="identifier",
        include_from_parent=["identifier"],
        parent_field_renames={"identifier": "documentId"},
        parent_params={"sortField": "name", "sortDirection": "asc"},
        # The access list needs Manager permission on each document, so a key that can view a
        # document but not manage it gets a 403 for that document only.
        child_response_actions=[
            {"status_code": 403, "action": "ignore"},
            {"status_code": 404, "action": "ignore"},
        ],
    ),
    "UserModelRoles": DependentEndpointConfig(
        parent_name="Users",
        resolve_param="userId",
        resolve_field="id",
        include_from_parent=["id"],
        parent_field_renames={"id": "userId"},
        child_response_actions=[{"status_code": 404, "action": "ignore"}],
    ),
    "UserGroupModelRoles": DependentEndpointConfig(
        parent_name="UserGroups",
        resolve_param="userGroupId",
        resolve_field="id",
        include_from_parent=["id"],
        parent_field_renames={"id": "userGroupId"},
        child_response_actions=[{"status_code": 404, "action": "ignore"}],
    ),
    "FolderPermissions": DependentEndpointConfig(
        parent_name="Folders",
        resolve_param="folderId",
        resolve_field="id",
        include_from_parent=["id"],
        parent_field_renames={"id": "folderId"},
        # Listing every grant on a folder needs Manager permission on it, so other folders 403.
        child_response_actions=[
            {"status_code": 403, "action": "ignore"},
            {"status_code": 404, "action": "ignore"},
        ],
    ),
    "DocumentFavorites": DependentEndpointConfig(
        parent_name="Documents",
        resolve_param="documentId",
        resolve_field="identifier",
        include_from_parent=["identifier"],
        parent_field_renames={"identifier": "documentId"},
        parent_params={"sortField": "name", "sortDirection": "asc"},
        # Listing favoriters needs Manager permission on each document; unpublished documents 404.
        child_response_actions=[
            {"status_code": 403, "action": "ignore"},
            {"status_code": 404, "action": "ignore"},
        ],
    ),
    "DocumentDrafts": DependentEndpointConfig(
        parent_name="Documents",
        resolve_param="documentId",
        resolve_field="identifier",
        include_from_parent=["identifier"],
        parent_field_renames={"identifier": "documentId"},
        parent_params={"sortField": "name", "sortDirection": "asc"},
        child_response_actions=[
            {"status_code": 403, "action": "ignore"},
            {"status_code": 404, "action": "ignore"},
        ],
    ),
}
