"""Canonical, documentation-sourced descriptions for Confluence endpoints and columns.

Sourced from the official Confluence Cloud REST API v2 reference
(https://developer.atlassian.com/cloud/confluence/rest/v2/), and the v1 reference
(https://developer.atlassian.com/cloud/confluence/rest/v1/) for groups and analytics. Keyed by the endpoint names in
`settings.py` `CONFLUENCE_ENDPOINTS`, which match the `ExternalDataSchema.name` of a synced
Confluence table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

# Columns of a direct content permission entry, shared by every content type's permissions endpoint.
_PERMISSION_COLUMNS = {
    "operation": "The operation the permission grants: read or update.",
    "principalType": "Type of principal the permission applies to: user or group.",
    "principalId": "ID of the principal. An Atlassian account ID for users, a group ID for groups.",
    "createdAt": "Date and time the permission entry was created.",
    "createdBy": "Atlassian account ID of the user who created the permission entry.",
}

# Fields shared by most Confluence v2 content objects; merged into each entry so we don't repeat them.
_COMMON_COLUMNS = {
    "id": "Unique identifier for the object.",
    "title": "Title of the object.",
    "status": "Status of the object (e.g. current, draft, archived, trashed).",
    "createdAt": "Date and time the object was created.",
    "version": "Version metadata for the object, including number and creation time.",
}

# Columns of a content version, shared by the page and blog post version endpoints.
_VERSION_COLUMNS = {
    "number": "The version number.",
    "createdAt": "Date and time the version was created.",
    "message": "Message associated with the version.",
    "minorEdit": "Whether the version is a minor edit. Minor edits create no notifications or activity entries.",
    "authorId": "Atlassian account ID of the user who created the version.",
}


def _columns(**overrides: str) -> dict[str, str]:
    return {**_COMMON_COLUMNS, **overrides}


CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "spaces": {
        "description": "A Confluence space — a top-level container that groups related pages and content.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-space/",
        "columns": {
            "id": "Unique identifier for the space.",
            "key": "Unique key of the space, used in URLs.",
            "name": "Display name of the space.",
            "type": "Type of the space (e.g. global, personal, collaboration).",
            "status": "Status of the space (e.g. current, archived).",
            "authorId": "Account ID of the user who created the space.",
            "homepageId": "ID of the space's homepage.",
            "description": "Description of the space.",
            "createdAt": "Date and time the space was created.",
        },
    },
    "pages": {
        "description": "A Confluence page — a unit of content that lives within a space.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-page/",
        "columns": _columns(
            spaceId="ID of the space the page belongs to.",
            parentId="ID of the parent page, if the page is nested.",
            parentType="Type of the parent object (e.g. page).",
            authorId="Account ID of the user who created the page.",
            ownerId="Account ID of the page's owner.",
            position="Position of the page among its siblings.",
            body="Body content of the page in the requested representation.",
        ),
    },
    "blogposts": {
        "description": "A Confluence blog post — a dated post that lives within a space.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-blog-post/",
        "columns": _columns(
            spaceId="ID of the space the blog post belongs to.",
            authorId="Account ID of the user who created the blog post.",
            body="Body content of the blog post in the requested representation.",
        ),
    },
    "attachments": {
        "description": "A file attachment associated with a page, blog post, or other Confluence content.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-attachment/",
        "columns": _columns(
            mediaType="MIME type of the attached file.",
            mediaTypeDescription="Human-readable description of the file's media type.",
            fileSize="Size of the attached file in bytes.",
            fileId="Identifier of the underlying file in media storage.",
            comment="Comment associated with the attachment.",
            pageId="ID of the page the attachment is associated with, if any.",
            blogPostId="ID of the blog post the attachment is associated with, if any.",
            downloadLink="Relative URL to download the attachment.",
        ),
    },
    "tasks": {
        "description": "An action item (checkbox task) embedded within Confluence content.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-task/",
        "columns": {
            "id": "Unique identifier for the task.",
            "localId": "Identifier of the task within its containing content.",
            "spaceId": "ID of the space the task belongs to.",
            "pageId": "ID of the page the task is on, if any.",
            "blogPostId": "ID of the blog post the task is on, if any.",
            "status": "Status of the task (complete or incomplete).",
            "body": "Body content of the task.",
            "createdBy": "Account ID of the user who created the task.",
            "assignedTo": "Account ID of the user the task is assigned to.",
            "completedBy": "Account ID of the user who completed the task.",
            "createdAt": "Date and time the task was created.",
            "updatedAt": "Date and time the task was last updated.",
            "dueAt": "Date and time the task is due.",
            "completedAt": "Date and time the task was completed.",
        },
    },
    "labels": {
        "description": "A label (tag) that can be applied to Confluence content for categorization.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-label/",
        "columns": {
            "id": "Unique identifier for the label.",
            "name": "Name of the label.",
            "prefix": "Prefix of the label (e.g. global, my, team).",
        },
    },
    "footer_comments": {
        "description": "A footer comment left at the bottom of a Confluence page or blog post.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-comment/",
        "columns": {
            "id": "Unique identifier for the comment.",
            "status": "Status of the comment (e.g. current, deleted).",
            "pageId": "ID of the page the comment is on, if any.",
            "blogPostId": "ID of the blog post the comment is on, if any.",
            "parentCommentId": "ID of the parent comment, if this is a threaded reply.",
            "body": "Body content of the comment.",
            "version": "Version metadata for the comment.",
        },
    },
    "inline_comments": {
        "description": "An inline comment anchored to specific text within a Confluence page or blog post.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-comment/",
        "columns": {
            "id": "Unique identifier for the comment.",
            "status": "Status of the comment (e.g. current, deleted, resolved).",
            "pageId": "ID of the page the comment is on, if any.",
            "blogPostId": "ID of the blog post the comment is on, if any.",
            "parentCommentId": "ID of the parent comment, if this is a threaded reply.",
            "body": "Body content of the comment.",
            "resolutionStatus": "Resolution status of the inline comment.",
            "properties": "Inline comment properties, including the highlighted text it anchors to.",
            "version": "Version metadata for the comment.",
        },
    },
    "page_permissions": {
        "description": "A direct read or update restriction on a Confluence page, granted to one user or group.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-content-permissions/",
        "columns": {"pageId": "ID of the page the permission is on.", **_PERMISSION_COLUMNS},
    },
    "blogpost_permissions": {
        "description": "A direct read or update restriction on a Confluence blog post, granted to one user or group.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-content-permissions/",
        "columns": {"blogPostId": "ID of the blog post the permission is on.", **_PERMISSION_COLUMNS},
    },
    "page_versions": {
        "description": "One version in the edit history of a Confluence page.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-version/",
        "columns": {
            "pageId": "ID of the page the version belongs to.",
            "page": "The page the version belongs to, with its ID and title.",
            **_VERSION_COLUMNS,
        },
    },
    "blogpost_versions": {
        "description": "One version in the edit history of a Confluence blog post.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-version/",
        "columns": {
            "blogPostId": "ID of the blog post the version belongs to.",
            "blogpost": "The blog post the version belongs to, with its ID and title.",
            **_VERSION_COLUMNS,
        },
    },
    "groups": {
        "description": "A user group on the Confluence site.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-group/",
        "columns": {
            "id": "Unique identifier for the group.",
            "name": "Name of the group.",
            "type": "Object type. Always group.",
            "usageType": "How the group is used: USERBASE_GROUP for a group, TEAM_COLLABORATION for a team.",
            "managedBy": "Who manages the group's members: ADMINS, EXTERNAL, TEAM_MEMBERS or OPEN.",
        },
    },
    "group_members": {
        "description": "A user who is a member of a Confluence group.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-group/",
        "columns": {
            "groupId": "ID of the group.",
            "accountId": "Atlassian account ID of the member.",
            "accountType": "Account type of the member: atlassian, or app for a bot user.",
            "email": "Email address of the member. Can be empty, depending on the member's privacy settings.",
            "publicName": "Public name or nickname of the member.",
            "displayName": "Display name of the member. Can equal publicName, depending on privacy settings.",
            "timeZone": "Time zone of the member. Can be empty, depending on privacy settings.",
        },
    },
    "page_views": {
        "description": "The total number of views of a Confluence page.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-analytics/",
        "columns": {
            "pageId": "ID of the page.",
            "id": "ID of the content the count is for.",
            "count": "Total number of views of the page.",
        },
    },
    "page_viewers": {
        "description": "The number of distinct users who viewed a Confluence page.",
        "docs_url": "https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-analytics/",
        "columns": {
            "pageId": "ID of the page.",
            "id": "ID of the content the count is for.",
            "count": "Number of distinct users who viewed the page.",
        },
    },
}
