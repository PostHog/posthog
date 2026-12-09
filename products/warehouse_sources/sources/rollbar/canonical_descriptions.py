"""Canonical, documentation-sourced descriptions for Rollbar endpoints and columns.

Sourced from the official Rollbar API reference (https://docs.rollbar.com/reference).
Keyed by the endpoint names in `settings.py` `ROLLBAR_ENDPOINTS`, which match the
`ExternalDataSchema.name` of a synced Rollbar table. Columns absent here fall back to LLM enrichment.
"""

from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "items": {
        "description": "An error item grouping together occurrences of the same error in a project.",
        "docs_url": "https://docs.rollbar.com/reference/list-all-items",
        "columns": {
            "id": "Unique identifier for the item.",
            "counter": "Per-project sequential counter for the item.",
            "project_id": "ID of the project the item belongs to.",
            "environment": "Environment the item was reported in (e.g. production).",
            "title": "Title summarizing the error.",
            "level": "Severity level of the item (e.g. error, warning, critical).",
            "status": "Status of the item (e.g. active, resolved, muted).",
            "counter_total": "Total number of occurrences recorded for the item.",
            "occurrences": "Number of occurrences of the item.",
            "first_occurrence_id": "ID of the first occurrence of the item.",
            "first_occurrence_timestamp": "Time of the first occurrence (Unix seconds).",
            "last_occurrence_id": "ID of the most recent occurrence of the item.",
            "last_occurrence_timestamp": "Time of the most recent occurrence (Unix seconds).",
            "last_modified_by": "ID of the user who last modified the item.",
            "framework": "Framework the error originated in.",
            "platform": "Platform the error originated on.",
            "assigned_user_id": "ID of the user the item is assigned to.",
            "resolved_in_version": "Version in which the item was resolved.",
        },
    },
    "occurrences": {
        "description": "A single occurrence (instance) of an error item, with full event details.",
        "docs_url": "https://docs.rollbar.com/reference/list-all-instances",
        "columns": {
            "id": "Unique identifier for the occurrence.",
            "project_id": "ID of the project the occurrence belongs to.",
            "item_id": "ID of the item this occurrence belongs to.",
            "timestamp": "Time the occurrence happened (Unix seconds).",
            "version": "Schema version of the occurrence payload.",
            "billable": "Whether the occurrence counts toward billing.",
            "data": "The full occurrence payload, including the error body and request context.",
        },
    },
    "deploys": {
        "description": "A deployment recorded in Rollbar, marking a release of code to an environment.",
        "docs_url": "https://docs.rollbar.com/reference/list-all-deploys",
        "columns": {
            "id": "Unique identifier for the deploy.",
            "project_id": "ID of the project the deploy belongs to.",
            "environment": "Environment the deploy was made to.",
            "revision": "Source control revision (commit SHA) that was deployed.",
            "comment": "Comment describing the deploy.",
            "user_id": "ID of the user who recorded the deploy.",
            "local_username": "Local username of the person who triggered the deploy.",
            "start_time": "Time the deploy started (Unix seconds).",
            "finish_time": "Time the deploy finished (Unix seconds).",
            "status": "Status of the deploy (e.g. started, succeeded, failed).",
        },
    },
    "environments": {
        "description": "An environment configured in the Rollbar project (e.g. production, staging).",
        "docs_url": "https://docs.rollbar.com/reference",
        "columns": {
            "id": "Unique identifier for the environment.",
            "project_id": "ID of the project the environment belongs to.",
            "name": "The environment's name.",
        },
    },
    "occurrence_counts": {
        "description": "Daily count of active occurrences in the Rollbar project, at all levels. Each row is one day bucket in GMT.",
        "docs_url": "https://docs.rollbar.com/reference/get-occurrence-counts",
        "columns": {
            "timestamp": "Start of the day bucket (Unix seconds).",
            "count": "Number of active occurrences from the bucket start to the end of that day.",
        },
    },
    "activated_item_counts": {
        "description": "Daily count of items that were first seen or reactivated in the Rollbar project. Each row is one day bucket in the project timezone.",
        "docs_url": "https://docs.rollbar.com/reference/get-activated-item-counts",
        "columns": {
            "timestamp": "Start of the day bucket (Unix seconds).",
            "count": "Number of items first seen or reactivated in that day.",
        },
    },
    "top_active_items": {
        "description": "The most active items in the Rollbar project over the last 24 hours, ranked by level and then by occurrence count. The table holds the ranking of the latest sync.",
        "docs_url": "https://docs.rollbar.com/reference/get-top-active-items",
        "columns": {
            "id": "Unique identifier for the item.",
            "rank": "Position of the item in the ranking, starting at 1.",
            "counter": "The item's counter within the project (the number shown in the Rollbar UI).",
            "environment": "Environment the item belongs to.",
            "title": "The item's title.",
            "level": "Severity as an integer: 10 debug, 20 info, 30 warning, 40 error, 50 critical.",
            "framework": "Framework of the item as an integer ID.",
            "occurrences": "Number of occurrences of the item in the last 24 hours.",
            "unique_occurrences": "Number of unique occurrences of the item in the last 24 hours.",
            "last_occurrence_timestamp": "Time of the item's most recent occurrence (Unix seconds).",
            "project_id": "ID of the project the item belongs to.",
            "group_status": "Status of the item's group as an integer.",
            "counts": "Hourly occurrence counts for the last 24 hours, oldest hour first.",
        },
    },
}
