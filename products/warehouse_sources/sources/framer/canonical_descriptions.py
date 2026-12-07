from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "Project": {
        "description": "The Framer project (site), including its current production and staging publish state.",
        "docs_url": "https://www.framer.com/developers/server-api-reference",
        "columns": {
            "id": "Unique identifier of the Framer project.",
            "name": "Display name of the project.",
            "apiVersion1Id": "Hashed project id served by API version 1, kept for migration purposes.",
            "production": "Current production publish: deployment time, optimization status, site URL, and current page URL. Null when never published to production.",
            "staging": "Current staging publish: deployment time, optimization status, site URL, and current page URL. Null when never published to staging.",
        },
    },
    "Pages": {
        "description": "Web pages in the project's site tree.",
        "docs_url": "https://www.framer.com/developers/reference",
        "columns": {
            "id": "Unique identifier of the page node.",
            "path": "URL path of the page (for example /about or /blog/:slug). Null for the home page.",
            "collectionId": "For CMS-driven pages, the id of the CMS collection backing the page. Null for static pages.",
            "draft": "Whether the page is a draft and excluded from publishing.",
        },
    },
    "Collections": {
        "description": "CMS collections in the project, with their field definitions.",
        "docs_url": "https://www.framer.com/developers/cms",
        "columns": {
            "id": "Unique identifier of the collection.",
            "name": "Display name of the collection.",
            "slugFieldName": "Name of the field used to generate item slugs, if any.",
            "slugFieldBasedOn": "Field the slug value is derived from, if any.",
            "readonly": "Whether the collection is read-only in the Framer UI.",
            "managedBy": "Who manages the collection: the user, or the plugin that owns it.",
            "fields": "Field definitions of the collection (id, name, and type per field).",
        },
    },
    "CollectionItems": {
        "description": "Items (entries) across every CMS collection in the project.",
        "docs_url": "https://www.framer.com/developers/cms",
        "columns": {
            "id": "Identifier of the item: the external id when the item is plugin-managed, otherwise the node id.",
            "nodeId": "Internal node id of the item.",
            "collectionId": "Id of the collection the item belongs to.",
            "collectionName": "Name of the collection the item belongs to.",
            "slug": "URL slug of the item.",
            "slugByLocale": "Localized slugs keyed by locale id.",
            "draft": "Whether the item is a draft and excluded from publishing.",
            "createdAt": "When the item was created.",
            "updatedAt": "When the item was last updated.",
            "fieldData": "The item's field values keyed by field name (falling back to field id on name collisions).",
        },
    },
    "Locales": {
        "description": "Locales configured for the project's localization.",
        "docs_url": "https://www.framer.com/developers/localization",
        "columns": {
            "id": "Unique identifier of the locale.",
            "code": "Locale code (for example en-US).",
            "name": "Display name of the locale.",
            "slug": "URL slug prefix of the locale.",
        },
    },
    "Redirects": {
        "description": "URL redirects configured on the site.",
        "docs_url": "https://www.framer.com/developers/reference",
        "columns": {
            "id": "Unique identifier of the redirect.",
            "from": "Source path pattern being redirected.",
            "to": "Destination path or URL.",
        },
    },
    "Deployments": {
        "description": "Deployments (publishes) of the site on the active branch, newest first.",
        "docs_url": "https://www.framer.com/developers/server-api-reference",
        "columns": {
            "id": "Unique identifier of the deployment.",
            "status": "Deployment status: pending, optimizing, ready, or failed.",
            "failureStage": "For failed deployments, the stage that failed: publish or optimization.",
            "deployedBy": "The user who triggered the deployment, if known.",
            "createdAt": "When the deployment was created.",
            "updatedAt": "When the deployment last changed.",
            "versionUrl": "URL of the versioned deployment, when available.",
        },
    },
    "LocalizationGroups": {
        "description": "Groups of translatable content, such as a page or a CMS item, with their source strings and the status of each locale.",
        "docs_url": "https://www.framer.com/developers/localization",
        "columns": {
            "id": "Unique identifier of the localization group.",
            "name": "Name of the localization group.",
            "type": "Kind of content the group represents: collection, collection-item, component, page, settings, or template.",
            "supportsExcludedStatus": "Whether the group can be excluded from a locale.",
            "sources": "Translatable strings in the group, each with its type, default-locale value, and localized values and status by locale id.",
            "statusByLocale": "Status of the group in each locale (excluded or ready), keyed by locale id.",
        },
    },
    "UnpublishedPageChanges": {
        "description": "Web pages that were added, updated, or removed since the project was last published.",
        "docs_url": "https://www.framer.com/developers/server-api-reference",
        "columns": {
            "nodeId": "Stable node identifier of the changed page.",
            "path": "Page path: the current path for added and updated pages, and the last-published path for removed pages.",
            "status": "Change that publishing applies to the page: added, updated, or removed.",
        },
    },
    "DeploymentIssues": {
        "description": "Optimization issues reported for each deployment of the site on the active branch.",
        "docs_url": "https://www.framer.com/developers/server-api-reference",
        "columns": {
            "deploymentId": "Id of the deployment the issue belongs to.",
            "issueIndex": "Position of the issue in the deployment's issue list.",
            "severity": "Severity of the issue: warning or error.",
            "message": "Description of the issue.",
            "nodeId": "Id of the node the issue concerns, when the issue is tied to one.",
        },
    },
    "Branches": {
        "description": "Branches of the project, used for parallel design work.",
        "docs_url": "https://www.framer.com/developers/server-api-reference",
        "columns": {
            "id": "Unique identifier of the branch.",
            "title": "User-visible title of the branch.",
            "url": "Editor URL that opens the branch.",
            "baseId": "Id of the branch this branch was created from. Null for the main branch.",
            "joined": "Whether the user who owns the API key is a contributor to the branch.",
            "lastEditedAt": "When the branch was last edited directly.",
            "createdBy": "The user who created the branch, or null when they are no longer in the project.",
        },
    },
}
