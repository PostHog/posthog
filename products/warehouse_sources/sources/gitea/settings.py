from dataclasses import dataclass, field
from typing import Literal, Optional

from products.warehouse_sources.sources.sdk import IncrementalField, IncrementalFieldType

# Gitea's default MAX_RESPONSE_ITEMS is 50 — instances clamp larger `limit` values to it,
# so asking for more only produces confusing short pages.
PAGE_SIZE = 50


@dataclass(frozen=True)
class GiteaEndpointConfig:
    name: str
    path: str  # Path template with a {repository} (owner/repo) placeholder
    incremental_fields: list[IncrementalField]
    default_incremental_field: Optional[str] = None
    partition_key: Optional[str] = None
    # Must be unique across the table: fan-out children without a global id include the
    # parent number column.
    primary_keys: tuple[str, ...] = ("id",)
    # The order rows actually arrive in from the API. Verified against a live instance —
    # Gitea ignores sort params on several list endpoints, so don't assume.
    sort_mode: Literal["asc", "desc"] = "asc"
    # True only when the endpoint honors the server-side `since` timestamp filter
    # (verified with a future-date probe; e.g. /pulls accepts `since` but ignores it).
    supports_since: bool = False
    # Extra static query params merged into every request.
    extra_params: dict[str, str] = field(default_factory=dict)
    # How the endpoint signals a next page. Several list endpoints send no Link header, only
    # X-Total-Count (or a body `total_count`), so they page by number against that total.
    # "unpaged" endpoints return every row when `page` is omitted. Use it where the endpoint
    # drops rows after paging, because there a short or empty page is not the last page.
    pagination: Literal["link_header", "total_count", "unpaged"] = "link_header"
    # Key of the row list when the response wraps it in an object.
    data_selector: Optional[str] = None
    # Parent endpoint whose rows fan out to this one; `path` then also has an {index}
    # placeholder filled with each parent row's `number`.
    parent: Optional[str] = None
    # Column that carries the parent's `number` onto each child row.
    parent_number_column: Optional[str] = None
    # Error raised instead of the generic "Repository not found" when the endpoint answers
    # with one of `not_found_statuses`.
    not_found_error: Optional[str] = None
    not_found_statuses: tuple[int, ...] = (404,)
    # Fan-out child statuses that skip the parent row at once, without retries. Use it for an
    # error Gitea returns on every attempt for some parents.
    skipped_statuses: tuple[int, ...] = ()
    # Most pages read for each parent row of a fan-out child. None reads every page.
    max_child_pages: Optional[int] = None
    # Drop rows whose id an earlier page of the same run already gave. Use it where the API
    # pages with no fixed order, so a page boundary can repeat a row.
    dedupe_across_pages: bool = False
    # Webhook event name (the X-Gitea-Event header value) that can feed this table, if any.
    webhook_event: Optional[str] = None
    # Ordered columns (newest-first, NULLs last) ranking webhook events that share a primary
    # key, so a drain batch collapses to the latest state per id before the delta merge
    # (which doesn't dedupe within a batch).
    version_keys: Optional[list[str]] = None


GITEA_ENDPOINTS: dict[str, GiteaEndpointConfig] = {
    "issues": GiteaEndpointConfig(
        name="issues",
        # type=issues excludes pull requests, which Gitea otherwise mixes into this list.
        path="/repos/{repository}/issues",
        extra_params={"state": "all", "type": "issues"},
        partition_key="created_at",
        # `since` filters server-side on the issue's updated time (inclusive); rows still
        # arrive newest-created-first, so the watermark persists at end of run (desc).
        supports_since=True,
        sort_mode="desc",
        default_incremental_field="updated_at",
        incremental_fields=[
            {
                "label": "updated_at",
                "type": IncrementalFieldType.DateTime,
                "field": "updated_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
        webhook_event="issues",
        version_keys=["updated_at"],
    ),
    "pull_requests": GiteaEndpointConfig(
        name="pull_requests",
        # /pulls accepts `since` but silently ignores it (verified with a future-date probe),
        # so this table is full refresh only. sort=oldest gives stable created-asc pagination.
        path="/repos/{repository}/pulls",
        extra_params={"state": "all", "sort": "oldest"},
        partition_key="created_at",
        sort_mode="asc",
        incremental_fields=[],
        webhook_event="pull_request",
        version_keys=["updated_at"],
    ),
    "commits": GiteaEndpointConfig(
        name="commits",
        # stat/verification/files=false trims the per-commit payload (diff stats, GPG
        # verification, file lists) that the warehouse doesn't need.
        path="/repos/{repository}/commits",
        extra_params={"stat": "false", "verification": "false", "files": "false"},
        primary_keys=("sha",),
        # Top-level `created` is the commit timestamp; the list always returns newest-first
        # (git log order) and `since` filters server-side on commit time.
        partition_key="created",
        supports_since=True,
        sort_mode="desc",
        default_incremental_field="created",
        incremental_fields=[
            {
                "label": "created",
                "type": IncrementalFieldType.DateTime,
                "field": "created",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "releases": GiteaEndpointConfig(
        name="releases",
        # No server-side time filter — full refresh only (release lists are small).
        # The list arrives newest-first.
        path="/repos/{repository}/releases",
        partition_key="created_at",
        sort_mode="desc",
        incremental_fields=[],
    ),
    "labels": GiteaEndpointConfig(
        name="labels",
        # Labels carry no timestamps at all: full refresh, no partitioning.
        path="/repos/{repository}/labels",
        incremental_fields=[],
    ),
    "milestones": GiteaEndpointConfig(
        name="milestones",
        path="/repos/{repository}/milestones",
        extra_params={"state": "all"},
        incremental_fields=[],
    ),
    "issue_comments": GiteaEndpointConfig(
        name="issue_comments",
        # Repo-wide plain comments on issues and pull requests. Rows arrive oldest-created
        # first while `since` filters server-side on the comment's updated time, so the
        # watermark persists at end of run (desc).
        path="/repos/{repository}/issues/comments",
        pagination="total_count",
        partition_key="created_at",
        supports_since=True,
        sort_mode="desc",
        default_incremental_field="updated_at",
        incremental_fields=[
            {
                "label": "updated_at",
                "type": IncrementalFieldType.DateTime,
                "field": "updated_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "issue_timeline": GiteaEndpointConfig(
        name="issue_timeline",
        # Every event on an issue (comments, state changes, label and assignee changes, ...).
        # Adding a timeline event bumps the issue's updated time, so an incremental run only
        # fans out over issues updated since the watermark. A plain comment edit does not bump
        # it; the issue_comments table carries those edits.
        path="/repos/{repository}/issues/{index}/timeline",
        parent="issues",
        parent_number_column="issue_number",
        # Gitea drops cross-references the token can't read after paging.
        pagination="unpaged",
        partition_key="created_at",
        supports_since=True,
        sort_mode="desc",
        default_incremental_field="updated_at",
        incremental_fields=[
            {
                "label": "updated_at",
                "type": IncrementalFieldType.DateTime,
                "field": "updated_at",
                "field_type": IncrementalFieldType.DateTime,
            },
        ],
    ),
    "reviews": GiteaEndpointConfig(
        name="reviews",
        # No time filter on reviews or on the parent /pulls list: full refresh only.
        # `submitted_at` is the review's creation time, so it is stable.
        path="/repos/{repository}/pulls/{index}/reviews",
        parent="pull_requests",
        parent_number_column="pull_request_number",
        # Gitea drops other users' pending reviews after paging.
        pagination="unpaged",
        partition_key="submitted_at",
        incremental_fields=[],
    ),
    "workflow_runs": GiteaEndpointConfig(
        name="workflow_runs",
        # Gitea Actions runs, newest first. No time filter: full refresh only. No partition
        # key: the API exposes no creation time, and `started_at` resets on a re-run.
        path="/repos/{repository}/actions/runs",
        pagination="total_count",
        data_selector="workflow_runs",
        sort_mode="desc",
        incremental_fields=[],
        not_found_error=(
            "Gitea Actions runs are unavailable for this repository. "
            "Syncing workflow runs needs Gitea 1.25 or later with Actions enabled on the repository."
        ),
    ),
    "workflow_jobs": GiteaEndpointConfig(
        name="workflow_jobs",
        # Gitea Actions jobs across all runs. No time filter: full refresh only. A re-run
        # resets the job in place, so `created_at` stays stable while `started_at` moves.
        path="/repos/{repository}/actions/jobs",
        pagination="total_count",
        data_selector="jobs",
        partition_key="created_at",
        incremental_fields=[],
        not_found_error=(
            "Gitea Actions jobs are unavailable for this repository. "
            "Syncing workflow jobs needs Gitea 1.25 or later with Actions enabled on the repository."
        ),
    ),
    "branches": GiteaEndpointConfig(
        name="branches",
        # Branch names are unique within the single synced repository. No stable timestamp.
        path="/repos/{repository}/branches",
        primary_keys=("name",),
        incremental_fields=[],
    ),
    "tags": GiteaEndpointConfig(
        name="tags",
        # No Link header, only X-Total-Count. Tags arrive newest first by creation date.
        path="/repos/{repository}/tags",
        primary_keys=("name",),
        pagination="total_count",
        sort_mode="desc",
        incremental_fields=[],
    ),
    "collaborators": GiteaEndpointConfig(
        name="collaborators",
        # No Link header, only X-Total-Count. Rows are user objects keyed by user id.
        path="/repos/{repository}/collaborators",
        pagination="total_count",
        incremental_fields=[],
    ),
    "tracked_times": GiteaEndpointConfig(
        name="tracked_times",
        # Time entries logged on the repository's issues and pull requests. No Link header,
        # only X-Total-Count. Full refresh only: `since` filters on `created`, which a user
        # can backdate when adding time, and deleted entries drop out of the list, so an
        # incremental read would miss both. `created` never changes after the entry exists.
        # Gitea pages this list with no ORDER BY and takes no sort param, and it always pages,
        # so a page boundary can repeat or skip an entry when rows change during the walk.
        path="/repos/{repository}/times",
        pagination="total_count",
        dedupe_across_pages=True,
        partition_key="created",
        incremental_fields=[],
        not_found_error=(
            "Gitea time tracking is unavailable for this repository. "
            "Enable time tracking on the instance and in the repository's issue settings, "
            "or turn off the tracked_times table."
        ),
        # Gitea answers 400 "time tracking disabled" when the repository turns time tracking off.
        not_found_statuses=(400, 404),
    ),
    "pull_request_files": GiteaEndpointConfig(
        name="pull_request_files",
        # Files changed by each pull request, with line counts. No time filter on the files
        # or on the parent /pulls list: full refresh only. Rows carry no id or timestamp.
        path="/repos/{repository}/pulls/{index}/files",
        parent="pull_requests",
        parent_number_column="pull_request_number",
        primary_keys=("pull_request_number", "filename"),
        incremental_fields=[],
        # Gitea answers 500 on every attempt when it cannot compute the diff of an old pull
        # request (for example, a missing head ref), so skip that pull request after the
        # adapter's short retries. A 504 or a read timeout from a slow diff is skipped the same
        # way. A failure after the first page still fails the run.
        skipped_statuses=(500, 504),
        # Each page makes Gitea compute the whole diff again, so cap it at 1000 files.
        max_child_pages=20,
        not_found_error=(
            "Gitea pull request files are unavailable on this instance. "
            "Syncing pull request files needs Gitea 1.17 or later."
        ),
    ),
    "issue_reactions": GiteaEndpointConfig(
        name="issue_reactions",
        # Emoji reactions on each issue. Rows have no id. Users that a migration imported share
        # the id -1 with distinct logins such as `alice(GitHub)`, and deleted users all show as
        # Ghost, so the key adds the reaction time. No Link header, only X-Total-Count. A
        # reaction does not bump the issue's updated time, so this table is full refresh only.
        path="/repos/{repository}/issues/{index}/reactions",
        parent="issues",
        parent_number_column="issue_number",
        primary_keys=("issue_number", "user_login", "content", "created_at"),
        pagination="total_count",
        partition_key="created_at",
        incremental_fields=[],
    ),
}

ENDPOINTS = tuple(GITEA_ENDPOINTS.keys())

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in GITEA_ENDPOINTS.items()
}
